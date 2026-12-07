"""Validate the deployment contract without requiring a Docker daemon."""

import json
import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_COMMAND = ["xclaw", "dashboard", "--host", "0.0.0.0", "--port", "8000"]


def test_dockerfile_installs_the_runtime_as_non_root():
    dockerfile = (ROOT / "Dockerfile").read_text()
    logical_lines = iter(dockerfile.replace("\\\n", " ").splitlines())
    instructions = []
    run_lines = []
    for line in logical_lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        op, args = line.split(maxsplit=1)
        if op == "RUN" and args.startswith("<<"):
            delimiter, = shlex.split(args.removeprefix("<<"))
            for body_line in logical_lines:
                if body_line == delimiter:
                    break
                run_lines.append(body_line)
            else:
                raise AssertionError(f"Unterminated RUN heredoc: {delimiter}")
        else:
            instructions.append([op, args])
            if op == "RUN":
                run_lines.append(args)

    assert instructions[0] == ["FROM", "python:3.13-slim"]
    assert ["WORKDIR", "/app"] in instructions
    copies = {source for op, args in instructions if op == "COPY" for source in args.split()[:-1]}
    assert {"pyproject.toml", "uv.lock", "README.md", "src/", "config/", "evals/"} <= copies

    commands = [shlex.split(args) for op, args in instructions if op == "RUN"]
    sync = next(
        shlex.split(line) for line in run_lines if line.split(maxsplit=2)[:2] == ["uv", "sync"]
    )
    assert {"--frozen", "--no-dev"} <= set(sync)
    assert {sync[i + 1] for i, arg in enumerate(sync) if arg == "--extra"} == {
        "llm", "vec", "feishu", "qq", "web",
    }
    provisioning = next(command for command in commands if "useradd" in command)
    assert {"10001", "xclaw", "/app/data", "/app/vault"} <= set(provisioning)
    assert [args for op, args in instructions if op == "USER"] == ["xclaw"]
    assert any(op == "ENV" and "PATH=\"/app/.venv/bin:$PATH\"" in args for op, args in instructions)
    assert json.loads(next(args for op, args in instructions if op == "CMD")) == DASHBOARD_COMMAND


def test_dockerignore_excludes_workspace_state_and_caches():
    patterns = set((ROOT / ".dockerignore").read_text().splitlines())
    assert {".git", ".venv", ".env", "data/", "vault/"} <= patterns
    assert {pattern.removeprefix("**/") for pattern in patterns} >= {
        "__pycache__/", ".pytest_cache/", ".ruff_cache/", "*.pyc", ".DS_Store",
    }


def test_compose_uses_loopback_and_shared_workspace():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    dashboard, bot, qq = services["dashboard"], services["bot"], services["bot-qq"]
    assert dashboard["build"]["context"] == "."
    assert dashboard["build"]["args"]["PYPI_INDEX_URL"] == "${PYPI_INDEX_URL:-}"
    assert dashboard["ports"] == ["127.0.0.1:8000:8000"]
    assert "profiles" not in dashboard
    assert bot["profiles"] == ["feishu"]
    assert bot["command"] == ["xclaw", "serve", "--with-heartbeat"]
    assert qq["profiles"] == ["qq"]
    assert qq["command"] == ["xclaw", "serve-qq"]
    for service in (bot, qq):
        assert "ports" not in service
        assert service["image"] == dashboard["image"]
        assert service["depends_on"] == ["dashboard"]
        assert service["pull_policy"] == "never"
    for service in (dashboard, bot, qq):
        assert set(service["volumes"]) == {
            "./data:/app/data", "./vault:/app/vault", "./config:/app/config:ro",
        }
        assert service["env_file"] == [{"path": ".env", "required": False}]
        assert service["extra_hosts"] == ["host.docker.internal:host-gateway"]
        assert service["restart"] == "unless-stopped"

    healthcheck = dashboard["healthcheck"]["test"]
    assert healthcheck[:3] == ["CMD", "python", "-c"]
    assert "http://127.0.0.1:8000/" in healthcheck[3]
    assert "/api/" not in healthcheck[3]
