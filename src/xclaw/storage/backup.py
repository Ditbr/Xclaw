"""Online SQLite and Markdown vault backups with optional off-site Git sync."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from hmac import compare_digest
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import BinaryIO

from xclaw.storage import OFFSITE_STATUS_FILENAME
from xclaw.storage.vault_sync import _GIT_REPO_ENV

_ARCHIVE_PATTERN = "xclaw-backup-*.tar.gz"
_STAGING_PREFIX = ".xclaw-backup-"
PBKDF2_ITERATIONS = 200_000
_MANIFEST_MAX_BYTES = 64 * 1024
_OPENSSL_PASS_ENV = "XCLAW_BACKUP_OPENSSL_PASS"
_SNAPSHOT_README = f"""# Xclaw workspace backup

This branch contains a workspace snapshot. See `manifest.json` for its archive
name, encryption settings, and SHA-256 checksums.

For an encrypted snapshot, set `XCLAW_BACKUP_PASSPHRASE` and run:

```sh
xclaw decrypt-backup xclaw-backup.tar.gz.enc --manifest manifest.json --output xclaw-backup.tar.gz
```

You can also let OpenSSL prompt for the passphrase:

```sh
openssl enc -d -aes-256-cbc -pbkdf2 -iter {PBKDF2_ITERATIONS} -md sha256 \\
  -in xclaw-backup.tar.gz.enc -out xclaw-backup.tar.gz
```

