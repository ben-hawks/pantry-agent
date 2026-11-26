"""The weekly cart: list building, ALDI -> Walmart fallback, the Claude in Chrome prompt, reminders."""

from datetime import date, datetime, timedelta

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import ExtractedReceipt, MealIdea, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
INGRESS = "/api/hassio_ingress/T"


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


async def buy(svc, store, raw, days_ago, qty=1):  # noqa: F811
    r = ExtractedReceipt(is_purchase=True, store=store, order_id=f"{store}-{raw}-{days_ago}",
                         purchased_at=(TODAY - timedelta(days=days_ago)).isoformat(),
                         lines=[ReceiptLine(raw_name=raw, quantity=qty, unit_price=1, total_price=1, weight_lb=None)],
                         total=1, note="")
    await svc.store_receipt("scan", r, r.order_id)


async def regular_milk(svc):  # noqa: F811
    # Bought every week, last time 9 days ago: probably out.
    for ago in (30, 23, 16, 9):
        await buy(svc, "aldi", "Friendly Farms 2% Milk", ago, qty=2)


def planned(svc, missing, day=2):  # noqa: F811
    sid = svc.db.add_suggestion(MealIdea(
        name="Pizza night", meal_type="Dinner", date=(TODAY + timedelta(days=day)).isoformat(), description="x",
        ingredients=[], uses_pantry_items=[], missing_items=missing, uses_up=[], prep_minutes=30, servings=2,
        steps=["bake"]))
    svc.db.decide_suggestion(sid, "accepted", "bm_1")
    return sid


async def test_list_from_restock_and_meals_with_receipt_search_terms(svc):  # noqa: F811
    await regular_milk(svc)
    planned(svc, ["pizza sauce"])
    planned(svc, ["shredded mozzarella"], day=12)  # more than a week out: not yet
    assert await svc.refresh_shopping_list() == 2
    assert await svc.refresh_shopping_list() == 0  # no duplicates
    cart = svc.cart_list()
    milk, sauce = sorted(cart["aldi"]["to_add"], key=lambda i: i["name"])
    assert (milk["name"], milk["search_for"], milk["quantity"], milk["why"]) == \
        ("2% milk", "Friendly Farms 2% Milk", 2, "probably out")
    assert sauce["search_for"] == "pizza sauce" and sauce["why"].startswith("for Pizza night (")
    assert cart["walmart"]["to_add"] == []
    prompt = svc.cart_prompt()
    assert "Do NOT check out" in prompt and f"[item {milk['id']}] 2 × Friendly Farms 2% Milk (our name: 2% milk)" in prompt
    assert prompt.index("ALDI first") < prompt.index("Then Walmart") and "report_cart_items" in prompt


async def test_not_at_aldi_moves_to_walmart_and_is_remembered(svc):  # noqa: F811
    planned(svc, ["pizza sauce"])
    await svc.refresh_shopping_list()
    [sauce] = svc.cart_list()["aldi"]["to_add"]
    assert svc.report_cart_item(sauce["id"], "not_found") == "pizza sauce: not at ALDI, moved to the Walmart list"
    cart = svc.cart_list()
    assert cart["aldi"]["to_add"] == [] and cart["walmart"]["to_add"][0]["note"] == "not at ALDI"
    assert svc.report_cart_item(sauce["id"], "added") == "pizza sauce: in the Walmart cart"
    assert svc.cart_list()["walmart"]["in_cart"][0]["name"] == "pizza sauce"
    # Next week it goes straight to Walmart.
    assert svc.done_shopping() == 1
    svc.add_to_shopping_list("Pizza Sauce")
    assert svc.cart_list()["walmart"]["to_add"][0]["name"] == "Pizza Sauce"


async def test_done_shopping_does_not_bring_last_order_straight_back(svc):  # noqa: F811
    await regular_milk(svc)
    await svc.refresh_shopping_list()
    [milk] = svc.cart_list()["aldi"]["to_add"]
    svc.report_cart_item(milk["id"], "added")
    svc.done_shopping()
    # The pickup receipt hasn't arrived, so the pantry still thinks milk is out.
    assert await svc.refresh_shopping_list() == 0


