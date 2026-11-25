"""Costco import via refresh token, against a local fake of Costco's B2C token
endpoint and order GraphQL API (requests go through curl_cffi, as in production)."""

import asyncio
import base64
import json
import socket
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web

from pantry_agent.sources.costco_api import (BOOKMARKLET, CLIENT_IDENTIFIER, MSAL_CLIENT_ID, TENANT_ID,
                                             WCS_CLIENT_ID, CostcoClient, CostcoToken, CostcoTokenExpired,
                                             fetch_warehouse_receipts, parse_pasted_token, site_date)

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
POLICY = "b2c_1a_sso_wcs_signup_signin_221"
RT0 = "R" * 1500


def _day(n):
    return (TODAY - timedelta(days=n)).isoformat()


def _jwt(exp):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{b({'alg': 'none'})}.{b({'exp': exp, 'email': 'x@example.com'})}.sig"


DETAILS = {
    "B1": {"receiptType": "In-Warehouse", "transactionType": "Sales", "transactionBarcode": "B1",
           "transactionDate": _day(5), "transactionDateTime": _day(5) + "T14:02:00", "total": 22.96,
           "warehouseName": "AURORA",
           "itemArray": [
               {"itemNumber": "1", "itemDescription01": "KS ORG EGGS", "itemDescription02": "24CT", "unit": 1,
                "amount": 7.99, "itemUnitPriceAmount": 7.99},
               {"itemNumber": "1", "itemDescription01": "/1", "unit": -1, "amount": -2.0},
               {"itemNumber": "2", "itemDescription01": "ROTISSERIE", "unit": 3, "amount": 14.97,
                "itemUnitPriceAmount": 4.99}]},
    "B2": {"receiptType": "In-Warehouse", "transactionType": "Sales", "transactionBarcode": "B2",
           "transactionDate": _day(140), "transactionDateTime": _day(140) + "T10:00:00", "total": 11.99,
           "itemArray": [{"itemNumber": "3", "itemDescription01": "KS BUTTER", "unit": 1, "amount": 11.99}]},
}
LISTED = [{k: v for k, v in d.items() if k not in ("itemArray", "transactionDate")} for d in DETAILS.values()] + [
    {"receiptType": "Gas Station", "transactionType": "Sales", "transactionBarcode": "G1",
     "transactionDateTime": _day(3) + "T08:00:00"},
    {"receiptType": "In-Warehouse", "transactionType": "Refund", "transactionBarcode": "R1",
     "transactionDateTime": _day(4) + "T08:00:00"},
]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def fake_costco():
    state = {"refresh": RT0, "id_tokens": set(), "revoked_ids": set(), "calls": [], "token_calls": 0,
             "expired": False}

    async def token(request):
        assert request.match_info["tenant"] == TENANT_ID and request.match_info["policy"] == POLICY
        form = await request.post()
        state["token_calls"] += 1
        if state["expired"] or form.get("refresh_token") != state["refresh"]:
            return web.Response(status=400, text="<html>AADB2C90080: The provided grant has expired.</html>")
        assert form["client_id"] == MSAL_CLIENT_ID and form["grant_type"] == "refresh_token"
        assert "offline_access" in form["scope"]
        idt = _jwt(int(time.time()) + 3600) + str(state["token_calls"])
        state["id_tokens"].add(idt)
        state["refresh"] = f"R{state['token_calls']}" + "R" * 1500  # B2C rotates refresh tokens
        return web.json_response({"id_token": idt, "token_type": "Bearer", "refresh_token": state["refresh"]})

    async def graphql(request):
        auth = request.headers.get("costco-x-authorization", "")
        bearer = auth.removeprefix("Bearer ")
        if (bearer not in state["id_tokens"] or bearer in state["revoked_ids"]
                or request.headers.get("client-identifier") != CLIENT_IDENTIFIER
                or request.headers.get("costco-x-wcs-clientid") != WCS_CLIENT_ID):
            return web.json_response({"description": {"value": "Invalid credentials"}}, status=401)
        body = json.loads(await request.text())
        v = body["variables"]
        state["calls"].append(v)
        if "barcode" in v:
            d = DETAILS.get(v["barcode"])
            return web.json_response({"data": {"receiptsWithCounts": {"receipts": [d] if d else []}}})
        start = datetime.strptime(v["startDate"], "%m/%d/%Y").date()
        end = datetime.strptime(v["endDate"], "%m/%d/%Y").date()
        if (end - start).days > 92:
            return web.json_response({"errors": [{"message": "range too large"}]})
        hits = [r for r in LISTED if start <= date.fromisoformat(r["transactionDateTime"][:10]) <= end]
        return web.json_response({"data": {"receiptsWithCounts": {"receipts": hits}}})

    app = web.Application()
    app.router.add_post("/{tenant}/{policy}/oauth2/v2.0/token", token)
    app.router.add_post("/ebusiness/order/v1/orders/graphql", graphql)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield f"http://127.0.0.1:{port}", state
    await runner.cleanup()


def _client(base, store):
    return CostcoClient(load=lambda: store.get("t"), save=lambda t: store.__setitem__("t", t),
                        signin_base=base, graphql_url=base + "/ebusiness/order/v1/orders/graphql")


def test_parse_pasted_token():
    t = parse_pasted_token(f"  B2C_1A_SSO_WCS_SIGNUP_SIGNIN_299|{RT0}\n")
    assert (t.policy, t.refresh_token) == ("b2c_1a_sso_wcs_signup_signin_299", RT0)
    assert parse_pasted_token(json.dumps({"secret": RT0, "credentialType": "RefreshToken"})).refresh_token == RT0
    assert parse_pasted_token(RT0).policy == POLICY
    with pytest.raises(ValueError):
        parse_pasted_token("hello")
    assert site_date(date(2026, 9, 1)) == "9/01/2026"


