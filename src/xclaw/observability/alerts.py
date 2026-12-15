"""PushPlus delivery and persisted outage and diagnostic alert tracking."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from xclaw.config import Settings
from xclaw.observability.runtime import parse_timestamp, sanitize_error, utc_now

PUSHPLUS_SEND_URL = "https://www.pushplus.plus/send"
logger = logging.getLogger(__name__)

try:
    BEIJING_TIME = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:
    BEIJING_TIME = timezone(timedelta(hours=8), "Asia/Shanghai")


def _write_alert_state(path: Path, state: dict[str, Any]) -> bool:
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as file:
            temporary = Path(file.name)
            json.dump(state, file, ensure_ascii=False, default=datetime.isoformat)
        os.replace(temporary, path)
    except OSError as error:
        logger.warning("Could not save alert state (%s)", sanitize_error(type(error).__name__))
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    return True


class PushPlusNotifier:
    def __init__(
        self, token: str, *, channel: str = "wechat", topic: str = "",
        endpoint: str = PUSHPLUS_SEND_URL, timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = token
        self._channel = channel
        self._topic = topic
        self._endpoint = endpoint
        self._timeout_seconds = timeout_seconds
        self._client = client

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    async def send(self, title: str, content: str, *, template: str = "markdown") -> bool:
        if not self.enabled:
            return False

        payload = {
            "token": self._token, "title": title, "content": content,
            "template": template, "channel": self._channel,
        }
        if self._topic:
            payload["topic"] = self._topic
        try:
            if self._client is None:
                async with httpx.AsyncClient(
                    timeout=self._timeout_seconds, trust_env=False,
                ) as client:
                    response = await client.post(self._endpoint, json=payload)
            else:
                response = await self._client.post(self._endpoint, json=payload)
            if response.status_code != 200:
                return False
            body = response.json()
            return isinstance(body, dict) and body.get("code") == 200
        except (httpx.HTTPError, ValueError, OSError) as error:
            # Exception messages can include request credentials or server response text.
            logger.warning("PushPlus delivery failed (%s)", sanitize_error(type(error).__name__))
            return False


class OfflineAlertTracker:
    def __init__(
        self, notifier: PushPlusNotifier, *, data_dir: Path, channel: str = "onebot",
        display_name: str = "QQ 小号 (OneBot)", grace_seconds: float = 30.0,
        cooldown_seconds: float = 3600.0, now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._notifier = notifier
        self._path = data_dir / "runtime" / f"alert_{channel}.json"
        self._display_name = display_name.removesuffix(" (OneBot)")
        self._grace_seconds = grace_seconds
        self._cooldown_seconds = cooldown_seconds
        self._now_fn = now_fn if now_fn is not None else utc_now
        self._lock = asyncio.Lock()
        self.offline_since: datetime | None = None
        self.alerted_for_outage = False
        self.last_alert_at: datetime | None = None
        self.last_reason = ""
        self._load_state()

    def _load_state(self) -> None:
        try:
            state = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return
        if isinstance(state, dict):
            self.alerted_for_outage = state.get("alerted_for_outage") is True
            self.last_alert_at = parse_timestamp(state.get("last_alert_at"))
            reason = state.get("last_reason")
            if isinstance(reason, str):
                self.last_reason = sanitize_error(reason) or ""

    def _persist_state(self) -> None:
        _write_alert_state(self._path, {
            "alerted_for_outage": self.alerted_for_outage,
            "last_alert_at": self.last_alert_at,
            "last_reason": self.last_reason,
        })

    async def note_online(self) -> bool:
        async with self._lock:
            offline_since = self.offline_since
            self.offline_since = None
            if not self.alerted_for_outage:
                return False
            now = utc_now(self._now_fn())
            content = f"- 恢复时间（北京时间）：{now.astimezone(BEIJING_TIME):%Y-%m-%d %H:%M:%S}"
            if offline_since is not None:
                duration = max(0, int((now - offline_since).total_seconds()))
                content += f"\n- 离线时长：{duration} 秒"
            await self._notifier.send(f"✅ Xclaw 恢复通知：{self._display_name}已重新上线", content)
            self.alerted_for_outage = False
            self._persist_state()
            return True

    async def note_offline(self, reason: str = "") -> bool:
        async with self._lock:
            now = utc_now(self._now_fn())
            if self.offline_since is None:
                self.offline_since = now
            self.last_reason = sanitize_error(reason) or ""
            return await self._check_offline(now, self.offline_since)

    async def check(self) -> bool:
        async with self._lock:
            if self.offline_since is None:
                return False
            return await self._check_offline(utc_now(self._now_fn()), self.offline_since)

    async def _check_offline(self, now: datetime, offline_since: datetime) -> bool:
        duration = (now - offline_since).total_seconds()
        if duration < self._grace_seconds:
            return False
        if self.alerted_for_outage and not (
            self._cooldown_seconds > 0
            and self.last_alert_at is not None
            and (now - self.last_alert_at).total_seconds() >= self._cooldown_seconds
        ):
            return False

        content = (
            f"- 告警时间（北京时间）：{now.astimezone(BEIJING_TIME):%Y-%m-%d %H:%M:%S}\n"
            f"- 离线时长：{int(duration)} 秒\n"
            f"- 原因：{self.last_reason or '未知'}\n\n"
            "如需重新登录，请打开 NapCat WebUI 并重新扫码。"
        )
        if not await self._notifier.send(f"⚠️ Xclaw 告警：{self._display_name}已下线", content):
            return False
        self.alerted_for_outage = True
        self.last_alert_at = now
        self._persist_state()
        return True


def build_onebot_alert_tracker(settings: Settings) -> OfflineAlertTracker | None:
    token = settings.pushplus_token.strip()
    if not token:
        return None
    notifier = PushPlusNotifier(
        token, channel=settings.pushplus_channel, topic=settings.pushplus_topic,
    )
    return OfflineAlertTracker(
        notifier, data_dir=settings.data_dir, grace_seconds=settings.onebot_offline_alert_seconds,
        cooldown_seconds=settings.onebot_alert_cooldown_seconds,
    )


_SEVERITY_RANK = {"warning": 1, "critical": 2}
_DIAGNOSTIC_METRICS = {
    "p50_latency_ms": ("中位延迟", ".1f", " ms"),
    "second_max_latency_ms": ("次慢调用", ".1f", " ms"),
    "available_mb": ("可用内存", ".1f", " MB"),
    "percent": ("使用率", ".1f", "%"),
    "ratio": ("每核负载", ".2f", ""),
    "count": ("数量", "g", ""),
    "total_count": ("累计次数", "g", ""),
    "rate": ("错误率", ".1%", ""),
    "calls": ("调用次数", "g", ""),
    "latency_ms": ("延迟", ".1f", " ms"),
    "threshold_ms": ("警告阈值", ".1f", " ms"),
    "age_minutes": ("距上次完成", ".1f", " 分钟"),
    "max_age_minutes": ("间隔上限", "g", " 分钟"),
    "age_hours": ("距上次备份", ".1f", " 小时"),
    "size_mb": ("大小", ".1f", " MB"),
    "coverage": ("向量覆盖率", ".1%", ""),
    "searchable_chunks": ("可搜索分块", "g", ""),
}


def _diagnostic_details(details: dict[str, Any]) -> str | None:
    metrics = []
    for key, (label, precision, unit) in _DIAGNOSTIC_METRICS.items():
        value = details.get(key)
        if type(value) in (int, float):
            metrics.append(f"{label} {value:{precision}}{unit}")
    for key, label in (
        ("status", "状态"), ("name", "端点"), ("last_error", "最近错误"), ("error", "错误"),
    ):
        value = details.get(key)
        if isinstance(value, str) and (cleaned := sanitize_error(value)):
            metrics.append(f"{label} {cleaned}")
    return sanitize_error(" · ".join(metrics))


@dataclass(frozen=True)
class _DiagnosticAlertState:
    first_seen_at: datetime
    severity: str
    title: str
    details: str | None = None
    suggestion: str | None = None
    alerted: bool = False
    alerted_severity: str | None = None
    last_alert_at: datetime | None = None
    pending_recovery: bool = False
    recovered_at: datetime | None = None
    duration_seconds: int = 0


class DiagnosticAlertTracker:
    def __init__(
        self, notifier: PushPlusNotifier, *, data_dir: Path, grace_seconds: float = 60.0,
        cooldown_seconds: float = 0.0, min_severity: Literal["warning", "critical"] = "warning",
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._notifier = notifier
        self._path = data_dir / "runtime" / "alert_diagnostics.json"
        self._grace_seconds = grace_seconds
        self._cooldown_seconds = cooldown_seconds
        self._min_rank = _SEVERITY_RANK[min_severity]
        self._now_fn = now_fn if now_fn is not None else utc_now
        self._lock = asyncio.Lock()
        self._state = self._load_state()
        self._persisted_state = self._state.copy()

    def _load_state(self) -> dict[str, _DiagnosticAlertState]:
        try:
            saved = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(saved, dict):
            return {}

        tracked = {}
        for check_id, record in saved.items():
            if not isinstance(record, dict):
                continue
            first_seen = parse_timestamp(record.get("first_seen_at"))
            severity = record.get("severity")
            if first_seen is None or severity not in ("warning", "critical"):
                continue
            duration = record.get("duration_seconds")
            tracked[check_id] = _DiagnosticAlertState(
                first_seen_at=first_seen, severity=severity,
                title=sanitize_error(record.get("title")) or "诊断检查",
                details=sanitize_error(record.get("details")),
                suggestion=sanitize_error(record.get("suggestion")),
                alerted=record.get("alerted") is True,
                alerted_severity=record.get("alerted_severity"),
                last_alert_at=parse_timestamp(record.get("last_alert_at")),
                pending_recovery=record.get("pending_recovery") is True,
                recovered_at=parse_timestamp(record.get("recovered_at")),
                duration_seconds=max(0, duration) if type(duration) is int else 0,
            )
        return tracked

    def _persist_state(self) -> None:
        if self._state == self._persisted_state:
            return
        records = {check_id: asdict(state) for check_id, state in self._state.items()}
        if _write_alert_state(self._path, records):
            self._persisted_state = self._state.copy()

    def _should_alert(self, state: _DiagnosticAlertState, now: datetime) -> bool:
        if (now - state.first_seen_at).total_seconds() < self._grace_seconds:
            return False
        return (
            not state.alerted
            or (state.severity == "critical" and state.alerted_severity != "critical")
            or (
                self._cooldown_seconds > 0 and state.last_alert_at is not None
                and (now - state.last_alert_at).total_seconds() >= self._cooldown_seconds
            )
        )

    async def process(self, diagnostics: dict[str, Any]) -> dict[str, int]:
        async with self._lock:
            now = utc_now(self._now_fn())
            issues = diagnostics.get("issues", [])
            active = {
                check["id"]: check for check in issues
                if _SEVERITY_RANK.get(check.get("severity"), 0) >= self._min_rank
            }
            to_alert = {}
            to_recover = {}
            for check_id, check in active.items():
                severity = check["severity"]
                title = sanitize_error(check.get("title")) or "诊断检查"
                previous = self._state.get(check_id) or _DiagnosticAlertState(now, severity, title)
                state = replace(
                    previous, severity=severity, title=title,
                    details=_diagnostic_details(check.get("details") or {})
                    or sanitize_error(check.get("message")),
                    suggestion=sanitize_error(check.get("suggestion")),
                    pending_recovery=False, recovered_at=None, duration_seconds=0,
                )
                self._state[check_id] = state
                if self._should_alert(state, now):
                    to_alert[check_id] = state

            for check_id in tuple(self._state):
                if check_id in active:
                    continue
                state = self._state[check_id]
                if not (state.alerted or state.pending_recovery):
                    del self._state[check_id]
                    continue
                if not state.pending_recovery:
                    state = replace(
                        state, pending_recovery=True, recovered_at=now,
                        duration_seconds=max(0, int((now - state.first_seen_at).total_seconds())),
                    )
                    self._state[check_id] = state
                to_recover[check_id] = state

            self._persist_state()
            result = {"alerted": 0, "recovered": 0}
            score = sanitize_error(str(diagnostics.get("score", "—")), max_len=16) or "—"
            if to_alert and await self._send_alerts(
                list(to_alert.values()), diagnostics, score, now,
            ):
                for check_id, state in to_alert.items():
                    self._state[check_id] = replace(
                        state, alerted=True, alerted_severity=state.severity, last_alert_at=now,
                    )
                self._persist_state()
                result["alerted"] = len(to_alert)
            if to_recover and await self._send_recoveries(
                list(to_recover.values()), score, len(issues), now,
            ):
                for check_id in to_recover:
                    del self._state[check_id]
                self._persist_state()
                result["recovered"] = len(to_recover)
            return result

    async def _send_alerts(
        self, states: list[_DiagnosticAlertState], diagnostics: dict[str, Any], score: str,
        now: datetime,
    ) -> bool:
        critical_batch = any(state.severity == "critical" for state in states)
        prefix = "🚨 Xclaw 严重告警" if critical_batch else "⚠️ Xclaw 面板警告"
        label = "异常" if critical_batch else "警告"
        subject = (
            states[0].title if len(states) == 1 else f"{len(states)} 项{label}（健康分 {score}）"
        )
        counts = diagnostics.get("summary")
        if counts is None:
            issues = diagnostics.get("issues", [])
            counts = {level: sum(issue.get("severity") == level for issue in issues)
                      for level in _SEVERITY_RANK}
        critical = sanitize_error(str(counts.get("critical", 0)), max_len=16)
        warning = sanitize_error(str(counts.get("warning", 0)), max_len=16)
        lines = [
            f"- 告警时间（北京时间）：{now.astimezone(BEIJING_TIME):%Y-%m-%d %H:%M:%S}",
            f"- 当前健康分：{score} / 100（严重 {critical} · 警告 {warning}）",
        ]
        for state in states:
            icon = "🚨 严重" if state.severity == "critical" else "⚠️ 警告"
            lines.extend(("", f"**{icon} · {state.title}**"))
            if state.details:
                lines.append(f"- {state.details}")
            if state.suggestion:
                lines.append(f"- 建议：{state.suggestion}")
        return await self._notifier.send(f"{prefix}：{subject}", "\n".join(lines))

    async def _send_recoveries(
        self, states: list[_DiagnosticAlertState], score: str, remaining: int, now: datetime,
    ) -> bool:
        subject = (
            states[0].title if len(states) == 1 else f"{len(states)} 项已恢复正常（健康分 {score}）"
        )
        recovered_at = max(state.recovered_at or now for state in states).astimezone(BEIJING_TIME)
        lines = [
            f"- 恢复时间（北京时间）：{recovered_at:%Y-%m-%d %H:%M:%S}",
            f"- 当前健康分：{score} / 100（剩余待处理问题 {remaining} 项）",
            "",
        ]
        for state in states:
            minutes, seconds = divmod(state.duration_seconds, 60)
            duration = f"{minutes} 分 {seconds} 秒" if minutes else f"{seconds} 秒"
            lines.append(f"- {state.title}（持续 {duration}）")
        return await self._notifier.send(f"✅ Xclaw 告警恢复：{subject}", "\n".join(lines))


def build_diagnostic_alert_tracker(settings: Settings) -> DiagnosticAlertTracker | None:
    token = settings.pushplus_token.strip()
    if not settings.dashboard_alert_enabled or not token:
        return None
    notifier = PushPlusNotifier(
        token, channel=settings.pushplus_channel, topic=settings.pushplus_topic,
    )
    return DiagnosticAlertTracker(
        notifier, data_dir=settings.data_dir, grace_seconds=settings.dashboard_alert_grace_seconds,
        cooldown_seconds=settings.dashboard_alert_cooldown_seconds,
        min_severity=settings.dashboard_alert_min_severity,
    )


async def run_diagnostic_alert_loop(
    tracker: DiagnosticAlertTracker, evaluate_fn: Callable[[], Awaitable[dict[str, Any]]], *,
    interval_seconds: float, startup_delay_seconds: float = 15.0,
) -> None:
    if startup_delay_seconds > 0:
        await asyncio.sleep(startup_delay_seconds)
    while True:
        try:
            diagnostics = await evaluate_fn()
            await tracker.process(diagnostics)
        except Exception as error:
            logger.warning("Dashboard diagnostic alert poll failed (%s)",
                           sanitize_error(type(error).__name__))
        await asyncio.sleep(interval_seconds)
