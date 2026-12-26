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
from xclaw.observability import alerts
from xclaw.observability import app as dashboard
from xclaw.observability.alerts import (
    PUSHPLUS_SEND_URL,
    DiagnosticAlertTracker,
    OfflineAlertTracker,
    PushPlusNotifier,
    build_diagnostic_alert_tracker,
    build_onebot_alert_tracker,
    run_diagnostic_alert_loop,
)
from xclaw.observability.runtime import BotRuntimeReporter
from xclaw.storage.db import Database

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


def test_diagnostic_alert_settings_and_factory(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, pushplus_token="")
    assert settings.dashboard_alert_enabled is True
    assert settings.dashboard_alert_interval_seconds == 300
    assert settings.dashboard_alert_grace_seconds == 60
    assert settings.dashboard_alert_cooldown_seconds == 0
    assert settings.dashboard_alert_min_severity == "warning"
    assert settings.dashboard_alert_probe_endpoints is True
    assert build_diagnostic_alert_tracker(settings) is None
    assert build_diagnostic_alert_tracker(Settings(_env_file=None, pushplus_token="  ")) is None

    token = uuid4().hex
    monkeypatch.setenv("XCLAW_PUSHPLUS_TOKEN", f" {token} ")
    monkeypatch.setenv("XCLAW_DASHBOARD_ALERT_ENABLED", "false")
    monkeypatch.setenv("XCLAW_DASHBOARD_ALERT_INTERVAL_SECONDS", "2.5")
    monkeypatch.setenv("XCLAW_DASHBOARD_ALERT_GRACE_SECONDS", "0")
    monkeypatch.setenv("XCLAW_DASHBOARD_ALERT_COOLDOWN_SECONDS", "120")
    monkeypatch.setenv("XCLAW_DASHBOARD_ALERT_MIN_SEVERITY", "critical")
    monkeypatch.setenv("XCLAW_DASHBOARD_ALERT_PROBE_ENDPOINTS", "false")
    settings = Settings(_env_file=None, data_dir=tmp_path, pushplus_topic="group")
    assert build_diagnostic_alert_tracker(settings) is None
    assert settings.dashboard_alert_interval_seconds == 2.5
    assert settings.dashboard_alert_grace_seconds == 0
    assert settings.dashboard_alert_cooldown_seconds == 120
    assert settings.dashboard_alert_min_severity == "critical"
    assert settings.dashboard_alert_probe_endpoints is False

    notifier_factory = Mock()
    tracker_factory = Mock()
    monkeypatch.setattr(alerts, "PushPlusNotifier", notifier_factory)
    monkeypatch.setattr(alerts, "DiagnosticAlertTracker", tracker_factory)
    settings = Settings(
        _env_file=None, data_dir=tmp_path, dashboard_alert_enabled=True, pushplus_topic="group",
    )
    assert build_diagnostic_alert_tracker(settings) is tracker_factory.return_value
    notifier_factory.assert_called_once_with(token, channel="wechat", topic="group")
    tracker_factory.assert_called_once_with(
        notifier_factory.return_value, data_dir=tmp_path,
        grace_seconds=0, cooldown_seconds=120, min_severity="critical",
    )


@pytest.mark.parametrize("setting", [
    "dashboard_alert_interval_seconds", "dashboard_alert_grace_seconds",
    "dashboard_alert_cooldown_seconds",
])
@pytest.mark.parametrize("value", [-1, float("-inf"), float("inf"), float("nan")])
def test_diagnostic_alert_seconds_must_be_finite_and_nonnegative(setting, value):
    with pytest.raises(ValidationError, match=setting):
        Settings(_env_file=None, **{setting: value})


@pytest.mark.parametrize(("setting", "value"), [
    ("dashboard_alert_interval_seconds", 0), ("dashboard_alert_min_severity", "info"),
    ("dashboard_alert_enabled", "maybe"), ("dashboard_alert_probe_endpoints", "maybe"),
])
def test_diagnostic_alert_settings_reject_invalid_values(setting, value):
    with pytest.raises(ValidationError, match=setting):
        Settings(_env_file=None, **{setting: value})


