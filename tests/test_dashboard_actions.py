import ast
import asyncio
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from threading import Event
from time import monotonic, sleep
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from xclaw.channels.onebot_transport import OneBotActionError
from xclaw.collectors.registry import CollectorRegistry
from xclaw.config import Settings
from xclaw.models import DocumentRecord, DocumentTier, RawItem, SourceConfig, SourceType
from xclaw.network_policy import NETWORK_POLICY_KEY
from xclaw.observability import actions
from xclaw.observability.app import create_dashboard_app
from xclaw.observability.controls import BOT_CONTROLS_KEY, BotControlsPolicy, load_bot_controls
from xclaw.observability.queries import LATENCY_BASELINE_KEY
from xclaw.pipeline import heartbeat as heartbeat_module
from xclaw.pipeline.heartbeat import Heartbeat, HeartbeatBusy
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault

CHECK_ACTIONS = {
    "stale_sources": ["collect_stale_sources"],
    "vector_coverage": ["backfill_vectors"],
    "failed_raw_items": ["reset_failed_items"],
    "backup_freshness": ["create_backup", "sync_offsite_backup"],
    "sqlite_wal": ["checkpoint_wal"],
    "heartbeat_freshness": ["trigger_heartbeat"],
    "stuck_runs": ["trigger_heartbeat"],
    "llm_chat_latency": ["probe_llm_latency", "reset_latency_baseline"],
    "llm_latency": ["probe_llm_latency", "reset_latency_baseline"],
    "disk": ["clean_napcat_cache"],
}
POST_WAL = "/api/actions/checkpoint_wal"
POST_TEST_ALERT = "/api/actions/send_test_alert"
POST_SYNC = "/api/actions/sync_offsite_backup"
POST_CLEAN_CACHE = "/api/actions/clean_napcat_cache"
POST_PROBE = "/api/actions/probe_llm_latency"
POST_RESET_BASELINE = "/api/actions/reset_latency_baseline"
GROUP_USERS = "/api/bot-controls/group-users"
PROBE_URL = "https://private-upstream.example/v1"
PROBE_KEY = "private-upstream-token"
PROXY_URL = "http://proxy-user:proxy-password@192.0.2.18:8123"
ARCHIVE = "xclaw-backup-20260101.tar.gz"
COMMIT = "acef0123" * 5
OFFSITE_STATUS = {
    "ok": True, "archive_name": ARCHIVE, "branch": "backup", "commit_sha": COMMIT,
    "payload_size_bytes": 2 * 1024 ** 2,
}
OFFSITE_DETAILS = {
    "archive_name": ARCHIVE, "branch": "backup", "commit_sha": COMMIT[:8], "payload_size_mb": 2.0,
}


@pytest.fixture
def workspace(tmp_path):
    config = tmp_path / "sources.yaml"
    config.write_text("sources: []\n", encoding="utf-8")
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", vault_dir=tmp_path / "vault",
        sources_config=config, dashboard_enable_actions=True, dashboard_token=uuid4().hex,
        embed_api_key="", l1_api_key="", l2_api_key="", llm_proxy_url="",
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
            assert client.get(
                "/api/actions", params={"token": settings.dashboard_token},
            ).status_code == 401
    assert not audit_path(settings).exists()


@pytest.mark.parametrize(("method", "path"), [
    ("PUT", "/api/bot-controls"), ("POST", "/api/bot-controls/channels/feishu"),
    ("PUT", GROUP_USERS), ("DELETE", GROUP_USERS + "/onebot/12345/67890"),
    ("PUT", "/api/network-policy"), ("DELETE", "/api/network-policy"),
])
def test_bot_control_write_capability(workspace, method, path):
    settings, db = workspace
    app = create_dashboard_app(settings, db)
    token = settings.dashboard_token
    client = TestClient(app)
    for headers, params in (
        ({}, {}),
        ({}, {"token": token}),
        ({"Authorization": f"Bearer {token}"}, {"token": ""}),
    ):
        response = client.request(method, path, headers=headers, params=params, json={})
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
    settings.dashboard_enable_actions = False
    client = dashboard(settings, db)
    assert client.request(method, path, json={}).status_code == 403
    assert client.get("/api/bot-controls").json()["available"] is False
    settings.dashboard_enable_actions = True
    settings.dashboard_token = ""
    assert dashboard(settings, db).request(method, path, json={}).status_code == 403
    assert not audit_path(settings).exists()


def test_network_policy_api_persistence_reset_and_redaction(workspace):
    settings, db = workspace
    settings.proxy_pool_ldy_url = PROXY_URL
    with dashboard(settings, db) as client:
        initial = client.get("/api/network-policy").json()
        assert initial["pool"] is None
        assert initial["using_legacy_defaults"] is True
        assert initial["options"] == [
            {"id": "direct", "available": True},
            {"id": "ldy", "available": True},
            {"id": "claw", "available": False},
        ]
        assert PROXY_URL not in json.dumps(initial)

        assert client.put("/api/network-policy", json={"pool": "claw"}).status_code == 409
        assert client.put(
            "/api/network-policy", json={"pool": "ldy", "proxy_url": PROXY_URL},
        ).status_code == 422
        assert client.put("/api/network-policy", json={"pool": "unknown"}).status_code == 422
        response = client.put("/api/network-policy", json={"pool": "ldy"})
        assert response.is_success
        assert response.json()["pool"] == "ldy"
        assert db.get_app_setting(NETWORK_POLICY_KEY) == "ldy"
        assert Database(settings.db_path).get_app_setting(NETWORK_POLICY_KEY) == "ldy"

        assert client.put("/api/network-policy", json={"pool": "direct"}).json()["pool"] == "direct"
        reset = client.delete("/api/network-policy")
        assert reset.is_success
        assert reset.json()["using_legacy_defaults"] is True
        assert db.get_app_setting(NETWORK_POLICY_KEY) is None

    audit = audit_path(settings).read_text(encoding="utf-8")
    assert "from_pool" in audit and '"to_pool": "ldy"' in audit
    assert PROXY_URL not in audit


def test_network_policy_audit_failure_rolls_back(workspace, monkeypatch):
    settings, db = workspace
    monkeypatch.setattr(
        actions.ActionAuditLog, "append", Mock(side_effect=OSError("audit unavailable")),
    )
    client = TestClient(
        create_dashboard_app(settings, db, start_alert_monitor=False),
        headers={"Authorization": f"Bearer {settings.dashboard_token}"},
        raise_server_exceptions=False,
    )
    with client:
        response = client.put("/api/network-policy", json={"pool": "direct"})
    assert response.status_code == 500
    assert db.get_app_setting(NETWORK_POLICY_KEY) is None


