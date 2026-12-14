#!/usr/bin/env bash
# Dedicated disposable GitHub-hosted runner only. Never target MiniPC.
set -Eeuo pipefail
umask 077
[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted ]]
[[ "${GITHUB_REPOSITORY:-}" == ramza2/folio-sentry ]]
[[ "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ && "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ ]]
[[ -n "${RUNNER_TEMP:-}" && -d "$RUNNER_TEMP" && "$(id -u)" != 0 ]]
[[ -z "${DOCKER_HOST:-}" && -z "${DOCKER_CONTEXT:-}" ]]
[[ "$(docker context show)" == default ]]
[[ "$(docker context inspect default --format '{{.Endpoints.docker.Host}}')" == unix:///var/run/docker.sock ]]
cd "$(dirname "$0")/.."
root="$PWD"
project="folio-e2-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
[[ "$project" != foliosentry-prod ]]
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$project")"
test -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$project")"
test -z "$(docker network ls -q --filter "label=com.docker.compose.project=$project")"
test -z "$(docker image ls -q --filter "label=com.docker.compose.project=$project")"
test -z "$(ss -ltnH 'sport = :18443')"
# Bounded disk admission. No host/global prune.
test "$(df -Pk "$RUNNER_TEMP" | awk 'NR==2{print $4}')" -ge 5242880
export FOLIO_E2_DIR="$(mktemp -d "$RUNNER_TEMP/folio-e2.XXXXXXXX")"
export FOLIO_E2_TOKEN="$(openssl rand -hex 16)"
export FOLIO_E2_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
export FOLIOSENTRY_DOMAIN=127.0.0.1:18443
export FOLIOSENTRY_DB_SECRET_FILE="$FOLIO_E2_DIR/db-password"
export FOLIOSENTRY_MD05_RUNTIME_UID="$(id -u)" FOLIOSENTRY_MD05_RUNTIME_GID="$(id -g)"
export FOLIOSENTRY_MD05_APPKEY_HOST_FILE="$FOLIO_E2_DIR/no-real-appkey"
export FOLIOSENTRY_MD05_APPSECRET_HOST_FILE="$FOLIO_E2_DIR/no-real-appsecret"
export FOLIOSENTRY_MD05_STATE_HOST_DIR="$FOLIO_E2_DIR/kis-state"
export FOLIOSENTRY_MD06_ADMISSION_HOST_FILE="$FOLIO_E2_DIR/admission.json"
export FOLIOSENTRY_MD06_CONFLICT_LEDGER_ENABLED=yes
export FOLIOSENTRY_MD06_CONFLICT_REVIEW_ENABLED=yes
export FOLIOSENTRY_MD06_CONFLICT_RESOLUTION_ENABLED=yes
export FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED=yes
export FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED=yes
export FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED=yes
export FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED=yes
export FOLIOSENTRY_MD05_MANUAL_READ_ENABLED=no
export FOLIOSENTRY_MD05_REFERENCE_DISPLAY_ENABLED=no
export FOLIOSENTRY_MD05_CURRENT_READ_ENABLED=no
export FOLIOSENTRY_MD05_CURRENT_DISPLAY_ENABLED=no
export FOLIOSENTRY_MD05_VALUATION_DISPLAY_ENABLED=no
export FOLIOSENTRY_MD05_NEW_TOKEN_ISSUE_ALLOWED=no
dc=(docker compose --project-name "$project" --project-directory "$root"
    --env-file "$FOLIO_E2_DIR/empty.env" -f compose.production.yml -f compose.md05.yml
    -f compose.md06-conflict.yml -f compose.md07.yml -f compose.sig01.yml
    -f compose.sig02.yml -f compose.sig03.yml -f ops/compose.md06-r4c3e2-ci.yml)
cleanup() {
    local rc=$? clean=0 svc
    trap - EXIT
    set +e
    "${dc[@]}" down --volumes --remove-orphans --rmi local >"$FOLIO_E2_DIR/cleanup.log" 2>&1 || clean=1
    [[ -z "$(docker ps -aq --filter "label=com.docker.compose.project=$project")" ]] || clean=1
    [[ -z "$(docker volume ls -q --filter "label=com.docker.compose.project=$project")" ]] || clean=1
    [[ -z "$(docker network ls -q --filter "label=com.docker.compose.project=$project")" ]] || clean=1
    for svc in backend frontend edge; do
        if docker image inspect "$project-$svc" >/dev/null 2>&1; then clean=1; fi
    done
    rm -rf -- "$FOLIO_E2_DIR"
    [[ ! -e "$FOLIO_E2_DIR" ]] || clean=1
    if (( clean )); then
        echo FOLIOSENTRY_MD06_R4C3E2_CLEANUP_HOLD
        exit 1
    fi
    echo FOLIOSENTRY_MD06_R4C3E2_CLEANUP_PASS
    exit "$rc"
}
trap cleanup EXIT
: > "$FOLIO_E2_DIR/empty.env"
openssl rand -hex 32 > "$FOLIOSENTRY_DB_SECRET_FILE"
printf '%s\n' 'CI-not-a-KIS-key' > "$FOLIOSENTRY_MD05_APPKEY_HOST_FILE"
printf '%s\n' 'CI-not-a-KIS-secret' > "$FOLIOSENTRY_MD05_APPSECRET_HOST_FILE"
chmod 600 "$FOLIOSENTRY_DB_SECRET_FILE" "$FOLIOSENTRY_MD05_APPKEY_HOST_FILE" "$FOLIOSENTRY_MD05_APPSECRET_HOST_FILE"
mkdir -m 700 "$FOLIOSENTRY_MD05_STATE_HOST_DIR" "$FOLIO_E2_DIR/tls"
manifest() {
    # Keep the mounted inode, change only this disposable test file.
    if [[ -e "$FOLIOSENTRY_MD06_ADMISSION_HOST_FILE" ]]; then
        chmod 600 "$FOLIOSENTRY_MD06_ADMISSION_HOST_FILE"
    fi
    printf '{"contract":"MD06_R4C3E1","revision":"20261210_conflict01","collection":%s,"resolution":%s}\n' "$1" "$2" > "$FOLIOSENTRY_MD06_ADMISSION_HOST_FILE"
    chmod 400 "$FOLIOSENTRY_MD06_ADMISSION_HOST_FILE"
}
manifest true false
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=127.0.0.1' \
    -addext 'subjectAltName=IP:127.0.0.1' \
    -keyout "$FOLIO_E2_DIR/tls/key.pem" -out "$FOLIO_E2_DIR/tls/cert.pem" >/dev/null 2>&1
cat > "$FOLIO_E2_DIR/edge.conf" <<'NGINX'
server {
  listen 8443 ssl;
  server_name _;
  ssl_certificate /run/e2-tls/cert.pem;
  ssl_certificate_key /run/e2-tls/key.pem;
  access_log off;
  location / {
    proxy_pass http://frontend:8080;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_read_timeout 30s;
  }
}
NGINX
# Validate effective network and mount configuration before creating services.
"${dc[@]}" config --format json | python3 -c '
import json,sys
c=json.load(sys.stdin);s=c["services"]
assert set(s)=={"db","backend","frontend","edge"}
assert s["edge"]["depends_on"]["frontend"]["condition"]=="service_healthy"
assert c["networks"]["private"]["internal"] is True
assert all(not s[k].get("ports") for k in ("db","backend","frontend"))
assert len(s["edge"]["ports"])==1 and s["edge"]["ports"][0]["host_ip"]=="127.0.0.1"
assert all(not n.get("external") for n in c["networks"].values())
assert all(not v.get("external") for v in c["volumes"].values())
assert all(s[k]["networks"].keys()=={"private"} for k in ("db","backend","frontend"))
assert s["backend"]["environment"]["FOLIOSENTRY_DB_HOST"]=="db"
assert s["backend"]["environment"]["FOLIOSENTRY_DB_NAME"]=="folio"
assert all(s["backend"]["environment"]["FOLIOSENTRY_MD05_"+k]=="no" for k in (
"MANUAL_READ_ENABLED","CURRENT_READ_ENABLED","NEW_TOKEN_ISSUE_ALLOWED"))
print("FOLIOSENTRY_MD06_R4C3E2_ISOLATION_CONFIG_PASS")
'
"${dc[@]}" build backend frontend edge
"${dc[@]}" up -d --wait db
sql() { "${dc[@]}" exec -T db psql -X -v ON_ERROR_STOP=1 -U folio -d "$1" -Atq; }
# Confirm no application relations before labeling this disposable DB.
[[ "$(printf "SELECT count(*) FROM pg_tables WHERE schemaname='public';\n" | sql folio)" == 0 ]]
printf "COMMENT ON DATABASE folio IS 'MD06_E2_%s';\n" "$FOLIO_E2_TOKEN" | sql folio
run_backend() { "${dc[@]}" run --rm -T --no-deps backend "$@"; }
fixture() { run_backend python - "$1" < backend/scripts/test_md06_r4c3e2_docker_fixture.py; }
# Explicit guard of identity and empty schema completed above. Run Alembic
# only in this test project and never invoke the actual deployment script.
run_backend alembic upgrade 20261123_quality02
fixture seed
snapshot() {
    local db="$1" table
    shift
    for table in "$@"; do
        printf "SELECT '%s:' || count(*) || ':' || md5(COALESCE(string_agg(to_jsonb(t)::text, E'\\\\n' ORDER BY to_jsonb(t)::text), '')) FROM %s t;\n" "$table" "$table" | sql "$db"
    done
}
legacy=(auth_owner instrument tracked_instrument price_bar price_quality_evidence evidence_reference_revision)
snapshot folio "${legacy[@]}" > "$FOLIO_E2_DIR/before"
run_backend alembic upgrade 20261210_conflict01
snapshot folio "${legacy[@]}" > "$FOLIO_E2_DIR/after"
cmp -s "$FOLIO_E2_DIR/before" "$FOLIO_E2_DIR/after"
echo FOLIOSENTRY_MD06_R4C3E2_MIGRATION_PRESERVATION_PASS
# Check the actual bind flags via app preflight, not merely compose config.
run_backend python -m app.md06_release_admission --check-collection
manifest false false
if run_backend python -m app.md06_release_admission --check-collection; then
    echo E2_COLLECTION_DENIAL_FAILED
    exit 1
fi
manifest true false
fixture collect
# Stage startup so Nginx resolves a live frontend DNS entry at config load.
# Record static, bounded synthetic-only failure classes before cleanup.
"${dc[@]}" up -d --wait backend frontend
edge_diagnose() {
    local logs="$FOLIO_E2_DIR/edge-diagnostics"
    "${dc[@]}" logs --no-color --tail 40 edge > "$logs" 2>&1 || true
    if grep -qi 'host not found in upstream' "$logs"; then
        echo E2_EDGE_UPSTREAM_DNS_FAILURE
    elif grep -qiE 'cannot load certificate|SSL_CTX_use_PrivateKey|BIO_new_file' "$logs"; then
        echo E2_EDGE_TLS_CONFIG_FAILURE
    elif grep -qi 'bind()' "$logs"; then
        echo E2_EDGE_BIND_FAILURE
    else
        echo E2_EDGE_START_OR_CONFIG_FAILURE
    fi
}
# Test Nginx configuration with the same private networks and mounts.
if ! "${dc[@]}" run --rm -T --no-deps edge nginx -t > "$FOLIO_E2_DIR/edge-config-test" 2>&1; then
    # Config-test output belongs exclusively to the synthetic test container.
    if grep -qi 'host not found in upstream' "$FOLIO_E2_DIR/edge-config-test"; then
        echo E2_EDGE_CONFIG_UPSTREAM_DNS_FAILURE
    elif grep -qiE 'cannot load certificate|SSL_CTX_use_PrivateKey|BIO_new_file' "$FOLIO_E2_DIR/edge-config-test"; then
        echo E2_EDGE_CONFIG_TLS_FAILURE
    else
        echo E2_EDGE_CONFIG_TEST_FAILURE
    fi
    exit 1
fi
echo FOLIOSENTRY_MD06_R4C3E2_EDGE_CONFIG_PASS
# Edge deliberately has no inherited frontend HTTP healthcheck.
# Dependencies are already healthy; gate it on real host HTTPS readiness.
if ! "${dc[@]}" up -d --no-deps edge; then
    edge_diagnose
    exit 1
fi
edge_id="$("${dc[@]}" ps -q edge)"
[[ "$edge_id" =~ ^[0-9a-f]{64}$ ]]
ready() {
    local i
    for i in $(seq 1 40); do
        if [[ "$(docker inspect --format '{{.State.Running}}' "$edge_id")" != true ]]; then
            echo E2_EDGE_NOT_RUNNING
            edge_diagnose
            return 1
        fi
        if curl --noproxy '*' --cacert "$FOLIO_E2_DIR/tls/cert.pem" -fsS --max-time 3 \
            "https://127.0.0.1:18443/api/health/ready" >/dev/null && \
           curl --noproxy '*' --cacert "$FOLIO_E2_DIR/tls/cert.pem" -fsS --max-time 3 \
            "https://127.0.0.1:18443/" >/dev/null; then
            echo FOLIOSENTRY_MD06_R4C3E2_EDGE_HTTPS_READY_PASS
            return 0
        fi
        sleep 2
    done
    echo E2_HTTPS_READY_HOLD
    edge_diagnose
    return 1
}
ready
"${dc[@]}" exec -T backend python - <<'PY'
import os
from app import md06_release_admission as a
assert os.geteuid()!=0
cmd=open("/proc/1/cmdline","rb").read().split(b"\0")
assert b"uvicorn" in b" ".join(cmd) and b"--workers" in cmd and cmd[cmd.index(b"--workers")+1]==b"1"
assert a.read_manifest()["collection"] is True
assert a.read_manifest()["resolution"] is False
print("FOLIOSENTRY_MD06_R4C3E2_REAL_MOUNT_AND_WORKER_PASS")
PY
browser() { (cd frontend && node --experimental-strip-types e2e/md06-r4c3e2-browser.mjs "$1"); }
browser hold
# Independent positive resolution scope with collection explicitly denied.
manifest false true
if run_backend python -m app.md06_release_admission --check-collection; then
    echo E2_COLLECTION_SCOPE_INDEPENDENCE_FAILED
    exit 1
fi
browser desktop
browser mobile
browser before-restart
"${dc[@]}" restart backend
ready
browser after-restart
fixture race
fixture verify
# No credentials/token/marker/quota files touched by the real KIS transport.
[[ -z "$(find "$FOLIOSENTRY_MD05_STATE_HOST_DIR" -mindepth 1 -print -quit)" ]]
echo FOLIOSENTRY_MD06_R4C3E2_NO_KIS_STATE_WRITES_PASS
# Backup with application quiesced, restore into a separate database within
# the disposable DB container; never restore over the original.
"${dc[@]}" stop edge frontend backend
tables=(auth_owner auth_session instrument tracked_instrument price_bar price_quality_evidence evidence_reference_revision price_bar_conflict price_bar_conflict_resolution alembic_version)
snapshot folio "${tables[@]}" > "$FOLIO_E2_DIR/source.snapshot"
"${dc[@]}" exec -T db pg_dump -U folio -d folio -Fc > "$FOLIO_E2_DIR/folio.dump"
test -s "$FOLIO_E2_DIR/folio.dump"
"${dc[@]}" exec -T db createdb -U folio folio_restore
"${dc[@]}" exec -T db pg_restore --exit-on-error -U folio -d folio_restore < "$FOLIO_E2_DIR/folio.dump"
snapshot folio_restore "${tables[@]}" > "$FOLIO_E2_DIR/restored.snapshot"
cmp -s "$FOLIO_E2_DIR/source.snapshot" "$FOLIO_E2_DIR/restored.snapshot"
# Verify immutable audit guards survive restore.
[[ "$(printf "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgenabled='O' AND tgrelid IN ('price_bar_conflict'::regclass,'price_bar_conflict_resolution'::regclass);\n" | sql folio_restore)" == 4 ]]
if printf "UPDATE price_bar_conflict SET detected_at=detected_at;\n" | sql folio_restore > "$FOLIO_E2_DIR/restore-denial.log" 2>&1; then
    echo E2_RESTORED_AUDIT_MUTATION_NOT_DENIED
    exit 1
fi
grep -q PRICE_CONFLICT_APPEND_ONLY "$FOLIO_E2_DIR/restore-denial.log"
echo FOLIOSENTRY_MD06_R4C3E2_BACKUP_RESTORE_PASS
echo FOLIOSENTRY_MD06_R4C3E2_REHEARSAL_PASS