@pytest.fixture
def diagnostic_notifier():
    return Mock(send=AsyncMock(return_value=True))


def check(check_id, title, severity="warning", *, details=None, suggestion=None):
    return dict(id=check_id, title=title, severity=severity, details=details, suggestion=suggestion)


def diagnostic_snapshot(*issues, score=100):
    return {
        "score": score,
        "summary": {level: sum(issue["severity"] == level for issue in issues)
                    for level in ("critical", "warning", "info")},
        "issues": list(issues),
    }


async def test_diagnostic_transient_warning_clears_before_grace(
    tmp_path, clock, diagnostic_notifier,
):
    tracker = DiagnosticAlertTracker(diagnostic_notifier, data_dir=tmp_path, now_fn=clock)
    snapshot = diagnostic_snapshot(check("ram", "主机内存"))
    assert await tracker.process(snapshot) == {"alerted": 0, "recovered": 0}
    advance(clock, 59)
    assert await tracker.process(snapshot) == {"alerted": 0, "recovered": 0}
    assert await tracker.process(diagnostic_snapshot()) == {"alerted": 0, "recovered": 0}
    advance(clock, 1)
    assert await tracker.process(snapshot) == {"alerted": 0, "recovered": 0}
    diagnostic_notifier.send.assert_not_awaited()


async def test_diagnostic_grace_cooldown_and_escalation(tmp_path, clock, diagnostic_notifier):
    tracker = DiagnosticAlertTracker(
        diagnostic_notifier, data_dir=tmp_path, now_fn=clock, cooldown_seconds=120,
    )
    disk = check("disk", "工作区磁盘", details={"percent": 83}, suggestion="检查磁盘占用")
    warning = diagnostic_snapshot(disk, score=92)
    assert await tracker.process(warning) == {"alerted": 0, "recovered": 0}
    advance(clock, 60)
    assert await tracker.process(warning) == {"alerted": 1, "recovered": 0}
    title, content = diagnostic_notifier.send.await_args.args
    assert title == "⚠️ Xclaw 面板警告：工作区磁盘"
    assert "告警时间（北京时间）：2026-01-01 08:01:00" in content
    assert "当前健康分：92 / 100（严重 0 · 警告 1）" in content
    assert "⚠️ 警告 · 工作区磁盘" in content
    assert "使用率 83.0%" in content
    assert "建议：检查磁盘占用" in content

    advance(clock, 119)
    assert await tracker.process(warning) == {"alerted": 0, "recovered": 0}
    advance(clock, 1)
    assert await tracker.process(warning) == {"alerted": 1, "recovered": 0}
    advance(clock, 1)
    critical = diagnostic_snapshot({**disk, "severity": "critical"}, score=80)
    assert await tracker.process(critical) == {"alerted": 1, "recovered": 0}
    assert await tracker.process(critical) == {"alerted": 0, "recovered": 0}
    assert alert_titles(diagnostic_notifier) == [title, title, "🚨 Xclaw 严重告警：工作区磁盘"]
    assert "🚨 严重 · 工作区磁盘" in diagnostic_notifier.send.await_args.args[1]


@pytest.mark.parametrize(("disk_severity", "score", "title"), [
    ("warning", 84, "⚠️ Xclaw 面板警告：2 项警告（健康分 84）"),
    ("critical", 72, "🚨 Xclaw 严重告警：2 项异常（健康分 72）"),
])
async def test_diagnostic_alerts_batch(
    tmp_path, clock, diagnostic_notifier, disk_severity, score, title,
):
    tracker = DiagnosticAlertTracker(diagnostic_notifier, data_dir=tmp_path, now_fn=clock)
    issues = diagnostic_snapshot(
        check("disk", "工作区磁盘", disk_severity), check("ram", "主机内存"), score=score,
    )
    assert await tracker.process(issues) == {"alerted": 0, "recovered": 0}
    advance(clock, 60)
    assert await tracker.process(issues) == {"alerted": 2, "recovered": 0}
    assert alert_titles(diagnostic_notifier) == [title]
    content = diagnostic_notifier.send.await_args.args[1]
    assert "⚠️ 警告 · 主机内存" in content
    icon = "🚨 严重" if disk_severity == "critical" else "⚠️ 警告"
    assert f"{icon} · 工作区磁盘" in content


