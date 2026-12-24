import asyncio
import base64
import json
import struct
import zlib
from copy import deepcopy
from hashlib import sha256

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from xclaw.config import Settings
from xclaw.observability.app import _api_gzip, create_dashboard_app
from xclaw.observability.napcat import (
    NapCatClient,
    NapCatUnauthorized,
    hash_token,
    resolve_napcat_url,
)
from xclaw.observability.qr import encode_qr_matrix, qr_png_data_url
from xclaw.storage.db import Database

API = "/api/napcat"
QR_URL = "https://ssl.ptlogin2.qq.com/ptqrshow?ticket=" + "Q" * 98
SERVER_TOKEN = "fixture-WebUI-token"
CREDENTIAL = "fixture-bearer-credential"
ENDPOINT_TOKEN = "endpoint:/private-token"


@pytest.mark.parametrize(
    ("size", "version"),
    [
        (1, 1),
        (15, 2),
        (27, 3),
        (43, 4),
        (63, 5),
        (85, 6),
        (107, 7),
        (123, 8),
        (153, 9),
        (181, 10),
        (213, 10),
    ],
)
def test_qr_versions_and_function_patterns(size, version):
    matrix = encode_qr_matrix("X" * size)
    width = 17 + 4 * version
    assert len(matrix) == width and all(len(row) == width for row in matrix)
    for x, y in ((0, 0), (width - 7, 0), (0, width - 7)):
        for dy in range(7):
            for dx in range(7):
                assert matrix[y + dy][x + dx] is (max(abs(dx - 3), abs(dy - 3)) != 2)
    for pos in range(8, width - 8):
        assert matrix[6][pos] is matrix[pos][6] is (pos % 2 == 0)
    assert matrix[width - 8][8] is True
    if version > 1:
        center = width - 7
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                assert matrix[center + dy][center + dx] is (max(abs(dx), abs(dy)) != 1)
    if version >= 7:
        # The two Golay-protected version fields must agree and match the spec.
        version_codes = {7: 0x07C94, 8: 0x085BC, 9: 0x09A99, 10: 0x0A4D3}
        for i in range(18):
            x, y = width - 11 + i % 3, i // 3
            assert matrix[y][x] is matrix[x][y] is bool(version_codes[version] & (1 << i))


@pytest.mark.parametrize("payload", ["short", QR_URL, "QQ 登录 🌎"])
def test_qr_png_is_deterministic_and_renders_the_matrix(payload):
    scale, border = 3, 4
    data_url = qr_png_data_url(payload, scale=scale, border=border)
    assert data_url == qr_png_data_url(payload, scale=scale, border=border)
    prefix, base64_png = data_url.split(",", 1)
    assert prefix == "data:image/png;base64"
    png = base64.b64decode(base64_png, validate=True)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    offset, chunks = 8, {}
    while offset < len(png):
        size, tag = struct.unpack_from(">I4s", png, offset)
        data = png[offset + 8 : offset + 8 + size]
        assert struct.unpack_from(">I", png, offset + 8 + size)[0] == zlib.crc32(tag + data)
        chunks[tag] = data
        offset += size + 12
    assert offset == len(png)
    assert list(chunks) == [b"IHDR", b"IDAT", b"IEND"]
    assert chunks[b"IEND"] == b""
    matrix = encode_qr_matrix(payload)
    width = (len(matrix) + border * 2) * scale
    assert struct.unpack(">IIBBBBB", chunks[b"IHDR"]) == (width, width, 8, 0, 0, 0, 0)
    pixels = zlib.decompress(chunks[b"IDAT"])
    assert len(pixels) == width * (width + 1)
    for y in range(width):
        assert pixels[y * (width + 1)] == 0
        for x in range(width):
            row, col = y // scale - border, x // scale - border
            inside = 0 <= row < len(matrix) and 0 <= col < len(matrix)
            assert pixels[y * (width + 1) + x + 1] == (0 if inside and matrix[row][col] else 255)


@pytest.mark.parametrize("payload", ["", "x" * 214, "猫" * 72])
def test_qr_rejects_empty_or_oversized_text(payload):
    with pytest.raises(ValueError, match="QR text"):
        qr_png_data_url(payload)


