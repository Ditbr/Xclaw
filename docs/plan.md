# Xclaw 整体规划文档（Plan）

> **项目定位**：面向 AI Agent / AI 应用开发实习的 Python 原生**主动式信息情报与私有知识库 Agent**。\
> **开发周期**：6 ~ 7 周（2026-11-29 启动）\
> **核心理念**：不套黑盒 Agent 框架，从零构建 **Claw 心跳自治 + 三级控本漏斗 + 双写混合知识库 + Agentic 多跳溯源 + 飞书交互闭环 + 双轨自动化评测**。

---

## 1. 文档协同工作流

本项目采用三份活文档协同推进开发、排错与学习沉淀：

| 文档 | 路径 | 职责与更新时机 |
| :--- | :--- | :--- |
| **整体规划** | `docs/plan.md`（本文档） | 维护架构设计、阶段里程碑、接口契约与勾选进度；每完成一个子任务同步打勾 |
| **问题追踪** | `docs/fix.md` | 记录开发/实测/Eval 暴露的 Bug、性能瓶颈与评测短板，按 `OPEN -> IN_PROGRESS -> FIXED -> VERIFIED` 闭环 |
| **学习手册** | `docs/learn.md` | 逐模块拆解底层原理、源码导读、Design Trade-offs 与面试高频追问，供复习与面试复盘 |

---

## 2. 系统总体架构

```mermaid
flowchart TD
    subgraph S["1. 多源情报采集 (Collector + MCP)"]
        S1["arXiv Atom API (cs.AI / cs.CL / cs.SE)"]
        S2["GitHub Releases / Trending"]
        S3["技术博客 RSS / Atom"]
    end

    subgraph F["2. 主动心跳与三级控本漏斗 (Heartbeat & Triage)"]
        HB["Heartbeat / Cron 调度器 + SQLite Checkpoint"]
        L0["L0: URL 归一化去重 + Embedding 语义聚类去重"]
        L1["L1: 轻量模型初筛评分 (PROFILE.md + 历史反馈权重)"]
        L2["L2: 旗舰模型深度研读 + 检索历史知识做对比合成"]
        HB --> L0 --> L1 --> L2
    end

    subgraph K["3. 本地双写知识库 & 混合检索引擎"]
        MD["Markdown / Obsidian Vault (YAML Frontmatter + 双向链接)"]
        DB["SQLite WAL: 元数据 + FTS5 BM25 + sqlite-vec 向量 + 反馈权重"]
    end

    subgraph R["4. 手写异步 Agent Runtime"]
        LOOP["Async ReAct Loop (流式 / 并行 Tool Call / 上下文折叠 / 熔断)"]
        RAG["Agentic Multi-hop Retriever (Query 改写 + RRF + 时间衰减 + Citation 校验)"]
        MCP["MCP Client (可插拔外部工具)"]
        LOOP <--> RAG
        LOOP <--> MCP
    end

    subgraph C["5. 双向交互与可观测评测"]
        FS["飞书机器人 (WebSocket 长连接 + 交互卡片推送/点赞/深挖)"]
        CLI["Rich CLI + 轻量 Trace / 知识库 Web 看板"]
        EVAL["双轨 Eval Harness (Track A 漏斗控本 + Track B Agentic RAG)"]
    end

    S --> HB
    L2 --> MD
    L2 --> DB
    K <--> RAG
    LOOP <--> FS
    LOOP <--> CLI
    L2 --> FS
    FS -- "👍/👎/深挖 反馈回流" --> DB
    R -. "Trace & Token 账单" .-> EVAL
```

---

## 3. 技术栈与关键架构决策（ADR）

| 决策项 | 选型 | 核心取舍理由（面试可直接复用） |
| :--- | :--- | :--- |
| **ADR-01 零黑盒框架** | 纯 Python `asyncio` + 原生 `openai` Async SDK | 直接掌控 Tool Calling 循环、上下文折叠压缩、重试退避与 Token 计费，避免黑盒封装难以排障与面试答不上底层细节 |
| **ADR-02 单文件混合存储** | SQLite（WAL）+ `FTS5` + `sqlite-vec` + Markdown Vault | **双写架构**：Markdown 保证人类可读与 Obsidian 兼容；单文件 SQLite 同时承载关系表、状态机、BM25 与向量索引，零外部重型数据库运维成本 |
| **ADR-03 大小模型路由** | L1 轻量低价模型 + L2 强推理模型（均走 OpenAI 兼容协议） | 持续采集时先通过 L0/L1 去重和初筛，控制 L2 研读量。保留评分与入选记录，便于按样本量化成本和召回取舍 |
| **ADR-04 飞书长连接** | `lark-oapi` WebSocket 长连接模式 | 无需公网服务器或内网穿透即可在本地实时收发消息与交互卡片回调，开发调试与面试现场 Demo 体验极佳 |
| **ADR-05 标准工具协议** | 官方 Python `mcp` SDK | 将外部数据源/工具接入标准化，展示对现代 Agent 工具生态（MCP）的工程实践能力 |

