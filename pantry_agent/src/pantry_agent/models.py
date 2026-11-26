"""Schemas shared by the LLM layer, the database and the web UI.

The LLM-facing models are used as structured-output schemas, so keep their
field descriptions precise: they are the extraction instructions.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

Storage = Literal["pantry", "fridge", "freezer", "counter", "spice_rack"]
STORAGES: tuple[str, ...] = ("fridge", "freezer", "pantry", "spice_rack", "counter")
Category = Literal[
    "produce", "meat_seafood", "dairy_eggs", "bakery", "frozen", "pantry_staple",
    "snack", "beverage", "condiment_spice", "deli_prepared", "household", "personal_care",
    "pet", "other",
]


# ---- Receipt extraction -------------------------------------------------------

class ReceiptLine(BaseModel):
    raw_name: str = Field(description="Item name exactly as printed on the receipt/email, abbreviations included.")
    quantity: float = Field(description="Number of units bought. Weighed items: 1.")
    unit_price: float | None = Field(description="Price per unit in USD, if shown.")
    total_price: float | None = Field(description="Line total in USD after item discounts, if shown.")
    weight_lb: float | None = Field(description="Weight in pounds for weighed items, else null.")


class ExtractedReceipt(BaseModel):
    is_purchase: bool = Field(description="False if this is not a completed or placed order (ads, surveys, shipping notices with no items).")
    store: Literal["walmart", "costco", "aldi", "other"]
    order_id: str | None = Field(description="Order number, receipt barcode or transaction id if present.")
    purchased_at: str | None = Field(description="Purchase or order date as YYYY-MM-DD.")
    lines: list[ReceiptLine]
    total: float | None = Field(description="Order total in USD, if shown.")
    note: str = Field(description="Anything ambiguous, e.g. items shown only as '+38 more'. Empty if none.")


# ---- Product normalization ----------------------------------------------------

class NormalizedProduct(BaseModel):
    raw_name: str = Field(description="The raw_name this entry normalizes, copied exactly.")
    canonical_name: str = Field(description="Short generic product name a person would say, e.g. 'broccoli florets', 'large eggs', 'whole milk'. Reuse a name from the known-products list when it is the same product.")
    category: Category
    is_food: bool
    storage: Storage = Field(description="Where it is kept after purchase.")
    shelf_life_days: int = Field(description="Typical days until it should be eaten or tossed, unopened, in that storage (USDA FoodKeeper style). Non-food: typical days a household takes to use one unit.")
    opened_shelf_life_days: int | None = Field(description="Days it lasts once opened, if meaningfully different.")
    servings_per_unit: float | None = Field(description="Rough household servings in one unit, for food.")
    unit: str | None = Field(None, description=(
        "What a quantity of 1 counts, when it isn't just '1 item': 'lb' for things sold by weight (weighed "
        "receipt lines, loose meat or produce), or the container when one bought unit is one of them ('gal', "
        "'bag', 'can', 'box', 'jar', 'loaf', 'carton', 'pack'). For something added by hand, the unit its name "
        "implies ('breasts' for chicken breasts counted one by one, 'lb' for ground beef). Null for plain items."))


class NormalizedBatch(BaseModel):
    products: list[NormalizedProduct]


# ---- Meal planning ------------------------------------------------------------

class PantryUse(BaseModel):
    item: str = Field(description="Pantry item name, copied exactly from the pantry list.")
    amount: float = Field(description="How much the meal uses, in the same unit the pantry list shows it on hand "
                                      "(e.g. 2 of '4 lb on hand' chicken = 2).")


USES_SOME_DESC = ("Pantry items the meal uses only part of whose amount on hand is listed (e.g. '4 lb on hand', "
                  "'6 on hand'), with how much it uses in that unit. Leave out items it finishes (those go in "
                  "uses_up) and pantry staples like oil, spices and sauces.")


class MealIdea(BaseModel):
    name: str = Field(description="Short meal name for a calendar, e.g. 'Sheet-pan chicken fajitas'.")
    meal_type: Literal["Breakfast", "Lunch", "Dinner", "Snack"]
    date: str = Field(description="YYYY-MM-DD of the open slot this idea fills.")
    description: str = Field(description="One or two sentences on what it is and why it fits now.")
    ingredients: list[str] = Field(description="Ingredient lines with rough amounts.")
    uses_pantry_items: list[str] = Field(description="Canonical pantry product names this uses, especially expiring ones.")
    missing_items: list[str] = Field(description="Ingredients not in the pantry that would need buying.")
    uses_up: list[str] = Field(description=(
        "The pantry items this meal finishes completely (e.g. the whole pack of ground beef, the 8 oz of "
        "mushrooms), copied exactly from the pantry list. Leave out anything it only uses some of: rice, "
        "spices, sauces, oils, a few eggs from a carton."))
    uses_some: list[PantryUse] = Field(description=USES_SOME_DESC)
    prep_minutes: int
    servings: int = Field(description="How many people the ingredient amounts serve.")
    steps: list[str] = Field(description=(
        "The method as short numbered-in-order steps a home cook can follow: one action per step, with "
        "times and temperatures (e.g. 'Bake at 425F for 12-15 min until the crust is golden'). No numbering "
        "inside the text."))

    @model_validator(mode="before")
    @classmethod
    def _older_saved_ideas(cls, data):
        # Suggestions saved before uses_up (0.4.0) or recipes (0.5.0) existed still load;
        # a recipe for those is written on demand.
        if isinstance(data, dict):
            data = {"uses_up": [], "uses_some": [], "servings": 0, "steps": [], **data}
        return data


class Recipe(BaseModel):
    """A recipe written later for a meal idea that was saved without one."""
    servings: int = Field(description="How many people the ingredient amounts serve.")
    ingredients: list[str] = Field(description="Ingredient lines with amounts for that many servings.")
    steps: list[str] = Field(description=(
        "The method as short numbered-in-order steps: one action per step, with times and temperatures. "
        "No numbering inside the text."))


class MealPlan(BaseModel):
    ideas: list[MealIdea]


class RecipeFit(BaseModel):
    """How a saved recipe fits what's in the pantry right now."""
    uses_pantry_items: list[str] = Field(description="Pantry items the recipe uses, names copied exactly from the pantry list.")
    missing_items: list[str] = Field(description="Ingredients not in the pantry that need buying (plain grocery-list "
                                                 "names). Leave out basics nearly every kitchen has: salt, pepper, oil, water.")
    uses_up: list[str] = Field(description="Pantry items it finishes completely, names copied exactly.")
    uses_some: list[PantryUse] = Field(description=USES_SOME_DESC)