def test_bot_controls_api_persistence_projection_reset_and_redacted_audit(workspace):
    settings, db = workspace
    settings.onebot_allowed_groups = "98765432101"
    settings.onebot_allowed_users = "87654321987"
    group, user = "1234554321", "2234554321"
    keyword = "fixture-auto-approve-keyword"
    with dashboard(settings, db) as client:
        response = client.get("/api/bot-controls").json()
        assert response["available"] and response["disabled_reason"] is None
        assert response["controls"] == BotControlsPolicy().model_dump()
        defaults = response["env_defaults"]
        assert response["effective"] == defaults
        assert defaults["onebot_allowed_groups"] == ["98765432101"]
        assert defaults["onebot_allowed_users"] == ["87654321987"]
        assert [row["channel"] for row in response["channels"]] == ["feishu", "qq", "onebot"]
        assert set(response["channels"][0]) == {
            "channel", "display_name", "configured", "status", "paused", "mode", "shared_process",
        }

        put = client.put("/api/bot-controls", json={
            "onebot_allowed_groups": [f"  {group} ", group],
            "onebot_allowed_users": [],
            "paused_channels": ["onebot", "feishu", "onebot"],
            "media_admin_only": True, "media_daily_limit": 4,
            "qq_group_help_enabled": False, "qq_private_help_enabled": False,
            "controls_apply_to_admins": True, "onebot_friend_auto_approve_keyword": keyword,
        })
        assert put.status_code == 200 and put.json()["ok"]
        assert put.json()["effective"]["onebot_allowed_groups"] == [group]
        assert put.json()["effective"]["onebot_allowed_users"] == []
        assert put.json()["effective"]["paused_channels"] == ["feishu", "onebot"]
        assert load_bot_controls(db).media_daily_limit == 4
        assert not put.json()["effective"]["qq_group_help_enabled"]
        assert not put.json()["effective"]["qq_private_help_enabled"]
        assert put.json()["effective"]["controls_apply_to_admins"] is True
        assert put.json()["controls"]["onebot_friend_auto_approve_keyword"] == keyword

        onebot = "/api/bot-controls/channels/onebot"
        result = client.post(onebot, json={"paused": False, "mode": "full"})
        assert result.status_code == 200 and result.json()["ok"]
        assert result.json()["effective"]["paused_channels"] == ["feishu"]
        assert result.json()["channels"][-1]["mode"] == "full"
        assert client.get("/api/bot-controls").json()["controls"] == result.json()["controls"]
        assert load_bot_controls(db).onebot_friend_auto_approve_keyword == keyword
        bot_data = client.get("/api/bots").json()
        snapshot = client.get("/api/snapshot").json()
        for projection in (bot_data, snapshot["bots"]):
            bots = {entry["channel"]: entry for entry in projection["bots"]}
            assert bots["feishu"]["runtime"]["paused"] is True
            assert bots["onebot"]["runtime"]["paused"] is False
            assert bots["onebot"]["runtime"]["mode"] == "full"

        assert client.put("/api/bot-controls", json={
            "onebot_allowed_users": [user], "onebot_mode_override": "full",
        }).is_success
        assert client.post(onebot, json={"reset_mode": True}).json()["effective"][
            "onebot_mode"
        ] == settings.onebot_mode
        reset = client.put("/api/bot-controls", json={"reset": True})
        assert reset.is_success and reset.json()["effective"] == defaults
        assert db.get_app_setting(BOT_CONTROLS_KEY) is None
        action_data = client.get("/api/actions").json()
        assert len(action_data["actions"]) == 11
        audit = action_data["recent_audit"]
        assert {row["action_id"]: row["label"] for row in audit} == {
            "update_bot_controls": "更新机器人控制与配额",
            "control_bot_channel": "控制机器人通道",
        }
        assert all("changed_fields" in row["details"] for row in audit)
        assert any(
            row["details"]["qq_group_help_enabled"] is False
            and row["details"]["qq_private_help_enabled"] is False for row in audit
        )
        assert audit[0]["details"]["qq_group_help_enabled"] is True
        assert audit[0]["details"]["qq_private_help_enabled"] is True
        assert audit[0]["details"]["controls_apply_to_admins"] is False
        assert any(row["details"]["controls_apply_to_admins"] for row in audit)
    contents = audit_path(settings).read_text()
    assert keyword not in contents
    identifiers = (
        group, user, *defaults["onebot_allowed_groups"], *defaults["onebot_allowed_users"],
    )
    for identifier in identifiers:
        assert identifier not in contents


def test_bot_controls_rejects_invalid_policy_and_channel(workspace):
    settings, db = workspace
    with dashboard(settings, db) as client:
        for body in (
            {"onebot_allowed_users": ["01234"]}, {"onebot_allowed_groups": ["１２３４５"]},
            {"feishu_allowed_chats": ["ou/invalid"]}, {"qq_allowed_chats": ["ab"]},
            {"qq_allowed_chats": [f"chat-{i}" for i in range(201)]},
            {"chat_rate_limit_per_hour": 501}, {"media_daily_limit": -1},
            {"media_max_images_per_turn": 5}, {"media_max_files_per_turn": 0},
            {"paused_channels": ["unknown"]}, {"reset": False}, {"reset": 1},
            {"reset": True, "media_daily_limit": 1}, {"unexpected": True},
        ):
            assert client.put("/api/bot-controls", json=body).status_code == 422
        base = "/api/bot-controls/channels/"
        assert client.post(base + "unknown", json={"paused": True}).status_code == 404
        assert client.post(base + "feishu", json={"mode": "full"}).status_code == 400
        assert client.post(base + "qq", json={"reset_mode": True}).status_code == 400
        assert client.post(base + "onebot", json={"mode": "invalid"}).status_code == 422
        assert client.post(base + "onebot", json={"invalid": True}).status_code == 422
    assert db.get_app_setting(BOT_CONTROLS_KEY) is None
    assert not audit_path(settings).exists()


def test_bot_controls_handles_legacy_and_damaged_settings_and_concurrent_patches(workspace):
    settings, db = workspace
    with db.connect() as conn:
        conn.execute("DROP TABLE app_settings")
    assert load_bot_controls(db) == BotControlsPolicy()
    with dashboard(settings, db) as client:
        assert client.put("/api/bot-controls", json={"media_daily_limit": 3}).is_success
        db.set_app_setting(BOT_CONTROLS_KEY, "{invalid")
        response = client.get("/api/bot-controls").json()
        assert response["controls"] == BotControlsPolicy().model_dump()

        def pause(channel):
            return client.post(f"/api/bot-controls/channels/{channel}", json={"paused": True})

        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = pool.map(pause, ("feishu", "qq", "onebot"))
            assert all(response.is_success for response in responses)
        assert load_bot_controls(db).paused_channels == ["feishu", "qq", "onebot"]


