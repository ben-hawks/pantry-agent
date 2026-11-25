from datetime import date, timedelta

from pantry_agent.inventory import Adjustment, Purchase, days_per_unit, estimate, restock_candidates

TODAY = date(2026, 11, 25)


def buy(pid, name, days_ago, qty=1, shelf=7, store="walmart"):
    return Purchase(pid, name, TODAY - timedelta(days=days_ago), qty, shelf, store=store)


def test_spoilage_only_when_no_history():
    [item] = estimate([buy(1, "broccoli", 2, shelf=5)], today=TODAY)
    assert item.runs_out_on is None
    assert item.spoils_on == TODAY + timedelta(days=3)
    assert item.status == "use_soon"


def test_expired_produce():
    [item] = estimate([buy(1, "spinach", 10, shelf=5)], today=TODAY)
    assert item.status == "expired"


def test_consumption_rate_from_repeat_purchases():
    # Milk every 7 days, one gallon each: ~7 days per gallon.
    ps = [buy(2, "2% milk", d, shelf=14) for d in (21, 14, 7)]
    assert days_per_unit(ps) == 7
    [item] = estimate(ps, today=TODAY)
    assert item.runs_out_on == TODAY  # bought 7 days ago, lasts 7 days
    assert item.status == "likely_out"
    assert restock_candidates([item], today=TODAY) == [item]


def test_bigger_purchase_lasts_longer():
    # Weekly gallons establish 7 days/gallon; then 2 gallons bought yesterday.
    ps = [buy(2, "2% milk", 22), buy(2, "2% milk", 15), buy(2, "2% milk", 8), buy(2, "2% milk", 1, qty=2, shelf=14)]
    [item] = estimate(ps, today=TODAY)
    assert item.days_per_unit == 7
    assert item.runs_out_on == TODAY + timedelta(days=13)
    assert item.status == "fresh"


def test_used_up_closes_lot_and_still_have_extends():
    ps = [buy(3, "eggs", 30, shelf=35), buy(3, "eggs", 20, shelf=35), buy(3, "eggs", 10, shelf=35)]
    [item] = estimate(ps, [Adjustment(3, TODAY - timedelta(days=1), "used_up")], today=TODAY)
    assert item.status == "likely_out"
    [item] = estimate(ps, [Adjustment(3, TODAY, "still_have")], today=TODAY)
    assert item.status != "likely_out"


def test_old_corrections_ignored_after_new_purchase():
    ps = [buy(4, "rice", 40, shelf=365), buy(4, "rice", 2, shelf=365)]
    [item] = estimate(ps, [Adjustment(4, TODAY - timedelta(days=10), "used_up")], today=TODAY)
    assert item.status == "fresh"


def test_long_gone_items_dropped():
    assert estimate([buy(5, "cilantro", 300, shelf=7)], today=TODAY) == []


def test_usual_store():
    ps = [buy(6, "paper towels", 60, shelf=60, store="costco"), buy(6, "paper towels", 30, shelf=60, store="costco"),
          buy(6, "paper towels", 5, shelf=60, store="walmart")]
    [item] = estimate(ps, today=TODAY)
    assert item.usual_store == "costco"
