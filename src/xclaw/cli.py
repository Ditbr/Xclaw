"""Rich CLI entrypoint for Xclaw."""

from __future__ import annotations

import asyncio
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from yaml import YAMLError

from xclaw.config import Settings, has_api_key, load_effective_sources
from xclaw.evals.cli import app as eval_app
from xclaw.storage.db import Database

if TYPE_CHECKING:
    from xclaw.pipeline.heartbeat import DigestResult
    from xclaw.storage.backup import BackupSyncResult
    from xclaw.storage.vault import MarkdownVault

app = typer.Typer(
    name="xclaw",
    help="Xclaw: Proactive Intelligence & Local-First Agentic RAG Knowledge-Base Agent.",
    no_args_is_help=True,
)
app.add_typer(eval_app, name="eval")
console = Console()


@app.command()
def proxy_runtime(
    check_only: Annotated[
        bool, typer.Option(help="Validate local sources and generated config."),
    ] = False,
) -> None:
    """Run the managed sing-box proxy pools independently of the dashboard."""
    from xclaw.proxy_runtime import ProxyPoolRuntimeManager, ProxyRuntimeError

    manager = ProxyPoolRuntimeManager(Settings())

    async def run() -> None:
        if check_only:
            await manager.check()
            console.print("Proxy runtime configuration is valid.")
            return
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, stopped.set)
        try:
            if not await manager.start():
                status = manager.status()
                raise ProxyRuntimeError(status["last_error"] or "Proxy runtime is disabled")
            console.print("Proxy runtime started.")
            await stopped.wait()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            await manager.stop()

    try:
        asyncio.run(run())
    except ProxyRuntimeError as error:
        console.print(str(error), markup=False, highlight=False, style="red")
        raise typer.Exit(code=1) from None
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None


def configured_embeddings(settings: Settings, db: Database | None):
    from xclaw.llm.embeddings import configured_embeddings as configure

    return configure(settings, db)


