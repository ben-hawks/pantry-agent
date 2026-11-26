"""Changing your mind: replace, remove or move a planned meal (Duet's tools)."""

from datetime import date, timedelta

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import MealIdea, RecipeFit

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
DAY = (TODAY + timedelta(days=2)).isoformat()


def planned(svc, name="Pizza night", day=DAY, needs=("pizza sauce",)):  # noqa: F811
    return MealIdea(name=name, meal_type="Dinner", date=day, description="x", ingredients=["dough"],
                    uses_pantry_items=[], missing_items=list(needs), uses_up=[], prep_minutes=40, servings=3,
                    steps=["bake"])


async def plan(svc, idea):  # noqa: F811
    sid = svc.db.add_suggestion(idea)
    await svc.decide(sid, True)
    return sid


async def call(mcp, tool, args):
    return (await mcp.call_tool(tool, args)).structured_content["result"]


async def test_replace_with_a_cookbook_recipe(svc):  # noqa: F811
    sid = await plan(svc, planned(svc))
    assert {i["name"] for i in svc.cart_list()["aldi"]["to_add"]} == {"pizza sauce"}
    await svc.save_recipe(name="Taco night", ingredients=["1 lb ground beef", "8 tortillas"], steps=["Cook."])
    svc.claude.fit_recipe = lambda **kw: RecipeFit(uses_pantry_items=[], missing_items=["tortillas"], uses_up=[],
                                                   uses_some=[])
    msg = await call(build_mcp(svc), "replace_planned_meal", {"date": DAY, "recipe": "taco"})
    assert msg.startswith("Taco night is on the plan for dinner") and "(instead of Pizza night)" in msg
    names = [p["name"] for p in svc.beacon_store["beacon_meal_plans"] if p["date"] == DAY and p["meal_type"] == "Dinner"]
    assert names == ["Taco night"]
    assert {i["name"] for i in svc.cart_list()["aldi"]["to_add"]} == {"tortillas"}  # pizza sauce taken back off
    assert svc.db.get_suggestion(sid)[0]["status"] == "expired"  # not 'rejected': no dislike learned


async def test_replace_with_a_request(svc):  # noqa: F811
    await plan(svc, planned(svc))
    msg = await call(build_mcp(svc), "replace_planned_meal", {"date": DAY, "request": "something with mushrooms"})
    assert msg.startswith("Mushroom stroganoff is on the plan for dinner") and "egg noodles" in msg
    assert "something with mushrooms" in svc.claude.meal_note and "instead of Pizza night" in svc.claude.meal_note
    assert svc.claude.meal_slots == [f"{DAY} Dinner"]
    names = [p["name"] for p in svc.beacon_store["beacon_meal_plans"] if p["date"] == DAY]
    assert names == ["Mushroom stroganoff"]


async def test_replace_a_lunch_even_if_only_dinners_are_planned(svc):  # noqa: F811
    msg = await call(build_mcp(svc), "replace_planned_meal",
                     {"date": DAY, "meal_type": "Lunch", "request": "a quick lunch"})
    assert "for lunch" in msg and "instead of" not in msg  # nothing was there: just planned


async def test_bad_requests(svc):  # noqa: F811
    mcp = build_mcp(svc)
    assert (await call(mcp, "replace_planned_meal", {"date": DAY})).startswith("not changed: say which")
    assert "no cookbook recipe" in await call(mcp, "replace_planned_meal", {"date": DAY, "recipe": "unicorn"})
    assert "YYYY-MM-DD" in await call(mcp, "remove_planned_meal", {"date": "friday"})


async def test_remove_and_move(svc):  # noqa: F811
    mcp = build_mcp(svc)
    await plan(svc, planned(svc))
    later = (TODAY + timedelta(days=5)).isoformat()
    assert (await call(mcp, "move_planned_meal", {"date": DAY, "new_date": later})).startswith("Pizza night moved to")
    assert [p["date"] for p in svc.beacon_store["beacon_meal_plans"] if p["name"] == "Pizza night"] == [later]
    assert await call(mcp, "move_planned_meal", {"date": DAY, "new_date": later}) == f"no dinner planned on {DAY}"
    assert await call(mcp, "remove_planned_meal", {"date": later}) == "removed Pizza night"
    assert not [p for p in svc.beacon_store["beacon_meal_plans"] if p["name"] == "Pizza night"]
    assert svc.cart_list()["aldi"]["to_add"] == []
    assert await call(mcp, "remove_planned_meal", {"date": later}) == "nothing was planned there"
    # A waiting idea in the slot can be removed too.
    svc.db.add_suggestion(planned(svc, "Soup", day=DAY))
    assert await call(mcp, "remove_planned_meal", {"date": DAY}) == "removed Soup"
    assert svc.db.suggestions("pending") == []
