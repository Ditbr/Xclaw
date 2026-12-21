"""Exercise the public OneBot plugin hooks through local files and message dispatch."""

import asyncio
import json
from textwrap import dedent
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel
from test_agent import ScriptedRouter, call_chunks, choice
from test_onebot import BOT, GROUP, USER, message, replies
from test_onebot import wire as wire
from test_onebot import workspace as workspace

from xclaw.channels.onebot import OneBotService
from xclaw.channels.onebot_plugins import OneBotPlugin, OneBotPluginContext, load_onebot_plugins
from xclaw.config import ONEBOT_REPLY_PREFIX_KEY, Settings
from xclaw.observability.controls import (
    BotControlsPolicy,
    GroupUserRule,
    PrivateUserRule,
    save_bot_controls,
)


def write_plugin(path, source):
    path.write_text(dedent(source), encoding="utf-8")
    return path


def test_loader_entrypoints_and_directory_order(tmp_path, caplog):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    write_plugin(plugins / "b.py", """
        from dataclasses import dataclass
        from xclaw.channels.onebot_plugins import OneBotPlugin

        @dataclass
        class Example(OneBotPlugin):
            name: str

        def create_plugin(settings):
            return Example(settings.onebot_mode)

        PLUGINS = [Example('ignored')]
        PLUGIN = Example('ignored')
    """)
    write_plugin(plugins / "a.py", """
        from xclaw.channels.onebot_plugins import OneBotPlugin

        class Example(OneBotPlugin):
            def __init__(self, name):
                self.name = name

        def create_plugins(settings):
            return [Example('first'), Example('second')]

        def create_plugin(settings):
            raise AssertionError('lower-priority entrypoint')
    """)
    write_plugin(plugins / "c.py", """
        from xclaw.channels.onebot_plugins import OneBotPlugin

        class Example(OneBotPlugin):
            name = 'collection'

        PLUGINS = [Example()]
        PLUGIN = None
    """)
    write_plugin(plugins / "_ignored.py", "raise AssertionError('must be skipped')")
    write_plugin(plugins / "ignored.txt", "raise AssertionError('must be skipped')")
    (plugins / "nested.py").mkdir()
    single = write_plugin(tmp_path / "single.py", """
        class Example:
            name = 'single'

            def extra_prompt(self, ctx):
                return 'extension prompt'

        PLUGIN = Example()
    """)
    settings = Settings(_env_file=None, onebot_mode="full")
    loaded = load_onebot_plugins([str(plugins), single], settings=settings)
    assert [plugin.name for plugin in loaded] == ["first", "second", "full", "collection", "single"]
    assert loaded[-1].extra_prompt(None) == "extension prompt"
    assert "_ignored.py" not in caplog.text
    assert "ignored.txt" not in caplog.text


def test_loader_survives_missing_broken_and_invalid_plugins(tmp_path, caplog):
    write_plugin(tmp_path / "a_syntax.py", "invalid python syntax")
    write_plugin(tmp_path / "b_import.py", "raise RuntimeError('import failed')")
    write_plugin(tmp_path / "c_factory.py", """
        def create_plugin(settings):
            raise ValueError('factory failed')
    """)
    write_plugin(tmp_path / "d_empty.py", "VALUE = 1")
    write_plugin(tmp_path / "e_invalid.py", """
        class MissingName:
            def extra_prompt(self, ctx):
                return 'invalid'

        class MissingHooks:
            name = 'invalid'

        class InvalidHook:
            name = 'invalid'
            init_storage = 1

            def extra_prompt(self, ctx):
                return 'invalid'

        PLUGINS = [None, MissingName(), MissingHooks(), InvalidHook(), MissingName]
    """)
    write_plugin(tmp_path / "f_exit.py", "raise SystemExit(1)")
    write_plugin(tmp_path / "g_invalid_collection.py", "PLUGINS = 'invalid'")
    write_plugin(tmp_path / "z_valid.py", """
        from xclaw.channels.onebot_plugins import OneBotPlugin

        class Example(OneBotPlugin):
            name = 'valid'

        PLUGINS = [None, Example()]
    """)
    loaded = load_onebot_plugins(
        [tmp_path / "missing.py", tmp_path], settings=Settings(_env_file=None),
    )
    assert [plugin.name for plugin in loaded] == ["valid"]
    for filename in (
        "missing.py", "a_syntax.py", "b_import.py", "c_factory.py", "d_empty.py",
        "e_invalid.py", "f_exit.py", "g_invalid_collection.py", "z_valid.py",
    ):
        assert filename in caplog.text


