# Deploy Xclaw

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

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The dashboard initializes a missing SQLite database and uses read-only database connections to serve requests. It can start without provider keys. For a fresh workspace, use the following commands to sync sources and collect data into the bind mounts. Configure L1 and L2 keys in `.env` before generating a digest.

```bash
docker compose run --rm dashboard xclaw init
docker compose run --rm dashboard xclaw collect
docker compose run --rm dashboard xclaw digest
```

### Feishu bot

Create `.env` from `.env.example`, fill in the Feishu app credentials and model settings, and follow the [Feishu setup](../README.md#feishu). Run `/bind` in the target chat to set the scheduled digest destination at runtime without editing `.env`. Use `/unbind` to remove the binding. `XCLAW_FEISHU_DEFAULT_CHAT_ID` takes precedence when set.

| Optional `.env` variable | Behavior |
| --- | --- |
| `XCLAW_TAVILY_API_KEY`, `XCLAW_BOCHA_API_KEY` | Enable general web search. Xclaw tries Tavily first, then Bocha, then the zero-key arXiv, GitHub, and Hacker News fallback. |
| `XCLAW_FEISHU_REPLY_PREFIX` | Sets the default prefix for bot text and cards. Use `/prefix <text>` to set a stored override, and `/prefix clear` to restore the environment default. |

```bash
docker compose --profile feishu up -d
docker compose --profile feishu logs --tail 100 bot
```

Both services use the same image and host workspace. The bot runs Heartbeat, so use a single bot replica for the workspace. To apply changes to `.env`, rerun `up -d --force-recreate` with the same profiles. Use `docker compose --profile feishu config --quiet` to validate both services without printing resolved credentials.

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

The workspace database is `data/xclaw.db`. SQLite may keep committed changes in `data/xclaw.db-wal` while running. For a database-only snapshot, use the host's SQLite CLI `.backup` command. Use a new destination outside `data/` and run backup commands as an account with access to the bind mounts. On a rootful Linux host with the permissions above, run `sqlite3` and `tar` with `sudo` if needed.

```bash
mkdir -p backups
sqlite3 data/xclaw.db '.backup backups/xclaw.db'
sqlite3 backups/xclaw.db 'PRAGMA quick_check;'
```

For a matched database and Vault snapshot, stop all services and any standalone Xclaw processes that use the workspace, then archive both directories. Restart using the same profile you normally run.

```bash
mkdir -p backups
docker compose --profile feishu stop
tar -czf "backups/xclaw-workspace-$(date +%Y%m%d-%H%M%S).tgz" data vault
docker compose up -d
```

To restore, stop all workspace processes and move the existing `data/` and `vault/` aside as a rollback copy. Extract a matched archive in the project root. For a database-only restore, install the backup as `data/xclaw.db` in a clean data directory so stale sidecars stay with the old copy, and pair it with the Vault from the corresponding point in time. Restore ownership and permissions, run `sqlite3 data/xclaw.db 'PRAGMA quick_check;'` and start the normal services. Confirm notes and a known run are visible. Keep a separate protected copy of your configuration and credentials if needed. [SQLite CLI backup](https://www.sqlite.org/cli.html) · [SQLite WAL lifecycle](https://sqlite.org/wal.html#the_wal_file)
