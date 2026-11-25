"""Full connector sign-in: Claude registers, the household member logs in with
Home Assistant, Claude gets a token, and votes count for the signed-in person."""

import asyncio
import base64
import hashlib
import secrets
import socket
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from pantry_agent.config import Person
from pantry_agent.mcp_server import build_mcp_app
from pantry_agent.oauth import HaUser

from .test_service import receipt, svc  # noqa: F401  (fixture)

PUBLIC = "https://ha.example.com/api/pantry_agent"
CLAUDE_CB = "https://claude.ai/api/mcp/auth_callback"


class FakeHaLogin:
    """Stands in for Home Assistant's /auth endpoints. HA codes name the user."""

    def __init__(self, real):
        self.authorize_url = real.authorize_url
        self.revoked = []
        self.users = {"code-ben": HaUser("u1", "Ben Hawks"), "code-meg": HaUser("u2", "Meg"),
                      "code-guest": HaUser("u3", "Guest")}

    async def exchange(self, code):
        return {"access_token": f"ha-at-{code}", "refresh_token": f"ha-rt-{code}"}

    async def identify(self, access_token):
        return self.users[access_token.removeprefix("ha-at-")]

    async def revoke(self, refresh_token):
        self.revoked.append(refresh_token)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def server(svc):  # noqa: F811
    svc.s.mcp.public_url = PUBLIC
    svc.s.mcp.ha_public_url = "https://ha.example.com"
    svc.s.mcp.household = [Person(name="Ben"), Person(name="Meg", ha_user="u2")]
    app, provider = build_mcp_app(svc)
    provider.ha = FakeHaLogin(provider.ha)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    yield f"http://127.0.0.1:{port}", provider, svc
    srv.should_exit = True
    await task


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def sign_in(http: httpx.AsyncClient, client: dict, ha_code: str):
    """Browser leg: /authorize -> HA login -> /ha/callback -> back to Claude."""
    verifier, challenge = pkce()
    r = await http.get("/authorize", params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": CLAUDE_CB,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "claude-state",
        "resource": f"{PUBLIC}/mcp", "scope": "pantry"})
    assert r.status_code == 302, r.text
    ha = urlparse(r.headers["location"])
    assert f"{ha.scheme}://{ha.netloc}{ha.path}" == "https://ha.example.com/auth/authorize"
    q = parse_qs(ha.query)
    assert q["client_id"] == [f"{PUBLIC}/"] and q["redirect_uri"] == [f"{PUBLIC}/ha/callback"]
    r = await http.get("/ha/callback", params={"code": ha_code, "state": q["state"][0]})
    assert r.status_code == 302, r.text
    back = urlparse(r.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == CLAUDE_CB
    return parse_qs(back.query), verifier


async def register(http):
    r = await http.post("/register", json={"redirect_uris": [CLAUDE_CB], "client_name": "Claude",
                                           "token_endpoint_auth_method": "client_secret_post"})
    assert r.status_code == 201, r.text
    return r.json()


async def token(http, client, **data):
    r = await http.post("/token", data={"client_id": client["client_id"],
                                        "client_secret": client["client_secret"], **data})
    return r


async def mcp_call(base, access_token, tool, args):
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {access_token}"}) as h:
        async with streamable_http_client(f"{base}/mcp", http_client=h) as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                res = await s.call_tool(tool, args)
                assert not res.is_error, res.content
                return res.structured_content["result"]


async def test_discovery_and_unauthenticated(server):
    base, _, _ = server
    async with httpx.AsyncClient(base_url=base) as http:
        r = await http.post("/mcp", json={})
        assert r.status_code == 401
        assert (f'resource_metadata="https://ha.example.com/.well-known/oauth-protected-resource/api/pantry_agent/mcp"'
                in r.headers["www-authenticate"])
        prm = (await http.get("/.well-known/oauth-protected-resource/api/pantry_agent/mcp")).json()
        assert prm["resource"] == f"{PUBLIC}/mcp" and prm["authorization_servers"] == [PUBLIC]
        asm = (await http.get("/.well-known/oauth-authorization-server")).json()
        assert asm["issuer"] == PUBLIC
        assert asm["authorization_endpoint"] == f"{PUBLIC}/authorize"
        assert asm["registration_endpoint"] == f"{PUBLIC}/register"


async def test_registration_rejects_foreign_redirects(server):
    base, _, _ = server
    async with httpx.AsyncClient(base_url=base) as http:
        r = await http.post("/register", json={"redirect_uris": ["https://evil.example/cb"]})
        assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"


async def test_two_people_sign_in_and_agree_on_a_meal(server):
    base, provider, svc = server
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "x")
    [sid] = await svc.suggest_meals()

    async with httpx.AsyncClient(base_url=base) as http:
        tokens = {}
        for who in ("ben", "meg"):
            client = await register(http)
            q, verifier = await sign_in(http, client, f"code-{who}")
            assert q["state"] == ["claude-state"]
            r = await token(http, client, grant_type="authorization_code", code=q["code"][0],
                            redirect_uri=CLAUDE_CB, code_verifier=verifier, resource=f"{PUBLIC}/mcp")
            assert r.status_code == 200, r.text
            tokens[who] = (client, r.json())
            # The authorization code works once.
            again = await token(http, client, grant_type="authorization_code", code=q["code"][0],
                                redirect_uri=CLAUDE_CB, code_verifier=verifier)
            assert again.status_code == 400

    # Home Assistant tokens are thrown away right after identifying the user.
    assert provider.ha.revoked == ["ha-rt-code-ben", "ha-rt-code-meg"]

    ben_at, meg_at = tokens["ben"][1]["access_token"], tokens["meg"][1]["access_token"]
    assert await mcp_call(base, ben_at, "whoami", {}) == "Ben"  # matched by display-name first word
    assert await mcp_call(base, meg_at, "whoami", {}) == "Meg"  # matched by HA user id

    ideas = await mcp_call(base, ben_at, "list_meal_ideas", {})
    assert ideas[0]["waiting_on"] == ["Ben", "Meg"]
    assert await mcp_call(base, ben_at, "vote_on_meal_idea", {"suggestion_id": sid, "approve": True}) \
        == "recorded; waiting on Meg"
    assert await mcp_call(base, meg_at, "vote_on_meal_idea", {"suggestion_id": sid, "approve": True}) \
        == "added to Beacon"

    # Panel shows both connections; disconnecting Meg kills her token.
    assert {c["person"] for c in provider.connections()} == {"Ben", "Meg"}
    provider.disconnect(tokens["meg"][0]["client_id"], "Meg")
    async with httpx.AsyncClient(base_url=base) as http:
        r = await http.post("/mcp", json={}, headers={"Authorization": f"Bearer {meg_at}"})
        assert r.status_code == 401