async def test_load_from_environment_and_explicit_override(workspace, wire, tmp_path, monkeypatch):
    db, settings, _ = workspace
    messenger, socket = wire
    file = write_plugin(tmp_path / "example.py", """
        class Example:
            name = 'example'

            def init_storage(self, db):
                with db.connect() as conn:
                    conn.execute('CREATE TABLE IF NOT EXISTS plugin_example (value TEXT)')

            async def handle_message(self, ctx, **kwargs):
                if kwargs['text'] == '/example':
                    return 'loaded example'

        PLUGIN = Example()
    """)
    monkeypatch.setenv("XCLAW_ONEBOT_PLUGIN_PATHS", json.dumps([str(file)]))
    settings = Settings(_env_file=None, data_dir=settings.data_dir, vault_dir=settings.vault_dir)
    assert settings.onebot_plugin_paths == [str(file)]
    router = ScriptedRouter([])
    service = OneBotService(db, settings, messenger, router=router, plugins=[])
    with db.connect() as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE name='plugin_example'",
        ).fetchone() is None
    assert await service.handle_event(message(1, "/help"))
    service = OneBotService(db, settings, messenger, router=router)
    with db.connect() as conn:
        conn.execute("INSERT INTO plugin_example VALUES ('stored')")
    assert await service.handle_event(message(2, "/example"))
    assert replies(socket)[-1] == "loaded example"
    OneBotService(db, settings, messenger, router=router)
    with db.connect() as conn:
        assert conn.execute("SELECT value FROM plugin_example").fetchone()[0] == "stored"
    assert not router.requests


async def test_context_member_helpers(workspace, wire):
    db, settings, _ = workspace
    messenger, socket = wire
    settings.onebot_admin_user_ids = str(USER)
    ctx = OneBotPluginContext(db, settings, messenger)
    assert ctx.is_admin(str(USER))
    assert not ctx.is_admin(str(USER + 1))
    assert not ctx.is_admin("")
    db.set_qq_group_member_name(f"onebot:{GROUP}", str(USER), "[registered]")
    db.set_qq_group_member_name(f"onebot:group:{GROUP}", str(USER), "older alias")
    db.set_qq_group_member_name(f"onebot:group:{GROUP}", str(USER + 1), "second alias")
    db.set_qq_group_member_name(f"onebot:{GROUP + 1}", str(USER), "outside")
    assert {row["member_openid"] for row in ctx.local_group_members(GROUP)} == {
        str(USER), str(USER + 1),
    }
    assert await ctx.group_member_aliases(GROUP) == {
        str(USER): "[registered]", str(USER + 1): "second alias",
    }
    socket.respond = lambda action, params: [
        {"user_id": USER, "nickname": "[nickname]", "shut_up_timestamp": 123},
        {"user_id": USER + 2, "card": "Member", "age": 20},
    ]
    first, second = await ctx.live_group_members(GROUP, no_cache=True)
    assert first["display_name"] == first["alias"] == "[registered]"
    assert second["display_name"] == "Member"
    assert second["alias"] == ""
    sanitized = ctx.sanitize_member_tool_data(first)
    assert sanitized["display_name"] == "［registered]"
    assert sanitized["nickname"] == "［nickname]"
    assert "shut_up_timestamp" not in sanitized
    assert "shut_up_timestamp" in first and first["nickname"] == "[nickname]"
    assert ctx.sanitize_member_tool_data(second)["age"] == 20
    assert socket.requests == [("get_group_member_list", {"group_id": GROUP, "no_cache": True})]


