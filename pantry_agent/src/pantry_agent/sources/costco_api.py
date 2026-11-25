"""Costco in-warehouse receipts via Costco's order API, using a refresh token
from a browser where you're signed in to costco.com.

Approach adapted from costco-mcp by thehesiod (MIT):
https://github.com/thehesiod/costco-mcp

Why not a headless browser: costco.com's sign-in is protected by bot
detection (Kasada/Akamai) that silently blocks automated logins. Instead you
sign in normally in your own browser once, copy the long-lived refresh token
(the Pantry panel has a bookmarklet for that), and the add-on:

* exchanges the refresh token at Costco's Azure AD B2C token endpoint for a
  short-lived id_token, saving the rotated refresh token each time (so it
  keeps renewing while the add-on runs at least every few weeks);
* calls ecom-api.costco.com's order GraphQL API with that id_token, using
  Chrome's TLS fingerprint (curl_cffi) because Costco's edge drops
  connections that don't look like a browser.

Receipts come in two steps: list by date range (item numbers only), then one
detail call per new receipt (lines with descriptions, quantities, prices).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable

from curl_cffi.requests import AsyncSession

from ..models import ExtractedReceipt, ReceiptLine

log = logging.getLogger(__name__)

# Public identifiers that ship in costco.com's own JavaScript (not secrets).
TENANT_ID = "e0714dd4-784d-46d6-a278-3e29553483eb"
DEFAULT_POLICY = "b2c_1a_sso_wcs_signup_signin_221"  # seen in a recorded session (costco-mcp used _201)
MSAL_CLIENT_ID = "a3a5186b-7c89-4b4c-93a8-dd604e930757"
WCS_CLIENT_ID = "4900eb1f-0c10-4bd9-99c3-c59e6c1ecebf"
CLIENT_IDENTIFIER = "481b1aec-aa3b-454b-b81b-48187e28f205"

SIGNIN_BASE = "https://signin.costco.com"
ORDERS_GRAPHQL = "https://ecom-api.costco.com/ebusiness/order/v1/orders/graphql"
IMPERSONATE = "chrome"  # curl_cffi's newest Chrome fingerprint
WINDOW_DAYS = 90

_BROWSER_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.costco.com",
    "Referer": "https://www.costco.com/",
}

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


class CostcoNotConnected(RuntimeError):
    """No refresh token saved yet."""


class CostcoTokenExpired(RuntimeError):
    """Costco rejected the refresh token; the household needs to paste a new one."""


class CostcoAPIError(RuntimeError):
    pass


# ---- token handling ----------------------------------------------------------

@dataclass
class CostcoToken:
    refresh_token: str
    policy: str = DEFAULT_POLICY


def parse_pasted_token(text: str, default_policy: str = DEFAULT_POLICY) -> CostcoToken:
    """Accepts what the bookmarklet copies ("<policy>|<token>") or a bare token."""
    text = text.strip().strip('"')
    if "|" in text:
        policy, _, token = text.partition("|")
        if policy.lower().startswith("b2c_1a_") and token:
            return CostcoToken(token.strip(), policy.strip().lower())
    if text.startswith("{"):  # the raw MSAL localStorage value
        try:
            return CostcoToken(json.loads(text)["secret"], default_policy)
        except (ValueError, KeyError):
            pass
    if len(text) < 100 or any(c.isspace() for c in text):
        raise ValueError("that doesn't look like a Costco refresh token")
    return CostcoToken(text, default_policy)


def _jwt_exp(token: str) -> float:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, ValueError, KeyError):
        return 0.0


# Bookmarklet: on costco.com, copy "<policy>|<refresh token>" from MSAL's localStorage.
BOOKMARKLET = (
    "javascript:(()=>{const k=Object.keys(localStorage).find(k=>k.includes('-refreshtoken-'));"
    "if(!k){alert('No Costco sign-in found. Sign in to costco.com first, then click this again.');return}"
    "let v;try{v=JSON.parse(localStorage.getItem(k))}catch(e){v=null}"
    "if(!v||!v.secret){alert('Found the Costco sign-in, but in a format this bookmarklet does not recognise.');return}"
    "const p=(k.match(/b2c_1a_[a-z0-9_]+/i)||['b2c_1a_sso_wcs_signup_signin_221'])[0];"
    "const t=p.toLowerCase()+'|'+v.secret;"
    "navigator.clipboard.writeText(t).then(()=>alert('Costco token copied. Paste it into the Pantry panel.'),"
    "()=>prompt('Copy this and paste it into the Pantry panel:',t))})()"
)


@dataclass
class CostcoClient:
    """Mints id_tokens from the stored refresh token and calls the order API.

    `load` / `save` persist the (rotating) refresh token. The base URLs exist so
    tests can point at a local fake.
    """
    load: Callable[[], CostcoToken | None]
    save: Callable[[CostcoToken], None]
    signin_base: str = SIGNIN_BASE
    graphql_url: str = ORDERS_GRAPHQL
    impersonate: str | None = IMPERSONATE
    _id_token: str | None = field(default=None, repr=False)

    def _session(self) -> AsyncSession:
        return AsyncSession(impersonate=self.impersonate, timeout=30) if self.impersonate else AsyncSession(timeout=30)

    async def _bearer(self, session: AsyncSession, force: bool = False) -> str:
        if self._id_token and not force and _jwt_exp(self._id_token) - time.time() > 120:
            return self._id_token
        tok = self.load()
        if tok is None:
            raise CostcoNotConnected("Costco isn't connected yet: paste a token in the Pantry panel")
        url = f"{self.signin_base}/{TENANT_ID}/{tok.policy}/oauth2/v2.0/token"
        r = await session.post(url, data={
            "client_id": MSAL_CLIENT_ID, "scope": "openid profile offline_access",
            "grant_type": "refresh_token", "refresh_token": tok.refresh_token,
        }, headers={**_BROWSER_HEADERS, "Content-Type": "application/x-www-form-urlencoded"})
        if r.status_code in (400, 401):
            raise CostcoTokenExpired(f"Costco rejected the saved sign-in ({r.status_code}); "
                                     "paste a fresh token in the Pantry panel")
        if r.status_code != 200:
            raise CostcoAPIError(f"Costco sign-in service returned {r.status_code}")
        data = r.json()
        self._id_token = data["id_token"]
        if data.get("refresh_token") and data["refresh_token"] != tok.refresh_token:
            self.save(CostcoToken(data["refresh_token"], tok.policy))  # rotated: keep the new one
        return self._id_token

    async def graphql(self, session: AsyncSession, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(2):
            headers = {**_BROWSER_HEADERS, "Content-Type": "application/json-patch+json",
                       "costco-x-authorization": f"Bearer {await self._bearer(session, force=attempt > 0)}",
                       "costco-x-wcs-clientid": WCS_CLIENT_ID, "client-identifier": CLIENT_IDENTIFIER,
                       "costco.env": "ecom", "costco.service": "restOrders"}
            r = await session.post(self.graphql_url, json={"query": query, "variables": variables}, headers=headers)
            if r.status_code == 401 and attempt == 0:
                continue  # id_token may have been revoked early; mint a new one once
            if r.status_code != 200:
                raise CostcoAPIError(f"Costco order API returned {r.status_code}: {r.text[:200]}")
            body = r.json()
            if body.get("errors") and not body.get("data"):
                raise CostcoAPIError(f"Costco order API error: {json.dumps(body['errors'])[:200]}")
            return body.get("data") or {}
        raise CostcoAPIError("Costco order API kept returning 401")


# ---- receipts ------------------------------------------------------------------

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
        if not name or amount <= 0 or name.startswith("/"):  # instant savings / coupon lines
            continue
        qty = abs(float(it.get("unit") or 1)) or 1
        lines.append(ReceiptLine(raw_name=name, quantity=qty, unit_price=it.get("itemUnitPriceAmount"),
                                 total_price=amount, weight_lb=None))
    if not lines:
        return None
    when = r.get("transactionDate") or (r.get("transactionDateTime") or "")[:10] or None
    return ExtractedReceipt(is_purchase=True, store="costco", order_id=r.get("transactionBarcode"),
                            purchased_at=when, lines=lines, total=r.get("total"), note=r.get("warehouseName") or "")


async def fetch_warehouse_receipts(client: CostcoClient, lookback_days: int, *,
                                   already_have: Callable[[str], bool] = lambda b: False,
                                   pause: float = 1.0) -> list[ExtractedReceipt]:
    end = date.today()
    start = end - timedelta(days=lookback_days)
    out: list[ExtractedReceipt] = []
    async with client._session() as session:
        listed: list[dict[str, Any]] = []
        for a, b in date_windows(start, end):
            data = await client.graphql(session, LIST_QUERY, {
                "startDate": site_date(a), "endDate": site_date(b), "documentType": "all", "documentSubType": "all"})
            listed += (data.get("receiptsWithCounts") or {}).get("receipts") or []
            await asyncio.sleep(pause)
        todo = [r for r in listed if is_grocery_trip(r) and r.get("transactionBarcode")
                and not already_have(r["transactionBarcode"])]
        log.info("costco: %d receipts listed, %d new in-warehouse trips", len(listed), len(todo))
        for r in todo:
            data = await client.graphql(session, DETAIL_QUERY,
                                        {"barcode": r["transactionBarcode"], "documentType": "warehouse"})
            for detail in (data.get("receiptsWithCounts") or {}).get("receipts") or []:
                if (rec := to_receipt(detail)) is not None:
                    out.append(rec)
            await asyncio.sleep(pause)
    return out
