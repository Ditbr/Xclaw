"""Offline coverage for shared assistant hooks and the multi-channel runner."""

import asyncio
import json
import signal
import sys
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from threading import current_thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError
from test_agent import ScriptedRouter, call_chunks, choice
from test_feishu import ImageEditingMessenger, Messenger

from xclaw.channels import (
    AssistantService,
    BaseChannelPlugin,
    ChannelMessenger,
    core,
    feishu,
    runner,
)
from xclaw.channels.qq import QQBotService
from xclaw.config import Settings
from xclaw.llm import router as llm_router
from xclaw.llm.image_gen import GeneratedImage
from xclaw.observability.controls import (
    BotControlsPolicy,
    GroupUserRule,
    PrivateUserRule,
    save_bot_controls,
)
from xclaw.observability.runtime import BotRuntimeReporter
from xclaw.pipeline.export import LATEST_IMAGE_PREFIX
from xclaw.pipeline.heartbeat import Heartbeat
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault
from xclaw.tools import media
from xclaw.tools.registry import ToolRegistry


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


async def test_watch_commands_and_agent_store_the_actual_sender(workspace, settings):
    db, _ = workspace
    args = {
        "kind": "watch", "title": "Release notes", "query_or_message": "Find new releases",
        "schedule_kind": "daily", "schedule_value": "09:00",
    }
    router = ScriptedRouter([
        call_chunks("create_watch_job", json.dumps(args), "job"),
        [choice({"content": "已创建任务。"}, "stop")],
    ])
    service = AssistantService(db, settings, Messenger(), router=router)
    chat_id = "oc_shared_group"
    turns = (
        ("/remind 09:00 检查邮件", "ou_reminder"),
        ("/watch mon 09:00 关注项目更新", "ou_watch"),
        ("每天查找新版本", "ou_agent"),
        ("/remind 10:00 休息一下", ""),
    )
    for index, (message, sender) in enumerate(turns):
        assert await service.handle_text_message(
            chat_id=chat_id, message_id=str(index), sender_open_id=sender, text=message,
        )
    assert [(job["kind"], job["created_by"]) for job in db.list_watch_jobs(chat_id)] == [
        ("reminder", "ou_reminder"), ("watch", "ou_watch"), ("watch", "ou_agent"),
        ("reminder", None),
    ]


@pytest.mark.parametrize(("chat_id", "channel", "group_id", "toggle"), [
    ("onebot:group:12345", "onebot", "12345", "qq_group_help_enabled"),
    ("qq:group:team", "qq", "team", "qq_group_help_enabled"),
    ("onebot:private:10001", "onebot", None, "qq_private_help_enabled"),
    ("qq:private:10001", "qq", None, "qq_private_help_enabled"),
    ("qq:c2c:10001", "qq", None, "qq_private_help_enabled"),
])
@pytest.mark.parametrize(("enabled", "allow_help", "sender", "allowed"), [
    (False, None, "10001", False),
    (False, True, "10001", True),
    (True, False, "10001", False),
    (False, False, "10002", True),
])
async def test_help_policy_gates_commands_and_natural_help(
    workspace, settings, chat_id, channel, group_id, toggle, enabled, allow_help, sender, allowed,
):
    db, _ = workspace
    rule = (
        GroupUserRule(channel=channel, group_id=group_id, user_id=sender, allow_help=allow_help)
        if group_id else PrivateUserRule(channel=channel, user_id=sender, allow_help=allow_help)
    )
    policy = BotControlsPolicy.model_validate({
        toggle: enabled,
        "group_user_rules" if group_id else "private_user_rules": [rule],
    })
    save_bot_controls(db, policy)
    messenger = Messenger()
    router = ScriptedRouter([
        call_chunks("get_bot_help", "{}", "help"),
        [choice({"content": "回答帮助请求。"}, "stop")],
    ])
    service = AssistantService(
        db, settings, messenger, router=router, admin_open_ids=frozenset({"10002"}),
    )
    assert service.is_help_allowed(chat_id, sender) is allowed
    assert service.is_help_allowed(chat_id, sender, policy) is allowed
    for index, body in enumerate(("/help", "/unknown", "你有哪些命令")):
        assert await service.handle_text_message(
            chat_id=chat_id, message_id=str(index), text=body, sender_open_id=sender,
        )
    if allowed:
        assert messenger.replies[0][0] == "0"
        assert messenger.texts[0][1] == core._UNKNOWN_COMMAND_REPLY
    else:
        assert all(message_id != "0" for message_id, _ in messenger.replies)
        refusal = (
            core._restricted_message(rule, "/help 查看命令") if allow_help is False
            else "当前会话已关闭 /help 查看命令功能。"
        )
        assert messenger.texts[:2] == [("0", refusal), ("1", "未知命令。")]
    result = json.loads(router.requests[-1][0][-1]["content"])
    assert result["ok"] is allowed
    if allowed:
        assert result["result"] == service.current_help_text()
        assert "/clear" in result["result"]
    else:
        assert result["error"] == refusal
        assert "不要建议使用 /help" in router.requests[0][0][0]["content"]