@app.command()
def dashboard(
    host: Annotated[str, typer.Option(help="Bind address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8000,
) -> None:
    """Serve the read-only workspace dashboard."""
    if not host.strip():
        raise typer.BadParameter("Enter a bind address.", param_hint="--host")
    try:
        import uvicorn

        from xclaw.observability.app import create_dashboard_app
    except ModuleNotFoundError as error:
        if error.name not in {"fastapi", "uvicorn"}:
            raise
        console.print("[red]Install the dashboard dependencies with uv sync --extra web.[/red]")
        raise typer.Exit(1) from error

    with _pipeline_errors():
        import logging

        settings = Settings()
        db = Database(settings.db_path)
        if not db.db_path.exists():
            db.init_schema()
        if not settings.dashboard_token and host.lower() not in {"127.0.0.1", "localhost"}:
            console.print(
                "[yellow]Warning: dashboard is binding outside localhost without "
                "XCLAW_DASHBOARD_TOKEN.[/yellow]"
            )
        obs_logger = logging.getLogger("xclaw.observability")
        if not obs_logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s - %(message)s"))
            obs_logger.addHandler(handler)
        obs_logger.setLevel(logging.INFO)
        obs_logger.propagate = False
        uvicorn.run(create_dashboard_app(settings, db), host=host, port=port, access_log=False)


def _load_runtime(
    sources_path: Path | None = None,
) -> tuple[Settings, Database, MarkdownVault]:
    from xclaw.storage.vault import MarkdownVault

    settings = Settings()
    if sources_path is not None:
        settings.sources_config = sources_path
    settings.ensure_directories()
    db = Database(settings.db_path)
    db.init_schema()
    vault = MarkdownVault(settings.vault_dir)
    return settings, db, vault


@app.command()
def init(
    sources_path: Annotated[
        Path | None,
        typer.Option("--sources", help="Path to sources.yaml configuration file."),
    ] = None,
) -> None:
    """Initialize SQLite schema, vault folders, and sync configured intelligence sources."""
    settings, db, _ = _load_runtime(sources_path)
    sources = load_effective_sources(settings.sources_config, db)
    for src in sources:
        db.upsert_source(src)

    console.print("[bold green]Initialized Xclaw[/bold green]")
    console.print(f"  Database : [cyan]{settings.db_path.resolve()}[/cyan]")
    console.print(f"  Vault    : [cyan]{settings.vault_dir.resolve()}[/cyan]")
    console.print(f"  Sources  : [bold]{len(sources)}[/bold] synced from YAML and SQLite")


@app.command()
def backup(
    output_dir: Annotated[
        Path | None, typer.Option(help="Archive directory (default: data directory / backups).")
    ] = None,
    keep: Annotated[int, typer.Option(min=1, help="Number of backups to retain.")] = 7,
    prune: Annotated[
        bool,
        typer.Option(
            "--prune/--no-prune", help="Prune expired checkpoints and traces before snapshotting."
        ),
    ] = True,
    sync_offsite: Annotated[
        bool,
        typer.Option(
            "--sync-offsite", help="Push the new archive to the configured backup Git branch."
        ),
    ] = False,
) -> None:
    """Back up the live SQLite database and Markdown vault."""
    from xclaw.storage.backup import create_workspace_backup, sync_backup_git

    checkpoints_deleted = traces_deleted = 0
    with _pipeline_errors():
        settings = Settings()
        if prune and settings.db_path.is_file():
            deleted = Database(settings.db_path).prune_telemetry(
                checkpoint_retention_days=settings.checkpoint_retention_days,
                trace_retention_days=settings.trace_retention_days,
            )
            checkpoints_deleted = deleted["checkpoints_deleted"]
            traces_deleted = deleted["traces_deleted"]
        result = create_workspace_backup(
            settings.db_path,
            settings.vault_dir,
            output_dir if output_dir is not None else settings.data_dir / "backups",
            keep=keep,
        )
    console.print(f"Archive: {result.archive_path.resolve()}", markup=False, soft_wrap=True)
    console.print(f"Database size: {result.db_size_bytes:,} bytes")
    console.print(f"Vault files: {result.vault_files}")
    console.print(f"Pruned archives: {len(result.pruned)}")
    if checkpoints_deleted or traces_deleted:
        console.print(
            f"Pruned telemetry: {checkpoints_deleted} checkpoints, {traces_deleted} traces"
        )
    if sync_offsite:
        with _pipeline_errors():
            synced = sync_backup_git(
                result.archive_path.parent,
                remote_url=settings.backup_git_remote,
                branch=settings.backup_git_branch,
                passphrase=settings.backup_passphrase,
                archive_path=result.archive_path,
            )
        _print_backup_sync(synced)


def _print_backup_sync(result: BackupSyncResult) -> None:
    encryption = "encrypted" if result.encrypted else "unencrypted"
    console.print(
        f"Payload: {result.payload_name} ({result.payload_size_bytes:,} bytes, {encryption})"
    )
    console.print(f"Commit: {result.commit_sha}")
    label = "Dry run for branch" if result.dry_run else "Synced branch"
    console.print(f"{label}: {result.branch}", markup=False, soft_wrap=True)


@app.command()
def sync_backup(
    backup_dir: Annotated[
        Path | None, typer.Option(help="Backup directory (default: data directory / backups).")
    ] = None,
    archive: Annotated[Path | None, typer.Option(help="Archive to sync (default: newest).")] = None,
    remote: Annotated[str | None, typer.Option(help="Override the configured Git remote.")] = None,
    branch: Annotated[str | None, typer.Option(help="Override the configured Git branch.")] = None,
    allow_unencrypted: Annotated[bool, typer.Option("--allow-unencrypted")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Prepare a snapshot without pushing.")
    ] = False,
) -> None:
    """Sync a workspace archive to a dedicated Git branch."""
    from xclaw.storage.backup import sync_backup_git

    with _pipeline_errors():
        settings = Settings()
        result = sync_backup_git(
            backup_dir if backup_dir is not None else settings.data_dir / "backups",
            remote_url=remote if remote is not None else settings.backup_git_remote,
            branch=branch if branch is not None else settings.backup_git_branch,
            passphrase=settings.backup_passphrase,
            archive_path=archive,
            allow_unencrypted=allow_unencrypted,
            dry_run=dry_run,
        )
    console.print(f"Archive: {result.archive_path.resolve()}", markup=False, soft_wrap=True)
    _print_backup_sync(result)


@app.command()
def decrypt_backup(
    source: Path,
    output: Annotated[Path, typer.Option("--output", "-o", help="Destination .tar.gz path.")],
    manifest: Annotated[
        Path | None, typer.Option(help="Verify checksums from this manifest."),
    ] = None,
    iterations: Annotated[
        int | None, typer.Option(min=10_000, max=2_147_483_647, help="Override PBKDF2 iterations."),
    ] = None,
) -> None:
    """Decrypt an off-site backup archive."""
    from xclaw.storage.backup import decrypt_backup_archive

    with _pipeline_errors():
        settings = Settings()
        if not settings.backup_passphrase.strip():
            raise ValueError("Configure XCLAW_BACKUP_PASSPHRASE in .env to decrypt backups.")
        sha256 = decrypt_backup_archive(
            source, output, settings.backup_passphrase,
            manifest_path=manifest, iterations=iterations,
        )
    console.print(f"Archive: {output.resolve()}", markup=False, soft_wrap=True)
    console.print(f"SHA-256: {sha256}")


@app.command()
def collect(
    source_id: Annotated[
        str | None,
        typer.Option("--source", "-s", help="Collect only a specific source ID."),
    ] = None,
    no_vault: Annotated[
        bool,
        typer.Option("--no-vault", help="Skip writing Markdown notes to vault/inbox."),
    ] = False,
    index_inbox: Annotated[
        bool,
        typer.Option("--index-inbox", help="Index raw inbox items for debugging."),
    ] = False,
    max_age_days: Annotated[
        int | None,
        typer.Option("--max-age-days", min=0, help="Limit publication age in days (0 disables)."),
    ] = None,
    sources_path: Annotated[
        Path | None,
        typer.Option("--sources", help="Path to sources.yaml configuration file."),
    ] = None,
) -> None:
    """Fetch new items concurrently from all enabled intelligence sources."""
    from xclaw.collectors.registry import create_default_registry, run_collection

    if no_vault and index_inbox:
        raise typer.BadParameter("--index-inbox requires vault writes", param_hint="--index-inbox")
    settings, db, vault = _load_runtime(sources_path)
    sources = load_effective_sources(settings.sources_config, db)

    if source_id:
        sources = [s for s in sources if s.id == source_id]
        if not sources:
            console.print(f"[red]Source ID not found:[/red] {source_id}")
            raise typer.Exit(code=1)

    registry = create_default_registry(settings)
    with console.status("[bold cyan]Collecting intelligence sources...[/bold cyan]"):
        stats_list = asyncio.run(
            run_collection(
                sources=sources,
                db=db,
                vault=vault,
                registry=registry,
                timeout_seconds=settings.http_timeout_seconds,
                max_concurrency=settings.max_concurrent_collectors,
                write_vault=not no_vault,
                index_inbox=index_inbox,
                max_age_days=(
                    settings.collect_max_age_days if max_age_days is None else max_age_days
                ),
                settings=settings,
            )
        )

    show_stale = any(st.skipped_stale > 0 for st in stats_list)
    table = Table(title="Collection Summary")
    table.add_column("Source ID", style="cyan")
    table.add_column("Name")
    table.add_column("Fetched", justify="right")
    table.add_column("Inserted", justify="right", style="green")
    table.add_column("Duplicates", justify="right", style="yellow")
    if show_stale:
        table.add_column("Stale", justify="right", style="yellow")
    table.add_column("Vault", justify="right")
    table.add_column("Status")

    for st in stats_list:
        if st.error:
            status_str = f"[red]{escape(st.error)}[/red]"
        elif st.repo_errors:
            status_str = "[yellow]Partial success[/yellow]"
        else:
            status_str = "[green]OK[/green]"
        if st.repo_errors:
            details = "\n".join(f"{repo}: {error}" for repo, error in st.repo_errors.items())
            status_str += f"\n{escape(details)}"
        row = [
            st.source_id,
            st.source_name,
            str(st.fetched),
            str(st.inserted),
            str(st.skipped_duplicate),
        ]
        if show_stale:
            row.append(str(st.skipped_stale))
        table.add_row(*row, str(st.vault_written), status_str)

    console.print(table)


@app.command()
def status() -> None:
    """Show database, vault, and per-source ingestion statistics."""
    settings, db, _ = _load_runtime()
    stats = db.get_stats()

    console.print(f"[bold]Xclaw Status[/bold] ({settings.db_path.resolve()})")
    console.print(
        f"  Sources: [bold]{stats['sources_count']}[/bold] | "
        f"Raw Items: [bold]{stats['raw_items_count']}[/bold] | "
        f"Documents: [bold]{stats['documents_count']}[/bold] | "
        f"FTS Chunks: [bold]{stats['chunks_count']}[/bold] | "
        f"Runs: [bold]{stats['pipeline_runs_count']}[/bold]"
    )

    if stats["by_source"]:
        table = Table(title="Configured Sources")
        table.add_column("ID", style="cyan")
        table.add_column("Type")
        table.add_column("Items", justify="right")
        table.add_column("Last Fetched (UTC)")
        for row in stats["by_source"]:
            table.add_row(
                row["id"],
                row["type"],
                str(row["item_count"]),
                row["last_fetched_at"] or "-",
            )
        console.print(table)


@app.command()
def recent(
    limit: Annotated[int, typer.Option("--limit", "-n", help="Number of items to show.")] = 10,
) -> None:
    """List recently collected raw items."""
    _, db, _ = _load_runtime()
    items = db.list_recent_items(limit=limit)
    if not items:
        console.print("[yellow]No items collected yet. Run `xclaw collect` first.[/yellow]")
        return

    table = Table(title=f"Recent {len(items)} Items")
    table.add_column("Source", style="cyan")
    table.add_column("Title")
    table.add_column("Published")
    table.add_column("Status", style="green")
    for row in items:
        pub = (row["published_at"] or row["fetched_at"] or "")[:10]
        table.add_row(row["source_id"], row["title"][:72], pub, row["status"])
    console.print(table)


class SearchMode(StrEnum):
    HYBRID = "hybrid"
    BM25 = "bm25"
    VECTOR = "vector"


@app.command()
def search(
    query: Annotated[str, typer.Argument(help="Search query for the local knowledge base.")],
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, help="Max results.")] = 5,
    include_inbox: Annotated[
        bool,
        typer.Option("--include-inbox", help="Include explicitly indexed raw inbox items."),
    ] = False,
    mode: Annotated[SearchMode, typer.Option(help="Retrieval mode.")] = SearchMode.HYBRID,
) -> None:
    """Search indexed chunks with BM25, vector recall, or both."""
    from xclaw.storage.retrieval import HybridRetriever

    if not query.strip():
        raise typer.BadParameter("Enter a search query.", param_hint="query")

    async def retrieve():
        async with configured_embeddings(settings, db) as provider:
            return await retriever.search(
                query,
                mode=mode.value,
                limit=limit,
                include_inbox=include_inbox,
                distinct_documents=False,
                provider=provider,
                run_id=f"search-{uuid4().hex[:12]}",
            )

    with _pipeline_errors():
        settings, db, _ = _load_runtime()
        retriever = HybridRetriever(db, settings)
        if mode is SearchMode.BM25:
            results = asyncio.run(
                retriever.search(
                    query,
                    mode="bm25",
                    limit=limit,
                    include_inbox=include_inbox,
                    distinct_documents=False,
                )
            )
        else:
            results = asyncio.run(retrieve())

    if not results:
        console.print(f"[yellow]No matches found for:[/yellow] {escape(query)}")
        return

    for idx, hit in enumerate(results, start=1):
        snippet = hit.content.replace("\n", " ")[:220]
        console.print(
            f"\n[bold cyan]{idx}. {escape(hit.title)}[/bold cyan] ([dim]{escape(hit.doc_id)}[/dim])"
        )
        console.print(f"   Vault : {hit.vault_path}", markup=False)
        console.print(f"   URL   : {hit.source_url}", markup=False)
        console.print(f"   Match : {snippet}...", markup=False)


