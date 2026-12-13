"""Offline coverage for shared assistant hooks and the multi-channel runner."""

import asyncio
import json
import signal
from collections import Counter
from contextlib import asynccontextmanager
from unittest.mock import Mock

import httpx
import pytest
from test_agent import ScriptedRouter, call_chunks, choice
from test_feishu import Messenger

from xclaw.channels import AssistantService, BaseChannelPlugin, ChannelMessenger, feishu, runner
from xclaw.channels.qq import QQBotService
from xclaw.config import Settings
from xclaw.observability.runtime import BotRuntimeReporter
from xclaw.pipeline.heartbeat import Heartbeat
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None, data_dir=tmp_path / "data", vault_dir=tmp_path / "vault",
        feishu_app_id="", feishu_app_secret="", feishu_reply_prefix="",
        qq_app_id="", qq_app_secret="", onebot_ws_url="", onebot_mode="casual",
    )


@pytest.fixture
def workspace(settings):
    db = Database(settings.db_path)
    db.init_schema()
    return db, MarkdownVault(settings.vault_dir)


def test_feishu_aliases_and_qq_plugin_forwarding(workspace, settings):
    assert feishu.FeishuBotService is AssistantService
    assert feishu.FeishuMessenger is ChannelMessenger

    db, vault = workspace
    plugin = BaseChannelPlugin()
    service = QQBotService(db, settings, Mock(), vault=vault, plugins=[plugin])
    assert service._service._plugins == (plugin,)


async def test_plugins_register_tools_and_append_prompt_context(workspace, settings):
    db, vault = workspace
    calls = []

    async def result(arguments):
        return "tool result"

    def register_extra(registry, chat_id, sender):
        calls.append(("extra", chat_id, sender))
        registry.register_external("extra_tool", "An example tool", {"type": "object"}, result)

    class Plugin(BaseChannelPlugin):
        def register_tools(self, registry, chat_id, sender_open_id):
            calls.append(("plugin", chat_id, sender_open_id))
            registry.register_external("plugin_tool", "Plugin tool", {"type": "object"}, result)

        def prompt_context(self, chat_id, sender_open_id):
            return f"Plugin context for {chat_id} and {sender_open_id}"

    model = ScriptedRouter([
        call_chunks("plugin_tool", "{}", "call_plugin"),
        [choice({"content": "Done"}, "stop")],
    ])
    service = AssistantService(
        db, settings, Messenger(), vault=vault, router=model, extra_tools_registrar=register_extra,
        prompt_context_provider=lambda *_: "Existing context",
        plugins=[BaseChannelPlugin(), Plugin()], enable_knowledge_tools=False,
        enable_web_tools=False, enable_watchlist=False, enable_memory=False,
    )
    assert await service._run_agent("chat", "Test the tool", sender_open_id="sender") == "Done"
    messages, options = model.requests[0]
    assert "Existing context\n\nPlugin context for chat and sender" in messages[0]["content"]
    assert [tool["function"]["name"] for tool in options["tools"]] == ["extra_tool", "plugin_tool"]
    assert calls == [("extra", "chat", "sender"), ("plugin", "chat", "sender")]
    assert json.loads(model.requests[1][0][-1]["content"]) == {"ok": True, "result": "tool result"}


@pytest.mark.parametrize(
    ("chat_id", "is_group"), [("qq:group:1", True), ("onebot:group:1", True), ("oc_chat", False)],
)
async def test_plugin_short_circuits_commands_and_records_reply(
    workspace, settings, chat_id, is_group,
):
    db, vault = workspace
    calls = []

    class ReplyPlugin(BaseChannelPlugin):
        async def handle_message(self, **message):
            calls.append(message)
            return "Handled"

    def unexpected(*args, **kwargs):
        pytest.fail("The plugin should short-circuit this hook")

    class LaterPlugin(BaseChannelPlugin):
        handle_message = unexpected

    messenger = Messenger()
    service = AssistantService(
        db, settings, messenger, vault=vault, extra_tools_registrar=unexpected,
        plugins=[BaseChannelPlugin(), ReplyPlugin(), LaterPlugin()],
    )
    reporter = BotRuntimeReporter(settings.data_dir, "feishu")
    service.attach_reporter(reporter)
    event = {"chat_id": chat_id, "message_id": "m1", "sender_open_id": "sender"}
    assert not await service.handle_text_message(text="   ", **event)
    assert await service.handle_text_message(text=" @_user_1 /collect  ", **event)
    assert not await service.handle_text_message(text="/collect", **event)
    assert calls == [{**event, "text": "/collect", "is_group": is_group, "has_attachment": False}]
    assert messenger.texts == [("m1", "Handled")]
    assert not service._background_tasks
    reporter.flush()
    state = json.loads(reporter.path.read_text())
    assert state["messages_received"] == state["messages_replied"] == 1


