# Xclaw 部署与运维手册

## 生产部署资产

关于版本化的 NapCat OneBot 叠加配置、固定层数 `xclaw-base:local` 基础镜像、热更新脚本，以及 systemd 与宿主机 cron 模板，请参阅 [生产部署资产与脚本说明](../deploy/README.md)。

## 本地 Docker Compose

请使用 Docker 及 Compose 2.24 及以上版本，以支持可选的服务级 `.env` 文件；以下命令均在仓库根目录执行，详见 [Docker Compose 环境变量文档](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/)。

在 Docker Desktop 上可直接执行 `mkdir -p data vault` 创建挂载目录；在 Linux（rootful Docker）上，首次启动前请先为镜像内的 `xclaw` 用户（UID/GID `10001`）创建目录并授权：

```bash
sudo install -d -m 0750 -o 10001 -g 10001 data vault
```

若复用已有工作区或 Docker 报权限不足，请确保 UID `10001` 对挂载目录及其中的文件（含 SQLite WAL 伴生文件）具备写权限；若启用 rootless Docker 或用户命名空间映射，请按宿主机实际 UID 映射调整。仓库自带的 `config/` 目录需对容器可读，并建议保留 `.env.example` 中的默认相对路径。

```bash
docker compose up -d
docker compose ps
```

