"""Agent tools for generating and delivering native chat attachments."""

from __future__ import annotations

import asyncio
import csv
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from xclaw.llm.image_gen import generate_image_bytes
from xclaw.pipeline.export import (
    build_export_bytes,
    sanitize_export_filename,
    save_generated_artifact,
)
from xclaw.tools.registry import ToolError, ToolRegistry

if TYPE_CHECKING:
    from xclaw.config import Settings
    from xclaw.storage.db import Database

SendMedia = Callable[[bytes, str], Awaitable[None]]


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


def register_media_tools(
    registry: ToolRegistry,
    *,
    settings: Settings,
    db: Database | None,
    on_send_image: SendMedia | None,
    on_send_file: SendMedia | None,
    run_id: str = "",
) -> None:
    image_attempts = 0
    file_attempts = 0

    async def save_and_send(
        data: bytes,
        filename: str,
        send: SendMedia,
    ) -> None:
        try:
            await asyncio.to_thread(save_generated_artifact, settings.data_dir, filename, data)
        except ValueError as error:
            raise ToolError(str(error)) from None
        except OSError:
            raise ToolError("Could not save the generated attachment") from None
        try:
            await send(data, filename)
        except Exception:
            raise ToolError("Could not deliver the generated attachment in this chat") from None

    if on_send_image is not None:
        send_image = on_send_image

        async def image(args: ImageArguments) -> dict[str, str | int]:
            nonlocal image_attempts
            if image_attempts >= 2:
                raise ToolError("Only 2 images can be generated per turn")
            image_attempts += 1
            try:
                result = await generate_image_bytes(
                    args.prompt,
                    size=args.size,
                    settings=settings,
                    db=db,
                    run_id=run_id,
                )
            except ValueError as error:
                raise ToolError(str(error)) from None
            await save_and_send(result.data, result.filename, send_image)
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

    if on_send_file is not None:
        send_file = on_send_file

        async def file(args: FileArguments) -> dict[str, str | int]:
            nonlocal file_attempts
            if file_attempts >= 3:
                raise ToolError("Only 3 files can be generated per turn")
            try:
                filename, extension = sanitize_export_filename(args.filename, args.format)
                file_attempts += 1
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
            "Build and send a .md, .txt, .csv, .json, .docx, .xlsx, or .pptx attachment. "
            "Use Markdown for Word, CSV or a Markdown table for Excel, and ## headings "
            "or --- to separate slides.",
            FileArguments,
            file,
            timeout=60.0,
        )
