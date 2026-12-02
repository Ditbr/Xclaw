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
| **ADR-03 大小模型路由** | L1 轻量低价模型 + L2 强推理模型（均走 OpenAI 兼容协议） | 7×24 主动采集场景下 80% 原始条目是噪音，用 L0/L1 漏斗过滤后再交 L2 深度研读，可显著压低 Token 成本并便于 Eval 量化对比 |
| **ADR-04 飞书长连接** | `lark-oapi` WebSocket 长连接模式 | 无需公网服务器或内网穿透即可在本地实时收发消息与交互卡片回调，开发调试与面试现场 Demo 体验极佳 |
| **ADR-05 标准工具协议** | 官方 Python `mcp` SDK | 将外部数据源/工具接入标准化，展示对现代 Agent 工具生态（MCP）的工程实践能力 |

---

## 4. 六阶段详细路线图与进度追踪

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

### Stage 3（第 3 周）：三级情报漏斗 + Heartbeat 主动心跳与断点续跑 ⬜ 待开始
- [ ] **Embedding 抽象与 L0 语义聚类去重**（`src/xclaw/pipeline/dedup.py`）：
  - 实现 `EmbeddingProvider`（支持 OpenAI 兼容 Embedding API 如 `BAAI/bge-m3`，并预留本地/Mock 实现）
  - 基于标题+摘要向量计算余弦相似度，将多源重复报道归并为同一 `cluster`（记录代表条目与多来源链接）
- [ ] **L1 轻量模型画像初筛**（`src/xclaw/pipeline/triage.py`）：
  - 读取 `config/profile.md` + 近期 `feedback_events` 偏好样本
  - 批量调用 L1 低价模型输出结构化 `{score: 0~10, novelty: 0~10, reason, tags}`，过滤低分噪音
- [ ] **L2 旗舰模型关联历史深度研读**（`src/xclaw/pipeline/synthesize.py`）：
  - 仅对高分聚类条目拉取更完整正文，**先检索本地知识库 Top-K 相关历史笔记**，再由 L2 生成带对比分析、要点拆解与双向链接的结构化 Markdown 笔记写入 `vault/notes/`
  - 生成每日/每周 Digest 简报写入 `vault/digests/`
- [ ] **Heartbeat 调度与 Durable Execution 断点续跑**（`src/xclaw/pipeline/heartbeat.py`）：
  - 将每步状态写入 `pipeline_runs` 与 `checkpoints` 表
  - 支持进程异常中断后通过 `run_id` 从最后成功 Checkpoint 无损恢复，不重复调 L2 模型、不重复发简报
- [ ] **CLI 命令**：`xclaw digest`、`xclaw run-heartbeat`、`xclaw resume <run_id>`
- **阶段验收标准（DoD）**：完整跑通 `collect -> L0 -> L1 -> L2 -> digest` 管道；模拟 L2 阶段中途强杀进程后，执行 `resume` 能跳过已完成条目并无缝续跑。

---

### Stage 4（第 4 周）：混合检索 Agentic RAG + 飞书长连接闭环 ⬜ 待开始
- [ ] **混合检索引擎升级**（`src/xclaw/storage/retrieval.py`）：
  - 集成 `sqlite-vec` 向量表，与 `FTS5` BM25 并行召回
  - 实现 **RRF（Reciprocal Rank Fusion）** 融合排序 + **时间衰减因子（Time Decay）** + 用户反馈加权
- [ ] **Agentic Multi-hop RAG 与强溯源**（`src/xclaw/agent/rag.py`）：
  - Query 改写与多子查询拆解（支持跨时间对比类问题）
  - 证据不足时自动触发二次检索或联网工具补全
  - **Citation Grounding 校验器**：强制答案内联 `[doc-xxxx]` 引用并校验引用 ID 真实存在于检索证据中
- [ ] **飞书 WebSocket 机器人与交互卡片**（`src/xclaw/channels/feishu.py`）：
  - 基于 `lark-oapi` 长连接模式，无需公网 IP 实时接收私聊/群聊追问
  - 早报/高分情报以飞书交互卡片推送，支持点击 **「👍 很赞」「👎 降权」「🔍 展开深挖」** 按钮
  - 点击回调写入 `feedback_events` 表，实时反哺后续 L1 初筛偏好与检索重排
- [ ] **CLI 命令**：`xclaw serve`（同时启动飞书长连接与后台 Heartbeat 调度）
- **阶段验收标准（DoD）**：手机飞书收到结构化早报卡片；点击「展开深挖」或直接回复追问，Agent 调用多跳 RAG 返回带原文引用 ID 的深度回答；点赞/点踩后数据库反馈表实时入库并影响下一轮 L1 打分。

---

### Stage 5（第 5 周）：可观测性 Trace 看板 + 双轨 Eval 自动化评测 ⬜ 待开始
- [ ] **轻量可观测 Web 看板**（`src/xclaw/observability/`）：
  - 基于 FastAPI + 单页 HTML/HTMX 提供只读看板：查看漏斗过滤比例、Trace 调用树、每阶段耗时、模型 Token/费用统计、知识库文档浏览
- [ ] **Track A：情报漏斗评测集**（`evals/run_triage_eval.py`）：
  - 构造 120~150 条标注数据（高价值 / 重复报道 / 水文噪音）
  - 量化对比：无漏斗直出 L2 vs `L0+L1+L2` 三级漏斗的 **重复归并准确率、高价值召回率（Recall）、精确率（Precision）、Token 总成本降幅（%）**
- [ ] **Track B：知识库 Agentic RAG 评测集**（`evals/run_rag_eval.py`）：
  - 构造 40~50 道单跳事实题、多跳综合题、时序演进对比题
  - 消融对比 `Naive Vector RAG` vs `Hybrid (BM25+Vec+RRF)` vs `Agentic Multi-hop RAG` 的 **Recall@5、MRR、Citation Precision、Faithfulness**
- **阶段验收标准（DoD）**：一键运行两条评测脚本，自动输出 Markdown 对比报告并沉淀到 `docs/benchmark.md`，为简历和面试提供一手真实数据。

---

### Stage 6（第 6 周）：工程打磨、一键部署与面试包装 ⬜ 待开始
- [ ] 补全核心模块单元测试与异步集成测试（目标核心链路覆盖率 >= 80%）
- [ ] 提供 `Dockerfile` 与 `docker-compose.yml`，支持一键冷启动演示
- [ ] 整理 `README.md` 架构图、Design Trade-offs、Benchmark 实验表格与 1 分钟 Demo 录屏 GIF
- [ ] 提炼简历 STAR  bullet points 与面试追问演练清单（沉淀至 `docs/learn.md`）

---

## 5. 预期简历量化指标目标（Stage 5 跑出实测值后替换）

- **情报漏斗降本**：引入 L0 语义聚类去重 + L1 轻量模型路由后，过滤约 `70%~80%` 噪音与重复报道，日均 Token 成本较全量旗舰模型方案降低 `XX%`，高价值内容召回率保持 `>= 90%`。
- **知识库检索质量**：相比纯向量 Naive RAG，`FTS5 + sqlite-vec` 混合检索 + Agentic 多跳改写使多跳问答 `Recall@5` 提升 `XX%`，引用溯源准确率达到 `XX%`。
- **系统可靠性**：通过 SQLite Checkpoint + URL Hash 幂等约束，异常中断恢复成功率 `100%`，重复入库/重复推送率为 `0`。
