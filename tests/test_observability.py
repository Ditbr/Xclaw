import builtins
import json
import re
import runpy
import shutil
from base64 import b64encode
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from xclaw.cli import app
from xclaw.config import Settings
from xclaw.models import DocumentRecord, DocumentTier, RawItem, SourceConfig
from xclaw.observability import app as dashboard_app
from xclaw.observability.app import create_dashboard_app
from xclaw.observability.hardware import collect_workspace_storage
from xclaw.observability.runtime import BotRuntimeReporter
from xclaw.storage.backup import OFFSITE_STATUS_FILENAME
from xclaw.storage.db import Database


@pytest.fixture(scope="module")
def check_frontend():
    root = Path(__file__).resolve().parents[1]
    gate = root / ".github/scripts/check-dashboard-frontend.py"
    return runpy.run_path(str(gate))["check_dashboard"]


def test_dashboard_frontend_syntax_and_offline_safety(workspace, check_frontend):
    page = TestClient(create_dashboard_app(*workspace)).get("/")
    assert page.status_code == 200
    check_frontend(page.text, node=shutil.which("node"))


@pytest.mark.parametrize("unsafe", [
    "<button ONCLICK='run()'>test</button>",
    "<img onload = run()>",
    "<SCRIPT defer SRC='/local.js'></SCRIPT>",
    "<link href='/style.css' REL='stylesheet'>",
    "<img src='HTTPS://example.test/image.png'>",
    "<a href = '&#104;ttps://example.test'>link</a>",
    "<img src=//example.test/image.png>",
    "<style>.demo { background: URL( 'https://example.test/image.png' ); }</style>",
    '<style>@import "http://example.test/file.css";</style>',
    '<div style="background: url(&#104;ttps://example.test/image.png)"></div>',
    "<script>node.innerHTML = 'x';</script>",
    "<script>node.outerHTML = 'x';</script>",
    "<script>node.insertAdjacentHTML('beforeend', 'x');</script>",
    "<script>document . write ('x');</script>",
    "<script>eval ('x');</script>",
    "<script>new Function('x');</script>",
])
def test_frontend_gate_rejects_unsafe_markup(check_frontend, unsafe):
    with pytest.raises(ValueError):
        check_frontend("<script>document.body.textContent = 'safe';</script>" + unsafe)


def test_frontend_gate_requires_inline_script_and_checks_every_script(check_frontend):
    with pytest.raises(ValueError, match="complete inline script"):
        check_frontend("<p>safe</p>")
    if (node := shutil.which("node")) is None:
        pytest.skip("Node is unavailable")
    with pytest.raises(ValueError, match="Inline script 2 failed node --check"):
        check_frontend(
            "<script>const safe = 1;</script><script>const syntax = ;</script>", node=node,
        )


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, embed_api_key="")
    db = Database(settings.db_path)
    db.init_schema()
    db.upsert_source(SourceConfig(id="papers", name="Recent papers", type="arxiv"))
    db.insert_raw_item(
        RawItem(
            source_id="papers",
            source_type="arxiv",
            external_id="a",
            url="https://example.test/paper",
            title="Agent checkpointing",
        )
    )
    for tier in DocumentTier:
        record = DocumentRecord(
            doc_id=f"doc-{tier}",
            doc_tier=tier,
            title=f"Checkpoint {tier}",
            source_type="arxiv",
            source_url="https://example.test/paper",
            summary="Durable state",
            body_markdown="# Durable checkpoint",
            vault_path=f"{tier}/checkpoint.md",
            tags=["durability"],
        )
        db.upsert_document_with_chunks(record, [record.body_markdown])
    with db.connect() as conn:
        chunk_id = conn.execute("SELECT id FROM chunks WHERE doc_id = 'doc-note'").fetchone()[0]
        inbox_id = conn.execute("SELECT id FROM chunks WHERE doc_id = 'doc-inbox'").fetchone()[0]
    db.save_chunk_embeddings(settings.embed_model, {chunk_id: [1.0, 0], inbox_id: [1.0, 0]})
    db.save_chunk_embeddings("old-model", {chunk_id: [1.0, 0]})
    for action in ("like", "dislike", "bookmark"):
        db.record_feedback(action=action, channel="test", doc_id="doc-note")
    db.record_pipeline_run(
        "run-1",
        "digest",
        "complete",
        {"selected": 1},
        initial_checkpoint=("collect", {"count": 1}),
    )
    db.save_checkpoint("run-1", "dedup", {"merged": 0})
    db.record_pipeline_run("run-2", "heartbeat", "running")
    for run, span, model, status in (
        ("run-1", "llm.embed", "embed", "ok"),
        ("run-2", "llm.complete", "strong", "ok"),
        ("run-1", "llm.complete", "fast", "error"),
    ):
        db.record_trace(
            run_id=run,
            span_name=span,
            model=model,
            latency_ms=2.0,
            prompt_tokens=10,
            completion_tokens=2,
            metadata={"cost_known": model == "strong"},
            status=status,
            cost_usd=0.01 if model == "strong" else 0,
        )
    return settings, db


