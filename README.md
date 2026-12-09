# Xclaw

Xclaw is a local-first Python agent that turns recurring technical feeds into a searchable knowledge base and answers questions with source citations.

- **Proactive intelligence.** Heartbeat deduplicates, scores, and synthesizes RSS, arXiv, and GitHub feeds through an L0/L1/L2 funnel. SQLite-backed custom feeds, topic watches, reminders, collector alerts, and weekly cross-note reports support ongoing research.
- **Local knowledge base.** An Obsidian-compatible Markdown Vault and SQLite share document IDs. FTS5 and vector retrieval feed bounded multi-hop RAG with citation checks.
- **Multi-turn Feishu assistant.** The WebSocket bot's async `AgentLoop` persists chat history in `chat_messages` and cross-session preferences in `user_memories`. It patches a single thinking card with tool progress and the final answer via `im.v1.message.patch`. An `open_id` allowlist gates admin actions when configured. CLI chat supports streaming, tool-result folding, and MCP discovery.
- **Multimodal intake, generation, and live research.** Import URLs, arXiv papers, and GitHub repos with SSRF guardrails, or archive PDFs (with Vision OCR fallback for scans/mind maps), Office documents (`.docx`, `.pptx`, `.xlsx` via pure-Python zip-bomb-safe OOXML + Vision OCR fallback), and `.txt`/`.md`/`.csv` files (SHA-256 dedup). Feishu and QQ bots stream Qwen3-VL image QA, generate images (`generate_image`), edit images (`edit_image`), and export native `.md`/`.txt`/`.csv`/`.json`/`.docx`/`.xlsx`/`.pptx`/`.pdf` files (`generate_file`). PDF export renders CJK and English Markdown on paginated A4 pages using pure Python. `web_search` supports `time_range` and tries Tavily, Bocha, then a zero-key arXiv, GitHub, and Hacker News fallback. `read_url` and `github_repo_updates` are read-only.
- **Operations.** Resume from SQLite checkpoints, back up the live WAL database and Vault, and sync the Vault via Git. The read-only dashboard shows pipeline traces, costs, assistant activity, and a masked `/api/jobs` view protected when a dashboard token is configured.

## System architecture

