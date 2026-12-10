"""Remote MCP connector for Claude (claude.ai, the Claude apps, and Claude Duet).

Claude Duet has no inbound API, but it reads the connectors on each person's
Claude account every few hours. Add this server as a custom connector on both
accounts and each Duet can see waiting meal ideas, ask its person, and record
their vote here. Pantry Agent holds the shared state, so the two Duets
coordinate through it: a meal goes on the Beacon plan once the household
approval rule is met (default: everyone says yes).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from .inventory import restock_candidates
from .models import STORAGES
from .oauth import SCOPE, HomeAssistantLogin, PantryOAuthProvider, household_matcher
from .service import PantryService

INSTRUCTIONS = """Pantry Agent tracks this household's groceries (from Walmart, Costco and ALDI receipts),
estimates what is still in the house, and proposes meals that use food before it spoils.

Household coordination: each member answers meal ideas separately, through their own Claude.
This connector is signed in as one person (see whoami), and votes always count for that person.
When list_meal_ideas shows ideas still waiting on your person, ask them in one short message
(the day, the meal, and anything that needs buying), then record their answer with
vote_on_meal_idea, or skip_meal_idea if they'd like it another time but not then (a "no" vote counts as
not liking the meal). Never vote without asking. Approved meals go on the family's Beacon calendar
automatically once the household's approval rule is met.

After a planned meal's day has passed, meals_to_confirm lists the ones nobody has reported on. Ask
whether they made it (and how it was), then call report_meal; if they did, the pantry items it used
up come off the pantry list. Unanswered meals are assumed made after a while.

Meals and recipes: get_meal_plan lists what's planned with ingredients; get_recipe gives the full
steps for a meal Pantry Agent suggested. The household cookbook holds their own recipes: save_recipe when
your person shares one, find_recipes / get_cookbook_recipe to look them up, plan_recipe to put one on a day. If they change their mind about a planned meal, use
replace_planned_meal (a cookbook recipe, or a request like "something lighter"), remove_planned_meal or
move_planned_meal. plan_next_week drafts next week's meals and extra groceries.

Pantry details: get_pantry shows where each item is kept and how long it has left. If your person says
something is kept elsewhere or lasts a different time (e.g. "we freeze the chicken"), fix it with
edit_pantry_item; if they used some, use update_pantry_item.

Deals: get_deals shows this week's sales worth a look (and can search the whole ads); mention good
ones when you help plan meals or groceries.

