import asyncio
import fcntl
import json
import sqlite3
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from stat import S_IMODE
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient

from xclaw.collectors.registry import CollectorRegistry
from xclaw.config import Settings
from xclaw.models import DocumentRecord, DocumentTier, RawItem, SourceConfig, SourceType
from xclaw.observability import actions
from xclaw.observability.app import create_dashboard_app
from xclaw.pipeline import heartbeat as heartbeat_module
from xclaw.pipeline.heartbeat import Heartbeat, HeartbeatBusy
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault

CHECK_ACTIONS = {
    "stale_sources": "collect_stale_sources",
    "vector_coverage": "backfill_vectors",
    "failed_raw_items": "reset_failed_items",
    "backup_freshness": "create_backup",
    "sqlite_wal": "checkpoint_wal",
    "heartbeat_freshness": "trigger_heartbeat",
    "stuck_runs": "trigger_heartbeat",
}
POST_WAL = "/api/actions/checkpoint_wal"


@pytest.fixture
def workspace(tmp_path):
    config = tmp_path / "sources.yaml"
    config.write_text("sources: []\n", encoding="utf-8")
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", vault_dir=tmp_path / "vault",
        sources_config=config, dashboard_enable_actions=True, dashboard_token=uuid4().hex,
        embed_api_key="", l1_api_key="", l2_api_key="",
        checkpoint_retention_days=7, trace_retention_days=7,
        http_timeout_seconds=1.5, max_concurrent_collectors=2, collect_max_age_days=10,
    )
    db = Database(settings.db_path)
    db.init_schema()
    return settings, db


def dashboard(settings, db):
    return TestClient(
        create_dashboard_app(settings, db, start_alert_monitor=False),
        headers={"Authorization": f"Bearer {settings.dashboard_token}"}
        if settings.dashboard_token.strip() else {},
    )


def audit_path(settings):
    return settings.data_dir / "runtime" / "dashboard_actions.jsonl"


def test_post_requires_bearer_header_before_revealing_capability(workspace):
    settings, db = workspace
    for enabled in (True, False):
        settings = settings.model_copy(update={"dashboard_enable_actions": enabled})
        with TestClient(create_dashboard_app(settings, db, start_alert_monitor=False)) as client:
            for headers, params in (
                ({}, {}),
                ({}, {"token": settings.dashboard_token}),
                ({"Authorization": f"Basic {settings.dashboard_token}"}, {}),
                ({"Authorization": f"Bearer {uuid4().hex}"}, {"token": settings.dashboard_token}),
                ({"Authorization": f"Bearer {settings.dashboard_token}"}, {"token": ""}),
            ):
                result = client.post(POST_WAL, headers=headers, params=params)
                assert result.status_code == 401
                assert result.json()["detail"] == "Dashboard Bearer header required"
                assert result.headers["www-authenticate"] == "Bearer"
            assert client.get("/api/actions").status_code == 401
            assert client.get("/api/actions", params={"token": settings.dashboard_token}).is_success
    assert not audit_path(settings).exists()


@pytest.mark.parametrize(
    ("enabled", "token_configured", "reason_prefix"),
    [
        (True, True, None),
        (False, True, "未开启一键修复"),
        (True, False, "启用一键修复必须同时配置非空"),
        (False, False, "未开启一键修复"),
    ],
)
def test_action_capability_and_diagnostic_metadata(
    workspace, enabled, token_configured, reason_prefix,
):
    settings, db = workspace
    settings = settings.model_copy(update={
        "dashboard_enable_actions": enabled,
        "dashboard_token": settings.dashboard_token if token_configured else "",
    })
    with dashboard(settings, db) as client:
        response = client.get("/api/actions")
        assert response.status_code == 200
        payload = response.json()
        assert payload["enabled"] is enabled
        assert payload["token_configured"] is token_configured
        assert payload["available"] is (enabled and token_configured)
        assert payload["running_action"] is None and payload["recent_audit"] == []
        reason = payload["disabled_reason"]
        if reason_prefix:
            assert reason.startswith(reason_prefix)
            result = client.post(POST_WAL)
            assert result.status_code == 403 and result.json()["detail"] == reason
        else:
            assert reason is None
            assert client.post("/api/actions/shell_exec").status_code == 404

        by_id = {action["id"]: action for action in payload["actions"]}
        assert set(by_id) == set(CHECK_ACTIONS.values())
        assert len(payload["actions"]) == 6
        for check_id, action_id in CHECK_ACTIONS.items():
            metadata = by_id[action_id]
            assert set(metadata) == {
                "id", "label", "description", "available", "disabled_reason", "confirm",
            }
            assert metadata["label"] and metadata["description"]
            assert metadata["available"] is payload["available"]
            assert metadata["disabled_reason"] == reason
            assert bool(metadata["confirm"]) is (action_id == "trigger_heartbeat")
            detail = client.get(f"/api/diagnostics/{check_id}")
            assert detail.status_code == 200
            assert detail.json()["actions"] == [metadata]
        assert client.get("/api/diagnostics/ram").json()["actions"] == []
    assert not audit_path(settings).exists()