async def test_diagnostic_min_severity_and_zero_cooldown(tmp_path, clock, diagnostic_notifier):
    tracker = DiagnosticAlertTracker(
        diagnostic_notifier, data_dir=tmp_path, now_fn=clock, min_severity="critical",
        grace_seconds=0, cooldown_seconds=0,
    )
    warning = diagnostic_snapshot(check("disk", "工作区磁盘"), score=92)
    assert await tracker.process(warning) == {"alerted": 0, "recovered": 0}
    diagnostic_notifier.send.assert_not_awaited()
    critical = diagnostic_snapshot(check("disk", "工作区磁盘", "critical"), score=80)
    assert await tracker.process(critical) == {"alerted": 1, "recovered": 0}
    advance(clock, 86400)
    assert await tracker.process(critical) == {"alerted": 0, "recovered": 0}
    assert await tracker.process(warning) == {"alerted": 0, "recovered": 1}
    assert alert_titles(diagnostic_notifier) == [
        "🚨 Xclaw 严重告警：工作区磁盘", "✅ Xclaw 告警恢复：工作区磁盘",
    ]
    assert "剩余待处理问题 1 项" in diagnostic_notifier.send.await_args.args[1]


async def test_diagnostic_batch_recovery_and_new_alert_in_same_cycle(
    tmp_path, clock, diagnostic_notifier,
):
    tracker = DiagnosticAlertTracker(
        diagnostic_notifier, data_dir=tmp_path, now_fn=clock, grace_seconds=0,
    )
    disk = check("disk", "工作区磁盘")
    ram = check("ram", "主机内存")
    backup = {**check("backup", "备份时效", "critical"), "message": "备份已超过时限"}
    assert await tracker.process(diagnostic_snapshot(disk)) == {"alerted": 1, "recovered": 0}
    advance(clock, 38)
    assert await tracker.process(diagnostic_snapshot(disk, ram)) == {"alerted": 1, "recovered": 0}
    advance(clock, 32)
    diagnostic_notifier.send.reset_mock()
    snapshot = diagnostic_snapshot(backup, score=80)
    assert await tracker.process(snapshot) == {"alerted": 1, "recovered": 2}
    assert alert_titles(diagnostic_notifier) == [
        "🚨 Xclaw 严重告警：备份时效", "✅ Xclaw 告警恢复：2 项已恢复正常（健康分 80）",
    ]
    assert "备份已超过时限" in diagnostic_notifier.send.await_args_list[0].args[1]
    content = diagnostic_notifier.send.await_args.args[1]
    assert "恢复时间（北京时间）：2026-01-01 08:01:10" in content
    assert "当前健康分：80 / 100（剩余待处理问题 1 项）" in content
    assert "工作区磁盘（持续 1 分 10 秒）" in content
    assert "主机内存（持续 32 秒）" in content
    assert await tracker.process(snapshot) == {"alerted": 0, "recovered": 0}


