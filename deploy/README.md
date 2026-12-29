# 生产部署资产与脚本说明

以下命令默认在 Xclaw 仓库根目录执行，服务端路径示例统一以 `/opt/xclaw` 为例。

| 文件 | 用途 |
| --- | --- |
| [README.md](README.md) | 生产部署资产安装与运维说明 |
| [Dockerfile.app](Dockerfile.app) | 基于单层基础镜像构建的轻量 3 层应用镜像 |
| [docker-compose.napcat.yml](docker-compose.napcat.yml) | 可选的 NapCat OneBot v11 Compose 叠加配置 |
| [docker-compose.proxy-runtime.yml](docker-compose.proxy-runtime.yml) | 内置 sing-box 代理池的可选只读挂载 |
| [napcat/napcat.json.example](napcat/napcat.json.example) | NapCat 运行时配置示例 |
| [napcat/onebot11.json.example](napcat/onebot11.json.example) | OneBot 正向 WebSocket 服务配置示例 |
| [scripts/rebuild-base-image.sh](scripts/rebuild-base-image.sh) | 构建单层基础镜像 `xclaw-base:local` 与轻量应用镜像 |
| [scripts/hot-update.sh](scripts/hot-update.sh) | 本地或通过 SSH 热更新已提交的 Xclaw 源码 |
| [scripts/vault-sync.sh](scripts/vault-sync.sh) | 将 Obsidian Vault 同步至独立 Git 仓库 |
| [scripts/backup-sync.sh](scripts/backup-sync.sh) | 发布 AES-256 加密异地备份至独立分支 |
| [scripts/sync-common.sh](scripts/sync-common.sh) | 宿主机同步脚本共享的配置读取与 Git 工具函数 |
| [systemd/xclaw-tailscale-aliyun-dns.sh](systemd/xclaw-tailscale-aliyun-dns.sh) | 放行阿里云 VPC DNS 与实例元数据地址的回包规则 |
| [systemd/tailscaled-aliyun-dns.conf](systemd/tailscaled-aliyun-dns.conf) | Tailscale 启动后自动应用阿里云 VPC 规则的 systemd drop-in |
| [systemd/xclaw-local-proxy.service.example](systemd/xclaw-local-proxy.service.example) | 可选的 Docker 网桥代理服务模板 |
| [cron/xclaw.crontab.example](cron/xclaw.crontab.example) | 宿主机每日备份、周报推送与 Vault 同步定时任务模板 |

## 构建基础镜像并启动 Xclaw