def test_whitespace_dashboard_token_is_unconfigured(workspace):
    settings, db = workspace
    settings = settings.model_copy(update={"dashboard_token": "  "})
    with dashboard(settings, db) as client:
        assert client.get("/api/actions").json()["token_configured"] is False
        assert client.post(POST_WAL).status_code == 403


def rss_item(source_id):
    return RawItem(
        source_id=source_id, source_type=SourceType.RSS, external_id=source_id,
        url=f"https://example.test/{source_id}", title="Example article",
    )


def test_collect_stale_sources_and_recent_errors_with_overrides(workspace, monkeypatch):
    settings, db = workspace
    sources = [
        SourceConfig(id=source_id, name=source_id, type=SourceType.RSS, enabled=enabled)
        for source_id, enabled in (
            ("fresh", True), ("stale", True), ("errored", True),
            ("disabled", True), ("override-on", False),
        )
    ]
    settings.sources_config.write_text(
        yaml.safe_dump({"sources": [source.model_dump(mode="json") for source in sources]}),
        encoding="utf-8",
    )
    for source in sources:
        db.upsert_source(source)
        db.mark_source_fetched(source.id)
    db.set_source_enabled(sources[3], False)
    db.set_source_enabled(sources[4], True)

    calls = []

    class OfflineCollector:
        async def fetch(self, source, client):
            calls.append(source.id)
            assert client.timeout.read == settings.http_timeout_seconds
            if source.id == "errored":
                raise ValueError("Offline collector error")
            return [rss_item(source.id)]

    registry = CollectorRegistry()
    registry.register(SourceType.RSS, OfflineCollector())
    monkeypatch.setattr(actions, "create_default_registry", lambda _: registry)
    with dashboard(settings, db) as client:
        response = client.post("/api/actions/collect_stale_sources")
        assert response.status_code == 200 and response.json()["status"] == "noop"
        assert response.json()["details"] == {"sources_collected": 0, "inserted": 0, "errors": 0}
        assert calls == []

        old = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
        with db.connect() as conn:
            conn.execute("UPDATE sources SET last_fetched_at = ? WHERE id != 'fresh' "
                         "AND id != 'errored'", (old,))
        db.record_pipeline_run("collect-previous", "collect", "completed_with_errors", {
            "errors": [
                {"source_id": "errored", "error": "Offline collector error"},
                {"source_id": "disabled", "error": "Offline collector error"},
            ],
        })
        response = client.post("/api/actions/collect_stale_sources")
        assert response.status_code == 200 and response.json()["status"] == "completed"
        assert response.json()["details"] == {
            "sources_collected": 3, "fetched": 2, "inserted": 2, "errors": 1,
        }
        assert sorted(calls) == ["errored", "override-on", "stale"]
        assert {item["source_id"] for item in db.list_raw_items()} == {"stale", "override-on"}


def test_backfill_vectors_precondition_indexing_and_noop(workspace, monkeypatch):
    settings, db = workspace
    path = "/api/actions/backfill_vectors"
    with dashboard(settings, db) as client:
        response = client.post(path)
        assert response.status_code == 400
        assert "XCLAW_EMBED_API_KEY" in response.json()["detail"]
        [failed] = client.get("/api/actions").json()["recent_audit"]
        assert failed["status"] == "failed" and failed["error"] == response.json()["detail"]

    for tier in (DocumentTier.NOTE, DocumentTier.INBOX):
        db.upsert_document_with_chunks(
            DocumentRecord(
                doc_id=f"doc-{tier}", doc_tier=tier, title="Example article", source_type="rss",
                source_url="https://example.test/article", summary="Example",
                body_markdown="Example body", vault_path=f"{tier}/example.md",
            ),
            ["Example body"],
        )
    calls = []

    class OfflineProvider:
        async def embed(self, texts, *, run_id):
            calls.append(texts)
            assert run_id.startswith("dash-vec-") and len(run_id) == 17
            return [[1.0, 0.0] for _ in texts]

    @asynccontextmanager
    async def embeddings(settings, db):
        assert db.db_path == settings.db_path
        yield OfflineProvider()

    monkeypatch.setattr(actions, "configured_embeddings", embeddings)
    settings = settings.model_copy(update={"embed_api_key": uuid4().hex})
    with dashboard(settings, db) as client:
        response = client.post(path)
        assert response.status_code == 200 and response.json()["status"] == "completed"
        assert response.json()["details"] == {"indexed_chunks": 1, "model": settings.embed_model}
        assert not db.list_unembedded_chunks(settings.embed_model, include_inbox=False)
        [unembedded] = db.list_unembedded_chunks(settings.embed_model, include_inbox=True)
        assert unembedded["doc_id"] == "doc-inbox"

        response = client.post(path)
        assert response.status_code == 200 and response.json()["status"] == "noop"
        assert response.json()["details"] == {"indexed_chunks": 0}
        assert len(calls) == 1


