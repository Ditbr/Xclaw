"""Offline OneBot v11 coverage, including a real loopback WebSocket."""

import asyncio
import json
import socket
from contextlib import suppress
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest
from test_agent import ScriptedRouter, choice
from test_ingest_web import SynthesisRouter
from typer.testing import CliRunner

from xclaw import cli
from xclaw.channels import feishu, onebot
from xclaw.config import ONEBOT_DIGEST_CHAT_KEY, ONEBOT_REPLY_PREFIX_KEY, Settings
from xclaw.llm.image_gen import GeneratedImage
from xclaw.pipeline.errors import IngestError
from xclaw.pipeline.export import MAX_ARTIFACT_BYTES
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault

BOT, USER, GROUP = 9001, 1001, 2001


class ActionSocket:
    def __init__(self, actions):
        self.actions = actions
        self.requests = []
        self.respond = lambda action, params: {}

    async def send(self, message):
        frame = json.loads(message)
        action, params = frame["action"], frame["params"]
        self.requests.append((action, params))
        result = self.respond(action, params)
        self.actions.accept_response({
            "echo": frame["echo"], "status": "ok", "retcode": 0, "data": result,
        })


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", vault_dir=tmp_path / "vault",
        profile_path=tmp_path / "profile.md", embed_api_key="", vision_api_key="test",
        onebot_ws_url="ws://127.0.0.1:3001", qq_progress_notice_seconds=0,
    )
    settings.ensure_directories()
    db = Database(settings.db_path)
    db.init_schema()
    return db, settings, MarkdownVault(settings.vault_dir)


@pytest.fixture
async def wire(workspace):
    db, _, _ = workspace
    actions = onebot.OneBotActionClient(asyncio.get_running_loop())
    socket = ActionSocket(actions)
    actions.attach(socket)
    yield onebot.OneBotAPIMessenger(actions, db), socket
    actions.detach()


def segment(kind, **data):
    return {"type": kind, "data": data}


def message(message_id, body, *, user=USER, group=None, card="", nickname=""):
    event = {
        "post_type": "message", "message_type": "private" if group is None else "group",
        "user_id": user, "self_id": BOT, "message_id": message_id,
        "sender": {"user_id": user, "card": card, "nickname": nickname},
    }
    if group is not None:
        event["group_id"] = group
    event["raw_message" if isinstance(body, str) else "message"] = body
    return event


def replies(socket):
    return [
        "".join(part["data"]["text"] for part in params["message"] if part["type"] == "text")
        for action, params in socket.requests if action in {"send_private_msg", "send_group_msg"}
    ]


async def test_private_text_admin_and_channel_settings(workspace, wire):
    db, settings, _ = workspace
    messenger, socket = wire
    settings.onebot_admin_user_ids = " , 1002, 1003 , "
    settings.onebot_access_token = "mock-token"
    assert settings.onebot_admin_user_id_set == frozenset({"1002", "1003"})
    assert "mock-token" not in repr(settings)
    db.set_app_setting(ONEBOT_REPLY_PREFIX_KEY, "QQ：")
    router = ScriptedRouter([[choice({"content": "看 https://example.com。"}, "stop")]])
    service = onebot.OneBotService(db, settings, messenger, router=router)

    assert await service.handle_event(message(1, [segment("text", text="你好")]))
    assert router.requests[0][0][-1] == {"role": "user", "content": "你好"}
    assert socket.requests[0][0] == "send_private_msg"
    assert socket.requests[0][1]["user_id"] == USER
    assert replies(socket)[0] == "QQ：\n\n看 https://example.com。"
    assert await service.handle_event(message(2, "/bind"))
    assert "仅限管理员" in replies(socket)[-1]
    assert await service.handle_event(message(3, "/bind", user=1002))
    assert db.get_app_setting(ONEBOT_DIGEST_CHAT_KEY) == "onebot:private:1002"


