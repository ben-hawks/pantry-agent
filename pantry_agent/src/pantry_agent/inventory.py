"""Estimate what's still in the house from purchase history.

No one logs what they eat, so stock is inferred:

* Each purchase is a "lot" that runs out at the earlier of
  (a) spoilage: purchase date + shelf life, and
  (b) consumption: purchase date + how long a purchase of that size usually
      lasts this household, learned from the gaps between repeat purchases.
* Household corrections override the estimate: "used up"/"tossed" closes all
  lots bought on or before that day; "still have" extends the newest lot.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, Literal

Status = Literal["fresh", "use_soon", "expired", "likely_out"]


@dataclass
class Purchase:
    product_id: int
    name: str
    purchased_at: date
    quantity: float
    shelf_life_days: int
    is_food: bool = True
    category: str = "other"
    storage: str = "pantry"
    store: str = ""


@dataclass
class Adjustment:
    product_id: int
    at: date
    kind: Literal["used_up", "tossed", "still_have", "set_qty"]
    quantity: float | None = None  # for set_qty: how many are left as of `at`


@dataclass
class PantryItem:
    product_id: int
    name: str
    category: str
    storage: str
    is_food: bool
    last_purchased: date
    quantity: float  # on hand now (after any "N left" correction)
    spoils_on: date
    runs_out_on: date | None  # None until there's enough history to learn a rate
    status: Status
    purchase_count: int
    usual_store: str
    days_per_unit: float | None = None
    bought_quantity: float = 1  # how many the last trip brought home
    stores: dict[str, int] = field(default_factory=dict)
    unit: str = ""  # optional: what quantity counts ("lb", "breasts"); blank = packs/items

    @property
    def gone_on(self) -> date:
        return min(d for d in (self.spoils_on, self.runs_out_on) if d is not None)


def days_per_unit(purchases: list[Purchase]) -> float | None:
    """Median days one unit lasts, from gaps between purchase trips.

    Needs at least 3 trips (2 gaps) so one odd gap can't dominate.
    """
    trips: dict[date, float] = {}
    for p in purchases:
        trips[p.purchased_at] = trips.get(p.purchased_at, 0) + p.quantity
    days = sorted(trips)
    if len(days) < 3:
        return None
    rates = [(b - a).days / trips[a] for a, b in zip(days, days[1:]) if trips[a] > 0 and (b - a).days > 0]
    return statistics.median(rates) if len(rates) >= 2 else None


def estimate(purchases: Iterable[Purchase], adjustments: Iterable[Adjustment] = (),
             today: date | None = None, use_soon_days: int = 3, history_days: int = 120,
             drop_expired_after_days: int | None = 30) -> list[PantryItem]:
    """Current pantry estimate. Items that expired more than `drop_expired_after_days`
    ago are left out (None keeps them); purchase history is never deleted, so a
    new purchase brings the item straight back."""
    today = today or date.today()
    by_product: dict[int, list[Purchase]] = {}
    for p in purchases:
        by_product.setdefault(p.product_id, []).append(p)
    adj_by_product: dict[int, list[Adjustment]] = {}
    for a in adjustments:
        adj_by_product.setdefault(a.product_id, []).append(a)

    items: list[PantryItem] = []
    for pid, plist in by_product.items():
        plist.sort(key=lambda p: p.purchased_at)
        last_day = plist[-1].purchased_at
        last_lot = [p for p in plist if p.purchased_at == last_day]
        qty = sum(p.quantity for p in last_lot)
        latest = last_lot[-1]

        rate = days_per_unit(plist)
        spoils_on = last_day + timedelta(days=latest.shelf_life_days)
        runs_out_on = last_day + timedelta(days=round(rate * qty)) if rate else None

        closed = False
        for a in sorted(adj_by_product.get(pid, []), key=lambda a: a.at):
            if a.at < last_day:
                continue  # a correction before the newest purchase doesn't apply to it
            if a.kind in ("used_up", "tossed"):
                closed = True
            elif a.kind == "still_have":
                closed = False
                # It lasted at least this long; push the consumption estimate out.
                if runs_out_on is not None and runs_out_on <= a.at:
                    runs_out_on = a.at + timedelta(days=max(1, round((rate or 1) * qty / 2)))
            elif a.kind == "set_qty" and a.quantity is not None:
                # The household counted what's left: restart the consumption estimate from here.
                qty = max(0.0, a.quantity)
                closed = qty <= 0
                if rate:
                    runs_out_on = a.at + timedelta(days=max(1, round(rate * qty)))

        gone_on = min(d for d in (spoils_on, runs_out_on) if d is not None)
        if closed or (runs_out_on is not None and runs_out_on <= today):
            status: Status = "likely_out"
        elif spoils_on <= today:
            status = "expired"
        elif gone_on <= today + timedelta(days=use_soon_days) and spoils_on <= today + timedelta(days=use_soon_days):
            status = "use_soon"
        else:
            status = "fresh"

        # Drop long-gone, never-repurchased items so the pantry view stays useful.
        if status in ("expired", "likely_out") and (today - last_day).days > history_days:
            continue
        if (status == "expired" and drop_expired_after_days is not None
                and (today - spoils_on).days > drop_expired_after_days):
            continue

        stores: dict[str, int] = {}
        for p in plist:
            stores[p.store] = stores.get(p.store, 0) + 1
        items.append(PantryItem(
            product_id=pid, name=latest.name, category=latest.category, storage=latest.storage,
            is_food=latest.is_food, last_purchased=last_day, quantity=qty, spoils_on=spoils_on,
            bought_quantity=sum(p.quantity for p in last_lot),
            runs_out_on=runs_out_on, status=status, purchase_count=len({p.purchased_at for p in plist}),
            usual_store=max(stores, key=stores.get), days_per_unit=rate, stores=stores,
        ))
    order = {"use_soon": 0, "fresh": 1, "expired": 2, "likely_out": 3}
    items.sort(key=lambda i: (order[i.status], i.gone_on))
    return items


def restock_candidates(items: list[PantryItem], today: date | None = None, within_days: int = 4,
                       min_purchases: int = 3) -> list[PantryItem]:
    """Regular buys that are out or will be soon."""
    today = today or date.today()
    soon = today + timedelta(days=within_days)
    return [i for i in items if i.purchase_count >= min_purchases
            and (i.status == "likely_out" or (i.runs_out_on is not None and i.runs_out_on <= soon))]


@dataclass
class Reservation:
    """Food an upcoming meal (planned, or an idea waiting for an answer) is counting on."""
    meal: str
    day: date
    amount: float | None  # None: the meal uses all of it
    planned: bool         # on the plan (vs an idea)


def _reserved_text(i: PantryItem, held: list[Reservation]) -> str:
    unit = f" {i.unit}" if i.unit else ""
    who = ", ".join(f"{r.meal} ({r.day.strftime('%a')}{'' if r.planned else ', idea'})" for r in held)
    if any(r.amount is None for r in held):
        return f"all set aside for {who}; none free; "
    total = sum(r.amount for r in held)
    free = max(0.0, round(i.quantity - total, 2))
    return f"{total:g}{unit} set aside for {who}; {f'{free:g}{unit} free' if free else 'none free'}; "


def pantry_summary(items: list[PantryItem], today: date | None = None,
                   reserved: dict[str, list[Reservation]] | None = None) -> str:
    """Compact text for prompts: food on hand, soonest-expiring first. With `reserved`
    (lower-case item name -> upcoming meals counting on it), each line says what's
    already spoken for and what's free."""
    today = today or date.today()
    reserved = reserved or {}
    lines = []
    for i in items:
        if not i.is_food or i.status in ("expired",):
            continue
        left = (i.gone_on - today).days
        when = f"use within {left}d" if i.status != "likely_out" else "probably gone"
        # Amounts in the item's unit ("4 lb on hand"), so meal ideas can say how much they use.
        count = f"{i.quantity:g}{' ' + i.unit if i.unit else ''} on hand; " if i.quantity > 1 or i.unit else ""
        held = reserved.get(i.name.lower())
        spoken = _reserved_text(i, held) if held else ""
        lines.append(f"- {i.name} [{i.status}; {count}{spoken}{i.storage}; {when}; bought {i.last_purchased.isoformat()}]")
    return "\n".join(lines) or "(no purchase history yet)"
