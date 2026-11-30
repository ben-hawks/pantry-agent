"""After a planned meal: 'Did you make it?', and what that does to the pantry."""

import json
from datetime import date, datetime, timedelta

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import ExtractedReceipt, MealIdea, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)


def receipt(names, day, order):
    return ExtractedReceipt(is_purchase=True, store="aldi", order_id=order, purchased_at=day.isoformat(),
                            lines=[ReceiptLine(raw_name=n, quantity=1, unit_price=1.0, total_price=1.0, weight_lb=None)
                                   for n in names], total=1.0, note="")


async def plan_meal(svc, day=YESTERDAY, uses_up=("baby bella mushrooms",)):  # noqa: F811
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms", "Friendly Farms 2% Milk"],
                                            day - timedelta(days=2), f"r{day}"), "x")
    idea = MealIdea(name="Mushroom stroganoff", meal_type="Dinner", date=day.isoformat(), description="d",
                    ingredients=["8 oz mushrooms", "splash of milk"],
                    uses_pantry_items=["baby bella mushrooms", "2% milk"], missing_items=[], uses_up=list(uses_up),
                    prep_minutes=30)
    sid = svc.db.add_suggestion(idea)
    assert await svc.decide(sid, True) == "added to Beacon"
    return sid


def at(day, hh, mm=0):
    return lambda: datetime.combine(day, datetime.min.time()).replace(hour=hh, minute=mm)


def notifications(svc, text):  # noqa: F811
    return [c for c in svc.ha_calls if c[0].startswith("/api/services/notify/") and text in json.dumps(c[1])]


def status(svc, name):  # noqa: F811
    return {i.name: i.status for i in svc.pantry()}.get(name)


async def test_asks_next_morning_once_then_made_marks_only_used_up_items(svc):  # noqa: F811
    sid = await plan_meal(svc)
    svc.now = at(TODAY, 8, 0)  # before 09:07
    await svc.meal_followups()
    assert not notifications(svc, "Did you make")
    svc.now = at(TODAY, 9, 30)
    await svc.meal_followups()
    await svc.meal_followups()
    [ask] = notifications(svc, "Did you make")
    assert "planned for last night" in ask[1]["message"] and "baby bella mushrooms" in ask[1]["message"]
    assert [a["action"] for a in ask[1]["data"]["actions"]] == [f"PANTRY_MADE_{sid}", f"PANTRY_NOTMADE_{sid}"]

    assert status(svc, "baby bella mushrooms") != "likely_out"
    await svc.handle_action(f"PANTRY_MADE_{sid}")
    assert status(svc, "baby bella mushrooms") == "likely_out"  # used up by the meal
    assert status(svc, "2% milk") != "likely_out"  # only partly used: still in the house
    adj = svc.db.query("SELECT at, note FROM adjustments")
    assert [(a["at"], a["note"]) for a in adj] == [(YESTERDAY.isoformat(), f"meal {sid}: Mushroom stroganoff")]

    # Then: "How was it?" and the rating lands.
    [rate] = notifications(svc, "How was Mushroom stroganoff")
    assert [a["title"] for a in rate[1]["data"]["actions"]] == ["Loved it", "It was OK", "Not again"]
    await svc.handle_action(f"PANTRY_RATE5_{sid}")
    row, _ = svc.db.get_suggestion(sid)
    assert (row["made"], row["made_by"], row["rating"]) == (1, "notification", 5)
    # A second answer doesn't double-apply.
    assert await svc.report_meal(sid, True) == "already recorded"
    assert len(svc.db.query("SELECT * FROM adjustments")) == 1


async def test_groceries_bought_after_the_meal_are_not_wiped(svc):  # noqa: F811
    sid = await plan_meal(svc, day=TODAY - timedelta(days=2))
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"], YESTERDAY, "restock"), "y")
    await svc.report_meal(sid, True, by="panel")
    assert status(svc, "baby bella mushrooms") == "fresh"  # yesterday's mushrooms are still there