class DealPick(BaseModel):
    deal_id: int = Field(description="The [number] of the deal, copied exactly.")
    item: str = Field(description="Plain grocery-list name, e.g. 'navel oranges' or 'ground beef'.")
    matches: str | None = Field(description="The household's usual item this replaces, copied exactly from their "
                                            "list of regular buys, or null for something new they'd likely enjoy.")
    reason: str = Field(description="Why it's worth it, in a few words, e.g. 'you buy these every week'.")


class DealPicks(BaseModel):
    picks: list[DealPick]


class MenuIdea(BaseModel):
    """A meal idea before its recipe is written (planning a week in one request stays quick)."""
    name: str = Field(description="Short meal name for a calendar, e.g. 'Sheet-pan chicken fajitas'.")
    meal_type: Literal["Breakfast", "Lunch", "Dinner", "Snack"]
    date: str = Field(description="YYYY-MM-DD of the open slot this idea fills.")
    description: str = Field(description="One or two sentences on what it is and why it fits now.")
    ingredients: list[str] = Field(description="The main ingredients, short lines; amounts come with the recipe.")
    uses_pantry_items: list[str] = Field(description="Canonical pantry product names this uses, especially expiring ones.")
    missing_items: list[str] = Field(description="Ingredients not in the pantry that would need buying.")
    uses_up: list[str] = Field(description=(
        "The pantry items this meal finishes completely, copied exactly from the pantry list. Leave out "
        "anything it only uses some of: rice, spices, sauces, oils, a few eggs from a carton."))
    uses_some: list[PantryUse] = Field(description=USES_SOME_DESC)
    prep_minutes: int


class MenuPlan(BaseModel):
    ideas: list[MenuIdea]


class PurchaseSuggestion(BaseModel):
    item: str
    reason: str = Field(description="Why: running low, upcoming meals, or a frequently liked item.")
    store: Literal["walmart", "costco", "aldi", "any"]


class ShoppingAdvice(BaseModel):
    suggestions: list[PurchaseSuggestion]
