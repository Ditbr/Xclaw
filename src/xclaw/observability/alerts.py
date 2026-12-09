"""PushPlus delivery and persisted channel outage tracking."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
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
        state = {
            "alerted_for_outage": self.alerted_for_outage,
            "last_alert_at": self.last_alert_at.isoformat() if self.last_alert_at else None,
            "last_reason": self.last_reason,
        }
        temporary = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, delete=False,
            ) as file:
                temporary = Path(file.name)
                json.dump(state, file, ensure_ascii=False)
            os.replace(temporary, self._path)
        except OSError as error:
            logger.warning("Could not save alert state (%s)", sanitize_error(type(error).__name__))
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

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
