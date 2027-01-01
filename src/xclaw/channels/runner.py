"""Run configured bot channels together on one event loop."""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from functools import partial
from threading import current_thread, main_thread
from typing import TYPE_CHECKING, Any

import httpx

from xclaw.channels.core import AssistantService, configure_bot_thread_pool, shared_model_router
from xclaw.channels.feishu import (
    LarkAPIMessenger,
    _load_feishu_sdk,
    build_feishu_lite_ws_client,
    build_feishu_ws_client,
)
from xclaw.channels.feishu_lite import FeishuHTTPMessenger
from xclaw.channels.onebot import (
    _ACTION_TIMEOUT,
    OneBotActionClient,
    OneBotAPIMessenger,
    OneBotService,
    OneBotWebSocketClient,
    _direct_connect,
    _websocket_url,
)
from xclaw.channels.onebot_holidays import OneBotHolidayScheduler
from xclaw.channels.qq import (
    QQ_API_BASE,
    QQ_SANDBOX_API_BASE,
    QQAPIMessenger,
    QQBotService,
    QQTokenProvider,
    QQWebSocketClient,
    _run_heartbeat,
)
from xclaw.channels.recovery import RecoveryWorker
from xclaw.llm.embeddings import configured_embeddings
from xclaw.observability.alerts import build_onebot_alert_tracker
from xclaw.observability.runtime import BotRuntimeReporter

if TYPE_CHECKING:
    from xclaw.config import Settings
    from xclaw.storage.db import Database
    from xclaw.storage.vault import MarkdownVault

SUPPORTED_CHANNELS: tuple[str, ...] = ("feishu", "qq", "onebot")
logger = logging.getLogger(__name__)


def detect_configured_channels(settings: Settings) -> list[str]:
    configured = {
        "feishu": settings.feishu_app_id.strip() and settings.feishu_app_secret.strip(),
        "qq": settings.qq_app_id.strip() and settings.qq_app_secret.strip(),
        "onebot": settings.onebot_ws_url.strip(),
    }
    return [channel for channel in SUPPORTED_CHANNELS if configured[channel]]


def resolve_channels(settings: Settings, requested: str | None = None) -> list[str]:
    if requested is None or requested.strip().lower() in {"", "auto"}:
        detected = detect_configured_channels(settings)
        if not detected:
            raise ValueError(
                "No bot channels are configured in .env. "
                "Configure Feishu, QQ, or OneBot settings first."
            )
        return detected
    return _validate_channels(settings, requested.split(","))


def _validate_channels(settings: Settings, channels: Sequence[str]) -> list[str]:
    selected = list(dict.fromkeys(name.strip().lower() for name in channels))
    if not selected:
        raise ValueError("Select at least one bot channel.")
    for channel in selected:
        if channel not in SUPPORTED_CHANNELS:
            raise ValueError(f"Unsupported bot channel {channel!r}. Choose feishu, qq, or onebot.")
    configured = detect_configured_channels(settings)
    for channel in selected:
        if channel == "onebot":
            _websocket_url(settings.onebot_ws_url)
        elif channel not in configured:
            prefix = f"XCLAW_{channel.upper()}"
            raise ValueError(f"Configure {prefix}_APP_ID and {prefix}_APP_SECRET in .env.")
    return selected


async def _supervise_gateway(
    channel: str, run: Callable[[], Awaitable[None]], reporter: BotRuntimeReporter,
) -> None:
    while True:
        try:
            await run()
        except Exception as error:
            reporter.mark_disconnected(str(error) or type(error).__name__)
            logger.warning("%s gateway failed (%s). Retrying.", channel, type(error).__name__)
        else:
            reporter.mark_disconnected()
            logger.info("%s gateway stopped. Retrying.", channel)
        await asyncio.sleep(1)


async def _discover_feishu_endpoint(
    client: Any, sdk_ws: Any, http: httpx.AsyncClient, app_id: str, app_secret: str,
) -> str:
    # The SDK calls requests.post without a timeout from inside its async _connect().
    response = await http.post(
        client._domain + sdk_ws.GEN_ENDPOINT_URI,
        headers={"locale": "zh"},
        json={"AppID": app_id, "AppSecret": app_secret},
    )
    response.raise_for_status()
    endpoint = sdk_ws.JSON.unmarshal(response.text, sdk_ws.EndpointResp)
    if endpoint.code != sdk_ws.OK:
        raise RuntimeError(f"Feishu endpoint discovery failed (code {endpoint.code})")
    if endpoint.data.ClientConfig is not None:
        client._configure(endpoint.data.ClientConfig)
    return endpoint.data.URL


