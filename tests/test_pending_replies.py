"""Offline coverage of durable deferred assistant replies and dashboard controls."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import httpx
import openai
import pytest
from fastapi.testclient import TestClient
from openai.types.chat import ChatCompletionChunk
from test_feishu import Messenger, PatchingMessenger
from test_onebot import GROUP, USER, message

from xclaw.agent.loop import AgentStop
from xclaw.agent.rag import GroundedAnswer
from xclaw.channels import onebot, qq, recovery
from xclaw.channels.core import AssistantService
from xclaw.channels.feishu import LarkAPIMessenger
from xclaw.channels.feishu_lite import FeishuHTTPMessenger
from xclaw.channels.recovery import (
    DeferredReplyExpired,
    RecoveryWorker,
    is_recoverable_llm_error,
    summarize_recovery_error,
)
from xclaw.config import Settings
from xclaw.llm.router import ModelRouter
from xclaw.observability.actions import ActionAuditLog
from xclaw.observability.app import create_dashboard_app
from xclaw.observability.controls import (
    BotControlsPolicy,
    GroupUserRule,
    PrivateUserRule,
    load_bot_controls,
    save_bot_controls,
)
from xclaw.storage.db import PENDING_REPLY_STATUSES, Database
from xclaw.tools.registry import ToolError


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", vault_dir=tmp_path / "vault",
        feishu_reply_prefix="", dashboard_token=uuid4().hex, dashboard_enable_actions=True,
        onebot_mode="casual", onebot_allowed_groups="", onebot_allowed_users="",
        qq_progress_notice_seconds=0,
    )
    db = Database(settings.db_path)
    db.init_schema()
    return db, settings


def enqueue(
    db, key, *, channel="feishu", chat_id="oc_test", sender="ou_a",
    created=None, due=None, expires=None, **details,
):
    now = created or datetime.now(UTC)
    return db.enqueue_pending_reply(
        channel=channel, chat_id=chat_id, message_id=f"event-{key}", sender_open_id=sender,
        question_text=details.pop("question_text", f"问题 {key}"), created_at=now.isoformat(),
        next_retry_at=(due or now).isoformat(),
        expires_at=(expires or now + timedelta(hours=3)).isoformat(), **details,
    )


def current_status(db, record):
    return db.get_pending_reply(record["id"])["status"]


def test_schema_upgrade_idempotency_and_legacy_read(workspace):
    db, _ = workspace
    with db.connect() as conn:
        conn.execute("DROP TABLE pending_replies")
    readonly = Database(db.db_path, read_only=True)
    assert readonly.list_pending_replies() == []
    assert readonly.count_pending_replies_by_status() == dict.fromkeys(PENDING_REPLY_STATUSES, 0)
    assert readonly.get_pending_reply(1) is None
    db.init_schema()
    first = enqueue(db, 1, reply_meta={"example": "reusable"})
    db.init_schema()
    assert enqueue(db, 1, question_text="duplicate") == first
    assert json.loads(first["reply_meta_json"]) == {"example": "reusable"}
    with db.connect() as conn:
        indexes = {row["name"] for row in conn.execute("PRAGMA index_list(pending_replies)")}
    assert {"idx_pending_replies_due", "idx_pending_replies_chat"} <= indexes


def test_enqueue_caps_and_filtering(workspace):
    db, _ = workspace
    first, second, third, fourth = [enqueue(db, index) for index in range(4)]
    assert current_status(db, first) == "superseded"
    assert db.list_pending_replies(status="pending") == [fourth, third, second]
    assert current_status(db, enqueue(db, 0)) == "superseded"
    assert db.count_pending_replies_by_status()["pending"] == 3
    for index in range(50):
        enqueue(db, f"qq-{index}", channel="qq", chat_id=f"qq:c2c:fixture-{index}")
    assert db.count_pending_replies_by_status() == {
        **dict.fromkeys(PENDING_REPLY_STATUSES, 0), "pending": 50, "superseded": 4,
    }
    assert [
        row["message_id"] for row in db.list_pending_replies(channel="qq", limit=2)
    ] == ["event-qq-49", "event-qq-48"]


def test_concurrent_dedupe_and_claim(workspace):
    db, _ = workspace
    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(lambda _: enqueue(db, "same"), range(8)))
        assert len({record["id"] for record in records}) == 1
        now = datetime.now(UTC).isoformat()
        claims = list(pool.map(lambda _: db.claim_next_due_pending_reply(now=now), range(8)))
    assert [claim["id"] for claim in claims if claim is not None] == [records[0]["id"]]


def test_db_transitions_and_stale_processing_recovery(workspace):
    db, _ = workspace
    now = datetime(2050, 5, 1, tzinfo=UTC)
    previous = now - timedelta(minutes=1)
    expired = enqueue(db, "old", created=previous, expires=now)
    active = enqueue(db, "active", created=previous)
    other = enqueue(db, "other", channel="qq", chat_id="qq:c2c:member", created=previous)
    assert db.claim_next_due_pending_reply(now=now.isoformat(), channels=[]) is None
    assert current_status(db, expired) == "expired"
    assert db.claim_next_due_pending_reply(now=now.isoformat(), channels=["feishu"])["id"] == (
        active["id"]
    )
    assert db.cancel_pending_reply(active["id"])[0] == "conflict"
    assert db.recover_stale_processing_replies(
        stale_before=now.isoformat(), now=now.isoformat(),
    ) == 0
    later = now + timedelta(seconds=1)
    assert db.recover_stale_processing_replies(
        stale_before=later.isoformat(), now=later.isoformat(),
    ) == 1
    assert db.get_pending_reply(active["id"])["next_retry_at"] == later.isoformat()
    assert db.claim_next_due_pending_reply(now=later.isoformat())["id"] == active["id"]
    assert db.mark_pending_reply_status(active["id"], "failed", error_type="ValueError")
    assert db.cancel_pending_reply(active["id"])[0] == "ok"
    assert db.cancel_pending_reply(expired["id"])[0] == "conflict"
    renewal = now + timedelta(hours=1)
    assert db.retry_pending_reply(
        active["id"], now=now.isoformat(), expires_at=renewal.isoformat(),
    )[0] == "conflict"
    result, record = db.retry_pending_reply(
        expired["id"], now=now.isoformat(), expires_at=renewal.isoformat(),
    )
    assert (result, record["status"], record["next_retry_at"], record["expires_at"]) == (
        "ok", "pending", now.isoformat(), renewal.isoformat(),
    )
    assert db.claim_next_due_pending_reply(now=now.isoformat())["id"] == expired["id"]
    assert db.mark_pending_reply_delivered(expired["id"], delivered_at=now.isoformat())
    assert db.mark_pending_reply_delivered(expired["id"], delivered_at=now.isoformat()) is False
    assert db.cancel_pending_reply(other["id"])[0] == "ok"
    assert db.cancel_pending_reply(99999) == ("not_found", None)


def provider_error(status):
    request = httpx.Request("POST", "https://provider.invalid/v1")
    response = httpx.Response(status, request=request)
    return openai.APIStatusError("provider details", response=response, body=None)


@pytest.mark.parametrize("status", [404, 408, 429, 500, 502, 503, 504])
def test_recoverable_provider_status(status):
    assert is_recoverable_llm_error(provider_error(status))
    assert str(status) in summarize_recovery_error(provider_error(status))[1]


@pytest.mark.parametrize("status", [400, 401, 403, 422, 501])
def test_permanent_provider_status(status):
    assert not is_recoverable_llm_error(provider_error(status))


@pytest.mark.parametrize(("error", "recoverable"), [
    (openai.APIConnectionError(request=httpx.Request("GET", "https://provider.invalid")), True),
    (openai.APITimeoutError(httpx.Request("GET", "https://provider.invalid")), True),
    (httpx.ConnectError("test"), True),
    (TimeoutError("test"), True),
    (ConnectionError("test"), True),
    (AgentStop("Model TIMED OUT"), True),
    (AgentStop("timeout"), True),
    (AgentStop("ended with length"), False),
    (ToolError("tool failed"), False),
    (PermissionError(), False),
    (ValueError(), False),
])
def test_recovery_error_classification(error, recoverable):
    assert is_recoverable_llm_error(error) is recoverable


def test_error_summary_omits_provider_body_and_stack():
    marker = uuid4().hex
    error = TimeoutError(f"{marker}\nTraceback ignored\n" + "data" * 1000)
    assert summarize_recovery_error(error) == ("TimeoutError", "模型请求超时。")
    assert marker not in summarize_recovery_error(RuntimeError(marker))[1]


@pytest.mark.parametrize(("tool", "expected"), [
    ("remember_fact", False), ("search_knowledge", True), ("get_bot_help", True),
    ("unknown_tool", False),
])
async def test_agent_defers_without_side_effects(workspace, monkeypatch, tool, expected):
    db, settings = workspace
    messenger = Messenger()
    notify = Mock()
    service = AssistantService(
        db, settings, messenger, on_pending_enqueued=notify,
        reply_meta_provider=lambda *args: {"sender_name": "测试用户"},
    )

    async def turn(*args, on_tool, **kwargs):
        on_tool(tool, "running")
        raise provider_error(503)

    monkeypatch.setattr(service, "_run_agent", turn)
    await service.handle_text_message(
        chat_id="oc_test", message_id="original", sender_open_id="ou_a", text="原始问题",
    )
    queued = db.list_pending_replies()
    assert bool(queued) == expected
    assert notify.call_count == int(expected)
    if expected:
        [record] = queued
        assert (record["sender_name"], record["question_text"], record["kind"]) == (
            "测试用户", "原始问题", "agent",
        )
        assert f"（#{record['id']}）" in messenger.texts[-1][1]


async def test_thinking_card_and_disabled_policy(workspace, monkeypatch):
    db, settings = workspace
    messenger = PatchingMessenger()
    service = AssistantService(db, settings, messenger)
    monkeypatch.setattr(service, "_run_agent", AsyncMock(side_effect=AgentStop("Timed out")))
    await service.handle_text_message(chat_id="oc_test", message_id="card", text="问题")
    assert "自动补发回答" in messenger.patches[-1][1]["elements"][0]["content"]
    assert not messenger.texts

    save_bot_controls(db, BotControlsPolicy(auto_retry_enabled=False))
    await service.handle_text_message(chat_id="oc_test", message_id="disabled", text="问题")
    assert "模型响应超时" in messenger.patches[-1][1]["elements"][0]["content"]
    assert len(db.list_pending_replies()) == 1


def grounded_answer():
    return GroundedAnswer("问题", "基于知识库的回答", [], [], None, [], [], 1)


async def test_rag_failure_is_deferred_and_later_success_supersedes(workspace, monkeypatch):
    db, settings = workspace
    messenger = Messenger()
    service = AssistantService(db, settings, messenger)
    run_rag = AsyncMock(side_effect=[TimeoutError(), grounded_answer()])
    monkeypatch.setattr(service, "_run_rag_answer", run_rag)
    await service.handle_text_message(chat_id="oc_test", message_id="rag", text="/ask 问题")
    [record] = db.list_pending_replies()
    assert (record["kind"], record["question_text"]) == ("rag", "问题")
    assert "/cancel_retry" in messenger.texts[-1][1]
    await service.handle_text_message(chat_id="oc_test", message_id="rag2", text="/ask 新问题")
    assert current_status(db, record) == "superseded"
    assert messenger.replies[-1][0] == "rag2"


async def test_success_clear_and_cancel_are_scoped_to_intended_users(workspace, monkeypatch):
    db, settings = workspace
    messenger = Messenger()
    service = AssistantService(db, settings, messenger)
    agent = AsyncMock(return_value="ok")
    monkeypatch.setattr(service, "_run_agent", agent)
    save_bot_controls(db, BotControlsPolicy(chat_rate_limit_per_hour=1))
    mine = enqueue(db, "mine")
    other = enqueue(db, "other", sender="ou_b")
    unrelated = enqueue(db, "unrelated", chat_id="oc_other")
    await service.handle_text_message(
        chat_id="oc_test", message_id="success", sender_open_id="ou_a", text="新问题",
    )
    assert current_status(db, mine) == "superseded"
    assert current_status(db, other) == "pending"
    assert db.list_recent_chat_messages("oc_test")[-1]["content"] == "ok"
    for index, command in enumerate(("/cancel_retry", "取消补答")):
        pending = enqueue(db, f"cancel-{index}")
        await service.handle_text_message(
            chat_id="oc_test", message_id=f"cancel-{index}", sender_open_id="ou_a", text=command,
        )
        assert current_status(db, pending) == "cancelled"
        assert "已取消 1 条" in messenger.texts[-1][1]
    await service.handle_text_message(
        chat_id="oc_test", message_id="clear", sender_open_id="ou_a", text="/clear",
    )
    assert agent.await_count == 1
    assert current_status(db, other) == "superseded"
    assert current_status(db, unrelated) == "pending"
    assert db.list_recent_chat_messages("oc_test") == []


async def test_worker_canary_backoff_moves_only_the_due_batch(workspace, monkeypatch):
    db, _ = workspace
    now = datetime(2050, 1, 2, tzinfo=UTC)
    monkeypatch.setattr(recovery, "utc_now", lambda: now)
    first = enqueue(db, 0, created=now)
    second = enqueue(db, 1, chat_id="oc_other", created=now)
    future = enqueue(db, 2, created=now, due=now + timedelta(hours=1))
    ignored = enqueue(db, 3, channel="qq", chat_id="qq:c2c:member", created=now)
    probe = AsyncMock(return_value="transient_error")
    worker = RecoveryWorker(db, {"feishu": probe}, drain_gap=0)
    for attempt, delay in enumerate((30, 60, 120, 240, 300, 300), start=1):
        await worker.tick()
        next_run = now + timedelta(seconds=delay)
        assert probe.await_count == attempt
        assert probe.await_args.args[0]["id"] == first["id"]
        first_row, second_row = [db.get_pending_reply(x["id"]) for x in (first, second)]
        assert first_row["next_retry_at"] == second_row["next_retry_at"] == next_run.isoformat()
        assert (first_row["attempt_count"], second_row["attempt_count"]) == (attempt, 0)
        assert db.get_pending_reply(future["id"]) == future
        assert db.get_pending_reply(ignored["id"]) == ignored
        now = next_run


async def test_worker_resumes_stale_claims_and_serially_delivers(workspace, monkeypatch):
    db, settings = workspace
    messenger = Messenger()
    order = []
    done = asyncio.Event()
    first = enqueue(db, "first")
    second = enqueue(db, "second", kind="rag")
    db.claim_next_due_pending_reply(now=datetime.now(UTC).isoformat())
    service = AssistantService(db, settings, messenger)

    async def agent(chat_id, question, **kwargs):
        order.append("agent")
        await asyncio.sleep(0)
        return f"回答 {question}"

    async def rag(question):
        assert order == ["agent"]
        assert current_status(db, first) == "delivered"
        order.append("rag")
        return grounded_answer()

    async def processor(record):
        result = await service.process_pending_reply(record)
        if record["id"] == second["id"]:
            done.set()
        return result

    monkeypatch.setattr(service, "_run_agent", agent)
    monkeypatch.setattr(service, "_run_rag_answer", rag)
    worker = RecoveryWorker(db, {"feishu": processor}, drain_gap=0)
    task = asyncio.create_task(worker.run_forever())
    try:
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert current_status(db, second) == "delivered"
    assert order == ["agent", "rag"]
    assert [row["content"] for row in db.list_recent_chat_messages("oc_test")] == [
        "问题 first", "回答 问题 first", "问题 second", "基于知识库的回答",
    ]
    for original, (_, card) in zip((first, second), messenger.replies, strict=True):
        assert "【服务已恢复 · 自动补答】" in card["elements"][0]["content"]
        assert original["question_text"] in card["elements"][0]["content"]


async def test_worker_disabled_only_expires_and_leaves_other_records(workspace):
    db, _ = workspace
    save_bot_controls(db, BotControlsPolicy(auto_retry_enabled=False))
    now = datetime.now(UTC)
    expired = enqueue(db, "expired", created=now - timedelta(minutes=1), expires=now)
    active = enqueue(db, "active")
    processor = AsyncMock()
    await RecoveryWorker(db, {"feishu": processor}, drain_gap=0).tick()
    assert current_status(db, expired) == "expired"
    assert current_status(db, active) == "pending"
    processor.assert_not_awaited()


@pytest.mark.parametrize("streamed", [False, True])
async def test_model_success_listener_immediately_wakes_worker(workspace, monkeypatch, streamed):
    db, settings = workspace
    idle = asyncio.Event()
    processed = asyncio.Event()
    listeners = []
    router = ModelRouter(settings, db)
    stream = MagicMock()
    stream.__aenter__.return_value = stream
    stream.__aiter__.return_value = [
        ChatCompletionChunk(
            id="response", object="chat.completion.chunk", created=0, model="test-model",
            choices=[{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
        )
    ]
    create = AsyncMock(return_value=stream if streamed else SimpleNamespace(
        model="test-model", usage=None,
    ))
    monkeypatch.setattr(router, "_client", AsyncMock(return_value=SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
    )))

    async def processor(record):
        db.mark_pending_reply_delivered(record["id"], delivered_at=datetime.now(UTC).isoformat())
        processed.set()
        return "delivered"

    worker = RecoveryWorker(db, {"feishu": processor}, poll_interval=3600, drain_gap=0)
    original_tick = worker.tick

    async def tick():
        await original_tick()
        idle.set()

    monkeypatch.setattr(worker, "tick", tick)
    router.add_success_listener(Mock(side_effect=RuntimeError("callback failed")))
    router.add_success_listener(lambda: listeners.append("called"))
    router.add_success_listener(worker.notify_recovered)
    task = asyncio.create_task(worker.run_forever())
    try:
        await asyncio.wait_for(idle.wait(), timeout=2)
        enqueue(db, "manual")
        assert not processed.is_set()
        if streamed:
            async with router.stream([]) as chunks:
                assert len([chunk async for chunk in chunks]) == 1
        else:
            await router.complete([])
        await asyncio.wait_for(processed.wait(), timeout=2)
        assert listeners == ["called"]
        create.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            if streamed:
                async with router.stream([]):
                    pass
            else:
                await router.complete([])
        assert listeners == ["called"]
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("transport", [LarkAPIMessenger, FeishuHTTPMessenger])
@pytest.mark.parametrize("reject_reply", [False, True])
def test_feishu_delivery_quotes_original_or_sends_to_chat(transport, reject_reply):
    messenger = transport.__new__(transport)
    messenger.reply_card = Mock(
        side_effect=RuntimeError("message unavailable") if reject_reply else None,
    )
    messenger.send_card = Mock()
    card = {"elements": [{"tag": "markdown", "content": "自动补答"}]}
    messenger.deliver_deferred_card("oc_test", "om_original", card)
    messenger.reply_card.assert_called_once_with("om_original", card)
    if reject_reply:
        messenger.send_card.assert_called_once_with("oc_test", card)
    else:
        messenger.send_card.assert_not_called()


@pytest.mark.parametrize(("target_type", "mode", "reject_quote"), [
    ("group", "casual", False), ("group", "full", True), ("private", "full", False),
])
async def test_onebot_restart_delivery_uses_persisted_target_and_current_mode(
    workspace, monkeypatch, target_type, mode, reject_quote,
):
    db, settings = workspace
    actions = Mock()
    old = onebot.OneBotAPIMessenger(actions, db)
    target_id = GROUP if target_type == "group" else USER
    chat_id = f"onebot:{target_type}:{target_id}"
    old.register_incoming(
        "original", target_type=target_type, target_id=target_id, qq_msg_id=111,
        sender_id=str(USER), sender_name="测试用户",
    )
    meta = old.get_reply_meta("original")
    assert meta == {
        "target_type": target_type, "target_id": target_id, "qq_msg_id": 111,
        "sender_id": str(USER), "sender_name": "测试用户",
    }
    record = enqueue(
        db, "original", channel="onebot", chat_id=chat_id, sender=str(USER),
        reply_meta=meta, sender_name=meta["sender_name"],
    )
    restart_db = Database(db.db_path)
    messenger = onebot.OneBotAPIMessenger(actions, restart_db)
    assert messenger.get_reply_meta(record["message_id"]) == {}
    service = onebot.OneBotService(restart_db, settings, messenger, plugins=())
    save_bot_controls(restart_db, BotControlsPolicy(onebot_mode_override=mode))
    if reject_quote:
        actions.call.side_effect = [onebot.OneBotActionError("expired quote"), None]

    async def run_agent(*args, **kwargs):
        assert service._service._behavior.enable_knowledge_tools == (mode == "full")
        assert service._service._current_policy().onebot_mode_override == mode
        return "重启后回答"

    monkeypatch.setattr(service._service, "_run_agent", run_agent)
    await RecoveryWorker(restart_db, {"onebot": service.process_pending_reply}, drain_gap=0).tick()
    assert current_status(db, record) == "delivered"
    actions_sent = [call.args for call in actions.call.call_args_list]
    action, params = actions_sent[0]
    assert action == f"send_{target_type}_msg"
    assert params["group_id" if target_type == "group" else "user_id"] == target_id
    if target_type == "group":
        assert params["message"][:2] == [
            {"type": "reply", "data": {"id": "111"}},
            {"type": "at", "data": {"qq": str(USER)}},
        ]
    else:
        assert [segment["type"] for segment in params["message"]] == ["text"]
    assert "重启后回答" in params["message"][-1]["data"]["text"]
    assert len(actions_sent) == (2 if reject_quote else 1)
    if reject_quote:
        assert actions_sent[1][1]["message"] == params["message"][1:]


async def test_onebot_group_and_private_cancel_bypass_chat_model(workspace):
    db, settings = workspace
    actions = Mock()
    service = onebot.OneBotService(db, settings, onebot.OneBotAPIMessenger(actions, db), plugins=())
    save_bot_controls(db, BotControlsPolicy(chat_rate_limit_per_hour=1))
    for index, (group, command) in enumerate(((GROUP, "/cancel_retry"), (None, "取消补答"))):
        chat_id = f"onebot:group:{group}" if group else f"onebot:private:{USER}"
        # Exhaust chat rate limit to verify /cancel_retry still works without hitting LLM or quota.
        key = service._service._quota_key(chat_id, str(USER), group_override=False)
        service._service._chat_quota.allow_and_count(key, 1)
        record = enqueue(db, index, channel="onebot", chat_id=chat_id, sender=str(USER))
        assert await service.handle_event(message(21 + index, command, group=group))
        assert current_status(db, record) == "cancelled"
        assert "已取消 1 条" in actions.call.call_args.args[1]["message"][-1]["data"]["text"]


@pytest.mark.parametrize(("age", "has_context", "proactive", "expected"), [
    (60, True, False, "passive"),
    (271, True, False, "expired"),
    (301, True, False, "expired"),
    (301, True, True, "proactive"),
    (60, False, False, "expired"),
    (60, False, True, "proactive"),
])
async def test_qq_deferred_delivery_respects_passive_window(
    workspace, monkeypatch, age, has_context, proactive, expected,
):
    db, settings = workspace
    save_bot_controls(db, BotControlsPolicy(auto_retry_allow_qq_proactive=proactive))
    sent = []

    def post(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "outgoing"})

    with httpx.Client(transport=httpx.MockTransport(post)) as client:
        messenger = qq.QQAPIMessenger(Mock(get_token=Mock(return_value="stub")), client, client)
        chat_id, sender = "qq:c2c:fixture-member", "fixture-member"
        record = enqueue(
            db, "qq", channel="qq", chat_id=chat_id, sender=sender,
            created=datetime.now(UTC) - timedelta(seconds=age),
        )
        message_id = record["message_id"]
        if has_context:
            messenger.register_incoming(
                message_id, chat_id=chat_id, target_type="c2c", target_openid=sender,
                qq_msg_id="original-id", sender_openid=sender,
            )
            messenger._replies[message_id].received_at -= age
            assert messenger.get_reply_meta(message_id)["qq_msg_id"] == "original-id"
        service = qq.QQBotService(db, settings, messenger)
        agent = AsyncMock(return_value="QQ 补答")
        monkeypatch.setattr(service._service, "_run_agent", agent)
        await RecoveryWorker(db, {"qq": service.process_pending_reply}, drain_gap=0).tick()
        if expected == "expired":
            assert current_status(db, record) == "expired"
            assert not sent
            agent.assert_not_awaited()
            if age >= 300 or not has_context:
                with pytest.raises(DeferredReplyExpired):
                    messenger.deliver_deferred_text(chat_id, message_id, "过期")
        else:
            [payload] = sent
            assert current_status(db, record) == "delivered"
            assert ("msg_id" in payload) == (expected == "passive")
            assert "【服务已恢复 · 自动补答】" in payload["content"]
            assert "QQ 补答" in payload["content"]


@pytest.mark.parametrize(("policy", "admins", "expected"), [
    (BotControlsPolicy(paused_channels=["feishu"]), {"ou_a"}, "cancelled"),
    (BotControlsPolicy(feishu_allowed_chats=["oc_other"]), set(), "cancelled"),
    (BotControlsPolicy(feishu_allowed_chats=["oc_other"]), {"ou_a"}, "delivered"),
    (
        BotControlsPolicy(private_user_rules=[
            PrivateUserRule(channel="feishu", user_id="ou_a", muted=True),
        ]), set(), "cancelled",
    ),
    (
        BotControlsPolicy(controls_apply_to_admins=True, group_user_rules=[
            GroupUserRule(channel="feishu", group_id="oc_test", user_id="ou_a", muted=True),
        ]), {"ou_a"}, "cancelled",
    ),
])
async def test_replay_checks_latest_pause_rules_and_allowlists(
    workspace, monkeypatch, policy, admins, expected,
):
    db, settings = workspace
    record = enqueue(db, "reauthorize")
    service = AssistantService(db, settings, Messenger(), admin_open_ids=frozenset(admins))
    agent = AsyncMock(return_value="answer")
    monkeypatch.setattr(service, "_run_agent", agent)
    save_bot_controls(db, policy)
    await RecoveryWorker(db, {"feishu": service.process_pending_reply}, drain_gap=0).tick()
    assert current_status(db, record) == expected
    assert agent.await_count == (expected == "delivered")


async def test_processing_rechecks_disable_and_never_replays_a_completed_write(
    workspace, monkeypatch,
):
    db, settings = workspace
    service = AssistantService(db, settings, Messenger())
    record = enqueue(db, "claimed")
    claim = db.claim_next_due_pending_reply(now=datetime.now(UTC).isoformat())
    save_bot_controls(db, BotControlsPolicy(auto_retry_enabled=False))
    assert await service.process_pending_reply(claim) == "deferred"
    deferred = db.get_pending_reply(record["id"])
    assert deferred["status"] == "pending"
    assert deferred["attempt_count"] == 0
    assert deferred["next_retry_at"] > record["next_retry_at"]

    save_bot_controls(db, BotControlsPolicy())
    db.retry_pending_reply(
        record["id"], now=datetime.now(UTC).isoformat(), expires_at=record["expires_at"],
    )

    async def run_agent(*args, on_tool, **kwargs):
        on_tool("remember_fact", "running")
        on_tool("remember_fact", "ok")
        raise TimeoutError()

    monkeypatch.setattr(service, "_run_agent", run_agent)
    worker = RecoveryWorker(db, {"feishu": service.process_pending_reply}, drain_gap=0)
    await worker.tick()
    assert current_status(db, record) == "failed"
    assert worker.consecutive_failures == 0


async def test_worker_waits_for_transport_and_limits_batch_size(workspace):
    db, _ = workspace
    connected = False
    for index in range(21):
        enqueue(db, index, channel="onebot", chat_id=f"onebot:group:{index + 1}")

    async def process(record):
        db.mark_pending_reply_delivered(record["id"], delivered_at=datetime.now(UTC).isoformat())
        return "delivered"

    worker = RecoveryWorker(db, drain_gap=0)
    worker.register_processor("onebot", process, ready=lambda: connected)
    await worker.tick()
    assert db.count_pending_replies_by_status()["pending"] == 21
    connected = True
    await worker.tick()
    assert db.count_pending_replies_by_status()["delivered"] == 20
    await worker.tick()
    assert db.count_pending_replies_by_status()["delivered"] == 21


@pytest.mark.parametrize("delivery_fails", [False, True])
async def test_shutdown_finishes_in_flight_delivery_without_replaying(
    workspace, monkeypatch, delivery_fails,
):
    db, settings = workspace
    record = enqueue(db, "in-flight")
    service = AssistantService(db, settings, Messenger())
    monkeypatch.setattr(service, "_run_agent", AsyncMock(return_value="answer"))
    loop = asyncio.get_running_loop()
    sending = asyncio.Event()
    release = Event()

    def deliver(*args):
        loop.call_soon_threadsafe(sending.set)
        assert release.wait(timeout=3)
        if delivery_fails:
            raise RuntimeError("transport unavailable")

    monkeypatch.setattr(service, "_deliver_deferred_reply", deliver)
    worker = RecoveryWorker(db, {"feishu": service.process_pending_reply}, drain_gap=0)
    task = asyncio.create_task(worker.run_forever())
    try:
        await asyncio.wait_for(sending.wait(), timeout=2)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert current_status(db, record) == ("failed" if delivery_fails else "delivered")
    history = db.list_recent_chat_messages("oc_test")
    assert len(history) == (0 if delivery_fails else 2)


def test_dashboard_pending_reply_api_auth_filters_status_and_audit(workspace):
    db, settings = workspace
    now = datetime.now(UTC)
    expired = enqueue(
        db, "expired", channel="onebot", chat_id=f"onebot:group:{GROUP}", sender=str(USER),
        sender_name="测试用户", kind="rag", error_type="NotFoundError",
        error_summary="模型服务返回 HTTP 404。", question_text="  多行\n" + "问题" * 80,
        created=now - timedelta(minutes=10), expires=now,
    )
    pending = enqueue(db, "pending")
    db.expire_pending_replies(now=now.isoformat())
    headers = {"Authorization": f"Bearer {settings.dashboard_token}"}
    url = "/api/pending-replies"
    retry = f"{url}/{expired['id']}/retry"
    cancel = f"{url}/{pending['id']}/cancel"
    with TestClient(create_dashboard_app(settings, db, start_alert_monitor=False)) as client:
        assert client.get(url).status_code == 401
        assert client.post(retry).status_code == 401
        assert client.post(cancel).status_code == 401
        assert client.get(f"{url}?status=invalid", headers=headers).status_code == 422
        response = client.get(f"{url}?status=expired&channel=onebot&limit=1", headers=headers)
        assert response.status_code == 200
        payload = response.json()
        assert payload["available"] and payload["disabled_reason"] is None
        assert payload["counts"] == {
            **dict.fromkeys(PENDING_REPLY_STATUSES, 0), "expired": 1, "pending": 1,
        }
        [item] = payload["items"]
        assert item["channel_label"] == "QQ 小号 (OneBot)"
        assert item["kind"] == "rag" and item["sender_name"] == "测试用户"
        assert item["question_preview"].startswith("多行 问题")
        assert len(item["question_preview"]) <= 120
        assert item["question_text"] == expired["question_text"]
        assert "reply_meta_json" not in item
        for action in ("retry", "cancel"):
            assert client.post(f"{url}/99999/{action}", headers=headers).status_code == 404
        control = client.put("/api/bot-controls", headers=headers, json={
            "auto_retry_enabled": False, "auto_retry_ttl_minutes": 45,
            "auto_retry_allow_qq_proactive": True,
        })
        assert control.status_code == 200
        retry_response = client.post(retry, headers=headers)
        assert retry_response.status_code == 200
        assert retry_response.json()["summary"] == f"已将待补答 #{expired['id']} 排入立即重试。"
        item = retry_response.json()["item"]
        assert item["status"] == "pending"
        assert datetime.fromisoformat(item["expires_at"]) - datetime.fromisoformat(
            item["next_retry_at"]
        ) == timedelta(minutes=45)
        response = client.post(cancel, headers=headers)
        assert response.status_code == 200
        assert response.json()["summary"] == f"已取消待补答 #{pending['id']}。"
        assert response.json()["item"]["status"] == "cancelled"
        assert client.post(cancel, headers=headers).status_code == 409
        assert client.post(f"{url}/{pending['id']}/retry", headers=headers).status_code == 409
    policy = load_bot_controls(db)
    assert not policy.auto_retry_enabled
    assert policy.auto_retry_ttl_minutes == 45 and policy.auto_retry_allow_qq_proactive
    audit = ActionAuditLog(settings.data_dir)
    entries = {row["action_id"]: row for row in audit.read_recent_audit()}
    assert entries["retry_pending_reply"]["label"] == "立即重试待补答问题"
    assert entries["cancel_pending_reply"]["label"] == "取消待补答问题"
    details = entries["update_bot_controls"]["details"]
    assert details["auto_retry_enabled"] is False
    assert details["auto_retry_ttl_minutes"] == 45
    assert details["auto_retry_allow_qq_proactive"] is True


def test_dashboard_legacy_defaults_and_read_only_capability(workspace):
    db, settings = workspace
    settings.dashboard_enable_actions = False
    with db.connect() as conn:
        conn.execute("DROP TABLE pending_replies")
    headers = {"Authorization": f"Bearer {settings.dashboard_token}"}
    with TestClient(create_dashboard_app(settings, db, start_alert_monitor=False)) as client:
        payload = client.get("/api/pending-replies", headers=headers).json()
        assert payload["available"] is False and payload["disabled_reason"]
        assert payload["items"] == []
        assert payload["counts"] == dict.fromkeys(PENDING_REPLY_STATUSES, 0)
        assert client.post("/api/pending-replies/1/retry", headers=headers).status_code == 403
        controls = client.get("/api/bot-controls", headers=headers).json()["controls"]
        assert controls["auto_retry_enabled"] and controls["auto_retry_ttl_minutes"] == 180
        assert controls["auto_retry_allow_qq_proactive"] is False


def test_dashboard_rolls_back_change_when_audit_cannot_be_written(workspace, monkeypatch):
    db, settings = workspace
    record = enqueue(db, "audit")
    monkeypatch.setattr(ActionAuditLog, "append", Mock(side_effect=OSError("audit unavailable")))
    headers = {"Authorization": f"Bearer {settings.dashboard_token}"}
    app = create_dashboard_app(settings, db, start_alert_monitor=False)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(f"/api/pending-replies/{record['id']}/cancel", headers=headers)
        assert response.status_code == 500
    assert current_status(db, record) == "pending"


async def test_notify_recovered_expedites_backed_off_pending_replies(workspace):
    db, _ = workspace
    now = datetime.now(UTC)
    future = now + timedelta(minutes=5)
    record = enqueue(
        db, "backed-off", created=now - timedelta(seconds=60), due=future,
        expires=now + timedelta(hours=2),
    )
    delivered = []

    async def process(item):
        delivered.append(item["id"])
        db.mark_pending_reply_delivered(item["id"], delivered_at=datetime.now(UTC).isoformat())
        return "delivered"

    worker = RecoveryWorker(db, {"feishu": process}, drain_gap=0)
    await worker.tick()
    assert delivered == []
    worker.notify_recovered()
    await worker.tick()
    assert delivered == [record["id"]]
    assert current_status(db, record) == "delivered"


async def test_cancel_retry_respects_muted_user_and_paused_channel(workspace):
    db, settings = workspace
    record = enqueue(db, "cancel-muted", chat_id="oc_test", sender="u_muted")
    messenger = Messenger()
    service = AssistantService(db, settings, messenger, admin_open_ids={"u_admin"})
    save_bot_controls(db, BotControlsPolicy(
        group_user_rules=[GroupUserRule(
            channel="feishu", group_id="oc_test", user_id="u_muted", muted=True,
        )],
    ))
    handled = await service.handle_text_message(
        chat_id="oc_test", message_id="m_cancel_muted", text="/cancel_retry",
        sender_open_id="u_muted",
    )
    assert handled is False
    assert messenger.replies == []
    assert current_status(db, record) == "pending"
    save_bot_controls(db, BotControlsPolicy(paused_channels=["feishu"]))
    handled_paused = await service.handle_text_message(
        chat_id="oc_test", message_id="m_cancel_paused", text="/cancel_retry",
        sender_open_id="u_muted",
    )
    assert handled_paused is False
    assert messenger.replies == []
    assert current_status(db, record) == "pending"