@pytest.mark.parametrize(
    ("explicit", "onebot", "expected"),
    [
        (
            " https://example.invalid:8443/webui/ ",
            "ws://napcat",
            "https://example.invalid:8443/webui",
        ),
        ("", "ws://napcat:3001/onebot?ignored", "http://napcat:6099"),
        ("", "wss://LOCALHOST:3001", "http://localhost:6099"),
        ("", "ws://127.8.1.2", "http://127.8.1.2:6099"),
        ("", "ws://192.168.1.2", "http://192.168.1.2:6099"),
        ("", "ws://[::1]:3001/", "http://[::1]:6099"),
        ("", "ws://[fd00::2]", "http://[fd00::2]:6099"),
        ("", "ws://[::ffff:10.1.2.3]", "http://[::ffff:10.1.2.3]:6099"),
        ("", "ws://8.8.8.8:3001", None),
        ("", "ws://example.invalid:3001", None),
        ("", "ws://0x08080808", None),
        ("", "ws://[broken", None),
        ("", "", None),
    ],
)
def test_upstream_url_resolution(explicit, onebot, expected):
    assert (
        resolve_napcat_url(
            Settings(
                _env_file=None,
                dashboard_napcat_url=explicit,
                onebot_ws_url=onebot,
            )
        )
        == expected
    )


@pytest.mark.parametrize(
    "url",
    [
        "ftp://napcat",
        "http:///napcat",
        "http://name:secret@napcat",
        "http://@napcat",
        "https://napcat?",
        "http://napcat#a",
        "https://napcat:70000",
        "http://napcat\\other",
    ],
)
def test_invalid_explicit_url_never_falls_back(url):
    with pytest.raises(ValueError, match="URL"):
        resolve_napcat_url(
            Settings(_env_file=None, dashboard_napcat_url=url, onebot_ws_url="ws://napcat")
        )


def test_settings_timeout_and_token_repr():
    for value in (0, 60.1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, dashboard_napcat_timeout_seconds=value)
    settings = Settings(_env_file=None, dashboard_napcat_token=SERVER_TOKEN)
    assert settings.dashboard_napcat_timeout_seconds == 10
    assert SERVER_TOKEN not in repr(settings)


def ok(data=None):
    return httpx.Response(200, json={"code": 0, "data": data})


def failure(message, code=-1):
    return httpx.Response(200, json={"code": code, "message": message})


class Upstream:
    def __init__(self):
        self.calls = []
        self.overrides = {}
        self.status = {"isLogin": True, "coreReady": True, "loginPhase": "online"}
        self.config = {
            "fileLog": True,
            "consoleLog": False,
            "fileLogLevel": "info",
            "consoleLogLevel": "info",
            "bypass": {"hook": True, "window": "TRUE", "unknown": True},
        }
        self.ob11 = {
            "network": {
                "websocketServers": [
                    None,
                    {
                        "name": f"server {ENDPOINT_TOKEN}",
                        "host": "::1",
                        "port": 3001,
                        "enable": True,
                        "heartInterval": "30000",
                        "token": ENDPOINT_TOKEN,
                        "unknown": {"keep": True},
                    },
                ],
                "websocketClients": [
                    {
                        "url": "wss://napcat.invalid/endpoint%3A%2Fprivate-token",
                        "messagePostFormat": ENDPOINT_TOKEN,
                    }
                ],
                "httpServers": [{"host": "localhost", "port": 3002, "token": "   "}],
                "httpSseServers": [{"port": 3003}],
                "httpClients": [{"url": "https://napcat.invalid/post"}],
                "unknown": [{"token": "undisclosed-token"}],
            },
            "unknown": ["keep"],
        }

    def __call__(self, request):
        assert request.url.scheme == "http" and request.url.host == "napcat"
        assert request.url.path.startswith("/webui/api/")
        path = request.url.path.removeprefix("/webui/api/")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body, request.headers.get("Authorization")))
        if path in self.overrides:
            return self.overrides[path](request, body)
        if path == "auth/login":
            assert request.method == "POST" and "authorization" not in request.headers
            return ok({"Credential": CREDENTIAL})
        assert request.headers["Authorization"] == f"Bearer {CREDENTIAL}"
        if path == "Debug/call":
            assert body["params"] == {}
            if body["action"] == "get_friend_list":
                return ok([None, {}, {"user_id": 123456, "nickname": "Friend", "remark": "Remark"}])
            assert body["action"] == "get_group_list"
            return ok({"data": [{"group_id": 98765, "member_count": 3, "max_member_count": 50}]})
        if path == "OB11Config/SetConfig":
            self.ob11 = json.loads(body["config"])
            return ok()
        if path == "NapCatConfig/SetConfig":
            self.config.update(body)
            return ok()
        if path == "Log/GetLog":
            assert request.url.params["id"] == "2026 年+12&17"
            assert b"%20" in request.url.query and b"%2B" in request.url.query
            return ok(f"\x1b[31mred\x1b[0m and {CREDENTIAL}\r\n{SERVER_TOKEN}")
        assert request.method == ("POST" if path.startswith(("QQLogin/", "OB11Config/")) else "GET")
        data = {
            "QQLogin/CheckLoginStatus": self.status,
            "QQLogin/GetQQLoginInfo": {"uin": 123456, "nickName": "QQ", "online": True},
            "QQLogin/GetQQLoginQrcode": {"qrcode": QR_URL},
            "QQLogin/GetQuickLoginListNew": [{"uin": 123456, "nickname": "QQ"}, {}],
            "QQLogin/GetQuickLoginList": ["123456", "", 234567, "345678"],
            "QQLogin/GetQuickLoginQQ": {"uin": 123456},
            "QQLogin/RefreshQRcode": {"qrcodeurl": QR_URL, "restarting": True},
            "QQLogin/SetQuickLogin": None,
            "QQLogin/SetQuickLoginQQ": None,
            "base/GetNapCatVersion": " v4.18.42 ",
            "base/QQVersion": {"version": " ", "ver": "3.2.15"},
            "OB11Config/GetConfig": self.ob11,
            "NapCatConfig/GetConfig": self.config,
            "Log/GetLogList": ["a.log", "../secret", "a/b", "a\\b", "b.log", "b\x7f", CREDENTIAL],
        }
        return ok(data[path])