@pytest.mark.parametrize("caption", ["这是什么？", "/edit 给车换个颜色"])
async def test_private_image_qa_and_edit(workspace, wire, monkeypatch, caption):
    db, settings, vault = workspace
    messenger, socket = wire
    socket.respond = lambda action, params: {"base64": "dXBsb2Fk"}
    analyze = AsyncMock(return_value="一辆车。")
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edited.png"))
    monkeypatch.setattr(feishu, "analyze_image", analyze)
    monkeypatch.setattr(feishu, "edit_image_bytes", edit)
    service = onebot.OneBotService(db, settings, messenger, vault=vault)

    assert await service.handle_event(message(
        1, [segment("image", file="image.jpg"), segment("text", text=caption)],
    ))
    assert socket.requests[0] == ("get_image", {"file": "image.jpg"})
    if caption.startswith("/edit"):
        assert edit.await_args.args == (b"upload", "给车换个颜色")
        analyze.assert_not_awaited()
        assert socket.requests[1] == ("send_private_msg", {
            "user_id": USER, "message": [segment("image", file="base64://ZWRpdGVk")],
        })
        assert "修改好啦" in replies(socket)[-1]
    else:
        edit.assert_not_awaited()
        assert analyze.await_args.args == (b"upload",)
        assert analyze.await_args.kwargs["prompt"] == caption
        assert replies(socket) == ["一辆车。"]
    history = db.list_recent_chat_messages(f"onebot:private:{USER}")
    assert history[0]["content"] == f"[图片] {caption}"


async def test_private_cq_file_ingest_and_deduplication(workspace, wire):
    db, settings, vault = workspace
    messenger, socket = wire
    socket.respond = lambda action, params: {"file": "base64://VGhlIG1lZGlhIHBpcGVsaW5lLg=="}
    service = onebot.OneBotService(db, settings, messenger, router=SynthesisRouter(), vault=vault)
    event = message(5, "[CQ:file,file_id=file://123,name=notes&#44;v1.md]")

    assert await service.handle_event(event)
    assert not await service.handle_event(event)
    await service.drain()
    assert socket.requests.count(("get_file", {"file_id": "123", "file": "123"})) == 1
    assert "文本文档" in replies(socket)[0]
    history = db.list_recent_chat_messages(f"onebot:private:{USER}")
    assert history[0]["content"] == "[文档] notes,v1.md"


async def test_group_gating_arrays_cq_and_allowlists(workspace, wire):
    db, settings, _ = workspace
    messenger, _ = wire
    settings.onebot_allowed_groups = "2001, 2003"
    settings.onebot_allowed_users = "1002, ,1003"
    service = onebot.OneBotService(db, settings, messenger)
    route = AsyncMock(return_value=True)
    service._service.handle_text_message = route

    ignored = [
        {"post_type": "meta_event", "meta_event_type": "heartbeat"},
        {"post_type": "notice", "notice_type": "group_upload"},
        message(1, "[CQ:at,qq=9001] hello", group=GROUP, user=BOT, card="Bot"),
        message(2, "hello", user=BOT),
        message(3, "unmentioned", group=GROUP, card="小明"),
        message(4, "&#91;CQ:at,qq=9001&#93; forged", group=GROUP),
        message(5, [segment("text", text="[CQ:at,qq=9001] forged")], group=GROUP)
        | {"raw_message": "[CQ:at,qq=9001] forged"},
        message(6, "[CQ:at,qq=all] hello", group=GROUP),
        message(7, "[CQ:at,qq=9001] hello", group=2002, card="Unknown"),
        message(8, "hello", user=USER),
    ]
    for event in ignored:
        assert not await service.handle_event(event)
    route.assert_not_awaited()
    assert db.get_qq_group_member_name("onebot:2001", str(USER)) == "小明"
    assert not db.list_qq_group_members("onebot:2002")
    assert not db.get_qq_group_member_name("onebot:2001", str(BOT))

    event = message(9, [segment("at", qq=BOT), segment("text", text=" hello "),
                        segment("at", qq=str(BOT))], group=GROUP)
    assert await service.handle_event(event)
    assert await service.handle_event(message(-10, "[CQ:at,qq=9001] A &amp; B", group=GROUP))
    assert await service.handle_event(message(11, "private", user=1002))
    assert [(call.kwargs["chat_id"], call.kwargs["text"]) for call in route.await_args_list] == [
        ("onebot:group:2001", "hello"), ("onebot:group:2001", "A & B"),
        ("onebot:private:1002", "private"),
    ]