@app.command()
def index_vectors(
    include_inbox: Annotated[
        bool, typer.Option("--include-inbox", help="Include explicitly indexed inbox chunks.")
    ] = False,
) -> None:
    """Backfill missing float32 chunk embeddings for the configured model."""
    from xclaw.storage.retrieval import index_document_chunks

    async def index() -> int:
        async with configured_embeddings(settings, db) as provider:
            if provider is None:
                raise ValueError("Configure XCLAW_EMBED_API_KEY in .env to index vectors.")
            return await index_document_chunks(
                db,
                provider,
                settings.embed_model,
                run_id=f"index-{uuid4().hex[:12]}",
                include_inbox=include_inbox,
            )

    with _pipeline_errors():
        settings, db, _ = _load_runtime()
        count = asyncio.run(index())
    console.print(f"Indexed {count} chunk vectors ({settings.embed_model}).", markup=False)


@app.command()
def ask(
    question: Annotated[str, typer.Argument(help="Question about the local knowledge base.")],
    mode: Annotated[SearchMode, typer.Option(help="Retrieval mode.")] = SearchMode.HYBRID,
    max_hops: Annotated[int, typer.Option(min=1, help="Maximum retrieval hops.")] = 2,
    include_inbox: Annotated[
        bool, typer.Option("--include-inbox", help="Include explicitly indexed inbox chunks.")
    ] = False,
) -> None:
    """Answer a question with multi-hop retrieval and verified inline citations."""
    from xclaw.storage.retrieval import EMBEDDING_REQUIRED

    if not question.strip():
        raise typer.BadParameter("Enter a question.", param_hint="question")

    async def answer():
        from contextlib import AsyncExitStack

        from xclaw.agent.rag import AgenticRAG
        from xclaw.llm.router import ModelRouter

        async with AsyncExitStack() as stack:
            provider = None
            if mode is not SearchMode.BM25:
                provider = await stack.enter_async_context(configured_embeddings(settings, db))
            router = await stack.enter_async_context(ModelRouter(settings, db))
            return await AgenticRAG(db, router, settings).answer(
                question,
                mode=mode.value,
                max_hops=max_hops,
                include_inbox=include_inbox,
                provider=provider,
            )

    with _pipeline_errors():
        settings, db, _ = _load_runtime()
        if mode is SearchMode.VECTOR and not has_api_key(settings.embed_api_key):
            raise ValueError(EMBEDDING_REQUIRED)
        if not (has_api_key(settings.l1_api_key) or has_api_key(settings.l2_api_key)):
            raise ValueError("Configure XCLAW_L1_API_KEY or XCLAW_L2_API_KEY in .env for RAG.")
        result = asyncio.run(answer())

    console.print(result.answer, markup=False, highlight=False)
    verified = ", ".join(result.cited_doc_ids) or "none"
    precision = "N/A" if result.citation_precision is None else f"{result.citation_precision:.0%}"
    console.print(f"Verified citations: {verified} (precision {precision})", markup=False)
    if result.citation_warning:
        console.print(result.citation_warning, style="yellow", markup=False)
    if result.sources:
        console.print("Sources", style="bold")
        for source in result.sources:
            location = source["source_url"] or source["vault_path"]
            console.print(f"  {source['doc_id']} · {source['title']} · {location}", markup=False)


