"""Offline coverage for Feishu cards, callbacks, dispatch, and heartbeat cleanup."""

import asyncio
import json
import signal
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_agent import ScriptedRouter, call_chunks, choice
from test_rag import ScriptedRouter as RAGRouter

from xclaw.agent.rag import AgenticRAG, GroundedAnswer
from xclaw.channels import core, feishu
from xclaw.channels.feishu import FeishuBotService, build_answer_card, build_digest_card
from xclaw.config import (
    FEISHU_DIGEST_CHAT_KEY,
    FEISHU_REPLY_PREFIX_KEY,
    PROFILE_OVERRIDE_KEY,
    Settings,
)
from xclaw.llm.image_gen import GeneratedImage
from xclaw.models import DigestStats, DocumentRecord, RawItem, SourceConfig, SourceType
from xclaw.pipeline.heartbeat import DigestResult, Heartbeat, HeartbeatBusy
from xclaw.pipeline.ingest import FetchedPage, IngestError, IngestResult
from xclaw.pipeline.watchlist import DEFAULT_TIMEZONE, build_watch_briefing_card, resolve_timezone
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever
from xclaw.storage.vault import MarkdownVault
from xclaw.tools import media
from xclaw.tools.knowledge import register_assistant_tools
from xclaw.tools.registry import ToolRegistry
from xclaw.tools.web import WebSearchHit, WebSearchResponse


class Messenger:
    def __init__(self):
        self.texts = []
        self.replies = []
        self.cards = []

    def send_card(self, chat_id, card):
        self.cards.append((chat_id, card))

    def reply_card(self, message_id, card):
        self.replies.append((message_id, card))

    def reply_text(self, message_id, text):
        self.texts.append((message_id, text))


class PatchingMessenger(Messenger):
    def __init__(self):
        super().__init__()
        self.patches = []

    def reply_card(self, message_id, card):
        super().reply_card(message_id, card)
        return "om_placeholder"

    def patch_card(self, message_id, card):
        self.patches.append((message_id, card))


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        vault_dir=tmp_path / "vault",
        sources_config=tmp_path / "sources.yaml",
        profile_path=tmp_path / "profile.md",
        feishu_default_chat_id=" default-chat ",
        feishu_admin_open_ids="",
        embed_api_key="",
        retrieval_time_decay_weight=0,
    )
    db = Database(settings.db_path)
    db.init_schema()
    settings.sources_config.write_text(
        "sources:\n  - id: demo\n    name: Demo\n    type: rss\n", encoding="utf-8"
    )
    source = SourceConfig(id="demo", name="Demo", type="rss")
    db.upsert_source(source)
    raw_id, _ = db.insert_raw_item(
        RawItem(
            source_id="demo",
            source_type="rss",
            external_id="1",
            url="https://example.com/raw",
            title="Freshly collected",
        )
    )
    notes = [
        DocumentRecord(
            doc_id=f"note-{name}",
            title=f"Cursor {name}",
            source_type="rss",
            source_url=f"https://example.com/{name}",
            summary="Replay offsets",
            body_markdown="Cursor recovery details",
            tags=["replay"],
            raw_item_id=raw_id,
            vault_path=f"notes/{name}.md",
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        for name in ("a", "b")
    ]
    for note in notes:
        db.upsert_document_with_chunks(note, ["Cursor replay"])
    return db, settings, notes


def grounded_answer(question, note, *, unverified=None):
    return GroundedAnswer(
        question=question,
        answer=f"Cursor recovery [{note.doc_id}].",
        cited_doc_ids=[note.doc_id],
        ungrounded_citations=unverified or [],
        citation_precision=0.5 if unverified else 1.0,
        retrieved_doc_ids=[note.doc_id],
        sources=[{"title": note.title, "doc_id": note.doc_id, "source_url": note.source_url}],
        hops_used=2,
        run_id="rag-offline",
    )


def digest(notes):
    return DigestResult(
        "hb-offline", None, notes, DigestStats(fetched=4, synthesized=len(notes), prompt_tokens=7)
    )


@pytest.fixture
def source_errors():
    return [
        {"source_id": "demo", "name": "Demo RSS", "error": "HTTP 429 " + "x" * 250},
        {"source_id": "other", "name": "Other RSS", "error": "Connection timed out"},
    ]


def test_card_structure_and_action_values(workspace):
    _, _, notes = workspace
    note = notes[0]
    cards = [
        feishu.build_note_card(note),
        build_digest_card(digest([note])),
        build_answer_card(grounded_answer("How does replay work?", note, unverified=["doc-fake"])),
    ]
    for card in cards:
        assert card["config"]["wide_screen_mode"] is True
        assert card["header"]["title"]["tag"] == "plain_text"
        [row] = [element for element in card["elements"] if element["tag"] == "action"]
        assert [action["text"]["content"] for action in row["actions"]] == [
            "👍 很赞",
            "👎 降权",
            "🔍 展开深挖",
        ]
        assert [action["value"] for action in row["actions"]] == [
            {"action": action, "doc_id": note.doc_id} for action in ("like", "dislike", "deep_dive")
        ]
        assert note.source_url in json.dumps(card)
    assert "hb-offline" in cards[1]["elements"][0]["content"]
    assert "采集 `4`" in cards[1]["elements"][0]["content"]
    footer = cards[2]["elements"][-1]["elements"][0]["content"]
    assert "50%" in footer and "doc-fake" in footer
    assert "本轮没有新增" in build_digest_card(digest([]))["elements"][-1]["content"]


def test_digest_card_warns_about_failed_sources(workspace, source_errors):
    _, _, notes = workspace
    card = build_digest_card(replace(digest(notes), source_errors=source_errors))
    warning = card["elements"][-1]
    assert warning["tag"] == "markdown"
    assert "⚠️ 部分信源采集失败" in warning["content"]
    for source in source_errors:
        assert f'`{source["source_id"]}`：{source["error"][:240]}' in warning["content"]
    assert source_errors[0]["error"] not in warning["content"]


def test_math_is_formatted_across_feishu_card_types(workspace):
    _, _, [note, _] = workspace
    latex = r"结果 $x_1 \leq \frac{\pi}{2}$。"
    display = "结果 x₁ ≤ π/2。"
    note = note.model_copy(update={"summary": latex, "body_markdown": latex})
    grounded = replace(grounded_answer("What is the result?", note), answer=latex)
    job = {"id": 1, "title": "Math", "kind": "watch", "schedule_kind": "once"}
    cards = [
        build_answer_card(grounded),
        build_digest_card(digest([note])),
        feishu.build_weekly_card(note, note_count=1, days=7),
        build_watch_briefing_card(job, latex, [], []),
    ]
    for card in cards:
        body = "\n".join(
            element["content"] for element in card["elements"] if element["tag"] == "markdown"
        )
        assert display in body
        assert latex not in body
    assert note.body_markdown == latex


async def test_feishu_formats_agent_cards_and_plain_text_without_changing_history(workspace):
    db, settings, _ = workspace
    latex = r"结果 \(\xi_1 \in (a, b)\)。"
    router = ScriptedRouter([[choice({"content": latex}, "stop")]])
    messenger = PatchingMessenger()
    service = FeishuBotService(db, settings, messenger, router=router)

    assert await service.handle_text_message(chat_id="chat", message_id="msg", text="求解")
    assert messenger.patches[-1][1]["elements"][0]["content"] == "结果 ξ₁ ∈ (a, b)。"
    assert db.list_recent_chat_messages("chat")[-1]["content"] == latex
    [(messages, _)] = router.requests
    assert "你是 飞书 里的 Xclaw 助手" in messages[0]["content"]
    assert "可读的 Unicode 字符" in messages[0]["content"]

    await service._send_text("msg", latex)
    assert messenger.texts == [("msg", "结果 ξ₁ ∈ (a, b)。")]


@pytest.mark.parametrize("prompt", ["", "请只解这道题"])
async def test_feishu_formats_vision_previews_and_final_cards(workspace, monkeypatch, prompt):
    db, settings, _ = workspace
    settings.vision_api_key = "offline"
    messenger = PatchingMessenger()
    latex = "推导：" + "结果" * 20 + r" $x^2 \geq 0$"
    display = "推导：" + "结果" * 20 + " x² ≥ 0"

    async def analyze(data, *, prompt, on_partial, **kwargs):
        prompts.append(prompt)
        on_partial(latex)
        return latex

    prompts = []
    monkeypatch.setattr(
        messenger, "download_message_resource", lambda *args, **kwargs: b"image", raising=False,
    )
    monkeypatch.setattr(core, "analyze_image", analyze)
    service = FeishuBotService(db, settings, messenger)

    assert await service.handle_image_message(
        chat_id="chat", message_id="image", image_key="key", prompt=prompt,
    )
    assert [card["elements"][0]["content"] for _, card in messenger.patches] == [
        display + " ▌", display,
    ]
    if prompt:
        assert prompts == [prompt]
    else:
        assert "可读的 Unicode 字符" in prompts[0]


async def test_text_commands_mentions_dedup_and_rag_reply(workspace, monkeypatch):
    db, settings, [note, _] = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=object())
    calls = []

    async def answer(self, question, *, provider):
        calls.append(("answer", question))
        return grounded_answer(question, note)

    async def deep_dive(self, doc_id, *, provider, include_inbox):
        calls.append(("dive", doc_id))
        return grounded_answer(doc_id, note)

    monkeypatch.setattr(AgenticRAG, "answer", answer)
    monkeypatch.setattr(AgenticRAG, "deep_dive", deep_dive)

    async def send(message_id, text):
        return await service.handle_text_message(chat_id="chat", message_id=message_id, text=text)

    assert await send("1", "@_user_1  /status")
    assert "知识文档 2" in messenger.texts[-1][1]
    assert not await send("1", "/recent")
    assert not await send("blank", "@_user_1")
    assert await send("blank", "/recent")
    assert "Freshly collected" in messenger.texts[-1][1]
    assert await send("2", "/search\tcursor")
    assert note.doc_id in messenger.texts[-1][1]
    assert await send("3", "/search")
    assert "用法" in messenger.texts[-1][1]
    assert await send("4", f"/like {note.doc_id}")
    assert "👍 很赞" in messenger.texts[-1][1]
    assert await send("5", f"/dislike {note.doc_id}")
    assert "👎 降权" in messenger.texts[-1][1]
    assert await send("6", "/like note-missing")
    assert "未找到" in messenger.texts[-1][1]
    assert await send("7", f"/dive {note.doc_id}")
    assert await send("usage", "/ask")
    assert "用法" in messenger.texts[-1][1]
    assert await send("8", "/ask How does @_user_1 replay work?")
    assert calls == [("dive", note.doc_id), ("answer", "How does replay work?")]
    assert [message_id for message_id, _ in messenger.replies] == ["7", "8"]
    for _, card in messenger.replies:
        assert f"[{note.doc_id}]" in card["elements"][0]["content"]
    assert db.get_feedback_scores([note.doc_id]) == {note.doc_id: 0}
    assert not db.list_recent_chat_messages("chat")


async def test_ask_uses_strict_rag_and_repairs_citation(workspace):
    db, settings, [note, _] = workspace
    settings.l1_api_key = "offline-fast"
    settings.l2_api_key = "offline-strong"
    router = RAGRouter(
        plans=[{"sub_queries": ["cursor"]}, {"sufficient": True}],
        answers=[f"Use [{note.doc_id}] and [doc-fake].", f"Use [{note.doc_id}]."],
    )
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=router)
    assert await service.handle_text_message(chat_id="chat", message_id="ask", text="/ask cursor?")
    [(_, card)] = messenger.replies
    assert card["elements"][0]["content"] == f"Use [{note.doc_id}]."
    assert "100%" in card["elements"][-1]["elements"][0]["content"]
    assert len(router.requests) == 4
    assert not db.list_recent_chat_messages("chat")


async def test_reply_prefix_on_text_and_cards_preserves_history(workspace, monkeypatch):
    db, settings, [note, _] = workspace
    prefix = "(∠・ω・)⌒☆.*･ﾟ Ciallo～! .ﾟ･*."
    assistant_reply = f"使用回放 [{note.doc_id}]。"
    router = ScriptedRouter([[choice({"content": assistant_reply}, "stop")]])
    answer = grounded_answer("cursor?", note)
    base_answer_card = build_answer_card(answer)

    async def rag_answer(self, question, *, provider):
        return answer

    monkeypatch.setattr(AgenticRAG, "answer", rag_answer)
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=router)

    async def send(text):
        message_id = str(len(messenger.texts) + len(messenger.replies))
        assert await service.handle_text_message(chat_id="chat", message_id=message_id, text=text)

    await send("/prefix")
    assert messenger.texts[-1][1] == "当前未设置回复前缀。"
    await send("/ask")
    assert messenger.texts[-1][1] == "用法：/ask 问题"
    await send(f"/prefix {prefix}")
    assert db.get_app_setting(FEISHU_REPLY_PREFIX_KEY) == prefix
    assert messenger.texts[-1][1] == f"{prefix}\n已设置回复前缀。"
    await send("/prefix")
    assert messenger.texts[-1][1] == prefix
    await send("/ask")
    assert messenger.texts[-1][1] == f"{prefix}\n用法：/ask 问题"

    first_element = {"tag": "markdown", "content": prefix}
    await send("/help")
    assert messenger.replies[-1][1]["elements"][0] == first_element
    assert "/prefix" in messenger.replies[-1][1]["elements"][1]["content"]
    await send("如何回放？")
    assert messenger.replies[-1][1]["elements"][:2] == [
        first_element, {"tag": "markdown", "content": assistant_reply},
    ]
    await send("/ask cursor?")
    assert messenger.replies[-1][1]["elements"] == [first_element, *base_answer_card["elements"]]

    answer = replace(answer, answer=f"  {prefix}\n{answer.answer}")
    await send("/ask cursor?")
    assert messenger.replies[-1][1] == build_answer_card(answer)
    assert [(row["role"], row["content"]) for row in db.list_recent_chat_messages("chat")] == [
        ("user", "如何回放？"),
        ("assistant", assistant_reply),
    ]

    await send("/prefix off")
    assert db.get_app_setting(FEISHU_REPLY_PREFIX_KEY) is None
    assert messenger.texts[-1][1] == "已清除运行时回复前缀。"
    await send("/ask")
    assert messenger.texts[-1][1] == "用法：/ask 问题"


