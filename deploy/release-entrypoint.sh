#!/usr/bin/env bash
# SSH forced-command entry point that releases one version tag.
#
# Install once on the host, outside the checkout:
#   sudo install -m 755 deploy/release-entrypoint.sh /usr/local/bin/research-pilot-release
#
# A deploy key restricted with command="/usr/local/bin/research-pilot-release"
# can only send a tag such as v1.2.3; SSH passes it in SSH_ORIGINAL_COMMAND.
# Run directly, the tag is the first argument.
#
# This script fetches the tag, checks that main contains it, checks it out, and
# runs that release's own deploy/release.sh. It stays outside the checkout so a
# checkout never rewrites the script Bash is running.
#
# The release runs detached and writes a log file, which this script streams.
# If the SSH client disconnects or is cancelled, the release still finishes.
#
# Environment:
#   RESEARCH_PILOT_REPO      deployment checkout (default /home/deploy/investment-agent)
#   RESEARCH_PILOT_LOCK      release lock, shared with release.sh
#                            (default ~/.local/state/research-pilot/release.lock)
#   RESEARCH_PILOT_LOG_DIR   release logs (default ~/.local/state/research-pilot/releases)

set -euo pipefail

main() {
    local repo=${RESEARCH_PILOT_REPO:-/home/deploy/investment-agent}
    local state_dir=$HOME/.local/state/research-pilot
    local lock=${RESEARCH_PILOT_LOCK:-$state_dir/release.lock}
    local log_dir=${RESEARCH_PILOT_LOG_DIR:-$state_dir/releases}
    local tag=${SSH_ORIGINAL_COMMAND-${1-}}

    if [[ ! $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        echo "Refused: send only a release tag such as v1.2.3." >&2
        exit 64
    fi

    mkdir -p "$(dirname "$lock")" "$log_dir"
    exec 9>"$lock"
    if ! flock -n 9; then
        echo "Refused: another release is running." >&2
        exit 75
    fi

    # Without --force, a tag that moved on origin fails instead of replacing ours.
    git -C "$repo" fetch --quiet origin main "refs/tags/$tag:refs/tags/$tag"
    if ! git -C "$repo" merge-base --is-ancestor "refs/tags/$tag" origin/main; then
        echo "Refused: $tag is not on origin/main." >&2
        exit 1
    fi
    git -C "$repo" checkout --quiet --detach "refs/tags/$tag"

    local log
    log="$log_dir/$(date -u +%Y%m%dT%H%M%SZ)-$tag.log"
    echo "Release log: $log"
    # The release inherits the lock descriptor and holds it until it exits.
    RESEARCH_PILOT_RELEASE_LOCKED=1 nohup "$repo/deploy/release.sh" "$tag" \
        >"$log" 2>&1 </dev/null &
    local release=$!
    tail -n +1 -f "$log" 9>&- &
    local tailer=$!

    local status=0
    wait "$release" || status=$?
    sleep 1
    kill "$tailer" 2>/dev/null || true
    exit "$status"
}

main "$@"
