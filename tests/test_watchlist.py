"""Offline coverage for watch job schedules, storage, tools, and delivery."""

import asyncio
import json
import os
import re
from calendar import monthrange
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfoNotFoundError

import pytest
from fastapi.testclient import TestClient

from xclaw.config import Settings
from xclaw.llm.router import ModelRouter
from xclaw.observability.app import create_dashboard_app
from xclaw.pipeline import watchlist
from xclaw.pipeline.export import LATEST_IMAGE_PREFIX, save_generated_artifact
from xclaw.pipeline.watchlist import WatchScheduler, compute_next_run, format_local_time
from xclaw.storage.db import Database
from xclaw.storage.retrieval import RetrievalHit
from xclaw.tools.registry import ToolError, ToolRegistry
from xclaw.tools.watchlist import (
    is_admin_watch_job,
    manage_watch_job,
    register_watchlist_tools,
    update_watch_job,
)
from xclaw.tools.web import WebSearchHit, WebSearchResponse

NOW = datetime(2026, 12, 3, 1, tzinfo=UTC)  # Thursday, 09:00 in Shanghai.


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, l1_api_key="")
    db = Database(settings.db_path)
    db.init_schema()
    return db, settings


def add_job(db, **overrides):
    return db.create_watch_job(
        **{
            "chat_id": "chat",
            "kind": "reminder",
            "title": "Reminder",
            "query_or_message": "Send application",
            "schedule_kind": "daily",
            "schedule_value": "09:00",
            "next_run_at": NOW.isoformat(),
            **overrides,
        }
    )


async def test_idle_scheduler_cleans_artifacts_every_six_hours(workspace):
    db, settings = workspace
    settings.generated_artifact_max_age_days = 1
    scheduler = WatchScheduler(db, settings, SimpleNamespace())
    active = save_generated_artifact(settings.data_dir, "current.jpg", b"active")
    expired = save_generated_artifact(settings.data_dir, "expired.txt", b"expired")
    soon = save_generated_artifact(settings.data_dir, "soon.txt", b"soon")
    for path, age in [(active, 25), (expired, 25), (soon, 22)]:
        modified = (NOW - timedelta(hours=age)).timestamp()
        os.utime(path, (modified, modified))
    db.set_app_setting(f"{LATEST_IMAGE_PREFIX}chat", active.name)

    assert await scheduler.tick(now=NOW) == 0
    assert not expired.exists()
    assert await scheduler.tick(now=NOW + timedelta(hours=5)) == 0
    assert soon.exists()
    assert await scheduler.tick(now=NOW + timedelta(hours=6)) == 0
    assert not soon.exists()
    assert active.read_bytes() == b"active"


async def test_scheduler_delivers_due_jobs_when_artifact_cleanup_fails(
    workspace, monkeypatch, caplog,
):
    db, settings = workspace
    add_job(db)
    cards = []
    messenger = SimpleNamespace(send_card=lambda *args: cards.append(args))
    scheduler = WatchScheduler(db, settings, messenger)

    def fail(*args, **kwargs):
        raise PermissionError("artifact directory is read-only")

    monkeypatch.setattr(watchlist, "cleanup_chat_artifacts", fail)
    assert await scheduler.tick(now=NOW) == 1
    assert len(cards) == 1
    assert "Could not clean up generated artifacts" in caplog.text


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        ("once", "2026-12-03T09:01", NOW + timedelta(minutes=1)),
        ("once", "2026-12-03 10:00:15+08:00", NOW + timedelta(hours=1, seconds=15)),
        ("once", "2026-12-03T03:00Z", NOW + timedelta(hours=2)),
        ("daily", "09:01", NOW + timedelta(minutes=1)),
        ("daily", "09:00", NOW + timedelta(days=1)),
        ("daily", "00:00", NOW + timedelta(hours=15)),
        ("daily", "23:59", NOW + timedelta(hours=14, minutes=59)),
        ("weekly", "thu 09:00", NOW + timedelta(days=7)),
        ("weekly", "THU 09:01", NOW + timedelta(minutes=1)),
        ("weekly", "MON 09:00", NOW + timedelta(days=4)),
    ],
)
def test_next_run(kind, value, expected):
    result = compute_next_run(kind, value, after=NOW)
    assert result == expected and result.tzinfo is UTC


