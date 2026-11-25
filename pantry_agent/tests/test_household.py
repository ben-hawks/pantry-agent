"""Two people (each through their own Claude / Claude Duet) coordinating on a meal."""


from pantry_agent.mcp_server import build_mcp

from .test_service import receipt, svc  # noqa: F401  (fixture)


async def _setup(svc):
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "x")
    [sid] = await svc.suggest_meals()
    return sid


def _result(r):
    """MCPServer.call_tool returns a CallToolResult; tools' return values are in structured_content."""
    assert not r.is_error, r.content
    return r.structured_content["result"]


async def test_all_must_agree(svc):
    sid = await _setup(svc)
    assert await svc.vote(sid, "ben", True) == "recorded; waiting on Meg"
    assert not [p for p in svc.beacon_store["beacon_meal_plans"] if p["meal_type"] == "Dinner"]
    assert await svc.vote(sid, "Meg", True) == "added to Beacon"
    assert [p for p in svc.beacon_store["beacon_meal_plans"] if p["meal_type"] == "Dinner"]


async def test_mcp_vote_requires_sign_in(svc):
    """Without an OAuth token there is no person, so the tool refuses (the full
    signed-in flow is covered in test_oauth.py)."""
    sid = await _setup(svc)
    mcp = build_mcp(svc)
    [idea] = _result(await mcp.call_tool("list_meal_ideas", {}))
    assert idea["id"] == sid and idea["waiting_on"] == ["Ben", "Meg"]
    msg = _result(await mcp.call_tool("vote_on_meal_idea", {"suggestion_id": sid, "approve": True}))
    assert msg.startswith("not signed in")
    assert svc.db.votes(sid) == {}


async def test_any_decline_drops_it(svc):
    sid = await _setup(svc)
    assert await svc.vote(sid, "Ben", True) == "recorded; waiting on Meg"
    assert await svc.vote(sid, "Meg", False, "not mushrooms again") == "rejected"
    assert svc.db.votes(sid)["Meg"] == (False, "not mushrooms again")


async def test_any_rule_and_unknown_person(svc):
    svc.s.mcp.approval = "any"
    sid = await _setup(svc)
    assert (await svc.vote(sid, "Grandma", True)).startswith("unknown person")
    assert await svc.vote(sid, "Meg", True) == "added to Beacon"


async def test_pantry_correction_tool(svc):
    await _setup(svc)
    mcp = build_mcp(svc)
    out = _result(await mcp.call_tool("update_pantry_item", {"product_name": "mushroom", "kind": "used_up"}))
    assert out == "baby bella mushrooms: used up"
    pantry = _result(await mcp.call_tool("get_pantry", {"status": "likely_out"}))
    assert [p["name"] for p in pantry] == ["baby bella mushrooms"]
