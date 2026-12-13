"""Text-only offline providers. Only the optional judge sees expected facts."""

import json
import re
from collections import Counter
from collections.abc import Sequence
from hashlib import blake2b
from time import perf_counter
from types import SimpleNamespace

from xclaw.agent.rag import HopAssessment, QueryPlan
from xclaw.evals.common import fraction, token_estimate
from xclaw.evals.rag import JudgeVerdict, _normalize
from xclaw.pipeline.triage import TriageDecision
from xclaw.storage.db import Database

_WORD = re.compile(r"[a-z0-9]+")
_IDENTIFIER = re.compile(r"\b[a-zA-Z][a-z]+[A-Z][A-Za-z]+\b")
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "besides",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "during",
        "every",
        "first",
        "following",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "i",
        "if",
        "in",
        "initial",
        "into",
        "is",
        "it",
        "its",
        "later",
        "more",
        "of",
        "on",
        "or",
        "once",
        "only",
        "original",
        "s",
        "should",
        "some",
        "than",
        "that",
        "the",
        "their",
        "then",
        "these",
        "they",
        "this",
        "to",
        "two",
        "under",
        "up",
        "use",
        "used",
        "using",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "without",
        "would",
        "early",
        "after",
        "each",
        "also",
        "both",
    ]
)
_TOPICS = (
    "context packer packing prompt attachment omission",
    "memory preferences provenance transcript tombstone",
    "mcp schemas stdio negotiation quotas capability",
    "durable checkpoint recovery intent replay atomic idempotency",
    "bm25 fts5 lexical quoting",
    "vector embeddings cosine dense backfill dimension",
    "hybrid fusion rrf reciprocal rank recency decay",
    "rag reflection decomposition followup hops",
    "citation citations repair allowlist attribution",
    "feishu websocket intake votes feedback",
    "evaluation benchmark replay evidence recall facts",
    "dashboard observability trace traces usage pricing",
)
_CORE = (
    "agent",
    "agentic",
    "rag",
    "mcp",
    "context engineering",
    "context packing",
    "vector retrieval",
    "hybrid search",
    "feishu bot",
    "feishu deduplicate",
    "model routing",
    "agent loop",
    "tool use",
    "embedding index",
    "tool retries",
    "llm router",
    "retrieval migration",
    "prompt attachment",
    "fts query",
    "lexical query",
    "rank fusion",
    "rrf",
    "embedding model",
    "semantic memory",
    "protected prompt",
    "citation validity",
    "supporting citation",
    "follow-up search",
    "provider responses",
)
_SIGNAL = (
    "benchmark",
    "replay",
    "ablation",
    "regression test",
    "integration test",
    "migration",
    "reproduced",
    "regression",
    "tests cover",
    "compaction tests",
)
_PROMO = ("promotional", "sponsored", "vendor", "new icons", "stock illustrations", "screenshots")


def keywords(text: str) -> list[str]:
    return [word for word in _WORD.findall(text.lower()) if word not in _STOP]


def search_terms(text: str) -> str:
    """Use the same compact keyword rewrite for each single-hop retrieval arm."""
    aliases = {"intents": "intent", "tombstones": "tombstone", "replayed": "replay"}
    words = list(dict.fromkeys(aliases.get(word, word) for word in keywords(text)))
    topic_vocabulary = {term for topic in _TOPICS for term in topic.split()}
    focused = [word for word in words if word in topic_vocabulary]
    return " ".join((focused or words)[:3]) or text[:200]


class LocalEmbedding:
    """Hash lexical features and shared topic indicators into a small fixed vector."""

    def __init__(self, db: Database, model: str) -> None:
        self._db = db
        self._model = model

    async def embed(self, texts: Sequence[str], *, run_id: str) -> list[list[float]]:
        started = perf_counter()
        vectors = []
        for text in texts:
            text = re.sub(r"\[\[[^\]]+\]\]", "", text)
            terms = Counter(keywords(text))
            vector = [0.0] * 192
            for word, count in terms.items():
                bucket = int.from_bytes(blake2b(word.encode(), digest_size=2).digest()) % 180
                vector[bucket] += min(count, 2)
            for identifier, count in Counter(_IDENTIFIER.findall(text)).items():
                if count > 1:
                    key = identifier.lower()
                    bucket = int.from_bytes(blake2b(key.encode(), digest_size=2).digest()) % 180
                    vector[bucket] += 14
            for i, topic in enumerate(_TOPICS, start=180):
                vector[i] = min(3, sum(term in terms for term in topic.split()))
            if not any(vector):
                vector[0] = 1.0
            vectors.append(vector)
        self._db.record_trace(
            run_id=run_id,
            span_name="llm.embed",
            model=self._model,
            prompt_tokens=sum(map(token_estimate, texts)),
            latency_ms=(perf_counter() - started) * 1000,
            metadata={"cost_known": True, "usage_estimated": True},
        )
        return vectors


def _aspects(question: str) -> list[str]:
    return [part.strip() for part in question.split(";") if part.strip()]


