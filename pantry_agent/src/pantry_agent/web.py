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


def _made_cell(r, today: date) -> str:
    """Whether a planned meal was made; buttons once its day has passed."""
    if r["made"] == 1:
        return '<span class="fresh">made</span>' + (' <span class="muted">(assumed)</span>' if r["made_by"] == "auto" else "")
    if r["made"] == 0:
        return '<span class="muted">not made</span>'
    if r["date"] >= today.isoformat():
        return '<span class="muted">upcoming</span>'
    return (f'<form method="post" action="meals/{r["id"]}/made" class="row">'
            '<button name="made" value="1" class="primary">Made it</button>'
            '<button name="made" value="0">Didn\'t</button></form>')


def _idea_summary(svc: PantryService, row) -> str:
    """Description and key facts under a meal idea's title."""
    found = svc.db.get_suggestion(row["id"])
    if not found:
        return ""
    idea = found[1]
    facts = [f"{idea.prep_minutes} min"] + ([f"serves {idea.servings}"] if idea.servings else [])
    buy = f'<br><span class="use_soon">Need to buy: {e(", ".join(idea.missing_items))}</span>' if idea.missing_items else ""
    return (f'<p style="margin:6px 0 0">{e(idea.description)}</p>'
            f'<p class="muted" style="margin:4px 0 0">{" · ".join(facts)}{buy}</p>')


def _page(title: str, body: str) -> str:
    return (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{e(title)}</title><style>{CSS}'
            '@media print{.noprint{display:none}body{background:#fff;color:#000}.card{border:none;padding:0}}'
            f'</style></head><body><main>{body}</main></body></html>')


def _recipe_page(svc: PantryService, sid: int) -> str | None:
    found = svc.db.get_suggestion(sid)
    if not found:
        return None
    row, idea = found
    facts = [f"{idea.meal_type}, {idea.date}", f"about {idea.prep_minutes} min"]
    if idea.servings:
        facts.append(f"serves {idea.servings}")
    lis = lambda xs: "".join(f"<li>{e(x)}</li>" for x in xs)
    if idea.steps:
        method = f"<h2>Steps</h2><ol>{lis(idea.steps)}</ol>"
    else:
        method = ('<div class="card noprint"><p>This idea was saved before Pantry Agent wrote full recipes.</p>'
                  f'<form method="post" action="{sid}/write"><button class="primary">Write the recipe</button></form>'
                  '<p class="muted">Takes about 20 seconds.</p></div>')
    extras = []
    if idea.uses_up:
        extras.append(f"<b>Uses up:</b> {e(', '.join(idea.uses_up))}")
    if idea.uses_pantry_items:
        extras.append(f"<b>From your pantry:</b> {e(', '.join(idea.uses_pantry_items))}")
    if idea.missing_items:
        extras.append(f"<b>Need to buy:</b> {e(', '.join(idea.missing_items))}")
    on_plan = {"accepted": "On the Beacon plan", "pending": "Waiting for a decision",
               "rejected": "Passed on", "expired": "Expired"}.get(row["status"], row["status"])
    body = (f'<p class="noprint"><a href="../">&larr; Pantry</a></p><h1>{e(idea.name)}</h1>'
            f'<p class="muted">{e(" · ".join(facts))} · {e(on_plan)}</p><p>{e(idea.description)}</p>'
            f'<h2>Ingredients</h2><ul>{lis(idea.ingredients)}</ul>{method}'
            + (f'<div class="card"><p class="muted">{"<br>".join(extras)}</p></div>' if extras else "")
            + '<p class="noprint"><button type="button" onclick="print()">Print</button></p>')
    return _page(idea.name, body)


