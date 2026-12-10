"""Pantry panel, served through Home Assistant ingress (sidebar: Pantry).

Tabs: Meals (./), Pantry, History, Settings, plus a page per recipe. Every
action posts with ?next=<tab> and comes back to the tab it came from.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from urllib.parse import quote
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import ui
from .inventory import PantryItem, restock_candidates
from .service import PantryService
from .sources import barcodes, receipt_scan
from .ui import MEAL_ICON, STATUS_LABEL, STORAGE, e

log = logging.getLogger(__name__)

NEXT_TABS = {"", "pantry", "shop", "history", "settings"}
MEAL_ORDER = {"Breakfast": 0, "Lunch": 1, "Dinner": 2, "Snack": 3}


def _background(svc: PantryService, name: str, fn) -> None:
    """Run a job from a panel button; log failures instead of losing them."""
    async def run():
        try:
            await svc.run_locked(name, fn)
        except Exception:
            log.exception("job %s (started from the panel) failed", name)
    svc.jobs.setdefault(name, "waiting")  # so the page we redirect to already shows it as busy
    asyncio.create_task(run())


def _job_button(svc: PantryService, job: str, label: str, busy: str, cls: str, nxt: str) -> str:
    """A button that starts a background job. While the job runs it shows a spinner, and
    the page reloads itself when the job finishes so the results appear (see BUSY_JS)."""
    state = svc.jobs.get(job)
    text = (busy if state == "running" else "Waiting for another job…") if state else label
    err = svc.job_errors.get(job)
    note = f'<span class="muted small-note">Last run failed: {e(err)}</span>' if err and not state else ""
    return (f'<form method="post" action="run/{job}?next={nxt}" class="row" style="display:inline-flex">'
            f'<button class="{cls}" data-job="{job}" data-busy="{e(busy)}"{" disabled aria-busy=\"true\"" if state else ""}>'
            f'{e(text)}</button>{note}</form>')


def _job_submit(svc: PantryService, job: str, label: str, busy: str, cls: str) -> str:
    """A job button inside a shared form (formaction picks the job), e.g. the Meals tab's planning
    bar where both buttons send the same one-off instructions."""
    state = svc.jobs.get(job)
    text = (busy if state == "running" else "Waiting for another job…") if state else label
    return (f'<button class="{cls}" formaction="run/{job}?next=" data-job="{job}" data-busy="{e(busy)}"'
            f'{" disabled aria-busy=\"true\"" if state else ""}>{e(text)}</button>')


def _qty(x: float) -> str:
    return f"{x:g}"


def _amount(x: float, unit: str | None = "") -> str:
    """'4' or '4 lb' / '4 breasts' when the item has a unit."""
    return f"{x:g} {unit}".strip() if unit else f"{x:g}"


UNIT_SUGGESTIONS = ["lb", "oz", "gal", "qt", "ct", "dozen", "pack", "bag", "box", "can", "jar", "bottle", "loaf",
                    "breasts", "thighs", "fillets"]


def _unit_field(value: str = "", placeholder: str = "items") -> str:
    opts = "".join(f'<option value="{u}">' for u in UNIT_SUGGESTIONS)
    return (f'<label>Unit <span class="muted">optional, e.g. lb or breasts</span>'
            f'<input name="unit" list="units" maxlength="20" autocomplete="off" value="{e(value or "")}"'
            f' placeholder="{e(placeholder)}"></label><datalist id="units">{opts}</datalist>')


# ---- shared pieces ------------------------------------------------------------

def _summary(svc: PantryService, items: list[PantryItem], today: date, base: str = "") -> str:
    pills = []
    if alerts := svc.problems():
        pills.append(("settings", "⚠️", f"<b>{len(alerts)}</b> need{'s' if len(alerts) == 1 else ''} attention", "bad"))
    if n := sum(1 for i in items if i.is_food and i.status == "use_soon"):
        pills.append(("pantry?f=use_soon", "⏳", f"<b>{n}</b> to use soon", "warn"))
    if n := sum(1 for r in svc.db.shopping_items() if r["status"] == "needed" and r["store"] in svc.CART_STORES):
        pills.append(("shop", "\U0001F6D2", f"<b>{n}</b> to add to the cart", "warn" if svc.cart_nudge() else ""))
    elif n := len(restock_candidates(items)):
        pills.append(("shop", "\U0001F6D2", f"<b>{n}</b> to restock", ""))
    if n := len(svc.db.suggestions("pending")):
        pills.append(("./#ideas", "\U0001F37D️", f"<b>{n}</b> idea{'s' if n > 1 else ''} waiting", ""))
    if n := len(svc.db.meals_awaiting_outcome(before=today.isoformat())):
        pills.append(("history#confirm", "✅", f"<b>{n}</b> to confirm", ""))
    return ui.summary_strip(pills, base)


def _made_badge(r, today: date) -> str:
    if r["made"] == 1:
        return '<span class="made fresh">✓ made</span>' + (' <span class="muted">(assumed)</span>' if r["made_by"] == "auto" else "")
    if r["made"] == 0:
        return '<span class="made muted">✗ not made</span>'
    if r["date"] >= today.isoformat():
        return '<span class="made muted">upcoming</span>'
    return '<span class="made use_soon">not confirmed</span>'


def _made_buttons(r, nxt: str = "history", prefix: str = "") -> str:
    """Made it / Didn't, showing the current answer; answers can be changed or undone."""
    sid, made = r["id"], r["made"]
    act = f'{prefix}meals/{sid}/made?next={nxt}'
    yes = "primary" if made in (None, 1) else "ghost"
    no = "on" if made == 0 else "ghost"
    undo = (f'<button formaction="{prefix}meals/{sid}/reset?next={nxt}" class="small ghost" '
            f'title="Back to not answered; undoes what it did to the pantry">Undo</button>') if made is not None else ""
    return (f'<form method="post" action="{act}" class="row made-q">'
            f'<button name="made" value="1" class="small {yes}{" on" if made == 1 else ""}"'
            f'{" aria-pressed=\"true\"" if made == 1 else ""}>{"✓ Made it" if made == 1 else "Made it"}</button>'
            f'<button name="made" value="0" class="small {no}"{" aria-pressed=\"true\"" if made == 0 else ""}>'
            f'{"✗ Didn\'t" if made == 0 else "Didn\'t"}</button>{undo}</form>')


def _confirm_cards(svc: PantryService, rows, today: date, nxt: str) -> str:
    return "".join(
        f"""<div class="card entry"><span>{MEAL_ICON.get(r["meal_type"], "")} <b><a href="recipes/{r['id']}">{e(r['name'])}</a></b>
          <span class="muted">{e(ui.friendly_date(r['date'], today))} · {e(r['meal_type'])}</span></span>{_made_buttons(r, nxt)}</div>"""
        for r in rows)


# ---- Meals tab ------------------------------------------------------------------

def _use_labels(idea, units: dict[str, str]) -> dict[str, str]:
    """Pantry item -> how much of it the meal takes ('all', '1.5 lb', '3')."""
    out = {name.lower(): "all" for name in idea.uses_up}
    for u in idea.uses_some:
        unit = units.get(u.item.lower(), "")
        out[u.item.lower()] = f"{u.amount:g} {unit}".strip()
    return out


def _meal_card(svc: PantryService, row, status_by_name: dict[str, str], today: date,
               units: dict[str, str] | None = None) -> str:
    found = svc.db.get_suggestion(row["id"])
    if not found:
        return ""
    idea = found[1]
    sid = row["id"]
    badges = f'<span class="badge">⏱ {idea.prep_minutes} min</span>'
    if idea.servings:
        badges += f' <span class="badge">\U0001F465 {idea.servings}</span>'
    chips = []
    amounts = _use_labels(idea, units or {})
    names = list(idea.uses_pantry_items)
    names += [u.item for u in idea.uses_some if u.item.lower() not in {n.lower() for n in names}]
    for name in names:
        st = status_by_name.get(name.lower(), "")
        cls = "warn" if st == "use_soon" else ("bad" if st in ("expired", "likely_out") else "")
        mark = " ⏳" if st == "use_soon" else ""
        amount = amounts.get(name.lower())
        label = f' <span class="amt">· {e(amount)}</span>' if amount else ""
        title = ' title="Uses it up"' if amount == "all" else (f' title="Uses {e(amount)}"' if amount else "")
        chips.append(f'<span class="chip {cls}"{title}>{e(name)}{label}{mark}</span>')
    listed = svc.on_shop_list()
    new = [m for m in idea.missing_items if m.lower() not in listed]
    have = [m for m in idea.missing_items if m.lower() in listed]
    buy = ((f'<div class="buy">\U0001F6D2 Need to buy: {e(", ".join(new))}'
            + (f' <span class="muted">(already on the list: {e(", ".join(have))})</span>' if have else "") + "</div>")
           if new else (f'<div class="buy muted">\U0001F6D2 Everything it needs is already on the list</div>' if have else ""))
    votes = ""
    people = svc.s.mcp.names
    got = svc.db.votes(sid)
    if people and (svc.s.mcp.enabled or got):
        def v(p):
            if p not in got:
                return f"{e(p)} …"
            return f'{e(p)} <span class="{"fresh" if got[p][0] else "expired"}">{"✓" if got[p][0] else "✗"}</span>'
        votes = '<div class="votes">' + " · ".join(v(p) for p in people) + "</div>"
    return f"""<article class="card meal" id="idea-{sid}">
      <div><span class="icon">{MEAL_ICON.get(idea.meal_type, "\U0001F37D")}</span>
        <span class="when">{e(ui.friendly_date(idea.date, today))} · {e(idea.meal_type)}</span></div>
      <h3><a href="recipes/{sid}">{e(idea.name)}</a></h3>
      <div class="row">{badges}</div>
      <p class="desc">{e(idea.description)}</p>
      <div class="chips">{"".join(chips)}</div>{buy}{votes}
      <div class="actions">
        <a class="btn ghost" href="recipes/{sid}">Recipe</a>
        <a class="btn ghost" href="change?date={idea.date}&amp;meal_type={idea.meal_type}">Change…</a>
        <form method="post" action="suggestions/{sid}/skip?next="><button class="ghost" title="Not this time; it can be suggested again">Skip</button></form>
        <form method="post" action="suggestions/{sid}/reject?next="><button class="ghost" title="Don't suggest it again">Not for us</button></form>
        <form method="post" action="suggestions/{sid}/accept?next="><button class="primary">Add to Beacon</button></form>
      </div></article>"""


async def _week(svc: PantryService, today: date) -> str:
    """This week and next, Monday to Sunday (next week is what Plan next week fills)."""
    monday = today - timedelta(days=today.weekday())
    days = [monday + timedelta(days=n) for n in range(14)]
    keys = {d.isoformat() for d in days}
    planned: list[dict] = []
    try:
        planned = [p for p in await asyncio.wait_for(svc.beacon.meal_plan(), timeout=4) if p.get("date") in keys]
    except Exception:  # Beacon unreachable: fall back to what we planned ourselves
        planned = [{"date": r["date"], "meal_type": r["meal_type"], "name": r["name"], "id": r["beacon_entry_id"]}
                   for r in svc.db.suggestions("accepted") if r["date"] in keys]
    ours = {r["beacon_entry_id"]: r["id"] for r in svc.db.suggestions("accepted") if r["beacon_entry_id"]}
    ideas = [r for r in svc.db.suggestions("pending") if r["date"] in keys]

    cols = []
    for d in days:
        past = d < today
        k = d.isoformat()
        slots = sorted([(MEAL_ORDER.get(p.get("meal_type"), 9), p.get("meal_type", ""), p.get("name", ""),
                         ours.get(p.get("id")), False, p.get("id")) for p in planned if p.get("date") == k]
                       + [(MEAL_ORDER.get(r["meal_type"], 9), r["meal_type"], r["name"], r["id"], True, None)
                          for r in ideas if r["date"] == k], key=lambda t: t[:3])
        cells = "".join(
            f'<div class="slot{" idea" if is_idea else ""}" '
            + (f'data-sid="{sid}"' if is_idea else f'data-entry="{e(eid or "")}"')
            + f' title="Drag to another day"><span class="t">{e(mt)}{" · idea" if is_idea else ""}</span>'
            + (f'<a href="recipes/{sid}" draggable="false">{e(name)}</a>' if sid else
               f'<a href="change?date={k}&amp;meal_type={e(mt)}" draggable="false">{e(name)}</a>') + "</div>"
            for _, mt, name, sid, is_idea, eid in slots) or '<p class="muted">Nothing planned</p>'
        label = ui.friendly_date(k, today) if 0 <= (d - today).days < 2 else d.strftime("%a ") + str(d.day)
        cls = "day" + (" today" if d == today else "") + (" past" if past else "")
        cols.append(f'<div class="{cls}" data-date="{k}"><h4>{e(label)}</h4>{cells}</div>')
    return ('<div class="weeks">'
            f'<h3 class="weeklabel">This week</h3><div class="week">{"".join(cols[:7])}</div>'
            f'<h3 class="weeklabel">Next week</h3><div class="week">{"".join(cols[7:])}</div></div>')