async def test_reply_prefix_override_and_environment_fallback(workspace, monkeypatch):
    db, settings, _ = workspace
    monkeypatch.setenv("XCLAW_FEISHU_REPLY_PREFIX", "  环境前缀  ")
    settings.feishu_reply_prefix = Settings(_env_file=None).feishu_reply_prefix
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)

    async def send(text):
        assert await service.handle_text_message(
            chat_id="chat", message_id=str(len(messenger.texts)), text=text
        )
        return messenger.texts[-1][1]

    assert await send("/prefix") == "环境前缀"
    db.set_app_setting(FEISHU_REPLY_PREFIX_KEY, "")
    assert await send("/prefix") == "环境前缀"
    override = "长" * 200
    assert await send(f"/prefix {override}") == f"{override}\n已设置回复前缀。"
    assert await send(f"/prefix {override}字") == f"{override}\n回复前缀最多 200 字。"
    assert await send("/prefix") == override
    assert await send("/prefix clear") == "环境前缀\n已清除运行时回复前缀。"
    assert db.get_app_setting(FEISHU_REPLY_PREFIX_KEY) is None
    assert await send("/prefix") == "环境前缀"


async def test_reply_prefix_on_deep_dive_reply_and_push(workspace, monkeypatch):
    db, settings, [note, _] = workspace
    settings.feishu_reply_prefix = "深挖前缀"
    answer = grounded_answer("Deep dive", note)

    async def deep_dive(self, doc_id, *, provider, include_inbox):
        return answer

    monkeypatch.setattr(AgenticRAG, "deep_dive", deep_dive)
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=object())
    assert await service.handle_text_message(chat_id="chat", message_id="dive", text="/dive note-a")
    service.handle_card_action({"action": "deep_dive", "doc_id": note.doc_id}, chat_id="chat")
    [task] = service._background_tasks
    await asyncio.wait_for(task, timeout=2)

    expected_card = build_answer_card(answer)
    expected_card["elements"].insert(0, {"tag": "markdown", "content": "深挖前缀"})
    assert messenger.replies == [("dive", expected_card)]
    assert messenger.cards == [("chat", expected_card)]


async def test_assistant_tools_and_memory_survive_restart(workspace):
    db, settings, [note, _] = workspace
    note.body_markdown = "回放详情" * 2000
    db.upsert_document_with_chunks(note, ["Cursor replay"])
    router = ScriptedRouter(
        [
            call_chunks("get_document", json.dumps({"doc_id": note.doc_id}), "read"),
            call_chunks(
                "record_feedback", json.dumps({"doc_id": note.doc_id, "action": "like"}), "fb"
            ),
            [choice({"content": f"使用回放 [{note.doc_id}]。"}, "stop")],
            [choice({"content": "上一轮聊的是游标回放。"}, "stop")],
            [choice({"content": "你好！"}, "stop")],
            [choice({"content": "我们可以开始新话题。"}, "stop")],
        ]
    )
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=router)
    first = "帮我查一下回放，并给第一条笔记点赞"
    assert await service.handle_text_message(chat_id="chat", message_id="1", text=first)
    _, card = messenger.replies[0]
    [row] = [element for element in card["elements"] if element["tag"] == "action"]
    assert row["actions"][0]["value"]["doc_id"] == note.doc_id
    messages, options = router.requests[0]
    assert messages[0]["role"] == "system" and "飞书" in messages[0]["content"]
    assert options["tier"] == "fast"
    assert {tool["function"]["name"] for tool in options["tools"]} == {
        "search_knowledge", "get_document", "list_recent_items", "manage_sources",
        "record_feedback", "get_system_status", "read_profile", "update_profile",
        "ask_knowledge_base", "read_tool_output",
        "web_search", "read_url", "github_repo_updates", "ingest_url",
        "create_watch_job", "list_watch_jobs", "manage_watch_job", "update_watch_job",
        "add_custom_source", "remove_custom_source", "remember_fact", "list_memories",
        "forget_fact", "clear_conversation_history", "get_bot_help", "summarize_recent_chat",
    }
    assert "output_id" in json.loads(router.requests[1][0][-1]["content"])
    assert not list((settings.data_dir / "tool_outputs").iterdir())
    with db.connect() as conn:
        assert conn.execute("SELECT channel FROM feedback_events").fetchone()["channel"] == "feishu"

    restarted = FeishuBotService(Database(settings.db_path), settings, messenger, router=router)
    assert await restarted.handle_text_message(chat_id="chat", message_id="2", text="上一轮呢？")
    assert router.requests[3][0][1:] == [
        {"role": "user", "content": first},
        {"role": "assistant", "content": f"使用回放 [{note.doc_id}]。"},
        {"role": "user", "content": "上一轮呢？"},
    ]
    assert await restarted.handle_text_message(chat_id="other", message_id="3", text="你好")
    assert router.requests[4][0][1:] == [{"role": "user", "content": "你好"}]
    assert await restarted.handle_text_message(chat_id="chat", message_id="4", text="/clear")
    assert await restarted.handle_text_message(chat_id="chat", message_id="5", text="还记得吗？")
    assert router.requests[5][0][1:] == [{"role": "user", "content": "还记得吗？"}]
    assert len(db.list_recent_chat_messages("chat")) == 2
    assert len(db.list_recent_chat_messages("other")) == 2


async def test_turns_serialize_per_chat_while_other_chats_continue(workspace, monkeypatch):
    db, settings, _ = workspace
    service = FeishuBotService(db, settings, Messenger())
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(chat_id, question, **kwargs):
        calls.append(question)
        if question == "first":
            started.set()
            await release.wait()
        if question == "second":
            assert db.list_recent_chat_messages(chat_id)[-1]["content"] == "answer first"
        return f"answer {question}"

    monkeypatch.setattr(service, "_run_agent", run)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        group.create_task(
            service.handle_text_message(chat_id="chat", message_id="1", text="first")
        )
        await started.wait()
        group.create_task(
            service.handle_text_message(chat_id="chat", message_id="2", text="second")
        )
        await service.handle_text_message(chat_id="other", message_id="3", text="independent")
        assert calls == ["first", "independent"]
        release.set()
    assert calls == ["first", "independent", "second"]
    assert len(db.list_recent_chat_messages("chat")) == 4


async def test_assistant_operational_tools_and_rag_delegation(workspace):
    db, settings, [note, _] = workspace
    settings.feishu_default_chat_id = ""
    db.set_app_setting("feishu_digest_chat_id", "chat")
    settings.l1_api_key = "offline-fast"
    router = RAGRouter(
        plans=[{"sub_queries": ["cursor"]}, {"sufficient": True}],
        answers=[f"Use [{note.doc_id}]."],
    )
    registry = ToolRegistry()
    register_assistant_tools(
        registry, db, settings, router, retriever=HybridRetriever(db, settings)
    )
    status = await registry.call("get_system_status", {})
    assert status["result"] == {
        "sources_count": 1,
        "raw_items_count": 1,
        "documents_count": 2,
        "chunks_count": 2,
        "bound_digest_chat": True,
    }
    assert (await registry.call("read_profile", {}))["result"] == ""
    for invalid in ("", "  ", "长" * 4001):
        assert not (await registry.call("update_profile", {"content": invalid}))["ok"]
    assert (await registry.call("update_profile", {"content": "多轮对话"}))["ok"]
    assert (await registry.call("read_profile", {}))["result"] == "多轮对话"
    result = (await registry.call("ask_knowledge_base", {"question": "cursor?"}))["result"]
    assert result["answer"] == f"Use [{note.doc_id}]."
    assert result["doc_ids"] == [note.doc_id]
    assert [entry["source_url"] for entry in result["citations"]] == [note.source_url]


async def test_assistant_only_persists_delivered_turns_with_chat_ids(workspace, monkeypatch):
    db, settings, _ = workspace
    router = ScriptedRouter(
        [
            [choice({"content": "Incomplete"}, "length")],
            [choice({"content": "Undelivered"}, "stop")],
            [choice({"content": "No chat ID"}, "stop")],
        ]
    )
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=router)
    assert await service.handle_text_message(chat_id="chat", message_id="1", text="first")
    assert messenger.texts[-1] == ("1", "生成内容过长被截断，请尝试分段或精简要求后重试。")

    def failed_delivery(message_id, card):
        raise RuntimeError("delivery failed")

    with monkeypatch.context() as patch:
        patch.setattr(messenger, "reply_card", failed_delivery)
        with pytest.raises(RuntimeError, match="delivery failed"):
            await service.handle_text_message(chat_id="chat", message_id="2", text="second")
    assert await service.handle_text_message(chat_id="", message_id="3", text="third")
    assert len(messenger.replies) == 1
    assert not db.list_recent_chat_messages("chat")
    assert not db.list_recent_chat_messages("")


async def test_thinking_card_waits_for_progress_before_final_patch(workspace, monkeypatch):
    db, settings, _ = workspace
    settings.feishu_reply_prefix = "🔔 Xclaw"
    messenger = PatchingMessenger()
    router = ScriptedRouter([
        call_chunks("get_system_status", "{}", "status"),
        call_chunks("list_recent_items", "{}", "recent"),
        [choice({"content": "运行正常。"}, "stop")],
    ])
    service = FeishuBotService(db, settings, messenger, router=router)
    loop = asyncio.get_running_loop()
    progress_started, agent_finished = asyncio.Event(), asyncio.Event()
    release_progress = Event()
    run_agent = service._run_agent
    patch_card = messenger.patch_card

    async def run(*args, **kwargs):
        assert messenger.replies == [("om_question", feishu.build_thinking_card())]
        result = await run_agent(*args, **kwargs)
        agent_finished.set()
        return result

    def patch(message_id, card):
        if card["header"]["title"]["content"] == "⏳ Xclaw 思考中":
            loop.call_soon_threadsafe(progress_started.set)
            assert release_progress.wait(timeout=5)
        patch_card(message_id, card)

    monkeypatch.setattr(service, "_run_agent", run)
    monkeypatch.setattr(messenger, "patch_card", patch)
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        task = group.create_task(service.handle_text_message(
            chat_id="chat", message_id="om_question", text="运行状态如何？"
        ))
        try:
            await progress_started.wait()
            await agent_finished.wait()
            assert not task.done()
            assert not messenger.patches
        finally:
            release_progress.set()

    [(_, placeholder)] = messenger.replies
    assert placeholder["config"]["update_multi"] is True
    assert placeholder["elements"] == [{"tag": "markdown", "content": "正在思考与检索中..."}]
    assert [message_id for message_id, _ in messenger.patches] == ["om_placeholder"] * 2
    progress, final = [card for _, card in messenger.patches]
    assert progress["elements"] == [{"tag": "markdown", "content": "正在调用 get_system_status..."}]
    assert final["config"]["update_multi"] is True
    assert [element["content"] for element in final["elements"]] == ["🔔 Xclaw", "运行正常。"]
    assert db.list_recent_chat_messages("chat")[-1]["content"] == "运行正常。"


@pytest.mark.parametrize("failure", ["no-id", "send-placeholder", "patch", "patch-and-reply"])
async def test_thinking_card_delivery_fallback(workspace, monkeypatch, caplog, failure):
    db, settings, _ = workspace
    settings.feishu_reply_prefix = "前缀"
    messenger = PatchingMessenger()
    reply_card = messenger.reply_card

    def reply(message_id, card):
        thinking = card["header"]["title"]["content"] == "⏳ Xclaw 思考中"
        if (thinking and failure == "send-placeholder") or (
            not thinking and failure == "patch-and-reply"
        ):
            raise RuntimeError("offline reply failure")
        result = reply_card(message_id, card)
        return None if failure == "no-id" else result

    def patch(message_id, card):
        assert message_id == "om_placeholder"
        assert failure in {"patch", "patch-and-reply"}
        raise RuntimeError("offline patch failure")

    monkeypatch.setattr(messenger, "reply_card", reply)
    monkeypatch.setattr(messenger, "patch_card", patch)
    router = ScriptedRouter([[choice({"content": "回答。"}, "stop")]])
    service = FeishuBotService(db, settings, messenger, router=router)
    assert await service.handle_text_message(chat_id="chat", message_id="incoming", text="Hi")

    if failure == "patch-and-reply":
        assert messenger.replies == [("incoming", feishu.build_thinking_card())]
        assert messenger.texts == [("incoming", "前缀\n回答。")]
    else:
        message_id, card = messenger.replies[-1]
        assert message_id == "incoming"
        assert [element["content"] for element in card["elements"]] == ["前缀", "回答。"]
        assert len(messenger.replies) == (1 if failure == "send-placeholder" else 2)
    if failure in {"patch", "patch-and-reply"}:
        assert "Could not replace Feishu thinking card" in caplog.text
    assert db.list_recent_chat_messages("chat")[-1]["content"] == "回答。"