@pytest.mark.parametrize(("path", "status"), [
    ("/", 200), ("/api/overview", 200), ("/missing", 404),
])
def test_dashboard_security_headers(workspace, path, status):
    response = TestClient(create_dashboard_app(*workspace)).get(path)
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    page = Path(dashboard_app.__file__).with_name("index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script\s*>", page, re.IGNORECASE | re.DOTALL)
    assert scripts
    hashes = " ".join(
        f"'sha256-{b64encode(sha256(script.encode()).digest()).decode()}'" for script in scripts
    )
    assert "script-src 'unsafe-inline'" not in response.headers["Content-Security-Policy"]
    assert response.headers["Content-Security-Policy"] == (
        f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; font-src 'none'; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )


def test_dashboard_hashes_each_inline_script(workspace, tmp_path, monkeypatch):
    scripts = ('\nconst text = "飞书 &amp; <b>";\n', "\n// second script\n")
    page = tmp_path / "index.html"
    page.write_text(
        f"<SCRIPT type='module'>{scripts[0]}</SCRIPT>"
        f"<script src='/external.js'>ignored</script><script>{scripts[1]}</script>",
        encoding="utf-8",
    )
    monkeypatch.setattr(dashboard_app, "__file__", str(tmp_path / "app.py"))
    csp = TestClient(create_dashboard_app(*workspace)).get("/").headers["Content-Security-Policy"]
    hashes = " ".join(
        f"'sha256-{b64encode(sha256(script.encode()).digest()).decode()}'" for script in scripts
    )
    assert f"script-src {hashes};" in csp


def test_overview_and_offline_shell(workspace):
    client = TestClient(create_dashboard_app(*workspace))
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "Xclaw Dashboard" in page.text
    assert "Scheduled Jobs" in page.text and "Manual Ingests" in page.text
    assert "<script src=" not in page.text and "<link rel=" not in page.text
    overview = client.get("/api/overview").json()
    assert overview["sources_count"] == 1
    assert overview["by_source"][0]["item_count"] == 1
    assert overview["raw_items"] == {
        "new": 1,
        "deduped": 0,
        "filtered": 0,
        "synthesized": 0,
        "failed": 0,
    }
    assert overview["clusters_count"] == 0
    assert overview["documents"] == {"note": 1, "digest": 1, "inbox": 1}
    assert overview["chunks_count"] == 3
    assert overview["searchable_chunks"] == 2
    assert overview["embedded_chunks"] == 1
    assert overview["vector_coverage"] == 0.5
    assert overview["traces_count"] == 3
    assert overview["tokens"] == 36
    assert overview["cost_usd"] == 0.01
    assert overview["unpriced_calls"] == 2
    assert overview["feedback"] == {"like": 1, "dislike": 1, "bookmark": 1}
    assert client.post("/api/overview").status_code == 405


