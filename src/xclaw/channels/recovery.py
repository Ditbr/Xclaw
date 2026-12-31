"""Persisted assistant turn recovery shared by all channel gateways."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import timedelta
from sys import modules
from typing import Any, Literal

import httpx

from xclaw.agent.loop import AgentStop
from xclaw.observability.controls import load_bot_controls
from xclaw.observability.runtime import utc_now
from xclaw.storage.db import Database

logger = logging.getLogger(__name__)

READ_ONLY_TOOLS = frozenset({
    "search_knowledge", "get_document", "list_documents", "web_search", "fetch_url_content",
    "get_bot_help", "list_memories", "list_sources", "get_group_members", "list_onebot_groups",
    "list_onebot_group_members", "list_watch_jobs", "read_tool_output", "summarize_recent_chat",
    "summarize_onebot_group_chat",
})
_RECOVERABLE_STATUSES = {404, 408, 429, 500, 502, 503, 504}

RecoveryResult = Literal["delivered", "transient_error", "cancelled", "expired", "failed",
                         "deferred"]
RecoveryProcessor = Callable[[dict[str, Any]], Awaitable[RecoveryResult]]


class DeferredReplyExpired(RuntimeError):
    """The channel no longer has a permitted delivery route."""


def is_cancel_retry_command(text: str) -> bool:
    return text in {"/cancel_retry", "取消补答"}


def question_preview(question: str, limit: int = 120) -> str:
    text = " ".join(question.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def is_recoverable_llm_error(error: BaseException) -> bool:
    if isinstance(error, AgentStop):
        return any(marker in str(error).lower() for marker in ("timed out", "timeout"))
    # An SDK exception can only exist once the optional dependency has been imported.
    if (openai := modules.get("openai")) is not None:
        if isinstance(error, (
            openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError,
            openai.NotFoundError,
        )):
            return True
        if isinstance(error, openai.APIStatusError):
            return error.status_code in _RECOVERABLE_STATUSES
    return isinstance(error, (httpx.HTTPError, TimeoutError, ConnectionError))


def summarize_recovery_error(error: BaseException) -> tuple[str, str]:
    # Provider bodies and exception strings may contain unlabelled credentials.
    error_type = type(error).__name__
    openai = modules.get("openai")
    if openai is not None and isinstance(error, openai.APIStatusError):
        summary = f"模型服务返回 HTTP {error.status_code}。"
    elif isinstance(error, httpx.HTTPStatusError):
        summary = f"服务返回 HTTP {error.response.status_code}。"
    elif isinstance(error, (TimeoutError, httpx.TimeoutException)) or (
        isinstance(error, AgentStop) and is_recoverable_llm_error(error)
    ) or (openai is not None and isinstance(error, openai.APITimeoutError)):
        summary = "模型请求超时。"
    elif is_recoverable_llm_error(error):
        summary = "暂时无法连接模型服务。"
    else:
        summary = "处理待补答问题时发生错误。"
    return error_type, summary


class RecoveryWorker:
    """Use one due reply to check provider health before draining the queue."""

    def __init__(
        self, db: Database, processors: dict[str, RecoveryProcessor] | None = None, *,
        poll_interval: float = 10.0, drain_gap: float = 2.0, base_backoff: float = 30.0,
        max_backoff: float = 300.0,
    ) -> None:
        self._db = db
        self._processors = dict(processors or {})
        self._ready: dict[str, Callable[[], bool]] = {}
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self.poll_interval = poll_interval
        self.drain_gap = drain_gap
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        self.consecutive_failures = 0
        self._backoff = 0.0
        self._recovered = False

    def register_processor(
        self, channel: str, processor: RecoveryProcessor, *,
        ready: Callable[[], bool] | None = None,
    ) -> None:
        self._processors[channel] = processor
        if ready is not None:
            self._ready[channel] = ready

    def notify_recovered(self) -> None:
        self._recovered = True
        self._wake.set()

    def notify_enqueued(self) -> None:
        self._wake.set()

    async def tick(self) -> None:
        async with self._lock:
            for _ in range(20):
                now = utc_now()
                if not load_bot_controls(self._db).auto_retry_enabled:
                    self._db.expire_pending_replies(now=now.isoformat())
                    return
                channels = tuple(
                    channel for channel in self._processors
                    if channel not in self._ready or self._ready[channel]()
                )
                if self._recovered:
                    self._recovered = False
                    self.consecutive_failures = 0
                    self._backoff = 0.0
                    self._db.expedite_pending_replies(now=now.isoformat(), channels=channels)
                record = self._db.claim_next_due_pending_reply(
                    now=now.isoformat(), channels=channels,
                )
                if record is None:
                    return
                reply_id = record["id"]
                try:
                    result = await self._processors[record["channel"]](record)
                except Exception as error:
                    error_type, summary = summarize_recovery_error(error)
                    self._db.mark_pending_reply_status(
                        reply_id, "failed", error_type=error_type, error_summary=summary,
                    )
                    logger.warning("Pending reply #%s processor failed (%s)", reply_id, error_type)
                    continue
                if result == "transient_error":
                    self.consecutive_failures += 1
                    self._backoff = min(
                        self.max_backoff,
                        self.base_backoff if self.consecutive_failures == 1 else self._backoff * 2,
                    )
                    now = utc_now()
                    next_retry_at = (now + timedelta(seconds=self._backoff)).isoformat()
                    current = self._db.get_pending_reply(reply_id) or record
                    with self._db.connect() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        self._db.reschedule_due_pending_replies(
                            now=now.isoformat(), next_retry_at=next_retry_at, channels=channels,
                            conn=conn,
                        )
                        self._db.reschedule_pending_reply(
                            reply_id, next_retry_at=next_retry_at, error_type=current["error_type"],
                            error_summary=current["error_summary"], conn=conn,
                        )
                    return
                if result == "deferred":
                    return
                if result == "delivered":
                    self.consecutive_failures = 0
                    if self.drain_gap:
                        await asyncio.sleep(self.drain_gap)

    async def run_forever(self) -> None:
        initialized = False
        while True:
            self._wake.clear()
            try:
                if not initialized:
                    self._db.recover_stale_processing_replies(
                        now=utc_now().isoformat(), channels=tuple(self._processors),
                    )
                    initialized = True
                await self.tick()
            except Exception as error:
                initialized = False
                logger.warning("Pending reply queue tick failed (%s)", type(error).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_interval)
