"""Offline coverage for watch job schedules, storage, tools, and delivery."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfoNotFoundError

import pytest

from xclaw.config import Settings
from xclaw.pipeline import watchlist
from xclaw.pipeline.export import LATEST_IMAGE_PREFIX, save_generated_artifact
from xclaw.pipeline.watchlist import WatchScheduler, compute_next_run, format_local_time
from xclaw.storage.db import Database
from xclaw.storage.retrieval import RetrievalHit
from xclaw.tools.registry import ToolRegistry
from xclaw.tools.watchlist import register_watchlist_tools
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
    with pytest.raises(ValueError):
        compute_next_run("once", "2026-03-08T02:30", "America/New_York", after=transition)
    folded = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert compute_next_run(
        "daily", "01:30", "America/New_York", after=folded
    ) == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)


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


async def test_tools_validate_and_manage_chat_owned_jobs(workspace):
    db, _ = workspace
    registry = ToolRegistry()
    register_watchlist_tools(registry, db=db, chat_id="chat", default_timezone="UTC")
    args = {
        "title": "Topic", "kind": "watch", "query_or_message": "LangGraph",
        "schedule_kind": "weekly", "schedule_value": "mon 09:00",
    }
    created = (await registry.call("create_watch_job", args))["result"]
    job_id = created["id"]
    assert db.get_watch_job(job_id)["timezone"] == "UTC"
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
    ):
        result = await missing_chat.call(name, arguments)
        assert not result["ok"] and "chat_id" in result["error"]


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
        assert kwargs == {"settings": settings, "max_results": 5}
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
        assert complete.await_args.kwargs == {"tier": "fast"}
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
