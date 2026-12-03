"""Feishu WebSocket long-connection bot, interactive cards, and feedback loop."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import signal
from collections import OrderedDict
from collections.abc import Coroutine
from contextlib import AsyncExitStack
from dataclasses import dataclass
from sqlite3 import Error as SQLiteError
from sqlite3 import IntegrityError
from typing import TYPE_CHECKING, Any, Protocol

from xclaw.agent.rag import AgenticRAG, GroundedAnswer
from xclaw.config import Settings
from xclaw.llm.embeddings import configured_embeddings
from xclaw.models import DocumentRecord
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever
from xclaw.storage.vault import MarkdownVault

if TYPE_CHECKING:
    from xclaw.llm.embeddings import EmbeddingProvider
    from xclaw.llm.router import ModelRouter
    from xclaw.pipeline.heartbeat import DigestResult, Heartbeat

logger = logging.getLogger(__name__)
_MENTION_RE = re.compile(r"[ \t]*@_user_\d+\b[ \t]*")
_MAX_SEEN_MESSAGES = 1000


class FeishuMessenger(Protocol):
    """Outbound Feishu messaging abstraction for clean offline testing."""

    def send_card(self, chat_id: str, card: dict[str, Any]) -> None: ...

    def reply_card(self, message_id: str, card: dict[str, Any]) -> None: ...

    def reply_text(self, message_id: str, text: str) -> None: ...


@dataclass(frozen=True)
class CardToast:
    toast_type: str
    content: str


def _action_row(doc_id: str) -> dict[str, Any]:
    return {
        "tag": "action",
        "actions": [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "👍 很赞"},
                "type": "primary",
                "value": {"action": "like", "doc_id": doc_id},
            },
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "👎 降权"},
                "type": "default",
                "value": {"action": "dislike", "doc_id": doc_id},
            },
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "🔍 展开深挖"},
                "type": "default",
                "value": {"action": "deep_dive", "doc_id": doc_id},
            },
        ],
    }


def build_note_card(doc: DocumentRecord) -> dict[str, Any]:
    """Build a Feishu interactive card for a single synthesized note."""
    tags_line = " ".join(f"`{t}`" for t in doc.tags[:6])
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": f"**摘要**：{doc.summary[:900]}"},
    ]
    meta_parts = [f"ID: `{doc.doc_id}`"]
    if doc.source_url:
        meta_parts.append(f"[原文链接]({doc.source_url})")
    if tags_line:
        meta_parts.append(tags_line)
    elements.append({"tag": "markdown", "content": " · ".join(meta_parts)})
    elements.append(_action_row(doc.doc_id))
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": f"📘 {doc.title[:100]}"},
        },
        "elements": elements,
    }


def build_digest_card(result: DigestResult) -> dict[str, Any]:
    """Build a Feishu interactive digest card with funnel stats and per-note actions."""
    stats = result.stats
    summary_md = (
        f"**运行 ID**：`{result.run_id}`\n"
        f"**漏斗统计**：采集 `{stats.fetched}` · 输入 `{stats.input_items}` · "
        f"去重归并 `{stats.merged}` · L1 过滤 `{stats.filtered}` · "
        f"L2 研读 `{stats.synthesized}` 篇\n"
        f"**Token**：输入 `{stats.prompt_tokens:,}` / 输出 `{stats.completion_tokens:,}`"
    )
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": summary_md}]
    for idx, note in enumerate(result.notes[:5], start=1):
        link = f" · [原文]({note.source_url})" if note.source_url else ""
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "markdown",
                "content": (
                    f"**{idx}. {note.title}** (`{note.doc_id}`{link})\n{note.summary[:400]}"
                ),
            }
        )
        elements.append(_action_row(note.doc_id))
    if not result.notes:
        elements.append({"tag": "markdown", "content": "本轮没有新增高价值研读笔记。"})
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "indigo",
            "title": {
                "tag": "plain_text",
                "content": f"🦞 Xclaw 情报简报（{len(result.notes)} 篇新笔记）",
            },
        },
        "elements": elements,
    }


def build_answer_card(grounded: GroundedAnswer) -> dict[str, Any]:
    """Build a Feishu card for a grounded Agentic RAG answer with verified citations."""
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": grounded.answer[:3500] or "(未生成有效回答)"},
    ]
    if grounded.sources:
        elements.append({"tag": "hr"})
        label = "引用来源" if grounded.cited_doc_ids else "检索到的资料"
        elements.append({"tag": "markdown", "content": f"**{label}**"})
        for src in grounded.sources[:6]:
            doc_id = src["doc_id"]
            url = src.get("source_url", "")
            title = src.get("title", doc_id)
            link = f"[{title}]({url})" if url else title
            elements.append({"tag": "markdown", "content": f"`{doc_id}` · {link}"})
            if doc_id in grounded.cited_doc_ids:
                elements.append(_action_row(doc_id))

    precision_str = (
        f"{grounded.citation_precision * 100:.0f}%"
        if grounded.citation_precision is not None
        else "N/A"
    )
    footer = (
        f"Hops: {grounded.hops_used} · 引用校验精度: {precision_str} · Run: `{grounded.run_id}`"
    )
    if grounded.citation_warning:
        footer += f" · ⚠️ {grounded.citation_warning}"
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]})
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "turquoise",
            "title": {"tag": "plain_text", "content": f"🔎 {grounded.question[:90]}"},
        },
        "elements": elements,
    }


class LarkAPIMessenger:
    """Real Feishu OpenAPI outbound sender backed by lark-oapi."""

    def __init__(self, app_id: str, app_secret: str, *, timeout: float = 20.0) -> None:
        import lark_oapi as lark

        self._client = (
            lark.Client.builder().app_id(app_id).app_secret(app_secret).timeout(timeout).build()
        )

    def send_card(self, chat_id: str, card: dict[str, Any]) -> None:
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.create(req)
        if not resp.success():
            raise RuntimeError(f"Feishu send_card failed: code={resp.code} msg={resp.msg}")

    def reply_card(self, message_id: str, card: dict[str, Any]) -> None:
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.reply(req)
        if not resp.success():
            raise RuntimeError(f"Feishu reply_card failed: code={resp.code} msg={resp.msg}")

    def reply_text(self, message_id: str, text: str) -> None:
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.reply(req)
        if not resp.success():
            raise RuntimeError(f"Feishu reply_text failed: code={resp.code} msg={resp.msg}")


class FeishuBotService:
    """Async Feishu bot event processor decoupled from transport for full testability."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        messenger: FeishuMessenger,
        *,
        router: ModelRouter | None = None,
        embed_provider: EmbeddingProvider | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._messenger = messenger
        self._router = router
        self._embed_provider = embed_provider
        self._retriever = HybridRetriever(db, settings)
        self._seen_messages: OrderedDict[str, None] = OrderedDict()
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def _mark_seen(self, message_id: str) -> bool:
        """Return True if this message_id was already processed."""
        if not message_id:
            return False
        if message_id in self._seen_messages:
            return True
        self._seen_messages[message_id] = None
        if len(self._seen_messages) > _MAX_SEEN_MESSAGES:
            self._seen_messages.popitem(last=False)
        return False

    def push_digest(self, result: DigestResult, *, chat_id: str | None = None) -> bool:
        target = (chat_id or self._settings.feishu_default_chat_id).strip()
        if not target or not result.notes:
            return False
        self._messenger.send_card(target, build_digest_card(result))
        return True

    async def _send_text(self, message_id: str, text: str) -> None:
        await asyncio.to_thread(self._messenger.reply_text, message_id, text)

    async def handle_text_message(self, *, chat_id: str, message_id: str, text: str) -> bool:
        """Handle an incoming Feishu text message. Returns False if deduplicated/empty."""
        cleaned = _MENTION_RE.sub(" ", text).strip()
        if not message_id or not cleaned or self._mark_seen(message_id):
            return False

        cmd, *tail = cleaned.split(maxsplit=1)
        argument = tail[0] if tail else ""

        if cmd == "/status":
            stats = self._db.get_stats()
            reply = (
                "Xclaw 状态："
                f"信源 {stats['sources_count']} | 原始条目 {stats['raw_items_count']} | "
                f"知识文档 {stats['documents_count']} | Chunks {stats['chunks_count']}"
            )
            await self._send_text(message_id, reply)
            return True

        if cmd == "/recent":
            items = self._db.list_recent_items(limit=5)
            if not items:
                await self._send_text(message_id, "暂无已采集条目。")
                return True
            lines = [f"- [{it['source_id']}] {it['title']} ({it['url']})" for it in items]
            await self._send_text(message_id, "最新采集条目：\n" + "\n".join(lines))
            return True

        if cmd in {"/search", "/like", "/dislike", "/dive"} and not argument:
            argument_label = "关键词" if cmd == "/search" else "文档 ID"
            await self._send_text(message_id, f"用法：{cmd} {argument_label}")
            return True

        if cmd == "/search":
            query = argument
            hits = await self._retriever.search(
                query,
                mode="hybrid",
                limit=5,
                distinct_documents=True,
                provider=self._embed_provider,
            )
            if not hits:
                await self._send_text(message_id, f"未检索到与「{query}」相关的知识库笔记。")
                return True
            lines = [
                f"{idx}. [{h.doc_id}] {h.title} (score={h.score:.4f})\n   {h.source_url}"
                for idx, h in enumerate(hits, start=1)
            ]
            await self._send_text(message_id, "\n".join(lines))
            return True

        if cmd in {"/like", "/dislike"}:
            action = cmd[1:]
            doc_id = argument
            if self._db.get_document(doc_id, include_inbox=True) is None:
                await self._send_text(message_id, f"未找到文档 ID：{doc_id}")
                return True
            self._db.record_feedback(doc_id=doc_id, action=action, channel="feishu")
            label = "👍 很赞" if action == "like" else "👎 降权"
            await self._send_text(message_id, f"已记录对 {doc_id} 的 {label} 反馈。")
            return True

        if cmd == "/dive":
            await self._reply_deep_dive(argument, message_id=message_id)
            return True

        # Default: run Agentic Multi-hop RAG with citation grounding
        try:
            grounded = await self._run_rag_answer(cleaned)
        except Exception as error:
            logger.exception("Feishu RAG answer failed")
            detail = str(error) if isinstance(error, ValueError) else type(error).__name__
            await self._send_text(message_id, f"检索问答失败：{detail}")
        else:
            await asyncio.to_thread(
                self._messenger.reply_card, message_id, build_answer_card(grounded)
            )
        return True

    def handle_card_action(
        self,
        action_value: dict[str, Any],
        *,
        chat_id: str,
        open_id: str = "",
        event_id: str = "",
    ) -> CardToast:
        """Acknowledge card actions without waiting for a deep-dive answer."""
        action = str(action_value.get("action") or "").strip()
        doc_id = str(action_value.get("doc_id") or "").strip()
        if action not in {"like", "dislike", "deep_dive"}:
            return CardToast("warning", "不支持的卡片操作。")
        if not doc_id:
            return CardToast("warning", f"未找到对应知识文档：{doc_id or '(空)'}")

        if action in {"like", "dislike"}:
            note = f"feishu_open_id:{open_id}" if open_id else ""
            try:
                self._db.record_feedback(
                    doc_id=doc_id,
                    action=action,
                    channel="feishu",
                    note=note,
                    timeout=0.5,
                    event_key=event_id or None,
                )
            except IntegrityError:
                return CardToast("warning", f"未找到对应知识文档：{doc_id}")
            except SQLiteError:
                logger.warning("Could not record Feishu feedback for %s", doc_id, exc_info=True)
                return CardToast("warning", "暂时无法保存反馈，请稍后重试。")
            label = "👍 很赞" if action == "like" else "👎 降权"
            return CardToast("success", f"已记录 {label}（{doc_id}）。")

        if not self._db.has_document(doc_id, timeout=0.5):
            return CardToast("warning", f"未找到对应知识文档：{doc_id}")
        if not chat_id:
            return CardToast("warning", "缺少会话 chat_id，无法推送深挖结果。")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return CardToast("warning", "深挖服务暂不可用。")
        if event_id and self._mark_seen(f"card:{event_id}"):
            return CardToast("info", f"已接收 {doc_id} 的深挖请求。")
        self._schedule(self._push_deep_dive(chat_id, doc_id))
        return CardToast("info", f"正在深挖 {doc_id}，稍后发送到当前对话...")

    def _schedule(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._task_finished)

    def _task_finished(self, task: asyncio.Task[Any]) -> None:
        self._background_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Feishu background task failed", exc_info=error)

    async def _run_rag_answer(self, question: str) -> GroundedAnswer:
        if self._router is not None:
            rag = AgenticRAG(self._db, self._router, self._settings, retriever=self._retriever)
            return await rag.answer(question, provider=self._embed_provider)
        from xclaw.llm.router import ModelRouter

        async with ModelRouter(self._settings, self._db) as router:
            rag = AgenticRAG(self._db, router, self._settings, retriever=self._retriever)
            return await rag.answer(question, provider=self._embed_provider)

    async def _run_deep_dive(self, doc_id: str) -> GroundedAnswer:
        if self._router is not None:
            rag = AgenticRAG(self._db, self._router, self._settings, retriever=self._retriever)
            return await rag.deep_dive(doc_id, include_inbox=True, provider=self._embed_provider)
        from xclaw.llm.router import ModelRouter

        async with ModelRouter(self._settings, self._db) as router:
            rag = AgenticRAG(self._db, router, self._settings, retriever=self._retriever)
            return await rag.deep_dive(doc_id, include_inbox=True, provider=self._embed_provider)

    async def _reply_deep_dive(self, doc_id: str, *, message_id: str) -> None:
        try:
            grounded = await self._run_deep_dive(doc_id)
        except Exception as error:
            logger.exception("Feishu deep dive failed for %s", doc_id)
            detail = str(error) if isinstance(error, ValueError) else type(error).__name__
            await self._send_text(message_id, f"深挖 {doc_id} 失败：{detail}")
        else:
            await asyncio.to_thread(
                self._messenger.reply_card, message_id, build_answer_card(grounded)
            )

    async def _push_deep_dive(self, chat_id: str, doc_id: str) -> None:
        try:
            grounded = await self._run_deep_dive(doc_id)
        except Exception:
            logger.exception("Feishu background deep dive failed for %s", doc_id)
            card = {
                "header": {
                    "template": "red",
                    "title": {
                        "tag": "plain_text",
                        "content": f"深挖 {doc_id} 失败",
                    },
                },
                "elements": [{"tag": "markdown", "content": "暂时无法完成深挖，请查看服务日志。"}],
            }
        else:
            card = build_answer_card(grounded)
        await asyncio.to_thread(self._messenger.send_card, chat_id, card)


