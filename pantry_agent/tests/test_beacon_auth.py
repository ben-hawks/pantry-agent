"""Beacon 1.54+ requires an access token on /beacon-data."""

import httpx
import pytest

from pantry_agent.integrations.beacon import BeaconAuthError, BeaconClient
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)


def beacon(token, accepted="tok123"):
    seen = []

    def handler(req):
        seen.append(req.headers.get("authorization"))
        if req.headers.get("authorization") != f"Bearer {accepted}":
            return httpx.Response(401, json={"error": "unauthorized"})
        return httpx.Response(200, json=[{"date": "2026-11-27", "meal_type": "Dinner", "name": "Tacos"}])
    client = BeaconClient("http://beacon:3000", token=token)
    client._http = httpx.AsyncClient(base_url="http://beacon:3000", headers=client._http.headers,
                                     transport=httpx.MockTransport(handler))
    return client, seen


@pytest.mark.parametrize("pasted", ["tok123", "  tok123 ", "Bearer tok123"])
async def test_token_sent(pasted):
    client, seen = beacon(pasted)
    assert (await client.meal_plan())[0]["name"] == "Tacos"
    assert seen == ["Bearer tok123"] and client.auth_problem is None


async def test_missing_and_wrong_token_explain_themselves():
    client, seen = beacon("")
    with pytest.raises(BeaconAuthError, match="Settings → Devices → Create access token"):
        await client.meal_plan()
    assert seen == [None] and "beacon_token" in client.auth_problem
    client, _ = beacon("old")
    with pytest.raises(BeaconAuthError, match="rejected"):
        await client.filled_slots(["2026-11-27"])


async def test_problem_shows_in_panel_and_alerts_until_fixed(svc):  # noqa: F811
    client, _ = beacon("")
    svc.beacon = client
    with pytest.raises(BeaconAuthError):
        await svc.suggest_meals()
    assert svc.problems()[0].startswith("Beacon needs an access token")
    assert any("Beacon needs an access token" in a for a in svc.alerts())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        assert "need" in (await http.get("/")).text and "Create access token" in (await http.get("/settings")).text
    fixed, _ = beacon("tok123")
    svc.beacon = fixed
    await svc.beacon.meal_plan()
    assert svc.problems() == []
