#!/usr/bin/env bash
# MD08C5-E1: real MiniPC synthetic acceptance, no deployment.
set -Eeuo pipefail
umask 077
TARGET=9de2d38f661d8e8876e77abd19d436f7fb264b15
test "$(id -un)" = ramza
test "$(hostname -s)" = ramzaminiserver
test "$(id -u):$(id -g)" = 1000:1000
test "$HOME" = /home/ramza
WORK="$(realpath -e "$1")"
case "$WORK" in "$HOME"/folio-sentry-preflight/md08c5e1.*) ;; *) exit 2;; esac
test "$(stat -c '%a:%u' "$WORK")" = "700:$(id -u)"
test "$(git -C "$WORK/repo" rev-parse "$TARGET^{commit}")" = "$TARGET"
exec > >(tee "$WORK/report.log") 2>&1
export GIT_OPTIONAL_LOCKS=0
unset DOCKER_HOST DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
D=(docker --host unix:///var/run/docker.sock)
PROD="$HOME/folio-sentry"
REG="$HOME/.local/state/folio-sentry-md08-watchdog"
RUN="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
TAG="foliosentry-md08c5e1:local-$RUN"
echo "TARGET=$TARGET WORK=$WORK RUN_ID=$RUN"
snapshot() {
  git -C "$PROD" rev-parse HEAD || return 1
  git -C "$PROD" status --porcelain --untracked-files=no || return 1
  local ids id
  ids="$("${D[@]}" ps -a --no-trunc --filter label=com.docker.compose.project=foliosentry-prod --format '{{.ID}}')" || return 1
  test -n "$ids" || return 1
  while IFS= read -r id; do
    "${D[@]}" container inspect --format '{{.Id}} {{.Image}} {{.State.StartedAt}} {{.RestartCount}}' "$id" || exit 1
  done <<< "$ids" | sort || return 1
  systemctl --user show foliosentry-collect-kr.timer foliosentry-collect-us.timer foliosentry-backup.timer --property=Id,ActiveState,UnitFileState
}
# Record operating identities without environment/secret values.
snapshot > "$WORK/ops-before.txt"
finish() {
  local rc=$?
  trap - EXIT
  set +e
  snapshot > "$WORK/ops-after.txt"
  local snap_rc=$?
  if [ "$snap_rc" -ne 0 ] || ! cmp -s "$WORK/ops-before.txt" "$WORK/ops-after.txt"; then
    echo "OPS_IDENTITY_CHECK=REVIEW_REQUIRED"
    rc=1
  else
    echo "OPS_IDENTITY_CHECK=UNCHANGED"
  fi
  local residual
  residual="$("${D[@]}" ps -a --no-trunc --filter label=foliosentry.md08c4b=oneshot --format '{{.ID}}')"
  local query_rc=$?
  if [ "$query_rc" -ne 0 ] || [ -n "$residual" ]; then
    echo "COLLECTOR_RESIDUAL=REVIEW_REQUIRED"
    rc=1
  else
    echo "COLLECTOR_RESIDUAL=NONE"
  fi
  if [ -e "$REG/pending.json" ] || [ -L "$REG/pending.json" ]; then
    echo "PENDING=REVIEW_REQUIRED"
    rc=1
  else
    echo "PENDING=ABSENT"
  fi
  if [ "$rc" -eq 0 ]; then
    echo FOLIOSENTRY_MD08C5E1_SYNTHETIC_PASS
  else
    echo "FOLIOSENTRY_MD08C5E1_REVIEW_REQUIRED RC=$rc"
  fi
  echo "EVIDENCE=$WORK"
  exit "$rc"
}
trap finish EXIT
test "$(git -C "$PROD" rev-parse HEAD)" = 202d7749413962a7a5831fcbac899f92f2fdea60
tracked_changes="$(git -C "$PROD" status --porcelain --untracked-files=no)"
test -z "$tracked_changes"
residual_before="$("${D[@]}" ps -a --filter label=foliosentry.md08c4b=oneshot -q)"
test -z "$residual_before"
test "$(realpath -e "$HOME/.local/state")" = "$HOME/.local/state"
if [ ! -e "$REG" ] && [ ! -L "$REG" ]; then
  mkdir -m 700 "$REG"
fi
test "$(realpath -e "$REG")" = "$REG"
test "$(stat -c '%a:%u' "$REG")" = "700:$(id -u)"
test ! -e "$REG/pending.json" && test ! -L "$REG/pending.json"
# Archive exact main into a private parent; readable source inside Docker build.
mkdir -m 700 "$WORK/source" "$WORK/scratch"
( umask 022; git -C "$WORK/repo" archive "$TARGET" backend | tar -x -C "$WORK/source" )
python3 -m venv "$WORK/venv"
timeout --kill-after=10s 300s "$WORK/venv/bin/python" -m pip --isolated --disable-pip-version-check install "$WORK/source/backend" > "$WORK/venv-install.log" 2>&1
echo HOST_VENV_READY
timeout --kill-after=10s 600s "${D[@]}" build --pull=false \
  --label foliosentry.md08c4b=oneshot \
  --label "foliosentry.md08c4b.run_id=$RUN" \
  --label foliosentry.md08c4b.policy=MD08C4B_ONESHOT_V1 \
  --label "org.opencontainers.image.revision=$TARGET" \
  -t "$TAG" -f "$WORK/source/backend/Dockerfile.md08c4b" "$WORK/source/backend" \
  > "$WORK/build.log" 2>&1
IMAGE="$("${D[@]}" image inspect "$TAG" --format '{{.Id}}')"
[[ "$IMAGE" =~ ^sha256:[0-9a-f]{64}$ ]]
echo "IMAGE=$IMAGE"
"$WORK/venv/bin/python" -I - "$WORK" "$TARGET" "$RUN" "$IMAGE" <<'PY'
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

from app.md08_c4b_harness import prepare_scratch_workspace
from app.md08_c4b_oneshot import OneshotError, hold_common_launcher_flock
from app.md08_c5c2_host_admission import validate_host_admission
from app.md08_c5d1_watchdog import execute_supervised_synthetic, _local_run
from app.md08_md06_observation_writer import (
    default_systemctl_show, observe_backup_guard, observe_unit_pair,
)
from app.md08_md06_ops_refresh import refresh_projection_and_observation
from app.md08_long_history_planner import md06_collection_window_open

work = Path(sys.argv[1])
revision, run_id, image = sys.argv[2:]
parent = work / "scratch"

# Read actual systemd unit facts; publish only into a NEW scratch root.
now = datetime.now(timezone.utc)
facts = [observe_unit_pair(m, show=default_systemctl_show, now=now) for m in ("KR", "US")]
backup = observe_backup_guard(show=default_systemctl_show, now=now)
for name, fact in zip(("KR", "US", "backup"), (*facts, backup)):
    print("HOST_FACT", name, json.dumps(asdict(fact), default=str, sort_keys=True), flush=True)
if any(f.clarity != "KNOWN" for f in (*facts, backup)):
    raise RuntimeError("HOST_SYSTEMCTL_FACTS_UNCLEAR")
root, mounts, _ = prepare_scratch_workspace(parent, now=now)
refresh_projection_and_observation(
    source_config_dir=root / "config", projection_dir=mounts.host_md06_ro,
    kis_shared_dir=mounts.host_kis_shared, lock_root=mounts.host_kis_shared,
    show=default_systemctl_show, now=now,
)
priority = (
    any(f.service_active or not f.timer_active or f.unit_file_state != "enabled"
        or f.next_fire_at is None for f in (*facts, backup))
    or backup.imminent
    or any(md06_collection_window_open(m, now) for m in ("KR", "US"))
)
try:
    with hold_common_launcher_flock(mounts.host_md08_progress):
        admission = validate_host_admission(
            mounts=mounts, run_budget_seconds=80.0, show=default_systemctl_show,
        )
except OneshotError as exc:
    # Do not run an acceptance claiming real host admission while priority
    # is active or the observation changed. Review the exact error first.
    print("HOST_ADMISSION=BLOCKED", str(exc), "PRIORITY_OBSERVED=", priority, flush=True)
    raise
if priority:
    raise RuntimeError("HOST_PRIORITY_CONFLICT")
print("HOST_ADMISSION=READONLY_PASS", "ELAPSED=", admission.elapsed_seconds, flush=True)

# Actual local Docker: dedicated scratch DB + synthetic credentials only.
result = execute_supervised_synthetic(
    parent=parent, image_id=image, expected_revision=revision, run_id=run_id,
    hard_timeout_seconds=60.0,
)
print("WATCHDOG_RESULT=", json.dumps(asdict(result), sort_keys=True), flush=True)
if not (result.reason == "PASS" and result.exit_code == 0 and
        result.cleanup_verified and result.synthetic_outcome_seen):
    raise RuntimeError("WATCHDOG_NORMAL_RUN_NOT_VERIFIED")

# Real PID namespace/network/clock probe, no ops mounts or credentials.
# TEST-NET destination, no DNS or actual KIS endpoint.
probe = """
import json, os, socket, time
s = socket.socket()
s.settimeout(1)
try:
    code = s.connect_ex(("192.0.2.1", 443))
finally:
    s.close()
print(json.dumps({"pid": os.getpid(), "interfaces": sorted(os.listdir("/sys/class/net")),
                  "connect_errno": code, "monotonic": time.monotonic(),
                  "timens": open("/proc/self/timens_offsets").read()}))
"""
before = time.monotonic()
proc = _local_run([
    "run", "--rm", "--pull=never", "--network", "none", "--init=false",
    "--restart", "no", "--read-only", "--user", "1000:1000", "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges:true", "--pids-limit", "32",
    "--memory", "128m", "--cpus", "0.5",
    "--label", "foliosentry.md08c4b=oneshot",
    "--label", "foliosentry.md08c4b.run_id=" + run_id,
    "--name", "foliosentry-md08c5e1-probe-" + run_id[:12],
    "--entrypoint", "python", image, "-c", probe,
], 20.0)
after = time.monotonic()
if proc.returncode != 0:
    raise RuntimeError("DOCKER_CLOCK_NETWORK_PROBE_FAILED")
data = json.loads(proc.stdout)
host_timens = Path("/proc/self/timens_offsets").read_text()
if not (data["pid"] == 1 and data["interfaces"] == ["lo"]
        and data["connect_errno"] != 0 and before <= data["monotonic"] <= after
        and data["timens"] == host_timens):
    raise RuntimeError("DOCKER_CLOCK_NETWORK_PROBE_MISMATCH")
print("PID1_NETWORK_CLOCK=PASS", json.dumps(data, sort_keys=True), flush=True)
print("LIVE_KIS=NOT_EXECUTED; PROD_DB=NOT_ACCESSED; IMAGE_RETAINED", flush=True)
PY
echo "RETAINED_TAG=$TAG"
echo "E1=PASS; E2_FAULT_INJECTION=NOT_RUN; LIVE_ACTIVATION=BLOCKED"
