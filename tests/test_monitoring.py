"""Offline coverage for dashboard telemetry, analytics, and channel reporting."""

import asyncio
import json
import os
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from xclaw.channels.feishu import FeishuBotService
from xclaw.channels.onebot import OneBotActionClient, OneBotWebSocketClient
from xclaw.channels.qq import QQWebSocketClient
from xclaw.config import Settings
from xclaw.models import DocumentRecord, DocumentTier, RawItem, SourceConfig
from xclaw.observability import actions, hardware, queries, runtime
from xclaw.observability.app import create_dashboard_app
from xclaw.observability.diagnostics import evaluate_diagnostics, probe_configured_endpoints
from xclaw.storage.db import Database

NOW = datetime(2026, 1, 17, 12, tzinfo=UTC)
MIB = 1024**2


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        vault_dir=tmp_path / "vault",
        sources_config=tmp_path / "sources.yaml",
        profile_path=tmp_path / "profile.md",
        dashboard_token="",
        feishu_app_id="",
        feishu_app_secret="",
        qq_app_id="",
        qq_app_secret="",
        onebot_ws_url="",
        llm_proxy_url="",
        image_gen_proxy_url="",
        outbound_proxy_url="",
        heartbeat_interval_minutes=60,
        generated_artifact_max_files=4,
        generated_artifact_max_total_mb=4,
    )


@pytest.fixture
def db(settings):
    database = Database(settings.db_path)
    database.init_schema()
    return database


@pytest.mark.parametrize(
    ("chat_id", "channel", "kind", "masked"),
    [
        ("oc_abcdefgh", "feishu", "feishu", "...cdefgh"),
        ("qq:group:abcdefgh", "qq", "group", "qq:group:...cdefgh"),
        ("qq:c2c:abcdef", "qq", "private", "qq:c2c:***"),
        ("onebot:group:abcdefgh", "onebot", "group", "onebot:group:...cdefgh"),
        ("onebot:private:abc", "onebot", "private", "onebot:private:***"),
        ("", "feishu", "feishu", "***"),
    ],
)
def test_chat_identity(chat_id, channel, kind, masked):
    assert runtime.classify_channel(chat_id) == channel
    assert runtime.classify_chat_type(chat_id) == kind
    assert runtime.mask_chat_id(chat_id) == masked


def test_sanitize_error():
    values = [uuid4().hex for _ in range(6)]
    message = (
        f"Bearer {values[0]}\n token={values[1]} & secret='{values[2]}' "
        f'api_key="{values[3]}" wss://user:{values[4]}@example.test/path?q={values[5]}'
    )
    cleaned = runtime.sanitize_error(RuntimeError(message))
    assert cleaned == (
        "Bearer [redacted] token=[redacted] & secret=[redacted] api_key=[redacted] [url redacted]"
    )
    assert all(value not in cleaned for value in values)
    assert runtime.sanitize_error("abcdefghijklmnopqrstuvwxyz", 8) == "abcdefg…"
    assert runtime.sanitize_error(" abc  def ", 1) == "a"
    assert runtime.sanitize_error("abc", 0) is None
    assert runtime.sanitize_error("   ") is None
    assert runtime.sanitize_error(None) is None
    for chat_id in ("oc_abcdefgh", "onebot:group:12345678", "qq:c2c:abc", "legacy-chat"):
        masked = runtime.mask_chat_id(chat_id)
        assert runtime.sanitize_error(f"chat_id={chat_id}") == f"chat_id={masked}"
        assert runtime.sanitize_error(f"chat_id={masked}") == f"chat_id={masked}"


def runtime_file(reporter):
    return json.loads(reporter.path.read_text(encoding="utf-8"))


def test_reporter_transitions_and_atomic_flush(settings, monkeypatch):
    monkeypatch.setattr(runtime, "utc_now", lambda: NOW)
    monkeypatch.setattr(runtime, "process_rss_mb", lambda: 12.5)
    reporter = runtime.BotRuntimeReporter(
        settings.data_dir,
        "feishu",
        mode="full",
        with_heartbeat=True,
    )
    assert not reporter.path.exists()
    reporter.flush()
    initial = runtime_file(reporter)
    assert initial["status"] == "starting"
    assert initial["started_at"] == initial["updated_at"] == NOW.isoformat()
    assert (initial["mode"], initial["pid"], initial["rss_mb"]) == ("full", os.getpid(), 12.5)
    assert initial["uptime_seconds"] >= 0 and initial["with_heartbeat"]
    assert not initial["connected"]
    assert initial["reconnect_count"] == initial["errors_count"] == initial["active_tasks"] == 0
    replace = os.replace

    def check_replace(source, target):
        assert source.parent == target.parent and source != target
        assert runtime_file(reporter) == initial
        assert json.loads(source.read_text())["status"] == "connecting"
        replace(source, target)

    reporter.mark_connecting()
    with monkeypatch.context() as patch:
        patch.setattr(runtime.os, "replace", check_replace)
        reporter.flush()
    assert runtime_file(reporter)["reconnect_count"] == 0
    reporter.mark_connected()
    reporter.flush()
    online = runtime_file(reporter)
    assert online["status"] == "online" and online["connected"]
    assert online["last_connected_at"] == NOW.isoformat()

    reporter.mark_disconnected("token=" + uuid4().hex)
    reporter.flush()
    degraded = runtime_file(reporter)
    assert degraded["status"] == "degraded" and not degraded["connected"]
    assert degraded["errors_count"] == 1
    assert degraded["last_error"] == "token=[redacted]"
    assert degraded["last_disconnected_at"] == NOW.isoformat()

    reporter.mark_connecting()
    reporter.record_message_received()
    reporter.record_message_replied()
    reporter.record_error(RuntimeError("Bearer " + uuid4().hex))
    reporter.set_active_tasks(4)
    reporter.mark_offline()
    reporter.flush()
    final = runtime_file(reporter)
    assert final["status"] == "offline" and not final["connected"]
    assert final["reconnect_count"] == 1
    assert final["messages_received"] == final["messages_replied"] == 1
    assert final["last_message_at"] == final["last_error_at"] == NOW.isoformat()
    assert final["active_tasks"] == 4
    assert final["errors_count"] == 2 and final["last_error"] == "Bearer [redacted]"

    def reject_replace(*args):
        raise OSError("read-only directory")

    monkeypatch.setattr(runtime.os, "replace", reject_replace)
    reporter.mark_connected()
    reporter.flush()
    assert runtime_file(reporter) == final
    assert list(reporter.path.parent.iterdir()) == [reporter.path]


async def test_reporter_cancellation_publishes_offline(settings, monkeypatch):
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "qq", interval_seconds=60)
    reporter.mark_connected()
    loop = asyncio.get_running_loop()
    flushed = asyncio.Event()
    original = reporter.flush

    def notify():
        original()
        loop.call_soon_threadsafe(flushed.set)

    monkeypatch.setattr(reporter, "flush", notify)
    task = asyncio.create_task(reporter.run_forever(lambda: 3))
    try:
        await asyncio.wait_for(flushed.wait(), timeout=3)
        assert runtime_file(reporter)["active_tasks"] == 3
        assert runtime_file(reporter)["status"] == "online"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    result = runtime_file(reporter)
    assert result["status"] == "offline" and result["active_tasks"] == 0


async def test_reporter_flushes_status_changes_before_next_heartbeat(settings, monkeypatch):
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "qq", interval_seconds=60)
    loop = asyncio.get_running_loop()
    flushed = asyncio.Event()
    original = reporter.flush

    def notify():
        original()
        loop.call_soon_threadsafe(flushed.set)

    async def check_status(status, connected):
        await asyncio.wait_for(flushed.wait(), timeout=3)
        flushed.clear()
        report = runtime_file(reporter)
        assert (report["status"], report["connected"]) == (status, connected)
        return report

    monkeypatch.setattr(reporter, "flush", notify)
    task = asyncio.create_task(reporter.run_forever())
    try:
        await check_status("starting", False)
        reporter.mark_connecting()
        await check_status("connecting", False)
        await asyncio.to_thread(reporter.mark_connected)
        await check_status("online", True)
        reporter.record_error("temporary failure")
        await asyncio.to_thread(reporter.record_message_replied)
        recovered = await check_status("online", True)
        assert recovered["last_error"] == "temporary failure"
        assert recovered["active_error"] is None and recovered["messages_replied"] == 1
        await asyncio.to_thread(reporter.mark_disconnected, "gateway closed")
        await check_status("degraded", False)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_read_bot_runtimes(settings):
    settings.feishu_app_id = "fixture"
    settings.feishu_app_secret = uuid4().hex
    settings.qq_app_id = "incomplete"
    settings.onebot_ws_url = "ws://example.test"
    reporters = {
        name: runtime.BotRuntimeReporter(settings.data_dir, name)
        for name in (
            "feishu",
            "qq",
            "onebot",
        )
    }
    reporters["feishu"].path.parent.mkdir(parents=True)
    for name, status, ago in (
        ("feishu", "online", 120),
        ("qq", "online", 121),
        ("onebot", "offline", 240),
    ):
        reporters[name].path.write_text(
            json.dumps(
                {
                    "status": status,
                    "updated_at": (NOW - timedelta(seconds=ago)).isoformat(),
                    "last_error": f"secret={uuid4().hex}",
                }
            )
        )
    data = runtime.read_bot_runtimes(settings.data_dir, settings, now=NOW, stale_seconds=120)
    assert [data[name]["effective_status"] for name in reporters] == ["online", "stale", "offline"]
    assert [data[name]["alive"] for name in reporters] == [True, False, False]
    assert [data[name]["heartbeat_age_seconds"] for name in reporters] == [120, 121, 240]
    assert [data[name]["configured"] for name in reporters] == [True, False, True]
    assert data["qq"]["last_error"] == "secret=[redacted]"
    for fields in data.values():
        assert fields["consecutive_reconnects"] == fields["disconnect_count_1h"] == 0
        assert fields["active_errors_count"] == 0
        assert fields["active_error"] is fields["active_error_at"] is None
    reporters["feishu"].path.write_text("{corrupt")
    reporters["qq"].path.unlink()
    data = runtime.read_bot_runtimes(settings.data_dir, settings, now=NOW)
    for name in ("feishu", "qq"):
        assert data[name]["effective_status"] == "not_reported"
        assert data[name]["heartbeat_age_seconds"] is None and not data[name]["alive"]
    assert data["feishu"]["configured"] and not data["qq"]["configured"]
    assert runtime.read_bot_runtimes(settings.data_dir)["onebot"]["configured"] is None


@pytest.mark.parametrize(("reports", "shared"), [
    ([("same", 1, "online", 0)] * 3, ["feishu", "qq", "onebot"]),
    ([(name, 1, "online", 0) for name in runtime.CHANNELS], []),
    ([("same", 1, "online", 0), ("same", 1, "online", 0), ("same", 1, "offline", 0)],
     ["feishu", "qq"]),
    ([("same", 1, "online", 0), ("same", 1, "online", 121), ("same", 1, "offline", 0)], []),
    ([("same", 1, "online", 0), ("same", 2, "online", 0), ("", 1, "online", 0)], []),
    ([("same", "1", "online", 0)] * 3, []),
])
def test_read_bot_runtimes_groups_alive_channels_by_hostname_and_pid(settings, reports, shared):
    directory = settings.data_dir / "runtime"
    directory.mkdir(parents=True)
    for channel, (hostname, pid, status, age) in zip(runtime.CHANNELS, reports, strict=True):
        (directory / f"bot_{channel}.json").write_text(json.dumps({
            "hostname": hostname, "pid": pid, "status": status,
            "updated_at": (NOW - timedelta(seconds=age)).isoformat(),
            "shared_process": True, "shared_process_channels": ["spoofed"],
        }))
    data = runtime.read_bot_runtimes(settings.data_dir, now=NOW)
    for channel in runtime.CHANNELS:
        assert data[channel]["shared_process"] is (channel in shared)
        assert data[channel]["shared_process_channels"] == (shared if channel in shared else [])


def test_parse_meminfo_with_available_and_swap():
    result = hardware.parse_proc_meminfo(
        "MemTotal: 4096 kB\nMemAvailable: 1024 kB\nMemFree: 512 kB\n"
        "SwapTotal: 2048 kB\nSwapFree: 1536 kB\nBroken: bad kB"
    )
    assert result == {
        "ram_total_mb": 4,
        "ram_used_mb": 3,
        "ram_available_mb": 1,
        "ram_percent": 75,
        "swap_total_mb": 2,
        "swap_free_mb": 1.5,
        "swap_used_mb": 0.5,
        "swap_percent": 25,
    }


def test_parse_meminfo_fallback_and_no_swap():
    result = hardware.parse_proc_meminfo(
        "MemTotal: 4096 kB\nMemFree: 1024 kB\nBuffers: 512 kB\nCached: 512 kB"
    )
    assert result["ram_available_mb"] == 2 and result["ram_percent"] == 50
    assert result["swap_total_mb"] is result["swap_percent"] is None
    no_swap = hardware.parse_proc_meminfo("SwapTotal: 0 kB\nSwapFree: 0 kB")
    assert no_swap["swap_percent"] == 0 and no_swap["ram_percent"] is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("cpu  14 2 3 30 5 7 11 13 100 200\ncpu0 0 0 0 0", (35, 85)),
        ("\ncpu  3 2 1 30\n", (30, 36)),
        ("cpu 1 2 broken 4", None),
        ("cpu 1 2 3", None),
        ("cpu0 1 2 3 4", None),
    ],
)
def test_parse_proc_stat_cpu(text, expected):
    assert hardware.parse_proc_stat_cpu(text) == expected


