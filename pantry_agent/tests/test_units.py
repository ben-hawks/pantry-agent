"""Optional units per item (4 breasts vs 4 lb), and typing a quantity on the edit page."""

from datetime import date, timedelta

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import ExtractedReceipt, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
INGRESS = "/api/hassio_ingress/T"


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


def no_claude(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())


async def test_units_shown_everywhere(svc):  # noqa: F811
    no_claude(svc)
    pid, _ = await svc.add_item("chicken breasts", 4, storage="fridge", unit="lb")
    [item] = svc.pantry()
    assert (item.quantity, item.unit) == (4, "lb")
    async with panel(svc) as http:
        assert "<b>4 lb</b>" in (await http.get("/pantry")).text
        page = (await http.get(f"/items/{pid}")).text
        assert 'name="unit"' in page and 'value="lb"' in page and "On hand:</b> 4 lb" in page
    svc.add_to_shopping_list("chicken breasts", 2)
    [row] = svc.cart_list()["aldi"]["to_add"]
    assert row["unit"] == "lb" and "2 lb × chicken breasts" in svc.cart_prompt()


async def test_weighed_receipt_lines_count_pounds(svc):  # noqa: F811
    r = ExtractedReceipt(is_purchase=True, store="walmart", order_id="w1", purchased_at=TODAY.isoformat(),
                         lines=[ReceiptLine(raw_name="Chicken Breast Family Pack", quantity=1, unit_price=11.2,
                                            total_price=11.2, weight_lb=3.2)], total=11.2, note="")
    await svc.store_receipt("scan", r, "w1")
    [item] = svc.pantry()
    assert item.quantity == 1  # no unit: one pack
    await svc.edit_item(item.product_id, unit="lb")
    [item] = svc.pantry()
    assert (item.quantity, item.unit) == (3.2, "lb")
    await svc.edit_item(item.product_id, unit="")  # cleared: back to packs
    assert svc.pantry()[0].quantity == 1 and svc.pantry()[0].unit == ""


async def test_edit_form_sets_and_clears_unit_and_merge_keeps_it(svc):  # noqa: F811
    no_claude(svc)
    a, _ = await svc.add_item("chicken thighs", 6, unit="thighs")
    b, _ = await svc.add_item("thighs", 1)
    async with panel(svc) as http:
        await http.post(f"/items/{b}", data={"name": "chicken thighs", "storage": "fridge", "shelf_life_days": "3",
                                             "category": "meat_seafood", "is_food": "1", "unit": ""})
    assert svc.db.product(a)["unit"] == "thighs"  # merged into a, which keeps its unit
    async with panel(svc) as http:
        await http.post(f"/items/{a}", data={"name": "chicken thighs", "storage": "fridge", "shelf_life_days": "3",
                                             "category": "meat_seafood", "is_food": "1", "unit": "  "})
    assert svc.db.product(a)["unit"] is None


async def test_typed_quantity_on_edit_page(svc):  # noqa: F811
    no_claude(svc)
    pid, _ = await svc.add_item("ground beef", 3, unit="lb")
    async with panel(svc) as http:
        page = (await http.get(f"/items/{pid}")).text
        assert f'action="../products/{pid}/quantity?stay=1"' in page and 'type="number"' in page
        r = await http.post(f"/products/{pid}/quantity?stay=1", data={"quantity": "1.5"},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.headers["location"] == f"{INGRESS}/items/{pid}"
        r = await http.post(f"/products/{pid}/quantity?next=pantry", data={"quantity": "1"})
        assert r.headers["location"] == "/pantry"  # pantry card buttons still go back to the list
    assert svc.pantry()[0].quantity == 1


async def test_duet_units(svc):  # noqa: F811
    no_claude(svc)
    mcp = build_mcp(svc)
    res = (await mcp.call_tool("add_pantry_item", {"name": "salmon fillets", "quantity": 4, "unit": "fillets",
                                                   "storage": "freezer"})).structured_content["result"]
    assert res == "added 4 fillets × salmon fillets"
    [p] = (await mcp.call_tool("get_pantry", {"status": "all"})).structured_content["result"]
    assert (p["on_hand"], p["unit"]) == (4, "fillets")
    out = (await mcp.call_tool("edit_pantry_item", {"product_name": "salmon", "unit": "lb"})).structured_content
    assert out["unit"] == "lb"