WEEK_JS = """
// Drag meals between days on the week view. Mouse: press and drag. Touch: press and hold,
// then drag (a quick swipe still scrolls the week).
(()=>{let st=null,drag=null,timer=null,over=null,raf=0,px=0,py=0,justDragged=false;
const toast=m=>{let t=document.querySelector('.toast');if(!t){t=document.createElement('div');t.className='toast';
  t.setAttribute('role','status');document.body.append(t);}t.textContent=m;t.hidden=false;clearTimeout(t._h);t._h=setTimeout(()=>t.hidden=true,3500);};
function begin(){if(!st)return;const r=st.s.getBoundingClientRect();
  drag={s:st.s,g:st.s.cloneNode(true),dx:st.x-r.left,dy:st.y-r.top};drag.g.classList.add('ghost');drag.g.style.width=r.width+'px';
  document.body.append(drag.g);st.s.classList.add('dragging');document.body.classList.add('dragging-meal');
  if(navigator.vibrate)navigator.vibrate(15);place();raf=requestAnimationFrame(edge);}
function place(){if(!drag)return;drag.g.style.left=(px-drag.dx)+'px';drag.g.style.top=(py-drag.dy)+'px';
  let d=document.elementFromPoint(px,py)?.closest('.day');if(d&&d.classList.contains('past'))d=null;if(d!==over){over?.classList.remove('drop');over=d;
  if(d&&d!==drag.s.closest('.day'))d.classList.add('drop');}}
function edge(){if(!drag)return;const w=(over||drag.s).closest('.week'),r=w.getBoundingClientRect();
  const t=w.querySelector('.day.today'),floor=t?t.offsetLeft-w.offsetLeft-28:0;  // don't scroll back into past days
  if(px<r.left+24&&w.scrollLeft>floor)w.scrollLeft=Math.max(floor,w.scrollLeft-8);else if(px>r.right-24)w.scrollLeft+=8;place();raf=requestAnimationFrame(edge);}
function end(drop){clearTimeout(timer);cancelAnimationFrame(raf);const d=drag;st=null;drag=null;
  document.body.classList.remove('dragging-meal');over?.classList.remove('drop');const target=over;over=null;
  if(!d)return;justDragged=true;setTimeout(()=>justDragged=false,50);d.g.remove();d.s.classList.remove('dragging');
  const from=d.s.closest('.day');if(drop&&target&&target!==from)move(d.s,target.dataset.date);}
async function move(s,date){const fd=new FormData();fd.append('date',date);
  if(s.dataset.sid)fd.append('sid',s.dataset.sid);else fd.append('entry',s.dataset.entry);
  s.setAttribute('aria-busy','true');
  try{const r=await fetch('meals/move',{method:'POST',body:fd}),j=await r.json();
    if(!j.ok){toast(j.message);s.removeAttribute('aria-busy');return;}
    const doc=new DOMParser().parseFromString(await(await fetch(location.href)).text(),'text/html');
    const keep=[...document.querySelectorAll('.week')].map(w=>w.scrollLeft);
    for(const sel of ['.weeks','.meals','.summary']){const a=document.querySelector(sel),n=doc.querySelector(sel);if(a&&n)a.replaceWith(n);}
    document.querySelectorAll('.week').forEach((w,i)=>w.scrollLeft=keep[i]||0);toast(j.message);
  }catch(e){toast("Couldn't move it; try again");s.removeAttribute('aria-busy');}}
// Phones show a few days at a time: start this week's row at today, not Monday.
const showToday=()=>{const t=document.querySelector('.day.today'),w=t&&t.closest('.week');
  if(w&&w.scrollWidth>w.clientWidth)w.scrollLeft=t.offsetLeft-w.offsetLeft-28;};showToday();
document.addEventListener('pointerdown',ev=>{const s=ev.target.closest('.week .slot');if(!s||ev.button>0||drag)return;
  st={s,x:ev.clientX,y:ev.clientY,touch:ev.pointerType!=='mouse'};px=ev.clientX;py=ev.clientY;
  if(st.touch)timer=setTimeout(begin,350);});
document.addEventListener('pointermove',ev=>{if(!st)return;px=ev.clientX;py=ev.clientY;
  if(drag){place();return;}const far=Math.hypot(px-st.x,py-st.y)>6;
  if(far&&st.touch){clearTimeout(timer);st=null;}else if(far){ev.preventDefault();begin();}});
document.addEventListener('touchmove',ev=>{if(drag){ev.preventDefault();const t=ev.touches[0];px=t.clientX;py=t.clientY;place();}},{passive:false});
document.addEventListener('pointerup',()=>end(true));
document.addEventListener('pointercancel',()=>{if(!drag)end(false);});
document.addEventListener('touchend',()=>{if(drag)end(true);});
document.addEventListener('keydown',ev=>{if(ev.key==='Escape'&&drag)end(false);});
document.addEventListener('contextmenu',ev=>{if(st||drag)ev.preventDefault();});
document.addEventListener('click',ev=>{if(justDragged&&ev.target.closest('.week')){ev.preventDefault();ev.stopPropagation();}},true);
})();
"""


# ---- Shop tab -------------------------------------------------------------------

DAY_NAME = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday",
            "sat": "Saturday", "sun": "Sunday"}
RESULT_LABEL = {"added": ("✓ in the cart", "fresh"), "not_found": ("not found", "use_soon"),
                "skipped": ("skipped", "muted")}
STORE_NAMES = {"aldi": "ALDI", "walmart": "Walmart", "costco": "Costco"}


def _move_menu(r) -> str:
    """'Move' to another store's list (remembered for that item)."""
    others = "".join(f'<button name="store" value="{k}" class="small ghost">{v}</button>'
                     for k, v in STORE_NAMES.items() if k != r["store"])
    return (f'<details class="move"><summary class="btn small ghost">Move</summary>'
            f'<form method="post" action="shop/{r["id"]}/move?next=shop" class="row">{others}</form></details>')


def _shop_item(r) -> str:
    term = r["search_term"] or r["name"]
    meta = [f"{e(_amount(r['quantity'], r['unit']))} × {e(term)}"] + [e(x) for x in (r["why"], r["note"]) if x]
    act = f'shop/{r["id"]}?next=shop'
    if r["status"] == "needed":
        miss = {"aldi": "Not at ALDI", "costco": "Not there"}.get(r["store"], "Not found")
        got = "Got it" if r["store"] == "costco" else "In cart"
        buttons = (_move_menu(r) +
                   f'<form method="post" action="{act}"><button name="result" value="skipped" class="small ghost">Skip</button></form>'
                   f'<form method="post" action="{act}"><button name="result" value="not_found" class="small ghost">{miss}</button></form>'
                   f'<form method="post" action="{act}"><button name="result" value="added" class="small primary">{got}</button></form>')
    else:
        label, cls = RESULT_LABEL[r["status"]]
        if r["status"] == "added" and r["store"] == "costco":
            label = "✓ got it"
        buttons = (f'<span class="made {cls}" style="margin-right:auto">{label}</span>'
                   f'<form method="post" action="{act}"><button name="result" value="needed" class="small ghost">Undo</button></form>')
    return (f'<div class="card item shop {r["status"]}"><div><div class="name">{e(r["name"])}</div>'
            f'<div class="meta">{" · ".join(meta)}</div></div><div class="acts">{buttons}</div></div>')


SHOP_JS = """
document.addEventListener('click',async ev=>{const b=ev.target.closest('#copyprompt');if(!b)return;
  const t=document.getElementById('prompt');let ok=false;
  try{await navigator.clipboard.writeText(t.value);ok=true;}catch(e){}
  if(!ok){t.hidden=false;t.select();try{ok=document.execCommand('copy');}catch(e){}}
  b.textContent=ok?'✓ Copied: paste it into Claude in Chrome':'Select the text below and copy it';
  setTimeout(()=>b.textContent='📋 Copy prompt for Claude in Chrome',4000);});
"""


def _shop_page(svc: PantryService) -> str:
    rows = svc.db.shopping_items()
    o = svc.s.shopping
    groups = []
    for store, title, sub, url in [("aldi", "ALDI", "pickup", o.aldi_url), ("walmart", "Walmart", "the rest", o.walmart_url),
                                   ("costco", "Costco", "in store", "https://www.costco.com")]:
        mine = [r for r in rows if r["store"] == store and r["status"] not in ("skipped", "suggested")]
        todo = sum(1 for r in mine if r["status"] == "needed")
        body = "".join(_shop_item(r) for r in sorted(mine, key=lambda r: (r["status"] != "needed", r["name"].lower()))) \
            or '<p class="muted">Nothing for this store.</p>'
        groups.append(f'<section class="group"><div class="spread"><h2>{title} <span class="muted">· {sub} ({todo} to add)</span></h2>'
                      f'<a class="btn small ghost" href="{e(url)}" target="_blank" rel="noopener">Open {title} ↗</a></div>'
                      f'<div class="items">{body}</div></section>')
    skipped = [r for r in rows if r["status"] == "skipped"]
    if skipped:
        groups.append(f'<details class="group"><summary class="muted">Skipped ({len(skipped)})</summary>'
                      f'<div class="items">{"".join(_shop_item(r) for r in skipped)}</div></details>')
    def suggestion_cards(items):
        return "".join(
            f'<div class="card item shop suggested"><div><div class="name">{e(r["name"])}</div>'
            f'<div class="meta">{" · ".join(e(x) for x in (r["why"], STORE_NAMES.get(r["store"], r["store"])) if x)}</div></div>'
            f'<div class="acts"><form method="post" action="shop/{r["id"]}/answer?next=shop"><button name="accept" value="0" class="small ghost">No thanks</button></form>'
            f'<form method="post" action="shop/{r["id"]}/answer?next=shop"><button name="accept" value="1" class="small primary">Add</button></form></div></div>'
            for r in items)

    suggested = [r for r in rows if r["status"] == "suggested" and r["source"] != "deal"]
    deals = [r for r in rows if r["status"] == "suggested" and r["source"] == "deal"]
    if suggested:
        groups.insert(0, f'<section class="group"><div class="spread"><h2>✨ Suggested for next week <span class="muted">({len(suggested)})</span></h2>'
                         f'<form method="post" action="shop/suggestions/accept-all?next=shop&amp;kind=plan"><button class="small">Add all</button></form></div>'
                         f'<div class="items">{suggestion_cards(suggested)}</div></section>')
    if deals:
        groups.insert(0, f'<section class="group"><div class="spread"><h2>\U0001F4B0 Deals this week <span class="muted">({len(deals)})</span></h2>'
                         f'<form method="post" action="shop/suggestions/accept-all?next=shop&amp;kind=deal"><button class="small">Add all</button></form></div>'
                         f'<div class="items">{suggestion_cards(deals)}</div></section>')
    elif not svc.s.shopping.postal_code.strip():
        groups.insert(0, '<p class="muted">\U0001F4B0 Set <code>shopping.postal_code</code> (your ZIP) in the add-on options '
                         'to get this week\'s ALDI, Walmart and Costco deals here.</p>')
    todo = sum(1 for r in rows if r["status"] == "needed" and r["store"] in svc.CART_STORES)
    prompt = svc.cart_prompt()
    reminder = ("Weekly reminder: off" if o.reminder_day == "off" else
                f"Weekly reminder: {DAY_NAME[o.reminder_day]}s at {e(o.reminder_at)}")
    cta = (f'<div class="card cta"><p style="margin-top:0"><b>Fill the carts with Claude in Chrome.</b> It adds the '
           f'ALDI pickup items first, then Walmart, and stops before checkout so you can review.</p>'
           f'<div class="row"><button type="button" id="copyprompt" class="primary">📋 Copy prompt for Claude in Chrome</button>'
           f'<a class="btn ghost" href="claude://claude.ai/new?q={quote(prompt)}">Open in the Claude app</a>'
           f'<a class="small-note" href="https://claude.ai/new?q={quote(prompt)}" target="_blank" rel="noopener">or on the web ↗</a></div>'
           f'<textarea id="prompt" rows="10" readonly hidden>{e(prompt)}</textarea>'
           f'<p class="muted" style="margin-bottom:0">{reminder} (<code>shopping.reminder_day</code>). Duet reminds you '
           f'too, and Claude in Chrome reports back what it couldn\'t find.</p></div>') if todo else \
          '<div class="card cta"><p class="muted" style="margin:0">Nothing left to add. ✨</p></div>'
    return f"""<div class="spread"><h2>This week's cart</h2>
        <div class="row">{_job_button(svc, "plan_week", "\U0001F5D3️ Plan next week", "Planning next week…", "small", "shop")}
        {_job_button(svc, "deals", "\U0001F4B0 Check deals", "Reading the weekly ads…", "small", "shop") if svc.s.shopping.postal_code.strip() else ""}
        <a class="btn small" href="scan?mode=shop">\U0001F4F7 Scan</a>
        <form method="post" action="shop/refresh?next=shop"><button class="small">↻ Refresh list</button></form></div></div>
      <div id="list">{cta}{"".join(groups)}</div>
      <details class="card" style="margin-top:16px"><summary><b>+ Add to the list</b></summary>
        <form method="post" action="shop/items?next=shop" class="form" style="margin-top:12px">
          <label>What<input name="name" required placeholder="e.g. pizza sauce"></label>
          <div class="two"><label>How many<input name="quantity" type="number" min="1" step="any" value="1"></label>
          <label>Where<select name="store"><option value="">ALDI, then Walmart</option><option value="walmart">Walmart only</option></select></label></div>
          <div><button class="primary">Add</button></div></form></details>
      <form method="post" action="shop/done?next=shop" style="margin-top:16px"
        onsubmit="return confirm('Clear this week\\'s list? Do this once the orders are placed.')">
        <button class="ghost">Done shopping: clear the list</button></form>"""


