"""Process-local telemetry exchanged through atomic runtime snapshots."""

import asyncio
import json
import logging
import os
import re
import socket
import sys
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from typing import Any

from xclaw.config import Settings

CHANNELS = ("feishu", "qq", "onebot")
CHANNEL_LABELS = {
    "feishu": "飞书机器人",
    "qq": "QQ 官方机器人",
    "onebot": "QQ 小号 (OneBot)",
}
_CHAT_TYPES = {
    "qq:group:": "group",
    "qq:c2c:": "private",
    "onebot:group:": "group",
    "onebot:private:": "private",
}
_CREDENTIAL = re.compile(
    r"""(?i)(\b(?:[\w-]*[_-])?(?:token|secret|key|password)["']?\s*[:=]\s*)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s&,;]+)"""
)
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_URL = re.compile(r"""(?i)\b(?:https?|wss?|socks5h?)://[^\s"'<>]+""")
logger = logging.getLogger(__name__)


def classify_channel(chat_id: str) -> str:
    if chat_id.startswith("qq:"):
        return "qq"
    if chat_id.startswith("onebot:"):
        return "onebot"
    return "feishu"


def classify_chat_type(chat_id: str) -> str:
    return next((kind for prefix, kind in _CHAT_TYPES.items() if chat_id.startswith(prefix)),
                "feishu")


def mask_chat_id(chat_id: str) -> str:
    prefix = next((prefix for prefix in _CHAT_TYPES if chat_id.startswith(prefix)), "")
    identifier = chat_id[len(prefix):]
    return prefix + ("..." + identifier[-6:] if len(identifier) > 6 else "***")


def sanitize_error(text: str | Exception | None, max_len: int = 240) -> str | None:
    if text is None:
        return None
    cleaned = _URL.sub("[url redacted]", str(text))
    cleaned = _BEARER.sub("Bearer [redacted]", cleaned)
    cleaned = _CREDENTIAL.sub(r"\g<1>[redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = (cleaned[:max_len - 1].rstrip() + "…") if max_len > 1 else cleaned[:1]
    return cleaned if max_len > 0 and cleaned else None


def utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            return utc_now(datetime.fromisoformat(value))
        except (ValueError, OverflowError):
            pass
    return None


def process_rss_mb() -> float | None:
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/self/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
        except (OSError, ValueError, IndexError):
            pass
    try:
        import resource

        divisor = 1024 ** 2 if sys.platform == "darwin" else 1024
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / divisor
    except (ImportError, OSError, ValueError):
        return None


def _runtime_fields(channel: str, status: str) -> dict[str, Any]:
    return dict(
        channel=channel, display_name=CHANNEL_LABELS[channel], status=status,
        mode=None, with_heartbeat=False, pid=None, hostname=None, started_at=None,
        updated_at=None, uptime_seconds=None, rss_mb=None, active_tasks=0, connected=False,
        reconnect_count=0, last_connected_at=None, last_disconnected_at=None,
        last_message_at=None, messages_received=0, messages_replied=0, errors_count=0,
        last_error=None, last_error_at=None,
    )


class BotRuntimeReporter:
    def __init__(
        self, data_dir: Path, channel: str, *, mode: str = "full",
        with_heartbeat: bool = False, interval_seconds: float = 30.0,
    ) -> None:
        self.path = data_dir / "runtime" / f"bot_{channel}.json"
        self.interval_seconds = interval_seconds
        self._lock = Lock()
        self._write_lock = Lock()
        self._change_events: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._started = monotonic()
        self._attempted_connection = False
        self._state = _runtime_fields(channel, "starting")
        self._state.update(
            mode=mode, with_heartbeat=with_heartbeat, pid=os.getpid(),
            hostname=socket.gethostname(), started_at=utc_now().isoformat(),
        )

    def _notify_change(self) -> None:
        # Called under _lock. Event.set runs on its owning loop, including for SDK threads.
        for loop, changed in self._change_events:
            with suppress(RuntimeError):  # The loop may have closed during shutdown.
                loop.call_soon_threadsafe(changed.set)

    def mark_connecting(self) -> None:
        with self._lock:
            if self._attempted_connection:
                self._state["reconnect_count"] += 1
            self._attempted_connection = True
            self._state.update(status="connecting", connected=False)
            self._notify_change()

    def mark_connected(self) -> None:
        with self._lock:
            self._attempted_connection = True
            self._state.update(
                status="online", connected=True, last_connected_at=utc_now().isoformat(),
            )
            self._notify_change()

    def mark_disconnected(self, reason: str | None = None) -> None:
        with self._lock:
            self._state.update(
                status="degraded" if reason else "connecting",
                connected=False, last_disconnected_at=utc_now().isoformat(),
            )
            if reason:
                self._record_error(reason)
            self._notify_change()

    def mark_offline(self) -> None:
        with self._lock:
            if self._state["connected"]:
                self._state["last_disconnected_at"] = utc_now().isoformat()
            self._state.update(status="offline", connected=False)
            self._notify_change()

    def record_message_received(self) -> None:
        with self._lock:
            self._state["messages_received"] += 1
            self._state["last_message_at"] = utc_now().isoformat()

    def record_message_replied(self) -> None:
        with self._lock:
            self._state["messages_replied"] += 1

    def _record_error(self, error: str | Exception) -> None:
        self._state["errors_count"] += 1
        self._state.update(last_error=sanitize_error(error), last_error_at=utc_now().isoformat())

    def record_error(self, error: str | Exception) -> None:
        with self._lock:
            self._record_error(error)

    def set_active_tasks(self, count: int) -> None:
        with self._lock:
            self._state["active_tasks"] = max(0, count)

    def flush(self) -> None:
        # Serialize snapshots and writes while leaving state updates free of file I/O.
        with self._write_lock:
            with self._lock:
                snapshot = self._state.copy()
            snapshot.update(
                updated_at=utc_now().isoformat(),
                uptime_seconds=round(monotonic() - self._started, 2),
                rss_mb=process_rss_mb(),
            )
            temporary = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent, delete=False,
                ) as file:
                    temporary = Path(file.name)
                    json.dump(snapshot, file, ensure_ascii=False)
                os.replace(temporary, self.path)
                temporary = None
            except OSError:
                logger.warning("Could not write %s bot telemetry", snapshot["channel"])
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        logger.debug("Could not remove temporary bot telemetry")

    async def run_forever(self, active_tasks_fn: Callable[[], int] | None = None) -> None:
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()
        with self._lock:
            self._change_events.add((loop, changed))
        try:
            while True:
                changed.clear()
                if active_tasks_fn is not None:
                    self.set_active_tasks(active_tasks_fn())
                await asyncio.to_thread(self.flush)
                try:
                    async with asyncio.timeout(self.interval_seconds):
                        await changed.wait()
                except TimeoutError:
                    pass
        finally:
            with self._lock:
                self._change_events.remove((loop, changed))
            self.mark_offline()
            self.set_active_tasks(0)
            await asyncio.to_thread(self.flush)