def test_group_users_upsert_delete_and_redacted_audit(workspace):
    settings, db = workspace
    group_id, user_id, label = "93456789123", "93456789124", "私有群成员备注"
    with dashboard(settings, db) as client:
        assert client.put("/api/bot-controls", json={"media_daily_limit": 3}).is_success
        body = {
            "group_id": f" onebot:group:{group_id} ", "user_id": f" {user_id} ",
            "label": f" {label} ", "muted": True,
        }
        result = client.put(GROUP_USERS, json=body)
        assert result.status_code == 200
        payload = result.json()
        assert payload["ok"] and payload["summary"]
        assert payload["env_defaults"]["group_user_rules"] == []
        rules = payload["controls"]["group_user_rules"]
        assert payload["effective"]["group_user_rules"] == rules
        assert len(rules) == 1
        assert rules[0] == {
            "channel": "onebot", "group_id": group_id, "user_id": user_id, "label": label,
            "muted": True, "allow_media": None, "allow_web_tools": None, "allow_watchlist": None,
            "allow_help": None,
            "chat_rate_limit_per_hour": None, "media_daily_limit": None,
        }
        result = client.put(GROUP_USERS, json={
            "group_id": group_id, "user_id": user_id, "allow_media": False,
        })
        assert result.status_code == 200
        assert result.json()["effective"]["media_daily_limit"] == 3
        [rule] = load_bot_controls(db).group_user_rules
        assert not rule.muted and rule.allow_media is False
        invalid = client.put(GROUP_USERS, json={"group_id": "bad", "user_id": user_id})
        assert invalid.status_code == 422
        assert client.delete(f"{GROUP_USERS}/qq/{group_id}/{user_id}").status_code == 404
        path = f"{GROUP_USERS}/onebot/%20onebot:group:{group_id}%20/%20{user_id}%20"
        result = client.delete(path)
        assert result.status_code == 200
        assert result.json()["ok"] and result.json()["summary"]
        assert result.json()["controls"]["group_user_rules"] == []
        assert client.delete(path).status_code == 404
        assert client.delete(f"{GROUP_USERS}/onebot/bad/{user_id}").status_code == 422
        assert load_bot_controls(db).group_user_rules == []
        audit = client.get("/api/actions").json()["recent_audit"]
        assert [
            (row["action_id"], row["details"]["group_user_rule_count"]) for row in audit
        ] == [
            ("delete_group_user_rule", 0), ("upsert_group_user_rule", 1),
            ("upsert_group_user_rule", 1), ("update_bot_controls", 0),
        ]
    audit_text = audit_path(settings).read_text(encoding="utf-8")
    assert all(value not in audit_text for value in (group_id, user_id, label))


def test_group_users_concurrent_upserts_respect_capacity(workspace):
    settings, db = workspace
    with dashboard(settings, db) as client:
        rules = [{"group_id": "12345", "user_id": str(user)} for user in range(10000, 10199)]
        assert client.put("/api/bot-controls", json={"group_user_rules": rules}).is_success

        def add_rule(user_id):
            return client.put(GROUP_USERS, json={"group_id": "12345", "user_id": user_id})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(add_rule, ("10199", "10200")))
        assert sorted(response.status_code for response in responses) == [200, 422]
        assert len(load_bot_controls(db).group_user_rules) == 200
        result = client.put(GROUP_USERS, json={**rules[0], "muted": True})
        assert result.is_success
        assert load_bot_controls(db).group_user_rules[0].muted
        audit = client.get("/api/actions").json()["recent_audit"]
        assert [entry["details"]["group_user_rule_count"] for entry in audit] == [200, 200, 199]


def test_known_group_members_are_read_only_recent_normalized_suggestions(workspace):
    settings, db = workspace
    with dashboard(settings, db) as client:
        def suggestions():
            return client.get("/api/bot-controls").json()["known_group_members"]

        assert suggestions() == []
        with db.connect() as conn:
            conn.executemany("""
                INSERT INTO qq_group_members
                    (group_openid, member_openid, display_name, observed_name, updated_at)
                VALUES (?, ?, ?, ?, ?)
            """, [
                ("onebot:group:12345", "67890", "Alias", "Original", "2026-01-04T00:00:00Z"),
                ("onebot:54321", "98765", "", "Observed", "2026-01-03T00:00:00Z"),
                ("qq:group:abc", "user-1", "QQ member", "", "2026-01-02T00:00:00Z"),
                ("def", "user-2", "Native QQ", "", "2026-01-01T00:00:00Z"),
                *(("archive", f"user-{i:03}", "", "", "2025-12-01T00:00:00Z") for i in range(320)),
            ])
        members = suggestions()
        assert len(members) == 300
        assert members[:4] == [
            {"channel": "onebot", "group_id": "12345", "user_id": "67890", "display_name": "Alias"},
            {
                "channel": "onebot", "group_id": "54321", "user_id": "98765",
                "display_name": "Observed",
            },
            {"channel": "qq", "group_id": "abc", "user_id": "user-1", "display_name": "QQ member"},
            {"channel": "qq", "group_id": "def", "user_id": "user-2", "display_name": "Native QQ"},
        ]
        with db.connect() as conn:
            conn.execute("DROP TABLE qq_group_members")
        assert suggestions() == []
    assert db.get_app_setting(BOT_CONTROLS_KEY) is None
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
        assert set(by_id) == {"send_test_alert"} | {
            action_id for action_ids in CHECK_ACTIONS.values() for action_id in action_ids
        }
        assert len(payload["actions"]) == 11
        for action_id, metadata in by_id.items():
            assert set(metadata) == {
                "id", "label", "description", "available", "disabled_reason", "confirm",
            }
            assert metadata["label"] and metadata["description"]
            assert metadata["available"] is payload["available"]
            assert metadata["disabled_reason"] == reason
            assert bool(metadata["confirm"]) is (
                action_id in {"trigger_heartbeat", "sync_offsite_backup", "reset_latency_baseline"}
            )
        assert by_id["send_test_alert"]["confirm"] is None
        for check_id, action_ids in CHECK_ACTIONS.items():
            detail = client.get(f"/api/diagnostics/{check_id}")
            assert detail.status_code == 200
            assert detail.json()["actions"] == [by_id[action_id] for action_id in action_ids]
        assert client.get("/api/diagnostics/ram").json()["actions"] == []
    assert not audit_path(settings).exists()


