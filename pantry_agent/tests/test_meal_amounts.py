"""Meals use part of what's on hand: amounts reach Claude, and come off the pantry when made."""

from datetime import date, timedelta

from pantry_agent.inventory import pantry_summary
from pantry_agent.models import MealIdea, PantryUse

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


def no_claude(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())


def meal(day=-1, uses_up=(), uses_some=()):
    return MealIdea(name="Chicken stir-fry", meal_type="Dinner", date=(TODAY + timedelta(days=day)).isoformat(),
                    description="x", ingredients=[], uses_pantry_items=[], missing_items=[], uses_up=list(uses_up),
                    uses_some=[PantryUse(item=i, amount=a) for i, a in uses_some], prep_minutes=25, servings=3,
                    steps=["cook"])


async def test_claude_sees_amounts_with_units(svc):  # noqa: F811
    no_claude(svc)
    await svc.add_item("chicken breasts", 4, storage="fridge", unit="lb")
    await svc.add_item("eggs", 12, storage="fridge")
    await svc.add_item("lemon", 1, storage="counter")
    text = pantry_summary(svc.pantry())
    assert "chicken breasts [fresh; 4 lb on hand;" in text and "eggs [fresh; 12 on hand;" in text
    assert "lemon [fresh; counter;" in text  # single, no unit: nothing to count


async def test_making_a_meal_takes_the_amounts_off(svc):  # noqa: F811
    no_claude(svc)
    before = (TODAY - timedelta(days=3)).isoformat()  # bought before the meal
    await svc.add_item("chicken breasts", 4, unit="lb", purchased_at=before)
    await svc.add_item("eggs", 3, purchased_at=before)
    await svc.add_item("broccoli", 1, purchased_at=before)
    sid = svc.db.add_suggestion(meal(uses_up=["broccoli"],
                                     uses_some=[("chicken breasts", 1.5), ("eggs", 3), ("unicorn", 1)]))
    svc.db.decide_suggestion(sid, "accepted", "bm_1")
    [c] = svc.meals_to_confirm()
    assert {"item": "chicken breasts", "amount": 1.5} in c["uses_some"]
    msg = await svc.report_meal(sid, True, by="Ben", rating=5)
    assert msg == "noted: made; marked used: broccoli, 1.5 lb of chicken breasts (2.5 lb left), eggs"
    items = {i.name: i for i in svc.pantry()}
    assert (items["chicken breasts"].quantity, items["chicken breasts"].status) == (2.5, "fresh")
    assert items["eggs"].status == "likely_out" and items["broccoli"].status == "likely_out"


async def test_not_made_changes_nothing_and_old_ideas_load(svc):  # noqa: F811
    no_claude(svc)
    await svc.add_item("chicken breasts", 4, unit="lb")
    sid = svc.db.add_suggestion(meal(uses_some=[("chicken breasts", 2)]))
    svc.db.decide_suggestion(sid, "accepted", "bm_1")
    await svc.report_meal(sid, False, by="Ben")
    assert svc.pantry()[0].quantity == 4
    old = MealIdea.model_validate({"name": "x", "meal_type": "Dinner", "date": "2026-01-01", "description": "",
                                   "ingredients": [], "uses_pantry_items": [], "missing_items": [],
                                   "prep_minutes": 10})
    assert old.uses_some == []


async def test_followup_mentions_partial_amounts(svc):  # noqa: F811
    from datetime import datetime
    sid = svc.db.add_suggestion(meal(day=-1, uses_up=["broccoli"], uses_some=[("chicken breasts", 2)]))
    svc.db.decide_suggestion(sid, "accepted", "bm_1")
    svc.now = lambda: datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    await svc.meal_followups()
    [body] = [b for p, b in svc.ha_calls if "/services/notify/" in p]
    assert "I'll take broccoli, 2 of the chicken breasts off the pantry list." in body["message"]


async def test_meal_card_and_recipe_show_amounts(svc):  # noqa: F811
    import httpx
    from pantry_agent.web import create_app
    no_claude(svc)
    await svc.add_item("chicken breasts", 4, unit="lb")
    await svc.add_item("broccoli", 1)
    idea = meal(day=1, uses_up=["broccoli"], uses_some=[("chicken breasts", 1.5)])
    idea.uses_pantry_items = ["broccoli"]  # chicken only in uses_some: still gets a chip
    sid = svc.db.add_suggestion(idea)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/")).text
        assert 'broccoli <span class="amt">· all</span>' in page
        assert 'chicken breasts <span class="amt">· 1.5 lb</span>' in page and 'title="Uses 1.5 lb"' in page
        recipe = (await http.get(f"/recipes/{sid}")).text
        assert "Uses from the pantry" in recipe and "· 1.5 lb" in recipe


async def test_claude_suggests_a_unit_but_typed_wins(svc):  # noqa: F811
    from pantry_agent.models import NormalizedBatch, NormalizedProduct

    def normalize(store, raw, known):
        return NormalizedBatch(products=[NormalizedProduct(
            raw_name=n, canonical_name=n.lower(), category="meat_seafood", is_food=True, storage="fridge",
            shelf_life_days=3, opened_shelf_life_days=None, servings_per_unit=None,
            unit="lb" if "ground" in n.lower() else "breasts") for n in raw])
    svc.claude.normalize = normalize
    await svc.add_item("Ground beef", 2)
    await svc.add_item("Chicken breasts", 4, unit="pack")
    units = {i.name: i.unit for i in svc.pantry()}
    assert units == {"ground beef": "lb", "chicken breasts": "pack"}
    import httpx
    from pantry_agent.web import create_app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        assert 'placeholder="auto: Claude suggests one"' in (await http.get("/items/new")).text