async def test_thinking_card_finishes_with_error_if_agent_fails(workspace, monkeypatch):
    db, settings, _ = workspace
    settings.feishu_reply_prefix = "前缀"
    messenger = PatchingMessenger()
    patch_card = messenger.patch_card
    router = ScriptedRouter([
        call_chunks("get_system_status", "{}", "status"),
        [choice({"content": "Incomplete"}, "length")],
    ])
    service = FeishuBotService(db, settings, messenger, router=router)
    patch_titles = []

    def patch(message_id, card):
        title = card["header"]["title"]["content"]
        patch_titles.append(title)
        if title == "⏳ Xclaw 思考中":
            raise RuntimeError("offline progress failure")
        patch_card(message_id, card)

    monkeypatch.setattr(messenger, "patch_card", patch)
    assert await service.handle_text_message(chat_id="chat", message_id="incoming", text="Hi")
    assert patch_titles == ["⏳ Xclaw 思考中", "🦞 Xclaw 助手"]
    assert messenger.replies == [("incoming", feishu.build_thinking_card())]
    [(message_id, card)] = messenger.patches
    assert message_id == "om_placeholder"
    assert [e["content"] for e in card["elements"]] == [
        "前缀", "生成内容过长被截断，请尝试分段或精简要求后重试。",
    ]
    assert not messenger.texts
    assert not db.list_recent_chat_messages("chat")


@pytest.mark.parametrize(("reason", "expected"), [
    ("Model response TIMED OUT", "模型服务暂时异常，我已记下你的问题（#1），"
                                 "服务恢复后将自动补发回答；如不需要可发送 /cancel_retry 取消。"),
    ("Maximum model steps reached", "暂时无法完成回答，请稍后重试。"),
])
async def test_feishu_replies_with_agent_stop_message(workspace, monkeypatch, reason, expected):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    monkeypatch.setattr(service, "_run_agent", AsyncMock(side_effect=feishu.AgentStop(reason)))

    assert await service.handle_text_message(chat_id="chat", message_id="incoming", text="Hi")
    assert messenger.texts == [("incoming", expected)]
    assert not db.list_recent_chat_messages("chat")


async def test_operational_commands(workspace):
    db, settings, notes = workspace
    settings.profile_path.write_text("来自文件的画像", encoding="utf-8")
    settings.profile_path.chmod(0o444)
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)

    async def send(text, chat_id="chat"):
        message_id = str(len(messenger.texts) + len(messenger.replies))
        assert await service.handle_text_message(chat_id=chat_id, message_id=message_id, text=text)

    await send("/help")
    assert "/collect" in messenger.replies[-1][1]["elements"][0]["content"]
    await send("/bind", chat_id="")
    assert "chat_id" in messenger.texts[-1][1]
    await send("/bind")
    assert db.get_app_setting("feishu_digest_chat_id") == "chat"
    await send("/unbind")
    assert db.get_app_setting("feishu_digest_chat_id") is None
    await send("/digest")
    assert "暂无" in messenger.texts[-1][1]
    doc, chunks = MarkdownVault(settings.vault_dir).build_digest(
        "hb-offline", notes, DigestStats(synthesized=2), now=datetime.now(UTC)
    )
    db.upsert_document_with_chunks(doc, chunks)
    await send("/digest")
    body = messenger.replies[-1][1]["elements"][0]["content"]
    assert "Funnel stats" in body and doc.summary in body
    assert "doc_tier: digest" not in body

    await send("/profile")
    assert messenger.texts[-1][1] == "来自文件的画像"
    await send("/profile 跟踪记忆系统\n关注向量检索")
    await send("/profile")
    assert messenger.texts[-1][1] == "跟踪记忆系统\n关注向量检索"
    await send("/profile " + "长" * 4001)
    assert "4000" in messenger.texts[-1][1]
    assert db.get_app_setting("profile_override") == "跟踪记忆系统\n关注向量检索"
    assert settings.profile_path.read_text(encoding="utf-8") == "来自文件的画像"

    for command, expected in (
        ("/sources", "Demo · 已启用"),
        ("/sources disable demo", "已禁用"),
        ("/sources", "Demo · 已禁用"),
        ("/sources enable demo", "已启用"),
        ("/sources disable demo", "已禁用"),
        ("/sources reset demo", "已启用"),
        ("/sources enable missing", "检查信源 ID"),
        ("/sources reset", "用法"),
    ):
        await send(command)
        assert expected in messenger.texts[-1][1]
    assert not db.list_recent_chat_messages("chat")


@pytest.mark.parametrize(
    ("allowlist", "sender_open_id", "allowed"),
    [
        ("", "ou_guest", True),
        (" ou_other ,, ou_admin, ou_admin ", " ou_admin ", True),
        ("ou_admin", "ou_guest", False),
        ("ou_admin", "", False),
    ],
)
async def test_admin_allowlist_on_slash_commands(
    workspace, monkeypatch, allowlist, sender_open_id, allowed
):
    db, settings, _ = workspace
    monkeypatch.setenv("XCLAW_FEISHU_ADMIN_OPEN_IDS", allowlist)
    settings.feishu_admin_open_ids = Settings(_env_file=None).feishu_admin_open_ids
    assert settings.admin_open_id_set == frozenset(
        value for entry in allowlist.split(",") if (value := entry.strip())
    )
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    collected = []

    async def collect(chat_id, message_id):
        collected.append((chat_id, message_id))

    monkeypatch.setattr(service, "_collect", collect)

    async def send(command):
        assert await service.handle_text_message(
            chat_id="chat", message_id=command, text=command, sender_open_id=sender_open_id,
        )
        return messenger.texts[-1][1]

    for command, expected in (
        ("/bind", "绑定为简报推送目标"),
        ("/profile 新画像", "已更新兴趣画像"),
        ("/sources disable demo", "已禁用"),
        ("/prefix 前缀", "已设置回复前缀"),
        ("/collect", "正在触发采集"),
    ):
        reply = await send(command)
        assert (expected if allowed else "该操作仅限管理员执行。") in reply
    await asyncio.gather(*service._background_tasks)
    assert collected == ([("chat", "/collect")] if allowed else [])
    assert db.get_app_setting(FEISHU_DIGEST_CHAT_KEY) == ("chat" if allowed else None)
    assert db.get_app_setting(PROFILE_OVERRIDE_KEY) == ("新画像" if allowed else None)
    assert db.get_app_setting(FEISHU_REPLY_PREFIX_KEY) == ("前缀" if allowed else None)
    assert db.get_source_enabled_overrides() == ({"demo": False} if allowed else {})

    if not allowed:
        db.set_app_setting(FEISHU_DIGEST_CHAT_KEY, "admin-chat")
    for command in (
        "/unbind", "/sources enable demo", "/sources reset demo", "/prefix off", "/prefix clear"
    ):
        reply = await send(command)
        assert ("该操作仅限管理员执行。" in reply) == (not allowed)
    assert db.get_app_setting(FEISHU_DIGEST_CHAT_KEY) == (None if allowed else "admin-chat")


async def test_non_admin_read_commands_and_agent_tool_isolation(workspace):
    db, settings, [note, _] = workspace
    settings.feishu_admin_open_ids = "ou_admin"
    db.set_app_setting(PROFILE_OVERRIDE_KEY, "管理员画像")
    db.set_app_setting(FEISHU_REPLY_PREFIX_KEY, "前缀")
    db.set_source_enabled(SourceConfig(id="demo", name="Demo", type="rss"), False)
    with settings.sources_config.open("a", encoding="utf-8") as file:
        file.write("  - id: fresh\n    name: Fresh\n    type: rss\n")
    router = ScriptedRouter([
        call_chunks("update_profile", '{"content":"Guest profile"}', "profile"),
        call_chunks("manage_sources", '{"action":"enable","source_id":"demo"}', "enable"),
        call_chunks("manage_sources", '{"action":"disable","source_id":"fresh"}', "disable"),
        call_chunks("manage_sources", '{"action":"reset","source_id":"demo"}', "reset"),
        call_chunks("manage_sources", '{"action":"list"}', "list"),
        call_chunks(
            "record_feedback", json.dumps({"doc_id": note.doc_id, "action": "like"}), "feedback"
        ),
        [choice({"content": "这是正常问答。"}, "stop")],
    ])
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=router)

    for command, expected in (
        ("/status", "Xclaw 状态"), ("/profile", "管理员画像"), ("/prefix", "前缀"),
        ("/sources", "Demo · 已禁用\n- fresh · Fresh · 已启用"),
    ):
        assert await service.handle_text_message(
            chat_id="chat", message_id=command, text=command, sender_open_id="ou_guest"
        )
        assert expected in messenger.texts[-1][1]

    assert await service.handle_text_message(
        chat_id="chat", message_id="question", text="你好", sender_open_id="ou_guest"
    )
    tools = {tool["function"]["name"]: tool["function"] for tool in router.requests[0][1]["tools"]}
    assert "update_profile" not in tools
    assert "ingest_url" not in tools
    assert tools["manage_sources"]["parameters"]["properties"]["action"]["const"] == "list"
    assert {
        "search_knowledge", "get_document", "ask_knowledge_base", "list_recent_items",
        "get_system_status", "read_profile", "web_search", "read_url", "github_repo_updates",
        "record_feedback", "create_watch_job", "list_watch_jobs", "manage_watch_job",
        "update_watch_job", "summarize_recent_chat",
    } <= tools.keys()
    results = [json.loads(messages[-1]["content"]) for messages, _ in router.requests[1:]]
    assert [result["ok"] for result in results] == [False, False, False, False, True, True]
    assert results[0]["error"] == "Unknown tool: update_profile"
    assert [(row["id"], row["enabled"]) for row in results[4]["result"]] == [
        ("demo", False), ("fresh", True),
    ]
    assert db.get_app_setting(PROFILE_OVERRIDE_KEY) == "管理员画像"
    assert db.get_source_enabled_overrides() == {"demo": False}
    assert db.get_stats()["sources_count"] == 1
    assert db.get_feedback_scores([note.doc_id]) == {note.doc_id: 1}
    assert messenger.replies[-1][1]["elements"][-1]["content"] == "这是正常问答。"

    admin_router = ScriptedRouter([
        call_chunks("update_profile", '{"content":"新管理员画像"}', "profile"),
        call_chunks("manage_sources", '{"action":"enable","source_id":"demo"}', "enable"),
        [choice({"content": "已更新。"}, "stop")],
    ])
    admin_service = FeishuBotService(db, settings, messenger, router=admin_router)
    assert await admin_service.handle_text_message(
        chat_id="chat", message_id="admin-question", text="更新设置", sender_open_id="ou_admin"
    )
    assert db.get_app_setting(PROFILE_OVERRIDE_KEY) == "新管理员画像"
    assert db.get_source_enabled_overrides() == {"demo": True}


async def test_feishu_guest_cannot_archive_or_download_attachment(workspace, monkeypatch):
    db, settings, _ = workspace
    settings.feishu_admin_open_ids = "ou_admin"
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=ScriptedRouter([]))
    download = Mock()
    archive = AsyncMock()
    monkeypatch.setattr(messenger, "download_message_resource", download, raising=False)
    monkeypatch.setattr(service, "_ingest", archive)
    monkeypatch.setattr(service, "_ingest_pdf", archive)

    sender = {"chat_id": "chat", "sender_open_id": "ou_guest"}
    for accepted in (True, False):
        assert await service.handle_text_message(
            **sender, message_id="command", text="/ingest https://example.test/guide",
        ) is accepted
        assert await service.handle_file_message(
            **sender, message_id="file", file_key="offline-key", file_name="guide.pdf",
        ) is accepted

    await service.drain()
    assert messenger.texts == [
        ("command", "该操作仅限管理员执行。"), ("file", "该操作仅限管理员执行。"),
    ]
    download.assert_not_called()
    archive.assert_not_called()
    assert not messenger.cards and not messenger.replies


async def test_feishu_guest_bare_link_is_read_only(workspace, monkeypatch):
    db, settings, _ = workspace
    settings.feishu_admin_open_ids = "ou_admin"
    url = "https://example.test/guide"
    router = ScriptedRouter([
        call_chunks("ingest_url", json.dumps({"url": url}), "archive"),
        call_chunks("read_url", json.dumps({"url": url}), "read-url"),
        [choice({"content": "这是测试指南。"}, "stop")],
    ])
    fetch = AsyncMock(
        return_value=FetchedPage(url, "测试指南", "摘要", "正文", SourceType.RSS, [], None)
    )
    archive = AsyncMock()
    monkeypatch.setattr("xclaw.tools.web.fetch_url_content", fetch)
    monkeypatch.setattr(core, "ingest_url", archive)
    monkeypatch.setattr("xclaw.tools.web.ingest_url", archive)
    vault = MarkdownVault(settings.vault_dir)
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=router, vault=vault)
    stats = db.get_stats()
    vault_files = sorted(settings.vault_dir.rglob("*.md"))

    assert await service.handle_text_message(
        chat_id="chat", message_id="link", text=url, sender_open_id="ou_guest",
    )
    await service.drain()
    denied_tool = json.loads(router.requests[1][0][-1]["content"])
    assert denied_tool["error"] == "Unknown tool: ingest_url"
    fetch.assert_awaited_once_with(url, settings=settings, db=db)
    archive.assert_not_called()
    assert db.get_stats() == stats
    assert sorted(settings.vault_dir.rglob("*.md")) == vault_files
    assert not messenger.texts and not messenger.cards
    assert messenger.replies[-1][1]["elements"][-1]["content"] == "这是测试指南。"


@pytest.mark.parametrize("outcome", ["notes", "empty", "busy", "source-error"])
async def test_collect_acknowledges_before_bounded_background_run(
    workspace, monkeypatch, outcome, source_errors
):
    db, settings, notes = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    started, release = asyncio.Event(), asyncio.Event()
    answering, finish_answer = asyncio.Event(), asyncio.Event()

    async def run_agent(chat_id, question, **kwargs):
        answering.set()
        await finish_answer.wait()
        return "Chat reply"

    async def run_once(self, *, limit, handle_signals):
        assert limit == 10 and handle_signals is False
        assert messenger.texts == [("collect", "正在触发采集与情报漏斗，完成后自动推送结果...")]
        started.set()
        await release.wait()
        if outcome == "busy":
            raise HeartbeatBusy("offline busy")
        if outcome == "source-error":
            return replace(digest([]), source_errors=source_errors)
        return digest(notes if outcome == "notes" else [])

    monkeypatch.setattr(Heartbeat, "run_once", run_once)
    monkeypatch.setattr(service, "_run_agent", run_agent)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        group.create_task(service.handle_text_message(chat_id="chat", message_id="chat", text="hi"))
        await answering.wait()
        assert await service.handle_text_message(
            chat_id="chat", message_id="collect", text="/collect"
        )
        await started.wait()
        [task] = service._background_tasks
        assert not messenger.cards and not messenger.replies
        release.set()
        await task
        finish_answer.set()
    if outcome == "notes":
        [(target, card)] = messenger.cards
        assert target == "chat" and "2 篇新笔记" in card["header"]["title"]["content"]
    elif outcome == "source-error":
        [(target, card)] = messenger.cards
        assert target == "chat" and "信源采集异常告警" in card["header"]["title"]["content"]
    else:
        assert not messenger.cards
        assert ("没有新增" if outcome == "empty" else "正在运行") in messenger.texts[-1][1]