@pytest.fixture
def upstream(monkeypatch):
    upstream = Upstream()
    clients = []
    client_type = httpx.AsyncClient

    def factory(**kwargs):
        client = client_type(transport=httpx.MockTransport(upstream), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr("xclaw.observability.napcat.httpx.AsyncClient", factory)
    return upstream, clients


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        dashboard_enable_actions=True,
        dashboard_token="dashboard-test-bearer",
        dashboard_napcat_token=SERVER_TOKEN,
        dashboard_napcat_url="http://napcat:6099/webui",
        onebot_ws_url="",
    )
    db = Database(settings.db_path)
    db.init_schema()
    return settings, db


def dashboard(workspace, **updates):
    settings, db = workspace
    settings = settings.model_copy(update=updates)
    return TestClient(
        create_dashboard_app(settings, db, start_alert_monitor=False),
        headers={"Authorization": f"Bearer {settings.dashboard_token}"},
    )


def test_overview_aggregation_and_lazy_client_shutdown(workspace, upstream):
    fake, clients = upstream
    with dashboard(workspace) as client:
        assert not clients
        result = client.get(f"{API}/overview")
        assert result.status_code == 200
        data = result.json()
        assert data["configured"] and data["authenticated"] and data["write_available"]
        assert data["server_token_configured"] and not data["requires_2fa"]
        assert data["error"] is data["write_disabled_reason"] is None
        assert data["napcat_version"] == "v4.18.42" and data["qq_version"] == "3.2.15"
        assert data["login_status"]["is_login"] and data["login_status"]["core_ready"]
        assert data["account"] == {"uin": "123456", "nick": "QQ", "online": True, "avatar_url": ""}
        assert data["auto_login_uin"] == "123456"
        assert data["quick_accounts"] == [{"uin": "123456", "nick": "QQ"}]
        assert data["friend_count"] == data["group_count"] == 1
        assert len(data["ob11_endpoints"]) == 5
        assert data["runtime_config"]["bypass"] == dict.fromkeys(
            ("module", "process", "container", "js"),
            False,
        ) | {"hook": True, "window": True}
        assert data["log_files"] == ["b.log", "a.log"]
        assert all(
            secret not in result.text for secret in (CREDENTIAL, ENDPOINT_TOKEN, SERVER_TOKEN)
        )
        assert fake.calls[0] == (
            "POST",
            "auth/login",
            {"hash": hash_token(SERVER_TOKEN), "totpCode": ""},
            None,
        )
        assert len(clients) == 1 and not clients[0].is_closed
    assert clients[0].is_closed


def test_unconfigured_and_unauthenticated_overviews(workspace, upstream):
    _, clients = upstream
    with dashboard(workspace, dashboard_napcat_url="", dashboard_napcat_token="") as client:
        response = client.get(f"{API}/overview")
        assert response.status_code == 200
        assert not response.json()["configured"] and not response.json()["authenticated"]
        assert client.get(f"{API}/logs/stream").status_code == 503
    with dashboard(workspace, dashboard_napcat_token="") as client:
        response = client.get(f"{API}/overview")
        assert response.status_code == 200
        assert response.json()["configured"] and not response.json()["authenticated"]
        assert client.get(f"{API}/logs/stream").status_code == 409
    assert not clients


