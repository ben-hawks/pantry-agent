"""Changing a meal from the panel: swap, move, skip (neutral) and not-for-us (a dislike)."""

from datetime import date, timedelta

import httpx

from pantry_agent import preferences
from pantry_agent.models import MealIdea, RecipeFit
from pantry_agent.web import create_app

from .test_service import svc  # noqa: F401  (fixture)

TODAY = date.today()
DAY = (TODAY + timedelta(days=2)).isoformat()
INGRESS = "/api/hassio_ingress/T"


def idea(name="Pizza night", day=DAY):
    return MealIdea(name=name, meal_type="Dinner", date=day, description="x", ingredients=["dough"],
                    uses_pantry_items=[], missing_items=["pizza sauce"], uses_up=[], prep_minutes=40, servings=3,
                    steps=["bake"])


def panel(svc):  # noqa: F811
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://p")


async def test_idea_card_skip_is_neutral_and_not_for_us_is_a_dislike(svc):  # noqa: F811
    a = svc.db.add_suggestion(idea("Pizza night"))
    b = svc.db.add_suggestion(idea("Liver and onions", (TODAY + timedelta(days=3)).isoformat()))
    async with panel(svc) as http:
        page = (await http.get("/")).text
        assert f'action="suggestions/{a}/skip?next="' in page and "Not for us" in page
        assert f'href="change?date={DAY}&amp;meal_type=Dinner"' in page
        await http.post(f"/suggestions/{a}/skip?next=")
        await http.post(f"/suggestions/{b}/reject?next=")
    assert svc.db.get_suggestion(a)[0]["status"] == "expired"
    assert svc.db.get_suggestion(b)[0]["status"] == "rejected"
    likes = preferences.preference_summary(svc.db, svc.pantry())
    assert "Liver and onions" in likes and "Pizza night" not in likes


async def test_change_page_swaps_moves_and_skips_a_planned_meal(svc):  # noqa: F811
    sid = svc.db.add_suggestion(idea())
    await svc.decide(sid, True)
    await svc.save_recipe(name="Taco night", ingredients=["8 tortillas"], steps=["Cook."])
    svc.claude.fit_recipe = lambda **kw: RecipeFit(uses_pantry_items=[], missing_items=["tortillas"], uses_up=[],
                                                   uses_some=[])
    async with panel(svc) as http:
        assert f'href="../change?date={DAY}&amp;meal_type=Dinner"' in (await http.get(f"/recipes/{sid}")).text
        page = (await http.get(f"/change?date={DAY}&meal_type=Dinner")).text
        assert "Pizza night" in page and '<option value="Taco night">' in page and "Skip this day" in page
        assert "Not for us" not in page  # only for ideas that aren't on the plan yet
        r = await http.post("/change/replace", data={"date": DAY, "meal_type": "Dinner", "recipe": "Taco night"},
                            headers={"X-Ingress-Path": INGRESS})
        assert r.headers["location"] == f"{INGRESS}/"
        assert [p["name"] for p in svc.beacon_store["beacon_meal_plans"] if p["date"] == DAY] == ["Taco night"]
        assert {i["name"] for i in svc.cart_list()["aldi"]["to_add"]} == {"tortillas"}

        later = (TODAY + timedelta(days=4)).isoformat()
        await http.post("/change/move", data={"date": DAY, "meal_type": "Dinner", "new_date": later})
        assert [p["date"] for p in svc.beacon_store["beacon_meal_plans"] if p["name"] == "Taco night"] == [later]

        await http.post("/change/skip", data={"date": later, "meal_type": "Dinner"})
        assert not [p for p in svc.beacon_store["beacon_meal_plans"] if p["name"] == "Taco night"]
        assert svc.cart_list()["aldi"]["to_add"] == []


async def test_ask_claude_and_errors(svc):  # noqa: F811
    async with panel(svc) as http:
        page = (await http.get(f"/change?date={DAY}&meal_type=Dinner")).text
        assert "Nothing planned" in page and "Skip this day" not in page and "cookbook is empty" in page
        await http.post("/change/replace", data={"date": DAY, "meal_type": "Dinner", "request": "mushrooms"})
        assert [p["name"] for p in svc.beacon_store["beacon_meal_plans"] if p["date"] == DAY] == ["Mushroom stroganoff"]
        r = await http.post("/change/replace", data={"date": DAY, "meal_type": "Dinner", "recipe": "unicorn"})
        assert "err=Not%20changed" in r.headers["location"]
        assert "no cookbook recipe" in (await http.get(r.headers["location"])).text
        assert (await http.get("/change?date=someday&meal_type=Dinner")).status_code == 404


async def test_beacon_only_meals_link_to_change(svc):  # noqa: F811
    svc.beacon_store["beacon_meal_plans"][0]["id"] = "bm_family"
    leftover_day = svc.beacon_store["beacon_meal_plans"][0]["date"]
    async with panel(svc) as http:
        page = (await http.get("/")).text
    assert f'href="change?date={leftover_day}&amp;meal_type=Lunch"' in page


async def test_notification_and_duet_skip_are_neutral(svc):  # noqa: F811
    from pantry_agent.integrations.ha import ACTION_PREFIX
    from pantry_agent.mcp_server import build_mcp
    [sid] = await svc.suggest_meals()
    [(_, body)] = [c for c in svc.ha_calls if "/services/notify/" in c[0]]
    assert [a["title"] for a in body["data"]["actions"]] == ["Add to Beacon", "Skip", "Not for us"]
    await svc.handle_action(f"{ACTION_PREFIX}SKIP_{sid}")
    assert svc.db.get_suggestion(sid)[0]["status"] == "expired"
    assert await svc.skip_idea(sid) == "already expired"

    other = svc.db.add_suggestion(idea("Fish tacos", (TODAY + timedelta(days=5)).isoformat()))
    res = (await build_mcp(svc).call_tool("skip_meal_idea", {"suggestion_id": other})).structured_content["result"]
    assert res == "skipped; it can be suggested another time"
    likes = preferences.preference_summary(svc.db, svc.pantry())
    assert "Fish tacos" not in likes and "Mushroom stroganoff" not in likes


async def test_review_page_has_add_skip_not_for_us(svc):  # noqa: F811
    sid = svc.db.add_suggestion(idea())
    async with panel(svc) as http:
        page = (await http.get(f"/recipes/{sid}")).text
        for verb in ("accept", "skip", "reject"):
            assert f'action="../suggestions/{sid}/{verb}?next="' in page
        change = (await http.get(f"/change?date={DAY}&meal_type=Dinner")).text
        assert f'action="suggestions/{sid}/accept?next="' in change
        await http.post(f"/suggestions/{sid}/skip?next=")
        page = (await http.get(f"/recipes/{sid}")).text
        assert "Skipped" in page and f"/suggestions/{sid}/accept" not in page  # decided: no buttons
    old = svc.db.add_suggestion(idea("Stew", (TODAY - timedelta(days=2)).isoformat()))
    svc.db.expire_stale_suggestions(TODAY.isoformat())
    async with panel(svc) as http:
        assert "Expired" in (await http.get(f"/recipes/{old}")).text  # ran out of time, nobody skipped it
