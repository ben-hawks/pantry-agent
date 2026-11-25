"""Panel buttons must land back on the panel under HA ingress
(/api/hassio_ingress/<token>/), not on the form's own URL."""

from urllib.parse import urljoin

import httpx

from pantry_agent.web import create_app

from .test_service import receipt, svc  # noqa: F401  (fixture)

INGRESS = "/api/hassio_ingress/AbC123"


async def test_every_button_returns_to_the_panel(svc, monkeypatch):  # noqa: F811
    async def nothing():
        return 0
    for job in ("ingest_email", "ingest_costco_web", "ingest_scans", "suggest_meals"):
        monkeypatch.setattr(svc, job, nothing)
    await svc.store_receipt("scan", receipt(["Baby Bella Mushrooms"]), "x")
    pid = svc.db.query("SELECT id FROM products")[0]["id"]

    posts = [("run/email", {}), ("run/costco", {}), ("run/suggest", {}), (f"products/{pid}/adjust", {"kind": "used_up"}),
             ("suggestions/999/reject", {}), ("connections/disconnect", {"client_id": "c", "person": "Ben"})]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(svc)), base_url="http://ha") as http:
        for path, form in posts:
            r = await http.post("/" + path, data=form, headers={"X-Ingress-Path": INGRESS})
            assert r.status_code == 303, path
            # What the browser does: resolve Location against the URL it posted to.
            landed = urljoin(f"http://ha{INGRESS}/{path}", r.headers["location"])
            assert landed == f"http://ha{INGRESS}/", (path, r.headers["location"])
        # Outside ingress (local development) it goes to the app root.
        r = await http.post("/run/email")
        assert r.headers["location"] == "/"
        assert (await http.get("/")).status_code == 200
