"""Entry point: web panel + scheduled jobs + HA notification-action listener."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import uvicorn

from .config import load_settings
from .service import PantryService
from .web import create_app

log = logging.getLogger("pantry_agent")


def seconds_until(hhmm: str) -> float:
    now = datetime.now()
    h, m = map(int, hhmm.split(":"))
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


async def every(svc: PantryService, name: str, minutes: float, fn, initial_delay: float = 0) -> None:
    await asyncio.sleep(initial_delay)
    while True:
        try:
            await svc.run_locked(name, fn)
        except Exception:
            log.exception("job %s failed", name)
        await asyncio.sleep(minutes * 60)


async def daily(svc: PantryService, name: str, hhmm: str, fn) -> None:
    while True:
        await asyncio.sleep(seconds_until(hhmm))
        try:
            await svc.run_locked(name, fn)
        except Exception:
            log.exception("job %s failed", name)


async def serve_mcp(svc: PantryService) -> None:
    from mcp.server.transport_security import TransportSecuritySettings

    from .mcp_server import build_mcp

    opts = svc.s.mcp
    if len(opts.path_token) < 24:
        log.error("mcp.path_token must be at least 24 random characters; MCP connector not started")
        return
    path = f"/{opts.path_token}/mcp"
    # Reached through the household's own HTTPS tunnel/proxy, so the public
    # Host header won't be localhost; the secret path is the access check.
    app = build_mcp(svc).streamable_http_app(
        streamable_http_path=path, stateless_http=True, host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    log.info("MCP connector listening on :%d/<token>/mcp", opts.port)
    await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=opts.port, log_level="warning")).serve()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    svc = PantryService(settings)
    server = uvicorn.Server(uvicorn.Config(create_app(svc), host="0.0.0.0", port=8099, log_level="warning"))

    tasks = [
        server.serve(),
        svc.ha.listen_actions(svc.handle_action),
        every(svc, "email", settings.email_poll_minutes, svc.ingest_email, initial_delay=10),
        every(svc, "scans", 1, svc.ingest_scans, initial_delay=5),
        every(svc, "sensors", 30, svc.publish_sensors, initial_delay=60),
        daily(svc, "suggest", settings.suggest_at, svc.suggest_meals),
    ]
    if settings.mcp.enabled:
        tasks.append(serve_mcp(svc))
    if settings.costco.enabled:
        tasks.append(daily(svc, "costco", settings.costco.run_at, svc.ingest_costco_web))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
