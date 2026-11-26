"""Barcode scanning: decoding, Open Food Facts lookups, and the three scan actions."""

import io
import json

import httpx
import pytest
import zxingcpp
from PIL import Image

from pantry_agent.sources import barcodes
from pantry_agent.sources.barcodes import OpenFoodFacts
from pantry_agent.web import create_app

from .test_service import receipt, svc  # noqa: F401  (fixture)

MILK = "041190468836"  # UPC-A; scanners report it as EAN-13 with a leading 0
MILK13 = "0" + MILK
SAUCE = "4099100045628"
MYSTERY = "4006381333931"


def photo(code: str, fmt=zxingcpp.BarcodeFormat.UPCA) -> bytes:
    im = zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(code, fmt), scale=3)
    h, w = im.shape[:2]
    bars = Image.frombytes("L", (w, h), bytes(memoryview(im)))
    canvas = Image.new("RGB", (w + 120, h + 160), "white")
    canvas.paste(bars, (60, 80))
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def off_server(svc, products, calls=None, fail=False):  # noqa: F811
    def handler(req: httpx.Request):
        if calls is not None:
            calls.append(req)
        if fail:
            raise httpx.ConnectError("offline")
        code = req.url.path.rsplit("/", 1)[-1]
        if code not in products:
            return httpx.Response(404, json={"status": 0, "status_verbose": "product not found"})
        return httpx.Response(200, json={"status": 1, "product": products[code]})
    svc.off = OpenFoodFacts()
    svc.off._http = httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                      headers={"User-Agent": barcodes.USER_AGENT})


PRODUCTS = {
    MILK13: {"product_name": "2% Reduced Fat Milk", "brands": "Friendly Farms", "quantity": "1 gal",
             "categories_tags": ["en:dairies", "en:milks"]},
    SAUCE: {"product_name": "Pizza Sauce", "brands": "Priano", "quantity": "14 oz"},
}


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


def test_normalize_and_decode():
    assert barcodes.normalize(" 0 41190 46883 6 ") == MILK13
    assert barcodes.normalize(SAUCE) == SAUCE
    with pytest.raises(ValueError):
        barcodes.normalize("12345")
    assert barcodes.decode(photo(MILK)) == [MILK13]
    assert barcodes.decode(photo(SAUCE, zxingcpp.BarcodeFormat.EAN13)) == [SAUCE]
    blank = io.BytesIO()
    Image.new("RGB", (200, 200), "white").save(blank, "PNG")
    assert barcodes.decode(blank.getvalue()) == []


async def test_lookup_caches_and_names_from_open_food_facts(svc):  # noqa: F811
    calls = []
    off_server(svc, PRODUCTS, calls)
    info = await svc.lookup_barcode(MILK)
    assert (info["code"], info["name"], info["product"], info["size"]) == \
        (MILK13, "Friendly Farms 2% Reduced Fat Milk 1 gal", None, "1 gal")
    assert calls[0].headers["user-agent"] == barcodes.USER_AGENT
    await svc.lookup_barcode(MILK13)
    assert len(calls) == 1  # cached
    unknown = await svc.lookup_barcode(MYSTERY)
    assert unknown["name"] is None and not unknown["lookup_failed"]


async def test_offline_lookup_is_not_cached(svc):  # noqa: F811
    off_server(svc, PRODUCTS, fail=True)
    info = await svc.lookup_barcode(MILK)
    assert info["lookup_failed"] and info["name"] is None
    off_server(svc, PRODUCTS)
    assert (await svc.lookup_barcode(MILK))["name"].startswith("Friendly Farms")


async def test_add_then_used_up_by_scanning(svc):  # noqa: F811
    off_server(svc, PRODUCTS)
    await svc.lookup_barcode(MILK)
    assert await svc.scan_apply(MILK, "add", "Friendly Farms 2% Milk", 2) == "Added 2 × 2% milk"
    info = await svc.lookup_barcode(MILK)
    assert info["product"]["name"] == "2% milk" and info["on_hand"] == 2
    # Same product bought before on a receipt: one pantry item, not two.
    assert [p["name"] for p in svc.db.query("SELECT name FROM products")] == ["2% milk"]
    assert await svc.scan_apply(MILK, "used") == "2% milk: 1 left"
    assert await svc.scan_apply(MILK, "used") == "2% milk: used up"
    assert {i.name: i.status for i in svc.pantry()}["2% milk"] == "likely_out"