def run_feishu_server(
    settings: Settings,
    db: Database,
    vault: MarkdownVault,
    *,
    with_heartbeat: bool = False,
    interval_minutes: int | None = None,
) -> None:
    """Start Feishu WebSocket long-connection listener (and optional background Heartbeat)."""
    app_id = settings.feishu_app_id.strip()
    app_secret = settings.feishu_app_secret.strip()
    if not app_id or not app_secret:
        raise ValueError(
            "Configure XCLAW_FEISHU_APP_ID and XCLAW_FEISHU_APP_SECRET in .env "
            "to run `xclaw serve`."
        )
    if interval_minutes is not None and (not with_heartbeat or interval_minutes < 1):
        raise ValueError("A positive --interval requires --with-heartbeat.")
    if with_heartbeat:
        # Validate the optional pipeline dependency before connecting or scheduling.
        from xclaw.pipeline.heartbeat import Heartbeat

        heartbeat = Heartbeat(db, vault, settings)
    else:
        heartbeat = None

    # The SDK's synchronous start() drives a module-level event loop. Import on the
    # owned loop so first-time SDK imports do not create an unmanaged loop.
    async def load_sdk():
        import lark_oapi as lark
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            P2CardActionTriggerResponse,
        )
        from lark_oapi.ws import client as sdk_ws

        return lark, sdk_ws, P2CardActionTriggerResponse

    loop = asyncio.new_event_loop()
    try:
        lark, sdk_ws, toast_response = loop.run_until_complete(load_sdk())
        previous_loop = sdk_ws.loop
        sdk_ws.loop = loop
        try:
            _serve_on_loop(
                loop,
                lark,
                toast_response,
                app_id,
                app_secret,
                settings,
                db,
                heartbeat=heartbeat,
                interval_minutes=interval_minutes,
            )
        finally:
            sdk_ws.loop = previous_loop
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