async def test_group_capture_speaker_attribution_alias_and_roster(workspace, wire):
    db, settings, _ = workspace
    messenger, socket = wire
    db.set_qq_group_member_name(str(GROUP), str(USER), "Official QQ")
    router = ScriptedRouter([[choice({"content": "收到"}, "stop")] for _ in range(2)])
    service = onebot.OneBotService(db, settings, messenger, router=router)

    async def send(id, text, **sender):
        return await service.handle_event(message(id, text, group=GROUP, **sender))

    assert not await send(1, "随便聊聊", card=" 小明 ", nickname="旧昵称")
    assert not await send(2, "随便聊聊", user=1002, nickname="小红")
    assert await send(3, "[CQ:at,qq=9001] 问个问题", card="小明")
    assert router.requests[0][0][-1]["content"] == "[小明] 问个问题"
    assert "小红" in router.requests[0][0][0]["content"]
    assert not await send(4, "新名片", card="大明")
    assert db.get_qq_group_member_name("onebot:2001", str(USER)) == "大明"
    assert await send(5, "[CQ:at,qq=9001] 叫我 明哥", card="大明")
    assert not await send(5, "[CQ:at,qq=9001] 叫我 明哥", card="大明")
    assert await send(6, "[CQ:at,qq=9001] 再问一个问题", card="更新的名片")
    assert router.requests[1][0][-1]["content"] == "[明哥] 再问一个问题"
    assert await send(7, "[CQ:at,qq=9001] 群成员名单")
    assert all(name in replies(socket)[-1] for name in ("明哥", "小红"))
    assert "Official QQ" not in replies(socket)[-1]
    assert db.get_qq_group_member_name(str(GROUP), str(USER)) == "Official QQ"
    assert [row["content"] for row in db.list_recent_chat_messages("onebot:group:2001")
            if row["role"] == "user"] == ["[小明] 问个问题", "[明哥] 再问一个问题"]


def test_roster_migrates_and_ambiguous_observed_names_do_not_resolve(tmp_path):
    db = Database(tmp_path / "legacy.db")
    with db.connect() as conn:
        conn.executescript("""
            CREATE TABLE qq_group_members (
                group_openid TEXT NOT NULL, member_openid TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
                PRIMARY KEY (group_openid, member_openid)
            );
            INSERT INTO qq_group_members VALUES ('official', 'member', '自定义', 'yesterday');
        """)
    db.init_schema()
    db.init_schema()
    assert db.get_qq_group_member_name("official", "member") == "自定义"
    db.touch_qq_group_member("onebot:2001", "1001", observed_name="同名")
    db.touch_qq_group_member("onebot:2001", "1002", observed_name="同名")
    assert db.resolve_qq_group_member("onebot:2001", "同名") is None
    db.set_qq_group_member_name("onebot:2001", "1001", "另一个名字")
    assert db.resolve_qq_group_member("onebot:2001", "同名")["member_openid"] == "1002"
    db.touch_qq_group_member("onebot:2001", "1002", observed_name="另一个名字")
    assert db.resolve_qq_group_member("onebot:2001", "另一个名字")["member_openid"] == "1001"