async def test_weekly_reminder(svc):  # noqa: F811
    await regular_milk(svc)
    sat = TODAY + timedelta(days=(5 - TODAY.weekday()) % 7)
    svc.s.shopping.reminder_day = "sat"
    svc.now = lambda: datetime.combine(sat, datetime.min.time()).replace(hour=8)
    assert not await svc.cart_reminder()  # before 09:13
    svc.now = lambda: datetime.combine(sat, datetime.min.time()).replace(hour=9, minute=20)
    assert await svc.cart_reminder()
    assert not await svc.cart_reminder()  # once a week
    [(path, body)] = [c for c in svc.ha_calls if "/services/notify/" in c[0]]
    assert body["title"] == "Time to fill the grocery cart" and body["message"].startswith("1 for ALDI pickup")
    assert body["data"]["actions"][0]["uri"].startswith("/hassio/ingress/")
    assert any("grocery cart is ready" in a for a in svc.alerts()) and svc.problems() == []
    # Once everything's in the cart, Duet stops nudging.
    svc.report_cart_item(svc.cart_list()["aldi"]["to_add"][0]["id"], "added")
    assert svc.alerts() == []
    svc.now = lambda: datetime.combine(sat + timedelta(days=1), datetime.min.time()).replace(hour=10)
    assert not await svc.cart_reminder()  # wrong day


async def test_reminder_with_nothing_to_buy_stays_quiet(svc):  # noqa: F811
    sat = TODAY + timedelta(days=(5 - TODAY.weekday()) % 7)
    svc.now = lambda: datetime.combine(sat, datetime.min.time()).replace(hour=10)
    assert not await svc.cart_reminder() and svc.ha_calls == []
    svc.s.shopping.reminder_day = "off"
    assert not await svc.cart_reminder()


async def test_shop_tab(svc):  # noqa: F811
    await regular_milk(svc)
    async with panel(svc) as http:
        page = (await http.get("/shop")).text  # builds the list on view
        assert "Friendly Farms 2% Milk" in page and 'id="copyprompt"' in page and 'href="claude://claude.ai/new?q=Please%20fill' in page and 'href="https://claude.ai/new?q=' in page
        assert 'href="shop"' in page and "Not at ALDI" in page
        [milk] = svc.cart_list()["aldi"]["to_add"]
        r = await http.post(f"/shop/{milk['id']}?next=shop", data={"result": "not_found"},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.headers["location"] == f"{INGRESS}/shop"
        assert "Walmart only" in (await http.get("/shop")).text
        await http.post("/shop/items?next=shop", data={"name": "birthday candles", "quantity": "1", "store": ""})
        assert svc.cart_list()["aldi"]["to_add"][0]["name"] == "birthday candles"
        await http.post("/shop/done?next=shop")
        assert svc.db.shopping_items() == []


async def test_connector_tools(svc):  # noqa: F811
    mcp = build_mcp(svc)
    planned(svc, ["pizza sauce"])
    res = (await mcp.call_tool("get_cart_list", {})).structured_content
    [sauce] = res["aldi"]["to_add"]
    assert "pizza sauce" in res["prompt"]
    await mcp.call_tool("add_to_shopping_list", {"name": "paper towels", "store": "walmart"})
    out = (await mcp.call_tool("report_cart_items", {"results": [
        {"item_id": sauce["id"], "result": "not_found"}]})).structured_content["result"]
    assert out == ["pizza sauce: not at ALDI, moved to the Walmart list"]
    names = {i["name"] for i in svc.cart_list()["walmart"]["to_add"]}
    assert names == {"pizza sauce", "paper towels"}
    assert "cleared 2" in (await mcp.call_tool("done_shopping", {})).structured_content["result"]