---

## 4. 详细路线图与进度追踪

### Stage 1（第 1 周）：工程骨架 + 多源异步采集 + 双写落盘 ✅ 已完成
- [x] `uv` 项目脚手架、Python 3.13 锁定、Pydantic Settings 强类型配置（`pyproject.toml`, `src/xclaw/config.py`）
- [x] SQLite WAL 完整 Schema 初始化（含 10 张核心表 + `chunks_fts` FTS5 同步触发器）（`src/xclaw/storage/db.py`）
- [x] 三大异步采集器：arXiv、GitHub Releases、RSS/Atom + 并发限流注册表（`src/xclaw/collectors/`）
- [x] Markdown Vault 双写器 + 段落边界重叠分块（`src/xclaw/storage/vault.py`）
- [x] Rich CLI 基础命令：`xclaw init` / `collect` / `status` / `recent` / `search`（`src/xclaw/cli.py`）
- [x] 单元测试与代码检查：`pytest` 5/5 通过、`ruff check` 零告警
- **验收状态**：✅ 已完成并推送至 GitHub 与 Gitee（提交 `30a9fb7`）

---

### Stage 2（第 2 周）：手写异步 Agent Runtime + LLM 路由器 + MCP 工具层 ✅ 已完成
- [x] **LLM 抽象与路由器**（`src/xclaw/llm/`）：
  - 统一封装 OpenAI 兼容异步客户端（支持 DeepSeek / DashScope Qwen / SiliconFlow）
  - 实现 `ModelRouter`（`tier="fast"` L1 与 `tier="strong"` L2 动态切换）
  - 实现自动指数退避重试、Structured Output（Pydantic JSON 校验）、Token/费用自动记账写入 `traces` 表
  - 2026-12-02 启动。通过本地模拟服务验证双模型路由、429 重试、流式输出、结构化校验与 SQLite 记账。DeepSeek L2 真实调用验证了推理字段及 Token 记账。
- [x] **手写异步 Agent Runtime**（`src/xclaw/agent/`）：
  - `AgentLoop`：支持流式输出、多轮 Tool Call、工具报错回传自愈、最大步数与 Token 预算熔断、死循环检测
  - `ContextManager`：超长 Tool Output 折叠为预览 + 原始文本落盘按需回查（Context Engineering 核心）
- [x] **工具注册层与 MCP Client**（`src/xclaw/tools/`）：
  - 统一 `ToolRegistry`（自动从 Pydantic Schema 生成 OpenAI Function Calling JSON Schema）
  - 内置工具：`search_knowledge`、`get_document`、`list_recent_items`、`manage_sources`
  - 接入官方 `mcp` SDK，每轮从配置重新发现 stdio Server 工具
- [x] **CLI 对话入口**：`xclaw chat` 支持多轮会话、流式渲染与 Tool 调用过程可视化
- **阶段验收标准（DoD）**：在 `xclaw chat` 中提问，Agent 能自主调用知识库检索工具完成多轮问答、正确记录 `traces` Token 账单，且超长工具返回不会撑爆上下文。
- **验收结果（2026-12-02）**：DeepSeek L2 流式会话使用合成笔记验证了检索、文档读取、折叠结果分页及追问，上下两轮共写入 5 条 Trace（7,134 输入 Token、400 输出 Token）。本地 stdio 服务验证了工具发现、调用和配置重载。

---

### Stage 3（第 3 周）：三级情报漏斗 + Heartbeat 主动心跳与断点续跑 ✅ 已完成

> **核心目标**：把 Stage 1 采集到的原始 `raw_items`（目前已有 35 条真实数据）通过 **L0 语义聚类去重 → L1 轻量画像初筛 → L2 关联历史知识深度研读 → 日报 Digest** 转化为高质量知识笔记写入 `vault/notes/` 与 `documents(doc_tier='note')`，同时用 SQLite Checkpoint 实现**异常中断后无损续跑、绝不重复调 L2 模型**。

