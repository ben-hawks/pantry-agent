import json
from datetime import date, timedelta

import httpx
import pytest

from pantry_agent.config import Settings
from pantry_agent.models import (ExtractedReceipt, MealIdea, MealPlan, NormalizedBatch, NormalizedProduct,
                                 ReceiptLine)
from pantry_agent.service import PantryService

TOMORROW = (date.today() + timedelta(days=1)).isoformat()


class FakeClaude:
    def __init__(self):
        self.normalize_calls = 0
        self.meal_prompt = None

    def normalize(self, store, raw_names, known):
        self.normalize_calls += 1
        table = {
            "Friendly Farms 2% Milk": ("2% milk", "dairy_eggs", "fridge", 10),
            "Baby Bella Mushrooms": ("baby bella mushrooms", "produce", "fridge", 5),
            "Paper Towels 6pk": ("paper towels", "household", "pantry", 30),
        }
        def row(n):
            return table.get(n, (n.lower(), "other", "fridge", 7))
        return NormalizedBatch(products=[
            NormalizedProduct(raw_name=n, canonical_name=row(n)[0], category=row(n)[1],
                              is_food=row(n)[1] != "household", storage=row(n)[2],
                              shelf_life_days=row(n)[3], opened_shelf_life_days=None, servings_per_unit=None)
            for n in raw_names])

    def plan_menu(self, *, pantry, preferences, recent_meals, slots, household_notes, note="", cookbook="",
                  on_list=""):
        self.cookbook, self.on_list = cookbook, on_list
        from pantry_agent.models import MenuIdea, MenuPlan
        self.meal_prompt = pantry
        self.meal_note, self.meal_slots = note, slots
        d, mt = slots[0].split(" ")
        return MenuPlan(ideas=[MenuIdea(name="Mushroom stroganoff", meal_type=mt, date=d, description="Uses mushrooms.",
                                        ingredients=["mushrooms", "egg noodles"], uses_pantry_items=["baby bella mushrooms"],
                                        missing_items=["egg noodles"], uses_up=[], uses_some=[], prep_minutes=30)])

    def week_groceries(self, *, pantry, preferences, meals, on_list, on_sale="", instructions=""):
        from pantry_agent.models import PurchaseSuggestion, ShoppingAdvice
        self.week_args = {"meals": meals, "on_list": on_list, "on_sale": on_sale, "instructions": instructions}
        return ShoppingAdvice(suggestions=[
            PurchaseSuggestion(item="bananas", reason="you buy them most weeks", store="aldi"),
            PurchaseSuggestion(item="egg noodles", reason="dup of a meal need", store="any"),
            PurchaseSuggestion(item="paper towels", reason="running low", store="walmart")])

    def write_recipe(self, *, name, description, ingredients, prep_minutes, household_notes):
        from pantry_agent.models import Recipe
        self.recipes_written = getattr(self, "recipes_written", []) + [name]
        if name == "Mushroom stroganoff":
            return Recipe(servings=2, ingredients=["8 oz mushrooms", "egg noodles"],
                          steps=["Boil the noodles.", "Brown the mushrooms in butter, 6-8 min.",
                                 "Stir in sour cream and toss with the noodles."])
        return Recipe(servings=3, ingredients=[f"{i} (measured)" for i in ingredients],
                      steps=[f"Prepare {name.lower()}.", "Serve hot."])


def receipt(lines, order="A1"):
    return ExtractedReceipt(is_purchase=True, store="aldi", order_id=order, purchased_at=date.today().isoformat(),
                            lines=[ReceiptLine(raw_name=n, quantity=1, unit_price=1.0, total_price=1.0, weight_lb=None)
                                   for n in lines], total=3.0, note="")


@pytest.fixture
def svc(tmp_path):
    s = Settings(data_dir=tmp_path, notify_services=["mobile_app_test"], meal_types=["Dinner"], plan_days_ahead=2,
                 suggestions_per_run=1, anthropic_api_key="test")
    svc = PantryService(s)
    svc.claude = FakeClaude()

    beacon_store = {"beacon_meal_plans": [{"date": TOMORROW, "meal_type": "Lunch", "name": "Leftovers"}],
                    "beacon_recipes": None}
    ha_calls = []

    def beacon_handler(req: httpx.Request):
        key = req.url.path.rsplit("/", 1)[-1]
        if req.method == "PUT":
            beacon_store[key] = json.loads(req.content)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, content=json.dumps(beacon_store.get(key)))  # Beacon sends `null` for missing keys

    def ha_handler(req: httpx.Request):
        ha_calls.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json=[])

    svc.beacon._http = httpx.AsyncClient(base_url="http://beacon", transport=httpx.MockTransport(beacon_handler))
    svc.ha._http = httpx.AsyncClient(base_url="http://ha/api", transport=httpx.MockTransport(ha_handler))
    svc.beacon_store, svc.ha_calls = beacon_store, ha_calls
    return svc


