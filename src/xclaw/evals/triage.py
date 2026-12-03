"""Track A runs the actual L0 dedup and L1 triage stages on isolated fixtures."""

from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, StrictBool

from xclaw.config import Settings
from xclaw.evals.common import EvalMode, fraction, providers, read_jsonl, token_estimate
from xclaw.models import RawItem, SourceConfig, SourceType
from xclaw.pipeline.dedup import run_dedup
from xclaw.pipeline.triage import run_triage
from xclaw.storage.db import Database

L2_COMPLETION_BUDGET = 500


class TriageItem(BaseModel):
    id: str
    source_type: SourceType
    source_id: str
    title: str
    summary: str
    url: str
    published_at: datetime
    gold_cluster_id: str
    gold_relevant: StrictBool
    category: Literal["high_value", "duplicate_high_value", "borderline", "noise"]


def load_items() -> list[TriageItem]:
    return read_jsonl("triage_eval.jsonl", TriageItem)


def _pairs(counts: Counter) -> int:
    return sum(count * (count - 1) // 2 for count in counts.values())


def _scores(tp: int, predicted: int, gold: int) -> dict[str, float]:
    precision = fraction(tp, predicted)
    recall = fraction(tp, gold)
    return {
        "precision": precision,
        "recall": recall,
        "f1": fraction(2 * precision * recall, precision + recall),
    }


def _cluster_scores(gold: list[str], predicted: list[int]) -> dict[str, float]:
    return _scores(
        _pairs(Counter(zip(gold, predicted, strict=True))),
        _pairs(Counter(predicted)),
        _pairs(Counter(gold)),
    )


def _l2_projection(item: TriageItem) -> int:
    # A fixed instruction/schema allowance plus the same item fields for both arms.
    evidence = item.model_dump_json(include={"title", "url", "summary", "published_at"})
    return 500 + token_estimate(evidence)


def _usage(
    input_tokens: int,
    calls: int,
    settings: Settings,
    mode: EvalMode,
    upstream: dict | None = None,
) -> dict:
    upstream = upstream or {}
    completion_tokens = calls * L2_COMPLETION_BUDGET
    input_rate = settings.l2_input_usd_per_million
    output_rate = settings.l2_output_usd_per_million
    priced = input_rate is not None and output_rate is not None
    estimated_cost = (
        (input_tokens * input_rate + completion_tokens * output_rate) / 1_000_000 if priced else 0.0
    )
    measured_tokens = upstream.get("prompt_tokens", 0) + upstream.get("completion_tokens", 0)
    return {
        "l0_l1_tokens": measured_tokens,
        "l2_input_tokens": input_tokens,
        "l2_output_tokens": completion_tokens,
        "total_tokens": measured_tokens + input_tokens + completion_tokens,
        "cost_usd": float(upstream.get("cost_usd", 0)) + estimated_cost,
        "unpriced_calls": upstream.get("unpriced_calls", 0)
        + (calls if mode == EvalMode.LIVE and not priced else 0),
    }


def _metrics(
    items: dict[int, TriageItem],
    selected: set[int],
    clusters: list[int],
) -> dict:
    gold_events = {item.gold_cluster_id for item in items.values() if item.gold_relevant}
    gold_ids = {id_ for id_, item in items.items() if item.gold_relevant}
    selected_events = {items[id_].gold_cluster_id for id_ in selected}
    noise = items.keys() - gold_ids
    return {
        "duplicates": _cluster_scores(
            [item.gold_cluster_id for item in items.values()],
            clusters,
        ),
        "high_value": _scores(
            len(gold_events & selected_events),
            len(selected_events),
            len(gold_events),
        ),
        "high_value_items": _scores(len(gold_ids & selected), len(selected), len(gold_ids)),
        "noise_rejection": fraction(len(noise - selected), len(noise)),
        "selected": len(selected),
    }


async def run_triage_eval(
    mode: EvalMode = EvalMode.OFFLINE,
    sample: int | None = None,
) -> dict:
    """Estimate downstream L2 usage while running L0 and L1 in full."""
    mode = EvalMode(mode)
    if sample is not None and sample < 1:
        raise ValueError("Sample size must be positive.")
    rows = load_items()[:sample]
    settings = Settings(_env_file=None) if mode == EvalMode.OFFLINE else Settings()
    with TemporaryDirectory(prefix="xclaw-triage-") as directory:
        return await _evaluate(rows, settings, mode, Path(directory))


async def _evaluate(rows: list[TriageItem], settings: Settings, mode: EvalMode, root: Path) -> dict:
    settings = settings.model_copy(
        update={
            "profile_path": root / "profile.md",
            "l2_max_items": len(rows),  # Evaluate the funnel in one batch without a per-run quota.
            **(
                {
                    "embed_model": "offline-lexical",
                    "l2_input_usd_per_million": None,
                    "l2_output_usd_per_million": None,
                    "l1_min_score": 6.5,
                    "dedup_similarity_threshold": 0.86,
                    "dedup_window_days": 7,
                }
                if mode == EvalMode.OFFLINE
                else {}
            ),
        }
    )
    db = Database(root / "eval.db")
    db.init_schema()
    sources = {item.source_id: item.source_type for item in rows}
    for source_id, kind in sources.items():
        db.upsert_source(SourceConfig(id=source_id, name=source_id, type=kind))
    items = {}
    now = max(item.published_at for item in rows)
    for item in rows:
        raw_id, inserted = db.insert_raw_item(
            RawItem(
                source_id=item.source_id,
                source_type=item.source_type,
                external_id=item.id,
                title=item.title,
                summary=item.summary,
                url=item.url,
                published_at=item.published_at,
                fetched_at=now,
            )
        )
        if not inserted or raw_id is None:
            raise ValueError(f"Duplicate fixture URL for {item.id}")
        items[raw_id] = item

    started = perf_counter()
    async with providers(db, mode, settings) as (router, embedder):
        dedup = await run_dedup(
            db,
            embedder,
            model=settings.embed_model,
            run_id="triage-eval",
            threshold=settings.dedup_similarity_threshold,
            window_days=settings.dedup_window_days,
            now=now,
        )
        triage = await run_triage(
            db,
            router,
            settings,
            cluster_ids=dedup.cluster_ids,
            run_id="triage-eval",
        )
    latency = (perf_counter() - started) * 1000

    observed = {row["id"]: row for row in db.list_raw_items(item_ids=list(items))}
    selected_clusters = set(triage.selected_cluster_ids)
    selected = {row["id"] for row in triage.items if row["cluster_id"] in selected_clusters}
    baseline = _metrics(items, set(items), list(items))
    funnel = _metrics(items, selected, [observed[id_]["cluster_id"] for id_ in items])
    baseline["usage"] = _usage(sum(map(_l2_projection, items.values())), len(items), settings, mode)
    funnel["usage"] = _usage(
        sum(_l2_projection(items[id_]) for id_ in selected),
        len(selected),
        settings,
        mode,
        db.get_run_usage("triage-eval"),
    )
    selected_events = {items[id_].gold_cluster_id for id_ in selected}
    missed = {}
    for id_, item in items.items():
        if not item.gold_relevant or item.gold_cluster_id in selected_events:
            continue
        row = observed[id_]
        previous = missed.get(item.gold_cluster_id)
        if previous is None or (previous["deduped"] and row["status"] != "deduped"):
            missed[item.gold_cluster_id] = {
                "id": item.id,
                "title": item.title,
                "reason": row["l1_reason"]
                or (
                    "Merged into another representative"
                    if row["status"] == "deduped"
                    else f"Pipeline status: {row['status']}"
                ),
                "deduped": row["status"] == "deduped",
            }
    return {
        "mode": mode.value,
        "items": len(items),
        "baseline": baseline,
        "funnel": funnel,
        "semantic_dedup": dedup.semantic_dedup,
        "merged": dedup.merged,
        "filtered": triage.filtered,
        "failed": triage.failed,
        "latency_ms": latency,
        "token_reduction_pct": 100
        * (1 - funnel["usage"]["total_tokens"] / baseline["usage"]["total_tokens"]),
        "false_negatives": [
            {key: row[key] for key in ("id", "title", "reason")} for row in missed.values()
        ],
        "false_positives": [
            {"id": items[id_].id, "title": items[id_].title, "reason": observed[id_]["l1_reason"]}
            for id_ in sorted(selected)
            if not items[id_].gold_relevant
        ],
    }
