from pantry_agent.integrations.beacon import merge_meal_plan, recipe_id_for, upsert_recipe


def test_merge_replaces_only_its_slot_and_keeps_unknown_fields():
    plan = [
        {"date": "2026-11-26", "meal_type": "Dinner", "name": "Tacos", "custom": 1},
        {"date": "2026-11-26", "meal_type": "Lunch", "name": "Soup"},
        {"date": "2026-11-27", "meal_type": "Dinner", "name": "Pizza", "anylist": True},
    ]
    out = merge_meal_plan(plan, [{"date": "2026-11-26", "meal_type": "Dinner", "name": "Curry", "notes": None}])
    assert {"date": "2026-11-26", "meal_type": "Dinner", "name": "Curry"} in out
    assert {"date": "2026-11-27", "meal_type": "Dinner", "name": "Pizza", "anylist": True} in out
    assert len(out) == 3


def test_empty_name_clears_slot():
    plan = [{"date": "2026-11-26", "meal_type": "Dinner", "name": "Tacos"}]
    assert merge_meal_plan(plan, [{"date": "2026-11-26", "meal_type": "Dinner", "name": ""}]) == []


def test_recipe_store_shapes():
    r = {"id": recipe_id_for("Sheet-Pan Fajitas!"), "name": "Sheet-Pan Fajitas!", "ingredients": ["peppers"]}
    assert r["id"] == "br_sheet_pan_fajitas"
    assert upsert_recipe(None, r) == {"schema_version": 1, "recipes": [r]}
    store = {"schema_version": 1, "recipes": [{"id": r["id"], "name": "old"}, {"id": "br_x", "name": "x"}]}
    assert upsert_recipe(store, r)["recipes"] == [{"id": "br_x", "name": "x"}, r]
