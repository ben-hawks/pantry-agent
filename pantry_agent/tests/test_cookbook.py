"""The household cookbook: saving recipes (Duet or panel), planning them, and reusing them in ideas."""

from datetime import date, timedelta

import httpx
import pytest

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import PantryUse, RecipeFit
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
DAY = (TODAY + timedelta(days=3)).isoformat()
INGRESS = "/api/hassio_ingress/T"
LASAGNA = dict(name="Grandma's lasagna", ingredients=["1 lb ground beef", "1 jar marinara", "12 lasagna noodles",
                                                      "16 oz ricotta"],
               steps=["Brown the beef, 8 min.", "Layer noodles, sauce, beef and ricotta.", "Bake at 375F for 45 min."],
               servings=6, prep_minutes=75, meal_type="Dinner")


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


def fits(svc):  # noqa: F811
    def fit_recipe(*, pantry, name, ingredients):
        svc.claude.fit_args = (pantry, name, ingredients)
        return RecipeFit(uses_pantry_items=["ground beef"], missing_items=["ricotta", "lasagna noodles"],
                         uses_up=[], uses_some=[PantryUse(item="ground beef", amount=1)])
    svc.claude.fit_recipe = fit_recipe


async def test_duet_saves_finds_and_plans_a_recipe(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    await svc.add_item("ground beef", 3, unit="lb", purchased_at=(TODAY - timedelta(days=1)).isoformat())
    fits(svc)
    mcp = build_mcp(svc)
    call = lambda t, a: mcp.call_tool(t, a)  # noqa: E731
    out = (await call("save_recipe", LASAGNA)).structured_content["result"]
    assert out == "saved Grandma's lasagna to the cookbook"
    assert svc.beacon_store["beacon_recipes"]["recipes"][-1]["ingredients"][0] == "1 lb ground beef"  # Beacon's box
    found = (await call("find_recipes", {"search": "ricotta"})).structured_content["result"]
    assert [r["name"] for r in found] == ["Grandma's lasagna"]
    full = (await call("get_cookbook_recipe", {"name": "grandma's lasagna"})).structured_content
    assert full["steps"][-1] == "Bake at 375F for 45 min." and full["source"] == "Claude via Claude"

    msg = (await call("plan_recipe", {"name": "lasagna", "date": DAY})).structured_content["result"]
    assert msg.startswith("Grandma's lasagna is on the plan for dinner ") and "ricotta, lasagna noodles" in msg
    assert "ground beef [fresh; 3 lb on hand;" in svc.claude.fit_args[0]
    [entry] = [p for p in svc.beacon_store["beacon_meal_plans"] if p["name"] == "Grandma's lasagna"]
    assert entry["date"] == DAY and "Bake at 375F" in entry["notes"]
    assert {i["name"] for i in svc.cart_list()["aldi"]["to_add"]} == {"ricotta", "lasagna noodles"}
    # Same slot again: refused rather than overwriting the planned meal.
    again = (await call("plan_recipe", {"name": "lasagna", "date": DAY})).structured_content["result"]
    assert again.startswith("not planned: Dinner on") and "already has Grandma's lasagna" in again

    # Made it: the pound of beef comes off.
    [sid] = [r["id"] for r in svc.db.suggestions("accepted") if r["name"] == "Grandma's lasagna"]
    assert "1 lb of ground beef (2 lb left)" in await svc.report_meal(sid, True, by="Ben", rating=5)


async def test_validation(svc):  # noqa: F811
    with pytest.raises(ValueError, match="needs a name"):
        await svc.save_recipe(name=" ", ingredients=["x"], steps=[])
    with pytest.raises(ValueError, match="at least one ingredient"):
        await svc.save_recipe(name="Air", ingredients=["  "], steps=[])
    rid = await svc.save_recipe(**LASAGNA)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        await svc.plan_recipe(rid, "Friday", "Dinner")
    with pytest.raises(ValueError, match="meal_type"):
        await svc.plan_recipe(rid, DAY, "Brunch")
    # Saving again under the same name replaces it.
    assert await svc.save_recipe(**{**LASAGNA, "servings": 8}) == rid and svc.db.cookbook_recipe(rid)["servings"] == 8


async def test_panel_cookbook(svc):  # noqa: F811
    fits(svc)
    async with panel(svc) as http:
        assert 'href="cookbook"' in (await http.get("/")).text
        assert "No recipes yet" in (await http.get("/cookbook")).text
        form = (await http.get("/cookbook/new")).text
        assert 'action="../cookbook"' in form and 'name="ingredients"' in form
        r = await http.post("/cookbook", data={"name": "Taco night", "description": "Fridays",
                                               "ingredients": "- 1 lb ground beef\n2. 8 tortillas\n\n", "steps": "1) Brown beef\nWarm tortillas",
                                               "servings": "4", "prep_minutes": "25", "meal_type": "Dinner"},
                            headers={"X-Ingress-Path": INGRESS})
        rid = svc.db.cookbook_recipe(name="Taco night")["id"]
        assert r.headers["location"] == f"{INGRESS}/cookbook/{rid}"
        assert svc.db.cookbook_recipe(rid)["ingredients"] == ["1 lb ground beef", "8 tortillas"]  # bullets stripped
        assert svc.db.cookbook_recipe(rid)["steps"] == ["Brown beef", "Warm tortillas"]
        page = (await http.get(f"/cookbook/{rid}")).text
        assert f'action="{rid}/plan"' in page and 'href="../cookbook"' in page and 'href="../pantry"' in page
        edit = (await http.get(f"/cookbook/{rid}/edit")).text
        assert f'action="../{rid}"' in edit and 'value="Taco night"' in edit
        bad = await http.post("/cookbook", data={"name": "Nothing", "ingredients": "  "})
        assert bad.status_code == 400 and "Not saved" in bad.text
        assert "Taco night" in (await http.get("/cookbook?q=tortilla")).text
        assert "Taco night" not in (await http.get("/cookbook?q=lasagna")).text

        r = await http.post(f"/cookbook/{rid}/plan", data={"date": DAY, "meal_type": "Dinner"})
        assert r.headers["location"] == "/"
        r = await http.post(f"/cookbook/{rid}/plan", data={"date": DAY, "meal_type": "Dinner"})
        assert r.headers["location"].startswith(f"/cookbook/{rid}?err=Not%20planned")
        assert "already has Taco night" in (await http.get(r.headers["location"])).text

        # Rename in the edit form: the recipe moves, no duplicate left behind.
        await http.post(f"/cookbook/{rid}", data={"name": "Taco Tuesday", "ingredients": "8 tortillas", "steps": ""})
        assert [x["name"] for x in svc.db.cookbook()] == ["Taco Tuesday"]
        await http.post(f"/cookbook/{svc.db.cookbook()[0]['id']}/delete")
        assert svc.db.cookbook() == []


async def test_save_a_suggested_meal_and_reuse_it(svc):  # noqa: F811
    [sid] = await svc.suggest_meals()
    async with panel(svc) as http:
        assert f'action="{sid}/save"' in (await http.get(f"/recipes/{sid}")).text
        r = await http.post(f"/recipes/{sid}/save")
    saved = svc.db.cookbook_recipe(name="Mushroom stroganoff")
    assert r.headers["location"] == f"/cookbook/{saved['id']}" and saved["steps"][0] == "Boil the noodles."
    # Next time it's planned, the menu sees the cookbook and its recipe is used as saved (no rewrite).
    svc.db.save_cookbook_recipe(**{**{k: saved[k] for k in ("name", "description", "servings", "prep_minutes",
                                                            "meal_type", "source")},
                                   "ingredients": saved["ingredients"], "steps": ["Our way: step 1", "step 2"]})
    svc.db.decide_suggestion(sid, "rejected")
    svc.claude.recipes_written = []
    await svc.suggest_meals()
    assert "Mushroom stroganoff (Dinner):" in svc.claude.cookbook
    [new] = [r for r in svc.db.suggestions("pending")]
    assert svc.db.get_suggestion(new["id"])[1].steps == ["Our way: step 1", "step 2"]
    assert svc.claude.recipes_written == []