@app.command()
def ingest(target: str) -> None:
    """Archive a public URL or local PDF, Office, text, Markdown, or CSV file."""
    with _pipeline_errors():
        from xclaw.llm.router import ModelRouter
        from xclaw.pipeline.ingest import (
            _MAX_PDF_BYTES,
            _MAX_TEXT_ATTACHMENT_BYTES,
            ingest_file_bytes,
            ingest_url,
        )
        from xclaw.pipeline.office import MAX_OFFICE_BYTES

        settings, db, vault = _load_runtime()

        async def archive() -> None:
            async with (
                ModelRouter(settings, db) as router,
                configured_embeddings(settings, db) as provider,
            ):
                options = dict(
                    db=db, settings=settings, router=router, vault=vault, embed_provider=provider,
                )
                path = Path(target)
                if not target.lower().startswith(("http://", "https://")) and path.is_file():
                    limit = max(_MAX_PDF_BYTES, _MAX_TEXT_ATTACHMENT_BYTES, MAX_OFFICE_BYTES)
                    with path.open("rb") as file:
                        data = file.read(limit + 1)
                    result = await ingest_file_bytes(data, path.name, **options)
                else:
                    result = await ingest_url(target, **options)
            label = "Already archived" if result.already_exists else "Archived"
            console.print(f"{label} [{result.doc.doc_id}] {result.doc.title}", markup=False)
            console.print(f"Vault: {vault.vault_dir / result.doc.vault_path}", markup=False)
            console.print(f"New vectors: {result.indexed_vectors}")

        asyncio.run(archive())