@pytest.mark.parametrize(
    ("version", "limit", "expected_limit"),
    [
        (2, str(4 * MIB), 4),
        (2, "max", None),
        (1, str(4 * MIB), 4),
        (1, str(1 << 60), None),
        (None, "", None),
    ],
)
def test_cgroup_memory(tmp_path, version, limit, expected_limit):
    v2, v1 = tmp_path / "v2", tmp_path / "v1"
    if version == 2:
        v2.mkdir()
        (v2 / "memory.current").write_text(str(MIB))
        (v2 / "memory.max").write_text(limit)
    if version == 1:
        v1.mkdir()
        (v1 / "memory.usage_in_bytes").write_text(str(MIB))
        (v1 / "memory.limit_in_bytes").write_text(limit)
    assert hardware.read_cgroup_memory(v2, v1) == {
        "container_usage_mb": 1 if version else None,
        "container_limit_mb": expected_limit,
        "container_percent": 25 if expected_limit else None,
    }


def test_collect_workspace_storage(settings):
    settings.ensure_directories()
    for path, size in [
        (settings.db_path, 2),
        (settings.data_dir / "xclaw.db-wal", 1),
        (settings.data_dir / "xclaw.db-shm", 0.5),
        (settings.vault_dir / "notes/a.md", 0.5),
        (settings.vault_dir / "notes/sub/b.MD", 0.5),
        (settings.vault_dir / "notes/sub/c.txt", 0.25),
        (settings.data_dir / "generated/a.txt", 1),
        (settings.data_dir / "generated/b.txt", 2),
        (settings.data_dir / "backups/xclaw-backup-z.tar.gz", 1),
        (settings.data_dir / "backups/xclaw-backup-a.tar.gz", 2),
        (settings.data_dir / "backups/unrelated.tar.gz", 1),
        (settings.data_dir / "tool_outputs/sub/result.txt", 0.5),
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as file:
            file.truncate(int(size * MIB))
    backups = settings.data_dir / "backups"
    for name, hours in (("z", 5), ("a", 2)):
        timestamp = (NOW - timedelta(hours=hours)).timestamp()
        os.utime(backups / f"xclaw-backup-{name}.tar.gz", (timestamp, timestamp))
    result = hardware.collect_workspace_storage(settings, NOW)
    assert result == {
        "db_size_mb": 2,
        "db_wal_size_mb": 1,
        "db_shm_size_mb": 0.5,
        "vault_size_mb": 1.25,
        "vault_md_count": 2,
        "generated_size_mb": 3,
        "generated_file_count": 2,
        "generated_max_files": 4,
        "generated_max_total_mb": 4,
        "generated_quota_percent": 75,
        "backups_size_mb": 3,
        "backups_count": 2,
        "latest_backup_name": "xclaw-backup-a.tar.gz",
        "latest_backup_at": (NOW - timedelta(hours=2)).isoformat(),
        "latest_backup_age_hours": 2,
        "offsite_backup": None,
        "tool_outputs_size_mb": 0.5,
        "tool_outputs_count": 1,
    }
    settings.generated_artifact_max_files = 2
    assert hardware.collect_workspace_storage(settings, NOW)["generated_quota_percent"] == 100


def test_hardware_sampling_cpu_delta_and_bounded_history(settings, monkeypatch):
    ticks = iter(["cpu 20 0 0 80", "cpu 50 0 0 90"])

    def read_text(path):
        return {
            "stat": lambda: next(ticks, "cpu 50 0 0 90"),
            "meminfo": lambda: "MemTotal: 4096 kB\nMemAvailable: 2048 kB",
            "uptime": lambda: "123 0",
        }.get(path.name, lambda: "")()

    monkeypatch.setattr(hardware, "_read_text", read_text)
    monkeypatch.setattr(hardware.platform, "system", lambda: "Linux")
    monkeypatch.setattr(hardware.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(hardware.os, "getloadavg", lambda: (4, 2, 1))
    monitor = hardware.HardwareMonitor()
    first = monitor.sample(settings, now=NOW)
    assert first["cpu"]["cpu_percent"] is None
    assert first["host"]["uptime_seconds"] == 123 and first["cpu"]["load_ratio"] == 2
    assert first["history"][0]["ram_percent"] == 50
    second = monitor.sample(settings, now=NOW + timedelta(seconds=14))
    assert second["cpu"]["cpu_percent"] == 75
    assert len(second["history"]) == 1
    third = monitor.sample(settings, now=NOW + timedelta(seconds=15))
    assert [point["cpu_percent"] for point in third["history"]] == [None, 75]
    skipped = monitor.sample(settings, now=NOW + timedelta(seconds=30), record_history=False)
    assert skipped["history"] == third["history"]
    for index in range(2, 121):
        result = monitor.sample(settings, now=NOW + timedelta(seconds=15 * index))
    assert len(result["history"]) == 120
    assert result["history"][0]["ts"] == (NOW + timedelta(seconds=15)).isoformat()
    assert len(first["history"]) == 1


@pytest.fixture
def diagnostic_inputs():
    return {
        "hardware": {
            "cpu": {"load_ratio": 0.25},
            "disk": {"percent": 30},
            "memory": {
                "ram_available_mb": 1500,
                "ram_percent": 45,
                "swap_total_mb": 1024,
                "swap_percent": 5,
            },
            "storage": {
                "backups_count": 1,
                "latest_backup_age_hours": 2,
                "db_wal_size_mb": 5,
                "generated_quota_percent": 40,
            },
        },
        "bots": {
            "bots": [
                {
                    "configured": True,
                    "channel": "feishu",
                    "display_name": "飞书",
                    "runtime": {"effective_status": "online"},
                    "traces": {"calls_24h": 5, "error_rate_24h": 0},
                }
            ]
        },
        "llm": {"summary": {"calls_24h": 20, "error_rate_24h": 0, "p95_latency_ms_24h": 1000}},
        "pipeline": {
            "enabled_sources": [{"name": "feed", "stale": False}],
            "latest_completed_run": {"age_minutes": 5},
            "searchable_chunks": 10,
            "vector_coverage": 1,
        },
    }


def diagnostic_result(db, settings, inputs):
    result = evaluate_diagnostics(db, settings, **inputs, now=NOW)
    for check in result["checks"]:
        assert {"id", "category", "severity", "message", "details", "title", "suggestion"} == (
            check.keys()
        )
        assert check["message"] and check["title"] and isinstance(check["details"], dict)
        assert any("\u4e00" <= char <= "\u9fff" for char in check["title"])
        if check["severity"] in {"passed", "skipped"}:
            assert check["suggestion"] is None
        else:
            assert isinstance(check["suggestion"], str)
            assert any("\u4e00" <= char <= "\u9fff" for char in check["suggestion"])
    return result


def test_healthy_diagnostics(db, settings, diagnostic_inputs):
    diagnostic_inputs["llm"]["summary"].update(
        interactive_p95_latency_ms_24h=1_000,
        interactive_calls_24h=10,
        pipeline_p95_latency_ms_24h=1_000,
        pipeline_calls_24h=10,
    )
    result = diagnostic_result(db, settings, diagnostic_inputs)
    assert result["score"] == 100 and result["status"] == "healthy" and result["issues"] == []
    assert result["checked_at"] == NOW.isoformat()
    assert set(result["categories"]) == {"hardware", "bots", "pipeline", "storage"}
    assert all(category["status"] == "healthy" for category in result["categories"].values())
    assert result["summary"]["passed"] == len(result["checks"])


@pytest.mark.parametrize(
    ("total_mb", "available_mb", "percent", "severity"),
    [
        (1870, 483, 74, "passed"),
        (1870, 370, 74, "warning"),
        (1870, 187, 74, "warning"),
        (1870, 180, 74, "critical"),
        (4096, 500, 70, "passed"),
        (4096, 499, 70, "warning"),
        (4096, 300, 70, "warning"),
        (4096, 299, 70, "critical"),
    ],
)
def test_diagnostic_ram_thresholds_scale_with_host_memory(
    db, settings, diagnostic_inputs, total_mb, available_mb, percent, severity,
):
    diagnostic_inputs["hardware"]["memory"].update(
        ram_total_mb=total_mb,
        ram_available_mb=available_mb,
        ram_percent=percent,
    )
    result = diagnostic_result(db, settings, diagnostic_inputs)
    ram = next(check for check in result["checks"] if check["id"] == "ram")
    assert ram["severity"] == severity
    assert ram["details"] == {"available_mb": available_mb, "percent": percent}


@pytest.fixture
def reported_diagnostics(db, settings, diagnostic_inputs):
    def evaluate(reporter, now=NOW):
        reporter.flush()
        channel = runtime_file(reporter)["channel"]
        fields = runtime.read_bot_runtimes(settings.data_dir, now=now)[channel]
        diagnostic_inputs["bots"]["bots"][0].update(channel=channel, runtime=fields)
        result = evaluate_diagnostics(db, settings, **diagnostic_inputs, now=now)
        checks = {check["id"]: check for check in result["checks"]}
        return fields, checks, result

    return evaluate


def test_onebot_retry_storm_clears_on_reconnect(settings, monkeypatch, reported_diagnostics):
    monkeypatch.setattr(runtime, "utc_now", lambda now=None: now or NOW)
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "onebot")
    reporter.mark_connecting()
    reporter.mark_connected()
    reporter.mark_disconnected()
    for _ in range(20):
        reporter.mark_connecting()
        reporter.mark_disconnected("ConnectionRefusedError: token=" + uuid4().hex)

    fields, checks, _ = reported_diagnostics(reporter)
    assert fields["effective_status"] == "degraded"
    assert fields["consecutive_reconnects"] == 20 and fields["disconnect_count_1h"] == 1
    assert fields["active_errors_count"] == 20 and fields["active_error_at"] == NOW.isoformat()
    assert checks["onebot_reconnects"]["severity"] == "warning"
    assert checks["onebot_reconnects"]["details"] == {"count": 20, "total_count": 20}
    assert checks["onebot_errors"]["severity"] == "warning"
    assert checks["onebot_errors"]["details"] == {
        "count": 20, "last_error": "ConnectionRefusedError: token=[redacted]",
    }

    reporter.mark_connecting()
    reporter.mark_connected()
    fields, checks, result = reported_diagnostics(reporter)
    assert fields["effective_status"] == "online" and fields["connected"]
    assert fields["consecutive_reconnects"] == fields["active_errors_count"] == 0
    assert fields["active_error"] is fields["active_error_at"] is None
    assert fields["disconnect_count_1h"] == 1
    assert fields["reconnect_count"] == 21 and fields["errors_count"] == 20
    assert fields["last_error"] == "ConnectionRefusedError: token=[redacted]"
    assert fields["last_error_at"] == NOW.isoformat()
    assert checks["onebot_reconnects"]["severity"] == "passed"
    assert checks["onebot_errors"]["severity"] == "passed"
    assert result["score"] == 100 and result["status"] == "healthy"


def test_qq_hourly_gateway_rotation_stays_healthy(settings, monkeypatch, reported_diagnostics):
    current = NOW
    monkeypatch.setattr(runtime, "utc_now", lambda now=None: now or current)
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "qq")
    reporter.mark_connecting()
    reporter.mark_connected()
    for _ in range(12):
        current += timedelta(hours=1)
        reporter.mark_disconnected()
        reporter.mark_connecting()
        reporter.mark_connected()
        fields, checks, _ = reported_diagnostics(reporter, current)
        assert 1 <= fields["disconnect_count_1h"] <= 2
        assert fields["consecutive_reconnects"] == 0
        assert checks["qq_reconnects"]["severity"] == "passed"
    assert fields["reconnect_count"] == 12


def test_flapping_warns_until_drops_age_out(settings, monkeypatch, reported_diagnostics):
    current = NOW
    monkeypatch.setattr(runtime, "utc_now", lambda now=None: now or current)
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "qq")
    reporter.mark_connected()
    for _ in range(5):
        current += timedelta(minutes=5)
        reporter.mark_disconnected()
        reporter.mark_connecting()
        reporter.mark_connected()

    fields, checks, _ = reported_diagnostics(reporter, current)
    assert fields["consecutive_reconnects"] == 0 and fields["disconnect_count_1h"] == 5
    assert checks["qq_reconnects"]["severity"] == "warning"

    current = NOW + timedelta(hours=1, minutes=5, seconds=1)
    fields, checks, _ = reported_diagnostics(reporter, current)
    assert fields["disconnect_count_1h"] == 4 and fields["reconnect_count"] == 5
    assert checks["qq_reconnects"]["severity"] == "passed"


