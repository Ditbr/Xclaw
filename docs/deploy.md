# Deploy Xclaw

## Production deployment assets

See the [deployment asset guide](../deploy/README.md) for the versioned NapCat OneBot overlay, the fixed-depth `xclaw-base:local` and hot-update scripts, and the systemd and host cron templates.

## Local Docker Compose

Use Docker with Compose 2.24 or later so the service-level `.env` can be optional. Run from the repository root. [Compose environment file reference](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/)

On Docker Desktop, create the bind-mount directories with `mkdir -p data vault`. On rootful Linux, provision empty directories for the image's `xclaw` user (UID/GID 10001) before the first start.

```bash
sudo install -d -m 0750 -o 10001 -g 10001 data vault
```

If you are using an existing workspace or Docker reports a permission error, grant that UID write access to the bind-mounted directories and their existing files, including any SQLite WAL sidecars. Adjust for the host UID mapping if using rootless Docker or user namespace remapping. The checked-in `config/` must be readable by the container. Keep the default relative workspace paths from `.env.example`.

```bash
docker compose up -d
docker compose ps
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The dashboard initializes a missing SQLite database and uses read-only connections for its views. It can start without provider keys. For a fresh workspace, use the following commands to sync sources and collect data into the bind mounts. Configure L1 and L2 keys in `.env` before generating a digest.

```bash
docker compose run --rm dashboard xclaw init
docker compose run --rm dashboard xclaw collect
docker compose run --rm dashboard xclaw digest
```

Set `XCLAW_DASHBOARD_ENABLE_ACTIONS=true` to enable the whitelisted remediation API. It defaults to `false` and requires a non-empty `XCLAW_DASHBOARD_TOKEN` sent in the `Authorization: Bearer` header on every action request. Action outcomes are recorded in `data/runtime/dashboard_actions.jsonl`.

### L2 synthesis

| `.env` variable | Default | Behavior |
| --- | --- | --- |
| `XCLAW_L2_STREAM_STRUCTURED` | `true` | Streams structured L2 responses. Set to `false` if your provider rejects streaming options. |
| `XCLAW_L2_CONCURRENCY` | `2` | Limits simultaneous L2 cluster syntheses per run (1–8). |
| `XCLAW_ARXIV_FULLTEXT_ENABLED` | `true` | Fetches sections for selected arXiv papers, trying arXiv HTML, ar5iv HTML, then up to 10 PDF pages if `pypdf` is installed. Uses the abstract when none yields enough text. |
| `XCLAW_ARXIV_FULLTEXT_MAX_CHARS` | `16000` | Caps extracted paper text per item (2,000–40,000 characters). |

### Feishu bot

Create `.env` from `.env.example`, fill in the Feishu app credentials and model settings, and follow the [Feishu setup](../README.md#feishu). Run `/bind` in the target chat to set the scheduled digest destination at runtime without editing `.env`. Use `/unbind` to remove the binding. `XCLAW_FEISHU_DEFAULT_CHAT_ID` takes precedence when set.

| Optional `.env` variable | Behavior |
| --- | --- |
| `XCLAW_TAVILY_API_KEY`, `XCLAW_BOCHA_API_KEY` | Enable general web search. Xclaw tries Tavily first, then Bocha, then the zero-key arXiv, GitHub, and Hacker News fallback. |
| `XCLAW_FEISHU_REPLY_PREFIX` | Sets the default prefix for bot text and cards. Use `/prefix <text>` to set a stored override, and `/prefix clear` to restore the environment default. |
| `XCLAW_FEISHU_ADMIN_OPEN_IDS` | Comma-separated Feishu sender IDs, for example `ou_example1,ou_example2`. A populated list restricts binding, collection, weekly synthesis, profile and prefix updates, and source mutations to those senders. An empty list leaves these actions open to bot users. |
| `XCLAW_VISION_BASE_URL` | OpenAI-compatible Vision API base URL. Defaults to `https://api.siliconflow.cn/v1`. |
| `XCLAW_VISION_API_KEY` | Enables Feishu image QA. The bot sends the image and optional prompt to the configured Vision API. |
| `XCLAW_VISION_MODEL` | Vision model ID. Defaults to `Qwen/Qwen3-VL-30B-A3B-Instruct`. |
| `XCLAW_VAULT_GIT_REMOTE` | Optional remote URL for the independent Vault repository. With a blank remote, sync creates local commits only. |
| `XCLAW_VAULT_GIT_BRANCH` | Vault branch for `xclaw sync-vault`. Defaults to `main`. |

