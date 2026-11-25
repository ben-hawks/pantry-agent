"""Costco in-warehouse receipts from costco.com (Orders & Purchases -> Warehouse).

Warehouse trips never send email, so we sign in with a real browser
(Playwright Chromium) and call the same order API the Orders page uses.
Matched against a recorded (sanitized) costco.com session:

* Sign-in is Azure AD B2C on signin.costco.com. Afterwards every call to
  ecom-api.costco.com carries `costco-x-authorization: Bearer <id_token>` plus
  `client-identifier` / `costco-x-wcs-clientId`. We capture those from the
  page's own first API request instead of guessing where the token is stored.
* The API is protected by Kasada (`x-kpsdk-*` headers). `x-kpsdk-cd` is a
  one-time proof of work, so captured kpsdk headers are never replayed. All
  our API calls are made with `fetch` *inside* the page, where Kasada's script
  attaches fresh ones, exactly as for the site's own requests.
* Receipts come in two steps: `receiptsWithCounts(startDate, endDate, ...)`
  lists receipts (item numbers only), and `receiptsWithCounts(barcode, ...)`
  returns one receipt's lines with descriptions, quantities and prices.

On failure, diagnostics go to /data/costco-debug/ (URL, API calls seen,
storage key names; no values, no passwords) plus a screenshot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from ..models import ExtractedReceipt, ReceiptLine

log = logging.getLogger(__name__)

SITE = "https://www.costco.com"
API_PATTERN = re.compile(r"https://ecom-api\.costco\.com/", re.I)
ORDERS_GRAPHQL = "https://ecom-api.costco.com/ebusiness/order/v1/orders/graphql"
WINDOW_DAYS = 90  # the site's own receipts view asks for about three months at a time

# Same queries the Orders page sends (from a recorded session), trimmed to the fields we use.
LIST_QUERY = """query receiptsWithCounts($startDate: String!, $endDate: String!,$documentType:String!,$documentSubType:String!) {
    receiptsWithCounts(startDate: $startDate, endDate: $endDate,documentType:$documentType,documentSubType:$documentSubType) {
    inWarehouse
    receipts{
    warehouseName receiptType documentType transactionDateTime transactionBarcode transactionType total
    totalItemCount
  }
}
  }"""

DETAIL_QUERY = """query receiptsWithCounts($barcode: String!,$documentType:String!) {
    receiptsWithCounts(barcode: $barcode,documentType:$documentType) {
receipts{
      warehouseName
      receiptType
      documentType
      transactionDateTime
      transactionDate
      transactionType
      transactionBarcode
      total
      subTotal
      taxes
      totalItemCount
      instantSavings
      itemArray {
        itemNumber
        itemDescription01
        itemDescription02
        itemDepartmentNumber
        unit
        amount
        itemUnitPriceAmount
      }
    }
  }
 }"""

# The API's CORS preflight allows exactly these request headers (plus Kasada's x-kpsdk-*,
# which the page's own fetch hook adds fresh). Anything else would make the browser refuse
# the request, so only these are copied from the captured call.
_REPLAY_HEADERS = {"costco-x-authorization", "client-identifier", "costco-x-wcs-clientid", "costco.env",
                   "costco-tracking-id"}
_AUTH_HEADER = "costco-x-authorization"


class CostcoNeedsVerification(RuntimeError):
    """Sign-in hit a verification step that needs a human once."""


class CostcoLoginFailed(RuntimeError):
    pass


class CostcoScrapeFailed(RuntimeError):
    pass


def site_date(d: date) -> str:
    """The receipts API takes dates like the site sends them: 9/01/2026."""
    return f"{d.month}/{d.day:02d}/{d.year}"


def date_windows(start: date, end: date, days: int = WINDOW_DAYS) -> list[tuple[date, date]]:
    out = []
    while start <= end:
        stop = min(end, start + timedelta(days=days - 1))
        out.append((start, stop))
        start = stop + timedelta(days=1)
    return out


def is_grocery_trip(r: dict[str, Any]) -> bool:
    """In-warehouse sales only: not gas, car wash, or returns."""
    kind = (r.get("receiptType") or "").lower().replace(" ", "-")
    sale = (r.get("transactionType") or "sales").lower() in ("sales", "sale")
    return kind in ("in-warehouse", "warehouse") and sale


def to_receipt(r: dict[str, Any]) -> ExtractedReceipt | None:
    if not is_grocery_trip(r):
        return None
    lines = []
    for it in r.get("itemArray") or []:
        name = " ".join(x.strip() for x in (it.get("itemDescription01"), it.get("itemDescription02")) if x).strip()
        amount = float(it.get("amount") or 0)
        # Instant savings / coupon lines are negative or start with "/" plus the item number.
        if not name or amount <= 0 or name.startswith("/"):
            continue
        qty = abs(float(it.get("unit") or 1)) or 1
        lines.append(ReceiptLine(raw_name=name, quantity=qty, unit_price=it.get("itemUnitPriceAmount"),
                                 total_price=amount, weight_lb=None))
    if not lines:
        return None
    when = r.get("transactionDate") or (r.get("transactionDateTime") or "")[:10] or None
    return ExtractedReceipt(
        is_purchase=True, store="costco", order_id=r.get("transactionBarcode"), purchased_at=when,
        lines=lines, total=r.get("total"), note=r.get("warehouseName") or "",
    )


class _Capture:
    """Remembers the signed-in API headers from the page's own requests."""

    def __init__(self, api_pattern: re.Pattern) -> None:
        self.api_pattern = api_pattern
        self.seen: list[str] = []
        self.headers: dict[str, str] | None = None
        self.got_auth = asyncio.Event()

    async def on_request(self, request) -> None:
        if request.method == "OPTIONS" or not self.api_pattern.match(request.url):
            return
        try:
            headers = await request.all_headers()
        except Exception:
            return
        self.seen.append(f"{request.method} {request.url.split('?')[0]}")
        if _AUTH_HEADER in {k.lower() for k in headers} and not self.got_auth.is_set():
            self.headers = {k: v for k, v in headers.items() if k.lower() in _REPLAY_HEADERS}
            if self.headers.get("costco.env") in (None, "undefined"):  # seen on the first call after sign-in
                self.headers["costco.env"] = "ecom"
            self.headers["content-type"] = "application/json-patch+json"
            self.headers["costco.service"] = "restOrders"  # captured call may be for another service
            self.got_auth.set()


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_LONG_NUMBER = re.compile(r"\b\d{6,}\b")

