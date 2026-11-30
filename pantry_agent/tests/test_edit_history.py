"""Fixing the past: receipt lines, store/date, deleting receipts, undoing corrections."""

from datetime import date, timedelta

import httpx

from pantry_agent.models import ExtractedReceipt, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
INGRESS = "/api/hassio_ingress/T"


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


async def a_receipt(svc, lines=("Friendly Farms 2% Milk", "Baby Bella Mushrooms"), store="aldi", order="A1",
                    day=TODAY - timedelta(days=2)):  # noqa: F811
    r = ExtractedReceipt(is_purchase=True, store=store, order_id=order, purchased_at=day.isoformat(),
                         lines=[ReceiptLine(raw_name=n, quantity=1, unit_price=2, total_price=2, weight_lb=None)
                                for n in lines], total=4, note="")
    await svc.store_receipt("scan", r, order)
    return svc.db.query("SELECT id FROM receipts WHERE external_id = ?", (order,))[0]["id"]


async def test_fix_a_line_and_it_is_learned(svc):  # noqa: F811
    rid = await a_receipt(svc)
    lines = svc.db.receipt_lines(rid)
    milk = next(ln for ln in lines if ln["raw_name"] == "Friendly Farms 2% Milk")
    async with panel(svc) as http:
        page = (await http.get("/history")).text
        assert f'href="receipts/{rid}"' in page
        page = (await http.get(f"/receipts/{rid}")).text
        assert 'value="2% milk"' in page and f'action="{rid}/lines/{milk["id"]}"' in page and 'href="../history"' in page
        r = await http.post(f"/receipts/{rid}/lines/{milk['id']}", data={"product": "whole milk", "quantity": "2"},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.headers["location"] == f"{INGRESS}/receipts/{rid}"
    items = {i.name: i.quantity for i in svc.pantry()}
    assert items.get("whole milk") == 2 and "2% milk" not in items
    # Next ALDI receipt with that name maps straight to whole milk, no Claude call.
    svc.claude.normalize_calls = 0
    await a_receipt(svc, lines=("Friendly Farms 2% Milk",), order="A2", day=TODAY)
    new = svc.db.query("SELECT id FROM receipts WHERE external_id = 'A2'")[0]["id"]
    assert svc.claude.normalize_calls == 0 and svc.db.receipt_lines(new)[0]["product"] == "whole milk"


async def test_store_date_remove_and_delete(svc):  # noqa: F811
    rid = await a_receipt(svc)
    async with panel(svc) as http:
        await http.post(f"/receipts/{rid}", data={"store": "walmart", "purchased_at": (TODAY - timedelta(days=5)).isoformat()})
        r = svc.db.receipt(rid)
        assert (r["store"], r["purchased_at"]) == ("walmart", (TODAY - timedelta(days=5)).isoformat())
        bad = await http.post(f"/receipts/{rid}", data={"store": "target", "purchased_at": TODAY.isoformat()})
        assert "err=store%20must%20be" in bad.headers["location"]
        bad = await http.post(f"/receipts/{rid}/lines/{svc.db.receipt_lines(rid)[0]['id']}", data={"quantity": "0"})
        assert "quantity%20must%20be" in bad.headers["location"]
        mush = next(ln for ln in svc.db.receipt_lines(rid) if ln["raw_name"] == "Baby Bella Mushrooms")
        await http.post(f"/receipts/{rid}/lines/{mush['id']}/delete")
        assert "baby bella mushrooms" not in {i.name for i in svc.pantry()}
        r = await http.post(f"/receipts/{rid}/delete")
        assert r.headers["location"] == "/history"
    assert svc.db.receipt(rid) is None and svc.pantry() == []


async def test_undo_a_correction(svc):  # noqa: F811
    await a_receipt(svc, lines=("Friendly Farms 2% Milk",), day=TODAY)
    pid = svc.db.product_by_exact_name("2% milk")["id"]
    svc.db.add_adjustment(pid, "used_up", note="oops")
    svc.db.set_quantity(pid, 0.5, note="panel")
    async with panel(svc) as http:
        page = (await http.get(f"/items/{pid}")).text
        assert "Corrections" in page and "Marked used up" in page and "Set to 0.5 left" in page
        assert 'href="../receipts/' in page
        [used] = [c for c in svc.db.product_corrections(pid) if c["kind"] == "used_up"]
        r = await http.post(f"/items/{pid}/corrections/adjustments/{used['id']}/delete")
        assert r.headers["location"] == f"/items/{pid}"
        await http.post(f"/items/{pid}/corrections/sqlite_master/1/delete")  # nonsense table: ignored
    assert [c["kind"] for c in svc.db.product_corrections(pid)] == ["set_qty"]