async def test_unknown_code_needs_a_name_then_is_remembered(svc):  # noqa: F811
    off_server(svc, {})
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "r1")
    await svc.lookup_barcode(MYSTERY)
    with pytest.raises(ValueError, match="type what it is"):
        await svc.scan_apply(MYSTERY, "add")
    with pytest.raises(ValueError, match="pick which pantry item"):
        await svc.scan_apply(MYSTERY, "used")
    assert await svc.scan_apply(MYSTERY, "used", "baby bella mushrooms") == "baby bella mushrooms: used up"
    assert (await svc.lookup_barcode(MYSTERY))["product"]["name"] == "baby bella mushrooms"


async def test_scan_to_shop_list(svc):  # noqa: F811
    off_server(svc, PRODUCTS)
    await svc.lookup_barcode(SAUCE)
    assert await svc.scan_apply(SAUCE, "shop", "Priano Pizza Sauce 14 oz") == \
        "Added 1 × Priano Pizza Sauce 14 oz to the Shop list"
    assert await svc.scan_apply(SAUCE, "shop", "Priano Pizza Sauce 14 oz") == "Priano Pizza Sauce 14 oz: 2 on the Shop list"
    [item] = svc.cart_list()["aldi"]["to_add"]
    assert (item["quantity"], item["search_for"], item["why"]) == (2, "Priano Pizza Sauce 14 oz", "scanned")
    # A code linked to a pantry item goes on the list under the pantry name.
    await svc.lookup_barcode(MILK)
    await svc.scan_apply(MILK, "add", "Friendly Farms 2% Milk")
    await svc.scan_apply(MILK, "shop")
    assert "2% milk" in {i["name"] for i in svc.cart_list()["aldi"]["to_add"]}


async def test_rename_merge_keeps_the_barcode(svc):  # noqa: F811
    off_server(svc, PRODUCTS)
    await svc.lookup_barcode(MILK)
    await svc.scan_apply(MILK, "add", "milk jug")
    pid = svc.db.product_by_exact_name("milk jug")["id"]
    other, _ = await svc.add_item("2% milk", 1)
    svc.db.update_product(pid, name="2% milk", category="dairy_eggs", storage="fridge", shelf_life_days=10, is_food=True)
    assert (await svc.lookup_barcode(MILK))["product"]["id"] == other


async def test_scan_endpoints(svc):  # noqa: F811
    off_server(svc, PRODUCTS)
    async with panel(svc) as http:
        page = (await http.get("/scan?mode=used")).text
        assert 'data-mode="used"' in page and 'capture="environment"' in page and 'id="pantrynames"' in page
        assert 'href="scan?mode=add"' in (await http.get("/pantry")).text
        assert 'href="scan?mode=shop"' in (await http.get("/shop")).text
        r = await http.post("/scan/decode", files={"image": ("p.jpg", photo(MILK), "image/jpeg")})
        assert r.json() == {"codes": [MILK13]}
        r = await http.post("/scan/decode", files={"image": ("p.heic", b"not an image", "image/heic")})
        assert r.json()["codes"] == []
        info = (await http.post("/scan/lookup", data={"code": MILK})).json()
        assert info["name"] == "Friendly Farms 2% Reduced Fat Milk 1 gal"
        assert (await http.post("/scan/lookup", data={"code": "12"})).status_code == 400
        r = await http.post("/scan/apply", data={"code": MILK, "mode": "add", "name": info["name"], "quantity": "1"})
        assert r.json()["ok"] and r.json()["message"].startswith("Added 1 × ")
        r = await http.post("/scan/apply", data={"code": SAUCE, "mode": "used", "name": "", "quantity": "1"})
        assert r.status_code == 400 and "pick which pantry item" in r.json()["message"]
    json.dumps(info)  # plain JSON for the page