@app.command()
def serve(
    with_heartbeat: Annotated[
        bool, typer.Option("--with-heartbeat", help="Run scheduled collection and digest pushes.")
    ] = False,
    interval: Annotated[
        int | None, typer.Option(min=1, metavar="MINUTES", help="Minutes between heartbeat runs.")
    ] = None,
) -> None:
    """Run the Feishu bot via a WebSocket long connection."""
    if interval is not None and not with_heartbeat:
        raise typer.BadParameter("--interval requires --with-heartbeat.", param_hint="--interval")
    with _pipeline_errors():
        from xclaw.channels.feishu import run_feishu_server

        settings, db, vault = _load_runtime()
        run_feishu_server(
            settings, db, vault, with_heartbeat=with_heartbeat, interval_minutes=interval
        )


@app.command()
def serve_qq(
    with_heartbeat: Annotated[
        bool, typer.Option("--with-heartbeat", help="Run scheduled collection and digest pushes.")
    ] = False,
    interval: Annotated[
        int | None, typer.Option(min=1, metavar="MINUTES", help="Minutes between heartbeat runs.")
    ] = None,
) -> None:
    """Run the QQ Official Bot via the WebSocket Gateway."""
    if interval is not None and not with_heartbeat:
        raise typer.BadParameter("--interval requires --with-heartbeat.", param_hint="--interval")
    with _pipeline_errors():
        from xclaw.channels.qq import run_qq_bot

        settings, db, vault = _load_runtime()
        run_qq_bot(settings, db, vault, with_heartbeat=with_heartbeat, interval_minutes=interval)


