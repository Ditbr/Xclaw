"""Generate and edit images with an OpenAI-compatible provider."""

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
from PIL import Image, ImageOps

from xclaw.config import Settings, has_api_key
from xclaw.network_policy import resolve_outbound_route_async
from xclaw.pipeline.errors import IngestError
from xclaw.pipeline.ingest import fetch_public_https_bytes

if TYPE_CHECKING:
    from xclaw.storage.db import Database

_IMAGE_SIZES = {"1024x1024", "1024x768", "768x1024", "1280x720", "720x1280", "512x512"}
MAX_IMAGE_EDIT_BYTES = 10 * 1024 * 1024
_MAX_INPUT_BYTES = 4 * 1024 * 1024
_MAX_PIXELS = 25_000_000
_MAX_OUTPUT_BYTES = 3 * 1024 * 1024
_MAX_BASE64_LENGTH = 4 * ((MAX_IMAGE_EDIT_BYTES + 2) // 3)
_MAX_RESPONSE_BYTES = _MAX_BASE64_LENGTH + 1024 * 1024


@dataclass(frozen=True)
class GeneratedImage:
    data: bytes
    mime: str
    filename: str
    revised_prompt: str = ""


class ImageTimeoutError(ValueError):
    """The image provider or its download exceeded the request timeout."""


def _load_image(source: Image.Image) -> None:
    if source.width * source.height > _MAX_PIXELS:
        raise ValueError("Too many pixels")
    source.load()


def _as_rgb(image: Image.Image) -> Image.Image:
    if image.has_transparency_data:
        rgba = image.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
        return rgb
    return image.convert("RGB")


def _prepare_edit_input(raw: bytes) -> tuple[bytes, str, str]:
    try:
        with Image.open(BytesIO(raw)) as source:
            _load_image(source)
            image = ImageOps.exif_transpose(source)
            image = image.convert("RGBA" if image.has_transparency_data else "RGB")
            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            with BytesIO() as output:
                image.save(output, "PNG")
                if output.tell() <= _MAX_INPUT_BYTES:
                    return output.getvalue(), "input.png", "image/png"
            with BytesIO() as output:
                _as_rgb(image).save(output, "JPEG", quality=90, optimize=True)
                if output.tell() <= _MAX_INPUT_BYTES:
                    return output.getvalue(), "input.jpg", "image/jpeg"
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ValueError(
            "Input image is invalid, unsupported, or exceeds 25 million pixels"
        ) from None
    raise ValueError("Normalized input image exceeds 4 MiB")


def _prepare_image(raw: bytes, revised_prompt: str, filename_stem: str) -> GeneratedImage:
    try:
        with Image.open(BytesIO(raw)) as source:
            _load_image(source)
            if len(raw) <= 1_500_000 and source.format in {"PNG", "JPEG"}:
                mime, suffix = (
                    ("image/png", "png") if source.format == "PNG" else ("image/jpeg", "jpg")
                )
                return GeneratedImage(raw, mime, f"{filename_stem}.{suffix}", revised_prompt)

            image = _as_rgb(ImageOps.exif_transpose(source))
            edge = max(image.size)
            while True:
                with BytesIO() as output:
                    image.save(output, "JPEG", quality=88, optimize=True)
                    if output.tell() <= _MAX_OUTPUT_BYTES:
                        return GeneratedImage(
                            output.getvalue(), "image/jpeg", f"{filename_stem}.jpg", revised_prompt
                        )
                edge = max(1, min(1600, edge * 3 // 4))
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
    return await _request_image(
        validate_image_request(prompt, size), size, settings=settings,
        db=db, run_id=run_id, client=client,
    )


async def edit_image_bytes(
    image_bytes: bytes,
    prompt: str,
    *,
    size: str = "1024x1024",
    settings: Settings,
    db: Database | None = None,
    run_id: str = "",
    client: httpx.AsyncClient | None = None,
) -> GeneratedImage:
    prompt = validate_image_request(prompt, size)
    if not 0 < len(image_bytes) <= MAX_IMAGE_EDIT_BYTES:
        raise ValueError("Input image must be non-empty and no larger than 10 MiB")
    data, filename, mime = await asyncio.to_thread(_prepare_edit_input, image_bytes)
    return await _request_image(
        prompt, size, settings=settings, db=db, run_id=run_id, client=client,
        input_file=(filename, data, mime),
    )


async def _request_image(
    prompt: str,
    size: str,
    *,
    settings: Settings,
    db: Database | None,
    run_id: str,
    client: httpx.AsyncClient | None,
    input_file: tuple[str, bytes, str] | None = None,
) -> GeneratedImage:
    l1_base = settings.l1_base_url.strip().rstrip("/")
    base = settings.image_gen_base_url.strip().rstrip("/") or l1_base
    key = settings.image_gen_api_key.strip() or settings.l1_api_key.strip()
    proxy = settings.image_gen_proxy_url.strip()
    if not proxy and base == l1_base:
        proxy = settings.llm_proxy_url.strip()
    route = await resolve_outbound_route_async(settings, db)
    if route.selected:
        proxy = route.proxy_url
    if not has_api_key(key):
        raise ValueError("Configure XCLAW_IMAGE_GEN_API_KEY or XCLAW_L1_API_KEY")

    model = settings.image_gen_model
    fields = {"model": model, "prompt": prompt, "size": size}
    if input_file is None:
        action, endpoint, span_name, filename_stem = (
            "generation", "generations", "llm.image_gen", "generated"
        )
        payload = {"json": fields}
    else:
        action, endpoint, span_name, filename_stem = "editing", "edits", "llm.image_edit", "edited"
        model = settings.image_edit_model.strip() or model
        fields["model"] = model
        payload = {"data": fields, "files": {"image": input_file}}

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
                    f"{base}/images/{endpoint}",
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=timeout,
                    follow_redirects=False,
                    auth=None,
                    **payload,
                ) as response:
                    http_status = response.status_code
                    body = bytearray()
                    if response.is_success:
                        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                            body.extend(chunk)
                            if len(body) > _MAX_RESPONSE_BYTES:
                                break
            except httpx.TimeoutException:
                raise ImageTimeoutError(f"Image {action} timed out") from None
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, ImportError):
                raise ValueError(f"Image {action} provider request failed") from None
            if not 200 <= http_status < 300:
                raise ValueError(f"Image {action} provider returned HTTP {http_status}")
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
                    if len(raw) > MAX_IMAGE_EDIT_BYTES:
                        raise ValueError("Image is too large")
                elif not isinstance(url, str) or not url:
                    raise ValueError("Image data is missing")
            except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
                raise ValueError(
                    "Image provider returned invalid or oversized image data"
                ) from None

            if not encoded:
                try:
                    # Keep the provider API key off public image downloads.
                    raw = await fetch_public_https_bytes(
                        url,
                        timeout_seconds=timeout,
                        max_bytes=MAX_IMAGE_EDIT_BYTES,
                        client=injected_client,
                        **({"route": route} if route.selected else {}),
                    )
                except (IngestError, httpx.InvalidURL, ValueError):
                    raise ValueError(
                        "Could not download an image from a public HTTPS URL"
                    ) from None
            image = await asyncio.to_thread(
                _prepare_image,
                raw,
                revised_prompt if isinstance(revised_prompt, str) else "",
                filename_stem,
            )
            status = "ok"
            return image
    except TimeoutError:
        raise ImageTimeoutError(f"Image {action} timed out") from None
    except asyncio.CancelledError:
        status = "interrupted"
        raise
    finally:
        if db is not None:
            await asyncio.to_thread(
                db.record_trace,
                run_id=run_id,
                span_name=span_name,
                model=model,
                latency_ms=(time.perf_counter() - started) * 1000,
                status=status,
                metadata={
                    "size": size,
                    "bytes": len(image.data) if image else 0,
                    "mime": image.mime if image else "",
                },
            )