@pytest.mark.parametrize(("url", "transport_fails", "status"), [
    ("ws://127.0.0.1:3001", False, 200),
    ("   ", False, 400),
    ("ws://127.0.0.1:3001", True, 500),
])
def test_clean_napcat_cache_dashboard_action(workspace, monkeypatch, url, transport_fails, status):
    settings, db = workspace
    settings.onebot_ws_url = url
    request = AsyncMock(
        side_effect=OneBotActionError("fixture diagnostic") if transport_fails else None,
    )
    monkeypatch.setattr(actions, "request_onebot_action", request)
    with dashboard(settings, db) as client:
        response = client.post(POST_CLEAN_CACHE)
        [entry] = client.get("/api/actions").json()["recent_audit"]
    assert response.status_code == status
    assert entry["action_id"] == "clean_napcat_cache"
    if url.strip():
        request.assert_awaited_once_with(settings, "clean_cache", {})
    else:
        request.assert_not_awaited()
        assert "XCLAW_ONEBOT_WS_URL" in response.json()["detail"]
    if status == 200:
        assert entry["status"] == response.json()["status"] == "completed"
        assert response.json()["summary"] == (
            "已触发 NapCat 缓存清理（临时图片、语音、文件与日志缓存）。"
        )
    else:
        assert entry["status"] == "failed"
        assert response.json()["detail"] == entry["error"]
        assert "fixture diagnostic" not in response.text


def test_whitespace_dashboard_token_is_unconfigured(workspace):
    settings, db = workspace
    settings = settings.model_copy(update={"dashboard_token": "  "})
    with dashboard(settings, db) as client:
        assert client.get("/api/actions").json()["token_configured"] is False
        assert client.post(POST_WAL).status_code == 403


@pytest.fixture
def probe_http(monkeypatch):
    client_type = httpx.AsyncClient

    def install(*results):
        responses = iter(results)

        def respond(request):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return httpx.Response(result, text=f"{PROBE_URL} {PROBE_KEY} {PROXY_URL}")

        handler = Mock(side_effect=respond)

        def create_client(*, proxy, **kwargs):
            return client_type(transport=httpx.MockTransport(handler), **kwargs)

        factory = Mock(side_effect=create_client)
        monkeypatch.setattr(actions.httpx, "AsyncClient", factory)
        return factory, handler

    return install


def assert_probe_redacted(response, settings, caplog):
    output = response.text + audit_path(settings).read_text() + caplog.text
    for secret in (
        PROBE_URL, "private-upstream.example", PROBE_KEY, PROXY_URL,
        "192.0.2.18", ":8123", "proxy-user", "proxy-password",
    ):
        assert secret not in output


@pytest.mark.parametrize(("l1_key", "l2_key", "base_url", "proxy", "message"), [
    (" ", "your_api_key_here", PROBE_URL, "", "未配置 XCLAW_L1_API_KEY 或 XCLAW_L2_API_KEY"),
    (PROBE_KEY, "", "ftp://private-upstream.example/v1", "", "上游模型接口地址配置无效"),
    (PROBE_KEY, "", "https:///v1", "", "上游模型接口地址配置无效"),
    (PROBE_KEY, "", PROBE_URL, "http://192.0.2.18:99999", "代理地址配置无效"),
])
def test_probe_preconditions(workspace, monkeypatch, probe_http, caplog,
                             l1_key, l2_key, base_url, proxy, message):
    settings, db = workspace
    settings.l1_api_key, settings.l2_api_key = l1_key, l2_key
    settings.l1_base_url, settings.llm_proxy_url = base_url, proxy
    factory, _ = probe_http()
    tcp = AsyncMock()
    monkeypatch.setattr(actions.asyncio, "open_connection", tcp)

    with dashboard(settings, db) as client:
        response = client.post(POST_PROBE)
        [entry] = client.get("/api/actions").json()["recent_audit"]

    assert response.status_code == 400
    assert entry["status"] == "failed"
    assert message in entry["error"] == response.json()["detail"]
    factory.assert_not_called()
    tcp.assert_not_awaited()
    assert_probe_redacted(response, settings, caplog)


@pytest.mark.parametrize("status", [200, 204, 404, 405])
def test_probe_deduplicates_targets_and_reports_latency(
    workspace, monkeypatch, probe_http, caplog, status,
):
    settings, db = workspace
    settings.l1_base_url, settings.l2_base_url = PROBE_URL, PROBE_URL + "//"
    settings.l1_api_key, settings.l2_api_key = PROBE_KEY, f" {PROBE_KEY} "
    settings.llm_proxy_url = f" {PROXY_URL} "
    writer = Mock()
    tcp = AsyncMock(return_value=(None, writer))
    monkeypatch.setattr(actions.asyncio, "open_connection", tcp)
    monkeypatch.setattr(actions, "perf_counter", Mock(side_effect=[1, 1.01234, 2, 2.05676]))
    factory, handler = probe_http(status)

    with dashboard(settings, db) as client:
        response = client.post(POST_PROBE)
        [entry] = client.get("/api/actions").json()["recent_audit"]

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == entry["status"] == "completed"
    assert payload["details"] == entry["details"] == {
        "probed_targets": "l1/l2", "proxy_latency_ms": 12.3, "upstream_latency_ms": 56.8,
        "all_ok": True,
    }
    assert "代理 TCP 12.3 ms" in payload["summary"] and "56.8 ms" in payload["summary"]
    factory.assert_called_once_with(proxy=PROXY_URL, timeout=8.0, trust_env=False,
                                    follow_redirects=False)
    tcp.assert_awaited_once_with("192.0.2.18", 8123)
    writer.close.assert_called_once_with()
    handler.assert_called_once()
    request = handler.call_args.args[0]
    assert request.method == "GET" and request.url == f"{PROBE_URL}/models"
    assert request.headers["Authorization"] == f"Bearer {PROBE_KEY}" and request.content == b""
    assert db.get_app_setting(LATENCY_BASELINE_KEY) is None
    assert_probe_redacted(response, settings, caplog)


