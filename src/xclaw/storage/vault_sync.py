"""Commit and synchronize an independent Markdown vault repository."""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_IGNORE_RULES = (b".DS_Store", b".obsidian/workspace*.json")
_REBASE_STATE = ("rebase-merge", "rebase-apply")
_GIT_REPO_ENV = {
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
}


@dataclass
class VaultSyncResult:
    vault_dir: Path
    initialized: bool
    committed: bool
    pushed: bool
    changed_files: int
    commit_sha: str
    remote: str
    branch: str
    dry_run: bool


def _ensure_gitignore(vault_dir: Path) -> None:
    path = vault_dir / ".gitignore"
    if path.is_symlink():
        raise ValueError("Vault .gitignore must be a regular file.")
    existing = path.read_bytes() if path.exists() else b""
    rules = set(existing.splitlines())
    missing = [rule for rule in _IGNORE_RULES if rule not in rules]
    if missing:
        newline = b"\r\n" if b"\r\n" in existing else b"\n"
        with path.open("ab") as file:
            if existing and not existing.endswith(b"\n"):
                file.write(newline)
            file.write(newline.join(missing) + newline)


def sync_vault_git(
    vault_dir: Path,
    *,
    remote_url: str = "",
    branch: str = "main",
    dry_run: bool = False,
    author_name: str = "Xclaw Bot",
    author_email: str = "xclaw@local",
) -> VaultSyncResult:
    """Sync the vault's own Git repository and keep local commits if delivery fails."""
    vault_dir = vault_dir.resolve()
    if not vault_dir.is_dir():
        raise ValueError(f"Vault directory does not exist: {vault_dir}")

    # Lock the directory itself so concurrent CLI runs cannot interleave Git operations.
    directory_fd = os.open(vault_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another vault sync is already running.") from None
        return _sync(vault_dir, remote_url.strip(), branch, dry_run, author_name, author_email)
    finally:
        os.close(directory_fd)


def _sync(
    vault_dir: Path,
    remote_url: str,
    branch: str,
    dry_run: bool,
    author_name: str,
    author_email: str,
) -> VaultSyncResult:
    git_dir = vault_dir / ".git"
    if git_dir.is_symlink() or (git_dir.exists() and not git_dir.is_dir()):
        raise ValueError("Vault Git metadata must be an independent .git directory.")
    if (git_dir / "commondir").exists() or (git_dir / "commondir").is_symlink():
        raise ValueError("Vault Git metadata must not be shared with another repository.")

    env = {key: value for key, value in os.environ.items() if key not in _GIT_REPO_ENV}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME=author_name,
        GIT_AUTHOR_EMAIL=author_email,
        GIT_COMMITTER_NAME=author_name,
        GIT_COMMITTER_EMAIL=author_email,
    )

    def git(*args: str, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
        result = subprocess.run(
            ["git", f"--git-dir={git_dir}", f"--work-tree={vault_dir}", *args],
            cwd=vault_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        if result.returncode not in allowed:
            # Git output and command arguments can contain HTTPS credentials.
            raise RuntimeError(f"Vault Git {args[0]} failed (exit {result.returncode}).")
        return result

    validation = git("check-ref-format", "--branch", branch, allowed=(0, 1, 128))
    if validation.returncode or validation.stdout.rstrip(b"\n") != os.fsencode(branch):
        raise ValueError("Invalid vault Git branch name.")

    initialized = not git_dir.exists()
    if initialized:
        git("init", "-b", branch)

    if not dry_run:
        ongoing = (*_REBASE_STATE, "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "sequencer")
        if any((git_dir / state).exists() for state in ongoing):
            raise RuntimeError("Finish the in-progress vault Git operation before syncing.")
        head = git("symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1)).stdout
        if head.rstrip(b"\n") != os.fsencode(branch):
            ref = f"refs/heads/{branch}"
            if git("show-ref", "--verify", "--quiet", ref, allowed=(0, 1)).returncode == 0:
                git("switch", "--no-guess", "--", branch)
            else:
                git("switch", "-c", branch)

    _ensure_gitignore(vault_dir)
    entries = git("status", "--porcelain", "-z", "--untracked-files=all").stdout.split(b"\0")[:-1]
    # A rename or copy uses one additional NUL-delimited source path.
    changed = 0
    paths = iter(entries)
    for entry in paths:
        changed += 1
        if b"R" in entry[:2] or b"C" in entry[:2]:
            next(paths, None)

    committed = pushed = False
    if not dry_run:
        if changed:
            git("add", "--all")
            if git("diff", "--cached", "--quiet", allowed=(0, 1)).returncode:
                timestamp = datetime.now(UTC).isoformat(timespec="seconds")
                git("commit", "-m", f"chore(vault): sync {changed} file(s) ({timestamp})")
                committed = True

        if remote_url:
            if b"origin" in git("remote").stdout.splitlines():
                git("remote", "set-url", "--", "origin", remote_url)
                push_url = "remote.origin.pushurl"
                if git("config", "--local", "--get-all", push_url, allowed=(0, 1)).returncode == 0:
                    git("config", "--local", "--replace-all", push_url, remote_url)
            else:
                git("remote", "add", "--", "origin", remote_url)
            if git("ls-remote", "--heads", "origin", f"refs/heads/{branch}").stdout:
                try:
                    git("pull", "--rebase", "--autostash", "origin", branch)
                except RuntimeError:
                    if any((git_dir / state).exists() for state in _REBASE_STATE):
                        git("rebase", "--abort", allowed=(0, 1, 128))
                    raise
            git("push", "-u", "origin", branch)
            pushed = True

    head = git("rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1))
    safe_remote = re.sub(r"(://)[^/\s]*@", r"\1", remote_url)
    return VaultSyncResult(
        vault_dir,
        initialized,
        committed,
        pushed,
        changed,
        head.stdout.decode().strip(),
        safe_remote,
        branch,
        dry_run,
    )
