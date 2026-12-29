#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: hot-update.sh (--host SSH_HOST | --local) [options]

  --host SSH_HOST        Deploy over SSH (default: XCLAW_DEPLOY_HOST)
  --local                Deploy directly from the server checkout
  --remote-dir PATH      Compose project directory (remote default: /opt/xclaw)
  --ref GIT_REF          Deploy src/ and README.md from this Git ref (default: HEAD)
  --dashboard-only       Recreate only the dashboard
  --profiles LIST        Comma-separated or quoted space-separated profiles
                         (default: feishu,qq,onebot)
  --services LIST        Quoted space-separated Xclaw services
                         (default: dashboard plus the bot services for the selected profiles)
  --pypi-index-url URL   Build argument for the thin app image
                         (default: https://mirrors.aliyun.com/pypi/simple/)
  --help                 Show this help

Set XCLAW_BASE_IMAGE to use a different local base image (default: xclaw-base:local).
Dependency changes require rebuild-base-image.sh.
EOF
}

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

# This function runs on the Compose host with the Git archive on stdin.
update_on_host() (
    cd -- "$1"
    local base_image=$2 index_url=$3 app_dockerfile=$4 profile_list=$5 service_list=$6
    local context app_image profile
    local -a compose=(docker compose -f docker-compose.yml) profiles services app_tags

    if command -v flock >/dev/null; then
        exec 9<.
        flock -x 9
    fi
    context=$(mktemp -d "${TMPDIR:-/tmp}/xclaw-hot-update.XXXXXXXX")
    trap 'rm -rf -- "$context"' EXIT
    tar -xf - -C "$context"

    read -r -a profiles <<< "$profile_list"
    read -r -a services <<< "$service_list"
    for profile in "${profiles[@]}"; do
        if [[ $profile == onebot || $profile == all ]]; then
            if [[ -f deploy/docker-compose.napcat.yml ]]; then
                compose+=(-f deploy/docker-compose.napcat.yml)
            elif [[ -f docker-compose.napcat.yml ]]; then
                compose+=(-f docker-compose.napcat.yml)
            fi
            break
        fi
    done
    if [[ -f .env ]] && grep -Eiq \
        "^[[:space:]]*(export[[:space:]]+)?XCLAW_PROXY_RUNTIME_ENABLED[[:space:]]*=[[:space:]]*(true|\"true\"|'true')[[:space:]]*($|#)" .env; then
        if [[ -f deploy/docker-compose.proxy-runtime.yml ]]; then
            compose+=(-f deploy/docker-compose.proxy-runtime.yml)
        elif [[ -f docker-compose.proxy-runtime.yml ]]; then
            compose+=(-f docker-compose.proxy-runtime.yml)
        fi
    fi
    for profile in "${profiles[@]}"; do
        compose+=(--profile "$profile")
    done

    app_image=$("${compose[@]}" config --images dashboard)
    app_tags=(--tag xclaw-app:local)
    if [[ $app_image != xclaw-app:local ]]; then
        app_tags+=(--tag "$app_image")
    fi
    docker build --file - "${app_tags[@]}" --build-arg "XCLAW_BASE_IMAGE=$base_image" \
        --build-arg "PYPI_INDEX_URL=$index_url" "$context" <<< "$app_dockerfile"
    "${compose[@]}" up -d --no-build --no-deps --force-recreate --pull never "${services[@]}"
    docker image prune -f >/dev/null
)

# OpenSSH passes a single command string to the remote login shell.
shell_quote() {
    local apostrophe="'" escape="'\\''"
    printf "'%s'" "${1//$apostrophe/$escape}"
}

ssh_host=${XCLAW_DEPLOY_HOST:-}
remote_dir=
ref=HEAD
profile_list=feishu,qq,onebot
service_list=
index_url=https://mirrors.aliyun.com/pypi/simple/
base_image=${XCLAW_BASE_IMAGE:-xclaw-base:local}
local_mode=false
host_option=false
dashboard_only=false