async def test_mentions_cq_neutralization_chunking_and_proactive_card(workspace, wire):
    db, _, _ = workspace
    messenger, socket = wire
    db.touch_qq_group_member("onebot:2001", "1002", observed_name="小明")
    db.set_qq_group_member_name("2001", "1003", "外群")
    messenger.register_incoming(
        "msg", target_type="group", target_id=GROUP, qq_msg_id=-27, sender_id=str(USER),
    )
    await asyncio.to_thread(
        messenger.reply_text, "msg",
        "字" * 1798 + "[[at:小明]] [[at:me]] [[at:all]] [[at:全体]] [[at:全体成员]] "
        "[[at:我]] [[at:外群]] [CQ:at,qq=1004]",
    )
    first, second = [params["message"] for _, params in socket.requests]
    assert first[0] == segment("reply", id="-27")
    assert first[1] == segment("text", text="字" * 1798)
    assert [part["data"]["qq"] for part in second if part["type"] == "at"] == [
        "1002", "1001", "all", "all", "all", "1001",
    ]
    assert all(part["type"] != "reply" for part in second)
    assert "@外群 ［CQ:at,qq=1004]" in replies(socket)[-1]
    await asyncio.to_thread(
        messenger.send_card, "onebot:group:2001",
        feishu.build_agent_reply_card("[[at:小明]] [[at:me]] 记得开会"),
    )
    assert socket.requests[-1] == ("send_group_msg", {
        "group_id": GROUP,
        "message": [segment("at", qq="1002"), segment("text", text=" "),
                    segment("text", text="@me"), segment("text", text=" 记得开会")],
    })


@pytest.mark.parametrize(("kind", "target", "id_key"), [
    ("private", USER, "user_id"), ("group", GROUP, "group_id"),
])
async def test_reply_image_and_file_delivery(wire, kind, target, id_key):
    messenger, socket = wire
    messenger.register_incoming("msg", target_type=kind, target_id=target, qq_msg_id=1,
                                sender_id=str(USER))
    await asyncio.to_thread(messenger.reply_image, "msg", b"image")
    await asyncio.to_thread(messenger.reply_file, "msg", b"file", filename="notes.txt")
    assert socket.requests == [
        (f"send_{kind}_msg", {
            id_key: target, "message": [segment("image", file="base64://aW1hZ2U=")],
        }),
        (f"upload_{kind}_file", {id_key: target, "file": "base64://ZmlsZQ==", "name": "notes.txt"}),
    ]
    with pytest.raises(ValueError, match="bytes"):
        await asyncio.to_thread(messenger.reply_image, "msg", b"x" * (MAX_ARTIFACT_BYTES + 1))
    with pytest.raises(ValueError, match="filename"):
        await asyncio.to_thread(messenger.reply_file, "msg", b"x", filename="../notes.txt")
    assert len(socket.requests) == 2


async def test_download_pins_dns_checks_redirects_and_enforces_limits(wire, monkeypatch):
    messenger, _ = wire
    real_client = httpx.AsyncClient
    seen = []

    def resolve(host, port, *, type):
        assert host == "cdn.example.test"
        return [(socket.AF_INET, type, 0, "", ("93.184.216.34", port))]

    def attachment_server(request):
        seen.append(request.url.path)
        assert request.url.host == "93.184.216.34"
        assert request.headers["Host"] == "cdn.example.test"
        assert request.extensions["sni_hostname"] == "cdn.example.test"
        assert "Authorization" not in request.headers
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/private"})
        return httpx.Response(200, content=b"safe")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(attachment_server), **kwargs),
    )
    messenger.register_incoming("msg", target_type="private", target_id=USER, qq_msg_id=1,
                                sender_id=str(USER))
    for key in ("success", "redirect"):
        messenger.register_attachment(
            "msg", key, onebot.OneBotAttachment("file", url=f"https://cdn.example.test/{key}"),
        )
    assert await asyncio.to_thread(messenger.download_message_resource, "msg", "success") == b"safe"
    with pytest.raises(IngestError, match="size limit"):
        await asyncio.to_thread(
            messenger.download_message_resource, "msg", "success", max_bytes=3,
        )
    with pytest.raises(IngestError, match="public IP"):
        await asyncio.to_thread(messenger.download_message_resource, "msg", "redirect")
    with pytest.raises(IngestError, match="unavailable"):
        await asyncio.to_thread(messenger.download_message_resource, "other-msg", "success")
    assert seen == ["/success", "/success", "/redirect"]