@pytest.mark.parametrize("ok", [True, False])
def test_backup_diagnostics_includes_offsite_sync(workspace, ok):
    settings, _ = workspace
    directory = settings.data_dir / "backups"
    directory.mkdir()
    path = directory / OFFSITE_STATUS_FILENAME
    status = {
        "ok": ok,
        "synced_at": "2026-12-13T03:00:00+00:00",
        "archive_name": "xclaw-backup-20261213-030000.tar.gz",
        "branch": "backup",
        "commit_sha": "abcd" * 10,
        "encrypted": ok,
        "payload_size_bytes": 2 * 1024 ** 2,
        "error": None if ok else "Push failed at https://example.test/owner/backups.git",
        "remote": "git@example.com:owner/backups.git",
    }
    path.write_text(json.dumps(status), encoding="utf-8")
    storage = collect_workspace_storage(settings)
    assert storage["offsite_backup"]["payload_size_mb"] == 2.0
    assert "remote" not in storage["offsite_backup"]

    client = TestClient(create_dashboard_app(*workspace))
    response = client.get("/api/diagnostics/backup_freshness")
    assert response.status_code == 200
    [section] = [s for s in response.json()["sections"] if s["title"] == "异地灾备同步"]
    fields = {item["label"]: item["value"] for item in section["items"]}
    assert fields["状态"] == ("正常" if ok else "失败")
    assert fields["加密"] == ("AES-256-CBC (PBKDF2)" if ok else "未加密")
    assert fields["同步归档"] == status["archive_name"]
    assert fields["分支"] == "backup"
    assert fields["提交"] == "abcdabcd"
    assert fields["同步时间"] == status["synced_at"]
    if not ok:
        assert fields["错误"] == "Push failed at [url redacted]"


def test_workspace_storage_ignores_invalid_offsite_sidecars(workspace):
    settings, _ = workspace
    directory = settings.data_dir / "backups"
    directory.mkdir()
    path = directory / OFFSITE_STATUS_FILENAME
    for contents in ("[true]", "{bad JSON", '{"ok": "true"}', '{"ok": true}' + " " * 65536):
        path.write_text(contents, encoding="utf-8")
        assert collect_workspace_storage(settings)["offsite_backup"] is None
    path.unlink()
    target = settings.data_dir / "status.json"
    target.write_text('{"ok": true}', encoding="utf-8")
    path.symlink_to(target)
    assert collect_workspace_storage(settings)["offsite_backup"] is None


def test_jobs_and_stage7_overview(workspace):
    settings, db = workspace
    token = uuid4().hex
    headers = {"Authorization": f"Bearer {token}"}
    client = TestClient(
        create_dashboard_app(settings.model_copy(update={"dashboard_token": token}), db)
    )
    jobs = []
    for chat, title, payload, date in (
        ("private-chat-abcdef", "Weekly briefing", "private search", "2026-12-05"),
        ("short", "<img src=x onerror=alert(1)>", "another secret", "2026-12-04"),
        ("private-chat-123456", "secret reminder", "secret reminder", "2026-12-04"),
        ("private-chat-654321", "Disabled", "secret topic", "2026-12-03"),
    ):
        jobs.append(
            db.create_watch_job(
                chat_id=chat,
                kind="watch",
                title=title,
                query_or_message=payload,
                schedule_kind="daily",
                schedule_value="09:00",
                next_run_at=f"{date}T01:00:00+00:00",
            )
        )
    db.set_watch_job_enabled(jobs[-1]["id"], False)
    db.append_chat_turn("first-chat", "Question", "Answer")
    db.append_chat_message("second-chat", "user", "Hello")
    db.add_user_memory("user", "A long-term preference")
    db.upsert_custom_source(SourceConfig(id="user-feed", name="User feed", type="rss"))
    db.upsert_source(SourceConfig(id="manual-ingest", name="Manual ingest", type="rss"))
    db.insert_raw_item(
        RawItem(
            source_id="manual-ingest",
            source_type="rss",
            external_id="manual",
            url="https://example.test/manual",
            title="Manually added",
        )
    )

    assert client.get("/api/jobs").status_code == 401
    assert client.post("/api/jobs", headers=headers).status_code == 405
    response = client.get("/api/jobs", headers=headers)
    assert response.status_code == 200
    rows = response.json()
    assert [row["id"] for row in rows] == [jobs[index]["id"] for index in (2, 1, 0, 3)]
    assert [row["chat_id_masked"] for row in rows] == ["...123456", "***", "...abcdef", "...654321"]
    assert rows[0]["title"] == "[redacted]"
    assert rows[1]["title"] == jobs[1]["title"]
    assert set(rows[0]) == {
        "id",
        "kind",
        "title",
        "schedule_kind",
        "schedule_value",
        "timezone",
        "enabled",
        "next_run_at",
        "last_run_at",
        "created_at",
        "chat_id_masked",
    }
    for job in jobs:
        assert job["chat_id"] not in response.text
        assert job["query_or_message"] not in response.text
    assert client.get("/api/jobs?limit=1", headers=headers).json() == rows[:1]
    assert client.get("/api/jobs?limit=0", headers=headers).status_code == 422

    expected = {
        "watch_jobs_active": 3,
        "watch_jobs_total": 4,
        "chat_sessions_count": 2,
        "chat_messages_count": 3,
        "custom_sources_count": 1,
        "user_memories_count": 1,
        "manual_ingests_count": 1,
    }
    overview = client.get("/api/overview", headers=headers).json()
    assert {key: overview[key] for key in expected} == expected


