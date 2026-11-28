"""Upcoming meals set food aside, so new ideas don't count on it twice."""

from datetime import date, timedelta

from pantry_agent.models import MealIdea, PantryUse, RecipeFit

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


def d(n):
    return (TODAY + timedelta(days=n)).isoformat()


def meal(name, day, uses_up=(), uses_some=()):
    return MealIdea(name=name, meal_type="Dinner", date=day, description="x", ingredients=[], uses_pantry_items=[],
                    missing_items=[], uses_up=list(uses_up), uses_some=[PantryUse(item=i, amount=a) for i, a in uses_some],
                    prep_minutes=30, servings=3, steps=["cook"])


async def stock(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    before = d(-1)
    await svc.add_item("ground beef", 3, unit="lb", purchased_at=before)
    await svc.add_item("eggs", 12, purchased_at=before)
    await svc.add_item("broccoli", 1, purchased_at=before)
    await svc.add_item("rice", 1, storage="pantry", purchased_at=before)


async def test_planned_meals_and_ideas_set_food_aside(svc):  # noqa: F811
    await stock(svc)
    tacos = svc.db.add_suggestion(meal("Taco night", d(2), uses_some=[("ground beef", 2)]))
    await svc.decide(tacos, True)
    svc.db.add_suggestion(meal("Frittata", d(3), uses_up=["broccoli"], uses_some=[("eggs", 6), ("Ground Beef", 0.5)]))
    text = svc.pantry_for_planning()
    day = lambda n: (TODAY + timedelta(days=n)).strftime("%a")  # noqa: E731
    assert (f"ground beef [fresh; 3 lb on hand; 2.5 lb set aside for Taco night ({day(2)}), "
            f"Frittata ({day(3)}, idea); 0.5 lb free;") in text
    assert f"eggs [fresh; 12 on hand; 6 set aside for Frittata ({day(3)}, idea); 6 free;" in text
    assert f"broccoli [fresh; all set aside for Frittata ({day(3)}, idea); none free;" in text
    assert "rice [fresh; pantry;" in text  # nothing planned for it


async def test_suggestions_and_recipe_checks_see_it(svc):  # noqa: F811
    await stock(svc)
    tacos = svc.db.add_suggestion(meal("Taco night", d(2), uses_some=[("ground beef", 3)]))
    await svc.decide(tacos, True)
    await svc.suggest_meals()
    assert "ground beef [fresh; 3 lb on hand; 3 lb set aside for Taco night" in svc.claude.meal_prompt
    assert "none free" in svc.claude.meal_prompt
    seen = {}
    svc.claude.fit_recipe = lambda **kw: seen.update(kw) or RecipeFit(uses_pantry_items=[], missing_items=[],
                                                                       uses_up=[], uses_some=[])
    rid = await svc.save_recipe(name="Meatballs", ingredients=["1 lb ground beef"], steps=["Roll."])
    await svc.plan_recipe(rid, d(4), "Dinner")
    assert "3 lb set aside for Taco night" in seen["pantry"]


async def test_made_past_and_dropped_meals_hold_nothing(svc):  # noqa: F811
    await stock(svc)
    made = svc.db.add_suggestion(meal("Yesterday's tacos", d(-1), uses_some=[("ground beef", 1)]))
    await svc.decide(made, True)
    later = svc.db.add_suggestion(meal("Burgers", d(1), uses_some=[("ground beef", 1)]))
    await svc.decide(later, True)
    await svc.report_meal(later, True, by="Ben")  # made early: its beef already came off
    skipped = svc.db.add_suggestion(meal("Meatloaf", d(5), uses_some=[("ground beef", 2)]))
    await svc.skip_idea(skipped)
    assert svc.reservations() == {}
    assert "set aside" not in svc.pantry_for_planning()


async def test_duet_sees_what_is_set_aside(svc):  # noqa: F811
    from pantry_agent.mcp_server import build_mcp
    await stock(svc)
    tacos = svc.db.add_suggestion(meal("Taco night", d(2), uses_some=[("ground beef", 2)]))
    await svc.decide(tacos, True)
    res = (await build_mcp(svc).call_tool("get_pantry", {"status": "all", "search": "beef"})).structured_content
    [beef] = res["result"]
    assert beef["set_aside"] == [{"meal": "Taco night", "date": d(2), "amount": 2, "planned": True}]
