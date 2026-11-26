"""Meal descriptions in the panel, full recipes, and recipes in Beacon."""

from datetime import date, timedelta

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import MealIdea
from pantry_agent.service import beacon_notes
from pantry_agent.web import create_app

from .test_service import receipt, svc  # noqa: F401  (fixture)

TOMORROW = (date.today() + timedelta(days=1)).isoformat()


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


def old_idea(**kw):
    """An idea as saved by 0.4.x: no servings or steps."""
    data = dict(name="Two-cheese onion pizza", meal_type="Dinner", date=TOMORROW,
                description="Scratch pizza that uses the expiring gouda.", ingredients=["bread flour", "pizza sauce"],
                uses_pantry_items=["bread flour", "sriracha gouda cheese"], missing_items=[], prep_minutes=90)
    return MealIdea.model_validate({**data, **kw})


async def test_idea_cards_show_description_and_link_to_recipe(svc):  # noqa: F811
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "x")
    [sid] = await svc.suggest_meals()
    async with panel(svc) as http:
        page = (await http.get("/")).text
        assert "Uses mushrooms." in page and "30 min" in page and "\U0001F465 2" in page
        assert "Need to buy: egg noodles" in page and f'href="recipes/{sid}"' in page

        recipe = (await http.get(f"/recipes/{sid}")).text
        assert "<h1>Mushroom stroganoff</h1>" in recipe and "serves 2" in recipe
        assert "<span>8 oz mushrooms</span>" in recipe
        assert '<ol class="steps"><li>Boil the noodles.</li><li>Brown the mushrooms in butter, 6-8 min.</li>' in recipe
        assert "Waiting for a decision" in recipe and 'href="../"' in recipe
        assert (await http.get("/recipes/999")).status_code == 404


async def test_accepting_puts_steps_in_beacon_notes(svc):  # noqa: F811
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "x")
    [sid] = await svc.suggest_meals()
    await svc.decide(sid, True)
    [entry] = [p for p in svc.beacon_store["beacon_meal_plans"] if p["meal_type"] == "Dinner"]
    assert entry["notes"] == (
        "Uses mushrooms.\n\nNeed to buy: egg noodles\n\nRecipe (2 servings, about 30 min):\n"
        "1. Boil the noodles.\n2. Brown the mushrooms in butter, 6-8 min.\n"
        "3. Stir in sour cream and toss with the noodles.")
    [recipe] = svc.beacon_store["beacon_recipes"]["recipes"]
    assert recipe["ingredients"] == ["8 oz mushrooms", "egg noodles"]  # Beacon's "add to grocery list"
    assert svc.claude.recipes_written == ["Mushroom stroganoff"]  # written once when suggested, not again on accept


async def test_older_idea_gets_a_recipe_on_demand_and_beacon_is_refreshed(svc):  # noqa: F811
    sid = svc.db.add_suggestion(old_idea())
    async with panel(svc) as http:
        page = (await http.get(f"/recipes/{sid}")).text
        assert "Write the recipe" in page and f'action="{sid}/write"' in page
    # Accepting an old idea writes its recipe first, so Beacon gets the steps.
    await svc.decide(sid, True)
    assert svc.claude.recipes_written == ["Two-cheese onion pizza"]
    [entry] = [p for p in svc.beacon_store["beacon_meal_plans"] if p["meal_type"] == "Dinner"]
    assert "1. Prepare two-cheese onion pizza.\n2. Serve hot." in entry["notes"]
    assert "Recipe (3 servings, about 90 min):" in entry["notes"]

    # An accepted old idea from before: the panel button writes it and refreshes Beacon's notes.
    sid2 = svc.db.add_suggestion(old_idea(date=(date.today() + timedelta(days=2)).isoformat(), name="Korma"))
    svc.db.decide_suggestion(sid2, "accepted", "bm_existing")
    svc.beacon_store["beacon_meal_plans"].append(
        {"id": "bm_existing", "date": old_idea().date, "meal_type": "Lunch", "name": "Korma", "notes": "old"})
    async with panel(svc) as http:
        r = await http.post(f"/recipes/{sid2}/write", headers={"X-Ingress-Path": "/api/hassio_ingress/T"})
        assert r.status_code == 303 and r.headers["location"] == f"/api/hassio_ingress/T/recipes/{sid2}"
        page = (await http.get(f"/recipes/{sid2}")).text
        assert '<ol class="steps"><li>Prepare korma.</li>' in page and "Write the recipe" not in page
    korma = next(p for p in svc.beacon_store["beacon_meal_plans"] if p.get("id") == "bm_existing")
    assert korma["notes"].startswith("Scratch pizza") and "1. Prepare korma." in korma["notes"]
    # Written once, then reused.
    await svc.ensure_recipe(sid2)
    assert svc.claude.recipes_written == ["Two-cheese onion pizza", "Korma"]


async def test_duet_can_fetch_a_recipe(svc):  # noqa: F811
    sid = svc.db.add_suggestion(old_idea())
    res = await build_mcp(svc).call_tool("get_recipe", {"suggestion_id": sid})
    r = res.structured_content
    assert r["steps"] == ["Prepare two-cheese onion pizza.", "Serve hot."] and r["servings"] == 3
    assert (await build_mcp(svc).call_tool("get_recipe", {"suggestion_id": 999})).structured_content \
        == {"error": "unknown meal"}


def test_beacon_notes_without_steps_or_shopping():
    idea = old_idea()
    assert beacon_notes(idea) == "Scratch pizza that uses the expiring gouda."


async def test_accept_still_works_if_writing_the_recipe_fails(svc):  # noqa: F811
    def boom(**kw):
        raise RuntimeError("API down")
    svc.claude.write_recipe = boom
    sid = svc.db.add_suggestion(old_idea())
    assert await svc.decide(sid, True) == "added to Beacon"
    [entry] = [p for p in svc.beacon_store["beacon_meal_plans"] if p["meal_type"] == "Dinner"]
    assert entry["notes"] == "Scratch pizza that uses the expiring gouda."
