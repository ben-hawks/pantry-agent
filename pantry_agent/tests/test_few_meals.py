"""Plan a few meals for next week, aware of what's already on the Shop list."""

import asyncio
from datetime import date, datetime

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import MealIdea
from pantry_agent.service import PantryService
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


async def test_a_few_meals_spread_across_the_week(svc):  # noqa: F811
    svc.now = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    week = PantryService.next_week(TODAY)
    await svc.plan_week(meals=3)
    assert svc.claude.meal_slots == [f"{week[i]} Dinner" for i in (1, 3, 5)]  # Tue, Thu, Sat
    await svc.plan_week()  # every open slot (the ones not already holding an idea)
    assert len(svc.claude.meal_slots) == 6


async def test_planning_knows_the_shop_list_and_cards_say_so(svc):  # noqa: F811
    svc.add_to_shopping_list("egg noodles")
    svc.add_to_shopping_list("sour cream")
    done = svc.add_to_shopping_list("bananas")
    svc.report_cart_item(done, "skipped")  # skipped items aren't counted as coming
    await svc.suggest_meals()
    assert svc.claude.on_list == "- egg noodles\n- sour cream"
    sid = svc.db.add_suggestion(MealIdea(
        name="Stroganoff", meal_type="Dinner", date=TODAY.isoformat(), description="x", ingredients=[],
        uses_pantry_items=[], missing_items=["egg noodles", "mushrooms"], uses_up=[], prep_minutes=30, servings=2,
        steps=["cook"]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/")).text
    card = page[page.index(f'id="idea-{sid}"'):]
    assert "Need to buy: mushrooms" in card and "(already on the list: egg noodles)" in card
    await svc.decide(sid, True)
    assert {i["name"] for i in svc.cart_list()["aldi"]["to_add"]} == {"egg noodles", "sour cream", "mushrooms"}


async def test_panel_and_duet_choose_how_many(svc):  # noqa: F811
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/")).text
        assert '<select name="meals"' in page and '<option value="3">3 meals</option>' in page
        await http.post("/run/plan_week?next=", data={"meals": "3", "instructions": ""})
        for _ in range(100):
            await asyncio.sleep(0.01)
            if not svc.jobs:
                break
    assert len(svc.claude.meal_slots) == 3
    for r in svc.db.suggestions("pending"):
        svc.db.decide_suggestion(r["id"], "expired")
    await build_mcp(svc).call_tool("plan_next_week", {"meals": 4})
    assert len(svc.claude.meal_slots) == 4
