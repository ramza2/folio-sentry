"""MiniPC-only, disposable synthetic rehearsal. NOT the hosted CI protocol.

No production DB connection, KIS credentials/API, live collector, or activation.
Default is read-only preflight; execution needs a separate exact confirmation.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
# Permit the reviewed sibling helper even under python -I; never use PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from md08f4c2_recovery_contract import abandonment_record, never_started, ordered_intents
import md08f5b_approval_contract as approval_contract

BASE = "061078ac573cfcb78d35a10f15cf190d7314a090"
F4C2_BLOB = "438ac07f93198b5081fc6ed5af429a5403c09448"
OPS = "b7cc604858cf3bbff35167f1a553be01a1399e83"
BACKEND_IMAGE = "sha256:5bed37c00d4e555e46ce59e3efcb3347c1362196cb1c6ff3db4e4da01d6f16f2"
HOME = Path("/home/ramza")
OPERATING = HOME / "folio-sentry"
STATE = HOME / ".local/state/folio-sentry-f5b"
PROJECT = "foliosentry-prod"
RUN_LABEL = "org.foliosentry.md08f5b.run"
ROLE_LABEL = "org.foliosentry.md08f5b.role"
HEX = re.compile(r"[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{40}")
IMG = re.compile(r"sha256:[0-9a-f]{64}")
CONFIRM = "F5B_DISPOSABLE_SYNTHETIC_ONLY"
MIN_DISK = 2 * 1024**3
MIN_RAM_KIB = 2 * 1024**2
# Timer names are not derived from the templated collection service names.
# These pairs are pinned to ops/systemd and the MiniPC F5B1 diagnostic.
OPERATING_SCHEDULE = (
    ("foliosentry-collect@KR.service", "foliosentry-collect-kr.timer"),
    ("foliosentry-collect@US.service", "foliosentry-collect-us.timer"),
    ("foliosentry-backup.service", "foliosentry-backup.timer"),
)
# Keep the previous job guard for unexpected legacy timer names too.
LEGACY_COLLECTION_TIMERS = ("foliosentry-collect@KR.timer", "foliosentry-collect@US.timer")
MIN_TIMER_MARGIN_SECONDS = 600
UNIT_STATE_PROPERTIES = ("Id", "LoadState", "ActiveState", "SubState")
TIMER_PROPERTIES = UNIT_STATE_PROPERTIES + ("Unit", "NextElapseUSecRealtime")
FLAGS = {
    "FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED": "yes",
    "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED": "no",
    "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED": "no",
    "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED": "no",
    "FOLIOSENTRY_MD06_CONFLICT_RESOLUTION_ENABLED": "no",
}
PGDATA = "/var/lib/postgresql/data"
PG_USER = "folio_f5b"
PG_DB = "folio_f5b"
WORKER = "folio_f5b_writer"
FIXTURE_IMAGE_ROLES = ("postgres", "never-started", "synthetic-http")

# Runs only inside the fresh, network-none, nonroot Python container. This
# deliberately tests a synthetic loopback response, not the real HTTPS adapter.
HTTP_FIXTURE = r"""
import json, socket, threading, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
assert {n for _, n in socket.if_nameindex()} == {"lo"}
assert not __import__("os").path.exists("/var/run/docker.sock")
assert not __import__("os").path.exists("/run/docker.sock")
hits = []
payload = b'{"rt_cd":"0","output2":[{"stck_bsop_date":"20260102","stck_clpr":"100"}]}'
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass
    def do_GET(self):
        assert self.path == "/synthetic/daily"
        hits.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
with HTTPServer(("127.0.0.1", 0), Handler) as server:
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:%d/synthetic/daily" % server.server_port, timeout=3) as response:
        assert json.load(response) == json.loads(payload)
    thread.join(3)
    assert not thread.is_alive() and hits == ["/synthetic/daily"]