async def test_plugin_fallback_mentions_preserve_local_and_live_precedence(workspace, wire):
    db, settings, _ = workspace
    messenger, socket = wire

    class First(OneBotPlugin):
        def fallback_aliases(self, ctx):
            return {"Remote": str(USER + 3), "Local": str(USER + 4)}

    class Second(OneBotPlugin):
        def fallback_aliases(self, ctx):
            return {" Live ": str(USER + 5), "@Other": str(USER + 6), "bad": "all"}

    OneBotService(db, settings, messenger, plugins=[First(), Second()])
    db.set_qq_group_member_name(f"onebot:{GROUP}", str(USER), "Local")
    socket.respond = lambda action, params: [
        {"user_id": USER + 1, "nickname": "Live", "card": "Card"},
    ]
    await messenger.get_group_member_list(GROUP)
    messenger.register_incoming(
        "msg", target_type="group", target_id=GROUP, qq_msg_id=1, sender_id=str(USER),
    )
    await asyncio.to_thread(
        messenger.reply_text, "msg",
        "[[at:REMOTE]] [[at:local]] [[at:live]] [[at:Other]] [[at:bad]] [[at:me]]",
    )
    assert [part["data"]["qq"] for part in socket.requests[-1][1]["message"]
            if part["type"] == "at"] == [
        str(USER + 3), str(USER), str(USER + 1), str(USER + 6), str(USER),
    ]
    assert "@bad" in replies(socket)[-1]
    messenger.set_fallback_aliases({})
    assert not messenger._mention(GROUP, "Remote", str(USER))


class NoArguments(BaseModel):
    pass


class ExamplePlugin(OneBotPlugin):
    name = "example"

    def extra_prompt(self, ctx):
        return "Extension system guidance."

    def extra_casual_help(self, ctx):
        return "Extension help."

    def register_tools(self, registry, chat_id, sender_open_id, ctx):
        async def extension_status(args):
            return {"chat": chat_id, "admin": ctx.is_admin(sender_open_id)}

        registry.register("extension_status", "Get extension status", NoArguments, extension_status)


@pytest.mark.parametrize("mode", ["casual", "full"])
@pytest.mark.parametrize("scope", ["admin", "private", "group"])
async def test_plugin_prompt_help_and_tools(workspace, wire, mode, scope):
    db, settings, _ = workspace
    messenger, socket = wire
    settings.onebot_mode = mode
    settings.onebot_admin_user_ids = str(USER)
    router = ScriptedRouter([
        call_chunks("extension_status", "{}", "status"),
        [choice({"content": "done"}, "stop")],
    ])
    service = OneBotService(db, settings, messenger, router=router, plugins=[ExamplePlugin()])
    group = GROUP if scope == "group" else None
    user = USER if scope == "admin" else USER + 1
    body = f"[CQ:at,qq={BOT}] status" if group else "status"
    assert await service.handle_event(message(1, body, user=user, group=group))
    messages, options = router.requests[0]
    assert "Extension system guidance." in messages[0]["content"]
    names = {tool["function"]["name"] for tool in options["tools"]}
    assert "extension_status" in names
    assert ("list_onebot_groups" in names) == (scope == "admin")
    assert ("get_group_members" in names) == (scope == "group")
    [result] = [msg for msg in router.requests[1][0] if msg["role"] == "tool"]
    assert json.loads(result["content"])["result"] == {
        "chat": f"onebot:group:{group}" if group else f"onebot:private:{user}",
        "admin": scope == "admin",
    }
    assert await service.handle_event(message(2, "/help", user=user))
    assert ("Extension help." in replies(socket)[-1]) == (mode == "casual")


class RecordingPlugin(OneBotPlugin):
    def __init__(self, name="recording", reply=None):
        self.name = name
        self.reply = reply
        self.messages = []

    async def handle_message(self, ctx, **kwargs):
        self.messages.append(kwargs)
        if kwargs["text"] == "/example":
            return self.reply
        return None


@pytest.mark.parametrize("mode", ["casual", "full"])
@pytest.mark.parametrize("group", [None, GROUP])
async def test_handle_message_short_circuits_and_passes_through(workspace, wire, group, mode):
    db, settings, _ = workspace
    messenger, socket = wire
    settings.onebot_mode = mode
    settings.onebot_admin_user_ids = str(USER)
    db.set_app_setting(ONEBOT_REPLY_PREFIX_KEY, "[bot]")
    first = RecordingPlugin("first")
    middle = RecordingPlugin("middle", "plugin reply")
    last = RecordingPlugin("last")
    router = ScriptedRouter([[choice({"content": "LLM reply"}, "stop")]])
    service = OneBotService(db, settings, messenger, router=router, plugins=[first, middle, last])
    prefix = f"[CQ:at,qq={BOT}] " if group else ""
    event = message(1, prefix + "/example", group=group, card="Member")
    assert await service.handle_event(event)
    assert not await service.handle_event(event)
    expected = {
        "chat_id": f"onebot:group:{group}" if group else f"onebot:private:{USER}",
        "group_id": str(group) if group else "", "sender_id": str(USER),
        "sender_name": "Member", "text": "/example", "is_admin": True, "is_group": bool(group),
    }
    assert first.messages == middle.messages == [expected]
    assert not last.messages and not router.requests
    assert replies(socket) == ["[bot]\nplugin reply"]
    assert await service.handle_event(message(2, prefix + "ordinary message", group=group))
    assert len(last.messages) == 1 and len(router.requests) == 1
    assert replies(socket)[-1].endswith("LLM reply")