def test_token_hash_2fa_redaction_and_logout(workspace, upstream):
    fake, _ = upstream
    manual = "手动-token"
    digest = sha256("手动-token.napcat".encode()).hexdigest()
    assert hash_token(manual) == digest

    def login(request, body):
        assert body["hash"] == digest and "authorization" not in request.headers
        if not body["totpCode"]:
            return ok({"require2FA": True})
        if body["totpCode"] == "123456":
            return ok({"Credential": CREDENTIAL})
        return failure(f"bad token {manual} hash {digest} code {body['totpCode']}")

    fake.overrides["auth/login"] = login
    with dashboard(workspace, dashboard_napcat_token="") as client:
        result = client.post(f"{API}/auth", json={"token": manual})
        assert result.json()["requires_2fa"] and not result.json()["ok"]
        assert client.get(f"{API}/overview").json()["requires_2fa"]
        invalid = client.post(f"{API}/auth", json={"token": [manual]})
        assert invalid.status_code == 422 and manual not in invalid.text
        rejected = client.post(f"{API}/auth", json={"token": manual, "totp_code": "111111"})
        assert rejected.json()["message"] == "bad token *** hash *** code ***"
        result = client.post(f"{API}/auth", json={"token": manual, "totp_code": "123456"})
        assert result.json() == {
            "ok": True,
            "authenticated": True,
            "requires_2fa": False,
            "message": "",
        }
        assert client.post(f"{API}/logout").json() == {"ok": True}
        assert not client.get(f"{API}/overview").json()["authenticated"]
        audit = client.get("/api/actions").json()["recent_audit"]
        assert [entry["status"] for entry in audit] == [
            "completed",
            "completed",
            "failed",
            "failed",
        ]
        assert all(not entry["details"] for entry in audit)
        assert all(secret not in str(audit) for secret in (CREDENTIAL, digest, manual, "123456"))


@pytest.mark.parametrize(
    "denied",
    [
        lambda: httpx.Response(401),
        lambda: failure("Unauthorized", -1),
        lambda: failure("expired", 401),
    ],
)
def test_auto_login_and_single_retry(workspace, upstream, denied):
    fake, _ = upstream
    credentials = iter(("expired", "renewed", "still-invalid"))
    fake.overrides["auth/login"] = lambda _, body: ok({"Credential": next(credentials)})

    def logs(request, body):
        return ok(["a.log"]) if request.headers["Authorization"] == "Bearer renewed" else denied()

    fake.overrides["Log/GetLogList"] = logs
    with dashboard(workspace) as client:
        assert client.get(f"{API}/logs/list").json() == {"files": ["a.log"]}
        fake.overrides["Log/GetLogList"] = lambda *_: denied()
        assert client.get(f"{API}/logs/list").status_code == 409
        assert [(path, auth) for _, path, _, auth in fake.calls] == [
            ("auth/login", None),
            ("Log/GetLogList", "Bearer expired"),
            ("auth/login", None),
            ("Log/GetLogList", "Bearer renewed"),
            ("Log/GetLogList", "Bearer renewed"),
            ("auth/login", None),
            ("Log/GetLogList", "Bearer still-invalid"),
        ]


def test_overview_qr_fallback_quick_accounts_fallback_and_partial_errors(workspace, upstream):
    fake, _ = upstream
    fake.status = {"isLogin": False, "loginPhase": "waiting", "loginError": CREDENTIAL}
    fake.overrides["QQLogin/GetQuickLoginListNew"] = lambda *_: ok([None])
    fake.overrides["base/QQVersion"] = lambda *_: failure(f"failed {CREDENTIAL} {SERVER_TOKEN}")
    with dashboard(workspace) as client:
        overview = client.get(f"{API}/overview").json()
        assert overview["authenticated"] and overview["error"] == "failed *** ***"
        assert overview["login_status"]["login_error"] == "***"
        assert overview["login_status"]["qrcode_url"] == QR_URL
        assert overview["login_status"]["qrcode_data_url"] == qr_png_data_url(QR_URL)
        assert overview["quick_accounts"] == [
            {"uin": "123456", "nick": ""},
            {"uin": "345678", "nick": ""},
        ]
        assert overview["account"] is overview["friend_count"] is None
        refresh = client.post(f"{API}/qr/refresh").json()
        assert refresh == {
            "ok": True,
            "qrcode_url": QR_URL,
            "qrcode_data_url": qr_png_data_url(QR_URL),
            "restarting": True,
        }
        fake.status["qrcodeurl"] = QR_URL
        assert client.get(f"{API}/overview").json()["login_status"]["qrcode_url"] == QR_URL
        assert [path for _, path, _, _ in fake.calls].count("QQLogin/GetQQLoginQrcode") == 1


