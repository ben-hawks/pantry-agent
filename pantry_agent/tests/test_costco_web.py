"""The costco.com scraper in real Chromium against a local fake costco.com.

The fake site keeps its API token under a storage key the scraper does not
know and rejects API calls without it ("Invalid credentials"), like the real
site did. The scraper must sign in, capture the Orders page's own API headers
and query, and replay the receipts query for a longer date range.
"""

import json
import os
import re
import socket
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web

from pantry_agent.sources.costco_web import CostcoLoginFailed, fetch_warehouse_receipts

CHROMIUM = os.environ.get("PW_CHROMIUM", "/opt/pw-browsers/chromium")
pytestmark = pytest.mark.skipif(not Path(CHROMIUM).exists(), reason="no Chromium available")

TOKEN = "tok-" + "x" * 20
TODAY = date.today()
RECEIPTS = [
    {"warehouseName": "Aurora", "receiptType": "In-Warehouse", "transactionBarcode": "21134300100000001",
     "transactionDateTime": (TODAY - timedelta(days=5)).isoformat() + "T14:02:00", "total": 187.42,
     "itemArray": [
         {"itemDescription01": "KS ORG EGGS", "itemDescription02": "24CT", "unit": 1, "amount": 7.99,
          "itemUnitPriceAmount": 7.99},
         {"itemDescription01": "/1234567", "itemDescription02": None, "unit": -1, "amount": -3.00},  # coupon
         {"itemDescription01": "ROTISSERIE", "itemDescription02": None, "unit": 2, "amount": 9.98,
          "itemUnitPriceAmount": 4.99}]},
    {"warehouseName": "Aurora", "receiptType": "In-Warehouse", "transactionBarcode": "21134300100000002",
     "transactionDateTime": (TODAY - timedelta(days=100)).isoformat() + "T10:00:00", "total": 23.98,
     "itemArray": [{"itemDescription01": "KS BUTTER", "unit": 1, "amount": 11.99}]},
    {"warehouseName": "Aurora Gas", "receiptType": "Gas Station", "transactionBarcode": "g1",
     "transactionDateTime": (TODAY - timedelta(days=3)).isoformat() + "T08:00:00", "total": 45.0,
     "itemArray": [{"itemDescription01": "UNLEADED", "unit": 12, "amount": 45.0}]},
]

LOGON = """<!doctype html><title>Sign In</title><form method="post" action="/signin">
{error}<input id="signInName" name="u"><input id="password" name="p" type="password">
<button id="next" type="submit">Sign In</button></form>"""