async def test_natural_clear_only_resets_current_chat(workspace, settings):
    db, _ = workspace
    chat_id, other_chat = "qq:group:team", "qq:c2c:member"
    for chat in (chat_id, other_chat):
        db.append_chat_turn(chat, "previous question", "previous answer")
        db.set_app_setting(f"{LATEST_IMAGE_PREFIX}{chat}", "image-key")
    db.add_user_memory("member", "saved preference")
    router = ScriptedRouter([
        call_chunks("clear_conversation_history", '{"chat_id":"qq:c2c:member"}', "invalid"),
        call_chunks("clear_conversation_history", "{}", "clear"),
        [choice({"content": "已经清空了。"}, "stop")],
        [choice({"content": "新话题。"}, "stop")],
    ])
    service = AssistantService(db, settings, Messenger(), router=router)
    assert await service.handle_text_message(
        chat_id=chat_id, message_id="reset", text="忘掉刚才聊的", sender_open_id="member",
    )
    results = [json.loads(message["content"]) for message in router.requests[2][0]
               if message["role"] == "tool"]
    assert not results[0]["ok"]
    assert results[1]["ok"] and results[1]["result"]["cleared_messages"] == 2
    assert all(message.get("content") not in ("previous question", "previous answer")
               for message in router.requests[2][0])
    assert db.list_recent_chat_messages(chat_id) == []
    assert db.get_app_setting(f"{LATEST_IMAGE_PREFIX}{chat_id}") is None
    assert len(db.list_recent_chat_messages(other_chat)) == 2
    assert db.get_app_setting(f"{LATEST_IMAGE_PREFIX}{other_chat}") == "image-key"
    assert db.list_user_memories("member")[0]["content"] == "saved preference"
    assert await service.handle_text_message(
        chat_id=chat_id, message_id="next", text="新话题", sender_open_id="member",
    )
    assert router.requests[-1][0][1:] == [{"role": "user", "content": "新话题"}]
    assert service.clear_chat_history(chat_id) == 2
    assert service.clear_chat_history(chat_id) == 0


@pytest.mark.parametrize(("chat_id", "channel", "text", "limit", "hours"), [
    ("oc_room", "feishu", "/summary", 40, None),
    ("qq:group:room", "qq", "/summary 60", 60, None),
    ("oc_room", "feishu", "/摘要 1", 5, None),
    ("oc_room", "feishu", "/总结 9999", 150, None),
    ("qq:c2c:member", "qq", "/summary 6h", 150, 6),
    ("oc_room", "feishu", "/summary 12小时", 150, 12),
    ("oc_room", "feishu", "/summary 999小时内", 150, 168),
])
async def test_summary_command_reads_scoped_history_without_storing_the_turn(
    workspace, settings, monkeypatch, chat_id, channel, text, limit, hours,
):
    db, _ = workspace
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr(core, "utc_now", lambda: now)
    older = db.append_chat_message(chat_id, "user", "archived discussion")
    db.append_chat_message(chat_id, "user", "project discussion")
    db.append_chat_message(chat_id, "assistant", "review by Friday")
    db.append_chat_message("other", "user", "another chat")
    with db.connect() as conn:
        conn.execute("UPDATE chat_messages SET created_at = ?", (now.isoformat(),))
        conn.execute(
            "UPDATE chat_messages SET created_at = ? WHERE id = ?",
            ((now - timedelta(days=8)).isoformat(), older),
        )

    lookup = Mock(wraps=db.list_chat_messages_for_summary)
    monkeypatch.setattr(db, "list_chat_messages_for_summary", lookup)
    complete = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="周五前完成审阅。"))],
    ))
    messenger = Messenger()
    service = AssistantService(db, settings, messenger, router=SimpleNamespace(complete=complete))
    assert await service.handle_text_message(chat_id=chat_id, message_id="summary", text=text)
    since = (now - timedelta(hours=hours)).isoformat() if hours is not None else None
    lookup.assert_called_once_with(chat_id, limit=limit, since_iso=since)
    complete.assert_awaited_once()
    (messages,), options = complete.await_args
    assert options["tier"] == "fast"
    assert options["run_id"].startswith(f"summary-{channel}-")
    assert "不编造" in messages[0]["content"]
    transcript = messages[1]["content"]
    assert transcript.index("project discussion") < transcript.index("review by Friday")
    assert ("archived discussion" in transcript) is (hours is None)
    assert "another chat" not in transcript
    assert messenger.texts == [("summary", "周五前完成审阅。")]
    assert len(db.list_recent_chat_messages(chat_id)) == 3


async def test_summary_command_handles_usage_empty_rate_and_intercepts(workspace, settings):
    db, _ = workspace
    complete = AsyncMock()
    messenger = Messenger()
    service = AssistantService(db, settings, messenger, router=SimpleNamespace(complete=complete))
    chat_id = "qq:group:room"

    async def send(message_id, body, sender="member"):
        return await service.handle_text_message(
            chat_id=chat_id, message_id=message_id, text=body, sender_open_id=sender,
        )

    for message_id, arg in enumerate(("0", "-2", "abc", "6h 10", "3.5小时")):
        assert await send(str(message_id), f"/summary {arg}")
        assert messenger.texts[-1][1] == "用法：/summary [条数(5-150) | 小时数(如 6h / 12小时)]"

    save_bot_controls(db, BotControlsPolicy(chat_rate_limit_per_hour=1))
    assert await send("empty", "/summary", sender="another-member")
    assert messenger.texts[-1][1] == "当前会话暂无可总结的最近聊天记录。"
    for command in ("/summary", "/摘要", "/总结"):
        assert await send(f"rate-{command}", command, sender="another-member")
        assert "本小时对话次数已达上限" in messenger.texts[-1][1]

    for index, policy in enumerate((
        BotControlsPolicy(paused_channels=["qq"]),
        BotControlsPolicy(qq_allowed_chats=["qq:group:other"]),
        BotControlsPolicy(group_user_rules=[
            GroupUserRule(channel="qq", group_id="room", user_id="member", muted=True),
        ]),
    )):
        save_bot_controls(db, policy)
        assert not await send(f"blocked-{index}", "/summary")
    complete.assert_not_awaited()
    assert db.list_recent_chat_messages(chat_id) == []


