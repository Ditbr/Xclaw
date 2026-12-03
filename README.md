# Xclaw

> A Python-native, local-first **Proactive Intelligence & Agentic RAG Knowledge-Base Agent**.

Xclaw is built from first principles (no black-box agent frameworks) to combine:
1. **Proactive Heartbeat & 3-Stage Cost-Aware Funnel**: L0 semantic dedup/clustering → L1 lightweight model triage (guided by `PROFILE.md` + user feedback) → L2 deep synthesis linked with historical knowledge.
2. **Dual-Write Local Knowledge Base**: Human-readable Markdown/Obsidian Vault + single-file SQLite (`WAL` + `FTS5` + `sqlite-vec`) with hybrid retrieval, time decay, and citation grounding.
3. **Async Agent Runtime + MCP + Feishu WebSocket**: Hand-written `asyncio` agent loop with SQLite checkpointing, MCP tool support, and Feishu interactive cards (`👍/👎/Deep Dive`).
4. **Dual-Track Eval Harness**: Quantified benchmarks for both Triage Funnel efficiency and Agentic Multi-hop RAG quality.

## Quick Start

```bash
uv sync --group dev --extra llm --extra vec --extra feishu --extra web
cp -n .env.example .env

# Initialize SQLite database & Markdown vault
uv run --no-sync xclaw init

# Run multi-source async collection (arXiv + GitHub Releases + RSS)
uv run --no-sync xclaw collect

# Inspect database & vault status
uv run --no-sync xclaw status
```

## Debugging collection

Collections store raw entries in SQLite and in `vault/inbox`. Search returns notes
and digests by default. To inspect raw entries in FTS5, index and search the inbox
explicitly.

```bash
uv run --no-sync xclaw collect --index-inbox
uv run --no-sync xclaw search "tool-use" --include-inbox
```

## Chat with the knowledge base

Configure a model provider in your local `.env`. Chat uses L2 (strong) when its
API key is set and otherwise uses L1 (fast). Choose a tier explicitly with `--tier`.

```bash
uv run --no-sync xclaw chat
uv run --no-sync xclaw chat --ask "List three recent items with source links"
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
uv run --no-sync xclaw digest --dry-run --limit 35
uv run --no-sync xclaw digest --limit 35
```

The preview shows cluster counts, L1 scores, selection decisions, and reported
token usage. The limit applies to unscored items. Previously scored candidates
remain eligible for L2 for `XCLAW_L2_CANDIDATE_WINDOW_DAYS` (default 30). Configure
`XCLAW_EMBED_API_KEY` to enable semantic clustering. Without it, L0 creates one
cluster per new item. The preview can incur Embedding and L1 token usage and
leaves the source database and vault intact. A full run with new notes writes
them and a digest to the vault and indexes them for default `xclaw search`.
An empty run records its stats in SQLite.

## Schedule and resume collection

```bash
uv run --no-sync xclaw run-heartbeat --limit 35
uv run --no-sync xclaw run-heartbeat --loop --interval 360
uv run --no-sync xclaw resume RUN_ID
uv run --no-sync xclaw resume --latest
```

Heartbeat collects configured sources before running the same funnel as
`digest`. The loop starts a run immediately and waits between successful runs.
Its default interval is `XCLAW_HEARTBEAT_INTERVAL_MINUTES=360`. The
POSIX lock at `data/.heartbeat.lock` is shared by heartbeat, digest, and resume.

On a pipeline failure, SIGINT, or SIGTERM, the CLI reports how to resume the
unfinished run. `resume` without a run ID also selects the latest unfinished
checkpointed run. The resumed run uses its original L2 selection, skips
completed notes, and publishes one digest with all notes from that run.
Configure model request timeouts with `XCLAW_LLM_TIMEOUT_SECONDS` (120 seconds
by default). Collectors use `XCLAW_HTTP_TIMEOUT_SECONDS` (20 seconds by default).

## Search and ask the knowledge base

```bash
uv run --no-sync xclaw search "replay cursor" --mode bm25
uv run --no-sync xclaw index-vectors
uv run --no-sync xclaw search "how offsets are recovered" --mode vector
uv run --no-sync xclaw search "replay cursor" --mode hybrid
uv run --no-sync xclaw ask "How does cursor recovery compare with snapshots?" --max-hops 2
```