For `deepseek-flash`, the DeepSeek V4.1-Flash peak reference is **$0.30 per million cache-miss input tokens** and **$1.20 per million output tokens**. For each tier that uses that model, set the corresponding `XCLAW_L1_INPUT_USD_PER_MILLION` and `XCLAW_L1_OUTPUT_USD_PER_MILLION` variables, or their `XCLAW_L2_*` counterparts. Xclaw applies flat rates to reported usage. The dashboard sums estimated costs for priced traces and counts unpriced calls separately. [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)

```bash
docker compose --profile feishu up -d
docker compose --profile feishu logs --tail 100 bot
```

Both services use the same image and host workspace. The bot runs Heartbeat, so use a single bot replica for the workspace. To apply changes to `.env`, rerun `up -d --force-recreate` with the same profiles. Use `docker compose --profile feishu config --quiet` to validate both services without printing resolved credentials.

## QQ Official Bot (WebSocket)

1. Create a bot in the QQ Open Platform, enable QQ direct messages and group @mentions, and confirm that the app has WebSocket Gateway access. Copy its AppID and AppSecret into `XCLAW_QQ_APP_ID` and `XCLAW_QQ_APP_SECRET` in `.env`. Add the deployment host’s public egress IP to the production bot’s IP whitelist. For sandbox testing, set `XCLAW_QQ_SANDBOX=true` and configure the test accounts and groups in the platform console. [QQ Open Platform](https://q.qq.com/) · [Tencent setup guide](https://bot.q.qq.com/wiki/)
2. Set `XCLAW_QQ_ADMIN_OPEN_IDS` to a comma-separated list of QQ sender open IDs to restrict admin commands. An empty list allows every QQ sender. `XCLAW_QQ_SANITIZE_URLS=true` defangs outgoing links by default. Set it to `false` if your bot’s URL configuration allows the links you send. [Tencent message API](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md)
3. Start both channels from the same checkout.

   ```bash
   docker compose --profile feishu --profile qq up -d --build
   docker compose --profile feishu --profile qq logs --tail 100 bot bot-qq
   ```

Both channels use the same SQLite database and Obsidian Vault. Run `/bind` in each channel to set its own digest destination. Conversation history and personal memory still follow their chat and sender IDs. The Compose setup runs the collection Heartbeat in Feishu. For QQ-only local operation, install the QQ extra with `uv sync --extra qq --extra llm` and run `xclaw serve-qq`. Add `--with-heartbeat` to run collection on the QQ service. Tencent currently restricts proactive QQ messages, so scheduled QQ reminders and digest pushes may be rejected. Use `/digest` or `/runjob <ID>` in QQ to get the results as replies. [Tencent message API](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md)

## Single-process bot deployment

Run `xclaw serve-all` to auto-detect Feishu, QQ Official, and OneBot from `.env`. Use
`--channels qq,onebot` to select a subset. The channels share one process, event loop, and
embedding provider. Add `--with-heartbeat` to run one collection scheduler, which sends digests
through the first active channel in this order: Feishu, QQ Official, OneBot.

```bash
docker compose --profile all up -d --build
docker compose --profile all logs --tail 100 bot-all
```

The `all` profile starts the dashboard and `bot-all` with Heartbeat enabled. Stop any existing
standalone bot containers before switching profiles to avoid duplicate gateway sessions. When OneBot
uses Compose-managed NapCat, include `-f docker-compose.yml -f deploy/docker-compose.napcat.yml`
in the Compose commands. [NapCat setup](../deploy/README.md#napcat-onebot-v11)

## 阿里云上海 ECS + 宝塔面板（Baota Panel）

### Upload and start the Compose project

1. On the Shanghai ECS instance, install Docker and the Compose plugin through 宝塔面板 or the host package manager. Clone the repository into a directory such as `/opt/xclaw`, or upload the repository and extract it there. Keep `Dockerfile`, `docker-compose.yml`, `pyproject.toml`, `uv.lock`, `README.md`, `src/`, `config/` and `evals/` together.
2. From the checkout, provision the Linux directories as above. Copy `.env.example` to `.env` and restrict the file to the deployment account, for example with `chmod 600 .env`. Generate a value with `openssl rand -hex 32` and set `XCLAW_DASHBOARD_TOKEN` in `.env`. Enter the token in the dashboard after opening it.
3. In 宝塔 **Docker → 容器编排**, use a project directory that contains the checkout. If the panel creates its own project directory when you paste the Compose YAML, place the checkout files and `.env` in that directory before starting, so the build context and relative mounts resolve correctly. Alternatively run `docker compose up -d` from the checkout in the ECS terminal and inspect the containers in 宝塔 **Docker → 容器**. Use the terminal for `docker compose --profile feishu up -d` if your panel does not expose profile selection. [宝塔容器编排](https://docs.bt.cn/user-guide/docker/compose)
4. Verify these bind mounts in the Docker Manager.

   | Host path | Container path | Access |
   | --- | --- | --- |
   | `./data` | `/app/data` | Read/write, including SQLite WAL and checkpoints |
   | `./vault` | `/app/vault` | Read/write, including Markdown notes and digests |
   | `./config` | `/app/config` | Read-only |

Python and dependencies live inside the image, leaving Baota's system Python alone. SQLite and the Markdown Vault provide storage with zero MySQL or Milvus services. Use a host-local filesystem for the SQLite workspace. [SQLite WAL documentation](https://sqlite.org/wal.html)

### Verify the deployment

From the project root, run `docker compose --profile feishu ps` and `docker compose --profile feishu logs --tail 100 bot` to check dashboard health and the Feishu WebSocket connection. With a dashboard token configured, check Overview for vector coverage and priced traces and open Jobs to verify schedule metadata. `/api/jobs` requires the token and masks chat IDs, redacts matching private titles, and omits reminder bodies and watch queries.

On December 4, 2026, live ECS checks confirmed the dashboard healthy and the bot connected after a Compose rollout. Pipeline records cover more than 24 hours. The workspace had 36 synthesized notes, 8 digests including a 7-day weekly synthesis, and 646/646 embedded searchable chunks (100% coverage). A successful Qwen3-VL trace and a live Tavily query confirmed both integrations. The dashboard's priced trace subtotal was about $0.084 USD.

### Private access by SSH

Keep port 8000 closed in the ECS security group. Forward it from your workstation and keep the SSH session open.

```bash
ssh -N -o ExitOnForwardFailure=yes -L 8000:127.0.0.1:8000 user@ecs-host
```

Open the forwarded dashboard at [http://127.0.0.1:8000](http://127.0.0.1:8000) and enter the dashboard token. If the workstation already uses port 8000, change the first port in `-L` and open that local port.

### HTTPS access with Baota Nginx and Basic Auth

Complete the applicable ICP filing before exposing a website from the Shanghai instance. Use a dedicated domain and enable HTTPS in 宝塔 **网站 → 反向代理**. Point the upstream at `http://127.0.0.1:8000`. Keep port 8000 loopback-only and use the HTTPS listener for browser access. [Alibaba Cloud ICP guidance](https://www.alibabacloud.com/help/en/dns/icp-and-dns) · [宝塔反向代理](https://docs.bt.cn/user-guide/site/reverse-proxy/)

Create an Nginx-readable password file outside the site root with `htpasswd -c /www/server/panel/vhost/xclaw.htpasswd operator` using your OS's `htpasswd` utility. Use `-c` only to create the file. In the panel's site configuration, edit the generated root location and add the API location in the same HTTPS server block. Keep proxy caching disabled for both locations.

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

The browser uses Basic Auth for the dashboard page. The page's API requests carry a Bearer token in the same `Authorization` header, so the API location delegates authentication to Xclaw. Keep `XCLAW_DASHBOARD_TOKEN` nonempty for this configuration. Check the Nginx configuration, reload it in Baota, then verify that the root challenges for Basic Auth and `/api/overview` returns HTTP 401 without a token. After both credentials are entered, the dashboard should populate. Use the token form or Bearer header to keep the token out of URLs. [Nginx Basic Auth](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) · [Nginx proxy headers](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header)

### Outbound connectivity from Mainland China

If PyPI downloads stall on your ECS host, add `PYPI_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/` to `.env` and run `docker compose up -d --build`. The mirror serves both the `pip` install of uv and the locked downloads during `uv sync`. For a one-off build, run `docker compose build --build-arg PYPI_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ dashboard` before starting the services. Other mirrors need to preserve PyPI's artifact paths under a `packages/` directory alongside their `simple/` index.

Test the actual source endpoints from the ECS node. If selected external HTTPS sources need a proxy, supply a container-reachable proxy address in `.env` and bypass it for domestic providers.

```dotenv
HTTPS_PROXY=http://proxy.internal.example:3128
NO_PROXY=localhost,127.0.0.1,feishu.cn,.feishu.cn,larksuite.com,.larksuite.com,api.deepseek.com,dashscope.aliyuncs.com,api.siliconflow.cn
```

Include the actual hosts in your configured L1, L2 and embedding base URLs and the Feishu SDK's assigned WebSocket hostname if it falls outside those suffixes. For an HTTP source that needs the proxy, set `HTTP_PROXY` as well. Recreate the enabled services and inspect collection and bot logs. Runtime environment variables apply inside Xclaw containers. Configure Docker's pull/build connectivity separately if the base image or Python packages are unreachable. [HTTPX proxy variables](https://www.python-httpx.org/environment_variables/)

## Back up and restore SQLite and the Vault

Run the online backup from the Compose project directory while the services are up.

```bash
docker compose exec -T dashboard xclaw backup --keep 7
```

On a local install, run `uv run --no-sync xclaw backup --keep 7`. The CLI takes a WAL-safe snapshot with SQLite's Backup API, runs `PRAGMA quick_check`, and archives that snapshot with the Vault. The default destination is `data/backups/`, with the latest seven archives retained. Use `--output-dir` to choose another writable location. Quiesce workspace writers first if you need SQLite and Vault contents from the same point in time.

Completed heartbeat and digest runs prune checkpoints older than `XCLAW_CHECKPOINT_RETENTION_DAYS` (14 days) and traces older than `XCLAW_TRACE_RETENTION_DAYS` (90 days). Active runs retain their telemetry, and the latest resumable run retains its checkpoints. Set either retention period to `0` to disable its pruning. `xclaw backup` also prunes before snapshotting, with `--no-prune` available for a single backup.

For off-site disaster recovery, run the CLI from a host with Git, OpenSSL with PBKDF2 support, and access to a dedicated backup branch. Set the following values in the local `.env` and supply a strong `XCLAW_BACKUP_PASSPHRASE`. Keep the passphrase in a separate recovery location.

```dotenv
XCLAW_BACKUP_GIT_REMOTE=git@example.com:owner/vault.git
XCLAW_BACKUP_GIT_BRANCH=backup
```

`xclaw sync-backup` uploads the latest local archive. Add `--archive` to select another archive, or `--dry-run` to prepare the Git snapshot without pushing. Use `xclaw backup --sync-offsite` to upload immediately after creating an archive. Each upload force-replaces the dedicated branch with a single root commit containing the encrypted archive and its SHA-256 checksums.

To recover the off-site archive, clone the backup branch and run the following from the Xclaw workspace with the original passphrase configured. Compare the printed SHA-256 with `plaintext_sha256` in the cloned `manifest.json` before restoring.

```bash
git clone --branch backup --single-branch git@example.com:owner/vault.git recovery
xclaw decrypt-backup recovery/xclaw-backup.tar.gz.enc -o recovered.tar.gz
```

To restore, stop all workspace processes and move the existing `data/` and `vault/` aside as a rollback copy. Extract the archive at the project root so the snapshot lands at `data/xclaw.db` with no stale WAL sidecars. Restore directory ownership and permissions, run `sqlite3 data/xclaw.db 'PRAGMA quick_check;'`, and restart with the usual Compose profiles. Confirm notes and a known run are visible. Keep a separate protected copy of configuration and credentials. [SQLite Backup API](https://www.sqlite.org/backup.html)

## Schedule a weekly Feishu report

Configure the L2 provider and Feishu app credentials. Set the destination with `/bind` or `XCLAW_FEISHU_DEFAULT_CHAT_ID`. This crontab entry runs every Monday at 09:00 in the scheduler's local time. Use Asia/Shanghai as the scheduler timezone for 09:00 Beijing time. Run it under a host account with Docker access and adjust the project path if needed.

```cron
0 9 * * 1 cd /opt/xclaw && docker compose exec -T dashboard xclaw weekly --days 7 --push-feishu
```

## Sync the Obsidian Vault with Git

Run on the host or a local workstation with Git, uv, and write access to the Vault. The slim Compose image intentionally omits `git`. Set `XCLAW_VAULT_DIR` if the Vault is outside the checkout's default `vault/`. Configure `XCLAW_VAULT_GIT_REMOTE` and make the remote accessible to the account running the command.

```bash
uv sync --frozen
uv run --no-sync xclaw sync-vault --dry-run
uv run --no-sync xclaw sync-vault
```

The command initializes the Vault's own Git repository on first use, including on a dry run. Use `--dry-run` to count changes before committing or pushing. A regular sync commits Vault changes and pushes when a remote is configured. Its scope is the Vault directory.
