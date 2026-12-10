"""Every Claude call the agent makes. Each returns a validated pydantic model.

Requests use structured outputs (`output_format=`), adaptive thinking, and the
server-side refusal fallback so a rare policy decline is retried on a
fallback model inside the same call.
"""

from __future__ import annotations

import base64
import logging
from typing import TypeVar

import anthropic
from pydantic import BaseModel

from .models import DealPicks, RecipeFit, ExtractedReceipt, MenuPlan, NormalizedBatch, Recipe, ShoppingAdvice

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"

EXTRACT_SYSTEM = """You extract purchased line items from grocery order emails and receipts for a household pantry tracker.

Rules:
- Only include items the household actually received and paid for.
- Instacart-style receipts (ALDI, Costco same-day): skip items under "Refund" or "Not found"; for "Replaced ... Replaced with:", include only the replacement item.
- Walmart: if an email only says "+N items" without listing them, list what is shown and explain the gap in `note`.
- Costco: an embedded JSON payload, when present, is the authoritative item list.
- Keep raw_name as printed (brand and size included), quantity as units bought. Weighed items get quantity 1 and weight_lb.
- Ignore ads, "trending" or recommended products, surveys, and footer links.
- Set is_purchase=false for emails with no purchased items (shipping notices, surveys, promotions)."""

NORMALIZE_SYSTEM = """You maintain a household's grocery product catalog.
For each raw receipt line, give the generic product a person would put on a list, its category, where it is stored after purchase (dried herbs, ground and whole spices, and seasoning blends go on the spice_rack), and realistic shelf-life estimates in that storage (USDA FoodKeeper style; frozen items use freezer life; shelf-stable items use unopened pantry life).
Reuse an existing catalog name exactly when the line is the same product (brand and pack size do not matter: 'Friendly Farms 2% Milk 1 gal' -> '2% milk')."""

MEALS_SYSTEM = """You plan meals for a household from what they already have.
Priorities, in order:
1. Use items that expire soonest; never suggest something that needs an item marked likely_out.
2. Match what the household has liked; avoid what they rejected and anything in their notes they avoid.
3. Keep missing_items short (ideally 0-2 common items).
4. Do not repeat a meal from the recent list.
Fill exactly the open slots you are given, one idea per slot.
For each idea, list in uses_up only the pantry items the meal finishes completely, by their exact pantry
names; items it uses part of stay out, since the household will still have them afterwards. When it uses
part of something with an amount on hand (e.g. 2 lb of "4 lb on hand" chicken, 2 of "6 on hand" eggs), put
that in uses_some, in the same unit, so the pantry stays accurate.
Food "set aside" for meals already planned or waiting for an answer isn't available: plan only with what's
free, and treat an item with none free as taken (buy more if a meal really needs it).
This is the menu: give each idea's main ingredients without amounts. Full recipes are written next."""

RECIPE_SYSTEM = """You write home recipes for a household's planned meal. Use the ingredients they listed
(they're from their pantry), add amounts for the household's usual number of servings (2-4 unless their
notes say otherwise), and write clear steps a home cook can follow without looking
anything up: one action per step, with times, temperatures and doneness cues."""

FIT_SYSTEM = """A household is planning to cook one of their own recipes. Compare its ingredients with what's in their pantry (amounts on hand are shown in each item's unit) and say which pantry items it uses, what they need to buy, which pantry items it finishes, and how much it uses of the others. Only the free amount counts: food set aside for other planned meals isn't available, so buy what's short."""

DEALS_SYSTEM = """You help a household save money on groceries. From this week's ads, pick the deals worth their attention: food and household items they buy regularly (best when the sale price beats what they usually pay), things their planned meals need, and a few new items that fit what they like. Skip general merchandise, things they never buy, and anything their notes say they avoid. At most 15 picks, best savings first; if nothing is worthwhile, pick nothing."""

WEEK_GROCERIES_SYSTEM = """You help a household plan next week's grocery order (ALDI pickup, with Walmart for anything ALDI lacks). Ingredients for the planned meals are handled separately, so don't repeat them. Suggest the other things they'll likely want for the week: regular buys that will run out before or during the week, breakfast, lunch and snack basics they usually keep around, and favourites from their history. Skip anything already on their list or still well stocked. Keep it to the useful few (at most 12), with a short reason each, in plain grocery-list wording."""

