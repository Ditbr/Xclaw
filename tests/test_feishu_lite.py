"""Offline protocol, REST, and runtime coverage of the lightweight Feishu transport."""

import asyncio
import base64
import json
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from xclaw.channels import feishu_lite as lite
from xclaw.channels.feishu_lite import FeishuHTTPMessenger, FeishuLiteWSClient, Frame, Header
from xclaw.pipeline.errors import IngestError


@pytest.mark.parametrize(
    "frame",
    [
        Frame(headers=[Header("type", "ping")], service=123),
        Frame(
            SeqID=2**64 - 1,
            LogID=2**63,
            service=-(2**31),
            method=2**31 - 1,
            headers=[Header("type", "event"), Header("中文", "值"), Header("type", "event")],
            payload_encoding="gzip",
            payload_type="json",
            payload=b"\x00\xffhello",
            LogIDNew="日志",
        ),
        Frame(
            SeqID=128,
            service=-1,
            headers=[Header()],
            payload_encoding="",
            payload_type="",
            payload=b"",
            LogIDNew="",
        ),
    ],
)
def test_frame_matches_official_protobuf(frame):
    SDKFrame = pytest.importorskip("lark_oapi.ws.pb.pbbp2_pb2").Frame

    sdk = SDKFrame(SeqID=frame.SeqID, LogID=frame.LogID, service=frame.service, method=frame.method)
    for header in frame.headers:
        sdk.headers.add(key=header.key, value=header.value)
    for name in ("payload_encoding", "payload_type", "payload", "LogIDNew"):
        if getattr(frame, name) is not None:
            setattr(sdk, name, getattr(frame, name))
    wire = frame.encode()
    assert Frame.decode(wire) == frame
    assert sdk.SerializeToString() == wire
    assert Frame.decode(sdk.SerializeToString()) == frame
    decoded = SDKFrame()
    decoded.ParseFromString(wire)
    assert decoded == sdk


def test_frame_skips_unknown_fields_and_checks_wire_bounds():
    frame = Frame(service=432, payload=b"body", headers=[Header("type", "event")])
    # Fields 10–14 cover unknown varint, fixed64, length-delimited, group, and fixed32.
    unknown = b"\x50\x80\x01\x59" + b"12345678" + b"\x62\x03abc\x6b\x08\x01\x6c\x75abcd"
    assert Frame.decode(unknown + frame.encode()) == frame
    for invalid in (
        b"\x80",
        b"\x08" + b"\xff" * 10,
        b"\x42\x05ab",
        b"\x59a",
        b"\x00",
        b"\x76",
        b"\x6b",
        b"\x6c",
        b"\x6b\x74",
    ):
        with pytest.raises(ValueError):
            Frame.decode(invalid)


@pytest.fixture
def messenger_factory(monkeypatch):
    clients = []
    original = httpx.Client

    def make(handler):
        client = original(transport=httpx.MockTransport(handler))
        clients.append(client)
        monkeypatch.setattr(lite.httpx, "Client", lambda **_: client)
        return FeishuHTTPMessenger("app-id", "app-secret", timeout=2)

    yield make
    for client in clients:
        client.close()


def token_response(number=1, expiry=7200):
    return httpx.Response(
        200, json={"code": 0, "tenant_access_token": f"token-{number}", "expire": expiry}
    )


