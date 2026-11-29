"""One-off instructions for a Suggest meals / Plan next week run."""

import asyncio

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)


async def settle(svc):  # noqa: F811
    for _ in range(100):
        await asyncio.sleep(0.01)
        if not svc.jobs:
            return


async def test_panel_field_reaches_both_runs(svc):  # noqa: F811
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/")).text
        assert 'name="instructions"' in page and 'formaction="run/plan_week?next="' in page
        assert 'formaction="run/suggest?next="' in page
        await http.post("/run/suggest?next=", data={"instructions": "  no fish,   please  "})
        await settle(svc)
        assert svc.claude.meal_note.endswith("For this run only, the household asked: no fish, please")
        await http.post("/run/plan_week?next=", data={"instructions": "quick weeknight meals"})
        await settle(svc)
        assert "For this run only, the household asked: quick weeknight meals" in svc.claude.meal_note
        assert svc.claude.week_args["instructions"] == "quick weeknight meals"
        # The next run without instructions doesn't carry them over.
        svc.db.query("SELECT 1")  # noqa
        for r in svc.db.suggestions("pending"):
            svc.db.decide_suggestion(r["id"], "expired")
        await http.post("/run/suggest?next=")
        await settle(svc)
        assert "asked" not in svc.claude.meal_note


async def test_duet_passes_instructions(svc):  # noqa: F811
    mcp = build_mcp(svc)
    await mcp.call_tool("request_meal_ideas", {"instructions": "something light"})
    assert "household asked: something light" in svc.claude.meal_note
    await mcp.call_tool("plan_next_week", {"instructions": "use the salmon"})
    assert "household asked: use the salmon" in svc.claude.meal_note
    assert svc.claude.week_args["instructions"] == "use the salmon"