async def test_attachment_paths_are_never_opened_and_inline_limit_is_enforced(wire, tmp_path):
    messenger, socket = wire
    path = tmp_path / "private.txt"
    path.write_bytes(b"local test file")
    messenger.register_incoming("msg", target_type="group", target_id=GROUP, qq_msg_id=1,
                                sender_id=str(USER))
    messenger.register_attachment(
        "msg", "image", onebot.OneBotAttachment("image", file_id="cache.jpg"),
    )
    messenger.register_attachment(
        "msg", "local", onebot.OneBotAttachment("file", file_id=str(path)),
    )
    socket.respond = lambda action, params: {"file": str(path), "url": str(path)}
    with pytest.raises(IngestError, match="downloadable"):
        await asyncio.to_thread(
            messenger.download_message_resource, "msg", "image", resource_type="image",
        )
    with pytest.raises(IngestError, match="downloadable"):
        await asyncio.to_thread(messenger.download_message_resource, "msg", "local")
    assert socket.requests == [("get_image", {"file": "cache.jpg"})]
    socket.respond = lambda action, params: {"base64": "dGVzdA=="}
    with pytest.raises(IngestError, match="size limit"):
        await asyncio.to_thread(
            messenger.download_message_resource, "msg", "image", resource_type="image", max_bytes=3,
        )


async def test_group_file_resolves_backend_cdn_url(wire, monkeypatch):
    messenger, socket = wire
    file_id = "/f26e895c-824d-4fef-a195-f472a1cff78c"
    url = "https://files.example.test/notes"
    messenger.register_incoming(
        "msg", target_type="group", target_id=GROUP, qq_msg_id=1, sender_id=str(USER),
    )
    messenger.register_attachment(
        "msg", "resource", onebot.OneBotAttachment("file", file_id=file_id),
    )
    socket.respond = lambda action, params: {"url": url}
    fetch = AsyncMock(return_value=b"file")
    monkeypatch.setattr(messenger, "_fetch_attachment", fetch)

    result = await asyncio.to_thread(
        messenger.download_message_resource, "msg", "resource", max_bytes=1024,
    )
    assert result == b"file"
    assert socket.requests == [("get_group_file_url", {"group_id": GROUP, "file_id": file_id})]
    fetch.assert_awaited_once_with(url, 1024)