@pytest.mark.parametrize(
    ("value", "after", "expected"),
    [
        ("03 09:00", "2026-12-03T00:59Z", "2026-12-03T01:00Z"),
        ("05 09:00", "2026-12-03T01:00Z", "2026-12-05T01:00Z"),
        ("1 09:00", "2026-12-01T01:01Z", "2027-01-01T01:00Z"),
        ("15 09:00", "2026-06-15T01:01Z", "2026-07-15T01:00Z"),
        ("31 09:00", "2027-01-31T01:00Z", "2027-02-28T01:00Z"),
        ("31 09:00", "2027-02-28T01:00Z", "2027-03-31T01:00Z"),
        ("31 09:00", "2027-03-31T01:00Z", "2027-04-30T01:00Z"),
        ("31 09:00", "2027-04-30T01:00Z", "2027-05-31T01:00Z"),
        ("31 09:00", "2028-02-01T01:00Z", "2028-02-29T01:00Z"),
        ("  last\t09:00  ", "2027-01-01T01:00Z", "2027-01-31T01:00Z"),
        ("LAST 09:00", "2027-01-31T01:00Z", "2027-02-28T01:00Z"),
        ("LAST 09:00", "2027-04-01T01:00Z", "2027-04-30T01:00Z"),
        ("LAST 09:00", "2028-02-01T01:00Z", "2028-02-29T01:00Z"),
    ],
)
def test_monthly_next_run(value, after, expected):
    result = compute_next_run("monthly", value, after=datetime.fromisoformat(after))
    assert result == datetime.fromisoformat(expected) and result.tzinfo is UTC


@pytest.mark.parametrize(
    "value",
    [
        "", "LAST", "1 09:00 extra", "0 09:00", "00 09:00", "32 09:00", "-1 09:00",
        "+1 09:00", "15th 09:00", "１ 09:00", "١ 09:00",
    ],
)
def test_invalid_monthly_day_or_format(value):
    with pytest.raises(ValueError, match="^每月任务时间须为 1–31 HH:MM 或 LAST HH:MM。$"):
        compute_next_run("monthly", value, after=NOW)


@pytest.mark.parametrize("clock", ["24:00", "09:60", "9:00", "09:00:00"])
def test_invalid_monthly_clock(clock):
    with pytest.raises(ValueError, match="^时间须为 00:00–23:59 范围内的 HH:MM。$"):
        compute_next_run("monthly", f"15 {clock}", after=NOW)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("once", "2026-12-03"),
        ("once", "2026-12-03T09:00"),
        ("once", "2026-12-03T08:59"),
        ("once", "2026-02-30T09:00"),
        ("once", "2026-12-04X09:00"),
        ("once", "2026-12-04T09:00+08:60"),
        ("daily", "24:00"),
        ("daily", "09:60"),
        ("daily", "9:00"),
        ("weekly", "FR 09:00"),
        ("weekly", "MON"),
        ("hourly", "09:00"),
    ],
)
def test_invalid_schedules(kind, value):
    with pytest.raises(ValueError):
        compute_next_run(kind, value, after=NOW)


def test_timezone_fallbacks_without_tzdata(monkeypatch):
    def missing_zone(name):
        raise ZoneInfoNotFoundError(name)

    monkeypatch.setattr(watchlist, "ZoneInfo", missing_zone)
    assert format_local_time(NOW.isoformat()) == "2026-12-03 09:00"
    assert format_local_time("2026-12-03T01:00:00Z", "UTC") == "2026-12-03 01:00"
    assert compute_next_run("daily", "02:00", "UTC", after=NOW) == NOW + timedelta(hours=1)
    assert compute_next_run("once", "2026-12-03 09:00", after=NOW, require_future=False) == NOW
    with pytest.raises(ValueError, match="Unknown/City"):
        compute_next_run("daily", "09:00", "Unknown/City", after=NOW)


