#!/usr/bin/env bash
# Simple autoreload: watch origin/<branch>, ff-merge on change, restart service.
# Generated to match dany* deployment model (code runs directly from REPO).
set -u

SERVICE="${SERVICE:?}"
REPO="${REPO:?}"
BRANCH="${BRANCH:-prod}"
REMOTE="${REMOTE:-origin}"
UPSTREAM="${REMOTE}/${BRANCH}"
INTERVAL_SECONDS="${INTERVAL_SECONDS:-10}"
RETRY_SECONDS="${RETRY_SECONDS:-120}"
LOG="${LOG:-/var/log/${SERVICE}-autoreload.log}"
FETCH_MARKER="/tmp/${SERVICE}_autoreload_fetch_failed"
SYNC_MARKER="/tmp/${SERVICE}_autoreload_sync_failed"
LAST=""

log() { echo "$(date -Is) $*" >> "$LOG"; }

log_once() {
    local marker="$1" key="$2" message="$3"
    if [ "$(cat "$marker" 2>/dev/null || echo)" != "$key" ]; then
        echo "$key" > "$marker"
        log "$message"
    fi
}

git_busy() {
    [ -e "$REPO/.git/MERGE_HEAD" ] \
        || [ -e "$REPO/.git/rebase-merge" ] \
        || [ -e "$REPO/.git/rebase-apply" ] \
        || [ -e "$REPO/.git/CHERRY_PICK_HEAD" ]
}

sync_remote() {
    if [ ! -d "$REPO/.git" ]; then
        log_once "$FETCH_MARKER" "no-repo" "repo '$REPO/.git' missing; skipped"
        return 1
    fi
    if git_busy; then
        log_once "$FETCH_MARKER" "busy" "git operation in progress; skipped"
        return 1
    fi
    local branch
    branch=$(git -C "$REPO" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")
    if [ "$branch" != "$BRANCH" ]; then
        log_once "$FETCH_MARKER" "branch:$branch" "checkout is '$branch', expected '$BRANCH'; skipped"
        return 1
    fi
    if [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
        log_once "$FETCH_MARKER" "dirty" "tracked changes present; skipped"
        return 1
    fi
    if ! git -C "$REPO" fetch --quiet "$REMOTE" 2>/dev/null; then
        log_once "$FETCH_MARKER" "fetch-failed" "fetch $REMOTE failed; will retry"
        return 1
    fi
    rm -f "$FETCH_MARKER"

    local local_head remote_head
    local_head=$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo "")
    remote_head=$(git -C "$REPO" rev-parse "$UPSTREAM" 2>/dev/null || echo "")
    [ -z "$local_head" ] && return 1
    [ -z "$remote_head" ] && return 1
    [ "$local_head" = "$remote_head" ] && return 1

    if [ "$(cat "$SYNC_MARKER" 2>/dev/null || echo)" = "$remote_head" ]; then
        local failed_at now
        failed_at=$(stat -c %Y "$SYNC_MARKER" 2>/dev/null || echo 0)
        now=$(date +%s)
        if [ "$((now - failed_at))" -lt "$RETRY_SECONDS" ]; then
            return 1
        fi
    fi

    if ! git -C "$REPO" merge --ff-only "$UPSTREAM" >>"$LOG" 2>&1; then
        log_once "$SYNC_MARKER" "$remote_head" "ff-only merge failed; staying on previous revision"
        touch "$SYNC_MARKER"
        return 1
    fi
    local new_head
    new_head=$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo "")
    if [ "$new_head" = "$local_head" ]; then
        log_once "$SYNC_MARKER" "diverged:$remote_head" "checkout is ahead of $UPSTREAM; restart skipped"
        touch "$SYNC_MARKER"
        return 1
    fi
    rm -f "$SYNC_MARKER"
    log "updated $BRANCH to $new_head"

    if systemctl restart "$SERVICE" >>"$LOG" 2>&1; then
        log "restarted $SERVICE"
    else
        log "warning: restart $SERVICE failed"
    fi
    return 0
}

if [ ! -d "$REPO/.git" ]; then
    log "repository '$REPO' missing; exiting"
    exit 1
fi

log "autoreload started; watching $UPSTREAM every ${INTERVAL_SECONDS}s"
while true; do
    sleep "$INTERVAL_SECONDS"
    [ -f "/tmp/${SERVICE}_autoreload_paused" ] && continue
    sync_remote
done
