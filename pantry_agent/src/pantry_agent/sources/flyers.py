"""Weekly ads (ALDI, Walmart, Costco) from Flipp, the flyer service those stores publish through.

Flipp has no documented public API; this uses the JSON its own web app reads. Expect it to
change without notice: everything here fails soft and the rest of Pantry Agent carries on.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

import httpx

log = logging.getLogger(__name__)

BASE = "https://backflipp.wishabi.com/flipp"
USER_AGENT = "PantryAgent/1 (Home Assistant add-on)"
STORES = {"aldi": "aldi", "walmart": "walmart", "costco": "costco"}


@dataclass
class Deal:
    id: int
    store: str
    name: str
    price: float | None
    price_text: str
    valid_from: str  # YYYY-MM-DD
    valid_to: str
    flyer_id: int


def store_for(merchant: str) -> str | None:
    m = (merchant or "").strip().lower()
    return next((key for key, prefix in STORES.items() if m.startswith(prefix)), None)


def _day(ts: str | None) -> str:
    try:
        return datetime.fromisoformat(ts).date().isoformat() if ts else ""
    except ValueError:
        return (ts or "")[:10]


def _price(raw) -> float | None:
    try:
        return round(float(str(raw).replace("$", "").replace(",", "")), 2)
    except (TypeError, ValueError):
        return None


def to_deal(store: str, item: dict) -> Deal | None:
    """None for banners and tiles without a price."""
    if item.get("display_type") == 5 or not (item.get("name") or "").strip():
        return None
    price = _price(item.get("price"))
    shown = f"${price:.2f}" if price is not None else (f"${item['price']}" if item.get("price") else "")
    text = " ".join(t for t in (item.get("pre_price_text"), shown,
                                item.get("post_price_text"), item.get("sale_story")) if t).strip()
    if price is None and not text:
        return None
    return Deal(id=int(item["id"]), store=store, name=" ".join(item["name"].split()), price=price,
                price_text=text or "see ad", valid_from=_day(item.get("valid_from")),
                valid_to=_day(item.get("valid_to")), flyer_id=int(item.get("flyer_id") or 0))


class Flipp:
    def __init__(self, timeout: float = 20):
        self._http = httpx.AsyncClient(base_url=BASE, timeout=timeout, headers={"User-Agent": USER_AGENT})

    async def flyers(self, postal_code: str) -> list[dict]:
        """Grocery flyers from our stores near that ZIP that haven't ended."""
        r = await self._http.get("/flyers", params={"locale": "en-us", "postal_code": postal_code})
        r.raise_for_status()
        today = date.today().isoformat()
        out = []
        for f in r.json().get("flyers") or []:
            store = store_for(f.get("merchant"))
            if not store or "Groceries" not in (f.get("categories") or []) or _day(f.get("valid_to")) < today:
                continue
            out.append({**f, "store": store})
        return out

    async def deals(self, flyer: dict) -> list[Deal]:
        r = await self._http.get(f"/flyers/{flyer['id']}", params={"locale": "en-us"})
        r.raise_for_status()
        return [d for d in (to_deal(flyer["store"], i) for i in r.json().get("items") or []) if d]

    async def aclose(self) -> None:
        await self._http.aclose()
