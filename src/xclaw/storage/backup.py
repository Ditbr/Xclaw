"""Online SQLite and Markdown vault backups."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import tarfile
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import TemporaryDirectory

_ARCHIVE_PATTERN = "xclaw-backup-*.tar.gz"
_STAGING_PREFIX = ".xclaw-backup-"


@dataclass
class BackupResult:
    archive_path: Path
    db_size_bytes: int
    vault_files: int
    pruned: list[Path]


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
        directory_fd = os.open(output_dir, os.O_RDONLY)
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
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
        finally:
            os.close(directory_fd)

    return BackupResult(archive_path, db_size_bytes, vault_files, pruned)
