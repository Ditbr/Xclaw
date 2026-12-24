"""Credential-safe forward WebSocket helpers shared by the bot and Dashboard."""

import asyncio
import json
import logging
from collections.abc import Callable
from functools import partial
from inspect import signature
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from xclaw.config import Settings

_wire_logger = logging.Logger(f"{__name__}.wire", level=logging.CRITICAL + 1)


class OneBotActionError(RuntimeError):
    """A OneBot transport or action failure with a credential-free diagnostic."""


def _action_result(action: str, result: dict[str, Any]) -> Any:
    retcode = result.get("retcode")
    if result.get("status") != "ok" or retcode not in (0, "0"):
        code = f" (retcode {retcode})" if type(retcode) is int else ""
        raise OneBotActionError(f"OneBot {action} failed{code}")
    return result.get("data")


def _websocket_url(value: str) -> str:
    url = value.strip()
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme in {"ws", "wss"} and parsed.hostname and parsed.port != 0
            and parsed.username is None and parsed.password is None
            and "#" not in url and "\\" not in url
            and not any(char.isspace() or ord(char) < 32 for char in url)
        ):
            return url
    except ValueError:
        pass
    raise ValueError("XCLAW_ONEBOT_WS_URL must be a valid ws:// or wss:// WebSocket URL.")


def _direct_connect() -> Callable[..., Any]:
    from websockets.asyncio.client import connect

    class DirectConnect(connect):
        def process_redirect(self, error: Exception) -> Exception:
            # Forward the Bearer token only to the configured endpoint.
            return error

    if "proxy" in signature(connect).parameters:
        return partial(DirectConnect, proxy=None)
    return DirectConnect


async def request_onebot_action(settings: Settings, action: str, params: dict[str, Any]) -> Any:
    """Call one action over an independent forward WebSocket connection."""
    try:
        from websockets.exceptions import WebSocketException
    except ImportError:
        raise OneBotActionError("OneBot WebSocket 支持尚未安装。") from None

    try:
        url = _websocket_url(settings.onebot_ws_url)
    except ValueError as error:
        raise OneBotActionError(str(error)) from None
    token = settings.onebot_access_token.strip()
    headers = {"Authorization": f"Bearer {token}"} if token else None
    echo = uuid4().hex
    try:
        async with asyncio.timeout(settings.dashboard_napcat_timeout_seconds):
            async with _direct_connect()(
                url, additional_headers=headers, max_queue=4,
                compression=None, logger=_wire_logger, close_timeout=1,
            ) as socket:
                await socket.send(json.dumps({"action": action, "params": params, "echo": echo}))
                while True:
                    try:
                        response = json.loads(await socket.recv())
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(response, dict) and response.get("echo") == echo:
                        return _action_result(action, response)
    except TimeoutError:
        raise OneBotActionError(f"OneBot {action} 请求超时。") from None
    except (OSError, WebSocketException, ValueError):
        raise OneBotActionError(f"OneBot {action} WebSocket 连接失败。") from None
