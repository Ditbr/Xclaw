"""Whitelisted dashboard remediation and its local audit log."""

import asyncio
import fcntl
import json
import logging
import os
import re
import signal
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from stat import S_ISREG
from typing import Any, BinaryIO, Literal
from uuid import uuid4

from xclaw.collectors.registry import create_default_registry, run_collection
from xclaw.config import Settings, has_api_key, load_effective_sources
from xclaw.llm.embeddings import configured_embeddings
from xclaw.models import SourceConfig
from xclaw.observability.alerts import BEIJING_TIME, PushPlusNotifier
from xclaw.observability.queries import pipeline_health
from xclaw.observability.runtime import sanitize_error, utc_now
from xclaw.pipeline.heartbeat import Heartbeat, HeartbeatBusy
from xclaw.storage.backup import OFFSITE_STATUS_FILENAME, create_workspace_backup
from xclaw.storage.db import Database
from xclaw.storage.retrieval import index_document_chunks
from xclaw.storage.vault import MarkdownVault

logger = logging.getLogger(__name__)

_ACTIONS_DISABLED = "未开启一键修复（需在服务端设置 XCLAW_DASHBOARD_ENABLE_ACTIONS=true）"
_TOKEN_REQUIRED = "启用一键修复必须同时配置非空的 XCLAW_DASHBOARD_TOKEN"
_AUDIT_ROTATE_AT = 250
_AUDIT_KEEP = 200
_AUDIT_MAX_BYTES = 512 * 1024
_SYNC_JSON_MAX_BYTES = 4096
_SYNC_REQUEST = "offsite_sync_request.json"
_SYNC_RESULT = "offsite_sync_result.json"
_SYNC_SCRIPT_FAILED = "异地加密同步脚本执行失败，请检查宿主机备份同步日志。"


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
    "trigger_heartbeat": ActionSpec(
        "续跑 / 触发心跳",
        "在后台断点续跑最近未完成流水线，或立即触发一轮新心跳采集与精读",
        ("heartbeat_freshness", "stuck_runs"),
        "确认在后台启动心跳流水线（若存在中断检查点将优先断点续跑）？",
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


@dataclass(frozen=True)
class ActionOutcome:
    status: Literal["started", "completed", "noop", "failed"]
    summary: str
    details: dict[str, str | int | float | bool | None]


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
        *, error: str | None = None,
    ) -> None:
        entry = {
            "timestamp": utc_now().isoformat(),
            "action_id": action_id,
            "invocation_id": invocation_id,
            "label": _ACTIONS[action_id].label,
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
