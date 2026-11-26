"""Weekly ads from Flipp: reading them, picking deals, suggestions priced against usual prices."""

from datetime import date, timedelta

import httpx
import pytest

from pantry_agent.mcp_server import build_mcp
from pantry_agent.models import DealPick, DealPicks, ExtractedReceipt, ReceiptLine
from pantry_agent.sources import flyers
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
T = lambda n: f"{(TODAY + timedelta(days=n)).isoformat()}T00:00:00-05:00"  # noqa: E731

FLYERS = {"flyers": [
    {"id": 1, "merchant": "ALDI", "name": "Weekly Ad", "categories": ["All Flyers", "Groceries"],
     "valid_from": T(-1), "valid_to": T(5)},
    {"id": 2, "merchant": "Walmart", "name": "Flyer", "categories": ["All Flyers", "Groceries", "General Merchandise"],
     "valid_from": T(-1), "valid_to": T(4)},
    {"id": 3, "merchant": "Costco ", "name": "Flyer", "categories": ["All Flyers", "General Merchandise"],  # not groceries
     "valid_from": T(-1), "valid_to": T(4)},
    {"id": 4, "merchant": "Meijer", "name": "Weekly", "categories": ["Groceries"], "valid_from": T(-1), "valid_to": T(4)},
    {"id": 5, "merchant": "ALDI", "name": "Old Ad", "categories": ["Groceries"], "valid_from": T(-9), "valid_to": T(-2)},
]}
ITEMS = {
    1: [{"id": 101, "flyer_id": 1, "name": "Friendly Farms 2% Milk, 1 gal", "price": "2.49", "display_type": 1,
         "valid_from": T(-1), "valid_to": T(5)},
        {"id": 102, "flyer_id": 1, "name": "California  Navel Oranges", "price": "2.69", "display_type": 1,
         "valid_from": T(-1), "valid_to": T(5)},
        {"id": 103, "flyer_id": 1, "name": "COVER-BANNER", "price": "", "display_type": 5}],
    2: [{"id": 201, "flyer_id": 2, "name": "Great Value Paper Towels 6 Rolls", "price": "6.97", "display_type": 1,
         "valid_from": T(-1), "valid_to": T(4), "pre_price_text": None, "post_price_text": "ea", "sale_story": "Rollback"},
        {"id": 202, "flyer_id": 2, "name": "Samsung 55\" TV", "price": "248.0", "display_type": 1,
         "valid_from": T(-1), "valid_to": T(4)}],
}


def fake_flipp(svc, calls=None):  # noqa: F811
    def handler(req):
        if calls is not None:
            calls.append(req.url.path)
        if req.url.path.endswith("/flyers"):
            assert req.url.params["postal_code"] == "60601"
            return httpx.Response(200, json=FLYERS)
        fid = int(req.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"items": ITEMS.get(fid, []), "pages": []})
    svc.flipp._http = httpx.AsyncClient(base_url=flyers.BASE, transport=httpx.MockTransport(handler))


def picker(svc, picks):  # noqa: F811
    def pick_deals(**kw):
        svc.claude.deal_args = kw
        return DealPicks(picks=picks)
    svc.claude.pick_deals = pick_deals


async def milk_history(svc):  # noqa: F811
    for ago, price in ((21, 3.29), (14, 3.49), (7, 3.49)):
        r = ExtractedReceipt(is_purchase=True, store="aldi", order_id=f"m{ago}", purchased_at=(TODAY - timedelta(days=ago)).isoformat(),
                             lines=[ReceiptLine(raw_name="Friendly Farms 2% Milk", quantity=1, unit_price=price,
                                                total_price=price, weight_lb=None)], total=price, note="")
        await svc.store_receipt("scan", r, r.order_id)


def test_to_deal_parsing():
    d = flyers.to_deal("walmart", ITEMS[2][0])
    assert (d.price, d.price_text, d.valid_to) == (6.97, "$6.97 ea Rollback", (TODAY + timedelta(days=4)).isoformat())
    assert flyers.to_deal("aldi", ITEMS[1][2]) is None  # banner
    assert flyers.to_deal("aldi", ITEMS[1][1]).name == "California Navel Oranges"
    assert flyers.store_for("Costco ") == "costco" and flyers.store_for("Meijer") is None


