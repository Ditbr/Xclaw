# Xclaw 源码详解与面试学习手册（Learn Guide）

> **用途**：随着项目分阶段推进，逐模块拆解 **「为什么这样设计 → 核心代码怎么写 → 底层原理是什么 → 面试官会怎么追问」**。\
> 建议每完成一个阶段，对照对应章节手过一遍源码，并尝试合上文档用自己的话讲出其中的 Trade-off。

---

## 目录
- [Stage 1：工程骨架、并发采集、SQLite WAL/FTS5 与双写知识库](#stage-1工程骨架并发采集sqlite-walfts5-与双写知识库)（✅ 已完成，详解已沉淀）
- [Stage 2：手写异步 Agent Runtime、LLM 路由与 MCP 工具层](#stage-2手写异步-agent-runtimellm-路由与-mcp-工具层)（✅ 已完成）
- [Stage 3：三级控本漏斗（L0/L1/L2）与 Heartbeat 断点续跑](#stage-3三级控本漏斗l0l1l2与-heartbeat-断点续跑)（✅ 已完成）
- [Stage 4：混合检索 Agentic RAG、强溯源与飞书长连接闭环](#stage-4混合检索-agentic-rag强溯源与飞书长连接闭环)
- [Stage 5：可观测 Trace 看板与双轨自动化 Eval 评测体系](#stage-5可观测-trace-看板与双轨自动化-eval-评测体系)（✅ 已完成）
- [Stage 6：工程化打包与简历 STAR 面试话术库](#stage-6工程化打包与简历-star-面试话术库)（✅ 已完成）
- [Stage 7：飞书多模态助手、三轨评测与 ECS 验收](#stage-7飞书多模态助手三轨评测与-ecs-验收)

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

### 3. FTS5 中文检索与索引迁移（FIX-001）

写入 `chunks` 时，INSERT、UPDATE、DELETE 触发器在同一个 SQLite 事务里维护
`chunks_fts`。索引字段由 `fts_text()` 先做 NFC 规范化，再在汉字两侧插入空格，
让 `unicode61` 按字建立位置索引。搜索命中后通过 rowid 回查 `chunks` 返回原文。

`sanitize_fts_query()` 对输入执行同样的规范化，将词项用双引号包成字面短语，
并把词项内部的双引号转义。空白分开的短语形成隐式 AND，`tool-use` 交给分词器
处理成相邻的两个词，`OR` 作为普通词搜索。查询 `信息情报` 要求四个字按原顺序相邻，
可以命中「主动式信息情报」。查询「主动情报」不会跳过中间的「式信息」。单字也
可以查询，但高频单字的区分度较低。

旧版本的 `content='chunks'` 外部内容表依赖原始分词结果。初始化时会在事务内重建
FTS 表和触发器，从已有的 `chunks` 回填规范化索引。单独存储规范化后的索引字段
增加了一部分存储空间，同时保留了原始 Chunk 供展示。BM25 按分数升序排序，相关度更高的分数更小。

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

### 4. arXiv 的查询层与请求层（FIX-002）

分类组和词项组各自用 OR 连接，再用 AND 取交集。`keywords` 中的每个词项
获得自己的 `all:` 前缀，旧 `query` 里的显式字段和分组会保留。
同一采集器通过异步锁串行请求，含重试的每次请求都遵守至少三秒的间隔。
遇到 429、503 或瞬时网络错误才退避重试，并用 `Retry-After` 延长等待。
403 会直接报告状态和截断后的响应摘要，正常来源仍可在同一批次内入库。

### 5. GitHub 条件请求与 ETag 并发更新（FIX-003）

每个仓库独立请求并收集错误。上轮缓存的 ETag 随 `If-None-Match` 发送，
200 解析并入库，304 直接跳过响应解析。失败仓库保留旧 ETag，成功结果落库后才更新。
缓存以信源、仓库、分页大小、认证身份指纹和采集落盘模式为范围，切换到索引模式时
能重新取到需要落盘的条目。正确认证的条件请求收到 304 时，GitHub 不计主要速率限额。
[GitHub REST API 说明](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests)

`mark_source_fetched()` 在 `BEGIN IMMEDIATE` 建立写事务后读取、合并并更新
`sources.etag`。两个进程同时拿到不同仓库的新 ETag 时，后获得写锁的事务会读到
前一个事务已提交的 JSON，再合并自身结果。直接读取后覆盖整列会丢失另一个进程的
更新。网络请求在数据库事务外执行，等待远端响应时不会持有写锁。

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

### 3. 原始条目与知识文档分层（FIX-004）

默认采集写入 `raw_items` 和 `vault/inbox`。调试时才用 `collect --index-inbox`
把原始条目索引为 `doc_tier='inbox'`。检索 SQL 默认查 `note` 和 `digest`，
用 `search --include-inbox` 才把已索引的原始条目纳入结果。旧库按 `vault_path`
中的 `inbox/` 和 `digests/` 目录归类，已有笔记保留可检索状态。以后 Stage 3 合成
高价值笔记时，可以把模型生成的知识和采集原文分别保留，减少原始噪音占用检索结果。

---

## 1.6 Stage 1 面试高频追问 Q&A（自测清单）

> 试着合上上面的解析，自己回答下面 5 个问题：

1. **Q：为什么你的 Agent 知识库选 SQLite（FTS5 + sqlite-vec）而不是 Milvus / Pinecone / Elasticsearch？**
   * **参考要点**：明确场景定位是**个人/小团队本地优先（Local-first）知识库**（数据量在万~十万级 Chunk）。SQLite 单文件零运维、支持 WAL 读写并发，同时承载业务状态机（Checkpoint/Trace）+ 关系过滤 + BM25 + 向量检索，避免了多库分布式事务一致性的复杂度；同时在代码层抽象了检索接口，未来规模扩展到百万级以上可平滑替换底层存储。
2. **Q：定时采集任务如果中途崩溃或者被重复触发，怎么保证不产生脏数据和重复入库？**
   * **参考要点**：三层保障——(1) URL 归一化（去追踪参数、统一大小写/尾斜杠、Query 排序）+ SHA-256 唯一索引；(2) `INSERT OR IGNORE` 幂等写入 + SQLite 事务回滚；(3) `doc_id` 基于 `url_hash` 确定性生成，Markdown 文件覆写与 `documents` Upsert 均幂等；(4) Stage 3 进一步叠加 `pipeline_runs` / `checkpoints` 断点续跑。
3. **Q：SQLite FTS5 的倒排索引怎么保证和主表数据一致？BM25 分数怎么排序？**
   * **参考要点**：索引保存规范化文本，由 `AFTER INSERT/UPDATE/DELETE` 触发器在原事务中更新，查询通过 rowid 回查正文；FTS5 的 `bm25()` 返回值越小（越负）相关性越高，因此按升序 `ORDER BY rank` 排列。
4. **Q：你们采集多个外部网站时怎么控制并发、防止单点失败，又怎么写单元测试？**
   * **参考要点**：复用 `httpx.AsyncClient` 连接池 + `asyncio.Semaphore` 限流 + 单源异常隔离（返回 `CollectionStats` 汇总状态）；测试上通过依赖注入 `httpx.MockTransport` 构造离线 Fixture，不依赖外网也能完整覆盖解析、并发与幂等重跑逻辑。
5. **Q：当前 Stage 1 还有哪些你自己发现的不足和改进计划？**
   * **参考要点**：主动说出 `docs/fix.md` 里的真实问题（如 FTS5 特殊字符转义与中文分词、arXiv 查询语法与 429 退避重试、GitHub 单仓错误隔离与 ETag 缓存、Inbox 与 Notes 索引分层），能主动暴露并规划修复方案在面试中非常加分！

---

# Stage 2：手写异步 Agent Runtime、LLM 路由与 MCP 工具层
## 2.1 异步 Agent 与工具调用

`AgentLoop` 按工具下标累积流里的调用 ID、名称和参数。收到完整的结束事件后，
同一批次最多并行执行四个工具。每个调用 ID 对应一条 `tool` 消息，消息顺序与模型给出
的调用顺序一致。工具参数错误和超时会作为工具结果返回，模型可以更正后再试。
重复检测用工具名和排序后的 JSON 参数做指纹。重复调用会收到提示，连续重复则停止本轮。

`ToolRegistry` 从 Pydantic 参数模型生成 JSON Schema，再在执行前按同一参数模型校验。
`search_knowledge` 和 `get_document` 默认限定笔记与简报，`list_recent_items` 直接查原始采集数据。
`manage_sources` 把启停状态作为覆盖值存入 SQLite，后续采集继续采用该值。
执行 reset 会恢复 YAML 默认值。

同一用户问题的模型请求共享 `run_id`。每轮限制模型调用次数和累计 Token。
发请求前使用 UTF-8 序列化大小估算输入余量并限制生成上限，收到用量后用真实 Token 扣账。
历史按完整轮次保留。空间不足时从最旧的轮次开始省略，避免拆散工具调用和结果。
当前轮工具调用步骤之间回传 `reasoning_content`，保存已完成轮次时剥离该字段。使用 DeepSeek `deepseek-flash` 验证了精简历史后的工具调用与追问。
[DeepSeek 思考模式文档](https://api-docs.deepseek.com/guides/thinking_mode/)

## 2.2 模型路由与调用记账

- `ModelRouter` 通过 `tier="fast"` 选用 L1，通过 `tier="strong"` 选用 L2。每个档位按需创建异步客户端，并在路由器退出时关闭。安装依赖使用 `uv sync --extra llm`，模型地址、名称和密钥沿用 `.env.example` 中的 L1/L2 配置。
- 一次逻辑调用由 SDK 最多重试两次，耗时覆盖等待和重试。每次逻辑调用写入一条 `traces`，可用 `run_id` 串起调用。重试所消耗、且服务端未报告的 Token 无法统计。
- `complete_structured()` 把 Pydantic JSON Schema 放进请求，并在本地校验响应。可选 JSON 模式，兼容模型返回的 Markdown JSON 围栏。校验失败记为 `invalid_output`，同时保留服务端已报告的用量。
- 费用按各档位配置的输入和输出每百万 Token 费率估算。费率或用量缺失时，`cost_known=false`。汇总费用时可据此区分估算的零费用与缺失值。

- `stream()` 在 `async with` 中逐个交付原始增量，由调用方按下标聚合文本和工具参数。
  使用上下文管理器确保提前退出时也能关闭连接。服务端通常在尾块返回用量，提前退出
  会记为 `interrupted`。若端点不接受 `stream_options`，可传 `include_usage=False`。

## 2.3 工具结果折叠与分页

单条工具结果超过 2,400 字节时，原始 JSON 保存到本地 `data/tool_outputs/`。
模型只收到首尾预览、原始长度和输出 ID。调用 `read_tool_output` 可分页回查全文，
按返回的 `next_offset` 继续读取。该工具只能读取当前会话创建的输出 ID。
分页也有字节上限，避免一页多字节文本再次触发折叠。会话退出时删除临时目录。
POSIX 下每个会话持有文件锁。新会话启动时只清理超过 24 小时、带有会话标记且未加锁的目录。

## 2.4 MCP 工具发现和配置重载

`--mcp-config` 指向配置文件。每次用户提问时，客户端按配置启动 stdio 子进程，
完成 MCP 初始化，再分页获取工具列表。MCP 的输入 Schema 直接注册为模型函数参数。
函数名加上服务器前缀。超长或需要字符替换的名称追加稳定哈希以避免冲突，调用时映射回 MCP 原名。
轮次结束后关闭 MCP 会话与子进程，
所以修改配置在下一轮生效。见 [MCP Python SDK 的 stdio 示例](https://github.com/modelcontextprotocol/python-sdk/blob/main/examples/snippets/clients/stdio_client.py)。

## 2.5 ModelRouter 面试追问

1. **为什么服务端 JSON 模式开了还需要 Pydantic？** JSON 模式控制语法，业务字段的类型和约束仍需应用层校验。收到合法 JSON 但字段错误时，Trace 标记为 `invalid_output`，后续可以单独评估输出结构稳定性。
2. **流式工具调用为什么要保留原始增量？** 工具名称和参数可能出现在不同块，同一轮还有多个工具下标。调用方要等参数片段聚合完成后再解析 JSON。保留 SDK chunk 也能让调用方读取服务端扩展字段，例如 `reasoning_content`。
3. **为什么提前退出后成本不一定可算？** 流式用量通常在结尾提供。收到多少文本无法推导真实计费 Token。用 `usage_reported` 和 `cost_known` 表示可用数据，避免把缺失数据计作免费调用。

---

# Stage 3：三级控本漏斗（L0/L1/L2）与 Heartbeat 断点续跑

## 3.1 L0 语义聚类

L0 将标题和摘要分批送入 Embedding API，向量按原始条目 ID 和模型名缓存在 SQLite。
每批结果立即写入缓存，因此中途失败时可以复用已保存的向量。相似度比较先查最近
7 天的历史簇，再查本批创建的簇，默认余弦阈值为 0.86。候选代表按来源权重和正文
长度排序。近期代表尚未评分时，可由更高优先级的新条目替换。已进入 L1 或完成的代表
会保留，后续条目仍可并入该簇。未配置 Embedding 时按单条建簇，并报告
`semantic_dedup=false`。

## 3.2 L1 画像初筛

L1 读取画像和最近最多各五条点赞、点踩样本，并以最多四个并发请求给各簇代表打分。
画像缺失或空白时使用内置研究偏好。评分提示用具体的兼容性和运行时变更作为新颖度锚点。
Pydantic 校验 `relevance`、`novelty`、理由和标签，应用端按
`0.6 × relevance + 0.4 × novelty` 计算综合分。低于 6.5 的条目标为已过滤，合格条目
进入待研读池。在本轮新条目评分结束后，从整个候选池按分数和 ID 降序选择最多
八个簇。候选池默认覆盖评分后 30 天，历史行缺失评分时间时采用采集时间，
超龄记录保留作查阅。单条 API 错误或结构校验错误会记在对应条目，已落盘评分可供后续复用。

`xclaw digest --dry-run` 通过 SQLite Backup API 创建临时副本，在其中执行 L0 与 L1。
预览表列出评分、筛选结果与理由，并在终端汇总模型报告的 Token 用量。

## 3.3 L2 研读与日报

每个入选簇先用代表标题和 L1 标签检索历史笔记。FTS 按笔记合并重复片段，
最多将三篇笔记的摘要带入强模型请求。模型同时收到代表内容、原始元数据和同簇来源，
并返回结构化笔记。只有实质相关的候选才生成对比。对比与检索命中的文档 ID
成对保留，弱相关候选可以全部跳过。
Obsidian 正向链接指向原笔记，反向链接由 Obsidian 构建。

研读输出先保存到 SQLite 与 FTS5，再原子写入 Vault。两处落盘后，代表条目标为
`synthesized`。Vault 写入失败时，重试同一个簇可从 SQLite 恢复已生成的笔记。
日报收录本轮笔记及漏斗统计，并按 `run_id` 汇总 Token 和已配置费率的费用估算。
缺少费率的调用单独计数。无新笔记的轮次仅记录统计。

## 3.4 SQLite Checkpoint 与 Heartbeat 调度

| 阶段 | Checkpoint 保存的内容 | 续跑行为 |
| --- | --- | --- |
| `collect` | 本轮 `--limit`、原始条目 ID 和采集统计 | 复用已确定的输入。采集尚未完成时可重试，原始条目按 URL 哈希去重 |
| `dedup` | 簇 ID 和新建、归并计数 | 聚类变更与 Checkpoint 在同一个 SQLite 事务提交 |
| `triage` | 待打分条目 ID、冻结的入选簇 ID 和过滤、失败计数 | 评分写入条目后可复用。入选集合落盘后直接按原顺序执行 |
| `synthesize` | 每个已完成簇及其笔记 ID | 每篇笔记完成后更新映射。续跑跳过全部已记录的簇 |
| `digest` | 日报文档 ID 和相对 Vault 路径 | 按冻结顺序从 SQLite 读取本轮所有完成的笔记，发布同一份日报。空轮次记录空结果 |

Heartbeat、正式 Digest 和 Resume 共用 `data/.heartbeat.lock` 的 POSIX 排他锁。
进程关闭锁文件时，内核释放锁。循环立即开始第一轮，在成功的轮次之间等待。
`SIGINT` 和 `SIGTERM` 取消在途任务或等待，执行中的轮次会保存为 `interrupted`。
进程被强制终止时，`running` 记录仍可通过 `xclaw resume --latest` 找到。
循环遇到执行错误时退出并显示恢复命令。

## 3.5 配置、命令与面试 Q&A

`xclaw digest` 处理已有未评分条目及符合条件的 L2 积压，`xclaw run-heartbeat`
先采集再执行同一套漏斗。`--limit` 管理新条目的预算，`XCLAW_L2_MAX_ITEMS`
限制每轮研读数。模型请求由 `XCLAW_LLM_TIMEOUT_SECONDS` 控制，默认 120 秒。
采集请求独立使用 `XCLAW_HTTP_TIMEOUT_SECONDS`，默认 20 秒。Heartbeat 循环默认
间隔 360 分钟，可用 `XCLAW_HEARTBEAT_INTERVAL_MINUTES` 或 `--interval` 调整。

**问：为什么保存 L2 入选集合和完成映射？**

入选集合固定本轮承诺处理的簇及顺序。完成映射提供每个簇的已发布文档 ID，
既确定续跑从哪里开始，也用于重建本轮完整的日报。

**问：模型返回、SQLite 提交和 Vault 写入之间中断怎么办？**

提交后可按确定性笔记 ID 读回已生成的文档并补写 Vault。若在模型响应落库前中断，
当前簇可能需要重新调用模型。前面已完成落盘的簇无需再次调用。

**问：为什么不能用 Checkpoint 代替进程锁？**

两个进程可能同时读到同一份未完成状态，并各自发出 L2 请求。排他锁覆盖整个读写过程，
Checkpoint 保存进度供后来取得锁的进程恢复。

---

# Stage 4：混合检索 Agentic RAG、强溯源与飞书长连接闭环
## 4.1 Hybrid 检索、RRF 与 sqlite-vec

FTS5 的 BM25 擅长找到模型名、版本号和错误码。向量召回用语义相似性匹配改写后的表达，例如用“中断后从哪里继续”找到“断点续跑”。混合模式并行取两个候选列表。各分支先独立排序，随后使用从 1 开始的名次融合。

```text
RRF(x) = Σ 1 / (k + rank_i(x))
```

默认 `k = 60`。某个分支没有召回候选时，其贡献为零。两路都排第 2 的候选得到
`2 / 62`，单路第 1 得到 `1 / 61`。RRF 无需把 BM25 与余弦距离做数值归一化。
CLI 搜索以块为单位。问答和 L2 历史检索各自先在每路保留每篇文档的最佳块，
因此同一文档的不同分块可以在文档级融合。严格 BM25 命中不足时，以字面 OR
补齐结果。纯词法检索优先返回严格命中，混合检索将部分命中的 BM25 RRF 贡献减半。

`chunk_embeddings` 以 `(chunk_id, model)` 为主键，存储维数和 float32 BLOB。
现有数据库在初始化时增建表。替换分块会通过外键级联删除旧向量。
查询只比较同模型、同维度的向量，使用 `vec_distance_cosine` 做精确扫描。
SQLite 无法加载扩展时，由 Python 计算余弦距离并沿用同一套 SQL 筛选与排序。
回填分批提交，跳过已有向量，每批模型调用写入 `llm.embed` trace。
混合模式没有可用向量时保留 BM25 分支。纯向量模式要求配置 embedding key。

## 4.2 时间衰减与用户反馈

```text
age_days = max(0, (now - timestamp) / 1 day)
D = 2^(-age_days / half_life_days)
recency = (1 - w_time) + w_time × D
net = likes - dislikes
feedback = 1 + w_feedback × tanh(net / 2)
final_score = RRF × recency × feedback
```

默认半衰期为 30 天，`w_time = 0.05`，`w_feedback = 0.15`。一篇 30 天前发布的
笔记的时间乘数是 `0.975`，刚发布的笔记是 `1.0`。发布时间缺失时使用创建时间，
未来时间按零年龄处理。反馈乘数始终受 `[1 - w_feedback, 1 + w_feedback]` 限制，
收藏对净票数贡献为零。L1 会另外读最近最多各五条点赞和点踩，作为下一轮初筛的偏好样本。

## 4.3 Agentic Multi-hop RAG 与 Citation Grounding

第一跳把问题拆成最多三条查询。时间对比问题可以分别检索前期和当前方案。
如果改写后完全没有命中，尝试原问题。证据评估读取摘要、时间与已执行查询，再提出最多
两条补充查询或两个已召回的文档 ID。下一跳用本地检索补齐证据，并读取指定文档全文。
默认上限为两跳。展开深挖直接读取目标全文并检索相关笔记。空知识库返回无证据说明。

生成时，模型只收到选入上下文的证据，并用 `[note-…]` 等精确 ID 引用。
校验器对引用 ID 去重，将它们与本轮实际提交给模型的文档 ID 集合对照。
`citation_precision = 已验证的不同引用 ID 数 / 不同引用 ID 总数`。
无引用时显示 `N/A`。有证据却没有已验证引用，或出现未提供的 ID，最多发起一次改写，
随后重新校验并显示仍存在的问题。ID 校验确认来源属于证据集合，具体声明是否受原文支持
需要另做内容层评估。

## 4.4 飞书 WebSocket 与交互反馈

服务用 `lark-oapi` 建立出站长连接，接收 `im.message.receive_v1` 和 `card.action.trigger`。
文本事件清理 @mention 并按消息 ID 去重，随后由异步任务处理问答与回复。
飞书回调要求快速响应。点赞和点踩使用短 SQLite 写锁等待并立即返回提示，
回调重投用事件 ID 去重。展开深挖排入后台任务并先返回提示，模型生成结束后再向原会话发卡片。
接收事件与回调的配置见飞书文档。
[接收事件](https://open.feishu.cn/document/server-side-sdk/python--sdk/handle-events)
· [接收回调](https://open.feishu.cn/document/event-subscription-guide/callback-subscription/receive-and-handle-callbacks)

`serve --with-heartbeat` 在同一服务中启动定时采集。只有新增笔记且配置了目标聊天 ID
时才推送简报。Heartbeat 与独立 CLI 共享工作区进程锁，遇到已有运行者时等待下一个间隔
再尝试取得锁。可恢复的流水线失败会保留检查点。服务退出时取消后台任务并关闭 WebSocket。
已保存的反馈在下一次检索重排时生效，新一轮 L1 也会将最近反馈纳入上下文。

## 4.5 Stage 4 面试 Q&A

**为什么选择 RRF？** BM25 与向量距离来自不同打分体系。RRF 只用名次，因此可以在更换
向量模型时沿用融合公式；同时召回的候选会得到两份贡献。

**为什么向量表要带模型和分块主键？** 不同模型的向量空间通常不可直接比较。
分块 ID 绑定具体文本版本。重建分块后，外键级联清除旧向量，回填可按当前模型补齐。

**时间或反馈可以压过文本相关性吗？** 它们只重排已召回候选。默认权重限制了乘数的
范围，但候选得分接近时可以改变相对顺序。高时效性专题可以调低半衰期。

**两跳相较单跳多了什么？** 第一轮收集线索，第二轮根据已见证据定位缺口。第二轮可以
针对遗漏的问题部分重新搜索，或从命中的笔记摘要扩展到全文。

**引用精度为 100% 时能断言回答正确吗？** 这个指标表明所有引用 ID 都能在模型看到的
证据中查到。事实一致性评估仍需逐一核对回答中的声明与对应原文。

**如何处理长连接重投与慢模型？** 文本事件按消息 ID 去重，卡片反馈按事件 ID 幂等写入。
依赖模型的深挖在后台执行，回调先返回提示，避免等待模型造成回调超时。

---

# Stage 5：可观测 Trace 看板与双轨自动化 Eval 评测体系
## 5.1 只读看板与 Trace 时间线

FastAPI 只读连接使用 SQLite 的 `mode=ro`。浏览器从根路径加载内嵌的
HTML、CSS 和 JavaScript。API 可通过 Bearer Token 或查询参数鉴权。
`/api/runs/{run_id}` 用同一个读事务读取运行记录、Checkpoint 和 Trace，
按时间与行 ID 排列，保留每笔调用的模型、状态、耗时、Token 和费用。
总览用当前向量模型统计已嵌入的可搜索 Chunk，分母排除 Inbox。
混合搜索复用 `HybridRetriever`，查询向量调用不写入业务数据库。

## 5.2 Track A 情报漏斗评测

120 条虚构报道覆盖三个来源类型、20 个多源重复事件簇和技术噪音。
评测把原始报道导入临时 SQLite，运行真实的 L0 聚类和 L1 评分逻辑。
基线将每条报道都送往 L2，漏斗只为通过筛选的代表项估算 L2 用量。
Pairwise F1 对每个同簇样本对计分。事件级 Recall 衡量还保留了多少
独立事件，条目级 Recall 则反映去重后还剩多少报道。报告还列出
漏掉的高价值事件与进入 L2 的噪音，以及对应评分原因。

## 5.3 Track B Agentic RAG 消融

20 篇互联笔记跨越 2025 年 1–8 月。45 道题均分为单跳事实、多跳综合和
时序演进。比较纯向量、纯 BM25、带时间衰减的 RRF 混合检索，以及真正
经过查询规划、证据反思和引用校验的 Agentic RAG。评测固定检索时钟，
避免运行日期改变衰减分数。离线模型只读取提示词和检索证据，并在一部分
初稿中生成可重复的错误引用，以测试生产代码的修复逻辑。

Recall@5 为前五项的金标文档命中比例。MRR 取首次命中排名的倒数。
完整证据召回要求多跳题或时序题所需笔记全部出现。报告额外提供固定前五项
的完整证据召回，以便比较允许更大证据集的 Agentic 策略。引用合法性检查
文档 ID 是否来自证据集，关键事实覆盖检查答案中是否出现标注短语。
两项需结合阅读，才能定位证据遗漏、错误引用和生成阶段的事实遗漏。

## 5.4 CLI、报告与坏例复盘

运行 `xclaw eval all --mode offline --output docs/benchmark.md` 生成两轨报告。
`triage` 和 `rag` 可独立运行。离线模式固定样本和本地模型行为，Token 由
启发式估算，耗时取实际运行值。Live 模式使用配置的模型和向量接口，运行结果
随供应商变化。仓库提交的报告来自离线运行。[双轨 Benchmark](benchmark.md)

### FIX-022 面试案例

- **坏例**　离线单跳题中，向量基线 Recall@5 为 100.0%，Hybrid 与 Agentic 只有 80.0%。旧的高相关笔记掉出前五。
- **数学根因**　单路 RRF 在 `k=60` 时，第 6 名比第 1 名只低 `5/66 = 7.58%`。旧权重 `0.25` 在 30 天半衰期下对 90 天笔记扣分 21.875%。此时，字面 AND 里的一个缺词就能让整个 BM25 分支失去召回。
- **修复**　默认时间权重降至 `0.05`，90 天扣分为 4.375%，上限 5%，给接近的候选保留时效排序空间。严格 BM25 命中不足时，用转义后的字面 OR 补召，降低部分命中在混合排序中的权重。
- **实测**　Track A 的确定性指标一致。Track B 的 Overall MRR 分别为 Hybrid 0.824 → 0.876、Agentic 0.837 → 0.876。Hybrid 整体完整证据召回 83.3% → 96.7%，Agentic 完整证据召回维持 100.0%，前五项维持 96.7%。下表是 Recall@5 的修复前后对照。[完整记录](fix.md#fix-022-track-b-eval-暴露-rrf-平坦梯度与时间衰减权重失衡导致旧高相关笔记被挤出-top-5)

| 策略 | Overall | Single hop | Multi hop | Temporal evolution |
| --- | ---: | ---: | ---: | ---: |
| Hybrid | 87.8% → 98.9% | 80.0% → 100.0% | 88.9% → 100.0% | 94.4% → 96.7% |
| Agentic | 92.6% → 99.3% | 80.0% → 100.0% | 97.8% → 97.8% | 100.0% → 100.0% |

### 面试 Q&A

**为什么同时看事件级和条目级 Recall？** 同一论文的 arXiv 和技术博客在
条目级是两条报道。去掉一条会降低条目级 Recall，保留任意一条即可保留该事件。

**所有引用都合法，说明回答完全有依据吗？** 合法引用证明该 ID 出现在
检索证据中。回答可能仍遗漏关键事实或者将事实归给错误的来源。离线报告同时
计量关键事实覆盖和引用合法性，逐例复核负责检查主张与证据是否对应。

**为什么看板区分已知费用和未计价调用？** 供应商可能不返回使用量，或者项目
尚未配置费率。已知费用只加总可计价调用，单独统计未计价调用可以解释金额覆盖范围。

---

# Stage 6：工程化打包与简历 STAR 面试话术库

## 6.1 简历项目描述（STAR 法则，已同步至 2026-12 最新实测）

**三条版｜一页简历（通用）**

- **异步 Agent 运行时与三级控本漏斗**：零框架手写 Python `asyncio` `AgentLoop`（流式工具参数聚合、重复调用指纹防循环、超长结果落盘分页、MCP 工具接入）及 L0 语义聚类 / L1 画像打分 / L2 精读漏斗；Track A 120 条离线报道预计总 Token 降幅 **41.93%**（120→35 进 L2）、高价值事件召回 **94.3%**、噪音拦截 **96.7%**。[Track A](benchmark.md#track-a--triage-funnel)
- **混合检索多跳 Agentic RAG 与双模评测体系**：基于 SQLite WAL + FTS5 + `sqlite-vec` 实现 BM25/向量 RRF 融合、校准时间衰减、多跳证据缺口追查与引用校验修复；Track B 离线 45 题 Agentic Recall@5 **99.3%**、完整证据与引用合法性 **100.0%**；并在 **125 篇线上真实笔记（2,201 块）** 上用真实 `BAAI/bge-m3` + `deepseek-flash` + **LLM-as-a-Judge** 完成 18 题中英双语 Live 消融，Agentic Multi-hop RAG 取得 **97.1%** 语义正确率（时序演进 **99.2%**）、**98.1%** 忠实度与 **100.0%** 完整证据/零幻觉引用，显著优于单跳 BM25（`64.8%`）、Hybrid（`71.1%`）与 Vector（`91.2%`）。[Track B](benchmark.md#track-b--knowledge-base-rag) · [Live 实测](benchmark.md#live-production-corpus-rag-evaluation-real-models--llm-as-a-judge)
- **多通道多模态助手与生产可观测运维**：落地飞书 / QQ 官方 v2 / 个人 QQ（OneBot v11）三通道（含 Vision OCR、生图改图、多格式文件生成与逐跳 DNS SSRF 防护），并在单台 `2 vCPU / 1.8 GiB` 阿里云 ECS 上部署 5 容器 + 零依赖离线监测看板（27 项健康诊断、实时/流水线 p95 延迟拆解、PushPlus 掉线/告警推送）；CI 覆盖 **1,014 项离线测试** + Track C **34/34**，线上连续运行产出 **125 篇笔记、26 份简报、2,201/2,201（100%）向量覆盖、1,221 次 Trace（3.07M Tokens）**，健康分 **100**、24h 实时对话 p95 **7.66s**。[Track C](benchmark.md#track-c--agent-tool-use-and-guardrails) · [部署验收](deploy.md#verify-the-deployment)

**四条版｜AI Agent / 大模型应用研发岗**

1. **手写异步 Agent Runtime 与安全边界**　为精细控制流式工具调用与上下文预算，零框架自研 `asyncio` `AgentLoop`，支持流式参数聚合、调用指纹防死循环、超长工具结果落盘分页与 MCP stdio 工具动态发现；落地逐跳 DNS 校验防 SSRF 重定向绕过及 `open_id` 管理员隔离。Track C 覆盖 5 类 34 项安全与轨迹用例全部通过（**34/34**），GitHub Actions CI 覆盖 **1,014 个全离线自动化测试**。[Track C](benchmark.md#track-c--agent-tool-use-and-guardrails)
2. **多源情报三级控本漏斗（L0/L1/L2）**　针对 14 个技术信源（arXiv / GitHub Releases / RSS）的重复报道与强模型成本约束，实现 URL 归一化 + L0 语义聚类去重、画像驱动 L1 初筛、L2 精读合成与 Checkpoint 自动续跑。Track A 120 条报道预计总 Token 减少 **41.93%**，高价值事件召回 **94.3%**，噪音拦截 **96.7%**；并通过 L1 并发与重试调优将线上排队尖峰从 `85–184s` 压降至 `~3s`。[Track A](benchmark.md#track-a--triage-funnel) · [FIX-039](fix.md#fix-039-心跳周期瞬时超时导致后台调度协程永久退出)
3. **混合检索多跳 Agentic RAG 与真实语料 Live 评测**　采用 SQLite WAL + FTS5 + `sqlite-vec` 与 Obsidian Vault 双写架构，结合 BM25/向量 RRF、时间衰减与多跳补查实现跨笔记溯源问答。借 Track B 消融定位并修复 RRF 权重失衡（单跳 Recall@5 `80.0% → 100.0%`）；进一步在 **125 篇线上真实笔记（2,201 块）** 上完成 18 题中英双语 Live 评测（真实 `BAAI/bge-m3` + `deepseek-flash` + LLM-as-a-Judge），定位单跳分块碎片化导致 BM25/Hybrid 正确率跌至 `64.8%/71.1%` 的根因，验证二跳 `inspect_doc_ids` 将语义正确率提升至 **97.1%**（时序 **99.2%**）、忠实度 **98.1%**、零幻觉引用 **100.0%**。[Live 实测](benchmark.md#live-production-corpus-rag-evaluation-real-models--llm-as-a-judge) · [FIX-022](fix.md#fix-022-track-b-eval-暴露-rrf-平坦梯度与时间衰减权重失衡导致旧高相关笔记被挤出-top-5)
4. **低配宿主机多通道部署与生产级可观测性**　在 `2 vCPU / 1.8 GiB` 单机稳定运行飞书、QQ 官方 v2、QQ 小号（OneBot v11）及离线监控看板共 5 个容器（公网 0 端口暴露）。自研无锁原子 JSON 运行态上报、零依赖 `/proc` + cgroup 硬件采集、27 项健康诊断与 PushPlus 异常/恢复告警闭环；线上持续沉淀 **125 篇精读笔记、26 份简报、2,201/2,201（100%）向量覆盖、3.07M Tokens**，看板健康分 **100**，实时对话 24h p95 **7.66s**。[FIX-038](fix.md#fix-038-qq-官方网关-resumed-空载荷导致重连状态假死与跨线程状态上报延迟) · [FIX-040](fix.md#fix-040-rssgithub-采集瞬时超时无重试与小内存宿主机-ram-阈值误报)

## 6.2 三分钟现场演示 Demo 脚本

提前打开 README 架构图、飞书演示会话、已鉴权的浅色监控看板与 Benchmark 报告。预演一次能命中多篇笔记的 `/ask`，准备一张可公开分享的图片与近期 ECS 快照；若模型响应超时则切至预演录屏。

| 时间 | 现场操作 | 要点 |
| --- | --- | --- |
| 0:00–0:30 | 展示 README 架构图 → 打开看板 **监控中心**（健康分 100、三机器人实时卡片、宿主机内存/磁盘）。 | 讲清 5 容器如何跑在 `2 vCPU / 1.8 GiB` 宿主机（公网 0 暴露）、无锁原子快照上报与 27 项巡检告警机制。 |
| 0:30–1:15 | 在飞书用自然语言追问技术动态 + 发送图片/文档，同时切到看板 **模型与成本** 页。 | 指出流式思考卡的限频 `patch` 进度更新、`chat_messages` / `/memory` 长期记忆、以及实时对话 p95（`7.66s`）与后台流水线 p95（`37.54s`）拆解。 |
| 1:15–1:55 | 运行预演的 `/ask` 多跳问答，核对引用对应的 Vault 笔记原文，切到 `docs/benchmark.md`。 | 报出 Track A（41.93% Token 降幅、94.3% 事件召回、96.7% 噪音拦截）与 Track B（Hybrid 98.9%、Agentic 99.3%、引用合法性 100%），结合 `FIX-022` 讲如何用评测驱动检索调优。 |
| 1:55–2:35 | 展示 GitHub Actions CI 绿标、`xclaw eval trajectory --mode offline`（34/34）与看板 **问题检测** 页。 | 讲清逐跳 DNS SSRF 防护、`open_id` 管理员隔离、诊断下钻抽屉与 PushPlus 掉线/恢复告警。 |
| 2:35–3:00 | 展示看板 **工作区 / 流水线**（125 篇笔记、26 份简报、2,201/2,201 向量覆盖、3.07M Tokens）与 `FIX-039/040` 复盘。 | 以 WAL 在线热备（`xclaw backup --keep 7`）、Checkpoint 自动续跑与 Vault Git 自动同步收尾，体现生产运维闭环。 |

## 6.3 Top 5 生产级工程排障故事（面试深挖题库）

> 面试官最看重「真实线上踩坑 → 定位根因 → 工程权衡 → 量化验证」的完整闭环。以下 5 个案例均源自 [docs/fix.md](fix.md)（共 40 条记录）中的真实故障与调优。

1. **算法与检索调优｜RRF 平坦梯度 + 时间衰减权重失衡（`FIX-022`）**
   - **现象**：Track B 消融评测显示 Hybrid 与 Agentic 单跳 Recall@5 仅 `80.0%`，反而不如简单单路检索。
   - **根因**：RRF 在 `k=60` 时第 1 名与第 6 名分差仅 `7.58%`，而原时间衰减给 90 天旧笔记扣减高达 `21.875%`，导致旧的高相关经典笔记被新低相关文档挤出 Top-5，且词法分支过于严格。
   - **方案与验证**：重标定时间衰减幅度并补回词法 OR 召回分支，固定检索时钟复跑同批 45 题，Hybrid / Agentic 单跳 Recall@5 均由 `80.0% → 100.0%`，整体达到 `98.9% / 99.3%`。
2. **协议与状态机｜QQ 网关 `RESUMED` 空载荷导致监控状态假死（`FIX-038`）**
   - **现象**：QQ 官方机器人实际已恢复收发消息，但监控看板持续停留在 `connecting` 状态并累积重连告警。
   - **根因**：网关 `op 7` 重连恢复后返回的 `RESUMED` 帧可能携带 `d: ""` 或 `d: null`，代码里先做 `isinstance(d, dict)` 校验导致帧被提前丢弃，重连退避与状态均未重置。
   - **方案与验证**：调整状态机顺序优先处理 `RESUMED` 并重置指数退避，同时将状态变更改为线程安全事件唤醒 `asyncio.to_thread` 原子落盘；新增 3 种载荷回归测试（190 passed）。
3. **高可用与容错｜Heartbeat 单次 LLM 超时导致后台调度协程永久退出（`FIX-039`）**
   - **现象**：看板健康分骤降并报 `heartbeat_freshness` 警告（超过 21 小时未触发采集），向量覆盖率跌至 `97.3%`。
   - **根因**：`Heartbeat.run_forever()` 及外层调度协程未捕获 `APITimeoutError` 等瞬时异常，单次 L2 精读超时直接令协程静默退出且永不拉起（在 `TaskGroup` 下还会级联中止整个 Bot）。
   - **方案与验证**：引入文件锁安全释放 + `15m → 30m` 指数退避重试 + SQLite Checkpoint 同次自动续跑（上限 2 次防坏数据死循环），并隔离 `on_result` 回调异常；全量回归验证通过。
4. **性能与小内存 SRE｜L1 排队尖峰与 1.8 GiB 宿主机误报（`FIX-040` + 并发调优）**
   - **现象**：线上 L1 打分出现 `85–184s` 排队尖峰，且 `1.8 GiB` 宿主机可用 `483 MiB` 即触发硬编码 `< 500 MiB` 告警；跨境 RSS/GitHub 偶发单次丢包即整轮采集失败。
   - **根因**：默认 L1 并发过高引发上游限流排队，RSS/GitHub 采集未复用指数退避重试，且内存告警阈值未按宿主机总内存缩放、延迟指标未区分实时对话与后台长任务。
   - **方案与验证**：将 `XCLAW_L1_CONCURRENCY` 调优至 `2`、重试上限降至 `1`，L1 耗时回落至 `~3s`；采集统一接入 `request_with_retry()`；看板拆分「实时对话 p95（45s）」与「后台流水线 p95（90–120s）」并按总内存 20%/10% 动态缩放 RAM 阈值，健康分稳定回归 **100**。
5. **安全边界｜逐跳 DNS SSRF 防护与零公网暴露运维架构**
   - **设计**：用户提交任意 URL 入库时，不只校验初始域名，而是解析每一跳重定向的目标 IP 并校验是否落入私网/回环/链路本地网段，且强制连接验证后的公网地址防止 DNS Rebinding；线上看板与管理端点不暴露公网端口，全部通过私网反代（HTTPS）与 Bearer Token 双重保护，Track C SSRF 7/7、权限隔离 10/10 全部通过。

### 面试 Q&A

1. **为什么手写工具循环，怎么让它停下来？** 运行时需要聚合流式调用参数并管理上下文预算。每轮限制模型调用次数和累计 Token，工具有超时和并发上限。参数指纹用于识别重复调用，超长结果落盘并按需分页。
2. **41.93% 和约 $0.084 USD 分别怎么得出？** Track A 以 120 条全部进 L2 为基线，将离线 L0/L1 用量与估算的 L2 用量相加。94.3% 是高价值事件召回，同一事件保留任意一条报道即可命中。ECS 的 $0.084 USD 是已计价 API Trace 按配置费率的估算小计，未计价调用单独计数。
3. **如何定位排序回归并验证修复？** 对照纯向量、BM25、Hybrid 和 Agentic，检查旧高相关笔记的名次和严格词法分支。RRF 在 `k=60` 时第 1 名到第 6 名只差 7.58%，原时间权重给 90 天笔记扣 21.875%。降低时间权重并补回 OR 召回后，在固定时钟的同批离线题上复跑。[FIX-022](fix.md#fix-022-track-b-eval-暴露-rrf-平坦梯度与时间衰减权重失衡导致旧高相关笔记被挤出-top-5)
4. **完整证据与引用合法性各自衡量什么？** 完整证据要求所需笔记全部进入生成阶段，Agentic 用自身证据预算是 100.0%，固定前五项时是 96.7%。引用合法性检查引用 ID 是否在证据集中。离线关键事实短语覆盖为 71.1%，逐条主张仍需与原文核对。[Track B](benchmark.md#track-b--knowledge-base-rag)
5. **为什么允许用户提交链接？谁能改全局配置？** URL 读取只接收 HTTP(S)，检查每一跳的 DNS 结果并连接到验证过的公网地址。设置 `XCLAW_FEISHU_ADMIN_OPEN_IDS` 后，绑定、采集、周报及配置变更按发送者 `open_id` 鉴权，AgentLoop 的信源写工具也受同一授权约束。
6. **慢模型、飞书重投和跨会话记忆怎么处理？** 消息按 ID 去重。先发思考卡，经 `im.v1.message.patch` 限频更新工具进度。发送最终答案前等待在途更新，补丁失败则发送新回复。短期历史按聊天写入 `chat_messages`，长期偏好通常按发送者 `open_id` 保存到 `user_memories`，`/clear` 只清当前聊天历史。
7. **为什么 WAL 热备要用 Backup API？中断后又怎么恢复？** 提交后的页可能还在 WAL，Backup API 能得到一致的 SQLite 快照。CLI 校验快照、归档 Vault 并轮转保留七份。故障续跑依靠 Checkpoint 跳过已落盘的簇，若 API 响应早于 SQLite 提交，中断后可能再次调用模型。[备份与恢复](deploy.md#back-up-and-restore-sqlite-and-the-vault)
8. **怎样验证权限和工具轨迹？线上又看什么？** Track C 跑生产路由和工具代码，用离线 fixture 固定模型、DNS 和 HTTP，覆盖 7 项 SSRF、5 项 URL 与飞书富文本解析、10 项管理员隔离、7 项调度和 5 项工具轨迹。线上以 Compose 健康状态、飞书连接、成功的 Vision Trace 和 Tavily 实查验证部署。看板查看助手活动、向量覆盖和估算费用。有 token 时验证 `/api/jobs` 拒绝未鉴权请求并只返回脱敏的任务元数据。[Track C](benchmark.md#track-c--agent-tool-use-and-guardrails) · [ECS 验收](deploy.md#verify-the-deployment)

---

# Stage 7：飞书多模态助手、三轨评测与 ECS 验收

- **助手与研究工具**　用 `/prefix` 配置回复前缀，用 `/memory` 管理跨会话偏好。`/ingest` 或直接发送链接可归档网页、arXiv 和 GitHub。PDF 附件用 `pypdf` 提取文本，大小上限 10 MiB，按 SHA-256 去重。图片交给 OpenAI 兼容 Vision API 上的 Qwen3-VL。带 `time_range` 的 `web_search` 依次尝试 Tavily、Bocha 和免密钥的 arXiv、GitHub、Hacker News。`read_url` 与 `github_repo_updates` 只读。
- **持续运行**　通过 `/sources add` 和 `/sources remove` 管理 SQLite 自定义 RSS/GitHub 源。把关注主题和提醒落在 `watch_jobs`，在飞书接收调度卡片与采集失败告警。`xclaw weekly` 和 `/weekly` 汇总跨笔记趋势。只读看板展示任务、会话、自定义信源、记忆和手工入库计数，Vault 可在有 Git 的主机用 `xclaw sync-vault` 同步。[部署与运维](deploy.md)
- **验收证据**　用 `xclaw eval all --mode offline` 复现三轨离线报告，`xclaw eval trajectory --mode offline` 可单独复现 **34/34**。2026 年 12 月 4 日 ECS 的流水线记录覆盖 24 小时以上，Compose 发布后确认看板健康、飞书已连接。现场检查与离线评测分别对应部署和回归证据。[三轨 Benchmark](benchmark.md) · [ECS 验收](deploy.md#verify-the-deployment)