# ---- Scan -------------------------------------------------------------------------

SCAN_MODES = [("add", "➕ Add to pantry"), ("used", "✓ Used up"), ("shop", "\U0001F6D2 Shop list")]

SCAN_JS = """
(()=>{const $=id=>document.getElementById(id);
const LABEL={add:'Add to pantry',used:'Mark used up',shop:'Add to Shop list'};
let mode=new URLSearchParams(location.search).get('mode');if(!LABEL[mode])mode='add';
let stream=null,detector=null,paused=false,busy=false,last={code:'',at:0},current=null;
const inFrame=window.top!==window;
function el(tag,text,attrs){const e=document.createElement(tag);if(text!=null)e.textContent=text;
  for(const k in attrs||{})e.setAttribute(k,attrs[k]);return e;}
function toast(m){let t=document.querySelector('.toast');if(!t){t=el('div',null,{class:'toast',role:'status'});document.body.append(t);}
  t.textContent=m;t.hidden=false;clearTimeout(t._h);t._h=setTimeout(()=>t.hidden=true,3500);}
async function post(url,data){let fd=data;if(!(data instanceof FormData)){fd=new FormData();for(const k in data)fd.append(k,data[k]);}
  const r=await fetch(url,{method:'POST',body:fd}),j=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(j.message||'Something went wrong ('+r.status+')');return j;}
function setMode(m){mode=m;document.querySelectorAll('[data-mode]').forEach(b=>b.classList.toggle('on',b.dataset.mode===m));
  history.replaceState(null,'','?mode='+m);$('fullscreen').href='scan?mode='+m;if(current)show(current);}
document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>setMode(b.dataset.mode));
function noCamera(msg){$('nocammsg').textContent=msg;$('nocam').hidden=false;$('view').hidden=true;if(inFrame)$('fullscreen').hidden=false;}
async function startCamera(){
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia)
    return noCamera("Live scanning isn't available here. Take a photo of the barcode instead.");
  try{stream=await navigator.mediaDevices.getUserMedia({audio:false,video:{facingMode:{ideal:'environment'},width:{ideal:1280},height:{ideal:720}}});}
  catch(e){const blocked=e.name==='NotAllowedError'||e.name==='SecurityError';
    return noCamera(blocked?'Camera access is blocked here. Take a photo instead'+(inFrame?', or open the scanner full screen.':'.')
                           :"Couldn't start the camera ("+e.name+"). Take a photo instead.");}
  const v=$('video');v.srcObject=stream;await v.play().catch(()=>{});$('view').hidden=false;$('nocam').hidden=true;
  if('BarcodeDetector' in window){try{const f=await BarcodeDetector.getSupportedFormats();
    const want=['ean_13','ean_8','upc_a','upc_e'].filter(x=>f.includes(x));if(want.length)detector=new BarcodeDetector({formats:want});}catch(e){}}
  loop();}
async function loop(){const v=$('video');
  while(stream){await new Promise(r=>setTimeout(r,detector?200:450));
    if(paused||busy||v.readyState<2||document.hidden)continue;busy=true;
    try{let codes=[];
      if(detector){codes=(await detector.detect(v)).map(b=>b.rawValue);}
      else{const c=document.createElement('canvas'),k=Math.min(1,960/v.videoWidth);c.width=v.videoWidth*k;c.height=v.videoHeight*k;
        c.getContext('2d').drawImage(v,0,0,c.width,c.height);const blob=await new Promise(r=>c.toBlob(r,'image/jpeg',.75));
        const fd=new FormData();fd.append('image',blob,'frame.jpg');codes=(await post('scan/decode',fd)).codes||[];}
      if(codes.length)await found(codes[0]);
    }catch(e){}finally{busy=false;}}}
async function found(code,again){const now=Date.now();if(!again&&code===last.code&&now-last.at<4000)return;
  last={code,at:now};paused=true;if(navigator.vibrate)navigator.vibrate(40);$('hint').textContent='Looking up '+code+'…';
  try{show(await post('scan/lookup',{code}));}catch(e){toast(e.message);paused=false;}
  $('hint').textContent='Point at a barcode';}
function show(info){current=info;const r=$('result');r.replaceChildren();r.hidden=false;
  r.append(el('h3',info.name||'Not recognised',{class:'scanname'}));
  const meta=[info.brand&&!(info.name||'').includes(info.brand.split(',')[0])?info.brand:'',info.size].filter(Boolean);
  if(info.product)meta.push(info.on_hand?'in the pantry: '+info.on_hand+' on hand':'in your pantry history');
  else meta.push(info.online_name?'new to your pantry':(info.lookup_failed?"couldn't reach Open Food Facts":'not in Open Food Facts: say what it is'));
  r.append(el('p',meta.join(' · '),{class:'meta'}),el('p',info.code,{class:'meta code'}));
  const f=el('form',null,{class:'form'});
  const needName=mode==='used'?!info.product:!info.name;
  if(mode!=='used'||!info.product){const l=el('label',mode==='used'?'Which pantry item is this?':'Name');
    const i=el('input',null,{name:'name',autocomplete:'off',placeholder:mode==='used'?'start typing…':'e.g. pizza sauce'});
    i.value=mode==='used'?'':(info.name||'');if(mode==='used')i.setAttribute('list','pantrynames');if(needName)i.required=true;
    l.append(i);f.append(l);}
  if(mode!=='used'||(info.on_hand||0)>1){const l=el('label',mode==='used'?'How many did you use?':'How many');
    const q=el('input',null,{name:'quantity',type:'number',min:'1',step:'any',inputmode:'decimal'});q.value='1';l.append(q);f.append(l);}
  const row=el('div',null,{class:'row'});
  const go=el('button',mode==='used'&&(info.on_hand||0)>1?'Mark one used':LABEL[mode],{class:'primary'});
  const cancel=el('button','Cancel',{type:'button',class:'ghost'});row.append(go,cancel);f.append(row);r.append(f);
  cancel.onclick=()=>{current=null;r.hidden=true;paused=false;};
  f.onsubmit=async ev=>{ev.preventDefault();go.setAttribute('aria-busy','true');go.disabled=true;
    const fe=n=>f.elements.namedItem(n);
    const d={code:info.code,mode,name:fe('name')?fe('name').value:'',quantity:fe('quantity')?fe('quantity').value:'1'};
    try{const j=await post('scan/apply',d);toast(j.message);$('log').prepend(el('li',j.message));
      current=null;r.hidden=true;paused=false;}
    catch(e){toast(e.message);go.removeAttribute('aria-busy');go.disabled=false;}};
  const first=f.querySelector('input');if(first&&needName)first.focus();
  r.scrollIntoView({behavior:'smooth',block:'nearest'});}
$('photo').onchange=async()=>{const file=$('photo').files[0];if(!file)return;const fd=new FormData();fd.append('image',file);
  $('photobtn').setAttribute('aria-busy','true');
  try{const j=await post('scan/decode',fd);if(j.codes&&j.codes.length)await found(j.codes[0],true);
      else toast('No barcode found in that photo. Try closer, flat-on, in good light.');}
  catch(e){toast(e.message);}finally{$('photobtn').removeAttribute('aria-busy');$('photo').value='';}};
$('typed').onsubmit=ev=>{ev.preventDefault();const v=$('code').value.trim();if(v){found(v,true);$('code').value='';}};
window.addEventListener('pagehide',()=>{if(stream)stream.getTracks().forEach(t=>t.stop());stream=null;});
setMode(mode);startCamera();})();
"""


def _scan_page(svc: PantryService) -> str:
    names = "".join(f'<option value="{e(i.name)}">' for i in sorted(svc.pantry(), key=lambda i: i.name) if i.is_food)
    modes = "".join(f'<button type="button" class="chip" data-mode="{k}">{label}</button>' for k, label in SCAN_MODES)
    return f"""<div class="spread"><h2>Scan a barcode</h2></div>
      <div class="row" style="margin-bottom:12px">{modes}</div>
      <div class="card scanner">
        <div class="view" id="view" hidden><video id="video" playsinline muted></video><div class="aim"></div>
          <p class="hint" id="hint">Point at a barcode</p></div>
        <div id="nocam"><p id="nocammsg" class="muted" style="margin-top:0">Starting the camera…</p></div>
        <div class="row" style="margin-top:12px">
          <label class="btn" id="photobtn" for="photo">\U0001F4F7 Take a photo instead</label>
          <input id="photo" type="file" accept="image/*" capture="environment" hidden>
          <a id="fullscreen" class="btn ghost" href="scan" target="_top" hidden>Open full screen</a></div>
        <form id="typed" class="row" style="margin-top:12px">
          <input id="code" type="text" inputmode="numeric" autocomplete="off" aria-label="Barcode number"
            placeholder="Type the number, or use a USB scanner" style="flex:1;min-width:0">
          <button class="small">Look up</button></form>
      </div>
      <div id="result" class="card" hidden aria-live="polite"></div>
      <ul id="log" class="muted scanlog"></ul>
      <datalist id="pantrynames">{names}</datalist>"""


# ---- Receipt scanner ----------------------------------------------------------------

RECEIPT_JS = """
(()=>{const $=id=>document.getElementById(id);const inFrame=window.top!==window;
let stream=null,shots=[];
function el(tag,text,attrs){const e=document.createElement(tag);if(text!=null)e.textContent=text;
  for(const k in attrs||{})e.setAttribute(k,attrs[k]);return e;}
const mode=()=>document.querySelector('[name=mode]:checked').value;
function render(){const box=$('shots');box.replaceChildren();const one=mode()==='one',n=shots.length;
  box.classList.toggle('joined',one&&n>1);
  shots.forEach((s,i)=>{const d=el('div',null,{class:'shot'});
    if(s.url){d.append(el('img',null,{src:s.url,alt:'Photo '+(i+1)}));}else{d.append(el('span','📄 '+s.name,{class:'pdf'}));}
    if(!(one&&n<2))d.append(el('b',(one?'Part ':'Receipt ')+(i+1),{class:'n'}));
    const x=el('button','×',{type:'button',class:'x','aria-label':'Remove photo '+(i+1)});
    x.onclick=()=>{if(s.url)URL.revokeObjectURL(s.url);shots.splice(i,1);render();};d.append(x);box.append(d);});
  $('send').disabled=!n;
  $('send').textContent=one?(n>1?'Read receipt ('+n+' parts)':'Read receipt'):(n===1?'Read 1 receipt':'Read '+n+' receipts');
  $('guide').textContent=one
    ?(n===0?'Take one photo, or for a long receipt capture it in parts from top to bottom, overlapping a little.'
      :n===1?'1 photo. Long receipt? Capture the next part; otherwise tap Read receipt.'
      :n+' parts of one receipt, read together top to bottom.')
    :(n===0?'Each photo or file becomes its own receipt.':n+(n===1?' receipt':' separate receipts')+', each read on its own.');}
function add(blob,name){shots.push({blob,name,url:blob.type.startsWith('image/')?URL.createObjectURL(blob):null});render();
  $('shots').lastChild&&$('shots').lastChild.scrollIntoView({behavior:'smooth',block:'nearest',inline:'end'});}
function noCamera(msg){$('nocammsg').textContent=msg;$('nocam').hidden=false;$('view').hidden=true;$('snap').hidden=true;
  if(inFrame)$('fullscreen').hidden=false;}
async function start(){
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia)return noCamera("Live capture isn't available here; take photos or choose files instead.");
  try{stream=await navigator.mediaDevices.getUserMedia({audio:false,video:{facingMode:{ideal:'environment'},width:{ideal:3840},height:{ideal:2160}}});}
  catch(e){const blocked=e.name==='NotAllowedError'||e.name==='SecurityError';
    return noCamera(blocked?'Camera access is blocked here. Take photos or choose files instead'+(inFrame?', or open the scanner full screen.':'.')
                           :"Couldn't start the camera ("+e.name+"). Take photos or choose files instead.");}
  const v=$('video');v.srcObject=stream;await v.play().catch(()=>{});$('view').hidden=false;$('nocam').hidden=true;$('snap').hidden=false;}
async function capture(){const v=$('video');if(!stream||v.readyState<2)return;$('snap').disabled=true;
  try{let blob=null;const track=stream.getVideoTracks()[0];
    if('ImageCapture' in window){try{blob=await new ImageCapture(track).takePhoto();}catch(e){blob=null;}}
    if(!blob){const c=document.createElement('canvas');c.width=v.videoWidth;c.height=v.videoHeight;
      c.getContext('2d').drawImage(v,0,0);blob=await new Promise(r=>c.toBlob(r,'image/jpeg',.92));}
    add(blob,'section-'+(shots.length+1)+'.jpg');const f=$('flash');f.classList.remove('on');void f.offsetWidth;f.classList.add('on');
  }finally{$('snap').disabled=false;}}
$('snap').onclick=capture;
for(const id of ['photo','files'])$(id).onchange=()=>{for(const f of $(id).files)add(f,f.name);$(id).value='';};
for(const r of document.querySelectorAll('[name=mode]'))r.onchange=()=>{
  document.querySelectorAll('.segbtn').forEach(l=>l.classList.toggle('on',l.querySelector('input').checked));render();};
$('send').onclick=async()=>{const b=$('send');b.disabled=true;b.setAttribute('aria-busy','true');b.textContent='Uploading…';
  const fd=new FormData();shots.forEach(s=>fd.append('files',s.blob,s.name));fd.append('store',$('store').value);
  fd.append('mode',mode());
  try{const r=await fetch('../receipts',{method:'POST',body:fd,headers:{'X-Requested-With':'fetch'}});
    if(!r.ok)throw new Error(r.status);shots=[];location.reload();}
  catch(e){b.removeAttribute('aria-busy');b.disabled=false;render();alert("Upload failed; try again.");}};
window.addEventListener('pagehide',()=>{if(stream)stream.getTracks().forEach(t=>t.stop());});
render();start();})();
"""

