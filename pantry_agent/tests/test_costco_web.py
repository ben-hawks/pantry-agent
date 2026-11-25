"""The costco.com scraper in real Chromium against a local fake costco.com that
mirrors a recorded real session:

* site and API on different origins (www.costco.com / ecom-api.costco.com) with CORS;
* sign-in stores an id token the page itself adds as `costco-x-authorization`;
* a Kasada-like fetch hook adds a one-time `x-kpsdk-cd` to every API call, and
  the API rejects missing or reused ones (so stale headers can't be replayed);
* the receipts list has item numbers only; details come per barcode;
* list requests over ~3 months are refused.
"""

import json
import os
import re
import socket
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web

from pantry_agent.sources.costco_web import (CostcoLoginFailed, date_windows, fetch_warehouse_receipts,
                                             site_date)

CHROMIUM = os.environ.get("PW_CHROMIUM", "/opt/pw-browsers/chromium")
pytestmark = pytest.mark.skipif(not Path(CHROMIUM).exists(), reason="no Chromium available")

TOKEN = "eyJ" + "x" * 60
TODAY = date.today()


def _day(n):
    return (TODAY - timedelta(days=n)).isoformat()


DETAILS = {
    "21134300100000001": {
        "warehouseName": "AURORA", "receiptType": "In-Warehouse", "documentType": "WarehouseReceiptDetail",
        "transactionType": "Sales", "transactionBarcode": "21134300100000001", "transactionDate": _day(5),
        "transactionDateTime": _day(5) + "T14:02:00", "total": 21.96,
        "itemArray": [
            {"itemNumber": "1234567", "itemDescription01": "KS ORG EGGS", "itemDescription02": "24CT",
             "unit": 1, "amount": 7.99, "itemUnitPriceAmount": 7.99},
            {"itemNumber": "1234567", "itemDescription01": "/1234567", "itemDescription02": None,
             "unit": -1, "amount": -2.00, "itemUnitPriceAmount": 0},
            {"itemNumber": "7654321", "itemDescription01": "ROTISSERIE", "itemDescription02": None,
             "unit": 3, "amount": 14.97, "itemUnitPriceAmount": 4.99}]},
    "21134300100000002": {
        "warehouseName": "AURORA", "receiptType": "In-Warehouse", "transactionType": "Sales",
        "transactionBarcode": "21134300100000002", "transactionDate": _day(140),
        "transactionDateTime": _day(140) + "T10:00:00", "total": 11.99,
        "itemArray": [{"itemNumber": "1111111", "itemDescription01": "KS BUTTER", "unit": 1, "amount": 11.99}]},
}
LISTED = [
    {**{k: v for k, v in d.items() if k not in ("itemArray", "transactionDate")},
     "itemArray": [{"itemNumber": i["itemNumber"]} for i in d["itemArray"]]} for d in DETAILS.values()
] + [
    {"receiptType": "Gas Station", "transactionType": "Sales", "transactionBarcode": "gas1",
     "transactionDateTime": _day(3) + "T08:00:00", "total": 45.0, "itemArray": [{"itemNumber": "300"}]},
    {"receiptType": "In-Warehouse", "transactionType": "Refund", "transactionBarcode": "ret1",
     "transactionDateTime": _day(4) + "T08:00:00", "total": -7.99, "itemArray": [{"itemNumber": "1234567"}]},
]

LOGON = """<!doctype html><title>Sign In</title><form method="post" action="/signin">
{error}<input id="signInName" name="u"><input id="password" name="p" type="password">
<button id="next" type="submit">Sign In</button></form>"""

# The signed-in site: a Kasada-like hook on fetch, and a membership-status call on load.
HOME = """<!doctype html><title>Costco</title><div>Welcome back</div><script>
localStorage.setItem('ab12-b2c_1a_sso_wcs_signup_signin_221.e0714dd4-signin.costco.com-idtoken-xyz', '%(token)s');
const realFetch = window.fetch;
window.fetch = (url, opts = {}) => {
  if (String(url).startsWith('%(api)s')) {
    opts.headers = Object.assign({}, opts.headers, {'x-kpsdk-cd': crypto.randomUUID(), 'x-kpsdk-ct': 'ct'});
  }
  return realFetch(url, opts);
};
const idToken = Object.entries(localStorage).find(([k]) => k.includes('-idtoken-'))[1];
fetch('%(api)s/ebusiness/customer/v1/loyalty/membershipprofile/status', {credentials: 'include',
  headers: {'costco-x-authorization': 'Bearer ' + idToken, 'client-identifier': 'cid-123',
            'costco-x-wcs-clientId': 'wcs-456', 'costco.service': 'restCustomer', 'costco.env': 'undefined',
            'content-type': 'application/json-patch+json'}});
</script>"""


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _serve(app):
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner, f"http://127.0.0.1:{port}"