def test_contacts_parsing_and_limits(workspace, upstream):
    fake, _ = upstream
    with dashboard(workspace) as client:
        assert client.get(f"{API}/contacts?kind=friends").json() == {
            "kind": "friends",
            "items": [{"id": "123456", "name": "Remark", "subtitle": "Friend"}],
        }
        assert client.get(f"{API}/contacts?kind=groups").json() == {
            "kind": "groups",
            "items": [{"id": "98765", "name": "98765", "subtitle": "成员 3/50"}],
        }
        assert client.get(f"{API}/contacts?kind=other").status_code == 422
        fake.overrides["Debug/call"] = lambda *_: ok(
            [None, {"user_id": " "}, {"user_id": "000", "nickname": "Same"}]
            + [{"user_id": str(i)} for i in range(2_001)],
        )
        items = client.get(f"{API}/contacts?kind=friends").json()["items"]
        assert len(items) == 2_000 and items[-1]["id"] == "1998"
        assert items[0] == {"id": "000", "name": "Same", "subtitle": ""}


def test_quick_and_auto_login_validation_audit_and_restart_fallback(workspace, upstream):
    fake, _ = upstream
    fake.overrides["QQLogin/RestartNapCat"] = lambda *_: failure("unsupported route")
    fake.overrides["Process/Restart"] = lambda *_: ok()
    with dashboard(workspace) as client:
        for action in ("quick-login", "auto-login"):
            for uin in ("01234", "1234", "1" * 21, "12345\n", 12345, "１２３４５", "12345 "):
                assert client.post(f"{API}/{action}", json={"uin": uin}).status_code == 422
        assert client.post(f"{API}/quick-login", json={"uin": ""}).status_code == 422
        assert fake.calls == []
        assert client.post(f"{API}/quick-login", json={"uin": "18446744073709551615"}).json()["ok"]
        assert client.post(f"{API}/auto-login", json={"uin": "123456789012"}).json()["ok"]
        assert client.post(f"{API}/auto-login", json={}).json()["ok"]
        assert client.post(f"{API}/restart").json() == {
            "ok": True,
            "summary": "已发送 NapCat 重启指令",
        }
        assert [(path, body) for _, path, body, _ in fake.calls[1:]] == [
            ("QQLogin/SetQuickLogin", {"uin": "18446744073709551615"}),
            ("QQLogin/SetQuickLoginQQ", {"uin": "123456789012"}),
            ("QQLogin/SetQuickLoginQQ", {"uin": ""}),
            ("QQLogin/RestartNapCat", {}),
            ("Process/Restart", {}),
        ]
        assert not any(
            uin in client.get("/api/actions").text
            for uin in ("18446744073709551615", "123456789012")
        )


def test_ob11_masking_toggle_and_hidden_errors(workspace, upstream):
    fake, _ = upstream
    toggle = {"bucket": "websocketServers", "index": 1, "enabled": False}
    with dashboard(workspace) as client:
        client.get(f"{API}/overview")
        fake.ob11["unknown"].append("concurrent upstream change")
        expected = deepcopy(fake.ob11)
        expected["network"]["websocketServers"][1]["enable"] = False
        response = client.post(f"{API}/ob11/toggle", json=toggle)
        endpoints = response.json()["ob11_endpoints"]
        assert endpoints[0] == {
            "bucket": "websocketServers",
            "index": 1,
            "type_label": "WS 服务端",
            "name": "server ***",
            "endpoint": "[::1]:3001",
            "enabled": False,
            "has_token": True,
            "message_format": "",
            "heart_interval_ms": 30000,
        }
        assert endpoints[1]["endpoint"] == "wss://napcat.invalid/***"
        assert endpoints[1]["message_format"] == "***"
        assert not endpoints[2]["has_token"]
        assert fake.ob11 == expected
        assert "private-token" not in response.text and "undisclosed-token" not in response.text
        for update in ({"bucket": "unknown"}, {"index": 0}, {"index": -1}, {"index": 500}):
            assert client.post(f"{API}/ob11/toggle", json=toggle | update).status_code == 422
        for route in ("SetConfig", "GetConfig"):
            fake.overrides[f"OB11Config/{route}"] = lambda *_: failure(f"echo {ENDPOINT_TOKEN}")
            result = client.post(f"{API}/ob11/toggle", json=toggle)
            assert result.status_code == 502 and result.json() == {"detail": "NapCat 操作失败"}