async def test_refresh_rotates_tokens(server):
    base, _, _ = server
    async with httpx.AsyncClient(base_url=base) as http:
        client = await register(http)
        q, verifier = await sign_in(http, client, "code-ben")
        first = (await token(http, client, grant_type="authorization_code", code=q["code"][0],
                             redirect_uri=CLAUDE_CB, code_verifier=verifier)).json()
        r = await token(http, client, grant_type="refresh_token", refresh_token=first["refresh_token"])
        assert r.status_code == 200, r.text
        second = r.json()
        assert second["access_token"] != first["access_token"]
        # The old refresh token and old access token are both dead.
        assert (await token(http, client, grant_type="refresh_token",
                            refresh_token=first["refresh_token"])).status_code == 400
        assert (await http.post("/mcp", json={}, headers={
            "Authorization": f"Bearer {first['access_token']}"})).status_code == 401
    assert await mcp_call(base, second["access_token"], "whoami", {}) == "Ben"


async def test_non_household_ha_user_is_denied(server):
    base, provider, _ = server
    async with httpx.AsyncClient(base_url=base) as http:
        client = await register(http)
        q, _ = await sign_in(http, client, "code-guest")
        assert q["error"] == ["access_denied"] and "code" not in q
    assert provider.ha.revoked == ["ha-rt-code-guest"]


async def test_callback_with_unknown_state(server):
    base, _, _ = server
    async with httpx.AsyncClient(base_url=base) as http:
        r = await http.get("/ha/callback", params={"code": "code-ben", "state": "forged"})
        assert r.status_code == 400 and "sign-in failed" in r.text


async def test_panel_lists_and_disconnects(server):
    from pantry_agent.web import create_app

    base, provider, svc = server
    svc.oauth = provider
    async with httpx.AsyncClient(base_url=base) as http:
        client = await register(http)
        q, verifier = await sign_in(http, client, "code-ben")
        at = (await token(http, client, grant_type="authorization_code", code=q["code"][0],
                          redirect_uri=CLAUDE_CB, code_verifier=verifier)).json()["access_token"]
    panel = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://panel")
    async with panel:
        html = (await panel.get("/settings")).text
        assert "<h2>Claude</h2>" in html and "<b>Ben</b>" in html and "Disconnect" in html
        r = await panel.post("/connections/disconnect", data={"client_id": client["client_id"], "person": "Ben"})
        assert r.status_code == 303
        assert "Nobody connected yet" in (await panel.get("/settings")).text
    async with httpx.AsyncClient(base_url=base) as http:
        assert (await http.post("/mcp", json={}, headers={"Authorization": f"Bearer {at}"})).status_code == 401
