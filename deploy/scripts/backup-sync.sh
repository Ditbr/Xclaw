#!/usr/bin/env bash
set -euo pipefail

export -n XCLAW_BACKUP_PASSPHRASE XCLAW_BACKUP_OPENSSL_PASS
source "$(dirname -- "${BASH_SOURCE[0]}")/sync-common.sh"
xclaw_dir=${XCLAW_DIR:-/opt/xclaw}
env_file=${XCLAW_ENV_FILE:-$xclaw_dir/.env}
backup_dir=${BACKUP_DIR:-$xclaw_dir/data/backups}
sync_dir=${SYNC_DIR:-/opt/xclaw-vault-sync}
ssh_key=${SSH_KEY:-$sync_dir/id_ed25519}
xclaw_uid=${XCLAW_UID:-10001}
xclaw_gid=${XCLAW_GID:-10001}
iterations=${ITERATIONS:-200000}

read_sync_setting remote XCLAW_BACKUP_GIT_REMOTE
read_sync_setting branch XCLAW_BACKUP_GIT_BRANCH backup
read_sync_setting passphrase XCLAW_BACKUP_PASSPHRASE
branch=${branch:-backup}
[[ $remote == *[![:space:]]* ]] || sync_error "Configure XCLAW_BACKUP_GIT_REMOTE."
[[ $passphrase == *[![:space:]]* ]] || sync_error "Configure XCLAW_BACKUP_PASSPHRASE."
[[ $branch != main && $branch != master ]] || sync_error "Refusing to replace main or master."
[[ $iterations =~ ^[1-9][0-9]{4,9}$ ]] && (( iterations <= 2147483647 )) ||
    sync_error "ITERATIONS must be between 10000 and 2147483647."
prepare_sync_git
validate_sync_branch
validate_sync_owner

[[ -d $backup_dir ]] || sync_error "No workspace backups found in the backup directory."
backup_dir=$(cd -- "$backup_dir" && pwd -P)
case $remote in
    ./*|../*) remote="$PWD/$remote" ;;
esac

# Keep the same directory lock as the Python backup and retention commands.
exec 9<"$backup_dir"
archive=$(python3 - "$backup_dir" <<'PY'
import fcntl
import stat
import sys
from pathlib import Path

fcntl.flock(9, fcntl.LOCK_EX)
candidates = []
for archive in Path(sys.argv[1]).glob("xclaw-backup-*.tar.gz"):
    try:
        info = archive.lstat()
    except FileNotFoundError:
        continue
    if stat.S_ISREG(info.st_mode):
        candidates.append((info.st_mtime_ns, archive.name, archive))
if not candidates:
    sys.exit("No workspace backups found in the backup directory.")
print(max(candidates)[2])
PY
)

umask 077
staging=$(mktemp -d "${TMPDIR:-/tmp}/xclaw-backup-sync.XXXXXXXX")
trap 'rm -rf -- "$staging"' EXIT
cd -- "$staging"
sync_git init --quiet --template= --initial-branch "$branch"
payload=xclaw-backup.tar.gz.enc
XCLAW_BACKUP_OPENSSL_PASS=$passphrase openssl enc -aes-256-cbc -pbkdf2 \
    -iter "$iterations" -md sha256 -salt -pass env:XCLAW_BACKUP_OPENSSL_PASS \
    -in "$archive" -out "$payload"
unset passphrase XCLAW_BACKUP_PASSPHRASE XCLAW_BACKUP_OPENSSL_PASS

python3 - "$archive" "$payload" "$branch" "$iterations" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

archive, payload = map(Path, sys.argv[1:3])
branch, iterations = sys.argv[3:]

def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

manifest = {
    "archive_name": archive.name,
    "archive_size_bytes": archive.stat().st_size,
    "payload_name": payload.name,
    "payload_size_bytes": payload.stat().st_size,
    "plaintext_sha256": sha256(archive),
    "payload_sha256": sha256(payload),
    "encrypted": True,
    "branch": branch,
    "pbkdf2_iterations": int(iterations),
}
Path("manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY
cat > README.md <<'EOF'
# Xclaw workspace backup

Set the original `XCLAW_BACKUP_PASSPHRASE` and decrypt the encrypted snapshot.
The Xclaw CLI uses the default 200,000 PBKDF2 iterations.

```sh
xclaw decrypt-backup xclaw-backup.tar.gz.enc --output xclaw-backup.tar.gz
```

For a custom `pbkdf2_iterations` value, use OpenSSL with that iteration count.
Verify the result against `plaintext_sha256` in `manifest.json` before restoring.
EOF
sync_git -c core.attributesFile=/dev/null -c core.autocrlf=false add --force -- \
    "$payload" manifest.json README.md
sync_git commit -qm "chore(backup): snapshot ${archive##*/}"
commit=$(sync_git rev-parse HEAD)
push_code=0
sync_git push --quiet --force -- "$remote" "HEAD:refs/heads/$branch" 2>/dev/null || push_code=$?

python3 - "$backup_dir" "$commit" "$push_code" "$xclaw_uid" "$xclaw_gid" <<'PY'
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

directory, commit, push_code, uid, gid = sys.argv[1:]
uid, gid = int(uid), int(gid)
status = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
del status["pbkdf2_iterations"]
status.update(
    synced_at=datetime.now(timezone.utc).isoformat(),
    commit_sha=commit,
    ok=push_code == "0",
    error=f"Backup Git push failed (exit {push_code})." if push_code != "0" else None,
)
with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                        prefix=".offsite-sync.", delete=False) as file:
    temporary = Path(file.name)
    try:
        json.dump(status, file, indent=2)
        file.write("\n")
        file.flush()
        info = os.fstat(file.fileno())
        if (info.st_uid, info.st_gid) != (uid, gid):
            os.fchown(file.fileno(), uid, gid)
        os.fchmod(file.fileno(), 0o644)
        os.fsync(file.fileno())
        temporary.replace(Path(directory) / ".offsite-sync.json")
    finally:
        try:
            os.unlink(str(temporary))
        except FileNotFoundError:
            pass
PY

if (( push_code )); then
    sync_error "Backup Git push failed (exit $push_code)."
fi
