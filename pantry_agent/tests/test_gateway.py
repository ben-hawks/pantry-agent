"""The HA gateway (custom_components/pantry_agent_gateway) in front of the real
add-on MCP server, using the same public paths Home Assistant will serve."""

import importlib.util
import socket
import sys
from pathlib import Path

import httpx
import pytest
from aiohttp import web

from .test_oauth import CLAUDE_CB, PUBLIC, mcp_call, register, server, sign_in, token  # noqa: F401
from .test_service import svc  # noqa: F401

_spec = importlib.util.spec_from_file_location(
    "gateway_proxy", Path(__file__).parents[2] / "custom_components/pantry_agent_gateway/proxy.py")
proxy = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = proxy
_spec.loader.exec_module(proxy)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def start_gateway(addon_url: str):
    """Mounts the gateway's routes exactly as the HA integration registers them."""
    gw = proxy.Gateway(addon_url)
    app = web.Application()
    for route in proxy.ROUTES:
        async def handler(request, route=route):
            return await gw.forward(request, route, request.match_info.get("path"))
        app.router.add_route("*", route.public, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return f"http://127.0.0.1:{port}", runner, gw


@pytest.fixture
async def gateway(server):  # noqa: F811
    addon, provider, svc = server
    base, runner, gw = await start_gateway(addon)
    yield base, provider, svc
    await gw.close()
    await runner.cleanup()


def test_path_mapping():
    r = {x.public: x for x in proxy.ROUTES}
    assert proxy.internal_path(r["/api/pantry_agent/{path:.*}"], "mcp") == "/mcp"
    assert proxy.internal_path(r["/api/pantry_agent/{path:.*}"], "ha/callback") == "/ha/callback"
    assert proxy.internal_path(r["/.well-known/oauth-authorization-server/api/pantry_agent"], None) \
        == "/.well-known/oauth-authorization-server"


async def test_full_sign_in_through_gateway(gateway):
    base, provider, svc = gateway
    async with httpx.AsyncClient(base_url=base) as http:
        # Discovery exactly as Claude does it, from the public paths.
        r = await http.post("/api/pantry_agent/mcp", json={})
        assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
        prm = (await http.get("/.well-known/oauth-protected-resource/api/pantry_agent/mcp")).json()
        assert prm["authorization_servers"] == [PUBLIC]
        asm = (await http.get("/.well-known/oauth-authorization-server/api/pantry_agent")).json()
        assert asm["token_endpoint"] == f"{PUBLIC}/token"

    async with httpx.AsyncClient(base_url=base + "/api/pantry_agent") as http:
        client = await register(http)
        q, verifier = await sign_in(http, client, "code-meg")  # redirects pass through unfollowed
        r = await token(http, client, grant_type="authorization_code", code=q["code"][0],
                        redirect_uri=CLAUDE_CB, code_verifier=verifier)
        assert r.status_code == 200, r.text
    assert await mcp_call(base + "/api/pantry_agent", r.json()["access_token"], "whoami", {}) == "Meg"


async def test_gateway_strips_ha_cookies_and_keeps_redirects():
    seen = {}

    async def echo(request):
        seen.update(request.headers)
        if request.path == "/bounce":
            raise web.HTTPFound("https://claude.ai/api/mcp/auth_callback?code=x")
        return web.json_response({"path": request.path, "query": request.query_string})

    up = web.Application()
    up.router.add_route("*", "/{tail:.*}", echo)
    runner = web.AppRunner(up)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    base, gw_runner, gw = await start_gateway(f"http://127.0.0.1:{port}")
    try:
        async with httpx.AsyncClient(base_url=base) as http:
            r = await http.get("/api/pantry_agent/x/y?a=1", headers={
                "Cookie": "ha_session=secret", "Authorization": "Bearer abc"})
            assert r.json() == {"path": "/x/y", "query": "a=1"}
            assert "Cookie" not in seen and seen["Authorization"] == "Bearer abc"
            assert seen["X-Forwarded-For"] == "127.0.0.1"
            r = await http.get("/api/pantry_agent/bounce")
            assert r.status_code == 302 and r.headers["location"].startswith("https://claude.ai/")
        await runner.cleanup()  # add-on down -> clean 502, not a hang
        async with httpx.AsyncClient(base_url=base) as http:
            assert (await http.get("/api/pantry_agent/mcp")).status_code == 502
    finally:
        await gw.close()
        await gw_runner.cleanup()
