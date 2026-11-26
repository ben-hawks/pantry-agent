"""Beacon meal plan + recipes, through Beacon's persistent data API.

Beacon (github.com/asachs01/beacon) keeps its meal plan as a JSON array under
`/beacon-data/beacon_meal_plans` and recipes under `/beacon-data/beacon_recipes`
({"schema_version": 1, "recipes": [...]}). From another add-on the Beacon
server is reachable on the internal Supervisor network at
http://<repo-hash>-beacon:3000 (yours: bc015843-beacon).

Writes follow Beacon's own MCP `beacon_set_meal_plan` merge semantics: an
entry replaces the slot for its date + meal_type; other entries are kept, and
unknown fields are preserved.
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any

import httpx

MEAL_PLAN_KEY = "beacon_meal_plans"
RECIPES_KEY = "beacon_recipes"


def new_meal_id() -> str:
    return f"bm_{int(time.time() * 1000):x}{secrets.token_hex(3)}"


def recipe_id_for(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:48]
    return f"br_{slug or 'recipe'}"


def merge_meal_plan(plan: list[dict[str, Any]], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Port of Beacon's mergeMealPlan: each entry owns its (date, meal_type) slot.
    An entry with an empty name clears the slot."""
    out = list(plan)
    for e in entries:
        slot = (e["date"], e["meal_type"])
        out = [p for p in out if (p.get("date"), p.get("meal_type")) != slot]
        if e.get("name"):
            out.append({k: v for k, v in e.items() if v is not None})
    return out


def upsert_recipe(store: Any, recipe: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(store, dict) or not isinstance(store.get("recipes"), list):
        store = {"schema_version": 1, "recipes": list(store) if isinstance(store, list) else []}
    store["recipes"] = [r for r in store["recipes"] if r.get("id") != recipe["id"]] + [recipe]
    return store


class BeaconAuthError(RuntimeError):
    """Beacon (1.54+) refused the request: it needs an access token."""


NO_TOKEN = ("Beacon needs an access token: in Beacon open Settings → Devices → Create access token, then paste it "
            "into the Pantry Agent add-on's beacon_token option and restart the add-on.")
BAD_TOKEN = ("Beacon rejected Pantry Agent's access token (revoked or mistyped). Create a new one in Beacon "
             "(Settings → Devices → Create access token) and update the beacon_token option.")


class BeaconClient:
    def __init__(self, base_url: str, timeout: float = 15, token: str = ""):
        token = token.strip()
        if token.lower().startswith("bearer "):  # pasted from secrets.yaml's beacon_token: "Bearer …"
            token = token[7:].strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout, headers=headers)
        self.has_token = bool(token)
        self.auth_problem: str | None = None  # set while Beacon is refusing us

    def _check(self, r: httpx.Response) -> None:
        if r.status_code in (401, 403):
            self.auth_problem = BAD_TOKEN if self.has_token else NO_TOKEN
            raise BeaconAuthError(self.auth_problem)
        r.raise_for_status()
        self.auth_problem = None

    async def _get(self, key: str) -> Any:
        r = await self._http.get(f"/beacon-data/{key}")
        self._check(r)
        return r.json() if r.content.strip() else None

    async def _put(self, key: str, value: Any) -> None:
        r = await self._http.put(f"/beacon-data/{key}", json=value)
        self._check(r)

    async def meal_plan(self) -> list[dict[str, Any]]:
        plan = await self._get(MEAL_PLAN_KEY)
        if plan is None:
            return []
        if not isinstance(plan, list):
            raise ValueError("beacon_meal_plans is not a JSON array; refusing to touch it")
        return plan

    async def recipes(self) -> list[dict[str, Any]]:
        """Beacon's recipe box (meals added in Beacon point at these by recipe_id)."""
        store = await self._get(RECIPES_KEY)
        if isinstance(store, dict):
            store = store.get("recipes")
        return [r for r in store or [] if isinstance(r, dict)]

    async def filled_slots(self, dates: list[str]) -> set[tuple[str, str]]:
        return {(e.get("date"), e.get("meal_type")) for e in await self.meal_plan() if e.get("date") in dates}

    async def add_meal(self, *, date: str, meal_type: str, name: str, notes: str,
                       ingredients: list[str]) -> str:
        """Save the recipe, then place the meal on the plan. Returns the meal entry id.

        Read-modify-write: if someone edits the plan in Beacon's UI at the same
        instant, the later write wins. Acceptable for a household; revisit if
        Beacon adds a merge endpoint to its HTTP API.
        """
        recipe = {"id": recipe_id_for(name), "name": name, "ingredients": ingredients}
        await self._put(RECIPES_KEY, upsert_recipe(await self._get(RECIPES_KEY), recipe))
        entry = {"id": new_meal_id(), "date": date, "meal_type": meal_type, "name": name,
                 "recipe_id": recipe["id"], "notes": notes, "source": "pantry_agent"}
        await self._put(MEAL_PLAN_KEY, merge_meal_plan(await self.meal_plan(), [entry]))
        return entry["id"]

    async def save_recipe(self, name: str, ingredients: list[str]) -> None:
        """Put a recipe in Beacon's recipe box (Beacon keeps a name and ingredients)."""
        await self._put(RECIPES_KEY, upsert_recipe(await self._get(RECIPES_KEY),
                                                   {"id": recipe_id_for(name), "name": name,
                                                    "ingredients": ingredients}))

    async def update_meal(self, entry_id: str, *, notes: str, name: str, ingredients: list[str]) -> bool:
        """Refresh a meal we placed earlier (e.g. once its recipe is written). Returns False
        if it's no longer on the plan (someone removed or replaced it in Beacon)."""
        await self._put(RECIPES_KEY, upsert_recipe(await self._get(RECIPES_KEY),
                                                   {"id": recipe_id_for(name), "name": name,
                                                    "ingredients": ingredients}))
        plan = await self.meal_plan()
        for entry in plan:
            if entry.get("id") == entry_id:
                entry["notes"] = notes
                await self._put(MEAL_PLAN_KEY, plan)
                return True
        return False

    async def remove_meal(self, entry_id: str) -> bool:
        """Take an entry off the plan. False if it was already gone."""
        plan = await self.meal_plan()
        kept = [p for p in plan if p.get("id") != entry_id]
        if len(kept) == len(plan):
            return False
        await self._put(MEAL_PLAN_KEY, kept)
        return True

    async def move_meal(self, entry_id: str, new_date: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Move a plan entry to another day. If that day already has the same meal type,
        the two swap days (Beacon keeps one entry per slot). Returns (moved entry, swapped
        entry or None). Raises LookupError if the entry is no longer on the plan."""
        plan = await self.meal_plan()
        entry = next((p for p in plan if p.get("id") == entry_id), None)
        if entry is None:
            raise LookupError("that meal is no longer on the Beacon plan")
        old_date = entry.get("date")
        if old_date == new_date:
            return entry, None
        other = next((p for p in plan if p is not entry and p.get("date") == new_date
                      and p.get("meal_type") == entry.get("meal_type")), None)
        entry["date"] = new_date
        if other is not None:
            other["date"] = old_date
        await self._put(MEAL_PLAN_KEY, plan)
        return entry, other

    async def aclose(self) -> None:
        await self._http.aclose()