@pytest.mark.parametrize("pool", ["direct", "ldy", "claw"])
def test_llm_latency_action_preserves_dedicated_proxy(workspace, monkeypatch, probe_http, pool):
    settings, db = workspace
    settings.l1_base_url = PROBE_URL
    settings.l1_api_key = PROBE_KEY
    settings.llm_proxy_url = PROXY_URL
    settings.llm_preserve_dedicated_proxy = True
    settings.proxy_pool_ldy_url = "http://ldy.example.test:18082"
    db.set_app_setting(NETWORK_POLICY_KEY, pool)
    tcp = AsyncMock(return_value=(None, Mock()))
    monkeypatch.setattr(actions.asyncio, "open_connection", tcp)
    factory, _ = probe_http(200)

    with dashboard(settings, db) as client:
        assert client.post(POST_PROBE).status_code == 200

    tcp.assert_awaited_once_with("192.0.2.18", 8123)
    factory.assert_called_once_with(
        proxy=PROXY_URL, timeout=8.0, trust_env=False, follow_redirects=False,
    )


@pytest.mark.parametrize("l2_url", [PROBE_URL, "https://user:pass@second-upstream.example/v1"])
def test_probe_separate_targets_use_max_latency(workspace, monkeypatch, probe_http, l2_url):
    settings, db = workspace
    settings.l1_base_url, settings.l2_base_url = PROBE_URL, l2_url
    settings.l1_api_key, settings.l2_api_key = PROBE_KEY, "second-key"
    monkeypatch.setattr(actions, "perf_counter", Mock(side_effect=[1, 1.06001, 2, 2.01001]))
    factory, handler = probe_http(200, 405)

    with dashboard(settings, db) as client:
        response = client.post(POST_PROBE)

    assert response.status_code == 200
    assert response.json()["details"] == {
        "probed_targets": "l1,l2", "proxy_latency_ms": None, "upstream_latency_ms": 60.0,
        "all_ok": True,
    }
    assert factory.call_args.kwargs["proxy"] is None
    requests = [call.args[0] for call in handler.call_args_list]
    assert [str(req.url) for req in requests] == [f"{PROBE_URL}/models", f"{l2_url}/models"]
    assert [req.headers["Authorization"] for req in requests] == [
        f"Bearer {PROBE_KEY}", "Bearer second-key",
    ]


def test_reset_requires_every_target_to_pass(workspace, probe_http):
    settings, db = workspace
    settings.l1_base_url = settings.l2_base_url = PROBE_URL
    settings.l1_api_key, settings.l2_api_key = PROBE_KEY, "second-key"
    _, handler = probe_http(200, 429)
    with db.connect() as conn:
        conn.execute("DROP TABLE app_settings")

    with dashboard(settings, db) as client:
        response = client.post(POST_RESET_BASELINE)

    assert response.status_code == 500
    assert "l2 HTTP 429" in response.json()["detail"]
    assert handler.call_count == 2
    with db.connect() as conn:
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE name='app_settings'").fetchone()
        assert table is None


@pytest.mark.parametrize("path", [POST_PROBE, POST_RESET_BASELINE])
@pytest.mark.parametrize(("result", "elapsed", "limit", "tcp_error", "reason"), [
    (302, 0.02, 45_000, None, "HTTP 302"),
    (401, 0.02, 45_000, None, "HTTP 401"),
    (502, 0.02, 45_000, None, "HTTP 502"),
    (httpx.ReadTimeout, 8, 45_000, None, "ReadTimeout"),
    (TimeoutError, 8, 45_000, None, "TimeoutError"),
    (OSError, 0.02, 45_000, None, "OSError"),
    (None, 0.02, 45_000, ConnectionRefusedError, "代理 TCP ConnectionRefusedError"),
    (None, 0.02, 45_000, TimeoutError, "代理 TCP TimeoutError"),
    (200, 15.001, 45_000, None, "超过上限 15000.0 ms"),
    (200, 0.501, 500, None, "超过上限 500.0 ms"),
])
def test_latency_actions_reject_unhealthy_chain(
    workspace, monkeypatch, probe_http, caplog, path, result, elapsed, limit, tcp_error, reason,
):
    settings, db = workspace
    settings.l2_base_url, settings.l2_api_key = PROBE_URL, PROBE_KEY
    settings.dashboard_chat_p95_warning_ms = limit
    sensitive_error = f"Credentials {PROBE_URL} private-upstream.example {PROBE_KEY} {PROXY_URL}"
    if isinstance(result, type):
        result = result(sensitive_error)
    factory, handler = probe_http(result)
    monkeypatch.setattr(actions, "perf_counter", Mock(side_effect=[0, elapsed]))
    tcp = AsyncMock(side_effect=tcp_error(sensitive_error) if tcp_error else None)
    monkeypatch.setattr(actions.asyncio, "open_connection", tcp)
    if tcp_error:
        settings.llm_proxy_url = PROXY_URL
    baseline = "2026-01-01T00:00:00+00:00"
    db.set_app_setting(LATENCY_BASELINE_KEY, baseline)
    store = Mock(side_effect=AssertionError("failed probe must not write app_settings"))
    monkeypatch.setattr(Database, "set_app_setting", store)

    with dashboard(settings, db) as client:
        response = client.post(path)
        [entry] = client.get("/api/actions").json()["recent_audit"]

    assert response.status_code == 500
    assert entry["status"] == "failed" and entry["details"] == {}
    assert reason in entry["error"] == response.json()["detail"]
    expected_message = (
        "已拒绝重置 p95 告警窗口" if path == POST_RESET_BASELINE else "当前链路尚未恢复"
    )
    assert expected_message in entry["error"]
    if tcp_error:
        tcp.assert_awaited_once_with("192.0.2.18", 8123)
        factory.assert_not_called()
    else:
        tcp.assert_not_awaited()
        handler.assert_called_once()
    store.assert_not_called()
    assert db.get_app_setting(LATENCY_BASELINE_KEY) == baseline
    assert_probe_redacted(response, settings, caplog)