SHOPPING_SYSTEM = """You help a household restock groceries. Suggest items they are likely out of or about to run out of, staples they buy regularly, and anything needed for accepted upcoming meals. Prefer the store they usually buy each item from."""


class RefusedError(RuntimeError):
    pass


class Claude:
    def __init__(self, api_key: str, model: str, extraction_model: str):
        self.client = anthropic.Anthropic(api_key=api_key or None, max_retries=4)
        self.model = model
        self.extraction_model = extraction_model

    def _parse(self, *, model: str, system: str, content: list[dict], schema: type[T],
               effort: str, max_tokens: int = 16000, timeout: float = 300) -> T:
        # A per-request timeout: the SDK default (10 min) times its retries made a stuck job spin for ages.
        log.info("claude %s %s: asking", model, schema.__name__)
        resp = self.client.with_options(timeout=timeout, max_retries=2).beta.messages.parse(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_format=schema,
            thinking={"type": "adaptive"},
            output_config={"effort": effort},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
        if resp.stop_reason == "refusal":
            raise RefusedError(getattr(resp.stop_details, "explanation", None) or "request declined")
        if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
            raise RuntimeError(f"no parsed output (stop_reason={resp.stop_reason}, request_id={resp._request_id})")
        u = resp.usage
        log.info("claude %s %s: in=%s out=%s", model, schema.__name__, u.input_tokens, u.output_tokens)
        return resp.parsed_output

    # ---- extraction -----------------------------------------------------------

    def extract_receipt_text(self, text: str, store_hint: str | None = None) -> ExtractedReceipt:
        hint = f"Expected store: {store_hint}.\n\n" if store_hint else ""
        return self._parse(
            model=self.extraction_model, system=EXTRACT_SYSTEM, schema=ExtractedReceipt, effort="low",
            content=[{"type": "text", "text": f"{hint}<email>\n{text}\n</email>"}],
        )

    def extract_receipt_file(self, data: bytes, media_type: str, store_hint: str | None = None) -> ExtractedReceipt:
        return self.extract_receipt_files([(data, media_type)], store_hint)

    def extract_receipt_files(self, parts: list[tuple[bytes, str]], store_hint: str | None = None) -> ExtractedReceipt:
        """One receipt from one or more photos/PDFs. Several photos are sections of one long
        receipt, top to bottom; Claude reads them together, so nothing needs stitching."""
        blocks = []
        for data, media_type in parts:
            b64 = base64.standard_b64encode(data).decode()
            kind = "document" if media_type == "application/pdf" else "image"
            blocks.append({"type": kind, "source": {"type": "base64", "media_type": media_type, "data": b64}})
        hint = f" Expected store: {store_hint}." if store_hint else ""
        many = (f" These {len(parts)} photos are consecutive sections of ONE long receipt, top to bottom. "
                "Neighbouring photos usually overlap by a few lines: list each line once, and take the date, "
                "order number and total from wherever they appear.") if len(parts) > 1 else ""
        return self._parse(
            model=self.extraction_model, system=EXTRACT_SYSTEM, schema=ExtractedReceipt, effort="medium",
            content=blocks + [{"type": "text", "text": "Extract this grocery receipt. Store receipts abbreviate "
                                                       "heavily (e.g. 'KS ORG EGGS'); keep raw_name as printed."
                                                       + many + hint}],
        )

    # ---- catalog ----------------------------------------------------------------

    def normalize(self, store: str, raw_names: list[str], known_products: list[str]) -> NormalizedBatch:
        known = "\n".join(known_products) or "(empty)"
        lines = "\n".join(f"- {n}" for n in raw_names)
        return self._parse(
            model=self.extraction_model, system=NORMALIZE_SYSTEM, schema=NormalizedBatch, effort="low",
            content=[{"type": "text", "text": f"<catalog>\n{known}\n</catalog>\n\n"
                                              f"Store: {store}\nRaw lines:\n{lines}"}],
        )

    # ---- planning ---------------------------------------------------------------

    def fit_recipe(self, *, pantry: str, name: str, ingredients: list[str]) -> RecipeFit:
        text = (f"<pantry>\n{pantry}\n</pantry>\n\nRecipe: {name}\nIngredients:\n"
                + "\n".join(f"- {i}" for i in ingredients))
        return self._parse(model=self.extraction_model, system=FIT_SYSTEM, schema=RecipeFit, effort="low",
                           content=[{"type": "text", "text": text}], timeout=120)

    def plan_menu(self, *, pantry: str, preferences: str, recent_meals: str, slots: list[str],
                  household_notes: str, note: str = "", cookbook: str = "", on_list: str = "") -> MenuPlan:
        text = (
            f"<pantry>\n{pantry}\n</pantry>\n\n<preferences>\n{preferences}\n</preferences>\n\n"
            + (f"<already_on_the_shopping_list>\nBeing bought this week: count these as available and leave them "
               f"out of missing_items.\n{on_list}\n</already_on_the_shopping_list>\n\n" if on_list else "")
            + (f"<household_cookbook>\nRecipes they've saved. When one fits a slot well, use it with its "
               f"exact name; don't lean on them every time.\n{cookbook}\n</household_cookbook>\n\n"
               if cookbook else "") +
            f"<household_notes>\n{household_notes or '(none)'}\n</household_notes>\n\n"
            f"<recent_meals>\n{recent_meals or '(none)'}\n</recent_meals>\n\n"
            "Open slots to fill:\n" + "\n".join(f"- {s}" for s in slots)
            + (f"\n\n{note}" if note else "")
        )
        return self._parse(model=self.model, system=MEALS_SYSTEM, schema=MenuPlan, effort="medium",
                           content=[{"type": "text", "text": text}], timeout=300)

    def write_recipe(self, *, name: str, description: str, ingredients: list[str], prep_minutes: int,
                     household_notes: str) -> Recipe:
        text = (f"Meal: {name}\n{description}\nAbout {prep_minutes} minutes.\n\nIngredients they planned:\n"
                + "\n".join(f"- {i}" for i in ingredients)
                + f"\n\n<household_notes>\n{household_notes or '(none)'}\n</household_notes>")
        return self._parse(model=self.model, system=RECIPE_SYSTEM, schema=Recipe, effort="medium",
                           content=[{"type": "text", "text": text}], timeout=240)

    def pick_deals(self, *, deals: str, regulars: str, preferences: str, meals: str, household_notes: str) -> DealPicks:
        text = (f"<regular_buys>\n{regulars or '(no history yet)'}\n</regular_buys>\n\n"
                f"<preferences>\n{preferences}\n</preferences>\n\n"
                f"<household_notes>\n{household_notes or '(none)'}\n</household_notes>\n\n"
                f"<planned_meals_need>\n{meals or '(nothing)'}\n</planned_meals_need>\n\n"
                f"<this_weeks_ads>\n{deals}\n</this_weeks_ads>")
        return self._parse(model=self.model, system=DEALS_SYSTEM, schema=DealPicks, effort="low",
                           content=[{"type": "text", "text": text}], timeout=300)

    def week_groceries(self, *, pantry: str, preferences: str, meals: str, on_list: str,
                       on_sale: str = "", instructions: str = "") -> ShoppingAdvice:
        text = (f"<pantry>\n{pantry}\n</pantry>\n\n<preferences>\n{preferences}\n</preferences>\n\n"
                + (f"<this_week_they_asked>\n{instructions}\n</this_week_they_asked>\n\n" if instructions else "")
                + (f"<on_sale_this_week>\n{on_sale}\n</on_sale_this_week>\n\n" if on_sale else "") +
                f"<meals_next_week>\n{meals or '(none)'}\n</meals_next_week>\n\n"
                f"<already_on_the_list>\n{on_list or '(nothing)'}\n</already_on_the_list>")
        return self._parse(model=self.model, system=WEEK_GROCERIES_SYSTEM, schema=ShoppingAdvice, effort="medium",
                           content=[{"type": "text", "text": text}])

    def shopping_advice(self, *, pantry: str, preferences: str, upcoming_meals: str) -> ShoppingAdvice:
        text = (f"<pantry>\n{pantry}\n</pantry>\n\n<preferences>\n{preferences}\n</preferences>\n\n"
                f"<upcoming_meals>\n{upcoming_meals or '(none)'}\n</upcoming_meals>")
        return self._parse(model=self.model, system=SHOPPING_SYSTEM, schema=ShoppingAdvice, effort="medium",
                           content=[{"type": "text", "text": text}])
