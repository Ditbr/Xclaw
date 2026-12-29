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


class GroupUserRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: BotChannel = "onebot"
    group_id: str
    user_id: str
    label: str = Field(default="", max_length=40)
    muted: bool = False
    allow_media: bool | None = None
    allow_web_tools: bool | None = None
    allow_watchlist: bool | None = None
    allow_help: bool | None = None
    chat_rate_limit_per_hour: int | None = Field(default=None, ge=0, le=500)
    media_daily_limit: int | None = Field(default=None, ge=0, le=100)

    @field_validator("group_id", "user_id")
    @classmethod
    def normalize_id(cls, value: str, info: ValidationInfo) -> str:
        channel = info.data.get("channel", "onebot")
        value = value.strip()
        if info.field_name == "group_id" and channel in ("onebot", "qq"):
            value = re.sub(rf"^(?:{channel}:group:)+", "", value)
        pattern = _ONEBOT_ID if channel == "onebot" else _CHAT_ID
        if not pattern.fullmatch(value):
            raise ValueError(f"Invalid {info.field_name} for channel {channel}.")
        return value

    @field_validator("label", mode="before")
    @classmethod
    def normalize_label(cls, value: Any) -> Any:
        if isinstance(value, str):
            return " ".join(line.strip() for line in value.splitlines() if line.strip())
        return value

    @property
    def key(self) -> tuple[BotChannel, str, str]:
        return self.channel, self.group_id, self.user_id


class PrivateUserRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: BotChannel = "onebot"
    user_id: str
    label: str = Field(default="", max_length=40)
    muted: bool = False
    allow_media: bool | None = None
    allow_web_tools: bool | None = None
    allow_watchlist: bool | None = None
    allow_help: bool | None = None
    chat_rate_limit_per_hour: int | None = Field(default=None, ge=0, le=500)
    media_daily_limit: int | None = Field(default=None, ge=0, le=100)

    @field_validator("user_id")
    @classmethod
    def normalize_id(cls, value: str, info: ValidationInfo) -> str:
        channel = info.data.get("channel", "onebot")
        value = re.sub(r"^(?:(?:onebot|qq):private:)+", "", value.strip())
        pattern = _ONEBOT_ID if channel == "onebot" else _CHAT_ID
        if not pattern.fullmatch(value):
            raise ValueError(f"Invalid user_id for channel {channel}.")
        return value

    @field_validator("label", mode="before")
    @classmethod
    def normalize_label(cls, value: Any) -> Any:
        return GroupUserRule.normalize_label(value)

    @property
    def key(self) -> tuple[BotChannel, str]:
        return self.channel, self.user_id


class BotControlsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused_channels: list[BotChannel] = Field(default_factory=list)
    onebot_mode_override: OneBotMode | None = None
    onebot_allowed_groups: list[str] | None = None
    onebot_allowed_users: list[str] | None = None
    feishu_allowed_chats: list[str] | None = None
    qq_allowed_chats: list[str] | None = None
    qq_group_help_enabled: bool = True
    qq_private_help_enabled: bool = True
    controls_apply_to_admins: bool = False
    auto_retry_enabled: bool = True
    auto_retry_ttl_minutes: int = Field(default=180, ge=5, le=1440)
    auto_retry_allow_qq_proactive: bool = False
    onebot_friend_auto_approve_keyword: str = Field(default="", repr=False)
    media_admin_only: bool = False
    chat_rate_limit_per_hour: int = Field(default=0, ge=0, le=500)
    media_daily_limit: int = Field(default=0, ge=0, le=100)
    media_max_images_per_turn: int = Field(default=2, ge=1, le=4)
    media_max_files_per_turn: int = Field(default=3, ge=1, le=5)
    group_user_rules: list[GroupUserRule] = Field(default_factory=list, max_length=200)

    private_user_rules: list[PrivateUserRule] = Field(default_factory=list, max_length=200)

    @field_validator("private_user_rules")
    @classmethod
    def unique_private_users(cls, rules: list[PrivateUserRule]) -> list[PrivateUserRule]:
        if len({rule.key for rule in rules}) != len(rules):
            raise ValueError("Duplicate private user rule for (channel, user_id).")
        return rules

    @field_validator("group_user_rules")
    @classmethod
    def unique_group_users(cls, rules: list[GroupUserRule]) -> list[GroupUserRule]:
        if len({rule.key for rule in rules}) != len(rules):
            raise ValueError("Duplicate group user rule for (channel, group_id, user_id).")
        return rules

    def find_group_user_rule(self, chat_id: str, sender_open_id: str) -> GroupUserRule | None:
        user_id = sender_open_id.strip()
        if not chat_id or not user_id:
            return None
        if chat_id.startswith("onebot:group:"):
            key = ("onebot", chat_id.removeprefix("onebot:group:"), user_id)
        elif chat_id.startswith("qq:group:"):
            key = ("qq", chat_id.removeprefix("qq:group:"), user_id)
        elif chat_id.startswith(("onebot:", "qq:")):
            return None
        else:
            key = ("feishu", chat_id, user_id)
        return next((rule for rule in self.group_user_rules if rule.key == key), None)

    def find_private_user_rule(self, chat_id: str, sender_open_id: str) -> PrivateUserRule | None:
        user_id = sender_open_id.strip()
        if not chat_id or not user_id:
            return None
        if chat_id.startswith("onebot:private:"):
            channel = "onebot"
        elif chat_id.startswith(("qq:private:", "qq:c2c:")):
            channel = "qq"
        elif chat_id.startswith(("onebot:", "qq:")):
            return None
        else:
            channel = "feishu"
        return next(
            (rule for rule in self.private_user_rules if rule.key == (channel, user_id)), None,
        )

    def find_user_rule(
        self, chat_id: str, sender_open_id: str,
    ) -> GroupUserRule | PrivateUserRule | None:
        return (
            self.find_group_user_rule(chat_id, sender_open_id)
            or self.find_private_user_rule(chat_id, sender_open_id)
        )

    def is_help_allowed(self, chat_id: str, sender_open_id: str, *, is_admin: bool = False) -> bool:
        if is_admin and not self.controls_apply_to_admins:
            return True
        rule = self.find_user_rule(chat_id, sender_open_id)
        if rule is not None and rule.allow_help is not None:
            return rule.allow_help
        if chat_id.startswith(("onebot:group:", "qq:group:")):
            return self.qq_group_help_enabled
        if chat_id.startswith(("onebot:private:", "qq:private:", "qq:c2c:")):
            return self.qq_private_help_enabled
        return True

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
