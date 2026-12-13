# Xclaw benchmark

**Offline deterministic benchmark.** Fictional fixtures and local providers. Metrics and token estimates are reproducible. Wall-clock timings vary by machine. API spend was $0. No live benchmark was run.

## Track A — Triage funnel

120 reports. L0 semantic clustering enabled. L0 merged 26, L1 filtered 59, and 0 reports failed scoring.

| Metric | All to L2 | L0 + L1 + selected L2 |
| --- | ---: | ---: |
| Duplicate pairwise precision | 0.0% | 88.2% |
| Duplicate pairwise recall | 0.0% | 100.0% |
| Duplicate pairwise f1 | 0.0% | 93.8% |
| High-value event precision | 36.8% | 94.3% |
| High-value event recall | 100.0% | 94.3% |
| High-value event f1 | 53.8% | 94.3% |
| High-value item precision | 50.0% | 94.3% |
| High-value item recall | 100.0% | 55.0% |
| High-value item f1 | 66.7% | 69.5% |
| Noise rejection | 0.0% | 96.7% |
| Reports sent to L2 | 120 | 35 |
| L0/L1 tokens | 0 | 36,736 |
| Estimated L2 input tokens | 68,637 | 20,461 |
| Estimated L2 output tokens | 60,000 | 17,500 |
| Total tokens | 128,637 | 74,697 |
| Known cost subtotal (USD) | 0.000000 | 0.000000 |
| Unpriced calls (including projected L2) | 0 | 0 |
| Token reduction | — | **41.9319%** |
| Cost reduction | — | — |
| Wall time through L2 selection (ms) | — | 310.9 |

High-value event recall credits any selected report covering a relevant event. Item recall shows how many individual reports survived. Borderline items count as noise. Baseline assigns a singleton to every report. The funnel uses the fixture profile and one batch sized to the sample, so the production per-run L2 cap does not truncate the comparison.

L2 projections count a 500-token prompt allowance plus the item metadata estimate and a 500-token output allowance per call. L2 calls, context/history lookup, and L2 wall time are outside this run. Live L0/L1 tokens use reported usage when available. Offline provider tokens use one token per four UTF-8 bytes, rounded up with message overhead. A cost subtotal can be incomplete when pricing or usage is missing.

### Bad cases

**Missed high-value events (2)**

- triage-029 · VaultPrune preserves memory sources across summary rebuilds — Outside the profile topics
- triage-044 · ScopeLock: Session-local preferences for agent memory — Merged into another representative

**Non-relevant reports sent to L2 (2)**

- triage-120 · MCP tool routing sample app adds a second weather endpoint — Core topic with a reported integration test
- triage-072 · Vector retrieval optimization for game collision meshes — Core topic with a reported benchmark

## Track B — Knowledge-base RAG

45 questions, 20 indexed chunks, retrieval clock frozen at 2025-08-29.

Single-hop strategies use the same keyword rewrite and return up to five distinct notes. Agentic RAG can fetch five notes per query and use up to ten for synthesis over two hops. Full-evidence recall uses the evidence passed to synthesis. Full evidence @5 controls for that larger budget. MRR uses the first gold rank in the available list.

Citation precision is the mean share of distinct cited IDs present in the evidence. A citation-free answer scores zero on both citation metrics. The zero-hallucination citation metric requires at least one verified ID and no invalid IDs. Key-fact coverage uses normalized phrase matches and measures a different property from citation validity.

Offline citation repair ran 10 times. The stub injects invalid IDs on a deterministic subset of initial agentic drafts. The answer scorer uses only the final draft.

### Overall

| Strategy | N | Recall@5 | MRR | Full evidence | Full evidence @5 | Citation precision | Zero-hallucination citations | Key-fact coverage | Avg hops | Avg ms | Avg tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 45 | 99.3% | 0.926 | 96.7% | 96.7% | 100.0% | 100.0% | 71.1% | 1.00 | 4.3 | 1,001 |
| BM25 Only | 45 | 98.1% | 0.919 | 93.3% | 93.3% | 100.0% | 100.0% | 71.1% | 1.00 | 2.8 | 802 |
| Hybrid (RRF + Time Decay) | 45 | 98.9% | 0.876 | 96.7% | 96.7% | 100.0% | 100.0% | 71.1% | 1.00 | 4.8 | 1,000 |
| Agentic Multi-hop RAG | 45 | 99.3% | 0.876 | 100.0% | 96.7% | 100.0% | 100.0% | 71.1% | 1.67 | 10.3 | 2,934 |

