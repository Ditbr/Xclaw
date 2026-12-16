# Xclaw

[![CI](https://github.com/Ditbr/Xclaw/actions/workflows/ci.yml/badge.svg)](https://github.com/Ditbr/Xclaw/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Tests](https://img.shields.io/badge/tests-1360%20passed-2ea44f)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)

Xclaw 是一个**本地优先（Local-First）**的 Python AI Agent 系统：将定时采集的技术情报自动沉淀为可检索知识库，提供多通道机器人助手（飞书、QQ 官方机器人 v2、个人 QQ / OneBot v11 与交互式 CLI），并内置零外部依赖的生产级可观测看板、白名单自愈闭环与可复现的三轨评测体系。

## 核心能力

- **主动情报漏斗与成本可控精读**：心跳引擎按 **L0 语义去重 → L1 兴趣画像评分 → L2 流式结构化精读** 持续处理 RSS/Atom（5 MiB 有界流式读取与防解压炸弹）、arXiv 与 GitHub Releases，支持断点自动续跑（`FIX-039`）、瞬时退避重试（`FIX-040`）、L1/L2 可配并发、高分 arXiv 论文按需正文增强（`arxiv.org/html` → `ar5iv` → 有界 PDF）以及带输入预算控制的跨笔记趋势周报（`weekly`）。
- **本地知识库与 Agentic 多跳 RAG**：Obsidian 兼容 Markdown Vault 与 SQLite WAL（FTS5 BM25 + `sqlite-vec` 向量索引）共享文档 ID，采用 RRF 融合 + 时间衰减 + 反馈加权检索，驱动有界多跳 RAG 与自动引用校验修复。
- **单进程多通道异步运行时与并发加固**：无外部 Agent 框架，手写 `asyncio` `AgentLoop` 统一支撑飞书 WebSocket、QQ 官方 WebSocket v2、OneBot v11（`casual` / `full` 模式）与 CLI 对话；支持 `xclaw serve-all` 单进程三通道共享事件循环、共享 `EmbeddingProvider` 与 `ModelRouter` 连接池、全局对话并发信号量（`XCLAW_CHAT_CONCURRENCY`）、可配 I/O 线程池（`XCLAW_BOT_THREAD_POOL_WORKERS`）、全通道入站任务上限背压（`128`）、流式工具聚合、长结果折叠分页、跨会话用户记忆（`user_memories`）、MCP stdio 动态工具发现与管理员白名单权限隔离（含入库操作门禁）。
- **多模态入库、内容生成与实时研究**：支持公网 URL / arXiv / GitHub 逐跳 DNS 固定防 SSRF 抓取入库、PDF（含视觉 OCR 兜底）、Office（`.docx`/`.pptx`/`.xlsx` 纯 Python 防压缩炸弹解析）与文本文件去重入库；内置流式视觉问答、AI 生图/改图（`generate_image` / `edit_image`）、原生多格式文件导出（`.pdf`/`.docx`/`.xlsx`/`.pptx`/`.md`/`.csv`/`.json`）、OneBot 实时群成员查询（`get_group_members`，60s 缓存与当前群隔离）及多源联网检索（Tavily 多 Key 轮询 → Bocha → 零 Key arXiv/GitHub/HN 兜底）。
- **零依赖离线看板、移动端原生体验与异地加密灾备**：100% 离线单文件浅色控制台（[index.html](src/xclaw/observability/index.html)，零外链、零 `innerHTML`、SHA-256 严格脚本 CSP），集成无锁原子 JSON 运行态快照、`/proc` + cgroup 硬件环形图与支持全量采样点滑动查看的平滑趋势图、**28 项自动健康检查**（0–100 评分、实时对话 / 后台流水线 / 周报批处理延迟三维度拆分、详情下钻抽屉）、**白名单自愈与三机器人实时控制/白名单/限额面板**、**Scheduled Jobs 日程归属筛选与二级详情管理**、全量 GZip + 首页 `ETag`/`304` + 纯内存 SWR 切页加速、移动端 52px 单行顶栏与底部 5 Tab 导航、PushPlus 故障/告警/恢复通知，以及在线 WAL 热备 + **AES-256-CBC（PBKDF2-SHA256）孤儿分支异地加密同步**。
- **Android 原生客户端（内嵌 Go `tsnet` 免系统 VPN + 远程 NapCat 登录 + 加载动效 + 自更新）**：独立轻量 Android 壳（[mobile/android/](mobile/android/README.md)）进程内嵌最新 **Tailscale `v1.106.6`（`Go 1.27.5`）** 用户态 WireGuard 节点，无需手机单独开启 Tailscale App 且不占用 Android 系统 VPN 槽位（可与其他代理 App 共存）；配备原生 Canvas 双轨道呼吸启动与会话加载动效、本地回环一次性票据 Cookie 隔离、Android Keystore 加密托管 Dashboard Token、生物识别锁、实体/手势返回键逐级联动；内置独立回环代理的 **远程 NapCat WebUI 移动端适配入口**（同源会话引导、一键填 Token、一键保存带白边高清二维码到相册、日志页窄屏换行适配）；并由 GitHub Actions 使用固定正式密钥自动签名构建 16 KiB 页对齐 ARM64 Release APK，发布滚动 `android-latest` Release 清单，支持 **App 内 HTTPS + SHA-256 校验覆盖自更新**。

## 可观测看板预览

> 以下为脱敏演示截图，对应 100% 离线单文件控制台（`src/xclaw/observability/index.html`）—— 零 `<script src=>` / `<link rel=>` 外部资源、零 `innerHTML`、纯内联 SVG 图表与悬浮提示交互。

<table>
  <tr>
    <td><img src="docs/assets/dashboard-monitor.png" alt="Xclaw 监控中心看板" /></td>
    <td><img src="docs/assets/dashboard-analytics.png" alt="Xclaw 模型延迟与成本分析看板" /></td>
  </tr>
  <tr>
    <td align="center"><b>监控中心</b> · 健康分圆环、三通道在线状态、宿主机资源与异常告警</td>
    <td align="center"><b>模型与成本分析</b> · 实时对话 / 流水线 / 批处理延迟拆分、7 天调用与 Token 趋势</td>
  </tr>
</table>

## 系统架构

```mermaid
flowchart LR
    Sources["arXiv · GitHub Releases · RSS/Atom"] --> Collect["心跳采集器（重试 + 断点 + 5 MiB 有界读取）"]
    Collect --> L0["L0 · 语义去重"]
    L0 --> L1["L1 · 画像评分"]
    L1 --> L2["L2 · 流式精读 + arXiv 正文增强"]
    L2 --> Vault["Obsidian Markdown Vault"]
    L2 --> DB["SQLite · WAL, FTS5, sqlite-vec"]

    subgraph Channels["多通道单进程运行时（serve-all）"]
        Feishu["飞书 WebSocket"]
        QQ["QQ 官方机器人 v2"]
        OneBot["QQ 小号（OneBot v11）"]
        CLI["交互式 CLI"]
    end

    Channels --> Ingest["多模态入库 · URL（SSRF 防护）、PDF/OCR、Office"]
    Ingest --> L2
    DB -->|历史证据| L2

    DB --> Search["混合检索 · RRF + 时间衰减"]
    Search --> RAG["Agentic 多跳 RAG · 引用校验"]
    Chat["异步 AgentLoop · 共享 Router + 并发信号量"] --> Search
    Chat <--> MCP["MCP Stdio 工具"]
    Chat --> Media["视觉问答 · 生图/改图 · 多格式导出"]
    Chat --> Web["实时检索 · 网页/仓库阅读 · 群成员查询"]

    Channels <--> Chat
    Feishu -->|/ask| RAG
    DB <-->|历史、记忆与定时任务| Scheduler["WatchScheduler（每日/每周/每月）"]
    Scheduler --> Channels
    L2 --> Feishu

    Channels -->|原子运行态 JSON| Obs["离线看板 · 28 项诊断 + 6 项自愈动作"]
    DB -->|只读链路与指标| Obs
    Obs -->|离线 / 告警 / 恢复| Alerts["PushPlus 通知"]
    DB -->|WAL 热备 + AES-256 加密| Backup["本地轮转 + 异地 Git 孤儿分支"]
```

## 核心架构权衡（ADR）

| ADR | 关键决策 | 工程权衡 |
| --- | --- | --- |
| ADR-01 | 手写 `asyncio` 运行时 + OpenAI 兼容 SDK | 精确掌控流式输出、工具并发、取消边界、全局并发信号量与上下文预算；应用层自行承担重试与厂商兼容逻辑。 |
| ADR-02 | SQLite WAL + FTS5 + `sqlite-vec` + Markdown Vault | 单机免运维 + 便携 Obsidian 知识库 + 在线 WAL 热备；应用层保证双写一致性，SQLite 串行化写入。 |
| ADR-03 | 画像感知 L1 粗筛前置 L2 精读 | 显著压降 L2 成本并让漏斗过程可观测；筛选阈值与提示词需结合召回率目标定期校准。 |
| ADR-04 | 全通道出向 WebSocket 长连接（飞书 / QQ v2 / OneBot） | 无需暴露任何公网 Webhook 端口；机器人侧自行管理断线重连、消息去重与入站背压。 |
| ADR-05 | 接入标准 MCP Stdio 工具协议 | 复用标准 Schema 与动态工具发现；每个子进程需独立控制超时与信任边界。 |
| ADR-06 | 零依赖离线看板 + 无锁原子文件遥测 | 将看板与机器人生命周期彻底解耦，在 `1.8 GiB` 小内存宿主机上仅占极低额外内存。 |

## 评测基准（Benchmark）

全部三轨离线基准均基于确定性本地固件与模拟 Provider 可复现运行。详见 [评测报告与指标定义](docs/benchmark.md)。

| 评测轨道 | 样本规模 | 实测结果 |
| --- | --- | --- |
| Track A · 情报筛选漏斗（离线） | 120 篇报告 | 预计节省 **41.93%** Token（120 → 35 篇进入 L2），高价值事件召回率 **94.3%**，噪声拦截率 **96.7%** |
| Track B · 知识库 RAG（离线） | 45 题 | Hybrid Recall@5 **98.9%**（MRR **0.876**）；Agentic 多跳 Recall@5 **99.3%**、全证据召回 **100.0%**（固定 top-5 为 `96.7%`）、引用有效率 **100.0%** |
| Track B · **真实语料在线 RAG**（`BAAI/bge-m3` + `deepseek-flash` + LLM-as-a-Judge） | 125 篇真实笔记 / 2,201 分块 / 18 道中英双语题 | Agentic 多跳：Judge 正确率 **97.1%**（时序题 **99.2%**）、忠实度 **98.1%**、全证据召回与引用有效率 **100.0%**、MRR **0.972** —— 对比 BM25 **64.8%** / Hybrid **71.1%** / Vector **91.2%** |
| Track C · Agent 工具调用与安全护栏（离线） | 5 类共 34 个用例 | **34/34（100.0%）** —— SSRF 防护 7/7、URL 与飞书富文本解析 5/5、管理员隔离 10/10、调度引擎 7/7、AgentLoop 多工具轨迹 5/5 |

## 生产运行实测快照

于 **2026 年 12 月 15 日** 采自单台连续稳定运行数周的阿里云 ECS 实例（`2 vCPU / 1.8 GiB RAM / 2.0 GiB Swap`，零公网暴露 Xclaw 端口，通过 Tailscale 私网 HTTPS 访问）：

- **轻量三容器拓扑**：通过 `xclaw serve-all --with-heartbeat` 将原 5 容器收敛为 **3 容器**（`dashboard`、单进程三通道 `bot-all`、轻量纯 Node `NapCat`），实测节省 `~120 MiB` 内存；宿主机可用内存 **`~645 MiB`**，CPU 1 分钟负载 **`0.22`**，28 项自动诊断持续巡检。
- **知识库规模与索引完整度**：累计沉淀 **149 篇精读笔记**、**31 份每日简报与趋势周报**、**2,677 / 2,677 可检索分块全部向量化（100.0% 覆盖率）**，14 个信源 **0 条失败原始条目**。
- **可靠性、成本与灾备**：累计处理 **1,450 条 LLM Trace**（**3.56M Tokens**，累计核算成本 **\$0.90 USD**）；配套每日 SQLite WAL 热备（保留 7 份）、`AES-256-CBC` 异地 Git 孤儿分支加密同步与 15 分钟 Obsidian Vault Git 自动同步。详见 [部署与运维指南](docs/deploy.md) 与 [deploy/](deploy/README.md)。

## 快速开始

### 本地开发（uv）

```bash
uv sync --frozen --group dev --extra llm --extra vec --extra feishu --extra qq --extra web
cp -n .env.example .env
uv run --no-sync xclaw init
uv run --no-sync xclaw collect
uv run --no-sync xclaw status
uv run --no-sync xclaw dashboard
```

访问 [http://127.0.0.1:8000](http://127.0.0.1:8000) 打开看板，查看机器人运行态、硬件遥测、28 项诊断检查、流水线、知识库与链路追踪：

- 配置 `XCLAW_DASHBOARD_TOKEN` 开启 Bearer Token 鉴权；再配置 `XCLAW_DASHBOARD_ENABLE_ACTIONS=true` 可解锁看板 6 项白名单一键自愈动作（仅接受 `Authorization: Bearer` 头并记录脱敏 JSONL 审计）。
- 配置 L1/L2 模型 API Key 启用精读与对话；配置嵌入模型 Key / Base URL / 模型名启用语义去重与向量检索。
- 联网搜索支持 `XCLAW_TAVILY_API_KEY` 填入单个或逗号分隔多个 Key 自动轮询容灾，依次回退至 Bocha 与零 Key 源（arXiv / GitHub / HN）。
- 信源采集默认启用 30 天发布时间窗口（`XCLAW_COLLECT_MAX_AGE_DAYS`，可通过 `collect --max-age-days N` 或 `sources.yaml` 中 `params.max_age_days` 覆盖；设为 `0` 关闭过滤）。

```bash
uv run --no-sync xclaw digest --dry-run --limit 35
uv run --no-sync xclaw digest --limit 35
uv run --no-sync xclaw index-vectors
uv run --no-sync xclaw ask "游标恢复和快照方案相比有哪些权衡？" --max-hops 2
uv run --no-sync xclaw chat
```

`index-vectors` 用于补齐缺失分块的向量；向量不可用时混合检索自动降级为 BM25。`xclaw chat --mcp-config config/mcp.yaml` 支持加载外部 stdio MCP 工具（详见 [运行时与 MCP 配置](docs/learn.md#24-mcp-工具发现和配置重载)）。

### Docker Compose 部署

先准备好可写的 `data/` 与 `vault/` 目录（挂载权限、代理、定时任务与加密异地同步参见 [部署指南](docs/deploy.md#本地-docker-compose)）：

```bash
# 仅启动看板（监听 127.0.0.1:8000）
docker compose up -d

# 推荐（省内存）：单进程同时托管所有已配置通道 + 心跳
docker compose --profile all up -d
```

也可按需单独启用单个通道 Profile：

- **飞书 + 心跳**：`docker compose --profile feishu up -d`（`xclaw serve --with-heartbeat`）
- **QQ 官方机器人 v2**：`docker compose --profile qq up -d`（`xclaw serve-qq`）
- **QQ 小号（OneBot v11）**：`docker compose --profile onebot up -d`（`xclaw serve-onebot`）

OneBot v11（兼容 NapCatQQ / LLOneBot / Lagrange）需配置 `XCLAW_ONEBOT_WS_URL`、可选 `XCLAW_ONEBOT_ACCESS_TOKEN` 及 `XCLAW_ONEBOT_MODE=casual|full`：

- `casual`（默认）：简短自然的日常群聊/私聊、生图与改图（`/edit <要求>`）、多格式文件导出（含 PDF）与本群实时群成员查询（`get_group_members`）。
- `full`：额外解锁知识库 RAG、实时联网研究、跨会话记忆、定时监控、链接/文档入库与管理员白名单（`XCLAW_ONEBOT_ADMIN_USER_IDS`）。

群聊支持「叫我 `<昵称>`」登记别名、「群成员名单」实时查询、`@` 提及解析与可配进度提示（`XCLAW_QQ_PROGRESS_NOTICE_SECONDS`，默认 `12s`）。`data/generated` 下的生成文件每 6 小时自动按配额清理（14 天 / 50 个 / 100 MiB，并保留每个会话最近一张图片供连续改图）。

### 飞书机器人与常用命令

在飞书自建应用启用机器人并开启**长连接模式**（订阅 `im.message.receive_v1` 与 `card.action.trigger`），填入 `XCLAW_FEISHU_APP_ID` 与 `XCLAW_FEISHU_APP_SECRET`，建议同时配置 `XCLAW_FEISHU_ADMIN_OPEN_IDS` 限制管理与入库操作。

```bash
uv run --no-sync xclaw serve --with-heartbeat
```

| 场景 | 机器人命令（飞书 / full 模式） | CLI 命令 |
| --- | --- | --- |
| 采集与合成 | `/collect`、`/digest`、`/weekly [days]`（默认 7 天） | `xclaw run-heartbeat --loop`、`xclaw weekly --push-feishu` |
| 检索与问答 | 自然语言对话、`/ask <问题>`（多跳 RAG）、`/search`、`/recent`、`/status`、`/web <词>` | `xclaw chat`、`xclaw ask`、`xclaw search`、`xclaw status` |
| 入库与多模态 | `/ingest <url>`、发送链接、PDF（含 OCR 兜底）、Office（`.docx`/`.pptx`/`.xlsx`）、纯文本、发图识图 | `xclaw ingest <url_or_file>` |
| 媒体与文件生成 | 自然语言触发 `generate_image` / `generate_file`；带图或 `/edit <要求>`（`/改图`） | — |
| 会话与记忆 | `/clear`、`/memory`、`/memory add <内容>`、`/memory del <id>` | — |
| 配置与信源 | `/bind`、`/unbind`、`/profile`、`/prefix [文本\|clear]`、`/sources [add\|remove]` | — |
| 定时监控与提醒 | `/watch`、`/remind`、`/jobs`、`/runjob <id>`、`/unjob <id>` | — |
| 运维、灾备与评测 | — | `xclaw resume --latest`、`xclaw backup --keep 7 --sync-offsite`、`xclaw decrypt-backup`、`xclaw sync-vault`、`xclaw eval all --mode offline` |

## 复现评测

```bash
# 确定性三轨离线基准评测
uv run --no-sync xclaw eval all --mode offline --output /tmp/xclaw-benchmark.md

# 真实知识库在线 RAG + LLM-as-a-Judge 评测（只读快照，不污染业务库）
uv run --no-sync xclaw eval rag --mode live --db data/xclaw.db --questions questions.jsonl --judge
```

可通过 `eval triage`、`eval rag`、`eval trajectory` 单独运行任一轨道（支持 `--sample N`）；`eval rag` 支持 `--db`、`--questions`、`--as-of` 与 `--judge`（独立核算 Judge Token 成本）。

## 项目文档

| 文档 | 内容说明 |
| --- | --- |
| [架构与演进计划](docs/plan.md) | 架构设计、ADR 决策、阶段里程碑与验收证据 |
| [故障与修复记录](docs/fix.md) | 45 份生产与评测事故复盘（`FIX-001`–`FIX-045`） |
| [源码导读与学习指南](docs/learn.md) | 核心源码导览、工程亮点与高频排障案例 |
| [评测基准报告](docs/benchmark.md) | 三轨评测方法、消融实验、指标定义与坏例分析 |
| [部署与运维手册](docs/deploy.md) | Docker Compose、单机 ECS、Tailscale 远程访问、鉴权、加密异地灾备与日常巡检 |
| [部署脚本说明](deploy/README.md) | 脱敏 Compose 覆盖、3 层零网络热构、systemd 与同步脚本 |
| [Android 原生客户端说明](mobile/android/README.md) | 内嵌 Go `tsnet v1.106.6` 免系统 VPN 架构、APK 下载与本地构建指南 |

## 开发与校验

每次推送至 `main` 时，GitHub Actions 自动执行：
- **CI（`.github/workflows/ci.yml`）**：Ruff 静态检查、前端离线安全门禁（`check-dashboard-frontend.py`）、全量离线单测（**1,360 passed**）与确定性三轨离线评测；
- **Android APK（`.github/workflows/android-apk.yml`）**：当 `mobile/android/**` 变更或手动触发时，自动执行 Go 竞态单测、`gomobile bind` 编译 `xclawts.aar`、Gradle Kotlin 单测并上传 `xclaw-android-arm64.apk`。

```bash
uv run ruff check src tests
uv run pytest -q
uv run xclaw eval all --mode offline --output /tmp/xclaw-benchmark.md
git diff --check
```

## 开源协议

基于 [MIT License](LICENSE) 发布。