RECEIPT_STORES = [("", "Work it out from the receipt"), ("aldi", "ALDI"), ("walmart", "Walmart"),
                  ("costco", "Costco"), ("other", "Somewhere else")]


def _receipt_results(svc: PantryService) -> str:
    busy = svc.jobs.get("scans")
    status = (f'<div class="card"><button class="small" data-job="scans" aria-busy="true" disabled>'
              f'Reading receipts…</button> <span class="muted small-note">This page updates when it\'s done '
              f'(about 20 seconds a receipt).</span></div>') if busy else ""
    rows = []
    for r in svc.scan_results():
        when = r["at"].replace("T", " ")
        if r["error"]:
            body = f'<span class="use_soon">{e(r["error"])}</span>'
        else:
            body = f'{r["items"]} item{"s" if r["items"] != 1 else ""} added to the pantry'
            if r["checked_off"]:
                body += f' · checked off the Shop list: {e(", ".join(r["checked_off"]))}'
        rid = r.get("receipt_id")
        acts = (f'<span class="row"><a class="btn small ghost" href="{rid}">Fix it</a>'
                f'<form method="post" action="{rid}/delete?next=scan" onsubmit="return confirm(\'Delete this receipt? '
                f'Its items come out of the pantry and anything it checked off goes back on the Shop list.\')">'
                f'<button class="small ghost">Delete &amp; rescan</button></form></span>') \
            if rid and svc.db.receipt(rid) else ""
        rows.append(f'<div class="card entry"><span><b>{e(r["title"])}</b> <span class="muted">'
                    f'{r["parts"]} photo{"s" if r["parts"] != 1 else ""} · {e(when)}</span><br>{body}</span>{acts}</div>')
    return status + ("".join(rows) or '<p class="muted">Nothing scanned yet.</p>')


def _receipt_page(svc: PantryService) -> str:
    stores = "".join(f'<option value="{k}">{v}</option>' for k, v in RECEIPT_STORES)
    return f"""<p style="margin-top:12px"><a href="../pantry">&larr; Pantry</a></p>
      <h2 style="margin-top:6px">\U0001F9FE Scan receipts</h2>
      <div class="card scanner">
        <div class="seg" role="radiogroup" aria-label="What are you scanning?">
          <label class="segbtn on"><input type="radio" name="mode" value="one" checked>
            <b>\U0001F9FE One receipt</b><span>One photo, or a long receipt in parts</span></label>
          <label class="segbtn"><input type="radio" name="mode" value="separate">
            <b>\U0001F9FE\U0001F9FE Several receipts</b><span>Each photo or file is its own receipt</span></label></div>
        <label class="form" style="margin:10px 0">From <select id="store" class="field">{stores}</select></label>
        <div class="view rview" id="view" hidden><video id="video" playsinline muted></video><div id="flash"></div></div>

        <div id="nocam"><p id="nocammsg" class="muted" style="margin-top:0">Starting the camera…</p></div>
        <div class="row" style="margin-top:12px">
          <button type="button" id="snap" class="primary" hidden>\U0001F4F8 Capture</button>
          <label class="btn" for="photo">\U0001F4F7 Take a photo</label>
          <input id="photo" type="file" accept="image/*" capture="environment" hidden>
          <label class="btn ghost" for="files">\U0001F4C1 Choose files</label>
          <input id="files" type="file" accept="image/*,application/pdf" multiple hidden>
          <a id="fullscreen" class="btn ghost" href="scan" target="_top" hidden>Open full screen</a></div>
        <p id="guide" class="muted rhint" aria-live="polite"></p>
        <div id="shots" class="shots"></div>
        <div style="margin-top:12px"><button type="button" id="send" class="primary" disabled>Read receipt</button></div>
      </div>
      <h2>Recent</h2>{_receipt_results(svc)}
      <p class="muted small-note">Items you bought come off the Shop list automatically.</p>"""


# ---- Pantry tab -----------------------------------------------------------------

def _pantry_item(i: PantryItem, today: date) -> str:
    left = (i.gone_on - today).days
    total = max(1, (i.gone_on - i.last_purchased).days)
    pct = round(ui.fresh_fraction(total, left) * 100) if i.status not in ("expired", "likely_out") else 4
    when = ui.friendly_date(i.last_purchased.isoformat(), today)
    meta = [f"bought {when.lower() if when in ('Today', 'Yesterday') else when}", e(i.usual_store.title())]
    if i.purchase_count > 1:
        meta.append(f"{i.purchase_count}× bought")
    stepper = ""
    if i.bought_quantity > 1 or i.quantity > 1 or i.unit:
        stepper = (f'<form method="post" action="products/{i.product_id}/quantity?next=pantry" class="row" '
                   f'title="How many are left">'
                   f'<button name="quantity" value="{_qty(max(0, i.quantity - 1))}" class="small" aria-label="One fewer">−</button>'
                   f'<b>{e(_amount(i.quantity, i.unit))}</b>'
                   f'<button name="quantity" value="{_qty(i.quantity + 1)}" class="small" aria-label="One more">+</button></form>')
    return f"""<div class="card item" data-status="{i.status}" data-name="{e(i.name.lower())}">
      <div><div class="name">{e(i.name)}</div><div class="meta">{" · ".join(meta)}</div></div>
      <div class="left {i.status}">{e(ui.human_left(left, i.status))}</div>
      <div class="bar"><span class="{i.status}" style="width:{pct}%"></span></div>
      <div class="acts"><a class="btn small ghost edit" href="items/{i.product_id}">Edit</a>{stepper}
        <form method="post" action="products/{i.product_id}/adjust?next=pantry"><button name="kind" value="used_up" class="small ghost">Used up</button></form>
        <form method="post" action="products/{i.product_id}/adjust?next=pantry"><button name="kind" value="still_have" class="small ghost">Still have</button></form>
      </div></div>"""


LIVE_JS = """
// Send the card buttons in the background and swap in the updated list, so the page
// keeps its scroll position and filter. Without JS the forms still post normally.
document.addEventListener('submit',async ev=>{const form=ev.target;
  if(!form.closest('#list'))return;ev.preventDefault();
  const fd=new FormData(form),b=ev.submitter;if(b&&b.name)fd.append(b.name,b.value);
  form.querySelectorAll('button').forEach(x=>x.disabled=true);
  try{const r=await fetch(form.action,{method:'POST',body:fd});if(!r.ok)throw new Error(r.status);
    const doc=new DOMParser().parseFromString(await r.text(),'text/html');
    for(const sel of ['#list','.summary']){const a=document.querySelector(sel),n=doc.querySelector(sel);if(a&&n)a.replaceWith(n);}
    window.afterLive&&afterLive();
  }catch(err){if(b&&b.name){const h=document.createElement('input');h.type='hidden';h.name=b.name;h.value=b.value;form.append(h);}form.submit();}
});
"""

PANTRY_JS = """
const chips=[...document.querySelectorAll('[data-f]')],q=document.getElementById('q');
let f=new URLSearchParams(location.search).get('f')||'all';
function apply(){const t=q.value.trim().toLowerCase(),items=[...document.querySelectorAll('#list .item')];
  items.forEach(i=>{i.hidden=!((f==='all'||i.dataset.status===f)&&(!t||i.dataset.name.includes(t)))});
  document.querySelectorAll('#list .group').forEach(g=>{g.hidden=!g.querySelector('.item:not([hidden])')});
  chips.forEach(c=>c.classList.toggle('on',c.dataset.f===f));
  document.getElementById('none').hidden=!items.length||items.some(i=>!i.hidden);}
chips.forEach(c=>c.onclick=()=>{f=c.dataset.f;apply()});q.oninput=apply;apply();window.afterLive=apply;
"""


# ---- Add / edit an item ----------------------------------------------------------

CATEGORIES = ["produce", "meat_seafood", "dairy_eggs", "bakery", "frozen", "pantry_staple", "snack", "beverage",
              "condiment_spice", "deli_prepared", "household", "personal_care", "pet", "other"]
STORES = ["other", "walmart", "costco", "aldi", "farm stand", "garden", "gift"]


def _options(values, selected, label=lambda v: v.replace("_", " ").title(), blank: str | None = None) -> str:
    opts = f'<option value="">{e(blank)}</option>' if blank is not None else ""
    return opts + "".join(f'<option value="{e(v)}"{" selected" if v == selected else ""}>{e(label(v))}</option>'
                          for v in values)


def _storage_options(selected, blank=None) -> str:
    return _options([k for k, _, _ in STORAGE], selected, lambda v: dict((k, f"{i} {l}") for k, l, i in STORAGE)[v], blank)


def _new_item_page(svc: PantryService, error: str = "") -> str:
    today = date.today()
    body = f"""<p style="margin-top:12px"><a href="../pantry">&larr; Pantry</a></p><h2 style="margin-top:6px">Add an item</h2>
      <p class="muted">For things that didn't come on a receipt. Leave the details blank and they're filled in like
      receipt items are.</p>
      {f'<div class="card" style="border-color:var(--bad)">{e(error)}</div>' if error else ""}
      <form method="post" action="../items?next=pantry" class="card form" style="display:grid">
        <label>What is it? <input name="name" required placeholder="e.g. farm eggs, dozen" autocomplete="off"></label>
        <div class="two">
          <label>How many <input name="quantity" type="number" min="0.01" step="any" value="1"></label>
          {_unit_field(placeholder="auto: Claude suggests one")}
          <label>Got it on <input name="purchased_at" type="date" value="{today.isoformat()}" max="{today.isoformat()}"></label>
        </div>
        <div class="two">
          <label>Kept in <select name="storage">{_storage_options("", blank="Figure it out")}</select></label>
          <label>Lasts (days) <span class="muted">optional</span><input name="shelf_life_days" type="number" min="1" placeholder="auto"></label>
        </div>
        <label>From <select name="store">{_options(STORES, "other")}</select></label>
        <div><button class="primary">Add to pantry</button></div>
      </form>"""
    return ui.layout("Pantry · Add item", "pantry", body, base="../")


def _receipt_detail(svc: PantryService, rid: int, note: str = "") -> str | None:
    r = svc.db.receipt(rid)
    if r is None:
        return None
    today = date.today()
    names = "".join(f'<option value="{e(n)}">' for n in svc.db.product_names())
    stores = "".join(f'<option value="{k}"{" selected" if k == r["store"] else ""}>{v}</option>'
                     for k, v in (("aldi", "ALDI"), ("walmart", "Walmart"), ("costco", "Costco"), ("other", "Other")))
    lines = []
    for ln in svc.db.receipt_lines(rid):
        price = f" · ${ln['total_price']:.2f}" if ln["total_price"] else ""
        weight = f" · {ln['weight_lb']:g} lb" if ln["weight_lb"] else ""
        lines.append(
            f"""<div class="card rline"><div class="muted small-note">{e(ln['raw_name'])}{price}{weight}</div>
              <form method="post" action="{rid}/lines/{ln['id']}" class="row">
                <input name="product" list="pantrynames" class="field" value="{e(ln['product'] or '')}"
                  placeholder="Which pantry item?" aria-label="Pantry item" style="flex:1;min-width:0">
                <input name="quantity" type="number" min="0.01" step="any" class="field qty" value="{_qty(ln['quantity'])}"
                  aria-label="Quantity">{f'<span class="muted">{e(ln["unit"])}</span>' if ln["unit"] else ""}
                <button class="small">Save</button></form>
              <form method="post" action="{rid}/lines/{ln['id']}/delete"><button class="small ghost">Remove line</button></form></div>""")
    source = r["source"].replace("email:", "email · ").replace("_api", "").replace("scan", "scanned")
    return f"""<p style="margin-top:12px"><a href="../history">&larr; History</a></p>
      {f'<div class="card" style="border-color:var(--bad)">{e(note)}</div>' if note else ""}
      <h2 style="margin-top:6px">{_store_chip(r['store'])} Receipt, {e(ui.friendly_date(r['purchased_at'], today))}</h2>
      <p class="muted">{e(source)}{f" · ${r['total']:.2f}" if r["total"] else ""}{f" · order {e(r['external_id'])}" if not r['external_id'].startswith(('scan-', 'manual-')) else ""}</p>
      <form method="post" action="{rid}" class="card row">
        <label>Store <select name="store" class="field">{stores}</select></label>
        <label>Date <input type="date" name="purchased_at" class="field" value="{e(r['purchased_at'])}" max="{today.isoformat()}"></label>
        <button class="small">Save</button></form>
      <h3>Items</h3>
      <p class="muted small-note">Point a line at the right pantry item (or type a new one) and it's remembered for
        this store's future receipts.</p>
      <div class="list">{"".join(lines) or '<p class="muted">No lines.</p>'}</div>
      <datalist id="pantrynames">{names}</datalist>
      <form method="post" action="{rid}/delete" style="margin-top:16px"
        onsubmit="return confirm('Delete this whole receipt? Its items come out of the pantry, and anything it checked off goes back on the Shop list.')">
        <button class="ghost">Delete this receipt</button></form>"""