@pytest.mark.parametrize("failure", [99991663, 99991664, 99991668, 401])
def test_rest_refresh_retry_and_reuse(messenger_factory, failure):
    calls = []
    tokens = []

    def handle(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            assert request.method == "POST"
            assert request.url.host == "open.feishu.cn"
            assert json.loads(request.content) == {"app_id": "app-id", "app_secret": "app-secret"}
            tokens.append(request)
            return token_response(len(tokens))
        calls.append(request)
        if len(calls) == 1:
            if failure == 401:
                return httpx.Response(401, content=b"unauthorized")
            return httpx.Response(200, json={"code": failure})
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_reply"}})

    messenger = messenger_factory(handle)
    card = {"header": {"title": "卡片"}}
    assert messenger.reply_card("om_parent", card) == "om_reply"
    messenger.send_card("oc_chat", card)
    messenger.patch_card("om_reply", card)
    messenger.reply_text("om_parent", "你好")
    assert len(tokens) == 2
    assert [r.headers["Authorization"] for r in calls] == ["Bearer token-1"] + [
        "Bearer token-2"
    ] * 4
    first, retried, send, patch, reply = calls
    assert first.content == retried.content
    assert first.url.path == "/open-apis/im/v1/messages/om_parent/reply"
    assert json.loads(json.loads(first.content)["content"]) == card
    assert send.url.params["receive_id_type"] == "chat_id"
    assert json.loads(send.content)["receive_id"] == "oc_chat"
    assert patch.method == "PATCH" and json.loads(patch.content) == {
        "content": json.dumps(card, ensure_ascii=False),
    }
    assert json.loads(json.loads(reply.content)["content"]) == {"text": "你好"}
    messenger.close()
    assert messenger._client.is_closed


def test_token_refreshes_before_expiry_and_failed_retry_is_bounded(messenger_factory, monkeypatch):
    now = 1000
    monkeypatch.setattr(lite, "time", SimpleNamespace(monotonic=lambda: now))
    auth_calls = []
    requests = []
    fail = False

    def handle(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            auth_calls.append(request)
            return token_response(len(auth_calls), expiry=120)
        requests.append(request)
        if fail:
            return httpx.Response(200, json={"code": 99991664, "msg": "app-secret token-3"})
        return httpx.Response(200, json={"code": 0})

    messenger = messenger_factory(handle)
    messenger.reply_text("om", "one")
    now += 59
    messenger.reply_text("om", "two")
    now += 2
    messenger.reply_text("om", "three")
    assert len(auth_calls) == 2
    fail = True
    with pytest.raises(RuntimeError, match="Feishu reply_text failed: code=99991664") as error:
        messenger.reply_text("om", "four")
    assert "app-secret" not in str(error.value) and "token-3" not in str(error.value)
    assert len(auth_calls) == 3 and len(requests) == 5


def test_token_refresh_is_shared_by_concurrent_requests(messenger_factory):
    auth_calls = []
    barrier = Barrier(2)

    def handle(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            auth_calls.append(request)
            return token_response(len(auth_calls))
        if request.headers["Authorization"] == "Bearer token-1":
            barrier.wait(timeout=5)
            return httpx.Response(200, json={"code": 99991663})
        assert request.headers["Authorization"] == "Bearer token-2"
        return httpx.Response(200, json={"code": 0})

    messenger = messenger_factory(handle)
    with ThreadPoolExecutor(2) as executor:
        futures = [executor.submit(messenger.reply_text, "om", "text") for _ in range(2)]
        for future in futures:
            future.result(timeout=10)
    assert len(auth_calls) == 2


def test_rest_native_media_upload_and_reply(messenger_factory):
    calls = []

    def handle(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            return token_response()
        calls.append(request)
        if request.url.path.endswith("/images"):
            return httpx.Response(200, json={"code": 0, "data": {"image_key": "image-key"}})
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"code": 0, "data": {"file_key": "file-key"}})
        return httpx.Response(200, json={"code": 0})

    messenger = messenger_factory(handle)
    messenger.reply_image("om", b"test-image")
    messenger.reply_file("om", b"test-file", filename="report.pdf")
    image, image_reply, file, file_reply = calls
    assert b'name="image_type"\r\n\r\nmessage' in image.content
    assert b'name="image"; filename="image.jpg"' in image.content
    assert b"test-image" in image.content
    assert b'name="file_type"\r\n\r\nstream' in file.content
    assert b'name="file_name"\r\n\r\nreport.pdf' in file.content
    assert b'name="file"; filename="report.pdf"' in file.content
    assert b"test-file" in file.content
    for request, kind in ((image_reply, "image"), (file_reply, "file")):
        body = json.loads(request.content)
        assert body["msg_type"] == kind
        assert json.loads(body["content"]) == {f"{kind}_key": f"{kind}-key"}


class ChunkStream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.read_count = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk

    def close(self):
        self.closed = True


def test_resource_download_streams_and_stops_at_size_limit(messenger_factory):
    streams = []

    def handle(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            return token_response()
        assert request.url.path == "/open-apis/im/v1/messages/om/resources/key"
        assert request.url.params["type"] == "image"
        stream = ChunkStream([b"abc", b"def", b"ghi"])
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    messenger = messenger_factory(handle)
    with pytest.raises(IngestError, match="超过大小限制（5 字节）"):
        messenger.download_message_resource("om", "key", resource_type="image", max_bytes=5)
    assert streams[0].read_count == 2 and streams[0].closed
    assert (
        messenger.download_message_resource("om", "key", resource_type="image", max_bytes=9)
        == b"abcdefghi"
    )
    assert streams[1].closed
    with pytest.raises(IngestError, match="非负数"):
        messenger.download_message_resource("om", "key", max_bytes=-1)
    assert len(streams) == 2


@pytest.mark.parametrize("status", [200, 400, 401])
@pytest.mark.parametrize("with_disposition", [True, False])
def test_resource_download_retries_expired_token(messenger_factory, status, with_disposition):
    auth_calls = []

    def handle(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            auth_calls.append(request)
            return token_response(len(auth_calls))
        if request.headers["Authorization"] == "Bearer token-1":
            return httpx.Response(status, json={"code": 99991668})
        headers = {"content-type": "application/json"}
        if with_disposition:
            headers["content-disposition"] = 'attachment; filename="x.json"'
        return httpx.Response(200, headers=headers, content=b'{"code":1}')

    messenger = messenger_factory(handle)
    assert messenger.download_message_resource("om", "key", max_bytes=10) == b'{"code":1}'
    assert len(auth_calls) == 2


def data_frame(payload, *, message_id="event-id", count=1, seq=0):
    return Frame(
        SeqID=77,
        LogID=128,
        service=2,
        method=1,
        LogIDNew="log",
        headers=[
            Header("type", "event"),
            Header("message_id", message_id),
            Header("trace_id", "trace"),
            Header("sum", str(count)),
            Header("seq", str(seq)),
        ],
        payload=payload,
    )


def event_payload(event_type, event):
    return json.dumps(
        {"schema": "2.0", "header": {"event_type": event_type, "event_id": "e1"}, "event": event},
        ensure_ascii=False,
    ).encode()


async def test_lite_events_share_callbacks_and_acknowledge_reassembled_message_and_card(tmp_path):
    from xclaw.channels import feishu

    service = Mock()
    tasks = []

    def schedule(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    service._schedule.side_effect = schedule
    service.handle_text_message = AsyncMock()
    service.handle_image_message = AsyncMock()
    service.handle_file_message = AsyncMock()
    service.handle_card_action.return_value = feishu.CardToast("success", "已保存")
    reporter = feishu.BotRuntimeReporter(tmp_path, "feishu")
    client = feishu.build_feishu_lite_ws_client("id", "secret", service, reporter)
    client._conn = SimpleNamespace(send=AsyncMock(), close=AsyncMock())
    payload = event_payload(
        "im.message.receive_v1",
        {
            "sender": {"sender_id": {"open_id": "user"}},
            "message": {
                "chat_id": "chat",
                "message_id": "om",
                "message_type": "text",
                "content": json.dumps({"text": "中文"}),
            },
        },
    )
    split = len(payload) // 2
    for index, part in [(1, payload[split:]), (1, payload[split:]), (0, payload[:split])]:
        await client._handle_message(data_frame(part, count=2, seq=index).encode())
        if index == 1:
            client._conn.send.assert_not_awaited()
    await asyncio.gather(*tasks)
    service.handle_text_message.assert_awaited_once_with(
        chat_id="chat",
        message_id="om",
        sender_open_id="user",
        text="中文",
    )
    assert not client._chunks
    ack = Frame.decode(client._conn.send.call_args.args[0])
    assert ack.SeqID == 77 and ack.LogID == 128 and ack.LogIDNew == "log"
    assert json.loads(ack.payload) == {"code": 200}
    assert int(dict((h.key, h.value) for h in ack.headers)["biz_rt"]) >= 0

    card = event_payload(
        "card.action.trigger",
        {
            "action": {"value": {"action": "like", "nested": {"a": 1}}},
            "context": {"open_chat_id": "chat"},
            "operator": {"open_id": "user"},
        },
    )
    await client._handle_message(data_frame(card).encode())
    service.handle_card_action.assert_called_once_with(
        {"action": "like", "nested": {"a": 1}},
        chat_id="chat",
        open_id="user",
        event_id="e1",
    )
    ack = Frame.decode(client._conn.send.call_args.args[0])
    response = json.loads(ack.payload)
    assert response["code"] == 200
    assert json.loads(base64.b64decode(response["data"])) == {
        "toast": {"type": "success", "content": "已保存"},
    }
    await client._handle_message(data_frame(event_payload("unknown", {})).encode())
    assert json.loads(Frame.decode(client._conn.send.call_args.args[0]).payload) == {"code": 500}
    await client._disconnect()


async def test_chunk_ttl_eviction_and_empty_chunks(monkeypatch):
    handler = Mock()
    client = FeishuLiteWSClient("id", "secret", event_handler=handler)
    assert lite._CHUNK_TTL == 5
    monkeypatch.setattr(lite, "_CHUNK_TTL", 0.01)
    assert client._combine("incomplete", 2, 0, b"a") is None
    assert client._combine("empty", 2, 0, b"") is None
    assert client._combine("empty", 2, 1, b"b") == b"b"
    assert "empty" not in client._chunks
    await asyncio.sleep(0.03)
    assert not client._chunks
    assert client._combine("incomplete", 2, 1, b"b") is None
    with pytest.raises(ValueError):
        client._combine("incomplete", 3, 1, b"b")
    with pytest.raises(ValueError):
        client._combine("invalid", 2, 2, b"b")
    assert not client._chunks
    await client._disconnect()


@pytest.mark.parametrize("supports_proxy", [True, False])
async def test_endpoint_discovery_direct_connect_ping_and_pong(monkeypatch, supports_proxy):
    import websockets

    calls = []
    handler = Mock()
    config = {"PingInterval": 12, "ReconnectCount": 3, "ReconnectInterval": 4, "ReconnectNonce": 0}
    endpoint = "wss://example.test/ws?device_id=dev&service_id=123"
    client = FeishuLiteWSClient("id", "secret", event_handler=handler, timeout=3)

    def post(url, *, headers, json, timeout):
        assert url == "https://open.feishu.cn/callback/ws/endpoint"
        assert headers == {"locale": "zh"} and json == {"AppID": "id", "AppSecret": "secret"}
        assert timeout == 3
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"code": 0, "data": {"URL": endpoint, "ClientConfig": config}},
        )

    async def receive():
        await asyncio.Future()

    socket = SimpleNamespace(send=AsyncMock(), close=AsyncMock(), recv=receive)

    async def connect_with_proxy(url, *, proxy=True):
        calls.append((url, proxy))
        return socket

    async def connect_without_proxy(url):
        calls.append((url, None))
        return socket

    monkeypatch.setattr(lite.httpx, "post", post)
    monkeypatch.setattr(
        websockets, "connect", connect_with_proxy if supports_proxy else connect_without_proxy
    )
    await client._connect()
    assert calls == [(endpoint, None)]
    assert (
        client._ping_interval,
        client._reconnect_count,
        client._reconnect_interval,
        client._reconnect_nonce,
    ) == (12, 3, 4, 0)
    ping = asyncio.create_task(client._ping_loop())
    await asyncio.sleep(0)
    sent = Frame.decode(socket.send.call_args.args[0])
    assert sent == Frame(service=123, headers=[Header("type", "ping")])
    pong = Frame(
        headers=[Header("type", "pong")],
        payload=json.dumps(
            {
                "PingInterval": 7,
                "ReconnectCount": -1,
                "ReconnectInterval": 2,
                "ReconnectNonce": 1,
            }
        ).encode(),
    )
    await client._handle_message(pong.encode())
    assert (
        client._ping_interval,
        client._reconnect_count,
        client._reconnect_interval,
        client._reconnect_nonce,
    ) == (7, -1, 2, 1)
    ping.cancel()
    await asyncio.gather(ping, return_exceptions=True)
    await client._disconnect()
    socket.close.assert_awaited_once()


async def test_lite_reconnect_uses_server_retry_config(monkeypatch):
    client = FeishuLiteWSClient("id", "secret", event_handler=Mock())
    client._configure(SimpleNamespace(ReconnectCount=1, ReconnectNonce=0, ReconnectInterval=0))
    connect = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(client, "_connect", connect)
    with pytest.raises(RuntimeError, match="reconnect attempts exhausted"):
        await client._run_forever()
    assert connect.await_count == 2
    client._auto_reconnect = False
    with pytest.raises(RuntimeError, match="offline"):
        await client._run_forever()
    assert connect.await_count == 3


def test_transport_setting_and_sqlite_cache(tmp_path, monkeypatch):
    from pydantic import ValidationError

    from xclaw.config import Settings
    from xclaw.storage.db import Database

    monkeypatch.delenv("XCLAW_FEISHU_TRANSPORT", raising=False)
    assert Settings(_env_file=None).feishu_transport == "lite"
    monkeypatch.setenv("XCLAW_FEISHU_TRANSPORT", "sdk")
    assert Settings(_env_file=None).feishu_transport == "sdk"
    monkeypatch.setenv("XCLAW_FEISHU_TRANSPORT", "unknown")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
    db = Database(tmp_path / "cache.db")
    db.init_schema()
    for current in (db, Database(db.db_path, read_only=True)):
        with current.connect() as conn:
            assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2000
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


@pytest.mark.parametrize("combined", [False, True])
def test_default_lite_bot_starts_and_closes_without_sdk(tmp_path, monkeypatch, combined):
    from xclaw.channels import feishu, runner
    from xclaw.config import Settings
    from xclaw.storage.db import Database
    from xclaw.storage.vault import MarkdownVault

    monkeypatch.delenv("XCLAW_FEISHU_TRANSPORT", raising=False)
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        vault_dir=tmp_path / "vault",
        feishu_app_id="id",
        feishu_app_secret="secret",
    )
    assert settings.feishu_transport == "lite"
    db = Database(settings.db_path)
    db.init_schema()
    vault = MarkdownVault(settings.vault_dir)
    module = runner if combined else feishu
    messenger = Mock()
    monkeypatch.setattr(module, "FeishuHTTPMessenger", Mock(return_value=messenger))
    monkeypatch.setattr(
        module, "_load_feishu_sdk", AsyncMock(side_effect=AssertionError("SDK loaded"))
    )

    @asynccontextmanager
    async def no_provider(*args):
        yield None

    monkeypatch.setattr(module, "configured_embeddings", no_provider)
    monkeypatch.setattr(module, "shared_model_router", no_provider)
    original = module.build_feishu_lite_ws_client
    clients = []

    def build(*args, **kwargs):
        client = original(*args, **kwargs)
        clients.append(client)
        return client

    async def connect(client):
        client._receiver = asyncio.create_task(client._receive_message_loop())

    async def receive(client):
        signal.raise_signal(signal.SIGTERM)
        await asyncio.Future()

    monkeypatch.setattr(module, "build_feishu_lite_ws_client", build)
    monkeypatch.setattr(FeishuLiteWSClient, "_get_conn_url", lambda _: "wss://unused")
    monkeypatch.setattr(FeishuLiteWSClient, "_connect", connect)
    monkeypatch.setattr(FeishuLiteWSClient, "_receive_message_loop", receive)
    monkeypatch.setattr(FeishuLiteWSClient, "_ping_loop", lambda _: asyncio.sleep(60))
    previous = signal.getsignal(signal.SIGTERM)
    if combined:
        runner.run_all_bots(settings, db, vault, channels=["feishu"])
    else:
        feishu.run_feishu_bot(settings, db, vault)
    messenger.close.assert_called_once()
    module._load_feishu_sdk.assert_not_awaited()
    assert len(clients) == 1 and clients[0]._loop.is_closed()
    assert signal.getsignal(signal.SIGTERM) is previous


def test_import_isolation_in_fresh_processes(tmp_path):
    dashboard = """
import sys
from xclaw import cli
assert not any(name in sys.modules for name in (
    'xclaw.collectors.registry', 'xclaw.storage.backup', 'xclaw.storage.retrieval',
    'xclaw.storage.vault', 'xclaw.llm.embeddings', 'openai', 'lark_oapi'))
from xclaw.observability.app import create_dashboard_app
from xclaw.config import Settings
from xclaw.storage.db import Database
from fastapi.testclient import TestClient
settings = Settings(_env_file=None, data_dir='data', vault_dir='vault')
db = Database(settings.db_path)
db.init_schema()
application = create_dashboard_app(settings, db, start_alert_monitor=False)
with cli._pipeline_errors(), TestClient(application) as client:
    assert client.get('/').status_code == 200
assert not any(name in sys.modules for name in (
    'openai', 'lark_oapi', 'xclaw.storage.retrieval', 'xclaw.llm.embeddings',
    'xclaw.storage.backup', 'xclaw.storage.vault', 'xclaw.collectors.registry'))
"""
    lite_only = """
import sys
import xclaw.channels.feishu_lite
assert 'lark_oapi' not in sys.modules
assert 'openai' not in sys.modules
import xclaw.channels.runner
assert not any(name == 'lark_oapi' or name.startswith('lark_oapi.') for name in sys.modules)
"""
    for code in (dashboard, lite_only):
        completed = subprocess.run(
            [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=30
        )
        assert completed.returncode == 0, completed.stderr
