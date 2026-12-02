# Xclaw 源码详解与面试学习手册（Learn Guide）

> **用途**：随着项目分阶段推进，逐模块拆解 **「为什么这样设计 → 核心代码怎么写 → 底层原理是什么 → 面试官会怎么追问」**。\
> 建议每完成一个阶段，对照对应章节手过一遍源码，并尝试合上文档用自己的话讲出其中的 Trade-off。

---

## 目录
- [Stage 1：工程骨架、并发采集、SQLite WAL/FTS5 与双写知识库](#stage-1工程骨架并发采集sqlite-walfts5-与双写知识库)（✅ 已完成，详解已沉淀）
- [Stage 2：手写异步 Agent Runtime、LLM 路由与 MCP 工具层](#stage-2手写异步-agent-runtime-llm-路由与-mcp-工具层)（⬜ 待开发后补充）
- [Stage 3：三级控本漏斗（L0/L1/L2）与 Heartbeat 断点续跑](#stage-3三级控本漏斗l0l1l2与-heartbeat-断点续跑)（⬜ 待开发后补充）
- [Stage 4：混合检索 Agentic RAG、强溯源与飞书长连接闭环](#stage-4混合检索-agentic-rag强溯源与飞书长连接闭环)（⬜ 待开发后补充）
- [Stage 5：可观测 Trace 看板与双轨自动化 Eval 评测体系](#stage-5可观测-trace-看板与双轨自动化-eval-评测体系)（⬜ 待开发后补充）
- [Stage 6：工程化打包与简历 STAR 面试话术库](#stage-6工程化打包与简历-star-面试话术库)（⬜ 待开发后补充）

---

# Stage 1：工程骨架、并发采集、SQLite WAL/FTS5 与双写知识库

## 1.1 现代 Python 工程化布局与配置管理

**涉及文件**：`pyproject.toml`、`.python-version`、`src/xclaw/config.py`

### 为什么要采用 `src/` 布局 + `uv` + `Pydantic Settings`？
1. **`src/xclaw/` 布局**：防止在项目根目录直接运行 `pytest` 时，Python 误导入未安装的本地源码目录而掩盖打包路径错误；配合 `pyproject.toml` 中的 `hatchling` 构建配置与 `[project.scripts]`，可以直接生成标准命令行入口 `xclaw`。
2. **锁定 `.python-version`（3.13）**：避免环境默认切到过新（缺少预编译 C/Rust wheel，如 `pydantic-core`、`sqlite-vec`）或过旧的解释器版本，保证跨机器可复现。
3. **可选依赖分层（`optional-dependencies`）**：在 `pyproject.toml` 里把 `llm`、`feishu`、`vec` 拆成 extras，核心采集与存储层零重型依赖，既加快 CI/测试启动，也体现清晰的模块边界。
4. **强类型配置（`src/xclaw/config.py`）**：
   * 继承 `pydantic_settings.BaseSettings`，通过 `env_prefix="XCLAW_"` 自动把 `.env` 和环境变量绑定到强类型字段（如 `XCLAW_DATA_DIR` -> `settings.data_dir: Path`）。
   * 相比到处手写 `os.getenv()`，启动时即可自动校验类型和默认值，避免运行到一半才因类型错误崩溃。
   * `config/sources.yaml` 经由 `SourcesFile.model_validate(raw)` 校验，保证信源配置写错字段时能立刻给出精确报错。

---

## 1.2 幂等采集与 URL 归一化去重原理

**涉及文件**：`src/xclaw/models.py`（`normalize_url`、`compute_url_hash`、`RawItem`）

### 为什么不能直接拿原始 URL 做数据库唯一索引？
真实互联网抓取中，**同一篇文章经常带着不同的 URL 壳子重复出现**：
* 大小写不同：`HTTPS://Example.com/post` vs `https://example.com/post`
* 尾斜杠不同：`/posts/agent-memory/` vs `/posts/agent-memory`
* 追踪参数不同：`?utm_source=twitter&utm_medium=rss` vs `?utm_source=hn`
* Query 参数顺序不同：`?b=2&a=1` vs `?a=1&b=2`

### Xclaw 的解决思路（源码逻辑拆解）
在 `src/xclaw/models.py` 中：
1. `normalize_url(raw_url)` 使用标准库 `urllib.parse` 拆解 URL：
   * 协议（`scheme`）与域名（`netloc`）统一小写；
   * 路径去掉多余尾斜杠；
   * 过滤掉 `utm_*`、`fbclid`、`gclid`、`spm`、`ref_src` 等追踪参数，并将剩余参数按 key 排序后重组；
   * 丢弃页面内锚点（`fragment`，即 `#section`）。
2. `compute_url_hash(url)` 对归一化后的 URL 计算 **SHA-256 哈希**，作为 `raw_items.url_hash` 的 `UNIQUE` 唯一键。
3. 入库时在 `db.py` 使用 `INSERT OR IGNORE INTO raw_items (...)`：
   * 如果 `cur.rowcount == 1`，说明是首次入库的新条目；
   * 如果 `cur.rowcount == 0`，说明已存在，直接跳过写入 Vault，实现**天然幂等**（`xclaw collect` 连跑 10 次也不会产生重复数据）。

> **延伸思考**：URL 归一化属于 **L0 精确去重**；但如果同一篇 arXiv 论文被 5 家科技博客分别转载（URL 完全不同），就需要 **Stage 3 的 L0 语义聚类去重**（Embedding 余弦相似度）来归并。

---

## 1.3 SQLite WAL 模式与 FTS5 全文检索底层机制

**涉及文件**：`src/xclaw/storage/db.py`

### 1. 为什么开启 `PRAGMA journal_mode = WAL`？
SQLite 默认的回滚日志模式（Rollback Journal）在写事务时会锁住整个数据库文件，导致读操作阻塞。\
开启 **WAL（Write-Ahead Logging）** 后：
* 写操作先追加到 `-wal` 文件，**读与写可以并发执行、互不阻塞**；
* 配合 `PRAGMA busy_timeout = 5000` 和上下文管理器 `with self.connect() as conn:`（自动 `commit` / 异常 `rollback`），非常适合本项目的架构：后台 Heartbeat 定时写入采集数据，同时前端飞书机器人/CLI 并发检索知识库。
* `PRAGMA foreign_keys = ON` 必须在**每次新建连接时显式开启**（SQLite 默认关闭外键约束检查），这样删除某篇 `document` 时才会自动级联清理对应的 `chunks`。

### 2. 一次性设计好 10 张表的全局观
尽管 Stage 1 只用到了 `sources`、`raw_items`、`documents`、`chunks`、`chunks_fts`、`pipeline_runs`，但 Schema 已提前为后续阶段预留了完整主线：
* `clusters` → Stage 3 的 L0 语义聚类簇
* `feedback_events` → Stage 4 的飞书 👍/👎 反馈闭环
* `checkpoints` → Stage 3 的 Durable Execution 断点续跑
* `traces` → Stage 2 & Stage 5 的 LLM Token 账单与全链路耗时审计

### 3. FTS5 外部内容表（External Content Table）与自动触发器
看 `db.py` 中 `chunks_fts` 的建表语句：
```sql
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    content, title, tags,
    content='chunks',
    content_rowid='id',
    tokenize='unicode61'
);
```
这里有两个很值得在面试里讲出来的工程细节：
* **不重复存正文（省空间）**：通过 `content='chunks'` 和 `content_rowid='id'`，FTS5 虚拟表只存**倒排索引（Inverted Index）**，不再复制一份完整文本。
* **靠触发器保证强一致**：写了 `chunks_ai`（INSERT）、`chunks_ad`（DELETE）、`chunks_au`（UPDATE）三个 SQLite Trigger，业务代码只要正常增删改 `chunks` 表，倒排索引就自动保持同步，不会出现“主表删了但索引还能搜出来”的脏数据。
* **BM25 排序冷知识**：SQLite 的 `bm25(chunks_fts)` 返回的是**负数**（越小越相关，例如 `-8.5` 比 `-2.1` 更相关），所以查询里用的是 `ORDER BY rank`（升序）而不是 `DESC`！

> **已知待优化点**：当前 `search_fts` 直接透传用户查询，未处理 `-`、`"` 等 FTS5 特殊字符，且默认 `unicode61` 对中文长句分词较弱，已登记在 [`docs/fix.md`](fix.md) 的 `FIX-001`。

---

## 1.4 异步并发采集、背压控制与可测试性设计

**涉及文件**：`src/xclaw/collectors/`（`base.py`、`arxiv.py`、`github.py`、`rss.py`、`registry.py`）

### 1. 策略模式 + 注册表解耦
* 所有采集器继承统一抽象基类 `BaseCollector`，只暴露一个异步方法：`async def fetch(source, client) -> list[RawItem]`。
* `CollectorRegistry` 将 `SourceType` 映射到具体实现，新增一种情报源（如 HackerNews、知乎、Reddit）时，只需要加一个子类并注册，**完全不改调度与入库代码**（开闭原则）。
* RSS/Atom 解析选用标准库 `xml.etree.ElementTree` 而非老牌 `feedparser`，规避了 Python 3.13 移除 `cgi` 标准库引起的历史兼容坑，同时兼容 RSS 2.0 `<item>` 和 Atom 1.0 `<entry>`。

### 2. 并发采集与背压限流（`asyncio.Semaphore`）
在 `registry.py` 的 `run_collection` 中：
* 复用同一个 `httpx.AsyncClient`（共享 TCP 连接池与 TLS 会话，比每次请求新建 Client 快很多）。
* 使用 `asyncio.Semaphore(max_concurrency)` 控制最大并发采集数，防止信源扩展到几十个时瞬间把本机句柄打满或被远端封 IP。
* 每个源的采集包裹在独立的 `try/except` 中，**单个信源超时或报错只会记录到该源的 `CollectionStats.error`，不会拖垮整个批次的其余信源**。

### 3. 依赖注入实现 0 毫秒离线单元测试
为什么 `fetch` 和 `run_collection` 都允许传入外部 `client: httpx.AsyncClient`？
* 生产环境不传 `client`，由 `run_collection` 内部创建真实网络客户端；
* 测试环境（`tests/test_collectors.py`）传入 `httpx.AsyncClient(transport=httpx.MockTransport(handler))`，直接拦截发往 arXiv / GitHub / RSS 的 HTTP 请求并返回本地 Fixture XML/JSON。
* 好处：**单测 0.13 秒跑完、不依赖外网、不受第三方 API 波动影响、100% 确定性复现**。

---

## 1.5 双写知识库与段落边界重叠分块

**涉及文件**：`src/xclaw/storage/vault.py`

### 1. 为什么要做「Markdown Vault + SQLite」双写？
* **Markdown（带 YAML Frontmatter）**：人类可读、可直接用 Obsidian 打开浏览和手动编辑、不怕数据库锁死（Local-first 理念）。
* **SQLite**：机器可高速检索、支持结构化过滤（按时间/来源/标签）、事务安全、支持 FTS5 和后续 `sqlite-vec` 向量召回。
* 两边通过确定性 `doc_id = f"doc-{item.url_hash[:12]}"` 与 `vault_path` 双向关联。

### 2. 文本分块（`chunk_text`）的工程细节
很多入门项目直接 `text[i:i+500]` 硬切，容易把一句话或一个公式拦腰截断。\
`vault.py` 中的 `chunk_text(text, max_chars=800, overlap=100)` 做了两层优化：
1. **优先按空行段落边界合并**：尽量保持完整自然段在一个 Chunk 内；
2. **滑动窗口 Overlap（重叠 100 字符）**：当段落切换或超长段落被切分时，把上一个 Chunk 尾部少量字符带入下一个 Chunk，避免关键实体和结论刚好卡在切分点上导致检索漏召回。

---

## 1.6 Stage 1 面试高频追问 Q&A（自测清单）

> 试着合上上面的解析，自己回答下面 5 个问题：

1. **Q：为什么你的 Agent 知识库选 SQLite（FTS5 + sqlite-vec）而不是 Milvus / Pinecone / Elasticsearch？**
   * **参考要点**：明确场景定位是**个人/小团队本地优先（Local-first）知识库**（数据量在万~十万级 Chunk）。SQLite 单文件零运维、支持 WAL 读写并发，同时承载业务状态机（Checkpoint/Trace）+ 关系过滤 + BM25 + 向量检索，避免了多库分布式事务一致性的复杂度；同时在代码层抽象了检索接口，未来规模扩展到百万级以上可平滑替换底层存储。
2. **Q：定时采集任务如果中途崩溃或者被重复触发，怎么保证不产生脏数据和重复入库？**
   * **参考要点**：三层保障——(1) URL 归一化（去追踪参数、统一大小写/尾斜杠、Query 排序）+ SHA-256 唯一索引；(2) `INSERT OR IGNORE` 幂等写入 + SQLite 事务回滚；(3) `doc_id` 基于 `url_hash` 确定性生成，Markdown 文件覆写与 `documents` Upsert 均幂等；(4) Stage 3 进一步叠加 `pipeline_runs` / `checkpoints` 断点续跑。
3. **Q：SQLite FTS5 的倒排索引怎么保证和主表数据一致？BM25 分数怎么排序？**
   * **参考要点**：使用 External Content Table（`content='chunks'`）避免正文冗余存储，配合 `AFTER INSERT/UPDATE/DELETE` 三个 Trigger 实现原子事务级同步；FTS5 的 `bm25()` 返回值越小（越负）相关性越高，因此按升序 `ORDER BY rank` 排列。
4. **Q：你们采集多个外部网站时怎么控制并发、防止单点失败，又怎么写单元测试？**
   * **参考要点**：复用 `httpx.AsyncClient` 连接池 + `asyncio.Semaphore` 限流 + 单源异常隔离（返回 `CollectionStats` 汇总状态）；测试上通过依赖注入 `httpx.MockTransport` 构造离线 Fixture，不依赖外网也能完整覆盖解析、并发与幂等重跑逻辑。
5. **Q：当前 Stage 1 还有哪些你自己发现的不足和改进计划？**
   * **参考要点**：主动说出 `docs/fix.md` 里的真实问题（如 FTS5 特殊字符转义与中文分词、arXiv 查询语法与 429 退避重试、GitHub 单仓错误隔离与 ETag 缓存、Inbox 与 Notes 索引分层），能主动暴露并规划修复方案在面试中非常加分！

---

# Stage 2：手写异步 Agent Runtime、LLM 路由与 MCP 工具层
> ⬜ *待 Stage 2 开发完成后，将在此补充以下内容：*
> - 2.1 手写异步 `AgentLoop` 状态机与 Tool Calling 协议细节
> - 2.2 `ModelRouter` 大小模型路由、指数退避与 Token 成本追踪原理
> - 2.3 Context Engineering：超长 Tool Output 折叠压缩与按需回查
> - 2.4 MCP Client 接入原理与动态工具 Schema 映射
> - 2.5 Stage 2 面试高频追问 Q&A

---

# Stage 3：三级控本漏斗（L0/L1/L2）与 Heartbeat 断点续跑
> ⬜ *待 Stage 3 开发完成后，将在此补充以下内容：*
> - 3.1 L0 Embedding 余弦相似度聚类去重算法与阈值选择
> - 3.2 L1 轻量模型结构化打分（Prompt 设计 + 反馈 Few-shot 注入）
> - 3.3 L2 关联历史知识库做对比式深度研读（RAG-before-Synthesis）
> - 3.4 Durable Execution：基于 SQLite Checkpoint 的断点续跑状态机
> - 3.5 Stage 3 面试高频追问 Q&A

---

# Stage 4：混合检索 Agentic RAG、强溯源与飞书长连接闭环
> ⬜ *待 Stage 4 开发完成后，将在此补充以下内容：*
> - 4.1 为什么 Hybrid（BM25 + Dense Vector）+ RRF 融合优于单一检索？
> - 4.2 时间衰减函数（Time Decay）与用户反馈加权公式推导
> - 4.3 Agentic Multi-hop RAG 与 Citation Grounding 幻觉校验机制
> - 4.4 飞书 WebSocket 长连接与交互卡片异步回调闭环
> - 4.5 Stage 4 面试高频追问 Q&A

---

# Stage 5：可观测 Trace 看板与双轨自动化 Eval 评测体系
> ⬜ *待 Stage 5 开发完成后，将在此补充以下内容：*
> - 5.1 Agent 可观测性设计（Span / Trace / Token 账单）
> - 5.2 Track A 情报漏斗评测方法论（去重准确率、Recall/Precision、控本消融）
> - 5.3 Track B RAG 评测指标详解（Recall@K、MRR、Citation Precision、Faithfulness）
> - 5.4 从 Eval Bad Cases 反推系统优化的真实案例复盘

---

# Stage 6：工程化打包与简历 STAR 面试话术库
> ⬜ *待 Stage 6 开发完成后，将在此补充以下内容：*
> - 6.1 简历项目描述（STAR 法则 + 量化成果）
> - 6.2 3 分钟现场演示 Demo 脚本与常见压力追问应对
