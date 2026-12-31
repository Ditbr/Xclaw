"""Whitelisted dashboard remediation and its local audit log."""

import asyncio
import fcntl
import json
import logging
import os
import re
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from stat import S_ISREG
from time import perf_counter
from typing import Any, BinaryIO, Literal
from unicodedata import category
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, field_validator

from xclaw.channels.onebot_requests import clean_napcat_cache
from xclaw.channels.onebot_transport import OneBotActionError, request_onebot_action
from xclaw.config import Settings, has_api_key, load_effective_sources
from xclaw.models import SourceConfig
from xclaw.network_policy import (
    NETWORK_POLICY_KEY,
    ProxyPool,
    llm_uses_dedicated_proxy,
    pool_endpoint,
    resolve_outbound_route_async,
)
from xclaw.observability.alerts import BEIJING_TIME, PushPlusNotifier
from xclaw.observability.controls import BotControlsPolicy, update_bot_controls
from xclaw.observability.queries import LATENCY_BASELINE_KEY, pipeline_health
from xclaw.observability.runtime import parse_timestamp, sanitize_error, utc_now
from xclaw.pipeline.errors import HeartbeatBusy
from xclaw.pipeline.watchlist import compute_next_run
from xclaw.storage import OFFSITE_STATUS_FILENAME
from xclaw.storage.db import Database

logger = logging.getLogger(__name__)


def create_default_registry(settings: Settings):
    from xclaw.collectors.registry import create_default_registry as create

    return create(settings)


def configured_embeddings(settings: Settings, db: Database):
    from xclaw.llm.embeddings import configured_embeddings as configure

    return configure(settings, db)


_ACTIONS_DISABLED = "未开启一键修复（需在服务端设置 XCLAW_DASHBOARD_ENABLE_ACTIONS=true）"
_TOKEN_REQUIRED = "启用一键修复必须同时配置非空的 XCLAW_DASHBOARD_TOKEN"
_AUDIT_ROTATE_AT = 250
_AUDIT_KEEP = 200
_AUDIT_MAX_BYTES = 512 * 1024
_SYNC_JSON_MAX_BYTES = 4096
_SYNC_REQUEST = "offsite_sync_request.json"
_SYNC_RESULT = "offsite_sync_result.json"
_SYNC_SCRIPT_FAILED = "异地加密同步脚本执行失败，请检查宿主机备份同步日志。"
_HTTP_PORTS = {"http": 80, "https": 443}
_PROXY_PORTS = {**_HTTP_PORTS, "socks5": 1080, "socks5h": 1080}


@dataclass(frozen=True)
class ActionSpec:
    label: str
    description: str
    checks: tuple[str, ...]
    confirm: str | None = None


_ACTIONS = {
    "collect_stale_sources": ActionSpec(
        "重采过期信源",
        "对超过 24 小时未成功采集或最近报错的启用信源立即执行一次采集",
        ("stale_sources",),
    ),
    "backfill_vectors": ActionSpec(
        "补齐缺失向量",
        "为当前缺少嵌入向量的知识库分块补齐向量索引",
        ("vector_coverage",),
    ),
    "reset_failed_items": ActionSpec(
        "重置失败条目",
        "将状态为 failed 的原始条目重置为待评分状态，纳入下次心跳重试",
        ("failed_raw_items",),
    ),
    "create_backup": ActionSpec(
        "立即创建备份",
        "清理过期遥测并在线生成最新 SQLite 与 Vault 热备归档",
        ("backup_freshness",),
    ),
    "sync_offsite_backup": ActionSpec(
        "一键异地加密同步",
        "将最新本地热备归档使用 AES-256-CBC 加密并推送至远端备份分支",
        ("backup_freshness",),
        "确认将最新本地热备归档加密并同步至远端备份分支？",
    ),
    "send_test_alert": ActionSpec(
        "发送 PushPlus 测试通知",
        "向已配置的 PushPlus 通道发送一条脱敏测试通知，验证告警链路可达性",
        (),
    ),
    "checkpoint_wal": ActionSpec(
        "执行 WAL Checkpoint",
        "触发 SQLite WAL TRUNCATE 检查点以回收已提交日志空间",
        ("sqlite_wal",),
    ),
    "clean_napcat_cache": ActionSpec(
        "清理 NapCat 缓存",
        "通过 OneBot 清理 NapCat 的临时图片、语音、文件与日志缓存",
        ("disk",),
    ),
    "trigger_heartbeat": ActionSpec(
        "续跑 / 触发心跳",
        "在后台断点续跑最近未完成流水线，或立即触发一轮新心跳采集与精读",
        ("heartbeat_freshness", "stuck_runs"),
        "确认在后台启动心跳流水线（若存在中断检查点将优先断点续跑）？",
    ),
    "probe_llm_latency": ActionSpec(
        "探活模型与代理延迟",
        "零 Token 实测代理与 L1/L2 上游模型接口可达性与响应延迟，确认当前链路是否恢复",
        ("llm_chat_latency", "llm_latency"),
    ),
    "reset_latency_baseline": ActionSpec(
        "探活确认并重置 p95 窗口",
        "先探活代理与上游模型接口；确认链路正常后记录基线时间，"
        "使 24h p95 告警仅评估此后新请求（不删除任何历史 Trace）",
        ("llm_chat_latency", "llm_latency"),
        "确认先探活上游链路并在确认正常后重置 p95 延迟告警窗口（不会删除任何历史 Trace）？",
    ),
}