def test_reset_failed_items_preserves_other_rows(workspace):
    settings, db = workspace
    for source_id in ("failed-feed", "filtered-feed"):
        db.upsert_source(SourceConfig(id=source_id, name=source_id, type=SourceType.RSS))
        db.insert_raw_item(rss_item(source_id))
    with db.connect() as conn:
        conn.execute("""
            UPDATE raw_items SET status = 'filtered', l1_score = 2.0, l1_reason = 'example',
                l1_relevance = 2, l1_novelty = 3, l1_tags_json = '["example"]',
                l1_scored_at = fetched_at
        """)
        conn.execute("UPDATE raw_items SET status = 'failed' WHERE source_id = 'failed-feed'")

    path = "/api/actions/reset_failed_items"
    with dashboard(settings, db) as client:
        response = client.post(path)
        assert response.status_code == 200 and response.json()["status"] == "completed"
        assert response.json()["details"] == {"reset_count": 1}
        with db.connect() as conn:
            retried, untouched = conn.execute("""
                SELECT status, l1_score, l1_reason, l1_relevance, l1_novelty,
                    l1_tags_json, l1_scored_at FROM raw_items ORDER BY source_id
            """).fetchall()
        assert tuple(retried) == ("new", *([None] * 6))
        assert untouched["status"] == "filtered" and all(value is not None for value in untouched)
        response = client.post(path)
        assert response.status_code == 200 and response.json()["status"] == "noop"
        assert response.json()["details"] == {"reset_count": 0}


def test_create_backup_prunes_telemetry_and_archives_workspace(workspace):
    settings, db = workspace
    settings.vault_dir.mkdir()
    (settings.vault_dir / "note.md").write_text("Example note", encoding="utf-8")
    db.record_pipeline_run("completed-run", "heartbeat", "completed",
                           initial_checkpoint=("collect", {}))
    db.record_trace(run_id="completed-run", span_name="llm.complete", model="offline-test",
                    latency_ms=1, metadata={})
    old = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE checkpoints SET created_at = ?", (old,))
        conn.execute("UPDATE traces SET created_at = ?", (old,))
    db.record_pipeline_run("active-run", "heartbeat", "running",
                           initial_checkpoint=("collect", {}))

    with dashboard(settings, db) as client:
        response = client.post("/api/actions/create_backup")
        assert response.status_code == 200 and response.json()["status"] == "completed"
        details = response.json()["details"]
        assert details["checkpoints_deleted"] == details["traces_deleted"] == 1
        assert details["db_size_bytes"] > 0 and details["vault_files"] == 1
        path = settings.data_dir / "backups" / details["archive_name"]
        assert path.name.endswith(".tar.gz")
        with tarfile.open(path) as archive:
            assert {"data/xclaw.db", "vault/note.md"} <= set(archive.getnames())
        assert db.load_checkpoints("completed-run") == {}
        assert db.load_checkpoints("active-run") == {"collect": {}}


def test_wal_checkpoint_truncates_live_wal(workspace):
    settings, db = workspace
    wal = settings.db_path.with_name("xclaw.db-wal")
    with db.connect() as writer, dashboard(settings, db) as client:
        writer.execute("CREATE TABLE wal_test (id INTEGER PRIMARY KEY)")
        writer.commit()
        assert wal.stat().st_size > 0

        response = client.post(POST_WAL)
        assert response.status_code == 200 and response.json()["status"] == "completed"
        assert response.json()["details"] == {
            "busy": 0, "log_frames": 0, "checkpointed_frames": 0, "wal_size_mb": 0.0,
        }
        assert wal.stat().st_size == 0