def test_agent_card_truncates_long_markdown():
    text = "代码如下\n\n```python\n" + "中" * 5000 + "\n```"
    card = feishu.build_agent_reply_card(text)
    body = card["elements"][0]["content"]
    assert len(body) <= 3500 and body.endswith("\n```\n\n…")


async def test_card_feedback_is_idempotent_and_shifts_retrieval_and_l1(workspace):
    db, settings, [first, second] = workspace
    retriever = HybridRetriever(db, settings)
    assert (await retriever.search("cursor"))[0].doc_id == first.doc_id
    service = FeishuBotService(db, settings, Messenger())
    for action, note in (("dislike", first), ("like", second)):
        payload = {"action": action, "doc_id": note.doc_id}
        toast = service.handle_card_action(
            payload, chat_id="chat", open_id="ou_test", event_id=f"evt-{action}"
        )
        assert toast.toast_type == "success" and note.doc_id in toast.content
        restarted = FeishuBotService(db, settings, Messenger())
        assert (
            restarted.handle_card_action(
                payload,
                chat_id="chat",
                open_id="ou_test",
                event_id=f"evt-{action}",
            ).toast_type
            == "success"
        )

    hits = await retriever.search("cursor")
    assert [(hit.doc_id, hit.feedback_net) for hit in hits] == [
        (second.doc_id, 1),
        (first.doc_id, -1),
    ]
    assert db.recent_feedback_examples() == [
        {"action": "dislike", "title": first.title, "note": "feishu_open_id:ou_test"},
        {"action": "like", "title": second.title, "note": "feishu_open_id:ou_test"},
    ]
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT channel, raw_item_id FROM feedback_events ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [("feishu", first.raw_item_id)] * 2
    unknown = service.handle_card_action(
        {"action": "like", "doc_id": "note-missing"}, chat_id="chat"
    )
    assert unknown.toast_type == "warning"


def test_card_write_lock_returns_warning(workspace, caplog):
    db, settings, [note, _] = workspace
    service = FeishuBotService(db, settings, Messenger())
    with db.connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        toast = service.handle_card_action(
            {"action": "like", "doc_id": note.doc_id}, chat_id="chat"
        )
    assert toast.toast_type == "warning"
    assert "Could not record Feishu feedback" in caplog.text
    assert db.get_feedback_scores([note.doc_id]) == {}


async def test_deep_dive_card_callback_acknowledges_before_model_finishes(workspace, monkeypatch):
    _, settings, [note, _] = workspace
    db = Database(settings.db_path)
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    started, release = asyncio.Event(), asyncio.Event()

    async def deep_dive(doc_id):
        assert doc_id == note.doc_id
        started.set()
        await release.wait()
        return grounded_answer("Deep dive", note)

    monkeypatch.setattr(service, "_run_deep_dive", deep_dive)
    payload = {"action": "deep_dive", "doc_id": note.doc_id}
    toast = service.handle_card_action(payload, chat_id="chat", event_id="evt-dive")
    assert toast.toast_type == "info" and "正在深挖" in toast.content
    await asyncio.wait_for(started.wait(), timeout=2)
    assert not messenger.cards
    duplicate = service.handle_card_action(payload, chat_id="chat", event_id="evt-dive")
    assert "已接收" in duplicate.content
    [task] = service._background_tasks
    release.set()
    await asyncio.wait_for(task, timeout=2)
    [(target, card)] = messenger.cards
    assert target == "chat"
    assert f"[{note.doc_id}]" in card["elements"][0]["content"]
    assert not service._background_tasks


def test_push_digest_requires_notes_and_a_target(workspace):
    db, settings, notes = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    assert not service.push_digest(digest([]))
    db.set_app_setting("feishu_digest_chat_id", "bound-chat")
    assert service.push_digest(digest(notes))
    assert service.push_digest(digest(notes), chat_id="override")
    settings.feishu_default_chat_id = ""
    assert service.push_digest(digest(notes), chat_id=" ")
    db.delete_app_setting("feishu_digest_chat_id")
    assert not service.push_digest(digest(notes))
    assert [chat for chat, _ in messenger.cards] == ["default-chat", "override", "bound-chat"]


def test_push_source_alerts_sends_empty_run_to_digest_target(workspace, source_errors):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    result = replace(digest([]), source_errors=source_errors)
    db.set_app_setting(FEISHU_DIGEST_CHAT_KEY, " bound-chat ")
    assert not service.push_source_alerts(digest([]))
    assert service.push_source_alerts(result)
    assert service.push_source_alerts(result, chat_id=" override ")
    settings.feishu_default_chat_id = ""
    assert service.push_source_alerts(result, chat_id=" ")
    db.delete_app_setting(FEISHU_DIGEST_CHAT_KEY)
    assert not service.push_source_alerts(result)
    assert [target for target, _ in messenger.cards] == [
        "default-chat", "override", "bound-chat",
    ]
    card = messenger.cards[-1][1]
    assert card["header"]["template"] == "orange"
    assert card["header"]["title"]["content"] == "⚠️ 信源采集异常告警"
    content = "\n".join(element["content"] for element in card["elements"])
    assert result.run_id in content
    for source in source_errors:
        assert source["source_id"] in content and source["name"] in content
        assert source["error"][:240] in content
    assert source_errors[0]["error"] not in content


async def test_openapi_messenger_builds_send_and_reply_requests(monkeypatch):
    pytest.importorskip("lark_oapi")
    requests = []

    def take(request):
        requests.append(request)
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id="om_reply"))

    messenger = feishu.LarkAPIMessenger("cli_test", "offline")
    monkeypatch.setattr(messenger._client.im.v1.message, "create", take)
    monkeypatch.setattr(messenger._client.im.v1.message, "reply", take)
    card = {"elements": []}
    messenger.send_card("oc_test", card)
    assert messenger.reply_card("om_test", card) == "om_reply"
    messenger.reply_text("om_test", "hello")
    create, reply, plain = requests
    assert create.queries == [("receive_id_type", "chat_id")]
    assert create.body.receive_id == "oc_test"
    assert reply.paths["message_id"] == plain.paths["message_id"] == "om_test"
    assert [req.body.msg_type for req in requests] == ["interactive", "interactive", "text"]
    assert [json.loads(req.body.content) for req in (create, reply)] == [card, card]
    assert json.loads(plain.body.content) == {"text": "hello"}
    monkeypatch.setattr(
        messenger._client.im.v1.message, "reply", lambda _: SimpleNamespace(success=lambda: True)
    )
    assert messenger.reply_card("om_test", card) is None


async def test_openapi_messenger_builds_patch_request_and_checks_response(monkeypatch):
    pytest.importorskip("lark_oapi")
    from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

    messenger = feishu.LarkAPIMessenger("cli_test", "offline")
    card = feishu.build_thinking_card()
    requests = []

    def patch(request):
        requests.append(request)
        return SimpleNamespace(success=lambda: len(requests) == 1, code=42, msg="offline failure")

    monkeypatch.setattr(messenger._client.im.v1.message, "patch", patch)
    messenger.patch_card("om_reply", card)
    [request] = requests
    assert isinstance(request, PatchMessageRequest)
    assert request.paths["message_id"] == "om_reply"
    assert isinstance(request.body, PatchMessageRequestBody)
    assert request.body.content == json.dumps(card, ensure_ascii=False)
    with pytest.raises(RuntimeError, match="Feishu patch_card failed: code=42 msg=offline failure"):
        messenger.patch_card("om_reply", card)


@pytest.mark.parametrize(("filename", "limit"), [
    ("scan.pdf", 10 * 1024 * 1024),
    ("sheet.xlsx", 10 * 1024 * 1024),
    ("notes.md", 2 * 1024 * 1024),
])
async def test_feishu_preflights_event_file_size_before_sdk_download(
    workspace, filename, limit,
):
    pytest.importorskip("lark_oapi")
    db, settings, _ = workspace
    lark, _, toast_response = await feishu._load_feishu_sdk()
    messenger = Messenger()
    messenger.download_message_resource = Mock(side_effect=IngestError("download attempted"))
    service = FeishuBotService(db, settings, messenger)
    reporter = feishu.BotRuntimeReporter(settings.data_dir, "feishu")
    client = feishu.build_feishu_ws_client(
        lark, toast_response, "app", "offline", service, reporter,
    )

    async def dispatch(message_id, size):
        client._event_handler._do_without_validation(json.dumps({
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1", "event_id": message_id},
            "event": {"message": {
                "message_id": message_id, "chat_id": "chat", "message_type": "file",
                "content": json.dumps({
                    "file_key": "key", "file_name": filename, "file_size": size,
                }),
            }},
        }).encode())
        await service.drain()

    await dispatch("oversized", limit + 1)
    assert messenger.texts == [("oversized", f"附件超过大小限制（{limit} 字节）。")]
    messenger.download_message_resource.assert_not_called()
    await dispatch("exact-limit", limit)
    messenger.download_message_resource.assert_called_once_with(
        "exact-limit", "key", max_bytes=limit,
    )


@pytest.mark.parametrize("size", [None, True, "900000000", -1, 0, 3.5])
def test_feishu_ignores_invalid_event_file_size(size):
    assert feishu._extract_feishu_file(json.dumps({
        "file_key": " key ", "file_name": " example.txt ", "file_size": size,
    })) == ("key", "example.txt", None)


async def test_feishu_drops_new_inbound_events_at_capacity(workspace, monkeypatch, caplog):
    pytest.importorskip("lark_oapi")
    db, settings, _ = workspace
    lark, _, toast_response = await feishu._load_feishu_sdk()
    service = FeishuBotService(db, settings, Messenger())
    reporter = feishu.BotRuntimeReporter(settings.data_dir, "feishu")
    client = feishu.build_feishu_ws_client(
        lark, toast_response, "app", "offline", service, reporter,
    )
    release_messages = asyncio.Event()
    release_scheduler = asyncio.Event()
    handled = []

    async def handle(*, message_id, **kwargs):
        handled.append(message_id)
        await release_messages.wait()

    def dispatch(message_id, kind="text"):
        client._event_handler._do_without_validation(json.dumps({
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1", "event_id": message_id},
            "event": {"message": {
                "message_id": message_id, "chat_id": "chat", "message_type": kind,
                "content": json.dumps({"text": "offline message"}),
            }},
        }).encode())

    monkeypatch.setattr(service, "handle_text_message", handle)
    monkeypatch.setattr(service, "handle_unsupported_media", handle)
    scheduler = service._schedule(release_scheduler.wait())
    accepted = [f"message-{index}" for index in range(feishu._MAX_EVENT_TASKS - 1)]
    try:
        for message_id in accepted:
            dispatch(message_id)
        dispatch("audio", "audio")
        dispatch("overflow")
        release_messages.set()
        await asyncio.gather(*(service._background_tasks - {scheduler}))
        assert handled == [*accepted, "audio"]
        assert not scheduler.done()
        warning = "Dropping Feishu message because event workers are busy"
        assert ("xclaw.channels.feishu", 30, warning) in caplog.record_tuples
        dispatch("after-capacity")
        await asyncio.gather(*(service._background_tasks - {scheduler}))
        assert handled[-1] == "after-capacity"
    finally:
        release_messages.set()
        release_scheduler.set()
        await service.drain()