def test_runtime_error_survives_reconnect_but_clears_on_successful_reply(
    settings, monkeypatch, reported_diagnostics,
):
    current = NOW
    monkeypatch.setattr(runtime, "utc_now", lambda now=None: now or current)
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "feishu")
    reporter.mark_connected()
    reporter.record_error(RuntimeError("temporary LLM error"))
    current += timedelta(seconds=1)
    reporter.mark_disconnected()
    reporter.mark_connecting()
    reporter.mark_connected()

    fields, checks, _ = reported_diagnostics(reporter, current)
    assert fields["active_errors_count"] == 1 and fields["active_error"] == "temporary LLM error"
    assert checks["feishu_errors"]["severity"] == "warning"

    reporter.record_message_replied()
    fields, checks, _ = reported_diagnostics(reporter, current)
    assert fields["active_errors_count"] == 0
    assert fields["active_error"] is fields["active_error_at"] is None
    assert fields["messages_replied"] == fields["errors_count"] == 1
    assert checks["feishu_errors"]["severity"] == "passed"


def test_runtime_error_expires_after_thirty_minutes_online(
    settings, monkeypatch, reported_diagnostics,
):
    current = NOW
    monkeypatch.setattr(runtime, "utc_now", lambda now=None: now or current)
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "feishu")
    reporter.mark_connected()
    reporter.record_error("temporary LLM error")
    current += timedelta(minutes=30)

    fields, checks, _ = reported_diagnostics(reporter, current)
    assert fields["active_error"] == "temporary LLM error"
    assert checks["feishu_errors"]["severity"] == "warning"

    current += timedelta(seconds=1)
    fields, checks, _ = reported_diagnostics(reporter, current)
    assert fields["active_errors_count"] == 0
    assert fields["active_error"] is fields["active_error_at"] is None
    assert fields["errors_count"] == 1 and fields["last_error"] == "temporary LLM error"
    assert checks["feishu_errors"]["severity"] == "passed"

    reporter.mark_disconnected()
    fields, checks, _ = reported_diagnostics(reporter, current)
    assert fields["active_errors_count"] == 1
    assert checks["feishu_errors"]["severity"] == "warning"


@pytest.mark.parametrize(
    ("error_fields", "connected_after_error", "severity"),
    [
        ({"errors_count": 7, "last_error": "old error"}, True, "passed"),
        ({"errors_count": 7, "last_error": "old error"}, False, "warning"),
        ({"active_errors_count": 0, "active_error": "old error"}, True, "passed"),
        ({"active_errors_count": 1, "active_error": "old error"}, True, "warning"),
    ],
)
def test_diagnostics_recovers_errors_with_compatible_runtime_dicts(
    db, settings, diagnostic_inputs, error_fields, connected_after_error, severity,
):
    bot = diagnostic_inputs["bots"]["bots"][0]
    error_at = (NOW - timedelta(minutes=5)).isoformat()
    bot["runtime"] = {
        "status": "online",
        "last_connected_at": NOW.isoformat() if connected_after_error else error_at,
        "last_error_at": error_at,
        "active_error_at": error_at,
        **error_fields,
    }
    result = diagnostic_result(db, settings, diagnostic_inputs)
    checks = {check["id"]: check for check in result["checks"]}
    assert checks["feishu_runtime"]["severity"] == "passed"
    assert checks["feishu_errors"]["severity"] == severity


@pytest.mark.parametrize(
    ("path", "value", "check_id", "severity"),
    [
        (("hardware", "memory", "ram_percent"), 85, "ram", "warning"),
        (("hardware", "memory", "ram_percent"), 92, "ram", "critical"),
        (("hardware", "memory", "ram_available_mb"), 499, "ram", "warning"),
        (("hardware", "memory", "ram_available_mb"), 299, "ram", "critical"),
        (("hardware", "memory", "swap_percent"), 50, "swap", "warning"),
        (("hardware", "memory", "swap_percent"), 80, "swap", "critical"),
        (("hardware", "memory", "swap_total_mb"), 0, "swap", "skipped"),
        (("hardware", "disk", "percent"), 80, "disk", "warning"),
        (("hardware", "disk", "percent"), 90, "disk", "critical"),
        (("hardware", "cpu", "load_ratio"), 1.5, "cpu_load", "warning"),
        (("hardware", "cpu", "load_ratio"), 2.5, "cpu_load", "critical"),
        (
            ("bots", "bots", 0, "runtime", "effective_status"),
            "offline",
            "feishu_runtime",
            "critical",
        ),
        (("bots", "bots", 0, "runtime", "effective_status"), "stale", "feishu_runtime", "critical"),
        (
            ("bots", "bots", 0, "runtime", "effective_status"),
            "degraded",
            "feishu_runtime",
            "warning",
        ),
        (
            ("bots", "bots", 0, "runtime", "effective_status"),
            "connecting",
            "feishu_runtime",
            "warning",
        ),
        (
            ("bots", "bots", 0, "runtime", "effective_status"),
            "not_reported",
            "feishu_runtime",
            "info",
        ),
        (("bots", "bots", 0, "runtime", "reconnect_count"), 5, "feishu_reconnects", "warning"),
        (("bots", "bots", 0, "runtime", "errors_count"), 1, "feishu_errors", "warning"),
        (("bots", "bots", 0, "traces", "error_rate_24h"), 0.25, "feishu_llm_errors", "critical"),
        (("bots", "bots", 0, "traces", "calls_24h"), 2, "feishu_llm_errors", "skipped"),
        (("llm", "summary", "error_rate_24h"), 0.1, "llm_errors", "warning"),
        (("llm", "summary", "error_rate_24h"), 0.25, "llm_errors", "critical"),
        (("llm", "summary", "p95_latency_ms_24h"), 90_001, "llm_latency", "warning"),
        (("llm", "summary", "p95_latency_ms_24h"), 90_000, "llm_latency", "passed"),
        (("llm", "summary", "p95_latency_ms_24h"), None, "llm_latency", "skipped"),
        (("pipeline", "stuck_runs"), [{"run_id": "stuck"}], "stuck_runs", "warning"),
        (("pipeline", "latest_completed_run"), None, "heartbeat_freshness", "info"),
        (
            ("pipeline", "latest_completed_run", "age_minutes"),
            121,
            "heartbeat_freshness",
            "warning",
        ),
        (("pipeline", "enabled_sources", 0, "stale"), True, "stale_sources", "warning"),
        (("pipeline", "failed_raw_items"), 1, "failed_raw_items", "warning"),
        (("pipeline", "overdue_watch_jobs"), 1, "overdue_watch_jobs", "warning"),
        (("hardware", "storage", "backups_count"), 0, "backup_freshness", "warning"),
        (("hardware", "storage", "latest_backup_age_hours"), 36.1, "backup_freshness", "warning"),
        (("hardware", "storage", "latest_backup_age_hours"), 72.1, "backup_freshness", "critical"),
        (("hardware", "storage", "db_wal_size_mb"), 50.1, "sqlite_wal", "warning"),
        (("pipeline", "vector_coverage"), 0.89, "vector_coverage", "warning"),
        (("pipeline", "vector_coverage"), 0.9, "vector_coverage", "passed"),
        (("hardware", "storage", "generated_quota_percent"), 85, "generated_quota", "warning"),
    ],
)
def test_diagnostic_thresholds(db, settings, diagnostic_inputs, path, value, check_id, severity):
    target = diagnostic_inputs
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    result = diagnostic_result(db, settings, diagnostic_inputs)
    checks = {check["id"]: check for check in result["checks"]}
    assert checks[check_id]["severity"] == severity
    penalty = {"critical": 20, "warning": 8, "info": 2}.get(severity, 0)
    assert result["score"] == 100 - penalty
    assert result["issues"] == ([checks[check_id]] if penalty else [])
    assert result["status"] == (severity if severity in {"critical", "warning"} else "healthy")


def test_diagnostic_llm_latency_threshold_override(db, settings, diagnostic_inputs, monkeypatch):
    monkeypatch.setenv("XCLAW_DASHBOARD_LLM_P95_WARNING_MS", "45000.5")
    overridden_settings = Settings(
        _env_file=None, **settings.model_dump(exclude={"dashboard_llm_p95_warning_ms"})
    )
    diagnostic_inputs["llm"]["summary"]["p95_latency_ms_24h"] = 50_000

    result = diagnostic_result(db, overridden_settings, diagnostic_inputs)
    [issue] = result["issues"]
    assert issue["id"] == "llm_latency" and issue["severity"] == "warning"
    assert issue["details"] == {"latency_ms": 50_000, "threshold_ms": 45_000.5}


@pytest.mark.parametrize(
    ("chat_p95", "pipeline_p95", "chat_status", "pipeline_status"),
    [
        (45_001, 90_000, "skipped", "passed"),
        (45_000, 90_001, "skipped", "warning"),
        (100_000, None, "skipped", "skipped"),
        (None, 100_000, "skipped", "warning"),
        (None, None, "skipped", "skipped"),
    ],
)
def test_diagnostic_llm_latency_checks_use_split_metrics(
    db, settings, diagnostic_inputs, chat_p95, pipeline_p95, chat_status, pipeline_status,
):
    if chat_p95 is not None:
        trace(db, "chat-test", NOW, chat_p95)
    if pipeline_p95 is not None:
        trace(db, "pipeline-test", NOW, pipeline_p95)
    trace(db, "index-test", NOW, 200_000, span="llm.embed")
    diagnostic_inputs["llm"] = queries.llm_analytics(db, now=NOW)

    result = diagnostic_result(db, settings, diagnostic_inputs)
    checks = {check["id"]: check for check in result["checks"]}
    chat, pipeline = checks["llm_chat_latency"], checks["llm_latency"]
    assert chat["category"] == pipeline["category"] == "pipeline"
    assert chat["title"] == "实时对话 p95 延迟"
    assert pipeline["title"] == "后台流水线 p95 延迟"
    assert (chat["severity"], pipeline["severity"]) == (chat_status, pipeline_status)
    assert chat["details"] == {
        "latency_ms": chat_p95, "threshold_ms": 45_000, "calls": int(chat_p95 is not None),
        **({"p50_latency_ms": chat_p95} if chat_p95 is not None else {}),
    }
    assert pipeline["details"] == {
        "latency_ms": pipeline_p95, "threshold_ms": 90_000, "calls": int(pipeline_p95 is not None),
    }


def test_diagnostic_llm_chat_latency_threshold_override(
    db, settings, diagnostic_inputs, monkeypatch,
):
    monkeypatch.setenv("XCLAW_DASHBOARD_CHAT_P95_WARNING_MS", "30000.5")
    overridden_settings = Settings(
        _env_file=None, **settings.model_dump(exclude={"dashboard_chat_p95_warning_ms"})
    )
    diagnostic_inputs["llm"]["summary"].update(
        interactive_p95_latency_ms_24h=35_000,
        interactive_calls_24h=3,
        pipeline_p95_latency_ms_24h=35_000,
        pipeline_calls_24h=2,
    )

    result = diagnostic_result(db, overridden_settings, diagnostic_inputs)
    [issue] = result["issues"]
    assert issue["id"] == "llm_chat_latency" and issue["severity"] == "warning"
    assert issue["details"] == {"latency_ms": 35_000, "threshold_ms": 30_000.5, "calls": 3}


def test_diagnostic_chat_latency_falls_back_to_p95_without_sample_count(
    db, settings, diagnostic_inputs,
):
    diagnostic_inputs["llm"]["summary"].update(
        interactive_p95_latency_ms_24h=175_000, interactive_second_max_latency_ms_24h=1_000,
    )
    result = diagnostic_result(db, settings, diagnostic_inputs)
    [issue] = result["issues"]
    assert issue["id"] == "llm_chat_latency"
    assert issue["details"] == {
        "latency_ms": 175_000, "threshold_ms": 45_000, "calls": None,
        "second_max_latency_ms": 1_000,
    }


def test_diagnostic_pipeline_latency_fallback_requires_legacy_summary(
    db, settings, diagnostic_inputs,
):
    diagnostic_inputs["llm"]["summary"].update(
        p95_latency_ms_24h=100_000, interactive_p95_latency_ms_24h=None,
    )

    result = diagnostic_result(db, settings, diagnostic_inputs)
    pipeline = next(check for check in result["checks"] if check["id"] == "llm_latency")
    assert pipeline["severity"] == "skipped"
    assert pipeline["details"] == {"latency_ms": None, "threshold_ms": 90_000}


async def accept_probe(reader, writer):
    writer.close()
    await writer.wait_closed()