请先参照 [本地 Docker Compose 配置](../docs/deploy.md#本地-docker-compose) 准备好 `.env` 与工作区目录。首次部署，或 `pyproject.toml` / `uv.lock` 发生变更时，在 Docker 宿主机上构建基础镜像：

```bash
deploy/scripts/rebuild-base-image.sh
docker compose --profile feishu up -d --no-build --pull never
```

按需选择宿主机对应的 Compose Profile；若启用 OneBot 通道，请先准备好 NapCat 叠加配置。构建脚本会在结束后输出单层基础镜像与轻量应用镜像的层数。如需指定国内 PyPI 镜像源，可通过 `--pypi-index-url` 传入。

低内存宿主机推荐使用单进程合并模式 `docker compose --profile all up -d --no-build --pull never`：`bot-all` 会运行 `xclaw serve-all --with-heartbeat`，自动识别 `.env` 中已配置的通道。若同一 Compose 项目中还运行了 NapCat，请同时附带 NapCat 叠加文件；切换至 `all` Profile 前请先停止原有独立机器人容器，详见 [单进程多通道机器人部署](../docs/deploy.md#单进程多通道机器人部署)。

## 日常源码热更新

轻量应用镜像构建在热缓存 Docker 宿主机上通常仅需数秒至 15 秒。每次发布均直接从固定的 `xclaw-base:local` 派生，保证镜像层数恒定不膨胀。脚本仅打包指定 Git ref 下已提交的 `src/` 与 `README.md`，SSH 远程部署时直接复用宿主机现有的 Compose 配置。

```bash
deploy/scripts/hot-update.sh --host user@example.com --ref HEAD
deploy/scripts/hot-update.sh --local --dashboard-only
deploy/scripts/hot-update.sh --local --profiles feishu,onebot --services "dashboard bot-onebot"
deploy/scripts/hot-update.sh --local --profiles all
```

仅更新看板时使用 `--dashboard-only`，可在发布期间保持所有机器人 WebSocket 长连接不断开。常规更新也只会重建指定的 Xclaw 服务，不会影响 `napcat` 容器。更多主机、Git ref、Profile 与服务参数可执行 `--help` 查看。

## NapCat OneBot v11

先在宿主机 `NAPCAT_DATA_DIR`（默认 `/opt/xclaw-napcat`）下创建配置目录，并将示例文件复制为 `napcat.json` 与 `onebot11.json`。将配置中的示例 WebSocket Token 替换为随机密钥，并在服务端 `.env` 中配置相同的 `XCLAW_ONEBOT_ACCESS_TOKEN`，同时设置 `XCLAW_ONEBOT_WS_URL=ws://napcat:3001`。NapCat 也支持从挂载目录加载分账号配置文件，详见 [NapCat 配置文档](https://napneko.pages.dev/config/basic)。

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.napcat.yml --profile onebot up -d --no-build --pull missing napcat
ssh -N -L 6099:127.0.0.1:6099 user@example.com
```

在宿主机运行 Compose 命令启动 NapCat，在本地工作站建立 SSH 隧道后访问 `http://127.0.0.1:6099/webui/` 扫码登录 QQ。登录完成后使用同一组 Compose 文件启动 Xclaw：

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.napcat.yml --profile onebot up -d --no-build --pull never
```

WebUI 仅绑定在宿主机回环地址 `127.0.0.1`，OneBot WebSocket 端口仅在 Compose 内部网络可达。

## 阿里云 VPC 环境下的 Tailscale 配置

在启用 Tailscale iptables 集成的阿里云 ECS 上，VPC DNS 与实例元数据地址与 Tailscale 的 `100.64.0.0/10` 网段重叠。以下 drop-in 会在宿主网卡上放行这 3 个 VPC 地址的回包（默认网卡为 `eth0`；若网卡名不同，请在 drop-in 中增加 `Environment=XCLAW_WAN_IFACE=<网卡名>`）。参考资料：[阿里云 VPC DNS 地址](https://www.alibabacloud.com/help/en/vpc/dhcp-option-set-and-dns-hostname) · [实例元数据服务](https://www.alibabacloud.com/help/en/ecs/user-guide/configure-network-permissions-for-cloud-assistant-agent) · [Tailscale iptables 议题](https://github.com/tailscale/tailscale/issues/21249)。

```bash
sudo install -m 0755 deploy/systemd/xclaw-tailscale-aliyun-dns.sh /usr/local/sbin/
sudo install -D -m 0644 deploy/systemd/tailscaled-aliyun-dns.conf /etc/systemd/system/tailscaled.service.d/aliyun-dns.conf
sudo systemctl daemon-reload
sudo systemctl restart tailscaled
```

> **移动端直连加速提示**：如需通过手机 4G/5G 网络经 Tailscale 快速访问看板，建议在阿里云 ECS 安全组中放行入站 `UDP 41641`（来源 `0.0.0.0/0`），避免手机因运营商对称 NAT 无法打洞而回退至海外 DERP 中继，详见 [通过 Tailscale 远程与手机访问看板](../docs/deploy.md#通过-tailscale-远程与手机访问看板)。

## 可选 Docker 网桥代理

将 GOST 安装至 `/usr/local/bin/gost`，并将服务模板复制到 `/etc/systemd/system/xclaw-local-proxy.service`。在 `/etc/xclaw/local-proxy.env` 中设置 `XCLAW_PROXY_UPSTREAM` 指向外部上游 HTTP 或 SOCKS5 代理（如 `socks5://proxy.example.com:1080`），然后执行 `sudo systemctl enable --now xclaw-local-proxy` 启用。在 Xclaw 容器 `.env` 中配置 `HTTPS_PROXY=http://host.docker.internal:18080`，并将国内及内网域名写入 `NO_PROXY`。默认监听 `172.17.0.1`，若 Docker 网桥网段不同请同步调整，参考 [GOST CLI 文档](https://gost.run/en/reference/configuration/cmd/)。

看板和 Android 共用服务端的外网访问设置。已有独立代理入口时，可通过 `XCLAW_PROXY_POOL_LDY_URL` 和 `XCLAW_PROXY_POOL_CLAW_URL` 接入。也可启用 [内置代理池](../docs/deploy.md#内置代理池)，由 Dashboard 管理专用 sing-box 进程。

启用内置模块时，将与容器架构匹配的 sing-box 1.12+ 可执行文件和本地代理池源文件放在宿主机，分别用 `PROXY_RUNTIME_BIN_HOST` 与 `PROXY_POOLS_HOST_DIR` 指定位置。首次启动时在 Compose 命令中附加叠加配置。运行 NapCat 时，在同一条命令中带上其叠加文件和所需 Profile。

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.proxy-runtime.yml up -d
```

当 `.env` 启用 `XCLAW_PROXY_RUNTIME_ENABLED=true` 且宿主机项目目录已有代理池叠加文件时，`hot-update.sh` 会自动带上该文件。首次启用前需把叠加文件放到宿主机的 `deploy/` 目录或 Compose 项目根目录。

## 宿主机同步脚本与定时任务（Cron）

宿主机需安装 Bash、Git、SSH、Python 3.6+、支持 PBKDF2 的 OpenSSL 与 `flock`。请使用具备 Docker 执行权限以及 Vault/备份目录写权限的调度账号（能够维持容器 UID/GID 归属），并将同步脚本与公共辅助库一并安装：

```bash
sudo install -d -m 0700 /opt/xclaw-vault-sync
sudo install -m 0755 deploy/scripts/{backup-sync,vault-sync,sync-common}.sh /opt/xclaw-vault-sync/
```

将同步用 SSH 私钥放置在 `/opt/xclaw-vault-sync/id_ed25519`（或通过 `SSH_KEY` 指定），并在调度账号下完成 SSH 主机指纹校验。在宿主机 `.env` 中设置 `XCLAW_VAULT_GIT_REMOTE` 与 `XCLAW_BACKUP_GIT_REMOTE`（示例地址 `git@example.com:owner/vault.git`），Vault 默认分支为 `main`，加密备份默认分支为 `backup`。同时在受保护的 `.env` 中设置强口令 `XCLAW_BACKUP_PASSPHRASE` 并异地妥善留存恢复副本。每次加密备份推送都会以单个孤儿提交覆盖备份分支，详见 [备份与恢复 SQLite 与 Vault](../docs/deploy.md#备份与恢复-sqlite-与-vault)。

在调度账号下运行 `crontab -e` 添加模板中的定时项：默认按宿主机时区每天 03:00 执行备份、每周日 20:00 推送飞书周报、每 15 分钟同步一次 Vault。启用前请根据实际部署路径与目录属主调整变量。
