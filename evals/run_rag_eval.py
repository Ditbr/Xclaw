"""Run Track B directly from a Python environment with Xclaw installed."""

import typer

from xclaw.evals.cli import rag

if __name__ == "__main__":
    typer.run(rag)