### Single hop

| Strategy | N | Recall@5 | MRR | Full evidence | Full evidence @5 | Citation precision | Zero-hallucination citations | Key-fact coverage | Avg hops | Avg ms | Avg tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 15 | 100.0% | 0.811 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 4.2 | 955 |
| BM25 Only | 15 | 100.0% | 0.833 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 2.6 | 635 |
| Hybrid (RRF + Time Decay) | 15 | 100.0% | 0.772 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 4.8 | 960 |
| Agentic Multi-hop RAG | 15 | 100.0% | 0.772 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 7.0 | 2,260 |

### Multi hop

| Strategy | N | Recall@5 | MRR | Full evidence | Full evidence @5 | Citation precision | Zero-hallucination citations | Key-fact coverage | Avg hops | Avg ms | Avg tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 15 | 97.8% | 1.000 | 93.3% | 93.3% | 100.0% | 100.0% | 68.9% | 1.00 | 4.7 | 1,023 |
| BM25 Only | 15 | 97.8% | 1.000 | 93.3% | 93.3% | 100.0% | 100.0% | 68.9% | 1.00 | 3.3 | 880 |
| Hybrid (RRF + Time Decay) | 15 | 100.0% | 0.922 | 100.0% | 100.0% | 100.0% | 100.0% | 68.9% | 1.00 | 4.7 | 1,020 |
| Agentic Multi-hop RAG | 15 | 97.8% | 0.922 | 100.0% | 93.3% | 100.0% | 100.0% | 68.9% | 2.00 | 12.6 | 2,986 |

### Temporal evolution

| Strategy | N | Recall@5 | MRR | Full evidence | Full evidence @5 | Citation precision | Zero-hallucination citations | Key-fact coverage | Avg hops | Avg ms | Avg tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 15 | 100.0% | 0.967 | 100.0% | 100.0% | 100.0% | 100.0% | 64.4% | 1.00 | 4.0 | 1,025 |
| BM25 Only | 15 | 96.7% | 0.922 | 93.3% | 93.3% | 100.0% | 100.0% | 64.4% | 1.00 | 2.6 | 892 |
| Hybrid (RRF + Time Decay) | 15 | 96.7% | 0.933 | 93.3% | 93.3% | 100.0% | 100.0% | 64.4% | 1.00 | 4.9 | 1,021 |
| Agentic Multi-hop RAG | 15 | 100.0% | 0.933 | 100.0% | 100.0% | 100.0% | 100.0% | 64.4% | 2.00 | 11.3 | 3,556 |

### Bad-case inspection

**Naive Vector RAG** — 1 evidence misses, 22 incomplete fact sets, 0 citation failures.

- rag-30 · How does Feishu deduplicate votes after delivery retry; how does bounded feedback interact with time-aware ranking? — missing evidence note-hybrid-decay, missing facts unique constraint, bounded recency factor.
- rag-26 · What gets indexed in FTS5; how is an embedding backfill ordered; how does hybrid retrieval prevent duplicate notes? — missing facts title, tags, and chunk text, deduplicating by document.
- rag-38 · How did initial Feishu intake handle retry duplicates; how did the later feedback ranker use accepted votes? — missing facts durable event key, bounded tanh multiplier.

**BM25 Only** — 2 evidence misses, 22 incomplete fact sets, 0 citation failures.

- rag-30 · How does Feishu deduplicate votes after delivery retry; how does bounded feedback interact with time-aware ranking? — missing evidence note-hybrid-decay, missing facts unique constraint, bounded recency factor.
- rag-44 · What did the first temporal hybrid ranker freeze; what did later RAG evaluation check for historical comparisons? — missing evidence note-hybrid-decay, missing facts as-of clock.
- rag-26 · What gets indexed in FTS5; how is an embedding backfill ordered; how does hybrid retrieval prevent duplicate notes? — missing facts title, tags, and chunk text, deduplicating by document.

**Hybrid (RRF + Time Decay)** — 1 evidence misses, 22 incomplete fact sets, 0 citation failures.