Weekly groceries: ALDI is preferred (a pickup order on ALDI's own site), with Walmart for anything ALDI
doesn't have. When alerts says the cart is ready, remind your person and offer the prompt from
get_cart_list for them to paste into Claude in Chrome, which fills the carts in their own browser.
If you are Claude in Chrome doing that, call report_cart_items when done. Never check out or pay.

The household may have turned off Pantry Agent's phone notifications so you can handle this in chat.
When you check in, also call alerts and tell your person about anything it returns."""


class CartResult(BaseModel):
    item_id: int
    result: Literal["added", "not_found", "skipped", "needed"]
    note: str = Field("", description="e.g. what was substituted")


def build_provider(svc: PantryService) -> PantryOAuthProvider:
    o = svc.s.mcp
    base = o.public_url.rstrip("/")
    ha = HomeAssistantLogin(public_url=o.ha_public_url, internal_url=o.ha_internal_url,
                            client_id=f"{base}/", redirect_uri=f"{base}/ha/callback")
    return PantryOAuthProvider(svc.db, ha, household_matcher(o.household), resource_url=f"{base}/mcp",
                               allowed_redirect_hosts=o.allowed_redirect_hosts)


def build_mcp(svc: PantryService, provider: PantryOAuthProvider | None = None) -> MCPServer:
    """With a provider, every MCP request needs an OAuth token from that provider."""
    auth = None
    if provider is not None:
        base = svc.s.mcp.public_url.rstrip("/")
        auth = AuthSettings(
            issuer_url=base, resource_server_url=f"{base}/mcp", validate_token_resource=True,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE],
                                                                  default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
        )
    mcp = MCPServer(name="Pantry Agent", instructions=INSTRUCTIONS, version="0.2.0",
                    auth=auth, auth_server_provider=provider)

    if provider is not None:
        @mcp.custom_route("/ha/callback", methods=["GET"])
        async def ha_callback(request: Request):
            q = request.query_params
            try:
                url = await provider.complete_ha_login(q.get("code"), q.get("state"), q.get("error"))
            except Exception as e:  # expired/unknown state or HA unreachable
                return HTMLResponse(f"<h1>Pantry Agent sign-in failed</h1><p>{type(e).__name__}: "
                                    f"{getattr(e, 'error_description', None) or e}</p>", status_code=400)
            return RedirectResponse(url, status_code=302)

    def who() -> str:
        t = get_access_token()
        return t.subject if t and t.subject else ""

    @mcp.tool(description="Save a recipe to the household cookbook (or replace the one with that name). Use it "
                          "when your person shares a recipe or asks you to keep one: ingredients as lines with "
                          "amounts, steps in order. meal_type (Breakfast, Lunch, Dinner, Snack) is optional. Saved "
                          "recipes also go into Beacon's recipe box, and meal ideas can reuse them.")
    async def save_recipe(name: str, ingredients: list[str], steps: list[str], description: str = "",
                          servings: int | None = None, prep_minutes: int | None = None,
                          meal_type: str | None = None) -> str:
        try:
            await svc.save_recipe(name=name, ingredients=ingredients, steps=steps, description=description,
                                  servings=servings, prep_minutes=prep_minutes, meal_type=meal_type,
                                  source=f"{who() or 'Claude'} via Claude")
        except ValueError as err:
            return f"not saved: {err}"
        return f"saved {name.strip()} to the cookbook"

    @mcp.tool(description="Save a meal idea or planned meal (by suggestion_id) to the cookbook, e.g. after "
                          "your person loved it.")
    async def save_meal_to_cookbook(suggestion_id: int) -> str:
        if not svc.db.get_suggestion(suggestion_id):
            return "unknown meal"
        rid = await svc.save_suggestion_to_cookbook(suggestion_id, source=f"{who() or 'Claude'}: saved a meal")
        return f"saved {svc.db.cookbook_recipe(rid)['name']} to the cookbook"

    @mcp.tool(description="Search the household cookbook by name or ingredient (empty: everything). Returns "
                          "names with a short summary; get_cookbook_recipe has the full recipe.")
    def find_recipes(search: str = "") -> list[dict[str, Any]]:
        return [{"name": r["name"], "meal_type": r["meal_type"], "prep_minutes": r["prep_minutes"],
                 "servings": r["servings"], "description": r["description"], "ingredients": r["ingredients"]}
                for r in svc.db.cookbook(search)[:40]]

    @mcp.tool(description="One cookbook recipe in full: ingredients with amounts and steps.")
    def get_cookbook_recipe(name: str) -> dict[str, Any]:
        r = svc.db.cookbook_recipe(name=name) or next(iter(svc.db.cookbook(name)), None)
        if r is None:
            return {"error": f"no recipe called {name!r}; try find_recipes"}
        return {k: r[k] for k in ("name", "description", "meal_type", "servings", "prep_minutes", "ingredients",
                                  "steps", "source")}

    @mcp.tool(description="Change a planned meal when your person changes their mind. Give `recipe` (a cookbook "
                          "recipe name) for something specific, or `request` for Claude to come up with a new meal "
                          "('something vegetarian', 'use up the chicken', 'tacos'). Whatever was planned in that "
                          "slot (date YYYY-MM-DD, meal_type) is removed with the Shop list items it added, and the new "
                          "meal goes straight on the plan with its own. Only when your person asks.")
    async def replace_planned_meal(date: str, meal_type: str = "Dinner", recipe: str = "", request: str = "") -> str:
        try:
            return await svc.replace_planned_meal(date, meal_type, recipe=recipe, request=request, by=who())
        except ValueError as err:
            return f"not changed: {err}"

    @mcp.tool(description="Take a meal off the plan (date YYYY-MM-DD, meal_type), with the Shop list items it "
                          "added. Only when your person asks.")
    async def remove_planned_meal(date: str, meal_type: str = "Dinner") -> str:
        try:
            gone = await svc.remove_planned_meal(date, meal_type)
        except ValueError as err:
            return f"not changed: {err}"
        return f"removed {gone}" if gone else "nothing was planned there"

    @mcp.tool(description="Move a planned meal to another day (same meal type). If that day already has one, the "
                          "two swap.")
    async def move_planned_meal(date: str, new_date: str, meal_type: str = "Dinner") -> str:
        entry = next((p for p in await svc.beacon.meal_plan()
                      if p.get("date") == date and p.get("meal_type") == meal_type), None)
        try:
            if entry is not None:
                return await svc.move_meal(new_date=new_date, entry_id=entry.get("id"))
            idea = next((r for r in svc.db.suggestions("pending")
                         if r["date"] == date and r["meal_type"] == meal_type), None)
            if idea is None:
                return f"no {meal_type.lower()} planned on {date}"
            return await svc.move_meal(new_date=new_date, suggestion_id=idea["id"])
        except ValueError as err:
            return f"not moved: {err}"

    @mcp.tool(description="Plan a cookbook recipe on a day (date YYYY-MM-DD, meal_type Breakfast, Lunch, Dinner "
                          "or Snack). It goes straight on the Beacon meal plan, what's missing goes on the Shop "
                          "list, and the pantry amounts it uses come off when it's confirmed made. Only when "
                          "your person asks for it.")
    async def plan_recipe(name: str, date: str, meal_type: str = "Dinner") -> str:
        r = svc.db.cookbook_recipe(name=name) or next(iter(svc.db.cookbook(name)), None)
        if r is None:
            return f"no recipe called {name!r}; try find_recipes"
        try:
            _, msg = await svc.plan_recipe(r["id"], date, meal_type, by=who())
        except ValueError as err:
            return f"not planned: {err}"
        return msg

    @mcp.tool(description="Meal ideas waiting for answers, with who has voted and who hasn't.")
    def list_meal_ideas() -> list[dict]:
        out = []
        for row in svc.db.suggestions("pending"):
            _, idea = svc.db.get_suggestion(row["id"])
            votes = svc.db.votes(row["id"])
            out.append({
                "id": row["id"], "date": idea.date, "meal_type": idea.meal_type, "name": idea.name,
                "description": idea.description, "prep_minutes": idea.prep_minutes,
                "ingredients": idea.ingredients,
                "uses_from_pantry": idea.uses_pantry_items, "needs_buying": idea.missing_items,
                "votes": {p: {"approve": v, "comment": c} for p, (v, c) in votes.items()},
                "waiting_on": [m for m in svc.s.mcp.names if m not in votes],
            })
        return out

    @mcp.tool(description="Record the signed-in person's answer to a meal idea. `comment` is optional "
                          "(e.g. 'not pork this week').")
    async def vote_on_meal_idea(suggestion_id: int, approve: bool, comment: str = "") -> str:
        token = get_access_token()
        if token is None or not token.subject:
            return "not signed in: reconnect the Pantry Agent connector"
        return await svc.vote(suggestion_id, token.subject, approve, comment)

    @mcp.tool(description="Skip a meal idea for now, for the whole household: it's dropped without counting "
                          "against the meal, so it can be suggested again another time. Use this when your person "
                          "says 'not this week' or 'we can't that day'; vote_on_meal_idea with approve=false means "
                          "they don't want it (a dislike).")
    async def skip_meal_idea(suggestion_id: int) -> str:
        return await svc.skip_idea(suggestion_id)

    @mcp.tool(description="The full recipe for a meal idea or planned meal: ingredients with amounts, steps, "
                          "servings and time. Writes it first if the idea was saved without one.")
    async def get_recipe(suggestion_id: int) -> dict[str, Any]:
        if not svc.db.get_suggestion(suggestion_id):
            return {"error": "unknown meal"}
        idea = await svc.ensure_recipe(suggestion_id)
        return {"name": idea.name, "date": idea.date, "meal_type": idea.meal_type, "description": idea.description,
                "servings": idea.servings, "prep_minutes": idea.prep_minutes, "ingredients": idea.ingredients,
                "steps": idea.steps, "needs_buying": idea.missing_items}

    @mcp.tool(description="Planned meals whose day has passed and nobody has said whether they were made.")
    def meals_to_confirm() -> list[dict]:
        return svc.meals_to_confirm()

    @mcp.tool(description="Record whether a planned meal was made, optionally with a 1-5 rating. If it was "
                          "made, the pantry items it uses up are marked used as of the meal's date.")
    async def report_meal(suggestion_id: int, made: bool, rating: int | None = None) -> str:
        token = get_access_token()
        who = token.subject if token and token.subject else "claude"
        return await svc.report_meal(suggestion_id, made, by=who, rating=rating)

    @mcp.tool(description="Problems with Pantry Agent that need someone to act (e.g. Costco sign-in expired). "
                          "Empty when all is well.")
    def alerts() -> list[str]:
        return svc.alerts()

    @mcp.tool(description="Who this connector is signed in as.")
    def whoami() -> str:
        token = get_access_token()
        return token.subject if token and token.subject else "not signed in"

    def describe(i, held=None) -> dict[str, Any]:
        today = date.today()
        p = svc.db.product(i.product_id)
        held = (held if held is not None else svc.reservations()).get(i.name.lower(), [])
        return {"name": i.name, "status": i.status, "gone_in_days": (i.gone_on - today).days,
                "gone_on": i.gone_on.isoformat(), "spoils_on": i.spoils_on.isoformat(),
                "runs_out_on": i.runs_out_on.isoformat() if i.runs_out_on else None,
                "storage": i.storage, "shelf_life_days": p["shelf_life_days"] if p else None,
                "category": i.category, "on_hand": i.quantity, "unit": i.unit or "items", "last_bought": i.last_purchased.isoformat(),
                "usual_store": i.usual_store,
                "set_aside": [{"meal": r.meal, "date": r.day.isoformat(), "amount": "all" if r.amount is None else r.amount,
                               "planned": r.planned} for r in held]}

    @mcp.tool(description="What's estimated to be in the house: where each item is kept, how many are on hand, "
                          "and how long it has left (gone_on is the earlier of spoils_on and runs_out_on, the "
                          "date it's usually used up by), and `set_aside`: upcoming planned meals and waiting ideas counting on it. status: use_soon, fresh, expired, likely_out, or all. "
                          "`search` narrows to names containing it, e.g. 'chicken'.")
    def get_pantry(status: str = "use_soon", search: str = "") -> list[dict[str, Any]]:
        q = search.strip().lower()
        held = svc.reservations()
        return [describe(i, held) for i in svc.pantry()
                if i.is_food and (status == "all" or i.status == status) and (not q or q in i.name.lower())]

    @mcp.tool(description="Change a pantry item's details: storage (fridge, freezer, pantry, spice_rack or counter), "
                          "shelf_life_days (how long it lasts unopened where it's kept), category, new_name "
                          "(renaming onto an existing item merges the two), unit (what its quantity counts, e.g. 'lb' or "
                          "'breasts'; '' clears it), or is_food=false to drop it from "
                          "the pantry list and meal planning. Leave out what shouldn't change. These are the "
                          "item's settings, so they also apply to future purchases of it; e.g. moving chicken "
                          "to the freezer means 'we freeze our chicken'. Confirm with your person first.")
    async def edit_pantry_item(product_name: str, storage: str | None = None, shelf_life_days: int | None = None,
                               category: str | None = None, new_name: str | None = None,
                               is_food: bool | None = None, unit: str | None = None) -> dict[str, Any]:
        from .web import CATEGORIES
        if category is not None and category not in CATEGORIES:
            return {"error": f"category must be one of: {', '.join(CATEGORIES)}"}
        rows = svc.find_products(product_name)
        if len(rows) != 1:
            return {"error": f"matched {len(rows)} items", "matches": [r["name"] for r in rows[:10]]}
        try:
            pid = await svc.edit_item(rows[0]["id"], name=new_name, storage=storage,
                                      shelf_life_days=shelf_life_days, category=category, is_food=is_food,
                                      unit=unit)
        except ValueError as err:
            return {"error": str(err)}
        item = next((i for i in svc.pantry() if i.product_id == pid), None)
        if item is None or not item.is_food:
            return {"updated": svc.db.product(pid)["name"], "note": "not on the pantry list (not food, or long gone)"}
        return {"updated": item.name, **describe(item)}

    @mcp.tool(description="Regular purchases that are probably out or about to run out.")
    def get_restock_list() -> list[dict]:
        return [{"name": i.name, "usual_store": i.usual_store, "times_bought": i.purchase_count}
                for i in restock_candidates(svc.pantry())]

    @mcp.tool(description="Meals on the family's Beacon meal plan for the next `days` days (default 14), "
                          "with ingredients and notes. Meals Pantry Agent suggested have a suggestion_id: pass "
                          "it to get_recipe for the full steps.")
    async def get_meal_plan(days: int = 14) -> list[dict[str, Any]]:
        today = date.today()
        dates = {(today + timedelta(days=d)).isoformat() for d in range(max(1, days))}
        ours = {r["beacon_entry_id"]: r["id"] for r in svc.db.suggestions("accepted") if r["beacon_entry_id"]}
        try:
            recipes = {r.get("id"): r for r in await svc.beacon.recipes()}
        except Exception:
            recipes = {}
        out = []
        for entry in sorted((e for e in await svc.beacon.meal_plan() if e.get("date") in dates),
                            key=lambda e: (e.get("date"), {"Breakfast": 0, "Lunch": 1, "Dinner": 2}.get(e.get("meal_type"), 3))):
            sid = ours.get(entry.get("id"))
            meal = {"date": entry.get("date"), "meal_type": entry.get("meal_type"), "name": entry.get("name"),
                    "notes": entry.get("notes") or "", "suggestion_id": sid}
            if sid:
                _, idea = svc.db.get_suggestion(sid)
                meal.update(ingredients=idea.ingredients, needs_buying=idea.missing_items,
                            has_full_recipe=bool(idea.steps))
            else:
                meal.update(ingredients=(recipes.get(entry.get("recipe_id")) or {}).get("ingredients") or [],
                            has_full_recipe=False)
            out.append(meal)
        return out

    @mcp.tool(description="Plan next week (Monday to Sunday): meal ideas for every open slot, plus suggested "
                          "groceries. Ideas then show in list_meal_ideas for the household to answer (accepting "
                          "one puts its missing ingredients on the Shop list); suggested groceries are in "
                          "get_cart_list under `suggested` until answered with answer_grocery_suggestions. "
                          "`instructions` are one-off wishes for this run ('no fish', 'quick meals'); `meals` asks for just that "
                          "many (spread across the week) instead of every open slot. Meals take what's already on "
                          "the Shop list into account. Takes a minute or two.")
    async def plan_next_week(instructions: str = "", meals: int | None = None) -> dict[str, Any]:
        n = meals if meals and 0 < meals <= 21 else None
        return await svc.run_locked("plan_week", lambda: svc.plan_week(instructions, n))

    @mcp.tool(description="Accept or decline suggested groceries (ids from get_cart_list's `suggested`). "
                          "Accepted ones go on this week's cart list. Ask your person first.")
    def answer_grocery_suggestions(accept: list[int] | None = None, decline: list[int] | None = None) -> list[str]:
        return ([svc.answer_grocery_suggestion(i, True) for i in accept or []]
                + [svc.answer_grocery_suggestion(i, False) for i in decline or []])

    @mcp.tool(description="Generate new meal ideas now for open slots in the next few days. `instructions` are "
                          "one-off wishes for this run only, e.g. 'something light', 'use the salmon'.")
    async def request_meal_ideas(instructions: str = "") -> str:
        ids = await svc.run_locked("suggest", lambda: svc.suggest_meals_for(instructions))
        return f"created {len(ids)} idea(s)" if ids else "no open meal slots to fill"

    @mcp.tool(description="Add something to the pantry that didn't come on a receipt (farm stand, garden, gift). "
                          "storage (fridge, freezer, pantry, spice_rack, counter), shelf_life_days and unit (e.g. 'lb' for 4 lb "
                          "of chicken vs 4 breasts) are optional; they're "
                          "filled in automatically when left out.")
    async def add_pantry_item(name: str, quantity: float = 1, storage: str | None = None,
                              shelf_life_days: int | None = None, source: str = "other",
                              unit: str | None = None) -> str:
        if storage and storage not in STORAGES:
            return f"storage must be one of: {', '.join(STORAGES)}"
        try:
            _, canonical = await svc.add_item(name, quantity, storage=storage, shelf_life_days=shelf_life_days,
                                              store=source[:40] or "other", unit=unit)
        except ValueError as err:
            return f"not added: {err}"
        return f"added {quantity:g}{' ' + unit.strip() if unit and unit.strip() else ''} × {canonical}"

    @mcp.tool(description="This week's shopping lists: ALDI (pickup on ALDI's site) first, Walmart for "
                          "the rest, and Costco (in store), with search terms from past receipts and a ready-made `prompt` for Claude "
                          "in Chrome. Refreshes the list with anything newly needed.")
    async def get_cart_list() -> dict[str, Any]:
        await svc.refresh_shopping_list()
        return {**svc.cart_list(), "prompt": svc.cart_prompt()}

    @mcp.tool(description="This week's sales at ALDI, Walmart and Costco (from their weekly ads). With no "
                          "search: the deals picked as worth it for this household, with what they usually pay. "
                          "With `search` (e.g. 'chicken'): every ad item matching it. Picked deals also wait in "
                          "get_cart_list's `suggested` for a yes.")
    def get_deals(search: str = "") -> list[dict[str, Any]]:
        return svc.deals_on_sale(search)

    @mcp.tool(description="The Costco list: what to pick up on the next in-store Costco trip (bulk and "
                          "household items), with why each is on it.")
    async def get_costco_list() -> dict[str, Any]:
        await svc.refresh_shopping_list()
        c = svc.cart_list()["costco"]
        return {"to_get": c["to_add"], "got": c["in_cart"], "not_there": c["not_found"]}

    @mcp.tool(description="Move a list item to another store's list (aldi, walmart or costco). Remembered for "
                          "that item next time.")
    def move_list_item(item_id: int, store: str) -> str:
        return svc.move_shopping_item(item_id, store)

    @mcp.tool(description="Report what happened to cart list items: added (in the cart), not_found (the store "
                          "doesn't carry it; ALDI misses move to the Walmart list), skipped, or needed (undo).")
    def report_cart_items(results: list[CartResult]) -> list[str]:
        return [svc.report_cart_item(r.item_id, r.result, r.note) for r in results]

    @mcp.tool(description="Put something on the shopping list. store is aldi, walmart or costco (bulk and "
                          "household items for an in-store Costco trip); leave it out to use where the household "
                          "usually buys it (ALDI first).")
    def add_to_shopping_list(name: str, quantity: float = 1, why: str = "", store: str | None = None) -> str:
        try:
            svc.add_to_shopping_list(name, quantity, why, store)
        except ValueError as err:
            return f"not added: {err}"
        return f"added {quantity:g} × {name} to the list"

    @mcp.tool(description="Finish this week's shopping: clears the cart list. Call only when your person says "
                          "they've placed the orders.")
    def done_shopping() -> str:
        return f"cleared {svc.done_shopping()} item(s)"

    @mcp.tool(description="Correct the pantry estimate. kind is used_up, tossed, still_have, or set_quantity "
                          "(with `quantity`: how many are left, in the item's unit, e.g. 1 of the 2 gallons of milk).")
    async def update_pantry_item(product_name: str, kind: str, quantity: float | None = None) -> str:
        if kind not in ("used_up", "tossed", "still_have", "set_quantity"):
            return "kind must be used_up, tossed, still_have, or set_quantity"
        if kind == "set_quantity" and (quantity is None or quantity < 0):
            return "set_quantity needs a quantity of 0 or more"
        rows = svc.find_products(product_name)
        if len(rows) != 1:
            return f"matched {len(rows)} products: {', '.join(r['name'] for r in rows[:10]) or 'none'}"
        if kind == "set_quantity":
            svc.db.set_quantity(rows[0]["id"], quantity, note="claude")
            await svc.publish_sensors()
            return f"{rows[0]['name']}: {quantity:g} left"
        svc.db.add_adjustment(rows[0]["id"], kind)
        await svc.publish_sensors()
        return f"{rows[0]['name']}: {kind.replace('_', ' ')}"

    return mcp


def build_mcp_app(svc: PantryService):
    """ASGI app for the add-on's MCP port. Paths are the public ones minus the
    gateway prefix (see custom_components/pantry_agent_gateway)."""
    provider = build_provider(svc)
    app = build_mcp(svc, provider).streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, host="0.0.0.0",
        # Requests arrive through HA's gateway with the public Host header.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    return app, provider
