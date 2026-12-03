"""Rich CLI entrypoint for Xclaw."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from yaml import YAMLError

from xclaw.collectors.registry import create_default_registry, run_collection
from xclaw.config import Settings, load_sources
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault

if TYPE_CHECKING:
    from xclaw.pipeline.heartbeat import DigestResult

app = typer.Typer(
    name="xclaw",
    help="Xclaw: Proactive Intelligence & Local-First Agentic RAG Knowledge-Base Agent.",
    no_args_is_help=True,
)
console = Console()


def _load_runtime(
    sources_path: Path | None = None,
) -> tuple[Settings, Database, MarkdownVault]:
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
    sources = load_sources(settings.sources_config)
    for src in sources:
        db.upsert_source(src)

    console.print("[bold green]Initialized Xclaw[/bold green]")
    console.print(f"  Database : [cyan]{settings.db_path.resolve()}[/cyan]")
    console.print(f"  Vault    : [cyan]{settings.vault_dir.resolve()}[/cyan]")
    console.print(f"  Sources  : [bold]{len(sources)}[/bold] synced from {settings.sources_config}")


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
    sources_path: Annotated[
        Path | None,
        typer.Option("--sources", help="Path to sources.yaml configuration file."),
    ] = None,
) -> None:
    """Fetch new items concurrently from all enabled intelligence sources."""
    if no_vault and index_inbox:
        raise typer.BadParameter("--index-inbox requires vault writes", param_hint="--index-inbox")
    settings, db, vault = _load_runtime(sources_path)
    sources = load_sources(settings.sources_config)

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
            )
        )

    table = Table(title="Collection Summary")
    table.add_column("Source ID", style="cyan")
    table.add_column("Name")
    table.add_column("Fetched", justify="right")
    table.add_column("Inserted", justify="right", style="green")
    table.add_column("Duplicates", justify="right", style="yellow")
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
        table.add_row(
            st.source_id,
            st.source_name,
            str(st.fetched),
            str(st.inserted),
            str(st.skipped_duplicate),
            str(st.vault_written),
            status_str,
        )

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


@app.command()
def search(
    query: Annotated[str, typer.Argument(help="Full-text search query (SQLite FTS5 BM25).")],
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max results to return.")] = 5,
    include_inbox: Annotated[
        bool,
        typer.Option("--include-inbox", help="Include explicitly indexed raw inbox items."),
    ] = False,
) -> None:
    """Search indexed knowledge-base chunks using SQLite FTS5 BM25."""
    _, db, _ = _load_runtime()
    results = db.search_fts(query=query, limit=limit, include_inbox=include_inbox)
    if not results:
        console.print(f"[yellow]No matches found for:[/yellow] {escape(query)}")
        return

    for idx, hit in enumerate(results, start=1):
        snippet = hit["content"].replace("\n", " ")[:220]
        title = escape(hit["title"])
        doc_id = escape(hit["doc_id"])
        header = f"\n[bold cyan]{idx}. {title}[/bold cyan] ([dim]{doc_id}[/dim])"
        console.print(header)
        console.print(f"   Vault : {hit['vault_path']}", markup=False)
        console.print(f"   URL   : {hit['source_url']}", markup=False)
        console.print(f"   Match : {snippet}...", markup=False)


@contextmanager
def _pipeline_errors() -> Iterator[None]:
    try:
        from openai import APIError

        from xclaw.pipeline.heartbeat import HeartbeatInterrupted
    except ModuleNotFoundError as error:
        if error.name != "openai":
            raise
        console.print("Install pipeline dependencies with `uv sync --extra llm`.", style="yellow")
        raise typer.Exit(code=1) from error

    try:
        yield
    except (APIError, OSError, ValueError, RuntimeError, SQLiteError, YAMLError) as error:
        detail = type(error).__name__ if isinstance(error, APIError) else str(error)
        console.print(detail, style="yellow", markup=False)
        for note in getattr(error, "__notes__", ()):
            console.print(note, markup=False)
        exit_code = 128 + error.signum if isinstance(error, HeartbeatInterrupted) else 1
        raise typer.Exit(code=exit_code) from error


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
    token_budget: Annotated[int, typer.Option(min=512, help="Token budget per turn.")] = 32_000,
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
