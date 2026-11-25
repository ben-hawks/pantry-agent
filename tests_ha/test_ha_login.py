"""The add-on's HomeAssistantLogin against a real Home Assistant: identify the
user over the websocket API, then revoke the temporary token."""

import sys
from pathlib import Path

from homeassistant.setup import async_setup_component

sys.path.insert(0, str(Path(__file__).parents[1] / "pantry_agent/src"))
from pantry_agent.oauth import HomeAssistantLogin  # noqa: E402


async def test_identify_and_revoke(hass, hass_client_no_auth, hass_admin_user):
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "auth", {})
    assert await async_setup_component(hass, "websocket_api", {})
    client = await hass_client_no_auth()
    internal = str(client.make_url("")).rstrip("/")

    refresh = await hass.auth.async_create_refresh_token(
        hass_admin_user, client_id="https://ha.example.com/api/pantry_agent/")
    access = hass.auth.async_create_access_token(refresh)

    login = HomeAssistantLogin("https://ha.example.com", internal,
                               "https://ha.example.com/api/pantry_agent/",
                               "https://ha.example.com/api/pantry_agent/ha/callback")
    user = await login.identify(access)
    assert user.id == hass_admin_user.id and user.name == hass_admin_user.name

    await login.revoke(refresh.token)
    await hass.async_block_till_done()
    assert hass.auth.async_get_refresh_token(refresh.id) is None