#### 3.1 Embedding 抽象 + L0 语义聚类去重
* **新增/修改文件**：`src/xclaw/llm/embeddings.py`、`src/xclaw/pipeline/dedup.py`、`src/xclaw/storage/db.py`
* **具体任务**：
  - [x] 定义 `EmbeddingProvider` 协议（`async def embed(texts, *, run_id) -> list[list[float]]`）与 `OpenAIEmbeddingProvider`（对接 `XCLAW_EMBED_BASE_URL` / `XCLAW_EMBED_MODEL`，支持分批请求、重试、以及将 Token/耗时写入 `traces`，`span_name="llm.embed"`）
  - [x] 在 SQLite 新增向量缓存表 `raw_item_embeddings(raw_item_id, model, dim, vector_blob, created_at, PRIMARY KEY(raw_item_id, model))`，避免 `resume` 或跨轮重复付费；补充 `clusters` 创建/归并、按状态拉取 `raw_items`、加载近 `N` 天已有簇代表向量的 DB 方法
  - [x] 实现 L0 贪心余弦相似度聚类（零重依赖纯 Python 计算，默认阈值 `0.86`、回看窗口 `7` 天）：
    - 新条目先比对近 7 天已有 `cluster` 代表向量，再比对本批次新簇；命中则归入该簇并将非代表条目置 `status='deduped'`，`clusters.item_count += 1`
    - 代表条目选择优先级：来源权重（`arxiv > github_releases > rss`）+ 正文长度
    - 未配置 `XCLAW_EMBED_API_KEY` 时提供清晰可控的降级模式（跳过语义聚类按单条建簇，并在统计中显式标记 `semantic_dedup=false`）
* **验收测试**：同主题改写标题被归并到同一 `cluster` 且非代表条目置 `deduped`；跨天重跑命中缓存不重复调用 Embedding API；无关条目分入独立簇。

#### 3.2 L1 轻量模型画像初筛（Cost-Aware Triage）
* **新增/修改文件**：`src/xclaw/pipeline/triage.py`
* **具体任务**：
  - [x] 定义严格 Pydantic 输出模型 `TriageDecision`（`relevance: int [0..10]`、`novelty: int [0..10]`、`reason: str`、`tags: list[str]`）；由代码确定性计算综合分 `0.6 * relevance + 0.4 * novelty` 并与 `XCLAW_L1_MIN_SCORE`（默认 `6.5`）比较，避免模型算分幻觉
  - [x] 构造画像与反馈上下文：读取 `config/profile.md`，并查询 `feedback_events` 最近点赞/点踩样本（最多各 5 条）作为 Few-shot 偏好锚点注入 L1 Prompt（为 Stage 4 飞书反馈闭环预留完整接口）
  - [x] 通过 `ModelRouter.complete_structured(..., tier="fast", response_format={"type": "json_object"}, run_id=run_id)` 配合 `asyncio.Semaphore(4)` 并发打分；单条 `ValidationError`/`APIError` 仅将该条记为 `status='failed'`，不中断整批
  - [x] 入库落盘 `raw_items.l1_score`、`l1_reason`；未过阈值置 `status='filtered'`，过阈值进入独立候选池，每轮按分数与 ID 降序截断 Top `XCLAW_L2_MAX_ITEMS`（默认 `8`）。`--limit` 只计算未评分新条目，超龄候选退出待研读池
* **验收测试**：高分 AI Agent 条目与低分噪音能正确区分并落库 `l1_score`/`status`；单条解析失败不影响同批其余条目；`traces` 表准确记录 `tier="fast"` 用量。