async def test_not_made_changes_nothing(svc):  # noqa: F811
    sid = await plan_meal(svc)
    await svc.handle_action(f"PANTRY_NOTMADE_{sid}")
    assert svc.db.query("SELECT * FROM adjustments") == []
    assert svc.db.get_suggestion(sid)[0]["made"] == 0
    assert not notifications(svc, "How was")


async def test_no_answer_is_assumed_made_unless_disabled(svc):  # noqa: F811
    sid = await plan_meal(svc)
    svc.now = at(TODAY, 9, 30)
    await svc.meal_followups()  # asks
    svc.now = at(TODAY + timedelta(days=1), 9, 0)  # 23.5 h later: not yet
    await svc.meal_followups()
    assert svc.db.get_suggestion(sid)[0]["made"] is None
    svc.now = at(TODAY + timedelta(days=1), 9, 31)  # 24 h: assume made
    await svc.meal_followups()
    row, _ = svc.db.get_suggestion(sid)
    assert (row["made"], row["made_by"]) == (1, "auto")
    assert status(svc, "baby bella mushrooms") == "likely_out"
    assert not notifications(svc, "How was")  # no rating nag for assumed meals

    # With assume_meal_made_after_hours = 0, only an explicit answer counts.
    sid2 = await plan_meal(svc, day=TODAY - timedelta(days=1), uses_up=())
    svc.s.assume_meal_made_after_hours = 0
    svc.now = at(TODAY + timedelta(days=3), 12)
    await svc.meal_followups()
    assert svc.db.get_suggestion(sid2)[0]["made"] is None


async def test_old_meals_are_not_asked_about(svc):  # noqa: F811
    sid = await plan_meal(svc, day=TODAY - timedelta(days=10))
    await svc.meal_followups()
    assert not notifications(svc, "Did you make")  # too late to ask; quietly assumed
    assert svc.db.get_suggestion(sid)[0]["made_by"] == "auto"


async def test_panel_and_duet_tools(svc):  # noqa: F811
    sid = await plan_meal(svc)
    upcoming = await plan_meal(svc, day=TODAY + timedelta(days=1))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/history")).text
        assert f'action="meals/{sid}/made?next=history"' in page and f'action="meals/{upcoming}/made' not in page
        assert 'id="confirm"' in page  # upcoming meals stay on the Meals tab, not in History

    mcp = build_mcp(svc)
    res = await mcp.call_tool("meals_to_confirm", {})
    [m] = res.structured_content["result"]
    assert (m["id"], m["uses_up"], m["asked"]) == (sid, ["baby bella mushrooms"], False)
    res = await mcp.call_tool("report_meal", {"suggestion_id": sid, "made": True, "rating": 4})
    assert res.structured_content["result"] == "noted: made; marked used: baby bella mushrooms"
    row, _ = svc.db.get_suggestion(sid)
    assert (row["made"], row["rating"], row["made_by"]) == (1, 4, "claude")
    assert not notifications(svc, "How was")  # already rated in chat
    assert (await mcp.call_tool("meals_to_confirm", {})).structured_content["result"] == []


def test_database_migrates_existing_installs(tmp_path):
    import sqlite3

    from pantry_agent.db import Database

    path = tmp_path / "pantry.db"
    con = sqlite3.connect(path)  # a 0.3.x-era table without the new columns
    con.execute("CREATE TABLE meal_suggestions (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, date TEXT NOT NULL, "
                "meal_type TEXT NOT NULL, name TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT "
                "'pending', rating INTEGER, beacon_entry_id TEXT, decided_at TEXT)")
    con.execute("INSERT INTO meal_suggestions (created_at, date, meal_type, name, payload, status) VALUES "
                "('x', '2026-11-01', 'Dinner', 'Tacos', '{}', 'accepted')")
    con.commit()
    con.close()
    db = Database(path)
    [row] = db.meals_awaiting_outcome(before="2026-12-01")
    assert row["name"] == "Tacos" and row["made"] is None and row["followup_sent_at"] is None
