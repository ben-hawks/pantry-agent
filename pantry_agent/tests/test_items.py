"""Adding items by hand and editing them."""

from datetime import date, timedelta

import httpx

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import ExtractedReceipt, NormalizedBatch, NormalizedProduct, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
INGRESS = "/api/hassio_ingress/T"


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


def pantry(svc):  # noqa: F811
    return {i.name: i for i in svc.pantry()}


async def test_add_new_item_classified_by_claude(svc):  # noqa: F811
    def normalize(store, raw_names, known):
        assert store == "manual" and raw_names == ["Farm eggs, dozen"]
        return NormalizedBatch(products=[NormalizedProduct(
            raw_name="Farm eggs, dozen", canonical_name="farm eggs", category="dairy_eggs", is_food=True,
            storage="fridge", shelf_life_days=35, opened_shelf_life_days=None, servings_per_unit=6)])
    svc.claude.normalize = normalize
    pid, name = await svc.add_item("Farm eggs, dozen", 2, store="farm stand")
    assert name == "farm eggs"
    item = pantry(svc)["farm eggs"]
    assert (item.quantity, item.storage, item.status) == (2, "fridge", "fresh")
    assert item.spoils_on == TODAY + timedelta(days=35)
    [h] = svc.db.product_purchases(pid)
    assert (h["source"], h["store"], h["raw_name"]) == ("manual", "farm stand", "Farm eggs, dozen")


async def test_typed_details_win_and_claude_outage_falls_back(svc):  # noqa: F811
    def boom(*a, **kw):
        raise RuntimeError("API down")
    svc.claude.normalize = boom
    await svc.add_item("Garden Tomatoes", 6, storage="counter")
    item = pantry(svc)["garden tomatoes"]
    assert (item.storage, item.spoils_on) == ("counter", TODAY + timedelta(days=5))  # default for the counter
    await svc.add_item("Venison", 4, storage="freezer", shelf_life_days=270)
    assert pantry(svc)["venison"].spoils_on == TODAY + timedelta(days=270)


async def test_adding_an_existing_item_counts_as_another_purchase(svc):  # noqa: F811
    r = ExtractedReceipt(is_purchase=True, store="aldi", order_id="o", purchased_at=(TODAY - timedelta(days=7)).isoformat(),
                         lines=[ReceiptLine(raw_name="Friendly Farms 2% Milk", quantity=1, unit_price=1, total_price=1,
                                            weight_lb=None)], total=1, note="")
    await svc.store_receipt("scan", r, "o")
    calls = []
    svc.claude.normalize = lambda *a: calls.append(a)
    pid, name = await svc.add_item("2% Milk", 1, purchased_at=TODAY.isoformat())
    assert name == "2% milk" and calls == []  # matched by name; no Claude call
    item = pantry(svc)["2% milk"]
    assert item.purchase_count == 2 and item.last_purchased == TODAY


