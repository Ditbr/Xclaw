"""Async model selection, structured results, and per-call token accounting."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from types import TracebackType
from typing import Literal, TypedDict, TypeVar, Unpack

import httpx
from openai import APIError, APIStatusError, AsyncOpenAI
from openai.types import CompletionUsage
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionMessageParam,
    ChatCompletionToolChoiceOptionParam,
    ChatCompletionToolParam,
)
from openai.types.chat.completion_create_params import ResponseFormat
from pydantic import BaseModel, ValidationError

from xclaw.config import Settings, has_api_key
from xclaw.network_policy import (
    OutboundRoute,
    llm_uses_dedicated_proxy,
    resolve_outbound_route_async,
)
from xclaw.storage.db import Database

ModelTier = Literal["fast", "strong"]
StructuredResult = TypeVar("StructuredResult", bound=BaseModel)


@dataclass(frozen=True)
class ModelConfig:
    model: str
    base_url: str
    api_key: str = field(repr=False)
    input_rate: float | None
    output_rate: float | None
    cached_input_rate: float | None = None


class CompletionOptions(TypedDict, total=False):
    tools: Iterable[ChatCompletionToolParam]
    tool_choice: ChatCompletionToolChoiceOptionParam
    temperature: float
    response_format: ResponseFormat
    max_tokens: int


class StructuredOutputError(ValueError):
    """The provider returned no content to validate."""


@dataclass
class CompletionTrace:
    model: str
    usage: CompletionUsage | None = None
    status: str = "ok"
    error_type: str | None = None

    def update(self, result: ChatCompletion | ChatCompletionChunk) -> None:
        self.model = result.model or self.model
        if result.usage is not None:
            self.usage = result.usage


_JSON_FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```", re.I | re.S)


def _cached_prompt_tokens(usage: CompletionUsage) -> int:
    details = getattr(usage, "prompt_tokens_details", None)
    cached = (
        details.get("cached_tokens")
        if isinstance(details, Mapping)
        else getattr(details, "cached_tokens", None)
    )
    for count in (
        cached,
        getattr(usage, "prompt_cache_hit_tokens", None),
        (getattr(usage, "model_extra", None) or {}).get("prompt_cache_hit_tokens"),
    ):
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return min(count, usage.prompt_tokens)
    return 0


def _validate_structured_json(content: str, schema: type[StructuredResult]) -> StructuredResult:
    content = content.strip()
    fenced = _JSON_FENCE.fullmatch(content)
    try:
        return schema.model_validate_json(fenced[1] if fenced else content)
    except ValidationError:
        for block in _JSON_FENCE.finditer(content):
            with suppress(ValidationError):
                return schema.model_validate_json(block[1])

        decoder = json.JSONDecoder()
        offset = 0
        for _ in range(8):
            start = content.find("{", offset)
            if start == -1:
                break
            try:
                obj, offset = decoder.raw_decode(content, start)
            except (ValueError, RecursionError):
                offset = start + 1
                continue
            with suppress(ValidationError):
                return schema.model_validate(obj)
        raise


def _is_transient_response_error(error: APIError | httpx.HTTPError) -> bool:
    if isinstance(error, APIStatusError):
        status = error.status_code
    elif isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
    else:
        return True
    return status >= 500 or status in {408, 409, 429}


class ModelRouter:
    """Use as an async context manager to reuse and close each tier's client."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self._db = db
        self._settings = settings
        self._timeout = settings.llm_timeout_seconds
        self._max_retries = settings.llm_max_retries
        self._structured_max_retries = settings.llm_structured_max_retries
        self._l2_stream_structured = settings.l2_stream_structured
        self._proxy_url = settings.llm_proxy_url.strip()
        self._models: dict[ModelTier, ModelConfig] = {
            "fast": ModelConfig(
                settings.l1_model,
                settings.l1_base_url,
                settings.l1_api_key,
                settings.l1_input_usd_per_million,
                settings.l1_output_usd_per_million,
                cached_input_rate=settings.l1_cached_input_usd_per_million,
            ),
            "strong": ModelConfig(
                settings.l2_model,
                settings.l2_base_url,
                settings.l2_api_key,
                settings.l2_input_usd_per_million,
                settings.l2_output_usd_per_million,
                cached_input_rate=settings.l2_cached_input_usd_per_million,
            ),
        }
        self._clients: dict[tuple[ModelTier, str], AsyncOpenAI] = {}
        self._client_lock = asyncio.Lock()
        self._stack: AsyncExitStack | None = None
        self._success_listeners: list[Callable[[], None]] = []

    def add_success_listener(self, listener: Callable[[], None]) -> None:
        self._success_listeners.append(listener)

    def _notify_success(self) -> None:
        for listener in tuple(self._success_listeners):
            with suppress(Exception, asyncio.CancelledError):
                listener()

    async def __aenter__(self) -> ModelRouter:
        if self._stack is not None:
            raise RuntimeError("ModelRouter is already active")
        self._stack = AsyncExitStack()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        stack, self._stack = self._stack, None
        self._clients.clear()
        if stack is not None:
            await stack.aclose()

    async def _client(self, tier: ModelTier, config: ModelConfig) -> AsyncOpenAI:
        async with self._client_lock:
            stack = self._stack
            if stack is None:
                raise RuntimeError("Use ModelRouter inside an async with block")
            if llm_uses_dedicated_proxy(self._settings):
                route = OutboundRoute(None)
                cache_key = (tier, "dedicated")
            else:
                route = await resolve_outbound_route_async(self._settings, self._db)
                cache_key = (tier, route.cache_key)
            if cache_key in self._clients:
                return self._clients[cache_key]
            if not has_api_key(config.api_key):
                setting = "XCLAW_L1_API_KEY" if tier == "fast" else "XCLAW_L2_API_KEY"
                raise ValueError(f"Configure {setting} to use the {tier} model")
            http_options = {}
            proxy_url = route.proxy_url if route.selected else self._proxy_url
            if route.selected or proxy_url:
                try:
                    http_client = httpx.AsyncClient(
                        **route.client_kwargs(
                            legacy_proxy_url=proxy_url, legacy_trust_env=False,
                        ),
                        timeout=self._timeout,
                    )
                except (ValueError, httpx.InvalidURL, ImportError):
                    message = (
                        "Invalid or unsupported outbound proxy URL" if route.selected
                        else "Invalid or unsupported XCLAW_LLM_PROXY_URL"
                    )
                    raise ValueError(message) from None
                http_options["http_client"] = await stack.enter_async_context(http_client)
            client = AsyncOpenAI(
                api_key=config.api_key.strip(),
                base_url=config.base_url,
                timeout=self._timeout,
                max_retries=self._max_retries,
                **http_options,
            )
            if not route.selected and not proxy_url:
                stack.push_async_callback(client.close)
            self._clients[cache_key] = client
            return client

    @asynccontextmanager
    async def _trace(
        self,
        tier: ModelTier,
        run_id: str | None,
        span_name: str,
        *,
        extra_metadata: dict[str, object] | None = None,
    ) -> AsyncIterator[CompletionTrace]:
        config = self._models[tier]
        trace = CompletionTrace(config.model)
        started_at = time.perf_counter()
        try:
            yield trace
        except (ValidationError, StructuredOutputError) as error:
            trace.status = "invalid_output"
            trace.error_type = type(error).__name__
            raise
        except asyncio.CancelledError:
            trace.status = "interrupted"
            raise
        except Exception as error:
            trace.status = "error"
            trace.error_type = type(error).__name__
            raise
        finally:
            usage = trace.usage
            cached = _cached_prompt_tokens(usage) if usage is not None else 0
            cost = None
            if (
                usage is not None
                and config.input_rate is not None
                and config.output_rate is not None
            ):
                if cached > 0 and config.cached_input_rate is not None:
                    uncached = usage.prompt_tokens - cached
                    prompt_cost = uncached * config.input_rate + cached * config.cached_input_rate
                else:
                    prompt_cost = usage.prompt_tokens * config.input_rate
                cost = (prompt_cost + usage.completion_tokens * config.output_rate) / 1_000_000
            metadata = {
                "tier": tier,
                "usage_reported": usage is not None,
                "cost_known": cost is not None,
                "error_type": trace.error_type,
                **(extra_metadata or {}),
            }
            if cached > 0:
                metadata["cached_prompt_tokens"] = cached
            self._db.record_trace(
                run_id=run_id,
                span_name=span_name,
                model=trace.model,
                prompt_tokens=usage.prompt_tokens if usage else 0,
                completion_tokens=usage.completion_tokens if usage else 0,
                cost_usd=cost if cost is not None else 0.0,
                latency_ms=(time.perf_counter() - started_at) * 1000,
                status=trace.status,
                metadata=metadata,
            )

    async def complete(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        *,
        tier: ModelTier = "fast",
        run_id: str | None = None,
        **options: Unpack[CompletionOptions],
    ) -> ChatCompletion:
        """Send a chat completion and record its provider-reported usage."""
        config = self._models[tier]
        client = await self._client(tier, config)
        async with self._trace(tier, run_id, "llm.complete") as trace:
            result = await client.chat.completions.create(
                model=config.model, messages=messages, **options
            )
            trace.update(result)
        self._notify_success()
        return result

    @asynccontextmanager
    async def stream(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        *,
        tier: ModelTier = "fast",
        run_id: str | None = None,
        include_usage: bool = True,
        **options: Unpack[CompletionOptions],
    ) -> AsyncIterator[AsyncIterator[ChatCompletionChunk]]:
        """Yield SDK chunks, including tool deltas, inside an async with block."""
        config = self._models[tier]
        client = await self._client(tier, config)
        usage_option = {"stream_options": {"include_usage": True}} if include_usage else {}
        async with self._trace(tier, run_id, "llm.stream") as trace:
            response = await client.chat.completions.create(
                model=config.model, messages=messages, stream=True, **usage_option, **options
            )
            async with response:
                trace.status = "interrupted"

                async def chunks() -> AsyncIterator[ChatCompletionChunk]:
                    finished = False
                    async for chunk in response:
                        trace.update(chunk)
                        finished |= any(
                            choice.finish_reason is not None for choice in chunk.choices
                        )
                        yield chunk
                    if finished:
                        trace.status = "ok"

                iterator = chunks()
                try:
                    yield iterator
                finally:
                    await iterator.aclose()
        if trace.status == "ok":
            self._notify_success()

    async def complete_structured(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        schema: type[StructuredResult],
        *,
        tier: ModelTier = "fast",
        run_id: str | None = None,
        response_format: ResponseFormat | None = None,
        repair_attempts: int | None = None,
        stream: bool | None = None,
    ) -> StructuredResult:
        """Request JSON and repair invalid output within the configured retry budget."""
        instruction: ChatCompletionMessageParam = {
            "role": "system",
            "content": (
                "Return only JSON matching this schema, without a Markdown code fence.\n"
                + json.dumps(schema.model_json_schema(), ensure_ascii=False)
            ),
        }
        base_messages = [instruction, *messages]
        attempt_messages = base_messages
        retries = max(
            0, self._structured_max_retries if repair_attempts is None else repair_attempts
        )
        use_stream = (tier == "strong" and self._l2_stream_structured) if stream is None else stream
        config = self._models[tier]
        client = await self._client(tier, config)
        options: CompletionOptions = {}
        if response_format is not None:
            options["response_format"] = response_format
        attempt = 0
        stream_fallback = False
        while True:
            content = None
            extra_metadata: dict[str, object] = {"streamed": True} if use_stream else {}
            if stream_fallback:
                extra_metadata["stream_fallback"] = True
            if attempt:
                extra_metadata["structured_repair"] = True
            try:
                async with self._trace(
                    tier, run_id, "llm.complete", extra_metadata=extra_metadata
                ) as trace:
                    if use_stream:
                        response = await client.chat.completions.create(
                            model=config.model,
                            messages=attempt_messages,
                            stream=True,
                            stream_options={"include_usage": True},
                            **options,
                        )
                        parts: list[str] = []
                        async with response:
                            async for chunk in response:
                                trace.update(chunk)
                                if chunk.choices:
                                    choice = next(
                                        (choice for choice in chunk.choices if choice.index == 0),
                                        chunk.choices[0],
                                    )
                                    delta = choice.delta.content
                                    if isinstance(delta, str) and delta:
                                        parts.append(delta)
                        content = "".join(parts) if parts else None
                    else:
                        result = await client.chat.completions.create(
                            model=config.model, messages=attempt_messages, stream=False, **options
                        )
                        trace.update(result)
                        if result.choices:
                            content = result.choices[0].message.content
                    if content is None or (use_stream and not content.strip()):
                        raise StructuredOutputError("Model returned no structured content")
                    return _validate_structured_json(content, schema)
            except (APIError, httpx.HTTPError) as error:
                if not use_stream or not _is_transient_response_error(error):
                    raise
                use_stream = False
                stream_fallback = True
            except (ValidationError, StructuredOutputError) as error:
                if attempt == retries:
                    raise
                attempt += 1
                stream_fallback = False
                if isinstance(error, ValidationError):
                    summary = "\n".join(
                        f"{'.'.join(map(str, detail['loc'])) or '<root>'}: {detail['msg']}"
                        for detail in error.errors(
                            include_url=False, include_context=False, include_input=False
                        )[:3]
                    )
                else:
                    summary = str(error)
                attempt_messages = attempt_messages.copy()
                if content and content.strip():
                    attempt_messages.append({"role": "assistant", "content": content[:2000]})
                attempt_messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Fix the validation error and return only valid JSON "
                            f"matching the schema.\n{summary}"
                        ),
                    }
                )
