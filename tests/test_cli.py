"""Smoke tests for the Xclaw CLI commands."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from xclaw.cli import app

runner = CliRunner()


def test_cli_init_and_status(tmp_path: Path, monkeypatch) -> None:
    sources_yaml = tmp_path / "sources.yaml"
    sources_yaml.write_text(
        "sources:\n"
        "  - id: rss-demo\n"
        "    name: Demo RSS\n"
        "    type: rss\n"
        "    enabled: true\n"
        "    params:\n"
        "      url: https://example.com/feed.xml\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_SOURCES_CONFIG", str(sources_yaml))

    init_res = runner.invoke(app, ["init"])
    assert init_res.exit_code == 0, init_res.output
    assert "Initialized Xclaw" in init_res.output

    status_res = runner.invoke(app, ["status"])
    assert status_res.exit_code == 0, status_res.output
    assert "rss-demo" in status_res.output