@app.command()
def serve_onebot(
    with_heartbeat: Annotated[
        bool, typer.Option("--with-heartbeat", help="Run scheduled collection and digest pushes.")
    ] = False,
    interval: Annotated[
        int | None, typer.Option(min=1, metavar="MINUTES", help="Minutes between heartbeat runs.")
    ] = None,
) -> None:
    """Run personal QQ via a OneBot v11 forward WebSocket."""
    if interval is not None and not with_heartbeat:
        raise typer.BadParameter("--interval requires --with-heartbeat.", param_hint="--interval")
    with _pipeline_errors():
        from xclaw.channels.onebot import run_onebot_bot

        settings, db, vault = _load_runtime()
        run_onebot_bot(
            settings, db, vault, with_heartbeat=with_heartbeat, interval_minutes=interval,
        )


@app.command()
def serve_all(
    channels: Annotated[
        str | None,
        typer.Option(
            "--channels",
            help="Comma-separated channels (feishu,qq,onebot) or omit to auto-detect.",
        ),
    ] = None,
    with_heartbeat: Annotated[
        bool, typer.Option("--with-heartbeat", help="Run scheduled collection and digest pushes.")
    ] = False,
    interval: Annotated[
        int | None, typer.Option(min=1, metavar="MINUTES", help="Minutes between heartbeat runs.")
    ] = None,
) -> None:
    """Run configured bot channels together in a single process."""
    if interval is not None and not with_heartbeat:
        raise typer.BadParameter("--interval requires --with-heartbeat.", param_hint="--interval")
    with _pipeline_errors():
        from xclaw.channels.runner import resolve_channels, run_all_bots

        settings, db, vault = _load_runtime()
        active = resolve_channels(settings, channels)
        run_all_bots(
            settings, db, vault, channels=active, with_heartbeat=with_heartbeat,
            interval_minutes=interval,
        )


@contextmanager
def _pipeline_errors() -> Iterator[None]:
    try:
        yield
    except ModuleNotFoundError as error:
        extras = {"openai": "llm", "lark_oapi": "feishu", "websockets": "qq"}
        extra = extras.get(error.name)
        if extra is None:
            raise
        console.print(f"Install dependencies with `uv sync --extra {extra}`.", style="yellow")
        raise typer.Exit(code=1) from error
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None
    except Exception as error:
        # A provider command may have loaded OpenAI while executing. Avoid importing it
        # just to handle errors in commands that do not use the SDK.
        api_error = getattr(sys.modules.get("openai"), "APIError", ())
        if not isinstance(error, (OSError, ValueError, RuntimeError, SQLiteError, YAMLError,
                                  api_error)):
            raise
        detail = type(error).__name__ if isinstance(error, api_error) else str(error)
        console.print(detail, style="yellow", markup=False)
        for note in getattr(error, "__notes__", ()):
            console.print(note, markup=False)
        raise typer.Exit(code=128 + error.signum if hasattr(error, "signum") else 1) from error


def _print_digest_result(result: DigestResult, vault: MarkdownVault) -> None:
    console.print(f"Run ID: {result.run_id}")
    if result.digest is None:
        console.print("No new notes to publish.")
    else:
        console.print(f"Digest: {vault.vault_dir / result.digest.vault_path}", markup=False)
    console.print(
        f"{result.stats.synthesized} notes, {result.stats.filtered} filtered, "
        f"{result.stats.failed} failed L1. "
        f"Usage: {result.stats.prompt_tokens} input / "
        f"{result.stats.completion_tokens} output tokens."
    )


