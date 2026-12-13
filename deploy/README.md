# Production deployment

Run the examples from the Xclaw checkout. The server examples use `/opt/xclaw`.

| File | Purpose |
| --- | --- |
| [README.md](README.md) | Installation and operations guide |
| [Dockerfile.app](Dockerfile.app) | Thin app image built directly from the flattened base |
| [docker-compose.napcat.yml](docker-compose.napcat.yml) | Optional NapCat OneBot v11 Compose service |
| [napcat/napcat.json.example](napcat/napcat.json.example) | NapCat runtime settings |
| [napcat/onebot11.json.example](napcat/onebot11.json.example) | Forward OneBot WebSocket server |
| [scripts/rebuild-base-image.sh](scripts/rebuild-base-image.sh) | Build the one-layer base and thin app images |
| [scripts/hot-update.sh](scripts/hot-update.sh) | Roll out committed Xclaw source locally or over SSH |
| [scripts/vault-sync.sh](scripts/vault-sync.sh) | Synchronize the Obsidian Vault with Git |
| [scripts/backup-sync.sh](scripts/backup-sync.sh) | Publish an encrypted off-site backup |
| [scripts/sync-common.sh](scripts/sync-common.sh) | Shared settings and Git functions for host sync |
| [systemd/xclaw-tailscale-aliyun-dns.sh](systemd/xclaw-tailscale-aliyun-dns.sh) | Permit replies from Alibaba Cloud VPC endpoints |
| [systemd/tailscaled-aliyun-dns.conf](systemd/tailscaled-aliyun-dns.conf) | Apply the rules when Tailscale starts |
| [systemd/xclaw-local-proxy.service.example](systemd/xclaw-local-proxy.service.example) | Optional Docker bridge proxy service |
| [cron/xclaw.crontab.example](cron/xclaw.crontab.example) | Host backup, weekly report, and Vault sync schedules |

## Build the base and start Xclaw