@pytest.mark.parametrize("oversized_latest", [False, True])
async def test_summary_tool_and_command_keep_the_newest_transcript_within_budget(
    workspace, settings, oversized_latest,
):
    db, _ = workspace
    chat_id = "oc_room"
    db.append_chat_message(chat_id, "user", "older " * 2000)
    newest = "新" * (13000 if oversized_latest else 200) + " latest"
    db.append_chat_message(chat_id, "assistant", newest)
    db.append_chat_message("another-room", "user", "another chat")
    complete = AsyncMock(return_value=SimpleNamespace(choices=[]))
    service = AssistantService(
        db, settings, Messenger(), router=SimpleNamespace(complete=complete),
    )
    registry = ToolRegistry()
    service._register_conversation_tools(registry, chat_id, "member", BotControlsPolicy(), Mock())
    for invalid in ({"limit": 4}, {"hours": 169}, {"chat_id": "another-room"}):
        assert not (await registry.call("summarize_recent_chat", invalid))["ok"]
    result = await registry.call("summarize_recent_chat", {"limit": 5, "hours": 168})
    assert result["ok"] and result["result"]["truncated"]
    assert result["result"]["source"] == "local_chat_history"
    assert result["result"]["message_count"] == 1 and result["result"]["hours"] == 168
    [row] = result["result"]["messages"]
    assert set(row) == {"created_at", "role", "content"}
    assert row["role"] == "assistant" and row["content"].endswith(" latest")
    if not oversized_latest:
        assert row["content"] == newest

    assert await service.handle_text_message(chat_id=chat_id, message_id="summary", text="/summary")
    transcript = complete.await_args.args[0][1]["content"]
    assert len(transcript) <= 12000 and transcript.endswith(row["content"])
    assert "older" not in transcript and "another chat" not in transcript
    assert "summarize_recent_chat" in core.READ_ONLY_TOOLS


@pytest.mark.parametrize("outcome", ["provided", "empty", "declined", "failed"])
async def test_summary_history_provider_overrides_local_history_or_falls_back(
    workspace, settings, monkeypatch, caplog, outcome,
):
    db, _ = workspace
    chat_id = "onebot:group:room"
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    monkeypatch.setattr(core, "utc_now", lambda: now)
    local = {"role": "user", "created_at": now.isoformat(), "content": "本地群聊记录"}
    remote = {"role": "user", "created_at": now.isoformat(), "content": "历史" + "新" * 12_000}
    lookup = Mock(return_value=[local])
    monkeypatch.setattr(db, "list_chat_messages_for_summary", lookup)
    provider = AsyncMock(return_value={
        "provided": ([local, remote], "provider_history"), "empty": ([], "provider_history"),
    }.get(outcome))
    if outcome == "failed":
        provider.side_effect = RuntimeError("sensitive transport details")
    service = AssistantService(db, settings, Messenger(), summary_history_provider=provider)

    result = await service._recent_chat_for_summary(chat_id, limit=5, hours=3)
    provider.assert_awaited_once_with(chat_id, 5, 3)
    assert result["hours"] == 3
    if outcome in {"provided", "empty"}:
        lookup.assert_not_called()
        assert result["source"] == "provider_history"
        if outcome == "provided":
            assert result["message_count"] == 1 and result["truncated"]
            [row] = result["messages"]
            assert row["content"].startswith("…新")
            assert len(core._summary_message_prefix(row) + row["content"]) == 12_000
        else:
            assert result["message_count"] == 0 and not result["truncated"]
            assert result["messages"] == []
    else:
        lookup.assert_called_once_with(
            chat_id, limit=5, since_iso=(now - timedelta(hours=3)).isoformat(),
        )
        assert result["source"] == "local_chat_history"
        assert result["messages"] == [local]
    warning = "Chat summary history provider failed (RuntimeError)"
    assert (warning in caplog.text) is (outcome == "failed")
    assert "sensitive transport details" not in caplog.text


