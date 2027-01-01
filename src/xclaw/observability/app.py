"""HTTP views and opt-in remediation for an initialized Xclaw workspace."""

import asyncio
import gzip
import logging
import os
import re
from base64 import b64encode
from collections.abc import AsyncIterator, Awaitable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import timedelta
from functools import partial
from hashlib import sha256
from hmac import compare_digest
from html.parser import HTMLParser
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import TemporaryDirectory
from typing import Annotated, Literal, TypeVar
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from xclaw.channels.onebot_holidays import (
    BUILT_IN_HOLIDAYS,
    HOLIDAY_STYLES,
    ONEBOT_HOLIDAY_ID_PATTERN,
    BuiltInHoliday,
    HolidayStyle,
    HolidayTarget,
    OneBotHolidayPolicy,
    TargetKind,
    find_holiday,
    generate_holiday_greeting,
    holiday_today,
    load_holiday_policy,
    next_holiday_date,
    record_holiday_delivery,
    update_holiday_policy,
)
from xclaw.channels.onebot_requests import (
    OneBotRequestConflict,
    OneBotRequestError,
    OneBotRequestNotFound,
    handle_onebot_request,
    sync_doubt_friend_requests,
)
from xclaw.channels.onebot_transport import OneBotActionError, request_onebot_action
from xclaw.config import Settings
from xclaw.models import DocumentTier
from xclaw.network_policy import NetworkPolicyRequest, network_policy_payload
from xclaw.observability import queries
from xclaw.observability.actions import (
    ActionAuditLog,
    ActionConflictError,
    ActionExecutionError,
    ActionOutcome,
    ActionPreconditionError,
    DashboardActionRunner,
    UnknownActionError,
    WatchJobUpdateRequest,
    action_capability,
    list_actions,
    persist_bot_controls,
    persist_network_policy,
    persist_watch_job_update,
)
from xclaw.observability.alerts import build_diagnostic_alert_tracker, run_diagnostic_alert_loop
from xclaw.observability.controls import (
    BotChannel,
    BotChannelControlRequest,
    BotControlsPolicy,
    GroupUserRule,
    PrivateUserRule,
    load_bot_controls,
)
from xclaw.observability.diagnostics import (
    build_diagnostic_detail,
    evaluate_diagnostics,
    probe_configured_endpoints,
)
from xclaw.observability.hardware import HardwareMonitor
from xclaw.observability.napcat import NapCatClient, NapCatError
from xclaw.observability.runtime import CHANNELS, sanitize_error, utc_now
from xclaw.observability.updates import (
    SHA256_PATTERN,
    AndroidUpdateRelay,
    UpdateRelayConflictError,
    UpdateRelayUpstreamError,
)
from xclaw.proxy_runtime import ProxyPoolRuntimeManager
from xclaw.storage.db import Database, OneBotRequestStatus, PendingReplyStatus

Limit = Annotated[int, Query(ge=1, le=500)]
WatchJobID = Annotated[int, PathParam(ge=1)]
OneBotRequestID = Annotated[int, PathParam(ge=1, le=2**63 - 1)]
PendingReplyID = Annotated[int, PathParam(ge=1, le=2**63 - 1)]
_APK_MEDIA_TYPE = "application/vnd.android.package-archive"
_UNCOMPRESSED_API_PATHS = {"/api/app-update/apk", "/api/napcat/logs/stream"}
_UIN_PATTERN = r"[1-9][0-9]{4,19}"
_T = TypeVar("_T")
logger = logging.getLogger(__name__)


def _accepts_gzip(headers: Headers) -> bool:
    weights: dict[str, float] = {}
    for entry in ",".join(headers.getlist("accept-encoding")).lower().split(","):
        coding, separator, parameter = entry.partition(";")
        coding = coding.strip()
        if coding not in {"gzip", "*"}:
            continue
        weight = 1.0
        if separator:
            name, _, value = parameter.partition("=")
            value = value.strip()
            weight = (
                float(value)
                if name.strip() == "q" and re.fullmatch(r"0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?", value)
                else 0.0
            )
        weights[coding] = max(weight, weights.get(coding, 0.0))
    return weights.get("gzip", weights.get("*", 0.0)) > 0


def _api_gzip(app: ASGIApp) -> ASGIApp:
    compressed = GZipMiddleware(app, minimum_size=500, compresslevel=6)

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        path = get_route_path(scope) if scope["type"] == "http" else ""
        if path.startswith("/api/") and path not in _UNCOMPRESSED_API_PATHS:
            headers = Headers(scope=scope)
            if _accepts_gzip(headers):
                # Starlette checks for a literal gzip token without parsing weights.
                negotiated = headers.mutablecopy()
                negotiated["Accept-Encoding"] = "gzip"
                await compressed({**scope, "headers": negotiated.raw}, receive, send)
                return
        await app(scope, receive, send)

    return dispatch


class _InlineScripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hashes: list[str] = []
        self._script: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and not any(name == "src" for name, _ in attrs):
            self._script = []

    def handle_data(self, data):
        if self._script is not None:
            self._script.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._script is not None:
            script = "".join(self._script).encode("utf-8")
            digest = b64encode(sha256(script).digest()).decode("ascii")
            self.hashes.append(f"'sha256-{digest}'")
            self._script = None


