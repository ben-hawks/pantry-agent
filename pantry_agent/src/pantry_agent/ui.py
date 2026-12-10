"""Look and building blocks for the Pantry panel: a warm kitchen theme, tabs,
and small components. Pages are plain server-rendered HTML with a little
inline JavaScript (filters, cook mode); no external assets, so it works
offline inside Home Assistant.

All links are relative: under HA ingress the app lives at
/api/hassio_ingress/<token>/, and every tab page sits at the same level
(./, pantry, history, settings, recipes/<id>).
"""

from __future__ import annotations

import html
from datetime import date

e = html.escape

TABS = [("", "Meals"), ("pantry", "Pantry"), ("shop", "Shop"), ("history", "History"), ("settings", "Settings")]
MEAL_ICON = {"Breakfast": "\U0001F373", "Lunch": "\U0001F96A", "Dinner": "\U0001F372", "Snack": "\U0001F34E"}
STORAGE = [("fridge", "Fridge", "\U0001F9CA"), ("freezer", "Freezer", "❄️"),
           ("pantry", "Pantry", "\U0001F96B"), ("spice_rack", "Spice rack", "\U0001F9C2"),
           ("counter", "Counter", "\U0001F9FA")]
STATUS_LABEL = {"use_soon": "use soon", "fresh": "fresh", "expired": "expired", "likely_out": "probably gone"}