async def test_deals_need_a_zip(svc):  # noqa: F811
    with pytest.raises(ValueError, match="postal_code"):
        await svc.refresh_deals()
    await svc.deals_job()  # scheduled job: quietly does nothing


async def test_picks_become_priced_suggestions(svc):  # noqa: F811
    svc.s.shopping.postal_code = "60601"
    await milk_history(svc)
    calls = []
    fake_flipp(svc, calls)
    picker(svc, [DealPick(deal_id=101, item="2% milk", matches="2% milk", reason="you buy it every week"),
                 DealPick(deal_id=102, item="navel oranges", matches=None, reason="in season, you like fruit"),
                 DealPick(deal_id=999, item="ghost", matches=None, reason="made up")])
    out = await svc.refresh_deals()
    assert out == {"new_ads": True, "deals": 4, "picks": 2}
    assert calls == ["/flipp/flyers", "/flipp/flyers/1", "/flipp/flyers/2"]  # only current grocery ads of our stores
    ads = svc.claude.deal_args["deals"]
    assert "[101] ALDI: Friendly Farms 2% Milk, 1 gal | $2.49" in ads and "Samsung" in ads and "BANNER" not in ads
    assert "2% milk (bought 3x, usually at aldi, usually $3.49)" in svc.claude.deal_args["regulars"]

    milk, oranges = sorted(svc.cart_list()["suggested"], key=lambda s: s["name"])
    assert milk["why"] == (f"On sale at ALDI: $2.49 (you usually pay $3.49), until "
                           f"{(TODAY + timedelta(days=5)).strftime('%a %b ')}{(TODAY + timedelta(days=5)).day}. "
                           "you buy it every week")
    assert milk["search_for"] == "Friendly Farms 2% Milk, 1 gal" and oranges["name"] == "navel oranges"
    titles = [b["title"] for p, b in svc.ha_calls if "/services/notify/" in p]
    assert titles == ["Deals worth a look this week"]

    # Same ads again: nothing re-fetched or re-picked.
    calls.clear()
    assert (await svc.refresh_deals())["new_ads"] is False and calls == ["/flipp/flyers"]


async def test_deal_for_something_already_on_the_list(svc):  # noqa: F811
    svc.s.shopping.postal_code = "60601"
    fake_flipp(svc)
    item = svc.add_to_shopping_list("paper towels")
    picker(svc, [DealPick(deal_id=201, item="paper towels", matches=None, reason="running low")])
    await svc.refresh_deals()
    row = svc.db.shopping_item(item)
    assert (row["status"], row["store"], row["note"]) == ("needed", "walmart", row["note"])
    assert row["note"].startswith("On sale at Walmart: $6.97 ea Rollback") and svc.cart_list()["suggested"] == []


async def test_shop_tab_duet_and_week_planning(svc):  # noqa: F811
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        assert "shopping.postal_code" in (await http.get("/shop")).text
    svc.s.shopping.postal_code = "60601"
    fake_flipp(svc)
    picker(svc, [DealPick(deal_id=102, item="navel oranges", matches=None, reason="fruit you like")])
    await svc.refresh_deals()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p") as http:
        page = (await http.get("/shop")).text
        assert "Deals this week" in page and 'data-job="deals"' in page and "kind=deal" in page
        await http.post("/shop/suggestions/accept-all?next=shop&kind=deal")
    assert [i["name"] for i in svc.cart_list()["aldi"]["to_add"]] == ["navel oranges"]

    mcp = build_mcp(svc)
    got = (await mcp.call_tool("get_deals", {})).structured_content["result"]
    assert got[0]["item"] == "navel oranges" and got[0]["price"] == "$2.69"
    tv = (await mcp.call_tool("get_deals", {"search": "tv"})).structured_content["result"]
    assert tv[0]["store"] == "walmart" and not tv[0]["picked"]

    await svc.plan_week()
    assert "navel oranges at ALDI: $2.69" in svc.claude.meal_note
    assert "navel oranges" in svc.claude.week_args["on_sale"]