async def test_imports_receipts_and_keeps_rotated_token(fake_costco):
    base, state = fake_costco
    store = {"t": CostcoToken(RT0, POLICY)}
    receipts = await fetch_warehouse_receipts(_client(base, store), 180, pause=0)
    assert {r.order_id for r in receipts} == {"B1", "B2"}  # 140-day-old trip found; gas and refund skipped
    eggs, chicken = next(r for r in receipts if r.order_id == "B1").lines
    assert (eggs.raw_name, eggs.total_price, chicken.quantity) == ("KS ORG EGGS 24CT", 7.99, 3)
    assert len([c for c in state["calls"] if "startDate" in c]) == 3  # <=90-day windows
    assert sorted(c["barcode"] for c in state["calls"] if "barcode" in c) == ["B1", "B2"]
    assert state["token_calls"] == 1  # one id_token reused for every call
    assert store["t"].refresh_token == state["refresh"] != RT0  # rotated token saved


async def test_skips_known_receipts_and_recovers_from_401(fake_costco):
    base, state = fake_costco
    store = {"t": CostcoToken(RT0, POLICY)}
    client = _client(base, store)
    await fetch_warehouse_receipts(client, 30, pause=0)
    state["revoked_ids"] |= state["id_tokens"]  # Costco revokes the cached id_token early
    state["calls"].clear()
    again = await fetch_warehouse_receipts(client, 30, already_have=lambda b: b == "B1", pause=0)
    assert again == [] and not [c for c in state["calls"] if "barcode" in c]
    assert state["token_calls"] == 2  # minted a fresh id_token after the 401


async def test_expired_sign_in(fake_costco):
    base, state = fake_costco
    state["expired"] = True
    with pytest.raises(CostcoTokenExpired):
        await fetch_warehouse_receipts(_client(base, {"t": CostcoToken(RT0, POLICY)}), 30, pause=0)


async def test_service_and_panel_flow(fake_costco, svc):  # noqa: F811
    import httpx

    from pantry_agent.web import create_app

    base, state = fake_costco
    svc.s.costco.enabled = True
    svc.costco_pause = 0
    # Point the service at the fake Costco before anything can run (saving a token starts an import).
    svc._costco = CostcoClient(load=svc.costco_token, save=svc.save_costco_token, signin_base=base,
                               graphql_url=base + "/ebusiness/order/v1/orders/graphql")
    app = create_app(svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p") as http:
        page = (await http.get("/settings")).text
        assert "Pantry: copy Costco token" in page and "not connected" in page
        r = await http.post("/costco/connect", data={"token": "too short"})
        assert r.status_code == 303 and "not saved" in (await http.get("/settings")).text
        r = await http.post("/costco/connect", data={"token": f"{POLICY}|{RT0}"})
        assert r.status_code == 303
        await asyncio.sleep(0.5)  # let the import that saving started finish
    assert state["token_calls"] >= 1  # it went to the fake, not costco.com
    assert len(svc.db.purchase_history()) == 3  # B1: eggs + rotisserie, B2: butter
    assert svc.costco_token().refresh_token == state["refresh"]  # rotation persisted in the database
    bought = {r["name"] for r in svc.db.purchase_history()}
    assert bought == {"ks org eggs 24ct", "rotisserie", "ks butter"}
    assert await svc.ingest_costco() == 0  # nothing new: no detail calls repeated

    # Expiry: status in the panel, and only one notification however often it runs.
    state["expired"] = True
    svc._costco._id_token = None
    assert await svc.ingest_costco() == 0
    assert await svc.ingest_costco() == 0
    notes = [c for c in svc.ha_calls if "Costco sign-in expired" in json.dumps(c[1])]
    assert len(notes) == 1
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p") as http:
        assert "sign-in expired" in (await http.get("/settings")).text


CHROMIUM = "/opt/pw-browsers/chromium"


@pytest.mark.skipif(not Path(CHROMIUM).exists(), reason="no Chromium available")
async def test_bookmarklet_copies_policy_and_token():
    """Run the real bookmarklet in Chromium on a page with MSAL-style storage."""
    pytest.importorskip("playwright")
    from playwright.async_api import async_playwright

    key = (f"0a1b2c3d-{POLICY}.{TENANT_ID}-signin.costco.com-refreshtoken-{MSAL_CLIENT_ID}----")
    value = json.dumps({"credentialType": "RefreshToken", "secret": RT0, "clientId": MSAL_CLIENT_ID})

    async def page_handler(request):
        return web.Response(text="<title>Costco</title>ok", content_type="text/html")
    app = web.Application()
    app.router.add_get("/", page_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=CHROMIUM)
            ctx = await browser.new_context(permissions=["clipboard-read", "clipboard-write"])
            page = await ctx.new_page()
            await page.goto(f"http://localhost:{port}/")
            alerts = []

            async def on_dialog(d):
                alerts.append(d.message)
                await d.accept()
            page.on("dialog", on_dialog)
            await page.evaluate("([k, v]) => localStorage.setItem(k, v)", [key, value])
            await page.evaluate(BOOKMARKLET.removeprefix("javascript:"))
            await page.wait_for_timeout(300)
            assert alerts and "copied" in alerts[0]
            copied = await page.evaluate("navigator.clipboard.readText()")
            assert parse_pasted_token(copied) == CostcoToken(RT0, POLICY)
            # Signed out: a clear message, nothing copied.
            await page.evaluate("localStorage.clear()")
            await page.evaluate(BOOKMARKLET.removeprefix("javascript:"))
            await page.wait_for_timeout(300)
            assert "Sign in to costco.com first" in alerts[-1]
            await browser.close()
    finally:
        await runner.cleanup()