def test_serializes_synchronous_actions(workspace, monkeypatch):
    settings, db = workspace
    entered, release = Event(), Event()
    original = Database.checkpoint_wal

    def pause(self, mode):
        entered.set()
        assert release.wait(10), "Timed out waiting to finish WAL checkpoint"
        return original(self, mode)

    monkeypatch.setattr(Database, "checkpoint_wal", pause)
    with dashboard(settings, db) as client, ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(client.post, POST_WAL)
        try:
            assert entered.wait(2)
            assert client.get("/api/actions").json()["running_action"] == "checkpoint_wal"
            assert client.post("/api/actions/reset_failed_items").status_code == 409
        finally:
            release.set()
        assert pending.result(timeout=5).status_code == 200
        assert client.get("/api/actions").json()["running_action"] is None


def test_database_action_helpers_reject_read_only_and_invalid_modes(workspace):
    settings, db = workspace
    read_only = Database(settings.db_path, read_only=True)
    with pytest.raises(sqlite3.OperationalError, match="read-only"):
        read_only.checkpoint_wal()
    with pytest.raises(sqlite3.OperationalError, match="read-only"):
        read_only.reset_failed_raw_items()
    with pytest.raises(ValueError, match="Invalid WAL checkpoint mode"):
        db.checkpoint_wal("invalid")
    for mode in ("PASSIVE", "FULL", "RESTART"):
        assert db.checkpoint_wal(mode)["busy"] == 0


def test_external_heartbeat_lock_returns_conflict(workspace):
    settings, db = workspace
    path = settings.data_dir / ".heartbeat.lock"
    with path.open("a") as lock, dashboard(settings, db) as client:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        response = client.post("/api/actions/trigger_heartbeat")
        assert response.status_code == 409
        assert response.json()["detail"] == "心跳或摘要流水线已在运行中。"
        payload = client.get("/api/actions").json()
        assert payload["running_action"] is None
        [failed] = payload["recent_audit"]
        assert failed["status"] == "failed"


def forbid_signal_handlers(monkeypatch):
    def fail_if_called():
        pytest.fail("The web server owns the process signal handlers")

    monkeypatch.setattr(heartbeat_module, "_handle_stop_signals", fail_if_called)


@pytest.mark.parametrize("run_status", [None, "interrupted", "failed", "running"])
def test_heartbeat_background_recovery_and_audit(workspace, monkeypatch, run_status):
    settings, db = workspace
    resume_id = "previous-run" if run_status else None
    if resume_id:
        db.record_pipeline_run(resume_id, "heartbeat", run_status, initial_checkpoint=(
            "collect", {"raw_item_ids": [], "fetched": 0},
        ))
    forbid_signal_handlers(monkeypatch)
    entered, release = Event(), Event()
    execute = Heartbeat._execute

    async def pause(self, run_id, pipeline_type, now, checkpoints):
        entered.set()
        assert await asyncio.to_thread(release.wait, 10), "Timed out waiting to finish heartbeat"
        return await execute(self, run_id, pipeline_type, now, checkpoints)

    monkeypatch.setattr(Heartbeat, "_execute", pause)
    with dashboard(settings, db) as client:
        try:
            response = client.post("/api/actions/trigger_heartbeat")
            assert response.status_code == 202
            assert response.json()["ok"] is True and response.json()["status"] == "started"
            assert response.json()["details"] == {
                "mode": "resume" if resume_id else "run_once", "resume_run_id": resume_id,
            }
            assert entered.wait(2)
            heartbeat = Heartbeat(db, MarkdownVault(settings.vault_dir), settings)
            with pytest.raises(HeartbeatBusy), heartbeat._lock():
                pytest.fail("The background task should hold the workspace lock")
            payload = client.get("/api/actions").json()
            assert payload["running_action"] == "trigger_heartbeat"
            [started] = payload["recent_audit"]
            assert started["status"] == "started"
            for path in (POST_WAL, "/api/actions/trigger_heartbeat"):
                busy = client.post(path)
                assert busy.status_code == 409
                assert busy.json()["detail"] == "已有修复动作正在执行，请稍候再试。"
        finally:
            release.set()

        deadline = monotonic() + 5
        while (payload := client.get("/api/actions").json())["running_action"] is not None:
            assert monotonic() < deadline
            sleep(0.01)
        completed = payload["recent_audit"][0]
        assert completed["status"] == "completed"
        assert completed["invocation_id"] == started["invocation_id"]
        assert completed["details"]["filtered"] == completed["details"]["synthesized"] == 0
        finished_id = completed["details"]["run_id"]
        if resume_id:
            assert finished_id == resume_id
        assert db.get_pipeline_run(finished_id)["status"] == "completed"
    entries = [json.loads(line) for line in audit_path(settings).read_text().splitlines()]
    assert entries[0] == started and entries[-1] == completed
    assert S_IMODE(audit_path(settings).stat().st_mode) == 0o600


