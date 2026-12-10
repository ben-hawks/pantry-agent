"""SQLite store: purchase history, the product catalog, and meal feedback.

This is the source of truth for history and learning. Grocy (optional) and
Beacon receive copies.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .models import ExtractedReceipt, MealIdea, NormalizedProduct

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,            -- email:<account> | costco_api | scan
    store TEXT NOT NULL,
    external_id TEXT NOT NULL,       -- order id, or a hash for scans without one
    purchased_at TEXT NOT NULL,      -- YYYY-MM-DD
    total REAL,
    note TEXT,
    ingested_at TEXT NOT NULL,
    UNIQUE (store, external_id)
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    is_food INTEGER NOT NULL,
    storage TEXT NOT NULL,
    shelf_life_days INTEGER NOT NULL,
    opened_shelf_life_days INTEGER,
    servings_per_unit REAL,
    grocy_product_id INTEGER
);
CREATE TABLE IF NOT EXISTS product_aliases (
    store TEXT NOT NULL,
    raw_name TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    PRIMARY KEY (store, raw_name)
);
CREATE TABLE IF NOT EXISTS purchase_items (
    id INTEGER PRIMARY KEY,
    receipt_id INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
    raw_name TEXT NOT NULL,
    product_id INTEGER REFERENCES products(id),
    quantity REAL NOT NULL,
    unit_price REAL,
    total_price REAL
);
-- "We have N left" corrections (separate table: adjustments.kind has a CHECK constraint).
CREATE TABLE IF NOT EXISTS quantity_adjustments (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    at TEXT NOT NULL,
    quantity REAL NOT NULL,
    note TEXT,
    created_at TEXT
);
-- Household corrections: "we used it up", "tossed it", "still have it".
CREATE TABLE IF NOT EXISTS adjustments (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('used_up', 'tossed', 'still_have')),
    note TEXT
);
CREATE TABLE IF NOT EXISTS meal_suggestions (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    date TEXT NOT NULL,
    meal_type TEXT NOT NULL,
    name TEXT NOT NULL,
    payload TEXT NOT NULL,           -- MealIdea JSON
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'rejected', 'expired')),
    rating INTEGER,                  -- 1..5 after the meal, optional
    beacon_entry_id TEXT,
    decided_at TEXT
);
-- Per-person votes, so two people (e.g. via each one's Claude Duet) can agree on a meal.
CREATE TABLE IF NOT EXISTS meal_votes (
    suggestion_id INTEGER NOT NULL REFERENCES meal_suggestions(id) ON DELETE CASCADE,
    person TEXT NOT NULL,
    approve INTEGER NOT NULL,
    comment TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY (suggestion_id, person)
);
-- The weekly cart list. Rows stay until "done shopping" archives them.
CREATE TABLE IF NOT EXISTS shopping_items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    search_term TEXT,                -- what to type in the store's search (from past receipts)
    quantity REAL NOT NULL DEFAULT 1,
    why TEXT,
    source TEXT NOT NULL,            -- restock | meal | added
    product_id INTEGER,
    store TEXT NOT NULL,             -- aldi | walmart: where to try (next)
    status TEXT NOT NULL DEFAULT 'needed',  -- needed | added | not_found | skipped
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);
-- Items a store didn't have, so next week's list goes straight to the fallback.
-- Where the household wants an item bought (set by moving it between lists).
-- This week's ads (from Flipp). Replaced when new flyers come out.
CREATE TABLE IF NOT EXISTS deals (
    id INTEGER PRIMARY KEY,          -- Flipp's item id
    store TEXT NOT NULL,
    name TEXT NOT NULL,
    price REAL,
    price_text TEXT,
    valid_from TEXT,
    valid_to TEXT,
    flyer_id INTEGER,
    picked INTEGER NOT NULL DEFAULT 0,
    pick_item TEXT,                  -- plain name Claude gave a picked deal
    pick_reason TEXT,
    product_id INTEGER,              -- the household's usual item it matches
    usual_price REAL,
    fetched_at TEXT NOT NULL
);
-- The household cookbook: recipes they've saved (from Claude, Duet, or typed in).
CREATE TABLE IF NOT EXISTS cookbook (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    description TEXT NOT NULL DEFAULT '',
    ingredients TEXT NOT NULL,       -- JSON list of lines
    steps TEXT NOT NULL,             -- JSON list
    servings INTEGER,
    prep_minutes INTEGER,
    meal_type TEXT,                  -- usual slot, e.g. Dinner (optional)
    source TEXT,                     -- who/where: 'Ben via Claude', 'panel', a URL
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Receipts the household deleted (wrong or duplicate). Email and Costco imports look back over
-- past orders, so without this a deleted receipt would come straight back.
CREATE TABLE IF NOT EXISTS deleted_receipts (
    store TEXT NOT NULL,
    external_id TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (store, external_id)
);
CREATE TABLE IF NOT EXISTS store_prefs (
    name TEXT PRIMARY KEY,           -- lower-case item name
    store TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS store_misses (
    name TEXT NOT NULL,
    store TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (name, store)
);
-- Scanned barcodes: what Open Food Facts said, and which pantry item it is once known.
CREATE TABLE IF NOT EXISTS barcodes (
    code TEXT PRIMARY KEY,           -- EAN-13 (UPC-A gets a leading 0)
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    off_name TEXT,                   -- NULL: not in Open Food Facts
    brand TEXT,
    size TEXT,
    category TEXT,
    looked_up_at TEXT,
    linked_at TEXT
);
CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()

    # Columns added after the first release; ALTER TABLE keeps existing databases.
    _ADDED_COLUMNS = {
        "adjustments": {"created_at": "TEXT"},  # orders same-day corrections
        "products": {"unit": "TEXT"},  # optional: what quantities count, e.g. "lb", "breasts"
        "purchase_items": {"weight_lb": "REAL"},  # weighed items (from 0.13.0 on)
        "shopping_items": {"bought_receipt_id": "INTEGER"},  # the receipt that checked it off
        "meal_suggestions": {
            "made": "INTEGER",            # 1 made, 0 not made, NULL not known yet
            "made_at": "TEXT",
            "made_by": "TEXT",            # person, 'notification', 'panel', or 'auto'
            "followup_sent_at": "TEXT",
            "rating_asked_at": "TEXT",
        },
    }

    def _migrate(self) -> None:
        for table, cols in self._ADDED_COLUMNS.items():
            have = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            for col, typ in cols.items():
                if col not in have:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self._conn.commit()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock, self._conn:
            return self._conn.execute(sql, tuple(params)).lastrowid

    # ---- shopping list ------------------------------------------------------

    def shopping_items(self, include_archived: bool = False) -> list[sqlite3.Row]:
        where = "" if include_archived else "WHERE s.archived_at IS NULL"
        return self.query(f"SELECT s.*, p.unit AS unit FROM shopping_items s LEFT JOIN products p ON p.id = s.product_id "
                          f"{where} ORDER BY s.store, s.status, lower(s.name)")

    def shopping_item(self, item_id: int) -> sqlite3.Row | None:
        rows = self.query("SELECT s.*, p.unit AS unit FROM shopping_items s LEFT JOIN products p "
                          "ON p.id = s.product_id WHERE s.id = ?", (item_id,))
        return rows[0] if rows else None

    def add_shopping_item(self, *, name: str, store: str, source: str, quantity: float = 1,
                          search_term: str | None = None, why: str | None = None,
                          product_id: int | None = None) -> int:
        return self.execute(
            "INSERT INTO shopping_items (name, search_term, quantity, why, source, product_id, store, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, search_term, quantity, why, source, product_id, store, _now(), _now()))

    def update_shopping_item(self, item_id: int, **fields: Any) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.execute(f"UPDATE shopping_items SET {cols} WHERE id = ?", (*fields.values(), item_id))

    def archive_shopping_list(self) -> int:
        n = len(self.shopping_items())
        self.execute("UPDATE shopping_items SET archived_at = ? WHERE archived_at IS NULL", (_now(),))
        return n

    def record_store_miss(self, name: str, store: str) -> None:
        self.execute("INSERT INTO store_misses (name, store, at) VALUES (?, ?, ?) "
                     "ON CONFLICT(name, store) DO UPDATE SET at = excluded.at", (name.lower(), store, _now()))

    def replace_deals(self, deals: list) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM deals")
            self._conn.executemany(
                "INSERT OR REPLACE INTO deals (id, store, name, price, price_text, valid_from, valid_to, flyer_id, "
                "fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(d.id, d.store, d.name, d.price, d.price_text, d.valid_from, d.valid_to, d.flyer_id, _now())
                 for d in deals])

    def deals(self, picked_only: bool = False) -> list[sqlite3.Row]:
        where = "WHERE picked = 1" if picked_only else ""
        return self.query(f"SELECT * FROM deals {where} ORDER BY store, name")

    def mark_deal_picked(self, deal_id: int, *, item: str, reason: str, product_id: int | None,
                         usual_price: float | None) -> None:
        self.execute("UPDATE deals SET picked = 1, pick_item = ?, pick_reason = ?, product_id = ?, usual_price = ? "
                     "WHERE id = ?", (item, reason, product_id, usual_price, deal_id))

    def usual_price(self, product_id: int) -> float | None:
        """Median price per unit over the last 6 purchases (receipt lines with a price)."""
        rows = self.query(
            "SELECT pi.unit_price, pi.total_price, pi.quantity FROM purchase_items pi JOIN receipts r "
            "ON r.id = pi.receipt_id WHERE pi.product_id = ? AND r.source != 'manual' "
            "ORDER BY r.purchased_at DESC LIMIT 6", (product_id,))
        prices = sorted(p for p in (
            r["unit_price"] or ((r["total_price"] / r["quantity"]) if r["total_price"] and r["quantity"] else None)
            for r in rows) if p)
        return round(prices[len(prices) // 2], 2) if prices else None

    # ---- cookbook ------------------------------------------------------------

    def save_cookbook_recipe(self, *, name: str, description: str, ingredients: list[str], steps: list[str],
                             servings: int | None, prep_minutes: int | None, meal_type: str | None,
                             source: str) -> int:
        """Add, or replace the recipe of the same name. Returns its id."""
        with self._lock, self._conn:
            row = self._conn.execute("SELECT id FROM cookbook WHERE name = ?", (name,)).fetchone()
            vals = (name, description, json.dumps(ingredients), json.dumps(steps), servings, prep_minutes,
                    meal_type, source, _now())
            if row:
                self._conn.execute("UPDATE cookbook SET name = ?, description = ?, ingredients = ?, steps = ?, "
                                   "servings = ?, prep_minutes = ?, meal_type = ?, source = ?, updated_at = ? "
                                   "WHERE id = ?", (*vals, row["id"]))
                return row["id"]
            return self._conn.execute(
                "INSERT INTO cookbook (name, description, ingredients, steps, servings, prep_minutes, meal_type, "
                "source, updated_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (*vals, _now())).lastrowid

    def cookbook(self, search: str = "") -> list[dict]:
        q = f"%{search.strip()}%"
        rows = self.query("SELECT * FROM cookbook WHERE name LIKE ? OR ingredients LIKE ? ORDER BY name COLLATE NOCASE",
                          (q, q))
        return [self._recipe(r) for r in rows]

    def cookbook_recipe(self, rid: int | None = None, name: str | None = None) -> dict | None:
        rows = (self.query("SELECT * FROM cookbook WHERE id = ?", (rid,)) if rid is not None
                else self.query("SELECT * FROM cookbook WHERE name = ?", ((name or "").strip(),)))
        return self._recipe(rows[0]) if rows else None

    def delete_cookbook_recipe(self, rid: int) -> bool:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM cookbook WHERE id = ?", (rid,)).rowcount > 0

    @staticmethod
    def _recipe(r) -> dict:
        return {**dict(r), "ingredients": json.loads(r["ingredients"]), "steps": json.loads(r["steps"])}

    def set_store_pref(self, name: str, store: str) -> None:
        self.execute("INSERT INTO store_prefs (name, store, at) VALUES (?, ?, ?) "
                     "ON CONFLICT(name) DO UPDATE SET store = excluded.store, at = excluded.at",
                     (name.lower(), store, _now()))

    def store_pref(self, name: str) -> str | None:
        rows = self.query("SELECT store FROM store_prefs WHERE name = ?", (name.lower(),))
        return rows[0]["store"] if rows else None

    def store_misses(self, store: str) -> set[str]:
        return {r["name"] for r in self.query("SELECT name FROM store_misses WHERE store = ?", (store,))}

    def last_raw_name(self, product_id: int, store: str) -> str | None:
        """The product's name on that store's most recent receipt: the best search term."""
        rows = self.query("SELECT pi.raw_name FROM purchase_items pi JOIN receipts r ON r.id = pi.receipt_id "
                          "WHERE pi.product_id = ? AND r.store = ? ORDER BY r.purchased_at DESC, pi.id DESC "
                          "LIMIT 1", (product_id, store))
        return rows[0]["raw_name"] if rows else None

    def usual_quantity(self, product_id: int) -> float:
        rows = self.query("SELECT pi.quantity FROM purchase_items pi JOIN receipts r ON r.id = pi.receipt_id "
                          "WHERE pi.product_id = ? ORDER BY r.purchased_at DESC LIMIT 1", (product_id,))
        q = rows[0]["quantity"] if rows else 1
        return q if q and q >= 1 and q == int(q) else 1  # weighed items (2.3 lb) count as 1

    # ---- barcodes -----------------------------------------------------------

    def barcode(self, code: str) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM barcodes WHERE code = ?", (code,))
        return rows[0] if rows else None

    def save_barcode_lookup(self, code: str, *, off_name: str | None, brand: str = "", size: str = "",
                            category: str = "") -> None:
        self.execute("INSERT INTO barcodes (code, off_name, brand, size, category, looked_up_at) "
                     "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(code) DO UPDATE SET off_name = excluded.off_name, "
                     "brand = excluded.brand, size = excluded.size, category = excluded.category, "
                     "looked_up_at = excluded.looked_up_at", (code, off_name, brand, size, category, _now()))

    def link_barcode(self, code: str, product_id: int) -> None:
        self.execute("INSERT INTO barcodes (code, product_id, linked_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(code) DO UPDATE SET product_id = excluded.product_id, linked_at = excluded.linked_at",
                     (code, product_id, _now()))

    # ---- sync state ---------------------------------------------------------

    def get_state(self, key: str, default: str | None = None) -> str | None:
        rows = self.query("SELECT value FROM sync_state WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set_state(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO sync_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ---- products -----------------------------------------------------------

    def product_names(self) -> list[str]:
        return [r["name"] for r in self.query("SELECT name FROM products ORDER BY name")]

    def alias_lookup(self, store: str, raw_names: Iterable[str]) -> dict[str, int]:
        names = list(raw_names)
        if not names:
            return {}
        marks = ",".join("?" * len(names))
        rows = self.query(
            f"SELECT raw_name, product_id FROM product_aliases WHERE store = ? AND raw_name IN ({marks})",
            [store, *names],
        )
        return {r["raw_name"]: r["product_id"] for r in rows}

    def upsert_product(self, store: str, p: NormalizedProduct) -> int:
        """Create the product if new (first estimate wins) and record the alias."""
        with self._lock, self._conn:
            row = self._conn.execute("SELECT id FROM products WHERE name = ?", (p.canonical_name,)).fetchone()
            if row:
                pid = row["id"]
            else:
                pid = self._conn.execute(
                    "INSERT INTO products (name, category, is_food, storage, shelf_life_days, "
                    "opened_shelf_life_days, servings_per_unit, unit) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (p.canonical_name, p.category, int(p.is_food), p.storage, p.shelf_life_days,
                     p.opened_shelf_life_days, p.servings_per_unit,
                     " ".join((p.unit or "").split())[:20] or None),
                ).lastrowid
            self._conn.execute(
                "INSERT OR REPLACE INTO product_aliases (store, raw_name, product_id) VALUES (?, ?, ?)",
                (store, p.raw_name, pid),
            )
        return pid

    # ---- receipts -----------------------------------------------------------

    def has_receipt(self, store: str, external_id: str) -> bool:
        return bool(self.query("SELECT 1 FROM receipts WHERE store = ? AND external_id = ?", (store, external_id)))

    def save_receipt(self, source: str, external_id: str, receipt: ExtractedReceipt,
                     product_ids: dict[str, int]) -> int:
        """Insert or replace a receipt. A later email for the same order (e.g.
        'delivered' after 'thanks for your order') replaces the items, so
        substitutions and out-of-stock removals are reflected."""
        purchased = receipt.purchased_at or datetime.now().date().isoformat()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM receipts WHERE store = ? AND external_id = ?",
                               (receipt.store, external_id))
            rid = self._conn.execute(
                "INSERT INTO receipts (source, store, external_id, purchased_at, total, note, ingested_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (source, receipt.store, external_id, purchased, receipt.total, receipt.note, _now()),
            ).lastrowid
            self._conn.executemany(
                "INSERT INTO purchase_items (receipt_id, raw_name, product_id, quantity, unit_price, total_price, "
                "weight_lb) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(rid, ln.raw_name, product_ids.get(ln.raw_name), ln.quantity, ln.unit_price, ln.total_price,
                  ln.weight_lb) for ln in receipt.lines],
            )
        return rid

    def purchase_history(self) -> list[sqlite3.Row]:
        return self.query(
            "SELECT p.id AS product_id, p.name, p.category, p.is_food, p.storage, p.shelf_life_days, "
            # An item counted in pounds counts a weighed line's weight instead of "1 pack".
            "r.purchased_at, r.store, SUM(CASE WHEN lower(coalesce(p.unit, '')) IN ('lb', 'lbs', 'pound', 'pounds') "
            "AND i.weight_lb > 0 THEN i.weight_lb ELSE i.quantity END) AS quantity "
            "FROM purchase_items i JOIN receipts r ON r.id = i.receipt_id "
            "JOIN products p ON p.id = i.product_id "
            "GROUP BY p.id, r.id ORDER BY r.purchased_at"
        )

    def adjustments(self) -> list[dict]:
        """All corrections, in the order they were made (date, then entry order)."""
        rows = [{**dict(r), "quantity": None} for r in
                self.query("SELECT product_id, at, kind, created_at, rowid AS seq FROM adjustments")]
        rows += [{**dict(r), "kind": "set_qty"} for r in
                 self.query("SELECT product_id, at, quantity, created_at, rowid AS seq FROM quantity_adjustments")]
        return sorted(rows, key=lambda r: (r["at"], r["created_at"] or "", r["seq"]))

    def set_quantity(self, product_id: int, quantity: float, note: str = "") -> None:
        self.execute("INSERT INTO quantity_adjustments (product_id, at, quantity, note, created_at) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (product_id, datetime.now().date().isoformat(), max(0.0, quantity), note, datetime.now().isoformat()))

    def add_adjustment(self, product_id: int, kind: str, note: str = "", at: str | None = None) -> None:
        """`at` (YYYY-MM-DD) dates the correction; a meal's used-up items are dated the meal day,
        so groceries bought after it aren't affected."""
        self.execute("INSERT INTO adjustments (product_id, at, kind, note, created_at) VALUES (?, ?, ?, ?, ?)",
                     (product_id, at or datetime.now().date().isoformat(), kind, note, datetime.now().isoformat()))

    def find_product(self, name: str) -> int | None:
        """Exact name (case-insensitive), else a single partial match."""
        rows = self.query("SELECT id FROM products WHERE lower(name) = lower(?)", (name.strip(),))
        if not rows:
            rows = self.query("SELECT id FROM products WHERE lower(name) LIKE lower(?)", (f"%{name.strip()}%",))
        return rows[0]["id"] if len(rows) == 1 else None

    # ---- manual items & editing ------------------------------------------------

    def product(self, pid: int) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM products WHERE id = ?", (pid,))
        return rows[0] if rows else None

    def product_by_exact_name(self, name: str) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM products WHERE lower(name) = lower(?)", (name.strip(),))
        return rows[0] if rows else None

    def set_unit(self, pid: int, unit: str | None) -> None:
        unit = " ".join((unit or "").split())[:20] or None
        self.execute("UPDATE products SET unit = ? WHERE id = ?", (unit, pid))

    def update_product(self, pid: int, *, name: str, category: str, storage: str, shelf_life_days: int,
                       is_food: bool) -> int:
        """Edit a product. Renaming it to another product's name merges the two (aliases,
        purchases and corrections move to that product). Returns the surviving id."""
        name = name.strip()
        other = self.product_by_exact_name(name)
        with self._lock, self._conn:
            c = self._conn
            target = pid
            if other is not None and other["id"] != pid:
                target = other["id"]
                for table in ("product_aliases", "purchase_items", "adjustments", "quantity_adjustments", "barcodes",
                              "shopping_items"):
                    c.execute(f"UPDATE {table} SET product_id = ? WHERE product_id = ?", (target, pid))
                c.execute("UPDATE products SET unit = coalesce(unit, (SELECT unit FROM products WHERE id = ?)) "
                          "WHERE id = ?", (pid, target))
                c.execute("DELETE FROM products WHERE id = ?", (pid,))
            c.execute("UPDATE products SET name = ?, category = ?, storage = ?, shelf_life_days = ?, is_food = ? "
                      "WHERE id = ?", (name, category, storage, max(1, int(shelf_life_days)), int(is_food), target))
        return target

    def add_manual_purchase(self, pid: int, quantity: float, store: str, purchased_at: str, raw_name: str) -> int:
        """Something that didn't come on a receipt: recorded as a one-line 'manual' receipt
        so it joins the purchase history and estimates like anything else."""
        import uuid
        with self._lock, self._conn:
            rid = self._conn.execute(
                "INSERT INTO receipts (source, store, external_id, purchased_at, total, note, ingested_at) "
                "VALUES ('manual', ?, ?, ?, NULL, 'added by hand', ?)",
                (store, f"manual-{uuid.uuid4().hex[:12]}", purchased_at, _now())).lastrowid
            self._conn.execute(
                "INSERT INTO purchase_items (receipt_id, raw_name, product_id, quantity) VALUES (?, ?, ?, ?)",
                (rid, raw_name, pid, quantity))
        return rid

    def product_purchases(self, pid: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT i.id AS item_id, i.quantity, i.raw_name, r.purchased_at, r.store, r.source, r.id AS receipt_id "
            "FROM purchase_items i JOIN receipts r ON r.id = i.receipt_id WHERE i.product_id = ? "
            "ORDER BY r.purchased_at DESC, i.id DESC", (pid,))

    # ---- editing history ----------------------------------------------------

    def receipt(self, rid: int) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM receipts WHERE id = ?", (rid,))
        return rows[0] if rows else None

    def receipt_lines(self, rid: int) -> list[sqlite3.Row]:
        return self.query("SELECT i.*, p.name AS product, p.unit AS unit FROM purchase_items i "
                          "LEFT JOIN products p ON p.id = i.product_id WHERE i.receipt_id = ? ORDER BY i.id", (rid,))

    def purchase_line(self, item_id: int) -> sqlite3.Row | None:
        rows = self.query("SELECT i.*, r.store AS store FROM purchase_items i JOIN receipts r ON r.id = i.receipt_id "
                          "WHERE i.id = ?", (item_id,))
        return rows[0] if rows else None

    def update_receipt(self, rid: int, *, store: str, purchased_at: str) -> None:
        try:
            self.execute("UPDATE receipts SET store = ?, purchased_at = ? WHERE id = ?", (store, purchased_at, rid))
        except sqlite3.IntegrityError:
            raise ValueError("there's already a receipt with that order number at that store") from None

    def update_line(self, item_id: int, *, quantity: float | None = None, product_id: int | None = None) -> None:
        if quantity is not None:
            self.execute("UPDATE purchase_items SET quantity = ? WHERE id = ?", (quantity, item_id))
        if product_id is not None:
            self.execute("UPDATE purchase_items SET product_id = ? WHERE id = ?", (product_id, item_id))

    def delete_line(self, item_id: int) -> None:
        self.execute("DELETE FROM purchase_items WHERE id = ?", (item_id,))

    def delete_receipt(self, rid: int) -> list[str]:
        """Delete a receipt and its lines. Shop list items it checked off go back on the list
        (returned by name). Imported receipts are remembered so the next import doesn't bring
        them back; a deleted scan can simply be scanned again."""
        r = self.receipt(rid)
        if r is None:
            return []
        back = [row["name"] for row in self.query(
            "SELECT name FROM shopping_items WHERE bought_receipt_id = ? AND status = 'bought'", (rid,))]
        with self._lock, self._conn:
            self._conn.execute("UPDATE shopping_items SET status = 'needed', archived_at = NULL, note = NULL, "
                               "bought_receipt_id = NULL WHERE bought_receipt_id = ? AND status = 'bought'", (rid,))
            if r["source"] not in ("scan", "manual"):
                self._conn.execute("INSERT OR REPLACE INTO deleted_receipts (store, external_id, at) VALUES (?, ?, ?)",
                                   (r["store"], r["external_id"], _now()))
            self._conn.execute("DELETE FROM receipts WHERE id = ?", (rid,))  # its lines go with it (cascade)
        return back

    def receipt_deleted(self, store: str, external_id: str) -> bool:
        return bool(self.query("SELECT 1 FROM deleted_receipts WHERE store = ? AND external_id = ?",
                               (store, external_id)))

    def set_alias(self, store: str, raw_name: str, product_id: int) -> None:
        self.execute("INSERT OR REPLACE INTO product_aliases (store, raw_name, product_id) VALUES (?, ?, ?)",
                     (store, raw_name, product_id))

    def product_corrections(self, pid: int) -> list[dict]:
        """Corrections to one item, newest first: used up / tossed / still have, and 'N left'."""
        rows = [{"table": "adjustments", **dict(r)} for r in self.query(
            "SELECT id, at, kind, note, created_at FROM adjustments WHERE product_id = ?", (pid,))]
        rows += [{"table": "quantity_adjustments", "kind": "set_qty", **dict(r)} for r in self.query(
            "SELECT id, at, quantity, note, created_at FROM quantity_adjustments WHERE product_id = ?", (pid,))]
        return sorted(rows, key=lambda r: (r["at"], r.get("created_at") or ""), reverse=True)

    def delete_correction(self, table: str, cid: int, pid: int) -> bool:
        if table not in ("adjustments", "quantity_adjustments"):
            return False
        with self._lock, self._conn:
            return self._conn.execute(f"DELETE FROM {table} WHERE id = ? AND product_id = ?", (cid, pid)).rowcount > 0

    def delete_manual_purchase(self, item_id: int) -> bool:
        """Undo a manual add. Receipt-based purchases can't be deleted this way."""
        rows = self.query("SELECT r.id FROM purchase_items i JOIN receipts r ON r.id = i.receipt_id "
                          "WHERE i.id = ? AND r.source = 'manual'", (item_id,))
        if not rows:
            return False
        self.execute("DELETE FROM receipts WHERE id = ?", (rows[0]["id"],))  # cascades to the line
        return True

    def meals_awaiting_outcome(self, before: str, through: str | None = None) -> list[sqlite3.Row]:
        """Planned meals nobody has reported on, dated before `before` (or up to and including
        `through`, so tonight's dinner can be confirmed tonight)."""
        if through is not None:
            return self.query("SELECT * FROM meal_suggestions WHERE status = 'accepted' AND made IS NULL "
                              "AND date <= ? ORDER BY date", (through,))
        return self.query("SELECT * FROM meal_suggestions WHERE status = 'accepted' AND made IS NULL "
                          "AND date < ? ORDER BY date", (before,))

    def undo_meal_effects(self, sid: int) -> int:
        """Remove the pantry corrections a made meal applied (used up / amounts taken)."""
        like = f"meal {sid}: %"
        with self._lock, self._conn:
            n = self._conn.execute("DELETE FROM adjustments WHERE note LIKE ?", (like,)).rowcount
            n += self._conn.execute("DELETE FROM quantity_adjustments WHERE note LIKE ?", (like,)).rowcount
        return n

    def update_suggestion_payload(self, sid: int, idea: MealIdea) -> None:
        self.execute("UPDATE meal_suggestions SET payload = ? WHERE id = ?", (idea.model_dump_json(), sid))

    def set_meal_field(self, sid: int, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.execute(f"UPDATE meal_suggestions SET {cols} WHERE id = ?", (*fields.values(), sid))

    # ---- meal suggestions ---------------------------------------------------

    def add_suggestion(self, idea: MealIdea) -> int:
        return self.execute(
            "INSERT INTO meal_suggestions (created_at, date, meal_type, name, payload) VALUES (?, ?, ?, ?, ?)",
            (_now(), idea.date, idea.meal_type, idea.name, idea.model_dump_json()),
        )

    def get_suggestion(self, sid: int) -> tuple[sqlite3.Row, MealIdea] | None:
        rows = self.query("SELECT * FROM meal_suggestions WHERE id = ?", (sid,))
        if not rows:
            return None
        return rows[0], MealIdea.model_validate_json(rows[0]["payload"])

    def decide_suggestion(self, sid: int, status: str, beacon_entry_id: str | None = None) -> None:
        self.execute(
            "UPDATE meal_suggestions SET status = ?, beacon_entry_id = COALESCE(?, beacon_entry_id), "
            "decided_at = ? WHERE id = ?",
            (status, beacon_entry_id, _now(), sid),
        )

    def rate_suggestion(self, sid: int, rating: int) -> None:
        self.execute("UPDATE meal_suggestions SET rating = ? WHERE id = ?", (rating, sid))

    def suggestions(self, status: str | None = None, limit: int = 200) -> list[sqlite3.Row]:
        if status:
            return self.query("SELECT * FROM meal_suggestions WHERE status = ? ORDER BY id DESC LIMIT ?",
                              (status, limit))
        return self.query("SELECT * FROM meal_suggestions ORDER BY id DESC LIMIT ?", (limit,))

    def vote(self, sid: int, person: str, approve: bool, comment: str = "") -> None:
        self.execute(
            "INSERT INTO meal_votes (suggestion_id, person, approve, comment, at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(suggestion_id, person) DO UPDATE SET approve = excluded.approve, "
            "comment = excluded.comment, at = excluded.at",
            (sid, person, int(approve), comment, _now()),
        )

    def votes(self, sid: int) -> dict[str, tuple[bool, str]]:
        return {r["person"]: (bool(r["approve"]), r["comment"] or "")
                for r in self.query("SELECT * FROM meal_votes WHERE suggestion_id = ?", (sid,))}

    def expire_stale_suggestions(self, today: str) -> None:
        self.execute("UPDATE meal_suggestions SET status = 'expired' WHERE status = 'pending' AND date < ?",
                     (today,))


def dumps(obj: Any) -> str:
    return json.dumps(obj, default=str)
