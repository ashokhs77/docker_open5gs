#!/bin/bash
#
# stop_all.sh - bring the whole deployment down, whichever stack is running.
#
# Why this exists: 4g-volte-deploy.yaml and sa-vonr-deploy.yaml belong to the
# SAME compose project but define different services. "docker compose -f
# sa-vonr-deploy.yaml down" therefore leaves a running 4G stack's mme / sgwc /
# sgwu behind (and the reverse leaves amf / nrf / ... behind), and the network
# cannot be removed ("Resource is still in use"). Test UEs/gNBs started by the
# test suite hold the network in the same way.
#
# This script does not depend on a compose file. It removes, in order:
#   1. every container of this compose project (any deploy file, orphans too)
#   2. test-suite containers still attached to the project network
#   3. the project network
# Named volumes (subscriber DBs, Grafana, MMS storage) are KEPT unless
# --volumes is given.
#
# Usage:
#   sudo ./stop_all.sh              stop and remove everything, keep data
#   sudo ./stop_all.sh --dry-run    only show what would be removed
#   sudo ./stop_all.sh --volumes    also delete the named volumes (data loss)

set -u

DRY_RUN=0
WITH_VOLUMES=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --volumes) WITH_VOLUMES=1 ;;
        -h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: $arg (see --help)" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

if ! docker info >/dev/null 2>&1; then
    echo "ERROR: cannot talk to the Docker daemon (run with sudo?)" >&2
    exit 1
fi

# Same rule compose uses: COMPOSE_PROJECT_NAME, else the directory name,
# lower-cased and reduced to [a-z0-9_-].
PROJECT="${COMPOSE_PROJECT_NAME:-}"
if [ -z "$PROJECT" ] && [ -f .env ]; then
    PROJECT="$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env | tail -1 | tr -d '"'"'"'\r')"
fi
if [ -z "$PROJECT" ]; then
    PROJECT="$(basename "$SCRIPT_DIR" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g')"
fi
NETWORK="${PROJECT}_default"

run() {
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "  [dry-run] $*"
    else
        "$@"
    fi
}

project_containers() {
    docker ps -aq --filter "label=com.docker.compose.project=${PROJECT}"
}

network_containers() {
    docker network inspect "$NETWORK" \
        --format '{{range .Containers}}{{.Name}} {{end}}' 2>/dev/null
}

echo "Project: ${PROJECT}   Network: ${NETWORK}"

# 1. Everything that belongs to the project, regardless of the compose file
#    it was started from. No -f: compose then works from the project labels.
if [ -n "$(project_containers)" ]; then
    echo "Stopping project containers:"
    docker ps -a --filter "label=com.docker.compose.project=${PROJECT}" \
        --format '  {{.Names}} ({{.Status}})'
    DOWN_ARGS=(--remove-orphans)
    [ "$WITH_VOLUMES" -eq 1 ] && DOWN_ARGS+=(--volumes)
    run docker compose -p "$PROJECT" down "${DOWN_ARGS[@]}"
    # Anything compose could not handle (for example half-created containers).
    LEFT="$(project_containers)"
    if [ -n "$LEFT" ] && [ "$DRY_RUN" -eq 0 ]; then
        echo "Force-removing containers compose left behind:"
        # shellcheck disable=SC2086
        docker rm -f $LEFT
    fi
else
    echo "No containers of project '${PROJECT}' exist."
fi

# 2. Test-suite containers (UERANSIM gNBs/UEs, SIPp runners) are a different
#    compose project but sit on this network and keep it alive.
ATTACHED="$(network_containers)"
if [ -n "$ATTACHED" ]; then
    echo "Containers still attached to ${NETWORK}: ${ATTACHED}"
    for c in $ATTACHED; do
        owner="$(docker inspect "$c" \
            --format '{{index .Config.Labels "com.docker.compose.project"}}' 2>/dev/null)"
        case "$c" in
            nr-gnb*|nr-ue*|sipp-test*|test-sipp-test*) is_test=1 ;;
            *) is_test=0 ;;
        esac
        if [ "$is_test" -eq 1 ] || [ "$owner" = "test" ]; then
            echo "  removing test container: $c"
            run docker rm -f "$c"
        else
            echo "  NOT removing '$c' (project '${owner:-none}'): not part of this deployment"
        fi
    done
fi

# 3. The network itself.
if docker network inspect "$NETWORK" >/dev/null 2>&1; then
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "  [dry-run] docker network rm $NETWORK"
    elif docker network rm "$NETWORK" >/dev/null 2>&1; then
        echo "Network ${NETWORK} removed."
    fi
fi

[ "$DRY_RUN" -eq 1 ] && { echo "Dry run only - nothing was changed."; exit 0; }

# Final state: fail loudly if anything is left, so it cannot go unnoticed.
RC=0
if [ -n "$(project_containers)" ]; then
    echo "ERROR: project containers still present:" >&2
    docker ps -a --filter "label=com.docker.compose.project=${PROJECT}" \
        --format '  {{.Names}} ({{.Status}})' >&2
    RC=1
fi
if docker network inspect "$NETWORK" >/dev/null 2>&1; then
    echo "ERROR: network ${NETWORK} still exists; attached: $(network_containers)" >&2
    RC=1
fi
[ "$RC" -eq 0 ] && echo "Clean: no containers and no network left for '${PROJECT}'."
exit "$RC"
