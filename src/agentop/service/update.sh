#!/usr/bin/env bash
# Update the service from git, and go back to the old commit if that fails.
#
# AGENTOP_UPDATE_FROM picks what to follow: main (the default) fast-forwards the
# main branch; release checks out the newest vX.Y.Z tag, and never goes backwards.
#
# Started by agentop.service.update, apart from the service, because it restarts
# the service: in a transient unit under systemd, otherwise as a detached
# process. The service passes the command that restarts it. Progress goes to
# state/update-status.json, and detail to logs/update.log, in the agentop folder.
#
# Everything is inside main, because git pull can replace this file while it runs
# and bash reads a script as it goes. A function is parsed whole before it starts.
set -uo pipefail

REPO=${AGENTOP_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}
DATA=${AGENTOP_HOME:-$HOME/.agentop}
UNIT=${AGENTOP_UNIT:-agentop-api.service}
BRANCH=${AGENTOP_BRANCH:-main}
FROM=${AGENTOP_UPDATE_FROM:-main}
PYTHON=${AGENTOP_PYTHON:-python3}
HEALTH_URL=${AGENTOP_HEALTH_URL:-http://127.0.0.1:9775/api/v2/health}
HEALTH_TIMEOUT=${AGENTOP_HEALTH_TIMEOUT:-30}
INSTALL_CMD=${AGENTOP_INSTALL_CMD:-"$PYTHON" -m pip install --quiet -e .}
REFRESH_CMD=${AGENTOP_REFRESH_CMD:-"$PYTHON" -m agentop.cli cli-models refresh}
BUILD_CMD=${AGENTOP_BUILD_CMD:-build_ui}
RESTART_CMD=${AGENTOP_RESTART_CMD:-systemctl --user daemon-reload && systemctl --user restart "$UNIT"}

STATUS="$DATA/state/update-status.json"
OLD=""
NEW=""

status() { # state step message
    "$PYTHON" - "$STATUS" "$1" "$2" "$3" "$OLD" "$NEW" <<'PY'
import json, os, sys, time
path, state, step, message, old, new = sys.argv[1:]
body = {"state": state, "step": step or None, "message": message or None,
        "from_commit": old[:7] or None, "to_commit": new[:7] or None, "updated_at": int(time.time())}
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path + ".tmp", "w") as f:
    json.dump(body, f)
os.replace(path + ".tmp", path)
PY
}

refuse() { # message: nothing has changed
    echo "Refused: $1"
    status failed "" "$1"
    exit 1
}

healthy() {
    local deadline=$((SECONDS + HEALTH_TIMEOUT))
    while ((SECONDS < deadline)); do
        curl -fsSk -m 2 "$HEALTH_URL" >/dev/null 2>&1 && return 0
        sleep 1
    done
    return 1
}

build_ui() { # only when ui/ differs between the two commits, and its packages only when the lockfile does
    [[ -f src/agentop/service/webdist/index.html ]] && git diff --quiet "$OLD" "$NEW" -- ui && return 0
    cd ui || return 1
    { [[ -d node_modules ]] && git diff --quiet "$OLD" "$NEW" -- package-lock.json; } || npm ci --silent || return 1
    npm run -s build
}

deploy() { # the working tree, whichever commit it is on
    status running installing "" && (eval "$INSTALL_CMD") || return 1
    # The tools may have been updated too. A failure here keeps the last catalogue and isn't the update's.
    (eval "$REFRESH_CMD") || echo "Could not refresh the CLI model catalogue"
    status running building "" && (eval "$BUILD_CMD") || return 1
    status running restarting "" && (eval "$RESTART_CMD") || return 1
    status running verifying "" && healthy
}

roll_back() { # why
    echo "Rolling back to $OLD: $1"
    status running rolling_back "$1"
    if git reset --hard "$OLD" && deploy; then
        status rolled_back "" "$1 The service is back on the previous version."
        exit 1
    fi
    status rollback_failed "" "$1 Going back also failed, so the service needs attention on this machine."
    exit 2
}

find_node() {
    command -v npm >/dev/null && return
    # A unit doesn't get a login shell's PATH, and nvm only exists in one.
    local bin
    bin=$(ls -d "$HOME"/.nvm/versions/node/*/bin 2>/dev/null | sort -V | tail -1)
    [[ -n "$bin" ]] && PATH="$bin:$PATH"
}

main() {
    mkdir -p "$DATA"
    mkdir -p "$DATA/logs"
    exec >>"$DATA/logs/update.log" 2>&1
    echo "=== update $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    cd "$REPO" || refuse "The install is missing: $REPO"
    export GIT_SSH_COMMAND="ssh -o BatchMode=yes" GIT_TERMINAL_PROMPT=0

    status running checking ""
    find_node
    OLD=$(git rev-parse HEAD)
    [[ "$FROM" == main || "$FROM" == release ]] || refuse "Unknown update source: $FROM."
    [[ "$FROM" == release || "$(git branch --show-current)" == "$BRANCH" ]] || refuse "The install isn't on $BRANCH."
    [[ -z "$(git status --porcelain)" ]] || refuse "The install has uncommitted changes."
    [[ -z "${AGENTOP_BUILD_CMD:-}" ]] && ! command -v npm >/dev/null && refuse "npm isn't available to the service."
    if [[ "$FROM" == release ]]; then
        git fetch --quiet --tags origin || refuse "Could not reach the git remote."
        local tag
        tag=$(git tag -l 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -1)
        [[ -n "$tag" ]] || refuse "There is no release yet."
        NEW=$(git rev-parse "$tag^{commit}")
        if [[ "$OLD" != "$NEW" ]] && git merge-base --is-ancestor "$NEW" "$OLD"; then
            status done "" "Already newer than the latest release, $tag."
            exit 0
        fi
    else
        git fetch --quiet || refuse "Could not reach the git remote."
        NEW=$(git rev-parse '@{upstream}')
    fi
    if [[ "$OLD" == "$NEW" ]]; then
        status done "" "Already up to date."
        exit 0
    fi
    git merge-base --is-ancestor "$OLD" "$NEW" || refuse "The install has commits that aren't on the remote."

    status running pulling ""
    if [[ "$FROM" == release ]]; then
        git checkout --quiet --detach "$NEW" || refuse "Could not check out $tag."
    else
        git merge --ff-only --quiet "$NEW" || refuse "Could not fast-forward to the new commit."
    fi
    deploy || roll_back "The new version failed to install or start."
    status done "" ""
    exit 0
}

main