async def test_diagnostic_retries_failed_delivery_and_preserves_recovery_after_restart(
    tmp_path, clock, diagnostic_notifier,
):
    diagnostic_notifier.send.side_effect = [False, True, False, True]

    def new_tracker():
        return DiagnosticAlertTracker(
            diagnostic_notifier, data_dir=tmp_path, now_fn=clock, grace_seconds=0,
        )

    tracker = new_tracker()
    warning = diagnostic_snapshot(check("disk", "工作区磁盘"), score=92)
    assert await tracker.process(warning) == {"alerted": 0, "recovered": 0}
    path = tmp_path / "runtime" / "alert_diagnostics.json"
    pending = json.loads(path.read_text())["disk"]
    assert not pending["alerted"]
    assert pending["alerted_severity"] is pending["last_alert_at"] is None
    advance(clock, 5)
    assert await tracker.process(warning) == {"alerted": 1, "recovered": 0}
    advance(clock, 14)
    healthy = diagnostic_snapshot()
    assert await tracker.process(healthy) == {"alerted": 0, "recovered": 0}
    recovered = json.loads(path.read_text())["disk"]
    assert recovered["pending_recovery"] is True
    assert recovered["duration_seconds"] == 19
    assert recovered["recovered_at"] == clock.return_value.isoformat()
    first_attempt = diagnostic_notifier.send.await_args.args

    advance(clock, 30)
    tracker = new_tracker()
    assert await tracker.process(healthy) == {"alerted": 0, "recovered": 1}
    assert diagnostic_notifier.send.await_args.args == first_attempt
    assert "持续 19 秒" in first_attempt[1]
    assert json.loads(path.read_text()) == {}
    assert alert_titles(diagnostic_notifier) == [
        "⚠️ Xclaw 面板警告：工作区磁盘", "⚠️ Xclaw 面板警告：工作区磁盘",
        "✅ Xclaw 告警恢复：工作区磁盘", "✅ Xclaw 告警恢复：工作区磁盘",
    ]


async def test_diagnostic_active_again_clears_pending_recovery(
    tmp_path, clock, diagnostic_notifier,
):
    diagnostic_notifier.send.side_effect = [True, False, True]
    tracker = DiagnosticAlertTracker(
        diagnostic_notifier, data_dir=tmp_path, now_fn=clock, grace_seconds=0,
    )
    warning = diagnostic_snapshot(check("disk", "工作区磁盘"), score=92)
    assert await tracker.process(warning) == {"alerted": 1, "recovered": 0}
    advance(clock, 10)
    assert await tracker.process(diagnostic_snapshot()) == {"alerted": 0, "recovered": 0}
    advance(clock, 10)
    assert await tracker.process(warning) == {"alerted": 0, "recovered": 0}
    path = tmp_path / "runtime" / "alert_diagnostics.json"
    state = json.loads(path.read_text())["disk"]
    assert state["pending_recovery"] is False and state["recovered_at"] is None
    assert diagnostic_notifier.send.await_count == 2
    advance(clock, 10)
    assert await tracker.process(diagnostic_snapshot()) == {"alerted": 0, "recovered": 1}
    assert "持续 30 秒" in diagnostic_notifier.send.await_args.args[1]


async def test_diagnostic_restart_preserves_grace_and_cooldown(
    tmp_path, clock, diagnostic_notifier,
):
    def new_tracker():
        return DiagnosticAlertTracker(
            diagnostic_notifier, data_dir=tmp_path, now_fn=clock, cooldown_seconds=120,
        )

    issue = diagnostic_snapshot(check("ram", "主机内存", "critical"), score=80)
    assert await new_tracker().process(issue) == {"alerted": 0, "recovered": 0}
    advance(clock, 60)
    assert await new_tracker().process(issue) == {"alerted": 1, "recovered": 0}
    path = tmp_path / "runtime" / "alert_diagnostics.json"
    saved = json.loads(path.read_text())["ram"]
    assert saved["alerted"] is True
    assert saved["alerted_severity"] == "critical"
    assert saved["last_alert_at"] == clock.return_value.isoformat()
    advance(clock, 119)
    assert await new_tracker().process(issue) == {"alerted": 0, "recovered": 0}
    diagnostic_notifier.send.assert_awaited_once()
    advance(clock, 1)
    assert await new_tracker().process(issue) == {"alerted": 1, "recovered": 0}


