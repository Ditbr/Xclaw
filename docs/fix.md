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
* **修复结果**：搜索按字面词项解析，中文按字切分并支持连续短语命中。已有数据库初始化时会重建 FTS5 索引，返回内容保留原文。特殊字符、中文短语及旧库迁移回归通过。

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
* **修复结果**：新增 `keywords`，兼容原有 `query` 布尔表达式。请求携带 User-Agent，同一采集器内串行且间隔至少 3 秒。429、503 和瞬时网络错误会退避重试，并遵守 `Retry-After`。模拟测试通过，隔离目录联网实测采集 15 篇论文。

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
  2. 支持按仓库维度缓存 ETag，发送 `If-None-Match` 请求头，命中 `304 Not Modified` 直接跳过解析（GitHub 304 不计入速率限额）。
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