#### 3.3 L2 旗舰模型关联历史深度研读（RAG-before-Synthesis）与 Digest
* **新增/修改文件**：`src/xclaw/pipeline/synthesize.py`、`src/xclaw/storage/vault.py`
* **具体任务**：
  - [x] **RAG-before-Synthesis**：对每个入选高分簇，先用代表条目标题 + L1 标签调用 `db.search_fts(..., include_inbox=False, limit=3)` 检索已有历史笔记（Stage 4 平滑升级为混合检索），将最多 3 篇去重后的历史笔记摘要注入 L2 上下文
  - [x] 定义 `SynthesizedNote` Pydantic Schema（`title`、`summary`、`key_takeaways`、`technical_analysis`、`comparison_with_existing`、`related_doc_ids`、`tags`），由 `ModelRouter.complete_structured(..., tier="strong", run_id=run_id)` 生成。有实质相关的历史笔记时输出对比和命中的 `related_doc_ids`，弱相关候选可以跳过
  - [x] 扩展 `MarkdownVault`：
    - `write_note()`：以确定性 `doc_id = f"note-{item.url_hash[:12]}"` 写入 `vault/notes/YYYY-MM-DD/<doc_id>-<slug>.md`（含 YAML Frontmatter、同簇多来源链接、Obsidian 双向链接 `[[doc-xxx]]`），并入库 `documents(doc_tier='note', cluster_id=...)` 与 `chunks_fts`
    - `write_digest()`：汇总本轮全部新笔记和漏斗统计（抓取/去重/L1 过滤/L2 研读/Token 费用），写入 `vault/digests/YYYY-MM-DD-<run_id>.md` 并入库 `documents(doc_tier='digest')`。没有新笔记的轮次仅记录统计
    - 完成后将对应 `raw_items` 置 `status='synthesized'`
* **验收测试**：已有历史笔记 A 时喂入同主题新条目 B，验证 L2 请求包含笔记 A 上下文、生成的 Markdown 含双向链接 `[[doc-A]]`，写入 `vault/notes/` 和 `vault/digests/`，且默认 `xclaw search`（不加 `--include-inbox`）可立即命中新笔记。

* **验收结果（2026-12-02）**：离线验收与隔离库真实 DeepSeek L1/L2 冒烟通过。使用合成资料 B 与历史笔记 A 生成了可检索新笔记和日报，验证了来源、对比、链接和 Token 汇总。单篇 Vault 写入故障后重试可复用已保存的合成结果。主库 35 条真实记录完成 L1，累计生成 8 篇笔记和 1 份日报，并通过默认搜索及 Chat 工具调用验证。见 [FIX-021](fix.md)。

#### 3.4 Durable Execution（Checkpoint 断点续跑）与 Heartbeat 编排
* **新增/修改文件**：`src/xclaw/pipeline/heartbeat.py`、`src/xclaw/storage/db.py`
* **具体任务**：
  - [x] 在 `Database` 封装 Checkpoint 读写方法：`save_checkpoint(run_id, step_name, state)`、`load_checkpoints(run_id)`、`get_latest_resumable_run()`
  - [x] 实现 5 步持久化状态机（每步完成立即写入 `checkpoints` 表）：
    1. `collect`：保存本轮纳入处理的 `raw_item_ids`（`xclaw digest` 模式可跳过网络抓取直接纳入库内 `status='new' AND l1_score IS NULL` 条目）
    2. `dedup`：保存本轮产出的 `cluster_ids` 与去重计数
    3. `triage`：保存已打分与入选的 `selected_cluster_ids`（依托 `l1_score IS NOT NULL` 断点跳过已打分条目）
    4. `synthesize`：**逐簇落盘更新** `completed_clusters: {cluster_id: doc_id}`；若第 K 个簇崩溃，重启 `resume` 严格跳过前 K-1 个簇，绝不重复调 L2 模型
    5. `digest`：汇总本次 `run_id` 全部已完成簇（含断点前与续跑后）的笔记生成同一份完整 Digest，保存 `digest_doc_id` 与路径，更新 `pipeline_runs.status = 'completed'`
  - [x] 复用 POSIX `fcntl.flock` 实现单实例心跳锁（`data/.heartbeat.lock`），防止定时任务重叠并发执行；支持单次执行与 `--loop` 间隔循环（响应 `SIGINT`/`SIGTERM` 优雅停止并保留断点）
* **验收测试（核心必测）**：故障注入测试——模拟 L2 合成第 2 个簇时抛出异常，验证 `pipeline_runs.status='failed'`、第 1 篇已安全落盘；调用 `resume(run_id)` 后断言第 1 篇**零重复调用 L2**，剩余 2 篇与 Digest 完整产出且无重复文档。