def test_runtime_config_validation_and_update(workspace, upstream):
    fake, _ = upstream
    with dashboard(workspace) as client:
        for level in ("WARN", "warn", "DEBUG", " info ", ""):
            assert (
                client.post(
                    f"{API}/config",
                    json={
                        "file_log": False,
                        "console_log_level": level,
                    },
                ).status_code
                == 422
            )
        assert fake.calls == []
        result = client.post(
            f"{API}/config", json={"file_log": False, "console_log_level": "error"}
        )
        config = result.json()["runtime_config"]
        assert not config["file_log"] and not config["console_log"]
        assert config["console_log_level"] == "error" and config["file_log_level"] == "info"
        assert len(config["bypass"]) == 6 and config["bypass"]["hook"]
        assert fake.calls[-2:] == [
            (
                "POST",
                "NapCatConfig/SetConfig",
                {"fileLog": False, "consoleLogLevel": "error"},
                f"Bearer {CREDENTIAL}",
            ),
            ("GET", "NapCatConfig/GetConfig", None, f"Bearer {CREDENTIAL}"),
        ]


def test_log_id_validation_redaction_and_limits(workspace, upstream):
    fake, _ = upstream
    path = f"{API}/logs/content"
    with dashboard(workspace) as client:
        for id_ in ("", " ", "..", "hidden..log", "../private", "a/b", "a\\b", "a\x1f", "a\x85"):
            assert client.get(path, params={"id": id_}).status_code == 422
        assert fake.calls == []
        id_ = "2026 年+12&17"
        assert client.get(path, params={"id": id_}).json() == {
            "id": id_,
            "lines": ["red and ***", "***"],
        }
        assert client.get(path, params={"id": SERVER_TOKEN}).status_code == 422
        fake.overrides["Log/GetLog"] = lambda *_: ok("\n".join(str(i) for i in range(2_050)))
        lines = client.get(path, params={"id": id_}).json()["lines"]
        assert len(lines) == 2_000 and lines[0] == "50" and lines[-1] == "2049"
        fake.overrides["Log/GetLog"] = lambda *_: ok("猫" * (512 * 1024) + "\nend")
        lines = client.get(path, params={"id": id_}).json()["lines"]
        assert len("\n".join(lines).encode()) <= 512 * 1024 and lines[-1] == "end"


class LogStream(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        yield b": upstream heartbeat\r\nevent: log\r\ndata: \x1b[3"
        yield f"1m{CREDENTIAL}\x1b[0m\r\n".encode()
        yield f"data:  {SERVER_TOKEN}\r\ndata:last\r\n\r\n".encode()

    async def aclose(self):
        self.closed = True


def test_sse_stream_handshake_retry_frames_and_close(workspace, upstream):
    fake, _ = upstream
    stream = LogStream()
    expired = True

    def open_stream(request, body):
        nonlocal expired
        assert request.method == "GET" and body is None
        assert request.headers["accept"] == "text/event-stream"
        assert request.headers["accept-encoding"] == "identity"
        if expired:
            expired = False
            return failure("Unauthorized", 401)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=UTF-8"},
            stream=stream,
        )

    fake.overrides["Log/GetLogRealTime"] = open_stream
    with dashboard(workspace) as client:
        assert client.get(f"{API}/logs/stream").status_code == 409
        assert client.post(f"{API}/auth", json={}).json()["ok"]
        with client.stream(
            "GET", f"{API}/logs/stream", headers={"Accept-Encoding": "gzip"}
        ) as result:
            assert result.status_code == 200 and result.headers["content-type"].startswith(
                "text/event-stream",
            )
            assert "content-encoding" not in result.headers
            assert result.headers["x-accel-buffering"] == "no"
            assert list(result.iter_lines()) == [
                ":",
                "",
                "data: ***",
                "",
                "data:  ***",
                "",
                "data: last",
                "",
            ]
        assert stream.closed
        assert [path for _, path, _, _ in fake.calls] == [
            "auth/login",
            "Log/GetLogRealTime",
            "auth/login",
            "Log/GetLogRealTime",
        ]


async def test_stream_yields_before_upstream_finishes(workspace, upstream):
    fake, _ = upstream
    settings, _ = workspace
    bridge = NapCatClient(settings)
    release = asyncio.Event()
    closed = asyncio.Event()

    class LiveStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: first\n\n"
            await release.wait()
            yield b"data: second\n\n"

        async def aclose(self):
            closed.set()

    fake.overrides["Log/GetLogRealTime"] = lambda *_: httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        stream=LiveStream(),
    )
    try:
        assert (await bridge.authenticate())["ok"]
        async with bridge.log_stream() as frames:
            assert await asyncio.wait_for(anext(frames), timeout=1) == "data: first\n\n"
            assert not release.is_set()
        assert closed.is_set()
    finally:
        await bridge.close()


async def test_stream_path_bypasses_gzip_even_with_compressible_content_type():
    async def response(_scope, _receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"a" * 1000})

    async def collect(path):
        messages = []

        async def send(message):
            messages.append(message)

        await _api_gzip(response)(
            {"type": "http", "path": path, "headers": [(b"accept-encoding", b"gzip")]},
            None,
            send,
        )
        return messages

    assert (await collect(f"{API}/logs/stream"))[1]["body"] == b"a" * 1000
    assert (b"content-encoding", b"gzip") in (await collect(f"{API}/logs/content"))[0]["headers"]