async def test_diagnostic_concurrent_polls_send_once(tmp_path, clock, diagnostic_notifier):
    sending = asyncio.Event()
    release = asyncio.Event()

    async def send(*_args):
        sending.set()
        await release.wait()
        return True

    diagnostic_notifier.send.side_effect = send
    tracker = DiagnosticAlertTracker(
        diagnostic_notifier, data_dir=tmp_path, now_fn=clock, grace_seconds=0,
    )
    snapshot = diagnostic_snapshot(check("ram", "主机内存"))
    first = asyncio.create_task(tracker.process(snapshot))
    await asyncio.wait_for(sending.wait(), timeout=2)
    second = asyncio.create_task(tracker.process(snapshot))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [
        {"alerted": 1, "recovered": 0}, {"alerted": 0, "recovered": 0},
    ]
    diagnostic_notifier.send.assert_awaited_once()


async def test_diagnostic_notification_sanitizes_payload_and_state(tmp_path, clock):
    bearer, api_key, url_secret, title_secret, suggestion_secret = (uuid4().hex for _ in range(5))
    chat_id = f"onebot:group:{uuid4().hex}"
    private_chat = uuid4().hex
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json={"code": 200})
    tracker = DiagnosticAlertTracker(
        PushPlusNotifier(uuid4().hex, client=client), data_dir=tmp_path, grace_seconds=0,
        now_fn=clock,
    )
    issue = check(
        "bot_errors", f"机器人故障 token={title_secret}",
        details={
            "count": 1,
            "last_error": f"Bearer {bearer} api_key={api_key} {chat_id}",
            "target_masked": f"http://example.test/{url_secret}",
            "error": f"http://example.test/?token={url_secret}",
        },
        suggestion=f"检查配置 password={suggestion_secret} chat_id={private_chat}",
    )
    assert await tracker.process(diagnostic_snapshot(issue)) == {"alerted": 1, "recovered": 0}
    payload = client.post.await_args.kwargs["json"]
    state = (tmp_path / "runtime" / "alert_diagnostics.json").read_text()
    for text in (payload["title"], payload["content"], state):
        for sensitive in (
            bearer, api_key, url_secret, title_secret, suggestion_secret, chat_id, private_chat,
            "http://example.test",
        ):
            assert sensitive not in text
    assert payload["title"] == "⚠️ Xclaw 面板警告：机器人故障 token=[redacted]"
    assert "Bearer [redacted]" in payload["content"]
    assert "api_key=[redacted]" in payload["content"]
    assert "[url redacted]" in payload["content"]
    assert "onebot:group:..." in payload["content"]
    assert "chat_id=..." in payload["content"]
    assert payload["template"] == "markdown"
    assert await tracker.process(diagnostic_snapshot()) == {"alerted": 0, "recovered": 1}
    recovery = client.post.await_args.kwargs["json"]
    assert title_secret not in recovery["title"] + recovery["content"]


async def test_diagnostic_notification_formats_interactive_latency_metrics(
    tmp_path, clock, diagnostic_notifier,
):
    tracker = DiagnosticAlertTracker(
        diagnostic_notifier, data_dir=tmp_path, grace_seconds=0, now_fn=clock,
    )
    issue = check("llm_chat_latency", "实时对话 p95 延迟", details={
        "latency_ms": 175_000, "p50_latency_ms": 12_345.25, "second_max_latency_ms": 165_000,
        "threshold_ms": 45_000, "calls": 9,
    })
    assert await tracker.process(diagnostic_snapshot(issue)) == {"alerted": 1, "recovered": 0}
    _, content = diagnostic_notifier.send.await_args.args
    assert "中位延迟 12345.2 ms" in content
    assert "次慢调用 165000.0 ms" in content


