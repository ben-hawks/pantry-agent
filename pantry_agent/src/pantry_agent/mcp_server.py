"""Remote MCP connector for Claude (claude.ai, the Claude apps, and Claude Duet).

Claude Duet has no inbound API, but it reads the connectors on each person's
Claude account every few hours. Add this server as a custom connector on both
accounts and each Duet can see waiting meal ideas, ask its person, and record
their vote here. Pantry Agent holds the shared state, so the two Duets
coordinate through it: a meal goes on the Beacon plan once the household
approval rule is met (default: everyone says yes).
"""

from __future__ import annotations

from datetime import date, timedelta

from mcp.server.mcpserver import MCPServer

from .inventory import restock_candidates
from .service import PantryService

INSTRUCTIONS = """Pantry Agent tracks this household's groceries (from Walmart, Costco and ALDI receipts),
estimates what is still in the house, and proposes meals that use food before it spoils.

Household coordination: every member answers meal ideas separately. When you see ideas in
list_meal_ideas that your person has not voted on, ask them (one short message, with the day,
the meal, and anything that needs buying), then record their answer with vote_on_meal_idea using
their name. Do not vote on someone's behalf without asking them. Approved meals are added to the
family's Beacon calendar automatically once the household rule is met."""


def build_mcp(svc: PantryService) -> MCPServer:
    mcp = MCPServer(name="Pantry Agent", instructions=INSTRUCTIONS, version="0.1.0")

    @mcp.tool(description="Meal ideas waiting for answers, with who has voted and who hasn't.")
    def list_meal_ideas() -> list[dict]:
        out = []
        for row in svc.db.suggestions("pending"):
            _, idea = svc.db.get_suggestion(row["id"])
            votes = svc.db.votes(row["id"])
            out.append({
                "id": row["id"], "date": idea.date, "meal_type": idea.meal_type, "name": idea.name,
                "description": idea.description, "prep_minutes": idea.prep_minutes,
                "uses_from_pantry": idea.uses_pantry_items, "needs_buying": idea.missing_items,
                "votes": {p: {"approve": v, "comment": c} for p, (v, c) in votes.items()},
                "waiting_on": [m for m in svc.s.mcp.household if m not in votes],
            })
        return out

    @mcp.tool(description="Record one household member's answer to a meal idea. `person` is their "
                          "name as listed in the household; `comment` is optional (e.g. 'not pork this week').")
    async def vote_on_meal_idea(suggestion_id: int, person: str, approve: bool, comment: str = "") -> str:
        return await svc.vote(suggestion_id, person, approve, comment)

    @mcp.tool(description="What's estimated to be in the house. status: use_soon, fresh, expired, "
                          "likely_out, or all.")
    def get_pantry(status: str = "use_soon") -> list[dict]:
        today = date.today()
        return [{"name": i.name, "status": i.status, "gone_in_days": (i.gone_on - today).days,
                 "storage": i.storage, "last_bought": i.last_purchased.isoformat(), "usual_store": i.usual_store}
                for i in svc.pantry() if i.is_food and (status == "all" or i.status == status)]

    @mcp.tool(description="Regular purchases that are probably out or about to run out.")
    def get_restock_list() -> list[dict]:
        return [{"name": i.name, "usual_store": i.usual_store, "times_bought": i.purchase_count}
                for i in restock_candidates(svc.pantry())]

    @mcp.tool(description="Meals already on the Beacon calendar for the next `days` days.")
    async def get_meal_plan(days: int = 7) -> list[dict]:
        dates = {(date.today() + timedelta(days=d)).isoformat() for d in range(days)}
        return [{"date": e.get("date"), "meal_type": e.get("meal_type"), "name": e.get("name")}
                for e in await svc.beacon.meal_plan() if e.get("date") in dates]

    @mcp.tool(description="Generate new meal ideas now for open slots in the next few days.")
    async def request_meal_ideas() -> str:
        ids = await svc.run_locked("suggest", svc.suggest_meals)
        return f"created {len(ids)} idea(s)" if ids else "no open meal slots to fill"

    @mcp.tool(description="Correct the pantry estimate: kind is used_up, tossed, or still_have.")
    async def update_pantry_item(product_name: str, kind: str) -> str:
        if kind not in ("used_up", "tossed", "still_have"):
            return "kind must be used_up, tossed, or still_have"
        rows = svc.db.query("SELECT id, name FROM products WHERE lower(name) = lower(?)", (product_name,)) or \
            svc.db.query("SELECT id, name FROM products WHERE lower(name) LIKE lower(?)", (f"%{product_name}%",))
        if len(rows) != 1:
            return f"matched {len(rows)} products: {', '.join(r['name'] for r in rows[:10]) or 'none'}"
        svc.db.add_adjustment(rows[0]["id"], kind)
        await svc.publish_sensors()
        return f"{rows[0]['name']}: {kind.replace('_', ' ')}"

    return mcp