@pytest.mark.parametrize("heartbeat_mode", ["disabled", "normal", "retry"])
def test_websocket_dispatch_and_signal_shutdown(
    workspace, monkeypatch, heartbeat_mode, source_errors, caplog
):
    db, settings, [note, _] = workspace
    with_heartbeat = heartbeat_mode != "disabled"
    settings.feishu_app_id = "cli_offline"
    settings.feishu_app_secret = "offline"
    settings.feishu_transport = "sdk"
    settings.feishu_admin_open_ids = "ou_admin"
    messenger = Messenger()
    monkeypatch.setattr(
        messenger, "download_message_resource", lambda *args, **kwargs: b"image", raising=False,
    )
    calls = []
    scheduler_calls = []
    heartbeat_error = RuntimeError("offline heartbeat scheduler failure")
    recorded_errors = []
    watch_job = db.create_watch_job(
        chat_id="job-chat", kind="reminder", title="Test", query_or_message="Reminder",
        schedule_kind="once", schedule_value="2000-01-01T09:00",
        next_run_at="2000-01-01T01:00:00+00:00",
    )

    # Import the SDK on an owned loop, as the server does.
    async def import_sdk():
        return pytest.importorskip("lark_oapi.ws.client")

    sdk_ws = asyncio.run(import_sdk())
    original_handler = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(feishu, "LarkAPIMessenger", lambda *a, **kw: messenger)

    async def run_heartbeat(
        self, *, interval_minutes, on_result, handle_signals, lock_between_runs
    ):
        assert interval_minutes == 5 and handle_signals is False
        assert lock_between_runs is False
        if heartbeat_mode == "retry" and not calls:
            calls.append("heartbeat-failed")
            raise heartbeat_error
        try:
            await on_result(replace(digest([note]), source_errors=source_errors))
            await on_result(replace(digest([]), source_errors=source_errors))
            calls.append("heartbeat")
            await asyncio.Future()
        finally:
            calls.append("heartbeat-cancelled")

    monkeypatch.setattr(Heartbeat, "run_forever", run_heartbeat)
    if heartbeat_mode == "retry":
        original_sleep = asyncio.sleep
        original_record_error = feishu.BotRuntimeReporter.record_error

        async def sleep(seconds, *args, **kwargs):
            if seconds == 300:
                calls.append(("heartbeat-sleep", seconds))
                return
            return await original_sleep(seconds, *args, **kwargs)

        def record_error(self, error):
            recorded_errors.append(error)
            calls.append("heartbeat-error-recorded")
            original_record_error(self, error)

        monkeypatch.setattr(feishu.asyncio, "sleep", sleep)
        monkeypatch.setattr(feishu.BotRuntimeReporter, "record_error", record_error)

    async def run_watch_scheduler(self):
        try:
            assert await self.tick() == 1
            scheduler_calls.append("started")
            await asyncio.Future()
        finally:
            scheduler_calls.append("cancelled")

    monkeypatch.setattr(feishu.WatchScheduler, "run_forever", run_watch_scheduler)

    async def disconnect(self):
        assert not self._auto_reconnect
        calls.append("disconnect")

    def start(self):
        async def dispatch():
            client = self._event_handler

            def event(event_type, event_id, payload):
                return json.dumps(
                    {
                        "schema": "2.0",
                        "header": {"event_type": event_type, "event_id": event_id},
                        "event": payload,
                    }
                ).encode()

            action = event(
                "card.action.trigger",
                "evt",
                {
                    "context": {"open_chat_id": "chat"},
                    "action": {"value": {"action": "like", "doc_id": note.doc_id}},
                },
            )
            assert client._do_without_validation(action).toast.type == "success"
            text = event(
                "im.message.receive_v1",
                "evt-msg",
                {
                    "message": {
                        "message_type": "text",
                        "message_id": "om_test",
                        "chat_id": "chat",
                        "content": json.dumps({"text": "@_user_1 /status"}),
                    },
                },
            )
            client._do_without_validation(text)
            for open_id in ("ou_admin", "ou_guest"):
                bind = event(
                    "im.message.receive_v1",
                    f"evt-{open_id}",
                    {
                        "sender": {"sender_id": {"open_id": open_id}},
                        "message": {
                            "message_type": "text",
                            "message_id": open_id,
                            "chat_id": open_id,
                            "content": json.dumps({"text": "/bind"}),
                        },
                    },
                )
                client._do_without_validation(bind)
            for kind in ("image", "audio", "media", "file"):
                for replay in (1, 2):
                    payload = event(
                        "im.message.receive_v1", f"evt-{kind}-{replay}",
                        {"sender": {"sender_id": {"open_id": "ou_admin"}}, "message": {
                            "message_type": kind, "message_id": f"om_{kind}", "chat_id": "chat",
                            "content": json.dumps({
                                "image_key": "image_key",
                                "file_key": "file_key",
                                "file_name": "notes.zip",
                            }),
                        }},
                    )
                    client._do_without_validation(payload)
            async with asyncio.timeout(2):
                while (
                    len(messenger.texts) < 7 or not scheduler_calls
                    or (with_heartbeat and "heartbeat" not in calls)
                ):
                    await asyncio.sleep(0.001)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.Future()

        sdk_ws.loop.run_until_complete(dispatch())

    monkeypatch.setattr(sdk_ws.Client, "start", start)
    monkeypatch.setattr(sdk_ws.Client, "_disconnect", disconnect)
    feishu.run_feishu_server(
        settings, db, MarkdownVault(settings.vault_dir),
        with_heartbeat=with_heartbeat, interval_minutes=5 if with_heartbeat else None,
    )
    heartbeat_calls = ["heartbeat", "heartbeat-cancelled"] if with_heartbeat else []
    if heartbeat_mode == "retry":
        assert recorded_errors == [heartbeat_error]
        assert "Feishu heartbeat scheduler failed" in caplog.text
        heartbeat_calls[:0] = [
            "heartbeat-failed", "heartbeat-error-recorded", ("heartbeat-sleep", 300),
        ]
    assert calls == heartbeat_calls + ["disconnect"]
    assert scheduler_calls == ["started", "cancelled"]
    assert db.get_watch_job(watch_job["id"])["enabled"] == 0
    assert signal.getsignal(signal.SIGTERM) == original_handler
    assert db.get_feedback_scores([note.doc_id]) == {note.doc_id: 1}
    replies = dict(messenger.texts)
    assert "Xclaw 状态" in replies["om_test"]
    assert "已将当前会话绑定" in replies["ou_admin"]
    assert replies["ou_guest"] == "该操作仅限管理员执行。"
    assert replies["om_image"] == "图片理解尚未启用，请配置 XCLAW_VISION_API_KEY 后使用。"
    unsupported = (
        "当前已支持文本、链接、PDF、Office（.docx/.pptx/.xlsx）、TXT、Markdown 和 CSV 文档"
        "及图片分析；语音/视频暂未开启。"
    )
    for kind in ("audio", "media"):
        assert replies[f"om_{kind}"] == unsupported
    assert replies["om_file"] == (
        "目前支持 PDF、Office（.docx/.pptx/.xlsx）、TXT、Markdown（.md）和 CSV 文档附件研读入库。"
    )
    assert len(messenger.texts) == len(replies) == 7
    assert db.get_app_setting(FEISHU_DIGEST_CHAT_KEY) == "ou_admin"
    assert {target for target, _ in messenger.cards} == (
        {"job-chat", "default-chat"} if with_heartbeat else {"job-chat"}
    )
    if with_heartbeat:
        digest_card, alert_card = [
            card for target, card in messenger.cards if target == "default-chat"
        ]
        assert "部分信源采集失败" in digest_card["elements"][-1]["content"]
        assert "信源采集异常告警" in alert_card["header"]["title"]["content"]


def test_websocket_startup_error_closes_provider_and_owned_loop(workspace, monkeypatch):
    from contextlib import asynccontextmanager

    db, settings, _ = workspace
    settings.feishu_app_id = "cli_offline"
    settings.feishu_app_secret = "offline"
    settings.feishu_transport = "sdk"
    calls = []
    loops = []

    async def import_sdk():
        return pytest.importorskip("lark_oapi.ws.client")

    sdk_ws = asyncio.run(import_sdk())
    previous_loop = sdk_ws.loop

    @asynccontextmanager
    async def embeddings(*args):
        calls.append("provider-open")
        try:
            yield None
        finally:
            calls.append("provider-closed")

    def start(self):
        loops.append(sdk_ws.loop)
        raise RuntimeError("offline startup failure")

    async def disconnect(self):
        calls.append("disconnect")

    monkeypatch.setattr(feishu, "configured_embeddings", embeddings)
    monkeypatch.setattr(sdk_ws.Client, "start", start)
    monkeypatch.setattr(sdk_ws.Client, "_disconnect", disconnect)
    with pytest.raises(RuntimeError, match="Feishu WebSocket failed.*offline startup failure"):
        feishu.run_feishu_server(settings, db, MarkdownVault(settings.vault_dir))
    assert calls == ["provider-open", "disconnect", "provider-closed"]
    assert loops[0].is_closed()
    assert sdk_ws.loop is previous_loop


@pytest.mark.parametrize(
    ("message", "expected_url", "already_exists"),
    [
        ("@_user_1 https://example.test/guide", "https://example.test/guide", False),
        (
            "https://github.com/Ditbr/LLMGatewayHarness",
            "https://github.com/Ditbr/LLMGatewayHarness",
            False,
        ),
        ("/ingest https://example.test/guide", "https://example.test/guide", True),
        (
            "/ingest [指南](https://example.test/guide(v2)?a=1&b=2)分析一下",
            "https://example.test/guide(v2)?a=1&b=2",
            True,
        ),
        (
            "/ingest https://example.test/guide,分析一下。",
            "https://example.test/guide",
            True,
        ),
    ],
)
async def test_feishu_link_ingest_acknowledges_then_pushes(
    workspace, monkeypatch, message, expected_url, already_exists
):
    db, settings, [note, _] = workspace
    settings.feishu_admin_open_ids = "ou_admin"
    messenger = Messenger()
    router = object()
    service = FeishuBotService(db, settings, messenger, router=router)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def archive(url, **kwargs):
        assert url == expected_url
        assert kwargs["db"] is db and kwargs["router"] is router
        assert messenger.texts == [("link", "正在抓取并研读该链接，完成后自动推送知识卡片...")]
        started.set()
        await finish.wait()
        return IngestResult(note, already_exists, 0)

    monkeypatch.setattr(core, "ingest_url", archive)
    assert await service.handle_text_message(
        chat_id="chat", message_id="link", text=message, sender_open_id="ou_admin",
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert messenger.cards == []
        assert not await service.handle_text_message(
            chat_id="chat", message_id="link", text=message, sender_open_id="ou_admin",
        )
    finally:
        finish.set()
        await asyncio.gather(*service._background_tasks)
    [(chat_id, card)] = messenger.cards
    assert chat_id == "chat"
    assert card["header"] == feishu.build_note_card(note)["header"]
    assert ("该链接已归档" in json.dumps(card, ensure_ascii=False)) == already_exists


async def test_feishu_url_with_adjacent_chinese_routes_to_agent(workspace, monkeypatch):
    db, settings, _ = workspace
    messenger = Messenger()
    url = "https://github.com/Ditbr/LLMGatewayHarness"
    message = f"{url}分析一下"
    router = ScriptedRouter([
        call_chunks("read_url", json.dumps({"url": url}), "read-url"),
        [choice({"content": "这是一个网关测试仓库。"}, "stop")],
    ])
    service = FeishuBotService(db, settings, messenger, router=router)

    async def fetch(link, **kwargs):
        assert link == url and kwargs["settings"] is settings
        return FetchedPage(
            url, "LLMGatewayHarness", "网关测试", "说明", SourceType.GITHUB_RELEASES, [], None
        )

    monkeypatch.setattr("xclaw.tools.web.fetch_url_content", fetch)
    assert feishu._SINGLE_URL_RE.fullmatch(message) is None
    assert await service.handle_text_message(chat_id="chat", message_id="link", text=message)
    assert not service._background_tasks
    assert not messenger.texts
    assert router.requests[0][0][-1]["content"] == f"{url} 分析一下"
    result = json.loads(router.requests[1][0][-1]["content"])
    assert result["result"]["title"] == "LLMGatewayHarness"


def test_extract_feishu_text_message():
    message = "@_user_1 你好"
    assert feishu._extract_feishu_message_text("text", json.dumps({"text": message})) == message
    assert feishu._extract_feishu_message_text("text", '{"text":123}') is None
    assert feishu._extract_feishu_message_text("text", "{") is None
    assert feishu._extract_feishu_message_text("image", '{"text":"hello"}') is None


@pytest.mark.parametrize("locale_wrapped", [False, True])
def test_extract_feishu_post_message(locale_wrapped):
    url = "https://github.com/Ditbr/LLMGatewayHarness"
    post = {
        "title": "分享",
        "content": [
            [
                {"tag": "text", "text": "请把"},
                {"tag": "a", "href": url, "text": "LLMGatewayHarness"},
                {"tag": "text", "text": "分析一下"},
            ],
            [{"tag": "text", "text": "谢谢"}],
        ],
    }
    payload = {"zh_cn": post} if locale_wrapped else post
    assert (
        feishu._extract_feishu_message_text("post", json.dumps(payload))
        == f"请把 {url} 分析一下\n谢谢"
    )


async def test_feishu_ingest_usage_and_invalid_link(workspace, monkeypatch):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=object())

    async def archive(url, **kwargs):
        raise IngestError("URL must resolve only to public IP addresses")

    monkeypatch.setattr(core, "ingest_url", archive)
    await service.handle_text_message(chat_id="chat", message_id="usage", text="/ingest")
    await service.handle_text_message(chat_id="chat", message_id="blocked", text="http://127.0.0.1")
    await asyncio.gather(*service._background_tasks)
    assert messenger.texts[0] == ("usage", "用法：/ingest <URL>")
    assert messenger.texts[-1][0] == "blocked" and "public IP addresses" in messenger.texts[-1][1]
    assert not messenger.cards


async def test_feishu_web_command_and_help(workspace, monkeypatch):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger, router=object())

    async def search(query, **kwargs):
        assert query == "最新论文"
        assert kwargs["settings"] is settings
        return WebSearchResponse(
            "zero-key",
            [WebSearchHit("A paper", "https://example.test/paper", "Abstract", "arXiv")],
            "技术搜索说明",
        )

    monkeypatch.setattr(core, "web_search", search)
    for message_id, command in enumerate(("/web", "/web 最新论文", "/help")):
        assert await service.handle_text_message(
            chat_id="chat", message_id=str(message_id), text=command
        )
    assert messenger.texts == [("0", "用法：/web <关键词>")]
    [(_, card), (_, help_card)] = messenger.replies
    assert "🌐 联网检索来源" in card["header"]["title"]["content"]
    assert card["elements"][0]["text"]["content"] == "【arXiv】 A paper\nAbstract"
    assert card["elements"][1]["actions"][0]["url"] == "https://example.test/paper"
    assert "/ingest <URL>" in card["elements"][-1]["content"]
    assert "技术搜索说明" in card["elements"][-1]["content"]
    assert "/web <关键词>" in help_card["elements"][0]["content"]
    assert "直接发送单个链接" in help_card["elements"][0]["content"]


