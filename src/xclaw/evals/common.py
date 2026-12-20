"""Fixtures, provider setup, and usage accounting for the evaluation tracks."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from enum import StrEnum
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from xclaw.config import Settings, has_api_key
from xclaw.storage.db import Database

_DATASETS = Path(__file__).with_name("datasets")
Record = TypeVar("Record", bound=BaseModel)


class EvalMode(StrEnum):
    OFFLINE = "offline"
    LIVE = "live"


def dataset_path(name: str) -> Path:
    directory = _DATASETS if _DATASETS.is_dir() else Path(__file__).parents[3] / "evals/datasets"
    return directory / name


def read_jsonl(name: str, schema: type[Record]) -> list[Record]:
    return [
        schema.model_validate_json(line)
        for line in dataset_path(name).read_text(encoding="utf-8").splitlines()
    ]


def fraction(numerator: int | float, denominator: int | float) -> float:
    return numerator / denominator if denominator else 0.0


def token_estimate(text: str) -> int:
    """Stable UTF-8 byte heuristic shared by the offline stubs and L2 projection."""
    return (len(text.encode("utf-8")) + 3) // 4


@asynccontextmanager
async def providers(
    db: Database,
    mode: EvalMode,
    settings: Settings,
    *,
    rag: bool = False,
) -> AsyncIterator:
    if mode == EvalMode.OFFLINE:
        from xclaw.evals.offline import LocalEmbedding, OfflineRouter

        yield OfflineRouter(db), LocalEmbedding(db, settings.embed_model)
        return

    from xclaw.llm.embeddings import configured_embeddings
    from xclaw.llm.router import ModelRouter

    if rag:
        if not any(map(has_api_key, (settings.l1_api_key, settings.l2_api_key))):
            raise ValueError("Live RAG needs XCLAW_L1_API_KEY or XCLAW_L2_API_KEY.")
        if not has_api_key(settings.embed_api_key):
            raise ValueError("Live RAG needs XCLAW_EMBED_API_KEY to run the vector ablations.")
    elif not has_api_key(settings.l1_api_key):
        raise ValueError("Live triage needs XCLAW_L1_API_KEY.")

    async with AsyncExitStack() as stack:
        router = await stack.enter_async_context(ModelRouter(settings, db))
        embedder = await stack.enter_async_context(configured_embeddings(settings, db))
        yield router, embedder