```mermaid
flowchart LR
    Sources["arXiv · GitHub Releases · RSS/Atom"] --> Collect["Heartbeat collection"]
    Collect --> L0["L0 · Semantic dedup"]
    L0 --> L1["L1 · Profile scoring"]
    L1 --> L2["L2 · Synthesis and digest"]
    L2 --> Vault["Markdown Vault"]
    L2 --> DB["SQLite · WAL, FTS5, vectors"]
    CLI["CLI"] --> Ingest["Ingest · public URLs, PDF, Office & text files"]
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
    Feishu <-->|Chat history, long-term memory and settings| DB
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

All three tracks use reproducible offline fixtures and local or mocked providers. [Full report and metric definitions](docs/benchmark.md)

| Track | Sample | Verified results |
| --- | --- | --- |
| A · Triage funnel | 120 reports | **41.93%** projected token reduction (120 → 35 reports sent to L2), **94.3%** high-value event recall, **96.7%** noise interception |
| B · Knowledge-base RAG | 45 questions | Hybrid Recall@5 **98.9%** (MRR **0.876**). Agentic Multi-hop Recall@5 **99.3%**, full-evidence recall **100.0%** with its synthesis evidence budget, citation validity **100.0%** |
| C · Agent tool use and guardrails | 34 cases across 5 categories | **34/34 (100.0%)**. SSRF guardrails 7/7, URL and Feishu post parsing 5/5, admin `open_id` isolation 10/10, scheduling 7/7, AgentLoop multi-tool trajectories 5/5 |

Track A projects L2 token usage. Track B checks cited IDs against supplied evidence. Agentic full-evidence recall was 96.7% at a fixed five-result budget. [Benchmark methodology](docs/benchmark.md)

## Production snapshot

On December 4, 2026, the Aliyun Shanghai ECS dashboard was healthy and the Feishu bot connected over WebSocket after a Compose rollout. Recorded pipeline activity spans 24+ hours. The live workspace held **36 notes**, **8 digests** including a 7-day trend report, and **646/646 searchable chunks embedded (100% coverage)** for the configured model. A successful Qwen3-VL trace and a live Tavily search were verified. The dashboard recorded approximately **$0.084 USD** in estimated API costs for priced traces. [Deployment and verification](docs/deploy.md)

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

For live web search, `XCLAW_TAVILY_API_KEY` accepts a single key or a comma-separated list such as `key1,key2`. Searches rotate the starting key and try the remaining keys if a request fails. If all Tavily keys fail, search falls back to Bocha when configured, then to the zero-key providers.

Source collection uses a 30-day publication-date window by default and keeps items without a publication date. Set `XCLAW_COLLECT_MAX_AGE_DAYS` to change the default for `collect` and Heartbeat, or pass `collect --max-age-days N` for one run. A source can override either value with `params.max_age_days` in `sources.yaml`. Use `0` to disable the age filter at the corresponding level.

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

The dashboard is published at `127.0.0.1:8000`. To include the Feishu bot and/or QQ Official Bot (`q.qq.com` WebSocket v2), run `docker compose --profile feishu up -d` or `docker compose --profile feishu --profile qq up -d` (CLI: `xclaw serve-qq`). The [deployment guide](docs/deploy.md) covers Aliyun Shanghai, QQ bot setup, 宝塔面板, proxy access and backups.

For personal QQ, enable the combined OneBot v11 forward WebSocket in NapCatQQ, LLOneBot, or Lagrange. Set `XCLAW_ONEBOT_WS_URL` and, if configured on the server, `XCLAW_ONEBOT_ACCESS_TOKEN` in `.env`. Run `uv sync --extra llm --extra qq && uv run xclaw serve-onebot` locally, or `docker compose --profile onebot up -d` with an endpoint reachable from the container. Group replies require an @mention. Use `XCLAW_ONEBOT_ALLOWED_GROUPS` and `XCLAW_ONEBOT_ALLOWED_USERS` to restrict incoming chats. [OneBot v11 forward WebSocket specification](https://github.com/botuniverse/onebot-11/blob/master/communication/ws.md)

Set `XCLAW_ONEBOT_MODE=casual|full` in `.env` by choosing one of these values.

- `casual` (default) offers brief everyday chat, image generation and editing, and file export, including PDF. Send `/help` for commands, `/edit <要求>` to edit the latest image, or `/clear` to clear the chat history and latest image. Bare links are handled as chat text.
- `full` enables the knowledge base, web tools, persistent user memory, watch jobs, and link and document ingestion. Use `XCLAW_ONEBOT_ADMIN_USER_IDS` to restrict admin commands. Add `--with-heartbeat` to schedule collections and digest pushes.

File exports require a OneBot backend that accepts `base64://` in its upload APIs. The Lagrange v1 documentation specifies server-local file paths for those APIs. In full mode, incoming files require a message attachment with a downloadable URL or data returned by the backend. [Lagrange v1 file API](https://lagrangedev.github.io/Lagrange.Doc/v1/Lagrange.OneBot/API/Extend/)

In QQ groups, @ the bot and send `叫我 昵称` to register your nickname or `群成员名单` to see registered members. Group replies can @ registered members, as can scheduled reminders in full mode and on Official QQ Bot. If QQ rejects Markdown delivery, the bot sends plain-text mentions.

QQ group conversation history identifies speakers by registered nickname (for example, `[小明]`) or a masked label (for example, `[群友-1234]`). QQ sends one progress notice when an assistant turn or direct image edit is still running after 12 seconds. Set `XCLAW_QQ_PROGRESS_NOTICE_SECONDS` to adjust the delay, or set it to `0` to disable notices.

The bots prune generated attachments under `data/generated` when saving and during the scheduler’s six-hour cleanup checks. The defaults retain files for up to 14 days, with limits of 50 files and 100 MiB. A chat's latest image stays available for follow-up edits even if it exceeds those limits. The optional `XCLAW_GENERATED_ARTIFACT_MAX_AGE_DAYS`, `XCLAW_GENERATED_ARTIFACT_MAX_FILES`, and `XCLAW_GENERATED_ARTIFACT_MAX_TOTAL_MB` settings are listed in `.env.example`.

### Feishu

