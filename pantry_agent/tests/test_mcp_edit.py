"""Claude (e.g. Duet) reading and changing pantry item details."""

from datetime import date, timedelta

from pantry_agent.mcp_server import build_mcp

from .test_service import receipt, svc  # noqa: F401  (fixture)

TODAY = date.today()


async def call(mcp, tool, args):
    return (await mcp.call_tool(tool, args)).structured_content


async def test_get_pantry_shows_location_and_time_left(svc):  # noqa: F811
    await svc.store_receipt("scan", receipt(["Friendly Farms 2% Milk", "Baby Bella Mushrooms"]), "r1")
    mcp = build_mcp(svc)
    [milk] = (await call(mcp, "get_pantry", {"status": "all", "search": "milk"}))["result"]
    assert (milk["storage"], milk["shelf_life_days"], milk["on_hand"], milk["gone_in_days"]) == ("fridge", 10, 1, 10)
    assert milk["spoils_on"] == (TODAY + timedelta(days=10)).isoformat() and milk["runs_out_on"] is None


async def test_edit_storage_and_shelf_life(svc):  # noqa: F811
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms", "Friendly Farms 2% Milk"]), "r1")
    mcp = build_mcp(svc)
    out = await call(mcp, "edit_pantry_item", {"product_name": "mushrooms", "storage": "freezer",
                                               "shelf_life_days": 240})
    assert out["updated"] == "baby bella mushrooms" and out["storage"] == "freezer"
    assert out["spoils_on"] == (TODAY + timedelta(days=240)).isoformat()
    p = svc.db.product_by_exact_name("baby bella mushrooms")
    assert (p["storage"], p["shelf_life_days"], p["category"]) == ("freezer", 240, "produce")  # the rest unchanged

    assert "storage must be" in (await call(mcp, "edit_pantry_item", {"product_name": "milk", "storage": "garage"}))["error"]
    assert "category must be" in (await call(mcp, "edit_pantry_item", {"product_name": "milk", "category": "x"}))["error"]
    assert "between 1 and 3650" in (await call(mcp, "edit_pantry_item", {"product_name": "milk",
                                                                          "shelf_life_days": 0}))["error"]
    many = await call(mcp, "edit_pantry_item", {"product_name": "m", "storage": "fridge"})
    assert many["error"] == "matched 2 items"


async def test_rename_merge_and_not_food(svc):  # noqa: F811
    await svc.store_receipt("scan", receipt(["Friendly Farms 2% Milk"]), "r1")
    await svc.add_item("milk 2%", 1, storage="fridge", shelf_life_days=10)
    mcp = build_mcp(svc)
    out = await call(mcp, "edit_pantry_item", {"product_name": "milk 2%", "new_name": "2% milk"})
    assert out["updated"] == "2% milk" and out["on_hand"] == 2  # both purchases, now one item
    assert [r["name"] for r in svc.db.query("SELECT name FROM products")] == ["2% milk"]
    out = await call(mcp, "edit_pantry_item", {"product_name": "2% milk", "is_food": False})
    assert "not on the pantry list" in out["note"]
    assert (await call(mcp, "get_pantry", {"status": "all"}))["result"] == []


async def test_spice_rack(svc):  # noqa: F811
    import httpx
    from pantry_agent.web import create_app

    real = svc.claude.normalize
    svc.claude.normalize = lambda *a: (_ for _ in ()).throw(RuntimeError())  # use the defaults
    await svc.add_item("smoked paprika", 1, storage="spice_rack")
    svc.claude.normalize = real
    [p] = (await call(build_mcp(svc), "get_pantry", {"status": "all", "search": "paprika"}))["result"]
    assert (p["storage"], p["shelf_life_days"]) == ("spice_rack", 730)
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "r1")
    mcp = build_mcp(svc)
    out = await call(mcp, "edit_pantry_item", {"product_name": "mushrooms", "storage": "spice_rack"})
    assert out["storage"] == "spice_rack"
    assert "spice_rack" in (await call(mcp, "add_pantry_item", {"name": "x", "storage": "shelf"}))["result"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/pantry")).text
        assert "\U0001F9C2 Spice rack <span" in page
        assert '<option value="spice_rack">' in (await http.get("/items/new")).text