@pytest.fixture
async def fake_costco():
    calls = {"list": [], "detail": [], "rejected": []}
    used_cd = set()
    site_runner, site = None, None

    # ---- API origin (ecom-api.costco.com) ----
    def cors(resp, request):
        resp.headers["Access-Control-Allow-Origin"] = request.headers.get("Origin", "*")
        resp.headers["Access-Control-Allow-Credentials"] = "true"
        # Costco's exact preflight allow-list (from the recorded session).
        resp.headers["Access-Control-Allow-Headers"] = (
            "client-identifier,content-type,costco-tracking-id,costco-x-authorization,costco-x-wcs-clientid,"
            "costco.env,costco.service,x-kpsdk-cd,x-kpsdk-ct,x-kpsdk-h,x-kpsdk-v")
        resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
        return resp

    def check(request):
        cd = request.headers.get("x-kpsdk-cd")
        if not cd or cd in used_cd:
            calls["rejected"].append("kasada")
            return web.json_response({"reload": True}, status=429)
        used_cd.add(cd)
        if request.headers.get("costco-x-authorization") != f"Bearer {TOKEN}" or \
                request.headers.get("client-identifier") != "cid-123":
            calls["rejected"].append("auth")
            return web.json_response({"context": {"statusMessage": {"errorCode": "401", "description": {
                "value": "Invalid credentials"}}}}, status=401)
        return None

    @web.middleware
    async def cors_mw(request, handler):
        if request.method == "OPTIONS":
            return cors(web.Response(), request)
        return cors(await handler(request), request)

    async def status(request):
        return check(request) or web.json_response({"verifiedMembership": True})

    async def graphql(request):
        if (bad := check(request)) is not None:
            return bad
        body = json.loads(await request.text())
        v = body["variables"]
        if "barcode" in v:
            calls["detail"].append(v["barcode"])
            d = DETAILS.get(v["barcode"])
            return web.json_response({"data": {"receiptsWithCounts": {"receipts": [d] if d else []}}})
        start = datetime.strptime(v["startDate"], "%m/%d/%Y").date()
        end = datetime.strptime(v["endDate"], "%m/%d/%Y").date()
        calls["list"].append((v["startDate"], v["endDate"]))
        if (end - start).days > 92:
            return web.json_response({"errors": [{"message": "date range too large"}]})
        hits = [r for r in LISTED if start <= date.fromisoformat(r["transactionDateTime"][:10]) <= end]
        return web.json_response({"data": {"receiptsWithCounts": {"inWarehouse": len(hits), "receipts": hits}}})

    api_app = web.Application(middlewares=[cors_mw])
    api_app.router.add_get("/ebusiness/customer/v1/loyalty/membershipprofile/status", status)
    api_app.router.add_post("/ebusiness/order/v1/orders/graphql", graphql)
    api_runner, api = await _serve(api_app)

    # ---- site origin (www.costco.com) ----
    async def logon(request):
        if request.cookies.get("session") == "ok":
            raise web.HTTPFound("/")
        err = ('<div class="error">Your email address or password is incorrect.</div>'
               '<p>Signing in as ben@example.com, member 111222333444</p>') if "error" in request.query else ""
        return web.Response(text=LOGON.format(error=err), content_type="text/html")

    async def signin(request):
        form = await request.post()
        if (form.get("u"), form.get("p")) != ("ben@example.com", "right-password"):
            raise web.HTTPFound("/LogonForm?error=1")
        resp = web.HTTPFound("/")
        resp.set_cookie("session", "ok", max_age=3600)
        raise resp

    async def home(request):
        if request.cookies.get("session") != "ok":
            raise web.HTTPFound("/LogonForm")
        return web.Response(text=HOME % {"token": TOKEN, "api": api}, content_type="text/html")

    site_app = web.Application()
    site_app.router.add_get("/LogonForm", logon)
    site_app.router.add_post("/signin", signin)
    site_app.router.add_get("/", home)
    site_app.router.add_get("/OrderStatusCmd", home)
    site_runner, site = await _serve(site_app)

    yield site, api, calls
    await site_runner.cleanup()
    await api_runner.cleanup()


