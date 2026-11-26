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
    from .mcp_server import build_mcp_app

    opts = svc.s.mcp
    if not (opts.public_url.startswith("https://") and opts.ha_public_url.startswith("https://")):
        log.error("mcp.public_url and mcp.ha_public_url must be https URLs; MCP connector not started")
        return
    app, provider = build_mcp_app(svc)
    svc.oauth = provider  # lets the Pantry panel list/revoke connections
    log.info("MCP connector on :%d, public at %s/mcp", opts.port, opts.public_url.rstrip("/"))
    await uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=opts.port, log_level="warning",
                                        proxy_headers=True, forwarded_allow_ips="*")).serve()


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
        every(svc, "meal follow-ups", 15, svc.meal_followups, initial_delay=90),
        every(svc, "cart reminder", 15, svc.cart_reminder, initial_delay=120),
        every(svc, "deals", 360, svc.deals_job, initial_delay=300),
        daily(svc, "suggest", settings.suggest_at, svc.suggest_meals),
    ]
    if settings.mcp.enabled:
        tasks.append(serve_mcp(svc))
    if settings.costco.enabled:
        tasks.append(daily(svc, "costco", settings.costco.run_at, svc.ingest_costco))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