class _DashboardPage:
    def __init__(self, path: Path) -> None:
        page = path.read_text(encoding="utf-8")
        self._body = page.encode("utf-8")
        self._gzip = gzip.compress(self._body, compresslevel=6)
        self._etag = f'"{sha256(self._body).hexdigest()[:24]}"'
        self._headers = {
            "ETag": self._etag, "Vary": "Accept-Encoding", "Cache-Control": "private, no-cache",
        }
        scripts = _InlineScripts()
        scripts.feed(page)
        scripts.close()
        script_sources = " ".join(scripts.hashes) or "'none'"
        self.security_headers = {
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src {script_sources}; style-src 'unsafe-inline'; "
                "connect-src 'self'; img-src 'self' data:; font-src 'none'; object-src 'none'; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            ),
        }

    def response(self, request: Request) -> Response:
        validators = ",".join(request.headers.getlist("if-none-match"))
        tags = re.findall(r'(?:^|,)[ \t]*(\*|(?:W/)?"[^"]*")[ \t]*(?=,|$)', validators)
        if any(tag == "*" or tag.removeprefix("W/") == self._etag for tag in tags):
            return Response(status_code=304, headers=self._headers)
        if _accepts_gzip(request.headers):
            return Response(
                self._gzip, media_type="text/html; charset=utf-8",
                headers={**self._headers, "Content-Encoding": "gzip"},
            )
        return Response(self._body, media_type="text/html; charset=utf-8", headers=self._headers)


