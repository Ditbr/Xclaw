"""Smoke tests for the Xclaw CLI commands."""

from __future__ import annotations

from pathlib import Path

import pytest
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


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--tier", "missing"], "Choose fast or strong"),
        (["--ask", "  "], "Enter a question."),
    ],
)
def test_chat_rejects_invalid_arguments(args: list[str], message: str) -> None:
    result = runner.invoke(app, ["chat", *args])
    assert result.exit_code == 2
    assert message in result.output


def test_chat_reports_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("openai")
    pytest.importorskip("mcp")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_L1_API_KEY", "")
    monkeypatch.setenv("XCLAW_L2_API_KEY", "")

    result = runner.invoke(app, ["chat", "--ask", "Example"])
    assert result.exit_code == 1
    assert "Configure XCLAW_L1_API_KEY" in result.output


@pytest.mark.parametrize("fail", [False, True])
def test_chat_cleans_outputs_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    pytest.importorskip("openai")
    pytest.importorskip("mcp")
    from xclaw.agent.loop import AgentLoop, AgentStop

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_L2_API_KEY", "test")
    outputs = tmp_path / "data" / "tool_outputs"

    async def run(agent, *args, **kwargs):
        agent._context.fold({"ok": True, "result": "sample" * 500})
        assert len(list(outputs.rglob("*.json"))) == 1
        if fail:
            raise AgentStop("Test stop")

    monkeypatch.setattr(AgentLoop, "run", run)
    result = runner.invoke(app, ["chat", "--ask", "Example"])
    assert result.exit_code == int(fail)
    assert outputs.is_dir() and not list(outputs.iterdir())
