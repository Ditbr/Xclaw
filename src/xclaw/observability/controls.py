"""Persistent dashboard policy shared by the dashboard and channel services."""

import re
from collections.abc import Callable
from sqlite3 import OperationalError
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator

from xclaw.config import Settings
from xclaw.observability.runtime import CHANNELS
from xclaw.storage.db import Database

BOT_CONTROLS_KEY = "dashboard_bot_controls"
BotChannel = Literal["feishu", "qq", "onebot"]
OneBotMode = Literal["casual", "full"]
_ONEBOT_ID = re.compile(r"[1-9][0-9]{4,19}")
_CHAT_ID = re.compile(r"[A-Za-z0-9:_-]{3,128}")


class BotControlsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused_channels: list[BotChannel] = Field(default_factory=list)
    onebot_mode_override: OneBotMode | None = None
    onebot_allowed_groups: list[str] | None = None
    onebot_allowed_users: list[str] | None = None
    feishu_allowed_chats: list[str] | None = None
    qq_allowed_chats: list[str] | None = None
    media_admin_only: bool = False
    chat_rate_limit_per_hour: int = Field(default=0, ge=0, le=500)
    media_daily_limit: int = Field(default=0, ge=0, le=100)
    media_max_images_per_turn: int = Field(default=2, ge=1, le=4)
    media_max_files_per_turn: int = Field(default=3, ge=1, le=5)

    @field_validator("paused_channels")
    @classmethod
    def normalize_channels(cls, channels: list[BotChannel]) -> list[BotChannel]:
        return [channel for channel in CHANNELS if channel in channels]

    @field_validator(
        "onebot_allowed_groups", "onebot_allowed_users", "feishu_allowed_chats", "qq_allowed_chats",
    )
    @classmethod
    def normalize_allowlist(
        cls, values: list[str] | None, info: ValidationInfo,
    ) -> list[str] | None:
        if values is None:
            return None
        values = list(dict.fromkeys(value.strip() for value in values))
        if len(values) > 200:
            raise ValueError("An allowlist may contain at most 200 entries.")
        pattern = _ONEBOT_ID if (info.field_name or "").startswith("onebot_") else _CHAT_ID
        if any(not pattern.fullmatch(value) for value in values):
            raise ValueError("An allowlist contains an invalid ID.")
        return values


class BotChannelControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool | None = None
    mode: OneBotMode | None = None
    reset_mode: bool = False


def _decode_policy(value: str | None) -> BotControlsPolicy:
    if value is not None:
        try:
            return BotControlsPolicy.model_validate_json(value)
        except ValidationError:
            pass
    return BotControlsPolicy()


def load_bot_controls(db: Database) -> BotControlsPolicy:
    try:
        return _decode_policy(db.get_app_setting(BOT_CONTROLS_KEY))
    except OperationalError as error:
        if str(error) != "no such table: app_settings":
            raise
        return BotControlsPolicy()


def save_bot_controls(db: Database, policy: BotControlsPolicy) -> BotControlsPolicy:
    return update_bot_controls(db, lambda _: policy)


def update_bot_controls(
    db: Database, update: Callable[[BotControlsPolicy], BotControlsPolicy | None],
) -> BotControlsPolicy:
    def apply(value: str | None) -> str | None:
        policy = update(_decode_policy(value))
        return policy.model_dump_json() if policy is not None else None

    return _decode_policy(db.update_app_setting(BOT_CONTROLS_KEY, apply))


def resolve_effective_bot_controls(db: Database, settings: Settings) -> dict[str, Any]:
    controls = load_bot_controls(db).model_dump()
    env_defaults = BotControlsPolicy().model_dump(exclude={"onebot_mode_override"})
    env_defaults.update(
        onebot_mode=settings.onebot_mode,
        onebot_allowed_groups=sorted(settings.onebot_allowed_group_set),
        onebot_allowed_users=sorted(settings.onebot_allowed_user_set),
        feishu_allowed_chats=[],
        qq_allowed_chats=[],
    )
    effective = {
        key: controls[key] if controls.get(key) is not None else value
        for key, value in env_defaults.items()
    }
    effective["onebot_mode"] = controls["onebot_mode_override"] or settings.onebot_mode
    return {"controls": controls, "effective": effective, "env_defaults": env_defaults}
