"""Costco in-warehouse receipts from costco.com (Orders & Purchases -> Warehouse).

Warehouse trips never send email, so we sign in with a real browser
(Playwright Chromium) and read receipts the way the Orders page does.

We don't hard-code how costco.com authenticates its API calls (it has changed
before): after signing in we open the Orders page, let Costco's own JavaScript
call its order API, capture those requests' headers (which carry the login
token), and replay the receipts query with our date range using the same
headers. If the page itself asks for receipts, we reuse Costco's exact query.

On any failure a diagnostic file is written to /data/costco-debug/ (URL,
which API calls were seen, which storage keys exist - no values, no
passwords) plus a screenshot, so the scraper can be adjusted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ..models import ExtractedReceipt, ReceiptLine

log = logging.getLogger(__name__)

SITE = "https://www.costco.com"
API_HOST_PATTERN = re.compile(r"https://ecom-api\.costco\.com/.*graphql", re.I)
DEFAULT_GRAPHQL_URL = "https://ecom-api.costco.com/ebusiness/order/v1/orders/graphql"

RECEIPTS_QUERY = """
query receiptsWithCounts($startDate: String!, $endDate: String!, $documentType: String!, $documentSubType: String!) {
  receiptsWithCounts(startDate: $startDate, endDate: $endDate, documentType: $documentType, documentSubType: $documentSubType) {
    receipts {
      warehouseName receiptType documentType transactionDateTime transactionBarcode total
      itemArray { itemNumber itemDescription01 itemDescription02 unit amount itemUnitPriceAmount }
    }
  }
}"""

# Request headers we never replay (browser/transport-managed).
_DROP_HEADERS = {"content-length", "host", "cookie", "origin", "referer", "accept-encoding", "connection"}


class CostcoNeedsVerification(RuntimeError):
    """Sign-in hit a verification step that needs a human once."""


class CostcoLoginFailed(RuntimeError):
    pass


class CostcoScrapeFailed(RuntimeError):
    pass


def _to_receipt(r: dict[str, Any]) -> ExtractedReceipt | None:
    if (r.get("receiptType") or "").lower() not in ("in-warehouse", "warehouse", ""):
        return None  # gas station and other receipt types
    lines = []
    for it in r.get("itemArray") or []:
        name = " ".join(x for x in (it.get("itemDescription01"), it.get("itemDescription02")) if x).strip()
        amount = float(it.get("amount") or 0)
        if not name or amount <= 0:  # coupon / instant-savings lines have negative amounts
            continue
        qty = float(it.get("unit") or 1) or 1
        lines.append(ReceiptLine(raw_name=name, quantity=qty, unit_price=it.get("itemUnitPriceAmount"),
                                 total_price=amount, weight_lb=None))
    if not lines:
        return None
    return ExtractedReceipt(
        is_purchase=True, store="costco", order_id=r.get("transactionBarcode"),
        purchased_at=(r.get("transactionDateTime") or "")[:10] or None,
        lines=lines, total=r.get("total"), note=r.get("warehouseName") or "",
    )


def find_receipts(data: Any) -> list[dict[str, Any]]:
    """Receipt objects anywhere in a GraphQL response (the wrapper field name varies)."""
    found: list[dict[str, Any]] = []
    if isinstance(data, dict):
        if "itemArray" in data and ("transactionBarcode" in data or "transactionDateTime" in data):
            return [data]
        for v in data.values():
            found += find_receipts(v)
    elif isinstance(data, list):
        for v in data:
            found += find_receipts(v)
    return found


def with_date_range(body: dict[str, Any], start: date, end: date) -> dict[str, Any]:
    """Costco's own receipts request, re-aimed at our date range."""
    body = json.loads(json.dumps(body))
    v = body.setdefault("variables", {})
    fmt = "%m/%d/%Y" if "/" in str(v.get("startDate", "/")) else "%Y-%m-%d"
    v["startDate"], v["endDate"] = start.strftime(fmt), end.strftime(fmt)
    return body


class _Capture:
    """Remembers the order-API requests the Orders page makes."""

    def __init__(self, api_pattern: re.Pattern = API_HOST_PATTERN) -> None:
        self.api_pattern = api_pattern
        self.seen: list[str] = []
        self.api_url: str | None = None
        self.headers: dict[str, str] | None = None
        self.receipts_body: dict[str, Any] | None = None
        self.got_auth = asyncio.Event()

    async def on_request(self, request) -> None:
        if request.method != "POST" or not self.api_pattern.match(request.url):
            return
        try:
            headers = await request.all_headers()
            body = request.post_data_json
        except Exception:
            return
        name = (body or {}).get("operationName") or re.findall(r"(\w+)\s*\(", (body or {}).get("query", ""))[:1]
        self.seen.append(f"{request.url} {name}")
        if any("authorization" in k.lower() for k in headers):
            self.api_url = request.url
            self.headers = {k: v for k, v in headers.items() if k.lower() not in _DROP_HEADERS}
            self.got_auth.set()
        if body and "receipts" in (body.get("query") or ""):
            self.receipts_body = body


