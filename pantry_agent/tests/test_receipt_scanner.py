"""Receipt scanner: several photos as one long receipt, multiple files, picking the store, results."""

import io
import json
from datetime import date

import httpx
from PIL import Image

from pantry_agent.models import ExtractedReceipt, ReceiptLine
from pantry_agent.sources import receipt_scan
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
INGRESS = "/api/hassio_ingress/T"


def jpeg(w=400, h=600, color="white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG")
    return buf.getvalue()


def reader(svc, lines=("Friendly Farms 2% Milk",), store="other"):  # noqa: F811
    calls = []

    def extract(parts, store_hint=None):
        calls.append((len(parts), [m for _, m in parts], store_hint))
        return ExtractedReceipt(is_purchase=True, store=store, order_id=None, purchased_at=TODAY.isoformat(),
                                lines=[ReceiptLine(raw_name=n, quantity=1, unit_price=1, total_price=1, weight_lb=None)
                                       for n in lines], total=1, note="")
    svc.claude.extract_receipt_files = extract
    return calls


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


def test_prepare_shrinks_big_photos():
    big = jpeg(4000, 6000)
    data, media = receipt_scan.prepare(big, "image/jpeg")
    assert media == "image/jpeg" and max(Image.open(io.BytesIO(data)).size) == receipt_scan.MAX_EDGE
    small = jpeg()
    assert receipt_scan.prepare(small, "image/jpeg") == (small, "image/jpeg")
    assert receipt_scan.prepare(b"%PDF-1.4", "application/pdf") == (b"%PDF-1.4", "application/pdf")


async def test_long_receipt_in_sections_is_one_receipt(svc, tmp_path):  # noqa: F811
    svc.s.receipts_dir = str(tmp_path / "r")
    calls = reader(svc, lines=("Friendly Farms 2% Milk", "Baby Bella Mushrooms"))
    svc.add_to_shopping_list("2% milk")
    receipt_scan.save_group(tmp_path / "r", [("a.jpg", jpeg(color="red")), ("b.jpg", jpeg(color="blue")),
                                             ("c.jpg", jpeg(color="green"))], "aldi")
    assert await svc.ingest_scans() == 2
    assert calls == [(3, ["image/jpeg"] * 3, "ALDI")]  # all three photos in one request, store hinted
    [r] = svc.scan_results()
    assert r["title"] == f"ALDI receipt, {TODAY.isoformat()}" and r["items"] == 2 and r["parts"] == 3
    assert r["checked_off"] == ["2% milk"] and not r["error"]
    assert svc.db.query("SELECT store FROM receipts")[0]["store"] == "aldi"  # picked store wins over 'other'
    assert (tmp_path / "r" / "done").exists() and receipt_scan.pending_groups(tmp_path / "r") == []


async def test_failures_are_reported(svc, tmp_path):  # noqa: F811
    svc.s.receipts_dir = str(tmp_path / "r")

    def boom(parts, store_hint=None):
        raise RuntimeError("blurry")
    svc.claude.extract_receipt_files = boom
    receipt_scan.save_group(tmp_path / "r", [("a.jpg", jpeg())], None)
    await svc.ingest_scans()
    [r] = svc.scan_results()
    assert r["error"].startswith("couldn't read it: blurry") and (tmp_path / "r" / "failed").exists()


async def test_upload_modes_and_page(svc, tmp_path):  # noqa: F811
    svc.s.receipts_dir = str(tmp_path / "r")
    reader(svc)
    files = [("files", ("1.jpg", jpeg(), "image/jpeg")), ("files", ("2.jpg", jpeg(), "image/jpeg"))]
    async with panel(svc) as http:
        page = (await http.get("/receipts/scan")).text
        assert 'id="snap"' in page and "multiple" in page and '<option value="costco">Costco</option>' in page
        assert 'href="../pantry"' in page and "One receipt" in page and "long receipt in parts" in page
        assert 'href="receipts/scan"' in (await http.get("/pantry")).text
        assert 'name="files"' in (await http.get("/settings")).text

        r = await http.post("/receipts", files=files, data={"store": "walmart", "mode": "one"},
                            headers={"X-Requested-With": "fetch"})
        assert r.json() == {"receipts": 1}
        r = await http.post("/receipts", files=files, data={"store": "bogus", "mode": "separate"},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.headers["location"] == f"{INGRESS}/receipts/scan"
    groups = receipt_scan.pending_groups(tmp_path / "r")
    metas = sorted((len(receipt_scan.group_parts(g)), receipt_scan.group_meta(g)["store"]) for g in groups)
    assert metas in ([(1, None), (1, None), (2, "walmart")], [])  # [] if the background job already ran
    await svc.run_locked("scans", svc.ingest_scans)  # after the upload's own background run
    async with panel(svc) as http:
        page = (await http.get("/receipts/scan")).text
    assert "Walmart receipt" in page and "item added to the pantry" in page
    assert json.loads(svc.db.get_state("scan_results"))[0]["parts"] in (1, 2)


async def test_loose_files_still_work(svc, tmp_path):  # noqa: F811
    svc.s.receipts_dir = str(tmp_path / "r")
    calls = reader(svc)
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "dropped.jpg").write_bytes(jpeg())
    await svc.ingest_scans()
    assert calls == [(1, ["image/jpeg"], None)] and svc.scan_results()[0]["items"] == 1
