"""Agent tools for generating and delivering native chat attachments."""

from __future__ import annotations

import asyncio
import csv
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack, asynccontextmanager, nullcontext
from inspect import isawaitable
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from xclaw.llm.image_gen import edit_image_bytes, generate_image_bytes, validate_image_request
from xclaw.pipeline.export import (
    build_export_bytes,
    sanitize_export_filename,
    save_chat_artifact,
)
from xclaw.tools.registry import ToolError, ToolRegistry

if TYPE_CHECKING:
    from pathlib import Path

    from xclaw.config import Settings
    from xclaw.storage.db import Database

SendMedia = Callable[[bytes, str], Awaitable[None]]
logger = logging.getLogger(__name__)


class ImageArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(min_length=1, max_length=2000)
    size: str = "1024x1024"


class FileArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str
    content: str
    title: str = ""
    format: str = ""


class _MediaQuota:
    def __init__(self, kind: str, success_limit: int, attempt_limit: int) -> None:
        self._kind = kind
        self._success_limit = success_limit
        self._attempt_limit = attempt_limit
        self._sent = 0
        self._attempts = 0
        self._in_flight = 0
        self._condition = asyncio.Condition()

    @asynccontextmanager
    async def attempt(self) -> AsyncIterator[None]:
        async with self._condition:
            # Reserve a possible delivery for each in-flight attempt.
            await self._condition.wait_for(
                lambda: self._sent >= self._success_limit
                or self._attempts >= self._attempt_limit
                or self._sent + self._in_flight < self._success_limit
            )
            if self._sent >= self._success_limit:
                raise ToolError(
                    f"Only {self._success_limit} {self._kind}s can be generated per turn"
                )
            if self._attempts >= self._attempt_limit:
                raise ToolError(
                    f"{self._kind.capitalize()} generation retry limit reached for this turn"
                )
            self._attempts += 1
            self._in_flight += 1
        sent = False
        try:
            yield
            sent = True
        finally:
            async with self._condition:
                self._in_flight -= 1
                if sent:
                    self._sent += 1
                self._condition.notify_all()


def register_media_tools(
    registry: ToolRegistry,
    *,
    settings: Settings,
    db: Database | None,
    on_send_image: SendMedia | None,
    on_send_file: SendMedia | None,
    run_id: str = "",
    get_latest_image: Callable[[], Awaitable[bytes | None]] | None = None,
    on_image_saved: Callable[[Path], Awaitable[None] | None] | None = None,
    latest_image_chat_id: str = "",
    image_success_limit: int = 2,
    file_success_limit: int = 3,
    check_daily_media_quota: Callable[[], None] | None = None,
    daily_media_attempt: Callable[[], AbstractContextManager[None]] = nullcontext,
) -> None:
    async def save_and_send(
        data: bytes,
        filename: str,
        send: SendMedia,
    ) -> Path:
        try:
            path = await asyncio.to_thread(
                save_chat_artifact, settings, db, filename, data,
            )
        except ValueError as error:
            raise ToolError(str(error)) from None
        except OSError:
            raise ToolError("Could not save the generated attachment") from None
        try:
            await send(data, filename)
        except Exception as error:
            logger.warning("Could not deliver generated attachment (%s)", type(error).__name__)
            raise ToolError("Could not deliver the generated attachment in this chat") from None
        return path

    if on_send_image is not None:
        send_image = on_send_image
        image_quota = _MediaQuota("image", image_success_limit, 2 * image_success_limit)
        image_delivery_lock = asyncio.Lock()

        async def image(
            args: ImageArguments, *, source: Callable[[], Awaitable[bytes | None]] | None = None,
        ) -> dict[str, str | int]:
            try:
                prompt = validate_image_request(args.prompt, args.size)
            except ValueError as error:
                raise ToolError(str(error)) from None
            if source is None:
                operation, inputs = generate_image_bytes, (prompt,)
            else:
                raw = await source()
                if raw is None:
                    raise ToolError(
                        "No recent image found in this chat to edit. "
                        "Ask the user to send or generate an image first."
                    )
                operation, inputs = edit_image_bytes, (raw, prompt)
            async with image_quota.attempt():
                with ExitStack() as reservation:
                    reservation.enter_context(daily_media_attempt())
                    if check_daily_media_quota is not None:
                        check_daily_media_quota()
                    try:
                        result = await operation(
                            *inputs,
                            size=args.size,
                            settings=settings,
                            db=db,
                            run_id=run_id,
                        )
                    except ValueError as error:
                        raise ToolError(str(error)) from None
                    async with image_delivery_lock:
                        path = await save_and_send(result.data, result.filename, send_image)
                        reservation.close()
                        try:
                            if latest_image_chat_id and db is not None:
                                path = await asyncio.to_thread(
                                    save_chat_artifact, settings, db, result.filename, result.data,
                                    latest_image_chat_id=latest_image_chat_id, existing_path=path,
                                )
                            if on_image_saved is not None:
                                saved = on_image_saved(path)
                                if isawaitable(saved):
                                    await saved
                        except Exception as error:
                            logger.warning(
                                "Could not remember latest image (%s)", type(error).__name__,
                            )
            return {
                "status": "sent",
                "filename": result.filename,
                "bytes": len(result.data),
                "size": args.size,
            }

        registry.register(
            "generate_image",
            "Generate an image from a prompt and send it to this chat.",
            ImageArguments,
            image,
            timeout=settings.image_gen_timeout_seconds + 60.0,
        )

        if get_latest_image is not None:
            async def edit(args: ImageArguments) -> dict[str, str | int]:
                return await image(args, source=get_latest_image)

            registry.register(
                "edit_image",
                "Edit the latest uploaded, generated, or edited image in this chat and send it.",
                ImageArguments,
                edit,
                timeout=settings.image_gen_timeout_seconds + 60.0,
            )

    if on_send_file is not None:
        send_file = on_send_file
        file_quota = _MediaQuota("file", file_success_limit, 2 * file_success_limit)

        async def file(args: FileArguments) -> dict[str, str | int]:
            try:
                filename, extension = sanitize_export_filename(args.filename, args.format)
            except ValueError as error:
                raise ToolError(str(error)) from None
            async with file_quota.attempt():
                try:
                    data = await asyncio.to_thread(
                        build_export_bytes,
                        args.content,
                        extension,
                        title=args.title,
                    )
                except (ValueError, csv.Error) as error:
                    raise ToolError(str(error)) from None
                await save_and_send(data, filename, send_file)
            return {
                "status": "sent",
                "filename": filename,
                "format": extension,
                "bytes": len(data),
            }

        registry.register(
            "generate_file",
            "Build and send a .md, .txt, .csv, .json, .docx, .xlsx, .pptx, or .pdf attachment. "
            "Use Markdown for Word and PDF, CSV or a Markdown table for Excel, and ## headings "
            "or --- to separate slides.",
            FileArguments,
            file,
            timeout=60.0,
        )
