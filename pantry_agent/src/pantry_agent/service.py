"""The agent's jobs, wired together. Scheduler, web UI and HA actions all call these."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

from . import preferences
from .config import Settings
from .db import Database
from .integrations.beacon import BeaconClient
from .integrations.grocy import GrocyClient
from .integrations.ha import ACTION_PREFIX, HomeAssistant
from .inventory import (Adjustment, PantryItem, Purchase, Reservation, estimate, pantry_summary,
                        restock_candidates)
from .llm import Claude
from .models import STORAGES, ExtractedReceipt, MealIdea
from .sources import barcodes, flyers, imap_mail, receipt_scan
from .sources.email_html import email_to_llm_text

log = logging.getLogger(__name__)


class PantryService:
    def __init__(self, settings: Settings):
        self.s = settings
        self.db = Database(settings.db_path)
        self.claude = Claude(settings.anthropic_api_key, settings.model, settings.extraction_model)
        self.ha = HomeAssistant(settings.ha_url, settings.ha_token)
        self.beacon = BeaconClient(settings.beacon_url, token=settings.beacon_token)
        self.off = barcodes.OpenFoodFacts()
        self.flipp = flyers.Flipp()
        self.grocy = GrocyClient(settings.grocy.url, settings.grocy.api_key) if settings.grocy.enabled else None
        self._lock = asyncio.Lock()  # one ingest/plan job at a time
        self.jobs: dict[str, str] = {}  # name -> 'waiting' | 'running', for the panel's busy buttons
        self.last_checked_off: list[str] = []  # Shop list items the latest receipt checked off
        self.last_receipt_id: int | None = None
        self.job_errors: dict[str, str] = {}  # name -> why the last run failed
        self.oauth = None  # set when the MCP connector runs (see __main__.serve_mcp)
        self._costco = None  # CostcoClient, created on first use
        self.costco_pause = 1.0  # seconds between Costco API calls (be gentle)
        self.now = datetime.now  # replaceable in tests

    # ---- ingest -------------------------------------------------------------

    async def store_receipt(self, source: str, receipt: ExtractedReceipt, fallback_id: str) -> int | None:
        """Normalize new raw names, save, and mirror to Grocy. Returns new line count."""
        if not receipt.is_purchase or not receipt.lines:
            return None
        store = receipt.store
        external_id = receipt.order_id or fallback_id
        if source != "scan" and self.db.receipt_deleted(store, external_id):
            log.info("skipping %s order %s: the household deleted it", store, external_id)
            return None
        existing = self.db.query(
            "SELECT COUNT(i.id) AS n FROM receipts r LEFT JOIN purchase_items i ON i.receipt_id = r.id "
            "WHERE r.store = ? AND r.external_id = ?", (store, external_id))
        prev_lines = existing[0]["n"] if existing else 0
        # A later email for the same order replaces it, unless it lists far fewer
        # items (e.g. a "Delivered: X +40 items" teaser after a full confirmation).
        if prev_lines and len(receipt.lines) < 0.8 * prev_lines:
            log.info("keeping fuller copy of %s order %s (%d vs %d lines)", store, external_id,
                     prev_lines, len(receipt.lines))
            return None

        raw = list(dict.fromkeys(ln.raw_name for ln in receipt.lines))
        ids = self.db.alias_lookup(store, raw)
        unknown = [n for n in raw if n not in ids]
        if unknown:
            batch = await asyncio.to_thread(self.claude.normalize, store, unknown, self.db.product_names())
            for p in batch.products:
                if p.raw_name in unknown:
                    ids[p.raw_name] = self.db.upsert_product(store, p)
        rid = self.db.save_receipt(source, external_id, receipt, ids)
        self.last_receipt_id = rid
        self.last_checked_off = self.check_off_list(
            set(ids.values()), raw_names=set(raw), store=store,
            purchased_at=receipt.purchased_at or self.now().date().isoformat(), receipt_id=rid)
        is_new = not prev_lines
        if self.grocy and is_new:
            await self._mirror_to_grocy(receipt, ids)
        return len(receipt.lines)

    async def _mirror_to_grocy(self, receipt: ExtractedReceipt, ids: dict[str, int]) -> None:
        purchased = date.fromisoformat(receipt.purchased_at) if receipt.purchased_at else date.today()
        for ln in receipt.lines:
            pid = ids.get(ln.raw_name)
            if pid is None:
                continue
            row = self.db.query("SELECT * FROM products WHERE id = ?", (pid,))[0]
            if not row["is_food"]:
                continue
            try:
                gid = row["grocy_product_id"] or await self.grocy.ensure_product(row["name"], row["shelf_life_days"])
                if not row["grocy_product_id"]:
                    self.db.execute("UPDATE products SET grocy_product_id = ? WHERE id = ?", (gid, pid))
                await self.grocy.add_stock(gid, ln.quantity, purchased, row["shelf_life_days"], ln.unit_price)
            except Exception:
                log.exception("Grocy mirror failed for %s", row["name"])

    async def ingest_email(self) -> int:
        added = 0
        for account in self.s.email_accounts:
            key = f"email_since:{account.name}"
            since = date.fromisoformat(self.db.get_state(key) or
                                       (date.today() - timedelta(days=self.s.email_lookback_days)).isoformat())
            try:
                msgs = await asyncio.to_thread(imap_mail.fetch_order_emails, account, since)
            except imap_mail.EmailConfigError as e:
                log.error("email account %r skipped: %s", account.name, e)
                continue  # one bad account must not stop the others
            except Exception:
                log.exception("email account %r failed; will retry next run", account.name)
                continue
            for m in msgs:
                seen_key = f"email_seen:{m.message_id}"
                if self.db.get_state(seen_key):
                    continue
                text = email_to_llm_text(m.subject, m.sender, m.date, m.html, m.text)
                try:
                    receipt = await asyncio.to_thread(self.claude.extract_receipt_text, text, m.store)
                    n = await self.store_receipt(f"email:{account.name}", receipt, fallback_id=m.message_id)
                    added += n or 0
                    self.db.set_state(seen_key, "1")
                except Exception:
                    log.exception("failed to ingest %s email %r", m.store, m.subject)
            self.db.set_state(key, date.today().isoformat())
        log.info("email ingest: %d lines", added)
        return added

    # ---- Costco (refresh token from the household's own browser) --------------

    def costco_token(self):
        from .sources.costco_api import CostcoToken
        raw = self.db.get_state("costco_token")
        return CostcoToken(**json.loads(raw)) if raw else None

    def save_costco_token(self, token) -> None:
        self.db.set_state("costco_token", json.dumps({"refresh_token": token.refresh_token, "policy": token.policy}))
        self.db.set_state("costco_token_saved", datetime.now().isoformat(timespec="seconds"))

    def connect_costco(self, pasted: str) -> str:
        from .sources.costco_api import parse_pasted_token
        token = parse_pasted_token(pasted, self.s.costco.policy)
        self.save_costco_token(token)
        self.db.set_state("costco_status", "connected; not checked yet")
        if self._costco is not None:
            self._costco._id_token = None  # the client re-reads the refresh token; drop the old session
        return token.policy

    def _costco_client(self):
        from .sources.costco_api import CostcoClient
        if self._costco is None:
            self._costco = CostcoClient(load=self.costco_token, save=self.save_costco_token)
        return self._costco

    async def ingest_costco(self) -> int:
        if not self.s.costco.enabled:
            return 0
        from .sources.costco_api import CostcoNotConnected, CostcoTokenExpired, fetch_warehouse_receipts
        try:
            receipts = await fetch_warehouse_receipts(
                self._costco_client(), self.s.costco.lookback_days, pause=self.costco_pause,
                already_have=lambda barcode: self.db.has_receipt("costco", barcode))
        except CostcoNotConnected as e:
            log.info("costco: %s", e)
            self.db.set_state("costco_status", "not connected")
            return 0
        except CostcoTokenExpired as e:
            log.error("costco: %s", e)
            if self.db.get_state("costco_status", "") != "sign-in expired":
                await self._notify_all("Costco sign-in expired",
                                       "Sign in on costco.com, click the Pantry Costco bookmarklet, and paste "
                                       "the token in the Pantry panel.", kind="alert")
            self.db.set_state("costco_status", "sign-in expired")
            return 0
        except Exception as e:
            log.exception("costco: import failed")
            self.db.set_state("costco_status", f"error: {e}"[:200])
            return 0
        added = 0
        for r in receipts:
            added += await self.store_receipt("costco_api", r, fallback_id=f"costco-{r.purchased_at}") or 0
        self.db.set_state("costco_status", f"ok; {len(receipts)} new receipts at "
                                           f"{datetime.now().strftime('%b %d %H:%M')}")
        return added

    # ---- fixing history ----------------------------------------------------------

    async def product_for(self, name: str, store: str = "manual") -> int:
        """The pantry item called `name`, creating it (classified by Claude, or plain defaults)."""
        from .models import NormalizedProduct
        name = " ".join((name or "").split())
        if not name:
            raise ValueError("an item needs a name")
        existing = self.db.product_by_exact_name(name)
        if existing:
            return existing["id"]
        guess = None
        try:
            batch = await asyncio.to_thread(self.claude.normalize, store, [name], self.db.product_names())
            guess = next(iter(batch.products), None)
        except Exception:
            log.exception("couldn't classify %r; using defaults", name)
        where = guess.storage if guess else "fridge"
        return self.db.upsert_product(store, NormalizedProduct(
            raw_name=name, canonical_name=name, category=guess.category if guess else "other",
            is_food=guess.is_food if guess else True, storage=where,
            shelf_life_days=guess.shelf_life_days if guess else self.DEFAULT_SHELF_LIFE[where],
            opened_shelf_life_days=guess.opened_shelf_life_days if guess else None,
            servings_per_unit=guess.servings_per_unit if guess else None, unit=guess.unit if guess else None))

    async def fix_receipt_line(self, item_id: int, *, product: str | None = None,
                               quantity: float | None = None) -> str:
        """Correct one line of a past receipt. Pointing it at a different pantry item also
        teaches Pantry Agent that name for that store, so future receipts map right."""
        line = self.db.purchase_line(item_id)
        if line is None:
            raise ValueError("no such receipt line")
        if quantity is not None and not 0 < quantity <= 999:
            raise ValueError("quantity must be more than 0")
        pid = None
        if product is not None and product.strip():
            pid = await self.product_for(product, line["store"])
            self.db.set_alias(line["store"], line["raw_name"], pid)
        self.db.update_line(item_id, quantity=quantity, product_id=pid)
        await self.publish_sensors()
        return f"{line['raw_name']}: saved"

    async def edit_receipt(self, rid: int, *, store: str, purchased_at: str) -> None:
        if store not in ("aldi", "walmart", "costco", "other"):
            raise ValueError("store must be aldi, walmart, costco or other")
        try:
            day = date.fromisoformat(purchased_at).isoformat()
        except ValueError:
            raise ValueError("date must be YYYY-MM-DD") from None
        self.db.update_receipt(rid, store=store, purchased_at=day)
        await self.publish_sensors()

    def check_off_list(self, product_ids: set[int], *, raw_names: set[str] = frozenset(), store: str = "",
                       purchased_at: str | None = None, receipt_id: int | None = None) -> list[str]:
        """Things just bought come off the Shop list. Matches by pantry item, by name, or by the
        search term taken from an earlier receipt. A receipt dated more than a day before an item
        went on the list doesn't count (old email receipts mustn't clear this week's list)."""
        if not product_ids and not raw_names:
            return []
        names = {self.db.product(p)["name"].lower() for p in product_ids if self.db.product(p)}
        raws = {r.lower() for r in raw_names}
        bought_day = (purchased_at or self.now().date().isoformat())[:10]
        label = self.STORE_LABEL.get(store, store.title() if store else "")
        done = []
        for r in self.db.shopping_items():
            if r["status"] not in ("needed", "added", "not_found", "suggested"):
                continue
            listed = (datetime.fromisoformat(r["created_at"]).date() - timedelta(days=1)).isoformat()
            if bought_day < listed:
                continue
            if (r["product_id"] in product_ids or r["name"].lower() in names
                    or (r["search_term"] or "").lower() in raws):
                note = f"bought{' at ' + label if label else ''} {_day(bought_day)}"
                self.db.update_shopping_item(r["id"], status="bought", note=note, bought_receipt_id=receipt_id,
                                             archived_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                done.append(r["name"])
        if done:
            log.info("checked off the Shop list: %s", ", ".join(done))
        return done

    async def ingest_scans(self) -> int:
        """Read receipts waiting in the receipts folder: the panel's receipt folders (one or more
        photos each, maybe with the store picked) and loose files dropped in by hand."""
        folder = Path(self.s.receipts_dir)
        added = 0
        work = [(g, receipt_scan.group_parts(g), receipt_scan.group_meta(g).get("store"))
                for g in receipt_scan.pending_groups(folder)]
        work += [(p, [p], None) for p in receipt_scan.pending_files(folder)]
        for path, parts, store in work:
            if not path.exists():  # another run already took it
                continue
            label = self.STORE_LABEL.get(store, "") if store else ""
            try:
                if not parts:
                    raise ValueError("no photos in it")
                raw = [p.read_bytes() for p in parts]
                ready = [receipt_scan.prepare(b, receipt_scan.media_type(p)) for b, p in zip(raw, parts)]
                receipt = await asyncio.to_thread(self.claude.extract_receipt_files, ready, label or None)
                if store and store != "other":
                    receipt.store = store  # the person said where it's from
                self.last_checked_off, self.last_receipt_id = [], None
                n = await self.store_receipt("scan", receipt,
                                             fallback_id=receipt_scan.content_id(b"".join(raw))) or 0
                added += n
                where = self.STORE_LABEL.get(receipt.store, "Other store")
                self._scan_result(f"{where} receipt" + (f", {receipt.purchased_at}" if receipt.purchased_at else ""),
                                  items=n, parts=len(parts), checked_off=self.last_checked_off,
                                  error="" if n else "no grocery items found (or already added)",
                                  receipt_id=self.last_receipt_id if n else None)
                receipt_scan.archive(path, ok=True)
            except Exception as err:
                log.exception("failed to read receipt %s", path.name)
                self._scan_result(f"{label or 'Receipt'} ({len(parts)} photo{'s' if len(parts) != 1 else ''})",
                                  items=0, parts=len(parts), checked_off=[], error=f"couldn't read it: {err}"[:200])
                receipt_scan.archive(path, ok=False)
        return added

    def _scan_result(self, title: str, *, items: int, parts: int, checked_off: list[str], error: str,
                     receipt_id: int | None = None) -> None:
        """Recent scan outcomes for the receipt scanner page."""
        try:
            recent = json.loads(self.db.get_state("scan_results") or "[]")
        except ValueError:
            recent = []
        recent.insert(0, {"at": self.now().isoformat(timespec="minutes"), "title": title, "items": items,
                          "parts": parts, "checked_off": checked_off, "error": error, "receipt_id": receipt_id})
        self.db.set_state("scan_results", json.dumps(recent[:8]))

    def scan_results(self) -> list[dict]:
        try:
            return json.loads(self.db.get_state("scan_results") or "[]")
        except ValueError:
            return []

    # ---- pantry -------------------------------------------------------------

    def pantry(self) -> list[PantryItem]:
        purchases = [Purchase(r["product_id"], r["name"], date.fromisoformat(r["purchased_at"]), r["quantity"],
                              r["shelf_life_days"], bool(r["is_food"]), r["category"], r["storage"], r["store"])
                     for r in self.db.purchase_history()]
        adjustments = [Adjustment(r["product_id"], date.fromisoformat(r["at"]), r["kind"], r["quantity"])
                       for r in self.db.adjustments()]
        items = estimate(purchases, adjustments, drop_expired_after_days=self.s.drop_expired_after_days)
        units = {r["id"]: r["unit"] for r in self.db.query("SELECT id, unit FROM products WHERE unit IS NOT NULL")}
        for i in items:
            i.unit = units.get(i.product_id) or ""
        return items

    def reservations(self) -> dict[str, list[Reservation]]:
        """What upcoming meals are counting on: planned meals not yet made, and ideas waiting for
        an answer, from today on. Keyed by lower-case pantry item name."""
        today = self.now().date()
        out: dict[str, list[Reservation]] = {}
        names: dict[str, str | None] = {}

        def key(name: str) -> str | None:
            if name not in names:
                pid = self.db.find_product(name)
                row = self.db.product(pid) if pid is not None else None
                names[name] = (row["name"] if row else name).lower()
            return names[name]

        rows = self.db.query("SELECT id, status FROM meal_suggestions WHERE date >= ? AND "
                             "((status = 'accepted' AND made IS NULL) OR status = 'pending') ORDER BY date",
                             (today.isoformat(),))
        for r in rows:
            _, idea = self.db.get_suggestion(r["id"])
            day, planned = date.fromisoformat(idea.date), r["status"] == "accepted"
            for name in idea.uses_up:
                out.setdefault(key(name), []).append(Reservation(idea.name, day, None, planned))
            for u in idea.uses_some:
                out.setdefault(key(u.item), []).append(Reservation(idea.name, day, u.amount, planned))
        return out

    def pantry_for_planning(self, items: list[PantryItem] | None = None) -> str:
        """The pantry as Claude should plan from it: what's free after upcoming meals."""
        return pantry_summary(items if items is not None else self.pantry(), self.now().date(), self.reservations())

    async def publish_sensors(self) -> None:
        items = self.pantry()
        use_soon = [i for i in items if i.status == "use_soon" and i.is_food]
        restock = restock_candidates(items)
        pending = self.db.suggestions("pending")
        await self.ha.set_state("sensor.pantry_use_soon", len(use_soon), {
            "friendly_name": "Pantry: use soon", "icon": "mdi:food-apple-outline",
            "items": [{"name": i.name, "by": i.gone_on.isoformat()} for i in use_soon]})
        await self.ha.set_state("sensor.pantry_restock", len(restock), {
            "friendly_name": "Pantry: probably need to buy", "icon": "mdi:cart-outline",
            "items": [{"name": i.name, "store": i.usual_store} for i in restock]})
        await self.ha.set_state("sensor.pantry_pending_meals", len(pending), {
            "friendly_name": "Pantry: meal ideas waiting", "icon": "mdi:silverware-fork-knife",
            "ideas": [{"id": r["id"], "name": r["name"], "date": r["date"]} for r in pending]})

    # ---- meals --------------------------------------------------------------

    async def suggest_meals(self, dates: list[str] | None = None, limit: int | None = None,
                            note: str = "", notify_each: bool = True,
                            meal_types: list[str] | None = None, spread: bool = False) -> list[int]:
        today = date.today()
        self.db.expire_stale_suggestions(today.isoformat())
        dates = dates or [(today + timedelta(days=d)).isoformat() for d in range(1, self.s.plan_days_ahead + 1)]
        filled = await self.beacon.filled_slots(dates)
        pending = {(r["date"], r["meal_type"]) for r in self.db.suggestions("pending")}
        open_slots = [f"{d} {mt}" for d in dates for mt in (meal_types or self.s.meal_types)
                      if (d, mt) not in filled and (d, mt) not in pending]
        want = limit or self.s.suggestions_per_run
        if spread and 0 < want < len(open_slots):  # a few meals across the week, not the first few days
            step = len(open_slots) / want
            open_slots = [open_slots[int(i * step + step / 2)] for i in range(want)]
        else:
            open_slots = open_slots[:want]
        if not open_slots:
            log.info("no open meal slots on %s..%s", dates[0], dates[-1])
            return []
        items = self.pantry()
        log.info("suggest: planning %d meal(s) for %s", len(open_slots), ", ".join(open_slots))
        menu = await asyncio.to_thread(
            self.claude.plan_menu, pantry=self.pantry_for_planning(items),
            preferences=preferences.preference_summary(self.db, items),
            recent_meals=preferences.recent_meals(self.db), slots=open_slots,
            household_notes=self.s.household_notes, note=note, cookbook=self.cookbook_summary(),
            on_list=self.shopping_list_summary())
        wanted, chosen = {tuple(s.split(" ", 1)) for s in open_slots}, []
        for m in menu.ideas:  # one idea per requested slot
            if (m.date, m.meal_type) in wanted:
                wanted.discard((m.date, m.meal_type))
                chosen.append(m)
            else:
                log.info("ignoring idea for an unrequested slot: %s %s", m.date, m.meal_type)
        log.info("suggest: menu ready (%s); writing recipes", "; ".join(m.name for m in chosen))
        ids = []
        for idea in await self._with_recipes(chosen):
            sid = self.db.add_suggestion(idea)
            ids.append(sid)
            if not notify_each:
                continue
            day = datetime.fromisoformat(idea.date).strftime("%a")
            missing = f" Need: {', '.join(idea.missing_items)}." if idea.missing_items else ""
            await self._notify_all(
                f"{day} {idea.meal_type.lower()}: {idea.name}?",
                f"{idea.description}{missing} ({idea.prep_minutes} min)",
                actions=[{"action": f"{ACTION_PREFIX}ACCEPT_{sid}", "title": "Add to Beacon"},
                         {"action": f"{ACTION_PREFIX}SKIP_{sid}", "title": "Skip"},
                         {"action": f"{ACTION_PREFIX}REJECT_{sid}", "title": "Not for us"}],
                tag=f"pantry-meal-{sid}")
        log.info("suggest: %d idea(s) saved", len(ids))
        await self.publish_sensors()
        return ids

    async def _with_recipes(self, menu: list, parallel: int = 4) -> list[MealIdea]:
        """Write each menu idea's recipe, a few at a time. An idea whose recipe fails is kept
        without one; its recipe is written when it's opened or accepted."""
        gate = asyncio.Semaphore(parallel)

        async def one(m) -> MealIdea:
            saved = self.db.cookbook_recipe(name=m.name)
            if saved and saved["steps"]:  # one of their own recipes: use it as they wrote it
                return MealIdea(**{**m.model_dump(), "ingredients": saved["ingredients"]},
                                servings=saved["servings"] or 0, steps=saved["steps"])
            async with gate:
                try:
                    r = await asyncio.to_thread(
                        self.claude.write_recipe, name=m.name, description=m.description,
                        ingredients=m.ingredients, prep_minutes=m.prep_minutes,
                        household_notes=self.s.household_notes)
                except Exception as err:
                    log.warning("recipe for %s failed (%s); it'll be written when opened", m.name, err)
                    return MealIdea(**m.model_dump(), servings=0, steps=[])
                return MealIdea(**{**m.model_dump(), "ingredients": r.ingredients}, servings=r.servings,
                                steps=r.steps)

        return list(await asyncio.gather(*(one(m) for m in menu)))

    async def decide(self, sid: int, accept: bool) -> str:
        found = self.db.get_suggestion(sid)
        if not found:
            return "unknown suggestion"
        row, idea = found
        if row["status"] != "pending":
            return f"already {row['status']}"
        if not accept:
            self.db.decide_suggestion(sid, "rejected")
            await self.publish_sensors()
            return "rejected"
        if not idea.steps:  # older idea saved without a recipe: write it now
            try:
                idea = await self.ensure_recipe(sid)
            except Exception:  # never block the meal on the recipe; it can be written later
                log.exception("couldn't write the recipe for meal %s; adding it to Beacon without one", sid)
        entry_id = await self.beacon.add_meal(date=idea.date, meal_type=idea.meal_type, name=idea.name,
                                              notes=beacon_notes(idea), ingredients=idea.ingredients)
        self.db.decide_suggestion(sid, "accepted", entry_id)
        self._list_meal_needs(idea)
        await self.publish_sensors()
        return "added to Beacon"

    def _list_meal_needs(self, idea: MealIdea) -> list[str]:
        """Put what an accepted meal still needs on the Shop list (once)."""
        rows = self.db.shopping_items()
        have = {r["name"].lower() for r in rows}
        waiting = {r["name"].lower(): r["id"] for r in rows if r["status"] == "suggested"}
        added = []
        for need in idea.missing_items:
            name = " ".join(need.split())
            if name.lower() in waiting:  # suggested earlier: the meal makes it a yes
                self.db.update_shopping_item(waiting.pop(name.lower()), status="needed",
                                             why=f"for {idea.name} ({_day(idea.date)})")
                added.append(name)
                continue
            if not name or name.lower() in have:
                continue
            product = self.db.product_by_exact_name(name)
            pid = product["id"] if product else None
            store = self._cart_store(name)
            self.db.add_shopping_item(name=name, store=store, source="meal", product_id=pid,
                                      why=f"for {idea.name} ({_day(idea.date)})",
                                      search_term=self._search_term(pid, store))
            have.add(name.lower())
            added.append(name)
        return added

    @staticmethod
    def next_week(today: date) -> list[str]:
        """Monday to Sunday of the coming week."""
        monday = today + timedelta(days=7 - today.weekday())
        return [(monday + timedelta(days=d)).isoformat() for d in range(7)]

    @staticmethod
    def _asked(instructions: str) -> str:
        """One-off instructions for this run only, as a line for Claude."""
        text = " ".join((instructions or "").split())[:300]
        return f"\n\nFor this run only, the household asked: {text}" if text else ""

    async def suggest_meals_for(self, instructions: str = "") -> list[int]:
        """Suggest meals with one-off instructions ("no fish", "quick meals this week")."""
        return await self.suggest_meals(note=self._asked(instructions).strip())

    def shopping_list_summary(self) -> str:
        """What's already being bought (needed or in a cart), for planning prompts."""
        return "\n".join(f"- {r['name']}" for r in self.db.shopping_items() if r["status"] in ("needed", "added"))

    def on_shop_list(self) -> set[str]:
        return {r["name"].lower() for r in self.db.shopping_items() if r["status"] in ("needed", "added")}

    async def plan_week(self, instructions: str = "", meals: int | None = None) -> dict:
        """Meal ideas for next week (every open slot, or `meals` of them spread across the week),
        plus suggested groceries for the Shop list.
        Accepting a meal puts its missing ingredients on the list; suggested groceries wait for
        a yes on the Shop tab (or from someone's Claude)."""
        today = self.now().date()
        dates = self.next_week(today)
        on_sale = ""
        if self.s.shopping.postal_code.strip():
            try:
                await self.refresh_deals()
                on_sale = self.deals_summary()
            except Exception as err:  # deals are a bonus; plan the week regardless
                log.warning("couldn't check this week's deals: %s", err)
        sale_note = (f"\n\nOn sale this week (build meals around these where it fits, to save money):\n{on_sale}"
                     if on_sale else "")
        ids = await self.suggest_meals(
            dates=dates, limit=meals if meals and meals > 0 else 7 * len(self.s.meal_types), spread=bool(meals),
            notify_each=False,
            note=(f"Today is {today.isoformat()}; these meals are for next week. Only count pantry items that "
                  "will still be good on the meal's date. Vary the week: different proteins and cuisines, "
                  "and reuse ingredients across meals where it helps use up a pack." + sale_note
                  + self._asked(instructions)))
        await self.refresh_shopping_list()
        meals, meal_needs = [], set()
        for r in self.db.query("SELECT id FROM meal_suggestions WHERE status IN ('pending', 'accepted') "
                               "AND date >= ? AND date <= ? ORDER BY date", (dates[0], dates[-1])):
            _, idea = self.db.get_suggestion(r["id"])
            meal_needs |= {n.lower().strip() for n in idea.missing_items}
            meals.append(f"- {idea.date} {idea.meal_type}: {idea.name} (needs: {', '.join(idea.missing_items) or 'nothing'})")
        on_list = self.db.shopping_items()
        items = self.pantry()
        advice = await asyncio.to_thread(
            self.claude.week_groceries, pantry=self.pantry_for_planning(items),
            preferences=preferences.preference_summary(self.db, items), meals="\n".join(meals),
            on_list="\n".join(f"- {r['name']}" for r in on_list), on_sale=on_sale,
            instructions=" ".join((instructions or "").split())[:300])
        have = {r["name"].lower() for r in on_list} | meal_needs  # meal needs come with the meal
        suggested = 0
        for s in advice.suggestions[:12]:
            name = " ".join(s.item.split())
            if not name or name.lower() in have:
                continue
            product = self.db.product_by_exact_name(name)
            pid = product["id"] if product else None
            store = s.store if s.store in ("walmart", "costco") else self._cart_store(name)
            item_id = self.db.add_shopping_item(name=name, store=store, source="suggested", product_id=pid,
                                                why=s.reason, search_term=self._search_term(pid, store))
            self.db.update_shopping_item(item_id, status="suggested")
            have.add(name.lower())
            suggested += 1
        if ids or suggested:
            parts = [f"{len(ids)} meal idea{'s' if len(ids) != 1 else ''}" if ids else "",
                     f"{suggested} grocery suggestion{'s' if suggested != 1 else ''}" if suggested else ""]
            await self._notify_all("Next week's plan is ready",
                                   f"{' and '.join(p for p in parts if p)} to look over in the Pantry panel.",
                                   actions=[{"action": "URI", "title": "Open", "uri": self.panel_path()}],
                                   tag="pantry-week")
        await self.publish_sensors()
        return {"meal_ideas": len(ids), "grocery_suggestions": suggested}

    def answer_grocery_suggestion(self, item_id: int, accept: bool) -> str:
        row = self.db.shopping_item(item_id)
        if row is None or row["archived_at"] or row["status"] != "suggested":
            return f"item {item_id}: not a waiting suggestion"
        if accept:
            self.db.update_shopping_item(item_id, status="needed")
            return f"{row['name']}: added to the list"
        # Archived, so the next refresh doesn't offer it again for a few days.
        self.db.update_shopping_item(item_id, status="declined", archived_at=datetime.now(timezone.utc)
                                     .isoformat(timespec="seconds"))
        return f"{row['name']}: not this time"

    async def ensure_recipe(self, sid: int) -> MealIdea:
        """The idea's full recipe, writing it with Claude if it was saved without one.
        If the meal is already on Beacon, its notes are refreshed with the steps."""
        row, idea = self.db.get_suggestion(sid)
        if idea.steps:
            return idea
        recipe = await asyncio.to_thread(
            self.claude.write_recipe, name=idea.name, description=idea.description,
            ingredients=idea.ingredients or idea.uses_pantry_items, prep_minutes=idea.prep_minutes,
            household_notes=self.s.household_notes)
        idea = idea.model_copy(update={"servings": recipe.servings, "ingredients": recipe.ingredients,
                                       "steps": recipe.steps})
        self.db.update_suggestion_payload(sid, idea)
        if row["status"] == "accepted" and row["beacon_entry_id"]:
            try:
                if not await self.beacon.update_meal(row["beacon_entry_id"], notes=beacon_notes(idea),
                                                     name=idea.name, ingredients=idea.ingredients):
                    log.info("meal %s is no longer on the Beacon plan; recipe kept in the panel", sid)
            except Exception:
                log.exception("could not update Beacon with the recipe for meal %s", sid)
        return idea

    async def vote(self, sid: int, person: str, approve: bool, comment: str = "") -> str:
        """One household member's answer. Applies the approval rule:
        'all' -> on Beacon once every member approves, dropped if anyone declines;
        'any' -> on Beacon at the first yes, dropped once everyone declines."""
        found = self.db.get_suggestion(sid)
        if not found:
            return "unknown suggestion"
        if found[0]["status"] != "pending":
            return f"already {found[0]['status']}"
        members = self.s.mcp.names
        match = next((m for m in members if m.lower() == person.strip().lower()), None)
        if match is None:
            return f"unknown person; expected one of {', '.join(members)}"
        self.db.vote(sid, match, approve, comment)
        votes = self.db.votes(sid)
        yes = {p for p, (v, _) in votes.items() if v}
        no = {p for p, (v, _) in votes.items() if not v}
        if self.s.mcp.approval == "any":
            if yes:
                return await self.decide(sid, True)
            if no >= set(members):
                return await self.decide(sid, False)
        else:
            if no:
                return await self.decide(sid, False)
            if yes >= set(members):
                return await self.decide(sid, True)
        waiting = [m for m in members if m not in votes]
        return f"recorded; waiting on {', '.join(waiting)}"

    async def handle_action(self, action: str) -> None:
        # PANTRY_<VERB>_<suggestion id>
        verb, _, sid = action.removeprefix(ACTION_PREFIX).partition("_")
        if not sid.isdigit():
            return
        if verb in ("ACCEPT", "REJECT"):
            result = await self.decide(int(sid), verb == "ACCEPT")
        elif verb == "SKIP":
            result = await self.skip_idea(int(sid))
        elif verb in ("MADE", "NOTMADE"):
            result = await self.report_meal(int(sid), verb == "MADE", by="notification")
        elif verb in ("RATE5", "RATE3", "RATE1"):
            self.db.rate_suggestion(int(sid), int(verb[-1]))
            result = f"rated {verb[-1]}"
        else:
            return
        log.info("notification action %s -> %s", action, result)

    async def skip_idea(self, sid: int) -> str:
        """Not this time: the idea is dropped without counting against the meal (unlike a
        rejection, which teaches Claude the household doesn't like it)."""
        found = self.db.get_suggestion(sid)
        if not found:
            return "unknown suggestion"
        if found[0]["status"] != "pending":
            return f"already {found[0]['status']}"
        self.db.decide_suggestion(sid, "expired")
        await self.publish_sensors()
        return "skipped; it can be suggested another time"

    # ---- after the meal: did you make it? -------------------------------------

    async def report_meal(self, sid: int, made: bool, by: str = "", rating: int | None = None) -> str:
        """Record whether an accepted meal was made. If it was, the pantry items it
        uses up are marked used as of the meal's date, and the amounts it uses of
        others come off what's on hand."""
        found = self.db.get_suggestion(sid)
        if not found:
            return "unknown meal"
        row, idea = found
        if row["status"] != "accepted":
            return f"that meal was {row['status']}, not on the plan"
        if rating is not None:
            self.db.rate_suggestion(sid, max(1, min(5, rating)))
        changed = ""
        if row["made"] is not None:
            if bool(row["made"]) == made:
                return "already recorded" + (f"; rated {rating}" if rating is not None else "")
            # Changing the answer (e.g. it was assumed made, but it wasn't): undo the old one first.
            self.db.undo_meal_effects(sid)
            changed = "changed: "
        self.db.set_meal_field(sid, made=int(made), made_at=self.now().isoformat(timespec="seconds"), made_by=by)
        if not made:
            await self.publish_sensors()
            return changed + "noted: not made, so its ingredients are still available"
        used, unknown = [], []
        for name in idea.uses_up:
            pid = self.db.find_product(name)
            if pid is None:
                unknown.append(name)
                continue
            self.db.add_adjustment(pid, "used_up", note=f"meal {sid}: {idea.name}", at=idea.date)
            used.append(name)
        on_hand = {i.product_id: i for i in self.pantry()}
        for use in idea.uses_some:
            pid = self.db.find_product(use.item)
            item = on_hand.get(pid) if pid is not None else None
            if item is None or use.amount <= 0:
                unknown.append(use.item)
                continue
            left = round(item.quantity - use.amount, 2)
            amount = f"{use.amount:g}{' ' + item.unit if item.unit else ''}"
            if left <= 0:
                self.db.add_adjustment(pid, "used_up", note=f"meal {sid}: {idea.name}", at=idea.date)
                used.append(item.name)
            else:
                self.db.set_quantity(pid, left, note=f"meal {sid}: {idea.name}")
                used.append(f"{amount} of {item.name} ({left:g}{' ' + item.unit if item.unit else ''} left)")
        if unknown:
            log.info("meal %s: no single pantry match for %s", sid, unknown)
        if by != "auto" and rating is None and row["rating"] is None and not row["rating_asked_at"]:
            if await self._notify_all(f"How was {idea.name}?", "Your answer helps pick future meals.",
                                      actions=[{"action": f"{ACTION_PREFIX}RATE5_{sid}", "title": "Loved it"},
                                               {"action": f"{ACTION_PREFIX}RATE3_{sid}", "title": "It was OK"},
                                               {"action": f"{ACTION_PREFIX}RATE1_{sid}", "title": "Not again"}],
                                      tag=f"pantry-meal-{sid}"):
                self.db.set_meal_field(sid, rating_asked_at=self.now().isoformat(timespec="seconds"))
        await self.publish_sensors()
        return changed + "noted: made" + (f"; marked used: {', '.join(used)}" if used else "")

    async def reset_meal(self, sid: int) -> str:
        """Back to 'not answered yet', undoing what an earlier answer did to the pantry. It isn't
        asked about again, but is assumed made after assume_meal_made_after_hours as usual."""
        found = self.db.get_suggestion(sid)
        if not found or found[0]["status"] != "accepted":
            return "not a planned meal"
        self.db.undo_meal_effects(sid)
        self.db.set_meal_field(sid, made=None, made_at=None, made_by=None,
                               followup_sent_at=self.now().isoformat(timespec="seconds"))
        await self.publish_sensors()
        return "reset: not answered yet"

    async def meal_followups(self) -> None:
        """The morning after a planned meal, ask whether it was made; with no answer
        after `assume_meal_made_after_hours`, assume it was (0 = never assume)."""
        now = self.now()
        h, m = map(int, self.s.meal_followup_at.split(":"))
        assume = timedelta(hours=self.s.assume_meal_made_after_hours)
        for row in self.db.meals_awaiting_outcome(before=now.date().isoformat()):
            meal_day = date.fromisoformat(row["date"])
            if row["followup_sent_at"] is None:
                if now < datetime.combine(meal_day + timedelta(days=1), dtime(h, m)):
                    continue
                if (now.date() - meal_day).days > 3:
                    # Meals from before this feature (or a long outage): don't send stale questions.
                    if assume:
                        await self.report_meal(row["id"], True, by="auto")
                    continue
                _, idea = self.db.get_suggestion(row["id"])
                when = "last night" if idea.meal_type == "Dinner" else f"{meal_day.strftime('%A')} ({idea.meal_type.lower()})"
                parts = idea.uses_up + [f"{u.amount:g} of the {u.item}" for u in idea.uses_some]
                uses = f" If you did, I'll take {', '.join(parts)} off the pantry list." if parts else ""
                await self._notify_all(f"Did you make {idea.name}?", f"It was planned for {when}.{uses}",
                                       actions=[{"action": f"{ACTION_PREFIX}MADE_{row['id']}", "title": "Made it"},
                                                {"action": f"{ACTION_PREFIX}NOTMADE_{row['id']}",
                                                 "title": "Didn't make it"}],
                                       tag=f"pantry-meal-{row['id']}")
                self.db.set_meal_field(row["id"], followup_sent_at=now.isoformat(timespec="seconds"))
            elif assume and now - datetime.fromisoformat(row["followup_sent_at"]) >= assume:
                log.info("meal %s: no answer, assuming it was made", row["id"])
                await self.report_meal(row["id"], True, by="auto")

    # ---- adding items by hand ---------------------------------------------------

    DEFAULT_SHELF_LIFE = {"fridge": 7, "freezer": 90, "pantry": 180, "spice_rack": 730, "counter": 5}

    async def add_item(self, name: str, quantity: float = 1, *, storage: str | None = None,
                       shelf_life_days: int | None = None, store: str = "other",
                       purchased_at: str | None = None, unit: str | None = None) -> tuple[int, str]:
        """Add something that didn't come on a receipt. Reuses an existing product of that
        name; otherwise Claude fills in category, storage, shelf life and a unit (what you
        entered wins), with plain defaults if Claude is unavailable. Returns (product id, name)."""
        from .models import NormalizedProduct

        name = name.strip()
        if not name:
            raise ValueError("an item needs a name")
        existing = self.db.product_by_exact_name(name)
        if existing is not None:
            pid, canonical = existing["id"], existing["name"]
            if storage or shelf_life_days:
                self.db.update_product(pid, name=canonical, category=existing["category"],
                                       storage=storage or existing["storage"],
                                       shelf_life_days=shelf_life_days or existing["shelf_life_days"],
                                       is_food=bool(existing["is_food"]))
        else:
            guess = None
            try:
                batch = await asyncio.to_thread(self.claude.normalize, "manual", [name], self.db.product_names())
                guess = next((p for p in batch.products), None)
            except Exception:
                log.exception("couldn't classify %r; using defaults", name)
            where = storage or (guess.storage if guess else "fridge")
            product = NormalizedProduct(
                raw_name=name,
                canonical_name=(guess.canonical_name if guess else name.lower()),
                category=guess.category if guess else "other",
                is_food=guess.is_food if guess else True,
                storage=where,
                shelf_life_days=shelf_life_days or (guess.shelf_life_days if guess else self.DEFAULT_SHELF_LIFE[where]),
                opened_shelf_life_days=guess.opened_shelf_life_days if guess else None,
                servings_per_unit=guess.servings_per_unit if guess else None,
                unit=guess.unit if guess else None)
            # Claude may map it onto an existing product ("Farm eggs" -> "large eggs").
            pid = self.db.upsert_product("manual", product)
            canonical = product.canonical_name
            if storage or shelf_life_days:  # what was typed beats an existing product's values
                row = self.db.product(pid)
                self.db.update_product(pid, name=row["name"], category=row["category"],
                                       storage=storage or row["storage"],
                                       shelf_life_days=shelf_life_days or row["shelf_life_days"],
                                       is_food=bool(row["is_food"]))
        if unit is not None and unit.strip():
            self.db.set_unit(pid, unit)
        self.check_off_list({pid}, store=store if store in self.STORES else "",
                            purchased_at=purchased_at or self.now().date().isoformat())
        self.db.add_manual_purchase(pid, max(quantity, 0.01), store or "other",
                                    purchased_at or self.now().date().isoformat(), name)
        await self.publish_sensors()
        return pid, canonical

    def alerts(self) -> list[str]:
        """What each person's Claude should mention: problems, plus the weekly cart nudge."""
        nudge = self.cart_nudge()
        return self.problems() + ([nudge] if nudge else [])

    def problems(self) -> list[str]:
        """Problems that need a person to act."""
        out = []
        if self.beacon.auth_problem:
            out.append(self.beacon.auth_problem)
        status = self.db.get_state("costco_status") or ""
        if self.s.costco.enabled and status == "sign-in expired":
            out.append("Costco sign-in expired: sign in on costco.com, click the 'Pantry: copy Costco token' "
                       "bookmark, and paste it in the Pantry panel's Costco section.")
        elif self.s.costco.enabled and status.startswith("error"):
            out.append(f"Costco import is failing ({status}); check the Pantry Agent add-on log.")
        return out

    def cart_nudge(self) -> str | None:
        """For three days after the weekly reminder, while items still need adding."""
        sent = self.db.get_state("cart_reminder_sent_at")
        if not sent or self.now() - datetime.fromisoformat(sent) >= timedelta(days=3):
            return None
        todo = sum(1 for r in self.db.shopping_items() if r["status"] == "needed" and r["store"] in self.CART_STORES)
        if not todo:
            return None
        return (f"This week's grocery cart is ready to fill: {todo} item(s), ALDI pickup first and Walmart for "
                "the rest. Remind your person to fill it with Claude in Chrome (get_cart_list has the list and a "
                "ready-made prompt to paste).")

    def meals_to_confirm(self) -> list[dict]:
        out = []
        for row in self.db.meals_awaiting_outcome(before=self.now().date().isoformat()):
            _, idea = self.db.get_suggestion(row["id"])
            out.append({"id": row["id"], "date": idea.date, "meal_type": idea.meal_type, "name": idea.name,
                        "uses_up": idea.uses_up,
                        "uses_some": [{"item": u.item, "amount": u.amount} for u in idea.uses_some],
                        "asked": row["followup_sent_at"] is not None})
        return out

    async def shopping_advice(self):
        items = self.pantry()
        upcoming = "\n".join(f"- {r['date']}: {r['name']}" for r in self.db.query(
            "SELECT date, name FROM meal_suggestions WHERE status = 'accepted' AND date >= ?",
            (date.today().isoformat(),)))
        return await asyncio.to_thread(self.claude.shopping_advice, pantry=pantry_summary(items),
                                       preferences=preferences.preference_summary(self.db, items),
                                       upcoming_meals=upcoming)

    # ---- helpers ------------------------------------------------------------

    async def _notify_all(self, title: str, message: str, actions=None, tag=None, kind: str = "meal") -> bool:
        """Phone notifications through Home Assistant. `kind` is "meal" (ideas, did-you-make-it,
        ratings: things each person's Claude can handle instead) or "alert" (needs a person to
        act). The ha_notifications option decides which are sent. Returns whether it was sent."""
        mode = self.s.ha_notifications
        if mode == "off" or (mode == "alerts_only" and kind != "alert"):
            log.info("notification not sent (ha_notifications=%s): %s", mode, title)
            return False
        for svc in self.s.notify_services:
            try:
                await self.ha.notify(svc, title, message, actions=actions, tag=tag)
            except Exception:
                log.exception("notify.%s failed", svc)
        return True

    def _drop_meal_needs(self, name: str) -> int:
        """Take a dropped meal's ingredients back off the Shop list (if not bought yet)."""
        n = 0
        for r in self.db.shopping_items():
            if r["source"] == "meal" and r["status"] in ("needed", "suggested") and \
                    (r["why"] or "").startswith(f"for {name} ("):
                self.db.update_shopping_item(r["id"], status="declined",
                                             archived_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                n += 1
        return n

    async def remove_planned_meal(self, day: str, meal_type: str) -> str | None:
        """Clear a slot: the Beacon entry, our record of it, any waiting idea for it, and the
        Shop list items it brought. Returns the name of what was removed (None: nothing there)."""
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            raise ValueError("date must be YYYY-MM-DD") from None
        if meal_type not in self.MEAL_TYPES:
            raise ValueError(f"meal_type must be one of: {', '.join(self.MEAL_TYPES)}")
        removed = None
        for entry in [p for p in await self.beacon.meal_plan() if p.get("date") == day and p.get("meal_type") == meal_type]:
            await self.beacon.remove_meal(entry.get("id"))
            removed = entry.get("name")
            for r in self.db.suggestions("accepted"):
                if r["beacon_entry_id"] and r["beacon_entry_id"] == entry.get("id"):
                    # 'expired', not 'rejected': changing plans isn't a vote against the meal
                    self.db.decide_suggestion(r["id"], "expired")
            self._drop_meal_needs(entry.get("name") or "")
        for r in self.db.suggestions("pending"):
            if r["date"] == day and r["meal_type"] == meal_type:
                self.db.decide_suggestion(r["id"], "expired")
                removed = removed or r["name"]
        await self.publish_sensors()
        return removed

    async def replace_planned_meal(self, day: str, meal_type: str = "Dinner", *, recipe: str = "",
                                   request: str = "", by: str = "") -> str:
        """Swap what's planned in a slot for a cookbook recipe, or for something new Claude comes
        up with from the request ("something vegetarian", "use the salmon"). The new meal goes
        straight on the plan, since a person asked for it."""
        if not recipe.strip() and not request.strip():
            raise ValueError("say which cookbook recipe to use, or what you'd like instead")
        saved = None
        if recipe.strip():
            saved = self.db.cookbook_recipe(name=recipe) or next(iter(self.db.cookbook(recipe)), None)
            if saved is None:
                raise ValueError(f"no cookbook recipe called {recipe!r}")
        old = await self.remove_planned_meal(day, meal_type)
        was = f" (instead of {old})" if old else ""
        if saved:
            _, msg = await self.plan_recipe(saved["id"], day, meal_type, by=by)
            return msg + was
        ids = await self.suggest_meals(dates=[date.fromisoformat(day).isoformat()], limit=1, notify_each=False,
                                       meal_types=[meal_type],
                                       note=f"The household asked for this instead{was}: {request.strip()}")
        if not ids:
            raise ValueError("couldn't come up with a meal for that slot; try again or pick a cookbook recipe")
        sid = ids[0]
        if by:
            self.db.vote(sid, by, True, f"asked for: {request.strip()[:80]}")
        await self.decide(sid, True)
        _, idea = self.db.get_suggestion(sid)
        need = f"; added to the Shop list: {', '.join(idea.missing_items)}" if idea.missing_items else ""
        return f"{idea.name} is on the plan for {meal_type.lower()} {_day(idea.date)}{was}{need}"

    async def move_meal(self, *, new_date: str, suggestion_id: int | None = None,
                        entry_id: str | None = None) -> str:
        """Move a meal idea (by suggestion id) or a planned meal (by Beacon entry id) to
        another day. Returns a short message for the panel. Raises ValueError when the
        move isn't possible."""
        try:
            date.fromisoformat(new_date)
        except ValueError:
            raise ValueError("not a date") from None
        if entry_id is None and suggestion_id is not None:
            got = self.db.get_suggestion(suggestion_id)
            if not got:
                raise ValueError("unknown meal")
            row, idea = got
            if row["status"] == "accepted" and row["beacon_entry_id"]:
                entry_id = row["beacon_entry_id"]
            elif row["status"] != "pending":
                raise ValueError("that idea was already turned down")
            else:
                if (new_date, idea.meal_type) in await self.beacon.filled_slots([new_date]):
                    raise ValueError(f"{idea.meal_type} on {_day(new_date)} is already planned; move that one first")
                self._set_meal_date(suggestion_id, idea, new_date)
                return f"{idea.name} moved to {_day(new_date)}"
        if not entry_id:
            raise ValueError("nothing to move")
        try:
            entry, swapped = await self.beacon.move_meal(entry_id, new_date)
        except LookupError as err:
            raise ValueError(str(err)) from None
        ours = {r["beacon_entry_id"]: r["id"] for r in self.db.suggestions("accepted") if r["beacon_entry_id"]}
        for moved in [entry] + ([swapped] if swapped else []):
            if moved.get("id") in ours:
                sid = ours[moved["id"]]
                self._set_meal_date(sid, self.db.get_suggestion(sid)[1], moved["date"])
        msg = f"{entry.get('name') or 'Meal'} moved to {_day(new_date)}"
        return msg + (f", swapped with {swapped.get('name')}" if swapped else "")

    def _set_meal_date(self, sid: int, idea: MealIdea, new_date: str) -> None:
        idea.date = new_date
        self.db.update_suggestion_payload(sid, idea)
        # Moving a meal into the future reopens "did you make it?"; follow-ups go by the new day.
        self.db.set_meal_field(sid, date=new_date, followup_sent_at=None)

    STORAGES = STORAGES

    def find_products(self, name: str) -> list:
        """Exact name first, then a substring match (for Claude's tools)."""
        return self.db.query("SELECT * FROM products WHERE lower(name) = lower(?)", (name.strip(),)) or \
            self.db.query("SELECT * FROM products WHERE lower(name) LIKE lower(?) ORDER BY name",
                          (f"%{name.strip()}%",))

    async def edit_item(self, product_id: int, *, name: str | None = None, storage: str | None = None,
                        shelf_life_days: int | None = None, category: str | None = None,
                        is_food: bool | None = None, unit: str | None = None) -> int:
        """Change only what's given (unit "" clears it). Renaming onto an existing item merges
        them. Returns the id."""
        p = self.db.product(product_id)
        if p is None:
            raise ValueError("unknown item")
        if storage is not None and storage not in self.STORAGES:
            raise ValueError(f"storage must be one of: {', '.join(STORAGES)}")
        if shelf_life_days is not None and not 1 <= shelf_life_days <= 3650:
            raise ValueError("shelf_life_days must be between 1 and 3650")
        if name is not None and not " ".join(name.split()):
            raise ValueError("name is empty")
        pid = self.db.update_product(
            product_id, name=" ".join(name.split()) if name else p["name"], category=category or p["category"],
            storage=storage or p["storage"],
            shelf_life_days=shelf_life_days if shelf_life_days is not None else p["shelf_life_days"],
            is_food=p["is_food"] if is_food is None else is_food)
        if unit is not None:
            self.db.set_unit(pid, unit)
        await self.publish_sensors()
        return pid

    # ---- cookbook ------------------------------------------------------------------

    MEAL_TYPES = ("Breakfast", "Lunch", "Dinner", "Snack")

    async def save_recipe(self, *, name: str, ingredients: list[str], steps: list[str], description: str = "",
                          servings: int | None = None, prep_minutes: int | None = None,
                          meal_type: str | None = None, source: str = "") -> int:
        name = " ".join((name or "").split())
        ingredients = [" ".join(i.split()) for i in ingredients if i and i.strip()]
        steps = [" ".join(s.split()) for s in steps if s and s.strip()]
        if not name:
            raise ValueError("a recipe needs a name")
        if not ingredients:
            raise ValueError("a recipe needs at least one ingredient")
        if meal_type and meal_type not in self.MEAL_TYPES:
            raise ValueError(f"meal_type must be one of: {', '.join(self.MEAL_TYPES)}")
        rid = self.db.save_cookbook_recipe(name=name[:120], description=(description or "").strip(),
                                           ingredients=ingredients, steps=steps, servings=servings or None,
                                           prep_minutes=prep_minutes or None, meal_type=meal_type or None,
                                           source=source[:80])
        try:  # Beacon's recipe box too, so it shows there with its ingredients
            await self.beacon.save_recipe(name, ingredients)
        except Exception as err:
            log.warning("saved %s to the cookbook but not to Beacon: %s", name, err)
        return rid

    def cookbook_summary(self) -> str:
        return "\n".join(f"- {r['name']}" + (f" ({r['meal_type']})" if r["meal_type"] else "")
                         + f": {', '.join(r['ingredients'][:8])}" for r in self.db.cookbook()[:60])

    async def save_suggestion_to_cookbook(self, sid: int, source: str = "") -> int:
        idea = await self.ensure_recipe(sid)
        return await self.save_recipe(name=idea.name, ingredients=idea.ingredients, steps=idea.steps,
                                      description=idea.description, servings=idea.servings,
                                      prep_minutes=idea.prep_minutes, meal_type=idea.meal_type,
                                      source=source or "saved from a meal idea")

    async def plan_recipe(self, rid: int, day: str, meal_type: str, by: str = "") -> tuple[int, str]:
        """Put a cookbook recipe on the Beacon plan for that day: works out what's missing (onto the
        Shop list) and how much of the pantry it uses (for when it's made)."""
        r = self.db.cookbook_recipe(rid)
        if r is None:
            raise ValueError("no such recipe in the cookbook")
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            raise ValueError("date must be YYYY-MM-DD") from None
        if meal_type not in self.MEAL_TYPES:
            raise ValueError(f"meal_type must be one of: {', '.join(self.MEAL_TYPES)}")
        taken = [p for p in await self.beacon.meal_plan() if p.get("date") == day and p.get("meal_type") == meal_type]
        if taken:
            raise ValueError(f"{meal_type} on {_day(day)} already has {taken[0].get('name')}; move or remove it first")
        fit = None
        try:
            fit = await asyncio.to_thread(self.claude.fit_recipe, pantry=self.pantry_for_planning(),
                                          name=r["name"], ingredients=r["ingredients"])
        except Exception as err:  # still plan it; it just won't know what's missing
            log.warning("couldn't compare %s with the pantry: %s", r["name"], err)
        idea = MealIdea(name=r["name"], meal_type=meal_type, date=day,
                        description=r["description"] or "From the household cookbook.",
                        ingredients=r["ingredients"], uses_pantry_items=fit.uses_pantry_items if fit else [],
                        missing_items=fit.missing_items if fit else [], uses_up=fit.uses_up if fit else [],
                        uses_some=fit.uses_some if fit else [], prep_minutes=r["prep_minutes"] or 30,
                        servings=r["servings"] or 0, steps=r["steps"])
        sid = self.db.add_suggestion(idea)
        if by:
            self.db.vote(sid, by, True, "planned from the cookbook")
        await self.decide(sid, True)
        need = f"; added to the Shop list: {', '.join(idea.missing_items)}" if idea.missing_items else ""
        return sid, f"{r['name']} is on the plan for {meal_type.lower()} {_day(day)}{need}"

    # ---- weekly deals --------------------------------------------------------------

    async def refresh_deals(self, force: bool = False) -> dict:
        """Read this week's ALDI, Walmart and Costco ads for shopping.postal_code. When new ads are
        out (or force), Claude picks the deals worth it for this household; they wait on the Shop
        tab as suggestions, priced against what the household usually pays."""
        postal = self.s.shopping.postal_code.strip()
        if not postal:
            raise ValueError("set shopping.postal_code (your ZIP) in the add-on options to get weekly deals")
        found = await self.flipp.flyers(postal)
        key = ",".join(sorted(str(f["id"]) for f in found))
        if not force and key and key == self.db.get_state("deal_flyers"):
            return {"new_ads": False, "deals": len(self.db.deals()), "picks": len(self.db.deals(picked_only=True))}
        deals = []
        for f in found:
            try:
                deals += await self.flipp.deals(f)
            except Exception as err:
                log.warning("couldn't read the %s ad %s: %s", f["store"], f["id"], err)
        log.info("deals: %d items in %d ads (%s)", len(deals), len(found),
                 ", ".join(sorted({f"{f['store']} {f.get('name', '')}".strip() for f in found})))
        self.db.replace_deals(deals)
        self.db.set_state("deal_flyers", key)
        picks = await self._pick_deals(deals) if deals else 0
        return {"new_ads": True, "deals": len(deals), "picks": picks}

    def _regulars(self) -> tuple[str, dict[str, int]]:
        """Regular buys for Claude, with what they usually cost; and name -> product id."""
        lines, ids = [], {}
        for i in sorted(self.pantry(), key=lambda i: -i.purchase_count):
            if i.purchase_count < 2:
                continue
            price = self.db.usual_price(i.product_id)
            lines.append(f"- {i.name} (bought {i.purchase_count}x, usually at {i.usual_store}"
                         + (f", usually ${price:.2f}" if price else "") + ")")
            ids[i.name.lower()] = i.product_id
        return "\n".join(lines[:80]), ids

    async def _pick_deals(self, deals: list) -> int:
        # Last week's unanswered deal suggestions are stale now.
        for r in self.db.shopping_items():
            if r["source"] == "deal" and r["status"] == "suggested":
                self.db.update_shopping_item(r["id"], status="declined",
                                             archived_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        regulars, ids = self._regulars()
        today = self.now().date()
        meals = []
        for r in self.db.query("SELECT id FROM meal_suggestions WHERE status IN ('pending', 'accepted') AND date >= ?",
                               (today.isoformat(),)):
            _, idea = self.db.get_suggestion(r["id"])
            meals += idea.missing_items
        by_id = {d.id: d for d in deals}
        ads = "\n".join(f"[{d.id}] {self.STORE_LABEL[d.store]}: {d.name} | {d.price_text}"
                        + (f" | from {d.valid_from}" if d.valid_from > today.isoformat() else "")
                        + f" | until {d.valid_to}" for d in deals)
        items = self.pantry()
        picks = await asyncio.to_thread(
            self.claude.pick_deals, deals=ads, regulars=regulars,
            preferences=preferences.preference_summary(self.db, items),
            meals="\n".join(f"- {m}" for m in sorted(set(meals))), household_notes=self.s.household_notes)
        rows = self.db.shopping_items()
        on_list = {r["name"].lower(): r for r in rows}
        made = 0
        for p in picks.picks[:15]:
            d = by_id.get(p.deal_id)
            if d is None:
                continue
            pid = ids.get((p.matches or "").lower()) or ids.get(p.item.lower())
            usual = self.db.usual_price(pid) if pid else None
            self.db.mark_deal_picked(d.id, item=p.item, reason=p.reason, product_id=pid, usual_price=usual)
            sale = f"On sale at {self.STORE_LABEL[d.store]}: {d.price_text}"
            if usual and d.price and d.price < usual:
                sale += f" (you usually pay ${usual:.2f})"
            sale += f", until {_day(d.valid_to)}" if d.valid_to else ""
            name = p.matches or p.item
            existing = on_list.get(name.lower())
            if existing and existing["status"] in ("needed", "suggested"):
                # Already on the list: point it at the sale instead of adding it twice.
                self.db.update_shopping_item(existing["id"], note=sale, store=d.store, search_term=d.name)
                continue
            if existing:
                continue
            item_id = self.db.add_shopping_item(name=name, store=d.store, source="deal", product_id=pid,
                                                why=f"{sale}. {p.reason}", search_term=d.name)
            self.db.update_shopping_item(item_id, status="suggested")
            on_list[name.lower()] = self.db.shopping_item(item_id)
            made += 1
        log.info("deals: %d pick(s), %d new suggestion(s)", len(picks.picks), made)
        if made:
            await self._notify_all("Deals worth a look this week",
                                   f"{made} sale item{'s' if made != 1 else ''} you usually buy or might like. "
                                   "Add them from the Shop tab.",
                                   actions=[{"action": "URI", "title": "See deals", "uri": self.panel_path()}],
                                   tag="pantry-deals")
        await self.publish_sensors()
        return made

    async def deals_job(self) -> None:
        """Scheduled: check for new weekly ads (cheap when nothing changed)."""
        if self.s.shopping.postal_code.strip():
            await self.refresh_deals()

    def deals_on_sale(self, search: str = "") -> list[dict]:
        """Current ad items; picked ones first. `search` matches names."""
        q = search.strip().lower()
        out = []
        for d in self.db.deals(picked_only=not q):
            if q and q not in d["name"].lower() and q not in (d["pick_item"] or "").lower():
                continue
            out.append({"store": d["store"], "item": d["pick_item"] or d["name"], "ad_name": d["name"],
                        "price": d["price_text"], "until": d["valid_to"], "usual_price": d["usual_price"],
                        "why": d["pick_reason"], "picked": bool(d["picked"])})
        return out[:40]

    def deals_summary(self) -> str:
        """Picked deals as short lines, for meal and grocery planning prompts."""
        return "\n".join(f"- {d['item']} at {self.STORE_LABEL[d['store']]}: {d['price']}" for d in self.deals_on_sale())

    # ---- barcode scanning --------------------------------------------------------

    SCAN_MODES = ("add", "used", "shop")
    OFF_RETRY = timedelta(days=30)  # look again for codes Open Food Facts didn't have

    async def lookup_barcode(self, code: str) -> dict:
        """What a scanned code is: the pantry item it's linked to, else Open Food Facts' name."""
        code = barcodes.normalize(code)
        row = self.db.barcode(code)
        stale = row is None or row["looked_up_at"] is None or (
            row["off_name"] is None and row["product_id"] is None
            and datetime.now(timezone.utc) - datetime.fromisoformat(row["looked_up_at"]) > self.OFF_RETRY)
        online_error = False
        if stale:
            try:
                info = await self.off.lookup(code)
            except Exception as err:  # offline: still usable, just unnamed
                log.warning("Open Food Facts lookup for %s failed: %s", code, err)
                online_error = True
            else:
                self.db.save_barcode_lookup(code, off_name=info.display_name() if info else None,
                                            brand=info.brand if info else "", size=info.size if info else "",
                                            category=info.category if info else "")
            row = self.db.barcode(code)
        product = self.db.product(row["product_id"]) if row and row["product_id"] else None
        item = next((i for i in self.pantry() if product and i.product_id == product["id"]), None)
        return {
            "code": code,
            "product": {"id": product["id"], "name": product["name"]} if product else None,
            "on_hand": item.quantity if item and item.status != "likely_out" else 0,
            "status": item.status if item else None,
            "name": product["name"] if product else (row["off_name"] if row else None),
            "online_name": row["off_name"] if row else None,
            "brand": row["brand"] if row else "",
            "size": row["size"] if row else "",
            "lookup_failed": online_error,
        }

    async def scan_apply(self, code: str, mode: str, name: str = "", quantity: float = 1) -> str:
        """Act on a scanned code: add to the pantry, mark one used, or put it on the Shop list.
        `name` names an unknown code (or picks the pantry item, for "used"); the code is
        remembered for next time."""
        code = barcodes.normalize(code)
        if mode not in self.SCAN_MODES:
            raise ValueError("mode must be add, used or shop")
        quantity = quantity if quantity and quantity > 0 else 1
        row = self.db.barcode(code)
        product = self.db.product(row["product_id"]) if row and row["product_id"] else None
        name = " ".join((name or "").split())
        if name and product and name.lower() != product["name"].lower():
            product = None  # they corrected the name: treat it as that item instead
        if not product and name:
            product = self.db.product_by_exact_name(name)

        if mode == "add":
            raw = name or (row["off_name"] if row else "") or (product["name"] if product else "")
            if not raw:
                raise ValueError("type what it is first")
            pid, canonical = await self.add_item(product["name"] if product else raw, quantity, store="other")
            self.db.link_barcode(code, pid)
            return f"Added {quantity:g} × {canonical}"

        if mode == "used":
            if not product:
                raise ValueError("pick which pantry item this is")
            self.db.link_barcode(code, product["id"])
            item = next((i for i in self.pantry() if i.product_id == product["id"]), None)
            if item and item.quantity > 1 and item.status != "likely_out":
                left = max(0, item.quantity - quantity)
                self.db.set_quantity(product["id"], left, note="scan")
                msg = f"{product['name']}: {left:g} left" if left else f"{product['name']}: used up"
            else:
                self.db.add_adjustment(product["id"], "used_up")
                msg = f"{product['name']}: used up"
            await self.publish_sensors()
            return msg

        # shop
        label = product["name"] if product else (name or (row["off_name"] if row else ""))
        if not label:
            raise ValueError("type what it is first")
        if product:
            self.db.link_barcode(code, product["id"])
        open_row = next((r for r in self.db.shopping_items()
                         if r["status"] == "needed" and r["name"].lower() == label.lower()), None)
        if open_row:
            self.db.update_shopping_item(open_row["id"], quantity=open_row["quantity"] + quantity)
            return f"{label}: {open_row['quantity'] + quantity:g} on the Shop list"
        item_id = self.add_to_shopping_list(label, quantity, why="scanned")
        if not product and row and row["off_name"]:
            self.db.update_shopping_item(item_id, search_term=row["off_name"])
        return f"Added {quantity:g} × {label} to the Shop list"

    # ---- weekly cart (ALDI pickup first, Walmart for the rest) ----------------------

    STORES = ("aldi", "walmart", "costco")
    CART_STORES = ("aldi", "walmart")  # filled online by Claude in Chrome; Costco is an in-store trip
    STORE_LABEL = {"aldi": "ALDI", "walmart": "Walmart", "costco": "Costco"}
    WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

    def _cart_store(self, name: str, usual_store: str | None = None) -> str:
        """Which list an item goes on: where it was last moved to, else Costco for Costco buys,
        else ALDI unless ALDI didn't have it before."""
        if pref := self.db.store_pref(name):
            return pref
        if usual_store == "costco":
            return "costco"
        return "walmart" if name.lower() in self.db.store_misses("aldi") else "aldi"

    def move_shopping_item(self, item_id: int, store: str) -> str:
        """Move a list item to another store's list; remembered for next time."""
        row = self.db.shopping_item(item_id)
        if row is None or row["archived_at"]:
            return f"item {item_id}: not on the current list"
        if store not in self.STORES:
            return f"store must be one of: {', '.join(self.STORES)}"
        self.db.set_store_pref(row["name"], store)
        self.db.update_shopping_item(item_id, store=store, status="needed" if row["status"] != "suggested" else "suggested",
                                     search_term=self._search_term(row["product_id"], store) or row["search_term"])
        return f"{row['name']}: moved to the {self.STORE_LABEL[store]} list"

    def _search_term(self, product_id: int | None, store: str) -> str | None:
        if product_id is None:
            return None
        return self.db.last_raw_name(product_id, store) or self.db.last_raw_name(product_id, "aldi") \
            or self.db.last_raw_name(product_id, "walmart") or self.db.last_raw_name(product_id, "costco")

    async def refresh_shopping_list(self) -> int:
        """Put what's needed now on the open list: regular buys that are out or running out,
        and what planned meals in the next week still need. Returns how many were added."""
        today = self.now().date()
        have = {r["name"].lower() for r in self.db.shopping_items()}
        # Last week's order: still "out" in the pantry until its receipt arrives, so don't re-add it.
        since = (datetime.now(timezone.utc) - timedelta(days=6)).isoformat(timespec="seconds")  # archived_at is UTC
        have |= {r["name"].lower() for r in self.db.query(
            "SELECT name FROM shopping_items WHERE archived_at >= ?", (since,))}
        added = 0
        items = self.pantry()
        for i in restock_candidates(items, today):
            if i.name.lower() in have:
                continue
            store = self._cart_store(i.name, i.usual_store)
            why = "probably out" if i.status == "likely_out" or not i.runs_out_on else \
                f"runs out around {_day(i.runs_out_on.isoformat())}"
            if i.usual_store not in self.STORES:
                why += f" (usually from {i.usual_store.title()})"
            self.db.add_shopping_item(name=i.name, store=store, source="restock", product_id=i.product_id,
                                      quantity=self.db.usual_quantity(i.product_id), why=why,
                                      search_term=self._search_term(i.product_id, store))
            have.add(i.name.lower())
            added += 1
        until = (today + timedelta(days=7)).isoformat()
        for row in self.db.query("SELECT id FROM meal_suggestions WHERE status = 'accepted' AND date >= ? "
                                 "AND date <= ? ORDER BY date", (today.isoformat(), until)):
            _, idea = self.db.get_suggestion(row["id"])
            for need in idea.missing_items:
                if need.lower() in have:
                    continue
                product = self.db.product_by_exact_name(need)
                pid = product["id"] if product else None
                store = self._cart_store(need)
                self.db.add_shopping_item(name=need, store=store, source="meal", product_id=pid,
                                          why=f"for {idea.name} ({_day(idea.date)})",
                                          search_term=self._search_term(pid, store))
                have.add(need.lower())
                added += 1
        return added

    def add_to_shopping_list(self, name: str, quantity: float = 1, why: str = "", store: str | None = None) -> int:
        name = " ".join(name.split())
        if not name:
            raise ValueError("name is empty")
        product = self.db.product_by_exact_name(name)
        pid = product["id"] if product else None
        store = store if store in self.STORES else self._cart_store(name)
        return self.db.add_shopping_item(name=name, store=store, source="added", quantity=quantity or 1,
                                         why=why or None, product_id=pid,
                                         search_term=self._search_term(pid, store))

    def report_cart_item(self, item_id: int, result: str, note: str = "") -> str:
        """result: added (in the cart), not_found (the store doesn't have it: ALDI misses move
        to the Walmart list and are remembered), skipped, or needed (undo)."""
        row = self.db.shopping_item(item_id)
        if row is None or row["archived_at"]:
            return f"item {item_id}: not on the current list"
        label = self.STORE_LABEL.get(row["store"], row["store"])
        if result == "not_found" and row["store"] == "aldi":
            self.db.record_store_miss(row["name"], "aldi")
            self.db.update_shopping_item(item_id, store="walmart", status="needed", note=note or "not at ALDI",
                                         search_term=self._search_term(row["product_id"], "walmart")
                                         or row["search_term"])
            return f"{row['name']}: not at ALDI, moved to the Walmart list"
        if result not in ("added", "not_found", "skipped", "needed"):
            return f"item {item_id}: result must be added, not_found, skipped or needed"
        self.db.update_shopping_item(item_id, status=result, note=note or None)
        got = f"got it at {label}" if row["store"] == "costco" else f"in the {label} cart"
        return {"added": f"{row['name']}: {got}", "not_found": f"{row['name']}: not at {label}",
                "skipped": f"{row['name']}: skipped", "needed": f"{row['name']}: back on the list"}[result]

    def done_shopping(self) -> int:
        """Archive this week's list (the next refresh starts a new one)."""
        self.db.set_state("cart_reminder_sent_at", "")
        return self.db.archive_shopping_list()

    def cart_list(self) -> dict:
        rows = self.db.shopping_items()
        def item(r):
            return {"id": r["id"], "name": r["name"], "search_for": r["search_term"] or r["name"],
                    "quantity": r["quantity"], "unit": r["unit"] or "", "why": r["why"], "note": r["note"]}
        out = {}
        for store in self.STORES:
            mine = [r for r in rows if r["store"] == store]
            out[store] = {"site": getattr(self.s.shopping, f"{store}_url", "https://www.costco.com"),
                          "to_add": [item(r) for r in mine if r["status"] == "needed"],
                          "in_cart": [item(r) for r in mine if r["status"] == "added"],
                          "not_found": [item(r) for r in mine if r["status"] == "not_found"]}
        out["aldi"]["how"] = "pickup order on ALDI's own site"
        out["costco"]["how"] = "in-store trip (not part of the online carts)"
        out["skipped"] = [item(r) for r in rows if r["status"] == "skipped"]
        out["suggested"] = [{**item(r), "store": r["store"]} for r in rows if r["status"] == "suggested"]
        return out

    def cart_prompt(self) -> str:
        """A ready-made request for Claude in Chrome."""
        cart = self.cart_list()
        def lines(store):
            return "\n".join(f"- [item {i['id']}] {i['quantity']:g}{' ' + i['unit'] if i['unit'] else ''} × {i['search_for']}"
                             + (f" (our name: {i['name']})" if i["search_for"].lower() != i["name"].lower() else "")
                             for i in cart[store]["to_add"]) or "- (nothing)"
        return f"""Please fill our grocery carts in my browser. Do NOT check out, pay or place an order: stop once the items are in the carts so I can review them.

1. ALDI first, as a pickup order on ALDI's own site ({cart['aldi']['site']}). Check that it's set to pickup at our usual store. Add:
{lines('aldi')}

2. Then Walmart ({cart['walmart']['site']}), with anything ALDI didn't have added to this list:
{lines('walmart')}

For each item, search for it and add the quantity shown. The names come from our past receipts, so prefer that exact product. If it isn't there, pick the closest match of similar size, store brand is fine. If nothing reasonable comes up, skip it.

When you're done, tell me what went in each cart, what you substituted, and what you couldn't find. If you have the Pantry Agent tools, also call report_cart_items with each item number and its result (added, not_found or skipped), so items ALDI didn't have move to the Walmart list."""

    def panel_path(self) -> str:
        """The Pantry panel inside Home Assistant (for notification links)."""
        host = os.environ.get("HOSTNAME", "5ed1058b-pantry-agent")
        return f"/hassio/ingress/{host.replace('-', '_')}"

    async def cart_reminder(self) -> bool:
        """Once a week on shopping.reminder_day at reminder_at: refresh the list and remind the
        household (phone notification, and each person's Claude through alerts)."""
        o = self.s.shopping
        now = self.now()
        if o.reminder_day == "off" or self.WEEKDAYS[now.weekday()] != o.reminder_day:
            return False
        h, m = map(int, o.reminder_at.split(":"))
        week = now.date().isoformat()
        if now.time() < dtime(h, m) or self.db.get_state("cart_reminder_day") == week:
            return False
        self.db.set_state("cart_reminder_day", week)
        await self.refresh_shopping_list()
        cart = self.cart_list()
        n_aldi, n_wm = len(cart["aldi"]["to_add"]), len(cart["walmart"]["to_add"])
        if not n_aldi + n_wm:
            log.info("cart reminder: nothing to buy this week")
            return False
        self.db.set_state("cart_reminder_sent_at", now.isoformat(timespec="seconds"))
        parts = [f"{n_aldi} for ALDI pickup" if n_aldi else "", f"{n_wm} for Walmart" if n_wm else ""]
        await self._notify_all("Time to fill the grocery cart",
                               f"{' and '.join(p for p in parts if p)}. Open the Shop tab, copy the prompt and "
                               f"paste it into Claude in Chrome.",
                               actions=[{"action": "URI", "title": "Open the list", "uri": self.panel_path()}],
                               tag="pantry-cart")
        return True

    async def run_locked(self, name: str, coro_fn):
        self.jobs[name] = "waiting"
        try:
            async with self._lock:
                self.jobs[name] = "running"
                log.info("job %s: start", name)
                try:
                    result = await coro_fn()
                except Exception as err:
                    self.job_errors[name] = f"{type(err).__name__}: {err}"[:200]
                    raise
                self.job_errors.pop(name, None)
                return result
        finally:
            self.jobs.pop(name, None)
            log.info("job %s: done", name)


def _day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return d.strftime("%a %b ") + str(d.day)


def beacon_notes(idea: MealIdea) -> str:
    """What shows in the meal's Notes in Beacon: why it's planned, what to buy, and how to make it."""
    parts = [idea.description]
    if idea.missing_items:
        parts.append("Need to buy: " + ", ".join(idea.missing_items))
    if idea.steps:
        head = f"Recipe ({idea.servings} servings, about {idea.prep_minutes} min):" if idea.servings else "Recipe:"
        parts.append(head + "\n" + "\n".join(f"{n}. {step}" for n, step in enumerate(idea.steps, 1)))
    return "\n\n".join(parts)