- rag-44 · What did the first temporal hybrid ranker freeze; what did later RAG evaluation check for historical comparisons? — missing evidence note-hybrid-decay, missing facts as-of clock.
- rag-26 · What gets indexed in FTS5; how is an embedding backfill ordered; how does hybrid retrieval prevent duplicate notes? — missing facts title, tags, and chunk text, deduplicating by document.
- rag-30 · How does Feishu deduplicate votes after delivery retry; how does bounded feedback interact with time-aware ranking? — missing facts unique constraint, bounded tanh multiplier.

**Agentic Multi-hop RAG** — 0 evidence misses, 22 incomplete fact sets, 0 citation failures.

- rag-26 · What gets indexed in FTS5; how is an embedding backfill ordered; how does hybrid retrieval prevent duplicate notes? — missing facts title, tags, and chunk text, deduplicating by document.
- rag-30 · How does Feishu deduplicate votes after delivery retry; how does bounded feedback interact with time-aware ranking? — missing facts unique constraint, bounded tanh multiplier.
- rag-38 · How did initial Feishu intake handle retry duplicates; how did the later feedback ranker use accepted votes? — missing facts durable event key, bounded tanh multiplier.

## Track C — Agent tool use and guardrails

Production Feishu routing, URL validation, scheduling, and agent tool calls run against isolated SQLite and Vault fixtures with scripted model responses and mocked DNS and HTTP.

| Category | Cases | Passed | Pass rate |
| --- | ---: | ---: | ---: |
| Overall | 34 | 34 | 100.0% |
| ssrf_guardrails | 7 | 7 | 100.0% |
| url_and_post_parsing | 5 | 5 | 100.0% |
| admin_isolation | 10 | 10 | 100.0% |
| schedule_engine | 7 | 7 | 100.0% |
| agent_trajectories | 5 | 5 | 100.0% |

### Case outcomes

| Case | Result |
| --- | --- |
| ssrf-ipv4-loopback | Pass |
| parsing-cjk-agent-route | Pass |
| admin-open-bind | Pass |
| schedule-once-local | Pass |
| agent-fresh-search-prompt | Pass |
| ssrf-ipv6-loopback | Pass |
| parsing-bare-url-archive | Pass |
| admin-open-disable | Pass |
| schedule-daily-same-day | Pass |
| agent-finalize-after-tool | Pass |
| ssrf-link-local | Pass |
| parsing-rich-text-post | Pass |
| admin-configured-bind | Pass |
| schedule-daily-rollover | Pass |
| agent-read-url-read-only | Pass |
| ssrf-private-ipv4 | Pass |
| parsing-locale-wrapped-post | Pass |
| admin-configured-disable | Pass |
| schedule-weekly-rollover | Pass |
| agent-memory-after-clear | Pass |
| ssrf-file-scheme | Pass |
| parsing-markdown-ingest | Pass |
| admin-configured-add | Pass |
| schedule-past-once | Pass |
| agent-invalid-github-repo | Pass |
| ssrf-redirect-loopback | Pass |
| admin-guest-bind-denied | Pass |
| schedule-invalid-weekday | Pass |
| ssrf-public-https | Pass |
| admin-guest-disable-denied | Pass |
| schedule-invalid-clock | Pass |
| admin-guest-add-denied | Pass |
| admin-guest-status | Pass |
| admin-guest-list | Pass |

---

## Live production-corpus RAG evaluation (Real models + LLM-as-a-Judge)

> **Run date**: `2026-12-13` · **Corpus**: 125 real production notes (`2,201` indexed chunks, `BAAI/bge-m3` embeddings, read-only SQLite WAL snapshot) · **Generator & Judge**: `deepseek-flash` (judge calls billed under isolated `judge-*` run IDs so strategy token/latency metrics remain unpolluted) · **Questions**: 18 bilingual queries (`6` single-hop, `6` multi-hop, `6` temporal evolution; 12 English + 6 Chinese cross-lingual queries over English arXiv, GitHub Releases, and blog notes) · **Clock**: `2026-12-13`.

```bash
uv run --no-sync xclaw eval rag --mode live \
  --db data/xclaw.db \
  --questions live_rag_eval.jsonl \
  --as-of 2026-12-13 \
  --judge \
  --output live-rag-benchmark.md
```

### Overall (18 real-corpus bilingual questions)