async def test_assistant_pause_and_chat_allowlists_apply_to_all_message_entries(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    settings.feishu_admin_open_ids = "admin"
    messenger = ImageEditingMessenger()
    service = AssistantService(db, settings, messenger)
    run = AsyncMock(return_value="done")
    monkeypatch.setattr(service, "_run_agent", run)

    async def text(message_id, chat_id, sender="user", text="hello"):
        return await service.handle_text_message(
            chat_id=chat_id, message_id=message_id, sender_open_id=sender, text=text,
        )

    save_bot_controls(db, BotControlsPolicy(paused_channels=["feishu", "qq"]))
    assert not await text("paused", "oc_feishu")
    assert not await text("member-help", "qq:group:closed", text="/help")
    assert not await service.handle_file_message(
        chat_id="oc_feishu", message_id="file", file_key="key", file_name="file.pdf",
        sender_open_id="user",
    )
    assert not await service.handle_image_message(
        chat_id="oc_feishu", message_id="image", image_key="key", sender_open_id="user",
    )
    assert not messenger.texts and not messenger.replies and not messenger.downloads
    assert await text("admin-chat", "oc_feishu", sender="admin")
    assert messenger.texts[-1][1] == "当前通道已在控制台暂停响应，请在看板恢复后再试。"
    assert await text("admin-status", "oc_feishu", sender="admin", text="/status")
    assert "Xclaw 状态" in messenger.texts[-1][1] and "暂停响应" in messenger.texts[-1][1]
    assert await text("admin-help", "oc_feishu", sender="admin", text="/help")
    assert "暂停响应" in messenger.texts[-1][1]
    assert messenger.replies[-1][0] == "admin-help"
    run.assert_not_awaited()

    save_bot_controls(db, BotControlsPolicy(
        feishu_allowed_chats=["oc_open"], qq_allowed_chats=["qq:group:open"],
    ))
    assert not await text("feishu-denied", "oc_feishu")
    assert not await text("qq-denied", "qq:group:closed")
    assert await text("feishu-allowed", "oc_open")
    assert await text("qq-allowed", "qq:group:open")
    assert await text("admin-bypass", "oc_feishu", sender="admin")
    assert run.await_count == 3
    save_bot_controls(db, BotControlsPolicy(feishu_allowed_chats=[], qq_allowed_chats=[]))
    assert await text("feishu-unrestricted", "oc_feishu")
    assert await text("qq-unrestricted", "qq:group:closed")


async def test_chat_rate_limit_is_shared_across_rooms_and_expires(workspace, settings, monkeypatch):
    db, _ = workspace
    settings.feishu_admin_open_ids = "admin"
    messenger = Messenger()
    service = AssistantService(db, settings, messenger)
    run = AsyncMock(return_value="done")
    monkeypatch.setattr(service, "_run_agent", run)
    now = 100.0
    monkeypatch.setattr(core, "monotonic", lambda: now)

    async def text(message_id, chat_id, sender="user"):
        return await service.handle_text_message(
            chat_id=chat_id, message_id=message_id, sender_open_id=sender, text="hello",
        )

    first, second, qq = "oc_first", "oc_second", "qq:group:example"
    assert await text("before-enabling", first)
    save_bot_controls(db, BotControlsPolicy(chat_rate_limit_per_hour=1))
    assert await text("over-limit", second)
    assert messenger.texts[-1] == (
        "over-limit", "本小时对话次数已达上限（1 次/小时），请稍后再试。",
    )
    assert run.await_count == 1
    assert await text("qq-separate", qq)
    assert await text("other-user", first, "other")
    assert await text("admin-1", first, "admin")
    assert await text("admin-2", second, "admin")
    assert await text("anonymous-1", first, "")
    assert await text("anonymous-2", second, "")
    assert await text("anonymous-blocked", second, "")
    assert run.await_count == 7
    now += 3600
    assert await text("expired", second)
    assert run.await_count == 8


class MediaMessenger(ImageEditingMessenger):
    def __init__(self):
        super().__init__()
        self.files = []

    def reply_file(self, message_id, data, *, filename):
        self.files.append((message_id, data, filename))


async def test_group_user_mute_covers_all_messages_and_updates_live(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    messenger = MediaMessenger()
    service = AssistantService(db, settings, messenger, admin_open_ids=frozenset({"67891"}))
    run = AsyncMock(return_value="done")
    monkeypatch.setattr(service, "_run_agent", run)
    group = "onebot:group:12345"
    user = "67890"

    async def text(message_id, chat_id=group, sender=user, body="hello"):
        return await service.handle_text_message(
            chat_id=chat_id, message_id=message_id, sender_open_id=sender, text=body,
        )

    assert await text("before")
    save_bot_controls(db, BotControlsPolicy(group_user_rules=[
        GroupUserRule(group_id="12345", user_id=sender, muted=True) for sender in (user, "67891")
    ]))
    run.reset_mock()
    messenger.replies.clear()
    assert not await text("muted")
    assert not await text("command", body="/help")
    assert not await service.handle_image_message(
        chat_id=group, message_id="image", sender_open_id=user, image_key="key",
    )
    assert not await service.handle_file_message(
        chat_id=group, message_id="file", sender_open_id=user, file_key="key", file_name="file.pdf",
    )
    assert not messenger.texts and not messenger.replies and not messenger.downloads
    run.assert_not_awaited()
    assert await text("other-group", chat_id="onebot:group:12346")
    assert await text("private", chat_id=f"onebot:private:{user}")
    assert await text("other-user", sender="67892")
    assert await text("admin", sender="67891")
    save_bot_controls(db, BotControlsPolicy())
    assert await text("unmuted")
    assert run.await_count == 5


async def test_group_user_media_override_applies_to_tools_and_edits(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    router = ScriptedRouter([[choice({"content": "done"}, "stop")] for _ in range(4)])
    messenger = MediaMessenger()
    service = AssistantService(
        db, settings, messenger, router=router, admin_open_ids=frozenset({"ou_admin"}),
    )
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edit.png"))
    monkeypatch.setattr(core, "edit_image_bytes", edit)
    chat = "oc_target"

    def rule(sender, allow):
        return GroupUserRule(channel="feishu", group_id=chat, user_id=sender, allow_media=allow)

    async def text(message_id, sender="ou_member", body="draw"):
        assert await service.handle_text_message(
            chat_id=chat, message_id=message_id, sender_open_id=sender, text=body,
        )

    async def image(message_id):
        assert await service.handle_image_message(
            chat_id=chat, message_id=message_id, sender_open_id="ou_member",
            image_key="key", prompt="把背景换成海边",
        )

    save_bot_controls(db, BotControlsPolicy(
        media_admin_only=True, group_user_rules=[rule("ou_member", True)],
    ))
    await text("granted")
    await image("granted-caption")
    await text("granted-command", body="/edit make it blue")
    await text("inherited", sender="ou_other")
    assert [item[0] for item in messenger.images] == ["granted-caption", "granted-command"]
    save_bot_controls(db, BotControlsPolicy(group_user_rules=[
        rule("ou_member", False), rule("ou_admin", False),
    ]))
    await text("denied")
    await image("denied-caption")
    await text("denied-command", body="/edit make it red")
    await text("admin", sender="ou_admin")
    assert edit.await_count == 2
    assert [item[0] for item in messenger.downloads] == ["granted-caption"]
    assert messenger.texts[-2:] == [
        ("denied-caption", "当前群内已限制你的生图/文件生成权限。"),
        ("denied-command", "当前群内已限制你的生图/文件生成权限。"),
    ]
    media_names = {"generate_image", "edit_image", "generate_file"}
    tools_by_turn = [
        {tool["function"]["name"] for tool in options["tools"]} for _, options in router.requests
    ]
    assert [tools & media_names for tools in tools_by_turn] == [
        media_names, set(), set(), media_names,
    ]


async def test_group_user_web_and_watchlist_rules_gate_tools_and_commands(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    router = ScriptedRouter([[choice({"content": "done"}, "stop")] for _ in range(4)])
    messenger = Messenger()
    service = AssistantService(
        db, settings, messenger, router=router, admin_open_ids=frozenset({"uid-admin"}),
    )
    search = AsyncMock(return_value=core.WebSearchResponse(provider="test", hits=[]))
    monkeypatch.setattr(core, "web_search", search)
    chat = "qq:group:g-1"
    save_bot_controls(db, BotControlsPolicy(group_user_rules=[
        GroupUserRule(
            channel="qq", group_id="g-1", user_id=sender,
            allow_web_tools=False, allow_watchlist=False,
        )
        for sender in ("uid-user", "uid-admin")
    ]))

    async def text(message_id, body="hello", *, chat_id=chat, sender="uid-user"):
        assert await service.handle_text_message(
            chat_id=chat_id, message_id=message_id, sender_open_id=sender, text=body,
        )

    await text("restricted")
    await text("other-group", chat_id="qq:group:g-2")
    await text("private", chat_id="qq:c2c:uid-user")
    await text("admin", sender="uid-admin")
    gated_tools = {
        "web_search", "read_url", "github_repo_updates",
        "create_watch_job", "list_watch_jobs", "manage_watch_job", "update_watch_job",
    }
    tools_by_turn = [
        {tool["function"]["name"] for tool in options["tools"]} for _, options in router.requests
    ]
    assert [tools & gated_tools for tools in tools_by_turn] == [
        set(), gated_tools, gated_tools, gated_tools,
    ]
    for cmd in ("/jobs", "/remind", "/watch", "/runjob", "/unjob"):
        await text(cmd, f"{cmd} 09:00 test")
        assert messenger.texts[-1] == (cmd, "当前群内已限制你的定时任务权限。")
    await text("blocked-web", "/web test")
    await text("blocked-ingest", "/ingest https://example.com")
    assert messenger.texts[-2:] == [
        ("blocked-web", "当前群内已限制你的联网工具权限。"),
        ("blocked-ingest", "当前群内已限制你的联网工具权限。"),
    ]
    search.assert_not_awaited()
    assert db.list_watch_jobs(chat) == []
    await text("admin-web", "/web test", sender="uid-admin")
    search.assert_awaited_once_with("test", settings=settings, db=db)
    await text("admin-job", "/remind 09:00 test", sender="uid-admin")
    assert len(db.list_watch_jobs(chat)) == 1


async def test_group_user_chat_quota_is_independent_and_zero_overrides_global(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    messenger = Messenger()
    service = AssistantService(db, settings, messenger, admin_open_ids=frozenset({"67891"}))
    run = AsyncMock(return_value="done")
    monkeypatch.setattr(service, "_run_agent", run)
    now = 100.0
    monkeypatch.setattr(core, "monotonic", lambda: now)
    save_bot_controls(db, BotControlsPolicy(
        chat_rate_limit_per_hour=1,
        group_user_rules=[
            GroupUserRule(group_id=group, user_id=user, chat_rate_limit_per_hour=limit)
            for group, user, limit in (
                ("12345", "67890", 2), ("12346", "67890", 2),
                ("12347", "67890", 0), ("12345", "67891", 1),
            )
        ],
    ))

    async def text(group, allowed, *, sender="67890"):
        calls = run.await_count
        message_id = f"msg-{len(service._seen_messages)}"
        assert await service.handle_text_message(
            chat_id=f"onebot:group:{group}", message_id=message_id, sender_open_id=sender,
            text="hello",
        )
        assert run.await_count == calls + allowed
        if not allowed:
            limit = 2 if group == "12345" else 1
            assert messenger.texts[-1] == (
                message_id, f"本小时对话次数已达上限（{limit} 次/小时），请稍后再试。",
            )

    await text("12345", True, sender=" 67890 ")
    await text("12345", True)
    await text("12345", False)
    await text("12346", True)
    await text("12347", True)
    await text("12347", True)
    await text("12348", True)
    await text("12349", False)
    await text("12345", True, sender="67891")
    await text("12345", True, sender="67891")
    now += 3600
    await text("12345", True)


async def test_group_user_media_quota_is_shared_by_tools_and_edits_within_each_group(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    messenger = MediaMessenger()
    service = AssistantService(
        db, settings, messenger, router=ScriptedRouter([]), admin_open_ids=frozenset({"67891"}),
    )
    generate = AsyncMock(return_value=GeneratedImage(b"generated", "image/png", "generated.png"))
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edit.png"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    monkeypatch.setattr(core, "edit_image_bytes", edit)
    now = 100.0
    monkeypatch.setattr(core, "monotonic", lambda: now)
    results = {}

    async def run(self, question, registry, **kwargs):
        results[question] = await registry.call("generate_image", {"prompt": question})
        return SimpleNamespace(text="done")

    monkeypatch.setattr(core.AgentLoop, "run", run)
    save_bot_controls(db, BotControlsPolicy(
        media_daily_limit=1,
        group_user_rules=[
            GroupUserRule(group_id=group, user_id=user, media_daily_limit=limit)
            for group, user, limit in (
                ("12345", "67890", 2), ("12346", "67890", 2),
                ("12347", "67890", 0), ("12345", "67891", 1),
            )
        ],
    ))

    async def draw(group, message_id, *, sender="67890"):
        assert await service.handle_text_message(
            chat_id=f"onebot:group:{group}", message_id=message_id, sender_open_id=sender,
            text=message_id,
        )
        return results[message_id]

    assert (await draw("12345", "first"))["ok"]
    assert await service.handle_image_message(
        chat_id="onebot:group:12345", message_id="caption", image_key="key",
        sender_open_id=" 67890 ", prompt="/edit make it blue",
    )
    assert (await draw("12345", "limited")) == {
        "ok": False, "error": "今日图片生成/编辑次数已达上限（2 次/24小时），请明日再试。",
    }
    edit.assert_awaited_once()
    assert (await draw("12346", "other-group"))["ok"]
    assert (await draw("12347", "unlimited-first"))["ok"]
    assert (await draw("12347", "unlimited-second"))["ok"]
    assert (await draw("12348", "global-first"))["ok"]
    assert not (await draw("12349", "global-shared"))["ok"]
    assert (await draw("12345", "admin-first", sender="67891"))["ok"]
    assert (await draw("12345", "admin-second", sender="67891"))["ok"]
    now += 24 * 60 * 60
    assert (await draw("12345", "expired"))["ok"]


async def test_media_admin_gate_removes_tools_and_blocks_direct_edits(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    settings.feishu_admin_open_ids = "admin"
    router = ScriptedRouter([[choice({"content": "done"}, "stop")] for _ in range(3)])
    messenger = MediaMessenger()
    service = AssistantService(db, settings, messenger, router=router)
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edit.png"))
    monkeypatch.setattr(core, "edit_image_bytes", edit)
    save_bot_controls(db, BotControlsPolicy(media_admin_only=True))

    async def text(message_id, sender, text):
        assert await service.handle_text_message(
            chat_id="chat", message_id=message_id, sender_open_id=sender, text=text,
        )

    await text("chat", "peer", "file please")
    await text("slash", "peer", "/edit remove background")
    assert await service.handle_image_message(
        chat_id="chat", message_id="caption", image_key="key", sender_open_id="peer",
        prompt="/edit make it blue",
    )
    assert not messenger.downloads
    edit.assert_not_awaited()
    assert messenger.texts[-2:] == [
        ("slash", "图片与文件生成当前仅限管理员使用。"),
        ("caption", "图片与文件生成当前仅限管理员使用。"),
    ]
    await text("admin", "admin", "file please")
    save_bot_controls(db, BotControlsPolicy())
    await text("open", "peer", "file please")
    tools_by_turn = [
        {tool["function"]["name"] for tool in options["tools"]} for _, options in router.requests
    ]
    media_names = {"generate_image", "edit_image", "generate_file"}
    assert not tools_by_turn[0] & media_names
    assert media_names <= tools_by_turn[1] and media_names <= tools_by_turn[2]


async def test_daily_media_quota_spans_tools_and_direct_edits_and_reserves_concurrently(
    workspace, settings, monkeypatch,
):
    db, _ = workspace
    settings.feishu_admin_open_ids = "admin"
    messenger = MediaMessenger()
    service = AssistantService(db, settings, messenger, router=ScriptedRouter([]))
    now = 100.0
    monkeypatch.setattr(core, "monotonic", lambda: now)
    started = asyncio.Event()
    release = asyncio.Event()

    async def generate(prompt, **kwargs):
        if prompt == "first":
            started.set()
            await release.wait()
        if prompt == "fail":
            raise ValueError("provider rejected the request")
        return GeneratedImage(b"generated", "image/png", "generated.png")

    calls = {}

    async def run(self, question, registry, **kwargs):
        result = await registry.call("generate_image", {"prompt": question})
        calls[question] = result
        return SimpleNamespace(text="done")

    monkeypatch.setattr(media, "generate_image_bytes", generate)
    monkeypatch.setattr(core.AgentLoop, "run", run)
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edit.png"))
    monkeypatch.setattr(core, "edit_image_bytes", edit)
    save_bot_controls(db, BotControlsPolicy(media_daily_limit=1))

    async def text(message_id, chat, sender="user"):
        return await service.handle_text_message(
            chat_id=chat, message_id=message_id, sender_open_id=sender, text=message_id,
        )

    assert await text("fail", "chat")
    assert not calls["fail"]["ok"]
    first = asyncio.create_task(text("first", "chat"))
    quota_message = "今日图片生成/编辑次数已达上限（1 次/24小时），请明日再试。"
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert await text("concurrent", "other-room")
        assert calls["concurrent"] == {"ok": False, "error": quota_message}
    finally:
        release.set()
        assert await first
    assert calls["first"]["ok"]
    assert await service.handle_text_message(
        chat_id="chat", message_id="edit", sender_open_id="user", text="/edit make it blue",
    )
    assert messenger.texts[-1] == ("edit", quota_message)
    edit.assert_not_awaited()
    assert await text("admin-1", "chat", "admin")
    assert await text("admin-2", "chat", "admin")
    assert calls["admin-1"]["ok"] and calls["admin-2"]["ok"]
    now += 24 * 60 * 60
    assert await service.handle_image_message(
        chat_id="other-room", message_id="expired", image_key="key",
        sender_open_id="user", prompt="/edit make it blue",
    )
    edit.assert_awaited_once()
    assert await text("after-direct-edit", "chat")
    assert calls["after-direct-edit"] == {"ok": False, "error": quota_message}


async def test_assistant_uses_live_per_turn_media_limits(workspace, settings, monkeypatch):
    db, _ = workspace
    messenger = MediaMessenger()
    service = AssistantService(db, settings, messenger, router=ScriptedRouter([]))
    generate = AsyncMock(return_value=GeneratedImage(b"image", "image/png", "generated.png"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    results = []

    async def run(self, question, registry, **kwargs):
        images = [await registry.call("generate_image", {"prompt": question}) for _ in range(4)]
        files = [
            await registry.call("generate_file", {"filename": "report.txt", "content": "test"})
            for _ in range(5)
        ]
        results.append((images, files))
        return SimpleNamespace(text="done")

    monkeypatch.setattr(core.AgentLoop, "run", run)
    for turn, images, files in (("first", 1, 1), ("second", 3, 4)):
        save_bot_controls(db, BotControlsPolicy(
            media_max_images_per_turn=images, media_max_files_per_turn=files,
        ))
        assert await service.handle_text_message(chat_id="chat", message_id=turn, text=turn)
        image_calls, file_calls = results[-1]
        assert sum(call["ok"] for call in image_calls) == images
        assert sum(call["ok"] for call in file_calls) == files
        assert image_calls[-1]["error"] == f"Only {images} images can be generated per turn"
        assert file_calls[-1]["error"] == f"Only {files} files can be generated per turn"
    assert len(messenger.images) == 4
    assert len(messenger.files) == 5


@pytest.mark.parametrize(("field", "default", "minimum", "maximum"), [
    ("bot_thread_pool_workers", 16, 4, 64),
    ("chat_concurrency", 10, 1, 64),
])
def test_bot_runtime_settings(monkeypatch, field, default, minimum, maximum):
    env_name = f"XCLAW_{field.upper()}"
    monkeypatch.delenv(env_name, raising=False)
    assert getattr(Settings(_env_file=None), field) == default

    for value in (minimum, maximum):
        monkeypatch.setenv(env_name, str(value))
        assert getattr(Settings(_env_file=None), field) == value

    for value in (minimum - 1, maximum + 1):
        monkeypatch.setenv(env_name, str(value))
        with pytest.raises(ValidationError) as error:
            Settings(_env_file=None)
        assert error.value.errors()[0]["loc"] == (field,)


async def test_shared_model_router_without_optional_dependency(workspace, settings, monkeypatch):
    db, _ = workspace
    monkeypatch.setitem(sys.modules, "xclaw.llm.router", None)
    async with core.shared_model_router(settings, db) as router:
        assert router is None


async def test_assistant_reuses_shared_model_router_across_turns(workspace, settings, monkeypatch):
    db, vault = workspace
    factory = Mock(wraps=llm_router.ModelRouter)
    monkeypatch.setattr(llm_router, "ModelRouter", factory)
    model = ScriptedRouter([
        [choice({"content": "First answer"}, "stop")],
        [choice({"content": "Second answer"}, "stop")],
    ])

    async with core.shared_model_router(settings, db) as router:
        stack = router._stack
        assert stack is not None
        monkeypatch.setattr(router, "stream", model.stream)
        service = AssistantService(db, settings, Messenger(), vault=vault, router=router)
        for turn, question in enumerate(("First question", "Second question"), start=1):
            assert await service.handle_text_message(
                chat_id="chat", message_id=f"turn-{turn}", text=question,
            )
            assert router._stack is stack

    factory.assert_called_once_with(settings, db)
    assert router._stack is None
    assert len(model.requests) == 2
    assert model.requests[1][0][-3:] == [
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First answer"},
        {"role": "user", "content": "Second question"},
    ]
    assert db.list_recent_chat_messages("chat")[-1]["content"] == "Second answer"


async def test_chat_and_vision_share_model_slots(workspace, settings, monkeypatch):
    db, vault = workspace
    settings.chat_concurrency = 2
    settings.vision_api_key = "offline-test"
    names = ("turn-0", "vision-1", "vision-2", "turn-3", "turn-4", "turn-0-followup")
    releases = {name: asyncio.Event() for name in names}
    started = asyncio.Queue()
    active = peak = 0

    @asynccontextmanager
    async def model_call(name):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.put_nowait(name)
        try:
            await releases[name].wait()
            yield
        finally:
            active -= 1

    class BlockingRouter(ScriptedRouter):
        @asynccontextmanager
        async def stream(self, messages, **kwargs):
            async with (
                model_call(messages[-1]["content"]),
                super().stream(messages, **kwargs) as chunks,
            ):
                yield chunks

    async def analyze(data, *, prompt, **kwargs):
        async with model_call(prompt):
            return "Image answer"

    monkeypatch.setattr(core, "analyze_image", analyze)
    router = BlockingRouter([[choice({"content": "Chat answer"}, "stop")]] * 4)
    messenger = Messenger()
    chat = AssistantService(db, settings, messenger, vault=vault, router=router)
    semaphore = chat._chat_semaphore
    vision = AssistantService(db, settings, messenger, vault=vault, chat_semaphore=semaphore)
    monkeypatch.setattr(vision, "_download_chat_image", AsyncMock(return_value=b"image"))

    async def text_turn(chat_id, name):
        return await chat.handle_text_message(chat_id=chat_id, message_id=name, text=name)

    async def image_turn(chat_id, name):
        return await vision.handle_image_message(
            chat_id=chat_id, message_id=name, image_key="image", prompt=name,
        )

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        requests = [
            tasks.create_task(text_turn("chat-0", "turn-0")),
            tasks.create_task(image_turn("chat-1", "vision-1")),
        ]
        assert {await started.get(), await started.get()} == {"turn-0", "vision-1"}
        assert semaphore.locked()
        requests.extend([
            tasks.create_task(text_turn("chat-0", "turn-0-followup")),
            tasks.create_task(image_turn("chat-2", "vision-2")),
            tasks.create_task(text_turn("chat-3", "turn-3")),
            tasks.create_task(text_turn("chat-4", "turn-4")),
        ])
        for chat_id, command in (("chat-0", "/help"), ("chat-0", "/jobs"), ("idle", "/clear")):
            assert await chat.handle_text_message(chat_id=chat_id, message_id=command, text=command)
        assert {message_id for message_id, _ in messenger.replies} >= {"/help", "/jobs"}
        assert messenger.texts[-1][0] == "/clear"
        assert started.empty() and active == 2

        releases["vision-1"].set()
        assert await started.get() in {"vision-2", "turn-3", "turn-4"}
        assert active == 2 and semaphore.locked()
        for release in releases.values():
            release.set()

    assert all(request.result() for request in requests)
    assert len(router.requests) == 4
    assert peak == 2 and active == 0
    async with asyncio.timeout(1), semaphore, semaphore:
        assert semaphore.locked()
    assert not semaphore.locked()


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
    assert [tool["function"]["name"] for tool in options["tools"]] == [
        "clear_conversation_history", "get_bot_help", "summarize_recent_chat",
        "extra_tool", "plugin_tool",
    ]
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
    settings.bot_thread_pool_workers = 7
    settings.feishu_transport = "sdk"
    _, sdk_ws, _ = asyncio.run(feishu._load_feishu_sdk())
    previous_loop = sdk_ws.loop
    previous_signal = signal.getsignal(signal.SIGTERM)
    starts = Counter()
    closed = Counter()
    loops = []
    assistants = []
    executors = []
    heartbeat_intervals = []
    embedding_provider = object()
    onebot_online = asyncio.Event()
    feishu_online = asyncio.Event()
    heartbeat_started = asyncio.Event()
    ended_after_retries = False
    router_factory = Mock(wraps=llm_router.ModelRouter)
    monkeypatch.setattr(llm_router, "ModelRouter", router_factory)

    def note_start(channel):
        starts[channel] += 1
        loops.append(asyncio.get_running_loop())

    @asynccontextmanager
    async def embeddings(current_settings, current_db):
        assert current_settings is settings and current_db is db
        note_start("embeddings")
        executors.append(asyncio.get_running_loop()._default_executor)
        assert (await asyncio.to_thread(lambda: current_thread().name)).startswith("xclaw-io")
        watchdog = loops[-1].call_later(5, signal.raise_signal, signal.SIGTERM)
        try:
            yield embedding_provider
        finally:
            watchdog.cancel()
            closed["embeddings"] += 1

    monkeypatch.setattr(runner, "configured_embeddings", embeddings)
    monkeypatch.setattr(runner, "build_onebot_alert_tracker", lambda _: None)

    original_builder = runner.build_feishu_ws_client

    def note_assistant(assistant):
        assert assistant._router is not None and assistant._router._stack is not None
        assistants.append(assistant)

    def build_feishu(*args):
        note_assistant(args[4])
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
        note_assistant(self._service._service)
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
        note_assistant(self._service._service)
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
    [executor] = executors
    assert executor._max_workers == settings.bot_thread_pool_workers
    with pytest.raises(RuntimeError, match="shutdown"):
        executor.submit(lambda: None)
    assert len(assistants) == 4
    assert all(assistant._embed_provider is embedding_provider for assistant in assistants)
    [shared_router] = {assistant._router for assistant in assistants}
    router_factory.assert_called_once_with(settings, db)
    assert shared_router._stack is None
    assert len({assistant._chat_semaphore for assistant in assistants}) == 1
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


async def test_private_user_permissions_live_and_admin_exempt(workspace, settings, monkeypatch):
    db, _ = workspace
    messenger = MediaMessenger()
    router = ScriptedRouter([[choice({"content": "done"}, "stop")] for _ in range(3)])
    service = AssistantService(
        db, settings, messenger, router=router, admin_open_ids=frozenset({"67891"}),
    )
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edit.png"))
    monkeypatch.setattr(core, "edit_image_bytes", edit)

    async def text(message_id, sender="67890", body="hello", chat=None):
        return await service.handle_text_message(
            chat_id=chat or f"onebot:private:{sender}", message_id=message_id,
            sender_open_id=sender, text=body,
        )

    save_bot_controls(db, BotControlsPolicy(private_user_rules=[
        PrivateUserRule(user_id="67890", muted=True),
    ]))
    assert not await text("muted")
    assert not await service.handle_image_message(
        chat_id="onebot:private:67890", message_id="muted-image", sender_open_id="67890",
        image_key="key",
    )
    assert not await service.handle_file_message(
        chat_id="onebot:private:67890", message_id="muted-file", sender_open_id="67890",
        file_key="key", file_name="file.pdf",
    )
    assert not messenger.downloads and not router.requests
    save_bot_controls(db, BotControlsPolicy(private_user_rules=[
        PrivateUserRule(
            user_id=user, muted=user == "67891", allow_media=False,
            allow_watchlist=False, allow_web_tools=False,
        ) for user in ("67890", "67891")
    ]))
    assert await text("restricted")
    assert await text("admin", sender="67891")
    assert await text("group", chat="onebot:group:12345")
    gated = {"generate_image", "edit_image", "generate_file", "web_search", "create_watch_job"}
    assert [
        {tool["function"]["name"] for tool in options["tools"]} & gated
        for _, options in router.requests
    ] == [set(), gated, gated]
    for cmd, permission in (
        ("/edit remove background", "生图/文件生成"), ("/web test", "联网工具"),
        ("/remind 09:00 test", "定时任务"), ("/jobs", "定时任务"),
    ):
        assert await text(cmd, body=cmd)
        assert messenger.texts[-1] == (cmd, f"当前私聊已限制你的{permission}权限。")
    assert await service.handle_image_message(
        chat_id="onebot:private:67890", message_id="denied-image", sender_open_id="67890",
        image_key="key", prompt="/edit blue",
    )
    assert messenger.texts[-1][1] == "当前私聊已限制你的生图/文件生成权限。"
    edit.assert_not_awaited()
    assert await text("admin-job", sender="67891", body="/remind 09:00 test")
    assert db.list_watch_jobs("onebot:private:67891")[0]["created_by"] == "67891"


@pytest.mark.parametrize("apply_to_admins", [False, True])
async def test_private_user_quota_overrides_and_media_reservations(
    workspace, settings, monkeypatch, apply_to_admins,
):
    db, _ = workspace
    messenger = MediaMessenger()
    service = AssistantService(
        db, settings, messenger, router=ScriptedRouter([]), admin_open_ids=frozenset({"67891"}),
    )
    generate = AsyncMock(return_value=GeneratedImage(b"generated", "image/png", "gen.png"))
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edit.png"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    monkeypatch.setattr(core, "edit_image_bytes", edit)
    results = {}

    async def run(self, question, registry, **kwargs):
        results[question] = await registry.call("generate_image", {"prompt": question})
        return SimpleNamespace(text="done")

    monkeypatch.setattr(core.AgentLoop, "run", run)
    policy = BotControlsPolicy(
        controls_apply_to_admins=apply_to_admins,
        media_admin_only=True, chat_rate_limit_per_hour=1, media_daily_limit=1,
        private_user_rules=[
            PrivateUserRule(
                user_id=user, allow_media=True, chat_rate_limit_per_hour=rate,
                media_daily_limit=limit,
            ) for user, rate, limit in (("67890", 4, 2), ("67891", 1, 1), ("67892", 0, 0))
        ],
    )
    save_bot_controls(db, policy)

    async def draw(message_id, sender="67890"):
        assert await service.handle_text_message(
            chat_id=f"onebot:private:{sender}", message_id=message_id,
            sender_open_id=sender, text=message_id,
        )
        return results.get(message_id)

    assert (await draw("first"))["ok"]
    assert await service.handle_image_message(
        chat_id="onebot:private:67890", message_id="edit", sender_open_id="67890",
        image_key="key", prompt="/edit make it blue",
    )
    edit.assert_awaited_once()
    assert not (await draw("over-media"))["ok"]
    assert not (await draw("fourth"))["ok"]
    assert await draw("over-rate") is None
    assert "4 次/小时" in messenger.texts[-1][1]
    assert (await draw("admin-first", "67891"))["ok"]
    admin_second = await draw("admin-second", "67891")
    if apply_to_admins:
        assert admin_second is None
        assert "1 次/小时" in messenger.texts[-1][1]
        rule = policy.private_user_rules[1]
        policy.private_user_rules[1] = rule.model_copy(update={"chat_rate_limit_per_hour": 0})
        save_bot_controls(db, policy)
        assert not (await draw("admin-over-media", "67891"))["ok"]
    else:
        assert admin_second["ok"]
    assert (await draw("unlimited-first", "67892"))["ok"]
    assert (await draw("unlimited-second", "67892"))["ok"]
