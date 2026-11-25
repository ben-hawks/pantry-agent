"""Costco in-warehouse receipts from costco.com (Orders & Purchases -> Warehouse).

Warehouse trips never send email, so we sign in with a real browser
(Playwright Chromium) and call the same receipts API the Orders page uses.

Fragile by nature:
* Costco uses bot protection (Akamai). A persistent browser profile in /data
  keeps cookies between runs, which helps a lot; the first sign-in may need a
  one-time verification code (we surface that as an HA notification).
* The receipts endpoint and its headers are not a public API. The query below
  matches what the costco.com Orders page sends as of this writing; if it
  breaks, open the Orders page with dev tools, copy the `receiptsWithCounts`
  request, and update RECEIPTS_QUERY / _api_headers.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ..models import ExtractedReceipt, ReceiptLine

log = logging.getLogger(__name__)

SIGN_IN_URL = "https://www.costco.com/LogonForm"
ORDERS_URL = "https://www.costco.com/myaccount/#/app/4900eb1f-0c10-4bd9-99c3-c59e6c1ecebf/ordersandpurchases"
GRAPHQL_URL = "https://ecom-api.costco.com/ebusiness/order/v1/orders/graphql"

RECEIPTS_QUERY = """
query receiptsWithCounts($startDate: String!, $endDate: String!, $documentType: String!, $documentSubType: String!) {
  receiptsWithCounts(startDate: $startDate, endDate: $endDate, documentType: $documentType, documentSubType: $documentSubType) {
    receipts {
      warehouseName receiptType documentType transactionDateTime transactionBarcode total
      itemArray { itemNumber itemDescription01 itemDescription02 unit amount itemUnitPriceAmount }
    }
  }
}"""


class CostcoNeedsVerification(RuntimeError):
    """Sign-in hit a verification step that needs a human once."""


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


async def fetch_warehouse_receipts(username: str, password: str, profile_dir: Path,
                                   lookback_days: int) -> list[ExtractedReceipt]:
    from playwright.async_api import async_playwright  # heavy import; only when enabled

    profile_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        ctx = await pw.chromium.launch_persistent_context(
            str(profile_dir), headless=True,
            args=["--disable-blink-features=AutomationControlled"],
            user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"),
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(ORDERS_URL, wait_until="domcontentloaded")
            if "logon" in page.url.lower() or await page.locator("#signInName").count():
                await page.goto(SIGN_IN_URL, wait_until="domcontentloaded")
                await page.fill("#signInName", username)
                await page.fill("#password", password)
                await page.click("#next")
                await page.wait_for_load_state("networkidle")
                if await page.get_by_text("verification code", exact=False).count():
                    raise CostcoNeedsVerification("costco.com asked for a verification code")
                await page.goto(ORDERS_URL, wait_until="networkidle")

            end = date.today()
            start = end - timedelta(days=lookback_days)
            result = await page.evaluate(
                """async ([url, query, vars]) => {
                    const headers = {
                        'Content-Type': 'application/json-patch+json',
                        'costco.service': 'restOrders',
                        'costco.env': 'ecom',
                        'costco-x-authorization': 'Bearer ' + localStorage.getItem('idToken'),
                        'costco-x-wcs-clientId': localStorage.getItem('clientID'),
                        'client-identifier': '481b1aec-aa3b-454b-b81b-48187e28f205',
                    };
                    const r = await fetch(url, {method: 'POST', headers, body: JSON.stringify({query, variables: vars})});
                    return {status: r.status, body: await r.text()};
                }""",
                [GRAPHQL_URL, RECEIPTS_QUERY, {"startDate": start.strftime("%m/%d/%Y"),
                                               "endDate": end.strftime("%m/%d/%Y"),
                                               "documentType": "all", "documentSubType": "all"}],
            )
        finally:
            await ctx.close()

    if result["status"] != 200:
        raise RuntimeError(f"Costco receipts API returned {result['status']}: {result['body'][:300]}")
    import json
    data = json.loads(result["body"])
    receipts = (((data.get("data") or {}).get("receiptsWithCounts") or {}).get("receipts")) or []
    out = [r for r in (_to_receipt(x) for x in receipts) if r]
    log.info("costco.com: %d warehouse receipts", len(out))
    return out