class _ResetBotControls(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reset: Literal[True]

    @field_validator("reset", mode="before")
    @classmethod
    def require_true(cls, value: object) -> object:
        if value is not True:
            raise ValueError("Reset must be true.")
        return value


class _ResetOneBotHolidays(_ResetBotControls):
    pass


class _OneBotHolidayPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    holiday_key: str
    target_kind: TargetKind
    style: HolidayStyle
    use_llm: bool = True


class _OneBotHolidayTestSend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    holiday_key: str
    kind: TargetKind
    target_id: str = Field(pattern=rf"^{ONEBOT_HOLIDAY_ID_PATTERN}$")
    style: HolidayStyle = "lively"
    message: str | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("message", mode="before")
    @classmethod
    def trim_message(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class _NapCatAuth(BaseModel):
    token: str = Field(default="", repr=False)
    totp_code: str = Field(default="", repr=False)


class _NapCatQuickLogin(BaseModel):
    uin: str = Field(pattern=rf"^{_UIN_PATTERN}$")


class _NapCatAutoLogin(BaseModel):
    uin: str = Field(default="", pattern=rf"^(?:{_UIN_PATTERN})?$")


class _NapCatOb11Toggle(BaseModel):
    bucket: str
    index: int = Field(ge=0, strict=True)
    enabled: bool = Field(strict=True)


class _NapCatConfig(BaseModel):
    file_log: bool = Field(strict=True)
    console_log_level: Literal["debug", "info", "error"]


class _NapCatRequestDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool = Field(strict=True)
    remark: str = ""
    reason: str = ""


class _NapCatLogResponse(StreamingResponse):
    def __init__(self, frames: AsyncIterator[str], upstream: AsyncExitStack) -> None:
        self._upstream = upstream
        super().__init__(
            frames, media_type="text/event-stream", headers={"X-Accel-Buffering": "no"},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._upstream.aclose()


class _UpdateApkResponse(FileResponse):
    def __init__(self, path: Path, filename: str) -> None:
        self._snapshot = TemporaryDirectory(prefix=".serving-", dir=path.parent)
        try:
            link = Path(self._snapshot.name) / path.name
            # Keep the verified inode available even if another request refreshes the APK cache.
            os.link(path, link)
            super().__init__(link, media_type=_APK_MEDIA_TYPE, filename=filename)
        except BaseException:
            self._snapshot.cleanup()
            raise

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            # FileResponse must open the file before this request cleans up its link.
            extensions = scope.get("extensions", {}).copy()
            extensions.pop("http.response.pathsend", None)
            scope = {**scope, "extensions": extensions}
            await super().__call__(scope, receive, send)
        finally:
            self._snapshot.cleanup()


def configured_embeddings(settings: Settings, db: Database | None):
    from xclaw.llm.embeddings import configured_embeddings as configure

    return configure(settings, db)


def create_dashboard_app(
    settings: Settings, db: Database, *, start_alert_monitor: bool = True,
    start_proxy_runtime: bool | None = None,
) -> FastAPI:
    db = Database(db.db_path, read_only=True)
    hardware_monitor = HardwareMonitor()
    runner = DashboardActionRunner(settings)
    update_relay = AndroidUpdateRelay(settings, db)
    napcat = NapCatClient(settings)
    action_audit = ActionAuditLog(settings.data_dir)
    proxy_runtime = ProxyPoolRuntimeManager(settings)
    onebot_action = partial(request_onebot_action, settings)

    async def evaluate_for_alerts():
        probes = (
            await probe_configured_endpoints(settings, db=db)
            if settings.dashboard_alert_probe_endpoints else None
        )
        return await run_in_threadpool(collect_snapshot, False, probes)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = None
        try:
            start_runtime = settings.proxy_runtime_enabled if start_proxy_runtime is None else (
                start_proxy_runtime
            )
            if start_runtime:
                await proxy_runtime.start()
            if start_alert_monitor and (tracker := build_diagnostic_alert_tracker(settings)):
                interval = settings.dashboard_alert_interval_seconds
                task = asyncio.create_task(run_diagnostic_alert_loop(
                    tracker, evaluate_for_alerts, interval_seconds=interval,
                    startup_delay_seconds=min(30.0, interval),
                ))
                logger.info("Dashboard diagnostic alert monitor started")
            yield
        finally:
            try:
                if task is not None:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
            finally:
                try:
                    await proxy_runtime.stop()
                finally:
                    try:
                        await runner.aclose()
                    finally:
                        try:
                            await update_relay.aclose()
                        finally:
                            await napcat.close()

    app = FastAPI(
        title="Xclaw Dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
    )
    page = _DashboardPage(Path(__file__).with_name("index.html"))
    classic_path = Path(__file__).with_name("index_classic.html")
    classic = _DashboardPage(classic_path) if classic_path.is_file() else None

    def authorize(
        request: Request,
        authorization: Annotated[str, Header()] = "",
    ) -> None:
        if not settings.dashboard_token.strip():
            return
        scheme, _, bearer = authorization.partition(" ")
        if (
            "token" in request.query_params or scheme.lower() != "bearer"
            or not compare_digest(settings.dashboard_token.encode(), bearer.encode())
        ):
            raise HTTPException(
                401, "Dashboard Bearer header required", {"WWW-Authenticate": "Bearer"},
            )

    def authorize_write(_authorized: Annotated[None, Depends(authorize)]) -> None:
        available, reason = action_capability(settings)
        if not available:
            raise HTTPException(403, reason)

    api = APIRouter(prefix="/api", dependencies=[Depends(authorize)])
    app.add_middleware(_api_gzip)

    security_headers = page.security_headers
    classic_security_headers = classic.security_headers if classic is not None else None

    def protect_response(request: Request, response: Response) -> Response:
        path = get_route_path(request.scope)
        if not (
            path in {"/", "/classic"} and request.method == "GET"
            and response.status_code in (200, 304) and "Cache-Control" in response.headers
        ):
            response.headers["Cache-Control"] = "no-store"
        if path.startswith("/api/"):
            vary = response.headers.get("Vary", "").lower().split(",")
            if not any(value.strip() in {"accept-encoding", "*"} for value in vary):
                response.headers.add_vary_header("Accept-Encoding")
        response.headers.update(
            classic_security_headers
            if path == "/classic" and classic_security_headers is not None else security_headers
        )
        return response

    @app.middleware("http")
    async def private_response(request, call_next):
        return protect_response(request, await call_next(request))

    @app.exception_handler(500)
    async def internal_error(request: Request, _error: Exception) -> Response:
        response = PlainTextResponse("Internal Server Error", status_code=500)
        return protect_response(request, response)

    @app.exception_handler(NapCatError)
    async def napcat_error(_request: Request, error: NapCatError) -> Response:
        return JSONResponse({"detail": str(error)}, status_code=error.status_code)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, error: RequestValidationError) -> Response:
        path = get_route_path(request.scope)
        if path == "/api/napcat/auth":
            return JSONResponse({"detail": "NapCat 登录请求格式无效"}, status_code=422)
        if path.startswith("/api/network-policy/runtime/"):
            return JSONResponse({"detail": "无效的内置代理池操作"}, status_code=422)
        return await request_validation_exception_handler(request, error)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        return page.response(request)

    @app.get("/classic", response_class=HTMLResponse)
    async def classic_index(request: Request) -> Response:
        if classic is None:
            raise HTTPException(404, "Not Found")
        return classic.response(request)

    @api.get("/app-update/manifest")
    async def app_update_manifest(refresh: bool = False):
        try:
            return await update_relay.get_manifest(refresh=refresh)
        except UpdateRelayUpstreamError as error:
            raise HTTPException(502, str(error)) from error

    @api.get("/app-update/apk")
    async def app_update_apk(
        sha256: Annotated[str | None, Query(pattern=f"^{SHA256_PATTERN}$")] = None,
    ):
        try:
            for attempt in range(2):
                path, manifest = await update_relay.get_apk(expected_sha256=sha256)
                filename = manifest["apk_name"]
                if path.name != f"xclaw-{manifest['sha256']}.apk":
                    return FileResponse(path, media_type=_APK_MEDIA_TYPE, filename=filename)
                try:
                    return _UpdateApkResponse(path, filename=filename)
                except FileNotFoundError:
                    if attempt == 1:
                        raise UpdateRelayUpstreamError(
                            "Android update APK changed during download",
                        ) from None
        except UpdateRelayConflictError as error:
            raise HTTPException(409, str(error)) from error
        except UpdateRelayUpstreamError as error:
            raise HTTPException(502, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    napcat_writes = APIRouter(prefix="/napcat", dependencies=[Depends(authorize_write)])

    async def audit_napcat(
        action: str, label: str, operation: Awaitable[_T], *, details: dict | None = None,
    ) -> _T:
        status: Literal["completed", "failed"] = "failed"
        try:
            result = await operation
            if not isinstance(result, dict) or result.get("ok", True):
                status = "completed"
            return result
        finally:
            await run_in_threadpool(
                action_audit.append, f"napcat_{action}", uuid4().hex,
                ActionOutcome(status, label, details or {}), label=label,
            )

    @api.get("/napcat/overview")
    async def napcat_overview():
        available, reason = action_capability(settings)
        return {
            **await napcat.overview(),
            "write_available": available,
            "write_disabled_reason": reason,
        }

    def holiday_payload(policy: OneBotHolidayPolicy) -> dict:
        available, reason = action_capability(settings)
        today = holiday_today(policy)
        catalog = []
        upcoming = []
        for holiday in (*BUILT_IN_HOLIDAYS.values(), *policy.custom_holidays):
            occurrence = next_holiday_date(holiday, today)
            days_until = (occurrence - today).days if occurrence is not None else None
            if isinstance(holiday, BuiltInHoliday):
                catalog.append({
                    "key": holiday.key, "name": holiday.name, "calendar": holiday.calendar,
                    "date_spec": holiday.date_spec, "default_enabled": holiday.default_enabled,
                    "next_date": occurrence, "days_until": days_until,
                })
            if occurrence is not None:
                is_custom = not isinstance(holiday, BuiltInHoliday)
                upcoming.append({
                    "key": holiday.key, "name": holiday.name, "date": occurrence,
                    "days_until": days_until, "is_custom": is_custom,
                    "enabled": is_custom or holiday.key in policy.enabled_holidays,
                })
        upcoming.sort(key=lambda item: (item["date"], item["key"]))
        return {
            "available": available, "disabled_reason": reason, "policy": policy.model_dump(),
            "catalog": catalog, "upcoming": upcoming,
            "styles": HOLIDAY_STYLES, "recent_dispatches": db.list_holiday_dispatches(),
        }

    @api.get("/napcat/holidays")
    def onebot_holidays():
        return holiday_payload(load_holiday_policy(db))

    @napcat_writes.put("/holidays")
    def replace_onebot_holidays(body: OneBotHolidayPolicy | _ResetOneBotHolidays):
        reset = isinstance(body, _ResetOneBotHolidays)
        label = "重置 QQ 小号节日祝福" if reset else "更新 QQ 小号节日祝福"
        summary = f"{label}设置。"

        def audited_update(_current: OneBotHolidayPolicy) -> OneBotHolidayPolicy | None:
            action_audit.append(
                "update_onebot_holidays", uuid4().hex,
                ActionOutcome("completed", summary, {"reset": reset}), label=label,
            )
            return body if isinstance(body, OneBotHolidayPolicy) else None

        policy = update_holiday_policy(Database(db.db_path), audited_update)
        return {"ok": True, "summary": summary, **holiday_payload(policy)}

    @napcat_writes.post("/holidays/preview")
    async def preview_onebot_holiday(body: _OneBotHolidayPreview):
        policy = await run_in_threadpool(load_holiday_policy, db)
        holiday = find_holiday(policy, body.holiday_key)
        if holiday is None:
            raise HTTPException(404, "未找到这个节日。")
        message, source = await generate_holiday_greeting(
            holiday, body.target_kind, body.style, body.use_llm,
            settings=settings, db=Database(db.db_path),
        )
        return {
            "ok": True, "holiday_key": holiday.key, "holiday_name": holiday.name,
            "message": message, "source": source,
        }

    @napcat_writes.post("/holidays/test-send")
    async def test_send_onebot_holiday(body: _OneBotHolidayTestSend):
        policy = await run_in_threadpool(load_holiday_policy, db)
        holiday = find_holiday(policy, body.holiday_key)
        if holiday is None:
            raise HTTPException(404, "未找到这个节日。")
        write_db = Database(db.db_path)
        await run_in_threadpool(write_db.ensure_holiday_dispatch_schema)
        target = HolidayTarget(kind=body.kind, target_id=body.target_id)
        if body.message is None:
            message, source = await generate_holiday_greeting(
                holiday, target.kind, body.style, policy.use_llm, settings=settings, db=write_db,
            )
        else:
            message, source = body.message, "custom"

        label = "测试发送 QQ 小号节日祝福"
        details = {"holiday_key": holiday.key, "target_kind": target.kind, "source": source}
        date_of_send = holiday_today(policy)
        id_key = "group_id" if target.kind == "group" else "user_id"
        try:
            await onebot_action(f"send_{target.kind}_msg", {
                id_key: int(target.target_id),
                "message": [{"type": "text", "data": {"text": message}}],
            })
        except OneBotActionError as error:
            await run_in_threadpool(
                record_holiday_delivery, write_db, target, holiday, date_of_send, message,
                error=error,
            )
            summary = sanitize_error(error) or "OneBot 节日祝福发送失败。"
            await run_in_threadpool(
                action_audit.append, "test_send_onebot_holiday", uuid4().hex,
                ActionOutcome("failed", summary, details), label=label,
            )
            raise HTTPException(502, summary) from error

        await run_in_threadpool(
            record_holiday_delivery, write_db, target, holiday, date_of_send, message,
        )
        summary = f"已发送{holiday.name}祝福。"
        await run_in_threadpool(
            action_audit.append, "test_send_onebot_holiday", uuid4().hex,
            ActionOutcome("completed", summary, details), label=label,
        )
        return {"ok": True, "summary": summary, "message": message, "source": source}

    @napcat_writes.post("/auth")
    async def napcat_auth(body: _NapCatAuth):
        return await audit_napcat(
            "auth", "NapCat WebUI 登录", napcat.authenticate(body.token, body.totp_code),
        )

    @napcat_writes.post("/logout")
    async def napcat_logout():
        await audit_napcat("logout", "NapCat WebUI 退出登录", napcat.logout())
        return {"ok": True}

    @api.get("/napcat/contacts")
    async def napcat_contacts(kind: Literal["friends", "groups"]):
        return {"kind": kind, "items": await napcat.contacts(kind)}

    @api.get("/napcat/requests")
    async def napcat_requests(status: OneBotRequestStatus = "pending", sync_doubt: bool = False):
        sync_result = {}
        if sync_doubt:
            try:
                await sync_doubt_friend_requests(Database(db.db_path), onebot_action)
                sync_result = {"doubt_synced": True}
            except (OneBotRequestError, OneBotActionError) as error:
                sync_result = {"doubt_synced": False, "doubt_error": str(error)}
            except SQLiteError:
                sync_result = {"doubt_synced": False, "doubt_error": "无法保存可疑好友申请。"}
        requests = await run_in_threadpool(db.list_onebot_requests, status=status)
        return {"requests": requests, **sync_result}

    @napcat_writes.post("/requests/{request_id}/handle")
    async def napcat_handle_request(request_id: OneBotRequestID, body: _NapCatRequestDecision):
        try:
            request = await audit_napcat(
                "handle_request", "处理 OneBot 申请",
                handle_onebot_request(
                    Database(db.db_path), onebot_action, request_id, approve=body.approve,
                    handled_by="dashboard", remark=body.remark, reason=body.reason,
                ),
                details={"request_id": request_id, "approve": body.approve},
            )
        except OneBotRequestNotFound as error:
            raise HTTPException(404, str(error)) from error
        except OneBotRequestConflict as error:
            raise HTTPException(409, str(error)) from error
        except OneBotActionError as error:
            raise HTTPException(502, str(error)) from error
        except SQLiteError as error:
            raise HTTPException(503, "暂时无法访问申请数据库。") from error
        return {"request": request}

    @napcat_writes.post("/qr/refresh")
    async def napcat_qr_refresh():
        refresh = await audit_napcat("qr_refresh", "刷新 NapCat 二维码", napcat.refresh_qr())
        return {"ok": True, **refresh}

    @napcat_writes.post("/quick-login")
    async def napcat_quick_login(body: _NapCatQuickLogin):
        await audit_napcat("quick_login", "QQ 快速登录", napcat.quick_login(body.uin))
        return {"ok": True}

    @napcat_writes.post("/auto-login")
    async def napcat_auto_login(body: _NapCatAutoLogin):
        await audit_napcat("auto_login", "更新 QQ 自动登录", napcat.set_auto_login_uin(body.uin))
        return {"ok": True}

    @napcat_writes.post("/restart")
    async def napcat_restart():
        await audit_napcat("restart", "NapCat 重启", napcat.restart())
        return {"ok": True, "summary": "已发送 NapCat 重启指令"}

    @napcat_writes.post("/ob11/toggle")
    async def napcat_toggle_ob11(body: _NapCatOb11Toggle):
        endpoints = await audit_napcat(
            "ob11_toggle", "更新 NapCat OneBot 连接",
            napcat.toggle_ob11(body.bucket, body.index, body.enabled),
        )
        return {"ok": True, "ob11_endpoints": endpoints}

    @napcat_writes.post("/config")
    async def napcat_config(body: _NapCatConfig):
        config = await audit_napcat(
            "config", "更新 NapCat 运行配置",
            napcat.update_config(body.file_log, body.console_log_level),
        )
        return {"ok": True, "runtime_config": config}

    @api.get("/napcat/logs/list")
    async def napcat_log_files():
        return {"files": await napcat.log_files()}

    @api.get("/napcat/logs/content")
    async def napcat_log_content(id: str):
        return {"id": id, "lines": await napcat.log_content(id)}

    @api.get("/napcat/logs/stream")
    async def napcat_log_stream():
        upstream = AsyncExitStack()
        frames = await upstream.enter_async_context(napcat.log_stream())
        return _NapCatLogResponse(frames, upstream)

    api.include_router(napcat_writes)

    @api.get("/actions")
    async def actions():
        available, reason = action_capability(settings)
        running_action = runner.running_action
        recent_audit = await run_in_threadpool(runner.recent_audit, limit=15)
        return {
            "enabled": settings.dashboard_enable_actions,
            "token_configured": bool(settings.dashboard_token.strip()),
            "available": available,
            "disabled_reason": reason,
            "running_action": running_action,
            "actions": list_actions(settings),
            "recent_audit": recent_audit,
        }

    @api.post("/actions/{action_id}", dependencies=[Depends(authorize_write)])
    async def perform_action(action_id: str, response: Response):
        try:
            result = await runner.run(action_id)
        except UnknownActionError as error:
            raise HTTPException(404, str(error)) from error
        except ActionPreconditionError as error:
            raise HTTPException(400, str(error)) from error
        except ActionConflictError as error:
            raise HTTPException(409, str(error)) from error
        except ActionExecutionError as error:
            raise HTTPException(500, str(error)) from error
        if result["status"] == "started":
            response.status_code = 202
        return result

    @api.get("/overview")
    def overview():
        return queries.overview(db, settings.embed_model)

    @api.get("/jobs")
    def jobs(
        channel: BotChannel | None = None,
        kind: Literal["reminder", "watch"] | None = None,
        enabled: bool | None = None,
        limit: Limit = 100,
    ):
        return queries.watch_jobs(db, channel=channel, kind=kind, enabled=enabled, limit=limit)

    @api.get("/jobs/{job_id}")
    def job_detail(job_id: WatchJobID):
        detail = queries.watch_job_detail(db, job_id)
        if detail is None:
            raise HTTPException(404, "未找到定时任务。")
        available, reason = action_capability(settings)
        return {**detail, "controls": {"available": available, "disabled_reason": reason}}

    @api.patch("/jobs/{job_id}", dependencies=[Depends(authorize_write)])
    def update_job(job_id: WatchJobID, body: WatchJobUpdateRequest):
        if not body.model_fields_set:
            raise HTTPException(422, "至少提供一个要更新的字段。")
        try:
            summary = persist_watch_job_update(settings, job_id, body)
        except ActionPreconditionError as error:
            raise HTTPException(400, str(error)) from error
        if summary is None:
            raise HTTPException(404, "未找到定时任务。")
        return {"ok": True, "summary": summary, **job_detail(job_id)}

    @api.get("/runs")
    def runs(limit: Limit = 50):
        return queries.recent_runs(db, limit)

    @api.get("/runs/{run_id}")
    def run(run_id: str):
        detail = queries.run_detail(db, run_id)
        if detail is None:
            raise HTTPException(404, "Run not found")
        return detail

    @api.get("/traces")
    def traces(
        run_id: str | None = None,
        span_name: str | None = None,
        model: str | None = None,
        status: str | None = None,
        limit: Limit = 100,
    ):
        return queries.traces(
            db,
            run_id=run_id,
            span_name=span_name,
            model=model,
            status=status,
            limit=limit,
        )

    @api.get("/documents")
    def documents(
        doc_tier: DocumentTier | None = None,
        include_inbox: bool = False,
        limit: Limit = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return queries.documents(
            db,
            doc_tier=doc_tier,
            include_inbox=include_inbox,
            limit=limit,
            offset=offset,
        )

    @api.get("/documents/{doc_id}")
    def document(doc_id: str, include_inbox: bool = False):
        record = db.get_document_record(doc_id)
        if record is None or (record.doc_tier == DocumentTier.INBOX and not include_inbox):
            raise HTTPException(404, "Document not found")
        return record

    @api.get("/search")
    async def search(
        q: Annotated[str, Query(min_length=1, max_length=1000)],
        mode: Literal["bm25", "hybrid"] = "hybrid",
        limit: Limit = 10,
    ):
        from xclaw.storage.retrieval import HybridRetriever

        if not q.strip():
            raise HTTPException(422, "Enter a search query")
        retriever = HybridRetriever(db, settings)
        if mode == "bm25":
            return [hit.as_dict() for hit in await retriever.search(q, mode=mode, limit=limit)]
        # Query embeddings may use the configured provider. Dashboard calls never write traces.
        async with configured_embeddings(settings, None) as provider:
            hits = await retriever.search(q, mode=mode, limit=limit, provider=provider)
        return [hit.as_dict() for hit in hits]

    @api.get("/bots")
    def bots():
        return queries.bot_analytics(db, settings)

    @api.get("/pending-replies")
    def pending_replies(
        status: Literal["all"] | PendingReplyStatus = "all",
        channel: BotChannel | None = None,
        limit: Limit = 100,
    ):
        available, reason = action_capability(settings)
        return {
            "available": available,
            "disabled_reason": reason,
            **queries.pending_replies(
                db, status=None if status == "all" else status, channel=channel, limit=limit,
            ),
        }

    def change_pending_reply(reply_id: int, *, retry: bool):
        writable = Database(db.db_path)
        with writable.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if retry:
                now = utc_now()
                ttl = load_bot_controls(db).auto_retry_ttl_minutes
                status, record = writable.retry_pending_reply(
                    reply_id, now=now.isoformat(),
                    expires_at=(now + timedelta(minutes=ttl)).isoformat(), conn=conn,
                )
                action_id, label = "retry_pending_reply", "立即重试待补答问题"
                summary = f"已将待补答 #{reply_id} 排入立即重试。"
            else:
                status, record = writable.cancel_pending_reply(reply_id, conn=conn)
                action_id, label = "cancel_pending_reply", "取消待补答问题"
                summary = f"已取消待补答 #{reply_id}。"
            if status == "not_found":
                raise HTTPException(404, "未找到待补答问题。")
            if status == "conflict":
                raise HTTPException(409, "待补答问题的当前状态不支持此操作。")
            assert record is not None
            ActionAuditLog(settings.data_dir).append(
                action_id, uuid4().hex,
                ActionOutcome("completed", summary, {"reply_id": reply_id}), label=label,
            )
        return {"ok": True, "summary": summary, "item": queries.pending_reply_item(record)}

    @api.post("/pending-replies/{reply_id}/retry", dependencies=[Depends(authorize_write)])
    def retry_pending_reply(reply_id: PendingReplyID):
        return change_pending_reply(reply_id, retry=True)

    @api.post("/pending-replies/{reply_id}/cancel", dependencies=[Depends(authorize_write)])
    def cancel_pending_reply(reply_id: PendingReplyID):
        return change_pending_reply(reply_id, retry=False)

    @api.get("/network-policy")
    def network_policy():
        available, reason = action_capability(settings)
        return {
            "available": available, "disabled_reason": reason,
            **network_policy_payload(settings, db, proxy_runtime.status()),
        }

    @api.put("/network-policy", dependencies=[Depends(authorize_write)])
    def replace_network_policy(body: NetworkPolicyRequest):
        try:
            summary = persist_network_policy(settings, body.pool)
        except ActionPreconditionError as error:
            raise HTTPException(409, str(error)) from error
        return {"ok": True, "summary": summary, **network_policy()}

    @api.delete("/network-policy", dependencies=[Depends(authorize_write)])
    def reset_network_policy():
        summary = persist_network_policy(settings, None)
        return {"ok": True, "summary": summary, **network_policy()}

    @api.post("/network-policy/runtime/{action}", dependencies=[Depends(authorize_write)])
    async def change_proxy_runtime(action: Literal["reload", "restart", "start", "stop"]):
        if not settings.proxy_runtime_enabled:
            raise HTTPException(409, "内置代理池运行模块未启用")
        operate, label = {
            "reload": (proxy_runtime.reload, "重新加载内置代理池"),
            "restart": (proxy_runtime.restart, "重启内置代理池"),
            "start": (proxy_runtime.start, "启动内置代理池"),
            "stop": (proxy_runtime.stop, "停止内置代理池"),
        }[action]
        ok = await operate()
        summary = f"{label}{'已完成' if ok else '失败'}。"
        outcome = ActionOutcome("completed" if ok else "failed", summary, {})
        try:
            await run_in_threadpool(
                action_audit.append,
                f"proxy_runtime_{action}", uuid4().hex, outcome, label=label,
            )
        except OSError:
            raise HTTPException(500, "无法记录内置代理池操作审计。") from None
        if not ok:
            raise HTTPException(503, summary)
        return {"ok": True, "summary": summary, **await run_in_threadpool(network_policy)}

    @api.get("/bot-controls")
    def bot_controls():
        available, reason = action_capability(settings)
        return {
            "available": available, "disabled_reason": reason,
            **queries.bot_controls_payload(db, settings),
        }

    @api.put("/bot-controls", dependencies=[Depends(authorize_write)])
    def replace_bot_controls(body: BotControlsPolicy | _ResetBotControls):
        policy = body if isinstance(body, BotControlsPolicy) else None
        summary = persist_bot_controls(
            settings, "update_bot_controls", "更新机器人控制与配额", lambda _: policy,
        )
        return {"ok": True, "summary": summary, **bot_controls()}

    @api.put("/bot-controls/group-users", dependencies=[Depends(authorize_write)])
    def upsert_group_user_rule(body: GroupUserRule):
        def update(policy: BotControlsPolicy) -> BotControlsPolicy:
            rules = {rule.key: rule for rule in policy.group_user_rules}
            rules[body.key] = body
            try:
                return BotControlsPolicy.model_validate({
                    **policy.model_dump(), "group_user_rules": list(rules.values()),
                })
            except ValidationError as error:
                raise HTTPException(422, "At most 200 group user rules are allowed") from error

        summary = persist_bot_controls(
            settings, "upsert_group_user_rule", "保存群成员权限", update,
        )
        return {"ok": True, "summary": summary, **bot_controls()}

    @api.delete(
        "/bot-controls/group-users/{channel}/{group_id}/{user_id}",
        dependencies=[Depends(authorize_write)],
    )
    def delete_group_user_rule(channel: BotChannel, group_id: str, user_id: str):
        try:
            target = GroupUserRule(channel=channel, group_id=group_id, user_id=user_id)
        except ValidationError as error:
            raise HTTPException(422, "Invalid group or user ID") from error

        def update(policy: BotControlsPolicy) -> BotControlsPolicy:
            rules = [rule for rule in policy.group_user_rules if rule.key != target.key]
            if len(rules) == len(policy.group_user_rules):
                raise HTTPException(404, "Group user rule not found")
            return policy.model_copy(update={"group_user_rules": rules})

        summary = persist_bot_controls(
            settings, "delete_group_user_rule", "删除群成员权限", update,
        )
        return {"ok": True, "summary": summary, **bot_controls()}

    @api.put("/bot-controls/private-users", dependencies=[Depends(authorize_write)])
    def upsert_private_user_rule(body: PrivateUserRule):
        def update(policy: BotControlsPolicy) -> BotControlsPolicy:
            rules = {rule.key: rule for rule in policy.private_user_rules}
            rules[body.key] = body
            try:
                return BotControlsPolicy.model_validate({
                    **policy.model_dump(), "private_user_rules": list(rules.values()),
                })
            except ValidationError as error:
                raise HTTPException(422, "At most 200 private user rules are allowed") from error

        summary = persist_bot_controls(
            settings, "upsert_private_user_rule", "保存私聊用户权限", update,
        )
        return {"ok": True, "summary": summary, **bot_controls()}

    @api.delete(
        "/bot-controls/private-users/{channel}/{user_id}",
        dependencies=[Depends(authorize_write)],
    )
    def delete_private_user_rule(channel: BotChannel, user_id: str):
        try:
            target = PrivateUserRule(channel=channel, user_id=user_id)
        except ValidationError as error:
            raise HTTPException(422, "Invalid user ID") from error

        def update(policy: BotControlsPolicy) -> BotControlsPolicy:
            rules = [rule for rule in policy.private_user_rules if rule.key != target.key]
            if len(rules) == len(policy.private_user_rules):
                raise HTTPException(404, "Private user rule not found")
            return policy.model_copy(update={"private_user_rules": rules})

        summary = persist_bot_controls(
            settings, "delete_private_user_rule", "删除私聊用户权限", update,
        )
        return {"ok": True, "summary": summary, **bot_controls()}

    @api.post("/bot-controls/channels/{channel}", dependencies=[Depends(authorize_write)])
    def control_bot_channel(channel: str, body: BotChannelControlRequest):
        if channel not in CHANNELS:
            raise HTTPException(404, "Unknown bot channel")
        if channel != "onebot" and body.model_fields_set & {"mode", "reset_mode"}:
            raise HTTPException(400, "Mode controls are only supported by OneBot")

        def update(policy: BotControlsPolicy) -> BotControlsPolicy:
            paused = set(policy.paused_channels)
            if body.paused is True:
                paused.add(channel)
            elif body.paused is False:
                paused.discard(channel)
            mode = policy.onebot_mode_override
            if body.reset_mode:
                mode = None
            elif body.mode is not None:
                mode = body.mode
            return policy.model_copy(update={
                "paused_channels": [name for name in CHANNELS if name in paused],
                "onebot_mode_override": mode,
            })

        summary = persist_bot_controls(settings, "control_bot_channel", "控制机器人通道", update)
        return {"ok": True, "summary": summary, **bot_controls()}

    @api.get("/hardware")
    def hardware():
        return hardware_monitor.sample(settings)

    @api.get("/analytics")
    def analytics():
        return queries.llm_analytics(db)

    def collect_snapshot(include_overview, probes, check_id: str | None = None):
        now = utc_now()
        hardware_data = hardware_monitor.sample(settings, now=now)
        bot_data = queries.bot_analytics(db, settings, now=now)
        llm_data = queries.llm_analytics(db, now=now)
        pipeline = queries.pipeline_health(db, settings, now=now)
        diagnostics_data = evaluate_diagnostics(
            db, settings, hardware=hardware_data, bots=bot_data, llm=llm_data,
            pipeline=pipeline, probes=probes, now=now, runtime_status=proxy_runtime.status(),
        )
        if check_id is not None:
            check = next((c for c in diagnostics_data["checks"] if c["id"] == check_id), None)
            if check is None:
                raise HTTPException(404, "Diagnostic check not found")
            return build_diagnostic_detail(
                db, settings, check, now=now, hardware=hardware_data, bots=bot_data,
                llm=llm_data, pipeline=pipeline,
            )
        if not include_overview:
            return diagnostics_data
        return {
            "generated_at": now.isoformat(),
            "overview": queries.overview(db, settings.embed_model),
            "bots": bot_data,
            "bot_controls": bot_controls(),
            "hardware": hardware_data,
            "analytics": llm_data,
            "diagnostics": diagnostics_data,
        }

    @api.get("/diagnostics")
    async def diagnostics(probe: bool = False):
        probes = await probe_configured_endpoints(settings, db=db) if probe else None
        return await run_in_threadpool(collect_snapshot, False, probes)

    @api.get("/diagnostics/{check_id}")
    async def diagnostic_detail(check_id: str, probe: bool = False):
        should_probe = probe or check_id.startswith("endpoint_")
        probes = await probe_configured_endpoints(settings, db=db) if should_probe else None
        return await run_in_threadpool(collect_snapshot, False, probes, check_id)

    @api.get("/snapshot")
    async def snapshot(probe: bool = False):
        probes = await probe_configured_endpoints(settings, db=db) if probe else None
        return await run_in_threadpool(collect_snapshot, True, probes)

    app.include_router(api)
    return app
