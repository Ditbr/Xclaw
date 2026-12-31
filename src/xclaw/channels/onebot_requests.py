"""Shared OneBot actions for the bot and Dashboard."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from xclaw.storage.db import Database, NewOneBotRequest

RequestAction = Callable[[str, dict[str, Any]], Awaitable[Any]]


async def clean_napcat_cache(action: RequestAction) -> str:
    await action("clean_cache", {})
    return "已触发 NapCat 缓存清理（临时图片、语音、文件与日志缓存）。"


class OneBotRequestError(RuntimeError):
    """An invalid upstream response or a request that cannot be processed."""


class OneBotRequestNotFound(OneBotRequestError):
    pass


class OneBotRequestConflict(OneBotRequestError):
    pass


def _first_text(item: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if type(value) is int and value > 0:
            return str(value)
    return ""


async def sync_doubt_friend_requests(db: Database, action: RequestAction) -> None:
    data = await action("get_doubt_friends_add_request", {"count": 50})
    if not isinstance(data, list):
        raise OneBotRequestError("NapCat 返回的可疑好友申请列表格式无效。")
    requests: list[NewOneBotRequest] = []
    for item in data:
        if not isinstance(item, dict) or not (flag := _first_text(item, "flag", "uid")):
            continue
        requests.append(NewOneBotRequest(
            request_type="doubt_friend", sub_type="", flag=flag,
            user_id=_first_text(item, "user_id", "uin", "uid"),
            nickname=_first_text(item, "nickname", "nick"), group_id="",
            comment=_first_text(item, "reason", "msg", "comment"),
        ))
    if requests:
        await asyncio.to_thread(db.insert_onebot_requests, requests)


async def handle_onebot_request(
    db: Database, action: RequestAction, request_id: int, *, approve: bool, handled_by: str,
    remark: str = "", reason: str = "",
) -> dict[str, Any]:
    request = await asyncio.to_thread(db.get_onebot_request, request_id)
    if request is None:
        raise OneBotRequestNotFound(f"未找到申请 #{request_id}。")
    if request["status"] != "pending":
        raise OneBotRequestConflict(f"申请 #{request_id} 已处理。")

    token = uuid4().hex
    if not await asyncio.to_thread(db.claim_onebot_request, request_id, token):
        raise OneBotRequestConflict(f"申请 #{request_id} 正在处理或已处理。")

    flag = request["flag"]
    try:
        if request["request_type"] == "friend":
            await action("set_friend_add_request", {
                "flag": flag, "approve": approve, "remark": remark,
            })
        elif request["request_type"] == "group":
            await action("set_group_add_request", {
                "flag": flag, "sub_type": request["sub_type"], "approve": approve,
                "reason": reason,
            })
        elif approve:
            await action("set_doubt_friends_add_request", {"flag": flag, "approve": True})

        updated = await asyncio.to_thread(
            db.update_onebot_request_status, request_id, claim_token=token,
            status="approved" if approve else "rejected", handled_by=handled_by,
            remark=remark if approve else reason,
        )
        if updated is None:
            raise OneBotRequestConflict(f"申请 #{request_id} 的处理状态已变更，请刷新列表。")
        return updated
    except BaseException:
        await asyncio.to_thread(db.release_onebot_request, request_id, token)
        raise