print("F5B_SYNTHETIC_LOOPBACK_GET=1")
"""


class Hold(RuntimeError):
    pass


# Only fixed command names and coarse error categories leave memory.
# Never retain raw argv, stdout, stderr, SQL, env, or traceback text.
def command_operation(args):
    args = list(args)
    if args[:3] == ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]:
        tail = args[3:]
        if not tail:
            return "DOCKER_UNKNOWN"
        verb = tail[0]
        if verb == "create" and tail[1:] == ["--help"]:
            return "DOCKER_CREATE_HELP"
        if verb == "exec" and len(tail) >= 5 and tail[1:3] == ["--user", "postgres"]:
            return {"psql": "DOCKER_EXEC_PSQL", "pg_isready": "DOCKER_EXEC_PG_ISREADY",
                    "cat": "DOCKER_EXEC_PID1"}.get(tail[4], "DOCKER_EXEC_OTHER")
        if verb in ("image", "container", "network") and tail[1:2] == ["inspect"]:
            return "DOCKER_" + verb.upper() + "_INSPECT"
        if verb in ("create", "start", "wait", "logs", "rm", "ps", "info", "version"):
            return "DOCKER_" + verb.upper()
        return "DOCKER_UNKNOWN"
    return {"/usr/bin/git": "GIT_QUERY", "/usr/bin/systemctl": "SYSTEMD_QUERY",
            "/usr/bin/date": "DATE_QUERY"}.get(args[0] if args else "", "UNKNOWN_COMMAND")


def error_category(stderr):
    # Classification is heuristic, not the original stderr. Never interpolate
    # a match, a raw line, a host path, or a SQLSTATE supplied by stderr.
    if not isinstance(stderr, str) or not stderr:
        return "NO_STDERR"
    text = stderr[:16384].lower()
    for phrase, category in (
        ("compression cannot be enabled when max file count is 1", "LOG_COMPRESSION_CONFLICT"),
        ("failed to initialize logging driver", "LOG_DRIVER_INIT_FAILED"),
        ("failed to initialize log driver", "LOG_DRIVER_INIT_FAILED"),
        ("unknown flag", "UNSUPPORTED_FLAG"), ("flag provided but not defined", "UNSUPPORTED_FLAG"),
        ("no such image", "IMAGE_MISSING"), ("no such container", "CONTAINER_MISSING"),
        ("password authentication failed", "PG_AUTH_REJECTED"),
        ("could not connect to server", "PG_CONNECTION"), ("connection refused", "CONNECTION_REFUSED"),
        ("no space left", "NO_SPACE"), ("out of memory", "OUT_OF_MEMORY"),
        ("read-only file system", "READONLY_FILESYSTEM"),
        ("permission denied", "PERMISSION_DENIED"), ("operation not permitted", "OPERATION_NOT_PERMITTED"),
        ("executable file not found", "EXECUTABLE_MISSING"), ("no such file or directory", "FILE_MISSING"),
        ("failed to create shim", "SHIM_CREATE_FAILED"), ("oci runtime", "OCI_RUNTIME_ERROR"),
        ("invalid mount config", "MOUNT_CONFIG_INVALID"), ("failed to mount", "MOUNT_FAILED"),
        ("exec format error", "EXEC_FORMAT_ERROR"), ("invalid argument", "INVALID_ARGUMENT"),
        ("conflict", "CONFLICT"), ("error:", "ERROR_REPORTED"),
    ):
        if phrase in text:
            return category
    return "UNCLASSIFIED_STDERR"


class CommandFailure(Hold):
    def __init__(self, code, operation, returncode, category):
        self.code, self.operation, self.category = code, operation, category
        self.returncode = returncode if type(returncode) is int and -255 <= returncode <= 255 else None
        # Keep original top-level codes (timer wrappers depend on them).
        super().__init__(code)

    def evidence(self):
        return {"code": self.code, "operation": self.operation,
                "returncode": self.returncode, "error_category": self.category}

# Contract codes, not arbitrary exception messages.
JOURNAL_HOLD_CODES = frozenset((
    "CANDIDATE_HEAD_OR_DIRTY",
    "CANDIDATE_ROOT_DRIFT",
    "CANDIDATE_SHA_REQUIRED",
    "CANDIDATE_WORKTREE_REQUIRED",
    "CLEANUP_UNKNOWN_OBJECT",
    "COMMAND_FAILED",
    "COMMAND_UNAVAILABLE_OR_TIMEOUT",
    "CREATE_RESULT_UNKNOWN",
    "DIAGNOSTIC_JOURNAL_INCOMPLETE",
    "DIAGNOSTIC_JOURNAL_ROOT_INVALID",
    "DIAGNOSTIC_JOURNAL_STAGE_INVALID",
    "DIAGNOSTIC_JOURNAL_LIMIT",
    "DIAGNOSTIC_JOURNAL_NAME_INVALID",
    "OPERATING_UNIT_IDENTITY_MISMATCH",
    "OPERATING_TIMER_UNKNOWN",
    "OPERATING_TIMER_TARGET_MISMATCH",
    "OPERATING_SERVICE_BUSY_OR_UNKNOWN",
    "DIAGNOSTIC_JOURNAL_WRITE_FAILED",
    "DOCKER_API_INCOMPATIBLE",
    "DOCKER_COMPATIBILITY_ONLY_BASELINE_DRIFT",
    "DOCKER_CREATE_FLAGS_UNSUPPORTED",
    "DOCKER_LOG_DRIVER_UNSUPPORTED",
    "DOCKER_LOG_POLICY_INVALID",
    "FIXTURE_LOG_CONFIG_MISMATCH",
    "DOCKER_NONE_NETWORK_UNSUPPORTED",
    "DOCKER_RESOURCE_CAPABILITIES_UNSUPPORTED",
    "DOCKER_VERSION_UNKNOWN",
    "DUPLICATE_FIXTURE_ROLE",
    "F4C2_HISTORICAL_PIN_DRIFT",
    "F5B_BUSY",
    "F5B_INCOMPLETE",
    "F5B_INTERRUPTED",
    "FIXTURE_BASELINE",
    "FIXTURE_DB_EXITED",
    "FIXTURE_DB_IDENTITY",
    "FIXTURE_DB_NOT_READY",
    "FIXTURE_DB_NOT_RUNNING",
    "FIXTURE_DEADLINE",
    "FIXTURE_FENCE",
    "FIXTURE_GLOBAL_RESIDUAL",
    "FIXTURE_IDENTITY_OR_POLICY",
    "FIXTURE_IMAGE_ID_REQUIRED",
    "FIXTURE_INTENT_DRIFT",
    "FIXTURE_INTENT_PRESENT",
    "FIXTURE_ISSUANCE",
    "FIXTURE_MAY_HAVE_STARTED",
    "FIXTURE_OWNER_MISMATCH",
    "FIXTURE_PENDING_RELEASED",
    "FIXTURE_PG17_REQUIRED",
    "FIXTURE_RECOVERY_DRIFT",
    "FIXTURE_REMOVE",
    "FIXTURE_REMOVE_UNKNOWN",
    "FIXTURE_RESIDUAL",
    "FIXTURE_RUN_ID_INVALID",
    "FIXTURE_SCOPE",
    "FIXTURE_STARTED",
    "FIXTURE_START_UNKNOWN",
    "FIXTURE_STEP_ORDER",
    "FIXTURE_UNEXPECTED_MOUNT",
    "FIXTURE_UNEXPECTED_NETWORK",
    "FIXTURE_WORKER_POLICY",
    "FIXTURE_WRITER_SESSION",
    "INCOMPATIBLE_ENVIRONMENT",
    "INSUFFICIENT_DISK",
    "INSUFFICIENT_MEMORY",
    "INVALID_CONTAINER_CENSUS",
    "INVALID_CONTAINER_ID",
    "LOCAL_DOCKER_SOCKET_REQUIRED",
    "LOCAL_IMAGE_MISSING",
    "MINIPC_IDENTITY_REQUIRED",
    "NEVER_STARTED_POLICY",
    "OPERATING_BACKEND_IMAGE_DRIFT",
    "OPERATING_BASELINE_DRIFT",
    "OPERATING_FLAG_DRIFT",
    "OPERATING_GIT_DRIFT",
    "OPERATING_IMAGE_INVALID",
    "OPERATING_JOBS_QUERY_FAILED",
    "OPERATING_JOBS_UNKNOWN",
    "OPERATING_JOB_PENDING",
    "OPERATING_NEXT_TIMER_UNKNOWN",
    "OPERATING_OBSERVATION_TIMEOUT",
    "OPERATING_PROGRESS_MOUNT_DRIFT",
    "OPERATING_SERVICE_DOWN",
    "OPERATING_SERVICE_NOT_UNIQUE",
    "OPERATING_SERVICE_UNHEALTHY",
    "OPERATING_TIMER_IMMINENT",
    "OPERATING_UNIT_PROPERTIES_UNKNOWN",
    "OPERATING_UNIT_QUERY_FAILED",
    "PRIOR_FAILURE_EVIDENCE_REQUIRES_REVIEW",
    "PRIOR_FIXTURE_REMAINS",
    "START_STATE_INVALID",
    "STATE_DIR_NOT_PRIVATE",
    "STATE_MISSING",
    "STATE_PARENT_INVALID",
    "SYNTHETIC_HTTP_EXIT",
    "SYNTHETIC_HTTP_RESULT",
    "UNEXPECTED_IMAGE_VOLUME",
    "UNKNOWN_FIXTURE_ROLE",
    "APPROVAL_REQUIRED",
    "APPROVAL_REGISTRY_INCOMPLETE",
    "APPROVAL_LEDGER_MISMATCH",
    "APPROVAL_ID_INVALID",
    "APPROVAL_ID_MISMATCH",
    "APPROVAL_RECORD_INVALID",
    "APPROVAL_RECORD_NAME_INVALID",
    "APPROVAL_CANDIDATE_SHA_INVALID",
    "APPROVAL_CANDIDATE_MISMATCH",
    "APPROVAL_EVIDENCE_DIGEST_INVALID",
    "APPROVAL_EVIDENCE_DIGEST_MISMATCH",
    "APPROVAL_EXPIRED",
    "APPROVAL_SCOPE_INVALID",
    "APPROVAL_RETRY_FORBIDDEN",
    "APPROVAL_ALREADY_CONSUMED",
    "APPROVAL_CONSUME_WRITE_FAILED",
    "APPROVAL_WITHOUT_EVIDENCE",
    "APPROVAL_BYPASS_FORBIDDEN",
    "APPROVAL_REGISTRY_INVALID",
    "APPROVAL_REGISTRY_UNKNOWN_ENTRY",
    "APPROVAL_CLOCK_INVALID",
    "APPROVAL_EXPIRY_INVALID",
    "EVIDENCE_SYMLINK_FORBIDDEN",
    "EVIDENCE_HARD_LINK_FORBIDDEN",
    "EVIDENCE_UNKNOWN_FILE_TYPE",
    "EVIDENCE_NAME_INVALID",
    "EVIDENCE_REVIEW_INVALID",
    "EVIDENCE_REVIEW_MISSING",
    "EVIDENCE_REVIEW_TAMPERED",
    "RESIDUAL_FIXTURE_AFTER_REVIEW",
))


def command_detail(exc):
    if isinstance(exc, CommandFailure):
        return exc.evidence()
    if isinstance(exc, Hold):
        # Only statically recognized guard codes are allowed in the journal.
        code = str(exc).split(" ", 1)[0]
        return {"code": code if code in JOURNAL_HOLD_CODES else "CONTRACT_HOLD"}
    return {"code": "UNEXPECTED_OR_INTERRUPTED"}


def need(ok, code):
    if not ok:
        raise Hold(code)


def approval_hold(exc):
    """Map approval-contract failures onto the F5B Hold surface."""
    if isinstance(exc, approval_contract.ApprovalHold):
        raise Hold(str(exc)) from None
    raise exc


def run(args, *, timeout=12, check=True):
    # Never inherit Docker contexts/credentials, PG/KIS vars or proxy settings.
    env = {
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LC_ALL": "C",
        "GIT_OPTIONAL_LOCKS": "0", "DOCKER_CONFIG": "/nonexistent",
        "XDG_RUNTIME_DIR": f"/run/user/{os.geteuid()}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.geteuid()}/bus",
    }
    try:
        p = subprocess.run(args, env=env, capture_output=True, text=True,
                           timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise CommandFailure("COMMAND_UNAVAILABLE_OR_TIMEOUT", command_operation(args),
                             None, "TIMEOUT") from None
    except OSError:
        raise CommandFailure("COMMAND_UNAVAILABLE_OR_TIMEOUT", command_operation(args),
                             None, "OS_ERROR") from None
    except UnicodeError:
        raise CommandFailure("COMMAND_UNAVAILABLE_OR_TIMEOUT", command_operation(args),
                             None, "OUTPUT_DECODE_ERROR") from None
    if check and p.returncode != 0:
        raise CommandFailure("COMMAND_FAILED", command_operation(args),
                             p.returncode, error_category(p.stderr))
    return p


def docker(*args, timeout=12):
    return run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", *args],
               timeout=timeout).stdout.strip()


def git(repo, *args):
    return run(["/usr/bin/git", "-C", str(repo), *args]).stdout.strip()


def ids(output):
    values = output.splitlines()
    need(len(set(values)) == len(values) and all(HEX.fullmatch(x) for x in values),
         "INVALID_CONTAINER_CENSUS")
    return values


def container_ids(*filters):
    argv = ["ps", "-a", "--no-trunc", "--format", "{{.ID}}"]
    for item in filters:
        argv += ["--filter", item]
    return ids(docker(*argv))


def one_inspect(cid, template):
    need(bool(HEX.fullmatch(cid)), "INVALID_CONTAINER_ID")
    return docker("container", "inspect", "--format", template, cid)


def operating_snapshot():
    need(git(OPERATING, "rev-parse", "HEAD") == OPS, "OPERATING_GIT_DRIFT")
    result = {}
    for service in ("backend", "db", "frontend"):
        found = container_ids("label=com.docker.compose.project=" + PROJECT,
                              "label=com.docker.compose.service=" + service)
        need(len(found) == 1, "OPERATING_SERVICE_NOT_UNIQUE")
        cid = found[0]
        image = one_inspect(cid, "{{.Image}}")
        need(bool(IMG.fullmatch(image)), "OPERATING_IMAGE_INVALID")
        facts = one_inspect(cid, "{{.State.Running}}|{{.State.StartedAt}}|{{.RestartCount}}")
        need(facts.startswith("true|"), "OPERATING_SERVICE_DOWN")
        if service in ("backend", "db"):
            need(one_inspect(cid, "{{.State.Health.Status}}") == "healthy",
                 "OPERATING_SERVICE_UNHEALTHY")
        result[service] = (cid, image, facts)
    cid = result["backend"][0]
    need(result["backend"][1] == BACKEND_IMAGE, "OPERATING_BACKEND_IMAGE_DRIFT")
    for key, expected in FLAGS.items():
        expr = '{{range .Config.Env}}{{if eq (index (split . "=") 0) "' + key + '"}}{{println .}}{{end}}{{end}}'
        need(one_inspect(cid, expr) == key + "=" + expected, "OPERATING_FLAG_DRIFT")
    # Filter mount fields only; do not read operating credentials or data.
    mounts = one_inspect(cid, '{{range .Mounts}}{{if eq .Destination "/run/md08-progress"}}{{println .Type .Source .RW}}{{end}}{{end}}')
    need(mounts == "bind /home/ramza/.local/state/folio-sentry/md08-progress false",
         "OPERATING_PROGRESS_MOUNT_DRIFT")
    return result


def check_candidate(repo, expected):
    need(bool(SHA.fullmatch(expected)), "CANDIDATE_SHA_REQUIRED")
    need(repo == repo.resolve() and repo.parent == HOME and
         repo.name.startswith("folio-sentry-f5b-") and repo != OPERATING,
         "CANDIDATE_WORKTREE_REQUIRED")
    need(git(repo, "rev-parse", "--show-toplevel") == str(repo), "CANDIDATE_ROOT_DRIFT")
    need(git(repo, "rev-parse", "HEAD") == expected and
         not git(repo, "status", "--porcelain", "--untracked-files=all"),
         "CANDIDATE_HEAD_OR_DIRTY")
    git(repo, "merge-base", "--is-ancestor", BASE, expected)
    need(git(repo, "rev-parse", BASE + ":backend/scripts/test_md08f4c2_partial_recovery_isolated_ci.py") == F4C2_BLOB,
         "F4C2_HISTORICAL_PIN_DRIFT")


def check_host():
    need(os.geteuid() != 0 and getpass.getuser() == "ramza" and
         __import__("pwd").getpwuid(os.geteuid()).pw_name == "ramza" and
         socket.gethostname().split(".")[0] == "ramzaminiserver",
         "MINIPC_IDENTITY_REQUIRED")
    need(stat.S_ISSOCK(Path("/var/run/docker.sock").stat().st_mode),
         "LOCAL_DOCKER_SOCKET_REQUIRED")
    need(not any(os.environ.get(k) for k in
                 ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "DOCKER_HOST", "DOCKER_CONTEXT")),
         "INCOMPATIBLE_ENVIRONMENT")


def observed_token(value):
    """Bound state diagnostics; never emit arbitrary subprocess output."""
    if value is None:
        return "MISSING"
    if value == "":
        return "EMPTY"
    if re.fullmatch(r"[A-Za-z0-9@_.:+-]{1,128}", value):
        return value
    return "UNRECOGNIZED"


def systemd_properties(unit, properties):
    # One named-property snapshot per unit (not several independent reads).
    # A missing key is handled by its specific state/target/schedule guard.
    try:
        output = run(["/usr/bin/systemctl", "--user", "show", "--all", "--no-pager",
                      unit, "--property=" + ",".join(properties)], timeout=3).stdout
    except Hold as exc:
        raise Hold("OPERATING_UNIT_QUERY_FAILED unit=" + unit +
                   " reason=" + observed_token(str(exc))) from None
    facts = {}
    for line in output.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        need(bool(sep) and key in properties and key not in facts,
             "OPERATING_UNIT_PROPERTIES_UNKNOWN unit=" + unit)
        facts[key] = value
    return facts


def require_unit_property(unit, facts, prop, expected, code):
    value = facts.get(prop)
    need(value == expected,
         code + " unit=" + unit + " property=" + prop + " expected=" +
         expected + " observed=" + observed_token(value))


def check_operating_jobs():
    try:
        jobs = run(["/usr/bin/systemctl", "--user", "list-jobs", "--no-legend",
                    "--plain", "--full", "--no-pager"], timeout=3).stdout
    except Hold as exc:
        raise Hold("OPERATING_JOBS_QUERY_FAILED reason=" +
                   observed_token(str(exc))) from None
    watched = tuple(unit for pair in OPERATING_SCHEDULE for unit in pair) + LEGACY_COLLECTION_TIMERS
    # Preserve previous conservative substring blocking, using complete names.
    for unit in watched:
        need(unit not in jobs, "OPERATING_JOB_PENDING unit=" + unit)
    for line in jobs.splitlines():
        if not line.strip() or line.strip() in ("No jobs running.", "0 jobs listed."):
            continue
        cols = line.split()
        need(len(cols) == 4 and cols[0].isascii() and cols[0].isdigit(),
             "OPERATING_JOBS_UNKNOWN")


def require_timer_margin(timer, due, now):
    need(due - now >= MIN_TIMER_MARGIN_SECONDS,
         "OPERATING_TIMER_IMMINENT unit=" + timer +
         " minimum_seconds=" + str(MIN_TIMER_MARGIN_SECONDS) +
         " observed_seconds=" + str(int(due - now)))


def quiet():
    until = time.monotonic() + 12
    check_operating_jobs()
    due_times = {}
    for service, timer in OPERATING_SCHEDULE:
        need(time.monotonic() < until,
             "OPERATING_OBSERVATION_TIMEOUT unit=" + service)
        service_facts = systemd_properties(service, UNIT_STATE_PROPERTIES)
        require_unit_property(service, service_facts, "Id", service,
                              "OPERATING_UNIT_IDENTITY_MISMATCH")
        for prop, expected in (("LoadState", "loaded"), ("ActiveState", "inactive"),
                               ("SubState", "dead")):
            require_unit_property(service, service_facts, prop, expected,
                                  "OPERATING_SERVICE_BUSY_OR_UNKNOWN")
        need(time.monotonic() < until,
             "OPERATING_OBSERVATION_TIMEOUT unit=" + timer)
        timer_facts = systemd_properties(timer, TIMER_PROPERTIES)
        require_unit_property(timer, timer_facts, "Id", timer,
                              "OPERATING_UNIT_IDENTITY_MISMATCH")
        for prop, expected in (("LoadState", "loaded"), ("ActiveState", "active"),
                               ("SubState", "waiting")):
            require_unit_property(timer, timer_facts, prop, expected,
                                  "OPERATING_TIMER_UNKNOWN")
        # systemd Timer.Unit is the live activation target, not merely a
        # guessed name from the unit file. Missing/empty/mismatch all hold.
        require_unit_property(timer, timer_facts, "Unit", service,
                              "OPERATING_TIMER_TARGET_MISMATCH")
        stamp = timer_facts.get("NextElapseUSecRealtime")
        need(stamp is not None and bool(re.fullmatch(
                 r"[A-Za-z]{3} [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8} [A-Za-z0-9+:-]+", stamp)),
             "OPERATING_NEXT_TIMER_UNKNOWN unit=" + timer +
             " property=NextElapseUSecRealtime")
        try:
            seconds = run(["/usr/bin/date", "--date", stamp, "+%s"]).stdout.strip()
        except Hold as exc:
            raise Hold("OPERATING_NEXT_TIMER_UNKNOWN unit=" + timer +
                       " reason=" + observed_token(str(exc))) from None
        need(bool(re.fullmatch(r"[0-9]{1,12}", seconds)),
             "OPERATING_NEXT_TIMER_UNKNOWN unit=" + timer + " reason=INVALID_EPOCH")
        due = int(seconds)
        require_timer_margin(timer, due, time.time())
        due_times[timer] = due
    # Recheck jobs after all snapshots and enforce the same 600s margin
    # against the final wall time; do not consume observation time from it.
    check_operating_jobs()
    need(time.monotonic() < until, "OPERATING_OBSERVATION_TIMEOUT")
    final_now = time.time()
    for timer, due in due_times.items():
        require_timer_margin(timer, due, final_now)


def resources():
    root = Path(docker("info", "--format", "{{.DockerRootDir}}"))
    need(root.is_absolute() and shutil.disk_usage(root).free >= MIN_DISK and
         shutil.disk_usage(HOME).free >= MIN_DISK, "INSUFFICIENT_DISK")
    match = re.search(r"^MemAvailable:\s+(\d+) kB$", Path("/proc/meminfo").read_text(), re.M)
    need(match is not None and int(match[1]) >= MIN_RAM_KIB, "INSUFFICIENT_MEMORY")


def image_volumes(image):
    need(bool(IMG.fullmatch(image)), "FIXTURE_IMAGE_ID_REQUIRED")
    need(docker("image", "inspect", "--format", "{{.Id}}", image) == image,
         "LOCAL_IMAGE_MISSING")
    return json.loads(docker("image", "inspect", "--format", "{{json .Config.Volumes}}", image)) or {}


# Conservative capability probe: no create/start/exec, not an actual run proof.
CREATE_FLAGS = frozenset((
    "--pull", "--name", "--label", "--network", "--ipc", "--restart",
    "--no-healthcheck", "--security-opt", "--cpus", "--pids-limit", "--memory",
    "--memory-swap", "--log-driver", "--log-opt", "--tmpfs", "--env",
    "--read-only", "--cap-drop", "--user", "--entrypoint",
))
MIN_DOCKER_API = (1, 41)


def docker_api_version(value):
    if re.fullmatch(r"[1-9][0-9]{0,2}\.[0-9]{1,3}", value):
        return tuple(map(int, value.split(".")))
    raise Hold("DOCKER_VERSION_UNKNOWN")


# Moby local defaults to compression, which requires more than one file.
LOG_DRIVER = "local"
LOG_OPTIONS = (("max-size", "1m"), ("max-file", "1"), ("compress", "false"))


def fixture_log_args():
    # Validate the exact option set, including duplicates, before approval
    # consumption and again when building each disposable container.
    need(LOG_DRIVER == "local" and len(LOG_OPTIONS) == 3 and
         dict(LOG_OPTIONS) == {"max-size": "1m", "max-file": "1", "compress": "false"},
         "DOCKER_LOG_POLICY_INVALID")
    args = ["--log-driver", LOG_DRIVER]
    for key, value in LOG_OPTIONS:
        args.extend(["--log-opt", f"{key}={value}"])
    return args


def docker_compatibility():
    fixture_log_args()
    facts = docker("version", "--format",
                   "{{.Client.APIVersion}}|{{.Server.APIVersion}}|{{.Server.MinAPIVersion}}", timeout=5)
    parts = facts.split("|")
    need(len(parts) == 3, "DOCKER_VERSION_UNKNOWN")
    client, server, minimum = (docker_api_version(x) for x in parts)
    need(min(client, server) >= MIN_DOCKER_API and
         minimum <= min(client, server), "DOCKER_API_INCOMPATIBLE")
    help_text = docker("create", "--help", timeout=5)
    flags = set(re.findall(r"(?m)^[ \t]*(?:-[A-Za-z0-9],[ \t]*)?(--[a-z][a-z0-9-]*)(?=[ \t]|$)",
                           help_text))
    missing = sorted(CREATE_FLAGS - flags)
    # Only fixed required flag names, never CLI help text.
    need(not missing, "DOCKER_CREATE_FLAGS_UNSUPPORTED missing=" + ",".join(missing))
    fields = docker("info", "--format",
                    "{{.OSType}}|{{.MemoryLimit}}|{{.SwapLimit}}|{{.CPUCfsPeriod}}|{{.CPUCfsQuota}}|{{.PidsLimit}}",
                    timeout=5)
    required = ("memory", "swap", "cpu_period", "cpu_quota", "pids")
    platform, sep, rest = fields.partition("|")
    need(sep and platform == "linux", "DOCKER_API_INCOMPATIBLE")
    observed = rest.split("|")
    unavailable = [name for index, name in enumerate(required)
                   if index >= len(observed) or observed[index] != "true"]
    need(len(observed) == len(required) and not unavailable,
         "DOCKER_RESOURCE_CAPABILITIES_UNSUPPORTED missing=" + ",".join(unavailable))
    try:
        log_drivers = json.loads(docker("info", "--format", "{{json .Plugins.Log}}", timeout=5))
    except json.JSONDecodeError:
        raise Hold("DOCKER_LOG_DRIVER_UNSUPPORTED") from None
    need(isinstance(log_drivers, list) and all(isinstance(x, str) for x in log_drivers)
         and "local" in log_drivers, "DOCKER_LOG_DRIVER_UNSUPPORTED")
    need(docker("network", "inspect", "--format", "{{.Name}}|{{.Driver}}|{{.Scope}}", "none", timeout=5)
         == "none|null|local", "DOCKER_NONE_NETWORK_UNSUPPORTED")
    print("F5B_DOCKER_COMPATIBILITY_CHECKS=PASS", flush=True)


def check_fixture_images(before):
    need(set(image_volumes(before["db"][1])) <= {PGDATA} and
         not image_volumes(before["backend"][1]), "UNEXPECTED_IMAGE_VOLUME")


def compatibility_only(repo, expected):
    # Historical evidence may remain. This mode never enumerates, modifies,
    # releases or bypasses it for execution; no state directory is created.
    check_host()
    check_candidate(repo, expected)
    before = operating_snapshot()
    need(not container_ids("label=" + RUN_LABEL), "PRIOR_FIXTURE_REMAINS")
    try:
        check_fixture_images(before)
        docker_compatibility()
    finally:
        need(operating_snapshot() == before and not container_ids("label=" + RUN_LABEL),
             "DOCKER_COMPATIBILITY_ONLY_BASELINE_DRIFT")


def preflight(repo, expected, *, require_empty_evidence=True):
    check_host()
    check_candidate(repo, expected)
    before = operating_snapshot()
    need(not container_ids("label=" + RUN_LABEL), "PRIOR_FIXTURE_REMAINS")
    if STATE.exists() or STATE.is_symlink():
        st = STATE.lstat()
        need(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and
             stat.S_IMODE(st.st_mode) == 0o700, "STATE_DIR_NOT_PRIVATE")
        try:
            if require_empty_evidence:
                approval_contract.require_no_unreviewed_evidence(STATE)
            else:
                # Still reject symlinks / unknown types / corrupt registry.
                approval_contract.inspect_state_layout(STATE)
        except approval_contract.ApprovalHold as exc:
            approval_hold(exc)
    check_fixture_images(before)
    resources()
    docker_compatibility()
    quiet()
    return before


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_once(root, name, value, *, expected_root=None):
    need(name == Path(name).name and name not in ("", ".", ".."),
         "DIAGNOSTIC_JOURNAL_NAME_INVALID")
    path = root / name
    data = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(dfd)
        need(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700
             and (expected_root is None or (st.st_dev, st.st_ino, st.st_uid) == expected_root),
             "DIAGNOSTIC_JOURNAL_ROOT_INVALID")
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=dfd)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return path


DIAGNOSTIC_STAGES = frozenset((
    "PG_CREATE", "PG_START", "PG_READY_PROBE", "PG_SOCKET_IDENTITY", "PG_VERSION",
    "PG_BASELINE_SCHEMA", "PG_BASELINE_READBACK", "SYNTHETIC_PENDING_RECORD",
    "SCOPE_ISSUANCE", "SCOPE_READBACK", "NEVER_STARTED_CREATE", "RECOVERY_PLAN",
    "ROLE_FENCE", "NEVER_STARTED_REMOVE", "SCOPE_DELETE_READBACK", "ABANDONMENT_RECORD",
    "HTTP_CREATE", "HTTP_START", "HTTP_WAIT", "HTTP_VERIFY",
    "CLEANUP_FIXTURES", "FINAL_GUARDS",
))
MAX_DIAGNOSTIC_RECORDS = 128


class DiagnosticJournal:
    """One new private fixture root, write-once stages; no retained-run edits."""

    def __init__(self, root, run_id):
        self.root, self.run_id = root, run_id
        st = root.lstat()
        need(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and
             stat.S_IMODE(st.st_mode) == 0o700 and root.resolve() == root,
             "DIAGNOSTIC_JOURNAL_ROOT_INVALID")
        self.identity = (st.st_dev, st.st_ino, st.st_uid)
        self.sequence = 0
        self.broken = False

    def check_root(self):
        st = self.root.lstat()
        need(stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700 and
             (st.st_dev, st.st_ino, st.st_uid) == self.identity and
             self.root.resolve() == self.root, "DIAGNOSTIC_JOURNAL_ROOT_INVALID")

    def record(self, stage, status, detail=None):
        need(stage in DIAGNOSTIC_STAGES and status in ("BEGIN", "PASS", "HOLD"),
             "DIAGNOSTIC_JOURNAL_STAGE_INVALID")
        self.check_root()
        self.sequence += 1
        need(self.sequence <= MAX_DIAGNOSTIC_RECORDS, "DIAGNOSTIC_JOURNAL_LIMIT")
        value = {"schema": "F5B2_R2_STAGE_V1", "run_id": self.run_id,
                 "sequence": self.sequence, "stage": stage, "status": status}
        if detail is not None:
            value["error"] = detail
        write_once(self.root, f"diagnostic-{self.sequence:04d}.json", value,
                   expected_root=self.identity)

    def _record(self, stage, status, detail=None, *, best_effort=False):
        try:
            self.record(stage, status, detail)
        except Exception:
            self.broken = True
            print("F5B_DIAGNOSTIC_JOURNAL_WRITE_FAILED stage=" + stage, flush=True)
            if not best_effort:
                raise Hold("DIAGNOSTIC_JOURNAL_WRITE_FAILED") from None

    @contextmanager
    def phase(self, stage, *, cleanup=False):
        # A failed intent write prevents ordinary fixture mutation. Cleanup
        # must still attempt exact-ID recovery even if diagnostic I/O failed.
        self._record(stage, "BEGIN", best_effort=cleanup)
        try:
            yield
        except BaseException as exc:
            detail = command_detail(exc)
            self._record(stage, "HOLD", detail, best_effort=True)
            print("F5B_STAGE_HOLD=" + stage + " " +
                  json.dumps(detail, sort_keys=True, separators=(",", ":")), flush=True)
            raise
        else:
            self._record(stage, "PASS", best_effort=cleanup)


class Fixtures:
    def __init__(self, root, run_id, before):
        need(bool(re.fullmatch(r"[0-9a-f]{24}", run_id)), "FIXTURE_RUN_ID_INVALID")
        self.root, self.run_id, self.before = root, run_id, before
        self.specs = {}
        self.before_create = None
        self.journal = DiagnosticJournal(root, run_id)
        self.deadline = time.monotonic() + 180

    def check_time(self):
        need(time.monotonic() < self.deadline, "FIXTURE_DEADLINE")

    def inventory(self):
        return container_ids("label=" + RUN_LABEL + "=" + self.run_id)

    def spec(self, role):
        need(role in FIXTURE_IMAGE_ROLES, "UNKNOWN_FIXTURE_ROLE")
        return {
            "name": "foliosentry-f5b-" + self.run_id + "-" + role,
            "image": self.before["db" if role == "postgres" else "backend"][1],
            "tmpfs": {PGDATA: "rw,nosuid,nodev,size=128m"} if role == "postgres"
                     else {"/tmp": "rw,nosuid,nodev,noexec,size=8m"},
        }

    def inspect(self, cid, role, *, cleanup=False):
        spec = self.specs[role]
        # Check exact nonsecret ownership facts before full fixture inspect.
        owner = one_inspect(cid, '{{.Id}}|{{.Name}}|{{.Image}}|{{index .Config.Labels "' +
                            RUN_LABEL + '"}}|{{index .Config.Labels "' + ROLE_LABEL + '"}}')
        need(owner == "|".join((cid, "/" + spec["name"], spec["image"], self.run_id, role)),
             "FIXTURE_OWNER_MISMATCH")
        item = json.loads(one_inspect(cid, "{{json .}}"))
        host, cfg = item["HostConfig"], item["Config"]
        labels = cfg.get("Labels") or {}
        need(item["Id"] == cid and item["Name"] == "/" + spec["name"] and
             item["Image"] == spec["image"] and labels.get(RUN_LABEL) == self.run_id and
             labels.get(ROLE_LABEL) == role and labels.get("traefik.enable") == "false" and
             "com.docker.compose.project" not in labels and
             host["NetworkMode"] == "none" and not host.get("Privileged") and
             not host.get("Binds") and not host.get("PortBindings") and
             not host.get("PublishAllPorts") and not host.get("Devices") and
             not host.get("DeviceRequests") and host.get("PidMode") != "host" and
             host.get("IpcMode") == "private" and
             host.get("RestartPolicy", {}).get("Name") == "no" and
             host.get("Tmpfs") == spec["tmpfs"] and
             host.get("Memory") == (384 if role == "postgres" else 96) * 1024**2 and
             host.get("NanoCpus") == 500_000_000 and host.get("PidsLimit") == 64 and
             any(s in ("no-new-privileges", "no-new-privileges=true")
                 for s in host.get("SecurityOpt") or []), "FIXTURE_IDENTITY_OR_POLICY")
        need(all(m.get("Type") == "tmpfs" and m.get("Destination") in spec["tmpfs"]
                 for m in item.get("Mounts") or []), "FIXTURE_UNEXPECTED_MOUNT")
        need(set(item["NetworkSettings"].get("Networks") or {}) <= {"none"},
             "FIXTURE_UNEXPECTED_NETWORK")
        if role != "postgres":
            need(cfg.get("User") == "65534:65534" and host.get("ReadonlyRootfs") is True and
                 "ALL" in (host.get("CapDrop") or []) and cfg.get("Entrypoint") == ["python"] and
                 cfg.get("Cmd") == ["-I", "-B", "-c", HTTP_FIXTURE], "FIXTURE_WORKER_POLICY")
        # A log mismatch blocks use. Cleanup still requires every ownership
        # and isolation check above, including the full ID on both passes.
        if not cleanup:
            need(host.get("LogConfig") == {"Type": LOG_DRIVER, "Config": dict(LOG_OPTIONS)},
                 "FIXTURE_LOG_CONFIG_MISMATCH")
        return item

    def create(self, role):
        log_args = fixture_log_args()
        self.check_time()
        quiet()
        self.check_time()
        need(role not in self.specs, "DUPLICATE_FIXTURE_ROLE")
        spec = self.spec(role)
        # Journal planned identity before create, including possible lost response.
        write_once(self.root, role + "-planned.json", spec)
        self.specs[role] = spec
        argv = ["create", "--pull=never", "--name", spec["name"],
                "--label", RUN_LABEL + "=" + self.run_id, "--label", ROLE_LABEL + "=" + role,
                "--label", "traefik.enable=false", "--network", "none", "--ipc", "private",
                "--restart", "no", "--no-healthcheck", "--security-opt", "no-new-privileges=true",
                "--cpus", "0.5", "--pids-limit", "64",
                "--memory", "384m" if role == "postgres" else "96m",
                "--memory-swap", "384m" if role == "postgres" else "96m",
                *log_args]
        for path, opts in spec["tmpfs"].items():
            argv += ["--tmpfs", path + ":" + opts]
        if role == "postgres":
            argv += ["--env", "POSTGRES_USER=" + PG_USER, "--env", "POSTGRES_DB=" + PG_DB,
                     "--env", "POSTGRES_PASSWORD=synthetic-fixture-only",
                     "--env", "PGDATA=" + PGDATA, spec["image"]]
        else:
            argv += ["--read-only", "--cap-drop", "ALL", "--user", "65534:65534",
                     "--entrypoint", "python", spec["image"], "-I", "-B", "-c", HTTP_FIXTURE]
        if self.before_create is not None:
            self.journal.check_root()
            self.before_create()
            self.check_time()
        cid = docker(*argv, timeout=20)
        need(bool(HEX.fullmatch(cid)) and cid in self.inventory(), "CREATE_RESULT_UNKNOWN")
        need(never_started(self.inspect(cid, role)["State"]), "FIXTURE_MAY_HAVE_STARTED")
        return cid

    def start(self, cid, role):
        self.check_time()
        quiet()
        self.check_time()
        need(never_started(self.inspect(cid, role)["State"]), "START_STATE_INVALID")
        need(role != "never-started", "NEVER_STARTED_POLICY")
        need(docker("start", cid) == cid, "FIXTURE_START_UNKNOWN")

    def sql(self, cid, statement):
        self.check_time()
        need(self.inspect(cid, "postgres")["State"]["Running"] is True, "FIXTURE_DB_NOT_RUNNING")
        # Execute only against the proven disposable network-none PG image,
        # explicitly via its own Unix socket, not a host or operating DB URL.
        return docker("exec", "--user", "postgres", cid, "psql", "-X", "-w", "-At",
                      "-v", "ON_ERROR_STOP=1", "-h", "/var/run/postgresql",
                      "-U", PG_USER, "-d", PG_DB, "-c", statement, timeout=10)

    def wait_db(self, cid):
        with self.journal.phase("PG_READY_PROBE"):
            until = min(self.deadline, time.monotonic() + 45)
            last_rc = None
            while time.monotonic() < until:
                need(self.inspect(cid, "postgres")["State"]["Running"] is True,
                     "FIXTURE_DB_EXITED")
                ready = run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
                             "exec", "--user", "postgres", cid, "pg_isready", "-q", "-h",
                             "/var/run/postgresql", "-U", PG_USER, "-d", PG_DB], check=False)
                last_rc = ready.returncode
                # pg_isready 1/2 can be ordinary rejection/no response. Exit 3
                # (invalid/no attempt) or Docker exec failures are not readiness
                # retries and must be retained as a checked command failure.
                if last_rc not in (0, 1, 2):
                    raise CommandFailure("COMMAND_FAILED", "DOCKER_EXEC_PG_ISREADY",
                                         last_rc, error_category(ready.stderr))
                # Transient readiness nonzero is expected; never retry a failed
                # checked create/start/SQL command or mislabel it as readiness.
                if ready.returncode == 0 and docker("exec", "--user", "postgres", cid,
                                                   "cat", "/proc/1/comm") == "postgres":
                    break
                time.sleep(1)
            else:
                raise CommandFailure("FIXTURE_DB_NOT_READY", "DOCKER_EXEC_PG_ISREADY",
                                     last_rc, "READINESS_DEADLINE")
        with self.journal.phase("PG_SOCKET_IDENTITY"):
            need(self.sql(cid, "SELECT current_database()||'|'||current_user||'|'||"
                               "(inet_server_addr() IS NULL)::text;") == PG_DB + "|" + PG_USER + "|true",
                 "FIXTURE_DB_IDENTITY")
        with self.journal.phase("PG_VERSION"):
            version = self.sql(cid, "SHOW server_version_num;")
            need(version.isdigit() and 170000 <= int(version) < 180000, "FIXTURE_PG17_REQUIRED")

    def cleanup(self):
        # Discover only this exact unguessable run label. Never prune, remove
        # by name alone, kill an unknown object, or touch earlier run labels.
        by_role = {}
        for cid in self.inventory():
            role = one_inspect(cid, '{{index .Config.Labels "' + ROLE_LABEL + '"}}')
            need(role in self.specs and role not in by_role, "CLEANUP_UNKNOWN_OBJECT")
            self.inspect(cid, role, cleanup=True)
            by_role[role] = cid
        for role, cid in by_role.items():
            self.inspect(cid, role, cleanup=True)
            need(docker("rm", "-f", cid, timeout=20) == cid, "FIXTURE_REMOVE_UNKNOWN")
        need(not self.inventory(), "FIXTURE_RESIDUAL")

    def recovery_intents(self, plan_hash):
        states = []
        for name in ("remove-intent.json", "scope-intent.json", "files-intent.json"):
            path = self.root / name
            exists = path.exists() or path.is_symlink()
            if exists:
                st = path.lstat()
                need(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and
                     stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1 and
                     st.st_size <= 256 and json.loads(path.read_text()) == {"plan_sha256": plan_hash},
                     "FIXTURE_INTENT_DRIFT")
            states.append(exists)
        need(ordered_intents(*states), "FIXTURE_STEP_ORDER")
        return tuple(states)

    def exercise(self):
        with self.journal.phase("PG_CREATE"):
            db = self.create("postgres")
        with self.journal.phase("PG_START"):
            self.start(db, "postgres")
        self.wait_db(db)
        with self.journal.phase("PG_BASELINE_SCHEMA"):
            quiet()
            self.sql(db, f"CREATE TABLE f5b_baseline (id integer PRIMARY KEY); INSERT INTO f5b_baseline VALUES (1);"
                         f"CREATE TABLE f5b_scope (run_id text PRIMARY KEY); CREATE ROLE {WORKER} NOLOGIN NOINHERIT")
        with self.journal.phase("PG_BASELINE_READBACK"):
            need(self.sql(db, "SELECT count(*) FROM f5b_baseline;") == "1", "FIXTURE_BASELINE")
        with self.journal.phase("SYNTHETIC_PENDING_RECORD"):
            pending = write_once(self.root, "pending.json", {"run_id": self.run_id, "synthetic_only": True})
            pending_hash = digest(pending)
            # F4C2's partial-issuance and never-started boundary, with a separate
            # synthetic schema and no use of the actual MD08 approval registry.
        with self.journal.phase("SCOPE_ISSUANCE"):
            quiet()
            self.sql(db, f"BEGIN; INSERT INTO f5b_scope VALUES ('{self.run_id}'); "
                         f"ALTER ROLE {WORKER} LOGIN PASSWORD 'synthetic-fixture-only'; COMMIT;")
        with self.journal.phase("SCOPE_READBACK"):
            need(self.sql(db, f"SELECT rolcanlogin::text||'|'||(rolpassword IS NULL)::text "
                              f"FROM pg_authid WHERE rolname='{WORKER}';") == "true|false", "FIXTURE_ISSUANCE")
            need(self.sql(db, "SELECT run_id FROM f5b_scope;") == self.run_id, "FIXTURE_SCOPE")
            idle = f"SELECT count(*) FROM pg_stat_activity WHERE usename='{WORKER}';"
            need(self.sql(db, idle) == "0", "FIXTURE_WRITER_SESSION")
        with self.journal.phase("NEVER_STARTED_CREATE"):
            child = self.create("never-started")
            need(never_started(self.inspect(child, "never-started")["State"]), "FIXTURE_STARTED")
        with self.journal.phase("RECOVERY_PLAN"):
            plan = write_once(self.root, "recovery-plan.json", {"run_id": self.run_id,
                              "pending_sha256": pending_hash, "container_id": child})
            plan_hash = digest(plan)
            need(self.recovery_intents(plan_hash) == (False, False, False), "FIXTURE_INTENT_PRESENT")
        with self.journal.phase("ROLE_FENCE"):
            quiet()
            self.sql(db, f"ALTER ROLE {WORKER} NOLOGIN PASSWORD NULL;")
            need(self.sql(db, f"SELECT rolcanlogin::text||'|'||(rolpassword IS NULL)::text "
                              f"FROM pg_authid WHERE rolname='{WORKER}';") == "false|true", "FIXTURE_FENCE")
        with self.journal.phase("NEVER_STARTED_REMOVE"):
            write_once(self.root, "remove-intent.json", {"plan_sha256": plan_hash})
            need(self.recovery_intents(plan_hash) == (True, False, False), "FIXTURE_STEP_ORDER")
            need(never_started(self.inspect(child, "never-started")["State"]), "FIXTURE_STARTED")
            need(docker("rm", child) == child and child not in self.inventory(), "FIXTURE_REMOVE")
        with self.journal.phase("SCOPE_DELETE_READBACK"):
            write_once(self.root, "scope-intent.json", {"plan_sha256": plan_hash})
            need(self.recovery_intents(plan_hash) == (True, True, False), "FIXTURE_STEP_ORDER")
            self.sql(db, f"DELETE FROM f5b_scope WHERE run_id='{self.run_id}';")
            need(self.sql(db, "SELECT count(*) FROM f5b_scope;") == "0" and
                 self.sql(db, "SELECT count(*) FROM f5b_baseline;") == "1" and
                 self.sql(db, idle) == "0" and digest(pending) == pending_hash, "FIXTURE_RECOVERY_DRIFT")
        with self.journal.phase("ABANDONMENT_RECORD"):
            # No real pending release. The receipt-bound abandonment contract is
            # exercised as a pure record, not used as operational authority.
            receipt = write_once(self.root, "receipt.json", {"plan_sha256": plan_hash,
                                 "never_started": True, "automatic_retry_allowed": False})
            record = abandonment_record(self.run_id, pending_hash, digest(receipt))
            write_once(self.root, "synthetic-abandonment-record.json", record)
            need(digest(pending) == pending_hash, "FIXTURE_PENDING_RELEASED")
        print("F5B_SYNTHETIC_PG17_FENCE_AND_NEVER_STARTED_PASS", flush=True)
        with self.journal.phase("HTTP_CREATE"):
            http = self.create("synthetic-http")
        with self.journal.phase("HTTP_START"):
            self.start(http, "synthetic-http")
        with self.journal.phase("HTTP_WAIT"):
            need(docker("wait", http, timeout=15) == "0", "SYNTHETIC_HTTP_EXIT")
        with self.journal.phase("HTTP_VERIFY"):
            item = self.inspect(http, "synthetic-http")
            need(item["State"]["Status"] == "exited" and item["State"]["ExitCode"] == 0 and
                 docker("logs", http) == "F5B_SYNTHETIC_LOOPBACK_GET=1", "SYNTHETIC_HTTP_RESULT")
        print("F5B_SYNTHETIC_LOOPBACK_GET=1", flush=True)


def state_lock():
    need(STATE.parent.resolve() == STATE.parent and STATE.parent.is_dir(), "STATE_PARENT_INVALID")
    try:
        STATE.mkdir(mode=0o700)
    except FileExistsError:
        pass
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        need(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700,
             "STATE_DIR_NOT_PRIVATE")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Hold("F5B_BUSY") from None
        return fd
    except BaseException:
        os.close(fd)
        raise


def print_evidence_digest():
    """Readonly evidence digest for operator review. No flock/consume/Docker."""
    try:
        entries, digest = approval_contract.inspect_state_layout(STATE)
    except approval_contract.ApprovalHold as exc:
        approval_hold(exc)
    require_history(entries)
    print("F5B_REVIEWED_EVIDENCE_DIGEST=" + digest)
    print("F5B_REVIEWED_EVIDENCE_COUNT=" + str(len(entries)))


# F5B2-R1 original plan, independently verified in R3. Never learn a new
# baseline from the same directory whose integrity is being checked.
HISTORY_SHA256 = "7505763704b997bdd7eba6ad74213e31e30a89ecaab9c65a165730614143321c"


def require_history(entries):
    root = next((e for e in entries if e["path"] == "f5b-d_il51tm"), None)
    need(root and root["kind"] == "dir" and root["mode"] == 0o700 and
         len(root["children"]) == 1, "EVIDENCE_REVIEW_MISSING")
    plan = root["children"][0]
    need(plan["path"] == "f5b-d_il51tm/postgres-planned.json" and
         plan["kind"] == "file" and plan["mode"] == 0o600 and
         plan["sha256"] == HISTORY_SHA256, "EVIDENCE_REVIEW_TAMPERED")


def verify_admission(fd, consumed, active_root=None, *, launching=False):
    need(os.path.samestat(os.fstat(fd), STATE.lstat()), "STATE_DIR_NOT_PRIVATE")
    try:
        entries, digest = approval_contract.inspect_state_layout(STATE, active_root=active_root)
        need(entries == consumed["reviewed_entries"] and
             digest == consumed["reviewed_evidence_digest"], "EVIDENCE_REVIEW_TAMPERED")
        require_history(entries)
        aid = consumed["approval_id"]
        path = approval_contract.consumed_path(STATE, aid)
        need(path.is_file() and approval_contract.read_record(path) == consumed,
             "APPROVAL_LEDGER_MISMATCH")
        if launching:
            approval_contract.assert_approval_matches(
                approval=approval_contract.load_issued_approval(STATE, aid),
                candidate_sha=consumed["candidate_sha"], evidence_digest=digest)
    except approval_contract.ApprovalHold as exc:
        approval_hold(exc)


def consume_prior_evidence_approval(expected, approval_id):
    """Under flock: require and consume one reviewed approval before Docker."""
    try:
        entries, _digest = approval_contract.inspect_state_layout(STATE)
    except approval_contract.ApprovalHold as exc:
        approval_hold(exc)
    need(approval_id is not None, "APPROVAL_REQUIRED")
    need(entries, "EVIDENCE_REVIEW_MISSING")
    need(not container_ids("label=" + RUN_LABEL), "RESIDUAL_FIXTURE_AFTER_REVIEW")
    try:
        issued = approval_contract.load_issued_approval(STATE, approval_id)
        approval_contract.assert_approval_matches(
            approval=issued, candidate_sha=expected, evidence_digest=_digest)
        require_history(entries)
        record = approval_contract.consume_approval(
            state=STATE, approval_id=approval_id, candidate_sha=expected)
    except approval_contract.ApprovalHold as exc:
        approval_hold(exc)
    print("F5B_APPROVAL_CONSUMED=" + approval_id, flush=True)
    print("F5B_REVIEWED_EVIDENCE_DIGEST=" + record["reviewed_evidence_digest"],
          flush=True)
    return record


def execute(repo, expected, approval_id=None):
    # Never infer permission from missing history or a newly empty state.
    need(approval_id is not None, "APPROVAL_REQUIRED")
    before = preflight(repo, expected, require_empty_evidence=False)
    need(STATE.is_dir(), "STATE_MISSING")
    fd = state_lock()
    root = None
    fixture = None
    passed = False
    cleaned = False
    consumed = None
    try:
        # Re-check emptiness/approval under the exclusive lock. Consumption is
        # durable before mkdtemp/Docker so crash after consume cannot reuse.
        consumed = consume_prior_evidence_approval(expected, approval_id)
        need(preflight(repo, expected, require_empty_evidence=False) == before,
             "OPERATING_BASELINE_DRIFT")
        verify_admission(fd, consumed, launching=True)
        root = Path(tempfile.mkdtemp(prefix="f5b-", dir=STATE))
        run_id = secrets.token_hex(12)
        print("F5B_RUN_ID=" + run_id, flush=True)
        print("F5B_EVIDENCE_DIR=" + str(root), flush=True)
        fixture = Fixtures(root, run_id, before)
        fixture.before_create = lambda: verify_admission(fd, consumed, root, launching=True)
        fixture.before_create()
        fixture.exercise()
        passed = True
    finally:
        try:
            if fixture is not None:
                with fixture.journal.phase("CLEANUP_FIXTURES", cleanup=True):
                    fixture.cleanup()
                    cleaned = True
                with fixture.journal.phase("FINAL_GUARDS", cleanup=True):
                    need(not container_ids("label=" + RUN_LABEL), "FIXTURE_GLOBAL_RESIDUAL")
                    need(operating_snapshot() == before, "OPERATING_BASELINE_DRIFT")
                    quiet()
            else:
                need(not container_ids("label=" + RUN_LABEL), "FIXTURE_GLOBAL_RESIDUAL")
                need(operating_snapshot() == before, "OPERATING_BASELINE_DRIFT")
                quiet()
            if consumed is not None:
                verify_admission(fd, consumed, root)
            if passed and cleaned and root is not None and not fixture.journal.broken:
                # Only the exact mkdtemp tree, never shared production state.
                fixture.journal.check_root()
                shutil.rmtree(root)
                print("F5B_TEMP_RESOURCES_REMOVED=YES", flush=True)
            elif root is not None:
                print("F5B_PRIVATE_FAILURE_EVIDENCE_RETAINED=YES", flush=True)
        finally:
            try:
                if consumed is not None:
                    verify_admission(fd, consumed, root)
                    print("F5B_PRIOR_EVIDENCE_INTEGRITY=PASS", flush=True)
            finally:
                os.close(fd)
    need(passed and cleaned, "F5B_INCOMPLETE")
    need(not fixture.journal.broken, "DIAGNOSTIC_JOURNAL_INCOMPLETE")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--approval-id", default=None,
                        help="One-shot approval id required for every execution.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--execute", choices=[CONFIRM])
    modes.add_argument("--docker-compatibility-only", action="store_true")
    modes.add_argument("--print-evidence-digest", action="store_true",
                       help="Readonly SHA-256 digest of preserved failure evidence.")
    args = parser.parse_args(argv)
    repo = Path(__file__).resolve().parents[2]
    old_umask = os.umask(0o077)
    def interrupted(signum, frame):
        raise Hold("F5B_INTERRUPTED")
    old_term = signal.signal(signal.SIGTERM, interrupted)
    old_int = signal.signal(signal.SIGINT, interrupted)
    try:
        if args.print_evidence_digest:
            need(args.approval_id is None, "APPROVAL_BYPASS_FORBIDDEN")
            check_host()
            check_candidate(repo, args.candidate_sha)
            print_evidence_digest()
            print("FOLIOSENTRY_MD08C5F5B2_R4_EVIDENCE_DIGEST_READONLY_PASS")
        elif args.execute:
            execute(repo, args.candidate_sha, approval_id=args.approval_id)
            print("FOLIOSENTRY_MD08C5F5B_MINIPC_ISOLATED_PASS")
        elif args.docker_compatibility_only:
            need(args.approval_id is None, "APPROVAL_BYPASS_FORBIDDEN")
            compatibility_only(repo, args.candidate_sha)
            print("FOLIOSENTRY_MD08C5F5B2_R2_DOCKER_COMPATIBILITY_READONLY_PASS")
        else:
            need(args.approval_id is None, "APPROVAL_BYPASS_FORBIDDEN")
            preflight(repo, args.candidate_sha)
            print("FOLIOSENTRY_MD08C5F5B_READONLY_PREFLIGHT_PASS")
    except Hold as exc:
        if isinstance(exc, CommandFailure):
            print("F5B_COMMAND_FAILURE=" + json.dumps(exc.evidence(), sort_keys=True,
                                                       separators=(",", ":")))
        print("F5B_HOLD=" + str(exc))
        return 1
    except Exception:
        print("F5B_HOLD=UNEXPECTED_OR_INCOMPLETE")
        return 1
    finally:
        print("PRODUCTION_ADMISSION=HOLD")
        print("MD08_ACTIVATION=NO")
        print("REAL_KIS_REQUEST=NO")
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
        os.umask(old_umask)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