@pytest.mark.parametrize(("token", "delivered", "code"), [
    ("  ", False, 400), ("test-pushplus-token", True, 200), ("test-pushplus-token", False, 500),
])
def test_send_test_alert(workspace, monkeypatch, caplog, token, delivered, code):
    settings, db = workspace
    settings.pushplus_token = token
    settings.pushplus_channel = "wechat"
    settings.pushplus_topic = "sensitive-topic"
    settings.dashboard_alert_enabled = False
    settings.dashboard_alert_min_severity = "critical"
    settings.onebot_ws_url = "ws://example.test:1234"
    send = AsyncMock(return_value=delivered)
    monkeypatch.setattr(actions.PushPlusNotifier, "send", send)
    monkeypatch.setattr(actions, "utc_now", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    with dashboard(settings, db) as client:
        response = client.post(POST_TEST_ALERT)
        [entry] = client.get("/api/actions").json()["recent_audit"]
    assert response.status_code == code
    assert entry["action_id"] == "send_test_alert"
    assert entry["status"] == ("completed" if delivered else "failed")
    if code == 400:
        send.assert_not_awaited()
        assert response.json()["detail"] == (
            "未配置 XCLAW_PUSHPLUS_TOKEN，无法发送 PushPlus 测试通知。"
        )
        return
    send.assert_awaited_once()
    title, content = send.await_args.args
    assert title == "Xclaw PushPlus 测试通知"
    assert content.splitlines() == [
        "- 测试时间（北京时间）：2026-01-01 08:00:00", "- 推送通道：wechat",
        "- 看板告警：关闭", "- 最低告警级别：critical",
    ]
    for value in (token, settings.pushplus_topic, settings.onebot_ws_url):
        assert value not in response.text + content + audit_path(settings).read_text() + caplog.text
    if delivered:
        assert response.json()["details"] == entry["details"] == {
            "channel": "wechat", "topic_configured": True,
        }
    else:
        assert response.json()["detail"] == entry["error"]
        assert "测试通知发送失败" in entry["error"]


@pytest.mark.parametrize("timeout", [0, -1, 300.01, float("inf"), float("nan")])
def test_offsite_sync_rejects_invalid_timeout(timeout):
    with pytest.raises(ValidationError, match="dashboard_offsite_backup_timeout_seconds"):
        Settings(_env_file=None, dashboard_offsite_backup_timeout_seconds=timeout)


@pytest.fixture
def offsite_workspace(workspace):
    settings, db = workspace
    settings.dashboard_offsite_backup_mode = "trigger"
    settings.backup_git_remote = "git@example.test:owner/backup.git"
    settings.backup_passphrase = "test-secret-phrase"
    settings.dashboard_offsite_backup_timeout_seconds = 2.0
    backups = settings.data_dir / "backups"
    backups.mkdir()
    (backups / ARCHIVE).touch()
    return settings, db, backups


@pytest.mark.parametrize(("missing", "expected"), [
    ("disabled", "未启用异地加密同步动作"),
    ("backup_git_remote", "未配置 XCLAW_BACKUP_GIT_REMOTE 或 XCLAW_BACKUP_PASSPHRASE"),
    ("backup_passphrase", "未配置 XCLAW_BACKUP_GIT_REMOTE 或 XCLAW_BACKUP_PASSPHRASE"),
    ("archive", "未找到本地备份归档"),
])
def test_offsite_sync_preconditions(offsite_workspace, missing, expected):
    settings, db, backups = offsite_workspace
    if missing == "disabled":
        settings.dashboard_offsite_backup_mode = "disabled"
    elif missing == "archive":
        (backups / ARCHIVE).unlink()
        (backups / ARCHIVE).symlink_to(settings.db_path)
    else:
        setattr(settings, missing, "  ")
    with dashboard(settings, db) as client:
        response = client.post(POST_SYNC)
        [entry] = client.get("/api/actions").json()["recent_audit"]
    assert response.status_code == 400 and expected in response.json()["detail"]
    assert entry["status"] == "failed" and entry["error"] == response.json()["detail"]


def write_executable(path, script):
    path.write_text(script, encoding="utf-8")
    path.chmod(0o700)
    return path


@pytest.mark.parametrize(("scenario", "code", "message"), [
    ("success", 200, "已完成异地加密同步"),
    ("nonzero", 500, "异地加密同步脚本执行失败"),
    ("timeout", 500, "异地加密同步脚本执行超时"),
    ("missing", 400, "未设置 XCLAW_DASHBOARD_OFFSITE_BACKUP_SCRIPT"),
    ("nonexecutable", 400, "可执行常规文件"),
    ("script_symlink", 400, "非符号链接"),
    ("status_symlink", 500, "无法读取异地加密同步状态"),
])
def test_offsite_sync_script_mode(offsite_workspace, tmp_path, caplog, scenario, code, message):
    settings, db, backups = offsite_workspace
    settings.dashboard_offsite_backup_mode = "script"
    # Leave time for the host to start the real shell process before checking the deadline.
    settings.dashboard_offsite_backup_timeout_seconds = 5.0 if scenario == "timeout" else 10.0
    marker = tmp_path / "executed"
    body = f': > "{marker}"\n'
    if scenario == "nonzero":
        body += f'echo "{settings.backup_passphrase} {settings.backup_git_remote}" >&2\nexit 17\n'
    elif scenario == "timeout":
        body += "sleep 30\n"
    script = write_executable(tmp_path / "sync script.sh", f"#!/bin/sh\n{body}")
    sidecar = backups / ".offsite-sync.json"
    if scenario == "status_symlink":
        target = tmp_path / "sidecar.json"
        target.write_text(json.dumps(OFFSITE_STATUS))
        sidecar.symlink_to(target)
    else:
        sidecar.write_text(json.dumps(OFFSITE_STATUS))
    if scenario == "script_symlink":
        link = tmp_path / "link.sh"
        link.symlink_to(script)
        script = link
    elif scenario == "nonexecutable":
        script.chmod(0o600)
    settings.dashboard_offsite_backup_script = None if scenario == "missing" else script

    with dashboard(settings, db) as client:
        response = client.post(POST_SYNC)
        [entry] = client.get("/api/actions").json()["recent_audit"]
    assert response.status_code == code and message in response.text
    assert marker.exists() is (code != 400)
    assert entry["action_id"] == "sync_offsite_backup"
    if code == 200:
        assert entry["status"] == "completed"
        assert response.json()["details"] == entry["details"] == OFFSITE_DETAILS
    else:
        assert entry["status"] == "failed" and entry["error"] == response.json()["detail"]
    for value in (settings.backup_git_remote, settings.backup_passphrase):
        assert value not in response.text + audit_path(settings).read_text() + caplog.text


def wait_for_request(path):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        if path.exists():
            request = json.loads(path.read_text())
            assert set(request) == {"request_id", "requested_at"}
            assert UUID(hex=request["request_id"]).hex == request["request_id"]
            assert datetime.fromisoformat(request["requested_at"]).utcoffset() == timedelta(0)
            assert S_IMODE(path.stat().st_mode) == 0o600
            return request
        sleep(0.01)
    pytest.fail("Dashboard did not publish its sync request")


@pytest.mark.parametrize("ok", [True, False])
def test_offsite_sync_trigger_matches_request_and_redacts_failure(offsite_workspace, caplog, ok):
    settings, db, _ = offsite_workspace
    runtime = settings.data_dir / "runtime"
    runtime.mkdir()
    request_path = runtime / "offsite_sync_request.json"
    result_path = runtime / "offsite_sync_result.json"
    result_path.write_text(json.dumps({"request_id": uuid4().hex, "ok": True}))
    with dashboard(settings, db) as client, ThreadPoolExecutor() as executor:
        pending = executor.submit(client.post, POST_SYNC)
        request = wait_for_request(request_path)
        assert not pending.done()
        result = {
            **OFFSITE_DETAILS, "commit_sha": COMMIT, "request_id": request["request_id"], "ok": ok,
            "error": f"push failed {settings.backup_git_remote} {settings.backup_passphrase} "
                     "https://example.test/ token=unconfigured-secret",
        }
        temp_result = result_path.with_suffix(".tmp")
        temp_result.write_text(json.dumps(result))
        temp_result.replace(result_path)
        response = pending.result(timeout=3)
        [entry] = client.get("/api/actions").json()["recent_audit"]
    assert not request_path.exists()
    if ok:
        assert response.status_code == 200
        assert response.json()["details"] == entry["details"] == OFFSITE_DETAILS
    else:
        assert response.status_code == 500 and entry["status"] == "failed"
        assert response.json()["detail"] == entry["error"]
        assert entry["error"].startswith("push failed [redacted]")
        for value in (
            settings.backup_git_remote, settings.backup_passphrase, "https://example.test",
            "unconfigured-secret",
        ):
            assert value not in response.text + audit_path(settings).read_text() + caplog.text


@pytest.mark.parametrize("replaced", [False, True])
def test_offsite_sync_trigger_timeout_cleans_only_its_request(offsite_workspace, replaced):
    settings, db, _ = offsite_workspace
    settings.dashboard_offsite_backup_timeout_seconds = 0.4
    request_path = settings.data_dir / "runtime" / "offsite_sync_request.json"
    with dashboard(settings, db) as client, ThreadPoolExecutor() as executor:
        pending = executor.submit(client.post, POST_SYNC)
        request = wait_for_request(request_path)
        if replaced:
            request["request_id"] = uuid4().hex
            temp_request = request_path.with_suffix(".tmp")
            temp_request.write_text(json.dumps(request))
            temp_request.replace(request_path)
        response = pending.result(timeout=3)
        [entry] = client.get("/api/actions").json()["recent_audit"]
    assert response.status_code == 500
    assert "xclaw-backup-sync-trigger.path" in response.json()["detail"] == entry["error"]
    assert request_path.exists() is replaced
    if replaced:
        assert json.loads(request_path.read_text()) == request


@pytest.mark.parametrize(("target", "hardlink"), [
    ("runtime", False), ("offsite_sync_request.json", False), ("offsite_sync_result.json", False),
    ("offsite_sync_request.json", True), ("offsite_sync_result.json", True),
])
def test_offsite_sync_trigger_rejects_unsafe_paths(offsite_workspace, tmp_path, target, hardlink):
    settings, db, _ = offsite_workspace
    runtime = settings.data_dir / "runtime"
    outside = tmp_path / "outside"
    if target == "runtime":
        outside.mkdir()
        runtime.symlink_to(outside, target_is_directory=True)
    else:
        runtime.mkdir()
        outside.write_text("outside")
        suspect = runtime / target
        if hardlink:
            suspect.hardlink_to(outside)
        else:
            suspect.symlink_to(outside)
    with dashboard(settings, db) as client:
        response = client.post(POST_SYNC)
    assert response.status_code == 400 and "安全的运行目录" in response.json()["detail"]
    if target == "runtime":
        assert not list(outside.iterdir())
    else:
        assert outside.read_text() == "outside"


@pytest.fixture
def host_bridge(offsite_workspace, tmp_path):
    settings, _, _ = offsite_workspace
    marker = tmp_path / "host-called"
    backup = tmp_path / "mock backup-sync.sh"
    trigger = Path(__file__).resolve().parents[1] / "deploy/scripts/offsite-sync-trigger.sh"
    env = dict(
        os.environ, XCLAW_TRIGGER_DATA_DIR=str(settings.data_dir),
        XCLAW_TRIGGER_SYNC_SCRIPT=str(backup), XCLAW_TRIGGER_LOCK_FILE=str(tmp_path / "sync.lock"),
        XCLAW_UID=str(os.getuid()), XCLAW_GID=str(os.getgid()),
    )
    if shutil.which("flock") is None:
        write_executable(tmp_path / "flock", """#!/usr/bin/env python3
import fcntl
import sys

assert sys.argv[1:] == ["-x", "9"]
fcntl.flock(9, fcntl.LOCK_EX)
""")
        env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"

    def invoke(code=0):
        write_executable(backup, f'''#!/bin/sh
set -eu
test ! -e "$BACKUP_DIR/../runtime/offsite_sync_request.json"
touch "{marker}"
echo "private stdout"
echo "private stderr" >&2
cat > "$BACKUP_DIR/.offsite-sync.json" <<'JSON'
{json.dumps(OFFSITE_STATUS)}
JSON
exit {code}
''')
        return subprocess.run([trigger], env=env, check=True, capture_output=True, text=True)

    return invoke, marker


@pytest.mark.parametrize("code", [0, 17])
def test_offsite_sync_trigger_script_end_to_end(offsite_workspace, host_bridge, code):
    settings, db, _ = offsite_workspace
    settings.dashboard_offsite_backup_timeout_seconds = 10.0
    invoke, marker = host_bridge
    runtime = settings.data_dir / "runtime"
    request_path = runtime / "offsite_sync_request.json"
    with dashboard(settings, db) as client, ThreadPoolExecutor() as executor:
        pending = executor.submit(client.post, POST_SYNC)
        request = wait_for_request(request_path)
        process = invoke(code)
        response = pending.result(timeout=3)
    assert marker.exists() and not request_path.exists()
    assert f"status {code}." in process.stdout
    assert "private" not in process.stdout + process.stderr + response.text
    result_path = runtime / "offsite_sync_result.json"
    info = result_path.stat()
    assert (info.st_uid, info.st_gid, S_IMODE(info.st_mode)) == (os.getuid(), os.getgid(), 0o644)
    result = json.loads(result_path.read_text())
    assert set(result) == {
        "request_id", "ok", "finished_at", "archive_name", "branch", "commit_sha",
        "payload_size_mb", "error",
    }
    assert result["request_id"] == request["request_id"]
    assert datetime.fromisoformat(result["finished_at"]).utcoffset() == timedelta(0)
    assert result["ok"] is (code == 0)
    if code == 0:
        assert response.status_code == 200 and result["error"] is None
        assert response.json()["details"] == OFFSITE_DETAILS
    else:
        assert response.status_code == 500 and "退出码 17" in result["error"]
        assert result["commit_sha"] is None
        assert response.json()["detail"] == result["error"]
    marker.unlink()
    invoke()
    assert not marker.exists(), "The same request must not trigger another sync"


@pytest.mark.parametrize("scenario", [
    "invalid-json", "nonstandard-json", "invalid-request-id", "oversized", "symlink", "hardlink",
])
def test_host_bridge_ignores_invalid_requests(offsite_workspace, host_bridge, tmp_path, scenario):
    settings, _, _ = offsite_workspace
    invoke, marker = host_bridge
    runtime = settings.data_dir / "runtime"
    runtime.mkdir()
    request = runtime / "offsite_sync_request.json"
    data = json.dumps({"request_id": uuid4().hex})
    if scenario in {"symlink", "hardlink"}:
        outside = tmp_path / "outside.json"
        outside.write_text(data)
        if scenario == "symlink":
            request.symlink_to(outside)
        else:
            request.hardlink_to(outside)
    else:
        request.write_text({
            "invalid-json": "{", "nonstandard-json": data[:-1] + ',"x":NaN}',
            "invalid-request-id": '{"request_id": "invalid"}', "oversized": data + " " * 4096,
        }[scenario])
    invoke()
    assert not marker.exists()
    assert not (runtime / "offsite_sync_result.json").exists()
    if scenario in {"symlink", "hardlink"}:
        assert outside.read_text() == data


def test_host_bridge_embedded_python_uses_python_36_syntax():
    path = Path(__file__).resolve().parents[1] / "deploy/scripts/offsite-sync-trigger.sh"
    script = path.read_text()
    ast.parse(script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0], feature_version=(3, 6))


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


