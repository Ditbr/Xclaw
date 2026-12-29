"""Feishu OpenAPI and pbbp2 WebSocket transport without the generated SDK."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from inspect import signature
from io import BytesIO
from threading import Lock
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from xclaw.pipeline.errors import IngestError

logger = logging.getLogger(__name__)
_DOMAIN = "https://open.feishu.cn"
_API = _DOMAIN + "/open-apis"
_TOKEN_EXPIRED = {99991663, 99991664, 99991668}
_CHUNK_TTL = 5


def _varint(value: int) -> bytes:
    if not 0 <= value < 1 << 64:
        raise ValueError("Protobuf varint outside uint64 range")
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if offset == len(data):
            raise ValueError("Truncated protobuf varint")
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            if value >= 1 << 64:
                break
            return value, offset
    raise ValueError("Invalid protobuf varint")


def _integer(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _length_delimited(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _fields(data: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    """Read protobuf fields, ignoring fixed-width fields and deprecated groups."""
    offset = 0
    groups: list[int] = []
    while offset < len(data):
        tag, offset = _read_varint(data, offset)
        number, wire = tag >> 3, tag & 7
        if not 0 < number < 1 << 29:
            raise ValueError("Invalid protobuf field number")
        if wire == 3:
            groups.append(number)
            continue
        if wire == 4:
            if not groups or groups.pop() != number:
                raise ValueError("Invalid protobuf end group")
            continue
        if wire == 0:
            value, offset = _read_varint(data, offset)
            if not groups:
                yield number, wire, value
            continue
        if wire == 2:
            size, offset = _read_varint(data, offset)
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError("Invalid protobuf wire type")
        end = offset + size
        if end > len(data):
            raise ValueError("Truncated protobuf field")
        if wire == 2 and not groups:
            yield number, wire, data[offset:end]
        offset = end
    if groups:
        raise ValueError("Unterminated protobuf group")


def _int32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value if value < 1 << 31 else value - (1 << 32)


@dataclass
class Header:
    key: str = ""
    value: str = ""

    def encode(self) -> bytes:
        return _length_delimited(1, self.key.encode()) + _length_delimited(2, self.value.encode())

    @classmethod
    def decode(cls, data: bytes) -> Header:
        header = cls()
        for number, wire, value in _fields(data):
            if wire == 2 and number in (1, 2):
                setattr(header, "key" if number == 1 else "value", value.decode())
        return header


@dataclass
class Frame:
    SeqID: int = 0
    LogID: int = 0
    service: int = 0
    method: int = 0
    headers: list[Header] = field(default_factory=list)
    payload_encoding: str | None = None
    payload_type: str | None = None
    payload: bytes | None = None
    LogIDNew: str | None = None

    def encode(self) -> bytes:
        fields = [_integer(1, self.SeqID), _integer(2, self.LogID)]
        for number, value in ((3, self.service), (4, self.method)):
            if not -(1 << 31) <= value < 1 << 31:
                raise ValueError("Protobuf int32 outside int32 range")
            fields.append(_integer(number, value & ((1 << 64) - 1)))
        fields.extend(_length_delimited(5, header.encode()) for header in self.headers)
        for number, value in (
            (6, self.payload_encoding),
            (7, self.payload_type),
            (8, self.payload),
            (9, self.LogIDNew),
        ):
            if value is not None:
                fields.append(
                    _length_delimited(number, value.encode() if isinstance(value, str) else value)
                )
        return b"".join(fields)

    @classmethod
    def decode(cls, data: bytes) -> Frame:
        frame = cls()
        integers = {1: "SeqID", 2: "LogID", 3: "service", 4: "method"}
        strings = {6: "payload_encoding", 7: "payload_type", 9: "LogIDNew"}
        for number, wire, value in _fields(data):
            if wire == 0 and number in integers:
                setattr(frame, integers[number], _int32(value) if number in (3, 4) else value)
            elif wire == 2:
                if number == 5:
                    frame.headers.append(Header.decode(value))
                elif number == 8:
                    frame.payload = value
                elif number in strings:
                    setattr(frame, strings[number], value.decode())
        return frame


class FeishuHTTPMessenger:
    """Thread-safe, persistent HTTP transport for the Feishu messaging API."""

    def __init__(self, app_id: str, app_secret: str, *, timeout: float = 20.0) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._client = httpx.Client(timeout=timeout)
        self._lock = Lock()
        self._token = ""
        self._expires_at = 0.0

    def close(self) -> None:
        self._client.close()

    def _access_token(self, expired: str | None = None) -> str:
        with self._lock:
            if expired is not None and self._token == expired:
                self._expires_at = 0
            now = time.monotonic()
            if self._token and now < self._expires_at:
                return self._token
            response = self._client.post(
                _API + "/auth/v3/tenant_access_token/internal",
                json={"app_id": self._app_id, "app_secret": self._app_secret},
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("code") != 0 or not payload.get("tenant_access_token"):
                raise RuntimeError(f"Feishu token request failed: code={payload.get('code')}")
            self._token = payload["tenant_access_token"]
            lifetime = max(0, float(payload["expire"]))
            self._expires_at = now + lifetime - min(60, lifetime / 2)
            return self._token

    def _error(self, operation: str, payload: dict, *tokens: str) -> RuntimeError:
        if operation in {"image upload", "file upload"}:
            return RuntimeError(f"Feishu {operation} failed")
        message = str(payload.get("msg", ""))
        for secret in (self._app_secret, self._token, *tokens):
            if secret:
                message = message.replace(secret, "[redacted]")
        return RuntimeError(f"Feishu {operation} failed: code={payload.get('code')} msg={message}")

    def _request(self, operation: str, method: str, path: str, **kwargs: Any) -> dict:
        token = initial_token = self._access_token()
        for attempt in range(2):
            response = self._client.request(
                method,
                _API + path,
                headers={"Authorization": f"Bearer {token}"},
                **kwargs,
            )
            if response.status_code == 401 and attempt == 0:
                token = self._access_token(expired=token)
                continue
            try:
                payload = response.json()
            except ValueError:
                raise RuntimeError(
                    f"Feishu {operation} failed: HTTP {response.status_code}"
                ) from None
            if payload.get("code") in _TOKEN_EXPIRED and attempt == 0:
                token = self._access_token(expired=token)
                continue
            if payload.get("code") != 0 or not response.is_success:
                raise self._error(operation, payload, token, initial_token)
            return payload.get("data") or {}
        raise AssertionError("unreachable")

    def download_message_resource(
        self,
        message_id: str,
        file_key: str,
        *,
        resource_type: str = "file",
        max_bytes: int = 10 * 1024 * 1024,
    ) -> bytes:
        if max_bytes < 0:
            raise IngestError("附件大小限制须为非负数。")
        path = f"/im/v1/messages/{quote(message_id, safe='')}/resources/{quote(file_key, safe='')}"
        try:
            token = self._access_token()
            for attempt in range(2):
                with self._client.stream(
                    "GET",
                    _API + path,
                    params={"type": resource_type},
                    headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
                ) as response:
                    code = None
                    if response.status_code == 401:
                        if attempt:
                            raise IngestError("无法从飞书下载附件。")
                    elif response.is_success:
                        # JSON API errors can arrive with a 200 status. A real attachment,
                        # including JSON files, normally carries Content-Disposition.
                        possible_error = (
                            response.headers.get("content-type", "").startswith("application/json")
                            and "content-disposition" not in response.headers
                        )
                        limit = max(max_bytes, 65536) if possible_error else max_bytes
                        data = self._read_resource(response, limit, max_bytes)
                        if possible_error and len(data) <= 65536:
                            code = self._response_code(data)
                        if code not in _TOKEN_EXPIRED:
                            if len(data) > max_bytes:
                                raise IngestError(f"附件超过大小限制（{max_bytes} 字节）。")
                            return data
                    elif response.headers.get("content-type", "").startswith("application/json"):
                        # Bound error bodies independently of the attachment size limit.
                        code = self._response_code(self._read_resource(response, 65536, max_bytes))
                    if attempt or (response.status_code != 401 and code not in _TOKEN_EXPIRED):
                        logger.warning(
                            "Feishu download_message_resource failed: HTTP %s code=%s",
                            response.status_code,
                            code if type(code) is int else None,
                        )
                        raise IngestError("无法从飞书下载附件。")
                token = self._access_token(expired=token)
        except IngestError:
            raise
        except Exception as error:
            raise IngestError("无法从飞书下载附件。") from error
        raise IngestError("无法从飞书下载附件。")

    @staticmethod
    def _read_resource(response: httpx.Response, limit: int, max_bytes: int) -> bytes:
        with BytesIO() as data:
            for chunk in response.iter_bytes(chunk_size=min(65536, limit + 1)):
                if data.tell() + len(chunk) > limit:
                    raise IngestError(f"附件超过大小限制（{max_bytes} 字节）。")
                data.write(chunk)
            return data.getvalue()

    @staticmethod
    def _response_code(data: bytes) -> int | None:
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            return None
        code = payload.get("code") if isinstance(payload, dict) else None
        return code if type(code) is int else None

    def send_card(self, chat_id: str, card: dict[str, Any]) -> None:
        self._request(
            "send_card",
            "POST",
            "/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": chat_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )

    def reply_card(self, message_id: str, card: dict[str, Any]) -> str | None:
        return self._reply(message_id, "interactive", card, operation="reply_card").get(
            "message_id"
        )

    def deliver_deferred_card(
        self, chat_id: str, orig_message_id: str, card: dict[str, Any],
    ) -> None:
        try:
            self.reply_card(orig_message_id, card)
        except Exception:
            self.send_card(chat_id, card)

    def patch_card(self, message_id: str, card: dict[str, Any]) -> None:
        self._request(
            "patch_card",
            "PATCH",
            f"/im/v1/messages/{quote(message_id, safe='')}",
            json={"content": json.dumps(card, ensure_ascii=False)},
        )

    def reply_text(self, message_id: str, text: str) -> None:
        self._reply(message_id, "text", {"text": text})

    def reply_image(self, message_id: str, data: bytes, *, filename: str = "image.jpg") -> None:
        result = self._request(
            "image upload",
            "POST",
            "/im/v1/images",
            data={"image_type": "message"},
            files={"image": (filename, data)},
        )
        if not (key := result.get("image_key")):
            raise RuntimeError("Feishu image upload failed")
        self._reply(message_id, "image", {"image_key": key})

    def reply_file(self, message_id: str, data: bytes, *, filename: str) -> None:
        result = self._request(
            "file upload",
            "POST",
            "/im/v1/files",
            data={"file_type": "stream", "file_name": filename},
            files={"file": (filename, data)},
        )
        if not (key := result.get("file_key")):
            raise RuntimeError("Feishu file upload failed")
        self._reply(message_id, "file", {"file_key": key})

    def _reply(
        self,
        message_id: str,
        msg_type: str,
        content: dict[str, Any],
        *,
        operation: str | None = None,
    ) -> dict:
        return self._request(
            operation or f"reply_{msg_type}",
            "POST",
            f"/im/v1/messages/{quote(message_id, safe='')}/reply",
            json={"msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False)},
        )


class FeishuLiteEventHandler:
    def __init__(self, on_message: Callable, on_card_action: Callable) -> None:
        self._callbacks = {
            "im.message.receive_v1": on_message,
            "card.action.trigger": on_card_action,
        }

    def _do_without_validation(self, payload: bytes) -> Any:
        data = json.loads(payload)
        callback = self._callbacks.get(data.get("header", {}).get("event_type"))
        if callback is None:
            raise ValueError("Unsupported Feishu event type")
        # Match the SDK's attribute-based event objects, preserving action.value as a dict.
        event = data.get("event") or {}
        for name in ("message", "sender", "action", "context", "operator"):
            if isinstance(value := event.get(name), dict):
                if name == "message":
                    value = {
                        "message_id": None,
                        "chat_id": None,
                        "message_type": None,
                        "content": None,
                    } | value
                if name == "sender" and isinstance(value.get("sender_id"), dict):
                    value["sender_id"] = SimpleNamespace(**value["sender_id"])
                event[name] = SimpleNamespace(**value)
        return callback(
            SimpleNamespace(
                header=SimpleNamespace(**data["header"]), event=SimpleNamespace(**event)
            )
        )


@dataclass
class _Chunks:
    count: int
    expiry: asyncio.TimerHandle
    parts: dict[int, bytes] = field(default_factory=dict)


class _EndpointError(RuntimeError):
    def __init__(self, code: int) -> None:
        super().__init__(f"Feishu endpoint discovery failed (code {code})")
        self.retryable = code in {1, 1000040343}


class FeishuLiteWSClient:
    """Direct WebSocket client exposing the lifecycle hooks used by the bot runner."""

    _domain = _DOMAIN

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        event_handler: FeishuLiteEventHandler,
        timeout: float = 20.0,
        auto_reconnect: bool = True,
    ) -> None:
        import websockets

        self._websockets = websockets
        self._app_id = app_id
        self._app_secret = app_secret
        self._timeout = timeout
        self._event_handler = event_handler
        self._auto_reconnect = auto_reconnect
        self._loop = asyncio.get_running_loop()
        self._conn: Any = None
        self._receiver: asyncio.Task | None = None
        self._service_id = 0
        self._ping_interval = 120
        self._reconnect_count = -1
        self._reconnect_interval = 120
        self._reconnect_nonce = 30
        self._chunks: dict[str, _Chunks] = {}

    def _configure(self, client_config: Any) -> None:
        for field_name, attr in (
            ("PingInterval", "_ping_interval"),
            ("ReconnectCount", "_reconnect_count"),
            ("ReconnectInterval", "_reconnect_interval"),
            ("ReconnectNonce", "_reconnect_nonce"),
        ):
            value = (
                client_config.get(field_name)
                if isinstance(client_config, dict)
                else getattr(client_config, field_name, None)
            )
            if (
                type(value) is int
                and (value >= 0 or field_name == "ReconnectCount")
                and (field_name != "PingInterval" or value > 0)
            ):
                setattr(self, attr, value)

    def _get_conn_url(self) -> str:
        response = httpx.post(
            self._domain + "/callback/ws/endpoint",
            headers={"locale": "zh"},
            json={"AppID": self._app_id, "AppSecret": self._app_secret},
            timeout=self._timeout,
        )
        response.raise_for_status()
        endpoint = response.json()
        if endpoint.get("code") != 0:
            raise _EndpointError(endpoint.get("code"))
        data = endpoint["data"]
        if data.get("ClientConfig") is not None:
            self._configure(data["ClientConfig"])
        return data["URL"]

    async def _connect(self) -> None:
        if self._conn is not None:
            return
        conn_url = await asyncio.to_thread(self._get_conn_url)
        self._service_id = int(parse_qs(urlsplit(conn_url).query)["service_id"][0])
        connect = self._websockets.connect
        kwargs = {"proxy": None} if "proxy" in signature(connect).parameters else {}
        try:
            self._conn = await connect(conn_url, **kwargs)
        except Exception as error:
            # Discovery URLs contain credentials. Avoid exposing them in errors or logs.
            raise RuntimeError(
                f"Feishu WebSocket connection failed ({type(error).__name__})"
            ) from None
        self._receiver = asyncio.create_task(self._receive_message_loop())

    async def _receive_message_loop(self) -> None:
        while self._conn is not None:
            message = await self._conn.recv()
            if isinstance(message, bytes):
                await self._handle_message(message)

    async def _write_message(self, data: bytes) -> None:
        if self._conn is None:
            raise RuntimeError("Feishu WebSocket is disconnected")
        await self._conn.send(data)

    async def _ping_loop(self) -> None:
        while self._conn is not None:
            frame = Frame(service=self._service_id, headers=[Header("type", "ping")])
            await self._write_message(frame.encode())
            await asyncio.sleep(self._ping_interval)

    def _evict(self, message_id: str) -> None:
        if (chunks := self._chunks.pop(message_id, None)) is not None:
            chunks.expiry.cancel()

    def _combine(self, message_id: str, count: int, seq: int, payload: bytes) -> bytes | None:
        if count < 1 or not 0 <= seq < count:
            raise ValueError("Invalid Feishu chunk sequence")
        if count == 1:
            return payload
        chunks = self._chunks.get(message_id)
        if chunks is None:
            expiry = self._loop.call_later(_CHUNK_TTL, self._evict, message_id)
            chunks = self._chunks[message_id] = _Chunks(count, expiry)
        elif chunks.count != count:
            self._evict(message_id)
            raise ValueError("Inconsistent Feishu chunk count")
        else:
            chunks.expiry.cancel()
            chunks.expiry = self._loop.call_later(_CHUNK_TTL, self._evict, message_id)
        chunks.parts[seq] = payload
        if len(chunks.parts) == count:
            self._evict(message_id)
            return b"".join(chunks.parts[index] for index in range(count))
        return None

    async def _handle_message(self, message: bytes) -> None:
        try:
            frame = Frame.decode(message)
            headers = {header.key: header.value for header in frame.headers}
            payload = frame.payload or b""
            if frame.method == 0:
                if headers.get("type") == "pong" and payload:
                    self._configure(json.loads(payload))
                return
            if frame.method != 1 or headers.get("type") != "event":
                return
            payload = self._combine(
                headers["message_id"], int(headers["sum"]), int(headers["seq"]), payload
            )
            if payload is None:
                return
            started = time.monotonic()
            response: dict[str, Any] = {"code": 200}
            try:
                result = self._event_handler._do_without_validation(payload)
                if result is not None:
                    response["data"] = base64.b64encode(
                        json.dumps(result, ensure_ascii=False).encode(),
                    ).decode("ascii")
            except Exception as error:
                logger.warning("Feishu event dispatch failed (%s)", type(error).__name__)
                response = {"code": 500}
            frame.headers.append(Header("biz_rt", str(int((time.monotonic() - started) * 1000))))
            frame.payload = json.dumps(response).encode()
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            logger.warning("Invalid Feishu WebSocket frame (%s)", type(error).__name__)
            return
        await self._write_message(frame.encode())

    async def _disconnect(self) -> None:
        conn, self._conn = self._conn, None
        receiver, self._receiver = self._receiver, None
        if receiver is not None and receiver is not asyncio.current_task() and not receiver.done():
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        for message_id in list(self._chunks):
            self._evict(message_id)
        if conn is not None:
            await conn.close()

    async def _run_forever(self) -> None:
        attempts = 0
        while True:
            ping = None
            try:
                await self._connect()
                attempts = 0
                ping = asyncio.create_task(self._ping_loop())
                done, _ = await asyncio.wait(
                    (self._receiver, ping), return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    task.result()
            except Exception as error:
                if not self._auto_reconnect or (
                    isinstance(error, _EndpointError) and not error.retryable
                ):
                    raise
                logger.warning("Feishu WebSocket interrupted (%s)", type(error).__name__)
            finally:
                tasks = [task for task in (self._receiver, ping) if task is not None]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                self._receiver = None
                await self._disconnect()
            if not self._auto_reconnect:
                return
            if self._reconnect_count >= 0 and attempts >= self._reconnect_count:
                raise RuntimeError("Feishu WebSocket reconnect attempts exhausted")
            delay = (
                random.random() * self._reconnect_nonce
                if attempts == 0
                else self._reconnect_interval
            )
            attempts += 1
            await asyncio.sleep(delay)

    def start(self) -> None:
        self._loop.run_until_complete(self._run_forever())