CSS = """
:root{
  --bg:#f7f1e8;--card:#fffaf3;--card2:#f3eadd;--fg:#2d231d;--muted:#7a6a5d;--line:#e6d9c8;
  --accent:#b85532;--accent-fg:#fff;--accent-soft:#f6e1d6;--fresh:#5c7f55;--warn:#c4861a;--bad:#b3412e;
  --star:#e0a128;--shadow:0 1px 2px rgba(80,50,20,.06),0 4px 14px rgba(80,50,20,.06);
  --serif:"Iowan Old Style","Palatino Linotype",Palatino,"Book Antiqua",Georgia,serif;
}
@media (prefers-color-scheme:dark){:root{
  --bg:#1c1613;--card:#26201b;--card2:#2f2722;--fg:#f3ebe2;--muted:#a8978a;--line:#3d332c;
  --accent:#e07a52;--accent-fg:#1c1613;--accent-soft:#3e2a20;--fresh:#93b98b;--warn:#e3ad4a;--bad:#e2725c;
  --star:#f0b83c;--shadow:none;
}}
*{box-sizing:border-box}
[hidden]{display:none!important}
button[aria-busy=true]{cursor:progress;opacity:.85}
button[aria-busy=true]::before{content:"";display:inline-block;width:.9em;height:.9em;margin-right:8px;vertical-align:-1px;
  border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){button[aria-busy=true]::before{animation-duration:2.4s}}
.small-note{font-size:12px}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:0 16px 48px}
a{color:var(--accent)}
h1,h2,h3{font-family:var(--serif);font-weight:600;letter-spacing:.2px;margin:0}
h1{font-size:28px}h2{font-size:21px;margin:28px 0 10px}h3{font-size:18px;line-height:1.3}
p{margin:6px 0}
.muted{color:var(--muted);font-size:13px}
header.top{position:sticky;top:0;z-index:5;background:var(--bg);padding:14px 16px 0;margin:0 -16px 8px;border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px}
.brand .logo{font-size:26px}
nav.tabs{display:flex;gap:4px;margin-top:10px;overflow-x:auto;scrollbar-width:none}
nav.tabs a{padding:9px 14px;border-radius:10px 10px 0 0;color:var(--muted);text-decoration:none;font-weight:600;white-space:nowrap}
nav.tabs a.on{color:var(--fg);background:var(--card);box-shadow:inset 0 -3px 0 var(--accent)}
.summary{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 4px}
.pill{display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:999px;background:var(--card);
  border:1px solid var(--line);color:var(--fg);text-decoration:none;font-size:14px;box-shadow:var(--shadow)}
.pill b{font-size:15px}.pill.warn{border-color:var(--warn)}.pill.bad{border-color:var(--bad);color:var(--bad)}
.pill.ok{color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px 16px;box-shadow:var(--shadow)}
.stack>*+*{margin-top:12px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.spread{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap}
form{display:inline;margin:0}
.btn,button{font:inherit;font-weight:600;padding:8px 14px;border-radius:10px;border:1px solid var(--line);
  background:var(--card);color:var(--fg);cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:6px;min-height:38px}
.btn.primary,button.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
.btn.ghost,button.ghost{background:transparent}
.btn.small,button.small{padding:4px 10px;min-height:30px;font-size:13px;border-radius:8px}
button:hover,.btn:hover{filter:brightness(.97)}
input[type=file]{font:inherit;color:var(--muted);max-width:100%}
input[type=file]::file-selector-button{font:inherit;font-weight:600;padding:8px 14px;margin-right:10px;border-radius:10px;
  border:1px solid var(--line);background:var(--card2);color:var(--fg);cursor:pointer}
input[type=text],input[type=search],input[type=password]{font:inherit;padding:9px 12px;border-radius:10px;
  border:1px solid var(--line);background:var(--card);color:var(--fg);min-width:0}
.chip{display:inline-flex;align-items:center;gap:4px;padding:2px 10px;border-radius:999px;background:var(--card2);
  font-size:13px;line-height:1.7;white-space:nowrap}
.chip.warn{background:color-mix(in srgb,var(--warn) 22%,transparent);color:var(--fg)}
.chip.bad{background:color-mix(in srgb,var(--bad) 20%,transparent)}
.chip.on{background:var(--accent);color:var(--accent-fg)}
button.chip{border:0;min-height:0;font-weight:500;padding:4px 12px}
.badge{font-size:13px;color:var(--muted);white-space:nowrap}
.fresh{color:var(--fresh)}.use_soon{color:var(--warn)}.expired,.likely_out{color:var(--bad)}

/* meal cards */
.meals{display:grid;gap:14px;grid-template-columns:repeat(auto-fill,minmax(290px,1fr))}
.meal{display:flex;flex-direction:column;gap:8px}
.meal .when{font-size:13px;font-weight:600;color:var(--accent);text-transform:uppercase;letter-spacing:.6px}
.meal .icon{font-size:22px}
.meal h3 a{color:inherit;text-decoration:none}
.meal p.desc{color:var(--fg);opacity:.9}
.meal .chips{display:flex;gap:6px;flex-wrap:wrap}
.meal .buy{font-size:13px;color:var(--warn)}
.meal .votes{font-size:13px;color:var(--muted)}
.meal .actions{margin-top:auto;padding-top:4px;display:grid;grid-template-columns:1fr 1fr;gap:8px}
.meal .actions>*{justify-content:center;width:100%}
.meal .actions form:last-child{grid-column:1/-1}
.meal .actions form button{width:100%;justify-content:center}

/* week view */
.week{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(128px,1fr);gap:8px;overflow-x:auto;padding-bottom:4px}
.day{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:10px;min-height:120px}
.day.today{border-color:var(--accent)}
.day.past{opacity:.55}.day.past .slot{cursor:default}
.weeklabel{margin:14px 0 6px;font-size:13px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted);font-family:inherit}
.weeks .weeklabel:first-child{margin-top:4px}
.day h4{margin:0 0 6px;font-size:13px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted)}
.slot{font-size:13px;padding:6px 8px;border-radius:10px;background:var(--card2);margin-top:6px}
.slot .t{display:block;font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px}
.slot.idea{background:transparent;border:1px dashed var(--accent)}
.slot a{color:inherit;text-decoration:none}
.week .slot{cursor:grab;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
.slot.dragging{opacity:.35}
.slot.ghost{position:fixed;z-index:50;pointer-events:none;margin:0;box-shadow:0 8px 24px rgba(0,0,0,.25);
  background:var(--card);transform:rotate(-2deg);cursor:grabbing}
.day.drop{border-color:var(--accent);background:var(--card2);box-shadow:inset 0 0 0 2px var(--accent)}
body.dragging-meal,body.dragging-meal *{cursor:grabbing!important}
.slot[aria-busy=true]{opacity:.5}
.toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);z-index:60;max-width:calc(100% - 32px);
  background:var(--fg);color:var(--bg);padding:10px 16px;border-radius:12px;font-size:14px;box-shadow:0 6px 20px rgba(0,0,0,.25)}

/* pantry */
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:12px 0}
.toolbar input{flex:1;min-width:180px}
.group h2{display:flex;align-items:center;gap:8px}
.items{display:grid;gap:8px}
.item{display:grid;grid-template-columns:1fr auto;gap:4px 12px;align-items:center;padding:10px 14px}
.item .name{font-weight:600}
.item .meta{font-size:12px;color:var(--muted)}
.bar{grid-column:1/-1;height:6px;border-radius:99px;background:var(--card2);overflow:hidden}
.bar span{display:block;height:100%;border-radius:99px}
.bar .fresh{background:var(--fresh)}.bar .use_soon{background:var(--warn)}.bar .expired,.bar .likely_out{background:var(--bad)}
.item .left{font-size:13px;font-weight:600;text-align:right}
.item .acts{grid-column:1/-1;display:flex;gap:6px;justify-content:flex-end;flex-wrap:wrap}
.item .acts .edit{margin-right:auto}
.item.shop.added .name,.item.shop.skipped .name{text-decoration:line-through;opacity:.6}
.item.shop.not_found .name{opacity:.75}
.chip .amt{font-weight:600;opacity:.8}
.scanner .rview{aspect-ratio:3/4;max-height:70vh}
.rhint{margin:8px 0 0;font-size:13px}
#flash{position:absolute;inset:0;background:#fff;opacity:0;pointer-events:none}
#flash.on{animation:flash .35s ease-out}@keyframes flash{from{opacity:.8}to{opacity:0}}
.shots{display:flex;gap:8px;overflow-x:auto;margin-top:12px;padding-bottom:4px}
.shot{position:relative;flex:0 0 auto;width:72px;height:96px;border-radius:10px;overflow:hidden;border:1px solid var(--line);
  background:var(--card2);display:flex;align-items:center;justify-content:center;font-size:11px;text-align:center}
.shot img{width:100%;height:100%;object-fit:cover}
.shot .n{position:absolute;left:0;right:0;bottom:0;background:var(--accent);color:#fff;padding:2px 0;font-size:11px;
  text-align:center;opacity:.92}
.shot .x{position:absolute;right:3px;top:3px;width:22px;height:22px;min-width:0;min-height:0;padding:0;border-radius:50%;
  font-size:14px;line-height:1;background:rgba(0,0,0,.55);color:#fff;border:0;display:flex;align-items:center;justify-content:center}
fieldset.modes{border:0;padding:0;margin:12px 0 0;display:grid;gap:6px}
.planbar{display:grid;gap:8px;margin:4px 0 12px}
.planbar .row{justify-content:flex-end}
.made-q{gap:6px}.made-q .on{outline:2px solid var(--accent)}
.past-meal .stack{display:grid;gap:6px;justify-items:end}
.rline{display:grid;gap:6px}.rline .qty{width:76px}
.seg{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.segbtn{display:grid;gap:2px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;cursor:pointer;background:var(--card)}
.segbtn input{position:absolute;opacity:0;pointer-events:none}
.segbtn span{font-size:12px;color:var(--muted)}
.segbtn.on{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent);background:var(--card2)}
.segbtn:focus-within{outline:2px solid var(--accent);outline-offset:2px}
.shots.joined{gap:2px}.shots.joined .shot{border-radius:4px}
.shots.joined .shot:first-child{border-radius:10px 4px 4px 10px}.shots.joined .shot:last-child{border-radius:4px 10px 10px 4px}
.decide{display:grid;grid-template-columns:1.5fr 1fr 1.3fr;gap:8px;margin-top:12px}
.decide button{width:100%;justify-content:center;white-space:nowrap}
.field{font:inherit;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
form.choice{display:grid;grid-template-columns:auto 1fr;gap:10px;align-items:center;margin-top:10px}
form.choice button{white-space:nowrap}
.form textarea{font:inherit;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);
  color:var(--fg);width:100%;min-width:0;resize:vertical}
form.plan{gap:6px;margin-top:6px}form.plan input,form.plan select{font:inherit;padding:6px 8px;border-radius:10px;
  border:1px solid var(--line);background:var(--card);color:var(--fg);min-width:0}
.qtyedit{gap:6px;flex-wrap:nowrap}.qtyedit input{width:72px;font:inherit;padding:6px 8px;border-radius:10px;
  border:1px solid var(--line);background:var(--card);color:var(--fg);text-align:center}
.cta textarea{width:100%;margin-top:10px;font:13px/1.4 ui-monospace,monospace;padding:10px;border-radius:10px;
  border:1px solid var(--line);background:var(--card2);color:var(--fg)}
details.group summary{cursor:pointer;margin:14px 0 6px}
details.move{position:relative;margin-right:auto}details.move summary{list-style:none}
details.move summary::-webkit-details-marker{display:none}
details.move[open] form{position:absolute;z-index:5;top:110%;left:0;background:var(--card);border:1px solid var(--line);
  border-radius:12px;padding:6px;box-shadow:0 6px 18px rgba(0,0,0,.15);flex-wrap:nowrap}
.scanner .view{position:relative;border-radius:12px;overflow:hidden;background:#000;aspect-ratio:4/3;max-height:60vh}
.scanner video{width:100%;height:100%;object-fit:cover;display:block}
.scanner .aim{position:absolute;left:10%;right:10%;top:34%;bottom:34%;border:3px solid rgba(255,255,255,.9);border-radius:12px;
  box-shadow:0 0 0 999px rgba(0,0,0,.28)}
.scanner .hint{position:absolute;left:0;right:0;bottom:10px;margin:0;text-align:center;color:#fff;font-size:13px;text-shadow:0 1px 3px #000}
#result{margin-top:12px}#result h3{margin:0 0 4px}#result .meta{margin:2px 0;font-size:13px;color:var(--muted)}
#result .code{font-family:ui-monospace,monospace;font-size:12px}
.scanlog{padding-left:18px;font-size:13px}
.form{display:grid;gap:12px;max-width:560px}
.form label{display:grid;gap:4px;font-weight:600;font-size:14px;min-width:0}
.form label span.muted{font-weight:400}
.form input,.form select{font:inherit;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--fg);width:100%;min-width:0}
.form .check{display:flex;align-items:center;gap:8px;font-weight:600;flex-wrap:wrap}
.form .check input{width:auto}
.form .two{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:end}

/* history */
.list{display:grid;gap:8px}
.list .entry{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap;padding:10px 14px}
.stars{display:inline-flex;flex-direction:row-reverse}
.stars button{background:none;border:0;padding:0 2px;min-height:0;font-size:22px;line-height:1;color:var(--line);cursor:pointer}
.stars button.on,.stars button:hover,.stars button:hover~button{color:var(--star)}
.made{font-size:13px;font-weight:600}

/* recipe */
.hero{padding:18px 0 6px}
.hero .when{font-size:13px;font-weight:600;color:var(--accent);text-transform:uppercase;letter-spacing:.6px}
.hero h1{font-size:32px;line-height:1.15;margin:6px 0}
.recipe{display:grid;grid-template-columns:minmax(240px,1fr) 2fr;gap:16px;align-items:start}
.ingredients label{display:flex;gap:10px;align-items:flex-start;padding:6px 0;border-bottom:1px dashed var(--line);cursor:pointer}
.ingredients input{margin-top:4px;accent-color:var(--accent);width:18px;height:18px}
.ingredients input:checked+span{text-decoration:line-through;color:var(--muted)}
ol.steps{list-style:none;counter-reset:s;padding:0;margin:0}
ol.steps li{counter-increment:s;position:relative;padding:4px 0 14px 46px;font-size:17px;line-height:1.55}
ol.steps li::before{content:counter(s);position:absolute;left:0;top:2px;width:32px;height:32px;border-radius:50%;
  background:var(--accent);color:var(--accent-fg);font-weight:700;display:flex;align-items:center;justify-content:center;font-size:15px}
body.cooking ol.steps li{font-size:21px}
@media (max-width:640px){
  nav.tabs{gap:0}nav.tabs a{padding:9px 10px;font-size:15px}
  h1{font-size:24px}.hero h1{font-size:26px}
  .recipe{grid-template-columns:1fr}
}
@media print{header.top,.noprint,nav{display:none!important}body{background:#fff;color:#000}.card{box-shadow:none;border:0;padding:0}}
"""


