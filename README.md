# Xclaw

Xclaw is a local-first Python agent that turns recurring technical feeds into a searchable knowledge base and answers questions with source citations.

- **Proactive intelligence.** Heartbeat runs an L0/L1/L2 funnel to deduplicate, score against a user profile, and synthesize selected items with historical notes. The five default sources are arXiv AI & Agents, a GitHub Releases feed covering seven agent ecosystem repos, Lil'Log, Simon Willison's Weblog, and OpenAI News.
- **Local knowledge base and multi-hop RAG.** An Obsidian-compatible Markdown Vault and SQLite share document IDs. FTS5 and vector retrieval feed bounded follow-up searches and citation checks.
- **Multi-turn Feishu assistant.** The async `AgentLoop` keeps per-chat memory in SQLite (`chat_messages`) and stores runtime settings in `app_settings`. The WebSocket bot delivers digests and uses card votes to inform triage and ranking. CLI chat supports streaming, tool-result folding, and MCP discovery.
- **Live research and instant ingest.** `web_search` accepts `time_range` and tries Tavily, Bocha, then a zero-key arXiv, GitHub, and Hacker News fallback. `read_url` and `github_repo_updates` provide read-only research. SSRF-hardened ingest turns arXiv papers, GitHub repos, and HTML pages into L2 notes in the Vault and SQLite, with vector indexing when embeddings are configured.
- **Topic watches and reminders.** Create scheduled jobs in natural language using Beijing time. Jobs persist in `watch_jobs` and deliver Feishu cards with controls to run a watch, pause a recurring job, or delete a job.
- **Inspectable runs.** SQLite checkpoints support resume. A read-only dashboard exposes the funnel, per-run trace timeline and token usage, alongside reproducible offline evaluations.

## System architecture

```mermaid
flowchart LR
    Sources["arXiv · GitHub Releases · RSS/Atom"] --> Collect["Heartbeat collection"]
    Collect --> L0["L0 · Semantic dedup"]
    L0 --> L1["L1 · Profile scoring"]
    L1 --> L2["L2 · Synthesis and digest"]
    L2 --> Vault["Markdown Vault"]
    L2 --> DB["SQLite · WAL, FTS5, vectors"]
    CLI["CLI"] --> Ingest["URL ingest · arXiv, GitHub, HTML"]
    Feishu["Feishu WebSocket"] --> Ingest
    Ingest --> L2
    DB -->|Historical evidence| L2
    Collect -->|Checkpoints| DB
    DB --> Search["Hybrid retrieval · RRF"]
    Search --> RAG["Multi-hop RAG · Citation checks"]
    Chat["Async AgentLoop · Tool folding"] --> Search
    Chat <--> MCP["MCP tools"]
    Chat --> Web["Live search · URL and repo readers"]
    CLI --> Chat
    CLI --> RAG
    Feishu --> Chat
    Feishu -->|/ask| RAG
    Feishu <-->|Chat memory and runtime settings| DB
    DB <-->|Watch jobs and reminders| Scheduler["Job scheduler"]
    Scheduler -->|Job cards| Feishu
    L2 --> Feishu
    Feishu -->|Feedback| DB
    DB -->|Preference examples| L1
    Chat -->|Traces| DB
    RAG -->|Traces| DB
    DB --> Dashboard["Read-only dashboard"]
```

## Core design trade-offs

| ADR | Decision | Trade-off |
| --- | --- | --- |
| ADR-01 | Hand-written `asyncio` runtime and OpenAI-compatible SDK | Direct control over streaming, tool execution and context budgets. The application owns cancellation, retry boundaries and provider quirks. |
| ADR-02 | SQLite WAL, FTS5, sqlite-vec and Markdown | One local database plus a portable Vault. The application reconciles their writes, and SQLite serializes writers. |
| ADR-03 | Profile-aware L1 screening before L2 synthesis | Caps how many items reach L2 and makes selection inspectable. Thresholds and prompts can miss valuable items and need calibration. |
| ADR-04 | Feishu outbound WebSocket | Receives events without a public webhook. The bot keeps a connection alive, handles redelivery, and queues slow work outside the callback. |
| ADR-05 | MCP SDK for external tools | Reuses standard tool schemas and discovery. Each configured stdio server adds a subprocess and a tool trust boundary. |

