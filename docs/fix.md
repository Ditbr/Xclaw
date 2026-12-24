# Xclaw 待修复问题与迭代追踪文档（Fix Log）

> 用于集中记录开发、实测、代码审查与 Eval 评测中发现的 Bug、边界缺陷和性能短板，形成 **「发现 → 根因分析 → 修复实施 → 测试验证」** 的工程闭环。

---

## 1. 状态与优先级规范

* **状态流转**：`OPEN`（待处理）→ `IN_PROGRESS`（修复中）→ `FIXED`（已修改代码）→ `VERIFIED`（已通过单测/实测回归验证）
* **优先级定义**：
  * `P0`：阻断主流程、数据损坏或安全漏洞（必须立即修复）
  * `P1`：功能异常、真实外部接口易报错或显著拉低 Eval 指标（当前阶段内优先修复）
  * `P2`：边界体验瑕疵、容错增强或可维护性优化（按节奏排期修复）

---

## 2. 问题总览表

| ID | 优先级 | 状态 | 所属模块 | 问题摘要 | 定位文件 |
| :--- | :---: | :---: | :--- | :--- | :--- |
| [FIX-001](#fix-001-sqlite-fts5-查询未做语法转义特殊字符导致报错且中文分词弱) | P1 | `VERIFIED` | Storage / FTS5 | `search_fts` 未转义特殊字符（如 `-`、`"`），用户输入易触发 FTS5 语法报错；中文检索依赖默认 `unicode61` 分词召回偏弱 | `src/xclaw/storage/db.py` |
| [FIX-002](#fix-002-arxivcollector-多词布尔查询拼接格式与限速重试缺失) | P1 | `VERIFIED` | Collector / arXiv | `all:{query}` 对括号布尔表达式拼接不规范；缺少 `User-Agent`、请求间隔礼貌限速及 429/503 退避重试 | `src/xclaw/collectors/arxiv.py` |
| [FIX-003](#fix-003-githubreleasescollector-单仓异常会导致整组失败且未利用-etag) | P2 | `VERIFIED` | Collector / GitHub | `asyncio.gather(*tasks)` 未做单仓异常隔离；未利用 `sources.etag` 发送 `If-None-Match` 节省匿名限额 | `src/xclaw/collectors/github.py` |
| [FIX-004](#fix-004-双写索引需区分-inbox-原始暂存与-notes-高价值合成知识) | P2 | `VERIFIED` | Storage / Pipeline | 当前采集后直接将全部原始条目写入 `documents`/`chunks_fts`，进入 Stage 3 三级漏斗后会导致 L1 过滤水文污染知识库检索 | `src/xclaw/collectors/registry.py`, `src/xclaw/storage/vault.py` |
| [FIX-005](#fix-005-modelrouter-缺少-tools流式能力且结构化输出未清洗-markdown-代码块) | P1 | `VERIFIED` | LLM / Router | `complete()` 未支持 `tools`/`tool_choice`/`stream`；`complete_structured()` 遇到模型返回 ```` ```json ```` 包裹会直接校验失败 | `src/xclaw/llm/router.py` |
| [FIX-006](#fix-006-arxivcollector-联网实测返回-http-403-需定位原因并增强诊断) | P1 | `VERIFIED` | Collector / arXiv | 2026-12-02 联网复测配置查询与单分类查询均收到 HTTP 403，需排查 User-Agent / 出口网络并完善 403 错误提示 | `src/xclaw/collectors/arxiv.py`, `src/xclaw/collectors/base.py` |
| [FIX-007](#fix-007-整理未提交改动拆分-commit-并补齐真实-api-与真实采集联调) | P1 | `IN_PROGRESS` | Engineering / Integration | 本地工作区混杂 Stage 1 Fixes、docs 与 Stage 2 `llm/` 未提交改动；且尚未用真实 `.env` 模型 Key 与真实信源跑通端到端冒烟 | `git`, `data/xclaw.db` |
| [FIX-008](#fix-008-同步更新-readme-依赖说明并补全-learnmd-实战解析) | P2 | `VERIFIED` | Docs | `README.md` 仍缺少 `--extra llm` 安装说明；`docs/learn.md` 待补齐 `FIX-001`~`FIX-004` 与 `ModelRouter` 面试考点详解 | `README.md`, `docs/learn.md` |
| [FIX-009](#fix-009-agentloop-在工具列表为空时仍透传-tools-可能触发-400-报错) | P1 | `VERIFIED` | Agent / Loop | `registry.schemas()` 为空时仍向 `router.stream()` 传入 `tools=[]`，部分 OpenAI 兼容端点拒绝空工具数组 | `src/xclaw/agent/loop.py` |
| [FIX-010](#fix-010-agentloop-已结束历史轮次仍保留-reasoning_content) | P1 | `VERIFIED` | Agent / Loop | `self._history` 保存已完成轮次时未剥离 `reasoning_content`，增加下一轮的上下文和预算估算开销 | `src/xclaw/agent/loop.py` |
| [FIX-011](#fix-011-mcp-拼接工具名超过-64-字符会中断整个-server-发现) | P1 | `VERIFIED` | Tools / MCP | `mcp_{server}_{tool}` 超过 64 字符会触发 `ToolRegistry` 名称正则报错，导致整个 MCP Server 加载失败 | `src/xclaw/tools/mcp.py`, `src/xclaw/tools/registry.py` |
| [FIX-012](#fix-012-contextmanager-落盘的-tool_outputs-临时文件缺少清理机制) | P2 | `VERIFIED` | Agent / Context | `data/tool_outputs/` 每次折叠创建 `delete=False` 文件且从未清理，长期常驻运行会导致磁盘持续增长 | `src/xclaw/agent/context.py`, `src/xclaw/agent/chat.py` |
| [FIX-013](#fix-013-补齐-xclaw-chat-cli-入口单测并提交推送-stage-2-代码) | P2 | `VERIFIED` | CLI / Git | `tests/test_cli.py` 尚未覆盖 `xclaw chat` 参数校验与缺 Key 提示；Stage 2 新增改动尚未提交至 GitHub/Gitee | `tests/test_cli.py`, `git` |
| [FIX-014](#fix-014-deferred-高分条目与未打分新条目共用-statusnew-可能导致新条目饥饿) | P1 | `VERIFIED` | Pipeline / Storage | 过 L1 阈值但被 `l2_max_items` 截断的条目仍为 `status='new'`，后续按 `id` 分批拉取时可能占满 `limit` 导致新抓取条目饥饿 | `src/xclaw/pipeline/triage.py`, `src/xclaw/storage/db.py` |
| [FIX-015](#fix-015-补充-profilemd-缺失兜底并用真实模型对本地-35-条数据跑-dry-run-校准) | P1 | `VERIFIED` | Pipeline / Tuning | `run_triage` 直接读 `profile.md` 无缺失兜底；尚未用真实 L1/Embedding API 对本地 35 条真实条目跑 `--dry-run` 校准阈值与 Prompt | `src/xclaw/pipeline/triage.py`, `config/profile.md`, `src/xclaw/config.py` |
| [FIX-016](#fix-016-l1_tags_json-缺少-ensure_ascii-且向量缓存表主键未区分-model) | P2 | `VERIFIED` | Storage / DB | `save_triage_result` 未传 `ensure_ascii=False` 影响中文标签可读性；`raw_item_embeddings` 主键未含 `model`，后续多模型对比会覆盖缓存 | `src/xclaw/storage/db.py` |
| [FIX-017](#fix-017-提交并同步-stage-3132-阶段性改动至双端仓库) | P2 | `VERIFIED` | Engineering / Git | Stage 3.1/3.2 新增与修改文件尚未提交，需在校准与微调收口后打干净 Commit 并同步 GitHub/Gitee | `git` |
| [FIX-018](#fix-018-历史检索命中弱相关笔记时强制报错会中断整批-digest) | P1 | `VERIFIED` | Pipeline / Synthesis | `_historical_notes()` 按宽泛 tag 检索易召回弱相关历史笔记，而 `run_synthesis` 在 `history` 非空时强制要求非空关联，模型判断无关联会直接中断整轮 Digest | `src/xclaw/pipeline/synthesize.py` |
| [FIX-019](#fix-019-rawitemmodel_validaterow-静默丢弃了-authors_jsontags_jsonextra_json) | P1 | `VERIFIED` | Pipeline / Storage | `get_cluster_representative()` 返回 `*_json` 列名，`RawItem.model_validate(row)` 会静默忽略并置空 `authors`/`tags`/`extra` | `src/xclaw/pipeline/synthesize.py`, `src/xclaw/storage/db.py` |
| [FIX-020](#fix-020-无新条目且无新笔记时-run_digest-仍写入空-digest-并入库) | P2 | `VERIFIED` | Pipeline / Digest | `notes == []` 且无新输入时仍生成空日报文件并建立 FTS5 索引，后续 Heartbeat 定时空转会不断污染 `vault/digests/` 与检索库 | `src/xclaw/pipeline/digest.py`, `src/xclaw/cli.py` |
| [FIX-021](#fix-021-提交并同步-stage-33-改动并补跑真实数据端到端-digest-验收) | P2 | `VERIFIED` | Engineering / Git | Stage 3.3 新增与修改文件尚未提交，且本地 `data/xclaw.db` 35 条真实数据尚未跑通端到端 `xclaw digest` 落盘 | `git`, `data/xclaw.db` |
| [FIX-022](#fix-022-track-b-eval-暴露-rrf-平坦梯度与时间衰减权重失衡导致旧高相关笔记被挤出-top-5) | P1 | `VERIFIED` | Retrieval / Eval | Track B 消融中 `Hybrid (RRF+TimeDecay)` 单跳 Recall@5（80.0%）低于 `Naive Vector`（100.0%），因 `rrf_k=60` 排名梯度仅 7.6% 而 `time_decay_weight=0.25` 振幅达 25%，叠加 BM25 全词 AND 零命中 | `src/xclaw/storage/retrieval.py`, `src/xclaw/storage/db.py`, `src/xclaw/config.py`, `docs/benchmark.md` |
| [FIX-034](#fix-034-飞书图片解析非流式超时与高分-webp-未缩放导致-181s-卡死) | P1 | `VERIFIED` | Vision / Feishu | SiliconFlow `Qwen/Qwen3-VL-30B-A3B-Instruct` 非流式接口易卡死超时，叠加 OpenAI SDK 默认 `max_retries=2`（3×60s）导致飞书图片解析卡死 `181.3s` 后报错，且高分/WebP 原图未做预处理缩放 | `src/xclaw/llm/vision.py`, `src/xclaw/channels/feishu.py`, `pyproject.toml` |
| [FIX-035](#fix-035-扫描件导图型-pdf-无文本层导致归档失败并补齐-txtmd-附件支持) | P1 | `VERIFIED` | Ingest / Feishu | 图片/思维导图型 PDF 无矢量文本层，`pypdf.extract_text()` 为空直接报错；同时 `.txt`/`.md` 附件被拒绝且归档结果未写入会话上下文、失败日志静默 | `src/xclaw/pipeline/ingest.py`, `src/xclaw/channels/feishu.py`, `src/xclaw/llm/vision.py` |
| [FIX-036](#fix-036-飞书与-qq-输出数学公式出现-latex-源码与乱码) | P1 | `VERIFIED` | Channels / Math | 飞书交互卡片与 QQ 纯文本均不支持 LaTeX 渲染，公式中的 `$`、`\`、`_` 导致源码外露或被飞书 Markdown 误解析为斜体乱码 | `src/xclaw/channels/math_format.py`, `src/xclaw/channels/feishu.py`, `src/xclaw/channels/qq.py`, `src/xclaw/pipeline/watchlist.py` |
| [FIX-037](#fix-037-附件生成截断模型流超时与重试配额) | P1 | `VERIFIED` | Agent / Channels / Media | 推理与工具参数共用过小的输出上限，模型流缺少总时限，附件失败占用成功配额 | `src/xclaw/agent/loop.py`, `src/xclaw/channels/feishu.py`, `src/xclaw/tools/media.py` |
| [FIX-038](#fix-038-qq-网关恢复后监控状态停留在连接中) | P1 | `VERIFIED` | Channels / Monitoring | QQ 网关的空载荷 `RESUMED` 帧被丢弃，监控状态停留在 `connecting` | `src/xclaw/channels/qq.py`, `src/xclaw/observability/runtime.py` |

---

## 3. 待修复问题详情

### FIX-001: SQLite FTS5 查询未做语法转义，特殊字符导致报错且中文分词弱
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-01
* **影响位置**：`src/xclaw/storage/db.py:334-356`（`Database.search_fts`）
* **现象与复现**：
  * 执行 `xclaw search "tool-use"` 时，SQLite FTS5 会将 `-use` 解析为列排除操作符，触发 `sqlite3.OperationalError: no such column: use`。
  * 输入包含未闭合双引号 `"`、`*`、`:`、`OR` 等符号的用户自然语言查询同样会导致 SQL 异常。
  * 当前建表使用 `tokenize='unicode61'`，英文按词切分良好，但连续中文短语（如“主动式信息情报”）在无空格时容易整句成词，导致局部关键词无法命中。
* **根因分析**：
  * `search_fts` 直接将用户输入透传给 `WHERE chunks_fts MATCH ?`，缺少安全的 FTS5 Query Builder / Sanitizer。
  * SQLite 内置 `unicode61` 不包含中文分词器。
* **拟定修复方案**：
  1. 新增 `sanitize_fts_query(raw_query: str) -> str`：剥离危险 FTS5 控制符，将普通词项安全包裹双引号并以空格（隐式 AND）或 `OR` 策略组合；空查询直接返回 `[]`。
  2. 中文检索两步增强：短期在入库索引字段中对中文做轻量字符/双字切分（bigram）或引入 `jieba` 预处理写入 `chunks_fts`；中期（Stage 4）叠加 `sqlite-vec` 语义向量混合检索彻底补齐中文召回。
* **验证计划**：
  * 在 `tests/test_storage.py` 补充含 `tool-use`、`C++`、`"unclosed`、`OR`、空字符串与中文短语的 FTS5 单测，确保 0 异常且中文能正常召回。
* **修复结果**：搜索按字面词项解析，由 `unicode61` 统一处理查询与索引中的字符边界。中文按字切分并支持连续短语命中。已有数据库初始化时会重建 FTS5 索引，返回内容保留原文。特殊字符、Unicode 令牌边界、中文短语及旧库迁移回归通过。

---

### FIX-002: `ArxivCollector` 多词布尔查询拼接格式与限速重试缺失
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-01
* **影响位置**：`src/xclaw/collectors/arxiv.py:26-40`、`config/sources.yaml:10`
* **现象与复现**：
  * `config/sources.yaml` 中配置了 `query: "(agent OR agentic OR RAG OR memory OR tool-use)"`，但 `arxiv.py:27` 拼出 `all:(agent OR agentic ...)`；arXiv 官方查询语法要求字段前缀作用于具体词项（或直接支持无前缀分组并由配置显式写明字段），否则容易返回空集或非预期排序。
  * 真实联网批量请求 arXiv API 时，缺少自定义 `User-Agent` 及针对 `429 Too Many Requests` / `503 Service Unavailable` 的指数退避重试。
* **根因分析**：
  * Stage 1 仅通过 MockTransport 测通了解析逻辑，尚未对真实 arXiv API 的查询语法细节和限流响应做防御性封装。
* **拟定修复方案**：
  1. 重构查询构造器：支持 `keywords: list[str]` 配置（自动拼为 `(all:"agent" OR all:"agentic" OR ...)`），同时向后兼容原始 `query` 表达式。
  2. 为 `collectors/base.py` 增加通用异步重试助手 `request_with_retry`（处理 `429`/`503`/网络瞬断，带抖动退避与规范 `User-Agent`）。
* **验证计划**：
  * 补充单测验证生成的 `search_query` 格式与 429 自动重试逻辑；联网实测 `uv run xclaw collect --source arxiv-ai-agents` 验证返回有效论文条目。
* **修复结果**：新增 `keywords`，兼容原有 `query` 布尔表达式。请求携带 User-Agent，同一采集器内串行且间隔至少 3 秒。429、503 和瞬时网络错误会退避重试，并遵守 `Retry-After`。模拟测试通过。此前隔离目录联网实测采集 15 篇论文。2026-12-02 复测时，配置查询和单分类查询均收到 HTTP 403，本次未取得论文。

---

### FIX-003: `GitHubReleasesCollector` 单仓异常会导致整组失败且未利用 ETag
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-01
* **影响位置**：`src/xclaw/collectors/github.py:34-42`、`src/xclaw/collectors/github.py:52-55`
* **现象与复现**：
  * `github-agent-ecosystems` 源下配置了 3 个仓库，`asyncio.gather(*tasks)` 默认在任意一个仓库抛出 404/403（限流）时直接中断整组采集，导致其余正常仓库的数据全部丢弃。
  * 未配置 `XCLAW_GITHUB_TOKEN` 时匿名限额仅 60 次/小时，若每次心跳全量请求且不带 `If-None-Match`（ETag），很容易触发 403 限流。
* **根因分析**：
  * 缺少单仓级别异常捕获与部分成功回报机制；数据库 `sources` 表已预留 `etag` 字段但采集器尚未消费。
* **拟定修复方案**：
  1. 改用 `asyncio.gather(*tasks, return_exceptions=True)`，单仓失败时记录结构化警告/部分错误并继续入库其余成功仓库。
  2. 支持按仓库缓存 ETag，发送 `If-None-Match` 请求头，收到 `304 Not Modified` 时跳过解析。GitHub 对正确认证的条件请求返回 304 时免计主要速率限额。见 [GitHub REST API 最佳实践](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests)。
* **验证计划**：
  * 补充 MockTransport 单测：模拟 3 个仓库中 1 个返回 403、1 个返回 304、1 个返回 200，断言正常仓库仍成功入库。
* **修复结果**：按仓库隔离请求错误并报告部分成功。ETag 按请求配置和仓库持久化，304 跳过解析。模拟 403、304 和 200 同批返回及入库失败重试，成功仓库的数据均可保存。

---

### FIX-004: 双写索引需区分 `inbox` 原始暂存与 `notes` 高价值合成知识
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-01
* **影响位置**：`src/xclaw/collectors/registry.py:66-70`、`src/xclaw/storage/vault.py:62-119`
* **现象与复现**：
  * Stage 1 为了让 `xclaw collect` 后能立即演示 `xclaw search`，采集器默认把所有原始条目都写入了 `documents` 与 `chunks_fts`。
  * 一旦 Stage 3 三级情报漏斗上线，未经过 L1 筛选的低质水文若继续进入 `documents`/`chunks_fts`，会直接拉低 RAG 检索精度（Track B Eval 的 Precision/Recall）。
* **根因分析**：
  * Stage 1 尚未引入 L0/L1/L2 漏斗，临时复用 `documents` 表承载原始条目索引。
* **拟定修复方案**：
  * 在 `documents` 表增加 `doc_tier`（`inbox` vs `note` vs `digest`）字段或配置采集期仅落 `raw_items`（`--index-inbox` 作为可选调试开关），默认由 Stage 3 的 L2 深度研读结果写入 `vault/notes/` 并进入高质量 RAG 检索索引。
* **验证计划**：
  * Stage 3 完成后通过 Track B Eval 验证过滤水文前后 `Recall@5` 与检索信噪比提升。
* **修复结果**：默认采集写入 `raw_items` 和 `vault/inbox`，搜索默认只查 `note` 和 `digest`。旧库中的 inbox 文档会自动归类。调试时可用 `collect --index-inbox` 建索引，再用 `search --include-inbox` 查询。分层与迁移回归通过，Track B 指标仍待 Stage 3 上线后评估。

---

### FIX-005: `ModelRouter` 缺少 `tools`/流式能力且结构化输出未清洗 Markdown 代码块
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/llm/router.py:92-158`
* **现象与复现**：
  * `complete()` 当前签名仅接收 `(messages, tier, run_id)`，无法透传 `tools`、`tool_choice`、`temperature` 或启用 `stream=True`，阻断 Stage 2 的 `AgentLoop`（Tool Calling）与 `xclaw chat` 流式输出开发。
  * `complete_structured()` 直接对 `result.choices[0].message.content` 执行 `schema.model_validate_json(...)`。国产模型（DeepSeek / Qwen）即使在 Prompt 中禁止，实际仍常输出 ```` ```json ... ``` ```` 代码块包裹，直接解析易抛 `ValidationError`。
* **根因分析**：
  * `ModelRouter` 首版仅覆盖了最小同步单次补全与 JSON 校验路径，尚未面向 Tool Calling、流式渲染与真实国产模型输出习惯做适配。
* **拟定修复方案**：
  1. 扩展 `complete()` 支持可选 `tools`、`tool_choice`、`temperature`、`response_format` 参数，并新增流式调用接口 `stream()`（在流结束时同样准确记录 `traces` 耗时与 usage）。
  2. 为 `complete_structured()` 增加 Markdown code fence 剥离清洗（提取 ```` ```json ... ``` ```` 或首尾 JSON 对象），并按需透传 `response_format={"type": "json_object"}`。
  3. 明确区分 `ValidationError` 等本地解析失败场景的 Trace 记录，便于后续 Eval 分析结构化输出稳定性。
* **验证计划**：
  * 在 `tests/test_llm.py` 新增单测：覆盖带 `tools` 参数透传、流式分片聚合与记账、以及模型返回 ```` ```json\n{"score": 7}\n``` ```` 包裹时的容错解析。
* **修复结果**：补全工具、采样与响应格式参数，新增保留工具增量和推理扩展字段的流式接口。完整流在退出时记账，提前退出记为 `interrupted`。结构化输出支持剥离 JSON 围栏和显式开启 JSON 模式。本地校验失败标记 `invalid_output`，仍记录服务端用量。本地 SSE 和 HTTP 回归通过。

---

### FIX-006: `ArxivCollector` 联网实测返回 HTTP 403，需定位原因并增强诊断
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/collectors/arxiv.py:85-103`、`src/xclaw/collectors/base.py`
* **现象与复现**：
  * 2026-12-02 联网复测时，配置查询和单分类查询调用 `https://export.arxiv.org/api/query` 均返回 HTTP 403，未能拉取到论文（见 `FIX-002` 复测记录）。
* **根因分析**：
  * 可能是当前 `USER_AGENT` 格式不符合 arXiv 规范（缺少项目主页/联系邮箱标识）、或当前网络出口/代理 IP 触发了 arXiv 速率/风控拦截；此外遇到 403 时缺少清晰的响应体/状态诊断信息。
* **拟定修复方案**：
  1. 规范 `USER_AGENT`（附带项目地址或联系邮箱），并分别对比直连/代理与不同 `Accept` 头排查 403 真实原因。
  2. 当收到 403 且非可重试错误时，在错误日志/统计中保留简短响应体摘要（截断）与排查提示，避免只看到裸状态码。
* **验证计划**：
  * 联网实测 `uv run xclaw collect --source arxiv-ai-agents`（隔离目录）确认能稳定返回论文条目，或明确记录网络环境限制与规避方案。
* **修复结果**：沿用包含项目地址的 User-Agent，显式请求 Atom/XML。无代理与系统代理均复现 HTTP 403，默认 Accept 和 Atom Accept 均收到简短的 HTML Forbidden。官方手册的 `all:electron` 示例通过 HTTPS 访问时同样返回 403，`arxiv.org/api/query` 则重定向回 `export.arxiv.org`。具体拒绝原因未由响应披露。CLI 现在会展示去标签、最多 160 字符的响应摘要和排查提示，且 403 不重试。模拟与隔离目录联网复测均验证了诊断。可在可访问 arXiv 的网络复测，持续复现时向 arXiv 支持提供响应与请求时间。见 [arXiv API 手册](https://info.arxiv.org/help/api/user-manual.html)。

---

### FIX-007: 整理未提交改动拆分 Commit，并补齐真实 API 与真实采集联调
* **状态**：`IN_PROGRESS` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：工作区 Git 历史、`data/xclaw.db`、`.env`
* **现象与复现**：
  * 当前工作区混杂了 14 个修改文件 + `docs/` + `src/xclaw/llm/` + `tests/test_llm.py` 未提交改动；`git log` 停留在 `2c3c35b`（Revert）。
  * 本地 `data/xclaw.db` 为空库（`Raw Items: 0`），且尚未用真实国产模型 API（DeepSeek / Qwen）验证 `ModelRouter` 返回结构（如 `usage` 与 `reasoning_content` 兼容性）。
* **根因分析**：
  * 连续迭代修复与文档更新后未及时按功能边界切分提交；开发过程全部依赖离线 Mock 测试，尚未完成首次真实联调。
* **拟定修复方案**：
  1. 将当前工作区拆分为清晰提交并推送至 GitHub 与 Gitee：
     * Commit 1：Stage 1 修复（`FIX-001`~`FIX-004`）与回归测试
     * Commit 2：项目活文档（`docs/plan.md`、`docs/fix.md`、`docs/learn.md`、`README.md`）
     * Commit 3：Stage 2 `ModelRouter` 与单测
  2. 配置本地 `.env`（不提交），跑通一次真实采集（GitHub + RSS + arXiv）与一次真实 `ModelRouter` 冒烟验证，记录实际延迟与 Token 账单。
* **验证计划**：
  * `git status` 工作区干净、`git log` 提交颗粒清晰；本地 `xclaw status` 出现真实入库条目，真实模型调用在 `traces` 表留下完整记录。
* **修复结果**：按 Stage 1、项目文档、Stage 2 拆分为 `34dd024`、`9861754`、`d81a11f`，均已推送至 GitHub 和 Gitee。本地 SQLite 共入库 35 条真实数据，两路 RSS 各 10 条，GitHub Releases 在匿名额度重置后成功入库 15 条。使用仅本地启用的 DeepSeek L2 配置完成真实模型调用，供应商返回 `deepseek-flash` 和 `reasoning_content`。Trace `fix007-deepseek-53fe5ad9` 记录输入 43 Token、输出 12 Token、耗时 507.5 ms。费率未配置，费用标记为未知。arXiv 仍返回 HTTP 403，三源全通待验证。

---

### FIX-008: 同步更新 `README.md` 依赖说明并补全 `learn.md` 实战解析
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-02
* **影响位置**：`README.md`、`docs/learn.md`
* **现象与复现**：
  * `README.md` Quick Start 仍写 `uv sync --group dev`，未提示安装 `--extra llm`，新环境直接跑 `test_llm.py` 会跳过 `openai` 测试。
  * `docs/learn.md` 尚未补充 `FIX-001`~`FIX-004` 落地后的深度工程原理解析（如 FTS5 中文按字切分 + 短语匹配、GitHub ETag 304 与 `BEGIN IMMEDIATE` 防并发覆盖、`doc_tier` 检索分层）。
* **根因分析**：
  * 快速推进代码修复与 `ModelRouter` 时仅做了简短记录，未同步补齐面向阅读者与面试复习的详细说明。
* **拟定修复方案**：
  1. 更新 `README.md` 安装命令为 `uv sync --group dev --extra llm`，补充 Stage 1/2 调试参数说明（`--index-inbox` / `--include-inbox`）。
  2. 在 `docs/learn.md` 补充上述 4 项工程实践与 `ModelRouter` 的面试追问 Q&A。
* **验证计划**：
  * 人工审阅 `README.md` 与 `docs/learn.md` 链接、命令及代码行号均与仓库现状一致。
* **修复结果**：README 已补充含 `--extra llm` 的安装和测试命令，以及 inbox 调试参数。学习手册已同步 FTS5 索引迁移与中文短语匹配、arXiv 退避策略、GitHub ETag 事务合并、`doc_tier` 分层和模型路由面试问答。命令、链接及代码指向已核对。

---

### FIX-009: `AgentLoop` 在工具列表为空时仍透传 `tools=[]`，可能触发 400 报错
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/agent/loop.py:156-165`
* **现象与复现**：
  * 当调用方使用空 `ToolRegistry()` 执行 `AgentLoop.run(...)` 时，`tools = registry.schemas()` 为 `[]`，`self._router.stream(..., tools=tools, max_tokens=cap)` 仍会将 `"tools": []` 写入请求体。
  * OpenAI 及部分兼容端点（如 DeepSeek / DashScope）要求 `tools` 字段若存在则必须为非空数组，否则返回 HTTP 400。
* **根因分析**：
  * `xclaw chat` 总是注册内置知识库工具，未在真实端点上触发空工具列表分支；`AgentLoop` 未对空 `tools` 做条件省略。
* **拟定修复方案**：
  1. 仅当 `tools` 非空时构造 `options = {"tools": tools}` 传给 `router.stream()`；为空时省略 `tools` 字段。
* **验证计划**：
  * 在 `tests/test_agent.py` 补充空 `ToolRegistry` 单测，断言发给 `router.stream()` 的 `kwargs` 不包含 `tools` 键。
* **修复结果**：仅在工具注册表非空时发送 `tools`，继续保留生成上限。离线请求断言及 DeepSeek 空工具请求均通过。

---

### FIX-010: `AgentLoop` 已结束历史轮次仍保留 `reasoning_content`
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/agent/loop.py:82-90`、`src/xclaw/agent/loop.py:187`
* **现象与复现**：
  * 一轮问答结束后，`self._history.append(active)` 直接保存包含 `reasoning_content` 的所有 `assistant` 消息。
  * 下一轮提问构造历史上下文时，这些旧轮次的 `reasoning_content` 会继续计入 `_size(turn)` 占用预算并回传给模型。
* **根因分析**：
  * 当前实现直接将活跃轮次（`active`）存入已完结历史（`_history`）。修复目标是在当前轮工具调用步骤之间回传 `reasoning_content`，并缩减发给下一轮的上下文。DeepSeek 文档对携带工具的请求要求完整回传，请以实际端点复测确认行为。见 [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/#tool-calls)。
* **拟定修复方案**：
  1. 在 `self._history.append(...)` 时复制并剥离每条 `assistant` 消息中的 `reasoning_content` 字段，仅在当前轮次 `active` 的工具调用步骤间保留 `reasoning_content`。
* **验证计划**：
  * 在 `tests/test_agent.py` 断言：同一轮内工具调用后的二次请求仍携带 `reasoning_content`，但下一轮用户追问的历史消息中不再包含上一轮的 `reasoning_content`。
* **修复结果**：当前轮的工具调用间保留推理字段，保存历史时复制消息并剥离该字段，保留工具调用及结果的配对。离线历史断言通过，使用 DeepSeek `deepseek-flash` 实测两轮均可调用检索工具并正确回答。

---

### FIX-011: `MCP` 拼接工具名超过 64 字符会中断整个 Server 发现
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/tools/mcp.py:94-100`、`src/xclaw/tools/registry.py:60-61`
* **现象与复现**：
  * `mcp.py` 将外部工具命名为 `mcp_{server_name}_{sanitized_tool_name}`；而 `ToolRegistry.register_external()` 强制要求工具名符合 `[A-Za-z0-9_-]{1,64}`。
  * 接入名称较长的真实 MCP Server（如 GitHub、Playwright、Notion 等）时，单个工具名拼接后很容易超过 64 字符，直接触发 `ValueError` 并令整个 Server 的工具发现失败。
* **根因分析**：
  * 命名映射未做 64 字符上限约束与防碰撞截断。
* **拟定修复方案**：
  1. 新增 `_model_tool_name(server_name: str, tool_name: str) -> str`：当拼接长度超过 64 字符时，保留前缀并附加确定性短哈希（如 `f"{base[:55]}_{sha256[:8]}"`），确保长度 `<= 64` 且不同长名称不碰撞；调用时依然通过闭包映射回 MCP 原始 `tool.name`。
* **验证计划**：
  * 在 `tests/test_agent.py` 增加超长工具名（如 70+ 字符）的 MCP 发现与调用单测，验证可正常注册并成功路由回原始工具名。
* **修复结果**：超长或需要替换字符的工具名使用确定性哈希后缀，保留已有合法短名。真实 stdio 测试成功注册两个共享长前缀的工具，分别调用原始名称。

---

### FIX-012: `ContextManager` 落盘的 `tool_outputs` 临时文件缺少清理机制
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/agent/context.py:35-41`、`src/xclaw/agent/chat.py:32`
* **现象与复现**：
  * `ContextManager.fold()` 每次折叠超长输出都在 `data/tool_outputs/` 创建 `delete=False` 的 `.json` 文件，但会话结束后不会删除，也无过期清理逻辑。
  * Stage 4 接入飞书 7×24 常驻运行后，该目录文件会持续累积占用磁盘。
* **根因分析**：
  * `ContextManager` 首版仅实现了落盘与按 `output_id` 分页回查，尚未定义文件生命周期管理。
* **拟定修复方案**：
  1. 为 `ContextManager` 增加 `cleanup()` 方法（或在 `chat.py` 退出时清理本会话创建的临时文件），并支持可选 `cleanup_stale(max_age_seconds)` 清理异常退出遗留的历史文件。
* **验证计划**：
  * 在 `tests/test_agent.py` 补充测试验证会话结束后临时文件被正确清理，且清理过程不影响其他会话/目录安全。
* **修复结果**：工具原文保存至独立会话目录，退出时清理本会话的文件。POSIX 启动时清理超过 24 小时且已释放锁的会话目录。验证了主动退出、异常退出、活跃会话隔离和符号链接边界。

---

### FIX-013: 补齐 `xclaw chat` CLI 入口单测并提交推送 Stage 2 代码
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-02
* **影响位置**：`tests/test_cli.py`、`src/xclaw/cli.py:217-268`、Git 工作区
* **现象与复现**：
  * `tests/test_cli.py` 当前仅覆盖 `init` 与 `status`，未覆盖 `xclaw chat` 的缺 API Key 提示、非法 `--tier` 参数校验及空 `--ask` 报错。
  * Stage 2 新增的 `src/xclaw/agent/`、`src/xclaw/tools/`、`tests/test_agent.py` 及 11 个修改文件仍未提交至远程仓库。
* **根因分析**：
  * Stage 2 验收聚焦在 `AgentLoop`/`MCP` 核心单测与 DeepSeek 实测，CLI 入口分支尚未补单测，且尚未完成阶段收口提交。
* **拟定修复方案**：
  1. 在 `tests/test_cli.py` 补充 `xclaw chat` 入口参数校验与缺 Key 提示的离线回归测试。
  2. 完成上述 Stage 2 修复后，整理并提交推送至 GitHub 与 Gitee。
* **验证计划**：
  * `uv run --extra llm pytest` 与 `uv run ruff check src tests` 全绿；`git status` 干净，双端远程同步。
* **修复结果**：CLI 离线回归已覆盖缺 Key、非法档位和空白单问。40 项测试、Ruff 和差异检查均通过，Stage 2 提交 `edf9951` 已同步到 GitHub 与 Gitee 的 `main`，工作区干净。

---

### FIX-014: `deferred` 高分条目与未打分新条目共用 `status='new'`，可能导致新条目饥饿
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/pipeline/triage.py:92-120`、`src/xclaw/storage/db.py:393-416`
* **现象与复现**：
  * 通过 `XCLAW_L1_MIN_SCORE` 但排在 Top `l2_max_items`（默认 8）之后的代表条目仍保持 `status='new'`（且 `l1_score IS NOT NULL`）。
  * 进入 Stage 3.3/3.4 后，若每次执行 `xclaw digest --limit N` 按 `WHERE status='new' ORDER BY id LIMIT N` 拉取，较旧的未合成 `deferred` 条目会持续占据靠前的 `LIMIT` 名额，导致新采集条目被饥饿或反复挤占批次。
* **根因分析**：
  * Stage 3.1/3.2 仅实现了 `--dry-run` 预览，尚未接入 3.3 的 L2 消费闭环，未区分“待 L0/L1 处理的新条目（`status='new' AND l1_score IS NULL`）”与“已过 L1 待 L2 研读的候选池”。
* **拟定修复方案**：
  1. 在 `db.py` 明确区分“未打分新条目查询（`status='new' AND l1_score IS NULL`）”与“待 L2 候选池查询（`status='new' AND l1_score >= min_score ORDER BY l1_score DESC, id DESC`）”；
  2. 结合 Stage 3.3/3.4 明确超龄 `deferred` 条目的过期归档策略，防止历史积压拖慢后续批次。
* **验证计划**：
  * 在 `tests/test_pipeline.py` 补充测试：构造 > `l2_max_items` 条高分旧条目 + 一批新采集条目，验证带 `--limit` 运行时新条目仍能正常进入 L0/L1 而不被旧 `deferred` 条目饿死。
* **修复结果**：L0/L1 的 `--limit` 只计算未评分新条目。L2 另从已评分簇代表中按分数、ID 降序挑选，默认保留评分后 30 天，旧库无评分时间时用采集时间。超龄条目退出待研读池，原始数据和评分仍保留。回归验证了积压超过 L2 上限、同分排序和超龄排除。

---

### FIX-015: 补充 `profile.md` 缺失兜底，并用真实模型对本地 35 条数据跑 `--dry-run` 校准
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/pipeline/triage.py:53`、`config/profile.md`、`src/xclaw/config.py`
* **现象与复现**：
  * `run_triage()` 直接执行 `settings.profile_path.read_text(encoding="utf-8")`，若自定义环境未提供 `config/profile.md` 会直接抛出 `FileNotFoundError`。
  * 目前 3.1/3.2 仅用本地模拟 L1 端点验证通过，尚未用真实 L1（及可选 Embedding）API 对 `data/xclaw.db` 现有的 35 条真实条目跑 `xclaw digest --dry-run` 校准默认阈值（`0.86` / `6.5`）与 Prompt。
* **根因分析**：
  * 首版优先保证了主链路与离线单测闭环，尚未做缺失文件防御及真实模型打分分布校准。
* **拟定修复方案**：
  1. 在 `triage.py` 为 `profile.md` 增加内置默认研究画像兜底（文件不存在或为空时回退默认值并保持可测试）。
  2. 配置本地 `.env` 的 `XCLAW_L1_API_KEY`（及可选 `XCLAW_EMBED_API_KEY`），对本地 35 条真实数据运行 `uv run xclaw digest --dry-run`，复核：
     * L0 聚簇结果与 0.86 相似度阈值是否误合并/漏合并；
     * L1 `relevance`/`novelty`/综合分分布、过滤比例（目标 50%~80%）与 `reason` 质量；
     * 如有偏差则微调 Prompt 或 `config.py` 默认阈值并记录校准数据。
* **验证计划**：
  * 补充缺失 `profile.md` 的单测；记录 35 条真实数据 `--dry-run` 的聚簇数、L1 通过数、过滤比例及实际 Token 消耗。
* **修复结果**：缺失或空白画像回退到内置研究画像。使用本地 DeepSeek L1 对 35 条真实记录跑两次 `--dry-run`。基线 7 条入选、28 条过滤（80.0%），输入/输出 21,325/3,258 Token。加入评分锚点后 11 条通过，8 条入选、3 条递延、24 条过滤（68.6%），综合分 1.6–8.6，输入/输出 24,545/3,328 Token。MCP SDK v2.3.0 的兼容性变更从 6.4 分提升到 7.2 分，默认门槛保持 6.5。Embedding 未配置，L0 建 35 个单条簇，0.86 仅通过离线聚类回归验证。

---

### FIX-016: `l1_tags_json` 缺少 `ensure_ascii=False` 且向量缓存表主键未区分 `model`
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/storage/db.py:440-448`、`src/xclaw/storage/db.py:575`
* **现象与复现**：
  * `save_triage_result()` 写入 `l1_tags_json` 时调用 `json.dumps(tags or [])` 未设 `ensure_ascii=False`，中文标签在 SQLite 中存为 `\uXXXX` 转义串，与其他 `*_json` 列风格不一致。
  * `raw_item_embeddings` 当前主键仅为 `raw_item_id`，后续在 Stage 5 Eval 中若切换不同 Embedding 模型做对比实验，后跑的模型会覆盖先跑模型的向量缓存。
* **根因分析**：
  * 序列化参数遗漏；向量缓存表初版按单模型设计。
* **拟定修复方案**：
  1. `save_triage_result()` 统一使用 `json.dumps(tags or [], ensure_ascii=False)`。
  2. 将 `raw_item_embeddings` 主键升级为复合主键 `PRIMARY KEY (raw_item_id, model)`（兼容旧库无损迁移），支持多模型向量缓存共存。
* **验证计划**：
  * 在 `tests/test_storage.py` 或 `tests/test_pipeline.py` 验证中文标签明文落库，以及同一 `raw_item_id` 分别保存两个不同 `model` 向量后互不覆盖。
* **修复结果**：中文标签以 Unicode 明文保存。向量缓存升级至 `PRIMARY KEY (raw_item_id, model)`，以事务迁移旧表并保留向量和时间戳。回归验证了重复初始化与多模型写入互不覆盖。

---

### FIX-017: 提交并同步 Stage 3.1/3.2 阶段性改动至双端仓库
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-02
* **影响位置**：Git 工作区（Stage 3.1/3.2 相关文件与 `docs/`）
* **现象与复现**：
  * 当前工作区存在 7 个修改文件以及 `src/xclaw/llm/embeddings.py`、`src/xclaw/pipeline/`、`tests/test_pipeline.py` 未提交。
* **根因分析**：
  * 处于 Stage 3 渐进开发中间态，尚未完成 3.1/3.2 校准与阶段提交。
* **拟定修复方案**：
  1. 完成 `FIX-014` ~ `FIX-016`（含真实 `--dry-run` 校准记录）后，运行全量 `pytest` 与 `ruff check`，整理清晰 Commit 推送至 GitHub 与 Gitee，再进入 Stage 3.3/3.4。
* **验证计划**：
  * `uv run --extra llm pytest` 与 `uv run ruff check src tests` 全绿；`git status` 干净，双端远程同步。
* **修复结果**：完成 35 条真实数据的 L1 预览校准。全量 49 项测试、Ruff 与差异检查通过，Stage 3.1/3.2 提交 `1c1975e` 已同步到 GitHub 与 Gitee 的 `main`，工作区干净。

---

### FIX-018: 历史检索命中弱相关笔记时强制报错会中断整批 Digest
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/pipeline/synthesize.py:27-48`、`src/xclaw/pipeline/synthesize.py:104-117`
* **现象与复现**：
  * `_historical_notes()` 依次用 `title + tags`、`title` 以及单个 L1 tag 去查 FTS5；知识库积累几十篇笔记后，宽泛标签（如 `"agent"`、`"python"`）经常召回仅表面沾边但主题不相关的历史笔记。
  * 代码第 108-111 行硬性判断 `if history and (not related or not note.comparison_with_existing.strip()): raise ValueError(...)`，一旦 L2 模型诚实判断这些历史笔记无实质关联并返回空 `related_doc_ids`，会直接抛异常炸掉整轮 `run_digest`；反之则迫使模型硬凑低质量伪关联。
* **根因分析**：
  * 把“有召回候选历史笔记”等同于“一定存在实质相关历史笔记”，把软性的对比引导写成了硬性中断校验。
* **拟定修复方案**：
  1. 更新 `_SYSTEM_PROMPT`：明确仅在历史笔记与当前条目有实质技术关联时填写 `comparison_with_existing` 与 `related_doc_ids`；若确实无实质关联，允许两者均返回空。
  2. 保留 `known_ids` 白名单过滤（杜绝幻觉 ID），去掉 `history` 非空但 `related` 为空时的硬 `raise`；改为仅校验一致性——若 `related` 非空则 `comparison_with_existing` 不可为空（避免孤立链接无对比说明），若 `related` 为空则清空无引用依据的 `comparison_with_existing`（或保留显式无关联说明）。
* **验证计划**：
  * 在 `tests/test_synthesis.py` 补充两个单测：① 历史笔记真实相关时仍正确输出对比与 `[[doc-A]]`；② 历史检索命中弱相关笔记、模型返回空 `related_doc_ids` 与空对比时，笔记仍正常合成且不中断整批 Digest。
* **修复结果**：L2 仅对有实质技术关联的候选生成对比。引用 ID 用召回白名单校验，对比与引用无法配对时清空两者。回归覆盖了弱相关、空对比和未召回 ID，后续簇仍可正常生成带链接的笔记。

---

### FIX-019: `RawItem.model_validate(row)` 静默丢弃了 `authors_json`/`tags_json`/`extra_json`
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/pipeline/synthesize.py:71`、`src/xclaw/storage/db.py:779-789`
* **现象与复现**：
  * `db.get_cluster_representative(cluster_id)` 返回原始 SQLite 行，其中列名为 `authors_json`、`tags_json`、`extra_json`（JSON 字符串），而 `RawItem` 模型字段为 `authors`、`tags`、`extra`。
  * `RawItem.model_validate(row)` 默认忽略未知键，导致 `item.authors`、`item.tags`、`item.extra` 全部静默变成空列表/空字典。
* **根因分析**：
  * 反序列化 SQLite 行时未参照 `get_document_record()` 解析 JSON 字段。
* **拟定修复方案**：
  1. 在 `db.py` 新增/统一辅助函数（如 `raw_item_from_row(row)` 或在 `get_cluster_representative()` 中解码 `authors_json`/`tags_json`/`extra_json`），确保 `RawItem` 完整还原作者、原始标签及 `pdf_url` 等扩展元数据。
* **验证计划**：
  * 在 `tests/test_synthesis.py` 验证含 `authors`、`tags` 与 `extra={"pdf_url": ...}` 的代表条目经由 `get_cluster_representative()` 反序列化为 `RawItem` 后字段完整无丢失。
* **修复结果**：新增 SQLite 行反序列化助手。L2 输入已携带作者、原始标签和扩展元数据。回归验证原始条目完整往返，包含 Unicode 字段与 PDF URL。

---

### FIX-020: 无新条目且无新笔记时 `run_digest` 仍写入空 Digest 并入库
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-02
* **影响位置**：`src/xclaw/pipeline/digest.py:61-63`、`src/xclaw/cli.py`
* **现象与复现**：
  * 连续两次执行 `xclaw digest`（第二次无新未评分条目且无待研读高分候选）时，`run_digest()` 仍会创建一份 `No notes were synthesized in this run.` 的 Markdown 文件写入 `vault/digests/`，并将其插入 `documents`/`chunks_fts`。
  * Stage 3.4 接入 Heartbeat 定时调度后，空闲周期会持续刷出空日报污染 Vault 与 FTS5 检索结果。
* **根因分析**：
  * `run_digest()` 无条件执行 `build_digest` + `upsert_document_with_chunks` + `write_digest`，缺少空产出跳过逻辑。
* **拟定修复方案**：
  1. 当 `notes == []`（或同时 `intake.inputs == 0`）时，跳过写入空 Digest 文件与 `documents` 索引（`DigestResult.digest` 允许为 `None`），仅在 `pipeline_runs` 记录本次空跑统计并在 CLI 友好提示无新内容产出。
* **验证计划**：
  * 在 `tests/test_synthesis.py` 补充空库/无新条目再次运行 `xclaw digest` 的单测，断言不新增 `vault/digests/` 文件且 `documents` 表不新增空 digest 记录。
* **修复结果**：零新笔记的轮次只写入流水线统计，CLI 提示无新笔记。回归覆盖空库、全部过滤和已评分积压场景，积压产出新笔记时仍发布日报。

---

### FIX-021: 提交并同步 Stage 3.3 改动，并补跑真实数据端到端 Digest 验收
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-02
* **影响位置**：Git 工作区、`data/xclaw.db`、`vault/notes/`、`vault/digests/`
* **现象与复现**：
  * Stage 3.3 新增 `digest.py`、`intake.py`、`synthesize.py`、`tests/test_synthesis.py` 及 9 个修改文件仍未提交推送。
  * 本地主库 `data/xclaw.db` 的 35 条真实数据仍停留在 `Documents: 0`，尚未跑通完整端到端 `xclaw digest` 与后续 `xclaw chat` 检索问答验证（可结合 Stage 3.4 一起或在修复完 `FIX-018`~`FIX-020` 后执行）。
* **根因分析**：
  * 处于 Stage 3.3 完成待 Review 节点，尚未做阶段收口提交与主库端到端验收。
* **拟定修复方案**：
  1. 修复 `FIX-018` ~ `FIX-020` 后运行全量 `pytest` 与 `ruff check`，提交并推送 Stage 3.3 至 GitHub 与 Gitee。
  2. （可选立刻或随 Stage 3.4/3.5 完成）在本地 35 条真实数据上跑通 `xclaw digest` 并用 `xclaw search` / `xclaw chat` 验收真实产出笔记。
* **验证计划**：
  * `uv run --extra llm pytest` 与 `uv run ruff check src tests` 全绿；`git status` 干净，双端远程同步。
* **修复结果**：主库 35 条真实记录均完成 L1 打分，25 条过滤。首次运行 `d70a4045693e` 在第 3 次 L2 研读遇到 API 超时，已保留 2 篇笔记。补跑 `80fafb55ae39` 临时使用 120 秒请求超时和剩余 6 个名额，完成后主库共有 8 篇笔记、2 条待研读候选。日报 `digest-80fafb55ae39` 收录了补跑的 6 篇笔记，默认搜索命中笔记和日报。Chat 成功调用 `get_document`，输出笔记 ID 与来源链接。两次 Digest Trace 报告 44,368 输入、24,194 输出 Token。58 项测试、Ruff 和差异检查均通过。Stage 3.3 提交 `feb156e` 已同步至 GitHub 和 Gitee。

---

### FIX-022: Track B Eval 暴露 RRF 平坦梯度与时间衰减权重失衡，导致旧高相关笔记被挤出 Top-5
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-03
* **坏例**：Track B 中，向量基线单跳 Recall@5 为 100.0%，Hybrid 与 Agentic 均为 80.0%。`rag-07`、`rag-10`、`rag-13` 的旧笔记被挤出前五。
* **根因**：固定 `rrf_k=60` 时，单路第 6 名相对第 1 名只低 `5/66 = 7.58%`。半衰期为 30 天时，90 天前笔记的衰减值为 `1/8`，旧权重 `0.25` 使它相对刚发布的笔记损失 21.875% 的分数。字面 AND 在任一词缺失时也会失去整条 BM25 信号。
* **修复**：默认时间权重由 `0.25` 降至 `0.05`。90 天扣分降至 4.375%，全龄上限为 5%。在同一路且反馈相同的条件下，第 1 名即使承受最大扣分仍高于零扣分的第 6 名。严格 BM25 结果不足时，以转义后的字面 OR 补齐候选，按文档或分块去重。词法单路优先返回严格命中，混合检索中部分命中的 BM25 RRF 贡献减半。`Database.search_fts` 默认仍使用字面 AND。
* **离线实测**：复跑 `xclaw eval all --mode offline --output docs/benchmark.md`。Track A 覆盖 120 条，确定性指标与修复前复跑一致，包括 Token 减少 41.9319%、高价值事件召回 94.3%、噪音拦截 96.7%。Track B 覆盖 45 题，每组 15 题，下表为修复前 → 修复后。

| 策略 | 分组 | Recall@5 | MRR | 完整证据召回 | 完整证据 @5 |
| --- | --- | ---: | ---: | ---: | ---: |
| Hybrid | Overall | 87.8% → 98.9% | 0.824 → 0.876 | 83.3% → 96.7% | 83.3% → 96.7% |
| Hybrid | Single hop | 80.0% → 100.0% | 0.656 → 0.772 | — | — |
| Hybrid | Multi hop | 88.9% → 100.0% | 0.893 → 0.922 | 80.0% → 100.0% | 80.0% → 100.0% |
| Hybrid | Temporal evolution | 94.4% → 96.7% | 0.922 → 0.933 | 86.7% → 93.3% | 86.7% → 93.3% |
| Agentic | Overall | 92.6% → 99.3% | 0.837 → 0.876 | 100.0% → 100.0% | 96.7% → 96.7% |
| Agentic | Single hop | 80.0% → 100.0% | 0.656 → 0.772 | — | — |
| Agentic | Multi hop | 97.8% → 97.8% | 0.922 → 0.922 | 100.0% → 100.0% | 93.3% → 93.3% |
| Agentic | Temporal evolution | 100.0% → 100.0% | 0.933 → 0.933 | 100.0% → 100.0% | 100.0% → 100.0% |

* **回归验证**：旧的向量第 1 名留在前五，等余弦相似度的候选由较新笔记领先。补召保留严格命中优先级且不会混入默认排除的 Inbox 条目。全量 pytest、Ruff 与差异检查通过。

---

### FIX-023: 线上未配置 DeepSeek 模型单价，Dashboard 成本统计全为 `$0.0`
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-04
* **影响位置**：`/opt/xclaw/.env`、`.env.example`、`src/xclaw/llm/router.py`
* **现象与复现**：
  * 2026-12-04 晨检 `/api/overview` 显示已累计 `258` 次调用、`653,299 tokens`，但 `cost_usd: 0.0`、`unpriced_calls: 258`。
* **根因分析**：
  * 服务器 `/opt/xclaw/.env` 未填写 `XCLAW_L1/L2_INPUT/OUTPUT_USD_PER_MILLION`，导致 `ModelRouter` 无法计算费用并标记为未定价调用。
* **拟定修复方案**：
  1. 在 `.env.example` 补充 DeepSeek V4.1-Flash（`deepseek-flash`）官方峰值单价参考（`$0.30 / 1M` 输入、`$1.20 / 1M` 输出，作为保守上界）。
  2. 在阿里云 ECS `/opt/xclaw/.env` 写入单价配置并重建容器，验证后续新 Trace 自动产出非零 `cost_usd`。
* **验证计划**：
  * 触发一次容器内 LLM 调用，查询 `/api/traces` 确认新调用 `cost_usd > 0`。
* **修复结果**：提交 `8e229e1` 更新 `.env.example`；已在阿里云 ECS `/opt/xclaw/.env` 写入 DeepSeek 峰值单价（`$0.30 / $1.20`）并重启容器。线上实测 `/api/overview` 已记录非零 `cost_usd: 0.0006762`（后续新 Trace 均正常计费，历史未定价调用保留计数 `unpriced_calls: 263`）。

---

### FIX-024: Heartbeat 发布 Digest 后未对日报分块做向量索引，导致向量覆盖率持续跌破 100%
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/pipeline/heartbeat.py:218-253`
* **现象与复现**：
  * 2026-12-04 晨检 `/api/overview` 显示 `searchable_chunks: 438`、`embedded_chunks: 421`、`vector_coverage: 0.961`（缺失 17 个分块）。
* **根因分析**：
  * `Heartbeat._execute()` 在调用 `_publish_digest()` **之前**仅对 `[note.doc_id for note in notes]` 执行了 `index_document_chunks()`，随后 `_publish_digest()` 写入的 `digest-{run_id}` 分块从未被向量化。
* **拟定修复方案**：
  1. 将 `index_document_chunks()` 移至 `_publish_digest()` 之后（或补充对 `digest.doc_id` 的向量索引），使每轮新生成的笔记与日报分块一并完成向量化。
  2. 在 `tests/test_heartbeat.py` 补充回归单测，断言跑完 `Heartbeat.run_once()` 后笔记与日报向量覆盖率均为 `100%`。
  3. 线上部署后执行一次 `xclaw index-vectors` 回填历史 17 个日报分块。
* **验证计划**：
  * `.venv/bin/pytest -q tests/test_heartbeat.py` 通过；线上 `/api/overview` 确认 `vector_coverage == 1.0`。
* **修复结果**：提交 `8e229e1` 将 `index_document_chunks` 移至 `_publish_digest()` 之后并同时索引笔记与日报分块，新增回归单测通过（全量 300 passed）。线上部署并执行 `xclaw index-vectors` 回填历史 17 个分块后，`/api/overview` 实测 `searchable_chunks: 438`、`embedded_chunks: 438`、`vector_coverage: 1.0`。

---

### FIX-025: 定时日报推送未绑定目标会话且反馈飞轮尚未启用
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-04
* **影响位置**：`/opt/xclaw/data/xclaw.db`（`app_settings`）、`src/xclaw/channels/feishu.py`
* **现象与复现**：
  * 2026-12-04 晨检发现 `bound_chat: False` 且 `feedback: {like: 0, dislike: 0, bookmark: 0}`，过夜新生成的 5 份日报未主动推送至飞书，反馈闭环暂无样本。
* **根因分析**：
  * 飞书私聊尚未执行 `/bind`，`app_settings["feishu_digest_chat_id"]` 为空；且 `/digest` 回发的已存简报卡缺少交互引导。
* **拟定修复方案**：
  1. 将当前飞书私聊会话（`oc_53fa877f16356dfd3855a3015ae435ab`）写入线上 `app_settings["feishu_digest_chat_id"]`，立即开启每 6 小时定时日报主动推送（可随时 `/unbind` 取消）。
  2. 后续收到推送日报卡片后点击 👍/👎 按钮即可正式启动 L1 偏好与检索排序反馈飞轮。
* **验证计划**：
  * 校验线上 `app_settings["feishu_digest_chat_id"]` 已生效，确认 `get_system_status` 返回 `bound_digest_chat: True`。
* **修复结果**：已在线上 `app_settings["feishu_digest_chat_id"]` 绑定当前飞书私聊会话（`oc_53fa877f16356dfd3855a3015ae435ab`），定时日报与信源异常告警将自动推送到该私聊（可随时发 `/unbind` 解绑）；后续在推送卡片点击 👍/👎 即自动驱动反馈飞轮。

---

### FIX-026: 信源采集偶发失败静默跳过，缺少飞书异常告警
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/pipeline/heartbeat.py`、`src/xclaw/channels/feishu.py`
* **现象与复现**：
  * 2026-12-04 晨检发现 `run_id=51705f0c8b56`（21:12 UTC）中 `arxiv-ai-agents` 返回 `HTTP 429 Unknown Error`，但整轮流水线静默完成，飞书未收到任何异常通知。
* **根因分析**：
  * `Heartbeat._collect()` 虽已将失败信息写入 `collect` Checkpoint 的 `sources` 字段，但 `DigestResult` 未暴露失败信源列表，飞书推送逻辑仅在 `result.notes` 非空时发日报，未对采集失败发告警。
* **拟定修复方案**：
  1. 在 `DigestResult` 新增 `source_errors: list[dict[str, str]]` 字段，自动汇总本轮 `collect["sources"]` 中 `error` 非空的失败信源。
  2. 在 `build_digest_card()` 附带失败信源摘要，并新增 `build_source_alert_card()` 与 `FeishuBotService.push_source_alerts()`；在 `deliver_digest` 及 `/collect` 回调中，即使本轮无新笔记产出，只要存在采集失败就向绑定会话推送告警卡片。
* **验证计划**：
  * 在 `tests/test_heartbeat.py` 与 `tests/test_feishu.py` 补充失败信源采集告警的离线回归测试。
* **修复结果**：提交 `8e229e1` 在 `DigestResult` 新增 `source_errors`（断点续传时保留），日报卡片附带失败信源警告，且无新笔记轮次或手动 `/collect` 出现失败信源时会主动推送 `⚠️ 信源采集异常告警` 卡片。全量 300 项离线测试通过并已部署上线。

---

### FIX-027: 线上 SQLite 缺少每日自动热备份轮转与域名 HTTPS 访问
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/storage/backup.py`、`src/xclaw/cli.py`、阿里云 ECS crontab / Nginx
* **现象与复现**：
  * 线上目前仅存在单份 `/opt/xclaw/data/xclaw.db`，无自动化 WAL 安全热备与保留策略；Dashboard 仅通过本机 SSH 隧道访问，尚未配置域名 HTTPS + Basic Auth。
* **根因分析**：
  * 首次上线优先验证核心服务与飞书链路，尚未落地定时备份命令及域名反代。
* **拟定修复方案**：
  1. 新增 `xclaw backup --output-dir <dir> --keep 7`：使用 Python 标准库 `sqlite3.Connection.backup()` 执行在线 WAL 安全热备，校验 `PRAGMA quick_check`，并与 `vault/` 打包成带日期戳的 `.tar.gz`，自动轮转保留最近 7 份。
  2. 在阿里云 ECS 配置每日 `03:00 CST` 定时备份 cron 并现场试跑一份校验完整性。
  3. 域名 HTTPS + Basic Auth 待提供已备案域名及 Nginx 安装方式后再行配置（不影响定时备份落地）。
* **验证计划**：
  * `tests/test_storage.py` 覆盖热备、完整性校验与旧备份轮转；ECS 现场执行一次 `xclaw backup` 并校验压缩包内数据库 `PRAGMA integrity_check` 为 `ok`。
* **修复结果**：提交 `8e229e1` 新增 `src/xclaw/storage/backup.py` 与 `xclaw backup` 命令，单测覆盖 WAL 并发写入热备、权限 `0600` 与旧备份轮转（全量 300 passed）。阿里云 ECS 已配置每日 `03:00 CST` 自动热备 cron（保留 7 份）与 logrotate，现场产出 `xclaw-backup-20261204-010525.tar.gz`（146 个条目），解压验证 `PRAGMA integrity_check == [('ok',)]`。（注：域名 HTTPS + Basic Auth 待提供已备案域名后按 `docs/deploy.md` 启用。）

---

### FIX-028: 飞书普通问答多工具等待期间无“思考中”占位卡片与原地刷新
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/channels/feishu.py`
* **现象与复现**：
  * 复杂问题触发 2–3 次工具调用（耗时 10–25 秒）时，聊天窗口全程静默，用户无从得知机器人正在检索还是异常卡死。
* **根因分析**：
  * 仅 `/collect`、`/ingest`、`/runjob` 会先发送文本占位提示，普通多轮 `AgentLoop` 对话待整轮完成后才一次性 `reply_card`。
* **拟定修复方案**：
  1. 在 `LarkAPIMessenger` 补充 `patch_card(message_id, card)`（调用飞书 `im.v1.message.patch`），普通问答先秒回“正在思考与检索中…”占位卡片，工具推进或完成后原地更新为最终回答卡片（失败则回退常规回复）。
* **验证计划**：
  * 离线单测覆盖占位发送、原地 `patch_card` 更新及降级兜底路径。
* **修复结果**：提交 `db7a5c0` 实现 `build_thinking_card()`、`LarkAPIMessenger.patch_card()` 与限频工具进度刷新；最终卡片更新前等待在途进度更新完成避免覆盖，若 `patch_card` 失败自动回退常规回复（`312 passed`，已部署阿里云 ECS）。

---

### FIX-029: 飞书尚不支持多模态输入（图片、PDF 文档附件、语音消息）
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/channels/feishu.py`、`src/xclaw/pipeline/ingest.py`、`pyproject.toml`
* **现象与复现**：
  * 在飞书直接发送论文 PDF 附件、报错截图或语音消息时，`on_message` 会忽略非 `text`/`post` 类型消息。
* **根因分析**：
  * `_extract_feishu_message_text()` 目前仅解析 `text` 与 `post` 消息，未接入飞书文件/图片资源下载与解析管线。
* **拟定修复方案**：
  1. 优先支持飞书 `file` 类型 PDF 附件：通过 `im.v1.message_resource.get` 安全限大小下载 → 提取文本 → 走 L2 研读入库并回发知识卡片。
  2. 按需扩展图片（调用支持视觉的模型）与语音转写。
* **验证计划**：
  * 离线单测覆盖 PDF 附件提取、大小上限防御与入库闭环。
* **修复结果**：提交 `0e1e7a4` 引入 `pypdf==7.2.0`，实现 `extract_pdf_text()`、`ingest_pdf_bytes()`（10 MiB 限制、SHA-256 去重、Vault/SQLite 入库与向量索引）及 `LarkAPIMessenger.download_message_resource()` / `FeishuBotService.handle_file_message()`，并对图片/语音等暂未支持附件给出一次性友好提示（`332 passed`，ECS 容器实测 `pypdf 7.2.0` 就绪）。

---

### FIX-030: 飞书内不支持动态新增自定义信源，且缺跨会话长期个人记忆
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/storage/db.py`、`src/xclaw/tools/knowledge.py`、`src/xclaw/channels/feishu.py`、`src/xclaw/collectors/rss.py`
* **现象与复现**：
  * `/sources` 仅能开关 `config/sources.yaml` 中已有信源，无法在飞书里动态添加新的 RSS 博客或 GitHub 仓库；`chat_messages` 仅保存最近 12 条滑动窗口，`/clear` 后长期背景偏好易丢失。
* **根因分析**：
  * Docker 中 `/app/config` 为只读挂载，尚无 SQLite 持久化的自定义信源表与结构化长期记忆表。
* **拟定修复方案**：
  1. 支持在 SQLite `sources` 表持久化用户通过飞书新增的自定义 RSS / GitHub 信源（带 SSRF 与格式校验），由 Heartbeat 自动合并采集。
  2. 增加轻量 `user_memories` 表及 `remember_fact` / `forget_fact` 工具，将用户长期技术栈/目标背景注入系统提示词，与 `/clear` 会话清空解耦。
* **验证计划**：
  * 离线单测覆盖自定义信源增删查采闭环与长期记忆跨 `/clear` 持久化。
* **修复结果**：提交 `0e1e7a4` 新增 SQLite `custom_sources` 与 `user_memories` 表、`load_effective_sources()`（YAML 优先、删除自定义源保留历史条目、自定义 RSS 采集逐跳校验公网 IP 防 SSRF），并在飞书开放 `/sources add|remove`、`/memory add|del` 及对应 AgentLoop 工具（`/clear` 不清除长期记忆）。全量 `332 passed`，ECS 已建表上线。

---

### FIX-031: 飞书运维指令缺少 `open_id` 管理员白名单隔离
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/config.py`、`src/xclaw/channels/feishu.py`、`src/xclaw/tools/knowledge.py`
* **现象与复现**：
  * 若将机器人拉入多人讨论群，群内任意成员均可执行 `/profile`、`/sources disable`、`/bind`、`/prefix` 等全局写操作。
* **根因分析**：
  * 当前默认单人使用，未校验消息发送者 `sender_id.open_id` 是否属于配置的管理员列表。
* **拟定修复方案**：
  1. 新增可选配置 `XCLAW_FEISHU_ADMIN_OPEN_IDS`（逗号分隔，空值时保持单人默认全放行）。
  2. 当配置非空时，对写操作指令（`/bind`、`/unbind`、`/profile <new>`、`/sources enable|disable|reset`、`/prefix <new>`、`/collect`）与对应工具做管理员鉴权。
* **验证计划**：
  * 离线单测覆盖白名单为空放行、管理员放行、非管理员拒绝写操作但允许正常问答。
* **修复结果**：提交 `db7a5c0` 与 `0e1e7a4` 实现 `XCLAW_FEISHU_ADMIN_OPEN_IDS`（空值默认全放行），非管理员拦截全局写指令（`/bind`、`/unbind`、`/collect`、`/profile <new>`、`/prefix <new|off>`、`/sources enable|disable|reset|add|remove`）及对应 Agent 写工具，保留正常问答、只读查询与会话级任务操作（`332 passed`，已上线）。

---

### FIX-032: Web Dashboard 尚未展示 Stage 7 新模块数据
* **状态**：`VERIFIED` | **优先级**：`P3` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/observability/queries.py`、`src/xclaw/observability/app.py`、`src/xclaw/observability/index.html`
* **现象与复现**：
  * Dashboard 目前仅展示 Stage 5 的信源、漏斗、Runs、Traces、Documents 与检索，看不到 `watch_jobs` 定时追踪任务、飞书会话活跃度与手动 `ingest` 记录。
* **根因分析**：
  * Stage 7 聚焦飞书端与检索工具升级，尚未同步扩展只读 Observability 视图。
* **拟定修复方案**：
  1. 在只读 API 新增 `/api/jobs`（脱敏展示定时追踪与提醒状态）并在 `/api/overview` 补充 `watch_jobs_count`、`chat_sessions_count`、`manual_ingests_count`。
  2. 在 `index.html` 增加定时任务卡片面板。
* **验证计划**：
  * `tests/test_observability.py` 覆盖新增只读接口鉴权与返回字段。
* **修复结果**：提交 `783f871` 扩展只读 `/api/overview`（`watch_jobs_active/total`、`chat_sessions_count`、`chat_messages_count`、`custom_sources_count`、`user_memories_count`、`manual_ingests_count`，对旧库缺表安全回退 0），新增鉴权只读接口 `/api/jobs`（`chat_id_masked` 脱敏），并在 `index.html` 增加定时任务面板（JS 通过 `node --check`）。线上实测 `/api/jobs` 无 Token 返回 `401`、带 Bearer Token 返回 `200`，前端与接口全绿（`339 passed`）。

---

### FIX-033: 离线 Eval 缺少 Agent Tool-Use 轨迹评测（Trajectory Eval）
* **状态**：`VERIFIED` | **优先级**：`P3` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/evals/track_c.py`、`evals/datasets/track_c_trajectories.jsonl`、`src/xclaw/evals/cli.py`、`src/xclaw/evals/report.py`、`docs/benchmark.md`
* **现象与复现**：
  * `xclaw eval` 当前仅覆盖 Track A（漏斗去重/分诊）与 Track B（混合检索/多跳 RAG），尚未量化评测 Stage 7 新增的 16 个 Agent 工具调用准确率、SSRF 拦截率与强制实时搜索遵守率。
* **根因分析**：
  * Eval 体系建于 Stage 5，尚未随 Stage 7 工具链扩展新增 Track C。
* **拟定修复方案**：
  1. 设计离线 Track C（Tool-Use Trajectory Eval）：覆盖工具路由选择、参数合法性、SSRF 攻击样本拦截、URL 紧粘中文解析与定时任务调度正确率，并接入 `xclaw eval` 输出至 `docs/benchmark.md`。
* **验证计划**：
  * `xclaw eval trajectory --mode offline` 稳定产出可复现指标表并纳入单元测试。
* **修复结果**：提交 `783f871` 新增 Track C 数据集（34 例，覆盖 `ssrf_guardrails` 7/7、`url_and_post_parsing` 5/5、`admin_isolation` 10/10、`schedule_engine` 7/7、`agent_trajectories` 5/5）并接入 `xclaw eval trajectory` / `xclaw eval all`，重跑生成三轨 `docs/benchmark.md`（Track C **34/34 = 100.0%**）。本地全量 **339 passed**，阿里云生产容器内实跑 `xclaw eval trajectory --mode offline` 同样 **34/34（100.0%）** 通过。

---

### FIX-034: 飞书图片解析非流式超时与高分 WebP 未缩放导致 181s 卡死
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/llm/vision.py`、`src/xclaw/channels/feishu.py`、`pyproject.toml`、`uv.lock`
* **现象与复现**：
  * 用户在飞书发送 `134,878 B` `image/webp` 截图后，机器人停留在“正在下载并解析图片...”长达 **`181.3s`**，最终返回失败提示；ECS `traces` 记录 `latency_ms=181348.8, status='error'`，`bot` 日志报 `APITimeoutError`。
  * ECS 容器内复现：对 SiliconFlow `Qwen/Qwen3-VL-30B-A3B-Instruct` 发送 WebP 图片，非流式（`stream=False`）3 次测试有 2 次在 `20–25s` 触发 `APITimeoutError`，而流式（`stream=True`）3 次全部成功且首字延迟（TTFT）仅 `0.34s–0.41s`。
* **根因分析**：
  * SiliconFlow 视觉模型在非流式长回复下易触发网关/节点卡顿超时，而 `AsyncOpenAI` 默认 `max_retries=2` 将单次 `60s` 超时放大为 `3×60s = 180s` 无反馈黑洞。
  * 原实现未对高分 Retina/WebP 截图做预处理缩放与格式归一，也未通过流式 `patch_card` 给用户实时反馈。
* **拟定修复方案**：
  1. 引入 `pillow>=11.0.0`（`feishu` extra）并实现 `prepare_image_for_vision()`：修正 EXIF 方向，将长边 `> 1600px`、静态 WebP 或 `> 512 KiB` 大图缩放转码为 `image/jpeg`（`quality=85`），无 Pillow 时优雅降级。
  2. `analyze_image()` 改用 `stream=True` + `stream_options={"include_usage": True}`、`max_retries=0` 与分层 `httpx.Timeout`（首字前 `<=25s`，收到首字后放宽至配置超时），仅在首字前失败时显式重试 1 次，并在 `traces` 记录 `ttft_ms`、`original_bytes`、`resized`、`streamed`。
  3. 飞书 `handle_image_message()` 接入节流 `on_partial`（每 `>=1.0s` 且新增 `>=40` 字）就地 `patch_card` 流式刷新占位卡片并在最终卡片前 drain 完毕；收紧 `_IMAGE_PROMPT`（300–500 字精炼输出）与 `max_tokens=1000`，区分超时错误文案。
* **验证计划**：
  * 本地 `pytest`（覆盖缩放/转码、流式回调、首字前单次重试、卡片防竞态与超时文案）、Ruff 检查与阿里云 ECS 容器真机实测。
* **修复结果**：提交 `7e547c0` 已落地并部署至阿里云 ECS（本地全量 **383 passed**，Ruff & `uv lock --check` 全绿）。ECS 生产容器实机基准验证：真实 WebP 自动转码 JPEG，**模型首字 `0.67s`**（端到端 `0.87s`）；`2560×1600` Retina 架构图自动缩放至 `1600×1000` JPEG，**模型首字 `0.84s`、全量 `806` 字仅 `6.91s`**，对比修复前 `181.3s` 超时失败实现量级提升，双容器健康运行。

---

### FIX-035: 扫描件/导图型 PDF 无文本层导致归档失败，并补齐 `.txt`/`.md` 附件支持
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-04
* **影响位置**：`src/xclaw/pipeline/ingest.py`、`src/xclaw/channels/feishu.py`、`src/xclaw/llm/vision.py`
* **现象与复现**：
  * 用户在飞书上传思维导图 PDF（`算法题导图_202611041229_35434.pdf`，`810 KB`，1 页 `1346×2560`，`text_len=0`，内嵌 1 张 `1.3 MB` 光栅图）时返回 `PDF 归档失败：PDF contains no extractable text`。
  * 上传 `.txt` 文本附件时被拒绝；且 `_ingest_pdf` 捕获 `IngestError` 未打日志，归档完成后未写入 `chat_messages` 导致后续追问“分析一下这个文档”丢失上下文。
* **根因分析**：
  * `ingest_pdf_bytes` 仅调用 `pypdf` 文本提取，未对无文本层的扫描件/图片型 PDF 回退至视觉 OCR；附件路由仅允许 `.pdf`。
* **拟定修复方案**：
  1. 在 `ingest.py` 新增 `extract_pdf_images()`（最多 5 页/5 图、过滤 `<64px` 图标、按面积降序转码 JPEG），当 `extract_pdf_text()` 无文字且配置了 `XCLAW_VISION_API_KEY` 时自动调用流式 `analyze_image(..., max_edge=2048, max_tokens=1500)` 做结构化 Markdown OCR 后接入 L2 合成与向量索引。
  2. 新增 `ingest_text_bytes()` 支持 `.txt`/`.md`/`.markdown`（上限 2 MiB、UTF-8/GB18030 自动解码、二进制拦截、SHA-256 去重）。
  3. 飞书附件下载与归档补充 Warning 日志，并在推送知识卡片后将文档标题、`doc_id` 与摘要写入 `chat_messages` 支持即时追问。
* **验证计划**：
  * 离线单测覆盖真实内存图片型 PDF OCR 兜底、无 Vision Key 提示、UTF-8/GB18030 文本入库与去重、飞书附件路由与会话上下文；并在 ECS 容器内用原失败导图 PDF 做真机端到端验收。
* **修复结果**：提交 `eea2ed4` 已落地并部署至阿里云 ECS（本地全量 **409 passed**，Ruff 全绿）。ECS 容器真机端到端验收：原失败导图 PDF 自动抽取 1 张内嵌图（`1.26 MB → 468 KB` JPEG），流式 Vision OCR 首字 `1.36s` / `22.3s` 转录完成，L2 合成 `2,137` 字完整笔记（总耗时 **`32.41s`**）；`.txt` 附件 L2 研读 **`4.97s`** 完成，双容器运行正常。

---

### FIX-036: 飞书与 QQ 输出数学公式出现 LaTeX 源码与乱码
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-07
* **影响位置**：`src/xclaw/channels/math_format.py`、`src/xclaw/channels/feishu.py`、`src/xclaw/channels/qq.py`、`src/xclaw/pipeline/watchlist.py`
* **现象与复现**：
  * 线上 QQ/飞书看图解题与数学问答输出 `$f(x)$`、`$\max_{x \in [a,b]} f(x)$`、`$\xi_1 \in (a, b)$`、`$f(a) \leq M$`、`$h(x) \equiv 0$` 等原始 LaTeX 源码；飞书 Markdown 还会将其中成对的 `_` 误解析为斜体，造成公式乱码。
  * 同时发现 QQ 通道复用 `_ASSISTANT_PROMPT` 时自我介绍仍显示“飞书”。
* **根因分析**：
  * 飞书卡片 Markdown 与 QQ 纯文本消息均不支持 KaTeX/MathJax 渲染，缺少出站数学公式排版转换层，且聊天/看图提示词未约束不要输出 LaTeX 源码。
* **拟定修复方案**：
  1. 新增 `src/xclaw/channels/math_format.py`（`format_math_for_chat`）：支持 `$...$`、`$$...$$`、`\(...\)`、`\[...\]` 嵌套花括号解析，转换分式、根号、上下标、希腊字母、微积分/集合/逻辑符号与矩阵/分段环境为可读 Unicode，同时严格跳过代码块、行内代码、URL 与金额（如 `$100`）。
  2. 接入飞书卡片/文本出站、定时简报卡片与 QQ 出站清洗（保留 Obsidian Vault 笔记原生 LaTeX 不受影响）。
  3. 在 `_ASSISTANT_PROMPT`（按通道参数化 `channel_name="飞书"/"QQ"`）与 `_IMAGE_PROMPT` 中明确要求优先输出可读 Unicode 数学排版。
* **验证计划**：
  * 新增 `tests/test_math_format.py` 及飞书/QQ 集成回归，并在 ECS 容器内用真实线上 `chat_messages`（id=86）高数证明题回复验证零残留 `$`/`\`/裸 `_`。
* **修复结果**：提交 `2ba94ac` 已落地并部署至阿里云 ECS（本地全量 **530 passed**，Ruff 全绿），飞书卡片、QQ 消息与看图流式预览均已稳定输出清爽 Unicode 数学排版，QQ 自我介绍同步修正。

---

### FIX-037: 附件生成截断、模型流超时与重试配额
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-07
* **影响位置**：`src/xclaw/agent/loop.py`、`src/xclaw/channels/feishu.py`、`src/xclaw/llm/image_gen.py`、`src/xclaw/tools/media.py`
* **根因分析**：推理内容和工具 JSON 共用 4,096 token 输出上限，可能以 `finish_reason='length'` 截断；持续缓慢返回数据的流可拖过 QQ 被动回复窗口；附件工具把校验、生成或投递失败混计入每轮成功配额。
* **修复方案**：
  1. 将单步输出上限提升至 16,384 token，飞书与 QQ 共享的 Agent 轮次预算提升至 120,000 token，并以 `max(120.0, llm_timeout_seconds * 2)` 限制每步模型请求与流读取的总时长。两个通道分别提示超时与截断原因。
  2. 图片与文件各自记录有效尝试和成功投递，每轮图片最多投递 2 张、尝试 4 次，文件最多投递 3 个、尝试 6 次。图片提示词、尺寸和文件名校验在计数前完成，投递失败仅记录异常类型。
* **修复结果**：`uv run pytest` 全量 **605 passed**，覆盖流超时、飞书和 QQ 回复、附件并发与重试配额。`uv run ruff check src tests` 通过。

---

### FIX-038: QQ 网关恢复后监控状态停留在连接中
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-09
* **影响位置**：`src/xclaw/channels/qq.py`、`src/xclaw/observability/runtime.py`
* **根因分析**：`op 7` 触发重连后，网关返回的 `RESUMED` 帧可能携带 `d: ""` 或 `d: null`。载荷类型检查提前丢弃该帧，导致重连退避未重置，监控状态持续显示 `connecting`。
* **修复方案**：
  1. 在载荷类型检查前处理 `RESUMED`，将重连退避重置为 1 秒，并将连接标记为 `online`。
  2. 连接状态变化通过线程安全通知唤醒上报循环，由 `asyncio.to_thread` 原子写入快照。空闲时继续按原间隔上报心跳。
* **修复结果**：QQ、监控和可观测性测试 **190 passed**，覆盖三种恢复帧载荷和跨线程状态上报。`uv run ruff check src tests` 与 `git diff --check` 通过。

---

### FIX-039: 心跳周期瞬时超时导致后台调度协程永久退出
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-11
* **影响位置**：`src/xclaw/pipeline/heartbeat.py`、`src/xclaw/channels/feishu.py`、`src/xclaw/channels/qq.py`
* **现象与复现**：
  * 看板健康分降至 `92`，`heartbeat_freshness` 报 `warning`（距上次成功心跳超 `1667` 分钟，超过 `720` 分钟阈值），同时向量覆盖率略降至 `97.3%`。
  * 核查运行日志与 `pipeline_runs`，心跳 `8efc62ce2439` 在 L2 精读第 4 篇时遭遇 `openai.APITimeoutError`，此后超过 21 小时未再触发任何心跳运行，已合成的 3 篇笔记也滞留在未嵌入/未发布简报状态。
* **根因分析**：
  * `Heartbeat.run_forever()` 未捕获单次周期内的瞬时异常，`feishu.py:schedule_heartbeat` 与 `qq.py:_run_heartbeat` 亦仅捕获 `HeartbeatBusy`，导致单次 LLM 超时或网络抖动直接令后台心跳协程异常退出且永不恢复（在 QQ `TaskGroup` 下还会级联中止整个服务）。
* **修复方案**：
  1. `Heartbeat.run_forever()` 捕获周期内非停止/非锁冲突异常，先释放文件锁再以 `15m → 30m → …`（上限为心跳间隔）指数退避重试，并对同一次可续跑的失败运行自动从检查点续跑（最多 2 次，避免坏条目死循环）；同时保护 `on_result` 回调异常不终止调度循环。
  2. `feishu.py:schedule_heartbeat` 与 `qq.py:_run_heartbeat` 增加兜底异常捕获，记录错误、打日志并按心跳间隔重试，保持 `CancelledError` 正常退出与原有 `run_forever` 签名不变。
* **修复结果**：全量测试 **896 passed**，新增检查点自动续跑、最大续跑次数退回、外部已完成回退、回调异常隔离及飞书/QQ 调度器重试回归测试；`uv run ruff check src tests` 与 `git diff --check` 全绿。

---

### FIX-040: RSS/GitHub 采集瞬时超时无重试与小内存宿主机 RAM 阈值误报
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-11
* **影响位置**：`src/xclaw/collectors/rss.py`、`src/xclaw/collectors/github.py`、`src/xclaw/observability/diagnostics.py`
* **现象与复现**：
  * 看板健康分降至 `76`，同时出现 3 项告警：`stale_sources`（`Google DeepMind Blog` 连续两轮 `ConnectTimeout`/`ConnectError`、`Lil'Log` 单次 `ReadTimeout`）、`ram`（`1.8 GiB` 宿主机可用 `483 MiB` / 占比 `74.2%` 触发 `< 500 MiB` 告警）、`llm_latency`（后台流水线 24h p95 `93.2s` > `90s`）。
* **根因分析**：
  * `RSSCollector` 与 `GitHubReleasesCollector` 未复用 `collectors/base.py` 已有的 `request_with_retry()`，跨境网络偶发单次丢包即整轮采集失败。
  * `diagnostics.py` 对主机可用内存硬编码 `< 500 MiB` 告警 / `< 300 MiB` 严重，在 `1.8 GiB` 小内存云主机上仅用 `73.3%` 即触发告警，与 `85%` 比例阈值冲突。
  * 线上思考模型单次 L2 研读约 3,000 completion tokens（正常 `55–105s`），默认 `120s` 超时易截断重试放大至 `145–190s`。
* **修复方案**：
  1. `RSSCollector.fetch()` 与 `GitHubReleasesCollector._fetch_repo()` 统一接入 `request_with_retry()`（最多 3 次退避重试瞬时传输错误与 `429/503`，同时保持 GitHub `304 Not Modified` ETag 缓存语义）。
  2. `evaluate_diagnostics()` 在上报 `ram_total_mb > 0` 时按总内存缩放绝对可用阈值：`warning_mb = min(500.0, ram_total_mb * 0.20)`、`critical_mb = min(300.0, ram_total_mb * 0.10)`；未提供总内存时保持原 `500 / 300` 兼容默认值。
  3. ECS 线上 `.env` 调优 `XCLAW_LLM_TIMEOUT_SECONDS=180`（避免 L2 截断重算）与 `XCLAW_DASHBOARD_LLM_P95_WARNING_MS=120000`（实时对话仍维持 `45s`），并执行 `xclaw collect` 刷新信源。
* **修复结果**：全量测试 **908 passed**，`uv run ruff check src tests` 与 `git diff --check` 全绿。

---

### FIX-041: 视觉模型 60s 硬超时截断流式输出与结构化输出偶发 `ValidationError` 无纠偏
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-13
* **影响位置**：`src/xclaw/config.py`、`src/xclaw/llm/vision.py`、`src/xclaw/llm/router.py`、`.env.example`
* **现象与复现**：
  * 复盘线上 1,221 条模型 Trace 时发现两类可复现的可靠性缺口：
    1. `Qwen/Qwen3-VL-30B-A3B-Instruct` 历史错误率达 `23.5%`（`4/17`），其中 `#470`（`60,001.6ms`，已流式吐出 `797` tokens）与 `#472`（`60,001.8ms`，已吐出 `915` tokens）均精准撞上 60 秒总超时被掐断，且 `llm.vision` 失败 Trace 元数据缺少 `error_type`。
    2. `ModelRouter.complete_structured()` 在思考模型上偶发 `status=invalid_output`（`ValidationError`，`#435`、`#1076`）：一旦模型在 JSON 前后附加说明文字或返回轻微 Schema 偏差，即直接抛出失败。
* **根因分析**：
  * `Settings.vision_timeout_seconds` 默认仅 `60.0s`，虽然首字等待（TTFT）在 `25s` 内正常返回，但长图/OCR 流式输出 800–1,000 tokens 时总耗时易超过 `60s` 被 `deadline.reschedule(attempt_started + timeout)` 强行中止。
  * `ModelRouter.complete_structured()` 原先仅对整段 `_JSON_FENCE.fullmatch()` 做剥离，既不支持从带前后文本的回复中提取合法 JSON，也未对 `ValidationError` 提供有界纠偏重试。
* **修复方案**：
  1. 将 `Settings.vision_timeout_seconds` 默认值由 `60.0` 提升至 `120.0`（保留 `25.0s` 首字超时护栏），并在 `vision.py` 异常路径将 `error_type` 写入 `llm.vision` Trace 元数据（取消态保持 `interrupted` + `error_type=None`）。
  2. 在 `router.py` 新增 `_validate_structured_json()`：先尝试原始/整段代码围栏校验，失败时零额外调用回退提取正文内的代码围栏块或前 8 个候选 `{...}` 平衡 JSON 对象；仍校验失败时按 `XCLAW_LLM_STRUCTURED_MAX_RETRIES`（默认 `1`，上限 `3`）执行有界纠偏重试，将精简 `ValidationError` 摘要回传模型并标记 `structured_repair: true`，HTTP/传输/取消异常仍直接上抛。
* **修复结果**：新增 11 项回归测试，全量测试 **1,025 passed**，`uv run ruff check src tests` 与 `git diff --check` 全绿。

---

### FIX-042: 实时对话小样本 p95 单点离群误报、多通道共享进程 RSS 读数歧义与看板自愈/CI 门禁补齐
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-15
* **影响位置**：`src/xclaw/observability/queries.py`、`src/xclaw/observability/diagnostics.py`、`src/xclaw/observability/runtime.py`、`src/xclaw/observability/alerts.py`、`src/xclaw/observability/actions.py`、`src/xclaw/observability/index.html`、`src/xclaw/config.py`、`.github/workflows/ci.yml`、`.github/scripts/check-dashboard-frontend.py`、`deploy/scripts/offsite-sync-trigger.sh`
* **现象与复现**：
  * 线上看板实时健康度长期停留在 `92 / 100`（`warning`）：近 24 小时仅 9 次实时对话调用，其中 8 次为 `1.1–7.7 s`，仅 1 次 3,090 tokens 长回复耗时 `175.36 s`，但最近秩公式 `ceil(0.95 * 9) = 9` 退化为取最大值（p100），触发 `llm_chat_latency`（阈值 `45 s`）误报。
  * 单进程 `serve-all` 托管三机器人时，三个机器人卡片各自显示 `238 MiB`，易误解为三倍独立内存占用。
  * 看板白名单自愈动作缺少「一键异地加密同步」与「发送 PushPlus 测试通知」，且 CI 尚未覆盖 `index.html` 的 `node --check` 语法与零 `innerHTML`/外链/NUL 字节门禁。
* **根因分析**：
  * `diagnostics.py` 直接以最近秩 `interactive_p95_latency_ms_24h > 45s` 判定，在 `n < 20` 时没有最小样本与单点离群保护（而在 `n >= 20` 时 p95 天然允许 1 次离群值）。
  * `read_bot_runtimes()` 仅透出单通道 `pid`/`hostname`/`rss_mb`，未按 `(hostname, pid)` 聚合识别共享进程。
  * 看板容器内刻意不含 `git`/`ssh` 与部署私钥，需通过零特权 `data/runtime/` 触发文件与宿主机 `systemd .path` 桥接完成异地加密同步。
* **修复方案**：
  1. `queries.py` 增补 `interactive_p50_latency_ms_24h` 与 `interactive_second_max_latency_ms_24h`；`diagnostics.py` 对 `llm_chat_latency` 采用连续小样本护栏（`< 2` 样本跳过、`2–19` 样本按次慢调用判定并在单点离群豁免时标记 `outlier_exempted=True`、`>= 20` 样本按原始 p95 判定），并在抽屉透出原始 p95、p50、次慢调用与说明。
  2. `runtime.py` 按在线通道 `(hostname, pid)` 识别 `shared_process` 与 `shared_process_channels`（避免多容器各自 PID 1 误判），前端机器人卡片标注「共享进程」徽标与 `共享进程 · xxx MiB`，对比表与诊断抽屉同步标明进程模式。
  3. `actions.py` 新增 `sync_offsite_backup`（支持 `script` 直调与 Docker 零特权 `trigger` 宿主机 `systemd .path` 桥接，严格 `O_NOFOLLOW` + `nlink == 1` + `flock`）与 `send_test_alert`（复用 `PushPlusNotifier` 发送脱敏测试消息），并在问题检测视图新增「白名单自愈与运维操作」面板。
  4. 新增 `.github/scripts/check-dashboard-frontend.py` 并接入 CI 与 pytest，强制检验内联脚本 `node --check`、零 `innerHTML`/危险 API、零外链、零内联 `on*=` 与零 NUL 字节。
* **修复结果**：全量测试 **1,255 passed**，`ruff check`、前端安全门禁、三轨离线评测与 `git diff --check` 全绿；线上部署后看板健康度恢复 `100 / 100`（`healthy`）。

---

### FIX-043: 看板安全纵深加固、实时机器人控制/白名单/限额闭环与全站路由滚动记忆修复
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-16
* **影响位置**：`src/xclaw/observability/app.py`、`src/xclaw/observability/controls.py`、`src/xclaw/observability/queries.py`、`src/xclaw/observability/actions.py`、`src/xclaw/observability/index.html`、`src/xclaw/channels/core.py`、`src/xclaw/channels/feishu.py`、`src/xclaw/channels/qq.py`、`src/xclaw/channels/onebot.py`、`src/xclaw/tools/media.py`、`src/xclaw/storage/backup.py`、`src/xclaw/cli.py`
* **现象与复现**：
  * 安全审计检出 4 项收敛点：看板 `GET /api/*` 仍接受 `?token=` URL 传参；看板 CSP 依赖 `script-src 'unsafe-inline'`；`decrypt-backup` 未提供 `--manifest` 摘要自动校验；飞书附件下载前未利用事件元数据 `file_size` 提前拦截超大文件。
  * 看板缺少动态控制三机器人通道（暂停/恢复、OneBot 模式切换）与在线维护白名单/对话频控/生图配额的界面与零重启生效链路。
  * 看板一级视图与二级详情页（`runs/:id`、`documents/:id`）共享 `window` 滚动条且未按路由隔离记忆，导致从二级页返回一级页丢失原位置、进入不同二级页错误滑到上一个二级页位置，且知识库返回时重置分页/搜索条件。
* **修复方案**：
  1. `app.py` 启动解析内联 `<script>` 自动计算 SHA-256 写入 `script-src 'sha256-...'` 替换 `'unsafe-inline'`；统一拒绝全部 `/api/*` 携带 `?token=` 查询参数；`backup.py` / `cli.py` 增补 `decrypt-backup --manifest` 密文与明文双 SHA-256 校验；`feishu.py` 下载前按 `file_size` 预检拦截。
  2. 新增 `controls.py`（SQLite `app_settings` 键 `dashboard_bot_controls`）及 `GET/PUT /api/bot-controls`、`POST /api/bot-controls/channels/{channel}`（严格 Bearer + `dashboard_enable_actions` 门禁 + 脱敏审计），在 `AssistantService` / `OneBotService` / `register_media_tools` 实现暂停、白名单、OneBot 模式切换、媒体管理员门禁与每小时对话/24h 生图/单轮媒体配额零重启生效。
  3. `index.html` 在监控总览页与机器人页新增通道控制部件与白名单/配额表单（脏表单免轮询覆盖）；引入 `routeScroll` / `drawerScroll` / `documentsState`，实现一级页、各独立二级页与诊断抽屉的精准位置保存/恢复及新二级页自动归零。
* **修复结果**：全量测试 **1,332 passed**，前端门禁、真实 SHA-256 CSP 无头 Chrome 41/41 实测、`ruff`、离线三轨评测与敏感扫描全绿。

---

### FIX-044: Scheduled Jobs 日程归属与详情查询、移动端 Tailscale 慢速全链路加速与 Android 内嵌 `tsnet` 客户端
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-16
* **影响位置**：`src/xclaw/storage/db.py`、`src/xclaw/channels/core.py`、`src/xclaw/tools/watchlist.py`、`src/xclaw/pipeline/watchlist.py`、`src/xclaw/observability/queries.py`、`src/xclaw/observability/app.py`、`src/xclaw/observability/actions.py`、`src/xclaw/observability/index.html`、`mobile/android/**`、`.github/workflows/android-apk.yml`、`docs/deploy.md`、`docs/benchmark.md`、`deploy/README.md`
* **现象与复现**：
  * `watch_jobs` 仅有脱敏 `chat_id_masked`，缺少明确通道/会话类型/自定义归属标签展示、筛选能力与单任务详情/关联链路查询及启停管理。
  * 手机通过 Tailscale 访问看板缓慢：实测手机端在运营商对称 NAT 且 ECS 安全组未放行 `UDP 41641` 时回退至海外 `DERP(lax)` 中继（330ms–2,316ms RTT），叠加看板未开 GZip（首页 `188 KB`、`/api/snapshot` `27.8 KB`）、静态壳强制 `no-store` 无 `ETag`/`304` 及首屏双请求，导致移动端打开与切页迟缓。
  * 看板在 390px 手机屏（尤其是 Android WebView）上顶栏折成 3–4 行霸屏、缺少底部导航且与原生顶栏控件重复；初版 Android `tsbridge` 固定在 `tailscale.com v1.86.5`（Go 1.24），Tailscale 后台提示版本过旧。
* **修复方案**：
  1. **Scheduled Jobs 归属与详情**：`watch_jobs` 幂等迁移新增 `created_by`/`owner_label`；`WatchScheduler._summarize()` 注入 `watch-{job_id}-*` Run ID；升级 `GET /api/jobs`（归属字段 + 渠道/类型/状态筛选）、新增 `GET /api/jobs/{job_id}`（完整详情、会话上下文与关联链路，全字段脱敏掩码）与 `PATCH /api/jobs/{job_id}`（严格写鉴权 + 审计日志 + 逾期恢复重算下次运行时间）；前端新增任务概览、持久化筛选与二级详情页（接入路由滚动记忆）。
  2. **HTTP 传输与前端提速**：`app.py` 为 `GET /` 启用启动期预压缩 GZip（`188 KB → 49 KB`，-74%）+ `ETag`/`304`（`private, no-cache`，`/api/*` 仍严格 `no-store`），全量 `/api/*` 挂载 GZip（`/api/snapshot` `27.8 KB → 6.5 KB`，-77%）并内联 `bot_controls` 合并首屏单请求；前端新增纯内存 SWR 视图缓存与窄屏/高延迟自适应轮询退避。
  3. **移动端与 App 内嵌界面重构**：手机端（`<= 640px`）改为 52px 单行极简顶栏 + 可折叠工具面板 + 毛玻璃底部 5 Tab 导航 + 2 列紧凑网格；识别 `X-Xclaw-Proxy-Auth: 1` 自动收起冗余 Token 输入框与重复刷新按钮，暴露 `window.__xclawBack()` 响应 Android 逐级返回。
  4. **Android 原生壳（内嵌 Go `tsnet v1.106.6`）与中文文档同步**：新增 `mobile/android/`（`Go 1.27.5` + `tailscale.com v1.106.6` 用户态节点免系统 VPN、一次性票据回环代理、Android Keystore 托管 Token、生物识别锁、GitHub Actions 自动构建 16 KiB 页对齐 ARM64 APK），并将 `deploy/README.md`、`docs/deploy.md`、`docs/benchmark.md` 全部中文化。
* **修复结果**：Python 全量测试 **1,360 passed**、Go 竞态单测 8/8 通过、Kotlin 单测通过、`check-dashboard-frontend.py` / `ruff` / 三轨离线评测（Track C 34/34）与 GitHub Actions `CI` & `Android APK` 双工作流全绿；ECS 生产看板健康分 `100 / 100`，三机器人全部 `online`。

---

### FIX-045: Android 端 NapCat 远程登录引导修复、固定签名自更新、启动动效与趋势图全量滑动查看
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-16
* **影响位置**：`mobile/android/tsbridge/bridge.go`、`mobile/android/tsbridge/proxy.go`、`mobile/android/tsbridge/bridge_test.go`、`mobile/android/app/src/main/java/io/xclaw/mobile/NapCatActivity.kt`、`MainActivity.kt`、`SessionLoaderView.kt`、`SessionLoadingCard.kt`、`AppUpdater.kt`、`ConfigValidator.kt`、`SettingsActivity.kt`、`mobile/android/app/src/main/res/raw/napcat_mobile.js`、`.github/workflows/android-apk.yml`、`src/xclaw/observability/index.html`
* **现象与复现**：
  * **真机「测试 NapCat 联通但无法打开 NapCat」**：设置页「测试 NapCat」直接走 Go `tsnet` 客户端返回 `HTTP 200`，但进入 `NapCatActivity` 立即展示错误页「无法打开 NapCat」。
  * **粘贴带 `/webui` 后缀地址时静态资源错位**：用户按 NapCat 日志粘贴 `https://<host>:6099/webui` 时，探活命中 `/webui/webui/` 仍返回 `HTTP 200`（Express SPA 兜底），而实际加载 `/webui/assets/*` 与 `/api/*` 会错误拼出 `/webui/webui/*`。
  * **历史日志卡片窄屏越界与冷启动体验单调**：NapCat 历史日志头部行未换行导致 390px 屏幕横向溢出；App 启动与 NapCat 建立会话期间仅展示纯文字卡片；看板硬件采样趋势图此前仅能点击/悬停稀疏分桶中心点，手机端无法手指连续滑动查看全量采样点。
  * **CI 调试签名不统一导致无法覆盖升级**：此前每次发版缺少固定正式签名与 App 内自更新闭环，覆盖安装需卸载重装。
* **根因分析**：
  * `NapCatActivity.showWebView()` 先调用 `WebView.loadDataWithBaseURL(origin + "/__xclaw_app/napcat-storage", ...)` 清理旧目标 `localStorage`，再发起会话引导。在真机 Android Chromium WebView 中，`loadDataWithBaseURL` 会以 `data:` / 不透明源处理，既可能让 `onPageStarted` 收到非 `http://127.0.0.1` URL 被白名单拦截，也会让 `localStorage` 访问抛出 `SecurityError`（`evaluateJavascript` 返回 `"null"`），在发起真实 `bootstrap` 前即触发 `showLoadError()`。
* **修复方案**：
  1. **真实 HTTP 同源会话引导 + `/webui` 自动规整**：移除 `NapCatActivity` 中的 `loadDataWithBaseURL` 与 `prepareStorage()`，改为直连 Go 本地代理 `/__xclaw_app/bootstrap?ticket=...`；Go 端为每个 `proxySession` 生成独立于 Cookie 密钥的随机 `storageID` 与按响应随机 CSP nonce，在真实 `http://127.0.0.1:<port>` 同源文档内完成 `localStorage`/`sessionStorage` 隔离后 `location.replace('/')`；`parseNapCatTargetURL` 与 `ConfigValidator.normalizeNapCatUrl` 自动剥离尾随 `/webui` 段；错误页补充脱敏阶段/HTTP/网络错误码。
  2. **NapCat 移动端适配 + 固定签名与 App 内自更新**：`napcat_mobile.js` 修复历史日志头部横向溢出、支持白边高清二维码导出相册与一键填 Token；GitHub Actions 接入仓库外永久 25 年正式签名 Secrets 自动发布 `android-latest` Release 与 `update-manifest.json`；`AppUpdater` 实现 HTTPS 下载 + SHA-256 / 包名 / `versionCode` / 签名证书四重校验后原地覆盖安装。
  3. **原生加载动画与趋势图全量采样滑动**：新增零依赖 Canvas + `ValueAnimator` 动效视图 `SessionLoaderView` 与 `SessionLoadingCard`（覆盖应用启动/私网连接/看板会话与 NapCat 会话，含三阶段进度与 220ms 淡出）；看板 `index.html` 在保留平滑分桶视觉曲线的同时保留完整原始 `samples` 数组，新增 `touch-action: pan-y` + 方向判别 + 二分查找全量采样滑动查看与标题栏实时读数。
* **修复结果**：关联提交 `e48c883`、`be18233`、`1c57cb8`；Go `tsbridge` 13 项全通过、Android 单元测试 15 项全通过 + Gradle 调试构建通过、Python 可观测测试 70 项全通过、无头 Chrome 128 点滑动与 390px 布局校验通过；GitHub Actions 自动发布固定签名正式版 **`v0.1.6`（`build 106`）**，ECS 看板热更新生效。

---

### FIX-046: Android 免 VPN 多源自动更新、左侧栏 QQ 登录迁移与原生 NapCat 登录/日志界面
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-17
* **影响位置**：`src/xclaw/config.py`、`src/xclaw/observability/updates.py`、`src/xclaw/observability/app.py`、`src/xclaw/observability/index.html`、`.env.example`、`tests/test_app_updates.py`、`mobile/android/tsbridge/update.go`、`mobile/android/tsbridge/napcat_api.go`、`mobile/android/tsbridge/bridge.go`、`mobile/android/tsbridge/bridge_test.go`、`mobile/android/app/build.gradle.kts`、`mobile/android/app/src/main/AndroidManifest.xml`、`mobile/android/app/src/main/java/io/xclaw/mobile/AppUpdater.kt`、`BridgeManager.kt`、`MainActivity.kt`、`SettingsActivity.kt`、`XclawApplication.kt`、`NapCatApiClient.kt`、`NapCatActivity.kt`、`NapCatLogPanel.kt`、`NapCatQrRenderer.kt`、`NapCatQrExport.kt`、`NapCatWebViewActivity.kt`、`mobile/android/app/src/main/res/layout/activity_main.xml`、`activity_napcat.xml`、`activity_napcat_webview.xml`、`activity_settings.xml`、`mobile/android/app/src/main/res/values/napcat.xml`、`mobile/android/app/src/tsnet/java/io/xclaw/mobile/NativeBridge.kt`、`mobile/android/app/src/noTsnet/java/io/xclaw/mobile/NativeBridge.kt`
* **现象与复现**：
  * **国内无 VPN 无法检查/下载应用更新**：此前 `AppUpdater` 仅直连 `github.com` Releases，无 VPN 环境下国内网络超时或阻断，必须手填第三方镜像前缀。
  * **Android 顶栏「QQ 登录」按钮占空间**：原「QQ 登录」按钮常驻 `MainActivity` 原生顶栏，压缩顶栏留白；且原版 NapCat WebUI 静态资源达 `4.8 MB`，手机端经 Tailscale 中继加载慢、依赖近 500 行 DOM/CSS 注入补丁。
* **根因分析**：
  * 更新通道缺少对已有 Tailscale 私网看板中继与国内加速镜像的自动多源回退，客户端未复用 `tsnet` 私网直连拉取服务端缓存的已校验安装包。
  * NapCat WebUI 底层已提供完整的 JSON REST + SSE 接口（`/api/auth/login`、`/api/QQLogin/*`、`/api/Log/*`），无需在日常扫码/快捷登录/日志查看场景加载整套桌面 React + xterm.js 前端。
* **修复方案**：
  1. **免 VPN 三级自动更新闭环**：看板后端新增 `AndroidUpdateRelay`（`GET /api/app-update/manifest` 与 `GET /api/app-update/apk`，沿用 Bearer 鉴权、排除 `_api_gzip` 保留 `Content-Length`、防 SSRF/DNS 重绑定、原子缓存并支持 `data/app_updates/local-manifest.json` 离线覆盖）；Go `tsbridge` 新增 `FetchDashboardUpdateManifest` 与 `DownloadDashboardUpdateAPK`；Android `AppUpdater` 在更新源留空时默认依次回退「私网看板中继 → 内置国内加速镜像 → GitHub 直连」，下载镜像异常或 SHA-256 不符自动切换下一源，始终执行 SHA-256 / 精确大小 / 包名+`versionCode` / 签名证书 4 重校验。
  2. **左侧栏「QQ 登录」入口迁移**：从 `activity_main.xml` 顶栏移除 `napcat_button`，在看板 `index.html` 左侧导航栏新增默认隐藏分组 `客户端 → QQ 登录`（桌面浏览器零显示），由 `MainActivity` 通过同源 `WebViewCompat.addWebMessageListener("xclawApp")` 双向桥接显隐与打开事件，并在设置页连接诊断卡保留备用入口。
  3. **Android 原生 NapCat 界面 + 原版 WebUI 兜底**：Go `tsbridge` 新增 `NapCatAPIRequest`（严格限定 `/api/*` 与 4 MiB 上限）与 `StartNapCatLogStream`/`StopNapCatLogStream`（SSE 实时日志流）；Kotlin 实现 `NapCatApiClient`（`SHA-256(token + ".napcat")` 自动鉴权、2FA、凭证过期自动重登一次、错误脱敏）、`NapCatQrRenderer`（ZXing 原生 `640×640` 白边高清二维码并复用相册导出）、原生 Material 3 浅色 `NapCatActivity`（状态卡片、自动登录管理、扫码+2.5s 智能轮询、快捷登录、实时/历史日志切换与 ANSI 清洗），原 WebView 页面无损迁至 `NapCatWebViewActivity` 作为右上角「原版 WebUI」逃生舱。
* **修复结果**：Python 全量 `pytest` **1,399 passed**、`ruff check` / `check-dashboard-frontend.py` / `git diff --check` 全绿；Go `tsbridge` 竞态单测全绿；Android `tsnet` 与 `noTsnet` 双源集 `testDebugUnitTest` 各 **33 passed**；固定签名 Release APK 经 GitHub Actions 自动构建发布至 `android-latest` 并核验签名证书与版本号递增。

---

### FIX-047: 看板健康总览升级、问题检测右溢出修复、原生 NapCat 功能扩展与群内单用户权限控制
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-17
* **影响位置**：`src/xclaw/observability/index.html`、`src/xclaw/observability/controls.py`、`src/xclaw/observability/app.py`、`src/xclaw/observability/queries.py`、`src/xclaw/observability/actions.py`、`src/xclaw/channels/core.py`、`tests/test_bot_controls.py`、`tests/test_channel_core.py`、`tests/test_dashboard_actions.py`、`mobile/android/app/src/main/java/io/xclaw/mobile/NapCatActivity.kt`、`NapCatApiClient.kt`、`NapCatLogPanel.kt`、`NapCatClipboard.kt`、`NapCatLogFilter.kt`、`mobile/android/app/src/main/res/layout/activity_napcat.xml`、`mobile/android/app/src/main/res/values/napcat.xml`、`mobile/android/app/src/test/java/io/xclaw/mobile/NapCatApiClientTest.kt`
* **现象与复现**：
  * **监控中心「健康总览」信息单薄且「问题检测」页整页向右突出**：健康总览卡片仅显示单一健康分与简短摘要，缺少维度拆解与快速下钻；移动端 390px 视口下 `#view` 与 `.stack` 网格容器缺少 `grid-template-columns: minmax(0, 1fr)` 且子项缺少 `min-width: 0`，导致问题检测页 4 列表格撑爆整个视图产生横向溢出。
  * **Android 原生 NapCatQQ 页面仅覆盖登录与基础日志**：缺少 NapCat/QQ 版本信息、在线好友/群聊检索与一键复制、安全重启、OneBot 11 网络通道管理、NapCat Bypass/日志参数调整以及日志筛选/搜索/暂停/防泄露复制等常用运维能力。
  * **缺少群内单用户精细化权限控制**：此前机器人控制仅支持全局开关与群/私聊白名单，无法针对特定群内的单个成员单独屏蔽或独立覆盖生图、联网工具、定时提醒与对话/生图配额。
* **根因分析**：
  * CSS Grid 默认 `minmax(auto, 1fr)` 会按内部最宽表格列撑开容器宽度；需要显式约束 `minmax(0, 1fr)` 与 `min-width: 0; max-width: 100%` 将横向滚动限制在 `.table-wrap` 内部。
  * `BotControlsPolicy` 与通道调度层 `core.py` 尚无按 `(channel, group_id, user_id)` 维度的规则存储与实时鉴权/限流分桶。
* **修复方案**：
  1. **看板健康总览升级 & 问题检测右溢出修复**：在 `index.html` 为 `#view` / `.stack` 补充 `minmax(0, 1fr)` 与 `min-width: 0; max-width: 100%` 彻底消除 390px 横向溢出；升级健康总览卡片，增加语义色环评分、通过率分段进度条、4 项健康统计卡、检查时间与可点击的按维度拆解进度行（点击直接跳转「问题检测」并按对应分类筛选）。
  2. **原生 NapCatQQ 4 组功能扩展**：在 `NapCatApiClient` / `NapCatActivity` / `NapCatLogPanel` / `NapCatLogFilter` / `NapCatClipboard` 中基于实测 NapCat REST 接口实现：NapCat/QQ 版本展示、在线好友/群聊计数与可搜索一键复制弹窗、二次确认重启 NapCat、OneBot 11 通道列表与实时启用开关（严格隐藏 Token、脱敏错误与 `toString()`）、NapCat 6 项 Bypass 状态及日志级别/文件日志编辑器、以及日志级别筛选/关键字搜索/暂停恢复/`IS_SENSITIVE` 剪贴板复制。
  3. **群内单用户权限单独控制**：在 `controls.py` 新增 `GroupUserRule` 与 `group_user_rules`（上限 200 条）；`core.py` 在群消息入口实时执行单用户屏蔽、三态权限覆盖（`allow_media` / `allow_web_tools` / `allow_watchlist`）及按 `(群, 用户)` 隔离的小时对话限流与每日生图限额（管理员豁免）；`app.py` / `queries.py` / `actions.py` 提供 `PUT /api/bot-controls/group-users`、`DELETE /api/bot-controls/group-users/{channel}/{group_id}/{user_id}`、`known_group_members` 活跃成员快填数据与脱敏计数审计；`index.html` 在「三机器人」页新增「群内成员单独权限控制」面板，并确保全局表单保存时从最新 `controlsState` 保留成员规则。
* **修复结果**：Python 全量 `pytest` **1,430 passed**、`ruff check` / `check-dashboard-frontend.py` / `git diff --check` 全绿；Android `tsnet` 与 `noTsnet` 双源集 `testDebugUnitTest` 各 **40 passed**；390px 真机视口实测健康总览、问题检测与群成员权限控制页均零溢出且接口联调通过。

---

### FIX-048: 看板同步安卓端 NapCatQQ 管理能力与免 VPN 客户端更新下载
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-17
* **影响位置**：`src/xclaw/config.py`、`.env.example`、`src/xclaw/observability/napcat.py`、`src/xclaw/observability/qr.py`、`src/xclaw/observability/app.py`、`src/xclaw/observability/index.html`、`tests/test_napcat_dashboard.py`、`tests/test_monitoring.py`
* **现象与复现**：
  * 安卓端 `v0.1.7` / `v0.1.8` 新增的 NapCatQQ 原生管理功能（扫码/快捷/自动登录、版本信息、好友群聊检索、重启、OneBot 11 通道开关、Bypass 与日志参数、实时/历史日志）仅能在手机 App 内使用，桌面浏览器看板无对应入口；看板也无法直接下载最新安卓安装包。
* **根因分析**：
  * 看板后端此前未接入 NapCat WebUI REST 接口，前端也缺少对应视图；严格 CSP 下无法加载外部二维码库或图片。
* **修复方案**：
  1. **后端 NapCat 代理**：新增 `NapCatClient`（懒加载 `httpx.AsyncClient`、`SHA-256(token + ".napcat")` 鉴权、2FA、服务端 Token 自动登录与 401 单次重登、凭证仅驻留内存、错误与日志统一脱敏、OB11 Token 以 `***` 掩码且仅暴露 `has_token`、日志 ID 防路径穿越与 ANSI 清洗）；上游地址仅取自 `XCLAW_DASHBOARD_NAPCAT_URL` 或由内网 `XCLAW_ONEBOT_WS_URL` 主机推导 `:6099`，请求方无法指定上游。
  2. **纯标准库二维码**：`qr.py` 实现 QR 版本 1–10 / 字节模式 / M 级纠错 / 8 掩码评分并输出 `data:image/png;base64` PNG，兼容 `img-src 'self' data:` 严格 CSP，零新增依赖。
  3. **API 路由**：新增 `/api/napcat/{overview,auth,logout,contacts,qr/refresh,quick-login,auto-login,restart,ob11/toggle,config,logs/list,logs/content,logs/stream}`，写操作统一走 `authorize_write` 并记录脱敏审计；SSE 日志流与 APK 下载均排除 Gzip 以保证即时推送。
  4. **看板 NapCatQQ 视图**：侧栏「工作区与运维 → NapCatQQ」新增完整管理页（账号状态、可搜索好友/群聊抽屉、扫码二维码 3s 智能轮询、快捷与自动登录、OB11 开关、Bypass/日志配置防覆盖、日志级别筛选/搜索/暂停/复制），并附「Android 客户端免 VPN 更新与下载」卡片（Bearer 鉴权下载 `/api/app-update/apk`）；离开视图即中止 SSE 与轮询；保留安卓 App 内原生 QQ 登录桥接。
* **修复结果**：Python 全量 `pytest` **1,487 passed**（新增 NapCat/二维码测试 57 项）、`ruff check` / `check-dashboard-frontend.py` / `git diff --check` 全绿；桌面端实测零控制台错误、零横向溢出。

---

### FIX-049: QQ 小号管理员私聊管理群规则与群任务、看板二级分类权限工作台及安卓端直达联动
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-20
* **影响位置**：`src/xclaw/observability/controls.py`、`src/xclaw/observability/app.py`、`src/xclaw/observability/actions.py`、`src/xclaw/observability/queries.py`、`src/xclaw/observability/index.html`、`src/xclaw/channels/core.py`、`src/xclaw/channels/onebot.py`、`tests/test_bot_controls.py`、`tests/test_channel_core.py`、`tests/test_dashboard_actions.py`、`tests/test_onebot.py`、`mobile/android/app/build.gradle.kts`、`mobile/android/app/src/main/java/io/xclaw/mobile/PermissionJumpTarget.kt`、`NapCatActivity.kt`、`MainActivity.kt`、`NapCatWebViewActivity.kt`、`SettingsActivity.kt`、`mobile/android/app/src/test/java/io/xclaw/mobile/PermissionJumpTargetTest.kt`
* **现象与复现**：
  * QQ 小号管理员无法在私聊机器人的场景下远程配置指定群的成员权限规则、群白名单或群定时提醒/主题关注任务。
  * 看板权限面板原先仅支持群成员单级平铺下拉选择，缺少按「群 / 个人 → QQ 号」二级分类、输入 QQ 号实时快捷搜索、个人私聊单用户权限及跨群规则聚合视图；安卓端原生 NapCat 好友/群聊弹窗仅支持复制号码，无法一键跳转看板配置对应权限。
* **根因分析**：
  * `OneBotService` 此前未在管理员私聊上下文注册群规则/群任务管理命令与 AI 工具，且 `casual` 模式下 `_watch_chat_enabled` 一律屏蔽 OneBot 定时任务执行。
  * `BotControlsPolicy` 缺少 `PrivateUserRule` 与面向目录检索的 `known_groups` / `known_private_users` 聚合输出。
* **修复方案**：
  1. **QQ 小号管理员私聊管群与个人规则**：`controls.py` / `core.py` 新增 `PrivateUserRule` 与 `find_user_rule`（群聊优先匹配群规则，私聊匹配个人规则，管理员豁免）；`app.py` / `actions.py` 新增 `PUT/DELETE /api/bot-controls/private-users` 与脱敏计数审计；`queries.py` 输出 `known_groups`、`known_private_users` 并将 `known_group_members` 扩容至 300 条。`onebot.py` 新增管理员私聊专用命令 `/grouprule`（`/grule`）、`/groupjob`（`/gjob`）以及 4 个 AI 工具（`list_onebot_groups`、`list_onebot_group_members`、`manage_onebot_group_rules`、`manage_onebot_group_jobs`），在 `casual` 与 `full` 模式均可用，同时允许 `onebot:group:*` 群任务在 `casual` 模式下按时触发。
  2. **看板二级分类权限工作台**：`index.html` 升级「成员与个人权限控制」面板，提供 5 项概览统计（390px 移动端紧凑 3 列网格）、渠道筛选、二级分类切换（**按群：`群 → QQ 号`** 与 **按个人：`个人 → QQ 号`**）、实时 QQ 号快捷搜索与未入库新 QQ 号一键联想、跨群规则聚合总览、全局表单并发防覆盖（保留最新 `group_user_rules` 与 `private_user_rules`）及 `window.__xclawOpenPermissionRule` 安全定位钩子。
  3. **安卓端直达联动**：新增 `PermissionJumpTarget` 严格校验与安全 JS 载荷序列化；`NapCatActivity` 好友/群聊弹窗新增「去看板配置权限」操作；`MainActivity`（含经由 `SettingsActivity` 打开路径）通过 `ActivityResult` 回跳并派发至看板 WebView 自动定位对应二级分类与群号/QQ 号。
* **修复结果**：Python 全量 `pytest` **1,514 passed**、`ruff check` / `check-dashboard-frontend.py` / `git diff --check` 全绿；Android 单测 **47/47 passed**（含新增 7 项 `PermissionJumpTargetTest`）；桌面端与 390px 双屏移动端实测零控制台错误、零横向溢出。

---

### FIX-050: 客户端更新推送与看板新增结构化中文更新日志
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-20
* **影响位置**：`mobile/android/CHANGELOG.md`、`.github/scripts/android-release-notes.py`、`.github/workflows/android-apk.yml`、`tests/test_android_release_notes.py`、`mobile/android/app/src/main/java/io/xclaw/mobile/UpdateNotesFormatter.kt`、`MainActivity.kt`、`SettingsActivity.kt`、`mobile/android/app/src/main/res/layout/activity_main.xml`、`activity_settings.xml`、`dialog_update_changelog.xml`、`mobile/android/app/src/test/java/io/xclaw/mobile/UpdateNotesFormatterTest.kt`、`src/xclaw/observability/index.html`
* **现象与复现**：
  * 此前 Android 发布流水线仅将单行英文 commit 标题写入 `update-manifest.json` 的 `notes` 字段与 GitHub Release 正文；客户端启动更新横幅仅显示「发现新版本 vX.Y.Z」，未展示变更摘要或更新日志弹窗；设置页与看板也仅按纯文本平铺展示更新说明。
* **根因分析**：
  * 缺少按版本号维护的客户端更新日志文件与自动提取脚本；Android 启动横幅、设置页更新卡片及看板客户端下载卡片未针对多条项目符号更新日志做结构化解析与展示。
* **修复方案**：
  1. **日志源与 CI 流水线**：新增 `mobile/android/CHANGELOG.md`（覆盖 `v0.1.5`–`v0.1.10`）与标准库提取脚本 `.github/scripts/android-release-notes.py`（优先提取对应版本章节，未登记时自动按上一版本 tag 区间提交记录生成分条回退日志），在 `.github/workflows/android-apk.yml` 中同步写入 `update-manifest.json` 与 GitHub Release `### 更新日志` 正文。
  2. **安卓原生更新推送 UI**：新增 `UpdateNotesFormatter` 统一解析列表项与摘要；升级 `MainActivity` 启动更新提示条展示首条日志预览，点击弹出 Material 3「发现新版本 · 更新日志」弹窗（支持滚动查看后再决定「立即更新」）；升级 `SettingsActivity`「应用更新」卡片增加独立柔和底色更新日志展示区。
  3. **看板客户端更新卡片**：在 `index.html` 的「Android 客户端免 VPN 更新与下载」卡片新增结构化 `<ul><li>` 更新日志列表与版本徽标（纯 `textContent` 构建，兼容严格 CSP）。
* **修复结果**：Python 全量 `pytest` **1,532 passed**、`ruff check` / `check-dashboard-frontend.py` / `git diff --check` 全绿；Android 单测 **55/55 passed**（含 8 项 `UpdateNotesFormatterTest` 及 360dp/390dp 布局无截断检查）；双端 390px 预览零报错、零横向溢出。

---

### FIX-051: 服务端轻量飞书传输、看板懒加载及安卓端内存占用优化
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-20
* **影响位置**：`src/xclaw/channels/feishu_lite.py`、`feishu.py`、`runner.py`、`src/xclaw/channels/__init__.py`、`src/xclaw/cli.py`、`config.py`、`src/xclaw/observability/app.py`、`actions.py`、`hardware.py`、`updates.py`、`src/xclaw/storage/db.py`、`__init__.py`、`backup.py`、`src/xclaw/pipeline/errors.py`、`heartbeat.py`、`watchlist.py`、`src/xclaw/evals/common.py`、`docker-compose.yml`、`deploy/docker-compose.napcat.yml`、`.env.example`、`tests/test_feishu_lite.py`、`tests/test_android_release_notes.py`、`mobile/android/CHANGELOG.md`、`mobile/android/tsbridge/bridge.go`、`bridge_test.go`、`mobile/android/app/src/main/java/io/xclaw/mobile/{XclawApplication,BridgeManager,MainActivity,NapCatActivity}.kt`、`mobile/android/app/src/{tsnet,noTsnet}/java/io/xclaw/mobile/NativeBridge.kt`
* **现象与复现**：
  * 2 GiB ECS 上 `xclaw-bot-all-1` 常驻 RSS 约 240 MiB、`xclaw-dashboard-1` 约 95 MiB、`xclaw-napcat-1` 约 257 MiB；实测仅 `import lark_oapi` 就加载 11,137 个模块占用约 175 MiB；`xclaw.cli` 与看板启动期急切导入 `openai` / `evals` / `collectors`；容器未配置 `MALLOC_ARENA_MAX` 与 Node V8 堆上限。
  * 安卓端内嵌 Go `tsnet` 使用默认 `GOGC=100` 且未设 `GOMEMLIMIT`，未接入 Android `onTrimMemory` 裁剪空闲连接、二维码 Bitmap 与联系人缓存。
* **根因分析**：
  * `lark_oapi/__init__.py` 顶层 `from .api import *` 急切导入全部企业 API；CLI 与看板顶层模块存在可延迟加载的传递依赖；Go 移动端未配置软内存上限与 OS 内存归还触发器。
* **修复方案**：
  1. **轻量飞书传输层**：新增 `feishu_lite.py`（标准库 `pbbp2` Protobuf 编解码 + `httpx` REST + `websockets` 长连接，默认 `XCLAW_FEISHU_TRANSPORT=lite`，保留 `sdk` 回退），共享 `feishu.py` 事件回调，消除运行时 `lark_oapi` 巨量导入。
  2. **懒加载与容器内存约束**：`cli.py`、`observability/app.py`、`storage/__init__.py` 等改为按需懒加载；`db.py` 设置 `PRAGMA cache_size = -2000`；`docker-compose.yml` 与 `deploy/docker-compose.napcat.yml` 配置 `MALLOC_ARENA_MAX=2` 与 NapCat `NODE_OPTIONS=--max-old-space-size=256`。
  3. **安卓端 & Go 内存治理**：`tsbridge` 默认设置 `GOGC=50`、`GOMEMLIMIT=48 MiB` 并导出 `TrimMemory()`；`XclawApplication`、`MainActivity`、`NapCatActivity` 接入 `onTrimMemory` 释放空闲连接、归还 Go 堆、回收二维码 Bitmap 与后台联系人缓存。
* **修复结果**：本地子进程实测 Bot 启动导入从 217.2 MiB 降至 **67.6 MiB（-69%）**，Dashboard 从 79.0 MiB 降至 **55.9 MiB（-29%）**；Python `pytest` **1,559 passed**，Go 竞态测试与 Android 双源集 **55/55 passed**。

---

### FIX-052: 通用 OneBot 插件机制、看板深色模式与 Android 客户端 P1/P2 全面升级
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-20
* **影响位置**：`src/xclaw/channels/onebot_plugins.py`、`src/xclaw/channels/onebot.py`、`src/xclaw/config.py`、`src/xclaw/observability/index.html`、`.env.example`、`.gitignore`、`tests/test_onebot_plugins.py`、`tests/test_config.py`、`mobile/android/CHANGELOG.md`、`mobile/android/tsbridge/{update,diagnostics,diagnostics_test}.go`、`mobile/android/app/{build.gradle.kts,src/main/AndroidManifest.xml}`、`mobile/android/app/src/{tsnet,noTsnet}/java/io/xclaw/mobile/NativeBridge.kt`、`mobile/android/app/src/main/java/io/xclaw/mobile/{MainActivity,SettingsActivity,NapCatActivity,NapCatAuthenticationController,NapCatContactsDialog,NapCatQrController,NapCatSettingsPanels,NapCatPanelViews,AppLockManager,ServerProfile,SecureConfigStore,BridgeManager,NetworkDnsMonitor,ThemeController,UpdateDownloadNotifier,DiagnosticsAlertEvaluator,DiagnosticsAlertNotifier,DiagnosticsAlertScheduler,DiagnosticsAlertWorker,ActivityChrome,XclawApplication,UpdateNotesFormatter}.kt`、`mobile/android/app/src/main/res/{values,values-night,layout,raw}/`、`mobile/android/app/src/test/java/io/xclaw/mobile/*Test.kt`
* **现象与复现**：
  * 站点自定义扩展此前缺少外部插件机制，需要维护源码补丁与手动变基，维护成本高。
  * 安卓端 `NapCatActivity.kt` 已膨胀至 1,011 行，且缺少切后台自动重锁、`FLAG_SECURE` 主页防护、下拉刷新/切网重连条、更新下载通知栏进度、历史更新日志、WorkManager 原生告警推送、Material 3 深色模式与多服务器配置档；看板端缺少深色主题、原生告警直达视图钩子与搜索候选项按需折叠设计。
* **根因分析**：
  * `OneBotService` 缺少外部本地插件加载器与标准扩展点；看板与安卓端未建立主题同步和视图直达 JS 桥接，且配置存储仅支持单服务器。
* **修复方案**：
  1. **通用 OneBot 插件机制**：新增 `onebot_plugins.py` 与 `XCLAW_ONEBOT_PLUGIN_PATHS`（并忽略 `config/plugins/`），提供存储初始化、提及别名回退、提示词/帮助注入、工具注册、消息拦截 6 项扩展点及异常隔离，且插件消息钩子严格位于权限/屏蔽/限流拦截之后。
  2. **看板深色模式、联动钩子与按需隐藏极简设计**：在 `index.html` 新增 `:root[data-theme="dark"]` 语义色板、首帧防闪烁内联脚本（兼容自动 SHA-256 CSP）、顶栏三态主题切换按钮、`window.__xclawSetTheme` 及白名单校验的 `window.__xclawOpenView`；将三机器人「选择群 / 选择群成员 / 选择 QQ 个人」候选项与新增/编辑规则表单、顶栏 Token 鉴权表单、知识库高级筛选、流水线/链路追踪筛选与 NapCatQQ 联系人/日志搜索统一改造为默认收起、按需展开（支持 `Esc` 与选中后自动收起），大幅保持界面简洁。
  3. **Android P1/P2 与架构重构**：
     - Go `tsbridge` 新增 `FetchDashboardDiagnostics` 并在 `tsnet`/`noTsnet` 双源集同步暴露。
     - `NapCatActivity.kt` 由 1,011 行模块化拆分为 452 行及 5 个高内聚协作组件。
     - 新增生物识别切后台超时重锁（`AppLockManager`）+ `FLAG_SECURE` 开关、WebView 顶置下拉刷新与切网断连一键重连条、下载通知栏进度与历史更新日志弹窗、WorkManager 定期私网诊断告警推送（去重冷却 + 点击直达问题检测/NapCat）、Material 3 深色模式（`values-night` + 联动看板主题）及无缝迁移的多服务器配置档（`ServerProfile` + `tsnet` 状态目录隔离）。
* **修复结果**：
  * Python `ruff check`、`check-dashboard-frontend.py`、`git diff --check` 全绿，`pytest` **`1,587 passed`**（含 28 项新增插件/配置单测与 `test_android_release_notes.py`）。
  * Android 全量 51 个 `.kt` 与 11 个 `.go` 文件通过 AST 语法校验、ViewBinding/资源 ID/局部作用域静态审计及双源集一致性校验；编译与单测由 GitHub Actions `Android APK` 流水线验证。

---

### FIX-053: QQ 群聊与私聊 `/help` 开关、自然语言命令工具及 Android 界面极简重构
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-21
* **影响位置**：`src/xclaw/observability/{controls,actions}.py`、`src/xclaw/observability/index.html`、`src/xclaw/channels/{core,onebot,qq}.py`、`src/xclaw/agent/loop.py`、`tests/test_{bot_controls,channel_core,dashboard_actions,feishu,onebot,qq}.py`、`mobile/android/CHANGELOG.md`、`mobile/android/app/src/main/java/io/xclaw/mobile/{SettingsActivity,SettingsDisclosureState,NapCatActivity,NapCatTab,NapCatLogPanel,SecureConfigStore}.kt`、`mobile/android/app/src/main/res/layout/{activity_settings,activity_napcat}.xml`、`mobile/android/app/src/main/res/raw/changelog_history.md`、`mobile/android/app/src/test/java/io/xclaw/mobile/{SettingsDisclosureStateTest,NapCatPanelsTest,ServerProfileStoreTest}.kt`
* **现象与复现**：
  * QQ 机器人（官方 QQ 与 OneBot）此前缺少按群聊与个人私聊分别控制 `/help` 查看命令的开关；部分常用操作（群改名、清上下文、看帮助、查群成员）依赖用户精确输入固定指令。
  * Android 客户端设置页将 ~20 个输入项与操作平铺在单列滚动页，原生 NapCat 页将登录、配置与日志纵向堆叠，单屏信息过密、操作层次不够清爽。
* **根因分析**：
  * `BotControlsPolicy` 与单用户规则缺少 `qq_group_help_enabled` / `qq_private_help_enabled` 与 `allow_help` 字段；通道层未把常用固定命令抽象为安全 AI 工具供模型自然语言调用；Android 设置页与 NapCat 页未采用分组折叠与分页式信息架构。
* **修复方案**：
  1. **QQ `/help` 群聊与私聊开关**：`controls.py` 新增 `qq_group_help_enabled` / `qq_private_help_enabled` 全局开关及 `GroupUserRule.allow_help` / `PrivateUserRule.allow_help` 三态覆盖（管理员豁免）；`core.py` 拦截禁用的 `/help` 并在禁用时隐藏未知命令中的 `/help` 提示；`onebot.py` 管理员私聊 `/grouprule` 与 `manage_onebot_group_rules` 同步支持 `help` 权限；看板 `index.html` 在全局控制与权限工作台补齐对应开关与徽标。
  2. **自然语言智能判断固定命令**：在保留原有固定命令快捷直达的同时，新增 `set_my_group_nickname`（强制绑定当前发言者）、`clear_conversation_history`（仅限当前会话）、`get_bot_help`（严格遵循 `/help` 开关）等结构化 AI 工具并更新提示词引导，使助手可根据自然语言意图自主触发对应操作。
  3. **Android 界面极简重构（`v0.1.13`）**：
     - `SettingsActivity` 重组为 5 张清晰卡片（服务器连接、外观与安全、系统告警、应用更新、连接诊断），默认仅露出核心项，配置档管理收进弹窗，高级连接/自定义更新源/连接诊断默认折叠，生物锁与告警子项仅在开启时展示，常用偏好自动保存。
     - `NapCatActivity` 改为顶部三段标签页（`状态` | `配置` | `日志`），支持折叠账号管理与日志搜索，按需连接实时日志流。
* **修复结果**：
  * `ruff check`、`check-dashboard-frontend.py`、`git diff --check` 全绿；Python 全量 `pytest` **`1,635 passed`**（新增 48 项测试）；Android Debug 构建与全量单测 **`88/88 passed`**（含新增 `SettingsDisclosureStateTest` 与 `NapCatPanelsTest`）。

---

### FIX-054: 看板 Web 端双向对齐 Android `v0.1.13` 极简布局与按需日志流
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-21
* **影响位置**：`src/xclaw/observability/index.html`
* **现象与复现**：
  * Android 客户端在 `v0.1.13` 中已将设置页与原生 NapCat 页分别重构为分组折叠与三段标签页，而 Web 看板的 NapCatQQ 页仍纵向堆叠 8 组面板并默认建立 SSE 日志流，三机器人全局控制表单也仍平铺展示全部白名单文本框与配额输入框。
* **根因分析**：
  * 看板 Web 端 `napcatPage` 与 `buildControlsForm` 尚未采用与 Android 端一致的分页式导航、核心项直出 + 高级项按需折叠及按需 SSE 连接逻辑。
* **修复方案**：
  1. **Web 版 NapCatQQ 三段标签页与按需 SSE**：新增 `状态` | `配置` | `日志` 三段分段切换栏（未鉴权/加载态隐藏聚焦登录）；「账号管理（自动登录 / 重启）」默认折叠；改造 `napcatSyncStream()` 仅在位于「日志」标签页且为实时模式时建立 SSE，切离即断开以节省浏览器与服务端资源。
  2. **三机器人全局控制表单减繁**：顶部直接展示 3 项高频核心开关（仅管理员生图、QQ 群聊 `/help`、QQ 私聊 `/help`），将 4 项白名单文本框与 4 项频率配额收进「白名单设置 ▾」与「频率与配额限制 ▾」折叠区并附状态摘要徽标，提交校验失败时自动展开对应折叠区并聚焦错误项。
* **修复结果**：
  * `check-dashboard-frontend.py`、`git diff --check` 与看板回归测试全绿；1440px/390px 双视口、浅色/深色双主题零报错、零水平溢出。

---

### FIX-055: 全新 Signal OS 双端视觉升级（默认新版看板 + `/classic` 原版保留 + Android `v0.1.14`）
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-22
* **影响位置**：`src/xclaw/observability/{index.html,index_classic.html,app.py}`、`tests/test_observability.py`、`mobile/android/CHANGELOG.md`、`mobile/android/app/src/main/java/io/xclaw/mobile/{MainActivity,SessionLoaderView}.kt`、`mobile/android/app/src/main/res/{values,values-night,color,drawable,layout,raw}/`、`mobile/android/app/src/test/java/io/xclaw/mobile/MainActivityTest.kt`
* **现象与复现**：
  * 希望为 Web 看板与 Android 客户端采用统一的全新 Signal OS 极简现代视觉语言，同时保留经典原版看板可一键切换对比与回退。
* **根因分析**：
  * 看板此前仅提供单一 `/` 入口；Android 客户端主题色板与顶部栏、更新横幅、设置与 NapCat 卡片样式沿用旧蓝灰配色，且 WebView 桥接仅放行 `/` 路径未覆盖 `/classic`。
* **修复方案**：
  1. **Web 看板默认新版 + `/classic` 原版共存**：将全新离线单文件 Signal OS 看板落地为 `index.html`（移除演示回退，保留真实鉴权/错误态，完整接入 5 项 Android WebView 桥接钩子与「经典原版 `/classic`」入口）；原版（含 `FIX-054` 三段 NapCat 与折叠控制表单）保留为 `index_classic.html` 并新增「新版界面 `/`」切回入口；`app.py` 新增 `GET /classic` 路由及独立按路由计算的 SHA-256 CSP 哈希、gzip 与 ETag 304。
  2. **Android 客户端 `v0.1.14` 视觉统一**：全量落地 Signal OS 浅/深色 16 色语义色板（温润米灰 / 深橄榄炭黑 / 荧光青柠强调色）、优化主页顶栏/更新横幅/重连条与 5 卡片设置页/三段 NapCat 卡片细节；`MainActivity.isDashboardPage` 同时放行 `/` 与 `/classic`，确保 App 内切回经典原版时所有原生桥接功能完整可用。
* **修复结果**：
  * `index.html` 与 `index_classic.html` 双文件通过 `check-dashboard-frontend.py` 与 1440px/390px 双主题无头浏览器验收；`ruff check`、`git diff --check`、全量 Python `pytest` 及 Android Debug 构建与 **90/90** 项单测全绿。

---

### FIX-056: 新版 Signal OS 看板补齐成员/个人细粒度权限限制与经典版全量功能对齐
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-22
* **影响位置**：`src/xclaw/observability/index.html`
* **现象与复现**：
  * 客户端升级至 Signal OS 新版看板后，在「机器人与权限」页无法对私聊个人或群成员配置进一步权限限制（仅能填写群号/用户 ID/显示名并开关 `/help`），同时缺少经典版的白名单编辑、全量配额、NapCat 鉴权/快速登录/自动登录/重启/Android 免 VPN 更新卡片、白名单自愈运维操作与定时任务编辑能力。
* **根因分析**：
  * 初版 Signal OS `index.html` 精简了 `openRuleEditor` 与 `renderRuleList`，硬编码省略了 `GroupUserRule`/`PrivateUserRule` 的 `muted`、四项三态能力权限与两项配额覆盖，且未接入部分控制与运维 API。
* **修复方案**：
  1. **完整成员与个人权限工作台**：补齐全部渠道筛选与 5 项统计；规则编辑器（新建/编辑/Android `__xclawOpenPermissionRule` 跳转/NapCat 联系人跳转）完整开放 `muted`（完全屏蔽）、四项三态功能权限（`/help`、生图与文件、联网工具、定时提醒与监控，支持跟随全局/明确允许/明确禁止）与两项独立配额覆盖（每小时对话上限 `0–500`、每日生图配额 `0–100`）；规则卡片展示完整限制徽章并提供「编辑」「屏蔽/解除屏蔽」「删除」及私聊用户「跨群规则」展开；保留候选项默认隐藏，新增「展开 (N)」按需开关、直接输入新 ID 快捷建规则与按群二级筛选。
  2. **全局控制与全视图功能同步**：OneBot 与 QQ 官方卡片同步展示群聊/私聊 `/help` 开关，支持 `onebot_mode_override` 跟随环境默认、4 项白名单（含 `onebot_allowed_users`）继承 `.env` 或自定义覆盖、`media_max_images_per_turn`/`media_max_files_per_turn` 与「恢复默认」；NapCat 补齐 WebUI 鉴权/2FA、快速登录、自动登录 QQ、重启、二维码下载、历史日志切换及 Android 客户端免 VPN 更新下载卡片，并修正 `/api/napcat/config` 载荷；问题检测页补齐端点探测表、白名单自愈动作与审计；工作区补齐定时任务 `PATCH` 编辑与知识库 `hybrid`/`bm25` 检索切换。
* **修复结果**：
  * `check-dashboard-frontend.py`、`git diff --check`、400 项看板/监控/动作/NapCat 单测全绿；本地预览实测 1440px 桌面端与 390px 移动端零控制台报错、零水平溢出。

---

### FIX-057: 品牌图标升级为「极简螯影（Cyber Claw Crest）」并同步双端（Android `v0.1.15` + Web 看板）
* **状态**：`VERIFIED` | **优先级**：`P2` | **发现日期**：2026-12-22
* **影响位置**：`mobile/android/app/src/main/res/drawable/{ic_launcher_background,ic_launcher_foreground,ic_launcher_monochrome}.xml`、`mobile/android/app/src/main/res/mipmap-anydpi-v26/{ic_launcher,ic_launcher_round}.xml`、`src/xclaw/observability/index.html`、`mobile/android/CHANGELOG.md`、`mobile/android/app/src/main/res/raw/changelog_history.md`
* **现象与复现**：
  * 原启动图标与看板标志仅为圆底配纯字母 `X`，辨识度偏弱且缺乏 Xclaw 品牌意象；同时原自适应图标背景直接引用 `@color/xclaw_primary`，在深色模式下会反色为高饱和亮绿。
* **修复方案**：
  1. **Android 自适应图标全套升级（`v0.1.15`）**：落地「极简螯影（Cyber Claw Crest）」纯矢量背景层（固定深林炭黑 `#152019` / `#17211C`）、前景层（几何螯影 + 翠绿切面 + 青柠脉冲核，严格位于 `[21..87]` 安全区）及 Android 13+ Material You 单色主题层 `ic_launcher_monochrome.xml`。
  2. **Web 看板品牌标志同步**：在 `index.html` 新增独立 `<symbol id="i-brand" viewBox="0 0 108 108">` 替换侧边栏 `.brand-mark`（保留 `#i-x` 弹窗关闭图标与 `/classic` 原版不受影响）。
* **修复结果**：
  * `check-dashboard-frontend.py`、`test_android_release_notes.py`、`test_observability.py`、`test_monitoring.py` 及 Android VectorDrawable XML 严格校验全绿；推送触发 GitHub Actions `Android APK` 自动构建 `v0.1.15` 正式签名安装包。

---

### FIX-058: arXiv 正文增强熔断韧性升级与 SSRF 安全外网代理全链路透传
* **状态**：`VERIFIED` | **优先级**：`P1` | **发现日期**：2026-12-24
* **影响位置**：`src/xclaw/config.py`、`src/xclaw/pipeline/arxiv_fulltext.py`、`src/xclaw/pipeline/ingest.py`、`src/xclaw/collectors/rss.py`、`src/xclaw/collectors/registry.py`、`src/xclaw/observability/updates.py`、`src/xclaw/observability/diagnostics.py`、`.env.example`、`README.md`、`docs/deploy.md`
* **现象与复现**：
  * 阿里云 ECS 直连 `arxiv.org` / `ar5iv.labs.arxiv.org` 发生网络超时时，`fetch_arxiv_fulltext` 对每篇高分论文串行重试 `3 × 20s = 60s` 且无熔断，拖慢后台 L2 流水线；日志仅输出 `Could not enrich paper via ... (IngestError)`，无法区分正常的 `404`（论文暂无 HTML 版）与真实超时。
  * 在部署侧配置外网代理（`HTTP_PROXY` / `HTTPS_PROXY`）后，出于 SSRF 防护设置 `trust_env=False` 的公网 URL 入库、自定义 RSS、arXiv 正文增强与 Android 更新中继仍绕过外网代理导致海外链接超时。
* **根因分析**：
  * `arxiv_fulltext.py` 缺乏按主机的瞬时失败计数与熔断冷却机制，且未将异常归一化为脱敏原因标签。
  * `ingest.py` 与 `updates.py` 仅支持直连 `pin_dns=True` 或专属更新代理，缺少统一的显式外网代理开关与代理模式下的主机名/私网字面量逐跳 SSRF 校验。
* **修复方案**：
  1. **新增配置项**（`config.py`、`.env.example`）：增加 `XCLAW_OUTBOUND_PROXY_URL`（`repr=False`）、`XCLAW_ARXIV_FULLTEXT_TIMEOUT_SECONDS`（默认 `12.0s`）、`XCLAW_ARXIV_FULLTEXT_FAILURE_THRESHOLD`（默认 `3`）与 `XCLAW_ARXIV_FULLTEXT_COOLDOWN_SECONDS`（默认 `600.0s`）。
  2. **arXiv 正文增强按主机熔断与分级日志**（`arxiv_fulltext.py`）：独立跟踪 `arxiv.org` 与 `ar5iv.labs.arxiv.org` 的连续瞬时故障（`timeout` / `network_error` / `http_429` / `http_5xx`），达到阈值进入冷却期直接跳过；将 `http_404` / `http_410` 等非瞬时状态降级为 `INFO` 且不触发熔断；所有日志仅输出固定脱敏原因标签而不泄露远端原始错误文本；新增 `get_arxiv_fulltext_stats()` 与 `reset_arxiv_fulltext_state()`。
  3. **SSRF 安全的外网代理透传**（`ingest.py`、`rss.py`、`registry.py`、`updates.py`、`diagnostics.py`）：显式配置 `XCLAW_OUTBOUND_PROXY_URL` 时仍保持 `trust_env=False` 与 `follow_redirects=False`，逐跳拦截私网/回环/链路本地 IP 字面量（含八进制/十六进制/整数简写）、单标签容器名及 `.localhost`/`.local`/`.internal`/`.arpa` 后缀；`AndroidUpdateRelay` 将 `outbound_proxy_url` 作为兜底代理；看板 `diagnostics.py` 新增 `outbound_proxy` 端点探活。
  4. **文档同步**（`README.md`、`docs/deploy.md`）：全面更新项目文档至 `v0.1.15` / `FIX-058` / Signal OS / `1,699 passed` 最新基线，并补充 `httpx` `NO_PROXY` 不支持 CIDR 的实测避坑说明。
* **修复结果**：
  * `uv run ruff check src tests .github/scripts/android-release-notes.py`、`check-dashboard-frontend.py`（新版与经典版）、`git diff --check` 与全量 `uv run pytest -q`（**`1,699 passed`**）全绿通过。

---

## 4. 新增问题记录模板（复制使用）

```markdown
### FIX-XXX: <简短问题标题>
* **状态**：`OPEN` | **优先级**：`P1` | **发现日期**：YYYY-MM-DD
* **影响位置**：`path/to/file.py:line`
* **现象与复现**：
  * 复现命令或 Eval Case ID：
  * 实际报错/异常指标：
* **根因分析**：
  * 为什么会出现该问题：
* **拟定修复方案**：
  1. ...
* **验证计划**：
  * 单元测试 / 评测对比命令：
* **修复结果**：
  * 关联提交 Hash、验证输出摘要与指标前后对比
```