@pytest.mark.parametrize("admin_ids", ["", "ou_admin"])
async def test_feishu_agent_calls_web_search_and_ingest_tools(workspace, monkeypatch, admin_ids):
    db, settings, [note, _] = workspace
    settings.feishu_admin_open_ids = admin_ids
    messenger = Messenger()
    source_url = note.source_url
    router = ScriptedRouter([
        call_chunks("web_search", json.dumps({"query": "cursor"}), "find-web"),
        [choice({"content": f"🌐 联网检索来源 {source_url}"}, "stop")],
        call_chunks("ingest_url", json.dumps({"url": source_url}), "archive-url"),
        [choice({"content": f"已归档 [{note.doc_id}]。"}, "stop")],
    ])

    async def search(query, *, settings, max_results, time_range, db):
        assert (query, max_results, time_range) == ("cursor", 5, None)
        return WebSearchResponse(
            "tavily", [WebSearchHit("Cursor", source_url, "Replay offsets", "Tavily")]
        )

    async def archive(url, **kwargs):
        assert url == source_url and kwargs["db"] is db and kwargs["router"] is router
        return IngestResult(note, True, 0)

    monkeypatch.setattr("xclaw.tools.web.web_search", search)
    monkeypatch.setattr("xclaw.tools.web.ingest_url", archive)
    service = FeishuBotService(db, settings, messenger, router=router)
    await service.handle_text_message(chat_id="chat", message_id="search", text="联网查 cursor")
    await service.handle_text_message(
        chat_id="chat", message_id="archive", text=f"归档 {source_url}",
        sender_open_id="ou_admin" if admin_ids else "",
    )
    assert not messenger.texts
    search_payload = json.loads(router.requests[1][0][-1]["content"])
    assert search_payload["result"]["results"][0]["url"] == source_url
    archive_payload = json.loads(router.requests[3][0][-1]["content"])
    assert archive_payload["result"]["doc_id"] == note.doc_id
    assert archive_payload["result"]["already_exists"] is True
    assert "🌐 联网检索来源" in router.requests[0][0][0]["content"]
    assert len(messenger.replies) == 2


@pytest.mark.parametrize(
    ("tavily_key", "bocha_key", "expected_status"),
    [
        ("test-tavily", "test-bocha", "Tavily 全网搜索（已启用，支持中文与全网实时检索）"),
        ("", "test-bocha", "Bocha 全网搜索（已启用，支持中文与全网实时检索）"),
        ("", "", "零密钥技术搜索（arXiv / GitHub / Hacker News）"),
    ],
)
async def test_feishu_agent_prompt_requires_fresh_search(
    workspace, tavily_key, bocha_key, expected_status
):
    db, settings, _ = workspace
    settings = settings.model_copy(
        update={"tavily_api_key": tavily_key, "bocha_api_key": bocha_key}
    )
    router = ScriptedRouter([[choice({"content": "已检查。"}, "stop")]])
    service = FeishuBotService(db, settings, Messenger(), router=router)

    await service._run_agent("chat", "请再查一次。")

    prompt = router.requests[0][0][0]["content"]
    assert f"当前实时搜索后端：{expected_status}" in prompt.splitlines()
    assert "严禁依据先前对话声称工具不可用、API 密钥未配置或没有新动态。" in prompt
    assert (
        "用户询问实时新闻、最新进展、仓库更新或要求再查一次时，"
        "必须在本轮实际调用 web_search、github_repo_updates 或 search_knowledge 后再回答。"
        in prompt
    )


async def test_feishu_agent_completes_knowledge_and_web_search_in_one_turn(workspace, monkeypatch):
    db, settings, [note, _] = workspace
    local_snippet = (
        "Checkpoint 回放从最后一个已提交的游标开始，消费者只有在持久化业务结果后才提交进度。"
        "服务重启时先核对检查点和分区位置，再按原始顺序处理未确认的事件。"
        "重复事件通过业务幂等键识别。出现积压时按分区限制回放速率，避免影响在线流量。"
    )
    db.upsert_document_with_chunks(note, [local_snippet])
    web_snippet = (
        "新版回放指南建议将消费进度与业务写入放在同一个事务中。"
        "逐步扩大回放范围，并监控延迟、错误率以及每个分区的重复投递次数。"
    )
    url = "https://example.test/replay-guide"

    async def search(query, *, settings, max_results, time_range, db):
        assert (query, max_results, time_range) == ("事件流游标回放 最佳实践", 5, "week")
        hit = WebSearchHit("事件流回放指南", url, web_snippet, "Tavily")
        return WebSearchResponse("tavily", [hit])

    monkeypatch.setattr("xclaw.tools.web.web_search", search)
    answer = f"按检查点回放并对写入做幂等处理 [{note.doc_id}]。联网指南建议逐步扩大范围：{url}"
    local = call_chunks("search_knowledge", '{"query":"Checkpoint","limit":1}', "local")
    web = call_chunks(
        "web_search", '{"query":"事件流游标回放 最佳实践","time_range":"week"}', "web"
    )
    # Simulate the size of streamed Chinese reasoning that carries into the final request.
    reasoning = (
        "本地笔记已经说明如何从检查点恢复。需要联网核实当前建议，尤其是消费进度和业务写入"
        "如何保持一致，以及回放过程中如何限制流量、监测重复投递，最后综合整理两类来源。"
    )
    web[:0] = [choice({"reasoning_content": reasoning}) for _ in range(30)]
    final = [choice({"content": answer}, "stop"), {"choices": []}]
    for chunks, prompt_tokens, completion_tokens in (
        (local, 2600, 200),
        (web, 2950, 2400),
        (final, 5500, 300),
    ):
        chunks[-1]["usage"] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
    router = ScriptedRouter([local, web, final])
    service = FeishuBotService(db, settings, Messenger(), router=router)

    question = "结合本地笔记和最新资料，总结游标回放的最佳实践。"
    assert await service._run_agent("chat", question) == answer
    (_, first_options), (second_messages, _), (third_messages, _) = router.requests
    assert len(first_options["tools"]) == 26
    assert all(options["tools"] == first_options["tools"] for _, options in router.requests)
    local_result = json.loads(second_messages[-1]["content"])
    assert local_result["result"][0]["snippet"] == local_snippet
    web_result = json.loads(third_messages[-1]["content"])
    assert web_result["result"]["results"][0]["snippet"] == web_snippet


async def test_feishu_agent_synthesizes_large_search_results_on_last_step(workspace, monkeypatch):
    db, settings, _ = workspace
    query = "google-gemini gemini-cli"
    snippet = "这是关于命令行工具的搜索摘要。" * 15
    hits = [
        WebSearchHit(f"Repository {index}", f"https://example.test/{index}", snippet, "GitHub")
        for index in range(5)
    ]

    async def search(query, *, settings, max_results, time_range, db):
        assert (query, max_results, time_range) == ("google-gemini gemini-cli", 5, None)
        return WebSearchResponse("zero-key", hits)

    monkeypatch.setattr("xclaw.tools.web.web_search", search)
    monkeypatch.setattr(core, "_FEISHU_AGENT_MAX_STEPS", 2)
    answer = f"可参考这个仓库：{hits[0].url}"
    router = ScriptedRouter([
        call_chunks("web_search", json.dumps({"query": query}), "web"),
        [choice({"content": answer}, "stop")],
    ])
    service = FeishuBotService(db, settings, Messenger(), router=router)

    assert await service._run_agent("chat", "联网查找 Gemini CLI。") == answer
    (first_messages, first_options), (final_messages, final_options) = router.requests
    prompt = first_messages[0]["content"]
    assert "2–5 个关键词，例如 google-gemini gemini-cli" in prompt
    assert "通常调用工具 1–2 次" in prompt
    assert "tools" in first_options
    assert "tools" not in final_options
    tool_message = next(message for message in final_messages if message["role"] == "tool")
    assert 2400 < len(tool_message["content"].encode("utf-8")) < 8000
    results = json.loads(tool_message["content"])["result"]["results"]
    assert [result["url"] for result in results] == [hit.url for hit in hits]
    assert all(result["snippet"] == snippet for result in results)


async def test_watch_slash_commands_and_chat_ownership(workspace, monkeypatch):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(job):
        assert job["chat_id"] == "chat" and job["query_or_message"] == "LangGraph 新动态"
        started.set()
        await release.wait()
        return {"elements": []}

    monkeypatch.setattr(service._watch_scheduler, "execute_job", execute)

    async def send(text, chat_id="chat"):
        message_id = str(len(messenger.texts) + len(messenger.replies))
        assert await service.handle_text_message(chat_id=chat_id, message_id=message_id, text=text)

    await send("/jobs")
    assert "暂无任务" in messenger.replies[-1][1]["elements"][0]["content"]
    await send("/remind 24:00 Invalid")
    assert "HH:MM" in messenger.texts[-1][1]
    await send("/watch mon 09:00")
    usage = messenger.texts[-1][1]
    assert "用法" in usage and "1–31 HH:MM" in usage and "LAST HH:MM" in usage
    await send("/remind 09:00 Send application", chat_id="")
    assert "chat_id" in messenger.texts[-1][1]

    await send("/remind 09:00 Send application")
    await send("/watch mon 09:00 LangGraph 新动态")
    future = datetime.now(resolve_timezone(DEFAULT_TIMEZONE)) + timedelta(days=1)
    await send(f"/remind {future:%Y-%m-%dT%H:%M} One-time reminder")
    reminder, watch, once = db.list_watch_jobs("chat")
    assert (reminder["kind"], reminder["schedule_kind"]) == ("reminder", "daily")
    assert (watch["kind"], watch["schedule_kind"], watch["schedule_value"]) == (
        "watch", "weekly", "MON 09:00",
    )
    assert once["schedule_kind"] == "once"
    assert f"#{once['id']}" in messenger.texts[-1][1]
    assert f"{future:%Y-%m-%d %H:%M}" in messenger.texts[-1][1]

    for command in ("/runjob", "/unjob"):
        await send(f"{command} {watch['id']}", chat_id="foreign")
        assert "未找到" in messenger.texts[-1][1]
    assert not messenger.cards and not service._background_tasks

    await send(f"/runjob {watch['id']}")
    assert "正在执行" in messenger.texts[-1][1]
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert not messenger.cards
    finally:
        release.set()
        await asyncio.gather(*service._background_tasks)
    assert messenger.cards == [("chat", {"elements": []})]
    assert db.get_watch_job(watch["id"]) == watch

    db.set_watch_job_enabled(reminder["id"], False)
    await send("/jobs")
    body = json.dumps(messenger.replies[-1][1], ensure_ascii=False)
    assert "已暂停" in body and "LangGraph 新动态" in body and "One-time reminder" in body
    await send("/jobs", chat_id="foreign")
    assert "暂无任务" in messenger.replies[-1][1]["elements"][0]["content"]
    await send(f"/unjob {watch['id']}")
    assert "已删除" in messenger.texts[-1][1]
    assert db.get_watch_job(watch["id"]) is None
    await send("/help")
    help_body = messenger.replies[-1][1]["elements"][0]["content"]
    assert all(cmd in help_body for cmd in ("/jobs", "/remind", "/watch", "/runjob", "/unjob"))
    assert "明天早上 9 点" in help_body
    assert "`15 09:00` / `LAST 09:00`（每月）" in help_body
    assert not db.list_recent_chat_messages("chat")


async def test_monthly_watch_slash_commands_and_jobs_card(workspace):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)

    examples = [
        ("/remind 01 09:00 Review notes", "reminder", "1 09:00", "Review notes"),
        ("/remind 15 09:00 Send update", "reminder", "15 09:00", "Send update"),
        ("/watch 31 08:30 Project updates", "watch", "31 08:30", "Project updates"),
        ("/watch lAsT 19:45 月度动态", "watch", "LAST 19:45", "月度动态"),
    ]
    for index, (command, _, _, _) in enumerate(examples):
        handled = await service.handle_text_message(
            chat_id="chat", message_id=str(index), text=command,
        )
        assert handled and "已创建任务" in messenger.texts[-1][1]
    jobs = db.list_watch_jobs("chat")
    assert len(jobs) == len(examples)
    for job, (_, kind, value, message) in zip(jobs, examples, strict=True):
        assert (job["kind"], job["schedule_kind"]) == (kind, "monthly")
        assert (job["schedule_value"], job["query_or_message"]) == (value, message)

    assert await service.handle_text_message(chat_id="chat", message_id="jobs", text="/jobs")
    elements = messenger.replies[-1][1]["elements"]
    rows = [element["text"]["content"] for element in elements if element["tag"] == "div"]
    for row, (_, _, value, message) in zip(rows, examples, strict=True):
        assert f"每月 {value}" in row and message in row
    action_rows = [element["actions"] for element in elements if element["tag"] == "action"]
    for actions, job in zip(action_rows, jobs, strict=True):
        assert {"action": "pause_job", "job_id": job["id"]} in [
            button["value"] for button in actions
        ]


async def test_watch_card_actions_validate_ownership_and_deduplicate_run(workspace, monkeypatch):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    job = db.create_watch_job(
        chat_id="owner", kind="watch", title="Topic", query_or_message="topic",
        schedule_kind="daily", schedule_value="09:00",
        next_run_at="2099-01-01T01:00:00+00:00",
    )
    calls = []

    async def execute(job):
        calls.append(job["id"])
        return {"elements": []}

    monkeypatch.setattr(service._watch_scheduler, "execute_job", execute)
    for action in ("pause_job", "delete_job", "run_job"):
        for invalid in (None, True, 1.5, 0, "no", 2**63):
            toast = service.handle_card_action(
                {"action": action, "job_id": invalid}, chat_id="owner"
            )
            assert toast.toast_type == "warning" and "正整数" in toast.content
        for chat in ("foreign", ""):
            toast = service.handle_card_action(
                {"action": action, "job_id": job["id"]}, chat_id=chat
            )
            assert toast.toast_type == "warning"
    assert db.get_watch_job(job["id"]) == job and not service._background_tasks

    payload = {"action": "run_job", "job_id": str(job["id"])}
    assert service.handle_card_action(payload, chat_id="owner", event_id="run").toast_type == "info"
    assert "已接收" in service.handle_card_action(payload, chat_id="owner", event_id="run").content
    await asyncio.gather(*service._background_tasks)
    assert calls == [job["id"]] and messenger.cards == [("owner", {"elements": []})]

    for action, message in (("pause_job", "已暂停"), ("delete_job", "已删除")):
        toast = service.handle_card_action({"action": action, "job_id": job["id"]}, chat_id="owner")
        assert toast.toast_type == "success" and message in toast.content
        if action == "pause_job":
            assert not db.get_watch_job(job["id"])["enabled"]
    assert db.get_watch_job(job["id"]) is None


