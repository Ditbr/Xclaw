#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: rebuild-base-image.sh [options]

  --pypi-index-url URL   Use this index for the full dependency build
                         (default: PYPI_INDEX_URL or https://mirrors.aliyun.com/pypi/simple/)
  --base-tag IMAGE       Flattened base tag (default: xclaw-base:local)
  --app-tag IMAGE        Thin app tag (default: xclaw-app:local)
  --help                 Show this help
EOF
}

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

index_url=${PYPI_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}
base_tag=xclaw-base:local
app_tag=xclaw-app:local

while (( $# )); do
    case $1 in
        --help) usage; exit 0 ;;
        --pypi-index-url|--base-tag|--app-tag)
            (( $# >= 2 )) && [[ $2 != --* ]] || die "Missing value for $1."
            case $1 in
                --pypi-index-url) index_url=$2 ;;
                --base-tag) base_tag=$2 ;;
                --app-tag) app_tag=$2 ;;
            esac
            shift 2
            ;;
        *) die "Unknown option. Run rebuild-base-image.sh --help for usage." ;;
    esac
done

[[ -z $index_url || $index_url =~ ^https?://[A-Za-z0-9][A-Za-z0-9._~:/%+-]*$ ]] ||
    die "Invalid PyPI index URL."
for tag in "$base_tag" "$app_tag"; do
    [[ $tag =~ ^[A-Za-z0-9][A-Za-z0-9._/:-]*$ ]] || die "Invalid Docker image tag."
done
[[ $base_tag != "$app_tag" ]] || die "Use distinct base and app tags."

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
if command -v flock >/dev/null; then
    exec 9<.
    flock -x 9
fi

scratch=$(mktemp -d "${TMPDIR:-/tmp}/xclaw-base-build.XXXXXXXX")
temp_tag="xclaw-base-build:${scratch##*.}"
container=
cleanup() {
    if [[ -n $container ]]; then
        docker rm "$container" >/dev/null || true
    fi
    if [[ -n $temp_tag ]]; then
        docker image rm "$temp_tag" >/dev/null 2>&1 || true
    fi
    rmdir -- "$scratch"
}
trap cleanup EXIT

docker build --file Dockerfile --build-arg "PYPI_INDEX_URL=$index_url" --tag "$temp_tag" .
container=$(docker create "$temp_tag")
docker export "$container" | docker import \
    --change 'WORKDIR /app' \
    --change 'ENV PATH=/app/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never' \
    --change 'USER xclaw' \
    --change 'EXPOSE 8000' \
    --change 'CMD ["xclaw", "dashboard", "--host", "0.0.0.0", "--port", "8000"]' \
    - "$base_tag"
docker rm "$container" >/dev/null
container=
docker image rm "$temp_tag" >/dev/null
temp_tag=

docker build --file deploy/Dockerfile.app --build-arg "XCLAW_BASE_IMAGE=$base_tag" --tag "$app_tag" .
base_layers=$(docker image inspect "$base_tag" --format '{{len .RootFS.Layers}}')
app_layers=$(docker image inspect "$app_tag" --format '{{len .RootFS.Layers}}')
printf '%s has %s layer(s)\n%s has %s layer(s)\n' "$base_tag" "$base_layers" "$app_tag" "$app_layers"
[[ $base_layers == 1 && $app_layers =~ ^[2-4]$ ]] || die "Unexpected base or app image layer count."