def test_dst_gap_and_fold():
    try:
        watchlist.resolve_timezone("America/New_York")
    except ValueError:
        pytest.skip("OS timezone data unavailable")

    transition = datetime(2026, 3, 8, tzinfo=UTC)
    assert compute_next_run(
        "daily", "02:30", "America/New_York", after=transition
    ) == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    assert compute_next_run(
        "monthly", "8 02:30", "America/New_York", after=transition
    ) == datetime(2026, 4, 8, 6, 30, tzinfo=UTC)
    assert compute_next_run(
        "monthly", "LAST 23:59", "America/New_York", after=datetime(2026, 2, 1, tzinfo=UTC)
    ) == datetime(2026, 2, 1, 4, 59, tzinfo=UTC)
    with pytest.raises(ValueError):
        compute_next_run("once", "2026-03-08T02:30", "America/New_York", after=transition)
    folded = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert compute_next_run(
        "daily", "01:30", "America/New_York", after=folded
    ) == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
    assert compute_next_run(
        "monthly", "1 01:30", "America/New_York", after=folded
    ) == datetime(2026, 12, 1, 6, 30, tzinfo=UTC)


def test_database_persists_and_scopes_due_jobs(workspace):
    db, settings = workspace
    due = add_job(db, next_run_at="2026-12-03T09:00:00+08:00")
    future = add_job(db, next_run_at=(NOW + timedelta(microseconds=1)).isoformat())
    disabled = add_job(db, chat_id="other")
    assert not db.set_watch_job_enabled(due["id"], False, chat_id="other")
    assert not db.delete_watch_job(due["id"], chat_id="other")
    assert db.set_watch_job_enabled(disabled["id"], False)

    reopened = Database(settings.db_path)
    reopened.init_schema()
    assert reopened.get_watch_job(due["id"]) == due
    assert reopened.list_watch_jobs() == [due, future]
    assert reopened.list_watch_jobs("other") == []
    assert reopened.list_watch_jobs("other", include_disabled=True)[0]["enabled"] == 0
    assert reopened.list_due_watch_jobs(NOW.isoformat()) == [due]
    assert reopened.delete_watch_job(due["id"], chat_id="chat")
    assert reopened.get_watch_job(due["id"]) is None


