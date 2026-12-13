"""Shared CLI for installed commands and standalone benchmark scripts."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from xclaw.evals.common import EvalMode

app = typer.Typer(help="Run isolated triage, RAG, and trajectory benchmarks.", no_args_is_help=True)

Mode = Annotated[EvalMode, typer.Option(help="Local fixtures or configured live providers.")]
Sample = Annotated[int | None, typer.Option(min=1, help="Maximum examples per track.")]
Output = Annotated[Path | None, typer.Option(dir_okay=False, help="Write Markdown to this path.")]


def _parse_as_of(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(
            f"Invalid --as-of value {value!r}. Use an ISO 8601 date or datetime."
        ) from error
    return date.replace(tzinfo=UTC) if date.tzinfo is None else date


def _run(
    track: str,
    mode: EvalMode,
    sample: int | None,
    output: Path | None,
    *,
    db_path: Path | None = None,
    questions_path: Path | None = None,
    as_of: str | None = None,
    judge: bool = False,
) -> None:
    async def evaluate() -> str:
        from xclaw.evals.rag import run_rag_eval
        from xclaw.evals.report import render_report
        from xclaw.evals.triage import run_triage_eval

        triage = await run_triage_eval(mode, sample) if track in {"triage", "all"} else None
        rag = None
        if track in {"rag", "all"}:
            rag = await run_rag_eval(
                mode,
                sample,
                db_path=db_path,
                questions_path=questions_path,
                as_of=_parse_as_of(as_of),
                judge=judge,
            )
        trajectory = None
        if track == "trajectory" or (track == "all" and mode == EvalMode.OFFLINE):
            from xclaw.evals.track_c import run_trajectory_eval

            trajectory = await run_trajectory_eval(mode, sample)
        return render_report(mode.value, triage=triage, rag=rag, trajectory=trajectory)

    try:
        report = asyncio.run(evaluate())
        if output is None:
            typer.echo(report, nl=False)
        else:
            output.write_text(report, encoding="utf-8")
            typer.echo(f"Wrote {output}")
    except ModuleNotFoundError as error:
        if error.name != "openai":
            raise
        typer.echo("Install the evaluation SDK with uv sync --extra llm.", err=True)
        raise typer.Exit(1) from error
    except (ValueError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error


@app.command()
def triage(mode: Mode = EvalMode.OFFLINE, sample: Sample = None, output: Output = None) -> None:
    """Compare the triage funnel with all-to-L2 intake."""
    _run("triage", mode, sample, output)


@app.command()
def rag(
    mode: Mode = EvalMode.OFFLINE,
    sample: Sample = None,
    output: Output = None,
    db: Annotated[
        Path | None, typer.Option(dir_okay=False, help="Read a workspace SQLite DB.")
    ] = None,
    questions: Annotated[
        Path | None, typer.Option(dir_okay=False, help="Read benchmark questions from JSONL.")
    ] = None,
    as_of: Annotated[
        str | None, typer.Option(help="Retrieval clock as an ISO 8601 date or datetime.")
    ] = None,
    judge: Annotated[
        bool, typer.Option("--judge/--no-judge", help="Score answers with a judge.")
    ] = False,
) -> None:
    """Compare the four retrieval and answer strategies."""
    _run(
        "rag", mode, sample, output, db_path=db, questions_path=questions, as_of=as_of, judge=judge
    )


@app.command()
def trajectory(mode: Mode = EvalMode.OFFLINE, sample: Sample = None, output: Output = None) -> None:
    """Evaluate agent tool use and guardrails with offline fixtures."""
    _run("trajectory", mode, sample, output)


@app.command("all")
def all_tracks(mode: Mode = EvalMode.OFFLINE, sample: Sample = None, output: Output = None) -> None:
    """Write one report for all offline tracks or the two live provider tracks."""
    _run("all", mode, sample, output)