CORRECTION_LABEL = {"used_up": "Marked used up", "tossed": "Marked tossed", "still_have": "Marked still have"}


def _corrections(svc: PantryService, pid: int, unit: str = "") -> str:
    rows = svc.db.product_corrections(pid)[:12]
    if not rows:
        return ""
    today = date.today()
    items = "".join(
        f"""<div class="card entry"><span><b>{e(ui.friendly_date(c['at'], today))}</b>
          <span class="muted">{e(CORRECTION_LABEL.get(c['kind']) or f"Set to {_amount(c['quantity'], unit)} left")}
          {f" · {e(c['note'])}" if c.get('note') else ""}</span></span>
          <form method="post" action="{pid}/corrections/{c['table']}/{c['id']}/delete">
          <button class="small ghost" title="Undo this correction">Undo</button></form></div>"""
        for c in rows)
    return f'<h2>Corrections</h2><p class="muted small-note">Undo one that was a mistake; the estimate recalculates.</p><div class="list">{items}</div>'


def _edit_item_page(svc: PantryService, pid: int) -> str | None:
    p = svc.db.product(pid)
    if p is None:
        return None
    today = date.today()
    current = next((i for i in svc.pantry() if i.product_id == pid), None)
    on_hand = ""
    if current is not None:
        on_hand = (f'<div class="card spread"><span><b>On hand:</b> {e(_amount(current.quantity, current.unit))} · '
                   f'<span class="{current.status}">{e(ui.human_left((current.gone_on - today).days, current.status))}</span></span>'
                   f'<div class="row qtyedit">'
                   f'<form method="post" action="../products/{pid}/quantity?stay=1">'
                   f'<button name="quantity" value="{_qty(max(0, current.quantity - 1))}" class="small" aria-label="One fewer">−</button></form>'
                   f'<form method="post" action="../products/{pid}/quantity?stay=1" class="row">'
                   f'<input name="quantity" type="number" min="0" max="999" step="any" inputmode="decimal" required '
                   f'value="{_qty(current.quantity)}" aria-label="How many are left">'
                   + (f'<span class="muted">{e(current.unit)}</span>' if current.unit else "")
                   + f'<button class="small">Set</button></form>'
                   f'<form method="post" action="../products/{pid}/quantity?stay=1">'
                   f'<button name="quantity" value="{_qty(current.quantity + 1)}" class="small" aria-label="One more">+</button></form>'
                   f'</div></div>')
    history = "".join(
        f"""<div class="card entry"><span><b>{e(ui.friendly_date(h['purchased_at'], today))}</b>
          <span class="muted">{_qty(h['quantity'])} · {e(h['store'].title())} · {e(h['raw_name'])}
          {" · added by hand" if h['source'] == 'manual' else f' · <a href="../receipts/{h["receipt_id"]}">receipt</a>'}</span></span>"""
        + (f'<form method="post" action="{pid}/purchases/{h["item_id"]}/delete"><button class="small ghost">Remove</button></form>'
           if h["source"] == "manual" else "") + "</div>"
        for h in svc.db.product_purchases(pid))
    body = f"""<p style="margin-top:12px"><a href="../pantry">&larr; Pantry</a></p>
      <h2 style="margin-top:6px">{e(p['name'])}</h2>{on_hand}
      <form method="post" action="{pid}" class="card form" style="display:grid;margin-top:12px">
        <label>Name <span class="muted">renaming to an existing item merges the two</span>
          <input name="name" required value="{e(p['name'])}"></label>
        <div class="two">
          <label>Kept in <select name="storage">{_storage_options(p['storage'])}</select></label>
          <label>Lasts (days, unopened) <input name="shelf_life_days" type="number" min="1" value="{p['shelf_life_days']}"></label>
        </div>
        <div class="two">{_unit_field(p['unit'])}
        <label>Category <select name="category">{_options(CATEGORIES, p['category'])}</select></label></div>
        <label class="check"><input type="checkbox" name="is_food" value="1"{" checked" if p['is_food'] else ""}>
          It's food <span class="muted">(non-food items stay out of the pantry list and meal ideas)</span></label>
        <div><button class="primary">Save</button></div>
      </form>
      <h2>Purchases</h2><div class="list">{history or '<p class="muted">None.</p>'}</div>
      {_corrections(svc, pid, p['unit'] or '')}"""
    return ui.layout(f"Pantry · {p['name']}", "pantry", body, base="../")


# ---- History tab ----------------------------------------------------------------

def _store_chip(store: str) -> str:
    icon = {"walmart": "\U0001F7E6", "costco": "\U0001F7E5", "aldi": "\U0001F7E7"}.get(store, "\U0001F9FE")
    return f'<span class="chip">{icon} {e(store.title())}</span>'


# ---- Settings tab ---------------------------------------------------------------

def _costco_card(svc: PantryService) -> str:
    from .sources.costco_api import BOOKMARKLET

    if not svc.s.costco.enabled:
        return '<p class="muted">Costco import is off (<code>costco.enabled</code> in the add-on options).</p>'
    status = svc.db.get_state("costco_status") or ("connected" if svc.costco_token() else "not connected")
    saved = svc.db.get_state("costco_token_saved")
    healthy = status.startswith(("ok", "connected"))
    dot = "fresh" if healthy else "expired"
    since = f" · token saved {e(saved[:10])}" if saved else ""
    return f"""<div class="card"><div class="spread"><span><span class="{dot}">●</span> <b>Costco</b> {e(status)}<span class="muted">{since}</span></span>
      {_job_button(svc, "costco", "Check now", "Checking Costco…", "small", "settings")}</div>
      <details {"" if healthy else "open"}><summary class="muted">{"Re-connect" if svc.costco_token() else "Connect"} Costco</summary>
      <p class="muted">Costco blocks automated sign-in, so you sign in on costco.com in your own browser and give the
      add-on its sign-in token. It renews itself while imports run.</p>
      <ol class="muted">
        <li>Drag this to your bookmarks bar: <a href="{e(BOOKMARKLET)}"><b>Pantry: copy Costco token</b></a></li>
        <li>Sign in at <a href="https://www.costco.com" target="_blank" rel="noopener">costco.com</a>, then click the bookmark.</li>
        <li>Paste it here:</li></ol>
      <form method="post" action="costco/connect?next=settings" class="row" style="display:flex">
        <input name="token" type="password" autocomplete="off" placeholder="paste token" required style="flex:1">
        <button class="primary">Save</button></form></details></div>"""


# ---- Recipe page ----------------------------------------------------------------

COOK_JS = """
let lock=null;const b=document.getElementById('cook'),note=document.getElementById('cooknote');
function off(){lock=null;document.body.classList.remove('cooking');b.textContent='\U0001F373 Cook mode'}
b.onclick=async()=>{
  if(lock){await lock.release();off();return}
  document.body.classList.add('cooking');b.textContent='Exit cook mode';
  try{lock=await navigator.wakeLock.request('screen');lock.addEventListener('release',off);note.textContent='Screen will stay on.'}
  catch(err){note.textContent='Bigger text is on, but this browser won\\'t keep the screen awake here.'}
};
"""


def _plan_form(action: str, meal_type: str | None) -> str:
    today = date.today()
    types = "".join(f'<option{" selected" if t == (meal_type or "Dinner") else ""}>{t}</option>'
                    for t in ("Breakfast", "Lunch", "Dinner", "Snack"))
    return (f'<form method="post" action="{action}" class="row plan">'
            f'<input type="date" name="date" required min="{today.isoformat()}" value="{(today + timedelta(days=1)).isoformat()}" aria-label="Day">'
            f'<select name="meal_type" aria-label="Meal">{types}</select>'
            f'<button class="small primary">\U0001F4C5 Plan it</button></form>')


def _cookbook_page(svc: PantryService, search: str = "", note: str = "") -> str:
    recipes = svc.db.cookbook(search)
    cards = "".join(
        f'<div class="card meal"><h3><a href="cookbook/{r["id"]}">{e(r["name"])}</a></h3>'
        f'<div class="row">' + (f'<span class="badge">⏱ {r["prep_minutes"]} min</span>' if r["prep_minutes"] else "")
        + (f'<span class="badge">\U0001F465 {r["servings"]}</span>' if r["servings"] else "")
        + (f'<span class="badge">{e(r["meal_type"])}</span>' if r["meal_type"] else "") + '</div>'
        + (f'<p>{e(r["description"])}</p>' if r["description"] else "")
        + f'<p class="muted small-note">{e(", ".join(r["ingredients"][:8]))}{"…" if len(r["ingredients"]) > 8 else ""}</p>'
        + _plan_form(f"cookbook/{r['id']}/plan", r["meal_type"]) + '</div>'
        for r in recipes)
    empty = ('<div class="card"><p class="muted">No recipes yet. Add one here, tell your Claude "save this recipe", '
             'or tap "Save to cookbook" on a meal you liked.</p></div>') if not search else '<p class="muted">Nothing matches.</p>'
    return f"""<p style="margin-top:12px"><a href="./">&larr; Meals</a></p>
      <div class="spread"><h2>\U0001F4D6 Cookbook</h2><a class="btn primary" href="cookbook/new">+ Add recipe</a></div>
      {f'<div class="card" style="border-color:var(--accent)">{e(note)}</div>' if note else ""}
      <form class="toolbar" method="get" action="cookbook"><input type="search" name="q" value="{e(search)}"
        placeholder="Search recipes or ingredients…" aria-label="Search"></form>
      {f'<div class="meals">{cards}</div>' if cards else empty}"""


def _recipe_form(r: dict | None = None, error: str = "") -> str:
    r = r or {}
    types = "".join(f'<option{" selected" if t == r.get("meal_type") else ""}>{t}</option>'
                    for t in ("Breakfast", "Lunch", "Dinner", "Snack"))
    action = f'{r["id"]}' if r.get("id") else "../cookbook"
    return f"""<p style="margin-top:12px"><a href="../cookbook">&larr; Cookbook</a></p>
      <h2 style="margin-top:6px">{"Edit recipe" if r.get("id") else "Add a recipe"}</h2>
      {f'<div class="card" style="border-color:var(--bad)">{e(error)}</div>' if error else ""}
      <form method="post" action="{action}" class="card form">
        <label>Name <input name="name" required value="{e(r.get("name", ""))}" placeholder="e.g. Grandma's lasagna"></label>
        <label>About it <span class="muted">optional</span><input name="description" value="{e(r.get("description", ""))}"></label>
        <label>Ingredients <span class="muted">one per line, with amounts</span>
          <textarea name="ingredients" rows="8" required placeholder="1 lb ground beef&#10;1 jar marinara">{e(chr(10).join(r.get("ingredients", [])))}</textarea></label>
        <label>Steps <span class="muted">one per line</span>
          <textarea name="steps" rows="8" placeholder="Brown the beef, 8 min.&#10;Layer and bake at 375F for 45 min.">{e(chr(10).join(r.get("steps", [])))}</textarea></label>
        <div class="two"><label>Serves <input name="servings" type="number" min="1" value="{r.get("servings") or ""}"></label>
          <label>Minutes <input name="prep_minutes" type="number" min="1" value="{r.get("prep_minutes") or ""}"></label></div>
        <label>Usually for <select name="meal_type"><option value="">Any meal</option>{types}</select></label>
        <div><button class="primary">Save recipe</button></div></form>"""


def _cookbook_recipe_page(r: dict, note: str = "") -> str:
    ingredients = "".join(f'<label><input type="checkbox"><span>{e(x)}</span></label>' for x in r["ingredients"])
    steps = ('<ol class="steps">' + "".join(f"<li>{e(s)}</li>" for s in r["steps"]) + "</ol>") if r["steps"] else \
        '<p class="muted">No steps saved; Claude writes them when it\'s planned.</p>'
    meta = " · ".join(x for x in (f"⏱ {r['prep_minutes']} min" if r["prep_minutes"] else "",
                                  f"Serves {r['servings']}" if r["servings"] else "", r["meal_type"] or "",
                                  f"from {r['source']}" if r["source"] else "") if x)
    return f"""<p class="noprint" style="margin-top:12px"><a href="../cookbook">&larr; Cookbook</a></p>
      {f'<div class="card" style="border-color:var(--bad)">{e(note)}</div>' if note else ""}
      <div class="hero"><h1>{e(r["name"])}</h1>{f'<p>{e(r["description"])}</p>' if r["description"] else ""}
        <p class="muted">{e(meta)}</p>
        <div class="noprint">{_plan_form(f"{r['id']}/plan", r["meal_type"])}</div></div>
      <div class="recipe"><section><h2>Ingredients</h2><div class="ingredients">{ingredients}</div></section>
        <section><h2>Method</h2>{steps}</section></div>
      <div class="row noprint" style="margin-top:16px"><a class="btn ghost" href="{r['id']}/edit">Edit</a>
        <form method="post" action="{r['id']}/delete" onsubmit="return confirm('Delete this recipe from the cookbook?')">
        <button class="ghost">Delete</button></form></div>"""