async def test_probe_configured_endpoints(db, settings, diagnostic_inputs):
    server = await asyncio.start_server(accept_probe, "localhost", 0, family=socket.AF_INET)
    async with server:
        port = server.sockets[0].getsockname()[1]
        with closing(socket.socket()) as closed:
            closed.bind(("localhost", 0))
            closed_port = closed.getsockname()[1]
            credential = uuid4().hex
            settings.llm_proxy_url = f"http://userinfo:{credential}@localhost:{port}/path?query=yes"
            settings.image_gen_proxy_url = f"socks5://localhost:{closed_port}"
            settings.outbound_proxy_url = f" http://localhost:{port} "
            settings.onebot_ws_url = "not a URL"
            probes = await probe_configured_endpoints(settings, timeout=2)
    online, offline, outbound, invalid = probes
    assert online["ok"] and online["latency_ms"] >= 0 and online["error"] is None
    assert online["target_masked"] == f"http://localhost:{port}"
    assert outbound["name"] == "outbound_proxy"
    assert outbound["ok"] and outbound["target_masked"] == online["target_masked"]
    assert all(
        value not in json.dumps(probes) for value in (credential, "userinfo", "path", "query")
    )
    assert not offline["ok"] and offline["error"] and offline["latency_ms"] is None
    assert not invalid["ok"] and invalid["target_masked"] is None
    assert invalid["error"] == "Invalid endpoint URL"
    diagnostic_inputs["probes"] = probes
    result = diagnostic_result(db, settings, diagnostic_inputs)
    assert [issue["id"] for issue in result["issues"]] == [
        "endpoint_image_gen_proxy",
        "endpoint_onebot_ws",
    ]
    assert result["probes"] == probes


@pytest.mark.parametrize("pool", ["direct", "ldy", "claw"])
async def test_endpoint_probes_keep_dedicated_llm_proxy(db, settings, monkeypatch, pool):
    from xclaw.network_policy import NETWORK_POLICY_KEY

    async def connect(host, port):
        raise ConnectionRefusedError()

    monkeypatch.setattr(asyncio, "open_connection", connect)
    settings.llm_preserve_dedicated_proxy = True
    settings.llm_proxy_url = "http://fixture:fixture-password@dedicated.example.test:8080"
    settings.proxy_pool_ldy_url = "http://ldy.example.test:18082"
    settings.proxy_pool_claw_url = "http://claw.example.test:18083"
    settings.onebot_ws_url = ""
    db.set_app_setting(NETWORK_POLICY_KEY, pool)

    probes = {item["name"]: item for item in await probe_configured_endpoints(settings, db=db)}
    assert probes["llm_proxy"]["target_masked"] == "http://dedicated.example.test:8080"
    assert "fixture-password" not in json.dumps(probes)
    assert ("outbound_pool" in probes) == (pool != "direct")


@pytest.mark.parametrize(("state", "listening", "severity"), [
    ("running", True, "passed"), ("running", False, "warning"), ("degraded", True, "warning"),
    ("starting", False, "warning"), ("error", False, "critical"), ("stopped", False, "critical"),
])
def test_proxy_runtime_diagnostics(db, settings, diagnostic_inputs, state, listening, severity):
    from xclaw.proxy_runtime import disabled_runtime_status

    settings.proxy_runtime_enabled = True
    runtime = disabled_runtime_status(settings)
    runtime["state"] = state
    runtime["pools"]["ldy"].update(configured=True, listening=listening)
    result = evaluate_diagnostics(
        db, settings, **diagnostic_inputs, runtime_status=runtime, now=NOW,
    )
    [check] = [row for row in result["checks"] if row["id"] == "proxy_runtime"]
    assert check["severity"] == severity
    assert check["details"] == {
        "state": state, "configured_pools": 1, "listening_pools": int(listening),
    }


