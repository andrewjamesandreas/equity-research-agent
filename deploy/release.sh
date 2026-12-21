#!/usr/bin/env bash
# Deploy the checked-out release tag to the production bundle on this host.
#
# Usage: deploy/release.sh <tag>
#
# Run from a checkout of <tag>. Pauses new research, waits for accepted
# ResearchJobs to finish, rebuilds and restarts the bundle (which applies
# migrations), checks it, and resumes research. If the new release fails its
# checks, the previously released tag's application services are rebuilt and
# restarted against the migrated schema, and the script exits non-zero. If that
# rollback also fails, research stays paused.
#
# Environment:
#   RESEARCH_PILOT_CONFIG     production config (default /etc/research-pilot/production.conf)
#   RESEARCH_PILOT_STATE      file recording the released tag
#                             (default /etc/research-pilot/released-tag)
#   RELEASE_DRAIN_TIMEOUT     seconds to wait for active ResearchJobs (default 1800)
#   RELEASE_SKIP_PAUSE=1      skip pause and drain; only for a release whose running
#                             version predates the pause commands, after checking that
#                             no ResearchJob is active
#   RELEASE_OPERATOR          name recorded with the pause (default release.sh)
#   RESEARCH_PILOT_LOCK       release lock, shared with release-entrypoint.sh
#                             (default ~/.local/state/research-pilot/release.lock)

# Bash reads a script while running it, and a rollback checks out other files.
# Keep all logic in functions so the whole file is parsed before anything runs.

set -euo pipefail

usage() {
    echo "Usage: $0 <tag>  (for example v1.2.3)" >&2
    exit 64
}

log() {
    printf '[release %s] %s\n' "$(date -u +%H:%M:%S)" "$*"
}

compose() {
    COMPOSE_DISABLE_ENV_FILE=1 docker compose --env-file "$CONFIG" \
        -f "$REPO/compose.production.yml" "$@"
}

acquire_lock() {
    # release-entrypoint.sh already holds the lock on descriptor 9.
    [[ ${RESEARCH_PILOT_RELEASE_LOCKED:-0} == 1 ]] && return 0
    local lock=${RESEARCH_PILOT_LOCK:-$HOME/.local/state/research-pilot/release.lock}
    mkdir -p "$(dirname "$lock")"
    exec 9>"$lock"
    if ! flock -n 9; then
        log "Another release is running."
        exit 75
    fi
}

operator_cli() {
    compose exec -T api python -m app.cli.main "$@"
}