Follow the [Compose setup](../docs/deploy.md#local-docker-compose) to prepare `.env` and the workspace. Build the base on the Docker host initially and after changes to `pyproject.toml` or `uv.lock`.

```bash
deploy/scripts/rebuild-base-image.sh
docker compose --profile feishu up -d --no-build --pull never
```

Choose the Compose profiles for your host. Install the NapCat overlay before starting its OneBot service. The rebuild prints the layer counts for the one-layer base and thin app. Use `--pypi-index-url` to set the package mirror for the full build.

For a low-memory deployment, run `docker compose --profile all up -d --no-build --pull never`.
`bot-all` runs `xclaw serve-all --with-heartbeat` and auto-detects the channels configured in
`.env`. Include the NapCat overlay when you run NapCat in the same Compose project. Stop any
standalone bot containers before switching to this profile.
[Single-process deployment guide](../docs/deploy.md#single-process-bot-deployment)

## Daily source updates

The thin build targets roughly 15 seconds on a warm Docker host. Each rollout starts from `xclaw-base:local`, which keeps the image layer count fixed across updates. The script sends committed `src/` and `README.md` from the selected ref. SSH deploys use the Compose files already on the server.

```bash
deploy/scripts/hot-update.sh --host user@example.com --ref HEAD
deploy/scripts/hot-update.sh --local --dashboard-only
deploy/scripts/hot-update.sh --local --profiles feishu,onebot --services "dashboard bot-onebot"
deploy/scripts/hot-update.sh --local --profiles all
```

Use `--dashboard-only` to keep the bot WebSocket connections running during a dashboard rollout. Regular updates recreate the selected Xclaw services independently of NapCat. Use `--help` for host, ref, profile, and service options.

## NapCat OneBot v11

Create the host config directory under `NAPCAT_DATA_DIR` (default `/opt/xclaw-napcat`). Copy the examples there as `napcat.json` and `onebot11.json`. Replace the example WebSocket token in the installed config and set the same value in the server's `.env` as `XCLAW_ONEBOT_ACCESS_TOKEN`. Set `XCLAW_ONEBOT_WS_URL=ws://napcat:3001`. NapCat can also load account-specific files from the mounted config directory. [NapCat configuration guide](https://napneko.pages.dev/config/basic)

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.napcat.yml --profile onebot up -d --no-build --pull missing napcat
ssh -N -L 6099:127.0.0.1:6099 user@example.com
```

Run the Compose command on the host and the SSH command from your workstation. Open `http://127.0.0.1:6099/webui/` through the tunnel and sign in to QQ. Use the same Compose files to start Xclaw after login.

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.napcat.yml --profile onebot up -d --no-build --pull never
```

The WebUI is published on host loopback. The OneBot WebSocket port is reachable on the Compose network.

## Tailscale on Alibaba Cloud VPCs

On hosts using Tailscale's iptables integration, the VPC DNS and instance metadata endpoints overlap the `100.64.0.0/10` range. The drop-in allows established replies from the three VPC addresses on the host interface. The default is `eth0`. For a different interface, add `Environment=XCLAW_WAN_IFACE=<interface>` to the installed drop-in. [VPC DNS addresses](https://www.alibabacloud.com/help/en/vpc/dhcp-option-set-and-dns-hostname) · [Metadata endpoint](https://www.alibabacloud.com/help/en/ecs/user-guide/configure-network-permissions-for-cloud-assistant-agent) · [Tailscale iptables issue](https://github.com/tailscale/tailscale/issues/21249)

```bash
sudo install -m 0755 deploy/systemd/xclaw-tailscale-aliyun-dns.sh /usr/local/sbin/
sudo install -D -m 0644 deploy/systemd/tailscaled-aliyun-dns.conf /etc/systemd/system/tailscaled.service.d/aliyun-dns.conf
sudo systemctl daemon-reload
sudo systemctl restart tailscaled
```

## Optional bridge proxy

Install GOST at `/usr/local/bin/gost` and copy the unit to `/etc/systemd/system/xclaw-local-proxy.service`. Set `XCLAW_PROXY_UPSTREAM` in `/etc/xclaw/local-proxy.env` to the upstream HTTP or SOCKS5 URL, such as `socks5://proxy.example.com:1080`. Enable the unit with `sudo systemctl enable --now xclaw-local-proxy`. Configure the Xclaw containers to use `http://host.docker.internal:18080` and include any internal destinations in `NO_PROXY`. The listener binds to `172.17.0.1`, so adjust it if the Docker bridge uses a different address. [GOST CLI reference](https://gost.run/en/reference/configuration/cmd/)

## Host sync and cron

Install Bash, Git, SSH, Python 3.6 or newer, OpenSSL with PBKDF2 support, and `flock` on the host. Use a scheduler account that can run Docker and write the Vault, backups, and sync state, including setting the container UID/GID on synchronized files. Install the scripts and their shared helper together.

```bash
sudo install -d -m 0700 /opt/xclaw-vault-sync
sudo install -m 0755 deploy/scripts/{backup-sync,vault-sync,sync-common}.sh /opt/xclaw-vault-sync/
```

Keep the SSH identity at `/opt/xclaw-vault-sync/id_ed25519` or set `SSH_KEY`, and configure SSH host verification under the scheduler account. Set `XCLAW_VAULT_GIT_REMOTE` and `XCLAW_BACKUP_GIT_REMOTE` in the host's `.env`. The example repository URL is `git@example.com:owner/vault.git`. The Vault defaults to `main` and the encrypted snapshot defaults to `backup`. Set `XCLAW_BACKUP_PASSPHRASE` in the protected `.env` and keep a recovery copy. Each backup push replaces the configured backup branch with a single commit. [Backup and restore](../docs/deploy.md#back-up-and-restore-sqlite-and-the-vault)

Add the example entries with `crontab -e` under the scheduler account. They back up at 03:00 daily, push a Feishu report at 20:00 Sunday, and sync the Vault every 15 minutes in the host scheduler's timezone. Adjust the paths and ownership variables for the host before enabling the entries.