async def test_receipt_to_beacon_meal(svc):
    n = await svc.store_receipt("scan", receipt(["Friendly Farms 2% Milk", "Baby Bella Mushrooms", "Paper Towels 6pk"]), "x")
    assert n == 3
    # Aliases are cached: the same raw names don't hit the model again.
    await svc.store_receipt("scan", receipt(["Friendly Farms 2% Milk"], order="A2"), "y")
    assert svc.claude.normalize_calls == 1

    pantry = {i.name: i for i in svc.pantry()}
    assert pantry["baby bella mushrooms"].status == "fresh"
    assert pantry["2% milk"].purchase_count == 1  # two receipts, same day -> one trip

    [sid] = await svc.suggest_meals()
    assert "paper towels" not in svc.claude.meal_prompt  # non-food stays out of meal planning
    notify = [c for c in svc.ha_calls if c[0] == "/api/services/notify/mobile_app_test"]
    assert notify and notify[0][1]["data"]["actions"][0]["action"] == f"PANTRY_ACCEPT_{sid}"

    await svc.handle_action(f"PANTRY_ACCEPT_{sid}")
    plan = svc.beacon_store["beacon_meal_plans"]
    assert {"date": TOMORROW, "meal_type": "Lunch", "name": "Leftovers"} in plan  # untouched
    [dinner] = [p for p in plan if p["meal_type"] == "Dinner"]
    assert dinner["name"] == "Mushroom stroganoff" and dinner["recipe_id"] == "br_mushroom_stroganoff"
    assert svc.beacon_store["beacon_recipes"]["recipes"][0]["ingredients"] == ["8 oz mushrooms", "egg noodles"]
    assert svc.db.get_suggestion(sid)[0]["status"] == "accepted"

    # Second accept is a no-op.
    assert await svc.decide(sid, True) == "already accepted"


async def test_partial_followup_email_does_not_clobber_full_receipt(svc):
    await svc.store_receipt("email:a", receipt(["Friendly Farms 2% Milk", "Baby Bella Mushrooms", "Paper Towels 6pk"]), "x")
    assert await svc.store_receipt("email:a", receipt(["Friendly Farms 2% Milk"]), "x") is None
    rows = svc.db.query("SELECT COUNT(*) AS n FROM purchase_items")
    assert rows[0]["n"] == 3


async def test_filled_slots_are_skipped(svc):
    svc.s.meal_types = ["Lunch"]
    svc.s.plan_days_ahead = 1
    assert await svc.suggest_meals() == []


def test_imap_host_validation():
    from pantry_agent.config import EmailAccount
    from pantry_agent.sources.imap_mail import EmailConfigError, imap_host_for

    acct = lambda host: EmailAccount(name="meg", imap_host=host, username="m@example.com", password="x")
    assert imap_host_for(acct("")) == "imap.gmail.com"
    assert imap_host_for(acct(" imaps://imap.gmail.com:993/ ")) == "imap.gmail.com"
    with pytest.raises(EmailConfigError, match="looks like an email address"):
        imap_host_for(acct("meg@gmail.com"))


async def test_one_bad_email_account_does_not_stop_the_others(svc, monkeypatch):
    from pantry_agent.config import EmailAccount
    from pantry_agent.sources import imap_mail

    svc.s.email_accounts = [EmailAccount(name="bad", imap_host="nope.invalid", username="a", password="x"),
                            EmailAccount(name="good", imap_host="imap.gmail.com", username="b", password="y")]
    asked = []

    def fake_fetch(account, since):
        asked.append(account.name)
        if account.name == "bad":
            raise imap_mail.EmailConfigError("cannot reach IMAP server 'nope.invalid'")
        return []

    monkeypatch.setattr(imap_mail, "fetch_order_emails", fake_fetch)
    assert await svc.ingest_email() == 0
    assert asked == ["bad", "good"]
    assert svc.db.get_state("email_since:good") and not svc.db.get_state("email_since:bad")


def test_household_option_formats():
    from pantry_agent.config import McpOptions

    # 0.1.x-style plain names keep working; "name:HA user" names the HA account.
    o = McpOptions(household=["Ben", "Meg: Megan Smith"])
    assert [(p.name, p.ha_user) for p in o.household] == [("Ben", ""), ("Meg", "Megan Smith")]
    assert o.names == ["Ben", "Meg"]
