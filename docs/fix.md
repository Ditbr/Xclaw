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