def action_capability(settings: Settings) -> tuple[bool, str | None]:
    if not settings.dashboard_enable_actions:
        return False, _ACTIONS_DISABLED
    if not settings.dashboard_token.strip():
        return False, _TOKEN_REQUIRED
    return True, None


def list_actions(settings: Settings, *, check_id: str | None = None) -> list[dict[str, Any]]:
    available, reason = action_capability(settings)
    return [
        {
            "id": action_id, "label": spec.label, "description": spec.description,
            "available": available, "disabled_reason": reason, "confirm": spec.confirm,
        }
        for action_id, spec in _ACTIONS.items()
        if check_id is None or check_id in spec.checks
    ]


def actions_for_check(check_id: str, settings: Settings) -> list[dict[str, Any]]:
    return list_actions(settings, check_id=check_id)


class UnknownActionError(LookupError):
    """An action ID is outside the dashboard whitelist."""


class ActionPreconditionError(RuntimeError):
    """The workspace is missing a prerequisite for this action."""


class ActionConflictError(RuntimeError):
    """Another action or pipeline is using the workspace."""


class ActionExecutionError(RuntimeError):
    """The action could not be completed."""


class WatchJobUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_label: str | None = None
    enabled: bool | None = None

    @field_validator("owner_label")
    @classmethod
    def normalize_owner_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in value):
            raise ValueError("归属标签不能包含换行或控制字符。")
        label = value.strip()
        if len(label) > 80:
            raise ValueError("归属标签不能超过 80 个字符。")
        return label or None


@dataclass(frozen=True)
class ActionOutcome:
    status: Literal["started", "completed", "noop", "failed"]
    summary: str
    details: dict[str, str | int | float | bool | None]


@dataclass(frozen=True)
class _LLMProbeResult:
    probed_targets: str
    proxy_latency_ms: float | None
    upstream_latency_ms: float | None
    errors: tuple[str, ...] = ()


def _probe_address(url: str, default_ports: dict[str, int], error_message: str) -> tuple[str, int]:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port if parsed.port is not None else default_ports.get(parsed.scheme)
        if (
            parsed.scheme in default_ports and host and port
            and not re.search(r"[\s\x00-\x1f]", url)
        ):
            httpx.URL(url)
            return host, port
    except (ValueError, httpx.InvalidURL):
        pass
    raise ActionPreconditionError(error_message)


async def _probe_llm_upstream(
    settings: Settings, timeout: float = 8.0, db: Database | None = None,
) -> _LLMProbeResult:
    targets: dict[tuple[str, str], list[str]] = {}
    for label, base_url, api_key in (
        ("l1", settings.l1_base_url, settings.l1_api_key),
        ("l2", settings.l2_base_url, settings.l2_api_key),
    ):
        if has_api_key(api_key):
            _probe_address(base_url, _HTTP_PORTS, "上游模型接口地址配置无效，无法执行探活。")
            targets.setdefault((base_url.rstrip("/"), api_key.strip()), []).append(label)
    if not targets:
        raise ActionPreconditionError(
            "未配置 XCLAW_L1_API_KEY 或 XCLAW_L2_API_KEY，无法探活上游模型服务。"
        )

    probed_targets = ",".join("/".join(labels) for labels in targets.values())
    proxy_url = settings.llm_proxy_url.strip()
    if not llm_uses_dedicated_proxy(settings):
        route = await resolve_outbound_route_async(settings, db)
        if route.selected:
            proxy_url = route.proxy_url
    proxy_latency_ms = None
    if proxy_url:
        host, port = _probe_address(proxy_url, _PROXY_PORTS, "代理地址配置无效，无法执行探活。")
        started = perf_counter()
        try:
            async with asyncio.timeout(3.0):
                _, writer = await asyncio.open_connection(host, port)
                proxy_latency_ms = round((perf_counter() - started) * 1000, 1)
                writer.close()
        except (OSError, TimeoutError) as error:
            return _LLMProbeResult(
                probed_targets, None, None, (f"代理 TCP {type(error).__name__}",),
            )

    errors = []
    upstream_latency_ms = 0.0
    try:
        async with httpx.AsyncClient(
            proxy=proxy_url or None, timeout=timeout, trust_env=False, follow_redirects=False,
        ) as client:
            for (base_url, api_key), labels in targets.items():
                label = "/".join(labels)
                started = perf_counter()
                try:
                    # Keep the Bearer header even if the URL contains credentials.
                    response = await client.get(
                        f"{base_url}/models", headers={"Authorization": f"Bearer {api_key}"},
                        auth=httpx.Auth(),
                    )
                    status = response.status_code
                    if not (200 <= status < 300 or status in (404, 405)):
                        errors.append(f"{label} HTTP {status}")
                except (httpx.HTTPError, TimeoutError, OSError) as error:
                    errors.append(f"{label} {type(error).__name__}")
                upstream_latency_ms = max(upstream_latency_ms, (perf_counter() - started) * 1000)
    except ImportError as error:
        return _LLMProbeResult(probed_targets, proxy_latency_ms, None, (type(error).__name__,))

    probe_limit_ms = min(15_000.0, settings.dashboard_chat_p95_warning_ms)
    if upstream_latency_ms > probe_limit_ms:
        errors.append(f"上游延迟 {upstream_latency_ms:.1f} ms 超过上限 {probe_limit_ms:.1f} ms")
    return _LLMProbeResult(
        probed_targets, proxy_latency_ms, round(upstream_latency_ms, 1), tuple(errors),
    )