async def _write_debug(debug_dir: Path, page, capture: _Capture, error: str) -> None:
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        storage = await page.evaluate(
            "() => ({local: Object.keys(localStorage), session: Object.keys(sessionStorage)})")
        info = {"error": error, "url": page.url, "title": await page.title(),
                "api_requests_seen": capture.seen, "storage_keys": storage,
                "captured_auth_headers": sorted(capture.headers or {}),  # names only
                "captured_receipts_query": bool(capture.receipts_body)}
        (debug_dir / "latest.json").write_text(json.dumps(info, indent=2))
        await page.screenshot(path=str(debug_dir / "latest.png"), full_page=True)
        log.error("costco.com scrape failed; diagnostics in %s", debug_dir)
    except Exception:
        log.exception("could not write Costco diagnostics")


async def _sign_in(page, sign_in_url: str, username: str, password: str) -> None:
    await page.goto(sign_in_url, wait_until="domcontentloaded")
    if "signin" not in page.url.lower() and "logon" not in page.url.lower():
        return  # redirected away from sign-in: the saved browser profile is still signed in
    user_box = page.locator("#signInName, input[type=email], input[name=logonId]").first
    try:
        await user_box.wait_for(timeout=20000)
    except Exception:
        if "signin" not in page.url.lower() and "logon" not in page.url.lower():
            return  # already signed in (persistent profile)
        raise CostcoLoginFailed(f"sign-in form not found at {page.url}")
    await user_box.fill(username)
    await page.locator("#password, input[type=password]").first.fill(password)
    await page.locator("#next, button[type=submit]").first.click()
    try:
        await page.wait_for_url(lambda u: "signin" not in u.lower() and "logon" not in u.lower(), timeout=30000)
    except Exception:
        if await page.get_by_text(re.compile("verification code|verify your identity", re.I)).count():
            raise CostcoNeedsVerification("costco.com asked for a verification code") from None
        err = page.locator(".error:visible, [role=alert]:visible").first
        msg = (await err.inner_text()).strip() if await err.count() else "still on the sign-in page"
        raise CostcoLoginFailed(f"costco.com sign-in did not complete: {msg}") from None


async def fetch_warehouse_receipts(username: str, password: str, profile_dir: Path, lookback_days: int,
                                   *, site: str = SITE, api_pattern: re.Pattern = API_HOST_PATTERN,
                                   headless: bool = True, executable_path: str | None = None,
                                   ) -> list[ExtractedReceipt]:
    """`site` and `api_pattern` exist so tests can point this at a local fake costco.com."""
    from playwright.async_api import async_playwright  # heavy import; only when enabled

    profile_dir.mkdir(parents=True, exist_ok=True)
    debug_dir = profile_dir.parent / "costco-debug"
    capture = _Capture(api_pattern)
    end = date.today()
    start = end - timedelta(days=lookback_days)

    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(
            str(profile_dir), headless=headless, executable_path=executable_path,
            args=["--disable-blink-features=AutomationControlled"],
            user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"),
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        page.on("request", lambda req: asyncio.ensure_future(capture.on_request(req)))
        try:
            await _sign_in(page, site + "/LogonForm", username, password)
            await page.goto(site + "/OrderStatusCmd", wait_until="domcontentloaded")
            # Ask the page to load warehouse receipts if there's a tab for it.
            tab = page.get_by_text(re.compile(r"^\s*(in-)?warehouse\s*$", re.I)).first
            try:
                await tab.click(timeout=15000)
            except Exception:
                pass
            try:
                await asyncio.wait_for(capture.got_auth.wait(), timeout=45)
            except asyncio.TimeoutError:
                raise CostcoScrapeFailed("the Orders page made no authenticated order-API request") from None
            await asyncio.sleep(2)  # let a receipts request (if any) land too

            body = (with_date_range(capture.receipts_body, start, end) if capture.receipts_body else
                    {"query": RECEIPTS_QUERY, "variables": {
                        "startDate": start.strftime("%m/%d/%Y"), "endDate": end.strftime("%m/%d/%Y"),
                        "documentType": "all", "documentSubType": "all"}})
            url = capture.api_url if capture.receipts_body else (capture.api_url or DEFAULT_GRAPHQL_URL)
            result = await page.evaluate(
                """async ([url, headers, body]) => {
                    const r = await fetch(url, {method: 'POST', headers, body: JSON.stringify(body),
                                                credentials: 'include'});
                    return {status: r.status, body: await r.text()};
                }""", [url, capture.headers, body])
            if result["status"] != 200:
                raise CostcoScrapeFailed(f"receipts API returned {result['status']}: {result['body'][:300]}")
            data = json.loads(result["body"])
            if data.get("errors") and not data.get("data"):
                raise CostcoScrapeFailed(f"receipts API error: {json.dumps(data['errors'])[:300]}")
        except Exception as e:
            await _write_debug(debug_dir, page, capture, f"{type(e).__name__}: {e}")
            raise
        finally:
            await ctx.close()

    out = [r for r in (_to_receipt(x) for x in find_receipts(data)) if r]
    log.info("costco.com: %d warehouse receipts", len(out))
    return out