async def test_watch_card_actions_require_admin_or_creator(workspace, monkeypatch):
    db, settings, _ = workspace
    settings.feishu_admin_open_ids = "admin"
    service = FeishuBotService(db, settings, Messenger())
    execute = AsyncMock(return_value={"elements": []})
    monkeypatch.setattr(service._watch_scheduler, "execute_job", execute)

    for creator, actor, error in (
        ("admin", "member", "仅限管理员"),
        (None, "", "仅限管理员"),
        ("owner", "member", "自己创建的定时任务"),
    ):
        job = db.create_watch_job(
            chat_id="group", kind="reminder", title="Reminder", query_or_message="Reminder",
            schedule_kind="daily", schedule_value="09:00",
            next_run_at="2099-01-01T01:00:00+00:00", created_by=creator,
        )
        for action in ("run_job", "pause_job", "delete_job"):
            toast = service.handle_card_action(
                {"action": action, "job_id": job["id"]}, chat_id="group", open_id=actor,
            )
            assert toast.toast_type == "warning" and error in toast.content
            assert db.get_watch_job(job["id"]) == job
        execute.assert_not_awaited()
        assert not service._background_tasks

    for actor in ("owner", "admin"):
        toast = service.handle_card_action(
            {"action": "run_job", "job_id": job["id"]}, chat_id="group", open_id=actor,
        )
        assert toast.toast_type == "info"
        await service.drain()
    assert execute.await_count == 2
    toast = service.handle_card_action(
        {"action": "delete_job", "job_id": job["id"]}, chat_id="group", open_id="owner",
    )
    assert toast.toast_type == "success" and db.get_watch_job(job["id"]) is None


async def test_agent_creates_natural_language_jobs_with_local_time(workspace):
    db, settings, _ = workspace
    now = datetime.now(resolve_timezone(DEFAULT_TIMEZONE))
    tomorrow = (now + timedelta(days=1)).date().isoformat()
    once = {
        "kind": "reminder", "title": "投递简历", "query_or_message": "投递简历",
        "schedule_kind": "once", "schedule_value": f"{tomorrow}T09:00",
    }
    daily = {
        "kind": "watch", "title": "LangGraph", "query_or_message": "LangGraph 最新动态",
        "schedule_kind": "daily", "schedule_value": "09:00",
    }
    monthly = {
        "kind": "reminder", "title": "月度回顾", "query_or_message": "回顾本月笔记",
        "schedule_kind": "monthly", "schedule_value": "LAST 09:00",
    }
    router = ScriptedRouter([
        call_chunks("create_watch_job", json.dumps(once), "remind"),
        [choice({"content": "已创建提醒。"}, "stop")],
        call_chunks("create_watch_job", json.dumps(daily), "watch"),
        [choice({"content": "已创建主题关注。"}, "stop")],
        call_chunks("create_watch_job", json.dumps(monthly), "monthly"),
        [choice({"content": "已创建月度提醒。"}, "stop")],
    ])
    service = FeishuBotService(db, settings, Messenger(), router=router)
    prompts = (
        "明天早上 9 点提醒我投递简历", "每天 9 点关注 LangGraph 最新动态",
        "每月最后一天早上 9 点提醒我回顾本月笔记",
    )
    for index, prompt in enumerate(prompts):
        await service.handle_text_message(chat_id="chat", message_id=str(index), text=prompt)

    jobs = db.list_watch_jobs("chat")
    assert [(job["kind"], job["schedule_value"]) for job in jobs] == [
        ("reminder", once["schedule_value"]), ("watch", daily["schedule_value"]),
        ("reminder", monthly["schedule_value"]),
    ]
    for index in (0, 2, 4):
        prompt = router.requests[index][0][0]["content"]
        assert "当前北京时间：" in prompt and f"(周{'一二三四五六日'[now.weekday()]})" in prompt
        assert "每月用 monthly（1–31 HH:MM 或 LAST HH:MM，小月自动落到月末）。" in prompt
        result = json.loads(router.requests[index + 1][0][-1]["content"])
        assert result["ok"] and result["result"]["next_run_local"].endswith("09:00")


@pytest.mark.parametrize(
    ("filename", "outcome"),
    [
        ("Guide.PDF", "new"),
        ("Guide.PDF", "duplicate"),
        ("Guide.PDF", "download_error"),
        ("Guide.PDF", "ingest_error"),
        ("Guide.docx", "new"),
        ("Guide.PPTX", "duplicate"),
        ("Guide.xlsx", "new"),
        ("Guide.DOCX", "ingest_error"),
        ("Guide.csv", "new"),
        ("Guide.TXT", "new"),
        ("Guide.Md", "new"),
        ("Guide.MARKDOWN", "new"),
        ("Guide.txt", "ingest_error"),
        ("Guide.md", "no_chat"),
        ("Guide.md", "delivery_error"),
    ],
)
async def test_feishu_file_message_acks_before_background_ingest(
    workspace, monkeypatch, caplog, filename, outcome,
):
    db, settings, [note, _] = workspace
    settings.feishu_admin_open_ids = "ou_admin"
    messenger = Messenger()
    router = ScriptedRouter([])
    service = FeishuBotService(db, settings, messenger, router=router)
    download_calls = []
    archive_calls = []
    if filename.lower().endswith(".pdf"):
        label = "PDF"
        archive_function = "ingest_pdf_bytes"
        size_mib = 10
        acknowledgement = (
            "正在下载并研读 PDF 文档（若为扫描件或导图将自动启用视觉 OCR），"
            "完成后自动推送知识卡片..."
        )
    elif filename.lower().endswith((".docx", ".pptx", ".xlsx")):
        label = "Office 文档"
        archive_function = "ingest_office_bytes"
        size_mib = 10
        acknowledgement = "正在下载并研读 Office 文档（Word/PPT/Excel），完成后自动推送知识卡片..."
    else:
        label = "文本文档"
        archive_function = "ingest_text_bytes"
        size_mib = 2
        acknowledgement = "正在下载并研读文本文档，完成后自动推送知识卡片..."

    def download(message_id, file_key, *, max_bytes):
        assert (message_id, acknowledgement) in messenger.texts
        assert max_bytes == size_mib * 1024 * 1024
        download_calls.append((message_id, file_key))
        if outcome == "download_error":
            raise IngestError("附件过大")
        return b"mock document"

    async def archive(data, filename, **kwargs):
        assert kwargs["db"] is db and kwargs["router"] is router
        archive_calls.append((data, filename))
        if outcome == "ingest_error":
            raise IngestError("无法解析文档")
        return IngestResult(note, outcome == "duplicate", 0)

    def send_card(chat_id, card):
        assert db.list_recent_chat_messages(chat_id) == []
        if outcome == "delivery_error":
            raise RuntimeError("card delivery failed")
        messenger.cards.append((chat_id, card))

    monkeypatch.setattr(messenger, "download_message_resource", download, raising=False)
    monkeypatch.setattr(core, archive_function, archive)
    monkeypatch.setattr(messenger, "send_card", send_card)
    chat_id = "" if outcome == "no_chat" else "chat"
    kwargs = dict(
        chat_id=chat_id, message_id="attachment", file_key="key", file_name=filename,
        sender_open_id="ou_admin",
    )
    assert await service.handle_file_message(**kwargs)
    assert messenger.texts == [("attachment", acknowledgement)]
    assert not await service.handle_file_message(**kwargs)
    tasks = tuple(service._background_tasks)
    if outcome == "delivery_error":
        with pytest.raises(RuntimeError, match="card delivery failed"):
            await asyncio.gather(*tasks)
    else:
        await asyncio.gather(*tasks)
    assert download_calls == [("attachment", "key")]
    assert archive_calls == ([] if outcome == "download_error" else [(b"mock document", filename)])
    if outcome in {"download_error", "ingest_error"}:
        error = "附件过大" if outcome == "download_error" else "无法解析文档"
        assert ("attachment", f"{label} 归档失败：{error}") in messenger.texts
        assert ("xclaw.channels.core", 30, f"Feishu {label} ingest failed: {error}") in (
            caplog.record_tuples
        )
        assert not messenger.cards
    elif outcome == "no_chat":
        [(target, card)] = messenger.replies
        assert target == "attachment" and note.title in card["header"]["title"]["content"]
    elif outcome != "delivery_error":
        [(chat_id, card)] = messenger.cards
        assert chat_id == "chat" and note.title in card["header"]["title"]["content"]
        assert ("已归档" in card["elements"][0]["content"]) == (outcome == "duplicate")

    expected_turn = []
    if outcome in {"new", "duplicate"}:
        expected_turn = [
            {"role": "user", "content": f"[文档] {filename}"},
            {
                "role": "assistant",
                "content": f"已研读归档《{note.title}》（`{note.doc_id}`）。\n\n{note.summary}",
            },
        ]
    assert db.list_recent_chat_messages(chat_id) == expected_turn


@pytest.mark.parametrize(
    ("filename", "reply"),
    [
        (
            "Guide.zip",
            "目前支持 PDF、Office（.docx/.pptx/.xlsx）、TXT、Markdown（.md）和 CSV"
            " 文档附件研读入库。",
        ),
        *[
            (
                f"Guide.{suffix}",
                "暂不支持旧版二进制 Office 格式（.doc/.ppt/.xls），"
                "请另存为 .docx/.pptx/.xlsx 或导出为 PDF 后再发送。",
            )
            for suffix in ("doc", "PPT", "xls")
        ],
    ],
)
async def test_feishu_file_message_rejects_unsupported_extensions(workspace, filename, reply):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)
    assert await service.handle_file_message(
        chat_id="chat", message_id="attachment", file_key="key", file_name=filename,
    )
    assert messenger.texts == [("attachment", reply)]
    assert not service._background_tasks


def test_lark_download_message_resource_limits_and_logs_sdk_response(monkeypatch, caplog):
    pytest.importorskip("lark_oapi")
    successful = True

    def get(request):
        assert (request.message_id, request.file_key) == ("om_123", "file_key")
        assert request.type == "file"
        return SimpleNamespace(
            success=lambda: successful, file=BytesIO(b"12345"), code=230001, msg="invalid request",
        )

    messenger = feishu.LarkAPIMessenger("mock", "mock")
    monkeypatch.setattr(messenger._client.im.v1.message_resource, "get", get)
    assert messenger.download_message_resource("om_123", "file_key", max_bytes=5) == b"12345"
    with pytest.raises(IngestError, match="超过大小限制"):
        messenger.download_message_resource("om_123", "file_key", max_bytes=4)
    successful = False
    with pytest.raises(IngestError, match="无法从飞书下载"):
        messenger.download_message_resource("om_123", "file_key")
    assert "Feishu download_message_resource failed: code=230001 msg=invalid request" in caplog.text


async def test_feishu_custom_source_commands(workspace, monkeypatch):
    from test_ingest_web import public_dns

    db, settings, _ = workspace
    settings.feishu_admin_open_ids = "admin"
    monkeypatch.setattr("xclaw.pipeline.ingest.socket.getaddrinfo", public_dns)
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)

    async def send(text, sender="admin"):
        assert await service.handle_text_message(
            chat_id="chat", message_id=str(len(messenger.texts)), text=text, sender_open_id=sender,
        )
        return messenger.texts[-1][1]

    assert "仅限管理员" in await send("/sources add github g owner/repo", "guest")
    assert "已保存信源 rss-feed" in await send(
        "/sources add rss rss-feed https://example.test/rss 技术 博客"
    )
    assert "已保存信源 g" in await send("/sources add github g owner/repo GitHub Releases")
    assert "仅限管理员" in await send("/sources remove g", "guest")
    assert "公网" in await send("/sources add rss local http://127.0.0.1/feed")
    assert "owner/repo" in await send("/sources add github bad example.org/repo")
    assert "owner/repo" in await send("/sources add github bad owner/..")
    assert "YAML" in await send("/sources add github demo owner/repo")
    github, rss = db.list_custom_sources()
    assert (github.name, github.params) == ("GitHub Releases", {"repos": ["owner/repo"]})
    assert (rss.name, rss.params) == ("技术 博客", {"url": "https://example.test/rss"})
    assert "技术 博客" in await send("/sources", "guest")
    assert "已禁用" in await send("/sources disable rss-feed")
    assert "已启用" in await send("/sources reset rss-feed")
    assert "已移除信源 g" in await send("/sources remove g")
    assert "未找到" in await send("/sources remove g")
    assert [source.id for source in db.list_custom_sources()] == ["rss-feed"]


@pytest.mark.parametrize("sender", ["admin", "guest"])
async def test_feishu_custom_source_tools_are_admin_gated(workspace, sender):
    db, settings, _ = workspace
    settings.feishu_admin_open_ids = "admin"
    router = ScriptedRouter([
        call_chunks(
            "add_custom_source",
            '{"source_id":"extra","source_type":"github","target":"owner/repo"}',
            "add",
        ),
        call_chunks("remove_custom_source", '{"source_id":"extra"}', "remove"),
        [choice({"content": "已处理。"}, "stop")],
    ])
    service = FeishuBotService(db, settings, Messenger(), router=router)
    await service._run_agent("chat", "添加并移除该源", sender_open_id=sender)
    declared = {tool["function"]["name"] for tool in router.requests[0][1]["tools"]}
    results = [json.loads(messages[-1]["content"]) for messages, _ in router.requests[1:]]
    assert not db.list_custom_sources()
    if sender == "admin":
        assert {"add_custom_source", "remove_custom_source"} <= declared
        assert results[0]["result"]["params"] == {"repos": ["owner/repo"]}
        assert results[1]["result"]["removed"] is True
        assert db.get_source_enabled_overrides() == {"extra": False}
    else:
        assert {"add_custom_source", "remove_custom_source"}.isdisjoint(declared)
        assert [result["error"] for result in results] == [
            "Unknown tool: add_custom_source", "Unknown tool: remove_custom_source",
        ]
        assert not db.get_source_enabled_overrides()


