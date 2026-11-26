"""Planning next week: meal ideas, accepted meals onto the Shop list, suggested groceries."""

from datetime import date, datetime, timedelta

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.service import PantryService
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


def test_next_week_is_monday_to_sunday():
    wed = date(2026, 11, 25)
    assert PantryService.next_week(wed)[0] == "2026-11-30" and PantryService.next_week(wed)[-1] == "2026-12-06"
    assert PantryService.next_week(date(2026, 11, 30))[0] == "2026-12-07"  # on a Monday: the following week


async def test_plan_week_then_accept(svc):  # noqa: F811
    svc.now = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    week = PantryService.next_week(TODAY)
    result = await svc.plan_week()
    assert result == {"meal_ideas": 1, "grocery_suggestions": 2}  # egg noodles is the meal's, not a suggestion
    assert svc.claude.meal_slots == [f"{d} Dinner" for d in week]  # every open slot next week
    assert "next week" in svc.claude.meal_note
    assert "Mushroom stroganoff" in svc.claude.week_args["meals"]
    titles = [b["title"] for p, b in svc.ha_calls if "/services/notify/" in p]
    assert titles == ["Next week's plan is ready"]  # one summary, not one per idea

    cart = svc.cart_list()
    assert {(s["name"], s["store"]) for s in cart["suggested"]} == {("bananas", "aldi"), ("paper towels", "walmart")}
    assert cart["aldi"]["to_add"] == [] and "bananas" not in svc.cart_prompt()  # not until accepted

    # Accepting the meal puts its missing ingredients on the list right away.
    [idea] = svc.db.suggestions("pending")
    await svc.decide(idea["id"], accept=True)
    [noodles] = svc.cart_list()["aldi"]["to_add"]
    assert noodles["name"] == "egg noodles" and noodles["why"].startswith("for Mushroom stroganoff")

    bananas, towels = sorted(svc.cart_list()["suggested"], key=lambda s: s["name"])
    assert svc.answer_grocery_suggestion(bananas["id"], True) == "bananas: added to the list"
    assert svc.answer_grocery_suggestion(towels["id"], False) == "paper towels: not this time"
    assert svc.answer_grocery_suggestion(towels["id"], True).endswith("not a waiting suggestion")
    cart = svc.cart_list()
    assert {i["name"] for i in cart["aldi"]["to_add"]} == {"egg noodles", "bananas"} and cart["suggested"] == []
    assert "paper towels" not in {r["name"] for r in svc.db.shopping_items()}


async def test_panel_buttons_and_answers(svc):  # noqa: F811
    await svc.plan_week()
    async with panel(svc) as http:
        assert 'data-job="plan_week"' in (await http.get("/")).text
        page = (await http.get("/shop")).text
        assert 'data-job="plan_week"' in page and "Suggested for next week" in page and "Add all" in page
        b = next(s for s in svc.cart_list()["suggested"] if s["name"] == "bananas")
        await http.post(f"/shop/{b['id']}/answer?next=shop", data={"accept": "1"})
        await http.post("/shop/suggestions/accept-all?next=shop")
    assert svc.cart_list()["suggested"] == []
    assert {i["name"] for i in svc.cart_list()["walmart"]["to_add"]} == {"paper towels"}


async def test_duet_sees_meal_plan_with_ingredients_and_plans_week(svc):  # noqa: F811
    svc.beacon_store["beacon_meal_plans"][0].update(id="bm_family", recipe_id="br_leftovers", notes="from Sunday")
    svc.beacon_store["beacon_recipes"] = {"schema_version": 1, "recipes": [
        {"id": "br_leftovers", "name": "Leftovers", "ingredients": ["whatever's in the fridge"]}]}
    mcp = build_mcp(svc)
    out = (await mcp.call_tool("plan_next_week", {})).structured_content
    assert out == {"meal_ideas": 1, "grocery_suggestions": 2}
    [idea] = (await mcp.call_tool("list_meal_ideas", {})).structured_content["result"]
    assert idea["ingredients"] == ["8 oz mushrooms", "egg noodles"]
    await svc.decide(idea["id"], accept=True)
    plan = (await mcp.call_tool("get_meal_plan", {"days": 14})).structured_content["result"]
    family, ours = plan
    assert (family["name"], family["ingredients"], family["notes"], family["suggestion_id"]) == \
        ("Leftovers", ["whatever's in the fridge"], "from Sunday", None)
    assert ours["suggestion_id"] == idea["id"] and ours["ingredients"] == ["8 oz mushrooms", "egg noodles"]
    assert ours["has_full_recipe"] and ours["needs_buying"] == ["egg noodles"]
    sug = (await mcp.call_tool("get_cart_list", {})).structured_content["suggested"]
    res = (await mcp.call_tool("answer_grocery_suggestions",
                               {"accept": [s["id"] for s in sug]})).structured_content["result"]
    assert len(res) == 2 and all(r.endswith("added to the list") for r in res)


async def test_accepting_a_meal_promotes_a_matching_suggestion(svc):  # noqa: F811
    from pantry_agent.models import MealIdea
    item = svc.add_to_shopping_list("egg noodles")
    svc.db.update_shopping_item(item, status="suggested")
    sid = svc.db.add_suggestion(MealIdea(name="Stroganoff", meal_type="Dinner", date=(TODAY + timedelta(days=9)).isoformat(),
                                         description="x", ingredients=[], uses_pantry_items=[],
                                         missing_items=["Egg Noodles"], uses_up=[], prep_minutes=30, servings=2,
                                         steps=["cook"]))
    await svc.decide(sid, accept=True)
    [n] = svc.cart_list()["aldi"]["to_add"]
    assert n["name"] == "egg noodles" and n["why"].startswith("for Stroganoff") and svc.cart_list()["suggested"] == []


async def test_a_failed_recipe_keeps_the_idea(svc):  # noqa: F811
    def boom(**kw):
        raise TimeoutError("slow")
    svc.claude.write_recipe = boom
    [sid] = await svc.suggest_meals()
    _, idea = svc.db.get_suggestion(sid)
    assert idea.name == "Mushroom stroganoff" and idea.steps == [] and idea.missing_items == ["egg noodles"]