def friendly_date(iso: str, today: date) -> str:
    d = date.fromisoformat(iso)
    delta = (d - today).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Tomorrow"
    if delta == -1:
        return "Yesterday"
    if 1 < delta < 7:
        return d.strftime("%A")
    return d.strftime("%a %b ") + str(d.day)


def human_left(days: int, status: str) -> str:
    """How long an item has left, in words."""
    if status == "likely_out":
        return "probably gone"
    if days < 0:
        return "expired today" if days == 0 else f"expired {-days} day{'s' if days < -1 else ''} ago"
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days < 14:
        return f"{days} days"
    if days < 60:
        return f"{round(days / 7)} weeks"
    return f"{round(days / 30)} months"


def fresh_fraction(total_days: int, left_days: int) -> float:
    if total_days <= 0:
        return 0.0
    return max(0.04, min(1.0, left_days / total_days)) if left_days > 0 else 0.04


def stars(sid: int, rating: int | None, next_tab: str) -> str:
    # Rendered 5..1 with row-reverse so hovering a star lights it and the ones before it.
    buttons = "".join(
        f'<button name="rating" value="{n}" class="{"on" if rating and n <= rating else ""}" '
        f'title="{n} star{"s" if n > 1 else ""}" aria-label="{n} stars">★</button>' for n in range(5, 0, -1))
    return f'<form method="post" action="suggestions/{sid}/rate?next={next_tab}" class="stars">{buttons}</form>'


