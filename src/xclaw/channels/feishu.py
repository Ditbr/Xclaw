"""Feishu WebSocket event dispatch and OpenAPI messaging."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
from collections.abc import Coroutine
from contextlib import AsyncExitStack
from io import BytesIO
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Any

from xclaw.channels import core
from xclaw.channels.core import AssistantService, configure_bot_thread_pool, shared_model_router
from xclaw.channels.feishu_lite import (
    FeishuHTTPMessenger,
    FeishuLiteEventHandler,
    FeishuLiteWSClient,
)
from xclaw.channels.recovery import RecoveryWorker
from xclaw.llm.embeddings import configured_embeddings
from xclaw.observability.runtime import BotRuntimeReporter
from xclaw.pipeline.ingest import IngestError

if TYPE_CHECKING:
    from xclaw.config import Settings
    from xclaw.pipeline.heartbeat import DigestResult, Heartbeat
    from xclaw.storage.db import Database
    from xclaw.storage.vault import MarkdownVault

logger = logging.getLogger(__name__)
_MAX_EVENT_TASKS = 128

# Retain the original Feishu import paths for shared assistant APIs.
FeishuBotService = AssistantService
FeishuMessenger = core.ChannelMessenger
CardToast = core.CardToast
build_note_card = core.build_note_card
build_digest_card = core.build_digest_card
build_source_alert_card = core.build_source_alert_card
build_answer_card = core.build_answer_card
build_thinking_card = core.build_thinking_card
build_agent_reply_card = core.build_agent_reply_card
build_weekly_card = core.build_weekly_card
build_help_card = core.build_help_card
build_jobs_list_card = core.build_jobs_list_card
build_web_search_card = core.build_web_search_card
build_saved_digest_card = core.build_saved_digest_card


def __getattr__(name: str) -> Any:
    """Resolve legacy imports of helpers now owned by the channel core."""
    return getattr(core, name)


def _extract_feishu_content(
    message_type: str, raw_content: str
) -> tuple[str | None, str | None]:
    """Return message text and the first image resource key, when present."""
    if message_type not in {"text", "post", "image"}:
        return None, None
    try:
        payload = json.loads(raw_content)
    except (ValueError, TypeError):
        return None, None
    if not isinstance(payload, dict):
        return None, None
    if message_type == "text":
        text = payload.get("text")
        return (text if isinstance(text, str) else None), None
    if message_type == "image":
        key = payload.get("image_key")
        return None, (key.strip() or None) if isinstance(key, str) else None

    rows = payload.get("content")
    if not isinstance(rows, list):
        rows = next(
            (
                post["content"] for post in payload.values()
                if isinstance(post, dict) and isinstance(post.get("content"), list)
            ),
            [],
        )
    paragraphs = []
    image_key = None
    for row in rows:
        if not isinstance(row, list):
            continue
        segments = []
        for segment in row:
            if not isinstance(segment, dict):
                continue
            if segment.get("tag") == "text" and isinstance(segment.get("text"), str):
                segments.append(segment["text"])
            elif segment.get("tag") == "a" and isinstance(segment.get("href"), str):
                segments.append(f" {segment['href'].strip()} ")
            elif segment.get("tag") == "img" and image_key is None:
                key = segment.get("image_key")
                if isinstance(key, str):
                    image_key = key.strip() or None
        paragraphs.append("".join(segments).strip())
    if image_key:
        paragraphs = [paragraph for paragraph in paragraphs if paragraph]
    return "\n".join(paragraphs).strip() or None, image_key


def _extract_feishu_message_text(message_type: str, raw_content: str) -> str | None:
    return _extract_feishu_content(message_type, raw_content)[0]


def _extract_feishu_file(raw_content: str) -> tuple[str, str, int | None] | None:
    try:
        payload = json.loads(raw_content)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    key, name = payload.get("file_key"), payload.get("file_name")
    if isinstance(key, str) and key.strip() and isinstance(name, str) and name.strip():
        size = payload.get("file_size")
        return key.strip(), name.strip(), size if type(size) is int and size > 0 else None
    return None


class LarkAPIMessenger:
    """Real Feishu OpenAPI outbound sender backed by lark-oapi."""

    def __init__(self, app_id: str, app_secret: str, *, timeout: float = 20.0) -> None:
        import lark_oapi as lark

        self._client = (
            lark.Client.builder().app_id(app_id).app_secret(app_secret).timeout(timeout).build()
        )

    def download_message_resource(
        self, message_id: str, file_key: str, *, resource_type: str = "file",
        max_bytes: int = 10 * 1024 * 1024,
    ) -> bytes:
        from lark_oapi.api.im.v1 import GetMessageResourceRequest

        if max_bytes < 0:
            raise IngestError("附件大小限制须为非负数。")
        request = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(file_key)
            .type(resource_type)
            .build()
        )
        try:
            response = self._client.im.v1.message_resource.get(request)
            if not response.success():
                logger.warning(
                    "Feishu download_message_resource failed: code=%s msg=%s",
                    response.code, response.msg,
                )
                raise IngestError("无法从飞书下载附件。")
            if response.file is None:
                raise IngestError("无法从飞书下载附件。")
            with response.file as resource:
                data = resource.read(max_bytes + 1)
        except IngestError:
            raise
        except Exception as error:
            raise IngestError("无法从飞书下载附件。") from error
        if len(data) > max_bytes:
            raise IngestError(f"附件超过大小限制（{max_bytes} 字节）。")
        return data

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

    def reply_card(self, message_id: str, card: dict[str, Any]) -> str | None:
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
        return getattr(getattr(resp, "data", None), "message_id", None)

    def deliver_deferred_card(
        self, chat_id: str, orig_message_id: str, card: dict[str, Any],
    ) -> None:
        try:
            self.reply_card(orig_message_id, card)
        except Exception:
            self.send_card(chat_id, card)

    def patch_card(self, message_id: str, card: dict[str, Any]) -> None:
        from lark_oapi.api.im.v1 import PatchMessageRequest, PatchMessageRequestBody

        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(json.dumps(card, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.patch(req)
        if not resp.success():
            raise RuntimeError(f"Feishu patch_card failed: code={resp.code} msg={resp.msg}")

    def reply_text(self, message_id: str, text: str) -> None:
        self._reply(message_id, "text", {"text": text})

    def reply_image(self, message_id: str, data: bytes, *, filename: str = "image.jpg") -> None:
        from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody

        with BytesIO(data) as image:
            image.name = filename
            request = CreateImageRequest.builder().request_body(
                CreateImageRequestBody.builder().image_type("message").image(image).build()
            ).build()
            response = self._client.im.v1.image.create(request)
        image_key = getattr(getattr(response, "data", None), "image_key", None)
        if not response.success() or not image_key:
            raise RuntimeError("Feishu image upload failed")
        self._reply(message_id, "image", {"image_key": image_key})

    def reply_file(self, message_id: str, data: bytes, *, filename: str) -> None:
        from lark_oapi.api.im.v1 import CreateFileRequest, CreateFileRequestBody

        with BytesIO(data) as file:
            file.name = filename
            request = CreateFileRequest.builder().request_body(
                CreateFileRequestBody.builder()
                .file_type("stream").file_name(filename).file(file).build()
            ).build()
            response = self._client.im.v1.file.create(request)
        file_key = getattr(getattr(response, "data", None), "file_key", None)
        if not response.success() or not file_key:
            raise RuntimeError("Feishu file upload failed")
        self._reply(message_id, "file", {"file_key": file_key})

    def _reply(self, message_id: str, msg_type: str, content: dict[str, str]) -> None:
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type(msg_type)
                .content(json.dumps(content, ensure_ascii=False))
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.reply(req)
        if not resp.success():
            raise RuntimeError(f"Feishu reply_{msg_type} failed: code={resp.code} msg={resp.msg}")


def build_feishu_event_callbacks(
    service: AssistantService, reporter: BotRuntimeReporter, *, toast_response: Any,
) -> tuple[Any, Any]:
    """Share event dispatch and backpressure across both Feishu transports."""
    event_tasks: set[asyncio.Task[Any]] = set()

    def schedule_message(coro: Coroutine[Any, Any, Any]) -> None:
        task = service._schedule(coro)
        event_tasks.add(task)
        task.add_done_callback(event_tasks.discard)

    def on_message(data: Any) -> None:
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        if message is None or not message.message_id:
            return
        if len(event_tasks) >= _MAX_EVENT_TASKS:
            logger.warning("Dropping Feishu message because event workers are busy")
            return
        message_type = message.message_type
        sender_id = getattr(getattr(event, "sender", None), "sender_id", None)
        metadata = {
            "chat_id": message.chat_id or "",
            "message_id": message.message_id,
            "sender_open_id": getattr(sender_id, "open_id", None) or "",
        }
        if message_type in {"audio", "media"}:
            schedule_message(service.handle_unsupported_media(**metadata))
        elif message_type == "file":
            attachment = _extract_feishu_file(message.content or "")
            if attachment is not None:
                key, name, size = attachment
                schedule_message(
                    service.handle_file_message(
                        file_key=key, file_name=name, file_size=size, **metadata,
                    )
                )
        elif message_type in {"image", "post"}:
            text, image_key = _extract_feishu_content(message_type, message.content or "")
            if image_key:
                schedule_message(
                    service.handle_image_message(image_key=image_key, prompt=text or "", **metadata)
                )
            elif text is not None:
                schedule_message(service.handle_text_message(text=text, **metadata))
        else:
            text = _extract_feishu_message_text(message_type, message.content or "")
            if text is not None:
                schedule_message(service.handle_text_message(text=text, **metadata))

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
        except SQLiteError as error:
            reporter.record_error(error)
            logger.warning("Feishu card callback could not access SQLite", exc_info=True)
            toast = CardToast("warning", "知识库暂不可用，请稍后重试。")
        return toast_response({"toast": {"type": toast.toast_type, "content": toast.content}})

    return on_message, on_card_action


def build_feishu_ws_client(
    lark: Any,
    toast_response: Any,
    app_id: str,
    app_secret: str,
    service: AssistantService,
    reporter: BotRuntimeReporter,
) -> Any:
    """Build a Feishu WebSocket client on the running event loop."""
    on_message, on_card_action = build_feishu_event_callbacks(
        service, reporter, toast_response=toast_response,
    )
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_message)
        .register_p2_card_action_trigger(on_card_action)
        .build()
    )

    return lark.ws.Client(app_id, app_secret, event_handler=handler)


def build_feishu_lite_ws_client(
    app_id: str, app_secret: str, service: AssistantService, reporter: BotRuntimeReporter,
    *, timeout: float = 20.0,
) -> FeishuLiteWSClient:
    on_message, on_card_action = build_feishu_event_callbacks(
        service, reporter, toast_response=dict,
    )
    return FeishuLiteWSClient(
        app_id, app_secret, event_handler=FeishuLiteEventHandler(on_message, on_card_action),
        timeout=timeout,
    )


async def _load_feishu_sdk() -> tuple[Any, Any, Any]:
    # Import on the owned loop so the SDK does not create an unmanaged loop.
    import lark_oapi as lark
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
    from lark_oapi.ws import client as sdk_ws

    return lark, sdk_ws, P2CardActionTriggerResponse


def run_feishu_bot(
    settings: Settings,
    db: Database,
    vault: MarkdownVault,
    *,
    with_heartbeat: bool = False,
    interval_minutes: int | None = None,
) -> None:
    """Run the Feishu WebSocket bot, watch scheduler, and optional Heartbeat."""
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

    loop = asyncio.new_event_loop()
    try:
        configure_bot_thread_pool(loop, settings)
        lark = sdk_ws = toast_response = None
        if settings.feishu_transport == "sdk":
            lark, sdk_ws, toast_response = loop.run_until_complete(_load_feishu_sdk())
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
                vault,
                heartbeat=heartbeat,
                interval_minutes=interval_minutes,
            )
        finally:
            if sdk_ws is not None:
                sdk_ws.loop = previous_loop
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


run_feishu_server = run_feishu_bot


def _serve_on_loop(
    loop: asyncio.AbstractEventLoop,
    lark: Any,
    toast_response: Any,
    app_id: str,
    app_secret: str,
    settings: Settings,
    db: Database,
    vault: MarkdownVault,
    *,
    heartbeat: Heartbeat | None,
    interval_minutes: int | None,
) -> None:
    reporter = BotRuntimeReporter(
        settings.data_dir, "feishu", mode="full", with_heartbeat=heartbeat is not None,
    )

    async def deliver_digest(result: DigestResult) -> None:
        try:
            if result.notes:
                await asyncio.to_thread(service.push_digest, result)
            elif result.source_errors:
                await asyncio.to_thread(service.push_source_alerts, result)
        except Exception as error:
            reporter.record_error(error)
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
                    lock_between_runs=False,
                )
                return
            except HeartbeatBusy as error:
                logger.warning("%s Retrying in %s minute(s).", error, interval)
                await asyncio.sleep(interval * 60)
            except Exception as error:
                reporter.record_error(error)
                logger.exception(
                    "Feishu heartbeat scheduler failed. Retrying in %s minute(s).", interval
                )
                await asyncio.sleep(interval * 60)

    messenger = (
        LarkAPIMessenger(app_id, app_secret, timeout=settings.http_timeout_seconds)
        if settings.feishu_transport == "sdk"
        else FeishuHTTPMessenger(app_id, app_secret, timeout=settings.http_timeout_seconds)
    )
    signum: int | None = None
    signals: dict[int, Any] = {}

    def stop(received: int) -> None:
        nonlocal signum
        signum = received
        loop.stop()

    async def shutdown() -> None:
        if ws_client is not None:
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
        if ws_client is None:
            return
        try:
            await asyncio.wait_for(ws_client._disconnect(), timeout=5)
        except Exception:
            logger.warning("Feishu WebSocket disconnect failed", exc_info=True)

    async def make_ws_client() -> Any:
        if settings.feishu_transport == "sdk":
            return build_feishu_ws_client(
                lark, toast_response, app_id, app_secret, service, reporter,
            )
        return build_feishu_lite_ws_client(
            app_id, app_secret, service, reporter, timeout=settings.http_timeout_seconds,
        )

    ws_client = None
    stack = AsyncExitStack()
    if settings.feishu_transport == "lite":
        stack.callback(messenger.close)
    try:
        provider = loop.run_until_complete(
            stack.enter_async_context(configured_embeddings(settings, db))
        )
        router = loop.run_until_complete(
            stack.enter_async_context(shared_model_router(settings, db))
        )
        recovery = RecoveryWorker(db)
        if router is not None:
            router.add_success_listener(recovery.notify_recovered)
        service = FeishuBotService(
            db, settings, messenger, embed_provider=provider, vault=vault, router=router,
            chat_filter=lambda cid: not cid.startswith(("qq:", "onebot:")),
            on_pending_enqueued=recovery.notify_enqueued,
        )
        recovery.register_processor("feishu", service.process_pending_reply)
        service.attach_reporter(reporter)
        ws_client = loop.run_until_complete(make_ws_client())
        for sig in (signal.SIGINT, signal.SIGTERM):
            signals[sig] = signal.getsignal(sig)
            loop.add_signal_handler(sig, stop, sig)
        loop.call_soon(lambda: service._schedule(service._watch_scheduler.run_forever()))
        if heartbeat is not None:
            loop.call_soon(lambda: service._schedule(schedule_heartbeat()))
        reporter.mark_connected()
        loop.create_task(reporter.run_forever(lambda: len(service._background_tasks)))
        loop.create_task(recovery.run_forever())
        try:
            ws_client.start()
        except Exception as error:
            if signum is None:
                reporter.record_error(error)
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
            reporter.mark_offline()
            reporter.set_active_tasks(0)
            reporter.flush()
            loop.run_until_complete(stack.aclose())
