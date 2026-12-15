"""Validate the deployment contract without requiring a Docker daemon."""

import hashlib
import json
import os
import shlex
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from uuid import uuid4

import pytest
import yaml

from xclaw.storage.backup import (
    OFFSITE_STATUS_FILENAME,
    PBKDF2_ITERATIONS,
    create_workspace_backup,
    decrypt_backup_archive,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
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
    assert {".git", ".venv", ".env", "data/", "vault/", "deploy/"} <= patterns
    assert {pattern.removeprefix("**/") for pattern in patterns} >= {
        "__pycache__/", ".pytest_cache/", ".ruff_cache/", "*.pyc", ".DS_Store",
    }


def test_compose_uses_loopback_and_shared_workspace():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    dashboard, bot, qq, bot_all = (
        services["dashboard"], services["bot"], services["bot-qq"], services["bot-all"]
    )
    assert dashboard["build"]["context"] == "."
    assert dashboard["build"]["args"]["PYPI_INDEX_URL"] == "${PYPI_INDEX_URL:-}"
    assert dashboard["ports"] == ["127.0.0.1:8000:8000"]
    assert dashboard["mem_limit"] == "${DASHBOARD_MEM_LIMIT:-512m}"
    assert "profiles" not in dashboard
    assert bot["profiles"] == ["feishu"]
    assert bot["command"] == ["xclaw", "serve", "--with-heartbeat"]
    assert bot["mem_limit"] == "${BOT_MEM_LIMIT:-512m}"
    assert qq["profiles"] == ["qq"]
    assert qq["command"] == ["xclaw", "serve-qq"]
    assert qq["mem_limit"] == "${BOT_MEM_LIMIT:-512m}"
    assert services["bot-onebot"]["mem_limit"] == "${BOT_MEM_LIMIT:-512m}"
    assert bot_all["profiles"] == ["all"]
    assert bot_all["command"] == ["xclaw", "serve-all", "--with-heartbeat"]
    assert bot_all["mem_limit"] == "${BOT_ALL_MEM_LIMIT:-768m}"
    for service in (bot, qq, bot_all):
        assert "ports" not in service
        assert service["image"] == dashboard["image"]
        assert service["depends_on"] == ["dashboard"]
        assert service["pull_policy"] == "never"
    for service in (dashboard, bot, qq, bot_all):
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


def test_napcat_overlay_keeps_the_web_ui_on_loopback():
    services = yaml.safe_load((DEPLOY / "docker-compose.napcat.yml").read_text())["services"]
    napcat = services["napcat"]
    assert napcat["profiles"] == ["onebot", "all"]
    assert napcat["ports"] == ["127.0.0.1:6099:6099"]
    assert napcat["mem_limit"] == "${NAPCAT_MEM_LIMIT:-512m}"
    assert services["bot-onebot"]["depends_on"] == ["dashboard", "napcat"]
    assert services["bot-all"]["depends_on"] == ["dashboard", "napcat"]


def test_napcat_examples_use_a_placeholder_token():
    napcat = json.loads((DEPLOY / "napcat/napcat.json.example").read_text())
    assert set(napcat["bypass"]) == {"hook", "window", "module", "process", "container", "js"}
    assert all(value is True for value in napcat["bypass"].values())
    onebot = json.loads((DEPLOY / "napcat/onebot11.json.example").read_text())
    server, = onebot["network"]["websocketServers"]
    assert server["enable"] is True
    assert server["host"] == "0.0.0.0"
    assert server["port"] == 3001
    assert server["token"] == "CHANGE_ME_ONEBOT_ACCESS_TOKEN"
    assert server["reportSelfMessage"] is False
    assert server["messagePostFormat"] == "array"


@pytest.mark.parametrize(
    "script", sorted(DEPLOY.rglob("*.sh")), ids=lambda path: str(path.relative_to(ROOT)),
)
def test_deploy_scripts_are_executable_bash(script: Path):
    assert S_IMODE(script.stat().st_mode) == 0o755
    assert script.read_text().splitlines()[:2] == ["#!/usr/bin/env bash", "set -euo pipefail"]
    subprocess.run(["bash", "-n", str(script)], check=True, capture_output=True)


@pytest.mark.parametrize("script_name", ["hot-update.sh", "rebuild-base-image.sh"])
def test_image_scripts_show_help_without_docker(script_name: str):
    result = subprocess.run(
        [str(DEPLOY / "scripts" / script_name), "--help"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "Usage:" in result.stdout


@pytest.mark.parametrize(
    ("profiles", "options", "overlay", "service_args"),
    [
        ("feishu onebot", ["--dashboard-only"], "docker-compose.napcat.yml", "dashboard"),
        ("all", [], "deploy/docker-compose.napcat.yml", "dashboard bot-all"),
        ("all", ["--services", "bot-all"], "docker-compose.napcat.yml", "bot-all"),
    ],
)
def test_remote_hot_update_profiles(tmp_path: Path, monkeypatch, profiles, options, overlay,
                                    service_args):
    checkout = tmp_path / "checkout"
    (checkout / "src").mkdir(parents=True)
    (checkout / "src/example.py").write_text("VALUE = 1\n")
    (checkout / "README.md").write_text("# Example\n")
    git = ["git", "-C", str(checkout)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run(
        [*git, "-c", "user.name=Xclaw Test", "-c", "user.email=test@example.com",
         "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
         "commit", "-qm", "Example"],
        check=True,
    )
    project = tmp_path / "project"
    project.mkdir()
    (project / overlay).parent.mkdir(parents=True, exist_ok=True)
    (project / overlay).touch()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    ssh = binaries / "ssh"
    ssh.write_text('#!/usr/bin/env bash\nexec /bin/sh -c "$4"\n')
    docker = binaries / "docker"
    docker.write_text(
        '#!/usr/bin/env bash\nset -euo pipefail\n'
        'printf "%s\\n" "$*" >> "$DOCKER_CALLS"\n'
        'if [[ $* == *" config --images dashboard" ]]; then\n'
        '    printf "%s\\n" "example-app:local"\n'
        'elif [[ $1 == build ]]; then\n'
        '    test -f "${@: -1}/src/example.py"\n'
        '    cat > "$DOCKERFILE_INPUT"\n'
        'fi\n',
    )
    for script in (ssh, docker):
        script.chmod(0o755)
    calls = tmp_path / "docker-calls"
    recipe = tmp_path / "app-recipe"
    monkeypatch.setenv("PATH", str(binaries), prepend=os.pathsep)
    monkeypatch.setenv("DOCKER_CALLS", str(calls))
    monkeypatch.setenv("DOCKERFILE_INPUT", str(recipe))
    monkeypatch.setenv("XCLAW_BASE_IMAGE", "xclaw-base:local")
    result = subprocess.run(
        [str(DEPLOY / "scripts/hot-update.sh"), "--host", "user@example.com",
         "--remote-dir", str(project), "--profiles", profiles, *options],
        cwd=checkout,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert recipe.read_text() == (DEPLOY / "Dockerfile.app").read_text()
    _, build, update, prune = calls.read_text().splitlines()
    assert "--tag xclaw-app:local --tag example-app:local" in build
    profile_args = " ".join(f"--profile {profile}" for profile in profiles.split())
    assert update == (
        f"compose -f docker-compose.yml -f {overlay} {profile_args} "
        f"up -d --no-build --no-deps --force-recreate --pull never {service_args}"
    )
    assert prune == "image prune -f"


def test_host_backup_sync_pushes_decryptable_snapshots(tmp_path: Path, monkeypatch):
    remote = tmp_path / "backup remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    database = tmp_path / "xclaw.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE sample (value TEXT)")
    data_dir = tmp_path / "data"
    backup_dir = data_dir / "backups"
    vault = tmp_path / "vault"
    vault.mkdir()
    passphrase = f"{uuid4().hex} $ #"
    env_file = tmp_path / ".env"
    env_file.write_text(
        f'XCLAW_BACKUP_GIT_REMOTE="{remote}"\n'
        "XCLAW_BACKUP_GIT_BRANCH=backup # Dedicated snapshot branch\n"
        f"XCLAW_BACKUP_PASSPHRASE='{passphrase}'\n",
        encoding="utf-8",
    )
    for key in ("XCLAW_BACKUP_GIT_REMOTE", "XCLAW_BACKUP_GIT_BRANCH", "XCLAW_BACKUP_PASSPHRASE",
                "ITERATIONS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XCLAW_ENV_FILE", str(env_file))
    monkeypatch.setenv("BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("SYNC_DIR", str(tmp_path / "sync"))
    monkeypatch.setenv("XCLAW_UID", str(os.getuid()))
    monkeypatch.setenv("XCLAW_GID", str(os.getgid()))

    status_path = backup_dir / OFFSITE_STATUS_FILENAME
    commits = []
    for version in ("first", "second"):
        (vault / "note.md").write_text(version, encoding="utf-8")
        archive = create_workspace_backup(database, vault, backup_dir).archive_path
        (backup_dir / "xclaw-backup-ignored.tar.gz").unlink(missing_ok=True)
        (backup_dir / "xclaw-backup-ignored.tar.gz").symlink_to(archive)
        result = subprocess.run(
            [str(DEPLOY / "scripts/backup-sync.sh")], capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
        status = json.loads(status_path.read_text())
        commits.append(status["commit_sha"])

    assert commits[0] != commits[1]
    history = subprocess.check_output(
        ["git", "-C", str(remote), "rev-list", "refs/heads/backup"], text=True,
    )
    assert history.splitlines() == [commits[-1]]
    checkout = tmp_path / "recovery"
    subprocess.run(
        ["git", "clone", "--branch", "backup", str(remote), str(checkout)],
        check=True,
        capture_output=True,
    )
    payload = checkout / "xclaw-backup.tar.gz.enc"
    plaintext = tmp_path / "restored.tar.gz"
    digest = decrypt_backup_archive(payload, plaintext, passphrase)
    assert plaintext.read_bytes() == archive.read_bytes()
    assert "xclaw decrypt-backup" in (checkout / "README.md").read_text()
    manifest = json.loads((checkout / "manifest.json").read_text())
    assert manifest == {
        "archive_name": archive.name,
        "archive_size_bytes": archive.stat().st_size,
        "payload_name": payload.name,
        "payload_size_bytes": payload.stat().st_size,
        "plaintext_sha256": digest,
        "payload_sha256": hashlib.sha256(payload.read_bytes()).hexdigest(),
        "encrypted": True,
        "branch": "backup",
        "pbkdf2_iterations": PBKDF2_ITERATIONS,
    }
    status_info = status_path.stat()
    assert S_IMODE(status_info.st_mode) == 0o644
    assert (status_info.st_uid, status_info.st_gid) == (os.getuid(), os.getgid())
    assert datetime.fromisoformat(status.pop("synced_at")).utcoffset() == timedelta(0)
    del manifest["pbkdf2_iterations"]
    assert status == {**manifest, "commit_sha": commits[-1], "ok": True, "error": None}