def test_stage7_views_on_older_workspace(workspace):
    settings, db = workspace
    with db.connect() as conn:
        for table in ("watch_jobs", "chat_messages", "custom_sources", "user_memories"):
            conn.execute(f"DROP TABLE {table}")
    client = TestClient(create_dashboard_app(settings, db))
    response = client.get("/api/overview")
    assert response.status_code == 200
    overview = response.json()
    assert overview["sources_count"] == 1
    for key in (
        "watch_jobs_active",
        "watch_jobs_total",
        "chat_sessions_count",
        "chat_messages_count",
        "custom_sources_count",
        "user_memories_count",
        "manual_ingests_count",
    ):
        assert overview[key] == 0
    response = client.get("/api/jobs")
    assert response.status_code == 200 and response.json() == []


def test_run_details_and_trace_filters(workspace):
    client = TestClient(create_dashboard_app(*workspace))
    runs = client.get("/api/runs").json()
    assert [run["run_id"] for run in runs] == ["run-2", "run-1"]
    assert runs[1]["stats"] == {"selected": 1}
    detail = client.get("/api/runs/run-1").json()
    assert detail["run"] == runs[1]
    assert [step["step_name"] for step in detail["checkpoints"]] == ["collect", "dedup"]
    assert detail["checkpoints"][1]["state"] == {"merged": 0}
    assert [span["id"] for span in detail["traces"]] == [1, 3]
    assert client.get("/api/runs/missing").status_code == 404
    assert [row["id"] for row in client.get("/api/traces?limit=2").json()] == [3, 2]
    filtered = client.get(
        "/api/traces",
        params={
            "run_id": "run-1",
            "span_name": "llm.complete",
            "model": "fast",
            "status": "error",
        },
    ).json()
    assert [row["id"] for row in filtered] == [3]
    assert filtered[0]["metadata"] == {"cost_known": False}
    assert client.get("/api/traces?limit=501").status_code == 422
    assert client.get("/api/traces?status=missing").json() == []


def test_documents_and_search(workspace, monkeypatch):
    settings, db = workspace

    class Provider:
        async def embed(self, texts, *, run_id):
            assert texts == ["durable"]
            return [[1.0, 0]]

    @asynccontextmanager
    async def embeddings(config, trace_db):
        assert config is settings
        assert trace_db is None
        yield Provider()

    monkeypatch.setattr("xclaw.observability.app.configured_embeddings", embeddings)
    client = TestClient(create_dashboard_app(settings, db))
    list_docs = client.get("/api/documents").json()
    assert {row["doc_tier"] for row in list_docs} == {"note", "digest"}
    assert "body_markdown" not in list_docs[0]
    assert len(client.get("/api/documents?include_inbox=true").json()) == 3
    assert [row["doc_id"] for row in client.get("/api/documents?doc_tier=note").json()] == [
        "doc-note",
    ]
    assert client.get("/api/documents?doc_tier=inbox").json() == []
    assert client.get("/api/documents/doc-inbox").status_code == 404
    assert client.get("/api/documents/doc-inbox?include_inbox=true").status_code == 200
    assert client.get("/api/documents/missing").status_code == 404
    doc = client.get("/api/documents/doc-note").json()
    assert doc["body_markdown"] == "# Durable checkpoint"
    assert doc["tags"] == ["durability"]
    assert doc["source_type"] == "arxiv"
    lexical = client.get("/api/search?q=durable&mode=bm25").json()
    assert {hit["doc_id"] for hit in lexical} == {"doc-digest", "doc-note"}
    assert client.get("/api/search?q=durable&mode=hybrid&limit=1").json()[0]["vector_rank"] == 1
    assert client.get("/api/search?q=durable&mode=vector").status_code == 422
    assert client.get("/api/search?q=+").status_code == 422
    assert client.get("/api/overview").json()["traces_count"] == 3


