"""OpenAI-compatible image analysis with bounded input and usage traces."""

from __future__ import annotations

import asyncio
import logging
import time
from base64 import b64encode
from collections.abc import Callable
from contextlib import AsyncExitStack
from io import BytesIO
from typing import TYPE_CHECKING

import httpx

from xclaw.config import Settings, has_api_key
from xclaw.network_policy import resolve_outbound_route_async

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from xclaw.storage.db import Database

logger = logging.getLogger(__name__)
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


def prepare_image_for_vision(
    data: bytes, *, max_edge: int = 1600, jpeg_quality: int = 85,
) -> tuple[bytes, str, bool]:
    """Bound screenshot dimensions and avoid sending still WebP images to the model."""
    if len(data) > _MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 5 MiB size limit")
    mime = detect_image_mime(data)
    original = (data, mime, False)
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return original

    try:
        with Image.open(BytesIO(data)) as source:
            if (
                getattr(source, "is_animated", False)
                and getattr(source, "n_frames", 1) > 1
                and max(source.size) <= max_edge
            ):
                return original
            img = ImageOps.exif_transpose(source)
            original_edge = max(img.size)
            if original_edge <= max_edge and mime != "image/webp" and len(data) <= 512 * 1024:
                return original
            if original_edge > max_edge:
                img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            if img.has_transparency_data:
                rgba = img.convert("RGBA")
                img = Image.new("RGB", rgba.size, "white")
                img.paste(rgba, mask=rgba.getchannel("A"))
            else:
                img = img.convert("RGB")
            output = BytesIO()
            img.save(output, format="JPEG", quality=jpeg_quality, optimize=True)
            encoded = output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        logger.debug("Could not optimize Vision image", exc_info=True)
        return original

    if len(encoded) > len(data) and mime != "image/webp" and original_edge <= max_edge:
        return original
    return encoded, "image/jpeg", True


async def analyze_image(
    data: bytes,
    *,
    prompt: str,
    settings: Settings,
    db: Database | None = None,
    run_id: str = "",
    client: AsyncOpenAI | None = None,
    on_partial: Callable[[str], None] | None = None,
    max_tokens: int = 1000,
    max_edge: int = 1600,
) -> str:
    key = settings.vision_api_key.strip()
    if not has_api_key(key):
        raise ValueError("未配置 XCLAW_VISION_API_KEY")
    original_bytes = len(data)
    data, mime, resized = await asyncio.to_thread(prepare_image_for_vision, data, max_edge=max_edge)
    data_uri = f"data:{mime};base64,{b64encode(data).decode('ascii')}"

    from openai import APIConnectionError, AsyncOpenAI

    timeout = settings.vision_timeout_seconds
    first_text_timeout = min(timeout, 25.0)
    cap_phase_timeouts = timeout < 10.0
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_uri}},
            ],
        }
    ]
    route = await resolve_outbound_route_async(settings, db)
    async with AsyncExitStack() as stack:
        if client is None:
            http_client = None
            if route.selected:
                http_client = await stack.enter_async_context(httpx.AsyncClient(
                    **route.client_kwargs(), timeout=timeout,
                ))
            client = await stack.enter_async_context(
                AsyncOpenAI(
                    api_key=key,
                    base_url=settings.vision_base_url,
                    max_retries=0,
                    timeout=httpx.Timeout(
                        connect=timeout if cap_phase_timeouts else 10.0,
                        read=first_text_timeout,
                        write=timeout if cap_phase_timeouts else 20.0,
                        pool=timeout if cap_phase_timeouts else 10.0,
                    ),
                    **({"http_client": http_client} if http_client is not None else {}),
                )
            )

        started = time.perf_counter()
        usage = None
        streamed = False
        ttft_ms = None
        status = "error"
        error_type: str | None = None
        try:
            loop = asyncio.get_running_loop()
            for attempt in range(2):
                attempt_started = loop.time()
                try:
                    async with (
                        asyncio.timeout_at(attempt_started + first_text_timeout) as deadline,
                        AsyncExitStack() as stream_stack,
                    ):
                        response = await client.chat.completions.create(
                            model=settings.vision_model,
                            messages=messages,
                            max_tokens=max_tokens,
                            stream=True,
                            stream_options={"include_usage": True},
                        )
                        if not hasattr(response, "__aiter__"):
                            usage = getattr(response, "usage", None)
                            content = (
                                response.choices[0].message.content if response.choices else None
                            )
                            break
                        streamed = True
                        if hasattr(response, "__aenter__"):
                            await stream_stack.enter_async_context(response)
                        content = ""
                        async for chunk in response:
                            chunk_usage = getattr(chunk, "usage", None)
                            if chunk_usage is not None:
                                usage = chunk_usage
                            delta = (
                                getattr(chunk.choices[0].delta, "content", None)
                                if chunk.choices else None
                            )
                            if not delta:
                                continue
                            if ttft_ms is None:
                                ttft_ms = round((time.perf_counter() - started) * 1000, 2)
                                # Once text arrives, allow the configured total stream time.
                                deadline.reschedule(attempt_started + timeout)
                            content += delta
                            if on_partial is not None:
                                try:
                                    on_partial(content)
                                except Exception:
                                    logger.debug("Vision partial callback failed", exc_info=True)
                    break
                except (APIConnectionError, TimeoutError):
                    # APITimeoutError is an APIConnectionError.
                    if attempt or ttft_ms is not None:
                        raise
                    usage = None
                except httpx.TimeoutException as error:
                    # The SDK can surface a raw HTTPX timeout during stream iteration.
                    raise TimeoutError("Vision stream timed out") from error
            if not content or not content.strip():
                raise ValueError("Vision model returned no text")
            status = "ok"
            return content.strip()
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        except Exception as error:
            error_type = type(error).__name__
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
                        "original_bytes": original_bytes,
                        "bytes": len(data),
                        "resized": resized,
                        "streamed": streamed,
                        "ttft_ms": ttft_ms,
                        "usage_reported": usage is not None,
                        "error_type": error_type,
                    },
                )
