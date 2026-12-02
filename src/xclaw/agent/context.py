"""Bound tool output in model prompts and keep the originals available locally."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import TracebackType
from typing import Annotated, Any, BinaryIO

from pydantic import Field

from xclaw.tools.knowledge import ToolArguments
from xclaw.tools.registry import ToolError, ToolRegistry

try:
    import fcntl
except ImportError:
    fcntl = None

_SESSION_PREFIX = "xclaw-session-"
_LEASE_NAME = ".active"
_LEASE_MARKER = b"xclaw-output-session-v1"


class OutputArguments(ToolArguments):
    output_id: Annotated[str, Field(min_length=1, max_length=64)]
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=2000)] = 800


class ContextManager:
    def __init__(self, directory: Path, *, output_limit: int = 2400) -> None:
        if output_limit < 512:
            raise ValueError("Tool output limit must be at least 512 bytes")
        self._directory = directory
        self._output_limit = output_limit
        self._files: dict[str, Path] = {}
        self._session: TemporaryDirectory[str] | None = None
        self._lease: BinaryIO | None = None

    def __enter__(self) -> ContextManager:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.cleanup()

    def _session_directory(self) -> Path:
        if self._session is None:
            self._directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            session = TemporaryDirectory(prefix=_SESSION_PREFIX, dir=self._directory)
            if fcntl is not None:
                lease = (Path(session.name) / _LEASE_NAME).open("xb")
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX)
                    lease.write(_LEASE_MARKER)
                    lease.flush()
                except OSError:
                    lease.close()
                    session.cleanup()
                    raise
                self._lease = lease
            self._session = session
        return Path(self._session.name)

    def cleanup(self) -> None:
        """Remove only this chat's temporary outputs."""
        try:
            if self._session is not None:
                self._session.cleanup()
                self._session = None
        finally:
            if self._lease is not None:
                self._lease.close()
                self._lease = None
            self._files.clear()

    def cleanup_stale(self, max_age_seconds: float) -> int:
        """Remove expired session directories whose POSIX leases are unlocked."""
        if max_age_seconds <= 0:
            raise ValueError("Stale output age must be positive")
        if fcntl is None or not self._directory.is_dir():
            return 0
        cutoff = time.time() - max_age_seconds
        removed = 0
        for entry in self._directory.iterdir():
            if not re.fullmatch(r"xclaw-session-[a-z0-9_]+", entry.name) or entry.is_symlink():
                continue
            with suppress(OSError):
                if not entry.is_dir() or entry.stat().st_mtime > cutoff:
                    continue
                marker = entry / _LEASE_NAME
                fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as lease:
                    if not stat.S_ISREG(os.fstat(lease.fileno()).st_mode):
                        continue
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if lease.read(len(_LEASE_MARKER) + 1) != _LEASE_MARKER:
                        continue
                    shutil.rmtree(entry)
                    removed += 1
        return removed

    def fold(self, result: dict[str, Any]) -> str:
        text = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if len(text.encode("utf-8")) <= self._output_limit:
            return text

        with NamedTemporaryFile(
            mode="w", dir=self._session_directory(), suffix=".json", encoding="utf-8", delete=False
        ) as stream:
            stream.write(text)
            path = Path(stream.name)
        self._files[path.stem] = path
        preview_bytes = text.encode("utf-8")
        excerpt = self._output_limit // 8
        return json.dumps(
            {
                "ok": result["ok"],
                "output_id": path.stem,
                "characters": len(text),
                "preview_start": preview_bytes[:excerpt].decode("utf-8", errors="ignore"),
                "preview_end": preview_bytes[-excerpt:].decode("utf-8", errors="ignore"),
                "hint": "Read the original in pages with read_tool_output.",
            },
            ensure_ascii=False,
        )

    def register_tool(self, registry: ToolRegistry) -> None:
        async def read(args: OutputArguments) -> dict:
            path = self._files.get(args.output_id)
            if path is None:
                raise ToolError("Unknown tool output ID for this chat")
            text = path.read_text(encoding="utf-8")
            page = text[args.offset : args.offset + args.limit]
            page = page.encode("utf-8")[: self._output_limit // 3].decode("utf-8", errors="ignore")
            end = args.offset + len(page)
            return {
                "text": page,
                "next_offset": end if end < len(text) else None,
            }

        registry.register(
            "read_tool_output",
            "Read a page of a saved tool output by output_id.",
            OutputArguments,
            read,
        )
