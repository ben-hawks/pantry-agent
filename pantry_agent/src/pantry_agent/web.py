"""Pantry panel, served through Home Assistant ingress (sidebar: Pantry).

All links are relative because ingress mounts the app under a random prefix.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import date, datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .service import PantryService

log = logging.getLogger(__name__)
e = html.escape

CSS = """
:root{--bg:#fafaf9;--fg:#1c1917;--muted:#78716c;--card:#fff;--line:#e7e5e4;--accent:#15803d;--warn:#b45309;--bad:#b91c1c}
@media (prefers-color-scheme:dark){:root{--bg:#1c1917;--fg:#f5f5f4;--muted:#a8a29e;--card:#292524;--line:#44403c;--accent:#4ade80;--warn:#fbbf24;--bad:#f87171}}
*{box-sizing:border-box}body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}
main{max-width:960px;margin:0 auto}h1{font-size:22px;margin:4px 0 16px}h2{font-size:17px;margin:24px 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:8px 0}
table{width:100%;border-collapse:collapse}td,th{padding:6px 4px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:500;font-size:13px}.muted{color:var(--muted);font-size:13px}
.use_soon{color:var(--warn)}.expired,.likely_out{color:var(--bad)}.fresh{color:var(--accent)}
button{font:inherit;padding:5px 10px;border-radius:7px;border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}
button.primary{background:var(--accent);color:#fff;border-color:var(--accent)}form{display:inline}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.scroll{overflow-x:auto}
"""


def _background(svc: PantryService, name: str, fn) -> None:
    """Run a job from a panel button; log failures instead of losing them."""
    async def run():
        try:
            await svc.run_locked(name, fn)
        except Exception:
            log.exception("job %s (started from the panel) failed", name)
    asyncio.create_task(run())


def create_app(svc: PantryService) -> FastAPI:
    app = FastAPI(title="Pantry Agent", docs_url=None, redoc_url=None)

    def back(request: Request) -> RedirectResponse:
        """Back to the panel's front page. Under HA ingress the app lives at
        /api/hassio_ingress/<token>/, which HA passes as X-Ingress-Path; a relative
        "./" would resolve against the form's URL (e.g. .../run/) instead."""
        return RedirectResponse(request.headers.get("X-Ingress-Path", "").rstrip("/") + "/", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        items = svc.pantry()
        today = date.today()
        pending = svc.db.suggestions("pending")
        accepted = svc.db.query("SELECT * FROM meal_suggestions WHERE status = 'accepted' ORDER BY date DESC LIMIT 10")
        receipts = svc.db.query("SELECT r.store, r.purchased_at, r.source, COUNT(i.id) AS n FROM receipts r "
                                "LEFT JOIN purchase_items i ON i.receipt_id = r.id GROUP BY r.id "
                                "ORDER BY r.purchased_at DESC LIMIT 8")

        ideas = "".join(
            f"""<div class="card"><b>{e(r['date'])} · {e(r['meal_type'])}: {e(r['name'])}</b>
            <div class="row" style="margin-top:6px">
            <form method="post" action="suggestions/{r['id']}/accept"><button class="primary">Add to Beacon</button></form>
            <form method="post" action="suggestions/{r['id']}/reject"><button>Not this</button></form></div></div>"""
            for r in pending) or '<p class="muted">No ideas waiting.</p>'

        rate = "".join(
            f"""<tr><td>{e(r['date'])}</td><td>{e(r['name'])}</td><td>
            <form method="post" action="suggestions/{r['id']}/rate" class="row">
            {''.join(f'<button name="rating" value="{n}" {"class=primary" if r["rating"] == n else ""}>{n}</button>' for n in range(1, 6))}
            </form></td></tr>""" for r in accepted)

        rows = "".join(
            f"""<tr><td>{e(i.name)}</td><td class="{i.status}">{i.status.replace('_', ' ')}</td>
            <td>{(i.gone_on - today).days:+d}d</td><td class="muted">{e(i.storage)} · {e(i.usual_store)} · ×{i.purchase_count}</td>
            <td class="row">
            <form method="post" action="products/{i.product_id}/adjust"><button name="kind" value="used_up">Used up</button></form>
            <form method="post" action="products/{i.product_id}/adjust"><button name="kind" value="still_have">Still have</button></form>
            </td></tr>""" for i in items if i.is_food)

        conns = svc.oauth.connections() if svc.oauth else []
        connected = "".join(
            f"""<tr><td>{e(c['person'])}</td><td>{e(c['client_name'])}</td>
            <td class="muted">since {datetime.fromtimestamp(c['since']).strftime('%b %d')}</td><td>
            <form method="post" action="connections/disconnect"><input type="hidden" name="client_id" value="{e(c['client_id'])}">
            <input type="hidden" name="person" value="{e(c['person'])}"><button>Disconnect</button></form></td></tr>"""
            for c in conns)
        if not svc.oauth:
            connected_html = '<p class="muted">Claude connector is off (mcp.enabled).</p>'
        else:
            connected_html = (f'<div class="card scroll"><table>{connected}</table></div>' if conns else
                              f'<p class="muted">Nobody connected yet. In Claude, add a custom connector: '
                              f'{e(svc.s.mcp.public_url.rstrip("/"))}/mcp</p>')

        recent = "".join(f"<li>{e(r['purchased_at'])} · {e(r['store'])} · {r['n']} items "
                         f"<span class='muted'>({e(r['source'])})</span></li>" for r in receipts)

        return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Pantry</title><style>{CSS}</style></head><body><main>
        <h1>Pantry</h1>
        <div class="row">
          <form method="post" action="run/suggest"><button class="primary">Suggest meals now</button></form>
          <form method="post" action="run/email"><button>Check email</button></form>
          <form method="post" action="run/costco"><button>Check costco.com</button></form>
          <a href="costco-debug" class="muted">Costco diagnostics</a>
        </div>
        <h2>Meal ideas</h2>{ideas}
        <h2>Scan a receipt</h2>
        <div class="card"><form method="post" action="receipts" enctype="multipart/form-data" class="row">
          <input type="file" name="file" accept="image/*,application/pdf" capture="environment" required>
          <button class="primary">Upload</button></form>
          <p class="muted">Photo or PDF of any store receipt. Files dropped in {e(svc.s.receipts_dir)} are read too.</p></div>
        <h2>In the house (estimated)</h2>
        <div class="card scroll"><table><tr><th>Item</th><th>Status</th><th>Gone in</th><th>Kept · store · bought</th><th></th></tr>
        {rows or '<tr><td colspan=5 class="muted">No purchases yet.</td></tr>'}</table></div>
        <h2>How were these?</h2><div class="card scroll"><table>{rate or '<tr><td class="muted">Rate accepted meals here to teach it what you like.</td></tr>'}</table></div>
        <h2>Connected Claude apps</h2>{connected_html}
        <h2>Recent receipts</h2><ul>{recent or '<li class="muted">None yet.</li>'}</ul>
        </main></body></html>"""

    @app.post("/suggestions/{sid}/accept")
    async def accept(request: Request, sid: int):
        await svc.decide(sid, True)
        return back(request)

    @app.post("/suggestions/{sid}/reject")
    async def reject(request: Request, sid: int):
        await svc.decide(sid, False)
        return back(request)

    @app.post("/suggestions/{sid}/rate")
    async def rate(request: Request, sid: int, rating: int = Form(...)):
        svc.db.rate_suggestion(sid, max(1, min(5, rating)))
        return back(request)

    @app.post("/products/{pid}/adjust")
    async def adjust(request: Request, pid: int, kind: str = Form(...)):
        if kind in ("used_up", "tossed", "still_have"):
            svc.db.add_adjustment(pid, kind)
            await svc.publish_sensors()
        return back(request)

    @app.post("/connections/disconnect")
    async def disconnect(request: Request, client_id: str = Form(...), person: str = Form(...)):
        if svc.oauth:
            svc.oauth.disconnect(client_id, person)
        return back(request)

    @app.post("/receipts")
    async def upload(request: Request, file: UploadFile = File(...)):
        folder = Path(svc.s.receipts_dir)
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{int(time.time())}-{Path(file.filename or 'receipt.jpg').name}"
        (folder / name).write_bytes(await file.read())
        _background(svc, "scans", svc.ingest_scans)
        return back(request)

    jobs = {"suggest": lambda: svc.suggest_meals(), "email": lambda: svc.ingest_email(),
            "costco": lambda: svc.ingest_costco_web(), "scans": lambda: svc.ingest_scans()}

    @app.post("/run/{job}")
    async def run(request: Request, job: str):
        if job in jobs:
            _background(svc, job, jobs[job])
        return back(request)

    debug_dir = svc.s.data_dir / "costco-debug"

    @app.get("/costco-debug", response_class=HTMLResponse)
    async def costco_debug() -> str:
        f = debug_dir / "latest.json"
        if not f.exists():
            body = '<p class="muted">No Costco failures recorded.</p>'
        else:
            when = datetime.fromtimestamp(f.stat().st_mtime).strftime("%b %d %H:%M")
            body = (f'<p class="muted">Last failure: {when}. Fields, messages and page text are what the '
                    f'scraper saw; typed values, cookies and tokens are never recorded.</p>'
                    f'<div class="card scroll"><pre>{e(f.read_text())}</pre></div>'
                    + ('<h2>Screenshot</h2><img src="costco-debug.png" style="max-width:100%;border:1px solid var(--line)">'
                       if (debug_dir / "latest.png").exists() else ""))
        return (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
                f'content="width=device-width,initial-scale=1"><title>Costco diagnostics</title>'
                f'<style>{CSS}</style></head><body><main><p><a href="./">&larr; Pantry</a></p>'
                f'<h1>Costco diagnostics</h1>{body}</main></body></html>')

    @app.get("/costco-debug.png")
    async def costco_debug_png():
        from fastapi.responses import FileResponse, Response
        f = debug_dir / "latest.png"
        return FileResponse(f, media_type="image/png") if f.exists() else Response(status_code=404)

    @app.get("/api/pantry")
    async def api_pantry():
        return JSONResponse([{**i.__dict__, "last_purchased": i.last_purchased.isoformat(),
                              "spoils_on": i.spoils_on.isoformat(),
                              "runs_out_on": i.runs_out_on.isoformat() if i.runs_out_on else None}
                             for i in svc.pantry()])

    @app.get("/api/shopping")
    async def api_shopping():
        return JSONResponse((await svc.shopping_advice()).model_dump())

    return app
