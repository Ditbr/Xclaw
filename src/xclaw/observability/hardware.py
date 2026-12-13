"""Read-only host and workspace measurements."""

import json
import os
import platform
import re
import shutil
import socket
import subprocess
from collections import deque
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime
from heapq import nlargest
from pathlib import Path
from stat import S_ISREG
from threading import Lock
from time import monotonic
from typing import Any

from xclaw.config import Settings
from xclaw.observability.runtime import parse_timestamp, process_rss_mb, sanitize_error, utc_now
from xclaw.storage.backup import OFFSITE_STATUS_FILENAME

_BACKUP_PATTERN = "xclaw-backup-*.tar.gz"
_MIB = 1024 ** 2
_GIB = 1024 ** 3
_MAX_STATUS_BYTES = 64 * 1024


def _percent(used: float | None, total: float | None) -> float | None:
    if used is None or total is None:
        return None
    return round(100 * used / total, 2) if total > 0 else 0.0


def _memory_fields(
    total: float | None, available: float | None,
    swap_total: float | None, swap_free: float | None,
) -> dict[str, float | None]:
    used = max(0.0, total - available) if total is not None and available is not None else None
    swap_used = (
        max(0.0, swap_total - swap_free) if swap_total is not None and swap_free is not None
        else None
    )
    return {
        "ram_total_mb": total, "ram_available_mb": available, "ram_used_mb": used,
        "ram_percent": _percent(used, total), "swap_total_mb": swap_total,
        "swap_used_mb": swap_used, "swap_free_mb": swap_free,
        "swap_percent": _percent(swap_used, swap_total),
    }


def parse_proc_meminfo(text: str) -> dict[str, float | None]:
    values = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        try:
            values[name] = int(value.split()[0]) / 1024
        except (ValueError, IndexError):
            continue
    available = values.get("MemAvailable")
    if available is None and "MemFree" in values:
        available = sum(values.get(key, 0) for key in ("MemFree", "Buffers", "Cached"))
    return _memory_fields(
        values.get("MemTotal"), available, values.get("SwapTotal"), values.get("SwapFree"),
    )


def parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    for line in text.splitlines():
        fields = line.split()
        if fields[:1] == ["cpu"] and len(fields) >= 5:
            try:
                # guest and guest_nice are already included in user and nice.
                ticks = [int(value) for value in fields[1:9]]
                return sum(ticks[3:5]), sum(ticks)
            except ValueError:
                return None
    return None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""


def read_cgroup_memory(
    v2_root: Path = Path("/sys/fs/cgroup"),
    v1_root: Path = Path("/sys/fs/cgroup/memory"),
) -> dict[str, float | None]:
    def read_bytes(text: str) -> int | None:
        try:
            value = int(text)
            return value if value >= 0 else None
        except ValueError:
            return None

    usage_text = _read_text(v2_root / "memory.current")
    limit_text = _read_text(v2_root / "memory.max")
    if not usage_text and not limit_text:
        usage_text = _read_text(v1_root / "memory.usage_in_bytes")
        limit_text = _read_text(v1_root / "memory.limit_in_bytes")
    usage, limit = read_bytes(usage_text), read_bytes(limit_text)
    if limit is not None and (limit == 0 or limit >= 1 << 50):
        limit = None
    usage_mb = usage / _MIB if usage is not None else None
    limit_mb = limit / _MIB if limit is not None else None
    return {
        "container_usage_mb": usage_mb, "container_limit_mb": limit_mb,
        "container_percent": _percent(usage_mb, limit_mb),
    }


