#!/usr/bin/env bash
# F3B3 operator-reviewed read-only inventory. No deployment, fetch, checkout,
# credential reads, backups, HBA edits, reloads or service changes.
set -Eeuo pipefail
umask 077
export GIT_OPTIONAL_LOCKS=0
fail() { printf 'MD08_F3B3_HOLD=%s\n' "$1" >&2; exit 1; }

[[ $# == 2 && "$1" == --confirm-readonly-inventory ]] || fail EXPLICIT_CONFIRMATION_REQUIRED
target="$2"
[[ "$target" =~ ^[0-9a-f]{40}$ ]] || fail INVALID_TARGET
[[ "$(id -un)" == ramza && "$(hostname -s)" == ramzaminiserver ]] || fail WRONG_HOST_OR_USER
cd /home/ramza/folio-sentry || fail WRONG_REPOSITORY
[[ "$(pwd -P)" == /home/ramza/folio-sentry ]] || fail WRONG_REPOSITORY
[[ "$(git branch --show-current)" == main ]] || fail WRONG_BRANCH
base=b7cc604858cf3bbff35167f1a553be01a1399e83
[[ "$(git rev-parse HEAD)" == "$base" ]] || fail OPERATING_GIT_DRIFT
[[ -z "$(git status --porcelain --untracked-files=no)" ]] || fail TRACKED_WORKTREE_DIRTY
[[ "$(git cat-file -t "$target" 2>/dev/null)" == commit ]] || fail TARGET_NOT_AVAILABLE
git merge-base --is-ancestor "$base" "$target" || fail TARGET_NOT_DESCENDANT
sql_path=scripts/md08f3b3-db-inventory.sql
sql_blob=6bdd34a66eb386a1bf5c4e30cf19e2fd04cdecb4
[[ "$(git rev-parse "$target:$sql_path")" == "$sql_blob" ]] || fail SQL_BLOB_MISMATCH

d() { timeout 15s env -u DOCKER_HOST -u DOCKER_CONTEXT /usr/bin/docker --host unix:///var/run/docker.sock "$@"; }
find_service() {
    local result
    result="$(d ps --no-trunc -q \
        --filter label=com.docker.compose.project=foliosentry-prod \
        --filter "label=com.docker.compose.service=$1")" || return 1
    [[ "$result" =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '%s\n' "$result"
}
db="$(find_service db)" || fail EXPECTED_ONE_DB
be="$(find_service backend)" || fail EXPECTED_ONE_BACKEND
snapshot() {
    d inspect --format '{{.Id}}|{{.Image}}|{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.RestartCount}}|{{.State.StartedAt}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$1"
}
db_before="$(snapshot "$db")" || fail DB_INSPECT_FAILED
be_before="$(snapshot "$be")" || fail BACKEND_INSPECT_FAILED
[[ "$db_before" == "$db|sha256:526f86d93c6ea08fd3f1fe5605650cacc781b2c6013169a0ad8f42c7d3d84f32|running|healthy|"* ]] || fail DB_IMAGE_OR_HEALTH_DRIFT
[[ "$be_before" == "$be|sha256:5bed37c00d4e555e46ce59e3efcb3347c1362196cb1c6ff3db4e4da01d6f16f2|running|healthy|"* ]] || fail BACKEND_IMAGE_OR_HEALTH_DRIFT
[[ "$db_before" == *"|/home/ramza/folio-sentry" && "$be_before" == *"|/home/ramza/folio-sentry" ]] || fail COMPOSE_DIRECTORY_DRIFT

# Inspect only specific container endpoint metadata, never full inspect/Env.
endpoint() {
    d inspect --format '{{range $name,$n := .NetworkSettings.Networks}}{{if eq $name "foliosentry-prod_private"}}{{$n.NetworkID}}|{{$n.EndpointID}}|{{$n.IPAddress}}|{{$n.IPPrefixLen}}{{end}}{{end}}' "$1"
}
db_endpoint="$(endpoint "$db")" || fail DB_ENDPOINT_FAILED
be_endpoint="$(endpoint "$be")" || fail BACKEND_ENDPOINT_FAILED
pattern='^[0-9a-f]{64}\|[0-9a-f]{64}\|[0-9.]+\|[0-9]+$'
[[ "$db_endpoint" =~ $pattern && "$be_endpoint" =~ $pattern ]] || fail PRIVATE_ENDPOINT_DRIFT
[[ "${db_endpoint%%|*}" == "${be_endpoint%%|*}" && "$db_endpoint" != "$be_endpoint" ]] || fail PRIVATE_NETWORK_DRIFT
[[ "$(d inspect --format '{{len .NetworkSettings.Networks}}' "$db")" == 1 ]] || fail DB_NETWORK_COUNT
[[ "$(d inspect --format '{{len .HostConfig.PortBindings}}' "$db")" == 0 ]] || fail DB_PORT_PUBLISHED
[[ "$(d inspect --format '{{.HostConfig.NetworkMode}}' "$db")" != host ]] || fail DB_HOST_NETWORK

# Use existing local backup/admin connection route; no secret read or
# environment inheritance inside psql. SQL itself checks actual role and route.
# Capture bounded report, suppress raw failures; do not execute arbitrary SQL.
if ! output="$(git show "$target:$sql_path" | timeout 60s env -u DOCKER_HOST -u DOCKER_CONTEXT \
    /usr/bin/docker --host unix:///var/run/docker.sock exec -i "$db" \
    env -i PATH=/usr/local/bin:/usr/bin:/bin \
    'PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000' \
    psql -X -w -q --csv -P footer=off -v ON_ERROR_STOP=1 \
    -h /var/run/postgresql -U folio -d folio 2>/dev/null)"; then
    fail SQL_EXECUTION_FAILED
fi
[[ "$output" == *FOLIOSENTRY_MD08C5F3B3_SQL_INVENTORY_COMPLETE ]] || fail SQL_MARKER_MISSING

[[ "$(find_service db)" == "$db" && "$(find_service backend)" == "$be" ]] || fail CONTAINER_ID_DRIFT
[[ "$(snapshot "$db")" == "$db_before" && "$(snapshot "$be")" == "$be_before" ]] || fail CONTAINER_STATE_DRIFT
[[ "$(endpoint "$db")" == "$db_endpoint" && "$(endpoint "$be")" == "$be_endpoint" ]] || fail ENDPOINT_DRIFT
[[ "$(git rev-parse HEAD)" == "$base" ]] || fail OPERATING_GIT_DRIFT
printf 'OPERATING_GIT=%s\nINVENTORY_COMMIT=%s\nSQL_BLOB=%s\n' "$base" "$target" "$sql_blob"
printf 'DB_PRIVATE_ENDPOINT=%s\nBACKEND_PRIVATE_ENDPOINT=%s\n' "$db_endpoint" "$be_endpoint"
printf 'MD08_RELAY_SOURCE=NOT_DEPLOYED_NOT_VERIFIED\n'
printf '%s\n' "$output"
printf 'CONTAINER_AND_ENDPOINT_PINS=UNCHANGED\n'
printf 'FOLIOSENTRY_MD08C5F3B3_INVENTORY_COMPLETE\n'
printf 'ADMISSION=HOLD_PENDING_REVIEW\n'
