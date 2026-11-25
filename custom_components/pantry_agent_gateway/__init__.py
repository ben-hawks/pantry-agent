"""Pantry Agent gateway: publishes the Pantry Agent add-on's MCP connector on
your existing Home Assistant address (e.g. https://ha.example.com/api/pantry_agent/mcp)
so no reverse-proxy or port-forwarding changes are needed.

configuration.yaml:

    pantry_agent_gateway:
      addon_url: http://<repo-hash>-pantry-agent:8100

The views are unauthenticated at the Home Assistant level on purpose: Claude
connects with OAuth tokens issued by the add-on, which validates every request.
"""

from __future__ import annotations

import voluptuous as vol
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .proxy import ROUTES, Gateway, Route

DOMAIN = "pantry_agent_gateway"

CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: vol.Schema({vol.Required("addon_url"): cv.url})},
    extra=vol.ALLOW_EXTRA,
)


def _view(gateway: Gateway, route: Route, index: int) -> HomeAssistantView:
    class GatewayView(HomeAssistantView):
        url = route.public
        name = f"api:{DOMAIN}:{index}"
        requires_auth = False
        cors_allowed = False

        async def _handle(self, request: web.Request, path: str | None = None) -> web.StreamResponse:
            return await gateway.forward(request, route, path)

        # No `options`: Home Assistant registers its own OPTIONS (CORS) handler per view.
        get = post = delete = _handle

    return GatewayView()


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    conf = config.get(DOMAIN)
    if conf is None:
        return True
    gateway = Gateway(conf["addon_url"])
    for i, route in enumerate(ROUTES):
        hass.http.register_view(_view(gateway, route, i))
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, gateway.close)
    return True