def _command(*args: str) -> str:
    try:
        return subprocess.check_output(args, text=True, timeout=0.5, stderr=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def read_macos_memory() -> dict[str, float | None]:
    total = available = None
    with suppress(ValueError):
        total = int(_command("sysctl", "-n", "hw.memsize").strip()) / _MIB
    stats = _command("vm_stat")
    page_size = re.search(r"page size of (\d+) bytes", stats)
    pages = dict(re.findall(r"^Pages (free|inactive|speculative):\s*(\d+)", stats, re.M))
    if page_size and "free" in pages:
        available = sum(map(int, pages.values())) * int(page_size[1]) / _MIB
    swap = _command("sysctl", "-n", "vm.swapusage")
    amounts = {}
    for name, value, unit in re.findall(r"(total|free)\s*=\s*(\d+(?:\.\d+)?)([KMG])", swap):
        amounts[name] = float(value) * {"K": 1 / 1024, "M": 1, "G": 1024}[unit]
    swap_total, swap_free = amounts.get("total"), amounts.get("free")
    return _memory_fields(total, available, swap_total, swap_free)


def _regular_file(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
        return info if S_ISREG(info.st_mode) else None
    except OSError:
        return None


def _files(path: Path, *, recursive: bool = False) -> Iterator[tuple[Path, os.stat_result]]:
    if path.is_symlink():
        return
    for directory, _, names in os.walk(path):
        for name in names:
            file = Path(directory) / name
            if (info := _regular_file(file)) is not None:
                yield file, info
        if not recursive:
            break


def workspace_file_details(settings: Settings, *, backups: bool) -> list[dict[str, Any]]:
    """Rank the same regular files counted in the storage sample."""
    directory = settings.data_dir / ("backups" if backups else "generated")
    files = (
        (info.st_mtime if backups else info.st_size, file.name, info)
        for file, info in _files(directory) if not backups or file.match(_BACKUP_PATTERN)
    )
    return [
        dict(name=name, size_mb=round(info.st_size / _MIB, 3),
             modified_at=datetime.fromtimestamp(info.st_mtime, UTC).isoformat())
        for _, name, info in nlargest(10 if backups else 15, files)
    ]


def _offsite_backup_status(directory: Path) -> dict[str, Any] | None:
    path = directory / OFFSITE_STATUS_FILENAME
    if directory.is_symlink() or _regular_file(path) is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not S_ISREG(info.st_mode) or info.st_size > _MAX_STATUS_BYTES:
                return None
            data = file.read(_MAX_STATUS_BYTES + 1)
        if len(data) > _MAX_STATUS_BYTES:
            return None
        status = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(status, dict) or not isinstance(status.get("ok"), bool):
        return None

    def text(key: str, limit: int = 255) -> str | None:
        value = status.get(key)
        return value if isinstance(value, str) and 0 < len(value) <= limit else None

    synced_at = parse_timestamp(text("synced_at", 64))
    commit = text("commit_sha", 64)
    if commit and not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", commit):
        commit = None
    encrypted = status.get("encrypted")
    payload_size = status.get("payload_size_bytes")
    return {
        "ok": status["ok"],
        "synced_at": synced_at.isoformat() if synced_at else None,
        "archive_name": text("archive_name"),
        "branch": text("branch"),
        "commit_sha": commit,
        "encrypted": encrypted if isinstance(encrypted, bool) else None,
        "payload_size_mb": round(payload_size / _MIB, 2)
        if type(payload_size) is int and 0 <= payload_size < 2 ** 63 else None,
        "error": sanitize_error(text("error", 4096)),
    }


def collect_workspace_storage(settings: Settings, now: datetime | None = None) -> dict[str, Any]:
    def size_mb(size: int) -> float:
        return round(size / _MIB, 2)

    data_dir = settings.data_dir
    db_sizes = {}
    for suffix, field in (("", "db"), ("-wal", "db_wal"), ("-shm", "db_shm")):
        info = _regular_file(settings.db_path.with_name(settings.db_path.name + suffix))
        db_sizes[f"{field}_size_mb"] = size_mb(info.st_size if info else 0)

    vault_size = vault_md_count = 0
    for file, info in _files(settings.vault_dir, recursive=True):
        vault_size += info.st_size
        vault_md_count += file.suffix.lower() == ".md"

    def totals(directory: str, *, recursive: bool = False) -> tuple[int, int]:
        count = size = 0
        for _, info in _files(data_dir / directory, recursive=recursive):
            count += 1
            size += info.st_size
        return count, size

    generated_count, generated_size = totals("generated")
    tool_count, tool_size = totals("tool_outputs", recursive=True)
    max_files = settings.generated_artifact_max_files
    max_mb = settings.generated_artifact_max_total_mb
    backups_size = backups_count = 0
    latest_name = None
    latest_mtime = None
    backup_dir = data_dir / "backups"
    for file, info in _files(backup_dir):
        if not file.match(_BACKUP_PATTERN):
            continue
        backups_count += 1
        backups_size += info.st_size
        if latest_mtime is None or (info.st_mtime, file.name) > (latest_mtime, latest_name):
            latest_mtime, latest_name = info.st_mtime, file.name
    latest_at = datetime.fromtimestamp(latest_mtime, UTC) if latest_mtime is not None else None
    return {
        **db_sizes,
        "vault_size_mb": size_mb(vault_size), "vault_md_count": vault_md_count,
        "generated_size_mb": size_mb(generated_size), "generated_file_count": generated_count,
        "generated_max_files": max_files, "generated_max_total_mb": max_mb,
        "generated_quota_percent": round(100 * max(
            generated_count / max_files, generated_size / (_MIB * max_mb),
        ), 2),
        "backups_size_mb": size_mb(backups_size), "backups_count": backups_count,
        "latest_backup_name": latest_name,
        "latest_backup_at": latest_at.isoformat() if latest_at else None,
        "latest_backup_age_hours": max(0.0, (utc_now(now) - latest_at).total_seconds() / 3600)
        if latest_at else None,
        "offsite_backup": _offsite_backup_status(backup_dir),
        "tool_outputs_size_mb": size_mb(tool_size), "tool_outputs_count": tool_count,
    }


def _host_uptime(system: str, now: datetime) -> float | None:
    if system == "Darwin":
        boot = re.search(r"\bsec\s*=\s*(\d+)", _command("sysctl", "-n", "kern.boottime"))
        return max(0.0, now.timestamp() - int(boot[1])) if boot else None
    try:
        return float(_read_text(Path("/proc/uptime")).split()[0])
    except (ValueError, IndexError):
        return None


def _disk_usage(path: Path) -> dict[str, Any]:
    path = path.absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        total, used, free = shutil.disk_usage(path)
    except OSError:
        return dict(path=str(path), total_gb=None, used_gb=None, free_gb=None, percent=None)
    return {
        "path": str(path), "total_gb": round(total / _GIB, 2),
        "used_gb": round(used / _GIB, 2), "free_gb": round(free / _GIB, 2),
        "percent": _percent(used, total),
    }


class HardwareMonitor:
    def __init__(self) -> None:
        self.started_at = utc_now()
        self._started = monotonic()
        self._lock = Lock()
        self._cpu_ticks: tuple[int, int] | None = None
        self._cpu_percent: float | None = None
        self._history: deque[dict[str, Any]] = deque(maxlen=120)
        self._last_history_at: datetime | None = None

    def sample(
        self, settings: Settings, *, record_history: bool = True, now: datetime | None = None,
    ) -> dict[str, Any]:
        collected_at = utc_now(now)
        ts = collected_at.isoformat()
        system = platform.system()
        memory = (
            read_macos_memory() if system == "Darwin"
            else parse_proc_meminfo(_read_text(Path("/proc/meminfo")))
        )
        memory.update(read_cgroup_memory())
        disk = _disk_usage(settings.data_dir)
        storage = collect_workspace_storage(settings, collected_at)
        cores = os.cpu_count() or 1
        try:
            load_1m, load_5m, load_15m = os.getloadavg()
        except (AttributeError, OSError):
            load_1m = load_5m = load_15m = None

        with self._lock:
            if ticks := parse_proc_stat_cpu(_read_text(Path("/proc/stat"))):
                if self._cpu_ticks is not None:
                    idle_delta = ticks[0] - self._cpu_ticks[0]
                    total_delta = ticks[1] - self._cpu_ticks[1]
                    if total_delta > 0 and 0 <= idle_delta <= total_delta:
                        self._cpu_percent = _percent(total_delta - idle_delta, total_delta)
                self._cpu_ticks = ticks
            cpu_percent = self._cpu_percent
            if record_history and (
                self._last_history_at is None
                or (collected_at - self._last_history_at).total_seconds() >= 15
            ):
                self._history.append(dict(
                    ts=ts, cpu_percent=cpu_percent, ram_percent=memory["ram_percent"],
                    swap_percent=memory["swap_percent"], load_1m=load_1m,
                    disk_percent=disk["percent"],
                ))
                self._last_history_at = collected_at
            history = [dict(point) for point in self._history]

        return {
            "collected_at": ts,
            "host": {
                "hostname": socket.gethostname(), "platform": platform.platform(),
                "python_version": platform.python_version(),
                "uptime_seconds": _host_uptime(system, collected_at),
                "dashboard_uptime_seconds": round(monotonic() - self._started, 2),
                "dashboard_rss_mb": process_rss_mb(),
            },
            "cpu": {
                "cores": cores, "cpu_percent": cpu_percent, "load_1m": load_1m,
                "load_5m": load_5m, "load_15m": load_15m,
                "load_ratio": load_1m / cores if load_1m is not None else None,
            },
            "memory": memory, "disk": disk, "storage": storage, "history": history,
        }
