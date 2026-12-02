# Xclaw

> A Python-native, local-first **Proactive Intelligence & Agentic RAG Knowledge-Base Agent**.

Xclaw is built from first principles (no black-box agent frameworks) to combine:
1. **Proactive Heartbeat & 3-Stage Cost-Aware Funnel**: L0 semantic dedup/clustering → L1 lightweight model triage (guided by `PROFILE.md` + user feedback) → L2 deep synthesis linked with historical knowledge.
2. **Dual-Write Local Knowledge Base**: Human-readable Markdown/Obsidian Vault + single-file SQLite (`WAL` + `FTS5` + `sqlite-vec`) with hybrid retrieval, time decay, and citation grounding.
3. **Async Agent Runtime + MCP + Feishu WebSocket**: Hand-written `asyncio` agent loop with SQLite checkpointing, MCP tool support, and Feishu interactive cards (`👍/👎/Deep Dive`).
4. **Dual-Track Eval Harness**: Quantified benchmarks for both Triage Funnel efficiency and Agentic Multi-hop RAG quality.

## Quick Start (Stage 1)

```bash
uv sync --group dev --extra llm
cp -n .env.example .env

# Initialize SQLite database & Markdown vault
uv run xclaw init

# Run multi-source async collection (arXiv + GitHub Releases + RSS)
uv run xclaw collect

# Inspect database & vault status
uv run xclaw status
```

## Debugging collection and model routing

Collections store raw entries in SQLite and in `vault/inbox`. Search returns notes
and digests by default. To inspect raw entries in FTS5, index and search the inbox
explicitly.

```bash
uv run xclaw collect --index-inbox
uv run xclaw search "tool-use" --include-inbox
```

For Stage 2 model routing, fill in the L1 and L2 provider settings in your local
`.env`. The optional input and output rates enable cost estimates in the
`traces` table. See the [model routing guide](docs/learn.md#22-模型路由与调用记账).

## Project Docs

* **Roadmap & Architecture**: [docs/plan.md](docs/plan.md)
* **Issue & Fix Tracker**: [docs/fix.md](docs/fix.md)
* **Deep-Dive Learning Guide**: [docs/learn.md](docs/learn.md)

## Development

```bash
uv run --extra llm pytest
uv run ruff check src tests
```