def test_detect_and_resolve_configured_channels(settings):
    settings.feishu_app_id = " "
    settings.feishu_app_secret = "offline"
    assert runner.detect_configured_channels(settings) == []
    with pytest.raises(ValueError, match=r"No bot channels are configured in \.env"):
        runner.resolve_channels(settings)
    with pytest.raises(ValueError, match="XCLAW_FEISHU_APP_ID and XCLAW_FEISHU_APP_SECRET"):
        runner.resolve_channels(settings, "feishu")
    with pytest.raises(ValueError, match="XCLAW_QQ_APP_ID and XCLAW_QQ_APP_SECRET"):
        runner.resolve_channels(settings, "qq")
    with pytest.raises(ValueError, match="XCLAW_ONEBOT_WS_URL"):
        runner.resolve_channels(settings, "onebot")
    with pytest.raises(ValueError, match="Unsupported bot channel"):
        runner.resolve_channels(settings, "unknown")

    settings.feishu_app_id = " offline-app "
    settings.qq_app_id = "offline-app"
    settings.qq_app_secret = "offline"
    settings.onebot_ws_url = " ws://example.test:3001 "
    for requested in (None, "", " AuTo "):
        assert runner.resolve_channels(settings, requested) == ["feishu", "qq", "onebot"]
    assert runner.detect_configured_channels(settings) == ["feishu", "qq", "onebot"]
    assert runner.resolve_channels(settings, " OneBot, qq, ONEBOT ") == ["onebot", "qq"]
    with pytest.raises(ValueError, match="Unsupported bot channel"):
        runner.resolve_channels(settings, "onebot,")
    settings.onebot_ws_url = "https://example.test"
    assert "onebot" in runner.detect_configured_channels(settings)
    with pytest.raises(ValueError, match="XCLAW_ONEBOT_WS_URL"):
        runner.resolve_channels(settings, "onebot")