If you decrypt with OpenSSL, verify the archive against `plaintext_sha256` before extracting it.
For an unencrypted snapshot, verify `xclaw-backup.tar.gz` directly.
"""


@dataclass
class BackupResult:
    archive_path: Path
    db_size_bytes: int
    vault_files: int
    pruned: list[Path]


@dataclass
class BackupSyncResult:
    archive_path: Path
    remote: str
    branch: str
    encrypted: bool
    payload_name: str
    payload_size_bytes: int
    plaintext_sha256: str
    payload_sha256: str
    commit_sha: str
    pushed: bool
    dry_run: bool


@contextmanager
def _lock_backup_directory(directory: Path) -> Iterator[None]:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def create_workspace_backup(
    db_path: Path, vault_dir: Path, output_dir: Path, *, keep: int = 7
) -> BackupResult:
    """Snapshot the live database, archive the vault, and rotate older backups."""
    if keep < 1:
        raise ValueError("Keep must be at least one backup.")
    output_dir.mkdir(parents=True, exist_ok=True)
    vault_dir = vault_dir.resolve()
    output_path = output_dir.resolve()
    vault_files = 0

    def include_vault_member(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        nonlocal vault_files
        relative = Path(member.name).relative_to("vault")
        # Omit backup artifacts if the output directory is inside the vault.
        if (vault_dir / relative).parent == output_path and (
            relative.name.startswith(_STAGING_PREFIX)
            or fnmatchcase(relative.name, _ARCHIVE_PATTERN)
            or relative.name == OFFSITE_STATUS_FILENAME
        ):
            return None
        if member.isfile() or member.islnk():
            vault_files += 1
        return member

    with TemporaryDirectory(prefix=_STAGING_PREFIX, dir=output_dir) as temp:
        staging = Path(temp)
        snapshot = staging / "xclaw.db"
        source_uri = db_path.resolve().as_uri() + "?mode=ro"
        with (
            closing(sqlite3.connect(source_uri, uri=True)) as source,
            closing(sqlite3.connect(snapshot)) as dest,
        ):
            source.backup(dest)
            try:
                checks = dest.execute("PRAGMA quick_check").fetchall()
            except sqlite3.DatabaseError as error:
                raise RuntimeError(f"Backup quick_check failed: {error}") from error
            if checks != [("ok",)]:
                raise RuntimeError(f"Backup quick_check failed: {checks}")
        db_size_bytes = snapshot.stat().st_size

        temp_archive = staging / "backup.tar.gz"
        with temp_archive.open("xb") as file:
            os.fchmod(file.fileno(), 0o600)
            with tarfile.open(fileobj=file, mode="w:gz") as archive:
                archive.add(snapshot, arcname="data/xclaw.db")
                if vault_dir.is_dir():
                    archive.add(vault_dir, arcname="vault", filter=include_vault_member)

        # Serialize name allocation and retention across backups to the same directory.
        with _lock_backup_directory(output_dir):
            timestamp = datetime.now(UTC)
            archive_path = output_dir / f"xclaw-backup-{timestamp:%Y%m%d-%H%M%S}.tar.gz"
            while archive_path.exists() or archive_path.is_symlink():
                timestamp += timedelta(seconds=1)
                archive_path = output_dir / f"xclaw-backup-{timestamp:%Y%m%d-%H%M%S}.tar.gz"
            temp_archive.replace(archive_path)
            older_archives = sorted(
                (
                    path
                    for path in output_dir.glob(_ARCHIVE_PATTERN)
                    if path != archive_path and not path.is_symlink() and path.is_file()
                ),
                reverse=True,
            )
            pruned = older_archives[keep - 1 :]
            for path in pruned:
                path.unlink()

    return BackupResult(archive_path, db_size_bytes, vault_files, pruned)


@contextmanager
def _atomic_output(path: Path, *, mode: int) -> Iterator[BinaryIO]:
    with NamedTemporaryFile(dir=path.parent, prefix=_STAGING_PREFIX, delete=False) as output:
        staging = Path(output.name)
        try:
            yield output
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)


def _archive_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if not S_ISREG(info.st_mode):
        raise ValueError("Backup archive must be a regular file.")
    return info


def _latest_archive(directory: Path) -> Path:
    candidates = []
    for path in directory.glob(_ARCHIVE_PATTERN):
        try:
            info = _archive_stat(path)
        except (FileNotFoundError, ValueError):
            continue
        candidates.append((info.st_mtime, path.name, path))
    if not candidates:
        raise FileNotFoundError("No workspace backups found in the backup directory.")
    return max(candidates)[2]


def _crypt_backup_archive(
    source_path: Path, dest_path: Path, passphrase: str, iterations: int, *, decrypt: bool,
    payload_sha256: str | None = None, plaintext_sha256: str | None = None,
) -> str:
    if not passphrase.strip():
        raise ValueError("Backup passphrase must be non-empty.")
    if iterations < 10_000:
        raise ValueError("PBKDF2 requires at least 10,000 iterations.")
    _archive_stat(source_path)
    if dest_path.is_symlink():
        raise ValueError("Backup destination must not be a symlink.")

    command = [
        "openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", str(iterations),
        "-md", "sha256", "-salt", "-pass", f"env:{_OPENSSL_PASS_ENV}",
    ]
    if decrypt:
        command.append("-d")
    env = os.environ.copy()
    env.pop("XCLAW_BACKUP_PASSPHRASE", None)
    env[_OPENSSL_PASS_ENV] = passphrase
    operation = "decryption" if decrypt else "encryption"

    fd = os.open(source_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Backup archive must be a regular file.")
        if payload_sha256 is not None:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            if not compare_digest(digest, payload_sha256):
                raise ValueError(
                    "Backup ciphertext SHA-256 does not match manifest payload_sha256."
                )
            source.seek(0)
        with _atomic_output(dest_path, mode=0o600) as output:
            try:
                result = subprocess.run(
                    command, stdin=source, stdout=output, stderr=subprocess.DEVNULL,
                    env=env, check=False,
                )
            except (OSError, ValueError):
                raise RuntimeError(f"Backup {operation} could not start OpenSSL.") from None
            if result.returncode:
                raise RuntimeError(f"Backup {operation} failed (exit {result.returncode}).")
            output.seek(0)
            digest = hashlib.file_digest(output, "sha256").hexdigest()
            if plaintext_sha256 is not None and not compare_digest(digest, plaintext_sha256):
                raise ValueError(
                    "Backup plaintext SHA-256 does not match manifest plaintext_sha256."
                )
            return digest


def encrypt_backup_archive(
    source_path: Path, dest_path: Path, passphrase: str, *, iterations: int = PBKDF2_ITERATIONS
) -> str:
    return _crypt_backup_archive(source_path, dest_path, passphrase, iterations, decrypt=False)


def decrypt_backup_archive(
    source_path: Path, dest_path: Path, passphrase: str, *,
    manifest_path: Path | None = None, iterations: int | None = None,
) -> str:
    payload_sha256 = plaintext_sha256 = None
    if manifest_path is not None:
        payload_sha256, plaintext_sha256, manifest_iterations = _read_manifest(manifest_path)
        if iterations is None:
            iterations = manifest_iterations
    return _crypt_backup_archive(
        source_path, dest_path, passphrase,
        PBKDF2_ITERATIONS if iterations is None else iterations, decrypt=True,
        payload_sha256=payload_sha256, plaintext_sha256=plaintext_sha256,
    )


def _read_manifest(path: Path) -> tuple[str, str, int | None]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Backup manifest must be a regular file.")
        with os.fdopen(fd, "rb", closefd=False) as file:
            raw = file.read(_MANIFEST_MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > _MANIFEST_MAX_BYTES:
        raise ValueError("Backup manifest exceeds 64 KiB.")
    try:
        manifest = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise ValueError("Backup manifest must be a JSON object.") from error
    if not isinstance(manifest, dict):
        raise ValueError("Backup manifest must be a JSON object.")

    def digest(key: str) -> str:
        value = manifest.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", value):
            raise ValueError(f"Backup manifest {key} must be a 64-digit SHA-256 hex digest.")
        return value.lower()

    iterations = manifest.get("pbkdf2_iterations")
    if type(iterations) is not int or not 10_000 <= iterations <= 2_147_483_647:
        iterations = None
    return digest("payload_sha256"), digest("plaintext_sha256"), iterations


def sync_backup_git(
    backup_dir: Path,
    *,
    remote_url: str,
    branch: str = "backup",
    passphrase: str = "",
    archive_path: Path | None = None,
    allow_unencrypted: bool = False,
    dry_run: bool = False,
    author_name: str = "Xclaw Bot",
    author_email: str = "xclaw@local",
) -> BackupSyncResult:
    """Publish one root commit to the dedicated backup branch."""
    remote_url = remote_url.strip()
    branch = branch.strip()
    if not remote_url and not dry_run:
        raise ValueError("Configure XCLAW_BACKUP_GIT_REMOTE or pass --remote.")
    if branch in {"main", "master"}:
        raise ValueError("Refusing to force-push backup snapshot to main or master branch.")
    if not branch or "\0" in branch:
        raise ValueError("Invalid backup Git branch name.")
    encrypted = bool(passphrase.strip())
    if not encrypted and not allow_unencrypted:
        raise ValueError("Configure XCLAW_BACKUP_PASSPHRASE or pass --allow-unencrypted.")

    excluded_env = _GIT_REPO_ENV | {
        "XCLAW_BACKUP_PASSPHRASE", "XCLAW_BACKUP_GIT_REMOTE", _OPENSSL_PASS_ENV,
    }
    env = {key: value for key, value in os.environ.items() if key not in excluded_env}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME=author_name,
        GIT_AUTHOR_EMAIL=author_email,
        GIT_COMMITTER_NAME=author_name,
        GIT_COMMITTER_EMAIL=author_email,
    )

    with TemporaryDirectory(prefix=_STAGING_PREFIX) as temp:
        repo = Path(temp)

        def git(*args: str) -> bytes:
            try:
                result = subprocess.run(
                    ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                     "-c", "core.attributesFile=/dev/null", "-c", "core.autocrlf=false",
                     "-c", "push.followTags=false", *args],
                    cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, check=False,
                )
            except (OSError, ValueError):
                raise RuntimeError(f"Backup Git {args[0]} could not start.") from None
            if args[0] == "check-ref-format":
                if result.returncode or result.stdout.rstrip(b"\n") != os.fsencode(branch):
                    raise ValueError("Invalid backup Git branch name.")
            elif result.returncode:
                # Git diagnostics can include remote URLs and credentials.
                raise RuntimeError(f"Backup Git {args[0]} failed (exit {result.returncode}).")
            return result.stdout

        git("check-ref-format", "--branch", branch)
        if archive_path is not None:
            _archive_stat(archive_path)
            backup_dir.mkdir(parents=True, exist_ok=True)
        elif not backup_dir.exists():
            raise FileNotFoundError("No workspace backups found in the backup directory.")

        with _lock_backup_directory(backup_dir):
            archive = archive_path if archive_path is not None else _latest_archive(backup_dir)
            info = _archive_stat(archive)
            git("init", "--template=", "-b", branch)
            with archive.open("rb") as source:
                plaintext_sha256 = hashlib.file_digest(source, "sha256").hexdigest()

            payload = repo / ("xclaw-backup.tar.gz.enc" if encrypted else "xclaw-backup.tar.gz")
            if encrypted:
                payload_sha256 = encrypt_backup_archive(archive, payload, passphrase)
            else:
                shutil.copyfile(archive, payload)
                with payload.open("rb") as source:
                    payload_sha256 = hashlib.file_digest(source, "sha256").hexdigest()

            payload_size_bytes = payload.stat().st_size
            manifest = {
                "archive_name": archive.name,
                "archive_size_bytes": info.st_size,
                "payload_name": payload.name,
                "payload_size_bytes": payload_size_bytes,
                "plaintext_sha256": plaintext_sha256,
                "payload_sha256": payload_sha256,
                "encrypted": encrypted,
                "branch": branch,
            }
            encryption = {"pbkdf2_iterations": PBKDF2_ITERATIONS} if encrypted else {}
            (repo / "manifest.json").write_text(
                json.dumps({**manifest, **encryption}, indent=2) + "\n", encoding="utf-8",
            )
            (repo / "README.md").write_text(_SNAPSHOT_README, encoding="utf-8")
            git("add", "--all", "--force")
            git("commit", "-m", f"chore(backup): snapshot {archive.name}")
            commit_sha = git("rev-parse", "HEAD").decode().strip()

            if not dry_run:
                push_error = None
                try:
                    git("push", "--force", "--", remote_url, f"HEAD:refs/heads/{branch}")
                except RuntimeError as error:
                    push_error = error
                status = {
                    **manifest,
                    "synced_at": datetime.now(UTC).isoformat(),
                    "commit_sha": commit_sha,
                    "ok": push_error is None,
                    "error": str(push_error) if push_error else None,
                }
                with _atomic_output(backup_dir / OFFSITE_STATUS_FILENAME, mode=0o644) as output:
                    output.write((json.dumps(status, indent=2) + "\n").encode("utf-8"))
                if push_error is not None:
                    raise push_error

    return BackupSyncResult(
        archive_path=archive,
        remote="[redacted]" if remote_url else "",
        branch=branch,
        encrypted=encrypted,
        payload_name=payload.name,
        payload_size_bytes=payload_size_bytes,
        plaintext_sha256=plaintext_sha256,
        payload_sha256=payload_sha256,
        commit_sha=commit_sha,
        pushed=not dry_run,
        dry_run=dry_run,
    )
