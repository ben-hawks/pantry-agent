"""Add-on options. Home Assistant writes them to /data/options.json."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Store = Literal["walmart", "costco", "aldi"]
MealType = Literal["Breakfast", "Lunch", "Dinner", "Snack"]


class EmailAccount(BaseModel):
    name: str
    imap_host: str = "imap.gmail.com"
    username: str
    password: str  # Gmail app password, not the account password
    stores: list[Store] = Field(default_factory=lambda: ["walmart", "costco", "aldi"])


class ShoppingOptions(BaseModel):
    """The weekly cart: ALDI first (pickup on ALDI's own site), Walmart for what ALDI lacks."""
    reminder_day: Literal["off", "mon", "tue", "wed", "thu", "fri", "sat", "sun"] = "sat"
    reminder_at: str = "09:13"
    aldi_url: str = "https://www.aldi.us"
    walmart_url: str = "https://www.walmart.com"
    postal_code: str = ""  # ZIP for the stores' weekly ads; blank turns deals off


class CostcoOptions(BaseModel):
    enabled: bool = False
    lookback_days: int = 180
    run_at: str = "04:17"
    policy: str = "b2c_1a_sso_wcs_signup_signin_221"  # Costco's sign-in policy; the bookmarklet detects it
    # username/password were used by the old browser scraper (removed in 0.3.0); ignored.
    username: str = ""
    password: str = ""


class GrocyOptions(BaseModel):
    enabled: bool = False
    url: str = ""
    api_key: str = ""


class Person(BaseModel):
    name: str
    ha_user: str = ""  # HA user id or display name; empty = match `name` to the HA display name


class McpOptions(BaseModel):
    """Remote MCP connector so each person's Claude (including Claude Duet) can
    read meal ideas and vote. Sign-in is OAuth with Home Assistant as the login;
    the public URL is served by the pantry_agent_gateway HA integration."""
    model_config = ConfigDict(validate_assignment=True)

    enabled: bool = False
    port: int = 8100
    public_url: str = ""  # e.g. https://ha.example.com/api/pantry_agent
    ha_public_url: str = ""  # e.g. https://ha.example.com (where your browser logs in)
    ha_internal_url: str = "http://homeassistant:8123"
    household: list[Person] = Field(default_factory=lambda: [Person(name="Ben"), Person(name="Meg")])
    approval: Literal["any", "all"] = "all"  # who must say yes before it goes on Beacon
    allowed_redirect_hosts: list[str] = Field(default_factory=lambda: ["claude.ai", "claude.com"])
    path_token: str = ""  # removed in 0.2.0; ignored

    @field_validator("household", mode="before")
    @classmethod
    def _parse_people(cls, v):
        """Add-on option format: "Ben", or "Meg:Megan Smith" to name the HA user
        (display name or user id) when it differs from the household name."""
        out = []
        for x in v:
            if isinstance(x, str):
                name, _, ha_user = x.partition(":")
                out.append({"name": name.strip(), "ha_user": ha_user.strip()})
            else:
                out.append(x)
        return out

    @property
    def names(self) -> list[str]:
        return [p.name for p in self.household]


class Settings(BaseModel):
    anthropic_api_key: str = ""
    model: str = "claude-opus-5-5"
    extraction_model: str = "claude-opus-5-5"
    email_accounts: list[EmailAccount] = Field(default_factory=list)
    email_poll_minutes: int = 60
    email_lookback_days: int = 180
    costco: CostcoOptions = Field(default_factory=CostcoOptions)
    receipts_dir: str = "/share/pantry_agent/receipts"
    beacon_url: str = "http://bc015843-beacon:3000"
    beacon_token: str = ""  # Beacon 1.54+ requires an access token (Settings -> Devices)
    grocy: GrocyOptions = Field(default_factory=GrocyOptions)
    notify_services: list[str] = Field(default_factory=list)
    suggest_at: str = "15:23"
    suggestions_per_run: int = 3
    plan_days_ahead: int = 3
    meal_types: list[MealType] = Field(default_factory=lambda: ["Dinner"])
    household_notes: str = ""
    drop_expired_after_days: int = 30  # hide expired items from the pantry this long after they expire
    # Phone notifications via HA: "all"; "alerts_only" when each person's Claude (e.g. Claude Duet)
    # handles meal ideas and follow-ups in chat; or "off".
    ha_notifications: Literal["all", "alerts_only", "off"] = "all"
    meal_followup_at: str = "09:07"  # the morning after a planned meal, ask "did you make it?"
    assume_meal_made_after_hours: int = 24  # no answer by then counts as made; 0 = only explicit answers
    shopping: ShoppingOptions = Field(default_factory=ShoppingOptions)
    mcp: McpOptions = Field(default_factory=McpOptions)

    # Not user options: runtime paths and HA access.
    data_dir: Path = Path(os.environ.get("PANTRY_DATA_DIR", "/data"))
    ha_url: str = os.environ.get("HA_URL", "http://supervisor/core")
    ha_token: str = os.environ.get("SUPERVISOR_TOKEN", os.environ.get("HA_TOKEN", ""))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pantry.db"


def load_settings(path: str | os.PathLike | None = None) -> Settings:
    path = Path(path or os.environ.get("PANTRY_OPTIONS", "/data/options.json"))
    raw = json.loads(path.read_text()) if path.exists() else {}
    return Settings(**raw)
