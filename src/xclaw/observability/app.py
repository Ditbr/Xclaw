"""HTTP views and opt-in remediation for an initialized Xclaw workspace."""

import asyncio
import gzip
import logging
import os
import re
from base64 import b64encode
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from hmac import compare_digest
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from xclaw.config import Settings
from xclaw.llm.embeddings import configured_embeddings
from xclaw.models import DocumentTier
from xclaw.observability import queries
from xclaw.observability.actions import (
    ActionConflictError,
    ActionExecutionError,
    ActionPreconditionError,
    DashboardActionRunner,
    UnknownActionError,
    WatchJobUpdateRequest,
    action_capability,
    list_actions,
    persist_bot_controls,
    persist_watch_job_update,
)
from xclaw.observability.alerts import build_diagnostic_alert_tracker, run_diagnostic_alert_loop
from xclaw.observability.controls import (
    BotChannel,
    BotChannelControlRequest,
    BotControlsPolicy,
    GroupUserRule,
)
from xclaw.observability.diagnostics import (
    build_diagnostic_detail,
    evaluate_diagnostics,
    probe_configured_endpoints,
)
from xclaw.observability.hardware import HardwareMonitor
from xclaw.observability.runtime import CHANNELS, utc_now
from xclaw.observability.updates import (
    SHA256_PATTERN,
    AndroidUpdateRelay,
    UpdateRelayConflictError,
    UpdateRelayUpstreamError,
)
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever

Limit = Annotated[int, Query(ge=1, le=500)]
WatchJobID = Annotated[int, PathParam(ge=1)]
_APK_MEDIA_TYPE = "application/vnd.android.package-archive"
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
        if path.startswith("/api/") and path != "/api/app-update/apk":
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


class _ResetBotControls(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reset: Literal[True]

    @field_validator("reset", mode="before")
    @classmethod
    def require_true(cls, value: object) -> object:
        if value is not True:
            raise ValueError("Reset must be true.")
        return value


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


def create_dashboard_app(
    settings: Settings, db: Database, *, start_alert_monitor: bool = True,
) -> FastAPI:
    db = Database(db.db_path, read_only=True)
    retriever = HybridRetriever(db, settings)
    hardware_monitor = HardwareMonitor()
    runner = DashboardActionRunner(settings)
    update_relay = AndroidUpdateRelay(settings)

    async def evaluate_for_alerts():
        probes = (
            await probe_configured_endpoints(settings)
            if settings.dashboard_alert_probe_endpoints else None
        )
        return await run_in_threadpool(collect_snapshot, False, probes)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = None
        try:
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
                    await runner.aclose()
                finally:
                    await update_relay.aclose()

    app = FastAPI(
        title="Xclaw Dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
    )
    page = Path(__file__).with_name("index.html").read_text(encoding="utf-8")
    page_bytes = page.encode("utf-8")
    page_gzip = gzip.compress(page_bytes, compresslevel=6)
    page_etag = f'"{sha256(page_bytes).hexdigest()[:24]}"'
    page_headers = {
        "ETag": page_etag, "Vary": "Accept-Encoding", "Cache-Control": "private, no-cache",
    }
    scripts = _InlineScripts()
    scripts.feed(page)
    scripts.close()
    script_sources = " ".join(scripts.hashes) or "'none'"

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

    security_headers = {
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": (
            f"default-src 'none'; script-src {script_sources}; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; font-src 'none'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        ),
    }

    def protect_response(request: Request, response: Response) -> Response:
        path = get_route_path(request.scope)
        if not (
            path == "/" and request.method == "GET" and response.status_code in (200, 304)
            and "Cache-Control" in response.headers
        ):
            response.headers["Cache-Control"] = "no-store"
        if path.startswith("/api/"):
            vary = response.headers.get("Vary", "").lower().split(",")
            if not any(value.strip() in {"accept-encoding", "*"} for value in vary):
                response.headers.add_vary_header("Accept-Encoding")
        response.headers.update(security_headers)
        return response

    @app.middleware("http")
    async def private_response(request, call_next):
        return protect_response(request, await call_next(request))

    @app.exception_handler(500)
    async def internal_error(request: Request, _error: Exception) -> Response:
        response = PlainTextResponse("Internal Server Error", status_code=500)
        return protect_response(request, response)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        validators = ",".join(request.headers.getlist("if-none-match"))
        tags = re.findall(r'(?:^|,)[ \t]*(\*|(?:W/)?"[^"]*")[ \t]*(?=,|$)', validators)
        if any(tag == "*" or tag.removeprefix("W/") == page_etag for tag in tags):
            return Response(status_code=304, headers=page_headers)
        if _accepts_gzip(request.headers):
            return Response(
                page_gzip, media_type="text/html; charset=utf-8",
                headers={**page_headers, "Content-Encoding": "gzip"},
            )
        return Response(page_bytes, media_type="text/html; charset=utf-8", headers=page_headers)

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
        if not q.strip():
            raise HTTPException(422, "Enter a search query")
        if mode == "bm25":
            return [hit.as_dict() for hit in await retriever.search(q, mode=mode, limit=limit)]
        # Query embeddings may use the configured provider. Dashboard calls never write traces.
        async with configured_embeddings(settings, None) as provider:
            hits = await retriever.search(q, mode=mode, limit=limit, provider=provider)
        return [hit.as_dict() for hit in hits]

    @api.get("/bots")
    def bots():
        return queries.bot_analytics(db, settings)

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
            pipeline=pipeline, probes=probes, now=now,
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
        probes = await probe_configured_endpoints(settings) if probe else None
        return await run_in_threadpool(collect_snapshot, False, probes)

    @api.get("/diagnostics/{check_id}")
    async def diagnostic_detail(check_id: str, probe: bool = False):
        should_probe = probe or check_id.startswith("endpoint_")
        probes = await probe_configured_endpoints(settings) if should_probe else None
        return await run_in_threadpool(collect_snapshot, False, probes, check_id)

    @api.get("/snapshot")
    async def snapshot(probe: bool = False):
        probes = await probe_configured_endpoints(settings) if probe else None
        return await run_in_threadpool(collect_snapshot, True, probes)

    app.include_router(api)
    return app