@contextmanager
def _open_sync_directory(data_dir: Path, name: str, *, create: bool = False) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    workspace = os.open(data_dir, flags)
    try:
        if create:
            with suppress(FileExistsError):
                os.mkdir(name, 0o700, dir_fd=workspace)
        directory = os.open(name, flags, dir_fd=workspace)
    finally:
        os.close(workspace)
    try:
        yield directory
    finally:
        os.close(directory)


def _read_sync_json(directory: int, name: str) -> dict[str, Any]:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Off-site sync JSON must be a regular file with one link")
        data = file.read(_SYNC_JSON_MAX_BYTES + 1)
    if len(data) > _SYNC_JSON_MAX_BYTES:
        return {}
    try:
        result = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def _publish_sync_request(directory: int, request_id: str) -> None:
    fcntl.flock(directory, fcntl.LOCK_EX)
    try:
        if _read_sync_json(directory, _SYNC_REQUEST).get("request_id"):
            raise ActionPreconditionError("已有宿主机异地同步请求待处理，请稍候再试。")
        _read_sync_json(directory, _SYNC_RESULT)
        temporary = f".offsite-sync-{request_id}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                os.fchmod(fd, 0o600)
                json.dump({"request_id": request_id, "requested_at": utc_now().isoformat()}, file)
            os.replace(temporary, _SYNC_REQUEST, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)
    finally:
        fcntl.flock(directory, fcntl.LOCK_UN)


def _clean_sync_request(directory: int, request_id: str) -> None:
    with suppress(OSError):
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            if _read_sync_json(directory, _SYNC_REQUEST).get("request_id") == request_id:
                os.unlink(_SYNC_REQUEST, dir_fd=directory)
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)


def _has_backup_archive(directory: Path) -> bool:
    try:
        with (
            _open_sync_directory(directory.parent, directory.name) as fd,
            os.scandir(fd) as entries,
        ):
            return any(
                fnmatchcase(entry.name, "xclaw-backup-*.tar.gz")
                and entry.is_file(follow_symlinks=False)
                for entry in entries
            )
    except OSError:
        return False


class ActionAuditLog:
    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "runtime" / "dashboard_actions.jsonl"

    @contextmanager
    def _directory(self, *, writing: bool) -> Iterator[int]:
        if writing:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        workspace = os.open(self.path.parent.parent, flags)
        try:
            directory = os.open(self.path.parent.name, flags, dir_fd=workspace)
        finally:
            os.close(workspace)
        try:
            # Lock the directory inode so readers and writers coordinate across rotation.
            fcntl.flock(directory, fcntl.LOCK_EX if writing else fcntl.LOCK_SH)
            yield directory
        finally:
            os.close(directory)

    @contextmanager
    def _open(self, directory: int, *, writing: bool) -> Iterator[BinaryIO]:
        flags = os.O_NOFOLLOW | os.O_NONBLOCK
        flags |= os.O_RDWR | os.O_APPEND | os.O_CREAT if writing else os.O_RDONLY
        fd = os.open(self.path.name, flags, 0o600, dir_fd=directory)
        with os.fdopen(fd, "a+b" if writing else "rb") as file:
            info = os.fstat(fd)
            if not S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Dashboard action audit must be a regular file with one link")
            if writing:
                os.fchmod(fd, 0o600)
            yield file

    @staticmethod
    def _tail(file: BinaryIO) -> tuple[list[bytes], bool, bool]:
        offset = max(0, file.seek(0, os.SEEK_END) - _AUDIT_MAX_BYTES)
        file.seek(offset)
        data = file.read(_AUDIT_MAX_BYTES)
        if offset:
            data = data.partition(b"\n")[2]
        return data.splitlines(), bool(offset), bool(data and not data.endswith(b"\n"))

    def _rotate(self, directory: int, lines: list[bytes], entry: bytes) -> None:
        temporary = f".dashboard-actions-{uuid4().hex}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as file:
                os.fchmod(fd, 0o600)
                file.write(b"\n".join(lines[-(_AUDIT_KEEP - 1):] + [entry]))
            os.replace(temporary, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)

    def append(
        self, action_id: str, invocation_id: str, outcome: ActionOutcome,
        *, error: str | None = None, label: str | None = None,
    ) -> None:
        entry = {
            "timestamp": utc_now().isoformat(),
            "action_id": action_id,
            "invocation_id": invocation_id,
            "label": _ACTIONS[action_id].label if label is None else label,
            "status": outcome.status,
            "summary": sanitize_error(outcome.summary),
            "details": {
                key: sanitize_error(value) if isinstance(value, str) else value
                for key, value in outcome.details.items()
            },
        }
        if error is not None:
            entry["error"] = sanitize_error(error)
        line = json.dumps(entry, ensure_ascii=False).encode() + b"\n"
        with (
            self._directory(writing=True) as directory,
            self._open(directory, writing=True) as file,
        ):
            lines, truncated, unfinished = self._tail(file)
            if truncated or len(lines) >= _AUDIT_ROTATE_AT:
                self._rotate(directory, lines, line)
            else:
                file.write((b"\n" if unfinished else b"") + line)

    def read_recent_audit(self, limit: int = 15) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        try:
            with (
                self._directory(writing=False) as directory,
                self._open(directory, writing=False) as file,
            ):
                lines, _, _ = self._tail(file)
        except OSError:
            return []
        entries = []
        for line in reversed(lines):
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    continue
                json.dumps(entry, ensure_ascii=False, allow_nan=False).encode()
            except (ValueError, RecursionError):
                continue
            entries.append(entry)
            if len(entries) >= limit:
                break
        return entries


