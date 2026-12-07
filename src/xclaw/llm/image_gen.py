"""Generate images with an OpenAI-compatible provider."""

from __future__ import annotations

import asyncio
import json
import time
from base64 import b64decode
from contextlib import AsyncExitStack
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING

import httpx

from xclaw.config import Settings, has_api_key
from xclaw.pipeline.errors import IngestError
from xclaw.pipeline.ingest import fetch_public_https_bytes

if TYPE_CHECKING:
    from xclaw.storage.db import Database

_IMAGE_SIZES = {"1024x1024", "1024x768", "768x1024", "1280x720", "720x1280", "512x512"}
_MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
_MAX_OUTPUT_BYTES = 3 * 1024 * 1024
_MAX_BASE64_LENGTH = 4 * ((_MAX_DOWNLOAD_BYTES + 2) // 3)
_MAX_RESPONSE_BYTES = _MAX_BASE64_LENGTH + 1024 * 1024


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes
    mime: str
    filename: str
    revised_prompt: str = ""


def _prepare_image(raw: bytes, revised_prompt: str) -> GeneratedImage:
    from PIL import Image, ImageOps

    try:
        with Image.open(BytesIO(raw)) as source:
            if source.width * source.height > 25_000_000:
                raise ValueError("Too many pixels")
            source.load()
            if len(raw) <= 1_500_000 and source.format in {"PNG", "JPEG"}:
                mime, suffix = (
                    ("image/png", "png") if source.format == "PNG" else ("image/jpeg", "jpg")
                )
                return GeneratedImage(raw, mime, f"generated.{suffix}", revised_prompt)

            image = ImageOps.exif_transpose(source)
            if image.has_transparency_data:
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = image.convert("RGB")
            edge = max(image.size)
            while True:
                output = BytesIO()
                image.save(output, "JPEG", quality=88, optimize=True)
                if output.tell() <= _MAX_OUTPUT_BYTES:
                    return GeneratedImage(
                        output.getvalue(), "image/jpeg", "generated.jpg", revised_prompt
                    )
                edge = min(1600, edge * 3 // 4)
                image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("Image provider returned an invalid or unsupported image") from None


def validate_image_request(prompt: str, size: str) -> str:
    prompt = prompt.strip()
    if not prompt or len(prompt) > 2000:
        raise ValueError("Image prompt must contain 1–2000 characters")
    if size not in _IMAGE_SIZES:
        raise ValueError(f"Unsupported image size. Choose from: {', '.join(sorted(_IMAGE_SIZES))}")
    return prompt


async def generate_image_bytes(
    prompt: str,
    *,
    size: str = "1024x1024",
    settings: Settings,
    db: Database | None = None,
    run_id: str = "",
    client: httpx.AsyncClient | None = None,
) -> GeneratedImage:
    prompt = validate_image_request(prompt, size)
    l1_base = settings.l1_base_url.strip().rstrip("/")
    base = settings.image_gen_base_url.strip().rstrip("/") or l1_base
    key = settings.image_gen_api_key.strip() or settings.l1_api_key.strip()
    proxy = settings.image_gen_proxy_url.strip()
    if not proxy and base == l1_base:
        proxy = settings.llm_proxy_url.strip()
    if not has_api_key(key):
        raise ValueError("Configure XCLAW_IMAGE_GEN_API_KEY or XCLAW_L1_API_KEY")

    started = time.perf_counter()
    image = None
    status = "error"
    timeout = settings.image_gen_timeout_seconds
    injected_client = client
    try:
        async with asyncio.timeout(timeout), AsyncExitStack() as stack:
            try:
                if client is None:
                    client = await stack.enter_async_context(
                        httpx.AsyncClient(proxy=proxy or None, trust_env=False)
                    )
                async with client.stream(
                    "POST",
                    f"{base}/images/generations",
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": settings.image_gen_model, "prompt": prompt, "size": size},
                    timeout=timeout,
                    follow_redirects=False,
                    auth=None,
                ) as response:
                    http_status = response.status_code
                    body = bytearray()
                    if response.is_success:
                        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                            body.extend(chunk)
                            if len(body) > _MAX_RESPONSE_BYTES:
                                break
            except httpx.TimeoutException:
                raise ValueError("Image generation timed out") from None
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, ImportError):
                raise ValueError("Image generation provider request failed") from None
            if not 200 <= http_status < 300:
                raise ValueError(f"Image generation provider returned HTTP {http_status}")
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("Image provider returned an oversized response")
            try:
                item = json.loads(body)["data"][0]
                encoded = item.get("b64_json")
                url = item.get("url")
                revised_prompt = item.get("revised_prompt")
                if encoded:
                    if len(encoded) > _MAX_BASE64_LENGTH:
                        raise ValueError("Image is too large")
                    raw = b64decode(encoded, validate=True)
                    if len(raw) > _MAX_DOWNLOAD_BYTES:
                        raise ValueError("Image is too large")
                elif not isinstance(url, str) or not url:
                    raise ValueError("Image data is missing")
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
                raise ValueError(
                    "Image provider returned invalid or oversized image data"
                ) from None

            if not encoded:
                try:
                    # Download directly, without the generation provider's proxy or API key.
                    raw = await fetch_public_https_bytes(
                        url,
                        timeout_seconds=timeout,
                        max_bytes=_MAX_DOWNLOAD_BYTES,
                        client=injected_client,
                    )
                except (IngestError, httpx.InvalidURL, ValueError):
                    raise ValueError(
                        "Could not download an image from a public HTTPS URL"
                    ) from None
            image = await asyncio.to_thread(
                _prepare_image,
                raw,
                revised_prompt if isinstance(revised_prompt, str) else "",
            )
            status = "ok"
            return image
    except TimeoutError:
        raise ValueError("Image generation timed out") from None
    except asyncio.CancelledError:
        status = "interrupted"
        raise
    finally:
        if db is not None:
            await asyncio.to_thread(
                db.record_trace,
                run_id=run_id,
                span_name="llm.image_gen",
                model=settings.image_gen_model,
                latency_ms=(time.perf_counter() - started) * 1000,
                status=status,
                metadata={
                    "size": size,
                    "bytes": len(image.data) if image else 0,
                    "mime": image.mime if image else "",
                },
            )
