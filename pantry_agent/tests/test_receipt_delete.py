"""Deleting a wrong receipt: the pantry and Shop list follow, and imports don't bring it back."""

from datetime import date

import httpx

from pantry_agent.models import ExtractedReceipt, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()


def receipt(order="C1", store="costco", lines=("Paper Towels 6pk",)):
    return ExtractedReceipt(is_purchase=True, store=store, order_id=order, purchased_at=TODAY.isoformat(),
                            lines=[ReceiptLine(raw_name=n, quantity=1, unit_price=20, total_price=20, weight_lb=None)
                                   for n in lines], total=20, note="")


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


async def test_delete_restores_list_and_blocks_reimport(svc):  # noqa: F811
    svc.add_to_shopping_list("paper towels")
    await svc.store_receipt("costco_api", receipt(), "C1")
    rid = svc.last_receipt_id
    assert svc.last_checked_off == ["paper towels"] and svc.cart_list()["aldi"]["to_add"] == []
    assert "paper towels" in {i.name for i in svc.pantry()}
    async with panel(svc) as http:
        r = await http.post(f"/receipts/{rid}/delete")
        assert r.headers["location"] == "/history"
    assert svc.db.receipt(rid) is None and "paper towels" not in {i.name for i in svc.pantry()}
    assert [i["name"] for i in svc.cart_list()["aldi"]["to_add"]] == ["paper towels"]  # back on the list
    # The next Costco import sees the same order again: skipped.
    assert await svc.store_receipt("costco_api", receipt(), "C1") is None
    assert svc.db.query("SELECT COUNT(*) AS n FROM receipts")[0]["n"] == 0


async def test_a_deleted_scan_can_be_scanned_again(svc):  # noqa: F811
    await svc.store_receipt("scan", receipt("S1", "aldi", ("Friendly Farms 2% Milk",)), "S1")
    svc.db.delete_receipt(svc.last_receipt_id)
    assert await svc.store_receipt("scan", receipt("S1", "aldi", ("Friendly Farms 2% Milk",)), "S1") == 1


async def test_scanner_results_link_to_fix_and_delete(svc, tmp_path):  # noqa: F811
    from pantry_agent.sources import receipt_scan
    svc.s.receipts_dir = str(tmp_path / "r")
    svc.claude.extract_receipt_files = lambda parts, store_hint=None: receipt("S9", "aldi", ("Friendly Farms 2% Milk",))
    receipt_scan.save_group(tmp_path / "r", [("a.jpg", b"\xff\xd8not really")], "aldi")
    await svc.ingest_scans()
    rid = svc.scan_results()[0]["receipt_id"]
    async with panel(svc) as http:
        page = (await http.get("/receipts/scan")).text
        assert f'href="{rid}">Fix it</a>' in page and f'action="{rid}/delete?next=scan"' in page
        assert 'name="mode" value="one" checked' in page and "Several receipts" in page and 'id="guide"' in page
        r = await http.post(f"/receipts/{rid}/delete?next=scan")
        assert r.headers["location"] == "/receipts/scan"
        assert "Fix it" not in (await http.get("/receipts/scan")).text  # gone: no dead links
