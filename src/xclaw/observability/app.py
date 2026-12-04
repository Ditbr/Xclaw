"""Read-only HTTP views for an initialized Xclaw workspace."""

from hmac import compare_digest
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse

from xclaw.config import Settings
from xclaw.llm.embeddings import configured_embeddings
from xclaw.models import DocumentTier
from xclaw.observability import queries
from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever

Limit = Annotated[int, Query(ge=1, le=500)]


def create_dashboard_app(settings: Settings, db: Database) -> FastAPI:
    db = Database(db.db_path, read_only=True)
    retriever = HybridRetriever(db, settings)
    app = FastAPI(title="Xclaw Dashboard", docs_url=None, redoc_url=None, openapi_url=None)
    page = Path(__file__).with_name("index.html").read_text(encoding="utf-8")

    def authorize(
        authorization: Annotated[str, Header()] = "",
        token: str = "",
    ) -> None:
        expected = settings.dashboard_token.encode()
        scheme, _, bearer = authorization.partition(" ")
        if not expected:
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
        return response

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return page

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

    app.include_router(api)
    return app
