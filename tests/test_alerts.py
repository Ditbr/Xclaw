import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from xclaw.channels.onebot import OneBotActionClient, OneBotWebSocketClient
from xclaw.config import Settings
from xclaw.observability.alerts import (
    PUSHPLUS_SEND_URL,
    OfflineAlertTracker,
    PushPlusNotifier,
    build_onebot_alert_tracker,
)
from xclaw.observability.runtime import BotRuntimeReporter

OFFLINE_TITLE = "⚠️ Xclaw 告警：QQ 小号已下线"
RECOVERY_TITLE = "✅ Xclaw 恢复通知：QQ 小号已重新上线"


@pytest.fixture
def clock():
    return Mock(return_value=datetime(2026, 1, 1, tzinfo=UTC))


def advance(clock, seconds):
    clock.return_value += timedelta(seconds=seconds)


def alert_titles(notifier):
    return [call.args[0] for call in notifier.send.await_args_list]


async def test_pushplus_disabled():
    client = AsyncMock()
    notifier = PushPlusNotifier("", client=client)
    assert not notifier.enabled
    assert not await notifier.send("title", "content")
    client.post.assert_not_awaited()


@pytest.mark.parametrize(
    ("topic", "send_options", "template"),
    [("", {}, "markdown"), ("group", {"template": "txt"}, "txt")],
)
async def test_pushplus_payload(topic, send_options, template):
    token = uuid4().hex
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"code": 200})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        notifier = PushPlusNotifier(token, channel="mock-channel", topic=topic, client=client)
        assert notifier.enabled
        assert await notifier.send("title", "content", **send_options)
        assert not client.is_closed

    request, = requests
    assert request.method == "POST"
    assert str(request.url) == PUSHPLUS_SEND_URL
    assert request.headers["content-type"] == "application/json"
    assert "authorization" not in request.headers
    expected = {
        "token": token, "title": "title", "content": "content",
        "template": template, "channel": "mock-channel",
    }
    if topic:
        expected["topic"] = topic
    assert json.loads(request.content) == expected