def _serve_on_loop(
    loop: asyncio.AbstractEventLoop,
    lark: Any,
    toast_response: Any,
    app_id: str,
    app_secret: str,
    settings: Settings,
    db: Database,
    *,
    heartbeat: Heartbeat | None,
    interval_minutes: int | None,
) -> None:
    async def deliver_digest(result: DigestResult) -> None:
        try:
            await asyncio.to_thread(service.push_digest, result)
        except Exception:
            logger.exception("Feishu digest delivery failed for run %s", result.run_id)

    async def schedule_heartbeat() -> None:
        from xclaw.pipeline.heartbeat import HeartbeatBusy

        interval = interval_minutes or settings.heartbeat_interval_minutes
        assert heartbeat is not None
        while True:
            try:
                await heartbeat.run_forever(
                    interval_minutes=interval,
                    on_result=deliver_digest,
                    handle_signals=False,
                )
                return
            except HeartbeatBusy as error:
                logger.warning("%s Retrying in %s minute(s).", error, interval)
                await asyncio.sleep(interval * 60)

    def on_message(data: Any) -> None:
        message = getattr(getattr(data, "event", None), "message", None)
        if getattr(message, "message_type", None) != "text" or not message.message_id:
            return
        try:
            content = json.loads(message.content or "{}")
        except (ValueError, TypeError):
            return
        if isinstance(content, dict) and isinstance(content.get("text"), str):
            service._schedule(
                service.handle_text_message(
                    chat_id=message.chat_id or "",
                    message_id=message.message_id,
                    text=content["text"],
                )
            )

    def on_card_action(data: Any) -> Any:
        event = getattr(data, "event", None)
        value = getattr(getattr(event, "action", None), "value", None)
        try:
            toast = service.handle_card_action(
                value if isinstance(value, dict) else {},
                chat_id=getattr(getattr(event, "context", None), "open_chat_id", None) or "",
                open_id=getattr(getattr(event, "operator", None), "open_id", None) or "",
                event_id=getattr(getattr(data, "header", None), "event_id", None) or "",
            )
        except SQLiteError:
            logger.warning("Feishu card callback could not access SQLite", exc_info=True)
            toast = CardToast("warning", "知识库暂不可用，请稍后重试。")
        return toast_response({"toast": {"type": toast.toast_type, "content": toast.content}})

    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_message)
        .register_p2_card_action_trigger(on_card_action)
        .build()
    )

    async def make_ws_client():
        # The SDK constructor schedules its cache expiration task on the current loop.
        return lark.ws.Client(app_id, app_secret, event_handler=handler)

    messenger = LarkAPIMessenger(app_id, app_secret, timeout=settings.http_timeout_seconds)
    signum: int | None = None
    signals: dict[int, Any] = {}

    def stop(received: int) -> None:
        nonlocal signum
        signum = received
        loop.stop()

    async def shutdown() -> None:
        ws_client._auto_reconnect = False
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            # The SDK ping coroutine can enter a sleep in its finally block on cancellation.
            _, pending = await asyncio.wait(tasks, timeout=0.1)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(ws_client._disconnect(), timeout=5)
        except Exception:
            logger.warning("Feishu WebSocket disconnect failed", exc_info=True)

    ws_client = loop.run_until_complete(make_ws_client())
    stack = AsyncExitStack()
    try:
        provider = loop.run_until_complete(
            stack.enter_async_context(configured_embeddings(settings, db))
        )
        service = FeishuBotService(db, settings, messenger, embed_provider=provider)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signals[sig] = signal.getsignal(sig)
            loop.add_signal_handler(sig, stop, sig)
        if heartbeat is not None:
            loop.call_soon(lambda: service._schedule(schedule_heartbeat()))
        try:
            ws_client.start()
        except Exception as error:
            if signum is None:
                raise RuntimeError(
                    f"Feishu WebSocket failed: {type(error).__name__}: {error}"
                ) from error
    finally:
        for sig, previous_handler in signals.items():
            loop.remove_signal_handler(sig)
            signal.signal(sig, previous_handler)
        try:
            loop.run_until_complete(shutdown())
        finally:
            loop.run_until_complete(stack.aclose())
