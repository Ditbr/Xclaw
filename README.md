# Xclaw

[![CI](https://github.com/Ditbr/Xclaw/actions/workflows/ci.yml/badge.svg)](https://github.com/Ditbr/Xclaw/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Tests](https://img.shields.io/badge/tests-1025%20passed-2ea44f)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)

Xclaw is a local-first Python AI agent that turns recurring technical feeds into a searchable knowledge base, serves multi-channel assistants (Feishu, QQ Official Bot v2, Personal QQ via OneBot v11), and ships with zero-dependency production observability and reproducible 3-track evaluations.

- **Proactive intelligence & cost-controlled triage.** Heartbeat deduplicates, scores, and synthesizes RSS, arXiv, and GitHub Releases through an L0/L1/L2 funnel with checkpoint auto-resume (`FIX-039`) and transient retry backoffs (`FIX-040`). SQLite-backed custom feeds, topic watches, monthly/daily/weekly reminders, and weekly cross-note reports run continuously.
- **Local knowledge base & Agentic RAG.** An Obsidian-compatible Markdown Vault and SQLite WAL share document IDs. FTS5 BM25 + `sqlite-vec` hybrid retrieval (RRF + calibrated time decay) feeds bounded multi-hop RAG with automated citation verification and repair.
- **Multi-channel async runtime.** A hand-written `asyncio` `AgentLoop` (no external agent framework) powers Feishu WebSocket, QQ Official Bot v2, Personal QQ (OneBot v11 `casual`/`full` modes), and interactive CLI chat. Supports streaming tool-call aggregation, tool-result folding/pagination, cross-session memory (`user_memories`), MCP stdio tool discovery, and `open_id`/user allowlist admin isolation.
- **Multimodal intake, generation & live research.** Archive public URLs, arXiv papers, and GitHub repos with hop-by-hop DNS SSRF guardrails, or ingest PDFs (with Vision OCR fallback), Office files (`.docx`/`.pptx`/`.xlsx` via pure-Python zip-bomb-safe OOXML), and text files with SHA-256 dedup. Stream Qwen3-VL image QA, generate/edit images (`generate_image`/`edit_image`), export native `.pdf`/`.docx`/`.xlsx`/`.pptx`/`.md`/`.csv`/`.json` files (`generate_file`), and run live research (`web_search` with multi-key Tavily rotation, Bocha fallback, and zero-key arXiv/GitHub/HN fallback).
- **Production observability, diagnostics & alerting.** A 100%-offline single-file light dashboard monitors all bots via lock-free atomic JSON runtime snapshots, zero-dependency `/proc` + cgroup hardware telemetry, **27 automated health checks** (0–100 score, interactive vs. background pipeline p95 latency split, diagnostic drill-down drawer), and PushPlus outage/warning/recovery notifications.

## Observability dashboard preview

> Sanitized demo captures of the zero-CDN, single-file offline dashboard (`src/xclaw/observability/index.html`) — zero external `<script>`/`<link>` tags, zero `innerHTML`, pure inline SVG charts.

<table>
  <tr>
    <td><img src="docs/assets/dashboard-monitor.png" alt="Xclaw Monitoring Center Dashboard" /></td>
    <td><img src="docs/assets/dashboard-analytics.png" alt="Xclaw Model Latency and Token Analytics" /></td>
  </tr>
  <tr>
    <td align="center"><b>Monitoring Center</b> · Health score ring, 3-channel live bot status, hardware &amp; diagnostic alerts</td>
    <td align="center"><b>Model &amp; Cost Analytics</b> · Interactive vs. pipeline p95 latency split, 7-day call/token trends</td>
  </tr>
</table>

## System architecture

```mermaid
flowchart LR
    Sources["arXiv · GitHub Releases · RSS/Atom"] --> Collect["Heartbeat Collector (retry + checkpoint)"]
    Collect --> L0["L0 · Semantic Dedup"]
    L0 --> L1["L1 · Profile Scoring"]
    L1 --> L2["L2 · Synthesis & Digest"]
    L2 --> Vault["Obsidian Markdown Vault"]
    L2 --> DB["SQLite · WAL, FTS5, sqlite-vec"]

    subgraph Channels["Multi-Channel Surfaces"]
        Feishu["Feishu WebSocket"]
        QQ["QQ Official Bot v2"]
        OneBot["Personal QQ (OneBot v11)"]
        CLI["Interactive CLI"]
    end

    Channels --> Ingest["Multimodal Ingest · URL (SSRF-safe), PDF/OCR, Office"]
    Ingest --> L2
    DB -->|Historical Evidence| L2

    DB --> Search["Hybrid Retrieval · RRF + Time Decay"]
    Search --> RAG["Agentic Multi-hop RAG · Citation Check"]
    Chat["Async AgentLoop · Tool Folding"] --> Search
    Chat <--> MCP["MCP Stdio Tools"]
    Chat --> Media["Vision QA · Image Gen/Edit · File Export"]
    Chat --> Web["Live Search · URL & Repo Readers"]

    Channels <--> Chat
    Feishu -->|/ask| RAG
    DB <-->|History, Memory & Jobs| Scheduler["WatchScheduler (daily/weekly/monthly)"]
    Scheduler --> Channels
    L2 --> Feishu

    Channels -->|Atomic Runtime JSON| Obs["Offline Dashboard & 27-Check Diagnostics"]
    DB -->|Read-Only Traces & Metrics| Obs
    Obs -->|Outage / Warning / Recovery| Alerts["PushPlus Alerts"]
```

## Core design trade-offs

| ADR | Decision | Trade-off |
| --- | --- | --- |
| ADR-01 | Hand-written `asyncio` runtime and OpenAI-compatible SDK | Direct control over streaming, tool execution, cancellation, and context budgets. Application owns retry boundaries and provider quirks. |
| ADR-02 | SQLite WAL, FTS5, `sqlite-vec` and Markdown Vault | Single local database plus portable Obsidian Vault with online WAL backups. Application reconciles writes and SQLite serializes writers. |
| ADR-03 | Profile-aware L1 screening before L2 synthesis | Caps L2 spend and makes triage inspectable. Thresholds and prompts require calibration against recall targets. |
| ADR-04 | Outbound long connections (Feishu WS / QQ WS v2 / OneBot WS) | Zero public webhook ports required. Bot services manage reconnect state, redelivery dedup, and async offloading. |
| ADR-05 | MCP SDK for external tools | Reuses standard tool schemas and dynamic discovery. Each stdio server adds a subprocess and tool trust boundary. |
| ADR-06 | Zero-dependency offline observability & atomic file telemetry | Decouples bot processes from dashboard uptime with negligible RAM overhead on small hosts (`1.8 GiB`). |

## Benchmark results

All three tracks run deterministically against reproducible offline fixtures and local or mocked providers. [Full report and metric definitions](docs/benchmark.md)

| Track | Sample | Verified results |
| --- | --- | --- |
| A · Triage funnel (offline) | 120 reports | **41.93%** projected token reduction (120 → 35 reports sent to L2), **94.3%** high-value event recall, **96.7%** noise interception |
| B · Knowledge-base RAG (offline) | 45 questions | Hybrid Recall@5 **98.9%** (MRR **0.876**). Agentic Multi-hop Recall@5 **99.3%**, full-evidence recall **100.0%** (`96.7%` at fixed top-5), citation validity **100.0%** |
| B · **Live real-corpus RAG** (`BAAI/bge-m3` + `deepseek-flash` + LLM-as-a-Judge) | 18 bilingual questions over 125 real notes (2,201 chunks) | Agentic Multi-hop: **97.1%** Judge correctness (**99.2%** temporal), **98.1%** Faithfulness, **100.0%** full-evidence recall & citation validity, MRR **0.972** — vs. BM25 **64.8%** / Hybrid **71.1%** / Vector **91.2%** Judge correctness |
| C · Agent tool use and guardrails (offline) | 34 cases across 5 categories | **34/34 (100.0%)** — SSRF guardrails 7/7, URL & Feishu post parsing 5/5, admin `open_id` isolation 10/10, schedule engine 7/7, AgentLoop multi-tool trajectories 5/5 |

## Production snapshot

Verified on **December 13, 2026** after continuous multi-week operation on a single Aliyun Shanghai ECS host (`2 vCPU / 1.8 GiB RAM / 2.0 GiB Swap`, zero public ports exposed via private Tailscale HTTPS):

- **Multi-container footprint**: **5 containers** (`dashboard`, Feishu + Heartbeat, QQ Official v2, Personal QQ OneBot + lightweight NapCat) running stably at **100/100 dashboard health score** (`0` critical / `0` warning) with **`529 MiB` available RAM** and `0.07` CPU load.
- **Knowledge base & throughput**: **125 synthesized notes**, **26 digests** (including automated 7-day trend weeklies), **2,201 / 2,201 searchable chunks embedded (100.0% vector coverage)**, **0 failed raw items** across **14 configured sources**.
- **Reliability & latency**: **1,221 recorded LLM traces** (**3.07M tokens** processed), **0% 24h error rate**, **7.66 s** interactive chat 24h p95 latency, **37.54 s** background pipeline 24h p95 latency, backed by daily WAL hot backups (`xclaw backup --keep 7`) and 15-minute Vault Git sync. [Deployment and verification](docs/deploy.md)

## Quick start

### Local with uv

```bash
uv sync --frozen --group dev --extra llm --extra vec --extra feishu --extra qq --extra web
cp -n .env.example .env
uv run --no-sync xclaw init
uv run --no-sync xclaw collect
uv run --no-sync xclaw status
uv run --no-sync xclaw dashboard
```

Open the [dashboard](http://127.0.0.1:8000) to inspect bot health, hardware telemetry, diagnostics, runs, notes, and traces. Set `XCLAW_DASHBOARD_TOKEN` to enable Bearer token authentication. For model-backed features, set the L1/L2 API keys in `.env`; set the embedding key, base URL, and model for semantic deduplication and vector retrieval.

For live web search, `XCLAW_TAVILY_API_KEY` accepts a single key or a comma-separated list (`key1,key2`) with round-robin failover to remaining keys, then Bocha, then zero-key providers.

Source collection uses a 30-day publication-date window by default (`XCLAW_COLLECT_MAX_AGE_DAYS`, overridable via `collect --max-age-days N` or `params.max_age_days` in `sources.yaml`; `0` disables the filter).

```bash
uv run --no-sync xclaw digest --dry-run --limit 35
uv run --no-sync xclaw digest --limit 35
uv run --no-sync xclaw index-vectors
uv run --no-sync xclaw ask "How does cursor recovery compare with snapshots?" --max-hops 2
uv run --no-sync xclaw chat
```

`index-vectors` backfills missing chunk embeddings. Hybrid search degrades cleanly to BM25 when vector retrieval is unavailable. Chat accepts `--mcp-config config/mcp.yaml` for stdio MCP tools. [Runtime and MCP configuration](docs/learn.md#24-mcp-工具发现和配置重载)

### Docker Compose

Prepare writable `data/` and `vault/` directories once. The [deployment guide](docs/deploy.md#local-docker-compose) covers bind-mount permissions, backups, and proxy configuration.

```bash
docker compose up -d
```

The dashboard listens on `127.0.0.1:8000`. Enable bot profiles as needed:

- Feishu + Heartbeat: `docker compose --profile feishu up -d` (`xclaw serve --with-heartbeat`)
- QQ Official Bot v2 (`q.qq.com` WebSocket v2): `docker compose --profile qq up -d` (`xclaw serve-qq`)
- Personal QQ (OneBot v11 forward WebSocket): `docker compose --profile onebot up -d` (`xclaw serve-onebot`)

For OneBot v11 (NapCatQQ, LLOneBot, or Lagrange), configure `XCLAW_ONEBOT_WS_URL`, optional `XCLAW_ONEBOT_ACCESS_TOKEN`, and `XCLAW_ONEBOT_MODE=casual|full`:

- `casual` (default): brief conversational chat, image generation/editing (`/edit <要求>`), and multi-format file export (including PDF).
- `full`: unlocks knowledge-base RAG, web research, persistent user memory, watch jobs, link/document ingestion, and admin allowlist (`XCLAW_ONEBOT_ADMIN_USER_IDS`).

Group chats support `叫我 <昵称>` nickname registration, `群成员名单`, `@` mentions, and configurable progress notices (`XCLAW_QQ_PROGRESS_NOTICE_SECONDS`, default `12s`). Generated attachments under `data/generated` are automatically pruned every 6 hours (`14 days / 50 files / 100 MiB`, while preserving each chat's latest image for follow-up edits).

### Feishu

Enable bot capability on a Feishu custom app with long-connection event delivery (`im.message.receive_v1` and `card.action.trigger`), set `XCLAW_FEISHU_APP_ID` and `XCLAW_FEISHU_APP_SECRET` in `.env`, and optionally restrict admin commands with `XCLAW_FEISHU_ADMIN_OPEN_IDS`.

```bash
uv run --no-sync xclaw serve --with-heartbeat
```

| Task | Feishu | CLI |
| --- | --- | --- |
| Collect and synthesize | `/collect`, `/digest`, `/weekly [days]` (default 7) | `xclaw run-heartbeat --loop`, `xclaw weekly --push-feishu` |
| Ask and search | Natural chat, `/ask <question>` (multi-hop RAG), `/search`, `/recent`, `/status`, `/web <query>` | `xclaw chat`, `xclaw ask`, `xclaw search`, `xclaw status` |
| Ingest and analyze | `/ingest <url>`, bare URL, PDF (with Vision OCR fallback), Office (`.docx`/`.pptx`/`.xlsx`), `.txt`/`.md`/`.csv`, or image QA | `xclaw ingest <url_or_file>` |
| Generate & edit media | Natural prompt for `generate_image` / `generate_file`; attach image or `/edit <要求>` (`/改图`) | |
| Chat & memory | `/clear`, `/memory`, `/memory add <text>`, `/memory del <id>` | |
| Settings & sources | `/bind`, `/unbind`, `/profile`, `/prefix [text\|clear]`, `/sources [add\|remove]` | |
| Schedule | `/watch`, `/remind`, `/jobs`, `/runjob <id>`, `/unjob <id>` | |
| Operate & evaluate | | `xclaw resume --latest`, `xclaw backup --keep 7`, `xclaw sync-vault`, `xclaw eval all --mode offline` |

## Reproduce the evaluation

```bash
# Deterministic offline 3-track benchmark
uv run --no-sync xclaw eval all --mode offline --output /tmp/xclaw-benchmark.md

# Live workspace-corpus RAG benchmark with LLM-as-a-Judge (read-only SQLite snapshot)
uv run --no-sync xclaw eval rag --mode live --db data/xclaw.db --questions questions.jsonl --judge
```

Isolate a track with `eval triage`, `eval rag`, or `eval trajectory` (`--sample N` supported). `eval rag` supports `--db`, `--questions`, `--as-of`, and `--judge` (scoring faithfulness and semantic correctness under separate token accounting).

## Project docs

| Document | Contents |
| --- | --- |
| [Plan](docs/plan.md) | Architecture, ADRs, milestones, and acceptance evidence |
| [Fix log](docs/fix.md) | 41 production & eval incident analyses (`FIX-001`–`FIX-041`) |
| [Learning guide](docs/learn.md) | Source walkthrough, résumé STAR bullets, Top 5 troubleshooting stories & demo script |
| [Benchmark](docs/benchmark.md) | Offline 3-track evaluation, ablations, metric definitions, and bad cases |
| [Deployment](docs/deploy.md) | Docker Compose, Aliyun ECS, authentication, backups, and operations |

## Development

CI runs Ruff linting, the full offline test suite (**1,025 passed**), and deterministic 3-track offline evaluation on every push to `main`.

```bash
uv run ruff check src tests
uv run pytest -q
uv run xclaw eval all --mode offline --output /tmp/xclaw-benchmark.md
git diff --check
```

## License

Released under the [MIT License](LICENSE).