_PAGE_FACTS_JS = """() => {
  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const txt = e => (e.innerText || e.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 200);
  return {
    fields: [...document.querySelectorAll('input, select, textarea')].filter(vis).map(e =>
      ({tag: e.tagName.toLowerCase(), type: e.type || null, id: e.id || null, name: e.name || null})),
    buttons: [...document.querySelectorAll('button, input[type=submit], a[role=button]')].filter(vis)
      .map(e => ({id: e.id || null, text: txt(e) || e.value || null})).slice(0, 15),
    messages: [...document.querySelectorAll('.error, [role=alert], .alert, [aria-live], .pageLevel, .itemLevel')]
      .filter(vis).map(txt).filter(Boolean).slice(0, 10),
    headings: [...document.querySelectorAll('h1, h2, h3')].filter(vis).map(txt).filter(Boolean).slice(0, 10),
    frames: [...document.querySelectorAll('iframe')].map(f => (f.src || '').split('?')[0]).filter(Boolean),
    captcha: !!document.querySelector('[class*=captcha i], [id*=captcha i], iframe[src*=captcha i]'),
    text: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 800),
    storage_keys: {local: Object.keys(localStorage), session: Object.keys(sessionStorage)},
  };
}"""


def _mask(value: Any) -> Any:
    """Mask emails and long numbers (membership, card) anywhere in collected text."""
    if isinstance(value, str):
        return _LONG_NUMBER.sub("<number>", _EMAIL.sub("<email>", value))
    if isinstance(value, list):
        return [_mask(v) for v in value]
    if isinstance(value, dict):
        return {k: _mask(v) for k, v in value.items()}
    return value


async def collect_diagnostics(page, capture: "_Capture", error: str) -> dict[str, Any]:
    """What the scraper saw: never field values, cookies or tokens; URLs without query strings."""
    info: dict[str, Any] = {"error": error, "url": page.url.split("?")[0].split("#")[0]}
    try:
        info["title"] = await page.title()
        info.update(await page.evaluate(_PAGE_FACTS_JS))
    except Exception as e:  # page closed or navigating
        info["page_error"] = f"{type(e).__name__}: {e}"
    info["api_requests_seen"] = capture.seen[-40:]
    info["captured_header_names"] = sorted(capture.headers or {})
    return _mask(info)


async def _write_debug(debug_dir: Path, page, capture: "_Capture", error: str) -> dict[str, Any]:
    info = await collect_diagnostics(page, capture, error)
    # Primary output: the add-on log, which is easy to read from Home Assistant.
    log.error("costco.com diagnostics (also in the Pantry panel > Costco diagnostics):\n%s",
              json.dumps(info, indent=2))
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        (debug_dir / "latest.json").write_text(json.dumps(info, indent=2))
        await page.screenshot(path=str(debug_dir / "latest.png"), full_page=True)
    except Exception:
        log.exception("could not save Costco diagnostics files")
    return info


def _on_signin(url: str) -> bool:
    u = url.lower()
    return "signin" in u or "logon" in u