def test_private_users_api_capacity_and_redacted_audit(workspace):
    settings, db = workspace
    path = "/api/bot-controls/private-users"
    user, label = "98765432198", "私人备注"
    with dashboard(settings, db) as client:
        body = {"user_id": f"onebot:private:{user}", "label": label, "muted": True}
        response = client.put(path, json=body)
        assert response.is_success and response.json()["ok"]
        [rule] = response.json()["effective"]["private_user_rules"]
        assert rule["user_id"] == user and rule["muted"]
        assert client.put(path, json={"user_id": user, "allow_web_tools": False}).is_success
        assert not load_bot_controls(db).private_user_rules[0].muted
        assert client.put(path, json={"user_id": "bad"}).status_code == 422
        assert client.delete(f"{path}/onebot/bad").status_code == 422
        assert client.delete(f"{path}/qq/{user}").status_code == 404
        assert client.delete(f"{path}/onebot/onebot:private:{user}").is_success
        assert client.delete(f"{path}/onebot/{user}").status_code == 404
        audit = client.get("/api/actions").json()["recent_audit"]
        assert [
            (row["action_id"], row["details"]["private_user_rule_count"]) for row in audit
        ] == [
            ("delete_private_user_rule", 0), ("upsert_private_user_rule", 1),
            ("upsert_private_user_rule", 1),
        ]
        assert user not in audit_path(settings).read_text()
        assert label not in audit_path(settings).read_text()

        rules = [{"user_id": str(uid)} for uid in range(10000, 10199)]
        assert client.put("/api/bot-controls", json={"private_user_rules": rules}).is_success
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(
                lambda uid: client.put(path, json={"user_id": uid}).status_code, ("10199", "10200"),
            ))
        assert sorted(statuses) == [200, 422]
        assert len(load_bot_controls(db).private_user_rules) == 200
        assert client.put(path, json={**rules[0], "muted": True}).is_success