def test_runner_shares_loop_and_embeddings_and_isolates_gateway_failures(
    workspace, settings, monkeypatch,
):
    pytest.importorskip("websockets")
    db, vault = workspace
    settings.feishu_app_id = settings.qq_app_id = "offline-app"
    settings.feishu_app_secret = settings.qq_app_secret = "offline"
    settings.onebot_ws_url = "ws://example.test:3001"
    _, sdk_ws, _ = asyncio.run(feishu._load_feishu_sdk())
    previous_loop = sdk_ws.loop
    previous_signal = signal.getsignal(signal.SIGTERM)
    starts = Counter()
    closed = Counter()
    loops = []
    provider_refs = []
    heartbeat_intervals = []
    embedding_provider = object()
    onebot_online = asyncio.Event()
    feishu_online = asyncio.Event()
    heartbeat_started = asyncio.Event()
    ended_after_retries = False

    def note_start(channel):
        starts[channel] += 1
        loops.append(asyncio.get_running_loop())

    @asynccontextmanager
    async def embeddings(current_settings, current_db):
        assert current_settings is settings and current_db is db
        note_start("embeddings")
        watchdog = loops[-1].call_later(5, signal.raise_signal, signal.SIGTERM)
        try:
            yield embedding_provider
        finally:
            watchdog.cancel()
            closed["embeddings"] += 1

    monkeypatch.setattr(runner, "configured_embeddings", embeddings)
    monkeypatch.setattr(runner, "build_onebot_alert_tracker", lambda _: None)

    original_builder = runner.build_feishu_ws_client

    def build_feishu(*args):
        provider_refs.append(args[4]._embed_provider)
        return original_builder(*args)

    async def discover(self, url, *, headers, json):
        note_start("discovery")
        assert json == {"AppID": "offline-app", "AppSecret": "offline"}
        return httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"code": 0, "data": {"URL": "wss://example.test/gateway"}},
        )

    async def connect_feishu(self):
        note_start("feishu")
        assert sdk_ws.loop is asyncio.get_running_loop()
        assert self._get_conn_url() == "wss://example.test/gateway"
        asyncio.create_task(self._receive_message_loop())

    async def receive_feishu(self):
        assert self._auto_reconnect is False
        if starts["feishu"] == 1:
            await onebot_online.wait()
            raise RuntimeError("offline Feishu failure")
        feishu_online.set()
        await asyncio.Future()

    async def ping_feishu(self):
        try:
            await asyncio.Future()
        finally:
            closed["ping"] += 1

    async def disconnect_feishu(self):
        closed["feishu"] += 1

    async def run_qq(self, *, connect):
        nonlocal ended_after_retries
        note_start("qq")
        provider_refs.append(self._service._service._embed_provider)
        if starts["qq"] == 1:
            await onebot_online.wait()
            raise RuntimeError("offline QQ failure")
        try:
            self._reporter.mark_connected()
            await feishu_online.wait()
            await heartbeat_started.wait()
            ended_after_retries = True
            signal.raise_signal(signal.SIGTERM)
            await asyncio.Future()
        finally:
            closed["qq"] += 1

    async def run_onebot(self, *, connect):
        note_start("onebot")
        provider_refs.append(self._service._service._embed_provider)
        try:
            self._reporter.mark_connected()
            onebot_online.set()
            await asyncio.Future()
        finally:
            closed["onebot"] += 1

    async def heartbeat(self, *, interval_minutes, **kwargs):
        note_start("heartbeat")
        heartbeat_intervals.append(interval_minutes)
        heartbeat_started.set()
        try:
            await asyncio.Future()
        finally:
            closed["heartbeat"] += 1

    monkeypatch.setattr(runner, "build_feishu_ws_client", build_feishu)
    monkeypatch.setattr(httpx.AsyncClient, "post", discover)
    monkeypatch.setattr(sdk_ws.Client, "_connect", connect_feishu)
    monkeypatch.setattr(sdk_ws.Client, "_receive_message_loop", receive_feishu)
    monkeypatch.setattr(sdk_ws.Client, "_ping_loop", ping_feishu)
    monkeypatch.setattr(sdk_ws.Client, "_disconnect", disconnect_feishu)
    monkeypatch.setattr(runner.QQWebSocketClient, "run_forever", run_qq)
    monkeypatch.setattr(runner.OneBotWebSocketClient, "run_forever", run_onebot)
    monkeypatch.setattr(Heartbeat, "run_forever", heartbeat)

    runner.run_all_bots(
        settings, db, vault, channels=["onebot", "qq", "feishu"],
        with_heartbeat=True, interval_minutes=5,
    )
    assert ended_after_retries
    assert starts == {
        "embeddings": 1, "discovery": 2, "feishu": 2, "qq": 2, "onebot": 1, "heartbeat": 1,
    }
    assert closed == {"feishu": 2, "ping": 2, "qq": 1, "onebot": 1, "heartbeat": 1, "embeddings": 1}
    [loop] = set(loops)
    assert loop.is_closed()
    assert provider_refs == [embedding_provider] * 4
    assert heartbeat_intervals == [5]
    assert sdk_ws.loop is previous_loop
    assert signal.getsignal(signal.SIGTERM) is previous_signal

    for channel, failure in (
        ("feishu", "offline Feishu failure"), ("qq", "offline QQ failure"), ("onebot", None),
    ):
        state = json.loads((settings.data_dir / "runtime" / f"bot_{channel}.json").read_text())
        assert state["channel"] == channel
        assert state["status"] == "offline" and not state["connected"]
        assert state["active_tasks"] == 0
        assert state["with_heartbeat"] is (channel == "feishu")
        assert state["last_error"] == failure
        assert state["active_errors_count"] == 0


def test_casual_onebot_only_skips_embeddings(workspace, settings, monkeypatch):
    pytest.importorskip("websockets")
    db, vault = workspace
    settings.onebot_ws_url = "ws://example.test:3001"
    started = []

    def no_embeddings(*args):
        pytest.fail("Casual OneBot should not open the embedding provider")

    async def run_onebot(self, *, connect):
        started.append(self._service._service._embed_provider)
        signal.raise_signal(signal.SIGINT)
        await asyncio.Future()

    monkeypatch.setattr(runner, "configured_embeddings", no_embeddings)
    monkeypatch.setattr(runner.OneBotWebSocketClient, "run_forever", run_onebot)
    runner.run_all_bots(settings, db, vault)
    assert started == [None]
    assert sorted(path.name for path in (settings.data_dir / "runtime").iterdir()) == [
        "bot_onebot.json",
    ]