async def test_diagnostic_loop_survives_errors_and_propagates_cancellation(caplog):
    sensitive = uuid4().hex
    snapshot = diagnostic_snapshot()
    evaluate = AsyncMock(side_effect=[RuntimeError(sensitive), snapshot, snapshot])
    processed = asyncio.Event()
    hold = asyncio.Event()

    async def process(diagnostics):
        assert diagnostics is snapshot
        if tracker.process.await_count == 1:
            raise ValueError(sensitive)
        processed.set()
        await hold.wait()

    tracker = Mock(process=AsyncMock(side_effect=process))
    task = asyncio.create_task(run_diagnostic_alert_loop(
        tracker, evaluate, interval_seconds=0.001, startup_delay_seconds=0,
    ))
    try:
        await asyncio.wait_for(processed.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert evaluate.await_count == 3
    assert tracker.process.await_count == 2
    assert "Dashboard diagnostic alert poll failed (RuntimeError)" in caplog.text
    assert "Dashboard diagnostic alert poll failed (ValueError)" in caplog.text
    assert sensitive not in caplog.text


@pytest.mark.parametrize(("probe_enabled", "interval", "startup_delay"), [
    (True, 5, 5), (False, 300, 30),
])
async def test_dashboard_lifespan_starts_and_cancels_diagnostic_monitor(
    tmp_path, monkeypatch, caplog, probe_enabled, interval, startup_delay,
):
    token = uuid4().hex
    settings = Settings(
        _env_file=None, data_dir=tmp_path, pushplus_token=token, dashboard_alert_grace_seconds=0,
        dashboard_alert_interval_seconds=interval, dashboard_alert_probe_endpoints=probe_enabled,
    )
    db = Database(settings.db_path)
    db.init_schema()
    sent = asyncio.Event()
    stopped = asyncio.Event()
    probes = AsyncMock(return_value=[{"name": "test"}])
    snapshot = diagnostic_snapshot(check("disk", "工作区磁盘"), score=92)
    evaluator = Mock(return_value=snapshot)

    async def send(*_args):
        sent.set()
        return True

    notifier = Mock(send=AsyncMock(side_effect=send))
    factory = Mock(return_value=notifier)

    async def run_monitor(tracker, evaluate_fn, **kwargs):
        assert kwargs == {"interval_seconds": interval, "startup_delay_seconds": startup_delay}
        try:
            await run_diagnostic_alert_loop(
                tracker, evaluate_fn, interval_seconds=interval, startup_delay_seconds=0,
            )
        except asyncio.CancelledError:
            stopped.set()
            raise

    monkeypatch.setattr(alerts, "PushPlusNotifier", factory)
    monkeypatch.setattr(dashboard, "evaluate_diagnostics", evaluator)
    monkeypatch.setattr(dashboard, "probe_configured_endpoints", probes)
    monkeypatch.setattr(dashboard, "run_diagnostic_alert_loop", run_monitor)
    caplog.set_level("INFO", logger=dashboard.__name__)
    app = dashboard.create_dashboard_app(settings, db)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(sent.wait(), timeout=5)
        assert not stopped.is_set()
    assert stopped.is_set()
    factory.assert_called_once_with(token, channel="wechat", topic="")
    assert alert_titles(notifier) == ["⚠️ Xclaw 面板警告：工作区磁盘"]
    assert evaluator.call_args.args[0]._read_only
    if probe_enabled:
        probes.assert_awaited_once()
        assert probes.await_args.args == (settings,)
        assert probes.await_args.kwargs["db"].db_path == db.db_path
        assert probes.await_args.kwargs["db"]._read_only
        assert evaluator.call_args.kwargs["probes"] is probes.return_value
    else:
        probes.assert_not_awaited()
        assert evaluator.call_args.kwargs["probes"] is None
    assert "Dashboard diagnostic alert monitor started" in caplog.text
    assert token not in caplog.text


@pytest.mark.parametrize(("enabled", "configured", "start_monitor"), [
    (False, True, True), (True, False, True), (True, True, False),
])
async def test_dashboard_lifespan_skips_disabled_monitor(
    tmp_path, monkeypatch, enabled, configured, start_monitor,
):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, dashboard_alert_enabled=enabled,
        pushplus_token=uuid4().hex if configured else "",
    )
    db = Database(settings.db_path)
    monitor = Mock()
    notifier = Mock()
    monkeypatch.setattr(dashboard, "run_diagnostic_alert_loop", monitor)
    monkeypatch.setattr(alerts, "PushPlusNotifier", notifier)
    app = dashboard.create_dashboard_app(settings, db, start_alert_monitor=start_monitor)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
    monitor.assert_not_called()
    notifier.assert_not_called()