def persist_bot_controls(
    settings: Settings, action_id: str, label: str,
    update: Callable[[BotControlsPolicy], BotControlsPolicy | None],
) -> str:
    summary = ""

    def audited_update(current: BotControlsPolicy) -> BotControlsPolicy | None:
        nonlocal summary
        policy = update(current)
        before = current.model_dump()
        after = (policy or BotControlsPolicy()).model_dump()
        changed = sum(before[key] != value for key, value in after.items())
        summary = f"{label}，变更 {changed} 项。"
        outcome = ActionOutcome("completed", summary, {
            "changed_fields": changed,
            "paused_channel_count": len(after["paused_channels"]),
            "onebot_mode_overridden": after["onebot_mode_override"] is not None,
            "controls_apply_to_admins": after["controls_apply_to_admins"],
            "auto_retry_enabled": after["auto_retry_enabled"],
            "auto_retry_ttl_minutes": after["auto_retry_ttl_minutes"],
            "auto_retry_allow_qq_proactive": after["auto_retry_allow_qq_proactive"],
            "media_admin_only": after["media_admin_only"],
            "qq_group_help_enabled": after["qq_group_help_enabled"],
            "qq_private_help_enabled": after["qq_private_help_enabled"],
            "chat_rate_limit_enabled": after["chat_rate_limit_per_hour"] > 0,
            "media_daily_limit_enabled": after["media_daily_limit"] > 0,
            "group_user_rule_count": len(after["group_user_rules"]),
            "private_user_rule_count": len(after["private_user_rules"]),
        })
        ActionAuditLog(settings.data_dir).append(action_id, uuid4().hex, outcome, label=label)
        return policy

    update_bot_controls(Database(settings.db_path), audited_update)
    return summary


def persist_network_policy(settings: Settings, pool: ProxyPool | None) -> str:
    if pool is not None and pool != "direct" and not pool_endpoint(settings, pool):
        raise ActionPreconditionError(f"代理池 {pool} 尚未配置本地入口。")
    summary = ""

    def audited_update(current: str | None) -> str | None:
        nonlocal summary
        before = current or "legacy"
        after = pool or "legacy"
        changed = before != after
        summary = (
            f"外部代理池已切换为 {after}。" if changed else "外部代理池设置无需更新。"
        )
        outcome = ActionOutcome("completed" if changed else "noop", summary, {
            "from_pool": before, "to_pool": after, "changed": changed,
        })
        ActionAuditLog(settings.data_dir).append(
            "update_network_policy" if pool is not None else "reset_network_policy",
            uuid4().hex, outcome,
            label="更新外部代理池" if pool is not None else "恢复默认外网访问",
        )
        return pool

    Database(settings.db_path).update_app_setting(NETWORK_POLICY_KEY, audited_update)
    return summary


def persist_watch_job_update(
    settings: Settings, job_id: int, body: WatchJobUpdateRequest,
) -> str | None:
    db = Database(settings.db_path)
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("PRAGMA table_info(watch_jobs)").fetchone():
            return None
        job = db.get_watch_job(job_id, conn=conn)
        if job is None:
            return None

        next_run_at = None
        if body.enabled is True:
            current = utc_now()
            previous = parse_timestamp(job["next_run_at"])
            if previous is None or previous < current:
                try:
                    next_run_at = compute_next_run(
                        job["schedule_kind"], job["schedule_value"], job["timezone"], after=current,
                    ).isoformat()
                except (ValueError, OverflowError) as error:
                    message = (
                        "一次性任务已过期或时间无效，无法恢复。"
                        if job["schedule_kind"] == "once"
                        else "无法计算下一次运行时间，请检查任务的日程和时区。"
                    )
                    raise ActionPreconditionError(message) from error

        owner_updated = "owner_label" in body.model_fields_set
        if owner_updated:
            db.update_watch_job_owner(job_id, body.owner_label, conn=conn)
        if body.enabled is not None:
            db.set_watch_job_enabled(job_id, body.enabled, next_run_at=next_run_at, conn=conn)

        updated = owner_updated or body.enabled is not None
        summary = f"已更新定时任务 #{job_id}。" if updated else f"定时任务 #{job_id} 无需更新。"
        outcome = ActionOutcome("completed" if updated else "noop", summary, {
            "job_id": job_id,
            "owner_label_updated": owner_updated,
            "enabled": body.enabled,
            "next_run_recomputed": next_run_at is not None,
        })
        ActionAuditLog(settings.data_dir).append(
            "update_watch_job", uuid4().hex, outcome, label="更新定时任务",
        )
    return summary


