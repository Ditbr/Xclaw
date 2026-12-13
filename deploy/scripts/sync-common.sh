#!/usr/bin/env bash
set -euo pipefail

sync_error() {
    printf '%s\n' "$*" >&2
    exit 1
}

# Read a literal setting without evaluating the Compose .env as shell code.
read_sync_dotenv() {
    python3 - "$@" <<'PY'
import re
import sys

path, key, value = sys.argv[1:]
entry = re.compile(r"\s*(?:export\s+)?" + re.escape(key) + r"\s*=(.*)")
quoted = re.compile(r"""(?P<quote>['"])((?:\\.|(?!(?P=quote)).)*)(?P=quote)\s*(?:#.*)?$""")
escapes = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"'}
with open(path, encoding="utf-8-sig") as config:
    for line in config:
        match = entry.fullmatch(line.rstrip("\n"))
        if not match:
            continue
        raw = match[1]
        literal = raw.lstrip()
        if literal.startswith(("'", '"')):
            match = quoted.fullmatch(literal)
            if not match:
                sys.exit(f"Invalid quoted {key} in the Xclaw environment file.")
            quote, value = match.groups()
            if quote == '"':
                value = re.sub(r'\\([nrt\\"])', lambda item: escapes[item[1]], value)
            else:
                value = value.replace(r"\'", "'")
        else:
            value = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
sys.stdout.write(value + ".")
PY
}

read_sync_setting() {
    local target=$1 key=$2 fallback=${3-} value
    if [[ ${!key+x} ]]; then
        value=${!key}
    elif [[ -f $env_file ]]; then
        value=$(read_sync_dotenv "$env_file" "$key" "$fallback")
        value=${value%.}
    else
        value=$fallback
    fi
    printf -v "$target" '%s' "$value"
}

prepare_sync_git() {
    local apostrophe="'" escape="'\\''"
    unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_NAMESPACE \
        GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG \
        GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
    export GIT_TERMINAL_PROMPT=0
    export GIT_AUTHOR_NAME='Xclaw Operations' GIT_COMMITTER_NAME='Xclaw Operations'
    export GIT_AUTHOR_EMAIL=xclaw@example.com GIT_COMMITTER_EMAIL=xclaw@example.com
    if [[ -z ${GIT_SSH_COMMAND:-} ]]; then
        local known_hosts=${KNOWN_HOSTS:-${sync_dir:-}/known_hosts}
        export GIT_SSH_COMMAND='ssh -o BatchMode=yes'
        if [[ -n $known_hosts && -f $known_hosts ]]; then
            [[ $known_hosts == /* ]] || known_hosts="$PWD/$known_hosts"
            GIT_SSH_COMMAND+=" -o UserKnownHostsFile='${known_hosts//$apostrophe/$escape}'"
        fi
        if [[ -f $ssh_key ]]; then
            [[ $ssh_key == /* ]] || ssh_key="$PWD/$ssh_key"
            GIT_SSH_COMMAND+=" -o IdentitiesOnly=yes -i '${ssh_key//$apostrophe/$escape}'"
        fi
    fi
}

sync_git() {
    git -c core.hooksPath=/dev/null -c commit.gpgSign=false -c push.followTags=false "$@"
}

validate_sync_branch() {
    [[ -n $branch && $branch != -* ]] &&
        sync_git check-ref-format "refs/heads/$branch" ||
        sync_error "Invalid Git sync branch."
}

validate_sync_owner() {
    [[ $xclaw_uid =~ ^[0-9]+$ && $xclaw_gid =~ ^[0-9]+$ ]] ||
        sync_error "XCLAW_UID and XCLAW_GID must be numeric."
}