async def test_pushplus_temporary_client(monkeypatch):
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = httpx.Response(200, json={"code": 200})
    factory = Mock(return_value=client)
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    endpoint = "https://example.test/send"
    notifier = PushPlusNotifier(uuid4().hex, endpoint=endpoint, timeout_seconds=2)
    assert await notifier.send("title", "content")
    factory.assert_called_once_with(timeout=2, trust_env=False)
    assert client.post.await_args.args == (endpoint,)
    client.__aexit__.assert_awaited_once()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, json={"code": 200}),
        httpx.Response(200, json={"code": 503}),
        httpx.Response(200, json=[200]),
        httpx.Response(200, content=b"invalid JSON"),
    ],
)
async def test_pushplus_rejects_unsuccessful_responses(response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        assert not await PushPlusNotifier(uuid4().hex, client=client).send("title", "content")


@pytest.mark.parametrize("error_type", [httpx.ConnectError, OSError])
async def test_pushplus_logs_network_errors_without_token(error_type, caplog):
    token = uuid4().hex

    def fail(_):
        raise error_type(f"Request for {token} failed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        assert not await PushPlusNotifier(token, client=client).send("title", "content")
    assert f"PushPlus delivery failed ({error_type.__name__})" in caplog.text
    assert token not in caplog.text


def test_onebot_alert_settings(monkeypatch, tmp_path):
    token = uuid4().hex
    monkeypatch.setenv("XCLAW_PUSHPLUS_TOKEN", f" {token} ")
    settings = Settings(_env_file=None, data_dir=tmp_path)
    assert token not in repr(settings)
    assert settings.pushplus_channel == "wechat"
    assert settings.pushplus_topic == ""
    assert settings.onebot_offline_alert_seconds == 30
    assert settings.onebot_alert_cooldown_seconds == 3600
    assert build_onebot_alert_tracker(settings) is not None
    assert build_onebot_alert_tracker(Settings(_env_file=None, pushplus_token="  ")) is None


@pytest.mark.parametrize(
    "setting", ["onebot_offline_alert_seconds", "onebot_alert_cooldown_seconds"],
)
@pytest.mark.parametrize("value", [-1, float("inf"), float("nan")])
def test_onebot_alert_intervals_must_be_finite_and_nonnegative(setting, value):
    with pytest.raises(ValidationError, match=setting):
        Settings(_env_file=None, **{setting: value})


async def test_transient_outage_sends_no_alert(tmp_path, clock):
    notifier = Mock(send=AsyncMock())
    tracker = OfflineAlertTracker(notifier, data_dir=tmp_path, now_fn=clock)
    assert not await tracker.note_offline()
    advance(clock, 29)
    assert not await tracker.check()
    assert not await tracker.note_online()
    assert tracker.offline_since is None
    assert not await tracker.check()
    notifier.send.assert_not_awaited()


async def test_outage_grace_cooldown_and_recovery(tmp_path, clock):
    notifier = Mock(send=AsyncMock(return_value=True))
    tracker = OfflineAlertTracker(notifier, data_dir=tmp_path, cooldown_seconds=60, now_fn=clock)
    credential = uuid4().hex
    assert not await tracker.note_offline(f"Connection failed with Bearer {credential}")
    advance(clock, 30)
    assert await tracker.check()
    title, content = notifier.send.await_args.args
    assert title == OFFLINE_TITLE
    assert "北京时间）：2026-01-01 08:00:30" in content
    assert "30 秒" in content
    assert "NapCat WebUI" in content
    assert "Bearer [redacted]" in content
    assert credential not in content

    advance(clock, 59)
    assert not await tracker.note_offline("Still disconnected")
    advance(clock, 1)
    assert await tracker.check()
    advance(clock, 5)
    assert await tracker.note_online()
    title, content = notifier.send.await_args.args
    assert title == RECOVERY_TITLE
    assert "北京时间）：2026-01-01 08:01:35" in content
    assert "95 秒" in content
    assert not await tracker.note_online()
    assert not await tracker.note_offline()
    advance(clock, 30)
    assert await tracker.check()
    assert alert_titles(notifier) == [OFFLINE_TITLE, OFFLINE_TITLE, RECOVERY_TITLE, OFFLINE_TITLE]


async def test_outage_alert_state_survives_restart(tmp_path, clock):
    notifier = Mock(send=AsyncMock(return_value=True))
    data_dir = tmp_path / "data"

    def new_tracker():
        return OfflineAlertTracker(notifier, data_dir=data_dir, grace_seconds=0, now_fn=clock)

    assert await new_tracker().note_offline("Disconnected")
    state_file = data_dir / "runtime" / "alert_onebot.json"
    assert json.loads(state_file.read_text()) == {
        "alerted_for_outage": True,
        "last_alert_at": clock.return_value.isoformat(),
        "last_reason": "Disconnected",
    }

    advance(clock, 5)
    assert not await new_tracker().note_offline("Still disconnected")
    assert await new_tracker().note_online()
    assert "离线时长" not in notifier.send.await_args.args[1]
    assert json.loads(state_file.read_text())["alerted_for_outage"] is False
    assert not await new_tracker().note_online()
    assert alert_titles(notifier) == [OFFLINE_TITLE, RECOVERY_TITLE]


async def test_corrupt_state_and_failed_delivery_allow_retry(tmp_path, clock):
    path = tmp_path / "runtime" / "alert_onebot.json"
    path.parent.mkdir()
    path.write_text("{broken")
    notifier = Mock(send=AsyncMock(side_effect=[False, True, False]))
    tracker = OfflineAlertTracker(
        notifier, data_dir=tmp_path, grace_seconds=0, cooldown_seconds=0, now_fn=clock,
    )
    assert not await tracker.note_offline()
    assert not tracker.alerted_for_outage
    assert tracker.last_alert_at is None
    assert await tracker.check()
    advance(clock, 3600)
    assert not await tracker.check()
    assert await tracker.note_online()
    assert not tracker.alerted_for_outage
    assert json.loads(path.read_text())["alerted_for_outage"] is False
    assert alert_titles(notifier) == [OFFLINE_TITLE, OFFLINE_TITLE, RECOVERY_TITLE]


@pytest.mark.parametrize("clean_close", [False, True])
async def test_onebot_disconnect_alerts_after_grace_and_recovers(
    tmp_path, clock, monkeypatch, clean_close,
):
    notifier = Mock(send=AsyncMock(return_value=True))
    tracker = OfflineAlertTracker(notifier, data_dir=tmp_path, grace_seconds=2, now_fn=clock)
    settings = Settings(_env_file=None, onebot_ws_url="ws://example.test/gateway")
    service = Mock(drain=AsyncMock())
    gateway = OneBotWebSocketClient(
        settings, OneBotActionClient(asyncio.get_running_loop()), service, alerter=tracker,
    )
    reconnected = asyncio.Event()
    hold = asyncio.Event()
    attempts = 0

    async def frames(attempt):
        if attempt == 1 and clean_close:
            return
        if attempt < 3:
            raise OSError("connection lost")
        reconnected.set()
        await hold.wait()
        yield "{}"

    @asynccontextmanager
    async def connect(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise OSError("connection unavailable")
        yield frames(attempts)

    async def sleep(delay):
        advance(clock, delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    task = asyncio.create_task(gateway.run_forever(connect=connect))
    try:
        await asyncio.wait_for(reconnected.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert attempts == 3
    assert alert_titles(notifier) == [OFFLINE_TITLE, RECOVERY_TITLE]
    assert tracker.offline_since is None
    service.drain.assert_awaited_once()


async def test_onebot_heartbeat_account_status_and_cancelled_shutdown(tmp_path, clock):
    notifier = Mock(send=AsyncMock(return_value=True))
    tracker = OfflineAlertTracker(notifier, data_dir=tmp_path, grace_seconds=0, now_fn=clock)
    reporter = BotRuntimeReporter(tmp_path, "onebot")
    settings = Settings(_env_file=None, onebot_ws_url="ws://example.test/gateway")
    gateway = OneBotWebSocketClient(
        settings, OneBotActionClient(asyncio.get_running_loop()), Mock(drain=AsyncMock()),
        alerter=tracker, reporter=reporter,
    )
    offline = asyncio.Event()
    online = asyncio.Event()
    resume = asyncio.Event()
    hold = asyncio.Event()

    async def frames():
        heartbeat = {"post_type": "meta_event", "meta_event_type": "heartbeat"}
        for status in (None, {"online": 0}, {"online": False}):
            yield json.dumps({**heartbeat, "status": status})
        offline.set()
        await resume.wait()
        yield json.dumps({**heartbeat, "status": {"online": True}})
        online.set()
        await hold.wait()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield frames()

    task = asyncio.create_task(gateway.run_forever(connect=connect))
    try:
        await asyncio.wait_for(offline.wait(), timeout=2)
        assert alert_titles(notifier) == [OFFLINE_TITLE]
        assert "OneBot 心跳回报账号已离线" in notifier.send.await_args.args[1]
        reporter.flush()
        assert json.loads(reporter.path.read_text())["connected"] is True
        resume.set()
        await asyncio.wait_for(online.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert alert_titles(notifier) == [OFFLINE_TITLE, RECOVERY_TITLE]
    assert tracker.offline_since is None