while (( $# )); do
    case $1 in
        --help) usage; exit 0 ;;
        --local) local_mode=true; shift ;;
        --dashboard-only) dashboard_only=true; shift ;;
        --host|--remote-dir|--ref|--profiles|--services|--pypi-index-url)
            (( $# >= 2 )) && [[ -n $2 && $2 != --* ]] || die "Missing value for $1."
            case $1 in
                --host) ssh_host=$2; host_option=true ;;
                --remote-dir) remote_dir=$2 ;;
                --ref) ref=$2 ;;
                --profiles) profile_list=$2 ;;
                --services) service_list=$2 ;;
                --pypi-index-url) index_url=$2 ;;
            esac
            shift 2
            ;;
        *) die "Unknown option. Run hot-update.sh --help for usage." ;;
    esac
done

if "$local_mode"; then
    "$host_option" && die "Use either --host or --local."
else
    [[ $ssh_host =~ ^([A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] ||
        die "Provide a valid SSH host via --host or XCLAW_DEPLOY_HOST, or use --local."
fi
[[ -z $remote_dir || $remote_dir =~ ^/[A-Za-z0-9_./-]*$ ]] || die "Invalid --remote-dir."
[[ $ref =~ ^[A-Za-z0-9_@][A-Za-z0-9._/@+^{}~-]*$ ]] || die "Invalid --ref."
[[ $profile_list =~ ^[A-Za-z0-9_,\ -]+$ ]] || die "Invalid --profiles list."
[[ -z $service_list || $service_list =~ ^[A-Za-z0-9_\ -]+$ ]] || die "Invalid --services list."
[[ $index_url =~ ^https?://[A-Za-z0-9][A-Za-z0-9._~:/%+-]*$ ]] || die "Invalid PyPI index URL."
[[ $base_image =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]] || die "Invalid XCLAW_BASE_IMAGE."

read -r -a profiles <<< "${profile_list//,/ }"
(( ${#profiles[@]} )) || die "Specify at least one Compose profile."
for profile in "${profiles[@]}"; do
    [[ $profile =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || die "Invalid Compose profile."
done

if [[ -n $service_list ]]; then
    read -r -a services <<< "$service_list"
    (( ${#services[@]} )) || die "Specify at least one Xclaw service."
    for service in "${services[@]}"; do
        case $service in
            dashboard|bot|bot-qq|bot-onebot|bot-all) ;;
            *) die "Supported services are dashboard, bot, bot-qq, bot-onebot, and bot-all." ;;
        esac
    done
else
    services=(dashboard)
    [[ " ${profiles[*]} " == *" feishu "* ]] && services+=(bot)
    [[ " ${profiles[*]} " == *" qq "* ]] && services+=(bot-qq)
    [[ " ${profiles[*]} " == *" onebot "* ]] && services+=(bot-onebot)
    [[ " ${profiles[*]} " == *" all "* ]] && services+=(bot-all)
fi
if "$dashboard_only"; then
    services=(dashboard)
fi

checkout=$(git rev-parse --show-toplevel)
commit=$(git -C "$checkout" rev-parse --verify --end-of-options "$ref^{commit}")
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
app_dockerfile=$(cat "$script_dir/../Dockerfile.app")

if "$local_mode"; then
    git -C "$checkout" archive "$commit" src/ README.md |
        update_on_host "${remote_dir:-$checkout}" "$base_image" "$index_url" "$app_dockerfile" \
            "${profiles[*]}" "${services[*]}"
else
    remote_script=$(printf 'set -euo pipefail\n%s\nupdate_on_host "$@"\n' "$(declare -f update_on_host)")
    remote_cmd="bash -c $(shell_quote "$remote_script") --"
    for arg in "${remote_dir:-/opt/xclaw}" "$base_image" "$index_url" "$app_dockerfile" \
        "${profiles[*]}" "${services[*]}"; do
        remote_cmd+=" $(shell_quote "$arg")"
    done
    git -C "$checkout" archive "$commit" src/ README.md | ssh -T -- "$ssh_host" "$remote_cmd"
fi