def channel_configured(settings: Settings) -> dict[str, bool]:
    return {
        "feishu": bool(settings.feishu_app_id.strip() and settings.feishu_app_secret.strip()),
        "qq": bool(settings.qq_app_id.strip() and settings.qq_app_secret.strip()),
        "onebot": bool(settings.onebot_ws_url.strip()),
    }


def read_bot_runtimes(
    data_dir: Path, settings: Settings | None = None, *, stale_seconds: int = 120,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    current = utc_now(now)
    configured = channel_configured(settings) if settings is not None else {}
    runtimes = {}
    for channel in CHANNELS:
        fields = _runtime_fields(channel, "not_reported")
        try:
            report = json.loads(
                (data_dir / "runtime" / f"bot_{channel}.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError, RecursionError):
            report = None
        age = None
        status = "not_reported"
        if isinstance(report, dict) and report:
            for key, default in fields.items():
                value = report.get(key)
                if default is None:
                    if type(value) in (str, int) or (
                        type(value) is float and isfinite(value)
                    ):
                        fields[key] = value
                elif type(value) is type(default):
                    fields[key] = value
            fields.update(channel=channel, display_name=CHANNEL_LABELS[channel])
            fields["last_error"] = sanitize_error(fields["last_error"])
            if updated := parse_timestamp(fields["updated_at"]):
                age = max(0.0, (current - updated).total_seconds())
            reported = fields["status"]
            if reported == "offline":
                status = "offline"
            elif age is None or age > stale_seconds:
                status = "stale"
            elif reported in ("online", "connecting", "degraded"):
                status = reported
            else:
                status = "connecting"
        fields.update(
            heartbeat_age_seconds=age,
            alive=age is not None and age <= stale_seconds and status != "offline",
            effective_status=status,
            configured=configured.get(channel),
        )
        runtimes[channel] = fields
    return runtimes
