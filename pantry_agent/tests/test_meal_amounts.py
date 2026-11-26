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
