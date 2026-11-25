"""Add-on options. Home Assistant writes them to /data/options.json."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

Store = Literal["walmart", "costco", "aldi"]
MealType = Literal["Breakfast", "Lunch", "Dinner", "Snack"]


class EmailAccount(BaseModel):
    name: str
    imap_host: str = "imap.gmail.com"
    username: str
    password: str  # Gmail app password, not the account password
    stores: list[Store] = Field(default_factory=lambda: ["walmart", "costco", "aldi"])


class CostcoOptions(BaseModel):
    enabled: bool = False
    username: str = ""
    password: str = ""
    lookback_days: int = 180
    run_at: str = "04:17"


class GrocyOptions(BaseModel):
    enabled: bool = False
    url: str = ""
    api_key: str = ""


class McpOptions(BaseModel):
    """Remote MCP connector so each person's Claude (including Claude Duet) can
    read meal ideas and vote. Off by default: it must be reachable from the
    internet for claude.ai, so put it behind your own HTTPS tunnel/proxy."""
    enabled: bool = False
    port: int = 8100
    path_token: str = ""  # secret URL segment: https://host/<token>/mcp
    household: list[str] = Field(default_factory=lambda: ["Ben", "Meg"])
    approval: Literal["any", "all"] = "all"  # who must say yes before it goes on Beacon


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
    grocy: GrocyOptions = Field(default_factory=GrocyOptions)
    notify_services: list[str] = Field(default_factory=list)
    suggest_at: str = "15:23"
    suggestions_per_run: int = 3
    plan_days_ahead: int = 3
    meal_types: list[MealType] = Field(default_factory=lambda: ["Dinner"])
    household_notes: str = ""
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