## Benchmark results

**Offline deterministic benchmark** on fictional fixtures and local providers. Track A uses 120 reports. Track B uses 20 notes and 45 questions. [Full report and metric definitions](docs/benchmark.md)

| Track | Metric | Verified result |
| --- | --- | --- |
| A · Triage | Reports selected for L2 | 120 → 35 |
| A · Triage | Estimated total tokens | 128,637 → 74,697 (**41.9319% reduction**) |
| A · Triage | High-value event recall / noise rejection | **94.3% / 96.7%** |
| B · RAG | Overall Recall@5, Hybrid / Agentic | **98.9% / 99.3%** |
| B · RAG | Multi-hop full-evidence recall, Naive Vector / Agentic | **93.3% / 100.0%** with each strategy's evidence budget, **93.3% / 93.3%** at five results |
| B · RAG | Agentic citation precision / key-fact coverage | 100.0% / 71.1% |

Track A projects L2 usage. Track B's citation metric checks whether cited IDs were present in the supplied evidence. The naive vector baseline also reached 99.3% overall Recall@5 and had a higher overall MRR than Agentic (0.926 vs. 0.876). [Benchmark methodology](docs/benchmark.md)

**FIX-022** bounded the recency penalty and added a literal OR fallback when strict BM25 results were sparse. On the same offline evaluation, both Hybrid and Agentic single-hop Recall@5 climbed from **80.0% to 100.0%**. Overall Recall@5 moved from **87.8% to 98.9%** for Hybrid and **92.6% to 99.3%** for Agentic. [Before/after results and ranking diagnosis](docs/fix.md#fix-022-track-b-eval-暴露-rrf-平坦梯度与时间衰减权重失衡导致旧高相关笔记被挤出-top-5)

**Live DeepSeek calibration** was performed separately on 35 real records:

- **L1 dry run.** At score threshold 6.5, 24 records were filtered (68.6%), 8 selected and 3 deferred. DeepSeek reported 24,545 input and 3,328 output tokens. Embeddings were disabled. [FIX-015](docs/fix.md#fix-015-补充-profilemd-缺失兜底并用真实模型对本地-35-条数据跑---dry-run-校准)
- **L1/L2 digest.** The primary database produced 8 notes across two runs and one digest covering the 6 notes from the follow-up run. The follow-up came after an L2 API timeout. Search found the notes and digest, and Chat returned note IDs and source links. The two runs reported a combined 44,368 input and 24,194 output tokens. [FIX-021](docs/fix.md#fix-021-提交并同步-stage-33-改动并补跑真实数据端到端-digest-验收)

## Quick start

### Local with uv

```bash
uv sync --frozen --group dev --extra llm --extra vec --extra feishu --extra web
cp -n .env.example .env
uv run --no-sync xclaw init
uv run --no-sync xclaw collect
uv run --no-sync xclaw status
uv run --no-sync xclaw dashboard
```

Open the [dashboard](http://127.0.0.1:8000) to inspect runs, notes and traces. Set `XCLAW_DASHBOARD_TOKEN` to enable API authentication and enter it in the dashboard. For model-backed features, set the L1/L2 API keys in `.env`. Set the embedding key, base URL and model for semantic deduplication and vector retrieval. Relevant inputs and selected evidence are sent to the configured providers when those features run.

```bash
uv run --no-sync xclaw digest --dry-run --limit 35
uv run --no-sync xclaw digest --limit 35
uv run --no-sync xclaw index-vectors
uv run --no-sync xclaw ask "How does cursor recovery compare with snapshots?" --max-hops 2
uv run --no-sync xclaw chat
```

`index-vectors` requires an embedding key and backfills existing documents. Hybrid search uses BM25 when vector retrieval is unavailable. The digest preview runs L0/L1 in a temporary database. For raw items, use `recent` or `collect --index-inbox` followed by `search --include-inbox`. Chat takes an optional `--mcp-config config/mcp.yaml` for stdio tools. [Runtime and MCP configuration](docs/learn.md#24-mcp-工具发现和配置重载)

### Docker Compose

Prepare writable `data/` and `vault/` directories once. The [deployment guide](docs/deploy.md#local-docker-compose) covers bind-mount permissions on Linux and Docker Desktop.

```bash
docker compose up -d
```

The dashboard is published at `127.0.0.1:8000`. To include the bot after configuring Feishu credentials, run `docker compose --profile feishu up -d`. The [deployment guide](docs/deploy.md) covers Aliyun Shanghai, 宝塔面板, proxy access and backups.

### Feishu

Enable bot capability for a Feishu custom app with permissions to send and receive messages. Select long-connection delivery and subscribe to `im.message.receive_v1` and `card.action.trigger`. Set `XCLAW_FEISHU_APP_ID` and `XCLAW_FEISHU_APP_SECRET` in `.env`. Start the bot when the console asks for a connection, then publish the app. For scheduled digests, send `/bind` in the target chat or set `XCLAW_FEISHU_DEFAULT_CHAT_ID`, which takes precedence. [Feishu event setup](https://open.feishu.cn/document/server-side-sdk/python--sdk/handle-events)

```bash
uv run --no-sync xclaw serve --with-heartbeat
```

Ask a question in a direct message or @mention the bot in a group. Follow-up questions use the same chat's history. Use `/help` for the command list, or use a digest card to vote or request a deep dive.

| Task | Commands |
| --- | --- |
| Chat and settings | `/clear` clears chat memory. `/bind` and `/unbind` manage the runtime digest target. `/profile` and `/prefix` show or update settings. `/sources` lists sources and toggles them. |
| Collect and query | `/collect` runs collection and synthesis. `/digest` shows the latest saved digest. `/ask <question>` runs local multi-hop RAG. `/search <query>`, `/recent`, and `/status` inspect the workspace. |
| Research and save links | `/web <query>` searches live sources. `/ingest <url>` or a standalone link, including a Feishu rich-text `post` link, archives a note. Use `xclaw ingest <url>` from the CLI. |
| Schedule | `/watch` and `/remind` create jobs. `/jobs` lists them, `/runjob <id>` runs a job now, and `/unjob <id>` deletes a job. |

Use `xclaw run-heartbeat --loop` for standalone Heartbeat scheduling and `xclaw resume --latest` to recover an interrupted checkpointed run.

## Reproduce the evaluation

```bash
uv run --no-sync xclaw eval all --mode offline --output /tmp/xclaw-benchmark.md
```

Run `eval triage` or `eval rag` to isolate a track. Both accept `--sample N`. Live mode calls configured providers. The checked-in report uses offline fixtures.

## Project docs

| Document | Contents |
| --- | --- |
| [Plan](docs/plan.md) | Architecture, ADRs, milestones and acceptance evidence |
| [Fix log](docs/fix.md) | Reproductions, root causes and verification |
| [Learning guide](docs/learn.md) | Implementation walkthrough, résumé STAR bullets and interview demo |
| [Benchmark](docs/benchmark.md) | Offline evaluation, ablations, metric definitions and bad cases |
| [Deployment](docs/deploy.md) | Docker Compose, Aliyun Shanghai and 宝塔面板, authentication and backups |

## Development

The offline test suite passed all **290 tests**.

```bash
.venv/bin/pytest -q
.venv/bin/ruff check src tests evals
git diff --check
```