async def test_edit_rename_merge_and_hide(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())  # use defaults
    a, _ = await svc.add_item("milk 2%", 1, storage="fridge")
    b, _ = await svc.add_item("2% milk", 1, storage="fridge", purchased_at=(TODAY - timedelta(days=3)).isoformat())
    svc.db.set_quantity(a, 1)
    async with panel(svc) as http:
        page = (await http.get(f"/items/{a}")).text
        assert 'value="milk 2%"' in page and "added by hand" in page and f'action="{a}"' in page
        assert 'href="../pantry"' in page and 'href="../settings"' in page  # tabs resolve from items/<id>
        # Fix the shelf life and storage.
        r = await http.post(f"/items/{b}", data={"name": "2% milk", "storage": "fridge", "shelf_life_days": "12",
                                                 "category": "dairy_eggs", "is_food": "1"},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.headers["location"] == f"{INGRESS}/items/{b}"
        assert svc.db.product(b)["shelf_life_days"] == 12
        # Rename the duplicate onto it: merged, with both purchases and the correction.
        r = await http.post(f"/items/{a}", data={"name": "2% Milk", "storage": "fridge", "shelf_life_days": "12",
                                                 "category": "dairy_eggs", "is_food": "1"})
        assert r.headers["location"] == f"/items/{b}"
    assert svc.db.product(a) is None and len(svc.db.product_purchases(b)) == 2
    assert svc.db.query("SELECT product_id FROM quantity_adjustments")[0]["product_id"] == b
    assert list(pantry(svc)) == ["2% Milk"]

    # Unticking "It's food" takes it off the pantry list and out of meal planning.
    async with panel(svc) as http:
        await http.post(f"/items/{b}", data={"name": "2% Milk", "storage": "fridge", "shelf_life_days": "12",
                                             "category": "household"})
        assert "2% Milk" not in (await http.get("/pantry")).text


async def test_undo_a_manual_add_but_not_a_receipt(svc):  # noqa: F811
    real = svc.claude.normalize
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    pid, _ = await svc.add_item("lemons", 3, storage="counter")
    svc.claude.normalize = real
    r = ExtractedReceipt(is_purchase=True, store="aldi", order_id="o", purchased_at=TODAY.isoformat(),
                         lines=[ReceiptLine(raw_name="lemons", quantity=1, unit_price=1, total_price=1, weight_lb=None)],
                         total=1, note="")
    await svc.store_receipt("scan", r, "o")
    manual, receipt = sorted(svc.db.product_purchases(pid), key=lambda h: h["source"])  # 'manual' < 'scan'
    assert not svc.db.delete_manual_purchase(receipt["item_id"])
    async with panel(svc) as http:
        page = (await http.get(f"/items/{pid}")).text
        assert page.count("/delete") == 1  # only the manual one offers Remove
        r = await http.post(f"/items/{pid}/purchases/{manual['item_id']}/delete")
        assert r.headers["location"] == f"/items/{pid}"
    assert [h["source"] for h in svc.db.product_purchases(pid)] == ["scan"]


async def test_add_item_form_and_validation(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    async with panel(svc) as http:
        page = (await http.get("/items/new")).text
        assert 'action="../items?next=pantry"' in page and "Figure it out" in page
        r = await http.post("/items?next=pantry", data={"name": "Sourdough loaf", "quantity": "1", "storage": "counter",
                                                        "shelf_life_days": "", "store": "gift",
                                                        "purchased_at": TODAY.isoformat()},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.status_code == 303 and r.headers["location"] == f"{INGRESS}/pantry"
        assert "sourdough loaf" in (await http.get("/pantry")).text
        bad = await http.post("/items?next=pantry", data={"name": "   ", "quantity": "1"})
        assert bad.status_code == 400 and "Not added" in bad.text
        assert 'href="items/new"' in (await http.get("/pantry")).text


async def test_duet_can_add_an_item(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    mcp = build_mcp(svc)
    res = await mcp.call_tool("add_pantry_item", {"name": "Farm eggs", "quantity": 12, "storage": "fridge",
                                                  "source": "farm stand"})
    assert res.structured_content["result"] == "added 12 × farm eggs"
    bad = await mcp.call_tool("add_pantry_item", {"name": "x", "storage": "garage"})
    assert "storage must be" in bad.structured_content["result"]


async def test_job_buttons_show_progress_and_failures(svc):  # noqa: F811
    import asyncio
    gate = asyncio.Event()

    async def slow(**kw):
        await gate.wait()
        raise RuntimeError("Claude is busy")
    svc.suggest_meals = slow
    async with panel(svc) as http:
        assert 'data-job="suggest"' in (await http.get("/")).text
        await http.post("/run/suggest?next=")
        await asyncio.sleep(0)  # let the job start
        page = (await http.get("/")).text
        assert 'aria-busy="true"' in page and "Thinking up meals" in page
        assert (await http.get("/api/jobs")).json()["running"] == {"suggest": "running"}
        gate.set()
        for _ in range(50):
            await asyncio.sleep(0.01)
            if not svc.jobs:
                break
        page = (await http.get("/")).text
        assert 'aria-busy="true"' not in page and "Last run failed: RuntimeError: Claude is busy" in page


async def test_pantry_cards_live_in_the_swappable_list(svc):  # noqa: F811
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())
    await svc.add_item("lemons", 3, storage="counter")
    async with panel(svc) as http:
        page = (await http.get("/pantry")).text
    assert '<div id="list">' in page and "[hidden]{display:none!important}" in page
