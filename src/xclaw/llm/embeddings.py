"""Batched, traced embeddings for the intelligence funnel."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from math import isfinite
from typing import TYPE_CHECKING, Protocol

import httpx

from xclaw.config import has_api_key
from xclaw.network_policy import resolve_outbound_route_async

if TYPE_CHECKING:
    from openai import AsyncOpenAI

    from xclaw.config import Settings
    from xclaw.storage.db import Database

EMBEDDING_BATCH_SIZE = 16


class EmbeddingProvider(Protocol):
    async def embed(self, texts: Sequence[str], *, run_id: str) -> list[list[float]]: ...


def validate_embeddings(vectors: list[list[float]], size: int) -> None:
    dim = len(vectors[0]) if vectors else 0
    if (
        len(vectors) != size
        or not dim
        or any(
            len(vector) != dim or not all(isfinite(value) for value in vector) or not any(vector)
            for vector in vectors
        )
    ):
        raise ValueError("Provider returned invalid embedding vectors")


class OpenAIEmbeddingProvider:
    def __init__(self, client: AsyncOpenAI, db: Database | None, model: str) -> None:
        self._client = client
        self._db = db
        self._model = model

    async def embed(self, texts: Sequence[str], *, run_id: str) -> list[list[float]]:
        vectors = []
        for start in range(0, len(texts), EMBEDDING_BATCH_SIZE):
            batch = list(texts[start : start + EMBEDDING_BATCH_SIZE])
            started = time.perf_counter()
            response = None
            status = "error"
            try:
                response = await self._client.embeddings.create(
                    input=batch, model=self._model, encoding_format="float"
                )
                ordered = sorted(response.data, key=lambda item: item.index)
                if [item.index for item in ordered] != list(range(len(batch))):
                    raise ValueError("Provider returned unexpected embedding indices")
                returned = [item.embedding for item in ordered]
                validate_embeddings(returned, len(batch))
                if vectors and len(vectors[0]) != len(returned[0]):
                    raise ValueError("Provider changed embedding dimension between batches")
                vectors.extend(returned)
                status = "ok"
            finally:
                if self._db is not None:
                    usage = response.usage if response else None
                    self._db.record_trace(
                        run_id=run_id,
                        span_name="llm.embed",
                        model=self._model,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        prompt_tokens=usage.prompt_tokens if usage else 0,
                        status=status,
                        metadata={"items": len(batch), "usage_reported": usage is not None},
                    )
        return vectors


def embedding_client(
    settings: Settings, http_client: httpx.AsyncClient | None = None,
) -> AsyncOpenAI | None:
    """Construct an SDK client with its built-in retries when embedding is configured."""
    key = settings.embed_api_key.strip()
    if not has_api_key(key):
        return None

    from openai import AsyncOpenAI

    return AsyncOpenAI(
        api_key=key,
        base_url=settings.embed_base_url,
        timeout=settings.http_timeout_seconds,
        max_retries=2,
        **({"http_client": http_client} if http_client is not None else {}),
    )


@asynccontextmanager
async def configured_embeddings(
    settings: Settings, db: Database | None
) -> AsyncIterator[EmbeddingProvider | None]:
    """Open a traced embedding provider for the duration of an operation."""
    route = await resolve_outbound_route_async(settings, db)
    async with AsyncExitStack() as stack:
        http_client = None
        if route.selected:
            http_client = await stack.enter_async_context(httpx.AsyncClient(
                **route.client_kwargs(), timeout=settings.http_timeout_seconds,
            ))
        client = embedding_client(settings, http_client)
        if client is None:
            yield None
        else:
            await stack.enter_async_context(client)
            yield OpenAIEmbeddingProvider(client, db, settings.embed_model)