def test_migrate_legacy_watch_jobs(tmp_path):
    db = Database(tmp_path / "legacy.sqlite3")
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE watch_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('reminder', 'watch')),
                title TEXT NOT NULL,
                query_or_message TEXT NOT NULL,
                schedule_kind TEXT NOT NULL CHECK(schedule_kind IN ('once', 'daily', 'weekly')),
                schedule_value TEXT NOT NULL,
                timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
                enabled INTEGER NOT NULL DEFAULT 1,
                next_run_at TEXT NOT NULL,
                last_run_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX idx_watch_jobs_due ON watch_jobs(enabled, next_run_at);
            """
        )
    daily = add_job(db)
    assert daily["created_by"] is daily["owner_label"] is None
    weekly = add_job(
        db, schedule_kind="weekly", schedule_value="MON 09:00", timezone="UTC",
        created_by="ou_creator", owner_label="团队",
    )
    db.mark_watch_job_ran(
        weekly["id"], last_run_at=NOW.isoformat(),
        next_run_at=(NOW + timedelta(days=7)).isoformat(), enabled=False,
    )
    deleted = add_job(db)
    assert db.delete_watch_job(deleted["id"])
    legacy_jobs = db.list_watch_jobs(include_disabled=True)

    db.init_schema()

    assert db.list_watch_jobs(include_disabled=True) == legacy_jobs
    assert db.list_due_watch_jobs(NOW.isoformat()) == [daily]
    with db.connect() as conn:
        index_columns = conn.execute("PRAGMA index_info(idx_watch_jobs_due)").fetchall()
    assert [row["name"] for row in index_columns] == ["enabled", "next_run_at"]
    monthly = add_job(db, schedule_kind="monthly", schedule_value="LAST 09:00")
    assert monthly["id"] == deleted["id"] + 1

    db.init_schema()

    assert db.list_watch_jobs(include_disabled=True) == [*legacy_jobs, monthly]


async def test_tools_validate_and_manage_chat_owned_jobs(workspace):
    db, _ = workspace
    registry = ToolRegistry()
    register_watchlist_tools(
        registry, db=db, chat_id="chat", default_timezone="UTC", sender_open_id="  ou_user  ",
    )
    args = {
        "title": "Topic", "kind": "watch", "query_or_message": "LangGraph",
        "schedule_kind": "weekly", "schedule_value": "mon 09:00",
    }
    created = (await registry.call("create_watch_job", args))["result"]
    job_id = created["id"]
    assert db.get_watch_job(job_id)["timezone"] == "UTC"
    assert db.get_watch_job(job_id)["created_by"] == "ou_user"
    assert not (await registry.call("create_watch_job", {**args, "created_by": "spoofed"}))["ok"]
    assert created["next_run_local"].endswith("09:00")
    assert not (await registry.call("create_watch_job", {**args, "schedule_value": "bad"}))["ok"]

    foreign = add_job(db, chat_id="other")
    assert not (
        await registry.call("manage_watch_job", {"job_id": foreign["id"], "action": "delete"})
    )["ok"]
    assert db.get_watch_job(foreign["id"]) == foreign
    assert (
        await registry.call("manage_watch_job", {"job_id": job_id, "action": "pause"})
    )["ok"]
    assert (await registry.call("list_watch_jobs", {}))["result"] == []
    paused = (await registry.call("list_watch_jobs", {"include_disabled": True}))["result"]
    assert [job["id"] for job in paused] == [job_id] and not paused[0]["enabled"]

    db.set_watch_job_enabled(job_id, False, next_run_at="2000-01-01T00:00:00+00:00")
    resumed = await registry.call("manage_watch_job", {"job_id": job_id, "action": "resume"})
    assert resumed["ok"]
    next_run = datetime.fromisoformat(db.get_watch_job(job_id)["next_run_at"])
    assert next_run > datetime.now(UTC)
    assert (next_run.weekday(), next_run.hour, next_run.minute) == (0, 9, 0)
    assert (await registry.call("manage_watch_job", {"job_id": job_id, "action": "delete"}))["ok"]
    assert db.get_watch_job(job_id) is None

    missing_chat = ToolRegistry()
    register_watchlist_tools(missing_chat, db=db, chat_id=None)
    for name, arguments in (
        ("create_watch_job", args),
        ("list_watch_jobs", {}),
        ("manage_watch_job", {"job_id": foreign["id"], "action": "delete"}),
        ("update_watch_job", {"job_id": foreign["id"], "enabled": False}),
    ):
        result = await missing_chat.call(name, arguments)
        assert not result["ok"] and "chat_id" in result["error"]


@pytest.mark.parametrize(
    ("creator", "sender", "is_admin", "admin_ids", "error"),
    [
        ("admin", "member", False, (" admin ", ""), "该定时任务由管理员设置"),
        (None, "member", False, ("admin",), "该定时任务由管理员设置"),
        ("", "member", False, ("", " "), "你只能修改、删除或执行自己创建的定时任务"),
        ("member", "other", False, ("admin",), "你只能修改、删除或执行自己创建的定时任务"),
        ("member", "", False, ("admin",), "你只能修改、删除或执行自己创建的定时任务"),
        ("member", " member ", False, ("admin",), None),
        ("member", "member", False, (), None),
        ("member", "admin", True, ("admin",), None),
        ("admin", "admin", True, ("admin",), None),
        (None, "admin", True, ("admin",), None),
    ],
)
def test_manage_watch_job_checks_role_and_creator(
    workspace, creator, sender, is_admin, admin_ids, error,
):
    db, _ = workspace
    job = add_job(db, created_by=creator)
    job_id = job["id"]
    permissions = {"sender_open_id": sender, "is_admin": is_admin, "admin_ids": admin_ids}
    for action, enabled in (("pause", 0), ("resume", 1), ("delete", None)):
        if error:
            with pytest.raises(ToolError, match=error):
                manage_watch_job(db, "chat", job_id, action, **permissions)
            assert db.get_watch_job(job_id) == job
        else:
            result = manage_watch_job(db, "chat", job_id, action, **permissions)
            assert result["action"] == action
            current = db.get_watch_job(job_id)
            if action == "delete":
                assert current is None
            else:
                assert current["enabled"] == enabled


def test_admin_watch_job_handles_missing_and_whitespace_creator():
    assert is_admin_watch_job({}, admin_ids=("admin",))
    assert is_admin_watch_job({"created_by": " \t "}, admin_ids=("admin",))
    assert is_admin_watch_job({"created_by": " admin "}, admin_ids=("  admin  ",))
    assert not is_admin_watch_job({"created_by": None}, admin_ids=("", " "))


@pytest.mark.parametrize(
    ("sender", "is_admin", "admin_ids", "manageable"),
    [
        ("member", False, ("admin",), {"member"}),
        ("other", False, ("admin",), {"other"}),
        ("", False, ("admin",), set()),
        ("admin", True, ("admin",), {"admin", "member", "other", None}),
        ("member", False, (), {"member"}),
    ],
)
async def test_watchlist_tools_report_and_enforce_job_permissions(
    workspace, sender, is_admin, admin_ids, manageable,
):
    db, _ = workspace
    creators = ("admin", "member", "other", None)
    jobs = {creator: add_job(db, created_by=creator) for creator in creators}
    foreign = add_job(db, chat_id="foreign", created_by=sender)
    registry = ToolRegistry()
    register_watchlist_tools(
        registry, db=db, chat_id="chat",
        sender_open_id=sender, is_admin=is_admin, admin_ids=admin_ids,
    )
    listed = await registry.call("list_watch_jobs", {})
    assert listed["ok"]
    permissions = {
        job["id"]: (job["created_by_admin"], job["can_manage"]) for job in listed["result"]
    }
    assert permissions == {
        job["id"]: (bool(admin_ids) and creator in {"admin", None}, creator in manageable)
        for creator, job in jobs.items()
    }
    unauthorized = await registry.call(
        "update_watch_job", {"job_id": foreign["id"], "title": "new"},
    )
    assert not unauthorized["ok"] and "当前会话中未找到" in unauthorized["error"]
    assert db.get_watch_job(foreign["id"]) == foreign
    for creator, job in jobs.items():
        edited = await registry.call("update_watch_job", {"job_id": job["id"], "title": "edited"})
        assert edited["ok"] is (creator in manageable)
        result = await registry.call("manage_watch_job", {"job_id": job["id"], "action": "pause"})
        assert result["ok"] is (creator in manageable)
        stored = db.get_watch_job(job["id"])
        if result["ok"]:
            assert stored["enabled"] == 0
            assert stored["title"] == "edited" and stored["next_run_at"] == job["next_run_at"]
        else:
            expected_error = (
                "仅限管理员" if admin_ids and creator in {"admin", None} else "自己创建的定时任务"
            )
            assert expected_error in result["error"]
            assert expected_error in edited["error"]
            assert stored == job


def test_update_watch_job_recomputes_only_when_needed(workspace, monkeypatch):
    db, _ = workspace
    job = add_job(db, created_by="member")
    job_id = job["id"]
    monkeypatch.setattr(
        "xclaw.tools.watchlist.compute_next_run",
        lambda kind, value, zone: compute_next_run(kind, value, zone, after=NOW),
    )
    result = update_watch_job(
        db, "chat", job_id, kind="watch", title="  Monthly project ",
        query_or_message="  Project releases  ", schedule_kind="monthly",
        schedule_value=" last\t15:00 ", timezone=" UTC ", enabled=False,
        is_admin=False, sender_open_id="member", admin_ids=("admin",),
    )
    assert result == {
        "id": job_id, "kind": "watch", "title": "Monthly project",
        "query_or_message": "Project releases", "schedule_kind": "monthly",
        "schedule_value": "LAST 15:00", "timezone": "UTC", "enabled": False,
        "next_run_local": "2026-12-31 15:00",
    }
    stored = db.get_watch_job(job_id)
    assert stored["next_run_at"] == "2026-12-31T15:00:00+00:00"
    assert stored["created_by"] == "member"

    shifted = update_watch_job(db, "chat", job_id, timezone="Asia/Shanghai")
    assert shifted["enabled"] is False and shifted["next_run_local"] == "2026-12-31 15:00"
    shifted_next_run = "2026-12-31T07:00:00+00:00"
    assert db.get_watch_job(job_id)["next_run_at"] == shifted_next_run

    db.set_watch_job_enabled(job_id, False, next_run_at=NOW.isoformat())
    assert update_watch_job(db, "chat", job_id, enabled=True)["enabled"] is True
    assert db.get_watch_job(job_id)["next_run_at"] == shifted_next_run
    db.set_watch_job_enabled(job_id, True, next_run_at=NOW.isoformat())
    assert update_watch_job(db, "chat", job_id, enabled=False)["enabled"] is False
    unchanged = db.get_watch_job(job_id)
    assert unchanged["next_run_at"] == NOW.isoformat()

    for fields, error in [
        ({}, "请至少指定一项"), ({"title": " "}, "任务标题和内容不能为空"),
        ({"query_or_message": " "}, "任务标题和内容不能为空"),
        ({"schedule_value": "99 09:00", "title": "Changed"}, "每月任务时间须为"),
        ({"timezone": "Unknown/City"}, "无法识别时区"),
    ]:
        with pytest.raises(ToolError, match=error):
            update_watch_job(db, "chat", job_id, **fields)
        assert db.get_watch_job(job_id) == unchanged


@pytest.mark.parametrize(
    ("value", "normalized"), [("  last\t09:00 ", "LAST 09:00"), ("05 09:00", "5 09:00")],
)
async def test_tools_create_pause_and_resume_monthly_jobs(workspace, value, normalized):
    db, _ = workspace
    registry = ToolRegistry()
    register_watchlist_tools(registry, db=db, chat_id="chat", default_timezone="UTC")
    before = datetime.now(UTC)
    created = await registry.call("create_watch_job", {
        "kind": "reminder", "title": "Monthly reminder", "query_or_message": "Review notes",
        "schedule_kind": "monthly", "schedule_value": value,
    })
    assert created["ok"]
    job_id = created["result"]["id"]
    assert created["result"]["schedule_value"] == normalized
    assert db.get_watch_job(job_id)["schedule_value"] == normalized

    paused = await registry.call("manage_watch_job", {"job_id": job_id, "action": "pause"})
    assert paused["ok"] and db.get_watch_job(job_id)["enabled"] == 0
    db.set_watch_job_enabled(job_id, False, next_run_at="2000-01-01T00:00:00Z")
    resumed = await registry.call("manage_watch_job", {"job_id": job_id, "action": "resume"})
    assert resumed["ok"]
    job = db.get_watch_job(job_id)
    next_run = datetime.fromisoformat(job["next_run_at"])
    day = normalized.split()[0]
    expected_day = monthrange(next_run.year, next_run.month)[1] if day == "LAST" else int(day)
    assert job["enabled"] == 1 and next_run > before
    assert (next_run.day, next_run.hour, next_run.minute) == (expected_day, 9, 0)


async def test_tick_advances_and_isolates_failing_deliveries(workspace, caplog):
    db, settings = workspace
    once = add_job(db, schedule_kind="once", schedule_value="2026-12-03T09:00")
    recurring = add_job(db, chat_id="unreachable")
    weekly = add_job(db, schedule_kind="weekly", schedule_value="thu 09:00")
    sent = []

    def send_card(chat_id, card):
        if chat_id == "unreachable":
            raise OSError("offline")
        sent.append(card)

    scheduler = WatchScheduler(db, settings, SimpleNamespace(send_card=send_card))
    now = NOW + timedelta(days=3)
    assert await scheduler.tick(now=now) == 2
    assert len(sent) == 2 and "delivery failed" in caplog.text
    assert sent[0]["elements"][0]["text"]["content"] == once["query_or_message"]
    assert [b["value"]["action"] for b in sent[0]["elements"][-1]["actions"]] == ["delete_job"]
    assert [b["value"]["action"] for b in sent[1]["elements"][-1]["actions"]] == [
        "pause_job", "delete_job",
    ]
    completed, advanced, weekly_job = (
        db.get_watch_job(job["id"]) for job in (once, recurring, weekly)
    )
    assert completed["enabled"] == 0
    assert all(job["last_run_at"] == now.isoformat() for job in (completed, advanced, weekly_job))
    assert advanced["next_run_at"] == (now + timedelta(days=1)).isoformat()
    assert weekly_job["next_run_at"] == (NOW + timedelta(days=7)).isoformat()
    assert await scheduler.tick(now=now) == 0


async def test_tick_advances_monthly_job_and_keeps_it_enabled(workspace):
    db, settings = workspace
    now = datetime(2027, 2, 28, 1, tzinfo=UTC)
    job = add_job(
        db, schedule_kind="monthly", schedule_value="31 09:00", next_run_at=now.isoformat(),
    )
    cards = []
    messenger = SimpleNamespace(send_card=lambda chat_id, card: cards.append(card))
    scheduler = WatchScheduler(db, settings, messenger)

    assert await scheduler.tick(now=now) == 1
    updated = db.get_watch_job(job["id"])
    assert updated["last_run_at"] == now.isoformat()
    assert updated["next_run_at"] == datetime(2027, 3, 31, 1, tzinfo=UTC).isoformat()
    assert updated["enabled"] == 1
    assert [button["value"]["action"] for button in cards[0]["elements"][-1]["actions"]] == [
        "pause_job", "delete_job",
    ]
    assert await scheduler.tick(now=now) == 0


async def test_failed_once_delivery_retries(workspace):
    db, settings = workspace
    job = add_job(db, schedule_kind="once", schedule_value="2026-12-03T09:00")
    attempts = []

    def send(chat_id, card):
        attempts.append(chat_id)
        if len(attempts) == 1:
            raise OSError("offline")

    scheduler = WatchScheduler(db, settings, SimpleNamespace(send_card=send))
    assert await scheduler.tick(now=NOW) == 0
    assert db.get_watch_job(job["id"])["enabled"] == 1
    assert await scheduler.tick(now=NOW) == 1
    assert db.get_watch_job(job["id"])["enabled"] == 0


async def test_pause_during_job_execution_preserves_pause(workspace, monkeypatch):
    db, settings = workspace
    job = add_job(db)
    sent = []
    messenger = SimpleNamespace(send_card=lambda *args: sent.append(args))
    scheduler = WatchScheduler(db, settings, messenger)
    start, release = asyncio.Event(), asyncio.Event()

    async def execute(job):
        start.set()
        await release.wait()
        return watchlist.build_reminder_card(job)

    monkeypatch.setattr(scheduler, "execute_job", execute)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(scheduler.tick(now=NOW))
        await start.wait()
        db.set_watch_job_enabled(job["id"], False, chat_id="chat")
        release.set()
    assert task.result() == 0 and sent == []
    assert db.get_watch_job(job["id"])["enabled"] == 0


@pytest.mark.parametrize("failure", [None, "local", "web", "both", "model", "no-key"])
async def test_watch_search_concurrency_and_briefing_fallback(workspace, monkeypatch, failure):
    db, settings = workspace
    topic = add_job(db, kind="watch", query_or_message="LangGraph")
    local = RetrievalHit("note-langgraph", 0, "Local note", "Local context", "", "", "note", 1)
    web = WebSearchHit("Release", "https://example.test/release", "Web context", "public")
    provider = object()
    local_started, web_started = asyncio.Event(), asyncio.Event()

    async def search_local(self, query, **kwargs):
        assert query == "LangGraph"
        assert kwargs == {
            "mode": "hybrid", "limit": 5, "distinct_documents": True, "provider": provider,
        }
        local_started.set()
        await web_started.wait()
        if failure in {"local", "both"}:
            raise OSError("local unavailable")
        return [local]

    async def search_web(query, **kwargs):
        assert query == "LangGraph"
        assert kwargs == {"settings": settings, "max_results": 5, "db": db}
        web_started.set()
        await local_started.wait()
        if failure in {"web", "both"}:
            raise OSError("web unavailable")
        return WebSearchResponse("offline", [web])

    complete = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="本地记录 [note-langgraph] 与发布信息 https://example.test/release。"
        ))]),
        side_effect=OSError("model unavailable") if failure == "model" else None,
    )
    monkeypatch.setattr(watchlist.HybridRetriever, "search", search_local)
    monkeypatch.setattr(watchlist, "web_search", search_web)
    scheduler = WatchScheduler(
        db, settings, SimpleNamespace(), embed_provider=provider,
        router=None if failure == "no-key" else SimpleNamespace(complete=complete),
    )
    card = await asyncio.wait_for(scheduler.execute_job(topic), timeout=2)
    assert [button["value"]["action"] for button in card["elements"][-1]["actions"]] == [
        "run_job", "pause_job", "delete_job",
    ]
    if failure in {"no-key", "both"}:
        complete.assert_not_awaited()
    else:
        messages, = complete.await_args.args
        assert complete.await_args.kwargs["tier"] == "fast"
        run_id = complete.await_args.kwargs["run_id"]
        assert re.fullmatch(rf"watch-{topic['id']}-[a-f0-9]{{8}}", run_id)
        sources = json.loads(messages[-1]["content"])
        assert bool(sources["local"]) == (failure != "local")
        assert bool(sources["web"]) == (failure != "web")

    body = card["elements"][0]["content"]
    if failure is None:
        assert "本地记录 [note-langgraph]" in body
        assert web.url in body
    elif failure in {"model", "no-key"}:
        assert "- 本地 [note-langgraph]" in body and web.url in body
    elif failure == "both":
        assert "未检索到" in body


async def test_scheduler_watch_trace_is_returned_in_job_detail(workspace, monkeypatch):
    db, settings = workspace
    settings.dashboard_token = "dashboard-secret"
    job = add_job(db, kind="watch", query_or_message="LangGraph")
    hit = RetrievalHit("note-langgraph", 0, "Local note", "Local context", "", "", "note", 1)
    monkeypatch.setattr(watchlist.HybridRetriever, "search", AsyncMock(return_value=[hit]))
    monkeypatch.setattr(
        watchlist, "web_search", AsyncMock(return_value=WebSearchResponse("offline", [])),
    )
    completion = SimpleNamespace(
        model="offline-model", usage=None,
        choices=[SimpleNamespace(message=SimpleNamespace(content="简报正文"))],
    )
    create = AsyncMock(return_value=completion)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(ModelRouter, "_client", AsyncMock(return_value=client))
    sent = []
    scheduler = WatchScheduler(
        db, settings, SimpleNamespace(send_card=lambda chat_id, card: sent.append(card)),
        router=ModelRouter(settings, db),
    )
    assert await scheduler.tick(now=NOW) == 1
    assert await scheduler.tick(now=NOW + timedelta(days=1)) == 1
    assert len(sent) == create.await_count == 2

    response = TestClient(create_dashboard_app(settings, db)).get(
        f"/api/jobs/{job['id']}", headers={"Authorization": "Bearer dashboard-secret"},
    )
    assert response.status_code == 200
    spans = response.json()["recent_traces"]
    assert len({span["run_id"] for span in spans}) == len(spans) == 2
    for span in spans:
        assert re.fullmatch(rf"watch-{job['id']}-[a-f0-9]{{8}}", span["run_id"])
        assert span["span_name"] == "llm.complete"
        assert span["model"] == "offline-model"
        assert span["metadata"]["tier"] == "fast"


async def test_poll_recovers_and_cancels(workspace, monkeypatch):
    db, settings = workspace
    scheduler = WatchScheduler(db, settings, SimpleNamespace())
    polled = asyncio.Event()
    calls = 0

    async def tick():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("database unavailable")
        polled.set()

    monkeypatch.setattr(scheduler, "tick", tick)
    task = asyncio.create_task(scheduler.run_forever(poll_seconds=0))
    try:
        await asyncio.wait_for(polled.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls >= 2
