"""Optional mirror into Grocy's stock, so Grocy-aware tools (Beacon's Grocy
cards via the HACS integration, grocy-mcp from a Claude client) see the same
pantry. Pantry Agent's own database stays the source of truth.

Uses Grocy's REST API directly: products are matched by exact name and
created when missing, with our shelf-life estimate as the default best-before.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

import httpx

log = logging.getLogger(__name__)


class GrocyClient:
    def __init__(self, base_url: str, api_key: str):
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/") + "/api", timeout=20,
                                       headers={"GROCY-API-KEY": api_key})
        self._defaults: dict[str, int] | None = None

    async def _get_defaults(self) -> dict[str, int]:
        """First location and quantity unit; Grocy requires both on a product."""
        if self._defaults is None:
            locs = (await self._http.get("/objects/locations")).json()
            units = (await self._http.get("/objects/quantity_units")).json()
            if not locs or not units:
                raise RuntimeError("Grocy needs at least one location and one quantity unit")
            self._defaults = {"location_id": locs[0]["id"], "qu_id": units[0]["id"]}
        return self._defaults

    async def ensure_product(self, name: str, shelf_life_days: int) -> int:
        r = await self._http.get("/objects/products", params={"query[]": f"name={name}"})
        r.raise_for_status()
        if found := r.json():
            return int(found[0]["id"])
        d = await self._get_defaults()
        r = await self._http.post("/objects/products", json={
            "name": name, "location_id": d["location_id"], "qu_id_purchase": d["qu_id"],
            "qu_id_stock": d["qu_id"], "default_best_before_days": shelf_life_days,
        })
        r.raise_for_status()
        return int(r.json()["created_object_id"])

    async def add_stock(self, product_id: int, amount: float, purchased: date, shelf_life_days: int,
                        price: float | None = None) -> None:
        body = {"amount": amount, "transaction_type": "purchase", "purchased_date": purchased.isoformat(),
                "best_before_date": (purchased + timedelta(days=shelf_life_days)).isoformat()}
        if price is not None:
            body["price"] = price
        r = await self._http.post(f"/stock/products/{product_id}/add", json=body)
        r.raise_for_status()

    async def aclose(self) -> None:
        await self._http.aclose()