@pytest.mark.parametrize("mode", ["casual", "full"])
async def test_plugins_respect_access_controls(workspace, wire, mode):
    db, settings, _ = workspace
    messenger, socket = wire
    settings.onebot_mode = mode
    user, group = 10001, 20001
    settings.onebot_allowed_users = str(user)
    settings.onebot_allowed_groups = str(group)
    plugin = RecordingPlugin(reply="plugin reply")
    router = ScriptedRouter([])
    service = OneBotService(db, settings, messenger, router=router, plugins=[plugin])
    group_text = f"[CQ:at,qq={BOT}] /example"
    assert not await service.handle_event(message(1, "/example", user=user + 1))
    assert not await service.handle_event(message(2, group_text, user=user, group=group + 1))
    assert not await service.handle_event(message(3, "/example", user=user, group=group))
    save_bot_controls(db, BotControlsPolicy(
        group_user_rules=[GroupUserRule(group_id=str(group), user_id=str(user), muted=True)],
        private_user_rules=[PrivateUserRule(user_id=str(user), muted=True)],
    ))
    assert not await service.handle_event(message(4, "/example", user=user))
    assert not await service.handle_event(message(5, group_text, user=user, group=group))
    save_bot_controls(db, BotControlsPolicy(paused_channels=["onebot"]))
    assert not await service.handle_event(message(6, "/example", user=user))
    assert not await service.handle_event(message(7, group_text, user=user, group=group))
    save_bot_controls(db, BotControlsPolicy(onebot_allowed_groups=[str(group + 1)]))
    assert not await service.handle_event(message(8, group_text, user=user, group=group))
    assert not plugin.messages and not socket.requests and not router.requests
    save_bot_controls(db, BotControlsPolicy())
    assert await service.handle_event(message(9, group_text, user=user, group=group))
    assert len(plugin.messages) == 1
    assert replies(socket) == ["plugin reply"]


async def test_plugin_hook_exceptions_are_isolated(workspace, wire, caplog):
    db, settings, _ = workspace
    messenger, socket = wire

    class Broken(OneBotPlugin):
        name = "broken"

        def fail(self, *args, **kwargs):
            raise RuntimeError("fixture failure")

        init_storage = fallback_aliases = extra_prompt = extra_casual_help = register_tools = fail
        async def handle_message(self, *args, **kwargs):
            self.fail()

    router = ScriptedRouter([[choice({"content": "normal reply"}, "stop")]])
    service = OneBotService(
        db, settings, messenger, router=router,
        plugins=[Broken(), ExamplePlugin(), RecordingPlugin(reply="working reply")],
    )
    assert await service.handle_event(message(1, "/example"))
    assert await service.handle_event(message(2, "ordinary message"))
    assert await service.handle_event(message(3, "/help"))
    assert "working reply" in replies(socket)
    assert "normal reply" in replies(socket)
    assert "Extension help." in replies(socket)[-1]
    messages, options = router.requests[0]
    assert "Extension system guidance." in messages[0]["content"]
    assert "extension_status" in {tool["function"]["name"] for tool in options["tools"]}
    for diagnostic in (
        "initialize storage", "fallback aliases", "extra_prompt", "extra_casual_help",
        "handle message", "register tools",
    ):
        assert diagnostic in caplog.text


async def test_concurrent_duplicate_plugin_dispatch_and_empty_reply(workspace, wire, monkeypatch):
    db, settings, _ = workspace
    messenger, _ = wire
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowPlugin(OneBotPlugin):
        async def handle_message(self, ctx, **kwargs):
            entered.set()
            await release.wait()
            return ""

    router = ScriptedRouter([])
    service = OneBotService(db, settings, messenger, router=router, plugins=[SlowPlugin()])
    send = AsyncMock()
    monkeypatch.setattr(service._service, "_send_text", send)
    event = message(1, "/example")
    first = asyncio.create_task(service.handle_event(event))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not await service.handle_event(event)
    finally:
        release.set()
        assert await first
    send.assert_awaited_once_with(f"onebot:private:{USER}:1", "")
    assert not router.requests
