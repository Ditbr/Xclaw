"""Chat-scoped reminders and topic watchlists for AgentLoop and Feishu."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from sqlite3 import Connection
from typing import Annotated, Any, Literal

from pydantic import Field

from xclaw.pipeline.watchlist import (
    DEFAULT_TIMEZONE,
    compute_next_run,
    format_local_time,
    parse_monthly_schedule,
)
from xclaw.storage.db import Database
from xclaw.tools.knowledge import ToolArguments
from xclaw.tools.registry import ToolError, ToolRegistry

JobKind = Literal["reminder", "watch"]
ScheduleKind = Literal["once", "daily", "weekly", "monthly"]
JobAction = Literal["pause", "resume", "delete"]
MAX_JOB_ID = 2**63 - 1


class ListJobsArguments(ToolArguments):
    include_disabled: bool = False


class ManageJobArguments(ToolArguments):
    job_id: Annotated[int, Field(strict=True, ge=1, le=MAX_JOB_ID)]
    action: JobAction


class UpdateJobArguments(ToolArguments):
    job_id: Annotated[int, Field(strict=True, ge=1, le=MAX_JOB_ID)]
    kind: JobKind | None = None
    title: str | None = None
    query_or_message: str | None = None
    schedule_kind: ScheduleKind | None = None
    schedule_value: str | None = None
    timezone: str | None = None
    enabled: bool | None = None


def _require_chat(chat_id: str | None) -> str:
    if not chat_id or not chat_id.strip():
        raise ToolError("缺少会话 chat_id，无法管理任务。")
    return chat_id


def owned_watch_job(
    db: Database, chat_id: str | None, job_id: int, *, conn: Connection | None = None,
) -> dict[str, Any]:
    owner = _require_chat(chat_id)
    job = db.get_watch_job(job_id, conn=conn)
    if job is None or job["chat_id"] != owner:
        raise ToolError(f"当前会话中未找到任务 #{job_id}。")
    return job


def is_admin_watch_job(job: dict[str, Any], *, admin_ids: Collection[str] = ()) -> bool:
    admins = {item.strip() for item in admin_ids if item and item.strip()}
    if not admins:
        return False
    creator = (job.get("created_by") or "").strip()
    return not creator or creator in admins


def can_manage_watch_job(
    job: dict[str, Any],
    *,
    sender_open_id: str = "",
    is_admin: bool = True,
    admin_ids: Collection[str] = (),
) -> bool:
    if is_admin:
        return True
    if is_admin_watch_job(job, admin_ids=admin_ids):
        return False
    creator = (job.get("created_by") or "").strip()
    sender = sender_open_id.strip()
    return bool(creator and sender and sender == creator)


def ensure_watch_job_permission(
    job: dict[str, Any],
    *,
    sender_open_id: str = "",
    is_admin: bool = True,
    admin_ids: Collection[str] = (),
) -> None:
    if can_manage_watch_job(
        job, sender_open_id=sender_open_id, is_admin=is_admin, admin_ids=admin_ids,
    ):
        return
    if is_admin_watch_job(job, admin_ids=admin_ids):
        raise ToolError("该定时任务由管理员设置，仅限管理员修改、删除或手动执行。")
    raise ToolError("你只能修改、删除或执行自己创建的定时任务。")


def _job_summary(job: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: job[key] for key in ("id", "kind", "title", "schedule_kind", "schedule_value")},
        "next_run_local": format_local_time(job["next_run_at"], job["timezone"]),
    }


def create_watch_job(
    db: Database,
    chat_id: str | None,
    *,
    kind: JobKind,
    title: str,
    query_or_message: str,
    schedule_kind: ScheduleKind,
    schedule_value: str,
    timezone: str = DEFAULT_TIMEZONE,
    created_by: str | None = None,
    owner_label: str | None = None,
) -> dict[str, Any]:
    owner = _require_chat(chat_id)
    title = title.strip()
    query_or_message = query_or_message.strip()
    schedule_value = schedule_value.strip()
    timezone = timezone.strip()
    if not title or not query_or_message:
        raise ToolError("任务标题和内容不能为空。")
    try:
        next_run = compute_next_run(schedule_kind, schedule_value, timezone)
        if schedule_kind == "monthly":
            schedule_value = " ".join(parse_monthly_schedule(schedule_value))
    except (ValueError, OverflowError) as error:
        raise ToolError(str(error)) from error
    job = db.create_watch_job(
        chat_id=owner, kind=kind, title=title, query_or_message=query_or_message,
        schedule_kind=schedule_kind, schedule_value=schedule_value,
        next_run_at=next_run.isoformat(), timezone=timezone,
        created_by=created_by, owner_label=owner_label,
    )
    return _job_summary(job)


def manage_watch_job(
    db: Database,
    chat_id: str | None,
    job_id: int,
    action: JobAction,
    *,
    sender_open_id: str = "",
    is_admin: bool = True,
    admin_ids: Collection[str] = (),
) -> dict[str, Any]:
    job = owned_watch_job(db, chat_id, job_id)
    ensure_watch_job_permission(
        job, sender_open_id=sender_open_id, is_admin=is_admin, admin_ids=admin_ids,
    )
    owner = job["chat_id"]
    if action == "delete":
        updated = db.delete_watch_job(job_id, chat_id=owner)
    else:
        next_run = None
        if action == "resume":
            try:
                next_run = compute_next_run(
                    job["schedule_kind"], job["schedule_value"], job["timezone"]
                ).isoformat()
            except (ValueError, OverflowError) as error:
                raise ToolError(str(error)) from error
        updated = db.set_watch_job_enabled(
            job_id, action == "resume", chat_id=owner, next_run_at=next_run
        )
    if not updated:
        raise ToolError(f"当前会话中未找到任务 #{job_id}。")
    result: dict[str, Any] = {"id": job_id, "action": action}
    if action == "resume" and next_run is not None:
        result["next_run_local"] = format_local_time(next_run, job["timezone"])
    return result


def update_watch_job(
    db: Database,
    chat_id: str | None,
    job_id: int,
    *,
    kind: JobKind | None = None,
    title: str | None = None,
    query_or_message: str | None = None,
    schedule_kind: ScheduleKind | None = None,
    schedule_value: str | None = None,
    timezone: str | None = None,
    enabled: bool | None = None,
    sender_open_id: str = "",
    is_admin: bool = True,
    admin_ids: Collection[str] = (),
) -> dict[str, Any]:
    with db.connect() as conn:
        # Calculate the next run from the same schedule snapshot we update.
        conn.execute("BEGIN IMMEDIATE")
        job = owned_watch_job(db, chat_id, job_id, conn=conn)
        ensure_watch_job_permission(
            job, sender_open_id=sender_open_id, is_admin=is_admin, admin_ids=admin_ids,
        )
        if all(value is None for value in (
            kind, title, query_or_message, schedule_kind, schedule_value, timezone, enabled,
        )):
            raise ToolError("请至少指定一项要修改的内容（如时间、标题或内容）。")
        title = title.strip() if title is not None else None
        query_or_message = query_or_message.strip() if query_or_message is not None else None
        if title == "" or query_or_message == "":
            raise ToolError("任务标题和内容不能为空。")
        schedule_value = schedule_value.strip() if schedule_value is not None else None
        timezone = timezone.strip() if timezone is not None else None
        next_run_at = None
        if enabled is True or any(v is not None for v in (schedule_kind, schedule_value, timezone)):
            effective_kind = schedule_kind if schedule_kind is not None else job["schedule_kind"]
            effective_value = (
                schedule_value if schedule_value is not None else job["schedule_value"]
            )
            effective_timezone = timezone if timezone is not None else job["timezone"]
            try:
                next_run_at = compute_next_run(
                    effective_kind, effective_value, effective_timezone,
                ).isoformat()
                if effective_kind == "monthly":
                    normalized = " ".join(parse_monthly_schedule(effective_value))
                    if schedule_value is not None or normalized != job["schedule_value"]:
                        schedule_value = normalized
            except (ValueError, OverflowError) as error:
                raise ToolError(str(error)) from error

        updated = db.update_watch_job(
            job_id, chat_id=job["chat_id"], conn=conn, kind=kind, title=title,
            query_or_message=query_or_message, schedule_kind=schedule_kind,
            schedule_value=schedule_value, timezone=timezone, next_run_at=next_run_at,
            enabled=enabled,
        )
        if updated is None:
            raise ToolError(f"当前会话中未找到任务 #{job_id}。")
        return {
            **_job_summary(updated),
            "enabled": bool(updated["enabled"]),
            "timezone": updated["timezone"],
            "query_or_message": updated["query_or_message"],
        }


def register_watchlist_tools(
    registry: ToolRegistry,
    *,
    db: Database,
    chat_id: str | None,
    default_timezone: str = DEFAULT_TIMEZONE,
    sender_open_id: str = "",
    is_admin: bool = True,
    admin_ids: Collection[str] = (),
) -> None:
    class CreateJobArguments(ToolArguments):
        kind: JobKind
        title: str
        query_or_message: str
        schedule_kind: ScheduleKind
        schedule_value: str
        timezone: str = default_timezone

    async def create(args: CreateJobArguments) -> dict[str, Any]:
        return await asyncio.to_thread(
            create_watch_job, db, chat_id, created_by=sender_open_id, **args.model_dump()
        )

    async def list_jobs(args: ListJobsArguments) -> list[dict[str, Any]]:
        owner = _require_chat(chat_id)
        jobs = await asyncio.to_thread(
            db.list_watch_jobs, owner, include_disabled=args.include_disabled
        )
        return [
            {
                **_job_summary(job),
                "enabled": bool(job["enabled"]),
                "timezone": job["timezone"],
                "query_or_message": job["query_or_message"],
                "created_by_admin": is_admin_watch_job(job, admin_ids=admin_ids),
                "can_manage": can_manage_watch_job(
                    job, sender_open_id=sender_open_id, is_admin=is_admin, admin_ids=admin_ids,
                ),
            }
            for job in jobs
        ]

    async def manage(args: ManageJobArguments) -> dict[str, Any]:
        return await asyncio.to_thread(
            manage_watch_job, db, chat_id, args.job_id, args.action,
            sender_open_id=sender_open_id, is_admin=is_admin, admin_ids=admin_ids,
        )

    async def update(args: UpdateJobArguments) -> dict[str, Any]:
        return await asyncio.to_thread(
            update_watch_job, db, chat_id, args.job_id,
            sender_open_id=sender_open_id, is_admin=is_admin, admin_ids=admin_ids,
            **args.model_dump(exclude={"job_id"}, exclude_none=True),
        )

    registry.register(
        "create_watch_job",
        "Create a requested personal reminder or recurring topic briefing for this chat. "
        "Use once with YYYY-MM-DDTHH:MM, daily with HH:MM, weekly with MON–SUN HH:MM, "
        "or monthly with 1–31 HH:MM (or LAST HH:MM).",
        CreateJobArguments,
        create,
    )
    registry.register(
        "list_watch_jobs", "List scheduled jobs for this chat.", ListJobsArguments, list_jobs
    )
    registry.register(
        "update_watch_job",
        "Edit a scheduled job for this chat by ID. Supply only the fields to change. "
        "Non-admins may only edit their own jobs. Use the same schedule formats as creation.",
        UpdateJobArguments,
        update,
    )
    registry.register(
        "manage_watch_job",
        "Pause, resume, or delete a scheduled job for this chat by ID. "
        "Non-admins can only manage their own jobs. Jobs created by admins or other "
        "members cannot be modified or deleted by non-admins.",
        ManageJobArguments,
        manage,
    )
