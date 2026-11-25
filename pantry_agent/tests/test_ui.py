"""The redesigned Pantry panel: tabs, summary, quantities, filters and recipe cook mode."""

import asyncio
import socket
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import uvicorn

from pantry_agent import ui
from pantry_agent.inventory import Adjustment, Purchase, estimate
from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import ExtractedReceipt, ReceiptLine
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
INGRESS = "/api/hassio_ingress/T"


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


async def stock(svc, lines, days_ago=1, order="o1"):  # noqa: F811
    r = ExtractedReceipt(is_purchase=True, store="costco", order_id=order,
                         purchased_at=(TODAY - timedelta(days=days_ago)).isoformat(),
                         lines=[ReceiptLine(raw_name=n, quantity=q, unit_price=1, total_price=1, weight_lb=None)
                                for n, q in lines], total=1, note="")
    await svc.store_receipt("scan", r, order)


def test_words():
    assert ui.friendly_date(TODAY.isoformat(), TODAY) == "Today"
    assert ui.friendly_date((TODAY + timedelta(days=1)).isoformat(), TODAY) == "Tomorrow"
    assert ui.friendly_date((TODAY - timedelta(days=1)).isoformat(), TODAY) == "Yesterday"
    assert ui.human_left(1, "use_soon") == "tomorrow" and ui.human_left(9, "fresh") == "9 days"
    assert ui.human_left(21, "fresh") == "3 weeks" and ui.human_left(210, "fresh") == "7 months"
    assert ui.human_left(-4, "expired") == "expired 4 days ago" and ui.human_left(3, "likely_out") == "probably gone"


def test_quantity_corrections_in_the_estimate():
    buy = [Purchase(1, "2% milk", TODAY - timedelta(days=d), 2 if d == 1 else 1, 14) for d in (22, 15, 8, 1)]
    [item] = estimate(buy, today=TODAY)
    assert (item.quantity, item.bought_quantity, item.days_per_unit) == (2, 2, 7)
    # One of the two gallons is gone: one left, and it runs out about a week from today.
    [item] = estimate(buy, [Adjustment(1, TODAY, "set_qty", 1)], today=TODAY)
    assert item.quantity == 1 and item.runs_out_on == TODAY + timedelta(days=7) and item.status == "fresh"
    [item] = estimate(buy, [Adjustment(1, TODAY, "set_qty", 0)], today=TODAY)
    assert item.status == "likely_out"
    # Same-day corrections apply in the order they were made.
    [item] = estimate(buy, [Adjustment(1, TODAY, "used_up"), Adjustment(1, TODAY, "set_qty", 2)], today=TODAY)
    assert item.status != "likely_out" and item.quantity == 2
    [item] = estimate(buy, [Adjustment(1, TODAY, "set_qty", 2), Adjustment(1, TODAY, "used_up")], today=TODAY)
    assert item.status == "likely_out"


async def test_db_orders_same_day_corrections_by_time(svc):  # noqa: F811
    await stock(svc, [("Friendly Farms 2% Milk", 2)])
    pid = svc.db.find_product("2% milk")
    svc.db.set_quantity(pid, 1)
    svc.db.add_adjustment(pid, "used_up")
    assert {i.name: i.status for i in svc.pantry()}["2% milk"] == "likely_out"
    svc.db.set_quantity(pid, 3)  # oops, we actually have 3
    item = next(i for i in svc.pantry() if i.name == "2% milk")
    assert item.status != "likely_out" and item.quantity == 3


