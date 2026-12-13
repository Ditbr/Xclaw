#!/usr/bin/env bash
set -euo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/sync-common.sh"
xclaw_dir=${XCLAW_DIR:-/opt/xclaw}
env_file=${XCLAW_ENV_FILE:-$xclaw_dir/.env}
vault_dir=${VAULT_DIR:-$xclaw_dir/vault}
sync_dir=${SYNC_DIR:-/opt/xclaw-vault-sync}
git_dir=${GIT_DIR:-$sync_dir/vault.git}
ssh_key=${SSH_KEY:-$sync_dir/id_ed25519}
xclaw_uid=${XCLAW_UID:-10001}
xclaw_gid=${XCLAW_GID:-10001}

read_sync_setting remote XCLAW_VAULT_GIT_REMOTE
read_sync_setting branch XCLAW_VAULT_GIT_BRANCH main
if [[ -z $remote ]]; then
    printf '%s\n' 'XCLAW_VAULT_GIT_REMOTE is empty. Skipping Vault sync.'
    exit 0
fi
branch=${branch:-main}
prepare_sync_git
validate_sync_branch
validate_sync_owner

umask 077
mkdir -p -- "$sync_dir"
exec 9>"$sync_dir/sync.lock"
if flock -n -E 75 9; then
    :
elif [[ $? == 75 ]]; then
    exit 0
else
    sync_error "Could not lock the Vault sync directory."
fi

[[ -d $vault_dir ]] || sync_error "Vault directory does not exist."
vault_dir=$(cd -- "$vault_dir" && pwd -P)
[[ $git_dir == /* ]] || git_dir="$PWD/$git_dir"
if [[ -e $vault_dir/.git || -L $vault_dir/.git ]]; then
    [[ $git_dir == "$vault_dir/.git" && -d $git_dir && ! -L $git_dir ]] ||
        sync_error 'Vault has existing Git metadata. Set GIT_DIR to the Vault .git directory to reuse it.'
fi
[[ ! -L $git_dir && ! -e $git_dir/commondir && ! -L $git_dir/commondir ]] ||
    sync_error "Use independent Git metadata for the Vault."

vault_git() {
    sync_git -C "$vault_dir" --git-dir="$git_dir" --work-tree="$vault_dir" "$@"
}

if [[ ! -f $git_dir/HEAD ]]; then
    vault_git init --quiet --template= --initial-branch "$branch"
fi
for operation in rebase-merge rebase-apply MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD sequencer; do
    [[ ! -e $git_dir/$operation ]] || sync_error "Finish the in-progress Vault Git operation first."
done
[[ $(vault_git symbolic-ref -q HEAD) == "refs/heads/$branch" ]] ||
    sync_error "The Vault is checked out on a different branch."
unmerged=$(vault_git ls-files --unmerged)
[[ -z $unmerged ]] || sync_error "Resolve the unmerged Vault files before syncing."

ignore_file=$vault_dir/.gitignore
[[ ! -L $ignore_file && ( ! -e $ignore_file || -f $ignore_file ) ]] ||
    sync_error "Vault .gitignore must be a regular file."
for rule in '.DS_Store' '.obsidian/workspace*.json'; do
    if [[ ! -f $ignore_file ]] || ! grep -Fxq -- "$rule" "$ignore_file"; then
        if [[ -s $ignore_file && -n $(tail -c 1 -- "$ignore_file") ]]; then
            printf '\n' >> "$ignore_file"
        fi
        printf '%s\n' "$rule" >> "$ignore_file"
    fi
done
vault_git add --all
if ! vault_git diff --cached --quiet; then
    vault_git commit -qm 'chore(vault): sync workspace'
fi

vault_git config --local --replace-all remote.origin.url "$remote"
vault_git config --local --replace-all remote.origin.pushurl "$remote"
vault_git config --local --replace-all remote.origin.fetch \
    "+refs/heads/$branch:refs/remotes/origin/$branch"
if vault_git ls-remote --exit-code --heads origin "refs/heads/$branch" >/dev/null 2>&1; then
    vault_git fetch --no-tags origin >/dev/null 2>&1 || sync_error "Vault Git fetch failed."
    if ! (umask 022; vault_git rebase --autostash "origin/$branch"); then
        if [[ -d $git_dir/rebase-merge || -d $git_dir/rebase-apply ]]; then
            (umask 022; vault_git rebase --abort)
        fi
        rebase_failed=true
    fi
elif [[ $? != 2 ]]; then
    sync_error "Could not read the remote Vault branch."
fi

for directory in notes inbox digests; do
    path=$vault_dir/$directory
    if [[ -d $path && ! -L $path ]]; then
        chown -hR -- "$xclaw_uid:$xclaw_gid" "$path"
    fi
done
[[ ${rebase_failed:-false} != true ]] || sync_error "Vault rebase failed. Local commits were kept."
unmerged=$(vault_git ls-files --unmerged)
[[ -z $unmerged ]] ||
    sync_error "Resolve the Vault changes that conflicted during rebase before syncing."
vault_git push --quiet --set-upstream origin "HEAD:refs/heads/$branch" 2>/dev/null ||
    sync_error "Vault Git push failed."
