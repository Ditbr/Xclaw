#!/usr/bin/env bash
set -euo pipefail

data_dir=${XCLAW_TRIGGER_DATA_DIR:-/opt/xclaw/data}
sync_script=${XCLAW_TRIGGER_SYNC_SCRIPT:-/opt/xclaw-vault-sync/backup-sync.sh}
lock_file=${XCLAW_TRIGGER_LOCK_FILE:-/opt/xclaw-vault-sync/backup-sync.lock}

umask 077
exec 9>"$lock_file"
flock -x 9

python3 - "$data_dir" "$sync_script" "${XCLAW_UID:-10001}" "${XCLAW_GID:-10001}" <<'PY'
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import uuid
from datetime import datetime, timezone

REQUEST = "offsite_sync_request.json"
RESULT = "offsite_sync_result.json"
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
MAX_BYTES = 4096


def invalid_constant(value):
    raise ValueError("Invalid JSON constant")


def read_json(directory, name):
    fd = os.open(name, FILE_FLAGS, dir_fd=directory)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            raise ValueError("Invalid sync file")
        content = file.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError("Sync file exceeds size limit")
    record = json.loads(content, parse_constant=invalid_constant)
    if not isinstance(record, dict):
        raise ValueError("Expected a JSON object")
    return info, record


def take_request(runtime):
    # Coordinate the claim with dashboard publication and timeout cleanup.
    fcntl.flock(runtime, fcntl.LOCK_EX)
    try:
        info, request = read_json(runtime, REQUEST)
        request_id = request.get("request_id")
        if not isinstance(request_id, str) or not re.fullmatch("[0-9a-f]{32}", request_id):
            return None
        current = os.stat(REQUEST, dir_fd=runtime, follow_symlinks=False)
        if not os.path.samestat(info, current) or current.st_nlink != 1:
            return None
        os.unlink(REQUEST, dir_fd=runtime)
        return request_id
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        fcntl.flock(runtime, fcntl.LOCK_UN)


def run_backup(data, data_dir, script):
    try:
        backups = os.open("backups", DIRECTORY_FLAGS, dir_fd=data)
    except OSError:
        return 126, {}
    try:
        with open(os.devnull, "wb") as discarded:
            try:
                code = subprocess.call(
                    [script], stdout=discarded, stderr=discarded,
                    env=dict(os.environ, BACKUP_DIR=os.path.join(data_dir, "backups")),
                )
            except OSError:
                code = 127
        try:
            _, status = read_json(backups, ".offsite-sync.json")
        except (OSError, ValueError, RecursionError):
            status = {}
        return code, status
    finally:
        os.close(backups)


def write_result(runtime, result, uid, gid):
    try:
        current = os.stat(RESULT, dir_fd=runtime, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            raise ValueError("Unsafe sync result")
    temporary = ".offsite-sync-{}.tmp".format(uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=runtime)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fchown(file.fileno(), uid, gid)
            os.fchmod(file.fileno(), 0o644)
            os.fsync(file.fileno())
        os.replace(temporary, RESULT, src_dir_fd=runtime, dst_dir_fd=runtime)
    finally:
        try:
            os.unlink(temporary, dir_fd=runtime)
        except FileNotFoundError:
            pass


def safe_text(value):
    if isinstance(value, str) and 0 < len(value) <= 255 and not re.search(r"[\s:@\\]", value):
        return value
    return None


def main(data_dir, script, uid, gid):
    uid, gid = int(uid), int(gid)
    if uid < 0 or gid < 0:
        raise ValueError("Invalid sync file ownership")
    try:
        data = os.open(data_dir, DIRECTORY_FLAGS)
    except OSError:
        return
    try:
        try:
            runtime = os.open("runtime", DIRECTORY_FLAGS, dir_fd=data)
        except OSError:
            return
        try:
            request_id = take_request(runtime)
            if request_id is None:
                return
            code, status = run_backup(data, data_dir, script)
            print("Off-site backup sync exited with status {}.".format(code))
            ok = code == 0 and status.get("ok") is True
            if code != 0:
                error = "异地加密同步脚本执行失败（退出码 {}），请检查宿主机备份同步日志。".format(code)
            elif not ok:
                error = "无法读取异地加密同步状态，请检查宿主机备份同步日志。"
            else:
                error = None
            if not ok:
                status = {}
            size = status.get("payload_size_bytes")
            commit = status.get("commit_sha")
            result = {
                "request_id": request_id,
                "ok": ok,
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "archive_name": safe_text(status.get("archive_name")),
                "branch": safe_text(status.get("branch")),
                "commit_sha": commit if isinstance(commit, str)
                and re.fullmatch("[0-9a-fA-F]{8,64}", commit) else None,
                "payload_size_mb": round(size / 1024 ** 2, 2)
                if type(size) is int and 0 <= size < 2 ** 63 else None,
                "error": error,
            }
            write_result(runtime, result, uid, gid)
        finally:
            os.close(runtime)
    finally:
        os.close(data)

try:
    main(*sys.argv[1:])
except (OSError, ValueError, OverflowError):
    sys.exit("Could not publish the off-site backup sync result.")
PY