#### 3.5 配置项、CLI 命令与文档收口
* **修改文件**：`src/xclaw/config.py`、`.env.example`、`src/xclaw/llm/router.py`、`src/xclaw/cli.py`、`tests/`、`docs/learn.md`、`README.md`
* **具体任务**：
  - [x] `Settings` 与 `.env.example` 补齐并核对可调参数：将模型调用超时 `llm_timeout_seconds`（默认 `120.0`）与采集器 `http_timeout_seconds`（`20.0`）解耦并接入 `ModelRouter`，避免 L2 深度研读触发 20s 采集超时；补齐 `heartbeat_interval_minutes`（360）并复核 `dedup_similarity_threshold`（0.86）、`dedup_window_days`（7）、`l1_min_score`（6.5）、`l2_max_items`（8）
  - [x] 新增 3 条 CLI 命令：
    - `xclaw digest [--dry-run] [--limit N]`：对库内未处理条目跑 `L0 -> L1 -> L2 -> digest`（`--dry-run` 只跑 L0+L1 输出漏斗预览表，不花 L2 费用）
    - `xclaw run-heartbeat [--loop] [--interval MINUTES] [--limit N]`：跑完整 `collect -> L0 -> L1 -> L2 -> digest`
    - `xclaw resume [RUN_ID | --latest]`：从指定或最近一次失败/中断的 `run_id` 无损续跑
  - [x] 补全离线单元测试 `tests/test_heartbeat.py`、`tests/test_cli.py` 和 `tests/test_llm.py`，用本地 35 条真实数据进行端到端验证，并在 `docs/learn.md` 补充 Stage 3 详解与面试 Q&A

* **启动进度（2026-12-02）**：3.1、3.2 与 `xclaw digest --dry-run` 已实现。离线验证覆盖模型分批与 Trace、跨日向量缓存、聚类代表选择、L1 阈值与失败隔离。用 35 条现有原始条目和本地模拟 L1 端点跑通了 CLI 预览，并核对源库条目状态未被预览修改。真实 DeepSeek L1 校准在同一批 35 条记录上验证了评分锚点。最终 11 条通过、24 条过滤（68.6%）、8 条入选、3 条递延，维持 6.5 门槛。语义阈值 0.86 待 Embedding 联网实测。详见 [FIX-015](fix.md)。