`search` and `ask` default to `hybrid`. Hybrid uses BM25 alone when there is no
embedding key or no eligible indexed vector. Configure `XCLAW_EMBED_API_KEY`,
`XCLAW_EMBED_BASE_URL`, and `XCLAW_EMBED_MODEL` to enable vector retrieval.
`index-vectors` backfills missing vectors for the configured model. Run it
after changing models or when adding previously stored notes and digests.
New Heartbeat notes are indexed automatically when embedding is configured.
Use `--include-inbox` on any of these commands to opt into explicitly indexed
inbox chunks.

`ask` uses L1 for query planning and L2 for synthesis when both are configured.
With a single key it uses that tier throughout. It shows verified document IDs,
their sources, and a warning if any citations remain unverified or an answer
has no verified citations. Model and embedding calls send the relevant question,
text, or evidence to the providers configured in `.env`.

## Run the Feishu bot

1. Enable the bot capability in a Feishu custom app. Give it permission to
   send messages and receive private messages or group @mentions as needed.
2. Choose long connection delivery for events and callbacks, subscribe to
   `im.message.receive_v1` and `card.action.trigger`. Start `xclaw serve` with
   the credentials from step 3 when the console asks for a connection, then
   publish the app.
   [Feishu Python event setup](https://open.feishu.cn/document/server-side-sdk/python--sdk/handle-events)
   · [Interactive card quick start](https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/quick-start)
3. Set `XCLAW_FEISHU_APP_ID` and `XCLAW_FEISHU_APP_SECRET` in `.env`.
   For scheduled digest delivery, set `XCLAW_FEISHU_DEFAULT_CHAT_ID` to a chat
   the bot can message.

```bash
uv run --no-sync xclaw serve
uv run --no-sync xclaw serve --with-heartbeat --interval 360
```

Send a question or use `/status`, `/recent`, `/search QUERY`, `/like DOC_ID`,
`/dislike DOC_ID`, or `/dive DOC_ID`. In group chats, @mention the bot.
Scheduled runs with new notes push a digest card to the configured chat.
The card buttons record feedback for retrieval and the next L1 scoring pass
or queue a deep dive in the current chat. Press Ctrl+C to stop the server.
The optional Heartbeat uses the same workspace lock as the standalone commands.

## Open the observability dashboard

Install the dashboard with `uv sync --extra web`. Add `--extra llm` to the
same sync for configured query embeddings and evaluation.

```bash
uv run --no-sync xclaw dashboard
uv run --no-sync xclaw dashboard --host 127.0.0.1 --port 8080
```

Open [the local dashboard](http://127.0.0.1:8000) to inspect source activity,
funnel counts, pipeline checkpoints, traces, and Markdown notes. The page
serves its styles and scripts locally. Hybrid search uses BM25 and adds vector
retrieval when the configured embedding model has indexed vectors. Query
embeddings use the configured provider, while the dashboard database
connection remains read-only.

Set `XCLAW_DASHBOARD_TOKEN` before exposing the server beyond localhost. Enter
the token in the dashboard or send `Authorization: Bearer <token>` to JSON
endpoints. The API also accepts `?token=...`. The CLI warns about an
unauthenticated non-local bind.

## Run evaluations

Install the SDK with `uv sync --extra llm`, retaining other extras as needed.

```bash
uv run --no-sync xclaw eval triage --mode offline
uv run --no-sync xclaw eval rag --mode offline --sample 9
uv run --no-sync xclaw eval all --mode offline --output docs/benchmark.md
```

Offline runs use fixed fixtures, local providers, and temporary SQLite
databases. Each command can write Markdown with `--output PATH`. The
`evals/run_triage_eval.py` and `evals/run_rag_eval.py` scripts expose the same
options when run in the Xclaw environment.

Live triage needs `XCLAW_L1_API_KEY` and optionally `XCLAW_EMBED_API_KEY` for
semantic deduplication. Live RAG needs `XCLAW_EMBED_API_KEY` and at least one
of `XCLAW_L1_API_KEY` or `XCLAW_L2_API_KEY`. Live triage runs L0 and L1 and
projects L2 usage. Live RAG makes provider calls for queries, indexing, and
answers. Start with `--sample N` to bound the number of examples.

The checked-in report contains the offline results, metric definitions, and
failure examples. [Stage 5 benchmark](docs/benchmark.md)

## Project Docs

* **Roadmap & Architecture**: [docs/plan.md](docs/plan.md)
* **Issue & Fix Tracker**: [docs/fix.md](docs/fix.md)
* **Deep-Dive Learning Guide**: [docs/learn.md](docs/learn.md)

## Development

```bash
uv run --no-sync pytest -v
uv run --no-sync ruff check src tests evals
git diff --check
```