async def _change_page(svc: PantryService, day: str, meal_type: str, note: str = "") -> str:
    """One meal slot: swap it (cookbook or ask Claude), move it, skip it, or say not for us."""
    today = date.today()
    current, sid, pending = None, None, False
    try:
        current = next((p for p in await svc.beacon.meal_plan()
                        if p.get("date") == day and p.get("meal_type") == meal_type), None)
    except Exception:
        current = None
    if current is not None:
        sid = next((r["id"] for r in svc.db.suggestions("accepted") if r["beacon_entry_id"] == current.get("id")), None)
        name = current.get("name") or "(unnamed)"
    else:
        idea = next((r for r in svc.db.suggestions("pending") if r["date"] == day and r["meal_type"] == meal_type), None)
        sid, pending, name = (idea["id"], True, idea["name"]) if idea else (None, False, None)
    when = f"{ui.friendly_date(day, today)} · {meal_type}"
    hidden = f'<input type="hidden" name="date" value="{e(day)}"><input type="hidden" name="meal_type" value="{e(meal_type)}">'
    recipes = "".join(f'<option value="{e(r["name"])}">{e(r["name"])}</option>' for r in svc.db.cookbook())
    head = (f'<h2 style="margin-top:6px">{e(name)}</h2><p class="muted">{e(when)}'
            + (" · idea, not on the plan yet" if pending else "") + "</p>"
            + '<div class="row">'
            + (f'<a class="btn ghost small" href="recipes/{sid}">See the recipe</a>' if sid else "")
            + (f'<form method="post" action="suggestions/{sid}/accept?next="><button class="primary small">Add to Beacon</button></form>'
               if pending else "") + "</div>") if name else \
        f'<h2 style="margin-top:6px">Nothing planned</h2><p class="muted">{e(when)}</p>'
    swap_cookbook = (f'<form method="post" action="change/replace" class="row">{hidden}'
                     f'<select name="recipe" class="field" style="flex:1;min-width:0">{recipes}</select>'
                     f'<button class="primary small" data-busy="Planning…">Use this</button></form>') if recipes else \
        '<p class="muted">Your cookbook is empty. <a href="cookbook/new">Add a recipe</a></p>'
    keep = ""
    if name:
        keep = f"""<section class="card"><h3>Not this time</h3>
          <form method="post" action="change/move" class="row plan">{hidden}
            <input type="date" name="new_date" required min="{today.isoformat()}" aria-label="New day">
            <button class="small">Move it</button></form>
          <form method="post" action="change/skip" class="choice">{hidden}
            <button class="ghost">Skip this day</button>
            <span class="muted small-note">Off the plan, but it can still be suggested another time.</span></form>
          {f'<form method="post" action="suggestions/{sid}/reject?next=" class="choice"><button class="ghost">Not for us</button><span class="muted small-note">Don\'t suggest it again.</span></form>' if pending else ""}
        </section>"""
    return f"""<p style="margin-top:12px"><a href="./">&larr; Meals</a></p>
      {f'<div class="card" style="border-color:var(--bad)">{e(note)}</div>' if note else ""}
      {head}
      <section class="card"><h3>{"Swap it for" if name else "Plan something"}</h3>
        <p class="muted small-note" style="margin-top:0">From your cookbook</p>{swap_cookbook}
        <p class="muted small-note">Or ask Claude for something else</p>
        <form method="post" action="change/replace" class="row">{hidden}
          <input name="request" required class="field" placeholder="e.g. something vegetarian, use the chicken"
            style="flex:1;min-width:0">
          <button class="primary small" data-busy="Asking Claude…">Ask</button></form>
        <p class="muted small-note">The new meal goes straight on the plan, and the Shop list follows: the old meal's
          ingredients come off and the new one's go on.</p></section>
      {keep}"""


def _recipe_page(svc: PantryService, sid: int) -> str | None:
    found = svc.db.get_suggestion(sid)
    if not found:
        return None
    row, idea = found
    today = date.today()
    badges = [f"⏱ about {idea.prep_minutes} min"] + ([f"\U0001F465 serves {idea.servings}"] if idea.servings else [])
    skipped = row["status"] == "expired" and row["decided_at"]  # skipped by someone, not just out of date
    on_plan = {"accepted": "\U0001F4C5 On the Beacon plan", "pending": "\U0001F914 Waiting for a decision",
               "rejected": "Not for us", "expired": "Skipped" if skipped else "Expired"}.get(row["status"], row["status"])
    made_q = ""
    if row["status"] == "accepted" and idea.date <= today.isoformat():
        made_q = f'<div class="noprint" style="margin-top:12px"><b>Did you make it?</b> {_made_buttons(row, "recipe", "../")}</div>'
    decide = ""
    if row["status"] == "pending":  # reviewing an idea: decide right here
        decide = (f'<div class="decide noprint">'
                  f'<form method="post" action="../suggestions/{sid}/accept?next="><button class="primary">Add to Beacon</button></form>'
                  f'<form method="post" action="../suggestions/{sid}/skip?next="><button class="ghost" title="Not this time; it can be suggested again">Skip</button></form>'
                  f'<form method="post" action="../suggestions/{sid}/reject?next="><button class="ghost" title="Don\'t suggest it again">Not for us</button></form>'
                  f'</div>')
    ingredients = "".join(f'<label><input type="checkbox"><span>{e(x)}</span></label>' for x in idea.ingredients)
    if idea.steps:
        method = '<ol class="steps">' + "".join(f"<li>{e(s)}</li>" for s in idea.steps) + "</ol>"
    else:
        method = (f'<div class="noprint"><p>This idea was saved before Pantry Agent wrote full recipes.</p>'
                  f'<form method="post" action="{sid}/write"><button class="primary">Write the recipe</button></form>'
                  '<p class="muted">Takes about 20 seconds.</p></div>')
    extras = []
    if idea.uses_up:
        extras.append(f"<p><b>Uses up</b> {''.join(f'<span class=chip>{e(x)}</span> ' for x in idea.uses_up)}</p>")
    if idea.uses_some:
        units = {i.name.lower(): i.unit for i in svc.pantry() if i.unit}
        some = "".join(f'<span class="chip">{e(u.item)} <span class="amt">· {e(f"{u.amount:g} {units.get(u.item.lower(), chr(32))}".strip())}</span></span> '
                       for u in idea.uses_some)
        extras.append(f"<p><b>Uses from the pantry</b> {some}</p>")
    if idea.missing_items:
        extras.append(f"<p><b>\U0001F6D2 Need to buy</b> {''.join(f'<span class=\"chip warn\">{e(x)}</span> ' for x in idea.missing_items)}</p>")
    body = f"""<p class="noprint" style="margin-top:14px"><a href="../">&larr; Pantry</a></p>
      <div class="hero"><div class="when">{MEAL_ICON.get(idea.meal_type, "")} {e(ui.friendly_date(idea.date, today))} · {e(idea.meal_type)}</div>
      <h1>{e(idea.name)}</h1>
      <div class="row muted">{" · ".join(e(b) for b in badges)} · {e(on_plan)}</div>
      {decide}{made_q}
      <p style="margin-top:10px">{e(idea.description)}</p>
      <div class="row noprint" style="margin-top:10px"><button id="cook" class="primary">\U0001F373 Cook mode</button>
        <button type="button" onclick="print()" class="ghost">Print</button>
        <form method="post" action="{sid}/save"><button class="ghost">\U0001F4D6 Save to cookbook</button></form>
        {f'<a class="btn ghost" href="../change?date={idea.date}&amp;meal_type={idea.meal_type}">Change this meal…</a>' if row["status"] in ("pending", "accepted") else ""}
        <span id="cooknote" class="muted"></span></div></div>
      <div class="recipe" style="margin-top:14px">
        <div class="card ingredients"><h2 style="margin-top:0">Ingredients</h2>{ingredients or '<p class="muted">None listed.</p>'}</div>
        <div class="card"><h2 style="margin-top:0">Steps</h2>{method}</div></div>
      {f'<div class="card" style="margin-top:14px">{"".join(extras)}</div>' if extras else ""}"""
    return ui.bare_page(idea.name, body, COOK_JS if idea.steps else "")


# ---- app ----------------------------------------------------------------------------