class DashboardActionRunner:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._audit = ActionAuditLog(settings.data_dir)
        self._schema_ready = False
        self._running_action: str | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None

    @property
    def running_action(self) -> str | None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return "trigger_heartbeat"
        return self._running_action

    def recent_audit(self, limit: int = 15) -> list[dict[str, Any]]:
        return self._audit.read_recent_audit(limit)

    async def aclose(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._heartbeat_task

    async def run(self, action_id: str) -> dict[str, Any]:
        spec = _ACTIONS.get(action_id)
        if spec is None:
            raise UnknownActionError("未知修复动作。")
        invocation_id = uuid4().hex
        if self.running_action is not None:
            error = ActionConflictError("已有修复动作正在执行，请稍候再试。")
            self._record_failure(action_id, invocation_id, str(error))
            raise error

        if action_id == "trigger_heartbeat":
            started = asyncio.get_running_loop().create_future()
            task = self._heartbeat_task = asyncio.create_task(
                self._run_heartbeat(invocation_id, started)
            )
            await asyncio.wait((started, task), return_when=asyncio.FIRST_COMPLETED)
            if not started.done():
                raise ActionExecutionError("心跳流水线已停止。")
            outcome = started.result()
            if isinstance(outcome, (ActionConflictError, ActionExecutionError)):
                raise outcome
        else:
            self._running_action = action_id
            try:
                outcome = await self._execute(action_id)
            except (ActionPreconditionError, ActionExecutionError) as error:
                self._record_failure(action_id, invocation_id, str(error))
                raise
            except asyncio.CancelledError:
                self._record_failure(action_id, invocation_id, "修复动作已取消。")
                raise
            except Exception as error:
                self._record_failure(action_id, invocation_id, type(error).__name__)
                raise ActionExecutionError("执行修复动作失败。") from None
            else:
                if not self._record(action_id, invocation_id, outcome):
                    raise ActionExecutionError("无法写入修复动作审计日志。")
            finally:
                self._running_action = None

        return {
            "ok": True, "action_id": action_id, "label": spec.label,
            "status": outcome.status, "summary": outcome.summary, "details": outcome.details,
        }

    def _record(
        self, action_id: str, invocation_id: str, outcome: ActionOutcome,
        *, error: str | None = None,
    ) -> bool:
        try:
            self._audit.append(action_id, invocation_id, outcome, error=error)
        except OSError as exc:
            logger.warning("Dashboard action %s audit write failed (%s)", action_id,
                           type(exc).__name__)
            return False
        return True

    def _record_failure(self, action_id: str, invocation_id: str, error: str) -> None:
        outcome = ActionOutcome("failed", "修复动作执行失败。", {})
        self._record(action_id, invocation_id, outcome, error=error)
        logger.warning("Dashboard action %s failed (%s)", action_id, sanitize_error(error))

    def _init_schema(self, db: Database) -> None:
        if not self._schema_ready or not db.db_path.is_file():
            db.init_schema()
            self._schema_ready = True

    async def _execute(self, action_id: str) -> ActionOutcome:
        settings = self._settings
        if action_id == "send_test_alert":
            return await self._send_test_alert()
        if action_id == "sync_offsite_backup":
            return await self._sync_offsite_backup()
        if action_id == "clean_napcat_cache":
            if not settings.onebot_ws_url.strip():
                raise ActionPreconditionError("未配置 XCLAW_ONEBOT_WS_URL，无法清理 NapCat 缓存。")
            try:
                summary = await clean_napcat_cache(partial(request_onebot_action, settings))
            except OneBotActionError:
                raise ActionExecutionError("NapCat 缓存清理失败，请检查 OneBot 连接。") from None
            return ActionOutcome("completed", summary, {})
        if action_id in ("probe_llm_latency", "reset_latency_baseline"):
            return await self._check_llm_latency(reset=action_id == "reset_latency_baseline")
        if action_id == "backfill_vectors" and not has_api_key(settings.embed_api_key):
            raise ActionPreconditionError("未配置 XCLAW_EMBED_API_KEY，无法补齐向量。")
        db = Database(settings.db_path)
        if action_id == "checkpoint_wal":
            return await asyncio.to_thread(self._checkpoint_wal, db)
        if action_id == "create_backup":
            return await asyncio.to_thread(self._create_backup, db)
        await asyncio.to_thread(self._init_schema, db)
        if action_id == "collect_stale_sources":
            return await self._collect_stale_sources(db)
        if action_id == "backfill_vectors":
            return await self._backfill_vectors(db)
        if action_id == "reset_failed_items":
            return await asyncio.to_thread(self._reset_failed_items, db)
        raise UnknownActionError("未知修复动作。")

    async def _check_llm_latency(self, *, reset: bool) -> ActionOutcome:
        result = await _probe_llm_upstream(
            self._settings, db=Database(self._settings.db_path),
        )
        if result.errors:
            error = "；".join(result.errors)
            if reset:
                raise ActionExecutionError(
                    f"上游模型或代理当前仍不可达或延迟过高（{error}），"
                    "已拒绝重置 p95 告警窗口，请先排查代理与上游链路。"
                )
            raise ActionExecutionError(f"上游模型或代理探活异常（{error}），当前链路尚未恢复。")

        details = {
            "probed_targets": result.probed_targets,
            "proxy_latency_ms": result.proxy_latency_ms,
            "upstream_latency_ms": result.upstream_latency_ms,
        }
        proxy = (f"代理 TCP {result.proxy_latency_ms:.1f} ms"
                 if result.proxy_latency_ms is not None else "未配置代理")
        summary = (f"探活成功（{proxy}，上游 {result.probed_targets} "
                   f"最慢 {result.upstream_latency_ms:.1f} ms）。")
        if reset:
            baseline_at = await asyncio.to_thread(self._reset_latency_baseline)
            return ActionOutcome(
                "completed", f"{summary}已于 {baseline_at} 重置 p95 延迟告警窗口。",
                {**details, "baseline_at": baseline_at},
            )
        return ActionOutcome("completed", summary, {**details, "all_ok": True})

    def _reset_latency_baseline(self) -> str:
        db = Database(self._settings.db_path)
        self._init_schema(db)
        baseline_at = utc_now().isoformat()
        db.set_app_setting(LATENCY_BASELINE_KEY, baseline_at)
        return baseline_at

    async def _send_test_alert(self) -> ActionOutcome:
        settings = self._settings
        token, topic = settings.pushplus_token.strip(), settings.pushplus_topic.strip()
        if not token:
            raise ActionPreconditionError(
                "未配置 XCLAW_PUSHPLUS_TOKEN，无法发送 PushPlus 测试通知。"
            )
        channel = settings.pushplus_channel
        display_channel = (
            channel if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", channel)
            and channel not in {token, topic} else "已配置"
        )
        enabled = "开启" if settings.dashboard_alert_enabled else "关闭"
        content = (
            f"- 测试时间（北京时间）：{utc_now().astimezone(BEIJING_TIME):%Y-%m-%d %H:%M:%S}\n"
            f"- 推送通道：{display_channel}\n"
            f"- 看板告警：{enabled}\n"
            f"- 最低告警级别：{settings.dashboard_alert_min_severity}"
        )
        notifier = PushPlusNotifier(token, channel=channel, topic=settings.pushplus_topic)
        if not await notifier.send("Xclaw PushPlus 测试通知", content):
            raise ActionExecutionError(
                "PushPlus 测试通知发送失败，请检查 Token、通道配置或网络连通性。"
            )
        return ActionOutcome(
            "completed", f"已通过 PushPlus（{channel}）发送测试通知。",
            {"channel": channel, "topic_configured": bool(topic)},
        )

    def _sanitize_sync_text(self, value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        settings = self._settings
        for secret in (
            settings.backup_git_remote, settings.backup_passphrase, settings.pushplus_token,
        ):
            if secret := secret.strip():
                value = value.replace(secret, "[redacted]")
        return sanitize_error(value)

    async def _sync_offsite_backup(self) -> ActionOutcome:
        settings = self._settings
        mode = settings.dashboard_offsite_backup_mode
        if mode == "disabled":
            raise ActionPreconditionError(
                "未启用异地加密同步动作"
                "（需设置 XCLAW_DASHBOARD_OFFSITE_BACKUP_MODE=trigger 或 script）。"
            )
        if not (settings.backup_git_remote.strip() and settings.backup_passphrase.strip()):
            raise ActionPreconditionError(
                "未配置 XCLAW_BACKUP_GIT_REMOTE 或 XCLAW_BACKUP_PASSPHRASE，无法执行异地加密同步。"
            )
        if not _has_backup_archive(settings.data_dir / "backups"):
            raise ActionPreconditionError("未找到本地备份归档，请先执行「立即创建备份」。")

        status = await (self._run_sync_script() if mode == "script" else self._run_sync_trigger())
        commit = status.get("commit_sha")
        payload_mb = status.get("payload_size_mb")
        if mode == "script":
            size = status.get("payload_size_bytes")
            if type(size) is int and 0 <= size < 2 ** 63:
                payload_mb = round(size / 1024 ** 2, 2)
        details = {
            "archive_name": self._sanitize_sync_text(status.get("archive_name")),
            "branch": self._sanitize_sync_text(status.get("branch")),
            "commit_sha": commit[:8] if isinstance(commit, str)
            and re.fullmatch(r"[0-9a-fA-F]{8,64}", commit) else None,
            "payload_size_mb": payload_mb if type(payload_mb) in (int, float)
            and 0 <= payload_mb < 2 ** 43 else None,
        }
        return ActionOutcome("completed", "已完成异地加密同步。", details)

    async def _run_sync_script(self) -> dict[str, Any]:
        settings = self._settings
        script = settings.dashboard_offsite_backup_script
        error_message = "异地加密同步脚本必须是非符号链接的可执行常规文件。"
        if script is None:
            raise ActionPreconditionError("未设置 XCLAW_DASHBOARD_OFFSITE_BACKUP_SCRIPT。")
        try:
            executable = S_ISREG(script.lstat().st_mode) and os.access(script, os.X_OK)
        except OSError:
            executable = False
        if not executable:
            raise ActionPreconditionError(error_message)
        try:
            process = await asyncio.create_subprocess_exec(
                str(script.absolute()),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            raise ActionExecutionError(_SYNC_SCRIPT_FAILED) from None
        try:
            async with asyncio.timeout(settings.dashboard_offsite_backup_timeout_seconds):
                await process.communicate()
        except (TimeoutError, asyncio.CancelledError) as error:
            # Terminate descendants as well so a child cannot keep either pipe open.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.communicate()
            await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ActionExecutionError(
                "异地加密同步脚本执行超时，请检查宿主机备份同步日志。"
            ) from None
        if process.returncode != 0:
            raise ActionExecutionError(_SYNC_SCRIPT_FAILED)
        try:
            with _open_sync_directory(settings.data_dir, "backups") as directory:
                status = _read_sync_json(directory, OFFSITE_STATUS_FILENAME)
        except OSError:
            status = {}
        if not status or status.get("ok") is False:
            raise ActionExecutionError("无法读取异地加密同步状态，请检查宿主机备份同步日志。")
        return status

    async def _run_sync_trigger(self) -> dict[str, Any]:
        settings = self._settings
        request_id = uuid4().hex
        try:
            with _open_sync_directory(settings.data_dir, "runtime", create=True) as directory:
                _publish_sync_request(directory, request_id)
                try:
                    async with asyncio.timeout(settings.dashboard_offsite_backup_timeout_seconds):
                        while True:
                            result = _read_sync_json(directory, _SYNC_RESULT)
                            if (
                                result.get("request_id") == request_id
                                and type(result.get("ok")) is bool
                            ):
                                break
                            await asyncio.sleep(0.25)
                finally:
                    _clean_sync_request(directory, request_id)
        except TimeoutError:
            raise ActionExecutionError(
                "宿主机异地同步服务未在超时时间内响应，"
                "请确认 xclaw-backup-sync-trigger.path 已启动。"
            ) from None
        except OSError:
            raise ActionPreconditionError(
                "异地同步需要安全的运行目录和常规请求/结果文件。"
            ) from None
        if not result["ok"]:
            error = self._sanitize_sync_text(result.get("error"))
            raise ActionExecutionError(error or "异地加密同步失败。")
        return result

    def _sources_to_collect(self, db: Database) -> list[SourceConfig]:
        settings = self._settings
        health = pipeline_health(db, settings)
        targets = {source["id"] for source in health["enabled_sources"] if source["stale"]}
        targets.update(error["source_id"] for error in health["recent_source_errors"])
        if not targets:
            return []
        overrides = db.get_source_enabled_overrides()
        return [
            source for source in load_effective_sources(settings.sources_config, db)
            if source.id in targets and overrides.get(source.id, source.enabled)
        ]

    async def _collect_stale_sources(self, db: Database) -> ActionOutcome:
        from xclaw.collectors.registry import run_collection
        from xclaw.storage.vault import MarkdownVault

        settings = self._settings
        sources = await asyncio.to_thread(self._sources_to_collect, db)
        if not sources:
            return ActionOutcome(
                "noop", "所有已启用信源均在有效期内，无需重采。",
                {"sources_collected": 0, "inserted": 0, "errors": 0},
            )
        stats = await run_collection(
            sources, db, MarkdownVault(settings.vault_dir), create_default_registry(settings),
            timeout_seconds=settings.http_timeout_seconds,
            max_concurrency=settings.max_concurrent_collectors,
            max_age_days=settings.collect_max_age_days,
            settings=settings,
        )
        fetched = sum(source.fetched for source in stats)
        inserted = sum(source.inserted for source in stats)
        errors = sum(bool(source.error or source.repo_errors) for source in stats)
        return ActionOutcome(
            "completed",
            f"已重采 {len(stats)} 个信源，新增 {inserted} 条原始条目"
            f"（{errors} 个信源异常）。",
            {"sources_collected": len(stats), "fetched": fetched, "inserted": inserted,
             "errors": errors},
        )

    async def _backfill_vectors(self, db: Database) -> ActionOutcome:
        from xclaw.storage.retrieval import index_document_chunks

        settings = self._settings
        missing = await asyncio.to_thread(
            db.list_unembedded_chunks, settings.embed_model, include_inbox=False, limit=1,
        )
        if not missing:
            return ActionOutcome(
                "noop", "所有可检索分块均已具备当前模型的向量，无需补齐。", {"indexed_chunks": 0},
            )
        async with configured_embeddings(settings, db) as provider:
            if provider is None:
                raise ActionPreconditionError("未配置 XCLAW_EMBED_API_KEY，无法补齐向量。")
            count = await index_document_chunks(
                db, provider, settings.embed_model, run_id=f"dash-vec-{uuid4().hex[:8]}",
                include_inbox=False,
            )
        return ActionOutcome(
            "completed", f"已补齐 {count} 个文档分块向量。",
            {"indexed_chunks": count, "model": settings.embed_model},
        )

    @staticmethod
    def _reset_failed_items(db: Database) -> ActionOutcome:
        count = db.reset_failed_raw_items()
        if count == 0:
            return ActionOutcome("noop", "当前没有失败的原始条目。", {"reset_count": 0})
        return ActionOutcome(
            "completed", f"已重置 {count} 条失败条目，将在下次心跳重新进入评分流水线。",
            {"reset_count": count},
        )

    def _create_backup(self, db: Database) -> ActionOutcome:
        from xclaw.storage.backup import create_workspace_backup

        settings = self._settings
        pruned_telemetry = {}
        if settings.db_path.is_file():
            pruned_telemetry = db.prune_telemetry(
                checkpoint_retention_days=settings.checkpoint_retention_days,
                trace_retention_days=settings.trace_retention_days,
            )
        result = create_workspace_backup(
            settings.db_path, settings.vault_dir, settings.data_dir / "backups", keep=7,
        )
        return ActionOutcome(
            "completed",
            f"已创建热备归档 {result.archive_path.name}"
            f"（轮转清理旧归档 {len(result.pruned)} 份）。",
            {"archive_name": result.archive_path.name, "db_size_bytes": result.db_size_bytes,
             "vault_files": result.vault_files, "pruned_archives": len(result.pruned),
             **pruned_telemetry},
        )

    def _checkpoint_wal(self, db: Database) -> ActionOutcome:
        if not db.db_path.is_file():
            self._init_schema(db)
        cp = db.checkpoint_wal("TRUNCATE")
        wal_size_mb = 0.0
        with suppress(FileNotFoundError):
            wal = db.db_path.with_name(db.db_path.name + "-wal")
            wal_size_mb = round(wal.stat().st_size / 1024 ** 2, 3)
        return ActionOutcome(
            "completed",
            f"已完成 SQLite WAL 检查点（写回 {cp['checkpointed_frames']}/{cp['log_frames']} 帧，"
            f"当前 WAL {wal_size_mb} MB）。",
            {**cp, "wal_size_mb": wal_size_mb},
        )

    async def _run_heartbeat(
        self, invocation_id: str,
        started: asyncio.Future[ActionOutcome | ActionConflictError | ActionExecutionError],
    ) -> None:
        action_id = "trigger_heartbeat"
        settings = self._settings
        try:
            from xclaw.pipeline.heartbeat import Heartbeat
            from xclaw.storage.vault import MarkdownVault

            db = Database(settings.db_path)
            heartbeat = Heartbeat(db, MarkdownVault(settings.vault_dir), settings)
            with heartbeat._lock():
                await asyncio.to_thread(self._init_schema, db)
                # A persisted running row is recoverable now that we own the workspace lock.
                resumable = await asyncio.to_thread(db.get_latest_resumable_run)
                resume_id = resumable["run_id"] if resumable is not None else None
                outcome = ActionOutcome(
                    "started",
                    f"已在后台启动心跳断点续跑（运行 {resume_id}）。" if resume_id is not None
                    else "已在后台启动新一轮心跳流水线。",
                    {"mode": "resume" if resume_id is not None else "run_once",
                     "resume_run_id": resume_id},
                )
                if not self._record(action_id, invocation_id, outcome):
                    raise ActionExecutionError("无法写入修复动作审计日志。")
                started.set_result(outcome)
                if resume_id is not None:
                    result = await heartbeat._resume_unlocked(resume_id)
                else:
                    result = await heartbeat._start(None, digest_only=False)
            self._record(action_id, invocation_id, ActionOutcome(
                "completed", "后台心跳流水线已完成。",
                {"run_id": result.run_id, "synthesized": result.stats.synthesized,
                 "filtered": result.stats.filtered},
            ))
            logger.info("Dashboard heartbeat completed")
        except HeartbeatBusy:
            error = ActionConflictError("心跳或摘要流水线已在运行中。")
            self._record_failure(action_id, invocation_id, str(error))
            if not started.done():
                started.set_result(error)
        except asyncio.CancelledError:
            self._record_failure(action_id, invocation_id, "后台心跳流水线已取消。")
            raise
        except Exception as error:
            # Upstream exception messages can include credentials and endpoint names.
            self._record_failure(action_id, invocation_id, type(error).__name__)
            if not started.done():
                started.set_result(ActionExecutionError("无法启动后台心跳流水线。"))