async def _sign_in(page, sign_in_url: str, username: str, password: str) -> None:
    await page.goto(sign_in_url, wait_until="domcontentloaded")
    if not _on_signin(page.url):
        return  # redirected away from sign-in: the saved browser profile is still signed in
    user_box = page.locator("#signInName, input[type=email], input[name=logonId]").first
    try:
        await user_box.wait_for(timeout=20000)
    except Exception:
        if not _on_signin(page.url):
            return
        raise CostcoLoginFailed(f"sign-in form not found at {page.url}") from None
    await user_box.fill(username)
    await page.locator("#password, input[type=password]").first.fill(password)
    await page.locator("#next, button[type=submit]").first.click()
    try:
        await page.wait_for_url(lambda u: not _on_signin(u), timeout=30000)
    except Exception:
        if await page.get_by_text(re.compile("verification code|verify your identity", re.I)).count():
            raise CostcoNeedsVerification("costco.com asked for a verification code") from None
        err = page.locator(".error:visible, [role=alert]:visible").first
        msg = (await err.inner_text()).strip() if await err.count() else "still on the sign-in page"
        raise CostcoLoginFailed(f"costco.com sign-in did not complete: {msg}") from None


_FETCH_JS = """async ([url, headers, body]) => {
    const r = await fetch(url, {method: 'POST', headers, body: JSON.stringify(body), credentials: 'include'});
    return {status: r.status, body: await r.text()};
}"""


async def _graphql(page, url: str, headers: dict[str, str], query: str, variables: dict[str, Any]) -> dict:
    result = await page.evaluate(_FETCH_JS, [url, headers, {"query": query, "variables": variables}])
    if result["status"] != 200:
        raise CostcoScrapeFailed(f"order API returned {result['status']}: {result['body'][:300]}")
    data = json.loads(result["body"])
    if data.get("errors") and not data.get("data"):
        raise CostcoScrapeFailed(f"order API error: {json.dumps(data['errors'])[:300]}")
    return data.get("data") or {}


async def fetch_warehouse_receipts(username: str, password: str, profile_dir: Path, lookback_days: int,
                                   *, already_have: Callable[[str], bool] = lambda barcode: False,
                                   site: str = SITE, api_pattern: re.Pattern = API_PATTERN,
                                   graphql_url: str = ORDERS_GRAPHQL, headless: bool = True,
                                   executable_path: str | None = None, pause: float = 1.0,
                                   ) -> list[ExtractedReceipt]:
    """Receipts from the last `lookback_days`, skipping barcodes `already_have` knows.
    `site`, `api_pattern` and `graphql_url` exist so tests can use a local fake."""
    from playwright.async_api import async_playwright  # heavy import; only when enabled

    profile_dir.mkdir(parents=True, exist_ok=True)
    debug_dir = profile_dir.parent / "costco-debug"
    capture = _Capture(api_pattern)
    end = date.today()
    start = end - timedelta(days=lookback_days)
    receipts: list[ExtractedReceipt] = []

    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(
            str(profile_dir), headless=headless, executable_path=executable_path,
            # Full Chromium's "new" headless mode looks like a normal browser to bot checks;
            # the default headless shell is easy to fingerprint.
            channel=None if executable_path else "chromium",
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        page.on("request", lambda req: asyncio.ensure_future(capture.on_request(req)))
        try:
            await _sign_in(page, site + "/LogonForm", username, password)
            if not capture.got_auth.is_set():
                # Any signed-in page calls the API (membership status at least); Orders calls more.
                await page.goto(site + "/OrderStatusCmd", wait_until="domcontentloaded")
            try:
                await asyncio.wait_for(capture.got_auth.wait(), timeout=45)
            except asyncio.TimeoutError:
                raise CostcoScrapeFailed("no signed-in API request seen after sign-in") from None

            listed: list[dict[str, Any]] = []
            for a, b in date_windows(start, end):
                data = await _graphql(page, graphql_url, capture.headers, LIST_QUERY, {
                    "startDate": site_date(a), "endDate": site_date(b),
                    "documentType": "all", "documentSubType": "all"})
                listed += (data.get("receiptsWithCounts") or {}).get("receipts") or []
                await asyncio.sleep(pause)
            todo = [r for r in listed if is_grocery_trip(r) and r.get("transactionBarcode")
                    and not already_have(r["transactionBarcode"])]
            log.info("costco.com: %d receipts listed, %d new in-warehouse trips to fetch", len(listed), len(todo))
            for r in todo:
                data = await _graphql(page, graphql_url, capture.headers, DETAIL_QUERY,
                                      {"barcode": r["transactionBarcode"], "documentType": "warehouse"})
                for detail in (data.get("receiptsWithCounts") or {}).get("receipts") or []:
                    if (rec := to_receipt(detail)) is not None:
                        receipts.append(rec)
                await asyncio.sleep(pause)
        except Exception as e:
            await _write_debug(debug_dir, page, capture, f"{type(e).__name__}: {e}")
            raise
        finally:
            await ctx.close()

    log.info("costco.com: imported %d warehouse receipts", len(receipts))
    return receipts