def create_app(svc: PantryService) -> FastAPI:
    app = FastAPI(title="Pantry Agent", docs_url=None, redoc_url=None)

    def back(request: Request) -> RedirectResponse:
        """Back to the tab the action came from (?next=), under HA ingress's prefix
        (X-Ingress-Path). A relative URL would resolve against the form's URL instead."""
        nxt = request.query_params.get("next", "")
        nxt = nxt if nxt in NEXT_TABS else ""
        return RedirectResponse(request.headers.get("X-Ingress-Path", "").rstrip("/") + "/" + nxt, status_code=303)

    # ---- pages ----

    @app.get("/", response_class=HTMLResponse)
    async def meals_tab() -> str:
        today = date.today()
        items = svc.pantry()
        status_by_name = {i.name.lower(): i.status for i in items}
        units = {i.name.lower(): i.unit for i in items if i.unit}
        cards = "".join(_meal_card(svc, r, status_by_name, today, units) for r in
                        sorted(svc.db.suggestions("pending"), key=lambda r: (r["date"], MEAL_ORDER.get(r["meal_type"], 9))))
        # Meals waiting for "did you make it?": earlier days, plus today's after 5pm.
        now = datetime.now()
        waiting = [r for r in svc.db.meals_awaiting_outcome(before="", through=today.isoformat())
                   if r["date"] < today.isoformat() or now.hour >= 17][:6]
        ask = (f'<h2 id="confirm">Did you make these?</h2><div class="list">{_confirm_cards(svc, waiting, today, "")}</div>'
               if waiting else "")
        body = ask + f"""<div class="spread"><h2>Meal plan <a class="btn small ghost" href="cookbook" style="vertical-align:middle">\U0001F4D6 Cookbook</a></h2>
            </div>
          <form method="post" action="run/suggest?next=" class="planbar">
            <input name="instructions" class="field" maxlength="300" autocomplete="off"
              placeholder="Anything special this time? e.g. no fish, quick meals, use the chicken"
              aria-label="One-off instructions for this run">
            <div class="row"><select name="meals" class="field" aria-label="How many meals for next week">
                <option value="">Every open slot</option><option value="3">3 meals</option>
                <option value="4">4 meals</option><option value="5">5 meals</option></select>
              {_job_submit(svc, "plan_week", "\U0001F5D3️ Plan next week", "Planning next week…", "")}
              {_job_submit(svc, "suggest", "✨ Suggest meals", "Thinking up meals…", "primary")}</div>
            {"".join(f'<span class="muted small-note">Last {lbl} failed: {e(svc.job_errors[j])}</span>'
                     for j, lbl in (("plan_week", "plan"), ("suggest", "run"))
                     if svc.job_errors.get(j) and not svc.jobs.get(j))}</form>
          {await _week(svc, today)}
          <h2 id="ideas">Ideas waiting for you</h2>
          {f'<div class="meals">{cards}</div>' if cards else '<div class="card"><p class="muted">No ideas waiting. Suggest some, or they\'ll arrive at the usual time.</p></div>'}"""
        return ui.layout("Pantry · Meals", "", body, _summary(svc, items, today), WEEK_JS)

    @app.get("/pantry", response_class=HTMLResponse)
    async def pantry_tab() -> str:
        today = date.today()
        items = [i for i in svc.pantry() if i.is_food]
        groups = []
        for key, label, icon in STORAGE:
            mine = [i for i in items if i.storage == key]
            if mine:
                groups.append(f'<section class="group"><h2>{icon} {label} <span class="muted">({len(mine)})</span></h2>'
                              f'<div class="items">{"".join(_pantry_item(i, today) for i in mine)}</div></section>')
        filters = "".join(f'<button type="button" class="chip" data-f="{k}">{lbl}</button>' for k, lbl in
                          [("all", "All"), ("use_soon", "Use soon"), ("fresh", "Fresh"),
                           ("likely_out", "Probably gone"), ("expired", "Expired")])
        body = f"""<div class="toolbar"><input id="q" type="search" placeholder="Search the pantry…" aria-label="Search">
            <a class="btn primary" href="items/new">+ Add item</a>
            <a class="btn" href="scan?mode=add">\U0001F4F7 Scan</a>
            <a class="btn" href="receipts/scan">\U0001F9FE Receipt</a>
            <div class="row">{filters}</div></div>
          <div id="list">{"".join(groups) or '<div class="card"><p class="muted">No purchases yet. They appear as receipts come in.</p></div>'}</div>
          <p id="none" class="muted" hidden>Nothing matches.</p>
          <p class="muted" style="margin-top:20px">Expired items disappear {svc.s.drop_expired_after_days} days after they
          expire (<code>drop_expired_after_days</code>); purchase history is kept for learning.</p>"""
        return ui.layout("Pantry · Pantry", "pantry", body, _summary(svc, svc.pantry(), today), PANTRY_JS + LIVE_JS)

    @app.get("/scan", response_class=HTMLResponse)
    async def scan_page() -> str:
        return ui.layout("Pantry · Scan", "scan", _scan_page(svc), "", SCAN_JS)

    @app.post("/scan/decode")
    async def scan_decode(image: UploadFile = File(...)):
        data = await image.read(12 * 1024 * 1024 + 1)
        if len(data) > 12 * 1024 * 1024:
            return JSONResponse({"message": "That photo is too large"}, status_code=413)
        try:
            codes = await asyncio.to_thread(barcodes.decode, data)
        except Exception as err:  # not an image, or a format Pillow can't read (e.g. HEIC)
            log.info("barcode decode failed: %s", err)
            return JSONResponse({"codes": [], "message": "Couldn't read that image"})
        return JSONResponse({"codes": codes})

    @app.post("/scan/lookup")
    async def scan_lookup(code: str = Form(...)):
        try:
            return JSONResponse(await svc.lookup_barcode(code))
        except ValueError as err:
            return JSONResponse({"message": str(err)}, status_code=400)

    @app.post("/scan/apply")
    async def scan_apply(code: str = Form(...), mode: str = Form(...), name: str = Form(""),
                         quantity: float = Form(1)):
        try:
            return JSONResponse({"ok": True, "message": await svc.scan_apply(code, mode, name, quantity)})
        except ValueError as err:
            return JSONResponse({"ok": False, "message": str(err)}, status_code=400)

    @app.get("/shop", response_class=HTMLResponse)
    async def shop_tab() -> str:
        try:
            await svc.refresh_shopping_list()
        except Exception:
            log.exception("refreshing the shopping list failed")
        return ui.layout("Pantry · Shop", "shop", _shop_page(svc), _summary(svc, svc.pantry(), date.today()),
                         SHOP_JS + LIVE_JS)

    @app.post("/shop/refresh")
    async def shop_refresh(request: Request):
        await svc.refresh_shopping_list()
        return back(request)

    @app.post("/shop/items")
    async def shop_add(request: Request, name: str = Form(...), quantity: float = Form(1), store: str = Form("")):
        try:
            svc.add_to_shopping_list(name, quantity, store=store or None)
        except ValueError:
            pass
        return back(request)

    @app.post("/shop/done")
    async def shop_done(request: Request):
        svc.done_shopping()
        return back(request)

    @app.post("/shop/suggestions/accept-all")
    async def shop_accept_all(request: Request):
        kind = request.query_params.get("kind", "")
        for r in svc.db.shopping_items():
            if r["status"] == "suggested" and (not kind or (r["source"] == "deal") == (kind == "deal")):
                svc.answer_grocery_suggestion(r["id"], True)
        return back(request)

    @app.post("/shop/{item_id}/move")
    async def shop_move(request: Request, item_id: int, store: str = Form(...)):
        svc.move_shopping_item(item_id, store)
        return back(request)

    @app.post("/shop/{item_id}/answer")
    async def shop_answer(request: Request, item_id: int, accept: int = Form(...)):
        svc.answer_grocery_suggestion(item_id, bool(accept))
        return back(request)

    @app.post("/shop/{item_id}")
    async def shop_item(request: Request, item_id: int, result: str = Form(...)):
        svc.report_cart_item(item_id, result)
        return back(request)

    @app.get("/history", response_class=HTMLResponse)
    async def history_tab() -> str:
        today = date.today()
        confirm = svc.db.meals_awaiting_outcome(before="", through=today.isoformat())
        confirm_html = _confirm_cards(svc, confirm, today, "history")
        recent = svc.db.query("SELECT * FROM meal_suggestions WHERE status = 'accepted' AND date <= ? "
                              "AND made IS NOT NULL ORDER BY date DESC LIMIT 30", (today.isoformat(),))
        meals = "".join(
            f"""<div class="card entry past-meal"><span>{MEAL_ICON.get(r["meal_type"], "")} <b><a href="recipes/{r['id']}">{e(r['name'])}</a></b>
              <span class="muted">{e(ui.friendly_date(r['date'], today))}</span><br>{_made_badge(r, today)}</span>
              <span class="stack">{_made_buttons(r, "history")}{ui.stars(r['id'], r['rating'], 'history') if r['made'] == 1 else ""}</span></div>"""
            for r in recent)
        receipts = svc.db.query("SELECT r.id, r.store, r.purchased_at, r.source, COUNT(i.id) AS n, r.total FROM receipts r "
                                "LEFT JOIN purchase_items i ON i.receipt_id = r.id GROUP BY r.id "
                                "ORDER BY r.purchased_at DESC LIMIT 30")
        rec = "".join(
            f"""<div class="card entry"><span>{_store_chip(r['store'])} <b><a href="receipts/{r['id']}">{e(ui.friendly_date(r['purchased_at'], today))}</a></b>
              <span class="muted">{r['n']} item{'s' if r['n'] != 1 else ''}{f" · ${r['total']:.2f}" if r['total'] else ""}</span></span>
              <span class="muted">{e(r['source'].replace('email:', 'email · ').replace('_api', '').replace('scan', 'scanned'))}</span></div>"""
            for r in receipts)
        body = ((f'<h2 id="confirm">Did you make these?</h2><div class="list">{confirm_html}</div>' if confirm_html else "")
                + f'<h2>Recent meals</h2><p class="muted small-note">Change an answer any time; the pantry follows.</p>'
                  f'<div class="list">{meals or "<p class=muted>Meals you\'ve answered show up here.</p>"}</div>'
                + f'<h2>Recent receipts</h2><div class="list">{rec or "<p class=muted>None yet.</p>"}</div>')
        return ui.layout("Pantry · History", "history", body, _summary(svc, svc.pantry(), today))

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_tab() -> str:
        today = date.today()
        alerts = "".join(f'<div class="card" style="border-color:var(--bad)">⚠️ {e(a)}</div>' for a in svc.problems())
        accounts = "".join(
            f'<div class="spread"><span><b>{e(a.name)}</b> <span class="muted">{e(", ".join(a.stores))}</span></span>'
            f'<span class="muted">checked through {e(svc.db.get_state("email_since:" + a.name) or "never")}</span></div>'
            for a in svc.s.email_accounts) or '<p class="muted">No email accounts configured.</p>'
        conns = svc.oauth.connections() if svc.oauth else []
        people = "".join(
            f"""<div class="spread"><span><b>{e(c['person'])}</b> <span class="muted">{e(c['client_name'])} · since
              {datetime.fromtimestamp(c['since']).strftime('%b %d')}</span></span>
              <form method="post" action="connections/disconnect?next=settings"><input type="hidden" name="client_id" value="{e(c['client_id'])}">
              <input type="hidden" name="person" value="{e(c['person'])}"><button class="small ghost">Disconnect</button></form></div>"""
            for c in conns)
        if svc.oauth:
            claude = people or (f'<p class="muted">Nobody connected yet. In Claude, add a custom connector: '
                                f'<code>{e(svc.s.mcp.public_url.rstrip("/"))}/mcp</code></p>')
        elif not svc.s.mcp.enabled:
            claude = '<p class="muted">Claude connector is off (<code>mcp.enabled</code>).</p>'
        else:
            claude = ('<p><span class="expired">●</span> The connector is enabled but not running. Check '
                      '<code>mcp.public_url</code> and <code>mcp.ha_public_url</code> (both https) and the add-on log.</p>')
        notify = {"all": "all notifications", "alerts_only": "alerts only (Claude handles meals)",
                  "off": "off"}[svc.s.ha_notifications]
        body = f"""{alerts}
          <h2>Receipts</h2><div class="card stack">
            <div class="row"><a class="btn primary" href="receipts/scan">\U0001F9FE Scan receipts</a>
              <span class="muted small-note">Live camera (long receipts in sections), photos or files.</span></div>
            <form method="post" action="receipts" enctype="multipart/form-data" class="row">
              <input type="file" name="files" accept="image/*,application/pdf" multiple required>
              <select name="store" class="field">{"".join(f'<option value="{k}">{v}</option>' for k, v in RECEIPT_STORES)}</select>
              <select name="mode" class="field"><option value="separate">Each file is its own receipt</option>
                <option value="one">All files are parts of one long receipt</option></select>
              <button class="primary">Upload</button></form>
            <p class="muted">Photo or PDF of any store receipt. Files dropped in {e(svc.s.receipts_dir)} are read too.</p></div>
          <h2>Email</h2><div class="card stack">{accounts}
            {_job_button(svc, "email", "Check email now", "Checking email…", "small", "settings")}</div>
          <h2>Costco</h2>{_costco_card(svc)}
          <h2>Claude</h2><div class="card stack">{claude}</div>
          <h2>How it behaves</h2><div class="card stack muted">
            <p>Phone notifications: <b>{e(notify)}</b> (<code>ha_notifications</code>)</p>
            <p>New meal ideas daily at {e(svc.s.suggest_at)} for the next {svc.s.plan_days_ahead} days
              ({e(", ".join(svc.s.meal_types))}); "did you make it?" at {e(svc.s.meal_followup_at)}.</p>
            <p>Expired items are hidden after {svc.s.drop_expired_after_days} days.</p></div>"""
        return ui.layout("Pantry · Settings", "settings", body, _summary(svc, svc.pantry(), today))

    @app.get("/recipes/{sid}", response_class=HTMLResponse)
    async def recipe(sid: int):
        page = _recipe_page(svc, sid)
        return HTMLResponse(page) if page else HTMLResponse(ui.bare_page("Not found", "<p>No such meal.</p>"), 404)

    # ---- actions ----

    @app.post("/recipes/{sid}/save")
    async def save_to_cookbook(request: Request, sid: int):
        if not svc.db.get_suggestion(sid):
            return to(request, "")
        rid = await svc.save_suggestion_to_cookbook(sid, source="saved from a meal idea")
        return to(request, f"cookbook/{rid}")

    @app.get("/cookbook", response_class=HTMLResponse)
    async def cookbook(q: str = "") -> str:
        return ui.layout("Pantry · Cookbook", "", _cookbook_page(svc, q))

    @app.get("/cookbook/new", response_class=HTMLResponse)
    async def cookbook_new() -> str:
        return ui.layout("Pantry · Add a recipe", "", _recipe_form(), base="../")

    def _lines(text: str) -> list[str]:
        import re as _re
        return [_re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", ln).strip() for ln in text.splitlines() if ln.strip()]

    async def _save_form(request: Request, rid: int | None):
        f = await request.form()
        num = lambda k: int(f.get(k)) if str(f.get(k) or "").strip().isdigit() else None  # noqa: E731
        try:
            new_id = await svc.save_recipe(
                name=str(f.get("name", "")), description=str(f.get("description", "")),
                ingredients=_lines(str(f.get("ingredients", ""))), steps=_lines(str(f.get("steps", ""))),
                servings=num("servings"), prep_minutes=num("prep_minutes"),
                meal_type=str(f.get("meal_type") or "") or None, source="panel")
        except ValueError as err:
            draft = {"id": rid, "name": f.get("name", ""), "description": f.get("description", ""),
                     "ingredients": _lines(str(f.get("ingredients", ""))), "steps": _lines(str(f.get("steps", "")))}
            return HTMLResponse(ui.layout("Pantry · Recipe", "", _recipe_form(draft, f"Not saved: {err}"), base="../"),
                                status_code=400)
        if rid is not None and new_id != rid:  # renamed: the old entry goes
            svc.db.delete_cookbook_recipe(rid)
        return to(request, f"cookbook/{new_id}")

    @app.post("/cookbook")
    async def cookbook_add(request: Request):
        return await _save_form(request, None)

    @app.get("/cookbook/{rid}", response_class=HTMLResponse)
    async def cookbook_recipe(rid: int, err: str = ""):
        r = svc.db.cookbook_recipe(rid)
        if r is None:
            return HTMLResponse(ui.bare_page("Not found", "<p>No such recipe.</p>"), 404)
        return HTMLResponse(ui.layout(f"Pantry · {r['name']}", "", _cookbook_recipe_page(r, err[:300]), base="../"))

    @app.get("/cookbook/{rid}/edit", response_class=HTMLResponse)
    async def cookbook_edit(rid: int):
        r = svc.db.cookbook_recipe(rid)
        if r is None:
            return HTMLResponse(ui.bare_page("Not found", "<p>No such recipe.</p>"), 404)
        page = _recipe_form(r).replace('action="' + str(rid) + '"', 'action="../' + str(rid) + '"')
        return HTMLResponse(ui.layout("Pantry · Edit recipe", "", page.replace('href="../cookbook"', 'href="../../cookbook"'),
                                      base="../../"))

    @app.post("/cookbook/{rid}")
    async def cookbook_save(request: Request, rid: int):
        return await _save_form(request, rid)

    @app.post("/cookbook/{rid}/delete")
    async def cookbook_delete(request: Request, rid: int):
        svc.db.delete_cookbook_recipe(rid)
        return to(request, "cookbook")

    @app.post("/cookbook/{rid}/plan")
    async def cookbook_plan(request: Request, rid: int, date_: str = Form(..., alias="date"),
                            meal_type: str = Form("Dinner")):
        try:
            await svc.plan_recipe(rid, date_, meal_type)
        except ValueError as err:
            return to(request, f"cookbook/{rid}?err={quote('Not planned: ' + str(err))}")
        return to(request, "")

    @app.post("/recipes/{sid}/write")
    async def write_recipe(request: Request, sid: int):
        try:
            await svc.ensure_recipe(sid)
        except Exception:
            log.exception("writing the recipe for meal %s failed", sid)
        prefix = request.headers.get("X-Ingress-Path", "").rstrip("/")
        return RedirectResponse(f"{prefix}/recipes/{sid}", status_code=303)

    @app.post("/suggestions/{sid}/accept")
    async def accept(request: Request, sid: int):
        await svc.decide(sid, True)
        return back(request)

    @app.post("/suggestions/{sid}/skip")
    async def skip(request: Request, sid: int):
        """Not this time: neutral (no dislike learned), unlike reject."""
        await svc.skip_idea(sid)
        return back(request)

    def slot(day: str, meal_type: str) -> tuple[str, str] | None:
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            return None
        return (day, meal_type) if meal_type in svc.MEAL_TYPES else None

    @app.get("/change", response_class=HTMLResponse)
    async def change(date_: str = Query("", alias="date"), meal_type: str = "Dinner", err: str = ""):
        s = slot(date_, meal_type)
        if s is None:
            return HTMLResponse(ui.bare_page("Not found", "<p>Pick a meal from the Meals tab.</p>"), 404)
        return HTMLResponse(ui.layout("Pantry · Change a meal", "", await _change_page(svc, *s, err[:300])))

    def back_to_change(request: Request, s, err: str):
        return to(request, f"change?date={s[0]}&meal_type={s[1]}&err={quote(err)}")

    @app.post("/change/replace")
    async def change_replace(request: Request, date_: str = Form(..., alias="date"), meal_type: str = Form(...),
                             recipe: str = Form(""), request_text: str = Form("", alias="request")):
        s = slot(date_, meal_type)
        if s is None:
            return to(request, "")
        try:
            await svc.replace_planned_meal(*s, recipe=recipe, request=request_text)
        except ValueError as err:
            return back_to_change(request, s, f"Not changed: {err}")
        return to(request, "")

    @app.post("/change/skip")
    async def change_skip(request: Request, date_: str = Form(..., alias="date"), meal_type: str = Form(...)):
        s = slot(date_, meal_type)
        if s is not None:
            await svc.remove_planned_meal(*s)
        return to(request, "")

    @app.post("/change/move")
    async def change_move(request: Request, date_: str = Form(..., alias="date"), meal_type: str = Form(...),
                          new_date: str = Form(...)):
        s = slot(date_, meal_type)
        if s is None:
            return to(request, "")
        entry = next((p for p in await svc.beacon.meal_plan() if p.get("date") == s[0] and p.get("meal_type") == s[1]), None)
        idea = next((r for r in svc.db.suggestions("pending") if r["date"] == s[0] and r["meal_type"] == s[1]), None)
        try:
            if entry is not None:
                await svc.move_meal(new_date=new_date, entry_id=entry.get("id"))
            elif idea is not None:
                await svc.move_meal(new_date=new_date, suggestion_id=idea["id"])
        except ValueError as err:
            return back_to_change(request, s, f"Not moved: {err}")
        return to(request, "")

    @app.post("/suggestions/{sid}/reject")
    async def reject(request: Request, sid: int):
        await svc.decide(sid, False)
        return back(request)

    @app.post("/suggestions/{sid}/rate")
    async def rate(request: Request, sid: int, rating: int = Form(...)):
        svc.db.rate_suggestion(sid, max(1, min(5, rating)))
        return back(request)

    @app.post("/meals/{sid}/made")
    async def meal_made(request: Request, sid: int, made: int = Form(...)):
        await svc.report_meal(sid, bool(made), by="panel")
        if request.query_params.get("next") == "recipe":
            return to(request, f"recipes/{sid}")
        return back(request)

    @app.post("/meals/{sid}/reset")
    async def meal_reset(request: Request, sid: int):
        await svc.reset_meal(sid)
        if request.query_params.get("next") == "recipe":
            return to(request, f"recipes/{sid}")
        return back(request)

    @app.post("/products/{pid}/adjust")
    async def adjust(request: Request, pid: int, kind: str = Form(...)):
        if kind in ("used_up", "tossed", "still_have"):
            svc.db.add_adjustment(pid, kind)
            await svc.publish_sensors()
        return back(request)

    def to(request: Request, path: str) -> RedirectResponse:
        return RedirectResponse(request.headers.get("X-Ingress-Path", "").rstrip("/") + "/" + path, status_code=303)

    @app.get("/items/new", response_class=HTMLResponse)
    async def new_item() -> str:
        return _new_item_page(svc)

    @app.post("/items")
    async def add_item(request: Request, name: str = Form(...), quantity: float = Form(1),
                       storage: str = Form(""), shelf_life_days: str = Form(""), store: str = Form("other"),
                       purchased_at: str = Form(""), unit: str = Form("")):
        if storage not in ("", *[k for k, _, _ in STORAGE]):
            storage = ""
        try:
            when = date.fromisoformat(purchased_at).isoformat() if purchased_at else None
            days = int(shelf_life_days) if shelf_life_days.strip() else None
            await svc.add_item(name, quantity, storage=storage or None, shelf_life_days=days,
                               store=store.strip()[:40] or "other", purchased_at=when, unit=unit)
        except ValueError as err:
            return HTMLResponse(_new_item_page(svc, f"Not added: {err}"), status_code=400)
        return back(request)

    @app.get("/items/{pid}", response_class=HTMLResponse)
    async def edit_item(pid: int):
        page = _edit_item_page(svc, pid)
        return HTMLResponse(page) if page else HTMLResponse(ui.bare_page("Not found", "<p>No such item.</p>"), 404)

    @app.post("/items/{pid}")
    async def save_item(request: Request, pid: int, name: str = Form(...), storage: str = Form(...),
                        shelf_life_days: int = Form(...), category: str = Form(...), is_food: str = Form(""),
                        unit: str = Form("")):
        p = svc.db.product(pid)
        if p is None or not name.strip():
            return to(request, "pantry")
        target = svc.db.update_product(
            pid, name=name, category=category if category in CATEGORIES else p["category"],
            storage=storage if storage in [k for k, _, _ in STORAGE] else p["storage"],
            shelf_life_days=shelf_life_days, is_food=bool(is_food))
        if target == pid or unit.strip():  # merging: a blank field shouldn't wipe the other item's unit
            svc.db.set_unit(target, unit)
        await svc.publish_sensors()
        return to(request, f"items/{target}")

    @app.post("/items/{pid}/corrections/{table}/{cid}/delete")
    async def undo_correction(request: Request, pid: int, table: str, cid: int):
        svc.db.delete_correction(table, cid, pid)
        await svc.publish_sensors()
        return to(request, f"items/{pid}")

    @app.post("/items/{pid}/purchases/{item_id}/delete")
    async def delete_purchase(request: Request, pid: int, item_id: int):
        svc.db.delete_manual_purchase(item_id)
        await svc.publish_sensors()
        return to(request, f"items/{pid}" if svc.db.product_purchases(pid) else "pantry")

    @app.post("/products/{pid}/quantity")
    async def quantity(request: Request, pid: int, quantity: float = Form(...)):
        svc.db.set_quantity(pid, max(0.0, min(quantity, 999.0)), note="panel")
        await svc.publish_sensors()
        if request.query_params.get("stay"):  # from the item's own page: stay there
            return to(request, f"items/{pid}")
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

    @app.get("/receipts/scan", response_class=HTMLResponse)
    async def receipt_scanner() -> str:
        return ui.layout("Pantry · Scan receipts", "pantry", _receipt_page(svc), "", RECEIPT_JS, base="../")

    @app.get("/receipts/{rid}", response_class=HTMLResponse)
    async def receipt_page(rid: int, err: str = ""):
        page = _receipt_detail(svc, rid, err[:300])
        if page is None:
            return HTMLResponse(ui.bare_page("Not found", "<p>No such receipt.</p>"), 404)
        return HTMLResponse(ui.layout("Pantry · Receipt", "history", page, base="../"))

    @app.post("/receipts/{rid}")
    async def receipt_save(request: Request, rid: int, store: str = Form(...), purchased_at: str = Form(...)):
        try:
            await svc.edit_receipt(rid, store=store, purchased_at=purchased_at)
        except ValueError as err:
            return to(request, f"receipts/{rid}?err={quote(str(err))}")
        return to(request, f"receipts/{rid}")

    @app.post("/receipts/{rid}/lines/{item_id}")
    async def receipt_line_save(request: Request, rid: int, item_id: int, product: str = Form(""),
                                quantity: str = Form("")):
        try:
            qty = float(quantity) if quantity.strip() else None
            await svc.fix_receipt_line(item_id, product=product, quantity=qty)
        except ValueError as err:
            return to(request, f"receipts/{rid}?err={quote(str(err))}")
        return to(request, f"receipts/{rid}")

    @app.post("/receipts/{rid}/lines/{item_id}/delete")
    async def receipt_line_delete(request: Request, rid: int, item_id: int):
        line = svc.db.purchase_line(item_id)
        if line is not None and line["receipt_id"] == rid:
            svc.db.delete_line(item_id)
            await svc.publish_sensors()
        return to(request, f"receipts/{rid}")

    @app.post("/receipts/{rid}/delete")
    async def receipt_delete(request: Request, rid: int):
        svc.db.delete_receipt(rid)
        await svc.publish_sensors()
        return to(request, "receipts/scan" if request.query_params.get("next") == "scan" else "history")

    @app.post("/receipts")
    async def upload(request: Request, files: list[UploadFile] = File(...), store: str = Form(""),
                     mode: str = Form("one")):
        """Photos/PDFs from the scanner or a file picker: one receipt (a long one in sections)
        or one receipt per file. `store` is what the person picked, if anything."""
        store = store if store in {k for k, _ in RECEIPT_STORES} else ""
        parts = []
        for f in files[:30]:
            data = await f.read(25 * 1024 * 1024 + 1)
            if data and len(data) <= 25 * 1024 * 1024:
                parts.append((Path(f.filename or "receipt.jpg").name, data))
        folder = Path(svc.s.receipts_dir)
        groups = [parts] if mode == "one" else [[p] for p in parts]
        for g in groups:
            if g:
                receipt_scan.save_group(folder, g, store or None)
        if parts:
            _background(svc, "scans", svc.ingest_scans)
        if request.headers.get("X-Requested-With") == "fetch":
            return JSONResponse({"receipts": len([g for g in groups if g])})
        return to(request, "receipts/scan")

    jobs = {"suggest": lambda: svc.suggest_meals_for(job_note.get("suggest", "")),
            "plan_week": lambda: svc.plan_week(job_note.get("plan_week", ""), job_meals.get("plan_week")),
            "deals": lambda: svc.refresh_deals(force=True), "email": lambda: svc.ingest_email(),
            "costco": lambda: svc.ingest_costco(), "scans": lambda: svc.ingest_scans()}

    job_note: dict[str, str] = {}  # one-off instructions for the run being started
    job_meals: dict[str, int | None] = {}  # how many meals Plan next week should suggest

    @app.post("/run/{job}")
    async def run(request: Request, job: str):
        if job in jobs:
            form = await request.form()
            job_note[job] = str(form.get("instructions") or "").strip()[:300]
            count = str(form.get("meals") or "")
            job_meals[job] = int(count) if count.isdigit() and 0 < int(count) <= 21 else None
            _background(svc, job, jobs[job])
        return back(request)

    # ---- JSON ----

    @app.post("/meals/move")
    async def move_meal(request: Request, date_: str = Form(..., alias="date"), sid: int | None = Form(None),
                        entry: str | None = Form(None)):
        """Drag-and-drop on the week view. Answers JSON to the page's script."""
        try:
            msg = await svc.move_meal(new_date=date_, suggestion_id=sid, entry_id=entry or None)
        except ValueError as err:
            return JSONResponse({"ok": False, "message": str(err)}, status_code=409)
        except Exception as err:  # Beacon unreachable
            log.warning("moving a meal failed: %s", err)
            return JSONResponse({"ok": False, "message": "couldn't reach Beacon; try again"}, status_code=502)
        return JSONResponse({"ok": True, "message": msg})

    @app.get("/api/jobs")
    async def api_jobs():
        return JSONResponse({"running": svc.jobs, "errors": svc.job_errors})

    @app.get("/api/pantry")
    async def api_pantry():
        return JSONResponse(json.loads(json.dumps([i.__dict__ for i in svc.pantry()], default=str)))

    @app.get("/api/shopping")
    async def api_shopping():
        return JSONResponse((await svc.shopping_advice()).model_dump())

    return app
