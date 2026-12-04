#!/usr/bin/env bash
# MD08C5-E2: real Docker cleanup + injected uncertainty, synthetic only.
set -Eeuo pipefail
umask 077
TARGET=9de2d38f661d8e8876e77abd19d436f7fb264b15
test "$(id -un)" = ramza
test "$(hostname -s)" = ramzaminiserver
test "$(id -u):$(id -g)" = 1000:1000
test "$HOME" = /home/ramza
WORK="$(realpath -e "$1")"
E1="$(realpath -e "$2")"
case "$WORK" in "$HOME"/folio-sentry-preflight/md08c5e2.*) ;; *) exit 2;; esac
test "$E1" = "$HOME/folio-sentry-preflight/md08c5e1.hoZHi39a"
test "$(stat -c '%a:%u' "$WORK")" = "700:1000"
test "$(git -C "$WORK/repo" rev-parse "$TARGET^{commit}")" = "$TARGET"
grep -Fxq FOLIOSENTRY_MD08C5E1_SYNTHETIC_PASS "$E1/report.log"
BASE_TAG=foliosentry-md08c5e1:local-cb23a671fc226b760603bc3d515eba3c
BASE_IMAGE=sha256:0d6e1e620c967797a2853a1cfb8a4faccf4154b5181e032a1fd2e4ff9572dd52
exec > >(tee "$WORK/report.log") 2>&1
export GIT_OPTIONAL_LOCKS=0
unset DOCKER_HOST DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
D=(docker --host unix:///var/run/docker.sock)
PROD="$HOME/folio-sentry"
REG="$HOME/.local/state/folio-sentry-md08-watchdog"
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
snapshot > "$WORK/ops-before.txt"
finish() {
  local rc=$?
  trap - EXIT
  set +e
  snapshot > "$WORK/ops-after.txt"
  local snap_rc=$?
  if [ "$snap_rc" -ne 0 ] || ! cmp -s "$WORK/ops-before.txt" "$WORK/ops-after.txt"; then
    echo OPS_IDENTITY_CHECK=REVIEW_REQUIRED
    rc=1
  else
    echo OPS_IDENTITY_CHECK=UNCHANGED
  fi
  local residue
  residue="$("${D[@]}" ps -a --no-trunc --filter label=foliosentry.md08c4b=oneshot --format '{{.ID}}')"
  local query_rc=$?
  if [ "$query_rc" -ne 0 ] || [ -n "$residue" ]; then
    echo COLLECTOR_RESIDUAL=REVIEW_REQUIRED
    rc=1
  else
    echo COLLECTOR_RESIDUAL=NONE
  fi
  if [ -e "$REG/pending.json" ] || [ -L "$REG/pending.json" ]; then
    echo REAL_REGISTRY_PENDING=REVIEW_REQUIRED
    rc=1
  else
    echo REAL_REGISTRY_PENDING=ABSENT
  fi
  if [ "$rc" -eq 0 ]; then
    echo FOLIOSENTRY_MD08C5E2_FAULT_ACCEPTANCE_PASS
  else
    echo "FOLIOSENTRY_MD08C5E2_REVIEW_REQUIRED RC=$rc"
  fi
  echo "EVIDENCE=$WORK"
  exit "$rc"
}
trap finish EXIT
test "$(git -C "$PROD" rev-parse HEAD)" = 202d7749413962a7a5831fcbac899f92f2fdea60
changes="$(git -C "$PROD" status --porcelain --untracked-files=no)"
test -z "$changes"
test "$(realpath -e "$REG")" = "$REG"
test "$(stat -c '%a:%u' "$REG")" = "700:1000"
test ! -e "$REG/pending.json" && test ! -L "$REG/pending.json"
residue="$("${D[@]}" ps -a --filter label=foliosentry.md08c4b=oneshot -q)"
test -z "$residue"
test "$("${D[@]}" image inspect "$BASE_TAG" --format '{{.Id}}')" = "$BASE_IMAGE"
test "$("${D[@]}" image inspect "$BASE_TAG" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = "$TARGET"
mkdir -m 700 "$WORK/source" "$WORK/scratch" "$WORK/fault-registry" "$WORK/image-context"
(umask 022; git -C "$WORK/repo" archive "$TARGET" backend | tar -x -C "$WORK/source")
echo "TARGET=$TARGET BASE_IMAGE=$BASE_IMAGE WORK=$WORK"
"$E1/venv/bin/python" -I - "$WORK" "$TARGET" "$BASE_TAG" <<'PY'
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

work = Path(sys.argv[1])
revision, base_tag = sys.argv[2:]
sys.path.insert(0, str(work / "source/backend"))

from app import md08_c5d1_watchdog as watchdog
from app.md08_c4b_harness import prepare_scratch_workspace
from app.md08_c4b_oneshot import OneshotError, hold_common_launcher_flock
from app.md08_c5c2_host_admission import validate_host_admission
from app.md08_md06_observation_writer import default_systemctl_show
from app.md08_md06_ops_refresh import refresh_projection_and_observation, invalidate_ops_link

CID = re.compile(r"^[a-f0-9]{64}$")
parent = work / "scratch"
actual = watchdog._local_run
real_registry = watchdog._registry_root()
fault_registry = work / "fault-registry"

def must(args, timeout=5.0):
    p = actual(args, timeout)
    if p.returncode:
        raise RuntimeError("DOCKER_COMMAND_FAILED:" + args[0])
    return p.stdout.strip()

def check_absent(cid=None):
    ids = must(["ps", "-a", "--no-trunc", "--format", "{{.ID}}"]).splitlines()
    if any(not CID.fullmatch(x) for x in ids) or (cid and cid in ids):
        raise RuntimeError("CONTAINER_ABSENCE_UNVERIFIED")
    if must(["ps", "-a", "--no-trunc", "--filter",
             "label=foliosentry.md08c4b=oneshot", "--format", "{{.ID}}"]):
        raise RuntimeError("ONESHOT_RESIDUE")

def host_admission():
    now = datetime.now(timezone.utc)
    root, mounts, _ = prepare_scratch_workspace(parent, now=now)
    refresh_projection_and_observation(
        source_config_dir=root / "config", projection_dir=mounts.host_md06_ro,
        kis_shared_dir=mounts.host_kis_shared, lock_root=mounts.host_kis_shared,
        show=default_systemctl_show, now=now,
    )
    with hold_common_launcher_flock(mounts.host_md08_progress):
        result = validate_host_admission(
            mounts=mounts, run_budget_seconds=110.0, show=default_systemctl_show,
        )
    print("HOST_ADMISSION=READONLY_PASS", result.elapsed_seconds, flush=True)

def image_for(case):
    run_id = secrets.token_hex(16)
    tag = "foliosentry-md08c5e2:local-" + run_id
    # Metadata-only image derived from E1's exact local image. No RUN or pip.
    context = work / "image-context"
    dockerfile = context / "Dockerfile"
    dockerfile.write_text("FROM " + base_tag + "\n", encoding="utf-8")
    must(["build", "--network", "none", "--pull=false",
          "--label", "foliosentry.md08c4b=oneshot",
          "--label", "foliosentry.md08c4b.run_id=" + run_id,
          "--label", "foliosentry.md08c4b.policy=MD08C4B_ONESHOT_V1",
          "--label", "org.opencontainers.image.revision=" + revision,
          "-t", tag, str(context)], 120.0)
    image = must(["image", "inspect", tag, "--format", "{{.Id}}"])
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise RuntimeError("IMAGE_ID_INVALID")
    print("CASE_IMAGE", case, run_id, image, tag, flush=True)
    return run_id, image

def execute(run_id, image, runner):
    return watchdog.execute_supervised_synthetic(
        parent=parent, image_id=image, expected_revision=revision,
        run_id=run_id, hard_timeout_seconds=60.0, runner=runner,
    )

# A: replace attached start with a real detached start and inject a client
# timeout only after Docker confirms the container is alive. The supervisor
# must execute real ID-based force removal. This does not emulate daemon loss.
host_admission()
run_id, image = image_for("A")
capture = {}
def timeout_runner(args, timeout):
    if args[:2] == ["start", "-a"]:
        cid = args[2]
        if not CID.fullmatch(cid):
            raise RuntimeError("START_ID_INVALID")
        capture["cid"] = cid
        started = time.monotonic()
        proc = actual(["start", cid], min(timeout, 5.0))
        if proc.returncode:
            return proc
        left = timeout - (time.monotonic() - started)
        if left <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        state = actual(["container", "inspect", cid, "--format",
                        "{{.State.Running}} {{.State.Pid}}"], min(left, 5.0))
        if state.returncode:
            raise RuntimeError("LIVE_STATE_QUERY_FAILED")
        fields = state.stdout.split()
        if len(fields) != 2 or fields[0] != "true" or int(fields[1]) <= 1:
            raise RuntimeError("LIVE_CONTAINER_NOT_OBSERVED")
        pid = int(fields[1])
        membership = Path(f"/proc/{pid}/cgroup").read_text()
        entries = [line[3:] for line in membership.splitlines() if line.startswith("0::")]
        if len(entries) != 1 or not entries[0].startswith("/") or entries[0] == "/":
            raise RuntimeError("CGROUP_V2_MEMBERSHIP_UNVERIFIED")
        path = Path("/sys/fs/cgroup") / entries[0].lstrip("/")
        if not path.is_dir() or cid not in str(path):
            raise RuntimeError("CGROUP_IDENTITY_UNVERIFIED")
        # PID start time avoids mistaking an unrelated reused PID for residue.
        ticks = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        capture.update(cid=cid, pid=pid, ticks=ticks, cgroup=str(path))
        print("A_LIVE_CONTAINER", json.dumps(capture, sort_keys=True), flush=True)
        raise subprocess.TimeoutExpired(args, timeout)
    if args[:2] == ["rm", "-f"]:
        # Do not obstruct the supervisor's independently verified cleanup
        # if the diagnostic capture itself failed.
        if args[2] == capture.get("cid"):
            capture["force_rm"] = True
    return actual(args, timeout)

a = execute(run_id, image, timeout_runner)
print("A_RESULT", json.dumps(asdict(a), sort_keys=True), flush=True)
if not (a.reason == "MD08_C5D_DOCKER_TIMEOUT" and a.cleanup_verified
        and capture.get("force_rm") and "cgroup" in capture
        and a.container_id == capture.get("cid")):
    raise RuntimeError("A_FORCE_CLEANUP_NOT_VERIFIED")
check_absent(a.container_id)
pid_stat = Path(f"/proc/{capture['pid']}/stat")
try:
    live_ticks = pid_stat.read_text().rsplit(")", 1)[1].split()[19]
except FileNotFoundError:
    live_ticks = None
if live_ticks == capture["ticks"]:
    raise RuntimeError("A_PID_RESIDUAL")
cg = Path(capture["cgroup"])
if cg.exists():
    # Require the exact cgroup and any descendants to be empty.
    for member_file in cg.rglob("cgroup.procs"):
        if member_file.read_text().strip():
            raise RuntimeError("A_CGROUP_RESIDUAL")
if (real_registry / "pending.json").exists():
    raise RuntimeError("A_REAL_PENDING_RESIDUAL")
print("A=PASS ACTUAL_FORCE_RM=yes PID_GONE=yes CGROUP_EMPTY_OR_GONE=yes", flush=True)

# B: invalidate only the newly created scratch link after actual Docker create.
# The real pre-start guard must stop execution and remove the created container.
host_admission()
run_id, image = image_for("B")
seen = {"start": False, "invalidated": False}
def refresh_runner(args, timeout):
    if args[0] == "start":
        seen["start"] = True
        raise RuntimeError("STALE_SNAPSHOT_START_FORBIDDEN")
    p = actual(args, timeout)
    if args[0] == "create" and p.returncode == 0:
        # Always return the actual full create ID even if fault injection
        # fails; the supervisor must retain that identity for cleanup.
        try:
            bindings = [args[i+1] for i, value in enumerate(args[:-1]) if value == "--mount"]
            roots = [item.split("src=", 1)[1].split(",", 1)[0]
                     for item in bindings if ",dst=/run/kis-state," in item]
            if len(roots) != 1:
                raise RuntimeError("SCRATCH_MOUNT_IDENTITY_UNVERIFIED")
            kis = Path(roots[0]).resolve(strict=True)
            if parent not in kis.parents or kis.name != "kis-shared":
                raise RuntimeError("NOT_SCRATCH_STATE")
            invalidate_ops_link(kis)
            seen["invalidated"] = True
        except Exception:
            seen["injection_error"] = True
    return p
b = execute(run_id, image, refresh_runner)
print("B_RESULT", json.dumps(asdict(b), sort_keys=True), flush=True)
if not (seen["invalidated"] and not seen["start"] and b.cleanup_verified
        and "OPS_LINK_MISSING" in b.reason):
    raise RuntimeError("B_SNAPSHOT_RACE_NOT_VERIFIED")
check_absent(b.container_id)
print("B=PASS SNAPSHOT_INVALIDATED=yes START_BLOCKED=yes", flush=True)

# C: run a real synthetic collection, then inject ONLY a residual query error
# after real removal. Keep the ambiguous intent in a separate test registry.
# Do not change the actual per-user registry's pending state.
host_admission()
run_id, image = image_for("C")
watchdog._registry_root = lambda: fault_registry
seen = {"removed": False, "injected": False}
def residual_runner(args, timeout):
    if args[0] == "ps" and seen["removed"]:
        seen["injected"] = True
        return subprocess.CompletedProcess(args, 1, "", "synthetic query failure")
    p = actual(args, timeout)
    if args[0] == "rm" and p.returncode == 0:
        seen["removed"] = True
    return p
try:
    # Prevent simultaneous use of the real supervisor while C deliberately
    # routes the fault record to a separate test registry.
    with hold_common_launcher_flock(real_registry):
        watchdog._require_no_pending(real_registry / "pending.json")
        c = execute(run_id, image, residual_runner)
    print("C_RESULT", json.dumps(asdict(c), sort_keys=True), flush=True)
    pending = fault_registry / "pending.json"
    if not (seen["removed"] and seen["injected"] and not c.cleanup_verified
            and c.reason == "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
            and pending.is_file()):
        raise RuntimeError("C_UNRESOLVED_GUARD_NOT_VERIFIED")
    called = []
    def forbidden_runner(args, timeout):
        called.append(args)
        raise RuntimeError("UNRESOLVED_RUN_REACHED_DOCKER")
    other = work / "other-parent"
    other.mkdir(mode=0o700)
    try:
        watchdog.execute_supervised_synthetic(
            parent=other, image_id=image, expected_revision=revision,
            run_id=secrets.token_hex(16), runner=forbidden_runner,
        )
    except OneshotError as exc:
        if str(exc) != "MD08_C5D2_UNRESOLVED_RUN":
            raise
    else:
        raise RuntimeError("C_CROSS_RUN_NOT_BLOCKED")
    if called or not pending.is_file():
        raise RuntimeError("C_PENDING_NOT_PRESERVED")
finally:
    watchdog._registry_root = lambda: real_registry
check_absent(c.container_id)
print("C=PASS QUERY_FAILURE_INJECTED=yes CROSS_RUN_BLOCKED=yes TEST_PENDING_RETAINED=yes", flush=True)
print("FAULT_REGISTRY=" + str(fault_registry), flush=True)
print("LIVE_KIS=NOT_EXECUTED PROD_DB=NOT_ACCESSED DAEMON_OUTAGE=NOT_INJECTED", flush=True)
PY
echo "E2=PASS; LIVE_ACTIVATION=BLOCKED; IMAGES_AND_EVIDENCE_RETAINED"