def test_dashboard_read_and_write_authorization(workspace, upstream):
    settings, _ = workspace
    fake, _ = upstream
    routes = {
        "auth": {},
        "logout": None,
        "qr/refresh": None,
        "quick-login": {"uin": "12345"},
        "auto-login": {},
        "restart": None,
        "ob11/toggle": {"bucket": "websocketServers", "index": 1, "enabled": True},
        "config": {"file_log": True, "console_log_level": "error"},
        "requests/1/handle": {"approve": True},
    }
    with dashboard(workspace, dashboard_enable_actions=False) as client:
        for path in (
            "overview",
            "contacts?kind=friends",
            "requests?sync_doubt=true",
            "logs/list",
            "logs/content?id=safe",
            "logs/stream",
        ):
            assert client.get(f"{API}/{path}", headers={"Authorization": ""}).status_code == 401
        for path, body in routes.items():
            assert (
                client.post(
                    f"{API}/{path}",
                    json=body,
                    headers={
                        "Authorization": "Bearer wrong",
                    },
                ).status_code
                == 401
            )
            assert client.post(f"{API}/{path}", json=body).status_code == 403
        assert not fake.calls
        assert client.get(f"{API}/overview?token={settings.dashboard_token}").status_code == 401
        overview = client.get(f"{API}/overview").json()
        assert overview["authenticated"] and not overview["write_available"]
        assert overview["write_disabled_reason"]
        assert client.get("/api/actions").json()["recent_audit"] == []


async def test_dashboard_onebot_requests_use_short_connections_and_audit(workspace):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    settings, db = workspace
    settings.onebot_access_token = "fixture-onebot-bearer"
    requests = []
    short_connections = []
    long_connected = asyncio.Event()
    group_action_started = asyncio.Event()
    finish_group_action = asyncio.Event()

    async def upstream(socket):
        if socket.request.path == "/long":
            long_connected.set()
            await socket.wait_closed()
            return
        short_connections.append(socket)
        assert socket.request.headers["Authorization"] == "Bearer fixture-onebot-bearer"
        request = json.loads(await socket.recv())
        action, params = request["action"], request["params"]
        requests.append((action, params))
        data = None
        if action == "get_doubt_friends_add_request":
            data = [{"flag": "fixture-doubt", "uin": 10001, "nick": "Fixture", "msg": "留言"}]
        elif action == "set_group_add_request":
            group_action_started.set()
            await finish_group_action.wait()
        await socket.send(json.dumps({"post_type": "meta_event"}))
        await socket.send(json.dumps({"echo": "other", "status": "ok", "retcode": 0}))
        await socket.send(json.dumps({
            "echo": request["echo"], "status": "ok", "retcode": 0, "data": data,
        }))
        await socket.wait_closed()

    path = f"{API}/requests"
    with db.connect() as conn:
        conn.execute("DROP TABLE onebot_requests")
    async with serve(upstream, "127.0.0.1", 0) as server:
        settings.onebot_ws_url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        app = create_dashboard_app(settings, db, start_alert_monitor=False)
        async with (
            connect(settings.onebot_ws_url + "/long") as long_socket,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
                headers={"Authorization": f"Bearer {settings.dashboard_token}"},
            ) as client,
        ):
            await long_connected.wait()
            assert (await client.get(path)).json() == {"requests": []}
            synced = (await client.get(path, params={"sync_doubt": True})).json()
            assert synced["doubt_synced"] is True
            [doubt] = synced["requests"]
            assert doubt["comment"] == "留言" and doubt["nickname"] == "Fixture"
            assert set(doubt) == {
                "id", "request_type", "sub_type", "user_id", "nickname", "group_id", "comment",
                "flag", "status", "remark", "handled_by", "created_at", "handled_at",
            }
            rejected = await client.post(f"{path}/{doubt['id']}/handle", json={
                "approve": False, "reason": "fixture-local-reason",
            })
            assert rejected.status_code == 200
            handled = rejected.json()["request"]
            assert handled["status"] == "rejected" and handled["handled_by"] == "dashboard"
            assert handled["handled_at"] and handled["remark"] == "fixture-local-reason"
            assert requests == [("get_doubt_friends_add_request", {"count": 50})]
            assert (await client.get(path, params={"status": "rejected"})).json() == {
                "requests": [handled],
            }

            [invite, friend] = db.insert_onebot_requests([
                {"request_type": "group", "sub_type": "invite", "group_id": "12345",
                 "user_id": "10002", "nickname": "", "comment": "", "flag": "fixture-group"},
                {"request_type": "friend", "sub_type": "", "group_id": "",
                 "user_id": "10003", "nickname": "", "comment": "", "flag": "fixture-friend"},
            ])
            invite_path = f"{path}/{invite['id']}/handle"
            async with asyncio.timeout(5):
                task = asyncio.create_task(client.post(invite_path, json={
                    "approve": False, "reason": "fixture-group-reason",
                }))
                try:
                    await group_action_started.wait()
                    concurrent = await client.post(invite_path, json={"approve": True})
                    assert concurrent.status_code == 409
                finally:
                    finish_group_action.set()
                    result = await task
                assert result.json()["request"]["status"] == "rejected"
            assert requests[-1] == ("set_group_add_request", {
                "flag": "fixture-group", "sub_type": "invite", "approve": False,
                "reason": "fixture-group-reason",
            })
            missing = await client.post(f"{path}/99999/handle", json={"approve": True})
            assert missing.status_code == 404
            friend_path = f"{path}/{friend['id']}/handle"
            assert (await client.post(friend_path, json={"approve": "true"})).status_code == 422
            response = await client.post(friend_path, json={"approve": True, "remark": "Test"})
            assert response.json()["request"]["status"] == "approved"
            assert requests[-1] == ("set_friend_add_request", {
                "flag": "fixture-friend", "approve": True, "remark": "Test",
            })
            assert len(short_connections) == 3
            assert all(socket.close_code == 1000 for socket in short_connections)
            assert long_socket.close_code is None

    audit = (settings.data_dir / "runtime" / "dashboard_actions.jsonl").read_text()
    entries = [json.loads(line) for line in audit.splitlines()]
    assert [(entry["status"], entry["details"]) for entry in entries] == [
        ("completed", {"request_id": doubt["id"], "approve": False}),
        ("failed", {"request_id": invite["id"], "approve": True}),
        ("completed", {"request_id": invite["id"], "approve": False}),
        ("failed", {"request_id": 99999, "approve": True}),
        ("completed", {"request_id": friend["id"], "approve": True}),
    ]
    assert "fixture-local-reason" not in audit and "fixture-onebot-bearer" not in audit