def trace(
    db,
    run_id,
    created_at,
    latency,
    *,
    model="model-a",
    span="llm.complete",
    status="ok",
    error=None,
):
    timestamp = created_at if isinstance(created_at, str) else created_at.isoformat()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO traces (run_id, span_name, model, prompt_tokens, completion_tokens,
                                cost_usd, latency_ms, status, meta_json, created_at)
            VALUES (?, ?, ?, 10, 2, .01, ?, ?, ?, ?)
        """,
            (run_id, span, model, latency, status, json.dumps({"error": error}), timestamp),
        )


def job(db, chat_id, next_run_at, *, enabled=True):
    row = db.create_watch_job(
        chat_id=chat_id,
        kind="watch",
        title="Briefing",
        query_or_message="topic",
        schedule_kind="daily",
        schedule_value="09:00",
        next_run_at=next_run_at.isoformat(),
    )
    if not enabled:
        db.set_watch_job_enabled(row["id"], False)


def document(db, doc_id, tier=DocumentTier.NOTE):
    db.upsert_document_with_chunks(
        DocumentRecord(
            doc_id=doc_id,
            doc_tier=tier,
            title=doc_id,
            source_type="rss",
            source_url="https://example.test/feed",
            summary="Sample",
            body_markdown="Sample",
            vault_path=f"{tier}/{doc_id}.md",
        ),
        ["Sample"],
    )


def test_bot_analytics_attribution_windows_and_privacy(db, settings):
    ids = {
        "feishu": f"oc_{uuid4().hex}",
        "qq": f"qq:group:{uuid4().hex}",
        "onebot": f"onebot:private:{uuid4().hex}",
    }
    body = uuid4().hex
    document(db, "note")
    for index, (channel, chat_id) in enumerate(ids.items(), start=1):
        with db.connect() as conn:
            conn.executemany(
                "INSERT INTO chat_messages (chat_id, role, content, created_at) "
                "VALUES (?, ?, ?, ?)",
                [
                    (chat_id, role, body, (NOW - age).isoformat())
                    for role, age in (
                        ("user", timedelta(hours=index)),
                        ("assistant", timedelta(hours=index)),
                        ("user", timedelta(days=index)),
                        ("user", timedelta(days=8)),
                    )
                ],
            )
        job(db, chat_id, NOW)
        job(db, chat_id, NOW, enabled=False)
        for _ in range(index):
            db.record_feedback(action="like", channel=channel, doc_id="note")
    db.record_feedback(action="like", channel="other", doc_id="note")
    for member in ("member-a", "member-b"):
        db.touch_qq_group_member("official-group", member)
    db.touch_qq_group_member("onebot:group:example", "member-c")
    for run_id, latency in (
        ("chat-feishu-demo", 10),
        ("edit-qq-demo", 20),
        ("vision-onebot-demo", 30),
        ("heartbeat-demo", 40),
    ):
        trace(db, run_id, NOW, latency, status="error" if latency == 30 else "ok")
    data = queries.bot_analytics(db, settings, now=NOW)
    bots = {row["channel"]: row for row in data["bots"]}
    assert set(bots) == set(ids)
    assert [bots[name]["group_members_count"] for name in ids] == [0, 2, 1]
    assert [bots[name]["feedback_count"] for name in ids] == [1, 2, 3]
    assert [bots[name]["watch_jobs_active"] for name in ids] == [1, 1, 1]
    assert [bots[name]["traces"]["p95_latency_ms_24h"] for name in ids] == [10, 20, None]
    assert bots["onebot"]["traces"]["error_rate_24h"] == 1
    assert bots["onebot"]["traces"]["tokens_24h"] == 12
    assert bots["qq"]["sessions"]["group_count"] == bots["onebot"]["sessions"]["private_count"] == 1
    assert data["summary"]["sessions"] == {
        "total": 3,
        "active_24h": 3,
        "active_7d": 3,
        "group_count": 1,
        "private_count": 1,
    }
    assert data["summary"]["unattributed_traces_24h"] == 1
    assert data["summary"]["traces"]["calls_24h"] == 3
    assert data["summary"]["messages"]["total"] == 12
    assert data["summary"]["messages"]["last_24h"] == 7  # Inclusive 24h boundary.
    assert data["summary"]["messages"]["last_7d"] == 9
    assert data["summary"]["messages"]["reply_ratio"] == pytest.approx(1 / 3)
    assert len(data["hourly_24h"]) == 24 and len(data["daily_7d"]) == 7
    assert sum(row["total"] for row in data["hourly_24h"]) == 6
    assert sum(row["total"] for row in data["daily_7d"]) == 9
    assert data["daily_7d"][-1] == {
        "date": "2026-01-17",
        "feishu": 2,
        "qq": 2,
        "onebot": 2,
        "total": 6,
    }
    assert [row["chat_id_masked"] for row in data["recent_sessions"]] == [
        runtime.mask_chat_id(value) for value in ids.values()
    ]
    assert all(
        row["message_count"] == 4 and row["user_messages"] == 3 and row["assistant_messages"] == 1
        for row in data["recent_sessions"]
    )
    serialized = json.dumps(data)
    assert body not in serialized and all(chat not in serialized for chat in ids.values())


def test_monitoring_queries_on_older_database(db, settings):
    with db.connect() as conn:
        for table in (
            "chat_messages",
            "watch_jobs",
            "feedback_events",
            "qq_group_members",
            "traces",
        ):
            conn.execute(f"DROP TABLE {table}")
    bots = queries.bot_analytics(db, settings, now=NOW)
    assert all(
        bot["messages"]["total"]
        == bot["traces"]["total_calls"]
        == bot["watch_jobs_active"]
        == bot["feedback_count"]
        == bot["group_members_count"]
        == 0
        for bot in bots["bots"]
    )
    assert bots["recent_sessions"] == []
    assert all(entry["total"] == 0 for entry in bots["hourly_24h"] + bots["daily_7d"])
    llm = queries.llm_analytics(db, now=NOW)
    assert llm["summary"]["calls_total"] == 0 and llm["by_model"] == llm["recent_errors"] == []
    assert llm["summary"]["interactive_calls_24h"] == llm["summary"]["pipeline_calls_24h"] == 0
    assert llm["summary"]["batch_calls_24h"] == 0
    assert llm["summary"]["interactive_p95_latency_ms_24h"] is None
    assert llm["summary"]["interactive_p50_latency_ms_24h"] is None
    assert llm["summary"]["interactive_second_max_latency_ms_24h"] is None
    assert llm["summary"]["pipeline_p95_latency_ms_24h"] is None
    assert llm["summary"]["batch_p95_latency_ms_24h"] is None
    assert len(llm["daily_7d"]) == 7


@pytest.mark.parametrize("runs_schema", [None, "run_id TEXT", "pipeline_type TEXT"])
def test_latency_queries_on_older_pipeline_runs_schema(db, runs_schema: str | None):
    trace(db, "weekly-prefixed", NOW, 299_000)
    trace(db, "pipeline-test", NOW, 1_000)
    with db.connect() as conn:
        conn.execute("DROP TABLE pipeline_runs")
        if runs_schema is not None:
            conn.execute(f"CREATE TABLE pipeline_runs ({runs_schema})")

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert (summary["batch_calls_24h"], summary["batch_p95_latency_ms_24h"]) == (1, 299_000)
    assert (summary["pipeline_calls_24h"], summary["pipeline_p95_latency_ms_24h"]) == (1, 1_000)
    [batch] = queries.diagnostic_traces(db, NOW, latency="batch")
    [pipeline] = queries.diagnostic_traces(db, NOW, latency="pipeline")
    assert batch["run_id"] == "weekly-prefixed" and pipeline["run_id"] == "pipeline-test"


def test_llm_analytics_rollups_percentiles_and_redacted_errors(db):
    credential = uuid4().hex
    for latency in range(1, 21):
        trace(
            db,
            "chat-feishu-demo",
            NOW,
            latency,
            status="error" if latency == 20 else "ok",
            error={"message": f"Bearer {credential} at https://example.test/path"},
        )
    trace(db, "edit-qq-old", NOW - timedelta(days=2), 100, model="model-b", span="llm.embed")
    trace(db, "outside-week", NOW - timedelta(days=8), 200)
    trace(db, "outside-date-bucket", "2026-01-10 24:00:00", 90)
    data = queries.llm_analytics(db, now=NOW)
    summary = data["summary"]
    assert summary["calls_24h"] == 20 and summary["calls_total"] == 23
    assert summary["errors_24h"] == summary["errors_total"] == 1
    assert summary["error_rate_24h"] == 0.05
    assert summary["avg_latency_ms_24h"] == 10.5
    assert summary["p95_latency_ms_24h"] == 19
    assert summary["p95_latency_ms_total"] == 100
    assert (summary["tokens_24h"], summary["tokens_total"]) == (240, 276)
    assert summary["cost_usd_24h"] == pytest.approx(0.20)
    assert summary["cost_usd_total"] == pytest.approx(0.23)
    assert [day["date"] for day in data["daily_7d"]] == [f"2026-01-{day}" for day in range(11, 18)]
    assert data["daily_7d"][-1]["calls"] == 20 and data["daily_7d"][-1]["errors"] == 1
    assert data["daily_7d"][-1]["tokens"] == 240
    assert data["daily_7d"][-3]["calls"] == 1
    main, embed = data["by_model"]
    assert (main["model"], main["span_name"], main["calls"], main["calls_24h"]) == (
        "model-a",
        "llm.complete",
        22,
        20,
    )
    assert (
        main["errors"],
        main["prompt_tokens"],
        main["completion_tokens"],
        main["total_tokens"],
    ) == (
        1,
        220,
        44,
        264,
    )
    assert (main["p95_latency_ms"], main["max_latency_ms"]) == (90, 200)
    assert (embed["model"], embed["span_name"], embed["calls_24h"]) == ("model-b", "llm.embed", 0)
    [error] = data["recent_errors"]
    assert error["channel"] == "feishu" and error["error_summary"] == (
        "Bearer [redacted] at [url redacted]"
    )
    assert "meta_json" not in error and credential not in json.dumps(data)


def test_llm_analytics_recent_p95_uses_only_successful_calls(db):
    trace(db, "older-success", NOW - timedelta(days=2), 80_000)
    trace(db, "timeout", NOW, 240_000, status="error", error="APITimeoutError")
    trace(db, "invalid-output", NOW, 180_000, status="invalid_output")

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert summary["p95_latency_ms_24h"] is None

    for latency in (1_000, 2_000, 3_000):
        trace(db, "recent-success", NOW, latency)

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert summary["p95_latency_ms_24h"] == 3_000
    assert summary["p95_latency_ms_total"] == 240_000
    assert summary["errors_24h"] == 2
    assert summary["error_rate_24h"] == pytest.approx(0.4)


def test_llm_analytics_splits_recent_successful_latency_samples(db):
    interactive = (
        ("chat-feishu-test", "llm.complete"),
        ("edit-qq-test", "llm.complete"),
        ("vision-onebot-test", "llm.vision"),
        (None, "llm.stream"),
    )
    for start, (run_id, span) in enumerate(interactive):
        for latency in range(start + 1, 21, len(interactive)):
            trace(db, run_id, NOW - timedelta(days=1), latency, span=span)
    for latency in range(101, 121):
        trace(db, None if latency == 119 else "pipeline-test", NOW, latency)
    trace(db, "index-test", NOW, 1_000, span="llm.embed")
    trace(db, "vision-failed", NOW, 2_000, span="llm.vision", status="error")
    trace(db, "pipeline-invalid", NOW, 3_000, status="invalid_output")
    trace(db, "chat-old", NOW - timedelta(days=1, seconds=1), 4_000)
    trace(db, "pipeline-future", NOW + timedelta(seconds=1), 5_000)

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert (summary["interactive_calls_24h"], summary["interactive_p95_latency_ms_24h"]) == (20, 19)
    assert (summary["pipeline_calls_24h"], summary["pipeline_p95_latency_ms_24h"]) == (20, 119)
    assert summary["p95_latency_ms_24h"] == 119
    assert summary["p95_latency_ms_total"] == 3_000


@pytest.mark.parametrize("value", [
    None, "", "malformed", (NOW + timedelta(seconds=1)).isoformat(),
    (NOW - timedelta(days=1)).isoformat(), (NOW - timedelta(days=2)).isoformat(),
])
def test_latency_window_falls_back_to_24_hours(db, value):
    trace(db, "pipeline-boundary", NOW - timedelta(days=1), 12_000)
    trace(db, "pipeline-outside", NOW - timedelta(days=1, seconds=1), 60_000)
    if value is not None:
        db.set_app_setting(queries.LATENCY_BASELINE_KEY, value)

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert summary["latency_baseline_at"] is None
    assert summary["pipeline_calls_24h"] == 1 and summary["pipeline_p95_latency_ms_24h"] == 12_000
    [row] = queries.diagnostic_traces(db, NOW, latency="pipeline")
    assert row["run_id"] == "pipeline-boundary"


@pytest.mark.parametrize("columns", [None, "key TEXT", "value TEXT"])
def test_latency_window_handles_legacy_settings_schema(db, columns):
    trace(db, "pipeline-legacy", NOW - timedelta(minutes=1), 95_000)
    with db.connect() as conn:
        conn.execute("DROP TABLE app_settings")
        if columns:
            conn.execute(f"CREATE TABLE app_settings ({columns})")

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert summary["latency_baseline_at"] is None
    assert summary["pipeline_p95_latency_ms_24h"] == 95_000
    [row] = queries.diagnostic_traces(db, NOW, latency="pipeline")
    assert row["run_id"] == "pipeline-legacy"


def test_latency_window_includes_baseline_and_normalizes_offset(db):
    db.set_app_setting(queries.LATENCY_BASELINE_KEY, "2026-01-17T20:00:00+08:00")
    trace(db, "pipeline-before", NOW - timedelta(seconds=1), 95_000)
    trace(db, "pipeline-at", "2026-01-17T18:00:00+06:00", 4_000)
    trace(db, "pipeline-after", NOW + timedelta(seconds=1), 95_000)

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert summary["latency_baseline_at"] == NOW.isoformat()
    assert summary["pipeline_calls_24h"] == 1 and summary["pipeline_p95_latency_ms_24h"] == 4_000
    [row] = queries.diagnostic_traces(db, NOW, latency="pipeline")
    assert row["run_id"] == "pipeline-at"


def test_pipeline_health_with_database_records(db, settings):
    credential = uuid4().hex
    db.record_pipeline_run("complete", "digest", "completed")
    db.record_pipeline_run("old", "heartbeat", "running")
    db.record_pipeline_run(
        "new",
        "heartbeat",
        "running",
        {
            "source_errors": [
                {
                    "name": "Fresh feed",
                    "error": f"token={credential}",
                    "repo_errors": {"repo": "failure"},
                }
            ],
        },
    )
    for source_id, name, enabled in [
        ("stale", "Stale feed", True),
        ("fresh", "Fresh feed", True),
        ("disabled", "Disabled", False),
    ]:
        db.upsert_source(SourceConfig(id=source_id, name=name, type="rss", enabled=enabled))
    db.insert_raw_item(
        RawItem(
            source_id="fresh",
            source_type="rss",
            external_id="failed-item",
            url="https://example.test/raw",
            title="Sample",
        )
    )
    job(db, "chat", NOW - timedelta(minutes=16))
    job(db, "chat", NOW - timedelta(minutes=15))
    job(db, "chat", NOW - timedelta(hours=3), enabled=False)
    document(db, "indexed")
    document(db, "unindexed")
    document(db, "inbox", DocumentTier.INBOX)
    with db.connect() as conn:
        for run_id, minutes in (("complete", 120), ("old", 31), ("new", 30)):
            timestamp = (NOW - timedelta(minutes=minutes)).isoformat()
            conn.execute(
                "UPDATE pipeline_runs SET started_at=? WHERE run_id=?", (timestamp, run_id)
            )
            if run_id == "complete":
                conn.execute(
                    "UPDATE pipeline_runs SET finished_at=? WHERE run_id=?",
                    (
                        (NOW - timedelta(minutes=115)).isoformat(),
                        run_id,
                    ),
                )
        conn.execute("UPDATE raw_items SET status='failed' WHERE external_id='failed-item'")
        conn.execute("UPDATE sources SET last_fetched_at=? WHERE id='fresh'", (NOW.isoformat(),))
        chunks = dict(conn.execute("SELECT doc_id, id FROM chunks"))
    db.save_chunk_embeddings(
        settings.embed_model, {chunks["indexed"]: [1.0, 0], chunks["inbox"]: [1.0, 0]}
    )
    db.save_chunk_embeddings("old-model", {chunks["unindexed"]: [1.0, 0]})
    data = queries.pipeline_health(db, settings, now=NOW)
    assert data["latest_completed_run"]["run_id"] == "complete"
    assert data["latest_completed_run"]["age_minutes"] == 115
    assert [row["run_id"] for row in data["stuck_runs"]] == ["old"]
    assert {row["id"]: row["stale"] for row in data["enabled_sources"]} == {
        "fresh": False,
        "stale": True,
    }
    assert data["failed_raw_items"] == data["overdue_watch_jobs"] == 1
    assert (data["searchable_chunks"], data["embedded_chunks"], data["vector_coverage"]) == (
        2,
        1,
        0.5,
    )
    assert data["recent_source_errors"][0]["error"] == "token=[redacted]"
    assert data["recent_source_errors"][0]["repo_errors_count"] == 1
    assert credential not in json.dumps(data)


MONITORING_SCHEMAS = {
    "bots": {"bots", "summary", "recent_sessions", "hourly_24h", "daily_7d"},
    "hardware": {"collected_at", "host", "cpu", "memory", "disk", "storage", "history"},
    "analytics": {"summary", "by_model", "daily_7d", "recent_errors"},
    "diagnostics": {
        "checked_at",
        "status",
        "score",
        "summary",
        "categories",
        "issues",
        "checks",
        "probes",
    },
    "snapshot": {
        "generated_at", "overview", "bots", "bot_controls", "hardware", "analytics", "diagnostics",
    },
}


@pytest.mark.parametrize("route", MONITORING_SCHEMAS)
def test_monitoring_endpoints_auth_schema_and_read_only(db, settings, route):
    settings.dashboard_token = uuid4().hex
    db.append_chat_turn("sample-chat", "Question", "Answer")
    contents = db.db_path.read_bytes()
    url = f"/api/{route}"
    headers = {"Authorization": f"Bearer {settings.dashboard_token}"}
    with (
        closing(sqlite3.connect(db.db_path)) as reader,
        TestClient(create_dashboard_app(settings, db)) as client,
    ):
        before = reader.execute("PRAGMA data_version").fetchone()
        assert client.get(url).status_code == 401
        assert client.post(url, headers=headers).status_code == 405
        response = client.get(url, headers=headers)
        assert response.status_code == 200
        assert set(response.json()) == MONITORING_SCHEMAS[route]
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert reader.execute("PRAGMA data_version").fetchone() == before
    assert db.db_path.read_bytes() == contents


@pytest.mark.parametrize("drop_enabled_override", [False, True])
def test_overview_and_snapshot_without_chunk_embeddings(db, settings, drop_enabled_override):
    db.upsert_source(SourceConfig(id="feed", name="Feed", type="rss", enabled=True))
    document(db, "note")
    document(db, "inbox", DocumentTier.INBOX)
    with db.connect() as conn:
        conn.execute("DROP TABLE chunk_embeddings")
        if drop_enabled_override:
            conn.execute("ALTER TABLE sources DROP COLUMN enabled_override")
        else:
            conn.execute("UPDATE sources SET enabled_override = 0 WHERE id = 'feed'")

    with TestClient(create_dashboard_app(settings, db)) as client:
        overview = client.get("/api/overview")
        snapshot = client.get("/api/snapshot")

    assert overview.status_code == snapshot.status_code == 200
    data = overview.json()
    assert snapshot.json()["overview"] == data
    assert data["chunks_count"] == 2
    assert data["searchable_chunks"] == 1
    assert data["embedded_chunks"] == 0
    assert data["vector_coverage"] == 0.0
    assert data["by_source"][0]["enabled"] == int(drop_enabled_override)


@pytest.mark.parametrize("route", ["diagnostics", "snapshot", "diagnostics/endpoint_onebot_ws"])
async def test_endpoint_probe_flag(db, settings, route):
    from httpx import ASGITransport, AsyncClient

    stats = []
    server = await asyncio.start_server(
        lambda reader, writer: (stats.append(True), writer.close()),
        "localhost",
        0,
        family=socket.AF_INET,
    )
    async with (
        server,
        AsyncClient(
            transport=ASGITransport(app=create_dashboard_app(settings, db)),
            base_url="http://localhost",
        ) as client,
    ):
        port = server.sockets[0].getsockname()[1]
        settings.onebot_ws_url = f"ws://localhost:{port}/callback?token=private"
        if route == "diagnostics/endpoint_onebot_ws":
            response = await client.get(f"/api/{route}")
            assert response.status_code == 200 and stats == [True]
            assert "private" not in response.text and "callback" not in response.text
            check = response.json()["check"]
            assert check["severity"] == "passed" and check["details"]["ok"]
            assert check["details"]["target_masked"] == f"ws://localhost:{port}"
            return

        def diagnostics(response):
            assert response.status_code == 200
            payload = response.json()
            return payload["diagnostics"] if route == "snapshot" else payload

        assert diagnostics(await client.get(f"/api/{route}"))["probes"] == []
        assert not stats
        result = diagnostics(await client.get(f"/api/{route}", params={"probe": "true"}))
        assert stats == [True]
        [probe] = result["probes"]
        assert probe["ok"] and probe["target_masked"] == f"ws://localhost:{port}"
        assert (
            next(check for check in result["checks"] if check["id"] == "endpoint_onebot_ws")[
                "severity"
            ]
            == "passed"
        )


class DashboardMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.views = []
        self.ids = set()
        self.refresh_intervals = []
        self.external = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if "id" in attributes:
            self.ids.add(attributes["id"])
        if tag == "button" and "data-view" in attributes:
            self.views.append(attributes["data-view"])
        if tag == "option":
            self.refresh_intervals.append(attributes.get("value"))
        if tag in {"link", "iframe"} or "src" in attributes:
            self.external.append((tag, attrs))


def test_offline_dashboard_markup(db, settings):
    client = TestClient(create_dashboard_app(settings, db))

    page = client.get("/")
    assert page.status_code == 200
    modern = DashboardMarkup()
    modern.feed(page.text)
    assert list(dict.fromkeys(modern.views)) == [
        "overview",
        "bots",
        "diagnostics",
        "hardware",
        "analytics",
        "workspace",
        "napcat",
    ]
    assert not modern.external
    assert {
        "networkPolicyCard", "networkPolicyPool", "networkPolicyNotice", "networkPolicyBadge",
    } <= modern.ids
    assert 'data-action="network-policy-save"' in page.text
    assert 'data-action="network-policy-reset"' in page.text
    assert "/api/network-policy" in page.text
    assert "不使用代理（直连）" in page.text
    assert 'href="/classic"' in page.text
    for hook in (
        "__xclawSetTheme",
        "__xclawSetNapCatAvailable",
        "__xclawOpenView",
        "__xclawOpenPermissionRule",
        "__xclawBack",
    ):
        assert hook in page.text
    assert "<script src=" not in page.text and "<link rel=" not in page.text
    assert "innerHTML" not in page.text
    assert "Xclaw Dashboard" in page.text

    classic = client.get("/classic")
    assert classic.status_code == 200
    shell = DashboardMarkup()
    shell.feed(classic.text)
    assert shell.views == [
        "monitor",
        "bots",
        "diagnostics",
        "hardware",
        "analytics",
        "overview",
        "runs",
        "traces",
        "documents",
        "jobs",
        "napcat",
    ]
    assert {"health-pill", "interval", "refresh", "updated", "export", "auth", "token"} <= shell.ids
    assert "sidebar-collapse" in shell.ids
    assert "xclaw-sidebar-collapsed" in classic.text
    assert "container-type: inline-size" in classic.text
    assert "sidebar-collapsed" in classic.text
    assert "max-width: 640px" in classic.text
    assert shell.refresh_intervals == ["0", "10", "30", "60"]
    assert not shell.external
    for label in (
        "Xclaw Dashboard",
        "Scheduled Jobs",
        "Manual Ingests",
        "探测外部连通性",
        "导出诊断 JSON",
        "Dashboard token",
        "24h 实时对话 p95",
        "24h 后台流水线 p95",
    ):
        assert label in classic.text
    assert "<script src=" not in classic.text and "<link rel=" not in classic.text
    assert "innerHTML" not in classic.text
    assert "document.createElementNS" in classic.text and "history.replaceState" in classic.text


@pytest.mark.parametrize(
    ("channel", "chat_id"),
    [("feishu", "oc_example"), ("qq", "qq:c2c:example"), ("onebot", "onebot:private:example")],
)
async def test_service_reports_activity_errors_and_trace_channel(
    settings,
    db,
    monkeypatch,
    channel,
    chat_id,
):
    from xclaw.channels import feishu

    messenger = SimpleNamespace(reply_text=Mock(), reply_card=Mock())
    service = FeishuBotService(
        db,
        settings,
        messenger,
        router=object(),
        enable_knowledge_tools=False,
        enable_web_tools=False,
        enable_memory=False,
    )
    reporter = runtime.BotRuntimeReporter(settings.data_dir, channel)
    service.attach_reporter(reporter)
    credential = uuid4().hex
    run_ids = []

    async def run(self, question, registry, *, on_tool, run_id):
        run_ids.append(run_id)
        if len(run_ids) == 2:
            raise RuntimeError(f"api_key={credential}")
        db.record_trace(
            run_id=run_id,
            span_name="llm.complete",
            model="test",
            latency_ms=1,
            metadata={},
        )
        return SimpleNamespace(text="Answer")

    monkeypatch.setattr(feishu.AgentLoop, "run", run)
    for message_id in ("first", "second"):
        assert await service.handle_text_message(
            chat_id=chat_id, message_id=message_id, text="Question"
        )
    assert not await service.handle_text_message(chat_id=chat_id, message_id="first", text="Again")
    reporter.flush()
    report = runtime_file(reporter)
    assert report["messages_received"] == report["messages_replied"] == 2
    assert report["errors_count"] == 1 and report["last_error"] == "api_key=[redacted]"
    assert (messenger.reply_card.call_count, messenger.reply_text.call_count) == (1, 1)
    assert len(set(run_ids)) == 2 and all(
        run_id.startswith(f"chat-{channel}-") and chat_id not in run_id for run_id in run_ids
    )
    rows = queries.bot_analytics(db, settings)["bots"]
    assert {row["channel"]: row["traces"]["calls_24h"] for row in rows} == {
        name: int(name == channel) for name in runtime.CHANNELS
    }


@pytest.mark.parametrize(("seq", "payload"), [(5, ""), (6, None), (7, {})])
def test_qq_resumed_resets_retry_delay_and_reports_online(settings, seq, payload):
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "qq")
    reporter.mark_connecting()
    client = QQWebSocketClient(Mock(), Mock(), Mock(), reporter=reporter)
    client._retry_delay = 8

    client._dispatch({"op": 0, "s": seq, "t": "RESUMED", "d": payload})

    assert client._retry_delay == 1
    assert client._last_seq == seq
    reporter.flush()
    report = runtime_file(reporter)
    assert report["status"] == "online" and report["connected"] is True


@pytest.mark.parametrize("channel", ["qq", "onebot"])
async def test_websocket_clients_report_connect_disconnect_and_reconnect(
    settings,
    monkeypatch,
    channel,
):
    reporter = runtime.BotRuntimeReporter(settings.data_dir, channel)
    states = []
    reconnected = asyncio.Event()
    for event in ("mark_connecting", "mark_connected", "mark_disconnected"):
        action = getattr(reporter, event)

        def capture(*args, action=action):
            action(*args)
            reporter.flush()
            state = runtime_file(reporter)
            states.append(state)
            if state["connected"] and state["reconnect_count"] == 1:
                reconnected.set()

        monkeypatch.setattr(reporter, event, capture)

    drained = AsyncMock()
    service = SimpleNamespace(drain=drained)
    hold = asyncio.Event()
    attempts = 0

    class GatewaySocket:
        def __init__(self, attempt):
            self.attempt = attempt
            self.frames = iter(
                [
                    {"op": 10, "d": {"heartbeat_interval": 60000}},
                    {"op": 0, "t": "READY", "d": {"session_id": "session"}, "s": 1},
                ]
            )
            self.send = AsyncMock()

        async def recv(self):
            frame = next(self.frames, None)
            if frame is not None:
                return json.dumps(frame)
            await self.__anext__()

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.attempt == 1:
                raise OSError("disconnected")
            await hold.wait()
            raise StopAsyncIteration

    @asynccontextmanager
    async def connect(url, **options):
        nonlocal attempts
        attempts += 1
        yield GatewaySocket(attempts)

    if channel == "qq":
        client = QQWebSocketClient(
            SimpleNamespace(get_token=lambda: uuid4().hex),
            Mock(),
            service,
            api_base="https://example.test",
            reporter=reporter,
        )
        monkeypatch.setattr(client, "_get_gateway", lambda token: "wss://example.test/gateway")
    else:
        settings.onebot_ws_url = "ws://example.test/gateway"
        actions = OneBotActionClient(asyncio.get_running_loop())
        client = OneBotWebSocketClient(settings, actions, service, reporter=reporter)
    task = asyncio.create_task(client.run_forever(connect=connect))
    try:
        await asyncio.wait_for(reconnected.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert attempts == 2
    assert [(state["status"], state["reconnect_count"]) for state in states] == [
        ("connecting", 0),
        ("online", 0),
        ("degraded", 0),
        ("connecting", 1),
        ("online", 1),
    ]
    assert states[2]["last_error"] == "OSError"
    assert states[2]["last_disconnected_at"] and states[-1]["last_connected_at"]
    assert states[-1]["errors_count"] == 1
    drained.assert_awaited_once()


@pytest.fixture
def detail_client(db, settings, monkeypatch, diagnostic_inputs):
    monkeypatch.setattr("xclaw.observability.app.utc_now", lambda: NOW)

    def sample(self, settings, *, now):
        return {**diagnostic_inputs["hardware"],
                "storage": hardware.collect_workspace_storage(settings, now)}

    monkeypatch.setattr(hardware.HardwareMonitor, "sample", sample)
    with TestClient(create_dashboard_app(settings, db)) as client:
        yield client


def detail(client, check_id, view, *, probe=False):
    response = client.get(f"/api/diagnostics/{check_id}", params={"probe": probe})
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {
        "checked_at", "check", "summary", "target_view", "target_label", "commands", "sections",
        "actions",
    }
    assert data["checked_at"] == NOW.isoformat()
    assert data["check"]["id"] == check_id
    assert data["target_view"] == view
    for field in ("summary", "target_label"):
        assert any("\u4e00" <= char <= "\u9fff" for char in data[field])
    for command in data["commands"]:
        assert command["label"] and command["command"]
    assert data["sections"]
    for section in data["sections"]:
        assert section["title"]
        if section["kind"] == "kv":
            assert section["items"]
            for item in section["items"]:
                assert item["label"] and isinstance(item["value"], str)
        else:
            assert section["kind"] == "table" and section["empty_text"]
            for column in section["columns"]:
                assert column["key"] and column["label"]
                assert column["format"] in {"text", "time", "ms", "num", "badge", "code"}
            keys = {column["key"] for column in section["columns"]}
            assert all(set(row) == keys for row in section["rows"])
    return data


def kv_fields(data):
    return {
        item["label"]: item["value"]
        for section in data["sections"] if section["kind"] == "kv" for item in section["items"]
    }


def commands(data):
    return {item["command"] for item in data["commands"]}


def test_diagnostic_detail_auth_read_only_and_unknown(detail_client, settings, db, monkeypatch):
    settings.dashboard_token = uuid4().hex
    url = "/api/diagnostics/llm_errors"
    contents = db.db_path.read_bytes()
    connect = Mock(wraps=sqlite3.connect)
    monkeypatch.setattr(sqlite3, "connect", connect)
    probe = AsyncMock(return_value=[])
    monkeypatch.setattr("xclaw.observability.app.probe_configured_endpoints", probe)
    assert detail_client.get("/api/diagnostics/endpoint_onebot_ws").status_code == 401
    assert detail_client.get(url, params={"token": "wrong"}).status_code == 401
    probe.assert_not_awaited()
    connect.assert_not_called()
    detail_client.headers["Authorization"] = f"Bearer {settings.dashboard_token}"
    assert detail_client.post(url).status_code == 405
    response = detail_client.get(url)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert connect.call_count >= 4
    for call in connect.call_args_list:
        assert call.args[0] == db.db_path.resolve().as_uri() + "?mode=ro"
        assert call.kwargs["uri"] is True
    assert db.db_path.read_bytes() == contents
    response = detail_client.get("/api/diagnostics/not_a_check")
    assert response.status_code == 404
    assert response.json() == {"detail": "Diagnostic check not found"}
    probe.assert_not_awaited()


def test_diagnostic_detail_hardware(detail_client, diagnostic_inputs):
    memory = diagnostic_inputs["hardware"]["memory"]
    memory.update(ram_total_mb=1024, ram_available_mb=120, ram_percent=80)
    checks = {c["id"]: c for c in detail_client.get("/api/diagnostics").json()["checks"]}
    for key, warning, critical, command in [
        ("ram", "85%", "92%", "free -h"), ("swap", "50%", "80%", "free -h"),
        ("disk", "80%", "90%", "df -h"), ("cpu_load", "1.5", "2.5", "docker stats --no-stream"),
    ]:
        data = detail(detail_client, key, "hardware")
        assert data["check"] == checks[key]
        assert command in commands(data)
        fields = kv_fields(data)
        assert warning in fields["警告阈值"] and critical in fields["严重阈值"]
        if key == "ram":
            assert data["check"]["severity"] == "warning"
            assert fields["可用内存警告阈值"] == "< 204.8 MB"
            assert fields["可用内存严重阈值"] == "< 102.4 MB"
            assert "120" in data["summary"]


def test_diagnostic_detail_bot_checks(detail_client, settings, db):
    settings.onebot_ws_url = "ws://localhost"
    chat_id = f"onebot:private:{uuid4().hex}"
    updated = (NOW - timedelta(seconds=12)).isoformat()
    reporter = runtime.BotRuntimeReporter(settings.data_dir, "onebot")
    reporter.path.parent.mkdir(exist_ok=True)
    reporter.path.write_text(json.dumps(dict(
        updated_at=updated, status="degraded", mode="full", consecutive_reconnects=6,
        disconnect_count_1h=8, reconnect_count=31, active_errors_count=1,
        active_error=f"{chat_id} token=private-value", active_error_at=updated,
        last_error="historical-secret",
    )))
    db.append_chat_turn(chat_id, "private question", "private reply")
    with db.connect() as conn:
        conn.execute("UPDATE chat_messages SET created_at=?", (updated,))
    trace(db, "edit-onebot-ok", NOW, 10)
    trace(db, "vision-onebot-bad", NOW, 20, status="error", error="Bearer private-value")
    trace(db, "chat-onebot-old", NOW - timedelta(days=2), 15, status="invalid_output")
    for i in range(35):
        trace(db, f"chat-qq-{i}", NOW, 100, status="error", error="other")
    for check in ("runtime", "reconnects", "errors", "llm_errors"):
        data = detail(detail_client, f"onebot_{check}", "bots")
        encoded = json.dumps(data)
        for secret in (chat_id, "private-value", "historical-secret", "private question"):
            assert secret not in encoded
        fields = kv_fields(data)
        assert fields["状态"] == "degraded" and fields["模式"] == "full"
        assert fields["进程模式"] == "暂无数据"
        assert fields["当前错误时间"] == updated
        assert runtime.mask_chat_id(chat_id) in fields["当前错误"]
        assert float(fields["距上次心跳 (秒)"]) == 12
        assert [fields[k] for k in ("连续重连次数", "近 1 小时断开次数", "累计重连次数")] == [
            "6", "8", "31",
        ]
        assert fields["模型调用次数"] == fields["消息数"] == "2" and fields["失败次数"] == "1"
        rows = data["sections"][-1]["rows"]
        assert [r["run_id"] for r in rows] == ["vision-onebot-bad", "chat-onebot-old"]
        assert rows[0]["error_summary"] == "Bearer [redacted]"


def test_diagnostic_detail_reports_shared_and_independent_processes(detail_client, settings):
    settings.onebot_ws_url = "ws://localhost"
    settings.feishu_app_id = settings.feishu_app_secret = "fixture"
    settings.qq_app_id = settings.qq_app_secret = "fixture"
    directory = settings.data_dir / "runtime"
    directory.mkdir()
    for channel in runtime.CHANNELS:
        (directory / f"bot_{channel}.json").write_text(json.dumps({
            "pid": 1, "hostname": "other" if channel == "onebot" else "shared",
            "status": "online", "updated_at": NOW.isoformat(),
        }))

    for channel in runtime.CHANNELS:
        fields = kv_fields(detail(detail_client, f"{channel}_runtime", "bots"))
        expected = "独立进程（PID 1）" if channel == "onebot" else "共享进程（PID 1，共 2 通道）"
        assert fields["进程模式"] == expected


@pytest.mark.parametrize(("calls", "slow", "severity", "exempt"), [
    (1, 1, "skipped", False),
    (9, 1, "passed", True),
    (9, 2, "warning", False),
    (20, 1, "passed", False),
    (20, 2, "warning", False),
])
def test_diagnostic_chat_latency_small_samples(detail_client, db, calls, slow, severity, exempt):
    fast = [1_000 + i for i in range(calls - slow)]
    latencies = fast + [175_000 - 10_000 * i for i in range(slow)]
    for index, latency in enumerate(latencies):
        trace(db, f"chat-test-{index}", NOW, latency)

    data = detail(detail_client, "llm_chat_latency", "analytics")
    check = data["check"]
    assert check["severity"] == severity
    ranked = sorted(latencies)
    p95 = ranked[-2] if calls == 20 else 175_000
    p50 = ranked[(calls - 1) // 2]
    second_max = ranked[-2] if calls >= 2 else None
    assert check["details"] == {
        "calls": calls, "latency_ms": p95, "p50_latency_ms": p50, "threshold_ms": 45_000,
        **({"second_max_latency_ms": second_max} if second_max is not None else {}),
        **({"outlier_exempted": True} if exempt else {}),
    }
    fields = kv_fields(data)
    assert float(fields["实时对话中位延迟 p50 (ms)"]) == p50
    if second_max is None:
        assert "实时对话次慢调用 (ms)" not in fields
        assert "样本不足 2 次，跳过 p95 延迟告警" in data["summary"]
    else:
        assert float(fields["实时对话次慢调用 (ms)"]) == second_max
        if exempt:
            assert "原始 p95" in data["summary"] and "单次离群长调用" in data["summary"]
            assert "次慢调用与中位延迟均未超过警告阈值" in data["summary"]
        else:
            assert "超过 45000.0 ms 时告警" in data["summary"]


def test_diagnostic_detail_llm_windows_and_rankings(detail_client, db, settings):
    settings.dashboard_chat_p95_warning_ms = 100
    settings.dashboard_llm_p95_warning_ms = 500
    for i in range(17):
        trace(db, f"chat-qq-{i}", NOW, i)
        trace(db, f"pipeline-{i}", NOW, 100 + i)
        trace(db, f"failed-{i}", NOW, 9999, status="invalid_output", error="api_key=secret-value")
    trace(db, "edit-feishu-1", NOW - timedelta(days=1), 300)
    trace(db, "vision-onebot-2", NOW, 250)
    trace(db, None, NOW, 400, span="llm.stream")
    trace(db, None, NOW, 600)
    trace(db, "embedding", NOW, 5000, span="llm.embed")
    for when in [NOW - timedelta(days=1, seconds=1), NOW + timedelta(seconds=1)]:
        trace(db, "chat-outside", when, 8000)
        trace(db, "outside", when, 8000)
        trace(db, "failed-outside", when, 8000, status="error")

    checks = {c["id"]: c for c in detail_client.get("/api/diagnostics").json()["checks"]}
    for key in ("llm_chat_latency", "llm_latency", "llm_errors"):
        data = detail(detail_client, key, "analytics")
        assert data["check"] == checks[key]
        fields = kv_fields(data)
        assert fields["实时对话调用次数"] == "20"
        assert fields["后台流水线调用次数"] == "18"
        assert fields["失败次数"] == "17"
        assert "批处理/周报调用次数" not in fields and "批处理/周报 p95 (ms)" not in fields
        rows = data["sections"][-1]["rows"]
        assert len(rows) == 15
        if key == "llm_errors":
            assert [r["run_id"] for r in rows] == [f"failed-{i}" for i in range(16, 1, -1)]
            assert all(r["error_summary"] == "api_key=[redacted]" for r in rows)
        else:
            chat = key == "llm_chat_latency"
            assert float(fields["实时对话警告阈值 (ms)"]) == 100
            assert float(fields["后台流水线警告阈值 (ms)"]) == 500
            expected = [400, 300, 250, *range(16, 4, -1)] if chat else [600, *range(116, 102, -1)]
            assert [r["latency_ms"] for r in rows] == expected
            assert all(r["status"] == "ok" for r in rows)


def test_reset_latency_baseline_end_to_end(db, settings, monkeypatch):
    settings.dashboard_enable_actions = True
    settings.dashboard_token = "dashboard-test-token"
    settings.l1_api_key, settings.l2_api_key = "upstream-test-key", ""
    settings.l1_base_url = "https://upstream.invalid/v1"
    client_type = httpx.AsyncClient
    request = Mock(return_value=httpx.Response(200))
    monkeypatch.setattr(actions.httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(request), **kwargs,
    ))
    monkeypatch.setattr(actions, "perf_counter", Mock(side_effect=[0, 0.0312]))
    current = NOW
    monkeypatch.setattr(actions, "utc_now", lambda: current)
    monkeypatch.setattr("xclaw.observability.app.utc_now", lambda: current)

    historical = NOW - timedelta(hours=1)
    trace(db, "chat-qq-old", historical, 160_000)
    trace(db, "chat-onebot-old", historical, 150_000)
    trace(db, "pipeline-old", historical, 140_000)
    trace(db, "weekly-old", historical, 130_000)
    trace(db, "pipeline-error-old", historical, 180_000, status="error")
    with db.connect() as conn:
        traces_before = conn.execute("SELECT * FROM traces ORDER BY id").fetchall()
        conn.execute("DROP TABLE app_settings")
    before = queries.llm_analytics(db, now=NOW)
    bots_before = queries.bot_analytics(db, settings, now=NOW)
    latency_checks = {"llm_chat_latency", "llm_latency"}

    def get_latency_checks(client):
        response = client.get("/api/diagnostics")
        assert response.status_code == 200
        return {c["id"]: c for c in response.json()["checks"] if c["id"] in latency_checks}

    with TestClient(
        create_dashboard_app(settings, db, start_alert_monitor=False),
        headers={"Authorization": f"Bearer {settings.dashboard_token}"},
    ) as client:
        assert {c["severity"] for c in get_latency_checks(client).values()} == {"warning"}

        reset = client.post("/api/actions/reset_latency_baseline")
        assert reset.status_code == 200
        result = reset.json()
        assert result["status"] == "completed"
        baseline = NOW.isoformat()
        assert result["details"] == {
            "baseline_at": baseline, "probed_targets": "l1", "proxy_latency_ms": None,
            "upstream_latency_ms": 31.2,
        }
        assert "31.2 ms" in result["summary"] and "重置 p95 延迟告警窗口" in result["summary"]
        request.assert_called_once()
        assert db.get_app_setting(queries.LATENCY_BASELINE_KEY) == baseline
        with db.connect() as conn:
            assert conn.execute("SELECT * FROM traces ORDER BY id").fetchall() == traces_before

        after = queries.llm_analytics(db, now=NOW)
        for key in ("by_model", "daily_7d", "recent_errors"):
            assert after[key] == before[key]
        for key, value in before["summary"].items():
            if not key.startswith(("interactive_", "pipeline_", "batch_", "latency_baseline_at")):
                assert after["summary"][key] == value
        for category in ("interactive", "pipeline", "batch"):
            assert after["summary"][f"{category}_calls_24h"] == 0
            assert after["summary"][f"{category}_p95_latency_ms_24h"] is None
        assert after["summary"]["latency_baseline_at"] == baseline
        assert queries.bot_analytics(db, settings, now=NOW) == bots_before

        skipped = get_latency_checks(client)
        for check_id, check in skipped.items():
            assert check["severity"] == "skipped"
            assert check["details"]["baseline_since"] == baseline
            data = detail(client, check_id, "analytics")
            assert data["check"] == check
            assert kv_fields(data)["延迟基线起点"] == baseline
            assert data["sections"][-1]["rows"] == []
            assert data["summary"] == (
                f"延迟告警窗口已于 {baseline} 重置，重置后暂无新的成功调用，"
                "待新请求进入后自动评估。"
            )

        trace(db, "chat-qq-new", NOW, 110_000)
        data = detail(client, "llm_chat_latency", "analytics")
        assert data["check"]["severity"] == "skipped"
        assert data["summary"] == (
            f"延迟告警窗口已于 {baseline} 重置，"
            "重置后仅有 1 次成功的实时对话调用，样本不足 2 次，暂跳过 p95 延迟告警。"
        )
        [row] = data["sections"][-1]["rows"]
        assert row["run_id"] == "chat-qq-new"

        current = NOW + timedelta(minutes=1)
        trace(db, "chat-onebot-new", current, 120_000)
        trace(db, "pipeline-new", current, 125_000)
        checks = get_latency_checks(client)
        for check_id, ids in (
            ("llm_chat_latency", ["chat-onebot-new", "chat-qq-new"]),
            ("llm_latency", ["pipeline-new"]),
        ):
            data = client.get(f"/api/diagnostics/{check_id}").json()
            check = checks[check_id]
            assert check["severity"] == "warning" and data["check"] == check
            assert check["details"]["baseline_since"] == baseline
            assert [row["run_id"] for row in data["sections"][-1]["rows"]] == ids

        current = NOW + timedelta(days=1, seconds=1)
        checks = get_latency_checks(client)
        assert all("baseline_since" not in check["details"] for check in checks.values())
        assert checks["llm_chat_latency"]["severity"] == "skipped"
        assert checks["llm_latency"]["severity"] == "warning"
        assert queries.llm_analytics(db, now=current)["summary"]["latency_baseline_at"] is None
        assert db.get_app_setting(queries.LATENCY_BASELINE_KEY) == baseline


def test_latency_evidence_uses_snapshot_window_during_reset(detail_client, db, monkeypatch):
    original_baseline = (NOW - timedelta(minutes=2)).isoformat()
    db.set_app_setting(queries.LATENCY_BASELINE_KEY, original_baseline)
    trace(db, "pipeline-before", NOW - timedelta(minutes=3), 135_000)
    trace(db, "pipeline-in-window", NOW - timedelta(minutes=1), 95_000)
    pipeline_health = queries.pipeline_health

    def reset_after_analytics(*args, **kwargs):
        db.set_app_setting(queries.LATENCY_BASELINE_KEY, (NOW + timedelta(seconds=1)).isoformat())
        return pipeline_health(*args, **kwargs)

    monkeypatch.setattr(queries, "pipeline_health", reset_after_analytics)
    data = detail(detail_client, "llm_latency", "analytics")
    assert data["check"]["details"]["baseline_since"] == original_baseline
    assert data["check"]["details"]["latency_ms"] == 95_000
    [row] = data["sections"][-1]["rows"]
    assert row["run_id"] == "pipeline-in-window"


@pytest.mark.parametrize("pipeline_latency", [1_000, None])
def test_diagnostic_detail_isolates_weekly_batch_latency(
    detail_client, db, pipeline_latency: int | None,
):
    db.record_pipeline_run("legacy-run-id", "weekly", "completed")
    trace(db, "legacy-run-id", NOW, 299_000)
    trace(db, "weekly-prefixed", NOW, 240_000)
    trace(db, "weekly-prefixed", NOW, 400_000, span="llm.embed")
    trace(db, "weekly-prefixed", NOW, 500_000, status="error")
    trace(db, "weekly-older", NOW - timedelta(days=2), 600_000)
    trace(db, "weekly-stream", NOW, 2_000, span="llm.stream")
    has_pipeline = pipeline_latency is not None
    if has_pipeline:
        trace(db, "pipeline-test", NOW, pipeline_latency)

    summary = queries.llm_analytics(db, now=NOW)["summary"]
    assert summary["p95_latency_ms_24h"] == 400_000
    assert (summary["batch_calls_24h"], summary["batch_p95_latency_ms_24h"]) == (2, 299_000)
    assert summary["interactive_calls_24h"] == 1
    assert summary["interactive_p95_latency_ms_24h"] == 2_000
    assert summary["pipeline_p95_latency_ms_24h"] == pipeline_latency
    assert summary["pipeline_calls_24h"] == int(has_pipeline)

    batch = queries.diagnostic_traces(db, NOW, latency="batch")
    assert [(row["run_id"], row["latency_ms"]) for row in batch] == [
        ("legacy-run-id", 299_000), ("weekly-prefixed", 240_000),
    ]
    pipeline = queries.diagnostic_traces(db, NOW, latency="pipeline")
    assert [row["run_id"] for row in pipeline] == (["pipeline-test"] if has_pipeline else [])

    data = detail(detail_client, "llm_latency", "analytics")
    assert data["check"]["severity"] == ("passed" if has_pipeline else "skipped")
    assert data["sections"][-1]["rows"] == pipeline
    fields = kv_fields(data)
    assert fields["批处理/周报调用次数"] == "2"
    assert float(fields["批处理/周报 p95 (ms)"]) == 299_000


def test_diagnostic_detail_run_order_checkpoints_and_resume(detail_client, db):
    db.record_pipeline_run("stuck", "heartbeat", "running")
    db.record_pipeline_run("retry", "digest", "interrupted", initial_checkpoint=("collect", {}))
    db.save_checkpoint("retry", "triage", {})
    for index in range(10):
        db.record_pipeline_run(f"done-{index}", "digest", "completed")
    db.record_pipeline_run("failed", "heartbeat", "failed", error="token=run-secret")
    db.record_pipeline_run("ignored", "collect", "failed", initial_checkpoint=("collect", {}))
    with db.connect() as conn:
        conn.execute("UPDATE pipeline_runs SET started_at=?, finished_at=NULL", (NOW.isoformat(),))
        conn.execute("UPDATE pipeline_runs SET started_at=? WHERE run_id='stuck'",
                     ((NOW - timedelta(minutes=31)).isoformat(),))
    for key in ("heartbeat_freshness", "stuck_runs"):
        data = detail(detail_client, key, "runs")
        assert commands(data) == {"xclaw resume retry", "xclaw run-heartbeat"}
        rows = data["sections"][0]["rows"]
        assert len(rows) == 10 and all(r["run_id"] != "ignored" for r in rows)
        stuck = key == "stuck_runs"
        assert (rows[0]["run_id"] == "stuck") == stuck
        assert rows[int(stuck)]["error"] == "token=[redacted]"
    with db.connect() as conn:
        conn.execute("DELETE FROM pipeline_runs WHERE status='completed'")
        conn.execute("UPDATE pipeline_runs SET status='completed' WHERE run_id='retry'")
    data = detail(detail_client, "heartbeat_freshness", "runs")
    assert commands(data) == {"xclaw run-heartbeat"}
    assert data["sections"][0]["rows"][1]["last_checkpoint"] == "triage"


def test_diagnostic_detail_sources_and_failed_items(detail_client, db):
    for name in ("fresh", "old", "never", "disabled"):
        db.upsert_source(SourceConfig(id=name, name=name.title(), type="rss", enabled=True))
    db.record_pipeline_run("latest", "heartbeat", "completed")
    db.save_checkpoint("latest", "collect", {"sources": [
        {"source_id": "old", "error": "token=source-secret"},
        {"source_name": "Never", "error": "https://private.example/path"},
    ]})
    with db.connect() as conn:
        conn.execute("UPDATE sources SET enabled_override=0 WHERE id='disabled'")
        conn.execute("UPDATE sources SET last_fetched_at=? WHERE id='fresh'",
                     ((NOW - timedelta(days=1)).isoformat(),))
        conn.execute("UPDATE sources SET last_fetched_at=? WHERE id='old'",
                     ((NOW - timedelta(days=2)).isoformat(),))
        conn.executemany("""
            INSERT INTO raw_items (source_id, source_type, external_id, url, normalized_url,
                                   url_hash, title, fetched_at, status, l1_reason)
            VALUES ('old', 'rss', ?, 'url', 'url', ?, ?, ?, 'failed', 'password=raw-secret')
        """, [(str(i), str(i), f"title {i}", NOW.isoformat()) for i in range(31)])
    data = detail(detail_client, "stale_sources", "runs")
    assert commands(data) == {"xclaw collect"}
    assert "source-secret" not in json.dumps(data) and "private.example" not in json.dumps(data)
    rows = data["sections"][0]["rows"]
    assert [(r["id"], r["status"], r["error"]) for r in rows] == [
        ("never", "过期", "[url redacted]"), ("old", "过期", "token=[redacted]"),
        ("fresh", "正常", None),
    ]
    data = detail(detail_client, "failed_raw_items", "runs")
    assert data["check"]["details"]["count"] == 31
    rows = data["sections"][0]["rows"]
    assert len(rows) == 30 and rows[0]["title"] == "title 30"
    assert all(r["source_id"] == "old" and r["l1_reason"] == "password=[redacted]" for r in rows)


def test_diagnostic_detail_jobs_privacy_and_overdue_boundary(detail_client, db):
    chat_id = f"qq:group:{uuid4().hex}"
    job(db, "onebot:private:disabled", NOW - timedelta(hours=3), enabled=False)
    job(db, "oc_private", NOW - timedelta(minutes=15))
    job(db, chat_id, NOW - timedelta(minutes=16))
    with db.connect() as conn:
        conn.execute("UPDATE watch_jobs SET title=query_or_message WHERE chat_id='oc_private'")
        conn.execute("UPDATE watch_jobs SET title='Feed ' || chat_id WHERE chat_id=?", (chat_id,))
    data = detail(detail_client, "overdue_watch_jobs", "jobs")
    assert data["check"]["details"]["count"] == 1
    assert "topic" not in json.dumps(data) and chat_id not in json.dumps(data)
    overdue, current = data["sections"][0]["rows"]
    assert overdue["name"] == f"Feed {runtime.mask_chat_id(chat_id)}"
    assert overdue["channel"] == "qq" and overdue["status"] == "逾期"
    assert current["name"] == "[redacted]" and current["channel"] == "feishu"
    assert current["status"] == "正常" and current["schedule"] == "daily 09:00"


def test_diagnostic_detail_probe_policy(detail_client, monkeypatch, settings):
    result = dict(name="llm_proxy", target_masked="https://proxy.example:443", ok=False,
                  latency_ms=10, error="Bearer endpoint-secret")
    probe = AsyncMock(return_value=[result])
    monkeypatch.setattr("xclaw.observability.app.probe_configured_endpoints", probe)
    detail(detail_client, "ram", "hardware")
    probe.assert_not_awaited()
    detail(detail_client, "ram", "hardware", probe=True)
    probe.assert_awaited_once()
    assert probe.await_args.args == (settings,)
    assert probe.await_args.kwargs["db"].db_path == settings.db_path
    assert probe.await_args.kwargs["db"]._read_only
    for flag in (False, True):
        data = detail(detail_client, "endpoint_llm_proxy", "diagnostics", probe=flag)
        assert data["check"]["severity"] == "critical"
        assert "endpoint-secret" not in json.dumps(data)
        fields = kv_fields(data)
        assert fields["目标"] == result["target_masked"] and fields["耗时 (ms)"] == "10"
        assert fields["错误"] == "Bearer [redacted]"
    assert detail_client.get("/api/diagnostics/endpoint_unknown").status_code == 404
    assert probe.await_count == 4


def test_diagnostic_detail_storage_files_and_wal(detail_client, settings):
    backups, generated = settings.data_dir / "backups", settings.data_dir / "generated"
    for directory in (backups, generated):
        directory.mkdir(exist_ok=True)
    for i in range(17):
        with (generated / f"{i}.txt").open("wb") as file:
            file.truncate(i * MIB)
        path = backups / f"xclaw-backup-{i}.tar.gz"
        path.write_bytes(b"backup")
        stamp = (NOW - timedelta(hours=i + 1)).timestamp()
        os.utime(path, (stamp, stamp))
    (backups / "unrelated.tar.gz").touch()
    (generated / "link").symlink_to(generated / "16.txt")
    (backups / "xclaw-backup-link.tar.gz").symlink_to(backups / "unrelated.tar.gz")
    data = detail(detail_client, "backup_freshness", "hardware")
    assert commands(data) == {"xclaw backup"} and kv_fields(data)["备份数"] == "17"
    rows = data["sections"][-1]["rows"]
    assert [r["name"] for r in rows] == [f"xclaw-backup-{i}.tar.gz" for i in range(10)]
    assert rows[0]["modified_at"] == (NOW - timedelta(hours=1)).isoformat()
    data = detail(detail_client, "generated_quota", "hardware")
    fields = kv_fields(data)
    assert fields["文件数"] == "17" and float(fields["容量上限 (MB)"]) == 4
    rows = data["sections"][-1]["rows"]
    assert [r["size_mb"] for r in rows] == list(range(16, 1, -1))
    assert rows[0]["name"] == "16.txt"
    data = detail(detail_client, "sqlite_wal", "hardware")
    assert commands(data) == {"xclaw status"}
    assert set(kv_fields(data)) == {"数据库 (MB)", "WAL (MB)", "SHM (MB)"}


def test_diagnostic_detail_vectors_grouped_by_document(detail_client, db, settings):
    for i in range(21):
        document(db, f"missing-{i}")
    document(db, "indexed")
    document(db, "inbox", DocumentTier.INBOX)
    document(db, "partial")
    db.upsert_document_with_chunks(db.get_document_record("partial"), ["a", "b", "c"])
    with db.connect() as conn:
        chunks = dict(conn.execute("SELECT doc_id, id FROM chunks"))
    db.save_chunk_embeddings(
        settings.embed_model, {chunks["indexed"]: [1, 0], chunks["partial"]: [1, 0]},
    )
    db.save_chunk_embeddings("previous-model", {chunks["missing-0"]: [1, 0]})
    data = detail(detail_client, "vector_coverage", "hardware")
    assert commands(data) == {"xclaw index-vectors"}
    fields = kv_fields(data)
    assert fields["嵌入模型"] == settings.embed_model
    assert fields["可检索分块"] == "25" and fields["已嵌入分块"] == "2"
    assert fields["覆盖率"] == "8.00%"
    rows = data["sections"][-1]["rows"]
    assert len(rows) == 20
    assert rows[0]["doc_id"] == "partial" and rows[0]["missing_chunks"] == 2
    assert all(r["doc_id"].startswith("missing-") and r["missing_chunks"] == 1 for r in rows[1:])


def test_diagnostic_detail_legacy_partial_tables(detail_client, db, settings):
    settings.onebot_ws_url = "ws://localhost"
    document(db, "no-vector-table")
    with db.connect() as conn:
        conn.executescript("""
            DROP TABLE chunk_embeddings;
            DROP TABLE checkpoints;
            DROP TABLE chat_messages;
            DROP TABLE feedback_events;
            DROP TABLE qq_group_members;
            DROP TABLE traces;
            CREATE TABLE traces (run_id TEXT, created_at TEXT, status TEXT);
            DROP TABLE pipeline_runs;
            CREATE TABLE pipeline_runs (
                run_id TEXT, pipeline_type TEXT, status TEXT, started_at TEXT
            );
            DROP TABLE watch_jobs;
            CREATE TABLE watch_jobs (id INTEGER, enabled INTEGER, next_run_at TEXT);
            ALTER TABLE sources DROP COLUMN enabled_override;
            ALTER TABLE raw_items DROP COLUMN l1_reason;
        """)
        conn.execute("INSERT INTO traces VALUES ('chat-onebot-test', ?, 'error')",
                     (NOW.isoformat(),))
        conn.execute("INSERT INTO pipeline_runs VALUES ('old', 'digest', 'failed', ?)",
                     (NOW.isoformat(),))
        conn.execute("INSERT INTO watch_jobs VALUES (1, 1, ?)", (NOW.isoformat(),))
    for key, view in [("llm_errors", "analytics"), ("onebot_errors", "bots")]:
        data = detail(detail_client, key, view)
        [row] = data["sections"][-1]["rows"]
        assert row["run_id"] == "chat-onebot-test" and row["error_summary"] is None
    data = detail(detail_client, "heartbeat_freshness", "runs")
    [run] = data["sections"][0]["rows"]
    assert run["last_checkpoint"] is run["error"] is run["finished_at"] is None
    assert commands(data) == {"xclaw run-heartbeat"}
    data = detail(detail_client, "vector_coverage", "hardware")
    assert data["sections"][-1]["rows"][0]["doc_id"] == "no-vector-table"
    assert detail(detail_client, "overdue_watch_jobs", "jobs")["sections"][0]["rows"]
    with db.connect() as conn:
        for table in ("traces", "pipeline_runs", "watch_jobs", "raw_items", "sources", "chunks"):
            conn.execute(f"DROP TABLE {table}")
    for key, view in [
        ("llm_errors", "analytics"), ("llm_latency", "analytics"), ("onebot_runtime", "bots"),
        ("stuck_runs", "runs"), ("stale_sources", "runs"), ("failed_raw_items", "runs"),
        ("overdue_watch_jobs", "jobs"), ("vector_coverage", "hardware"),
    ]:
        assert detail(detail_client, key, view)["sections"][-1]["rows"] == []
