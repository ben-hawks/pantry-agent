"""Home Assistant: notifications, state sensors, and notification-action events.

Inside the add-on, HA Core is at http://supervisor/core with SUPERVISOR_TOKEN
(needs `homeassistant_api: true`). For local development set HA_URL and
HA_TOKEN (a long-lived access token).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable

import httpx
import websockets

log = logging.getLogger(__name__)

ACTION_PREFIX = "PANTRY_"  # PANTRY_ACCEPT_<id> / PANTRY_REJECT_<id>


class HomeAssistant:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._http = httpx.AsyncClient(base_url=self.base_url + "/api", timeout=15,
                                       headers={"Authorization": f"Bearer {token}"})

    async def notify(self, service: str, title: str, message: str,
                     actions: list[dict[str, str]] | None = None, tag: str | None = None) -> None:
        data: dict[str, Any] = {"title": title, "message": message}
        extra: dict[str, Any] = {}
        if actions:
            extra["actions"] = actions
        if tag:
            extra["tag"] = tag
        if extra:
            data["data"] = extra
        r = await self._http.post(f"/services/notify/{service}", json=data)
        r.raise_for_status()

    async def set_state(self, entity_id: str, state: str | int | float, attributes: dict[str, Any]) -> None:
        """Publish a sensor (not persisted across HA restarts; we republish periodically)."""
        r = await self._http.post(f"/states/{entity_id}", json={"state": str(state), "attributes": attributes})
        r.raise_for_status()

    async def listen_actions(self, handler: Callable[[str], Awaitable[None]]) -> None:
        """Forever: forward mobile_app_notification_action events for our actions."""
        ws_url = self.base_url.replace("http", "ws", 1) + "/websocket"
        while True:
            try:
                async with websockets.connect(ws_url, max_size=None) as ws:
                    await ws.recv()  # auth_required
                    await ws.send(json.dumps({"type": "auth", "access_token": self.token}))
                    if json.loads(await ws.recv()).get("type") != "auth_ok":
                        raise RuntimeError("Home Assistant websocket auth failed")
                    await ws.send(json.dumps({"id": 1, "type": "subscribe_events",
                                              "event_type": "mobile_app_notification_action"}))
                    async for raw in ws:
                        msg = json.loads(raw)
                        action = msg.get("event", {}).get("data", {}).get("action", "")
                        if msg.get("type") == "event" and action.startswith(ACTION_PREFIX):
                            try:
                                await handler(action)
                            except Exception:
                                log.exception("notification action %s failed", action)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("HA websocket dropped; reconnecting in 30s")
                await asyncio.sleep(30)

    async def aclose(self) -> None:
        await self._http.aclose()
