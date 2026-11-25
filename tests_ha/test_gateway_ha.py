"""Load pantry_agent_gateway into a real Home Assistant and check its routes."""

import socket

from aiohttp import web
from homeassistant.setup import async_setup_component


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _upstream(seen):
    async def echo(request):
        seen.append((request.method, request.path, request.headers.get("Authorization"),
                     request.headers.get("Cookie")))
        if request.path == "/mcp" and request.headers.get("Authorization") != "Bearer pantry-token":
            return web.Response(status=401, headers={"WWW-Authenticate": 'Bearer resource_metadata="x"'})
        return web.json_response({"path": request.path})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", echo)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner, f"http://127.0.0.1:{port}"


async def test_gateway_routes_inside_home_assistant(hass, hass_client_no_auth):
    seen = []
    runner, addon = await _upstream(seen)
    try:
        assert await async_setup_component(hass, "http", {})
        assert await async_setup_component(hass, "api", {})
        assert await async_setup_component(hass, "auth", {})
        assert await async_setup_component(hass, "pantry_agent_gateway",
                                           {"pantry_agent_gateway": {"addon_url": addon}})
        await hass.async_block_till_done()
        client = await hass_client_no_auth()

        # A non-HA bearer token reaches the add-on; HA doesn't reject it.
        r = await client.post("/api/pantry_agent/mcp", json={}, headers={"Authorization": "Bearer pantry-token"})
        assert r.status == 200 and (await r.json()) == {"path": "/mcp"}
        # The add-on's 401 (with its OAuth hint) is passed through untouched.
        r = await client.post("/api/pantry_agent/mcp", json={}, headers={"Cookie": "x=1"})
        assert r.status == 401 and "resource_metadata" in r.headers["WWW-Authenticate"]
        assert seen[-1][3] is None  # cookie stripped

        r = await client.get("/.well-known/oauth-authorization-server/api/pantry_agent")
        assert (await r.json()) == {"path": "/.well-known/oauth-authorization-server"}
        r = await client.get("/.well-known/oauth-protected-resource/api/pantry_agent/mcp")
        assert (await r.json()) == {"path": "/.well-known/oauth-protected-resource/api/pantry_agent/mcp"}
        r = await client.get("/api/pantry_agent/ha/callback?code=a&state=b")
        assert (await r.json()) == {"path": "/ha/callback"}

        # Home Assistant's own OAuth metadata at the root is untouched (no clash).
        r = await client.get("/.well-known/oauth-authorization-server")
        assert r.status == 200 and (await r.json())["authorization_endpoint"].endswith("/auth/authorize")

        # Home Assistant's own API still requires HA auth.
        assert (await client.get("/api/states")).status == 401
    finally:
        await runner.cleanup()
