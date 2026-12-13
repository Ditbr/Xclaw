"""Test session configuration for deterministic CLI output across local and CI environments."""

import os

# Disable ANSI styling before Typer/Rich are imported so CLI assertions stay deterministic
# under GitHub Actions and color-enabled terminals.
os.environ["NO_COLOR"] = "1"
os.environ.pop("FORCE_COLOR", None)
os.environ.pop("CLICOLOR_FORCE", None)
os.environ["TERM"] = "dumb"