def _costco_section(svc: PantryService) -> str:
    from .sources.costco_api import BOOKMARKLET

    if not svc.s.costco.enabled:
        return '<p class="muted">Costco import is off (costco.enabled in the add-on options).</p>'
    status = svc.db.get_state("costco_status") or ("connected" if svc.costco_token() else "not connected")
    saved = svc.db.get_state("costco_token_saved")
    since = f" &middot; token saved {e(saved[:10])}" if saved else ""
    return f"""<div class="card">
      <p>Status: <b>{e(status)}</b>{since}</p>
      <p class="muted">Costco blocks automated sign-in, so you sign in on costco.com in your own browser and
      give the add-on its sign-in token. It renews itself while imports run; if it ever expires you'll get a
      notification.</p>
      <ol class="muted">
        <li>Drag this to your bookmarks bar: <a href="{e(BOOKMARKLET)}"><b>Pantry: copy Costco token</b></a></li>
        <li>Sign in at <a href="https://www.costco.com" target="_blank" rel="noopener">costco.com</a>, then click the bookmark.</li>
        <li>Paste here:</li>
      </ol>
      <form method="post" action="costco/connect" class="row">
        <input name="token" type="password" autocomplete="off" placeholder="paste token" required style="flex:1;min-width:200px">
        <button class="primary">Save</button>
      </form></div>"""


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
            {_idea_summary(svc, r)}
            <div class="row" style="margin-top:6px">
            <a href="recipes/{r['id']}"><button type="button">Recipe</button></a>
            <form method="post" action="suggestions/{r['id']}/accept"><button class="primary">Add to Beacon</button></form>
            <form method="post" action="suggestions/{r['id']}/reject"><button>Not this</button></form></div></div>"""
            for r in pending) or '<p class="muted">No ideas waiting.</p>'

        rate = "".join(
            f"""<tr><td>{e(r['date'])}</td><td><a href="recipes/{r['id']}">{e(r['name'])}</a></td><td>{_made_cell(r, today)}</td><td>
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

        costco_html = _costco_section(svc)

        recent = "".join(f"<li>{e(r['purchased_at'])} · {e(r['store'])} · {r['n']} items "
                         f"<span class='muted'>({e(r['source'])})</span></li>" for r in receipts)

        return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Pantry</title><style>{CSS}</style></head><body><main>
        <h1>Pantry</h1>
        <div class="row">
          <form method="post" action="run/suggest"><button class="primary">Suggest meals now</button></form>
          <form method="post" action="run/email"><button>Check email</button></form>
          <form method="post" action="run/costco"><button>Check costco.com</button></form>
        </div>
        <h2>Meal ideas</h2>{ideas}
        <h2>Scan a receipt</h2>
        <div class="card"><form method="post" action="receipts" enctype="multipart/form-data" class="row">
          <input type="file" name="file" accept="image/*,application/pdf" capture="environment" required>
          <button class="primary">Upload</button></form>
          <p class="muted">Photo or PDF of any store receipt. Files dropped in {e(svc.s.receipts_dir)} are read too.</p></div>
        <h2>In the house (estimated)</h2>
        <p class="muted">Expired items disappear from this list {svc.s.drop_expired_after_days} days after they
        expire (option <code>drop_expired_after_days</code>). Purchase history is kept for learning.</p>
        <div class="card scroll"><table><tr><th>Item</th><th>Status</th><th>Gone in</th><th>Kept · store · bought</th><th></th></tr>
        {rows or '<tr><td colspan=5 class="muted">No purchases yet.</td></tr>'}</table></div>
        <h2>How were these?</h2><div class="card scroll"><table>{rate or '<tr><td class="muted">Rate accepted meals here to teach it what you like.</td></tr>'}</table></div>
        <h2>Costco</h2>{costco_html}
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

    @app.get("/recipes/{sid}", response_class=HTMLResponse)
    async def recipe(sid: int):
        page = _recipe_page(svc, sid)
        return HTMLResponse(page) if page else HTMLResponse(_page("Not found", "<p>No such meal.</p>"), 404)

    @app.post("/recipes/{sid}/write")
    async def write_recipe(request: Request, sid: int):
        try:
            await svc.ensure_recipe(sid)
        except Exception:
            log.exception("writing the recipe for meal %s failed", sid)
        prefix = request.headers.get("X-Ingress-Path", "").rstrip("/")
        return RedirectResponse(f"{prefix}/recipes/{sid}", status_code=303)

    @app.post("/meals/{sid}/made")
    async def meal_made(request: Request, sid: int, made: int = Form(...)):
        await svc.report_meal(sid, bool(made), by="panel")
        return back(request)

    @app.post("/products/{pid}/adjust")
    async def adjust(request: Request, pid: int, kind: str = Form(...)):
        if kind in ("used_up", "tossed", "still_have"):
            svc.db.add_adjustment(pid, kind)
            await svc.publish_sensors()
        return back(request)

    @app.post("/costco/connect")
    async def costco_connect(request: Request, token: str = Form(...)):
        try:
            svc.connect_costco(token)
        except ValueError as err:
            svc.db.set_state("costco_status", f"not saved: {err}")
            return back(request)
        _background(svc, "costco", svc.ingest_costco)  # try it right away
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
            "costco": lambda: svc.ingest_costco(), "scans": lambda: svc.ingest_scans()}

    @app.post("/run/{job}")
    async def run(request: Request, job: str):
        if job in jobs:
            _background(svc, job, jobs[job])
        return back(request)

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