def _triage(system: str, payload: dict) -> TriageDecision:
    text = (payload["title"] + " " + payload["summary"]).lower()
    profile_terms = set(keywords(system.split("User profile:", 1)[-1]))
    item_terms = set(keywords(text))
    technical_topics = {"tool", "agent", "memory", "context", "rag", "mcp"}
    core_match = any(re.search(rf"\b{re.escape(term)}\b", text) for term in _CORE)
    relevant = core_match or bool(
        technical_topics & profile_terms & item_terms
        and {"agent", "triage", "embedding", "embeddings", "retrieval"} & item_terms
    )
    signals = [signal for signal in _SIGNAL if signal in text]
    if any(term in text for term in _PROMO):
        return TriageDecision(
            relevance=3,
            novelty=2,
            reason="Promotional or cosmetic update",
            tags=[],
        )
    if relevant and signals:
        return TriageDecision(
            relevance=9,
            novelty=7,
            reason=f"Core topic with a reported {signals[0]}",
            tags=["technical-evidence"],
        )
    return TriageDecision(
        relevance=6 if relevant else 2,
        novelty=3 if not signals else 6,
        reason=("No measured change described" if relevant else "Outside the profile topics"),
        tags=[],
    )


def _judge(payload: dict) -> JudgeVerdict:
    answer = payload["answer"]
    excerpts = [f" {_normalize(item['excerpt'])} " for item in payload["evidence"]]
    claims = [
        claim
        for line in answer.splitlines()
        if (claim := _normalize(re.sub(r"\s+\[[^\]]+\]$", "", line)))
    ]
    supported = sum(any(f" {claim} " in excerpt for excerpt in excerpts) for claim in claims)
    normalized = f" {_normalize(answer)} "
    facts = payload["expected_facts"]
    covered = sum(f" {_normalize(fact)} " in normalized for fact in facts)
    return JudgeVerdict(
        faithfulness=fraction(supported, len(claims)),
        answer_correctness=fraction(covered, len(facts)),
        reason=(
            f"Offline phrase matching found {supported} of {len(claims)} answer lines in the "
            f"excerpts and {covered} of {len(facts)} expected facts in the answer."
        ),
    )


class OfflineRouter:
    """Deterministic query decomposition, reflection, and extractive cited synthesis."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def _trace(self, messages, output: str, run_id: str, stage: str, started: float) -> None:
        self._db.record_trace(
            run_id=run_id,
            span_name="llm.complete",
            model="offline-rubric",
            prompt_tokens=sum(4 + token_estimate(msg["content"]) for msg in messages),
            completion_tokens=token_estimate(output),
            latency_ms=(perf_counter() - started) * 1000,
            metadata={"cost_known": True, "usage_estimated": True, "stage": stage},
        )

    async def complete_structured(self, messages, schema, *, run_id, **_options):
        started = perf_counter()
        user = messages[-1]["content"]
        if schema is TriageDecision:
            result = _triage(messages[0]["content"], json.loads(user))
        elif schema is JudgeVerdict:
            result = _judge(json.loads(user))
        elif schema is QueryPlan:
            aspects = _aspects(user) or [user[:200]]
            result = QueryPlan(
                sub_queries=[search_terms(aspects[0])],
                needs_comparison=len(aspects) > 1,
            )
        elif schema is HopAssessment:
            payload = json.loads(user)
            pending = [
                query
                for query in map(search_terms, _aspects(payload["question"]))
                if query not in payload["executed_queries"]
            ]
            retrieved = [
                set(keywords(hit["title"] + " " + hit["snippet"]))
                for hit in payload["retrieved"]
            ]

            def evidence_overlap(query: str) -> int:
                terms = set(keywords(query))
                return max((len(terms & excerpt) for excerpt in retrieved), default=0)

            # Prioritize unsearched facets least represented in the first-hop evidence.
            pending.sort(key=evidence_overlap)
            result = HopAssessment(
                sufficient=not pending,
                follow_up_queries=pending[:2],
                reason="Verify outstanding facets independently" if pending else "Facets searched",
            )
        else:
            raise TypeError(f"Unsupported offline response schema: {schema.__name__}")
        self._trace(messages, result.model_dump_json(), run_id, schema.__name__, started)
        return result

    async def complete(self, messages, *, run_id, **_options):
        started = perf_counter()
        payload = json.loads(messages[1]["content"])
        question = payload["question"]
        evidence = payload["evidence"]
        lines = []
        for aspect in _aspects(question):
            terms = set(keywords(aspect))
            ranked = []
            for item in evidence:
                title_overlap = len(terms & set(keywords(item["title"])))
                # Related-note references are navigation, not passages used for synthesis.
                excerpt = item["excerpt"].split("## Related notes", 1)[0]
                for sentence in re.split(r"(?<=[.!?])\s+|\n+", excerpt):
                    if not sentence or sentence.startswith("#"):
                        continue
                    overlap = len(terms & set(keywords(sentence)))
                    if overlap:
                        ranked.append((overlap + title_overlap, item["doc_id"], sentence))
            if ranked:
                ranked.sort(key=lambda value: -value[0])
                best_score = ranked[0][0]
                for score, doc_id, sentence in ranked[:2]:
                    if score >= max(1, best_score - 1):
                        lines.append(f"{sentence} [{doc_id}]")
        result = "\n".join(dict.fromkeys(lines)) or "The available excerpts do not answer this."
        repair = len(messages) > 2
        # Inject a reproducible drafting error only in the agentic strategy.
        inject_error = blake2b(question.encode(), digest_size=1).digest()[0] % 5 == 0
        if not repair and evidence and run_id.startswith("agentic-") and inject_error:
            result += " [note-invalid-draft]"
        self._trace(messages, result, run_id, "repair" if repair else "answer", started)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])