async def _run_feishu_connection(
    client: Any, reporter: BotRuntimeReporter, discover: Callable[[], Awaitable[str]],
) -> None:
    reporter.mark_connecting()
    client._auto_reconnect = False
    received = asyncio.get_running_loop().create_future()
    receiver: asyncio.Task[Any] | None = None
    ping: asyncio.Task[Any] | None = None
    receive_messages = client._receive_message_loop
    get_conn_url = client._get_conn_url

    async def receive() -> None:
        nonlocal receiver
        receiver = asyncio.current_task()
        try:
            await receive_messages()
        except Exception as error:
            if not received.done():
                received.set_result(error)
        else:
            if not received.done():
                received.set_result(None)

    try:
        endpoint = await discover()
        client._get_conn_url = lambda: endpoint
        client._receive_message_loop = receive
        try:
            await client._connect()
        finally:
            client._get_conn_url = get_conn_url
            client._receive_message_loop = receive_messages
        reporter.mark_connected()
        ping = asyncio.create_task(client._ping_loop())
        done, _ = await asyncio.wait((received, ping), return_when=asyncio.FIRST_COMPLETED)
        if ping in done:
            ping.result()
        if received in done and (error := received.result()) is not None:
            raise error
    finally:
        received.cancel()
        tasks = [task for task in (ping, receiver) if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            # The SDK ping loop may sleep in its finally block after cancellation.
            _, pending = await asyncio.wait(tasks, timeout=0.1)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(client._disconnect(), timeout=5)
        except Exception:
            logger.warning("Feishu WebSocket disconnect failed", exc_info=True)


async def _serve_all_on_loop(
    settings: Settings,
    db: Database,
    vault: MarkdownVault,
    channels: Sequence[str],
    *,
    with_heartbeat: bool = False,
    interval_minutes: int | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    existing_tasks = asyncio.all_tasks()
    stopped = asyncio.Event()
    heartbeat_channel = (
        next(channel for channel in SUPPORTED_CHANNELS if channel in channels)
        if with_heartbeat else None
    )
    modes = {
        "feishu": "full",
        "qq": "sandbox" if settings.qq_sandbox else "full",
        "onebot": settings.onebot_mode,
    }
    reporters = {
        channel: BotRuntimeReporter(
            settings.data_dir, channel, mode=modes[channel],
            with_heartbeat=channel == heartbeat_channel,
        )
        for channel in channels
    }
    assistants: dict[str, AssistantService] = {}
    tasks: list[asyncio.Task[None]] = []

    def start_channel(
        channel: str, assistant: AssistantService, run: Callable[[], Awaitable[None]],
        event_tasks: set[asyncio.Task[None]] | None = None,
    ) -> None:
        reporter = reporters[channel]
        assistants[channel] = assistant
        assistant.attach_reporter(reporter)

        def active_tasks() -> int:
            return len(assistant._background_tasks) + (len(event_tasks) if event_tasks else 0)

        tasks.extend((
            loop.create_task(_supervise_gateway(channel, run, reporter)),
            loop.create_task(reporter.run_forever(active_tasks)),
            loop.create_task(assistant._watch_scheduler.run_forever()),
        ))

    def restore_signal(sig: signal.Signals, previous: Any) -> None:
        loop.remove_signal_handler(sig)
        signal.signal(sig, previous)

    async with AsyncExitStack() as stack:
        try:
            if current_thread() is main_thread():
                for sig in (signal.SIGINT, signal.SIGTERM):
                    previous = signal.getsignal(sig)
                    loop.add_signal_handler(sig, stopped.set)
                    stack.callback(restore_signal, sig, previous)

            provider = None
            if not (
                list(channels) == ["onebot"] and settings.onebot_mode == "casual"
                and not with_heartbeat
            ):
                provider = await stack.enter_async_context(configured_embeddings(settings, db))
            router = await stack.enter_async_context(shared_model_router(settings, db))
            recovery = RecoveryWorker(db)
            if router is not None:
                router.add_success_listener(recovery.notify_recovered)
            chat_semaphore = asyncio.Semaphore(settings.chat_concurrency)

            if "feishu" in channels:
                app_id = settings.feishu_app_id.strip()
                app_secret = settings.feishu_app_secret.strip()
                if settings.feishu_transport == "sdk":
                    lark, sdk_ws, toast_response = await _load_feishu_sdk()
                    stack.callback(setattr, sdk_ws, "loop", sdk_ws.loop)
                    sdk_ws.loop = loop
                    messenger = LarkAPIMessenger(
                        app_id, app_secret, timeout=settings.http_timeout_seconds,
                    )
                else:
                    messenger = FeishuHTTPMessenger(
                        app_id, app_secret, timeout=settings.http_timeout_seconds,
                    )
                    stack.callback(messenger.close)
                assistant = AssistantService(
                    db, settings, messenger, vault=vault, embed_provider=provider,
                    router=router, chat_semaphore=chat_semaphore,
                    chat_filter=lambda cid: not cid.startswith(("qq:", "onebot:")),
                    on_pending_enqueued=recovery.notify_enqueued,
                )
                recovery.register_processor("feishu", assistant.process_pending_reply)
                reporter = reporters["feishu"]
                if settings.feishu_transport == "sdk":
                    client = build_feishu_ws_client(
                        lark, toast_response, app_id, app_secret, assistant, reporter,
                    )
                    discovery_http = await stack.enter_async_context(
                        httpx.AsyncClient(timeout=settings.http_timeout_seconds)
                    )
                    discover = partial(
                        _discover_feishu_endpoint, client, sdk_ws, discovery_http,
                        app_id, app_secret,
                    )
                else:
                    client = build_feishu_lite_ws_client(
                        app_id, app_secret, assistant, reporter,
                        timeout=settings.http_timeout_seconds,
                    )
                    discover = partial(asyncio.to_thread, client._get_conn_url)
                start_channel(
                    "feishu", assistant,
                    partial(_run_feishu_connection, client, reporter, discover),
                )

            if "qq" in channels:
                from websockets import connect

                qq_http = stack.enter_context(httpx.Client(timeout=settings.http_timeout_seconds))
                attachments = stack.enter_context(
                    httpx.Client(timeout=settings.http_timeout_seconds, trust_env=False)
                )
                tokens = QQTokenProvider(
                    settings.qq_app_id.strip(), settings.qq_app_secret.strip(), qq_http,
                )
                api_base = QQ_SANDBOX_API_BASE if settings.qq_sandbox else QQ_API_BASE
                qq_messenger = QQAPIMessenger(
                    tokens, qq_http, attachments, api_base=api_base,
                    sanitize_urls=settings.qq_sanitize_urls,
                )
                qq_service = QQBotService(
                    db, settings, qq_messenger, vault=vault, embed_provider=provider,
                    router=router, chat_semaphore=chat_semaphore,
                    on_pending_enqueued=recovery.notify_enqueued,
                )
                recovery.register_processor("qq", qq_service.process_pending_reply)
                qq_gateway = QQWebSocketClient(
                    tokens, qq_http, qq_service, api_base=api_base, reporter=reporters["qq"],
                )
                start_channel(
                    "qq", qq_service._service, partial(qq_gateway.run_forever, connect=connect),
                    qq_gateway._event_tasks,
                )

            if "onebot" in channels:
                actions = OneBotActionClient(loop)
                onebot_messenger = OneBotAPIMessenger(
                    actions, db, sanitize_urls=settings.onebot_sanitize_urls,
                    download_timeout=min(settings.http_timeout_seconds, _ACTION_TIMEOUT),
                    long_reply_forward_threshold=settings.onebot_long_reply_forward_threshold,
                )
                onebot_service = OneBotService(
                    db, settings, onebot_messenger, vault=vault, embed_provider=provider,
                    router=router, chat_semaphore=chat_semaphore,
                    embedding_stack=stack,
                    on_pending_enqueued=recovery.notify_enqueued,
                )
                recovery.register_processor(
                    "onebot", onebot_service.process_pending_reply, ready=actions.is_connected,
                )
                onebot_gateway = OneBotWebSocketClient(
                    settings, actions, onebot_service, reporter=reporters["onebot"],
                    alerter=build_onebot_alert_tracker(settings),
                )
                start_channel(
                    "onebot", onebot_service._service,
                    partial(onebot_gateway.run_forever, connect=_direct_connect()),
                    onebot_gateway._event_tasks,
                )
                holidays = OneBotHolidayScheduler(
                    db, settings, onebot_messenger, router=router,
                    chat_semaphore=chat_semaphore, ready=actions.is_connected,
                )
                tasks.append(loop.create_task(holidays.run_forever(poll_seconds=30.0)))

            tasks.append(loop.create_task(recovery.run_forever()))
            if heartbeat_channel is not None:
                from xclaw.pipeline.heartbeat import Heartbeat

                assistant = assistants[heartbeat_channel]
                tasks.append(loop.create_task(_run_heartbeat(
                    Heartbeat(db, vault, settings), assistant,
                    interval_minutes or settings.heartbeat_interval_minutes,
                    channel_name=heartbeat_channel,
                )))
            await stopped.wait()
        finally:
            # The owned loop also hosts SDK tasks and in-flight message handlers.
            pending = asyncio.all_tasks() - existing_tasks
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending.union(tasks), return_exceptions=True)
            for reporter in reporters.values():
                reporter.mark_offline()
                reporter.set_active_tasks(0)
                reporter.flush()


def run_all_bots(
    settings: Settings,
    db: Database,
    vault: MarkdownVault,
    *,
    channels: Sequence[str] | None = None,
    with_heartbeat: bool = False,
    interval_minutes: int | None = None,
) -> None:
    """Run bot channels with shared model clients and optional Heartbeat."""
    if interval_minutes is not None and (not with_heartbeat or interval_minutes < 1):
        raise ValueError("A positive --interval requires --with-heartbeat.")
    active = _validate_channels(
        settings, resolve_channels(settings) if channels is None else channels,
    )
    loop = asyncio.new_event_loop()
    try:
        configure_bot_thread_pool(loop, settings)
        loop.run_until_complete(_serve_all_on_loop(
            settings, db, vault, active,
            with_heartbeat=with_heartbeat, interval_minutes=interval_minutes,
        ))
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()
