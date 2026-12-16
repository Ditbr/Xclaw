# Xclaw 评测基准报告

**确定性离线基准评测。** 使用虚构固件数据与本地确定性模拟 Provider，全部指标与 Token 估算完全可复现；实际墙钟耗时随宿主机性能变化，API 费用为 \$0（未调用真实在线接口）。真实语料在线评测详见文末「[真实生产语料在线 RAG 评测](#真实生产语料在线-rag-评测真实模型--llm-as-a-judge)」。

## Track A — 情报筛选漏斗（Triage Funnel）

共 120 篇原始报告，开启 L0 语义聚类去重。L0 合并 26 篇重复报告，L1 粗筛过滤 59 篇低相关报告，0 篇评分失败。

| 指标 | 全量直通 L2（基线） | L0 + L1 + 入选 L2 |
| --- | ---: | ---: |
| 重复对精确率（Duplicate pairwise precision） | 0.0% | 88.2% |
| 重复对召回率（Duplicate pairwise recall） | 0.0% | 100.0% |
| 重复对 F1（Duplicate pairwise F1） | 0.0% | 93.8% |
| 高价值事件精确率（High-value event precision） | 36.8% | 94.3% |
| 高价值事件召回率（High-value event recall） | 100.0% | 94.3% |
| 高价值事件 F1（High-value event F1） | 53.8% | 94.3% |
| 高价值条目精确率（High-value item precision） | 50.0% | 94.3% |
| 高价值条目召回率（High-value item recall） | 100.0% | 55.0% |
| 高价值条目 F1（High-value item F1） | 66.7% | 69.5% |
| 噪声拦截率（Noise rejection） | 0.0% | 96.7% |
| 进入 L2 的报告数 | 120 | 35 |
| L0/L1 消耗 Token | 0 | 36,736 |
| 预计 L2 输入 Token | 68,637 | 20,461 |
| 预计 L2 输出 Token | 60,000 | 17,500 |
| 总 Token 消耗 | 128,637 | 74,697 |
| 已知成本小计（USD） | 0.000000 | 0.000000 |
| 未定价调用数（含预计 L2） | 0 | 0 |
| Token 降幅 | — | **41.9319%** |
| 成本降幅 | — | — |
| 截至 L2 入选的墙钟耗时（ms） | — | 310.9 |

说明：高价值事件召回率只要同一事件至少有一篇代表报告入选即计入命中；条目召回率衡量单篇报告的留存比例；边界样本按噪声统计。基线为每篇报告单独成簇。为避免生产环境单次 L2 上限截断对比，漏斗评测采用固件画像与覆盖全样本的单批次配置。

L2 预计消耗按每次调用 500 Token 提示词预算 + 条目元数据估算 + 500 Token 输出预算计算，不包含实际 L2 请求、历史上下文查询与 L2 墙钟耗时。在线模式下 L0/L1 采用接口上报用量，离线模拟 Provider 按每 4 字节 UTF-8 折合 1 Token（向上取整并叠加消息开销）估算。

### 坏例分析（Bad Cases）

**漏召回的高价值事件（2 篇）**

- `triage-029` · VaultPrune preserves memory sources across summary rebuilds — 判定超出当前画像核心主题
- `triage-044` · ScopeLock: Session-local preferences for agent memory — 聚类时合并入另一篇代表报告

**误送入 L2 的非相关报告（2 篇）**

- `triage-120` · MCP tool routing sample app adds a second weather endpoint — 命中核心关键词且包含集成测试描述
- `triage-072` · Vector retrieval optimization for game collision meshes — 命中向量检索关键词且附带基准测试数据

## Track B — 知识库 RAG（离线基准）

共 45 道评测题、20 个已索引分块，检索参考时钟冻结在 `2025-08-29`。

单跳策略共享相同的关键词改写并最多返回 5 篇不同笔记；Agentic 多跳 RAG 每次查询最多拉取 5 篇、两跳合计最多使用 10 篇证据参与合成。「全证据召回（Full evidence）」按送入合成阶段的证据统计，「全证据 @5」则在同一 top-5 预算下做公平对比；MRR 按候选列表中首个标准答案笔记的倒数排名计算。

「引用精确率（Citation precision）」为答案中不同引用 ID 存在于检索证据中的平均比例，无引用答案在两项引用指标上均计 0 分；「零幻觉引用（Zero-hallucination citations）」要求至少包含 1 个已验证 ID 且不含任何无效 ID；「关键事实覆盖率（Key-fact coverage）」基于归一化短语匹配，衡量答案信息完整度，与引用合法性相互独立。

离线引用校验修复共触发 10 次（模拟桩会在确定性子集的初始 Agentic 草稿中故意注入无效引用 ID，最终评分仅统计修复后的终稿）。

### 总体对比（45 题）

| 策略 | 题数 | Recall@5 | MRR | 全证据召回 | 全证据 @5 | 引用精确率 | 零幻觉引用 | 关键事实覆盖率 | 平均跳数 | 平均耗时 (ms) | 平均 Token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 45 | 99.3% | 0.926 | 96.7% | 96.7% | 100.0% | 100.0% | 71.1% | 1.00 | 4.3 | 1,001 |
| BM25 Only | 45 | 98.1% | 0.919 | 93.3% | 93.3% | 100.0% | 100.0% | 71.1% | 1.00 | 2.8 | 802 |
| Hybrid（RRF + 时间衰减） | 45 | 98.9% | 0.876 | 96.7% | 96.7% | 100.0% | 100.0% | 71.1% | 1.00 | 4.8 | 1,000 |
| Agentic 多跳 RAG | 45 | 99.3% | 0.876 | 100.0% | 96.7% | 100.0% | 100.0% | 71.1% | 1.67 | 10.3 | 2,934 |

### 单跳题（Single hop，15 题）

| 策略 | 题数 | Recall@5 | MRR | 全证据召回 | 全证据 @5 | 引用精确率 | 零幻觉引用 | 关键事实覆盖率 | 平均跳数 | 平均耗时 (ms) | 平均 Token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 15 | 100.0% | 0.811 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 4.2 | 955 |
| BM25 Only | 15 | 100.0% | 0.833 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 2.6 | 635 |
| Hybrid（RRF + 时间衰减） | 15 | 100.0% | 0.772 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 4.8 | 960 |
| Agentic 多跳 RAG | 15 | 100.0% | 0.772 | — | — | 100.0% | 100.0% | 80.0% | 1.00 | 7.0 | 2,260 |

### 多跳题（Multi hop，15 题）

| 策略 | 题数 | Recall@5 | MRR | 全证据召回 | 全证据 @5 | 引用精确率 | 零幻觉引用 | 关键事实覆盖率 | 平均跳数 | 平均耗时 (ms) | 平均 Token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 15 | 97.8% | 1.000 | 93.3% | 93.3% | 100.0% | 100.0% | 68.9% | 1.00 | 4.7 | 1,023 |
| BM25 Only | 15 | 97.8% | 1.000 | 93.3% | 93.3% | 100.0% | 100.0% | 68.9% | 1.00 | 3.3 | 880 |
| Hybrid（RRF + 时间衰减） | 15 | 100.0% | 0.922 | 100.0% | 100.0% | 100.0% | 100.0% | 68.9% | 1.00 | 4.7 | 1,020 |
| Agentic 多跳 RAG | 15 | 97.8% | 0.922 | 100.0% | 93.3% | 100.0% | 100.0% | 68.9% | 2.00 | 12.6 | 2,986 |

### 时序演进题（Temporal evolution，15 题）

| 策略 | 题数 | Recall@5 | MRR | 全证据召回 | 全证据 @5 | 引用精确率 | 零幻觉引用 | 关键事实覆盖率 | 平均跳数 | 平均耗时 (ms) | 平均 Token |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 15 | 100.0% | 0.967 | 100.0% | 100.0% | 100.0% | 100.0% | 64.4% | 1.00 | 4.0 | 1,025 |
| BM25 Only | 15 | 96.7% | 0.922 | 93.3% | 93.3% | 100.0% | 100.0% | 64.4% | 1.00 | 2.6 | 892 |
| Hybrid（RRF + 时间衰减） | 15 | 96.7% | 0.933 | 93.3% | 93.3% | 100.0% | 100.0% | 64.4% | 1.00 | 4.9 | 1,021 |
| Agentic 多跳 RAG | 15 | 100.0% | 0.933 | 100.0% | 100.0% | 100.0% | 100.0% | 64.4% | 2.00 | 11.3 | 3,556 |

### 坏例检查

**Naive Vector RAG** — 1 处证据遗漏、22 题事实集不完整、0 次引用失效。

- `rag-30` · 飞书投递重试后如何对投票去重，以及有界反馈如何与时间加权排序协同？— 缺失证据 `note-hybrid-decay`，缺失事实：`unique constraint`、`bounded recency factor`。
- `rag-26` · FTS5 索引了哪些字段、向量回填按何顺序执行、混合检索如何避免重复笔记？— 缺失事实：`title, tags, and chunk text`、`deduplicating by document`。
- `rag-38` · 早期飞书接入如何处理重试去重，以及后续反馈排序器如何使用有效投票？— 缺失事实：`durable event key`、`bounded tanh multiplier`。

**BM25 Only** — 2 处证据遗漏、22 题事实集不完整、0 次引用失效。

- `rag-30` · 飞书投票去重与有界反馈时间排序 — 缺失证据 `note-hybrid-decay`，缺失事实：`unique constraint`、`bounded recency factor`。
- `rag-44` · 初版时序混合排序器冻结了什么，后续 RAG 评测在历史对比中校验了什么？— 缺失证据 `note-hybrid-decay`，缺失事实：`as-of clock`。
- `rag-26` · FTS5 索引字段、向量回填顺序与混合检索去重 — 缺失事实：`title, tags, and chunk text`、`deduplicating by document`。

**Hybrid（RRF + 时间衰减）** — 1 处证据遗漏、22 题事实集不完整、0 次引用失效。

- `rag-44` · 初版时序混合排序器与历史对比校验 — 缺失证据 `note-hybrid-decay`，缺失事实：`as-of clock`。
- `rag-26` · FTS5 索引字段、向量回填顺序与混合检索去重 — 缺失事实：`title, tags, and chunk text`、`deduplicating by document`。
- `rag-30` · 飞书投票去重与有界反馈时间排序 — 缺失事实：`unique constraint`、`bounded tanh multiplier`。

**Agentic 多跳 RAG** — 0 处证据遗漏、22 题事实集不完整、0 次引用失效。

- `rag-26` · FTS5 索引字段、向量回填顺序与混合检索去重 — 缺失事实：`title, tags, and chunk text`、`deduplicating by document`。
- `rag-30` · 飞书投票去重与有界反馈时间排序 — 缺失事实：`unique constraint`、`bounded tanh multiplier`。
- `rag-38` · 飞书重试去重与反馈排序器 — 缺失事实：`durable event key`、`bounded tanh multiplier`。

## Track C — Agent 工具调用与安全护栏

基于隔离的 SQLite 与 Vault 固件，使用脚本化模型响应及模拟 DNS/HTTP，实测生产级飞书路由、URL 校验、日程调度引擎与 Agent 工具调用轨迹。

| 分类 | 用例数 | 通过数 | 通过率 |
| --- | ---: | ---: | ---: |
| 合计（Overall） | 34 | 34 | 100.0% |
| `ssrf_guardrails`（SSRF 防护） | 7 | 7 | 100.0% |
| `url_and_post_parsing`（链接与富文本解析） | 5 | 5 | 100.0% |
| `admin_isolation`（管理员权限隔离） | 10 | 10 | 100.0% |
| `schedule_engine`（调度引擎） | 7 | 7 | 100.0% |
| `agent_trajectories`（Agent 多工具轨迹） | 5 | 5 | 100.0% |

### 用例明细

| 用例 ID | 结果 |
| --- | --- |
| `ssrf-ipv4-loopback` | 通过 |
| `parsing-cjk-agent-route` | 通过 |
| `admin-open-bind` | 通过 |
| `schedule-once-local` | 通过 |
| `agent-fresh-search-prompt` | 通过 |
| `ssrf-ipv6-loopback` | 通过 |
| `parsing-bare-url-archive` | 通过 |
| `admin-open-disable` | 通过 |
| `schedule-daily-same-day` | 通过 |
| `agent-finalize-after-tool` | 通过 |
| `ssrf-link-local` | 通过 |
| `parsing-rich-text-post` | 通过 |
| `admin-configured-bind` | 通过 |
| `schedule-daily-rollover` | 通过 |
| `agent-read-url-read-only` | 通过 |
| `ssrf-private-ipv4` | 通过 |
| `parsing-locale-wrapped-post` | 通过 |
| `admin-configured-disable` | 通过 |
| `schedule-weekly-rollover` | 通过 |
| `agent-memory-after-clear` | 通过 |
| `ssrf-file-scheme` | 通过 |
| `parsing-markdown-ingest` | 通过 |
| `admin-configured-add` | 通过 |
| `schedule-past-once` | 通过 |
| `agent-invalid-github-repo` | 通过 |
| `ssrf-redirect-loopback` | 通过 |
| `admin-guest-bind-denied` | 通过 |
| `schedule-invalid-weekday` | 通过 |
| `ssrf-public-https` | 通过 |
| `admin-guest-disable-denied` | 通过 |
| `schedule-invalid-clock` | 通过 |
| `admin-guest-add-denied` | 通过 |
| `admin-guest-status` | 通过 |
| `admin-guest-list` | 通过 |

---

## 真实生产语料在线 RAG 评测（真实模型 + LLM-as-a-Judge）

> **评测日期**：`2026-12-13` · **语料规模**：125 篇真实生产笔记（`2,201` 个索引分块、`BAAI/bge-m3` 向量、只读 SQLite WAL 快照）· **生成与裁判模型**：`deepseek-flash`（Judge 调用记入独立 `judge-*` Run ID，不污染各策略 Token 与延迟指标）· **题集**：18 道中英双语题（单跳 6 题、多跳 6 题、时序演进 6 题；含 12 道英文与 6 道中文跨语种查询，覆盖英文 arXiv、GitHub Releases 与技术博客笔记）· **冻结时钟**：`2026-12-13`。

```bash
uv run --no-sync xclaw eval rag --mode live \
  --db data/xclaw.db \
  --questions live_rag_eval.jsonl \
  --as-of 2026-12-13 \
  --judge \
  --output live-rag-benchmark.md
```

### 总体对比（18 道真实语料双语题）

| 策略 | 题数 | Recall@5 | MRR | 全证据召回 | 全证据 @5 | 引用精确率 | 零幻觉引用 | 关键事实覆盖率 | 平均跳数 | 平均耗时 (ms) | 平均 Token | 忠实度 | Judge 正确率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Naive Vector RAG | 18 | 97.2% | 0.917 | 91.7% | 91.7% | 94.4% | 94.4% | 75.9% | 1.00 | 11,424.5 | 2,827 | 99.6% | 91.2% |
| BM25 Only | 18 | 94.4% | 0.861 | 91.7% | 91.7% | 88.9% | 88.9% | 52.3% | 1.00 | 8,164.0 | 2,522 | 96.8% | 64.8% |
| Hybrid（RRF + 时间衰减） | 18 | 97.2% | 0.872 | 91.7% | 91.7% | 100.0% | 100.0% | 57.9% | 1.00 | 12,587.5 | 2,930 | 99.6% | 71.1% |
| **Agentic 多跳 RAG** | 18 | **97.2%** | **0.972** | **100.0%** | 91.7% | **100.0%** | **100.0%** | **77.3%** | 1.83 | 25,516.6 | 8,498 | 98.1% | **97.1%** |

### 分题型明细（Judge 正确率 / 全证据召回或引用有效率）

| 题型（每类 6 题） | Naive Vector | BM25 Only | Hybrid（RRF + 衰减） | Agentic 多跳 |
| --- | :---: | :---: | :---: | :---: |
| **单跳题**（Judge 正确率 / 引用有效率） | 95.0% / 83.3% | 79.3% / 83.3% | 81.7% / 100.0% | **96.7%** / **100.0%** |
| **多跳题**（Judge 正确率 / 全证据召回） | 89.2% / 100.0% | 51.7% / 100.0% | 54.2% / 100.0% | **95.3%** / **100.0%** |
| **时序演进题**（Judge 正确率 / 全证据召回） | 89.5% / 83.3% | 63.3% / 83.3% | 77.5% / 83.3% | **99.2%** / **100.0%** |

### 关键发现与真实坏例分析

1. **文档级召回会掩盖分块碎片化问题（`live-09`、`live-17`）**：在真实多块笔记（125 篇共 2,201 分块）上，单跳 `BM25 Only` 与 `Hybrid` 的文档级召回率高达 `91.7%–100%`，但 LLM-as-a-Judge 正确率仅 **64.8%** 与 **71.1%**。坏例排查发现 BM25 频繁命中仅含 YAML Frontmatter 或标题的 `chunk_index=0` 分块，缺失正文技术细节；生成模型忠实于证据（`96.8%–99.6%`）并如实回答“证据不足”。**Agentic 多跳 RAG** 在第 1 跳识别出信息缺口，第 2 跳调用 `inspect_doc_ids` 读取完整笔记正文，将正确率拉升至 **97.1%**（时序题 **99.2%**），并实现 **100.0%** 全证据召回与 **100.0%** 零幻觉引用。
2. **跨语种与长跨度时序韧性（`live-18`）**：在一道对比 2025 年 4 月 `Qwen3` 与 2025 年 7 月 `Qwen3-Coder`（距冻结时钟 `2026-12-13` 约 17 个月）的中文提问中，`BM25 Only` 因中英词汇不匹配漏掉两篇标准笔记（正确率 `15.0%`），单跳 `Hybrid` 因时间衰减漏掉 `Qwen3-Coder`（`70.0%`）；`Agentic 多跳 RAG` 主动拆分双语子查询，完整召回两篇证据（全证据 `100%`、时序正确率 `99.2%`）。
3. **LLM-as-a-Judge 对精确子串匹配的互补价值（`live-07`、`live-11`）**：基于英文精确子串的 `Key-fact coverage` 仅给 Agentic RAG 打出 `77.3%`，原因是中文或意译回答将 `"prefix tree"` 表述为“前缀树”，或将 `"Model Runner V1 is removed"` 表述为 `"Model Runner V1 was removed"`。语义级 LLM-as-a-Judge 正确识别出其语义准确度达 **97.1%**，同时依然敏锐扣除了真实漏答项（如 `live-12` 漏答 `1,800 problems`）。
4. **延迟/成本权衡与下一步优化方向**：单跳 `Naive Vector RAG`（`BAAI/bge-m3`）是性价比极高的快速路径（正确率 **91.2%**、忠实度 **99.6%**、耗时 `11.4 s`、`2,827` Tokens）；`Agentic 多跳 RAG` 则以约 `2.2x` 延迟与 `3.0x` Token（`25.5 s`、`8,498` Tokens）换取复杂多跳与时序题上的 **100%** 全证据召回、**100%** 引用有效率与 **97.1%** 正确率。从 BM25/Hybrid 坏例中可直接得出高收益改进点：在分块索引前剥离 YAML Frontmatter（或增加父分块扩展），即可在不引入多跳延迟的前提下显著抬升单跳 Hybrid 效果。
