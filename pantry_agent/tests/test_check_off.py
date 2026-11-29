"""Receipts (and hand-added items) take what was bought off the Shop list."""

from datetime import date, timedelta

from pantry_agent.models import ExtractedReceipt, ReceiptLine

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


def receipt(store, lines, day=TODAY, order="r1"):
    return ExtractedReceipt(is_purchase=True, store=store, order_id=order, purchased_at=day.isoformat(),
                            lines=[ReceiptLine(raw_name=n, quantity=1, unit_price=1, total_price=1, weight_lb=None)
                                   for n in lines], total=1, note="")


async def test_receipt_checks_off_matching_items(svc):  # noqa: F811
    # Bought before: the list knows milk as a product and by its ALDI receipt name.
    await svc.store_receipt("scan", receipt("aldi", ["Friendly Farms 2% Milk"], TODAY - timedelta(days=10), "old"), "old")
    milk = svc.add_to_shopping_list("2% milk")
    sauce = svc.add_to_shopping_list("pizza sauce")       # matched by name once normalized
    towels = svc.add_to_shopping_list("paper towels")     # not bought
    await svc.store_receipt("scan", receipt("aldi", ["Friendly Farms 2% Milk", "Priano Pizza Sauce"]), "r1")
    # The fake Claude names "Priano Pizza Sauce" -> "priano pizza sauce": no match. Teach it like the real one would.
    assert svc.last_checked_off == ["2% milk"]
    svc.claude.normalize = lambda store, raw, known: __import__("pantry_agent.models", fromlist=["x"]).NormalizedBatch(
        products=[__import__("pantry_agent.models", fromlist=["x"]).NormalizedProduct(
            raw_name=n, canonical_name="pizza sauce", category="pantry_staple", is_food=True, storage="pantry",
            shelf_life_days=365, opened_shelf_life_days=None, servings_per_unit=None) for n in raw])
    await svc.store_receipt("scan", receipt("walmart", ["GV PIZZA SAUCE 14OZ"], order="r2"), "r2")
    assert svc.last_checked_off == ["pizza sauce"]
    rows = {r["id"]: r for r in svc.db.shopping_items(include_archived=True)}
    assert rows[milk]["status"] == "bought" and rows[milk]["archived_at"] and rows[milk]["note"].startswith("bought at ALDI")
    assert rows[sauce]["note"].startswith("bought at Walmart")
    assert [i["name"] for i in svc.cart_list()["aldi"]["to_add"]] == ["paper towels"] and rows[towels]["status"] == "needed"


async def test_old_receipts_dont_clear_a_new_list(svc):  # noqa: F811
    svc.add_to_shopping_list("friendly farms 2% milk")
    await svc.store_receipt("email:ben", receipt("aldi", ["Friendly Farms 2% Milk"], TODAY - timedelta(days=30), "o"), "o")
    assert svc.last_checked_off == [] and len(svc.cart_list()["aldi"]["to_add"]) == 1


async def test_hand_added_and_scanned_items_check_off_too(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    svc.add_to_shopping_list("bananas")
    await svc.add_item("bananas", 6, store="aldi")
    assert svc.cart_list()["aldi"]["to_add"] == []
