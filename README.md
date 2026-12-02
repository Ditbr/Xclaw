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

## Debugging collection

Collections store raw entries in SQLite and in `vault/inbox`. Search returns notes
and digests by default. To inspect raw entries in FTS5, index and search the inbox
explicitly.

```bash
uv run xclaw collect --index-inbox
uv run xclaw search "tool-use" --include-inbox
```

## Chat with the knowledge base

Configure a model provider in your local `.env`. Chat uses L2 (strong) when its
API key is set and otherwise uses L1 (fast). Choose a tier explicitly with `--tier`.

```bash
uv run --extra llm xclaw chat
uv run --extra llm xclaw chat --ask "List three recent items with source links"
```

Interactive chat streams answers and shows tool activity. History lasts for the
session. Enter `/exit` to leave. Each turn uses a shared SQLite Trace ID for its
model requests. The configured model provider receives the conversation and the
selected tool results. Large results are saved in `data/tool_outputs/` and can be
read a page at a time within the chat. The temporary files are removed when the session closes.

To enable MCP, pass `--mcp-config config/mcp.yaml` or set `XCLAW_MCP_CONFIG`.
The YAML or JSON config is read at the start of every turn. Each stdio process
runs a command you configure. For example, a local server file can be exposed as
follows. Adjust the command and path to match your server.

```yaml
servers:
  demo:
    command: python
    args: [./path/to/mcp_server.py]
    tools: [echo]
```

Omit `tools` to expose all tools advertised by that server. In this example the
model sees `mcp_demo_echo`. See the [Stage 2 implementation guide](docs/learn.md#stage-2手写异步-agent-runtime-llm-路由与-mcp-工具层).

## Generate an intelligence digest

Preview L0 and L1 on a temporary copy with `XCLAW_L1_API_KEY`. To generate notes
and a digest, configure `XCLAW_L2_API_KEY` and run without `--dry-run`.

```bash
uv run --extra llm xclaw digest --dry-run --limit 35
uv run --extra llm xclaw digest --limit 35
```

The preview shows cluster counts, L1 scores, selection decisions, and reported
token usage. The limit applies to unscored items. Previously scored candidates
remain eligible for L2 for `XCLAW_L2_CANDIDATE_WINDOW_DAYS` (default 30). Configure
`XCLAW_EMBED_API_KEY` to enable semantic clustering. Without it, L0 creates one
cluster per new item. The preview can incur Embedding and L1 token usage and
leaves the source database and vault intact. A full run with new notes writes
them and a digest to the vault and indexes them for default `xclaw search`.
An empty run records its stats in SQLite.

## Project Docs

* **Roadmap & Architecture**: [docs/plan.md](docs/plan.md)
* **Issue & Fix Tracker**: [docs/fix.md](docs/fix.md)
* **Deep-Dive Learning Guide**: [docs/learn.md](docs/learn.md)

## Development

```bash
uv run --extra llm pytest
uv run ruff check src tests
```