@pytest.mark.parametrize(
    "path",
    [
        "/api/overview",
        "/api/jobs",
        "/api/runs",
        "/api/runs/run-1",
        "/api/traces",
        "/api/documents",
        "/api/documents/doc-note",
        "/api/search?q=durable",
        "/api/bots",
        "/api/bot-controls",
        "/api/hardware",
        "/api/analytics",
        "/api/diagnostics",
        "/api/snapshot",
    ],
)
def test_auth_guard(workspace, path):
    settings, db = workspace
    secret = uuid4().hex
    client = TestClient(
        create_dashboard_app(
            settings.model_copy(
                update={
                    "dashboard_token": secret,
                }
            ),
            db,
        )
    )
    assert client.get("/").status_code == 200
    response = client.get(path)
    assert response.status_code == 401
    assert response.json()["detail"] == "Dashboard Bearer header required"
    assert response.headers["www-authenticate"] == "Bearer"
    assert client.get(path, headers={"Authorization": "Basic " + secret}).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer " + secret}).status_code == 200
    assert client.get(path, params={"token": secret, "q": "durable"}).status_code == 401
    assert client.get(
        path, params={"token": "", "q": "durable"}, headers={"Authorization": f"Bearer {secret}"},
    ).status_code == 401


def test_snapshot_masks_activity_and_preserves_database(workspace):
    settings, db = workspace
    chat_id = f"onebot:group:{uuid4().hex}"
    private_message, credential = uuid4().hex, uuid4().hex
    db.append_chat_turn(chat_id, private_message, "Answer")
    db.record_trace(
        run_id="chat-onebot-example", span_name="llm.complete", model="test",
        latency_ms=123, status="error", metadata={"error": f"token={credential}"},
    )
    reporter = BotRuntimeReporter(settings.data_dir, "onebot")
    reporter.mark_connected()
    reporter.record_error(f"Bearer {credential}")
    reporter.flush()
    db_contents = db.db_path.read_bytes()

    client = TestClient(create_dashboard_app(settings, db))
    response = client.get("/api/snapshot")
    assert response.status_code == 200
    payload = response.json()
    assert payload["overview"] == client.get("/api/overview").json()
    assert payload["generated_at"] == payload["diagnostics"]["checked_at"]
    assert not payload["diagnostics"]["probes"]
    assert chat_id not in response.text
    assert private_message not in response.text
    assert credential not in response.text
    assert payload["bots"]["recent_sessions"][0]["chat_id_masked"] == (
        f"onebot:group:...{chat_id[-6:]}"
    )
    onebot = next(bot for bot in payload["bots"]["bots"] if bot["channel"] == "onebot")
    assert onebot["runtime"]["effective_status"] == "online"
    assert onebot["traces"]["errors_24h"] == 1
    assert onebot["traces"]["p95_latency_ms_24h"] is None
    assert payload["bots"]["summary"]["unattributed_traces_24h"] == 3
    assert payload["analytics"]["recent_errors"][0]["error_summary"] == "token=[redacted]"
    assert db.db_path.read_bytes() == db_contents


def test_dashboard_cli(monkeypatch, tmp_path):
    calls = []

    def serve(web_app, **options):
        assert TestClient(web_app).get("/api/overview").json()["sources_count"] == 0
        calls.append(options)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCLAW_DASHBOARD_TOKEN", "")
    monkeypatch.setattr(uvicorn, "run", serve)
    runner = CliRunner()
    result = runner.invoke(app, ["dashboard"])
    assert result.exit_code == 0, result.output
    assert calls == [{"host": "127.0.0.1", "port": 8000, "access_log": False}]
    assert "Warning" not in result.output
    result = runner.invoke(app, ["dashboard", "--host", "0.0.0.0", "--port", "8080"])
    assert result.exit_code == 0
    assert "Warning" in result.output
    assert calls[-1]["host"] == "0.0.0.0" and calls[-1]["port"] == 8080
    assert runner.invoke(app, ["dashboard", "--port", "65536"]).exit_code == 2
    assert runner.invoke(app, ["dashboard", "--host", ""]).exit_code == 2


def test_dashboard_cli_missing_dependency(monkeypatch):
    import_module = builtins.__import__

    def missing_uvicorn(name, *args, **kwargs):
        if name == "uvicorn":
            raise ModuleNotFoundError("No module named uvicorn", name="uvicorn")
        return import_module(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_uvicorn)
    result = CliRunner().invoke(app, ["dashboard"])
    assert result.exit_code == 1
    assert "uv sync --extra web" in result.output