ORDERS = """<!doctype html><title>Orders</title><div>Orders &amp; Purchases</div>
<div><span id="online">Online</span> <span id="wh">Warehouse</span></div><pre id="out"></pre>
<script>
sessionStorage.setItem('ecomAuth.v3', '%s');
const api = (query, variables) => fetch('/ebusiness/order/v1/orders/graphql', {
  method: 'POST',
  headers: {'Content-Type': 'application/json',
            'costco-x-authorization': 'Bearer ' + sessionStorage.getItem('ecomAuth.v3'),
            'client-identifier': 'fake-client'},
  body: JSON.stringify({query, variables})}).then(r => r.text()).then(t => out.textContent = t);
api('query getOnlineOrders($pageNumber: Int) { getOnlineOrders(pageNumber: $pageNumber) { orderNumber } }', {pageNumber: 1});
document.getElementById('wh').onclick = () => {
  const end = new Date(), start = new Date(Date.now() - 30*864e5);
  const f = d => `${d.getMonth()+1}`.padStart(2,'0') + '/' + `${d.getDate()}`.padStart(2,'0') + '/' + d.getFullYear();
  api('query receiptsWithCounts($startDate: String!, $endDate: String!, $documentType: String!, $documentSubType: String!) { receiptsWithCounts(startDate: $startDate, endDate: $endDate, documentType: $documentType, documentSubType: $documentSubType) { inWarehouse receipts { warehouseName receiptType transactionDateTime transactionBarcode total itemArray { itemDescription01 itemDescription02 unit amount itemUnitPriceAmount } } } }',
      {startDate: f(start), endDate: f(end), documentType: 'all', documentSubType: 'all'});
};
</script>""" % TOKEN


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def fake_costco():
    calls = []

    async def logon(request):
        if request.cookies.get("session") == "ok":
            raise web.HTTPFound("/myaccount")
        err = '<div class="error">Your email address or password is incorrect.</div>' if "error" in request.query else ""
        return web.Response(text=LOGON.format(error=err), content_type="text/html")

    async def signin(request):
        form = await request.post()
        if (form.get("u"), form.get("p")) != ("ben@example.com", "right-password"):
            raise web.HTTPFound("/LogonForm?error=1")
        resp = web.HTTPFound("/myaccount")
        resp.set_cookie("session", "ok", max_age=3600)  # persistent, like "keep me signed in"
        raise resp

    async def myaccount(request):
        return web.Response(text="<title>My Account</title>Welcome", content_type="text/html")

    async def orders(request):
        if request.cookies.get("session") != "ok":
            raise web.HTTPFound("/LogonForm")
        return web.Response(text=ORDERS, content_type="text/html")

    async def graphql(request):
        body = await request.json()
        calls.append(body)
        if request.headers.get("costco-x-authorization") != f"Bearer {TOKEN}":
            return web.json_response({"context": {"statusMessage": {"errorCode": "401", "description": {
                "value": "Invalid credentials"}}}}, status=401)
        if "receiptsWithCounts" not in body["query"]:
            return web.json_response({"data": {"getOnlineOrders": []}})
        v = body["variables"]
        start = datetime.strptime(v["startDate"], "%m/%d/%Y").date()
        end = datetime.strptime(v["endDate"], "%m/%d/%Y").date()
        hits = [r for r in RECEIPTS if start <= date.fromisoformat(r["transactionDateTime"][:10]) <= end]
        return web.json_response({"data": {"receiptsWithCounts": {"inWarehouse": len(hits), "receipts": hits}}})

    app = web.Application()
    app.router.add_get("/LogonForm", logon)
    app.router.add_post("/signin", signin)
    app.router.add_get("/myaccount", myaccount)
    app.router.add_get("/OrderStatusCmd", orders)
    app.router.add_post("/ebusiness/order/v1/orders/graphql", graphql)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield f"http://127.0.0.1:{port}", calls
    await runner.cleanup()


def _opts(site):
    return dict(site=site, api_pattern=re.compile(re.escape(site) + r"/.*graphql"), executable_path=CHROMIUM)


async def test_signs_in_and_replays_page_query_for_full_range(fake_costco, tmp_path):
    site, calls = fake_costco
    receipts = await fetch_warehouse_receipts("ben@example.com", "right-password", tmp_path / "costco-profile",
                                              180, **_opts(site))
    by_id = {r.order_id: r for r in receipts}
    # The page only asked for 30 days; the replay used 180, so the 100-day-old trip is included.
    assert set(by_id) == {"21134300100000001", "21134300100000002"}  # gas receipt skipped
    recent = by_id["21134300100000001"]
    assert [ln.raw_name for ln in recent.lines] == ["KS ORG EGGS 24CT", "ROTISSERIE"]  # coupon line dropped
    assert recent.lines[1].quantity == 2 and recent.purchased_at == (TODAY - timedelta(days=5)).isoformat()
    replay = calls[-1]
    assert "inWarehouse" in replay["query"]  # Costco's own query was reused, not ours
    assert replay["variables"]["startDate"] == (TODAY - timedelta(days=180)).strftime("%m/%d/%Y")

    # Second run reuses the persistent browser profile (already signed in).
    again = await fetch_warehouse_receipts("ben@example.com", "IGNORED", tmp_path / "costco-profile",
                                           180, **_opts(site))
    assert {r.order_id for r in again} == set(by_id)


async def test_wrong_password_reports_site_message_and_writes_diagnostics(fake_costco, tmp_path):
    site, _ = fake_costco
    with pytest.raises(CostcoLoginFailed, match="password is incorrect"):
        await fetch_warehouse_receipts("ben@example.com", "wrong", tmp_path / "costco-profile", 180, **_opts(site))
    info = json.loads((tmp_path / "costco-debug/latest.json").read_text())
    assert info["error"].startswith("CostcoLoginFailed") and "/LogonForm" in info["url"]
    assert (tmp_path / "costco-debug/latest.png").exists()
    assert "wrong" not in json.dumps(info)  # no secrets in diagnostics
