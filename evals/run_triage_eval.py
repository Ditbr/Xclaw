"""Run Track A directly from a Python environment with Xclaw installed."""

import typer

from xclaw.evals.cli import triage

if __name__ == "__main__":
    typer.run(triage)