* **3.4/3.5 验收结果（2026-12-03）**
  - 离线注入第 2 个 L2 簇失败。失败轮次保留第 1 篇笔记及其 Checkpoint，续跑第 1 簇的 L2 调用数为 0。最终发布 3 篇笔记和 1 份统一日报，文档与 Vault 文件均无重复。
  - 离线验证锁竞争、SIGINT/SIGTERM、部分 L1 结果复用、聚类事务回滚、日报补写、残留 `running` 轮次恢复、模型与采集超时解耦，以及 CLI 参数与错误提示。
  - 在 35 条真实记录的隔离库与 Vault 副本上运行新版 `digest --dry-run` 和 `digest`。预览复用两条待研读候选的已有评分。正式轮次 `28f664bd5c98` 用真实 L2 完成两篇笔记与一份可搜索日报，五个 Checkpoint 全部落盘，输入/输出为 4,682/6,176 Token。完整 35 条的 L1 校准、旧版正式 Digest 和 Chat 验收见 [FIX-015](fix.md#fix-015-补充-profilemd-缺失兜底并用真实模型对本地-35-条数据跑---dry-run-校准) 与 [FIX-021](fix.md#fix-021-提交并同步-stage-33-改动并补跑真实数据端到端-digest-验收)。
  - `.venv/bin/pytest -v` 通过 72 项测试，无警告。`.venv/bin/ruff check src tests` 无违规。

* **Stage 3 渐进开发与校准建议**：
  1. 先完成 **3.1（Embedding + L0 语义聚类）** 与 **3.2（L1 画像初筛）**，并提前接好 `xclaw digest --dry-run`（仅执行 L0 + L1，打印聚类归并、每条 `relevance`/`novelty`/综合分与过滤理由，不调用 L2 模型）。
  2. 直接用本地 `data/xclaw.db` 现成的 **35 条真实条目** 跑一轮 `--dry-run` 人工复核：检查 0.86 相似度阈值是否出现误合并或漏合并，检查 L1 打分分布、权重（`0.6 * relevance + 0.4 * novelty`）与 `XCLAW_L1_MIN_SCORE=6.5` 的过滤比例（目标过滤约 50%~80% 非核心条目），必要时先微调 Prompt 与默认阈值并写回配置。
  3. 确认 L0/L1 漏斗效果稳定后，再推进 **3.3（L2 深度研读）** 与 **3.4（Checkpoint 断点续跑）**，既省 L2 Token 成本又能尽早收敛筛选质量。

* **Stage 3 总体 DoD**：
  1. 用现有 `data/xclaw.db` 里的 35 条真实条目跑通 `xclaw digest --dry-run` 与正式 `xclaw digest`，生成 `vault/notes/` 高质量笔记与 `vault/digests/` 日报，并在 `xclaw chat` 中能直接检索问答；
  2. 故障注入测试证明 L2 中途崩溃后 `xclaw resume` 跳过已完成簇、零重复调用 L2 模型；
  3. 全量 `pytest` 与 `ruff check` 通过。

---

### Stage 4（第 4 周）：混合检索 Agentic RAG + 飞书长连接闭环 ✅ 已完成
- [x] **混合检索引擎**（`src/xclaw/storage/retrieval.py`）并行召回 FTS5 BM25 与 SQLite float32 向量，通过 sqlite-vec 计算余弦距离，扩展不可用时使用 Python 实现。采用 RRF、时间衰减与有界反馈重排，并接入 L2 历史笔记检索。
- [x] **Agentic Multi-hop RAG 与强溯源**（`src/xclaw/agent/rag.py`）支持问题拆解，证据不足时补充本地查询并读全文。逐一核对内联引用是否出现在实际提交给模型的证据中，校验失败时最多修复一次。
- [x] **飞书 WebSocket 与交互卡片**（`src/xclaw/channels/feishu.py`）支持私聊与群聊 @mention，定时推送新增笔记简报。卡片点踩和点赞写入 `feedback_events`，影响后续检索和 L1 偏好样本。展开深挖先返回提示，再异步推送带引用的回答。
- [x] **CLI** 已接入 `search --mode`、`index-vectors`、`ask` 和 `serve --with-heartbeat`，支持可选的 Heartbeat 调度间隔。
- **离线验收**覆盖旧库迁移、原生与回退向量排序、向量回填和级联删除、两跳问答与引用修复、飞书 SDK 事件分发、反馈落库和 SIGTERM 退出。2026-12-03 执行 `.venv/bin/pytest -v`，116 个测试全部通过。`.venv/bin/ruff check src tests` 和 `git diff --check` 均通过。
- **真机验收**需要在已发布的飞书应用中验证手机接收简报、点击深挖、直接追问及反馈闭环。本次验收使用离线测试。

---

### Stage 5（第 5 周）：可观测性 Trace 看板 + 双轨 Eval 自动化评测 ✅ 已完成

#### 5.1 轻量只读可观测 Web 看板（`src/xclaw/observability/`）
- [x] 新增可选依赖 `--extra web`（`fastapi` + `uvicorn`），提供默认绑定 `127.0.0.1` 的只读看板（可选 `XCLAW_DASHBOARD_TOKEN` Bearer 鉴权，方便云服务器反代保护）
- [x] 提供 JSON API 与单页 HTML/CSS/Vanilla-JS 看板（零 Node 构建依赖）：
  - 总览指标：信源状态、漏斗各状态转化（`new`/`deduped`/`filtered`/`synthesized`/`failed`）、文档分层计数与向量覆盖率、LLM 总 Token/成本与未计价调用数、👍/👎 反馈统计
  - 流水线运行与 Checkpoint 详情：按 `run_id` 查看 5 步 Checkpoint 状态与关联 `traces` 耗时时间线
  - Trace 审计表：支持按 `run_id` / `span_name` / `model` / `status` 过滤查看每笔调用延迟、Token 与费用
  - 知识库浏览与在线混合检索：浏览 `note`/`digest` 详情并调用 `HybridRetriever` 实时检索
- [x] CLI 命令：`xclaw dashboard [--host 127.0.0.1] [--port 8000]`

#### 5.2 Track A：情报漏斗评测集与自动化脚本（`evals/run_triage_eval.py`）
- [x] 构造 120 条高质量标注评测集 `evals/datasets/triage_eval.jsonl`（覆盖高价值 AI Agent/RAG/MCP/Memory 技术内容、多源改写重复事件簇、边界技术帖与水文/营销噪音）
- [x] 实现双模式评测（`--mode offline` 确定性离线回归 + `--mode live` 真实模型实测），对比 **Baseline（全量直出 L2）** vs **Xclaw 三级漏斗（L0 + L1 + L2）**：
  - 重复簇归并 Pairwise Precision / Recall / F1
  - 高价值内容 Recall / Precision / F1 与噪音拦截率
  - Token 与费用降幅（%）及端到端耗时

#### 5.3 Track B：知识库 Agentic RAG 评测集与消融脚本（`evals/run_rag_eval.py`）
- [x] 构造 20 篇互联 AI Agent 技术笔记语料 `evals/datasets/rag_corpus.json`（含时间演进链）+ 45 道标注问答 `evals/datasets/rag_eval.jsonl`（单跳事实 15 题 / 多跳综合 15 题 / 时序演进对比 15 题）
- [x] 实现四路消融对比（支持 `--mode offline` 与 `--mode live`）：`Naive Vector RAG` vs `BM25 Only` vs `Hybrid (RRF+TimeDecay)` vs `Agentic Multi-hop RAG`
  - 检索指标：**Recall@5**、**MRR**、**Multi-hop Full-Evidence Recall**
  - 生成与溯源指标：**Citation Precision**、**Zero-Hallucination Citation Rate**、**Key-Fact Coverage / Faithfulness**、平均 Hops 与平均 Token

#### 5.4 统一 CLI、Benchmark 报告与文档沉淀
- [x] 提供 `xclaw eval triage` / `xclaw eval rag` 命令与自动 Markdown 报告生成器，生成 `docs/benchmark.md`（明确区分离线确定性基线与真实模型实测结果）
- [x] 补全 `tests/test_observability.py` 与 `tests/test_evals.py` 单元测试，同步更新 `docs/learn.md`（Stage 5 原理与面试 Q&A）与 `README.md`
- **验证记录**：双轨离线实跑生成 [Benchmark](benchmark.md)。Track A 覆盖 120 条报道，Track B 覆盖 20 篇笔记与 45 道题。本次验证未调用 Live API。
  复跑验证 FIX-022 后，Hybrid / Agentic 的 Overall Recall@5 分别为 98.9% / 99.3%，单跳均为 100.0%。
  `pytest -v` 通过 137 项，`ruff check src tests evals` 与 `git diff --check` 均通过。
- **阶段验收标准（DoD）**：一键运行 `xclaw dashboard` 与双轨评测脚本，产出完整 `docs/benchmark.md` 消融报告，且全量 `pytest` 与 `ruff check` 零警告通过。

---

### Stage 6（第 6 周）：工程打磨、一键部署与面试包装 ✅ 已完成

- [x] **容器化与部署文档**　提供 Python 3.13 + uv 非 root 镜像、`.dockerignore`、仅绑定 `127.0.0.1` 的 Compose Dashboard 与可选 `feishu` Profile。覆盖本地及阿里云上海 + 宝塔面板的部署、访问、出站代理与备份。[部署指南](deploy.md)
- [x] **测试与覆盖率体检**　`src/xclaw/` 行与分支合并覆盖率由 86% 提升至 89%。补测 Atom 解析（46% → 93%）、采集/Inbox CLI（`cli.py` 69% → 83%）、交互 Chat 单轮失败后的恢复（`agent/chat.py` 73% → 93%）及 Docker/Compose 契约。Heartbeat 89%、SQLite 存储 92%、混合检索 89%、RAG 90%、看板 API 100%，核心链路达到 80% 目标。Eval CLI（73%）及共享层（59%）的剩余缺口主要在参数和真实供应商路径。
- [x] **GitHub 门面包装**　更新 README 架构图、ADR 取舍、双轨评测和 FIX-022 前后对照以及本地与 Compose 入口。[README](../README.md)
- [x] **简历与面试准备**　提供两版 STAR 简历、三分钟演示和八道追问框架。第 5 节汇总已验证数据。[Stage 6 学习手册](learn.md#stage-6工程化打包与简历-star-面试话术库)

**验收记录**　143 项测试通过且无警告，Ruff 与 `git diff --check` 通过。默认和 `feishu` Profile 的 `docker compose config --quiet` 校验通过。当前 Docker 上下文可连接 daemon，但拉取 `python:3.13-slim` 时 Docker Hub 连接超时，镜像构建和容器运行未验证。隔离的 Python 3.13 环境验证了锁定依赖的非 editable 安装、双轨离线 CLI、看板 HTML、带 Token 的 API 鉴权、根路径健康探针、sqlite-vec 加载与 SQLite 备份。离线报告与已提交版本仅耗时有差异。

覆盖率用临时工具运行，无需修改项目依赖。报告百分比包含行与分支覆盖点。

```bash
export COVERAGE_FILE="$(mktemp -d)/xclaw.coverage"
uv run --frozen --no-sync --with coverage==7.18.0 python -m coverage run --branch --source=src/xclaw -m pytest -q
uv run --frozen --no-sync --with coverage==7.18.0 python -m coverage report -m
```

---

### Stage 7: Feishu Super-Assistant & Live Research Upgrade (Completed)

- [x] **7A · 飞书多轮助手**　接入 `AgentLoop`，按会话将历史写入 SQLite `chat_messages`，由 `/clear` 清除。`app_settings` 保存运行时配置。`/bind`、`/unbind` 管理简报推送目标，`/digest`、`/collect`、`/ask`、`/profile`、`/sources`、`/help` 提供日常操作入口。
- [x] **7B · 链接即时归档与联网检索**　`xclaw ingest <url>`、`/ingest <url>` 和单链接消息接入带 SSRF 防护的 arXiv、GitHub 和 HTML 抓取。L2 研读生成笔记并写入 Vault 与 SQLite，配置 Embedding 后同步更新向量索引。`web_search` 依次尝试 Tavily、Bocha 和免密钥的 arXiv、GitHub、Hacker News 技术检索。
- [x] **7C · 主题关注与定时提醒**　`watch_jobs` 持久化会话任务，Agent 注入当前北京时间以理解自然语言日程。支持一次性、每日和每周调度，以及 `/jobs`、`/watch`、`/remind`、`/runjob`、`/unjob` 和卡片上的立即运行、暂停、删除操作。
- [x] **7D · 实时研究工具与信源扩展**　`web_search` 支持 `time_range`，免密钥模式仅对 GitHub 和 Hacker News 应用时间筛选。只读工具 `read_url` 和 `github_repo_updates` 分别用于快速阅读链接和查询仓库元数据及发布记录。默认启用 5 个信源，覆盖 arXiv AI & Agents、7 个 Agent 生态仓库的 GitHub Releases、Lil'Log、Simon Willison's Weblog 和 OpenAI News。
- [x] **生产加固**　处理 URL 与相邻中日韩文字的边界，并提取飞书富文本 `post` 中的链接。提高多工具调用预算，保留最后一步用于综合。每轮注入已配置的搜索后端状态，并要求实时问题在当前轮调用工具。飞书文本和卡片支持配置回复前缀，可用 `/prefix` 在运行时更新。

**验收记录**　Stage 7A–7D 已上线并完成联机验收。离线回归执行 `.venv/bin/pytest -q`，290 项全部通过（`290 passed`）。

---

## 5. 简历量化指标与验证口径

| 验证口径 | 已验证结果 |
| --- | --- |
| **离线确定性 Benchmark · Track A** | 120 条合成报道，L2 入选量 120 → 35。Token **估算** 128,637 → 74,697，减少 **41.9319%**。高价值事件召回 **94.3%**，噪音拦截 **96.7%**。 |
| **离线确定性 Benchmark · Track B** | 20 篇笔记、45 题。FIX-022 后 Hybrid 整体 Recall@5 **87.8% → 98.9%**，Agentic **92.6% → 99.3%**，两者单跳均 **80.0% → 100.0%**。多跳完整证据召回从纯向量的 **93.3%** 到 Agentic 的 **100.0%**，统一前五项预算时均为 **93.3%**。 |
| **真实 DeepSeek L1 预览校准 · FIX-015** | 35 条真实记录，综合分门槛 6.5。24 条过滤（**68.6%**），8 条入选、3 条递延。实报输入/输出 **24,545 / 3,328 Token**。Embedding 未配置。 |
| **真实 DeepSeek L1/L2 Digest 验收 · FIX-021** | 主库 35 条完成 L1，25 条过滤。两次运行共落盘 **8 篇笔记**，补跑日报收录其中 6 篇。检索与 Chat 验证通过，实报输入/输出 **44,368 / 24,194 Token**。 |
| **离线可靠性故障注入 · Stage 3.4** | 第 2 个 L2 簇失败后续跑，已完成的第 1 簇产生 **0 次**额外 L2 调用。最终 **3 篇笔记、1 份日报**，文件与文档均无重复。该结果对应此故障注入用例。 |

[离线数据与评测定义](benchmark.md) · [FIX-015](fix.md#fix-015-补充-profilemd-缺失兜底并用真实模型对本地-35-条数据跑---dry-run-校准) · [FIX-021](fix.md#fix-021-提交并同步-stage-33-改动并补跑真实数据端到端-digest-验收) · [FIX-022](fix.md#fix-022-track-b-eval-暴露-rrf-平坦梯度与时间衰减权重失衡导致旧高相关笔记被挤出-top-5)