async def test_feishu_memory_commands_persist_across_clear_and_restart(workspace):
    db, settings, _ = workspace
    messenger = Messenger()
    service = FeishuBotService(db, settings, messenger)

    async def send(text, sender=" user ", chat="chat"):
        await service.handle_text_message(
            chat_id=chat, message_id=str(len(messenger.texts)), text=text, sender_open_id=sender,
        )
        return messenger.texts[-1][1]

    assert "已保存长期记忆" in await send("/memory add 我用 Python")
    assert "300" in await send("/memory add " + "长" * 301)
    db.append_chat_turn("chat", "旧问题", "旧回答")
    [memory] = db.list_user_memories("user")
    assert f"#{memory['id']} 我用 Python" in await send("/memory", chat="another-chat")
    assert "暂无" in await send("/memory", sender="peer")
    assert "已清空" in await send("/clear")
    assert not db.list_recent_chat_messages("chat")

    router = ScriptedRouter([
        [choice({"content": "已了解。"}, "stop")],
        [choice({"content": "知道了。"}, "stop")],
    ])
    service = FeishuBotService(Database(db.db_path), settings, messenger, router=router)
    await service._run_agent("another-chat", "我的偏好是什么？", sender_open_id="user")
    await service._run_agent("chat", "我的偏好是什么？", sender_open_id="peer")
    (owner, _), (peer, _) = router.requests
    assert "用户长期记忆（跨会话持久，/clear 不会清除）：" in owner[0]["content"]
    assert f"- #{memory['id']} 我用 Python" in owner[0]["content"]
    assert "我用 Python" not in peer[0]["content"]
    assert "未找到" in await send(f"/memory del {memory['id']}", sender="peer")
    assert "已删除" in await send(f"/memory del #{memory['id']}", chat="another-chat")
    assert not db.list_user_memories("user")
    assert "已保存" in await send("/memory add 会话专属", sender="")
    assert "会话专属" in await send("/memory", sender="")
    assert "暂无" in await send("/memory", sender="", chat="another-chat")


async def test_feishu_agent_memory_tools_are_scoped(workspace):
    db, settings, _ = workspace
    other = db.add_user_memory("peer", "peer-only fact")
    owned = db.add_user_memory("user", "old fact")
    router = ScriptedRouter([
        call_chunks("remember_fact", '{"content":"  prefers Python  "}', "remember"),
        call_chunks("list_memories", "{}", "list"),
        call_chunks("forget_fact", json.dumps({"memory_id": other["id"]}), "foreign"),
        call_chunks("forget_fact", json.dumps({"memory_id": owned["id"]}), "forget"),
        [choice({"content": "已更新。"}, "stop")],
    ])
    service = FeishuBotService(db, settings, Messenger(), router=router)
    await service._run_agent("chat", "记住我的偏好并忘记旧记忆。", sender_open_id="user")
    results = [json.loads(messages[-1]["content"])["result"] for messages, _ in router.requests[1:]]
    assert results[0]["scope_key"] == "user"
    assert [row["content"] for row in results[1]] == ["prefers Python", "old fact"]
    assert results[2:] == [{"deleted": False}, {"deleted": True}]
    assert db.list_user_memories("peer") == [other]
    assert db.list_user_memories("user") == [results[0]]


@pytest.mark.parametrize(("kind", "filename"), [("image", "image.jpg"), ("file", "报告.txt")])
def test_lark_media_upload_and_native_reply(monkeypatch, kind, filename):
    pytest.importorskip("lark_oapi")
    messenger = feishu.LarkAPIMessenger("mock", "mock")
    api = messenger._client.im.v1
    uploads, replies = [], []
    success = True

    def upload(request):
        body = request.request_body
        stream = getattr(body, kind)
        assert (stream.name, stream.read()) == (filename, b"attachment")
        uploads.append(getattr(body, f"{kind}_type"))
        if kind == "file":
            assert body.file_name == filename
        return SimpleNamespace(
            success=lambda: success,
            data=SimpleNamespace(**{f"{kind}_key": "media-key"}) if success else None,
        )

    def reply(request):
        replies.append((
            request.message_id, request.request_body.msg_type,
            json.loads(request.request_body.content),
        ))
        return SimpleNamespace(success=lambda: True)

    monkeypatch.setattr(getattr(api, kind), "create", upload)
    monkeypatch.setattr(api.message, "reply", reply)
    send = getattr(messenger, f"reply_{kind}")
    send("om_message", b"attachment", filename=filename)
    assert uploads == ["message" if kind == "image" else "stream"]
    assert replies == [("om_message", kind, {f"{kind}_key": "media-key"})]
    success = False
    with pytest.raises(RuntimeError, match="upload failed"):
        send("om_message", b"attachment", filename=filename)
    assert len(replies) == 1


async def test_feishu_agent_sends_native_image_and_file(workspace, monkeypatch):
    db, settings, _ = workspace
    generate = AsyncMock(return_value=GeneratedImage(b"png-bytes", "image/png", "generated.png"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)

    class MediaMessenger(Messenger):
        def reply_image(self, message_id, data, *, filename):
            attachments.append((message_id, data, filename))

        def reply_file(self, message_id, data, *, filename):
            attachments.append((message_id, data, filename))

    attachments = []
    router = ScriptedRouter([
        call_chunks("generate_image", '{"prompt":"a cat"}', "image"),
        call_chunks("generate_file", '{"filename":"cat.txt","content":"cat"}', "file"),
        [choice({"content": "已发送。"}, "stop")],
    ])
    messenger = MediaMessenger()
    service = FeishuBotService(db, settings, messenger, router=router)
    assert await service.handle_text_message(
        chat_id="chat", message_id="om_turn", text="画只猫并生成一份说明。",
    )
    assert attachments == [
        ("om_turn", b"png-bytes", "generated.png"), ("om_turn", b"cat", "cat.txt"),
    ]
    assert "generate_image" in router.requests[0][0][0]["content"]
    assert "edit_image" in router.requests[0][0][0]["content"]
    assert "generate_file" in router.requests[0][0][0]["content"]
    assert service._load_chat_latest_image("chat") == b"png-bytes"
    assert generate.await_args.kwargs["run_id"] == router.requests[0][1]["run_id"]
    assert len(messenger.replies) == 1


class ImageEditingMessenger(PatchingMessenger):
    def __init__(self, data=b"uploaded"):
        super().__init__()
        self.data = data
        self.downloads = []
        self.images = []

    def download_message_resource(self, message_id, image_key, *, resource_type, max_bytes):
        self.downloads.append((message_id, image_key, resource_type, max_bytes))
        return self.data

    def reply_image(self, message_id, data, *, filename):
        self.images.append((message_id, data, filename))


@pytest.mark.parametrize(("caption", "edit_prompt"), [
    ("把背景换成海边", "把背景换成海边"),
    ("/edit 改成油画", "改成油画"),
    ("/改图\n换背景", "换背景"),
    ("帮我修改这张图，加上文字", "帮我修改这张图，加上文字"),
    ("Could you change the background to blue?", "Could you change the background to blue?"),
    ("Remove the watermark", "Remove the watermark"),
])
async def test_feishu_image_edit_bypasses_vision_key(workspace, monkeypatch, caption, edit_prompt):
    db, settings, _ = workspace
    settings.vision_api_key = ""
    messenger = ImageEditingMessenger()
    service = FeishuBotService(db, settings, messenger)
    analyze = AsyncMock()
    monkeypatch.setattr(core, "analyze_image", analyze)

    async def edit(data, prompt, *, settings, db, run_id):
        assert service._load_chat_latest_image("chat") == data == b"uploaded"
        assert prompt == edit_prompt
        assert run_id.startswith("edit-")
        return GeneratedImage(b"edited", "image/png", "edited.png")

    monkeypatch.setattr(core, "edit_image_bytes", edit)
    assert await service.handle_image_message(
        chat_id="chat", message_id="attachment", image_key="image-key", prompt=caption,
    )
    analyze.assert_not_awaited()
    assert messenger.downloads == [
        ("attachment", "image-key", "image", feishu.MAX_IMAGE_EDIT_BYTES),
    ]
    assert messenger.images == [("attachment", b"edited", "edited.png")]
    assert service._load_chat_latest_image("chat") == b"edited"
    history = db.list_recent_chat_messages("chat")
    assert [turn["content"] for turn in history] == [f"[图片] {caption}", messenger.texts[-1][1]]
    assert "修改好啦" in messenger.texts[-1][1]


@pytest.mark.parametrize("caption", [
    "", "这是什么", "请分析一下怎么把背景换成海边", "帮我翻译这张图写了什么",
    "How can I remove the background?",
])
async def test_feishu_image_qa_remembers_upload_for_text_edit_and_clear(
    workspace, monkeypatch, caption,
):
    db, settings, _ = workspace
    settings.vision_api_key = "configured"
    messenger = ImageEditingMessenger()
    analyze = AsyncMock(return_value="分析结果")
    edit = AsyncMock(return_value=GeneratedImage(b"edited upload", "image/png", "edited.png"))
    monkeypatch.setattr(core, "analyze_image", analyze)
    monkeypatch.setattr(core, "edit_image_bytes", edit)
    service = FeishuBotService(db, settings, messenger)
    assert await service.handle_image_message(
        chat_id="chat", message_id="upload", image_key="key", prompt=caption,
    )
    analyze.assert_awaited_once()
    assert analyze.await_args.args == (b"uploaded",)
    assert analyze.await_args.kwargs["prompt"] == (caption or core._IMAGE_PROMPT)
    edit.assert_not_called()

    # A new service instance resolves the saved basename from the database.
    service = FeishuBotService(db, settings, messenger)
    assert db.get_app_setting("chat_latest_image:chat") == "upload.jpg"
    assert service._load_chat_latest_image("other-chat") is None
    for command, source in [("/edit 换背景", b"uploaded"), ("/改图 换背景", b"edited upload")]:
        assert await service.handle_text_message(chat_id="chat", message_id=command, text=command)
        assert edit.await_args.args == (source, "换背景")
        assert messenger.images[-1] == (command, b"edited upload", "edited.png")
    assert db.list_recent_chat_messages("chat")[-2]["content"] == "/改图 换背景"

    assert await service.handle_text_message(chat_id="chat", message_id="clear", text="/clear")
    assert db.get_app_setting("chat_latest_image:chat") is None
    assert not service._has_chat_latest_image("chat")
    assert not db.list_recent_chat_messages("chat")
    assert await service.handle_text_message(
        chat_id="chat", message_id="missing", text="/edit 加字",
    )
    assert messenger.texts[-1] == (
        "missing", "当前会话还没有可修改的图片，先发我一张图或让我画一张吧~",
    )
    assert edit.await_count == 2


@pytest.mark.parametrize(("failure", "expected"), [
    (ValueError("invalid"), "修改失败"),
    (TimeoutError(), "修改超时"),
    (RuntimeError("delivery failed"), "发送失败"),
])
async def test_feishu_edit_errors_preserve_uploaded_source(
    workspace, monkeypatch, failure, expected,
):
    db, settings, _ = workspace
    settings.vision_api_key = ""
    messenger = ImageEditingMessenger()
    service = FeishuBotService(db, settings, messenger)
    if isinstance(failure, RuntimeError):
        edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edited.png"))

        def fail_delivery(*args, **kwargs):
            raise failure

        monkeypatch.setattr(messenger, "reply_image", fail_delivery)
    else:
        edit = AsyncMock(side_effect=failure)
    monkeypatch.setattr(core, "edit_image_bytes", edit)
    assert await service.handle_image_message(
        chat_id="chat", message_id="upload", image_key="key", prompt="/edit 加字",
    )
    assert expected in messenger.texts[-1][1]
    assert service._load_chat_latest_image("chat") == b"uploaded"
    assert not db.list_recent_chat_messages("chat")


async def test_feishu_remembers_upload_above_vision_limit(workspace, monkeypatch):
    db, settings, _ = workspace
    settings.vision_api_key = "configured"
    messenger = ImageEditingMessenger(b"x" * (feishu._MAX_IMAGE_BYTES + 1))
    service = FeishuBotService(db, settings, messenger)
    analyze = AsyncMock()
    monkeypatch.setattr(core, "analyze_image", analyze)
    assert await service.handle_image_message(chat_id="chat", message_id="large", image_key="key")
    analyze.assert_not_called()
    assert service._load_chat_latest_image("chat") == messenger.data


def test_feishu_ignores_invalid_latest_image_pointers(workspace):
    db, settings, _ = workspace
    service = FeishuBotService(db, settings, Messenger())
    artifact = service._save_chat_latest_image("chat", b"valid", "test.png")
    outside = settings.data_dir / "outside.png"
    outside.write_bytes(b"private")
    (artifact.parent / "external.png").symlink_to(outside)
    (artifact.parent / "oversized.png").write_bytes(b"x" * (feishu.MAX_IMAGE_EDIT_BYTES + 1))
    for filename in ("../outside.png", str(outside), "safe..png", "sub\\test.png",
                     "missing.png", "external.png", "oversized.png"):
        db.set_app_setting("chat_latest_image:chat", filename)
        assert not service._has_chat_latest_image("chat")
        assert service._load_chat_latest_image("chat") is None
    db.set_app_setting("chat_latest_image:chat", artifact.name)
    assert service._has_chat_latest_image("chat")
    assert service._load_chat_latest_image("chat") == b"valid"