@app.command()
def digest(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Preview L0 and L1 on a database copy.")
    ] = False,
    limit: Annotated[int | None, typer.Option(min=1, help="Maximum new items to process.")] = None,
) -> None:
    """Generate a digest from collected items, or preview L0 and L1."""
    with _pipeline_errors():
        from xclaw.pipeline.digest import run_digest
        from xclaw.pipeline.preview import preview_funnel

        if dry_run:
            with console.status("Running L0 and L1 preview..."):
                result = asyncio.run(preview_funnel(Settings(), limit=limit))
        else:
            settings, db, vault = _load_runtime()
            with console.status("Running intelligence funnel..."):
                completed = asyncio.run(run_digest(db, vault, settings, limit=limit))
            _print_digest_result(completed, vault)
            return

    semantic = str(result.dedup.semantic_dedup).lower()
    console.print(
        f"L0: {result.inputs} raw items, {result.dedup.created} new clusters, "
        f"{result.dedup.merged} merges (semantic_dedup={semantic})"
    )
    picked = set(result.triage.selected_cluster_ids)
    table = Table(title="L1 triage preview")
    for column in ("Cluster", "Title", "Relevance", "Novelty", "Score", "Result", "Reason"):
        table.add_column(column)
    for item in result.triage.items:
        disposition = item["status"]
        if item["cluster_id"] in picked:
            disposition = "selected"
        elif disposition == "new":
            disposition = "deferred"
        table.add_row(
            str(item["cluster_id"]),
            escape(item["title"]),
            str(item["l1_relevance"]) if item["l1_relevance"] is not None else "-",
            str(item["l1_novelty"]) if item["l1_novelty"] is not None else "-",
            f"{item['l1_score']:.1f}" if item["l1_score"] is not None else "-",
            disposition,
            escape(item["l1_reason"] or ""),
        )
    if result.triage.items:
        console.print(table)
    console.print(
        f"L1: {len(picked)} selected. "
        f"Preview usage: {result.prompt_tokens} input / {result.completion_tokens} output tokens."
    )


@app.command()
def weekly(
    days: Annotated[int, typer.Option("--days", min=1, max=90, help="Note lookback in days.")] = 7,
    push_feishu: Annotated[
        bool, typer.Option("--push-feishu", help="Send the report to the bound Feishu chat.")
    ] = False,
) -> None:
    """Synthesize recent knowledge notes into a weekly trend report."""
    with _pipeline_errors():
        from xclaw.pipeline.weekly import run_weekly_synthesis

        settings, db, vault = _load_runtime()
        result = asyncio.run(run_weekly_synthesis(db, vault, settings, days=days))
        if result.digest is None:
            console.print(f"No knowledge notes found in the past {days} days.")
            return
        console.print(f"Weekly: {vault.vault_dir / result.digest.vault_path}", markup=False)
        console.print(f"{result.note_count} notes, {result.indexed_vectors} new chunk vectors.")
        if push_feishu:
            from xclaw.channels.feishu import FeishuBotService, LarkAPIMessenger

            app_id = settings.feishu_app_id.strip()
            app_secret = settings.feishu_app_secret.strip()
            if not app_id or not app_secret:
                raise ValueError("Configure XCLAW_FEISHU_APP_ID and XCLAW_FEISHU_APP_SECRET.")
            messenger = LarkAPIMessenger(app_id, app_secret, timeout=settings.http_timeout_seconds)
            if not FeishuBotService(db, settings, messenger, vault=vault).push_weekly(result):
                raise ValueError(
                    "Bind a Feishu chat with /bind or set XCLAW_FEISHU_DEFAULT_CHAT_ID."
                )
            console.print("Weekly report sent to Feishu.")


@app.command()
def sync_vault(
    remote: Annotated[str | None, typer.Option("--remote", help="Vault Git remote URL.")] = None,
    branch: Annotated[str | None, typer.Option("--branch", help="Vault Git branch.")] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Count vault changes without committing or pushing.")
    ] = False,
) -> None:
    """Commit the vault in its own Git repository and synchronize with its remote."""
    with _pipeline_errors():
        from xclaw.storage.vault_sync import sync_vault_git

        settings = Settings()
        result = sync_vault_git(
            settings.vault_dir,
            remote_url=settings.vault_git_remote if remote is None else remote,
            branch=settings.vault_git_branch if branch is None else branch,
            dry_run=dry_run,
        )
        if result.dry_run:
            console.print(f"Dry run: {result.changed_files} changed file(s).")
        elif result.committed:
            console.print(f"Committed {result.changed_files} file(s) at {result.commit_sha}.")
        else:
            console.print("No new vault changes to commit.")
        if result.pushed:
            console.print(f"Synced {result.branch} with {result.remote}.", markup=False)