async def test_tabs_and_redirects(svc):  # noqa: F811
    await stock(svc, [("Friendly Farms 2% Milk", 2), ("Baby Bella Mushrooms", 1)])
    pid = svc.db.find_product("2% milk")
    async with panel(svc) as http:
        for path, active in [("/", "Meals"), ("/pantry", "Pantry"), ("/history", "History"), ("/settings", "Settings")]:
            page = (await http.get(path)).text
            assert f'class="on">{active}</a>' in page, path
        page = (await http.get("/pantry")).text
        # Stepper on the item bought two at a time, not on the single one.
        assert f'action="products/{pid}/quantity?next=pantry"' in page
        assert page.count("/quantity?next=pantry") == 1
        r = await http.post(f"/products/{pid}/quantity?next=pantry", data={"quantity": "1"},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.status_code == 303 and r.headers["location"] == f"{INGRESS}/pantry"
        assert next(i for i in svc.pantry() if i.name == "2% milk").quantity == 1
        # The stepper stays (you bought two), now showing 1.
        assert "<b>1</b>" in (await http.get("/pantry")).text
        # Unknown ?next falls back to the Meals tab.
        r = await http.post("/run/scans?next=https://evil.example", headers={"X-Ingress-Path": INGRESS})
        assert r.headers["location"] == f"{INGRESS}/"


async def test_summary_strip_counts(svc):  # noqa: F811
    await stock(svc, [("Baby Bella Mushrooms", 1)], days_ago=4)  # 5-day shelf life in the fake catalog: use soon
    [sid] = await svc.suggest_meals()
    async with panel(svc) as http:
        page = (await http.get("/")).text
        assert "<b>1</b> to use soon" in page and "<b>1</b> idea waiting" in page
        assert 'href="pantry?f=use_soon"' in page


async def test_duet_can_set_a_quantity(svc):  # noqa: F811
    await stock(svc, [("Friendly Farms 2% Milk", 2)])
    res = await build_mcp(svc).call_tool("update_pantry_item",
                                         {"product_name": "milk", "kind": "set_quantity", "quantity": 1})
    assert res.structured_content["result"] == "2% milk: 1 left"
    bad = await build_mcp(svc).call_tool("update_pantry_item", {"product_name": "milk", "kind": "set_quantity"})
    assert "needs a quantity" in bad.structured_content["result"]


CHROMIUM = "/opt/pw-browsers/chromium"


@pytest.mark.skipif(not Path(CHROMIUM).exists(), reason="no Chromium available")
async def test_filters_search_and_cook_mode_in_a_browser(svc):  # noqa: F811
    pytest.importorskip("playwright")
    from playwright.async_api import async_playwright

    await stock(svc, [("Baby Bella Mushrooms", 1)], days_ago=4, order="a")  # use soon
    await stock(svc, [("Friendly Farms 2% Milk", 2)], days_ago=1, order="b")  # fresh
    await svc.store_receipt("scan", ExtractedReceipt(is_purchase=True, store="aldi", order_id="c", purchased_at=TODAY.isoformat(),
                            lines=[ReceiptLine(raw_name="Paper Towels 6pk", quantity=1, unit_price=1, total_price=1, weight_lb=None)],
                            total=1, note=""), "c")
    [sid] = await svc.suggest_meals()

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(svc), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        async with async_playwright() as pw:
            b = await pw.chromium.launch(executable_path=CHROMIUM)
            page = await b.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda ex: errors.append(str(ex)))

            async def visible_names():
                return await page.eval_on_selector_all(".item:not([hidden]) .name", "els => els.map(e => e.textContent)")

            await page.goto(f"http://127.0.0.1:{port}/pantry")
            assert sorted(await visible_names()) == ["2% milk", "baby bella mushrooms"]  # non-food hidden
            await page.click('[data-f="use_soon"]')
            assert await visible_names() == ["baby bella mushrooms"]
            await page.click('[data-f="all"]')
            await page.fill("#q", "milk")
            assert await visible_names() == ["2% milk"]
            await page.fill("#q", "zzz")
            assert await page.is_visible("#none")
            await page.goto(f"http://127.0.0.1:{port}/pantry?f=use_soon")  # summary links preselect a filter
            assert await visible_names() == ["baby bella mushrooms"]

            await page.goto(f"http://127.0.0.1:{port}/recipes/{sid}")
            await page.click("#cook")
            assert "cooking" in await page.get_attribute("body", "class")
            await page.check(".ingredients input >> nth=0")  # tick off an ingredient
            assert errors == []
            await b.close()
    finally:
        server.should_exit = True
        await task