def test_structured_directory_aggregation_and_sorting(workspace):
    settings, db = workspace
    settings.onebot_allowed_groups = "99999"
    settings.onebot_allowed_users = "88888"
    with db.connect() as conn:
        conn.executemany("""
            INSERT INTO qq_group_members
                (group_openid, member_openid, display_name, observed_name, updated_at)
            VALUES (?, ?, ?, ?, ?)
        """, [
            ("onebot:12345", "67890", "Old", "", "2026-01-01T00:00:00Z"),
            ("onebot:group:12346", "67890", "", "Latest", "2026-01-02T00:00:00Z"),
            ("onebot:12345", "67891", "Peer", "", "2026-01-03T00:00:00Z"),
            ("qq:group:12345", "67890", "Other channel", "", "2026-01-04T00:00:00Z"),
        ])
        conn.executemany("""
            INSERT INTO chat_messages (chat_id, role, content, created_at)
            VALUES (?, 'user', 'message', ?)
        """, [
            ("onebot:private:67890", "2026-01-06T00:00:00Z"),
            ("qq:private:uid_123", "2026-01-07T00:00:00Z"),
            ("onebot:group:12347", "2026-01-05T00:00:00Z"),
            ("oc_feishu", "2026-01-05T00:00:00Z"),
        ])
    with dashboard(settings, db) as client:
        payload = client.put("/api/bot-controls", json={
            "group_user_rules": [
                {"group_id": "12345", "user_id": "67890"},
                {"group_id": "12348", "user_id": "67890"},
            ],
            "private_user_rules": [{"user_id": "77777", "label": "Private rule"}],
        }).json()
        groups = payload["known_groups"]
        assert [(g["channel"], g["group_id"]) for g in groups] == [
            ("onebot", "12345"), ("onebot", "12348"), ("qq", "12345"),
            ("onebot", "12346"), ("onebot", "12347"), ("feishu", "oc_feishu"),
            ("onebot", "99999"),
        ]
        assert groups[0] == {
            "channel": "onebot", "group_id": "12345", "member_count": 2, "rule_count": 1,
            "allowlisted": False, "last_active_at": "2026-01-03T00:00:00Z",
        }
        assert groups[-1]["allowlisted"]
        users = payload["known_private_users"]
        assert [(u["channel"], u["user_id"]) for u in users] == [
            ("onebot", "77777"), ("onebot", "67890"), ("qq", "uid_123"),
            ("qq", "67890"), ("onebot", "67891"), ("onebot", "88888"),
        ]
        assert users[1] == {
            "channel": "onebot", "user_id": "67890", "display_name": "Latest",
            "groups": ["12345", "12346", "12348"], "has_private_session": True,
            "allowlisted": False, "group_rule_count": 2, "has_private_rule": False,
            "last_active_at": "2026-01-06T00:00:00Z",
        }
        assert users[0]["has_private_rule"] and users[0]["display_name"] == "Private rule"
        assert users[-1]["allowlisted"]