@app.command()
def run_heartbeat(
    loop: Annotated[bool, typer.Option("--loop", help="Repeat on an interval.")] = False,
    interval: Annotated[
        int | None, typer.Option(min=1, metavar="MINUTES", help="Minutes between loop runs.")
    ] = None,
    limit: Annotated[int | None, typer.Option(min=1, help="Maximum new items to process.")] = None,
) -> None:
    """Collect intelligence and run the checkpointed funnel."""
    with _pipeline_errors():
        from xclaw.pipeline.heartbeat import Heartbeat

        settings, db, vault = _load_runtime()
        heartbeat = Heartbeat(db, vault, settings)
        if loop:
            asyncio.run(
                heartbeat.run_forever(
                    interval_minutes=interval,
                    limit=limit,
                    on_result=lambda result: _print_digest_result(result, vault),
                )
            )
        else:
            with console.status("Running heartbeat..."):
                result = asyncio.run(heartbeat.run_once(limit=limit))
            _print_digest_result(result, vault)


@app.command()
def resume(
    run_id: Annotated[str | None, typer.Argument(help="Run ID to resume.")] = None,
    latest: Annotated[bool, typer.Option("--latest", help="Resume the latest unfinished run.")] = (
        False
    ),
) -> None:
    """Resume a failed or interrupted heartbeat or digest."""
    if latest and run_id is not None:
        raise typer.BadParameter("Choose a run ID or --latest.", param_hint="--latest")
    with _pipeline_errors():
        from xclaw.pipeline.heartbeat import Heartbeat

        settings, db, vault = _load_runtime()
        with console.status("Resuming intelligence funnel..."):
            result = asyncio.run(Heartbeat(db, vault, settings).resume(run_id))
        _print_digest_result(result, vault)


@app.command()
def chat(
    ask: Annotated[str | None, typer.Option("--ask", "-q", help="Ask once and exit.")] = None,
    tier: Annotated[str | None, typer.Option(help="Model tier: fast or strong.")] = None,
    max_steps: Annotated[int, typer.Option(min=1, max=30, help="Model calls per turn.")] = 6,
    token_budget: Annotated[int, typer.Option(min=512, help="Token budget per turn.")] = 64_000,
    mcp_config: Annotated[
        Path | None, typer.Option(help="YAML or JSON config for trusted MCP stdio servers.")
    ] = None,
) -> None:
    """Chat with the local knowledge base and watch tools run."""
    if tier is not None and tier not in {"fast", "strong"}:
        raise typer.BadParameter("Choose fast or strong", param_hint="--tier")
    if ask is not None and not ask.strip():
        raise typer.BadParameter("Enter a question.", param_hint="--ask")

    try:
        from xclaw.agent.chat import run_chat
    except ModuleNotFoundError as error:
        if error.name not in {"openai", "mcp"}:
            raise
        console.print("Install chat dependencies with `uv sync --extra llm`.", style="yellow")
        raise typer.Exit(code=1) from error

    settings, db, _ = _load_runtime()
    missing_keys = {"", "your_api_key_here"}
    selected = tier or ("strong" if settings.l2_api_key.strip() not in missing_keys else "fast")
    api_key = settings.l2_api_key if selected == "strong" else settings.l1_api_key
    if api_key.strip() in missing_keys:
        setting = "XCLAW_L2_API_KEY" if selected == "strong" else "XCLAW_L1_API_KEY"
        console.print(f"Configure {setting} in .env to use the {selected} tier.", style="yellow")
        raise typer.Exit(code=1)

    try:
        exit_code = asyncio.run(
            run_chat(
                settings,
                db,
                console,
                ask=ask,
                tier=selected,
                max_steps=max_steps,
                token_budget=token_budget,
                mcp_config=mcp_config or settings.mcp_config,
            )
        )
    except KeyboardInterrupt:
        console.print()
        raise typer.Exit(code=130) from None
    if exit_code:
        raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()