def summary_strip(pills: list[tuple[str, str, str, str]], base: str = "") -> str:
    """pills: (href, emoji, text, css class). `base` prefixes links on deeper pages ("../")."""
    if not pills:
        return '<div class="summary"><span class="pill ok">✨ All caught up</span></div>'
    return '<div class="summary">' + "".join(
        f'<a class="pill {cls}" href="{base}{href}">{emoji} {text}</a>' for href, emoji, text, cls in pills) + "</div>"


BUSY_JS = """
// Show a spinner on the button that was pressed until the next page loads. Disable it a
// tick later: a button disabled during the submit event is left out of the form data.
document.addEventListener('submit',ev=>{const b=ev.submitter;if(!b||ev.defaultPrevented)return;
  b.setAttribute('aria-busy','true');if(b.dataset.busy)b.textContent=b.dataset.busy;setTimeout(()=>b.disabled=true);});
// Background jobs (check email, check Costco, suggest meals): poll until they finish, then
// reload so the new receipts or meal ideas show up.
const jobs=[...document.querySelectorAll('button[data-job][aria-busy=true]')].map(b=>b.dataset.job);
if(jobs.length){const poll=async()=>{try{const r=await(await fetch('api/jobs')).json();
  if(!jobs.some(j=>j in r.running)){location.reload();return;}}catch(e){}setTimeout(poll,2000);};setTimeout(poll,2000);}
"""


def layout(title: str, active: str, body: str, summary: str = "", script: str = "", base: str = "") -> str:
    """`base` is "../" for pages one level down (items/5), so tab links still resolve."""
    tabs = "".join(f'<a href="{base + path if path else (base or "./")}" class="{"on" if path == active else ""}">{label}</a>'
                   for path, label in TABS)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title><style>{CSS}</style></head><body><main>
<header class="top"><div class="brand"><span class="logo">\U0001F9FA</span><h1>Pantry</h1></div>
<nav class="tabs">{tabs}</nav></header>
{summary}{body}</main><script>{BUSY_JS}{script}</script></body></html>"""


def bare_page(title: str, body: str, script: str = "") -> str:
    """Full-width page without tabs (recipes)."""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title><style>{CSS}</style></head><body><main>{body}</main>
<script>{BUSY_JS}{script}</script></body></html>"""