def test_shutdown_cancels_background_heartbeat_and_releases_workspace_lock(workspace, monkeypatch):
    settings, db = workspace
    entered, cancelled = Event(), Event()
    forbid_signal_handlers(monkeypatch)

    async def collect(self, run_id, limit, pipeline_type):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(Heartbeat, "_collect", collect)
    with dashboard(settings, db) as client:
        assert client.post("/api/actions/trigger_heartbeat").status_code == 202
        assert entered.wait(2)
    assert cancelled.is_set()
    assert db.get_latest_resumable_run()["status"] == "interrupted"
    with Heartbeat(db, MarkdownVault(settings.vault_dir), settings)._lock():
        pass
    failed, started = actions.ActionAuditLog(settings.data_dir).read_recent_audit()
    assert failed["status"] == "failed" and "取消" in failed["error"]
    assert started["status"] == "started" and failed["invocation_id"] == started["invocation_id"]


def test_background_failure_audit_does_not_expose_exception_message(workspace, monkeypatch):
    settings, db = workspace

    async def fail(self, run_id, limit, pipeline_type):
        raise RuntimeError(f"Untrusted upstream response {settings.dashboard_token}")

    monkeypatch.setattr(Heartbeat, "_collect", fail)
    with dashboard(settings, db) as client:
        assert client.post("/api/actions/trigger_heartbeat").status_code == 202
        deadline = monotonic() + 5
        while (payload := client.get("/api/actions").json())["running_action"] is not None:
            assert monotonic() < deadline
            sleep(0.01)
    [failed, started] = payload["recent_audit"]
    assert failed["status"] == "failed" and failed["error"] == "RuntimeError"
    assert started["status"] == "started" and failed["invocation_id"] == started["invocation_id"]
    assert settings.dashboard_token not in audit_path(settings).read_text()


def test_audit_rotates_sanitizes_and_skips_malformed_entries(workspace):
    settings, _ = workspace
    audit = actions.ActionAuditLog(settings.data_dir)
    data = uuid4().hex
    url = f"https://example.test/diagnostic?token={data}"
    outcome = actions.ActionOutcome("failed", f"Upstream {url}", {"test": url})
    for index in range(251):
        audit.append("checkpoint_wal", str(index), outcome, error=f"Bearer {data}")
    audit.path.chmod(0o644)
    with audit.path.open("ab") as file:
        file.write(b'{"invalid":NaN}\n["invalid"]\n{broken\n\xff')
    recent = audit.read_recent_audit(3)
    assert [record["invocation_id"] for record in recent] == ["250", "249", "248"]
    assert recent[0]["summary"] == "Upstream [url redacted]"
    assert recent[0]["details"] == {"test": "[url redacted]"}
    assert data not in audit.path.read_text(errors="replace")
    audit.append("checkpoint_wal", "251", outcome)
    assert S_IMODE(audit.path.stat().st_mode) == 0o600
    assert len(audit.read_recent_audit(300)) == 201
    assert audit.read_recent_audit(1)[0]["invocation_id"] == "251"


@pytest.mark.parametrize("symlink_directory", [False, True])
def test_audit_rejects_symlinks(workspace, tmp_path, symlink_directory):
    settings, _ = workspace
    audit = actions.ActionAuditLog(settings.data_dir)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / audit.path.name
    target.write_text('{"example": true}\n', encoding="utf-8")
    if symlink_directory:
        audit.path.parent.symlink_to(outside, target_is_directory=True)
    else:
        audit.path.parent.mkdir()
        audit.path.symlink_to(target)

    assert audit.read_recent_audit() == []
    with pytest.raises(OSError):
        audit.append("checkpoint_wal", "test", actions.ActionOutcome("completed", "Example", {}))
    assert target.read_text() == '{"example": true}\n'


async def test_resume_can_omit_signal_handling(workspace, monkeypatch):
    settings, db = workspace
    db.record_pipeline_run("previous-run", "digest", "interrupted", initial_checkpoint=(
        "collect", {"raw_item_ids": [], "fetched": 0},
    ))
    forbid_signal_handlers(monkeypatch)
    result = await Heartbeat(db, MarkdownVault(settings.vault_dir), settings).resume(
        "previous-run", handle_signals=False,
    )
    assert result.run_id == "previous-run"
