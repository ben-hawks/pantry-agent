"""The Costco list: in-store trips for bulk and household items."""

from datetime import date, timedelta

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import ExtractedReceipt, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


async def buy(svc, store, raw, days_ago):  # noqa: F811
    r = ExtractedReceipt(is_purchase=True, store=store, order_id=f"{store}-{raw}-{days_ago}",
                         purchased_at=(TODAY - timedelta(days=days_ago)).isoformat(),
                         lines=[ReceiptLine(raw_name=raw, quantity=1, unit_price=20, total_price=20, weight_lb=None)],
                         total=20, note="")
    await svc.store_receipt("costco_api" if store == "costco" else "scan", r, r.order_id)


async def test_costco_buys_go_on_the_costco_list_not_the_cart(svc):  # noqa: F811
    for ago in (60, 45, 30, 15):
        await buy(svc, "costco", "Paper Towels 6pk", ago)
    await svc.refresh_shopping_list()
    cart = svc.cart_list()
    [towels] = cart["costco"]["to_add"]
    assert towels["name"] == "paper towels" and "Costco" not in (towels["why"] or "")
    assert cart["aldi"]["to_add"] == [] and "paper towels" not in svc.cart_prompt()
    assert svc.report_cart_item(towels["id"], "added") == "paper towels: got it at Costco"


async def test_moving_an_item_is_remembered(svc):  # noqa: F811
    item = svc.add_to_shopping_list("olive oil")
    assert svc.cart_list()["aldi"]["to_add"][0]["name"] == "olive oil"
    assert svc.move_shopping_item(item, "costco") == "olive oil: moved to the Costco list"
    assert svc.cart_list()["costco"]["to_add"][0]["name"] == "olive oil"
    assert svc.move_shopping_item(item, "target").startswith("store must be")
    svc.done_shopping()
    svc.add_to_shopping_list("Olive Oil")
    assert svc.cart_list()["costco"]["to_add"][0]["name"] == "Olive Oil"  # next time too


async def test_costco_doesnt_nudge_the_online_cart(svc):  # noqa: F811
    from datetime import datetime
    svc.add_to_shopping_list("dog food", store="costco")
    svc.db.set_state("cart_reminder_sent_at", datetime.now().isoformat(timespec="seconds"))
    assert svc.cart_nudge() is None


async def test_shop_tab_and_duet(svc):  # noqa: F811
    item = svc.add_to_shopping_list("rotisserie chicken", store="costco")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/shop")).text
        assert "Costco" in page and "in store" in page and "Got it" in page and "Not there" in page
        assert f'action="shop/{item}/move?next=shop"' in page and 'value="walmart"' in page
        await http.post(f"/shop/{item}/move?next=shop", data={"store": "walmart"})
    assert svc.cart_list()["walmart"]["to_add"][0]["name"] == "rotisserie chicken"
    mcp = build_mcp(svc)
    res = (await mcp.call_tool("move_list_item", {"item_id": item, "store": "costco"})).structured_content
    assert res["result"] == "rotisserie chicken: moved to the Costco list"
    await mcp.call_tool("add_to_shopping_list", {"name": "laundry detergent", "store": "costco"})
    got = (await mcp.call_tool("get_costco_list", {})).structured_content
    assert {i["name"] for i in got["to_get"]} == {"rotisserie chicken", "laundry detergent"}
