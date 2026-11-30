"""Did you make it?: reachable, changeable, and reversible."""

from datetime import date, datetime, timedelta

import httpx

from pantry_agent.models import MealIdea, PantryUse
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


def d(n):
    return (TODAY + timedelta(days=n)).isoformat()


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


async def setup(svc, day=-1):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    await svc.add_item("ground beef", 3, unit="lb", purchased_at=d(-3))
    await svc.add_item("broccoli", 1, purchased_at=d(-3))
    sid = svc.db.add_suggestion(MealIdea(
        name="Beef and broccoli", meal_type="Dinner", date=d(day), description="x", ingredients=[], uses_pantry_items=[],
        missing_items=[], uses_up=["broccoli"], uses_some=[PantryUse(item="ground beef", amount=1)], prep_minutes=25,
        servings=3, steps=["cook"]))
    await svc.decide(sid, True)
    return sid


def stock(svc):  # noqa: F811
    return {i.name: (i.quantity, i.status) for i in svc.pantry()}


async def test_changing_the_answer_undoes_the_pantry_changes(svc):  # noqa: F811
    sid = await setup(svc)
    await svc.report_meal(sid, True, by="auto")  # assumed made
    assert stock(svc)["ground beef"] == (2, "fresh") and stock(svc)["broccoli"][1] == "likely_out"
    assert (await svc.report_meal(sid, False, by="panel")).startswith("changed: noted: not made")
    assert stock(svc)["ground beef"] == (3, "fresh") and stock(svc)["broccoli"][1] == "fresh"
    assert (await svc.report_meal(sid, True, by="panel")).startswith("changed: noted: made")
    assert stock(svc)["ground beef"] == (2, "fresh")
    assert await svc.report_meal(sid, True, by="panel") == "already recorded"
    assert await svc.reset_meal(sid) == "reset: not answered yet"
    assert stock(svc)["ground beef"] == (3, "fresh") and svc.db.get_suggestion(sid)[0]["made"] is None
    # Reset doesn't re-send the follow-up notification.
    assert svc.db.get_suggestion(sid)[0]["followup_sent_at"]


async def test_buttons_everywhere(svc):  # noqa: F811
    sid = await setup(svc)
    async with panel(svc) as http:
        meals = (await http.get("/")).text
        assert "Did you make these?" in meals and f'action="meals/{sid}/made?next="' in meals
        recipe = (await http.get(f"/recipes/{sid}")).text
        assert f'action="../meals/{sid}/made?next=recipe"' in recipe
        r = await http.post(f"/meals/{sid}/made?next=recipe", data={"made": "1"})
        assert r.headers["location"] == f"/recipes/{sid}"
        hist = (await http.get("/history")).text
        assert "✓ Made it" in hist and f'formaction="meals/{sid}/reset?next=history"' in hist
        assert "Did you make these?" not in (await http.get("/")).text
        await http.post(f"/meals/{sid}/reset?next=history")
    assert svc.db.get_suggestion(sid)[0]["made"] is None


async def test_tonights_dinner_can_be_confirmed_tonight(svc):  # noqa: F811
    sid = await setup(svc, day=0)
    assert [r["id"] for r in svc.db.meals_awaiting_outcome(before="", through=TODAY.isoformat())] == [sid]
    async with panel(svc) as http:
        assert "Did you make it?" in (await http.get(f"/recipes/{sid}")).text
        assert f"meals/{sid}/made" in (await http.get("/history")).text
        meals = (await http.get("/")).text
    # On the Meals tab, today's dinner only asks after 5pm.
    assert ("Did you make these?" in meals) == (datetime.now().hour >= 17)