async def test_websocket_correlates_actions_spawns_events_and_reconnects(workspace):
    from websockets.asyncio.server import serve

    _, settings, _ = workspace
    settings.onebot_access_token = "test-onebot-token"
    actions = onebot.OneBotActionClient(asyncio.get_running_loop(), timeout=2)
    service = Mock(handle_event=AsyncMock(), drain=AsyncMock())
    events_handled = asyncio.Event()
    connections = []
    handler_errors = []

    async def handle_event(event):
        assert event == message(42, "hello")
        result = await asyncio.to_thread(actions.call, "event_reply", {"value": 3})
        assert result == 3
        events_handled.set()

    service.handle_event.side_effect = handle_event

    async def serve_connection(websocket):
        try:
            connections.append(websocket.request.headers.get("Authorization"))
            if len(connections) == 1:
                await websocket.send("malformed frame")
                await websocket.send(json.dumps({"echo": [], "status": "ok"}))
                await websocket.send(json.dumps({"post_type": "meta_event"}))
                await websocket.send(json.dumps(message(42, "hello")))
                requests = [json.loads(await websocket.recv()) for _ in range(3)]
                echoes = {UUID(hex=request["echo"]) for request in requests}
                assert len(echoes) == 3
                for request in reversed(requests):
                    await websocket.send(json.dumps({
                        "echo": request["echo"], "status": "ok", "retcode": 0,
                        "data": request["params"]["value"],
                    }))
                pending = json.loads(await websocket.recv())
                assert pending["action"] == "disconnect"
                await websocket.close()
            else:
                await websocket.send(json.dumps({"post_type": "meta_event"}))
                await websocket.wait_closed()
        except Exception as error:
            handler_errors.append(error)
            raise

    async with serve(serve_connection, "127.0.0.1", 0) as server, asyncio.timeout(8):
        settings.onebot_ws_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        gateway = onebot.OneBotWebSocketClient(settings, actions, service)
        gateway_task = asyncio.create_task(gateway.run_forever())
        try:
            while actions._socket is None:
                await asyncio.sleep(0.01)
            results = await asyncio.gather(*(
                asyncio.to_thread(actions.call, "lookup", {"value": value}) for value in (1, 2)
            ))
            assert results == [1, 2]
            await events_handled.wait()
            with pytest.raises(onebot.OneBotActionError, match="disconnected"):
                await asyncio.to_thread(actions.call, "disconnect", {})
            while len(connections) < 2:
                await asyncio.sleep(0.01)
            assert connections == ["Bearer test-onebot-token"] * 2
            assert not actions._pending
        finally:
            gateway_task.cancel()
            with suppress(asyncio.CancelledError):
                await gateway_task
    service.handle_event.assert_awaited_once()
    service.drain.assert_awaited_once()
    assert not handler_errors


async def test_action_timeout_clears_inflight_request():
    actions = onebot.OneBotActionClient(asyncio.get_running_loop(), timeout=0.02)
    socket = Mock(send=AsyncMock())
    actions.attach(socket)
    with pytest.raises(onebot.OneBotActionError, match="timed out"):
        await asyncio.to_thread(actions.call, "no_response", {})
    assert not actions._pending
    echo = json.loads(socket.send.await_args.args[0])["echo"]
    actions.accept_response({"echo": echo, "status": "ok", "retcode": 0})
    assert not actions._pending
    with pytest.raises(RuntimeError, match="worker thread"):
        actions.call("no_response", {})


@pytest.mark.parametrize(("arguments", "url", "expected"), [
    (["--interval", "4"], "", "requires --with-heartbeat"),
    (["--with-heartbeat", "--interval", "0"], "", "Invalid value"),
    ([], "", "XCLAW_ONEBOT_WS_URL"),
    ([], "http://localhost:3001", "ws:// or wss://"),
    ([], "ws://user:redacted@localhost:3001", "ws:// or wss://"),
    ([], "ws://localhost:70000", "ws:// or wss://"),
])
def test_cli_serve_onebot_validation(workspace, monkeypatch, arguments, url, expected):
    db, settings, vault = workspace
    settings.onebot_ws_url = url
    monkeypatch.setattr(cli, "_load_runtime", lambda: (settings, db, vault))
    result = CliRunner().invoke(cli.app, ["serve-onebot", *arguments])
    assert result.exit_code != 0
    assert expected in result.output
    assert "redacted" not in result.output


def test_cli_serve_onebot_forwards_options(workspace, monkeypatch):
    db, settings, vault = workspace
    monkeypatch.setattr(cli, "_load_runtime", lambda: (settings, db, vault))
    run = Mock()
    monkeypatch.setattr(onebot, "run_onebot_bot", run)
    result = CliRunner().invoke(cli.app, ["serve-onebot", "--with-heartbeat", "--interval", "7"])
    assert result.exit_code == 0
    run.assert_called_once_with(settings, db, vault, with_heartbeat=True, interval_minutes=7)
