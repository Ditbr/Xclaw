"""Server-side proxy for the NapCat WebUI management API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, TypeVar
from urllib.parse import quote, quote_plus, urlsplit

import httpx

from xclaw.config import Settings
from xclaw.observability.qr import qr_png_data_url

_NETWORK_BUCKETS = {
    "websocketServers": "WS 服务端",
    "websocketClients": "WS 客户端",
    "httpServers": "HTTP 服务端",
    "httpSseServers": "HTTP SSE",
    "httpClients": "HTTP 客户端",
}
_BYPASS_FLAGS = ("hook", "window", "module", "process", "container", "js")
_LOG_LEVELS = {"debug", "info", "error"}
_MAX_LOG_LINES = 2_000
_MAX_LOG_BYTES = 512 * 1024
_UNCONFIGURED = "尚未配置 NapCat WebUI"
_UNAUTHORIZED = "NapCat 鉴权已过期或尚未登录"
_TWO_FACTOR = "请输入 6 位动态验证码"
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_INTERNAL_HOST = re.compile(r"(?!0x[0-9a-f]+$)(?=[a-z0-9-]*[a-z])[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ANSI = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[@-Z\\-_]"
)
_T = TypeVar("_T")


class NapCatError(Exception):
    status_code = 502


class NapCatUnconfigured(NapCatError):
    status_code = 503


class NapCatUnauthorized(NapCatError):
    status_code = 409


class NapCatInvalidInput(NapCatError):
    status_code = 422


@dataclass(eq=False, frozen=True)
class _Credential:
    value: str = field(repr=False)


class _RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


def resolve_napcat_url(settings: Settings) -> str | None:
    """Choose a base URL exclusively from server settings."""
    explicit = settings.dashboard_napcat_url.strip()
    if explicit:
        try:
            parsed = urlsplit(explicit)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and not any(char in explicit for char in ("?", "#", "\\"))
                and not any(char.isspace() for char in explicit)
                and not _CONTROL.search(explicit)
                and "@" not in parsed.netloc
                and "%" not in parsed.netloc
                and (parsed.port is None or parsed.port > 0)
            ):
                # Validate the same URL syntax the HTTP transport will use.
                url = httpx.URL(explicit)
                if (
                    url.host == parsed.hostname
                    or url.host == parsed.hostname.encode("idna").decode()
                ):
                    return str(url).rstrip("/")
        except (ValueError, httpx.InvalidURL):
            pass
        raise ValueError("NapCat WebUI URL 无效")

    try:
        parsed = urlsplit(settings.onebot_ws_url)
        host = parsed.hostname
    except ValueError:
        return None
    if not host or parsed.scheme not in {"ws", "wss"} or "%" in host:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return f"http://{host}:6099" if _INTERNAL_HOST.fullmatch(host) else None
    allowed_ip = getattr(address, "ipv4_mapped", None) or address
    if allowed_ip.is_loopback or any(allowed_ip in network for network in _PRIVATE_NETWORKS):
        return f"http://[{host}]:6099" if address.version == 6 else f"http://{host}:6099"
    return None


def hash_token(token: str) -> str:
    return sha256(f"{token}.napcat".encode()).hexdigest()


def valid_log_id(value: str) -> bool:
    return (
        bool(value.strip())
        and not _CONTROL.search(value)
        and not any(part in value for part in ("..", "/", "\\"))
    )


def _secret_pattern(*secrets: str) -> re.Pattern[str] | None:
    variants = {
        encoded
        for secret in secrets
        if secret
        for encoded in (
            secret,
            quote(secret, safe=""),
            quote_plus(secret, safe=""),
        )
    }
    if not variants:
        return None
    return re.compile("|".join(map(re.escape, sorted(variants, key=len, reverse=True))))


def _redact(value: str, *secrets: str) -> str:
    pattern = _secret_pattern(*secrets)
    return pattern.sub("***", value) if pattern else value


def _clean(value: str, *secrets: str) -> str:
    return _CONTROL.sub("", _redact(_ANSI.sub("", value), *secrets))


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise NapCatError("NapCat 响应数据格式无效")
    return value


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise NapCatError("NapCat 响应列表格式无效")
    return [item for item in value if isinstance(item, str)]


def _text(value: Any) -> str:
    return str(value) if type(value) in (str, int, float) else ""


def _boolean(value: Any) -> bool:
    return value is True or isinstance(value, str) and value.lower() == "true"


def _integer(value: Any, default: int = 0) -> int:
    try:
        return int(value) if type(value) in (str, int, float) else default
    except (ValueError, OverflowError):
        return default


def _nickname(value: dict) -> str:
    for key in ("nick", "nickName", "nickname"):
        if (nick := _text(value.get(key))).strip():
            return nick
    return ""


def _qr_payload(url: str) -> dict:
    try:
        data_url = qr_png_data_url(url) if url.strip() else ""
    except ValueError as error:
        raise NapCatError("NapCat 二维码内容无效或过长") from error
    return {"qrcode_url": url, "qrcode_data_url": data_url}


def _ob11_network(config: dict) -> dict:
    network = config.get("network")
    if not isinstance(network, dict):
        raise NapCatError("OneBot 配置缺少 network")
    return network


def _ob11_endpoints(config: dict, *secrets: str) -> list[dict]:
    network = _ob11_network(config)
    endpoints = []
    for bucket, label in _NETWORK_BUCKETS.items():
        entries = network.get(bucket)
        if not isinstance(entries, list):
            continue
        for index, item in enumerate(entries):
            if isinstance(item, dict):
                endpoints.append((bucket, label, index, item, _text(item.get("token"))))

    tokens = [*secrets, *(token for *_, token in endpoints if token.strip())]
    result = []
    for bucket, label, index, item, token in endpoints:
        address = _text(item.get("url"))
        if not address.strip():
            host, port = _text(item.get("host")), _text(item.get("port"))
            if host.strip() and port.strip():
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                address = f"{host}:{port}"
            else:
                address = host if host.strip() else port
        result.append(
            {
                "bucket": bucket,
                "index": index,
                "type_label": label,
                "name": _redact(_text(item.get("name")), *tokens),
                "endpoint": _redact(address, *tokens),
                "enabled": _boolean(item.get("enable")),
                "has_token": bool(token.strip()),
                "message_format": _redact(_text(item.get("messagePostFormat")), *tokens),
                "heart_interval_ms": _integer(item.get("heartInterval")),
            }
        )
    return result


class NapCatClient:
    def __init__(self, settings: Settings) -> None:
        self._configuration_error: str | None = None
        try:
            self._url = resolve_napcat_url(settings)
        except ValueError as error:
            self._url = None
            self._configuration_error = str(error)
        self._server_token = settings.dashboard_napcat_token
        self._timeout = settings.dashboard_napcat_timeout_seconds
        self._client: httpx.AsyncClient | None = None
        self._session_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._credential: _Credential | None = None
        self._requires_2fa = False
        self._session_revision = 0

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                trust_env=False,
                follow_redirects=False,
                cookies=CookieJar(policy=_RejectCookies()),
            )
        return self._client

    async def close(self) -> None:
        await self.logout()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def logout(self) -> None:
        async with self._session_lock:
            self._credential = None
            self._requires_2fa = False
            self._session_revision += 1

    def _base_url(self) -> str:
        if self._url is None:
            raise NapCatUnconfigured(self._configuration_error or _UNCONFIGURED)
        return self._url

    def _check_status(self, response: httpx.Response, hidden: bool) -> None:
        if response.status_code == 401:
            raise NapCatUnauthorized(_UNAUTHORIZED)
        if not response.is_success:
            message = (
                "无法访问 NapCat 配置"
                if hidden
                else f"NapCat 请求失败（HTTP {response.status_code}）"
            )
            raise NapCatError(message)

    def _envelope(
        self,
        response: httpx.Response,
        *secrets: str,
        hidden: bool = False,
    ) -> Any:
        self._check_status(response, hidden)
        try:
            envelope = response.json()
        except (ValueError, RecursionError):
            raise NapCatError("NapCat 响应格式无效") from None
        if not isinstance(envelope, dict):
            raise NapCatError("NapCat 响应格式无效")
        code = _integer(envelope.get("code"), -(2**31))
        if code == -(2**31):
            raise NapCatError("NapCat 响应缺少状态码")
        if code != 0:
            message = _text(envelope.get("message"))
            if code == 401 or "unauthorized" in message.lower():
                raise NapCatUnauthorized(_UNAUTHORIZED)
            if hidden:
                raise NapCatError("NapCat 操作失败")
            raise NapCatError(_clean(message, *secrets, self._server_token) or "NapCat 操作失败")
        return envelope.get("data")

    async def _send(
        self,
        method: str,
        path: str,
        credential: str = "",
        body: dict | None = None,
        *,
        secrets: tuple[str, ...] = (),
        hidden: bool = False,
    ) -> Any:
        url = self._base_url() + path
        headers = {"Authorization": f"Bearer {credential}"} if credential else {}
        try:
            response = await self._get_client().request(method, url, headers=headers, json=body)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            message = "无法访问 NapCat 配置" if hidden else "无法连接 NapCat WebUI"
            raise NapCatError(message) from None
        return self._envelope(response, credential, *secrets, hidden=hidden)

    async def _login(self, token: str, totp_code: str = "", previous: str = "") -> None:
        # Both explicit login and credential renewal hold the session lock.
        digest = hash_token(token)
        data = _object(
            await self._send(
                "POST",
                "/api/auth/login",
                body={"hash": digest, "totpCode": totp_code},
                secrets=(token, digest, totp_code, previous),
            )
        )
        self._requires_2fa = _boolean(data.get("require2FA"))
        if self._requires_2fa:
            return
        credential = data.get("Credential")
        if not isinstance(credential, str) or not re.fullmatch(r"[!-~]+", credential):
            raise NapCatError("NapCat 未返回有效登录凭证")
        self._credential = _Credential(credential)

    async def authenticate(self, token: str = "", totp_code: str = "") -> dict:
        async with self._session_lock:
            message = ""
            try:
                self._base_url()
                if not (token := token or self._server_token):
                    raise NapCatInvalidInput("请输入 NapCat WebUI Token")
                previous = self._credential.value if self._credential else ""
                self._credential = None
                self._requires_2fa = False
                self._session_revision += 1
                await self._login(token, totp_code, previous)
            except NapCatError as error:
                message = str(error)
            return {
                "ok": bool(self._credential) and not message,
                "authenticated": bool(self._credential),
                "requires_2fa": self._requires_2fa,
                "message": message or (_TWO_FACTOR if self._requires_2fa else ""),
            }

    async def _get_session(self, *, auto_login: bool = True) -> tuple[_Credential, int]:
        self._base_url()
        async with self._session_lock:
            if (
                auto_login
                and not self._credential
                and not self._requires_2fa
                and self._server_token
            ):
                await self._login(self._server_token)
            if not self._credential:
                raise NapCatUnauthorized(_TWO_FACTOR if self._requires_2fa else _UNAUTHORIZED)
            return self._credential, self._session_revision

    async def _invalidate(
        self,
        credential: _Credential,
        revision: int,
        *,
        retry: bool,
    ) -> _Credential | None:
        async with self._session_lock:
            if self._session_revision != revision:
                # An explicit login/logout superseded this request.
                return None
            if self._credential is credential:
                self._credential = None
                if retry and self._server_token:
                    await self._login(self._server_token, previous=credential.value)
            return self._credential

    async def _authorized(
        self,
        operation: Callable[[str], Awaitable[_T]],
        *,
        auto_login: bool = True,
    ) -> tuple[_T, _Credential]:
        credential, revision = await self._get_session(auto_login=auto_login)
        try:
            return await operation(credential.value), credential
        except NapCatUnauthorized:
            credential = await self._invalidate(credential, revision, retry=True)
            if not credential:
                async with self._session_lock:
                    message = _TWO_FACTOR if self._requires_2fa else _UNAUTHORIZED
                raise NapCatUnauthorized(message) from None
        try:
            return await operation(credential.value), credential
        except NapCatUnauthorized:
            await self._invalidate(credential, revision, retry=False)
            raise

    async def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        async def send(credential: str) -> Any:
            return await self._send(
                method,
                path,
                credential,
                body,
                hidden=path.startswith("/api/OB11Config/"),
            )

        data, credential = await self._authorized(send)
        return self._public_data(data, credential.value)

    def _public_data(self, data: Any, credential: str) -> Any:
        pattern = _secret_pattern(credential, self._server_token)

        def redact(value: Any) -> Any:
            if isinstance(value, str):
                text = _ANSI.sub("", value)
                return pattern.sub("***", text) if pattern else text
            if isinstance(value, list):
                return [redact(item) for item in value]
            if isinstance(value, dict):
                return {key: redact(item) for key, item in value.items()}
            return value

        return redact(data)

    async def _qq(self, action: str, body: dict | None = None) -> Any:
        return await self._request("POST", f"/api/QQLogin/{action}", body or {})

    async def login_status(self) -> dict:
        data = _object(await self._qq("CheckLoginStatus"))
        return {
            "is_login": _boolean(data.get("isLogin")),
            "is_offline": _boolean(data.get("isOffline")),
            "login_phase": _text(data.get("loginPhase")),
            "qr_login_accepted": _boolean(data.get("qrLoginAccepted")),
            "core_ready": _boolean(data.get("coreReady")),
            "login_error": _text(data.get("loginError")),
            "qrcode_url": _text(data.get("qrcodeurl")),
            "qrcode_data_url": "",
        }

    async def _login_qr(self, status: dict) -> dict:
        phase = status["login_phase"]
        url = status["qrcode_url"]
        awaiting_confirmation = not status["is_offline"] and (
            status["qr_login_accepted"] or phase in {"qrcode_scanned", "initializing"}
        )
        if not url.strip() and phase != "reconnecting" and not awaiting_confirmation:
            url = await self.get_qr_code()
        return _qr_payload(url)

    async def account(self) -> dict:
        data = _object(await self._qq("GetQQLoginInfo"))
        return {
            "uin": _text(data.get("uin")),
            "nick": _nickname(data),
            "online": _boolean(data.get("online")),
            "avatar_url": _text(data.get("avatarUrl")),
        }

    async def get_qr_code(self) -> str:
        return _text(_object(await self._qq("GetQQLoginQrcode")).get("qrcode"))

    async def refresh_qr(self) -> dict:
        data = _object(await self._qq("RefreshQRcode"))
        return {
            **_qr_payload(_text(data.get("qrcodeurl"))),
            "restarting": _boolean(data.get("restarting")),
        }

    async def quick_accounts(self) -> list[dict]:
        async def fetch(credential: str) -> Any:
            try:
                modern = await self._send(
                    "POST", "/api/QQLogin/GetQuickLoginListNew", credential, {}
                )
            except NapCatUnauthorized:
                raise
            except NapCatError:
                modern = None
            if isinstance(modern, list) and all(isinstance(item, dict) for item in modern):
                return modern
            return _strings(
                await self._send("POST", "/api/QQLogin/GetQuickLoginList", credential, {})
            )

        data, credential = await self._authorized(fetch)
        data = self._public_data(data, credential.value)
        if all(isinstance(item, str) for item in data):
            return [{"uin": uin, "nick": ""} for uin in data if uin.strip()]
        return [
            {"uin": uin, "nick": _nickname(item)}
            for item in data
            if (uin := _text(item.get("uin"))).strip()
        ]

    async def quick_login(self, uin: str) -> None:
        await self._qq("SetQuickLogin", {"uin": uin})

    async def auto_login_uin(self) -> str:
        data = await self._qq("GetQuickLoginQQ")
        return _text(data.get("uin") if isinstance(data, dict) else data)

    async def set_auto_login_uin(self, uin: str) -> None:
        await self._qq("SetQuickLoginQQ", {"uin": uin})

    async def _version(self, path: str) -> str:
        data = await self._request("GET", path)
        if isinstance(data, dict):
            version = _text(data.get("version"))
            return (version if version.strip() else _text(data.get("ver"))).strip()
        return data.strip() if isinstance(data, str) else ""

    async def contacts(self, kind: str) -> list[dict]:
        is_friends = kind == "friends"
        action, id_key = (
            ("get_friend_list", "user_id") if is_friends else ("get_group_list", "group_id")
        )
        data = await self._request("POST", "/api/Debug/call", {"action": action, "params": {}})
        entries = data.get("data") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            raise NapCatError("NapCat 联系人列表格式无效")
        contacts = []
        for item in entries:
            if not isinstance(item, dict) or not (id_ := _text(item.get(id_key))).strip():
                continue
            if is_friends:
                nick = _text(item.get("nickname"))
                name = _text(item.get("remark"))
                name = name if name.strip() else nick if nick.strip() else id_
                subtitle = nick if nick != name else ""
            else:
                name = _text(item.get("group_name"))
                name = name if name.strip() else id_
                count, maximum = (
                    _text(item.get("member_count")),
                    _text(item.get("max_member_count")),
                )
                subtitle = f"成员 {count}" if count.strip() else ""
                if subtitle and maximum.strip():
                    subtitle += f"/{maximum}"
            contacts.append({"id": id_, "name": name, "subtitle": subtitle})
            if len(contacts) == 2_000:
                break
        return contacts

    async def restart(self) -> None:
        async def send(credential: str) -> None:
            try:
                await self._send("POST", "/api/QQLogin/RestartNapCat", credential, {})
            except NapCatUnauthorized:
                raise
            except NapCatError:
                await self._send("POST", "/api/Process/Restart", credential, {})

        await self._authorized(send)

    async def _ob11_config(self) -> tuple[dict, _Credential]:
        async def fetch(credential: str) -> dict:
            data = await self._send(
                "POST", "/api/OB11Config/GetConfig", credential, {}, hidden=True
            )
            return _object(data)

        return await self._authorized(fetch)

    async def ob11_endpoints(self) -> list[dict]:
        config, credential = await self._ob11_config()
        return _ob11_endpoints(config, credential.value, self._server_token)

    async def toggle_ob11(self, bucket: str, index: int, enabled: bool) -> list[dict]:
        if bucket not in _NETWORK_BUCKETS or index < 0:
            raise NapCatInvalidInput("OneBot 连接不存在")
        async with self._config_lock:
            config, credential = await self._ob11_config()
            items = _ob11_network(config).get(bucket)
            if (
                not isinstance(items, list)
                or index >= len(items)
                or not isinstance(items[index], dict)
            ):
                raise NapCatInvalidInput("OneBot 连接不存在")
            items[index]["enable"] = enabled
            await self._request("POST", "/api/OB11Config/SetConfig", {"config": json.dumps(config)})
            return _ob11_endpoints(config, credential.value, self._server_token)

    async def runtime_config(self) -> dict:
        data = _object(await self._request("GET", "/api/NapCatConfig/GetConfig"))
        bypass = data.get("bypass")
        if not isinstance(bypass, dict):
            bypass = {}
        config: dict[str, Any] = {
            "file_log": _boolean(data.get("fileLog")),
            "console_log": _boolean(data.get("consoleLog")),
            "bypass": {flag: _boolean(bypass.get(flag)) for flag in _BYPASS_FLAGS},
        }
        for key, output_key in (
            ("fileLogLevel", "file_log_level"),
            ("consoleLogLevel", "console_log_level"),
        ):
            value = _text(data.get(key))
            config[output_key] = value if value in _LOG_LEVELS else ""
        return config

    async def update_config(self, file_log: bool, console_log_level: str) -> dict:
        if console_log_level not in _LOG_LEVELS:
            raise NapCatInvalidInput("控制台日志级别无效")
        async with self._config_lock:
            await self._request(
                "POST",
                "/api/NapCatConfig/SetConfig",
                {
                    "fileLog": file_log,
                    "consoleLogLevel": console_log_level,
                },
            )
            return await self.runtime_config()

    async def log_files(self) -> list[str]:
        async def send(credential: str) -> list[str]:
            data = await self._send("GET", "/api/Log/GetLogList", credential)
            return sorted(
                (
                    name
                    for name in _strings(data)
                    if valid_log_id(name) and name == _redact(name, credential, self._server_token)
                ),
                reverse=True,
            )

        data, _ = await self._authorized(send)
        return data

    async def log_content(self, id_: str) -> list[str]:
        if not valid_log_id(id_):
            raise NapCatInvalidInput("日志 ID 不合法")

        async def send(credential: str) -> str:
            if id_ != _redact(id_, credential, self._server_token):
                raise NapCatInvalidInput("日志 ID 不合法")
            data = await self._send("GET", f"/api/Log/GetLog?id={quote(id_, safe='')}", credential)
            if not isinstance(data, str):
                raise NapCatError("NapCat 日志格式无效")
            return data

        data, credential = await self._authorized(send)
        # Redact before truncating so a partial secret cannot survive a byte boundary.
        clean = "\n".join(
            _clean(line, credential.value, self._server_token)
            for line in data.splitlines()[-_MAX_LOG_LINES:]
        )
        return (
            clean.encode("utf-8", errors="replace")[-_MAX_LOG_BYTES:]
            .decode(
                "utf-8",
                errors="ignore",
            )
            .splitlines()[-_MAX_LOG_LINES:]
        )

    async def _open_stream(self, credential: str) -> httpx.Response:
        client = self._get_client()
        request = client.build_request(
            "GET",
            self._base_url() + "/api/Log/GetLogRealTime",
            headers={
                "Authorization": f"Bearer {credential}",
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
            },
            timeout=httpx.Timeout(self._timeout, read=None),
        )
        try:
            async with asyncio.timeout(self._timeout):
                response = await client.send(request, stream=True)
        except (httpx.HTTPError, TimeoutError):
            raise NapCatError("无法连接 NapCat 实时日志") from None

        try:
            self._check_status(response, False)
            media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type == "text/event-stream":
                return response
            if media_type == "application/json":
                async with asyncio.timeout(self._timeout):
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > 4096:
                            break
                        body.extend(chunk)
                    else:
                        self._envelope(
                            httpx.Response(response.status_code, content=bytes(body)),
                            credential,
                        )
            raise NapCatError("NapCat 未返回实时日志流")
        except BaseException as error:
            await response.aclose()
            if isinstance(error, (httpx.HTTPError, TimeoutError)):
                raise NapCatError("无法读取 NapCat 实时日志") from None
            raise

    async def _stream_frames(
        self,
        response: httpx.Response,
        credential: _Credential,
    ) -> AsyncIterator[str]:
        pending = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                async with self._session_lock:
                    if self._credential is not credential:
                        return
                for index, part in enumerate(chunk.split(b"\n")):
                    if index:
                        line = bytes(pending).rstrip(b"\r")
                        pending.clear()
                        if line.startswith(b"data:"):
                            text = line[5:].removeprefix(b" ").decode("utf-8", errors="replace")
                            clean = _clean(text, credential.value, self._server_token)
                            yield f"data: {clean}\n\n"
                        elif line.startswith(b":"):
                            yield ":\n\n"
                    if len(pending) + len(part) > _MAX_LOG_BYTES:
                        return
                    pending.extend(part)
        except httpx.HTTPError:
            return

    @asynccontextmanager
    async def log_stream(self) -> AsyncIterator[AsyncIterator[str]]:
        response, credential = await self._authorized(self._open_stream, auto_login=False)
        try:
            yield self._stream_frames(response, credential)
        finally:
            await response.aclose()

    async def overview(self) -> dict:
        result: dict[str, Any] = {
            "configured": self._url is not None,
            "authenticated": False,
            "requires_2fa": False,
            "server_token_configured": bool(self._server_token),
            "napcat_version": "",
            "qq_version": "",
            "login_status": None,
            "account": None,
            "auto_login_uin": "",
            "quick_accounts": [],
            "friend_count": None,
            "group_count": None,
            "ob11_endpoints": [],
            "runtime_config": None,
            "log_files": [],
            "error": self._configuration_error,
        }
        if self._url is None:
            return result

        errors = []

        async def collect(key: str, operation: Awaitable[Any], *, count: bool = False) -> None:
            try:
                data = await operation
                result[key] = len(data) if count else data
            except NapCatError as error:
                errors.append(str(error))

        try:
            _, revision = await self._get_session()
            try:
                result["login_status"] = await self.login_status()
            except NapCatUnauthorized:
                raise
            except NapCatError as error:
                errors.append(str(error))
        except NapCatError as error:
            errors.append(str(error))
        else:
            status = result["login_status"] or {}
            operations = [
                collect("napcat_version", self._version("/api/base/GetNapCatVersion")),
                collect("qq_version", self._version("/api/base/QQVersion")),
                collect("auto_login_uin", self.auto_login_uin()),
                collect("quick_accounts", self.quick_accounts()),
                collect("ob11_endpoints", self.ob11_endpoints()),
                collect("runtime_config", self.runtime_config()),
                collect("log_files", self.log_files()),
            ]
            if status.get("is_login") or status.get("is_offline"):
                operations.append(collect("account", self.account()))
            if status.get("is_login"):
                operations.extend(
                    [
                        collect("friend_count", self.contacts("friends"), count=True),
                        collect("group_count", self.contacts("groups"), count=True),
                    ]
                )
            elif status:

                async def collect_qr() -> None:
                    try:
                        status.update(await self._login_qr(status))
                    except NapCatError as error:
                        errors.append(str(error))

                operations.append(collect_qr())
            await asyncio.gather(*operations)
            async with self._session_lock:
                result["authenticated"] = (
                    bool(self._credential) and revision == self._session_revision
                )
        async with self._session_lock:
            result["requires_2fa"] = self._requires_2fa
        result["error"] = errors[0] if errors else None
        return result