def _opts(site, api):
    return dict(site=site, api_pattern=re.compile(re.escape(api) + "/"), executable_path=CHROMIUM,
                graphql_url=api + "/ebusiness/order/v1/orders/graphql", pause=0)


def test_dates_and_windows():
    assert site_date(date(2026, 9, 1)) == "9/01/2026"
    w = date_windows(date(2026, 1, 1), date(2026, 6, 29))
    assert w[0] == (date(2026, 1, 1), date(2026, 3, 31)) and w[-1][1] == date(2026, 6, 29)
    assert all((b - a).days < 90 for a, b in w)


async def test_full_flow_like_the_real_site(fake_costco, tmp_path):
    site, api, calls = fake_costco
    receipts = await fetch_warehouse_receipts("ben@example.com", "right-password", tmp_path / "costco-profile",
                                              180, **_opts(site, api))
    assert calls["rejected"] == []  # never replayed a used Kasada token or sent bad auth
    assert len(calls["list"]) == 3  # 180 days in <=90-day windows
    by_id = {r.order_id: r for r in receipts}
    assert set(by_id) == {"21134300100000001", "21134300100000002"}  # 140-day-old trip found; gas + refund skipped
    assert sorted(calls["detail"]) == sorted(by_id)  # details fetched only for grocery trips
    eggs, chicken = by_id["21134300100000001"].lines
    assert (eggs.raw_name, eggs.total_price) == ("KS ORG EGGS 24CT", 7.99)  # savings line dropped
    assert (chicken.raw_name, chicken.quantity) == ("ROTISSERIE", 3)
    assert by_id["21134300100000001"].purchased_at == _day(5)

    # Next run: saved sign-in, and receipts we already have aren't fetched again.
    calls["detail"].clear()
    again = await fetch_warehouse_receipts("ben@example.com", "IGNORED", tmp_path / "costco-profile", 180,
                                           already_have=lambda b: b == "21134300100000002", **_opts(site, api))
    assert [r.order_id for r in again] == ["21134300100000001"]
    assert calls["detail"] == ["21134300100000001"] and calls["rejected"] == []


async def test_wrong_password_reports_site_message_and_logs_diagnostics(fake_costco, tmp_path, caplog):
    import httpx

    from pantry_agent.web import create_app

    site, api, _ = fake_costco
    with pytest.raises(CostcoLoginFailed, match="password is incorrect"):
        await fetch_warehouse_receipts("ben@example.com", "wrong", tmp_path / "costco-profile", 180,
                                       **_opts(site, api))
    logged = next(r.getMessage() for r in caplog.records if "costco.com diagnostics" in r.getMessage())
    info = json.loads(logged.split("\n", 1)[1])
    assert info["error"].startswith("CostcoLoginFailed") and info["url"].endswith("/LogonForm")
    assert {"tag": "input", "type": "password", "id": "password", "name": "p"} in info["fields"]
    assert any("password is incorrect" in m for m in info["messages"])
    assert "<email>" in info["text"] and "<number>" in info["text"]
    for secret in ("wrong", "ben@example.com", "111222333444", "error=1"):
        assert secret not in logged  # no typed values, emails, long numbers or query strings
    assert json.loads((tmp_path / "costco-debug/latest.json").read_text()) == info
    assert (tmp_path / "costco-debug/latest.png").exists()

    # The Pantry panel shows the same diagnostics and the screenshot.
    class S:  # minimal stand-in for the service: the debug page only needs settings
        class s:
            data_dir = tmp_path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(S)), base_url="http://p") as http:
        page = (await http.get("/costco-debug")).text
        assert "password is incorrect" in page and 'src="costco-debug.png"' in page
        png = await http.get("/costco-debug.png")
        assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