def test_dashboard_onebot_sync_error_keeps_saved_requests(workspace):
    _, db = workspace
    [request] = db.insert_onebot_requests([{
        "request_type": "friend", "sub_type": "", "group_id": "", "user_id": "10001",
        "nickname": "", "comment": "fixture", "flag": "fixture-friend",
    }])
    with dashboard(workspace) as client:
        response = client.get(f"{API}/requests", params={"sync_doubt": True})
        assert response.status_code == 200
        assert response.json()["doubt_synced"] is False
        assert "XCLAW_ONEBOT_WS_URL" in response.json()["doubt_error"]
        assert response.json()["requests"] == [request]
        failed = client.post(f"{API}/requests/{request['id']}/handle", json={"approve": True})
        assert failed.status_code == 502
        assert db.get_onebot_request(request["id"]) == request


async def test_concurrent_401s_share_renewal_with_reused_credential(workspace, monkeypatch):
    settings, _ = workspace
    bridge = NapCatClient(settings)
    expired = asyncio.Barrier(2)
    logins = 0

    async def send(method, path, credential="", body=None, **kwargs):
        nonlocal logins
        if path == "/api/auth/login":
            logins += 1
            return {"Credential": CREDENTIAL}
        assert path == "/api/Log/GetLogList" and credential == CREDENTIAL
        if logins == 1:
            await expired.wait()
            raise NapCatUnauthorized("expired")
        return ["live.log"]

    monkeypatch.setattr(bridge, "_send", send)
    try:
        assert (await bridge.authenticate())["ok"]
        files = await asyncio.wait_for(
            asyncio.gather(bridge.log_files(), bridge.log_files()),
            timeout=1,
        )
        assert files == [["live.log"], ["live.log"]]
        assert logins == 2
    finally:
        await bridge.close()


def test_server_2fa_waits_for_explicit_code(workspace, upstream):
    fake, _ = upstream

    def login(request, body):
        assert body["hash"] == hash_token(SERVER_TOKEN)
        if body["totpCode"] == "123456":
            return ok({"Credential": CREDENTIAL})
        return ok({"require2FA": True})

    fake.overrides["auth/login"] = login
    with dashboard(workspace) as client:
        for _ in range(2):
            overview = client.get(f"{API}/overview").json()
            assert overview["requires_2fa"] and not overview["authenticated"]
        assert [path for _, path, _, _ in fake.calls] == ["auth/login"]
        assert client.post(f"{API}/auth", json={"totp_code": "123456"}).json()["ok"]
