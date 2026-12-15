"""HTTP views and opt-in remediation for an initialized Xclaw workspace."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from hmac import compare_digest
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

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
    action_capability,
    list_actions,
)
from xclaw.observability.alerts import build_diagnostic_alert_tracker, run_diagnostic_alert_loop
from xclaw.observability.diagnostics import (
    build_diagnostic_detail,
    evaluate_diagnostics,
    probe_configured_endpoints,
)
from xclaw.observability.hardware import HardwareMonitor
from xclaw.observability.runtime import utc_now
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever

Limit = Annotated[int, Query(ge=1, le=500)]
logger = logging.getLogger(__name__)


def create_dashboard_app(
    settings: Settings, db: Database, *, start_alert_monitor: bool = True,
) -> FastAPI:
    db = Database(db.db_path, read_only=True)
    retriever = HybridRetriever(db, settings)
    hardware_monitor = HardwareMonitor()
    runner = DashboardActionRunner(settings)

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
                await runner.aclose()

    app = FastAPI(
        title="Xclaw Dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
    )
    page = Path(__file__).with_name("index.html").read_text(encoding="utf-8")

    def authorize(
        authorization: Annotated[str, Header()] = "",
        token: str = "",
    ) -> None:
        expected = settings.dashboard_token.encode()
        scheme, _, bearer = authorization.partition(" ")
        if not settings.dashboard_token.strip():
            return
        candidates = (bearer if scheme.lower() == "bearer" else "", token)
        if not any(compare_digest(expected, candidate.encode()) for candidate in candidates):
            raise HTTPException(401, "Dashboard token required", {"WWW-Authenticate": "Bearer"})

    api = APIRouter(prefix="/api", dependencies=[Depends(authorize)])

    @app.middleware("http")
    async def private_response(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; font-src 'none'; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return page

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

    @app.post("/api/actions/{action_id}")
    async def perform_action(
        action_id: str, request: Request, response: Response,
        authorization: Annotated[str, Header()] = "",
    ):
        if settings.dashboard_token.strip():
            scheme, _, bearer = authorization.partition(" ")
            if (
                "token" in request.query_params or scheme.lower() != "bearer"
                or not compare_digest(settings.dashboard_token.encode(), bearer.encode())
            ):
                raise HTTPException(401, "Dashboard Bearer header required",
                                    {"WWW-Authenticate": "Bearer"})
        available, reason = action_capability(settings)
        if not available:
            raise HTTPException(403, reason)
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
    def jobs(limit: Limit = 100):
        return queries.watch_jobs(db, limit=limit)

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
