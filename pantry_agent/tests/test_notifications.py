"""ha_notifications: let each person's Claude (e.g. Duet) handle meals instead of phone notifications."""

from datetime import date, timedelta

import pytest

from pantry_agent.mcp_server import build_mcp
from pantry_agent.sources import costco_api

from .test_meal_followups import at, plan_meal
from .test_service import receipt, svc  # noqa: F401  (fixture)

TODAY = date.today()


def sent(svc):  # noqa: F811
    return [c[1]["title"] for c in svc.ha_calls if c[0].startswith("/api/services/notify/")]


async def costco_expires(svc, monkeypatch):  # noqa: F811
    async def expired(*a, **kw):
        raise costco_api.CostcoTokenExpired("Costco rejected the saved sign-in (400)")
    monkeypatch.setattr(costco_api, "fetch_warehouse_receipts", expired)
    svc.s.costco.enabled = True
    assert await svc.ingest_costco() == 0


@pytest.mark.parametrize("mode", ["alerts_only", "off"])
async def test_meals_run_without_phone_notifications(svc, mode):  # noqa: F811
    svc.s.ha_notifications = mode
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "x")
    [idea] = await svc.suggest_meals()
    assert svc.db.get_suggestion(idea)[0]["status"] == "pending"  # still suggested, for Claude to ask about

    sid = await plan_meal(svc)
    svc.now = at(TODAY, 9, 30)
    await svc.meal_followups()
    assert sent(svc) == []
    row, _ = svc.db.get_suggestion(sid)
    assert row["followup_sent_at"] is not None  # the 24 h no-answer clock still starts

    # Answered in chat: no rating notification follows.
    assert (await build_mcp(svc).call_tool("report_meal", {"suggestion_id": sid, "made": True})) \
        .structured_content["result"].startswith("noted: made")
    assert sent(svc) == [] and svc.db.get_suggestion(sid)[0]["rating_asked_at"] is None


async def test_unanswered_meal_still_assumed_made_without_notifications(svc):  # noqa: F811
    svc.s.ha_notifications = "off"
    sid = await plan_meal(svc)
    svc.now = at(TODAY, 9, 30)
    await svc.meal_followups()
    svc.now = at(TODAY + timedelta(days=1), 9, 31)
    await svc.meal_followups()
    assert svc.db.get_suggestion(sid)[0]["made_by"] == "auto"


async def test_alerts_only_still_sends_costco_alert(svc, monkeypatch):  # noqa: F811
    svc.s.ha_notifications = "alerts_only"
    await costco_expires(svc, monkeypatch)
    assert sent(svc) == ["Costco sign-in expired"]


async def test_off_sends_nothing_but_claude_can_see_the_alert(svc, monkeypatch):  # noqa: F811
    svc.s.ha_notifications = "off"
    await costco_expires(svc, monkeypatch)
    assert sent(svc) == []
    [alert] = (await build_mcp(svc).call_tool("alerts", {})).structured_content["result"]
    assert alert.startswith("Costco sign-in expired")


async def test_no_alerts_when_all_is_well(svc):  # noqa: F811
    assert (await build_mcp(svc).call_tool("alerts", {})).structured_content["result"] == []


def test_option_values():
    from pydantic import ValidationError

    from pantry_agent.config import Settings
    assert Settings().ha_notifications == "all"
    assert Settings(ha_notifications="alerts_only").ha_notifications == "alerts_only"
    with pytest.raises(ValidationError):
        Settings(ha_notifications="sometimes")