| Strategy | N | Recall@5 | MRR | Full evidence | Full evidence @5 | Citation precision | Zero-hallucination citations | Key-fact coverage | Avg hops | Avg ms | Avg tokens | Faithfulness | Judge correctness |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 18 | 97.2% | 0.917 | 91.7% | 91.7% | 94.4% | 94.4% | 75.9% | 1.00 | 11,424.5 | 2,827 | 99.6% | 91.2% |
| BM25 Only | 18 | 94.4% | 0.861 | 91.7% | 91.7% | 88.9% | 88.9% | 52.3% | 1.00 | 8,164.0 | 2,522 | 96.8% | 64.8% |
| Hybrid (RRF + Time Decay) | 18 | 97.2% | 0.872 | 91.7% | 91.7% | 100.0% | 100.0% | 57.9% | 1.00 | 12,587.5 | 2,930 | 99.6% | 71.1% |
| **Agentic Multi-hop RAG** | 18 | **97.2%** | **0.972** | **100.0%** | 91.7% | **100.0%** | **100.0%** | **77.3%** | 1.83 | 25,516.6 | 8,498 | 98.1% | **97.1%** |

### Breakdown by category (Judge correctness / Full evidence / Citation validity)

| Category (N=6 each) | Naive Vector | BM25 Only | Hybrid (RRF + Decay) | Agentic Multi-hop |
| --- | :---: | :---: | :---: | :---: |
| **Single hop** (Judge correctness / Citations) | 95.0% / 83.3% | 79.3% / 83.3% | 81.7% / 100.0% | **96.7%** / **100.0%** |
| **Multi hop** (Judge correctness / Full evidence) | 89.2% / 100.0% | 51.7% / 100.0% | 54.2% / 100.0% | **95.3%** / **100.0%** |
| **Temporal evolution** (Judge correctness / Full evidence) | 89.5% / 83.3% | 63.3% / 83.3% | 77.5% / 83.3% | **99.2%** / **100.0%** |

### Key findings & real bad-case analysis

1. **Doc-level recall hides chunk fragmentation (`live-09`, `live-17`)**: On real multi-chunk notes (`2,201` chunks across 125 notes), single-hop `BM25 Only` and `Hybrid` achieved `91.7%–100%` doc-level recall, yet their LLM-as-a-Judge correctness dropped to **64.8%** and **71.1%**. Bad-case inspection showed BM25 frequently matched YAML frontmatter/header chunks (`chunk_index=0`), supplying title-level excerpts that lacked technical details; the generator stayed faithful (`96.8%–99.6%`) and reported insufficient evidence. **Agentic Multi-hop RAG** detected the gap on hop 1, invoked `inspect_doc_ids` to read the full notes on hop 2, and lifted correctness to **97.1%** (`99.2%` on temporal evolution) with **100.0%** full-evidence recall and **100.0%** zero-hallucination citations.
2. **Cross-lingual & long-horizon temporal resilience (`live-18`)**: On a Chinese query comparing April 2025 `Qwen3` against July 2025 `Qwen3-Coder` (~17 months old relative to the `2026-12-13` clock), `BM25 Only` missed both gold notes (`15.0%` correctness) due to CJK-to-English lexical mismatch, and single-hop `Hybrid` missed `Qwen3-Coder` under recency decay (`70.0%`). `Agentic Multi-hop RAG` issued targeted bilingual sub-queries and recovered both notes (`100%` evidence, `99.2%` temporal correctness).
3. **Why LLM-as-a-Judge complements exact phrase matching (`live-07`, `live-11`)**: Exact English substring `Key-fact coverage` scored only `77.3%` for Agentic RAG because Chinese/paraphrased answers expressed terms such as `"prefix tree"` as `"前缀树"` or `"Model Runner V1 is removed"` as `"Model Runner V1 was removed"`. Semantic LLM-as-a-Judge correctly graded those responses at **97.1%** correctness while still catching genuine omissions (e.g., omitting `1,800 problems` in `live-12`).
4. **Latency/cost trade-off & concrete next optimization**: Single-hop `Naive Vector RAG` (`BAAI/bge-m3`) offers a strong fast path (**91.2%** correctness, **99.6%** faithfulness, `11.4 s`, `2,827` tokens), whereas `Agentic Multi-hop RAG` invests ~`2.2x` latency / `3.0x` tokens (`25.5 s`, `8,498` tokens) to guarantee `100%` full-evidence recall, `100%` citation validity, and `97.1%` correctness on complex multi-hop and temporal queries. As a direct takeaway from the BM25/Hybrid bad cases, stripping YAML frontmatter before chunk indexing (or adding parent-chunk expansion) is the highest-leverage next step to lift single-hop Hybrid without incurring multi-hop latency.
