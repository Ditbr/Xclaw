"""Extension hooks for trusted, locally configured OneBot plugins."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from xclaw.channels.onebot import OneBotAPIMessenger
    from xclaw.config import Settings
    from xclaw.storage.db import Database
    from xclaw.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OneBotPluginContext:
    """Shared service helpers available to trusted plugins."""

    db: Database
    settings: Settings
    messenger: OneBotAPIMessenger

    def is_admin(self, sender_id: str) -> bool:
        return bool(sender_id and sender_id in self.settings.onebot_admin_user_id_set)

    def local_group_members(self, group_id: int) -> list[dict[str, Any]]:
        legacy = self.db.list_qq_group_members(f"onebot:{group_id}", limit=-1)
        prefixed = self.db.list_qq_group_members(f"onebot:group:{group_id}", limit=-1)
        members = {row["member_openid"]: row for row in prefixed}
        members.update({row["member_openid"]: row for row in legacy})
        return list(members.values())

    async def group_member_aliases(self, group_id: int) -> dict[str, str]:
        """Return registered aliases indexed by user ID."""
        try:
            local = await asyncio.to_thread(self.local_group_members, group_id)
        except SQLiteError:
            logger.warning("Could not read OneBot group aliases", exc_info=True)
            return {}
        return {row["member_openid"]: row["alias"] for row in local if row["alias"]}

    async def live_group_members(
        self, group_id: int, *, no_cache: bool = False,
    ) -> list[dict[str, Any]]:
        members = await self.messenger.get_group_member_list(group_id, no_cache=no_cache)
        aliases = await self.group_member_aliases(group_id)
        for member in members:
            member["alias"] = aliases.get(member["user_id"], "")
            member["display_name"] = member["alias"] or member["display_name"]
        return members

    @staticmethod
    def sanitize_member_tool_data(member: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value.replace("[", "［") if isinstance(value, str) else value
            for key, value in member.items() if key != "shut_up_timestamp"
        }


class OneBotPlugin:
    """Override any hooks needed by a plugin. All hooks are optional."""

    name: str = "onebot_plugin"

    def init_storage(self, db: Database) -> None:
        pass

    def fallback_aliases(self, ctx: OneBotPluginContext) -> dict[str, str]:
        """Return mention aliases mapped to OneBot user ID strings."""
        return {}

    def extra_prompt(self, ctx: OneBotPluginContext) -> str:
        return ""

    def extra_casual_help(self, ctx: OneBotPluginContext) -> str:
        return ""

    def register_tools(
        self, registry: ToolRegistry, chat_id: str, sender_open_id: str, ctx: OneBotPluginContext,
    ) -> None:
        pass

    async def handle_message(
        self, ctx: OneBotPluginContext, *, chat_id: str, group_id: str, sender_id: str,
        sender_name: str, text: str, is_admin: bool, is_group: bool,
    ) -> str | None:
        """Return a reply to consume the event, or None to continue normal dispatch."""
        return None


_HOOK_NAMES = (
    "init_storage", "fallback_aliases", "extra_prompt", "extra_casual_help",
    "register_tools", "handle_message",
)


def _is_plugin(plugin: Any) -> bool:
    if isinstance(plugin, type):
        return False
    name = getattr(plugin, "name", None)
    if not isinstance(name, str) or not name.strip():
        return False
    hooks = [getattr(plugin, hook_name, None) for hook_name in _HOOK_NAMES]
    return any(callable(hook) for hook in hooks) and all(
        hook is None or callable(hook) for hook in hooks
    )


def _load_plugin_file(path: Path, settings: Settings) -> list[OneBotPlugin]:
    module_name = f"_xclaw_onebot_plugin_{uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot import OneBot plugin file {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        if hasattr(module, "create_plugins"):
            candidates = module.create_plugins(settings)
        elif hasattr(module, "create_plugin"):
            candidates = (module.create_plugin(settings),)
        elif hasattr(module, "PLUGINS"):
            candidates = module.PLUGINS
        elif hasattr(module, "PLUGIN"):
            candidates = (module.PLUGIN,)
        else:
            logger.warning("No OneBot plugin entrypoint found in %s", path)
            return []
        if not isinstance(candidates, Iterable) or isinstance(candidates, (str, bytes, dict)):
            logger.warning("Invalid OneBot plugin collection in %s", path)
            return []
        plugins = []
        for candidate in candidates:
            try:
                if _is_plugin(candidate):
                    plugins.append(candidate)
                else:
                    logger.warning("Invalid OneBot plugin object in %s", path)
            except (Exception, SystemExit):
                logger.exception("Could not validate OneBot plugin object in %s", path)
        return plugins
    except (Exception, SystemExit):
        sys.modules.pop(module_name, None)
        raise


def load_onebot_plugins(
    paths: Sequence[str | Path], *, settings: Settings,
) -> list[OneBotPlugin]:
    """Load trusted Python files in order, sorting files within each directory.

    A module can expose a factory named create_plugins or create_plugin, or
    provide instances through PLUGINS or PLUGIN.
    """
    plugins = []
    for raw_path in paths:
        try:
            path = Path(raw_path).expanduser()
            if path.is_dir():
                files = sorted(path.glob("*.py"))
            elif path.is_file() and path.suffix == ".py":
                files = [path]
            else:
                logger.warning("OneBot plugin path is missing or unsupported: %s", path)
                continue
        except (OSError, ValueError, RuntimeError):
            logger.exception("Could not inspect OneBot plugin path %s", raw_path)
            continue
        for file in files:
            try:
                if file.name.startswith("_") or not file.is_file():
                    continue
                plugins.extend(_load_plugin_file(file, settings))
            except (Exception, SystemExit):
                logger.exception("Could not load OneBot plugin file %s", file)
    return plugins
