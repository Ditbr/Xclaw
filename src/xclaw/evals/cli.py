"""Shared CLI for installed commands and standalone benchmark scripts."""

import asyncio
from pathlib import Path
from typing import Annotated

import typer

from xclaw.evals.common import EvalMode

app = typer.Typer(help="Run isolated triage, RAG, and trajectory benchmarks.", no_args_is_help=True)

Mode = Annotated[EvalMode, typer.Option(help="Local fixtures or configured live providers.")]
Sample = Annotated[int | None, typer.Option(min=1, help="Maximum examples per track.")]
Output = Annotated[Path | None, typer.Option(dir_okay=False, help="Write Markdown to this path.")]


def _run(track: str, mode: EvalMode, sample: int | None, output: Path | None) -> None:
    async def evaluate() -> str:
        from xclaw.evals.rag import run_rag_eval
        from xclaw.evals.report import render_report
        from xclaw.evals.triage import run_triage_eval

        triage = await run_triage_eval(mode, sample) if track in {"triage", "all"} else None
        rag = await run_rag_eval(mode, sample) if track in {"rag", "all"} else None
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
def rag(mode: Mode = EvalMode.OFFLINE, sample: Sample = None, output: Output = None) -> None:
    """Compare the four retrieval and answer strategies."""
    _run("rag", mode, sample, output)


@app.command()
def trajectory(mode: Mode = EvalMode.OFFLINE, sample: Sample = None, output: Output = None) -> None:
    """Evaluate agent tool use and guardrails with offline fixtures."""
    _run("trajectory", mode, sample, output)


@app.command("all")
def all_tracks(mode: Mode = EvalMode.OFFLINE, sample: Sample = None, output: Output = None) -> None:
    """Write one report for all offline tracks or the two live provider tracks."""
    _run("all", mode, sample, output)