config_value() {
    local value
    value=$(grep -E "^$1=" "$CONFIG" | tail -n 1 | cut -d= -f2-)
    value=${value%\"}
    value=${value#\"}
    printf '%s' "$value"
}

resume_research() {
    [[ $PAUSED == 1 ]] || return 0
    if operator_cli resume-research-submissions --operator "$OPERATOR"; then
        PAUSED=0
    else
        log "WARNING: could not resume research submissions. Resume manually:"
        log_resume_command
    fi
}

log_resume_command() {
    log "  COMPOSE_DISABLE_ENV_FILE=1 docker compose --env-file $CONFIG -f $REPO/compose.production.yml exec -T api python -m app.cli.main resume-research-submissions --operator <you>"
}

check_out_previous() {
    [[ -n $PREVIOUS && $PREVIOUS != "$TAG" ]] || return 0
    git -C "$REPO" checkout --quiet --detach "refs/tags/$PREVIOUS" ||
        log "WARNING: could not restore the checkout to $PREVIOUS."
}

recipe() {
    just --justfile "$REPO/Justfile" --working-directory "$REPO" "$1" "$CONFIG"
}

start_services() {
    if [[ $1 == migrate ]]; then
        recipe production-up
    else
        # An older release cannot run migrate: Alembic does not know the newer
        # revision. Restart only the application against the migrated schema.
        compose up -d --wait --wait-timeout 360 --no-deps api worker web
    fi
}

# $1 is "migrate", or "keep-schema" for a release older than the schema.
deploy_checkout() {
    recipe production-build &&
        start_services "$1" &&
        recipe production-check &&
        curl -fsS --max-time 20 -o /dev/null "$ORIGIN/openapi.json"
}

roll_back() {
    if [[ -z $PREVIOUS || $PREVIOUS == "$TAG" ]]; then
        log "No earlier release recorded; leaving $TAG in place for investigation."
        return 1
    fi
    log "Rolling back to $PREVIOUS."
    if ! git -C "$REPO" checkout --quiet --detach "refs/tags/$PREVIOUS"; then
        log "ROLLBACK FAILED: could not check out $PREVIOUS. Investigate now."
        return 1
    fi
    if ! deploy_checkout keep-schema; then
        log "ROLLBACK FAILED: $PREVIOUS did not pass its checks. Investigate now."
        return 1
    fi
    log "Rolled back to $PREVIOUS. Schema changes from $TAG remain applied."
}

main() {
    [[ $# -eq 1 ]] || usage
    TAG=$1
    [[ $TAG =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || usage

    REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
    CONFIG=${RESEARCH_PILOT_CONFIG:-/etc/research-pilot/production.conf}
    STATE=${RESEARCH_PILOT_STATE:-/etc/research-pilot/released-tag}
    DRAIN_TIMEOUT=${RELEASE_DRAIN_TIMEOUT:-1800}
    OPERATOR=${RELEASE_OPERATOR:-release.sh}
    PAUSED=0

    acquire_lock
    local head_tags
    head_tags=$(git -C "$REPO" tag --points-at HEAD)
    if ! grep -qxF "$TAG" <<<"$head_tags"; then
        log "The checkout at $REPO is not at tag $TAG. Check it out first."
        exit 1
    fi
    if [[ -n $(git -C "$REPO" status --porcelain --untracked-files=no) ]]; then
        log "The checkout has local changes; refusing to release."
        exit 1
    fi
    [[ -r $CONFIG ]] || { log "Cannot read $CONFIG."; exit 1; }
    ORIGIN=$(config_value BROWSER_ORIGIN)
    [[ -n $ORIGIN ]] || { log "BROWSER_ORIGIN is not set in $CONFIG."; exit 1; }
    PREVIOUS=$( [[ -r $STATE ]] && cat "$STATE" || true )

    local schema=migrate
    if [[ -n $PREVIOUS && $PREVIOUS != "$TAG" ]] &&
        git -C "$REPO" merge-base --is-ancestor "refs/tags/$TAG" "refs/tags/$PREVIOUS" 2>/dev/null; then
        schema=keep-schema
    fi

    trap resume_research EXIT
    log "Releasing $TAG (previous: ${PREVIOUS:-none})."
    [[ $schema == migrate ]] ||
        log "$TAG predates $PREVIOUS; keeping the schema and restarting only the application."

    if [[ ${RELEASE_SKIP_PAUSE:-0} == 1 ]]; then
        log "Skipping pause and drain (RELEASE_SKIP_PAUSE=1)."
    else
        operator_cli pause-research-submissions --reason "Release $TAG" --operator "$OPERATOR"
        PAUSED=1
        if ! operator_cli wait-for-idle-research --timeout "$DRAIN_TIMEOUT"; then
            log "Active jobs did not finish; aborting before any change."
            check_out_previous
            exit 1
        fi
    fi

    if deploy_checkout "$schema"; then
        printf '%s\n' "$TAG" >"$STATE"
        log "Released $TAG."
        resume_research
        return 0
    fi

    log "Release $TAG failed its build, startup, or checks."
    if roll_back; then
        resume_research
    elif [[ $PAUSED == 1 ]]; then
        PAUSED=0
        log "Research submissions stay paused until the stack is healthy. Then run:"
        log_resume_command
    fi
    exit 1
}

main "$@"
exit
