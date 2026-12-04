"""OpenAI-compatible image analysis with bounded input and usage traces."""

from __future__ import annotations

import asyncio
import time
from base64 import b64encode
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING

from xclaw.config import Settings, has_api_key

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from xclaw.storage.db import Database

_MAX_IMAGE_BYTES = 5 * 1024 * 1024


def detect_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    raise ValueError("Unsupported or invalid image format")


async def analyze_image(
    data: bytes,
    *,
    prompt: str,
    settings: Settings,
    db: Database | None = None,
    run_id: str = "",
    client: AsyncOpenAI | None = None,
) -> str:
    key = settings.vision_api_key.strip()
    if not has_api_key(key):
        raise ValueError("未配置 XCLAW_VISION_API_KEY")
    if len(data) > _MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 5 MiB size limit")
    mime = detect_image_mime(data)
    data_uri = f"data:{mime};base64,{b64encode(data).decode('ascii')}"

    async with AsyncExitStack() as stack:
        if client is None:
            from openai import AsyncOpenAI

            client = await stack.enter_async_context(
                AsyncOpenAI(
                    api_key=key,
                    base_url=settings.vision_base_url,
                    timeout=settings.vision_timeout_seconds,
                )
            )

        started = time.perf_counter()
        usage = None
        status = "error"
        try:
            response = await client.chat.completions.create(
                model=settings.vision_model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_uri}},
                        ],
                    }
                ],
                max_tokens=1500,
            )
            usage = getattr(response, "usage", None)
            content = response.choices[0].message.content if response.choices else None
            if not content or not content.strip():
                raise ValueError("Vision model returned no text")
            status = "ok"
            return content.strip()
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        finally:
            if db is not None:
                db.record_trace(
                    run_id=run_id,
                    span_name="llm.vision",
                    model=settings.vision_model,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    prompt_tokens=usage.prompt_tokens if usage else 0,
                    completion_tokens=usage.completion_tokens if usage else 0,
                    status=status,
                    metadata={
                        "mime": mime,
                        "bytes": len(data),
                        "usage_reported": usage is not None,
                    },
                )
