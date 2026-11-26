"""Dragging meals between days on the week view."""

from datetime import date, timedelta

import httpx

from pantry_agent.models import MealIdea
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


def d(n: int) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


def day(n: int) -> str:
    x = TODAY + timedelta(days=n)
    return x.strftime("%a %b ") + str(x.day)


def idea(name: str, day: str, meal_type: str = "Dinner") -> MealIdea:
    return MealIdea(name=name, meal_type=meal_type, date=day, description="x", ingredients=[], uses_pantry_items=[],
                    missing_items=[], uses_up=[], prep_minutes=20, servings=2, steps=["cook"])


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


async def test_move_an_idea(svc):  # noqa: F811
    sid = svc.db.add_suggestion(idea("Tacos", d(2)))
    async with panel(svc) as http:
        page = (await http.get("/")).text
        assert f'data-sid="{sid}"' in page and f'data-date="{d(4)}"' in page
        r = await http.post("/meals/move", data={"date": d(4), "sid": str(sid)})
    assert r.json() == {"ok": True, "message": f"Tacos moved to {day(4)}"}
    row, moved = svc.db.get_suggestion(sid)
    assert row["date"] == moved.date == d(4)


async def test_idea_cannot_land_on_a_planned_slot(svc):  # noqa: F811
    # The fixture's plan has Lunch tomorrow; accepting an idea there would overwrite it.
    sid = svc.db.add_suggestion(idea("Soup", d(3), "Lunch"))
    async with panel(svc) as http:
        r = await http.post("/meals/move", data={"date": d(1), "sid": str(sid)})
    assert r.status_code == 409 and "already planned" in r.json()["message"]
    assert svc.db.get_suggestion(sid)[0]["date"] == d(3)


async def test_move_planned_meals_and_swap(svc):  # noqa: F811
    a = svc.db.add_suggestion(idea("Pizza", d(1)))
    b = svc.db.add_suggestion(idea("Curry", d(2)))
    for sid in (a, b):
        await svc.decide(sid, accept=True)
    plan = {p["name"]: p for p in svc.beacon_store["beacon_meal_plans"]}
    async with panel(svc) as http:
        assert f'data-entry="{plan["Pizza"]["id"]}"' in (await http.get("/")).text
        # Pizza onto Curry's dinner slot: the two swap days.
        r = await http.post("/meals/move", data={"date": d(2), "entry": plan["Pizza"]["id"]})
        assert r.json()["message"] == f"Pizza moved to {day(2)}, swapped with Curry"
        # A meal someone added in Beacon itself moves too.
        r = await http.post("/meals/move", data={"date": d(5), "entry": ""})
        assert r.status_code == 409
    dates = {p["name"]: p["date"] for p in svc.beacon_store["beacon_meal_plans"]}
    assert dates == {"Leftovers": d(1), "Pizza": d(2), "Curry": d(1)}
    assert svc.db.get_suggestion(a)[0]["date"] == d(2) and svc.db.get_suggestion(b)[1].date == d(1)
    # Dragging the card of an accepted idea (by its suggestion id) moves the Beacon entry.
    assert await svc.move_meal(new_date=d(6), suggestion_id=b) == f"Curry moved to {day(6)}"
    assert {p["name"]: p["date"] for p in svc.beacon_store["beacon_meal_plans"]}["Curry"] == d(6)


async def test_move_a_beacon_only_meal_and_a_vanished_one(svc):  # noqa: F811
    svc.beacon_store["beacon_meal_plans"][0]["id"] = "bm_family"
    assert await svc.move_meal(new_date=d(3), entry_id="bm_family") == f"Leftovers moved to {day(3)}"
    assert svc.beacon_store["beacon_meal_plans"][0]["date"] == d(3)
    async with panel(svc) as http:
        r = await http.post("/meals/move", data={"date": d(4), "entry": "bm_gone"})
        assert r.status_code == 409 and "no longer on the Beacon plan" in r.json()["message"]
        r = await http.post("/meals/move", data={"date": "someday", "entry": "bm_family"})
        assert r.status_code == 409


async def test_two_weeks_monday_to_sunday(svc):  # noqa: F811
    monday = TODAY - timedelta(days=TODAY.weekday())
    sid = svc.db.add_suggestion(idea("Next-week tacos", (monday + timedelta(days=10)).isoformat()))
    async with panel(svc) as http:
        page = (await http.get("/")).text
    assert page.count('class="week"') == 2 and "This week" in page and "Next week" in page
    assert f'data-date="{monday.isoformat()}"' in page
    assert f'data-date="{(monday + timedelta(days=13)).isoformat()}"' in page
    assert f'data-date="{(monday + timedelta(days=14)).isoformat()}"' not in page
    assert f'data-sid="{sid}"' in page
    if TODAY.weekday():
        assert f'class="day past" data-date="{monday.isoformat()}"' in page