Enable bot capability for a Feishu custom app with permissions to send and receive messages. Select long-connection delivery and subscribe to `im.message.receive_v1` and `card.action.trigger`. Set `XCLAW_FEISHU_APP_ID` and `XCLAW_FEISHU_APP_SECRET` in `.env`. Start the bot when the console asks for a connection, then publish the app. For scheduled digests, send `/bind` in the target chat or set `XCLAW_FEISHU_DEFAULT_CHAT_ID`, which takes precedence. [Feishu event setup](https://open.feishu.cn/document/server-side-sdk/python--sdk/handle-events)

```bash
uv run --no-sync xclaw serve --with-heartbeat
```

Ask a question in a direct message or @mention the bot in a group. Follow-up questions use the same chat's history. Use `/help` for the command list, or use a digest card to vote or request a deep dive.

Set `XCLAW_FEISHU_ADMIN_OPEN_IDS` to restrict administrative commands to specific senders. [Optional Feishu settings](docs/deploy.md#feishu-bot)

| Task | Feishu | CLI |
| --- | --- | --- |
| Collect and synthesize | `/collect`, `/digest`, `/weekly [days]` (default 7) | `xclaw run-heartbeat --loop`, `xclaw weekly --push-feishu` |
| Ask and search | Chat naturally, use `/ask <question>` for local multi-hop RAG, or use `/search`, `/recent`, `/status`, and `/web <query>` | `xclaw chat`, `xclaw ask`, `xclaw search`, `xclaw status` |
| Ingest and analyze | `/ingest <url>` or drop a standalone URL, including a Feishu rich-text post link. Attach PDF (with Vision OCR fallback), Office (`.docx`/`.pptx`/`.xlsx`), `.txt`/`.md`/`.csv` files (SHA-256 dedup, follow-up chat context), or send an image with an optional question for streaming Qwen3-VL image QA. | `xclaw ingest <url_or_file>` |
| Edit images | On Feishu and QQ, attach an image with an edit instruction, or use `/edit <instruction>` (also `/改图`) to edit this chat's latest uploaded, generated, or edited image. | |
| Manage chat and memory | `/clear` clears current chat history and the latest-image reference. `/memory`, `/memory add <text>`, and `/memory del <id>` manage long-term memory. | |
| Manage settings and sources | `/bind`, `/unbind`, `/profile`, `/prefix [text]`, `/prefix clear`. Use `/sources` to list feeds, `/sources add rss <id> <url>` or `/sources add github <id> <owner/repo>` to add custom feeds, and `/sources remove <id>` to remove one. | |
| Schedule | `/watch`, `/remind`, `/jobs`, `/runjob <id>`, `/unjob <id>` | |
| Operate and evaluate | | `xclaw resume --latest`, `xclaw backup --keep 7`, `xclaw sync-vault` (host with Git), `xclaw eval trajectory` |

Image generation and editing share the same OpenAI-compatible provider settings. Set
`XCLAW_IMAGE_EDIT_MODEL` to override the edit model. It defaults to `XCLAW_IMAGE_GEN_MODEL`
(`qwen-image-2.1`). Editing uses the provider's multipart `/images/edits` endpoint and does
not require a vision API key. The agent's `generate_image` and `edit_image` tools share a
per-turn limit of two delivered images and four attempts.

## Reproduce the evaluation

```bash
uv run --no-sync xclaw eval all --mode offline --output /tmp/xclaw-benchmark.md
```

Run `eval triage`, `eval rag`, or `eval trajectory` to isolate a track. Each accepts `--sample N`. Tracks A and B also support live mode with configured providers. Track C runs offline.

## Project docs

| Document | Contents |
| --- | --- |
| [Plan](docs/plan.md) | Architecture, ADRs, milestones and acceptance evidence |
| [Fix log](docs/fix.md) | Reproductions, root causes and verification |
| [Learning guide](docs/learn.md) | Implementation walkthrough, résumé STAR bullets and interview demo |
| [Benchmark](docs/benchmark.md) | Offline evaluation, ablations, metric definitions and bad cases |
| [Deployment](docs/deploy.md) | Docker Compose, Aliyun Shanghai and 宝塔面板, authentication and backups |

## Development

The offline suite reports **747 passed**. Ruff is clean.

```bash
uv run pytest -q
uv run ruff check src tests
git diff --check
```
