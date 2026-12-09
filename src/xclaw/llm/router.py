"""Async model selection, structured results, and per-call token accounting."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Literal, TypedDict, TypeVar, Unpack

import httpx
from openai import AsyncOpenAI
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


class ModelRouter:
    """Use as an async context manager to reuse and close each tier's client."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self._db = db
        self._timeout = settings.llm_timeout_seconds
        self._max_retries = settings.llm_max_retries
        self._proxy_url = settings.llm_proxy_url.strip()
        self._models: dict[ModelTier, ModelConfig] = {
            "fast": ModelConfig(
                settings.l1_model,
                settings.l1_base_url,
                settings.l1_api_key,
                settings.l1_input_usd_per_million,
                settings.l1_output_usd_per_million,
            ),
            "strong": ModelConfig(
                settings.l2_model,
                settings.l2_base_url,
                settings.l2_api_key,
                settings.l2_input_usd_per_million,
                settings.l2_output_usd_per_million,
            ),
        }
        self._clients: dict[ModelTier, AsyncOpenAI] = {}
        self._client_lock = asyncio.Lock()
        self._stack: AsyncExitStack | None = None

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
            if tier in self._clients:
                return self._clients[tier]
            if not has_api_key(config.api_key):
                setting = "XCLAW_L1_API_KEY" if tier == "fast" else "XCLAW_L2_API_KEY"
                raise ValueError(f"Configure {setting} to use the {tier} model")
            http_options = {}
            if self._proxy_url:
                try:
                    http_client = httpx.AsyncClient(
                        proxy=self._proxy_url, timeout=self._timeout, trust_env=False
                    )
                except (ValueError, httpx.InvalidURL, ImportError):
                    raise ValueError("Invalid or unsupported XCLAW_LLM_PROXY_URL") from None
                http_options["http_client"] = await stack.enter_async_context(http_client)
            client = AsyncOpenAI(
                api_key=config.api_key.strip(),
                base_url=config.base_url,
                timeout=self._timeout,
                max_retries=self._max_retries,
                **http_options,
            )
            if not self._proxy_url:
                stack.push_async_callback(client.close)
            self._clients[tier] = client
            return client

    @asynccontextmanager
    async def _trace(
        self, tier: ModelTier, run_id: str | None, span_name: str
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
            cost = None
            if (
                usage is not None
                and config.input_rate is not None
                and config.output_rate is not None
            ):
                cost = (
                    usage.prompt_tokens * config.input_rate
                    + usage.completion_tokens * config.output_rate
                ) / 1_000_000
            self._db.record_trace(
                run_id=run_id,
                span_name=span_name,
                model=trace.model,
                prompt_tokens=usage.prompt_tokens if usage else 0,
                completion_tokens=usage.completion_tokens if usage else 0,
                cost_usd=cost if cost is not None else 0.0,
                latency_ms=(time.perf_counter() - started_at) * 1000,
                status=trace.status,
                metadata={
                    "tier": tier,
                    "usage_reported": usage is not None,
                    "cost_known": cost is not None,
                    "error_type": trace.error_type,
                },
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

    async def complete_structured(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        schema: type[StructuredResult],
        *,
        tier: ModelTier = "fast",
        run_id: str | None = None,
        response_format: ResponseFormat | None = None,
    ) -> StructuredResult:
        """Request JSON and validate it locally with the supplied Pydantic model."""
        instruction: ChatCompletionMessageParam = {
            "role": "system",
            "content": (
                "Return only JSON matching this schema, without a Markdown code fence.\n"
                + json.dumps(schema.model_json_schema(), ensure_ascii=False)
            ),
        }
        config = self._models[tier]
        client = await self._client(tier, config)
        options: CompletionOptions = {}
        if response_format is not None:
            options["response_format"] = response_format
        async with self._trace(tier, run_id, "llm.complete") as trace:
            result = await client.chat.completions.create(
                model=config.model, messages=[instruction, *messages], **options
            )
            trace.update(result)
            if not result.choices or result.choices[0].message.content is None:
                raise StructuredOutputError("Model returned no structured content")
            content = result.choices[0].message.content.strip()
            if fenced := _JSON_FENCE.fullmatch(content):
                content = fenced[1]
            return schema.model_validate_json(content)