随后访问 [http://127.0.0.1:8000](http://127.0.0.1:8000)。看板在数据库缺失时会自动初始化，且日常视图查询使用只读连接，无需提前配置模型 Key 即可启动。对于全新工作区，可按如下命令初始化信源、采集原始条目并生成简报（执行 `digest` 前请先在 `.env` 中配置 L1/L2 模型 Key）：

```bash
docker compose run --rm dashboard xclaw init
docker compose run --rm dashboard xclaw collect
docker compose run --rm dashboard xclaw digest
```

将 `XCLAW_DASHBOARD_ENABLE_ACTIONS=true` 写入 `.env` 可启用看板白名单自愈与控制接口（默认 `false`），启用时必须配置非空 `XCLAW_DASHBOARD_TOKEN`，且每次写操作请求均须通过 `Authorization: Bearer` 头鉴权。所有动作执行结果都会脱敏记录至 `data/runtime/dashboard_actions.jsonl`。

### L2 精读合成配置

| `.env` 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `XCLAW_L2_STREAM_STRUCTURED` | `true` | 流式输出结构化 L2 响应；若模型服务商不支持流式选项可设为 `false`。 |
| `XCLAW_L2_CONCURRENCY` | `2` | 每次运行并行合成的 L2 聚类数上限（1–8）。 |
| `XCLAW_ARXIV_FULLTEXT_ENABLED` | `true` | 为入选 arXiv 论文拉取正文分节，依次尝试 arXiv HTML、ar5iv HTML 以及（安装 `pypdf` 时）最多前 10 页 PDF；均不足时回退摘要。 |
| `XCLAW_ARXIV_FULLTEXT_MAX_CHARS` | `16000` | 单篇论文抽取正文字符上限（2,000–40,000）。 |
| `XCLAW_ARXIV_FULLTEXT_TIMEOUT_SECONDS` | `12.0` | 单次正文源拉取超时上限（秒，受 `XCLAW_HTTP_TIMEOUT_SECONDS` 封顶）。 |
| `XCLAW_ARXIV_FULLTEXT_FAILURE_THRESHOLD` | `3` | 单主机（`arxiv.org` / `ar5iv.labs.arxiv.org` 各自独立）连续瞬时失败触发熔断的阈值；HTTP `404` 不计入熔断。 |
| `XCLAW_ARXIV_FULLTEXT_COOLDOWN_SECONDS` | `600.0` | 熔断冷却时长（秒），冷却期内直接跳过该主机避免串行阻塞；设为 `0` 关闭熔断。 |

### 飞书机器人

从 `.env.example` 复制创建 `.env`，填入飞书应用凭据与模型配置，并按照 [飞书机器人配置说明](../README.md#飞书机器人与常用命令) 开启长连接模式。在目标飞书会话中发送 `/bind` 即可在运行时绑定定时简报推送目标（无需改 `.env`），发送 `/unbind` 可解除绑定；若配置了 `XCLAW_FEISHU_DEFAULT_CHAT_ID`，环境变量优先级更高。

| 可选 `.env` 变量 | 说明 |
| --- | --- |
| `XCLAW_FEISHU_TRANSPORT` | 飞书长连接传输层，默认 `lite`（轻量纯 Python 传输，零 `lark_oapi` 导入，显著降低内存占用）；如需回退官方 SDK 可设为 `sdk`。 |
| `XCLAW_ONEBOT_PLUGIN_PATHS` | 可选的外部 OneBot 插件路径（逗号分隔 `.py` 文件或目录，如 `config/plugins`），支持存储初始化、别名回退、提示词/帮助注入、工具注册与消息拦截 6 项扩展点。 |
| `XCLAW_TAVILY_API_KEY`、`XCLAW_BOCHA_API_KEY` | 开启通用联网搜索。依次优先调用 Tavily（支持逗号分隔多 Key 轮询容灾）、Bocha，最终回退至零 Key 的 arXiv、GitHub 与 Hacker News 搜索。 |
| `XCLAW_FEISHU_REPLY_PREFIX` | 机器人回复文本与卡片的默认前缀；可在群内用 `/prefix <文本>` 动态覆盖，用 `/prefix clear` 恢复默认。 |
| `XCLAW_FEISHU_ADMIN_OPEN_IDS` | 逗号分隔的飞书管理员 `open_id` 列表（例如 `ou_example1,ou_example2`）。非空时，仅列表内成员可执行绑定、采集、周报、画像/前缀修改、信源增删与入库操作；留空则对所有机器人用户开放。 |
| `XCLAW_VISION_BASE_URL` | OpenAI 兼容视觉模型接口地址，默认 `https://api.siliconflow.cn/v1`。 |
| `XCLAW_VISION_API_KEY` | 启用图片理解问答（机器人会将用户图片及附言发送至视觉模型接口）。 |
| `XCLAW_VISION_MODEL` | 视觉模型名称，默认 `Qwen/Qwen3-VL-30B-A3B-Instruct`。 |
| `XCLAW_VAULT_GIT_REMOTE` | 独立 Obsidian Vault 仓库的远端地址；留空时仅在本地提交。 |
| `XCLAW_VAULT_GIT_BRANCH` | `xclaw sync-vault` 同步的目标分支，默认 `main`。 |

对于 `deepseek-flash`，可参考 DeepSeek V4.1-Flash 峰值基准价 **每百万未命中缓存输入 Token \$0.30**、**每百万输出 Token \$1.20**，在对应层级设置 `XCLAW_L1_INPUT_USD_PER_MILLION`、`XCLAW_L1_OUTPUT_USD_PER_MILLION`（或 `XCLAW_L2_*`）。Xclaw 按上报用量乘以单价核算估算成本，看板会分别汇总已定价调用的成本与未定价调用数，详见 [DeepSeek 定价文档](https://api-docs.deepseek.com/quick_start/pricing/)。

```bash
docker compose --profile feishu up -d
docker compose --profile feishu logs --tail 100 bot
```

看板与机器人共享同一镜像和宿主机工作区。因机器人内置心跳调度器，同一工作区只应运行单个机器人实例。修改 `.env` 后，使用相同 Profile 执行 `up -d --force-recreate` 使其生效；可用 `docker compose --profile feishu config --quiet` 校验配置语法而不输出明文密钥。

## QQ 官方机器人（WebSocket）

1. 在 [QQ 开放平台](https://q.qq.com/) 创建机器人，开启 QQ 单聊与群聊 `@` 消息能力，确认已开通 WebSocket Gateway 权限。将 AppID 与 AppSecret 填入 `.env` 的 `XCLAW_QQ_APP_ID` 与 `XCLAW_QQ_APP_SECRET`，并把部署主机公网出口 IP 加入正式环境 IP 白名单。沙箱联调时设置 `XCLAW_QQ_SANDBOX=true` 并在平台后台配置测试账号与测试群。参考 [腾讯官方接入文档](https://bot.q.qq.com/wiki/)。
2. 设置 `XCLAW_QQ_ADMIN_OPEN_IDS`（逗号分隔的发送者 OpenID）限制管理命令权限；留空则对所有 QQ 用户开放。`XCLAW_QQ_SANITIZE_URLS=true` 默认对出站链接做安全转义，若机器人后台已配置域名白名单允许发链接可设为 `false`，详见 [腾讯消息 API 文档](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md)。
3. 在同一代码目录下同时启动双通道：

   ```bash
   docker compose --profile feishu --profile qq up -d --build
   docker compose --profile feishu --profile qq logs --tail 100 bot bot-qq
   ```

各通道共享同一份 SQLite 数据库与 Obsidian Vault；在各通道发送 `/bind` 可分别绑定各自的简报推送目标，对话历史与个人记忆均按会话与发送者隔离。上述分拆 Compose 模式由飞书服务承担心跳采集；若仅本地运行 QQ 通道，可执行 `uv sync --extra qq --extra llm` 并运行 `xclaw serve-qq`（追加 `--with-heartbeat` 开启采集）。受腾讯官方对 QQ 主动消息的限制，定时提醒或定时简报主动推送可能被拒，可随时在 QQ 中发送 `/digest` 或 `/runjob <ID>` 通过被动回复获取结果。

## 单进程多通道机器人部署

运行 `xclaw serve-all` 可根据 `.env` 自动检测并托管飞书、QQ 官方与 OneBot 通道（也可用 `--channels qq,onebot` 手动指定子集）。多通道共享同一进程、事件循环、`EmbeddingProvider` 与模型连接池；追加 `--with-heartbeat` 即可启用单一心跳调度器，并按「飞书 → QQ 官方 → OneBot」顺序通过首个活跃通道推送简报。

```bash
docker compose --profile all up -d --build
docker compose --profile all logs --tail 100 bot-all
```

`all` Profile 会同时启动看板与启用心跳的 `bot-all`。切换前请先停止原有独立通道机器人容器，避免同一通道建立重复网关会话。若 OneBot 搭配 Compose 托管的 NapCat，请在命令中附带 `-f docker-compose.yml -f deploy/docker-compose.napcat.yml`，参见 [NapCat OneBot v11](../deploy/README.md#napcat-onebot-v11)。

## 阿里云上海 ECS + 宝塔面板

### 上传代码并启动 Compose 项目

1. 在上海 ECS 实例上通过宝塔面板或系统包管理器安装 Docker 与 Docker Compose 插件。将仓库克隆或解压至 `/opt/xclaw` 等目录，确保 `Dockerfile`、`docker-compose.yml`、`pyproject.toml`、`uv.lock`、`README.md`、`src/`、`config/` 与 `evals/` 完整位于同一目录。
2. 在项目根目录按前文方式初始化 `data/`、`vault/` 权限；复制 `.env.example` 为 `.env` 并收紧文件权限（`chmod 600 .env`）；用 `openssl rand -hex 32` 生成强密钥填入 `XCLAW_DASHBOARD_TOKEN`，打开看板后在右上角填入该 Token 连接。
3. 在宝塔 **Docker → 容器编排** 中指向包含仓库文件的项目目录（若面板新建独立目录存放 Compose YAML，请先将代码与 `.env` 同步放入该目录以保证构建上下文与相对挂载路径正确）；也可以直接在 ECS 终端运行 `docker compose --profile all up -d` 并在宝塔 **Docker → 容器** 中查看状态，参考 [宝塔容器编排文档](https://docs.bt.cn/user-guide/docker/compose)。
4. 在容器管理中确认以下挂载映射：

   | 宿主机路径 | 容器内路径 | 权限说明 |
   | --- | --- | --- |
   | `./data` | `/app/data` | 读写（含 SQLite 数据库、WAL 与检查点） |
   | `./vault` | `/app/vault` | 读写（含 Markdown 精读笔记与简报） |
   | `./config` | `/app/config` | 只读 |

Python 运行时与全部依赖均封装在容器镜像内，不干扰宝塔宿主机 Python 环境；存储完全由 SQLite 与本地 Markdown Vault 承担，无需额外部署 MySQL 或向量数据库。SQLite 工作区务必置于宿主机本地文件系统，详见 [SQLite WAL 文档](https://sqlite.org/wal.html)。

### 验证部署

在项目根目录执行 `docker compose --profile all ps` 与 `docker compose --profile all logs --tail 100 bot-all` 检查看板健康状态与机器人连接日志。配置 `XCLAW_DASHBOARD_TOKEN` 后，在看板中查看总览页的向量覆盖率与已定价调用，并打开 Scheduled Jobs 页面核对日程归属与详情；`/api/jobs` 强制 Bearer Token 鉴权，列表自动脱敏会话 ID 与敏感标题，且不返回正文内容。

### 通过 SSH 隧道私网访问

保持 ECS 安全组关闭 8000 端口，在本地工作站通过 SSH 端口转发访问：

```bash
ssh -N -o ExitOnForwardFailure=yes -L 8000:127.0.0.1:8000 user@ecs-host
```

保持 SSH 会话运行，在本地浏览器打开 [http://127.0.0.1:8000](http://127.0.0.1:8000) 并填入 Dashboard Token。若本机 8000 端口已被占用，可修改 `-L` 前半段的本地端口。

### 通过 Tailscale 远程与手机访问看板

推荐使用 `tailscale serve --bg http://127.0.0.1:8000` 为仅 Tailnet 可达的看板自动签发私网 HTTPS 证书，无需公网暴露 8000 端口、无需域名备案。

为保证**手机 4G/5G 网络下也能秒开看板**，请注意以下两项优化：

1. **在阿里云 ECS 安全组放行入站 `UDP 41641`（最关键）**：
   - 桌面端通常处于圆锥 NAT 下，可与 ECS 双向打洞直连（延迟约 30ms）；但国内手机蜂窝网络多为对称 NAT（Hard NAT），若阿里云安全组拦截外部主动发往 ECS `UDP 41641` 的数据包，手机端会无法直连而被迫回退至海外 DERP 中继（如 `lax` 洛杉矶，单次往返延迟高达 `330ms–2,300ms`）。
   - 在阿里云控制台 → ECS 安全组 → 入方向添加规则：**协议 `UDP`、端口范围 `41641/41641`、授权对象 `0.0.0.0/0`**。Tailscale 底层基于 WireGuard 公钥认证，未授权 UDP 包会被直接静默丢弃，不会暴露任何明文服务。
   - 放行后可在 ECS 上执行 `tailscale ping <手机主机名>` 验证已切换为 `via <IP>:<port>` 直连而非 `via DERP(...)`。
2. **看板内置 HTTP 传输加速**：
   - 看板服务端已默认开启全量 GZip 压缩（首页 HTML 压缩约 74%，`/api/snapshot` 等 JSON 接口压缩约 75%–82%）、静态首页 `ETag` + `304 Not Modified` 条件协商（`/api/*` 仍严格保持 `Cache-Control: no-store`），以及首屏单请求合并与前端纯内存 SWR 视图缓存，即使在弱网或中继环境下也能显著缩短首屏与切页等待时间。
3. **Android 独立原生客户端（免系统 VPN）**：
   - 如希望在手机上彻底免开系统 Tailscale 客户端并与手机其他代理/VPN App 共存，可直接安装本仓库自带的 [Xclaw Android 客户端](../mobile/android/README.md)（进程内嵌 Go `tsnet v1.106.6` 用户态节点、Android Keystore 加密托管 Token、自动折叠网页冗余控件并联动实体/手势返回键，可从 GitHub Actions `Android APK` 直接下载安装包）。

### 使用宝塔 Nginx 与 Basic Auth 暴露 HTTPS

若需通过公网域名从上海 ECS 对外提供访问，请先完成相应的 ICP 备案。在宝塔 **网站 → 反向代理** 中为独立域名开启 HTTPS 并将上游指向 `http://127.0.0.1:8000`，同时保持 8000 端口仅监听回环地址。参考 [阿里云备案指南](https://www.alibabacloud.com/help/en/dns/icp-and-dns) · [宝塔反向代理文档](https://docs.bt.cn/user-guide/site/reverse-proxy/)。

使用系统 `htpasswd` 在网站根目录之外创建 Nginx 可读的密码文件：`htpasswd -c /www/server/panel/vhost/xclaw.htpasswd operator`（仅首次创建时带 `-c`）。在宝塔站点配置的同一 HTTPS `server` 块中配置根路径与 `/api/` 转发，并对两处均关闭代理缓存：

```nginx
location / {
    auth_basic "Xclaw dashboard";
    auth_basic_user_file /www/server/panel/vhost/xclaw.htpasswd;
    proxy_set_header Authorization "";
    proxy_pass http://127.0.0.1:8000;
}

location ^~ /api/ {
    auth_basic off;
    proxy_set_header Authorization $http_authorization;
    proxy_pass http://127.0.0.1:8000;
}
```

浏览器访问页面时使用 Basic Auth，页面内发出的 `/api/` 请求在 `Authorization` 头携带 Bearer Token 并交由 Xclaw 自身鉴权（务必配置非空 `XCLAW_DASHBOARD_TOKEN`）。重载 Nginx 后验证根路径弹出 Basic Auth、无 Token 访问 `/api/overview` 返回 HTTP 401，两重凭据通过后看板即可正常加载；请始终通过页面表单或 Bearer 请求头传递 Token，切勿将 Token 放入 URL。参考 [Nginx Basic Auth](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) · [Nginx proxy_set_header](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header)。

### 中国大陆环境出网与镜像源配置

若在 ECS 构建镜像时 PyPI 下载缓慢，可在 `.env` 中设置 `PYPI_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/` 后执行 `docker compose up -d --build`（会同时用于安装 `uv` 与 `uv sync` 依赖）；单次构建也可通过 `docker compose build --build-arg PYPI_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ dashboard` 传入。如改用其他镜像源，需确保其在 `simple/` 旁保留标准的 `packages/` 路径结构。

若部分海外 HTTPS 信息源、公网链接入库或 arXiv 正文增强需要代理，请在 `.env` 中配置容器可达的代理地址，并将国内服务商及宿主机网桥 IP 列入 `NO_PROXY` 直连：

```dotenv
HTTPS_PROXY=http://proxy.internal.example:3128
HTTP_PROXY=http://proxy.internal.example:3128
NO_PROXY=localhost,127.0.0.1,::1,172.17.0.1,napcat,dashboard,host.docker.internal,feishu.cn,.feishu.cn,larksuite.com,.larksuite.com,api.deepseek.com,dashscope.aliyuncs.com,api.siliconflow.cn,.qq.com,.pushplus.plus,.gh-proxy.org,gitee.com
# 可选：为强制隔离环境代理的模块（URL 入库、自定义 RSS、arXiv 正文增强及 Android 更新中继兜底）显式指定可信外网代理
XCLAW_OUTBOUND_PROXY_URL=http://proxy.internal.example:3128
# 可选：看板与 Android 运行时代理池使用的 Xclaw 专用本地入口
XCLAW_PROXY_POOL_LDY_URL=http://host.docker.internal:18082
XCLAW_PROXY_POOL_CLAW_URL=http://host.docker.internal:18083
```

启用 `XCLAW_DASHBOARD_ENABLE_ACTIONS=true` 并配置非空 Dashboard Token 后，可在看板「机器人与权限 → 外网访问」或 Android「设置 → 外网访问」选择 **不使用代理（直连）**、**ldy** 或 **claw**。两端读写同一个服务端 SQLite 策略；App 不会将选择保存到服务器配置档。未配置端点的代理池会显示为不可用，API 与审计只记录池名称，不返回代理 URL、订阅地址或认证信息。

未设置运行时策略时沿用 `XCLAW_*PROXY_URL` 与环境代理。显式直连会绕过专用代理和环境代理，显式代理池会覆盖它们。校园或其他需要固定 L1/L2 出口的部署可同时设置 `XCLAW_LLM_PRESERVE_DEDICATED_PROXY=true` 和 `XCLAW_LLM_PROXY_URL`，让 L1/L2 模型调用和探活始终使用专用代理。策略适用于 Xclaw 联网搜索、URL 入库、RSS/普通采集、arXiv 正文、模型、Embedding、视觉、生图与 Android 更新中继。每个新操作读取一次路由快照，「恢复启动配置」会删除运行时选择。

若使用 sing-box 提供两个池，建议新增仅监听 Docker 网桥的 Xclaw 专用 mixed inbound，并按 inbound 固定到对应 outbound。下面是需合并进现有配置的片段，outbound 名称仅为占位符，实际网桥地址应按部署环境调整，且不得向公网开放无认证代理：

```json
{
  "inbounds": [
    {"type": "mixed", "tag": "xclaw-ldy", "listen": "172.17.0.1", "listen_port": 18082},
    {"type": "mixed", "tag": "xclaw-claw", "listen": "172.17.0.1", "listen_port": 18083}
  ],
  "route": {
    "rules": [
      {"inbound": "xclaw-ldy", "outbound": "ldy-outbound"},
      {"inbound": "xclaw-claw", "outbound": "claw-outbound"}
    ]
  }
}
```

保留现有 inbound、outbound 和其他路由规则，尤其不要通过修改 sing-box 全局 `route.final` 实现 Xclaw 代理池切换。修改后先执行 `sing-box check` 再重载对应服务，并在看板分别选择三个选项验证新请求。

> **注意**：
> 1. `HTTP_PROXY` / `HTTPS_PROXY` 适用于默认 `httpx` 客户端（常规采集器与联网搜索）；`httpx` 不解析 `NO_PROXY` 中的 CIDR 网段（如 `172.17.0.0/16`），内部地址请直接列出主机名或精确 IP（如 `172.17.0.1`、`napcat`、`host.docker.internal`）。
> 2. 出于 SSRF 防护，公网 URL 入库、自定义 RSS、arXiv 正文增强与 Android 更新中继默认 `trust_env=False`（忽略环境代理）；如需走可信外网代理，请显式配置 `XCLAW_OUTBOUND_PROXY_URL`（仍会逐跳校验重定向与拦截私网/回环/本地主机名，并由看板 `outbound_proxy` 自动探活）。修改后重建对应容器并查看采集与机器人日志。上述环境变量作用于容器运行期，Docker 镜像拉取/构建代理需单独配置，详见 [HTTPX 代理环境变量文档](https://www.python-httpx.org/environment_variables/)。

### 内置代理池

在 Dashboard 同一进程中托管两个 Xclaw 专用池时，使用 sing-box 1.12+，并通过 `.env` 配置本地 sing-box JSON 或 Clash YAML 导出文件。按需为 `ldy`、`claw` 或两个池配置来源。源文件可能包含凭据，应保存于受限目录并通过只读挂载提供给 Dashboard。

```dotenv
XCLAW_PROXY_RUNTIME_ENABLED=true
XCLAW_PROXY_POOL_LDY_SOURCE=/app/proxy-pools/ldy.yaml
XCLAW_PROXY_POOL_CLAW_SOURCE=/app/proxy-pools/claw.json
XCLAW_PROXY_POOL_LDY_URL=http://dashboard:18082
XCLAW_PROXY_POOL_CLAW_URL=http://dashboard:18083
```

分别使用 `XCLAW_PROXY_POOL_LDY_LABEL`、`XCLAW_PROXY_POOL_CLAW_LABEL` 自定义池标签。分容器运行的机器人通过 Compose 内部 `dashboard` 服务名访问监听端口。单进程本地使用时，可省略池 URL，Xclaw 会根据 `XCLAW_PROXY_POOL_*_LISTEN` 计算端点。混合代理入口供可信网络内的 Xclaw 组件使用，请保持 Compose 默认的端口隔离，本机部署可将入口限制到回环地址。挂载和热更新方式见 [部署脚本说明](../deploy/README.md#可选-docker-网桥代理)。

Dashboard 启动时会编译配置并监管 sing-box，生成的配置默认位于数据目录的 `runtime/proxy-pools/`。通过看板或 `POST /api/network-policy/runtime/{action}` 可执行 `start`、`stop`、`reload` 或 `restart`。替换只读来源文件后，执行 `reload` 读取更新后的节点。`GET /api/network-policy` 返回状态、节点数和监听结果，操作写入审计日志。

命令 `xclaw proxy-runtime --check-only` 会调用 sing-box 检查临时编译配置。独立运行时，可在未启动同工作区 Dashboard 托管实例的情况下使用 `xclaw proxy-runtime`。如需为指定节点域名保留最近可用的 DNS 地址，填写 `XCLAW_PROXY_RUNTIME_LKG_DNS_DOMAIN` 与 `XCLAW_PROXY_RUNTIME_LKG_DNS_UPSTREAMS`（逗号分隔的 IP），并让节点的 `domain_resolver` 指向 `XCLAW_PROXY_RUNTIME_LKG_DNS_TAG`。初始地址可来自 `XCLAW_PROXY_RUNTIME_LKG_DNS_SEED_FILE` 指定的只读 JSON，其中 `ip` 应为该节点的公网 IPv4。

## 备份与恢复 SQLite 与 Vault

服务运行期间可在 Compose 项目目录直接执行在线热备：

```bash
docker compose exec -T dashboard xclaw backup --keep 7
```

本地安装可执行 `uv run --no-sync xclaw backup --keep 7`。命令通过 SQLite Backup API 生成 WAL 一致性快照、执行 `PRAGMA quick_check` 校验，并与 Vault 一并打包至 `data/backups/`（默认保留最近 7 份，可通过 `--output-dir` 指定目录）。如需严格要求 SQLite 与 Vault 处于同一时刻点，可先暂停写入进程。

每次完成心跳或简报任务后，系统会自动清理超过 `XCLAW_CHECKPOINT_RETENTION_DAYS`（默认 14 天）的检查点与超过 `XCLAW_TRACE_RETENTION_DAYS`（默认 90 天）的链路记录；活跃运行与最新可续跑任务的检查点会被保留，设为 `0` 可关闭自动清理。`xclaw backup` 默认也会在快照前执行一次清理（可加 `--no-prune` 跳过）。

如需异地加密灾备，请在安装了 Git 与支持 PBKDF2 的 OpenSSL 的宿主机上配置专用备份分支，并在 `.env` 中设置强口令 `XCLAW_BACKUP_PASSPHRASE`（务必在独立位置留存恢复口令）：

```dotenv
XCLAW_BACKUP_GIT_REMOTE=git@example.com:owner/vault.git
XCLAW_BACKUP_GIT_BRANCH=backup
```

`xclaw sync-backup` 会加密推送最新本地归档（支持 `--archive` 指定文件、`--dry-run` 仅生成本地快照不推送）；`xclaw backup --sync-offsite` 则在本地备份完成后立即上传。每次推送都会以单个根提交覆盖备份分支，包含加密归档及 SHA-256 校验清单。

恢复异地备份时，先克隆备份分支，再在配置了原口令的 Xclaw 工作区解密，并核对解密输出的 SHA-256 与清单 `manifest.json` 中的 `plaintext_sha256` 一致（也可附加 `--manifest recovery/manifest.json` 自动校验）：

```bash
git clone --branch backup --single-branch git@example.com:owner/vault.git recovery
xclaw decrypt-backup recovery/xclaw-backup.tar.gz.enc -o recovered.tar.gz
```

实际还原前请先停止所有工作区进程，将现有 `data/` 与 `vault/` 移走留作回滚副本；在项目根目录解压归档使数据库落位在 `data/xclaw.db`（确保无陈旧 `-wal`/`-shm` 文件残留），恢复目录属主权限，运行 `sqlite3 data/xclaw.db 'PRAGMA quick_check;'` 验证完整后按原 Profile 启动服务并核对笔记与历史记录。配置文件与凭据请单独加密留存，参考 [SQLite Backup API 文档](https://www.sqlite.org/backup.html)。

## 定时推送飞书周报

配置好 L2 模型与飞书应用凭据并通过 `/bind` 或 `XCLAW_FEISHU_DEFAULT_CHAT_ID` 指定推送会话后，可在具备 Docker 权限的宿主机账号 crontab 中添加如下条目（按宿主机时区每周一 09:00 运行，北京时间请使用 `Asia/Shanghai`）：

```cron
0 9 * * 1 cd /opt/xclaw && docker compose exec -T dashboard xclaw weekly --days 7 --push-feishu
```

## 通过 Git 同步 Obsidian Vault

请在安装了 Git、uv 且对 Vault 具备写权限的宿主机或工作站执行（轻量运行时镜像刻意不包含 `git`）。若 Vault 不在默认 `./vault/`，请设置 `XCLAW_VAULT_DIR`，并配置好当前账号可推送的 `XCLAW_VAULT_GIT_REMOTE`：

```bash
uv sync --frozen
uv run --no-sync xclaw sync-vault --dry-run
uv run --no-sync xclaw sync-vault
```

首次运行（包括 `--dry-run`）会自动在 Vault 目录内初始化独立 Git 仓库；`--dry-run` 仅统计变更而不提交推送，常规运行会自动提交并推送至远端分支，作用范围严格限定在 Vault 目录内。
