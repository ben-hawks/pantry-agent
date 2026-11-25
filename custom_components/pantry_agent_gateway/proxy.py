"""Forwarding logic for the Pantry Agent gateway. Plain aiohttp, no Home
Assistant imports, so it can be tested on its own.

Public paths on the Home Assistant host -> paths on the add-on's MCP port:

  /api/pantry_agent/<rest>                                -> /<rest>
  /.well-known/oauth-authorization-server/api/pantry_agent -> /.well-known/oauth-authorization-server
  /.well-known/oauth-protected-resource/api/pantry_agent/mcp -> (unchanged)

The add-on does all authentication (OAuth). The gateway only forwards, and it
strips Home Assistant's own cookies and never follows redirects (the OAuth
flow depends on passing them back to the browser).
"""

from __future__ import annotations

from dataclasses import dataclass

from aiohttp import ClientSession, ClientTimeout, web

PREFIX = "/api/pantry_agent"


@dataclass(frozen=True)
class Route:
    public: str           # aiohttp route pattern on the HA server
    internal: str | None  # fixed internal path; None = PREFIX-stripped `path` match


ROUTES = (
    Route(PREFIX, "/"),
    Route(PREFIX + "/{path:.*}", None),
    Route("/.well-known/oauth-authorization-server" + PREFIX, "/.well-known/oauth-authorization-server"),
    Route("/.well-known/oauth-protected-resource" + PREFIX + "/mcp",
          "/.well-known/oauth-protected-resource" + PREFIX + "/mcp"),
)

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "content-length",
}
# Never hand Home Assistant session material to the add-on.
STRIP_REQUEST = HOP_BY_HOP | {"cookie", "x-ha-access"}
MAX_BODY = 4 * 1024 * 1024


def internal_path(route: Route, path: str | None) -> str:
    return route.internal if route.internal is not None else "/" + (path or "")


class Gateway:
    def __init__(self, addon_url: str):
        self.addon_url = addon_url.rstrip("/")
        self._session: ClientSession | None = None

    def _client(self) -> ClientSession:
        if self._session is None or self._session.closed:
            # No total timeout: MCP responses may be long-lived event streams.
            self._session = ClientSession(timeout=ClientTimeout(total=None, sock_connect=10),
                                          auto_decompress=False)
        return self._session

    async def close(self, *_) -> None:
        if self._session is not None:
            await self._session.close()

    async def forward(self, request: web.Request, route: Route, path: str | None = None) -> web.StreamResponse:
        if request.content_length and request.content_length > MAX_BODY:
            return web.Response(status=413, text="request too large")
        body = await request.read()
        headers = {k: v for k, v in request.headers.items() if k.lower() not in STRIP_REQUEST}
        prior = request.headers.get("X-Forwarded-For")
        headers["X-Forwarded-For"] = f"{prior}, {request.remote}" if prior else (request.remote or "")
        headers.setdefault("X-Forwarded-Host", request.host)
        headers.setdefault("X-Forwarded-Proto", request.scheme)
        url = self.addon_url + internal_path(route, path)
        try:
            upstream = await self._client().request(
                request.method, url, params=request.rel_url.query, headers=headers,
                data=body or None, allow_redirects=False)
        except OSError:
            return web.Response(status=502, text="Pantry Agent add-on is not reachable")
        try:
            resp = web.StreamResponse(status=upstream.status, reason=upstream.reason)
            for k, v in upstream.headers.items():
                if k.lower() not in HOP_BY_HOP:
                    resp.headers.add(k, v)
            await resp.prepare(request)
            async for chunk in upstream.content.iter_any():  # streams SSE as it arrives
                await resp.write(chunk)
            await resp.write_eof()
            return resp
        finally:
            upstream.release()
