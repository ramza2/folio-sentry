#!/usr/bin/env python3
"""MiniPC-only R4H isolated PG17 prepare+execute launcher.

Default is read-only preflight. Prepare/execute require the exact confirmation
string, MiniPC identity, and root. This file never enables merged-code gates,
never fabricates trust originals, and never uses synthetic PASS.
Cloud/non-MiniPC execution is refused. Production Git and /home/ramza/folio-sentry
are observed read-only and never modified.
"""
from __future__ import annotations

import argparse
import ast
import fcntl
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time

sys.dont_write_bytecode = True

PURPOSE = "F5N_R4H_MINIPC_ISOLATED_LAUNCHER_V1"
CONFIRM = "F5N_R4H_MINIPC_ISOLATED_PREPARE_AND_EXECUTE"
HOST = "ramzaminiserver"
USER = "ramza"
HOME = Path("/home/ramza")
OPERATING = HOME / "folio-sentry"
OPERATING_GIT = "b7cc604858cf3bbff35167f1a553be01a1399e83"
REVIEWED_MAIN = "1281d1484024dd8b324ebe2c478b29e3a0d594cf"
TOOLS = HOME / ".foliosentry-archive/tools"
EVIDENCE = HOME / ".foliosentry-archive/evidence"
INBOX = EVIDENCE / "f5n-r4h-independent-inputs"
STAGE = Path("/run/f5n-r4h-stage")
STAGE_HOLD = Path("/var/tmp/f5n-r4h-stage-hold")
HOST_STAGE = TOOLS / "r4h-stage"
# The reviewed #114 engine has a fixed private-TCP authentication conflict:
# the seven-rule HBA requires SCRAM for folio from RFC1918 peers, whereas
# serve_phase_peer supplies no credential and fixes passfile=/dev/null.
# This is a source-contract HOLD, not a missing host package or review file.
# Do not enable the staged gate or weaken HBA to bypass it.
REAL_PROVISIONING_LINKED = False
FIXED_PEER_AUTH_HOLD = "R4H_FIXED_PEER_SCRAM_CREDENTIAL_UNAVAILABLE"
CANDIDATE_ROOT = HOME / ".foliosentry-archive/candidate-f5n-r4b-r5-c384d75e"
DB_IMAGE = "sha256:526f86d93c6ea08fd3f1fe5605650cacc781b2c6013169a0ad8f42c7d3d84f32"
BASELINE_CATALOG_SHA = "9f64b93daff604ce9499298bbb6d97a61f35b7858c27ee62e3994d44aa013330"
WATCH = HOME / ".local/state/folio-sentry-md08-watchdog"
STATE = HOME / ".local/state/folio-sentry"
LOCKS = (WATCH / "md08c4b-launcher.lock", STATE / "md08-progress/md08c4b-launcher.lock",
         STATE / "kis-shared/md06-collector.lock")
RESERVATION = EVIDENCE / "f5n-r4h-1281d148-once"
R2_ROOT = EVIDENCE / "f5n-r4f-r2-3fa5cccf"
R2_PIN = "eb1d0c72d83f1c21d9e284116265f246c51d327e356dcef0c58d52b9c473c4be"
CANDIDATE_HISTORY = "38c386f68923f01e5361595fa2b91cee76ea6aa5d0eaec99cb9003e901134009"
ENGINE_ROOT = Path("/var/lib/folio-sentry/f5n-r4g-validation")
ENGINE_RUNTIME = Path("/opt/folio-sentry/f5n-r4g-validation")
ENGINE_ANCHOR = Path("/etc/folio-sentry/f5n-r4g-validation.sha256")
ENGINE_RUN = Path("/run/f5n-r4g-validation")
ENGINE_SOCKET = ENGINE_RUN / "pg/.s.PGSQL.55432"
LAB_DATA = ENGINE_RUN / "data"
LAB_CONFIG = ENGINE_RUN / "config"
LAB_PG = ENGINE_RUN / "pg"
PRODUCTION_RUNTIME = Path("/opt/folio-sentry/f5n-db-runtime")
PEER_NETNS = "f5n-r4h-peer"
TIMER_MARGIN = 600
R7_FORWARD = 25
R7_INVERSE = 25
R7_FINAL = 5
R7_TOTAL = 60
SCENARIOS = (
    "forward_verified",
    "forward_timeout_inverse_verified",
    "commit_uncertain_inverse_verified",
)
NAMESPACES = ("mnt", "net", "pid", "user")
UIDS = (0, 70, 1000)
OPERATOR_UID = 1000
PG_BIN_CANDIDATES = (
    Path("/usr/lib/postgresql/17/bin"),
    Path("/usr/lib/postgresql/17/bin/postgres").parent,
)
TIMER_UNITS = (
    "foliosentry-collect-kr.timer",
    "foliosentry-collect-us.timer",
    "foliosentry-backup.timer",
)
SERVICE_UNITS = (
    "foliosentry-collect@KR.service",
    "foliosentry-collect@US.service",
    "foliosentry-backup.service",
)
SHOW_PROPERTIES = (
    "Id", "ActiveState", "SubState", "UnitFileState",
    "NextElapseUSecRealtime", "NextElapseRealtime",
)
MD06_SOURCE = HOME / ".config/folio-sentry"
MD06_PROJECTION = STATE / "md06-ro-projection"
MD06_SHARED = STATE / "kis-shared"
SIX_SOURCES = (
    "md06-schedule.json",
    "md06-last-KR.json",
    "md06-last-US.json",
    "md06-ro-generation.json",
    "md06-host-observation.json",
    "md06-ops-link.json",
)
MERGED_GATES = (
    ("backend/app/md08_f5n_r4g_validation.py", "LAB_EXECUTION_READY = False"),
    ("backend/app/md08_f5n_deadline.py", "LIVE_ENABLED = False"),
    ("backend/app/md08_f5d_ops.py", "ENABLED = False"),
    ("backend/app/md08_f5d_transition.py", "TRANSITION_ENABLED = False"),
)
FORBIDDEN_IMPORTS = ("unittest.mock", "mock", "docker")
INDEPENDENT_INPUTS = (
    "review.json",
    "review.sha256",
    "runtime-tree",
    "owner-review.json",
    "owner-review.sha256",
    "pg_hba.conf",
    "md08-tls.conf",
    "catalog-schema.sql",
)
HEX64 = re.compile(r"[0-9a-f]{64}")
OWNED = {"pids": [], "mounts": [], "paths": [], "netns": []}
OWNED_NS = None
ACL_UNDEFINED = 0xFFFFFFFF
ROOT_ACL = struct.pack(
    "<I", 2,
) + b"".join(
    struct.pack("<HHI", *entry)
    for entry in (
        (1, 7, ACL_UNDEFINED),
        (2, 1, 70),
        (2, 1, 1000),
        (4, 0, ACL_UNDEFINED),
        (16, 1, ACL_UNDEFINED),
        (32, 0, ACL_UNDEFINED),
    )
)
CATALOG_SQL = """
      SELECT kind, name, material FROM (
        SELECT 'role' kind, rolname::text AS name,
          jsonb_build_array(rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,
            rolreplication,rolbypassrls,rolconnlimit,rolconfig)::text AS material
          FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer')
        UNION ALL SELECT 'schema',nspname::text,
          jsonb_build_array(pg_get_userbyid(nspowner),nspacl)::text FROM pg_namespace
          WHERE nspname IN ('public','md08_restricted')
        UNION ALL SELECT 'function',p.oid::regprocedure::text,
          jsonb_build_array(pg_get_userbyid(p.proowner),p.proacl,pg_get_functiondef(p.oid))::text
          FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
          WHERE n.nspname='md08_restricted' OR p.oid IN
          ('public.folio_md04c4_block_reference_mutation()'::regprocedure,
           'public.folio_md06_block_conflict_mutation()'::regprocedure)
        UNION ALL SELECT 'trigger',tgrelid::regclass::text||'.'||tgname,
          jsonb_build_array(tgenabled,pg_get_triggerdef(oid))::text FROM pg_trigger
          WHERE NOT tgisinternal AND tgrelid IN
            (SELECT oid FROM pg_class WHERE relnamespace='public'::regnamespace)
        UNION ALL SELECT 'relation',c.oid::regclass::text,
          jsonb_build_array(pg_get_userbyid(c.relowner),c.relacl,c.relrowsecurity)::text
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname IN ('public','md08_restricted')
        UNION ALL SELECT 'column',attrelid::regclass::text||'.'||attname,
          jsonb_build_array(attacl,format_type(atttypid,atttypmod),attnotnull)::text
          FROM pg_attribute WHERE attnum>0 AND NOT attisdropped AND attrelid IN
          (SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname IN ('public','md08_restricted'))
        UNION ALL SELECT 'constraint',conname::text,pg_get_constraintdef(c.oid)
          FROM pg_constraint c JOIN pg_namespace n ON n.oid=c.connamespace
          WHERE n.nspname='md08_restricted'
        UNION ALL SELECT 'database',datname::text,datacl::text FROM pg_database WHERE datname='folio'
      ) s ORDER BY kind COLLATE "C",name COLLATE "C",material COLLATE "C"
    """


class Hold(RuntimeError):
    """Fixed fail-closed code. Never promoted to PASS."""


def require(value, code):
    if value is not True:
        raise Hold(code)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hostname():
    return socket.gethostname().split(".")[0]


def now_utc():
    return datetime.now(timezone.utc)


def read_bytes(path, cap, *, noatime=False, allow_empty=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    if noatime:
        flags |= os.O_NOATIME
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (0 if allow_empty else 1) <= info.st_size <= cap,
                "R4H_FILE")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(cap + 1)
        require(len(data) == info.st_size and
                _journal_signature(info) == _journal_signature(os.fstat(fd)) ==
                _journal_signature(Path(path).lstat()), "R4H_FILE_DRIFT")
        return data, info
    finally:
        os.close(fd)


def lexists(path):
    return os.path.lexists(path)


def hold_record(code, **extra):
    row = {
        "purpose": PURPOSE,
        "code": code,
        "production_admission": "HOLD",
        "automatic_retry": False,
        "lab_execution_ready_merged": False,
        "live_enabled_merged": False,
        "enabled_merged": False,
        "transition_enabled_merged": False,
        "actual_pass_claimed": False,
    }
    row.update(extra)
    return row


def observe_identity():
    holds = []
    facts = {
        "hostname": hostname(),
        "user": pwd.getpwuid(os.geteuid()).pw_name if os.geteuid() != 0 else USER,
        "euid": os.geteuid(),
        "pid": os.getpid(),
    }
    if facts["hostname"] != HOST:
        holds.append("R4H_NOT_MINIPC_HOST")
    try:
        login = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        login = ""
    facts["login"] = login
    if os.geteuid() != 0 and login != USER:
        holds.append("R4H_NOT_MINIPC_USER")
    return facts, holds


def readonly_env():
    return {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(HOME),
            "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null"}


def observe_operating_git():
    holds = []
    facts = {"path": str(OPERATING), "expected": OPERATING_GIT, "head": None, "clean": None}
    git_dir = OPERATING / ".git"
    if not lexists(OPERATING) or not lexists(git_dir):
        holds.append("R4H_OPERATING_GIT_MISSING")
        return facts, holds
    try:
        head = subprocess.run(
            ["/usr/bin/git", "-C", str(OPERATING), "rev-parse", "HEAD"],
            env=readonly_env(), check=False, capture_output=True, text=True, timeout=10,
        )
        status = subprocess.run(
            ["/usr/bin/git", "-C", str(OPERATING), "status", "--porcelain"],
            env=readonly_env(), check=False, capture_output=True, text=True, timeout=10,
        )
        facts["head"] = (head.stdout or "").strip()
        facts["clean"] = status.returncode == 0 and status.stdout == ""
        if head.returncode != 0 or facts["head"] != OPERATING_GIT:
            holds.append("R4H_OPERATING_GIT_DRIFT")
        if facts["clean"] is not True:
            holds.append("R4H_OPERATING_GIT_DIRTY")
    except (OSError, subprocess.TimeoutExpired):
        holds.append("R4H_OPERATING_GIT_UNREADABLE")
    return facts, holds


def observe_merged_gates(repo):
    holds = []
    facts = {}
    for relative, needle in MERGED_GATES:
        path = repo / relative
        facts[relative] = False
        try:
            text = path.read_text(encoding="utf-8")
            facts[relative] = needle in text
            if needle not in text:
                holds.append("R4H_MERGED_GATE_NOT_OFF")
        except OSError:
            holds.append("R4H_MERGED_GATE_UNREADABLE")
    return facts, holds


def observe_namespaces_host():
    facts = {}
    holds = []
    for name in NAMESPACES:
        try:
            facts[name] = os.readlink("/proc/self/ns/" + name)
        except OSError:
            holds.append("R4H_HOST_NAMESPACE_UNREADABLE")
    return facts, holds


def observe_uids():
    holds = []
    facts = {}
    for uid in UIDS:
        try:
            entry = pwd.getpwuid(uid)
            facts[str(uid)] = {"name": entry.pw_name, "gid": entry.pw_gid}
        except KeyError:
            facts[str(uid)] = None
            holds.append("R4H_UID_MISSING")
    if facts.get("70") and facts["70"]["name"] not in ("postgres", "systemd-resolve"):
        facts["70"]["note"] = "UID70_PRESENT"
    return facts, holds


def observe_tools():
    holds = []
    needed = ("unshare", "mount", "umount", "ip", "setpriv", "systemctl", "setfacl", "runuser")
    facts = {}
    for name in needed:
        path = shutil.which(name)
        facts[name] = path
        if path is None:
            holds.append("R4H_TOOL_MISSING")
    return facts, holds


def observe_pg17():
    holds = []
    facts = {"bin": None, "postgres": None, "initdb": None, "psql": None,
             "pinned_local_image": DB_IMAGE, "local_image_present": False}
    if hostname() == HOST:
        try:
            q = subprocess.run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
                                "image", "inspect", "--format", "{{.Id}}", DB_IMAGE],
                               env=readonly_env(), check=False, capture_output=True, text=True, timeout=5)
            facts["local_image_present"] = q.returncode == 0 and q.stdout.strip() == DB_IMAGE
        except (OSError, subprocess.SubprocessError):
            pass
    for directory in PG_BIN_CANDIDATES:
        postgres = directory / "postgres"
        initdb = directory / "initdb"
        psql = directory / "psql"
        if postgres.is_file() and initdb.is_file() and psql.is_file():
            try:
                q = subprocess.run([str(postgres), "--version"], env=readonly_env(),
                                   check=False, capture_output=True, text=True, timeout=5)
                if q.returncode != 0 or not re.search(r"PostgreSQL\) 17(?:\.|$)", q.stdout):
                    continue
            except (OSError, subprocess.SubprocessError):
                continue
            facts.update({
                "bin": str(directory),
                "postgres": str(postgres),
                "initdb": str(initdb),
                "psql": str(psql),
            })
            break
    if facts["postgres"] is None:
        holds.append("R4H_PG17_BINARIES_MISSING")
        if facts["local_image_present"]:
            holds.append("R4H_DOCKER_PG17_NAMESPACE_LINK_NOT_IMPLEMENTED")
    return facts, holds


def observe_engine_paths():
    holds = []
    facts = {}
    for path in (ENGINE_ROOT, ENGINE_RUNTIME, ENGINE_ANCHOR, ENGINE_RUN, ENGINE_SOCKET):
        facts[str(path)] = lexists(path)
        if lexists(path):
            holds.append("R4H_ENGINE_PATH_ALREADY_PRESENT")
    facts["archive_tools"] = str(TOOLS)
    facts["archive_evidence"] = str(EVIDENCE)
    facts["merged_paths_outside_archive"] = True
    return facts, holds


def observe_forbidden_runtime():
    holds = []
    facts = {
        "docker_sock": lexists("/run/docker.sock") or lexists("/var/run/docker.sock"),
        "production_runtime": lexists(PRODUCTION_RUNTIME),
        "operating_home": lexists(OPERATING),
    }
    return facts, holds


def _journal_signature(info):
    return [info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def observe_r2_journal():
    holds = []
    facts = {"path": str(R2_ROOT), "expected": R2_PIN, "digest": None}
    if not lexists(R2_ROOT):
        holds.append("R4H_R2_JOURNAL_MISSING")
        return facts, holds
    records = {"run-start.json", "exchange-intent.json", "verification.json", "result.json"}
    archives = {
        "projection-prior": {"md06-last-KR.json", "md06-last-US.json",
                             "md06-ro-generation.json", "md06-schedule.json"},
        "observation-prior": {"md06-host-observation.json", "md06-ops-link.json"},
    }
    children = {}
    try:
        require(R2_ROOT.resolve(strict=True) == R2_ROOT, "R4H_R2_JOURNAL_PATH")
        root_fd = os.open(R2_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                          os.O_NOATIME | os.O_CLOEXEC)
        try:
            first = os.fstat(root_fd)
            require(first.st_uid == 1000 and stat.S_IMODE(first.st_mode) == 0o700,
                    "R4H_R2_JOURNAL_DIRECTORY")
            require(set(os.listdir(root_fd)) == records | set(archives), "R4H_R2_JOURNAL_SET")
            files = {}
            dirs = {}
            for name, names in archives.items():
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                                os.O_NOATIME | os.O_CLOEXEC, dir_fd=root_fd)
                children[name] = child
                info = os.fstat(child)
                require(info.st_uid == 1000 and stat.S_IMODE(info.st_mode) == 0o700,
                        "R4H_R2_JOURNAL_DIRECTORY")
                dirs[name] = _journal_signature(info)
                require(set(os.listdir(child)) == names, "R4H_R2_JOURNAL_ARCHIVE_SET")
                for key in sorted(names):
                    files[name + "/" + key] = _read_journal_file(child, key, 16384)
            for name in sorted(records):
                files[name] = _read_journal_file(root_fd, name, 1048576)
            require(_journal_signature(os.fstat(root_fd)) == _journal_signature(first) ==
                    _journal_signature(R2_ROOT.lstat()) and
                    set(os.listdir(root_fd)) == records | set(archives), "R4H_R2_JOURNAL_DRIFT")
            for name, child in children.items():
                require(_journal_signature(os.fstat(child)) == dirs[name] ==
                        _journal_signature((R2_ROOT / name).lstat()) and
                        set(os.listdir(child)) == archives[name], "R4H_R2_JOURNAL_DRIFT")
            for name, (signature, _sha, _raw) in files.items():
                require(_journal_signature((R2_ROOT / name).lstat()) == signature,
                        "R4H_R2_JOURNAL_DRIFT")
            snapshot = {
                "directory": _journal_signature(first),
                "dirs": dirs,
                "files": {key: (sig, sha) for key, (sig, sha, _raw) in files.items()},
            }
            facts["digest"] = digest(encode_journal(snapshot))
            if facts["digest"] != R2_PIN:
                holds.append("R4H_R2_JOURNAL_PIN")
        finally:
            os.close(root_fd)
            for child in children.values():
                os.close(child)
    except (Hold, OSError):
        holds.append("R4H_R2_JOURNAL_UNREADABLE")
    return facts, holds


def encode_journal(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _read_journal_file(dir_fd, name, cap):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 1000 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600 and 0 < info.st_size <= cap,
                "R4H_R2_JOURNAL_FILE")
        data = os.read(fd, cap + 1)
        require(len(data) == info.st_size and _journal_signature(info) ==
                _journal_signature(os.fstat(fd)) == _journal_signature(os.stat(
                    name, dir_fd=dir_fd, follow_symlinks=False)), "R4H_R2_JOURNAL_RACE")
        return _journal_signature(info), digest(data), data
    finally:
        os.close(fd)



def observe_md06_sources():
    facts = {"source_dir": str(MD06_SOURCE), "projection_dir": str(MD06_PROJECTION),
             "shared_dir": str(MD06_SHARED), "digests": {}}
    try:
        for directory in (MD06_SOURCE, MD06_PROJECTION, MD06_SHARED):
            s = directory.lstat()
            require(directory.resolve(strict=True) == directory and
                    stat.S_ISDIR(s.st_mode) and s.st_uid == 1000 and not s.st_mode & 0o022,
                    "R4H_MD06_DIRECTORY")
        for name in SIX_SOURCES:
            parent = MD06_SHARED if name in ("md06-host-observation.json", "md06-ops-link.json") else MD06_PROJECTION
            raw, info = read_bytes(parent / name, 65536, noatime=True)
            require(info.st_uid == 1000 and not info.st_mode & 0o022, "R4H_MD06_FILE")
            facts["digests"][name] = digest(raw)
            if name in SIX_SOURCES[:3]:
                source, source_info = read_bytes(MD06_SOURCE / name, 65536, noatime=True)
                require(source_info.st_uid == 1000 and not source_info.st_mode & 0o022 and source == raw,
                        "R4H_MD06_SOURCE_DRIFT")
        return facts, []
    except (Hold, OSError):
        return facts, ["R4H_MD06_SIX_SOURCE_INCOMPLETE"]


def _parse_show(text):
    props = {}
    for line in text.splitlines():
        if not line:
            continue
        key, sep, value = line.partition("=")
        require(bool(sep) and key in (*SHOW_PROPERTIES, "LoadState", "Unit") and key not in props,
                "R4H_TIMER_PROPERTY")
        props[key] = value
    return props



def _systemctl_user(*args):
    command = ["/usr/bin/systemctl", "--user", *args]
    env = {**readonly_env(), "XDG_RUNTIME_DIR": "/run/user/1000",
           "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "TZ": "UTC"}
    if os.geteuid() == 0:
        command = ["/usr/sbin/runuser", "-u", USER, "--", "/usr/bin/env", "-i",
                   *[k + "=" + v for k, v in env.items()], *command]
    return subprocess.run(command, check=False, capture_output=True, text=True,
                          timeout=5, env=env)


def _systemctl_user_show(unit):
    return _systemctl_user("show", unit, "--property=" + ",".join(
        (*SHOW_PROPERTIES, "LoadState", "Unit")), "--no-pager")


def _timer_epoch(raw):
    require(type(raw) is str and raw and "\n" not in raw and raw not in ("n/a", "infinity", "0"),
            "R4H_TIMER_NEXT_UNKNOWN")
    if raw.isdigit():
        return int(raw) // 1_000_000
    require(re.fullmatch(r"[A-Za-z]{3} [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2} [A-Za-z0-9_+:/-]+", raw)
            is not None, "R4H_TIMER_NEXT_UNKNOWN")
    result = subprocess.run(["/usr/bin/date", "--date=" + raw, "+%s"], env=readonly_env(),
                            check=False, capture_output=True, text=True, timeout=5)
    require(result.returncode == 0 and result.stdout.strip().isdigit(), "R4H_TIMER_NEXT_UNKNOWN")
    return int(result.stdout.strip())


def observe_timers():
    facts = {"units": {}, "due": None, "margin": None}
    try:
        def jobs_empty():
            q = _systemctl_user("list-jobs", "--no-legend", "--no-pager")
            require(q.returncode == 0 and not q.stdout.strip() and not q.stderr.strip(), "R4H_SYSTEMD_JOBS")
        jobs_empty()
        dues = []
        for timer, service in zip(TIMER_UNITS, SERVICE_UNITS):
            for unit, active, sub in ((timer, "active", "waiting"), (service, "inactive", "dead")):
                q = _systemctl_user_show(unit)
                props = _parse_show(q.stdout or "")
                require(q.returncode == 0 and not q.stderr.strip() and
                        tuple(props.get(x) for x in ("Id", "LoadState", "ActiveState", "SubState")) ==
                        (unit, "loaded", active, sub), "R4H_TIMER_UNIT_STATE")
                if unit == timer:
                    require(props.get("Unit") == service, "R4H_TIMER_TARGET")
                    due = _timer_epoch(props.get("NextElapseUSecRealtime") or props.get("NextElapseRealtime"))
                    dues.append(due)
                facts["units"][unit] = {k: props.get(k, "") for k in SHOW_PROPERTIES}
        jobs_empty()
        now = time.time()
        facts.update({"checked": int(now), "due": min(dues), "margin": int(min(dues) - now)})
        require(facts["margin"] >= TIMER_MARGIN, "R4H_TIMER_MARGIN")
        return facts, []
    except (Hold, OSError, subprocess.SubprocessError, ValueError) as exc:
        code = str(exc) if isinstance(exc, Hold) else "R4H_TIMER_UNREADABLE"
        return facts, [code]


def verify_candidate(root, expected):
    require(root.resolve(strict=True) == root, "R4H_CANDIDATE_PATH")
    for path in (root, root / "venv"):
        st = path.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == OPERATOR_UID and
                stat.S_IMODE(st.st_mode) == 0o700, "R4H_CANDIDATE_DIRECTORY")
    require(set(os.listdir(root)) == {"run-start.json", "candidate-manifest.json",
                                     "result.json", "venv"}, "R4H_CANDIDATE_SET")
    raw, info = read_bytes(root / "candidate-manifest.json", 4 * 1024 * 1024, noatime=True)
    require(info.st_uid == OPERATOR_UID and stat.S_IMODE(info.st_mode) == 0o600 and
            digest(raw) == expected, "R4H_CANDIDATE_MANIFEST")
    original = json.loads(raw)
    require(type(original) is dict and encode_journal(original) == raw, "R4H_CANDIDATE_ENCODING")
    venv = root / "venv"
    first = _journal_signature(venv.lstat())
    root_first = _journal_signature(root.lstat())
    records = {}
    total = 0
    for folder, dirs, files in os.walk(venv, followlinks=False):
        directory = Path(folder)
        d = directory.lstat()
        require(directory.resolve() == directory and d.st_uid == OPERATOR_UID and
                stat.S_ISDIR(d.st_mode) and not d.st_mode & 0o022, "R4H_CANDIDATE_DIRECTORY")
        for name in sorted(dirs + files):
            q = directory / name
            st = q.lstat()
            rel = str(q.relative_to(venv))
            require(st.st_uid == OPERATOR_UID and len(records) < 100000, "R4H_CANDIDATE_OWNER")
            if stat.S_ISLNK(st.st_mode):
                dest = os.readlink(q)
                require(not os.path.isabs(dest) and q.resolve(strict=True).is_relative_to(venv),
                        "R4H_CANDIDATE_LINK")
                record = [_journal_signature(st), "link", digest(os.fsencode(dest))]
            elif stat.S_ISDIR(st.st_mode):
                require(not st.st_mode & 0o022, "R4H_CANDIDATE_DIRECTORY")
                record = [_journal_signature(st), "dir", None]
            else:
                data, checked = read_bytes(q, 64 * 1024 * 1024, noatime=True, allow_empty=True)
                require(checked.st_uid == OPERATOR_UID and not checked.st_mode & 0o022 and
                        _journal_signature(st) == _journal_signature(checked), "R4H_CANDIDATE_FILE")
                total += len(data)
                require(total <= 768 * 1024 * 1024, "R4H_CANDIDATE_SIZE")
                record = [_journal_signature(checked), "file", digest(data)]
            require(record == original.get(rel), "R4H_CANDIDATE_FILE_DRIFT")
            records[rel] = record
    require(records == original and _journal_signature(venv.lstat()) == first and
            _journal_signature(root.lstat()) == root_first and
            all(_journal_signature((venv / name).lstat()) == item[0] for name, item in records.items()),
            "R4H_CANDIDATE_TREE_DRIFT")
    require(read_bytes(root / "candidate-manifest.json", 4 * 1024 * 1024, noatime=True)[0] == raw,
            "R4H_CANDIDATE_MANIFEST_DRIFT")
    return records


def observe_candidate_venv():
    facts = {"path": str(CANDIDATE_ROOT / "venv"), "expected": CANDIDATE_HISTORY,
             "present": CANDIDATE_ROOT.is_dir(), "pin_verified": False}
    if not facts["present"]:
        return facts, ["R4H_CANDIDATE_VENV_MISSING"]
    try:
        records = verify_candidate(CANDIDATE_ROOT, CANDIDATE_HISTORY)
        files = sum(item[1] == "file" for item in records.values())
        pycs = sum(item[1] == "file" and name.endswith(".pyc") for name, item in records.items())
        require((files, pycs) == (1732, 779), "R4H_CANDIDATE_FILE_COUNT")
        facts.update({"pin_verified": True, "tree": CANDIDATE_HISTORY,
                      "files": files, "pycs": pycs})
        return facts, []
    except (Hold, OSError, ValueError):
        return facts, ["R4H_CANDIDATE_VENV_PIN_UNVERIFIED"]


def immutable_tree_digest(path):
    require(path.is_absolute() and path.resolve(strict=True) == path, "R4H_RUNTIME_PATH")
    files, directories, seen, total = {}, {}, set(), 0

    def visit(directory):
        nonlocal total
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
                and directory.resolve(strict=True) == directory, "R4H_RUNTIME_DIRECTORY")
        names = sorted(os.listdir(directory))
        relative = directory.relative_to(path).as_posix()
        directories[relative] = {"mode": stat.S_IMODE(info.st_mode), "names": names}
        for name in names:
            child = directory / name
            st = child.lstat()
            if stat.S_ISDIR(st.st_mode):
                visit(child)
                continue
            require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022
                    and st.st_nlink == 1 and (st.st_dev, st.st_ino) not in seen
                    and st.st_size <= 128 * 1024 * 1024, "R4H_RUNTIME_FILE")
            seen.add((st.st_dev, st.st_ino))
            raw, checked = read_bytes(child, 128 * 1024 * 1024)
            require(checked.st_size == st.st_size, "R4H_RUNTIME_RACE")
            total += st.st_size
            require(len(files) < 10000 and total <= 512 * 1024 * 1024, "R4H_RUNTIME_CAP")
            files[child.relative_to(path).as_posix()] = {
                "mode": stat.S_IMODE(st.st_mode), "size": st.st_size, "sha256": digest(raw)}

    visit(path)
    require(bool(files), "R4H_RUNTIME_EMPTY")
    return digest(encode({"directories": directories, "files": files}))


def observe_independent_pins():
    holds = []
    facts = {
        "inbox": str(INBOX),
        "inbox_present": INBOX.is_dir(),
        "installed_catalog_pin": lexists(EVIDENCE / "f5n-r4h-installed-catalog.sha256")
        or lexists(INBOX / "installed-catalog.sha256"),
        "missing_inputs": [],
        "reviewed_archive_input_template": False,
        "launch_review": False,
    }
    if not facts["installed_catalog_pin"]:
        holds.append("R4H_INSTALLED_CATALOG_PIN_MISSING")
    if not facts["inbox_present"]:
        holds.append("R4H_INDEPENDENT_INPUTS_MISSING")
        facts["missing_inputs"] = list(INDEPENDENT_INPUTS)
    else:
        missing = [name for name in INDEPENDENT_INPUTS if not lexists(INBOX / name)]
        facts["missing_inputs"] = missing
        facts["launch_review"] = any(INBOX.glob("launch-review-*.json"))
        if missing or not facts["launch_review"]:
            holds.append("R4H_INDEPENDENT_INPUTS_INCOMPLETE")
    return facts, holds


def observe_merged_conflicts():
    """Record merged-code constraints that cannot be satisfied by archive-only writes."""
    return {
        "engine_root": str(ENGINE_ROOT),
        "engine_runtime": str(ENGINE_RUNTIME),
        "engine_anchor": str(ENGINE_ANCHOR),
        "engine_run": str(ENGINE_RUN),
        "forbidden_home": "/home/ramza",
        "catalog_baseline_rows": 189,
        "validation_catalog_scope": "ISOLATED_SYNTHETIC_INDEPENDENT_REVIEW",
        "archive_independent": "/var/lib/folio-sentry/f5n-r4g-validation/independent-archives",
        "notes": [
            "Merged validation requires ROOT/RUNTIME/ANCHOR/SOCKET outside archive prefixes.",
            "Host writes remain archive-only; isolated tmpfs overlays map staged copies.",
            "FORBIDDEN includes /home/ramza, so the isolated mount namespace must hide it.",
            "Baseline catalog observation must be 189 rows; a fresh initdb cluster is HOLD.",
            "reviewed-closure and reviewed-archive-input cannot be fabricated.",
            "Merged gates stay OFF; only a staged immutable copy may flip LAB_EXECUTION_READY.",
            "Fixed #114 peers require distinct RFC1918 TCP addresses, but folio TCP matches the "
            "seven-rule SCRAM HBA and the peer connector supplies no credential. No Launcher-only "
            "provisioning can satisfy both reviewed contracts without changing authentication.",
        ],
        "fixed_peer_authentication": {
            "status": "HOLD",
            "code": FIXED_PEER_AUTH_HOLD,
            "reviewed_commit": REVIEWED_MAIN,
            "role": "folio",
            "required_peer_addresses": "DISTINCT_RFC1918",
            "hba_authentication": "scram-sha-256",
            "peer_passfile": "/dev/null",
            "peer_password_supplied": False,
            "actual_pg_connection_attempts": 0,
        },
    }, [FIXED_PEER_AUTH_HOLD]


def observe_launcher_source():
    holds = []
    raw = Path(__file__).read_bytes()
    facts = {"sha256": digest(raw), "forbidden_hits": []}
    tree = ast.parse(raw.decode("utf-8"))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for name in imported:
        if name in FORBIDDEN_IMPORTS or name.startswith("unittest."):
            facts["forbidden_hits"].append(name)
            holds.append("R4H_LAUNCHER_FORBIDDEN_SOURCE")
    return facts, holds


def observe_repo(repo):
    holds = []
    facts = {"path": str(repo), "operating": str(OPERATING)}
    try:
        resolved = repo.resolve()
    except OSError:
        holds.append("R4H_REPO_UNREADABLE")
        return facts, holds
    facts["resolved"] = str(resolved)
    if resolved == OPERATING or OPERATING in resolved.parents:
        holds.append("R4H_REPO_IS_OPERATING_TREE")
    if not (resolved / "backend/app/md08_f5n_r4g_validation.py").is_file():
        holds.append("R4H_REPO_UNREADABLE")
    if resolved == OPERATING or OPERATING in resolved.parents:
        return facts, holds
    if hostname() != HOST:
        return facts, holds
    try:
        def git(*args):
            q = subprocess.run(["/usr/bin/git", "-c", "safe.directory=" + str(resolved),
                                "-C", str(resolved), *args], env=readonly_env(), check=False,
                               capture_output=True, timeout=10)
            require(q.returncode == 0 and not q.stderr, "R4H_REVIEWED_SOURCE_GIT")
            return q.stdout
        require(git("rev-parse", "HEAD").strip().decode() == REVIEWED_MAIN, "R4H_REVIEWED_SOURCE_COMMIT")
        files = {}
        for row in git("ls-tree", "-rz", REVIEWED_MAIN, "--", "backend/app").split(b"\0"):
            if not row:
                continue
            meta, name = row.split(b"\t", 1)
            mode, kind, sha = meta.decode().split()
            path = name.decode()
            require(mode in ("100644", "100755") and kind == "blob" and
                    path.startswith("backend/app/") and path not in files, "R4H_SOURCE_TREE")
            q = resolved / path
            require(q.resolve(strict=True) == q, "R4H_SOURCE_ALIAS")
            raw, info = read_bytes(q, 8 * 1024 * 1024, noatime=True, allow_empty=True)
            actual = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
            require(actual == sha, "R4H_SOURCE_BLOB_DRIFT")
            files[path] = sha
        actual = {str(path.relative_to(resolved)) for path in (resolved / "backend/app").rglob("*")
                  if path.is_file() or path.is_symlink()}
        require(bool(files) and actual == set(files), "R4H_SOURCE_TREE_EXTRA")
        facts["app_blobs_verified"] = len(files)
    except (Hold, OSError, ValueError, subprocess.SubprocessError):
        holds.append("R4H_REVIEWED_SOURCE_NOT_VERIFIED")
    return facts, holds


def collect_preflight(repo):
    observations = {}
    holds = []
    for name, fn in (
        ("identity", observe_identity),
        ("repo", lambda: observe_repo(repo)),
        ("operating_git", observe_operating_git),
        ("merged_gates", lambda: observe_merged_gates(repo)),
        ("host_namespaces", observe_namespaces_host),
        ("uids", observe_uids),
        ("tools", observe_tools),
        ("pg17", observe_pg17),
        ("engine_paths", observe_engine_paths),
        ("forbidden_runtime", observe_forbidden_runtime),
        ("r2_journal", observe_r2_journal),
        ("md06", observe_md06_sources),
        ("timers", observe_timers),
        ("candidate_venv", observe_candidate_venv),
        ("independent_pins", observe_independent_pins),
        ("merged_conflicts", observe_merged_conflicts),
        ("launcher_source", observe_launcher_source),
    ):
        facts, extra = fn()
        observations[name] = facts
        holds.extend(extra)
    unique = []
    for code in holds:
        if code not in unique:
            unique.append(code)
    if not REAL_PROVISIONING_LINKED:
        unique.append("R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
    # No missing independent input or unresolved observation may enter preparation.
    provision_holds = list(unique)
    return {
        "purpose": PURPOSE,
        "mode": "preflight",
        "reviewed_main": REVIEWED_MAIN,
        "observations": observations,
        "holds": unique,
        "provision_holds": provision_holds,
        "execution_ready": not unique,
        "provision_ready": not provision_holds,
        "production_admission": "HOLD",
        "scenarios": list(SCENARIOS),
        "deadlines": {
            "timer_margin_seconds": TIMER_MARGIN,
            "forward_seconds": R7_FORWARD,
            "inverse_seconds": R7_INVERSE,
            "final_seconds": R7_FINAL,
            "total_seconds": R7_TOTAL,
        },
        "automatic_retry": False,
    }


@contextmanager
def operating_locks():
    held = []
    try:
        for path in LOCKS:
            parent = path.parent.lstat()
            require(path.parent.resolve(strict=True) == path.parent and
                    stat.S_ISDIR(parent.st_mode) and parent.st_uid == OPERATOR_UID and
                    stat.S_IMODE(parent.st_mode) == 0o700, "R4H_LOCK_PARENT")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                sig = _journal_signature(info)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == OPERATOR_UID and
                        info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600 and
                        sig == _journal_signature(path.lstat()), "R4H_LOCK_IDENTITY")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BaseException:
                os.close(fd)
                raise
            held.append((path, fd, sig))
        require(len({(x[2][0], x[2][1]) for x in held}) == len(LOCKS), "R4H_LOCK_ALIAS")
        def check():
            rows = Path("/proc/locks").read_text().splitlines()
            for path, fd, sig in held:
                require(_journal_signature(os.fstat(fd)) == sig == _journal_signature(path.lstat()),
                        "R4H_LOCK_DRIFT")
                target = (os.major(sig[0]), os.minor(sig[0]), sig[1])
                owners = []
                for row in rows:
                    fields = row.split()
                    if len(fields) >= 8 and fields[1:4] == ["FLOCK", "ADVISORY", "WRITE"]:
                        major, minor, ino = fields[5].split(":")
                        if (int(major, 16), int(minor, 16), int(ino)) == target:
                            owners.append(int(fields[4]))
                require(owners == [os.getpid()], "R4H_LOCK_OWNER")
            require(not any(n == "pending.json" or n.startswith("f5n-db-") for n in os.listdir(WATCH)),
                    "R4H_WATCHDOG_PENDING")
            facts, holds = observe_timers()
            require(not holds, holds[0] if holds else "R4H_TIMER_MARGIN")
            return facts
        check()
        yield check
    finally:
        for _, fd, _ in reversed(held):
            os.close(fd)


def ensure_archive_dirs():
    parent = HOME / ".foliosentry-archive"
    if not lexists(parent):
        parent.mkdir(mode=0o700)
    info = parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode), "R4H_ARCHIVE_DIR")
    require(info.st_uid in (0, 1000) and stat.S_IMODE(info.st_mode) == 0o700, "R4H_ARCHIVE_DIR")
    for path in (TOOLS, EVIDENCE):
        if not lexists(path):
            path.mkdir(mode=0o700, parents=False)
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode), "R4H_ARCHIVE_DIR")
        require(info.st_uid in (0, 1000) and stat.S_IMODE(info.st_mode) == 0o700, "R4H_ARCHIVE_DIR")


def write_once(path, data, mode=0o600):
    require(path.parent == TOOLS or path.parent == EVIDENCE or EVIDENCE in path.parents
            or TOOLS in path.parents, "R4H_WRITE_SCOPE")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        require(os.write(fd, data) == len(data), "R4H_SHORT_WRITE")
        os.fsync(fd)
    finally:
        os.close(fd)


def stage_launcher_copy():
    source = Path(__file__).resolve()
    target = TOOLS / "md08f5n_r4h_minipc_launcher.py"
    if lexists(target):
        raw, _info = read_bytes(target, 2_000_000)
        current, _ = read_bytes(source, 2_000_000)
        require(raw == current, "R4H_TOOLS_LAUNCHER_DRIFT")
        return target
    write_once(target, source.read_bytes(), 0o700)
    return target


def prepare(repo, preflight):
    require(REAL_PROVISIONING_LINKED and not preflight["holds"], "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
    require(hostname() == HOST, "R4H_NOT_MINIPC_HOST")
    require(os.geteuid() == 0, "R4H_ROOT_REQUIRED")
    ensure_archive_dirs()
    staged = stage_launcher_copy()
    evidence = RESERVATION
    require(not lexists(evidence), "R4H_EVIDENCE_EXISTS")
    evidence.mkdir(mode=0o700)
    write_once(evidence / "preflight.json", encode(preflight) + b"\n")
    write_once(evidence / "merged-conflicts.json",
               encode(preflight["observations"]["merged_conflicts"]) + b"\n")
    return {
        "purpose": PURPOSE,
        "mode": "prepare",
        "staged_launcher": str(staged),
        "evidence": str(evidence),
        "holds": preflight["holds"],
        "execution_ready": preflight["execution_ready"],
        "provision_ready": preflight["provision_ready"],
        "production_admission": "HOLD",
        "host_engine_paths_created": False,
        "merged_gates_flipped": False,
    }


def _cap_zero():
    status = Path("/proc/self/status").read_text()
    caps = {k: v.strip() for line in status.splitlines() if ":" in line
            for k, v in [line.split(":", 1)]}
    require(all(int(caps[key], 16) == 0 for key in
                ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")),
            "R4H_CAPABILITIES")
    require(caps.get("NoNewPrivs") == "1", "R4H_NO_NEW_PRIVS")


def _namespaces():
    return {key: os.readlink("/proc/self/ns/" + key) for key in NAMESPACES}


def execute_blocked(preflight, reason):
    return {
        "purpose": PURPOSE,
        "mode": "execute",
        "status": "HOLD",
        "code": reason,
        "holds": preflight["holds"],
        "scenarios_attempted": [],
        "production_admission": "HOLD",
        "automatic_retry": False,
        "actual_pass_claimed": False,
    }


def _run(cmd, timeout=15):
    return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)



def _path_identity(path):
    st = Path(path).lstat()
    return (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode), st.st_uid)


def _mount_identity(path):
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        rows = Path("/proc/self/fdinfo/" + str(fd)).read_text().splitlines()
        ids = [row.split(":", 1)[1].strip() for row in rows if row.startswith("mnt_id:")]
        require(len(ids) == 1 and ids[0].isdigit(), "R4H_MOUNT_IDENTITY")
        return (int(ids[0]), st.st_dev, st.st_ino)
    finally:
        os.close(fd)


def cleanup_owned():
    """Reap only direct owned children; refuse changed mount/netns identities."""
    errors = []
    if any(OWNED[k] for k in ("pids", "mounts", "netns")):
        if OWNED_NS is None or _namespaces() != OWNED_NS:
            return ["R4H_CLEANUP_NAMESPACE_DRIFT"]
    pending = []
    for proc in OWNED["pids"]:
        try:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pending.append(proc)
            errors.append("R4H_CLEANUP_PID_REMAIN")
    OWNED["pids"][:] = pending
    if pending:
        return errors
    # Netns handle lives under isolated /run, so remove before its mount.
    remaining = []
    for name, ident in reversed(OWNED["netns"]):
        try:
            require(_path_identity(Path("/run/netns") / name) == ident, "R4H_CLEANUP_NETNS_DRIFT")
            require(_run(["ip", "netns", "delete", name], timeout=10).returncode == 0,
                    "R4H_CLEANUP_NETNS")
        except (Hold, OSError, subprocess.SubprocessError):
            errors.append("R4H_CLEANUP_NETNS")
            remaining.append((name, ident))
    OWNED["netns"][:] = list(reversed(remaining))
    if remaining:
        return errors
    pending_mounts = []
    for target, ident in reversed(OWNED["mounts"]):
        try:
            require(_mount_identity(target) == ident, "R4H_CLEANUP_MOUNT_DRIFT")
            require(_run(["umount", target], timeout=10).returncode == 0, "R4H_CLEANUP_MOUNT")
        except (Hold, OSError, subprocess.SubprocessError):
            errors.append("R4H_CLEANUP_MOUNT")
            pending_mounts.append((target, ident))
            # Do not unmount ancestors of a resource whose identity is unknown.
            index = OWNED["mounts"].index((target, ident))
            pending_mounts.extend(reversed(OWNED["mounts"][:index]))
            break
    OWNED["mounts"][:] = list(reversed(pending_mounts))
    return errors


def install_identity_maps():
    uid_map = Path("/proc/self/uid_map").read_text().split()
    if uid_map[:3] == ["0", "0", "4294967295"]:
        return
    Path("/proc/self/setgroups").write_text("deny\n")
    Path("/proc/self/uid_map").write_text("0 0 4294967295\n")
    Path("/proc/self/gid_map").write_text("0 0 4294967295\n")
    require(os.geteuid() == 0, "R4H_USERNS_MAP")


def _mount(args, target):
    result = _run(["mount", *args], timeout=15)
    require(result.returncode == 0, "R4H_MOUNT_FAILED")
    OWNED["mounts"].append((str(target), _mount_identity(target)))


def stage_host_inputs(repo):
    """Copy reviewed sources and independent inbox into archive staging before overlays."""
    require(TOOLS.is_dir(), "R4H_ARCHIVE_DIR")
    require(not lexists(HOST_STAGE), "R4H_STAGE_ALREADY_EXISTS")
    HOST_STAGE.mkdir(mode=0o700)
    app_src = repo / "backend/app"
    require(app_src.is_dir(), "R4H_LAB_SOURCE_MISSING")
    shutil.copytree(app_src, HOST_STAGE / "app", symlinks=False)
    shutil.copy2(Path(__file__).resolve(), HOST_STAGE / "md08f5n_r4h_minipc_launcher.py")
    etc_dst = HOST_STAGE / "etc"
    etc_dst.mkdir(mode=0o700)
    for name in ("passwd", "group", "nsswitch.conf", "localtime"):
        source = Path("/etc") / name
        if source.is_file():
            shutil.copy2(source, etc_dst / name)
    if INBOX.is_dir():
        shutil.copytree(INBOX, HOST_STAGE / "inbox", symlinks=False)
    return {"app": str(HOST_STAGE / "app"),
            "inbox": str(HOST_STAGE / "inbox") if (HOST_STAGE / "inbox").is_dir() else None}


def isolate_mounts():
    require(REAL_PROVISIONING_LINKED and OWNED_NS is not None and _namespaces() == OWNED_NS,
            "R4H_NAMESPACE_NOT_ISOLATED")
    require(_run(["mount", "--make-rprivate", "/"]).returncode == 0, "R4H_MOUNT_PRIVATE")
    for parent in (Path("/opt"), Path("/var/lib"), Path("/etc"), Path("/run"), Path("/home")):
        require(parent.is_dir(), "R4H_OVERLAY_PARENT_MISSING")
    require(HOST_STAGE.is_dir(), "R4H_STAGE_MISSING")
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/opt"], "/opt")
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/var/lib"], "/var/lib")
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/etc"], "/etc")
    for name in ("passwd", "group", "nsswitch.conf", "localtime"):
        source = HOST_STAGE / "etc" / name
        if source.is_file():
            target = Path("/etc") / name
            target.write_bytes(source.read_bytes())
            os.chmod(target, 0o644)
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/run"], "/run")
    STAGE.mkdir(mode=0o700)
    for child in HOST_STAGE.iterdir():
        target = STAGE / child.name
        if child.is_dir():
            shutil.copytree(child, target, symlinks=False)
        else:
            shutil.copy2(child, target)
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/home"], "/home")
    for path in (ENGINE_RUNTIME, ENGINE_ROOT, ENGINE_ANCHOR.parent, ENGINE_RUN,
                 LAB_DATA, LAB_CONFIG, LAB_PG):
        path.mkdir(mode=0o755 if path != ENGINE_RUN else 0o710, parents=True, exist_ok=True)
    os.chmod(ENGINE_RUN, 0o710)
    try:
        os.setxattr(ENGINE_RUN, "system.posix_acl_access", ROOT_ACL)
    except OSError as exc:
        raise Hold("R4H_ROOT_ACL") from exc
    require(os.getxattr(ENGINE_RUN, "system.posix_acl_access") == ROOT_ACL, "R4H_ROOT_ACL")
    for forbidden in (HOME, Path("/run/docker.sock"), Path("/var/run/docker.sock"),
                      Path("/var/lib/docker"), PRODUCTION_RUNTIME):
        require(not lexists(forbidden), "R4H_FORBIDDEN_VISIBLE")


def isolate_network():
    require(REAL_PROVISIONING_LINKED and OWNED_NS is not None and _namespaces() == OWNED_NS,
            "R4H_NAMESPACE_NOT_ISOLATED")
    require(_run(["ip", "link", "set", "lo", "up"]).returncode == 0, "R4H_LOOPBACK")
    names = set(os.listdir("/sys/class/net"))
    require(names == {"lo"}, "R4H_NETWORK_NOT_LOOPBACK")
    added = _run(["ip", "netns", "add", PEER_NETNS])
    require(added.returncode == 0, "R4H_PEER_NETNS")
    OWNED["netns"].append((PEER_NETNS, _path_identity(Path("/run/netns") / PEER_NETNS)))
    peer_lo = _run(["ip", "netns", "exec", PEER_NETNS, "ip", "link", "set", "lo", "up"])
    require(peer_lo.returncode == 0, "R4H_PEER_LOOPBACK")
    runner_net = os.readlink("/proc/self/ns/net")
    peer_net = _run(["ip", "netns", "exec", PEER_NETNS, "readlink", "/proc/self/ns/net"])
    require(peer_net.returncode == 0 and peer_net.stdout.strip() != runner_net, "R4H_PEER_NET_SAME")
    return {"runner_net": runner_net, "peer_net": peer_net.stdout.strip(), "ifaces": sorted(names)}


def start_dedicated_pg17(pg):
    postgres = Path(pg["postgres"])
    initdb = Path(pg["initdb"])
    require(postgres.is_file() and initdb.is_file(), "R4H_PG17_BINARIES_MISSING")
    require(not lexists(LAB_DATA / "PG_VERSION"), "R4H_PGDATA_EXISTS")
    uid70 = pwd.getpwuid(70)
    for path in (LAB_DATA, LAB_CONFIG, LAB_PG):
        os.chown(path, 70, uid70.pw_gid)
        os.chmod(path, 0o700)
    init = subprocess.run(
        ["setpriv", "--reuid=70", "--regid=" + str(uid70.pw_gid), "--clear-groups", "--no-new-privs",
         str(initdb), "-D", str(LAB_DATA), "--auth=trust", "--username=folio",
         "--encoding=UTF8", "--no-locale"],
        check=False, capture_output=True, text=True, timeout=60,
    )
    require(init.returncode == 0, "R4H_INITDB_FAILED")
    proc = subprocess.Popen(
        ["setpriv", "--reuid=70", "--regid=" + str(uid70.pw_gid), "--clear-groups", "--no-new-privs",
         str(postgres), "-D", str(LAB_DATA), "-k", str(LAB_PG), "-p", "55432",
         "-c", "listen_addresses=", "-c", "unix_socket_permissions=0700"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    OWNED["pids"].append(proc)
    deadline = time.time() + 15
    while time.time() < deadline:
        if ENGINE_SOCKET.exists():
            info = ENGINE_SOCKET.lstat()
            require(stat.S_ISSOCK(info.st_mode) and info.st_uid == 70, "R4H_PG_SOCKET")
            return proc.pid
        if proc.poll() is not None:
            raise Hold("R4H_PG_START_FAILED")
        time.sleep(0.1)
    raise Hold("R4H_PG_START_TIMEOUT")



def baseline_catalog(rows):
    require(type(rows) is list and len(rows) == 189 and
            all(type(row) is list and len(row) == 3 and
                all(type(item) is str or item is None for item in row) for row in rows),
            "R4H_CATALOG_BASELINE_ROWS")
    encoded = encode(rows)
    require(len(encoded) <= 2097152 and digest(encoded) == BASELINE_CATALOG_SHA,
            "R4H_CATALOG_BASELINE_DIGEST")
    return {"observed_rows": len(rows), "catalog_sha256": digest(encoded),
            "required_baseline_rows": 189, "production_admission": "HOLD"}


def observe_lab_catalog(pg):
    sql = ("BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; "
           "SET LOCAL search_path=pg_catalog,pg_temp; "
           "SELECT coalesce(json_agg(json_build_array(kind,name,material) "
           "ORDER BY kind COLLATE \"C\",name COLLATE \"C\",material COLLATE \"C\"),'[]'::json) FROM ("
           + CATALOG_SQL + ") reviewed; ROLLBACK;")
    completed = subprocess.run(
        [str(pg["psql"]), "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
         "-h", str(LAB_PG), "-p", "55432", "-U", "folio", "-d", "folio", "-c", sql],
        check=False, capture_output=True, text=True, timeout=10,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "PGPASSFILE": "/nonexistent/r4h-passfile"},
    )
    require(completed.returncode == 0 and not completed.stderr and
            len(completed.stdout.encode()) <= 2097152, "R4H_CATALOG_UNREADABLE")
    return baseline_catalog(json.loads(completed.stdout))


def apply_independent_schema(pg):
    schema = STAGE / "inbox" / "catalog-schema.sql"
    if not schema.is_file():
        raise Hold("R4H_CATALOG_SCHEMA_NOT_PROVISIONED")
    raw, info = read_bytes(schema, 2_097_152)
    require(info.st_uid in (0, 1000), "R4H_CATALOG_SCHEMA_OWNER")
    completed = subprocess.run(
        [str(pg["psql"]), "-h", str(LAB_PG), "-p", "55432", "-U", "folio", "-d", "folio",
         "-v", "ON_ERROR_STOP=1", "-f", str(schema)],
        check=False, capture_output=True, text=True, timeout=30,
        env={**os.environ, "PGPASSFILE": "/dev/null"},
    )
    require(completed.returncode == 0, "R4H_CATALOG_SCHEMA_APPLY")
    return digest(raw)


def stage_lab_runtime(repo):
    require(REAL_PROVISIONING_LINKED and OWNED_NS is not None and _namespaces() == OWNED_NS,
            "R4H_NAMESPACE_NOT_ISOLATED")
    source_app = STAGE / "app"
    require(source_app.is_dir(), "R4H_LAB_SOURCE_MISSING")
    runtime_app = ENGINE_RUNTIME / "app"
    if runtime_app.exists():
        shutil.rmtree(runtime_app)
    shutil.copytree(source_app, runtime_app, symlinks=False)
    inbox = STAGE / "inbox"
    tree = inbox / "runtime-tree"
    venv_src = tree / "venv" if (tree / "venv").is_dir() else inbox / "candidate-venv"
    require(venv_src.is_dir(), "R4H_CANDIDATE_VENV_MISSING")
    venv_dst = ENGINE_RUNTIME / "venv"
    if venv_dst.exists():
        shutil.rmtree(venv_dst)
    shutil.copytree(venv_src, venv_dst, symlinks=False)
    validation = runtime_app / "md08_f5n_r4g_validation.py"
    text = validation.read_text(encoding="utf-8")
    require("LAB_EXECUTION_READY = False" in text, "R4H_LAB_GATE_SOURCE")
    require("LIVE_ENABLED = False" in (runtime_app / "md08_f5n_deadline.py").read_text(encoding="utf-8"),
            "R4H_LAB_GATE_SOURCE")
    validation.write_text(text.replace("LAB_EXECUTION_READY = False", "LAB_EXECUTION_READY = True", 1),
                          encoding="utf-8")
    for path in ENGINE_RUNTIME.rglob("*"):
        os.chown(path, 0, 0)
        if path.is_dir():
            os.chmod(path, 0o555)
        elif path.is_file():
            os.chmod(path, 0o555 if os.access(path, os.X_OK) else 0o444)
    os.chmod(ENGINE_RUNTIME, 0o555)
    _mount(["--bind", str(ENGINE_RUNTIME), str(ENGINE_RUNTIME)], ENGINE_RUNTIME)
    require(_run(["mount", "-o", "remount,ro,bind", str(ENGINE_RUNTIME)]).returncode == 0 and
            bool(os.statvfs(ENGINE_RUNTIME).f_flag & os.ST_RDONLY), "R4H_RUNTIME_RO")
    return digest(validation.read_bytes())


def independent_engine_ready(preflight, catalog):
    missing = []
    pins = preflight["observations"]["independent_pins"]
    venv = preflight["observations"]["candidate_venv"]
    if pins.get("missing_inputs"):
        missing.extend(pins["missing_inputs"])
    if venv.get("pin_verified") is not True:
        missing.append("candidate_venv_pin")
    if catalog.get("observed_rows") != 189 or catalog.get("catalog_sha256") != BASELINE_CATALOG_SHA:
        missing.append("catalog_baseline_189_exact_digest")
    inbox = STAGE / "inbox"
    if not lexists(inbox / "review.json") or not lexists(inbox / "review.sha256"):
        missing.append("review_anchor")
    return missing


def copy_independent_inputs():
    inbox = STAGE / "inbox"
    require(inbox.is_dir(), "R4H_INDEPENDENT_INPUTS_MISSING")
    for name in ("review.json", "review.sha256"):
        require(lexists(inbox / name), "R4H_INDEPENDENT_INPUTS_INCOMPLETE")
    shutil.copy2(inbox / "review.json", ENGINE_ROOT / "review.json")
    shutil.copy2(inbox / "review.sha256", ENGINE_ANCHOR)
    for path in inbox.iterdir():
        if path.name.startswith(("launch-review-", "owner-process-", "peer-",
                                 "initial-state-", "timer-facts-", "catalog-evidence-",
                                 "reviewed-")):
            target_root = ENGINE_RUN if path.name.startswith("owner-") else ENGINE_ROOT
            shutil.copy2(path, target_root / path.name)
    for name in ("pg_hba.conf", "md08-tls.conf"):
        require(lexists(inbox / name), "R4H_LAB_HBA_TLS_NOT_PROVISIONED")
        shutil.copy2(inbox / name, LAB_CONFIG / name)
    os.chmod(ENGINE_ROOT / "review.json", 0o444)
    os.chmod(ENGINE_ANCHOR, 0o444)


def invoke_existing_engine(scenario):
    python = ENGINE_RUNTIME / "venv/bin/python"
    require(python.is_file(), "R4H_LAB_PYTHON_MISSING")
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    completed = subprocess.run(
        ["setpriv", "--no-new-privs", "--bounding-set=-all", "--inh-caps=-all",
         "--ambient-caps=-all", str(python), "-I", "-B", "-c",
         "import sys; sys.path.insert(0, '/opt/folio-sentry/f5n-r4g-validation'); "
          "from app.md08_f5n_r4g_validation import run_validation; print(run_validation())"],
        check=False, capture_output=True, text=True, timeout=R7_TOTAL + 5, env=env,
    )
    return {
        "scenario": scenario,
        "returncode": completed.returncode,
        "stdout_sha256": digest((completed.stdout or "").encode()),
        "stderr_sha256": digest((completed.stderr or "").encode()),
        "production_admission": "HOLD",
    }



def prior_closure_present(run):
    require(type(run) is str and HEX64.fullmatch(run) is not None, "R4H_RUN_ID")
    # Reuse the unchanged engine's strict archive auditor. Presence alone is
    # insufficient; this function does not issue closure or archive pins.
    command = ("import sys; sys.path.insert(0, '/opt/folio-sentry/f5n-r4g-validation'); "
               "from app import md08_f5n_r4g_validation as v; "
               "v._prior_complete(v.ROOT / ('run-' + sys.argv[1]))")
    result = subprocess.run(
        ["setpriv", "--no-new-privs", "--bounding-set=-all", "--inh-caps=-all",
         "--ambient-caps=-all", str(ENGINE_RUNTIME / "venv/bin/python"),
         "-I", "-B", "-c", command, run], check=False, capture_output=True,
        timeout=10, env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
    return result.returncode == 0


def provision_and_execute(repo, preflight, host_namespaces, attempted):
    global OWNED_NS
    require(REAL_PROVISIONING_LINKED, "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
    require(os.environ.get("FOLIOSENTRY_R4H_ISOLATED") == "1", "R4H_NAMESPACE_REEXEC_REQUIRED")
    current = _namespaces()
    require(os.getpid() == 1 and all(current[key] != host_namespaces[key] for key in NAMESPACES),
            "R4H_NAMESPACE_NOT_ISOLATED")
    install_identity_maps()
    OWNED_NS = current
    stage_host_inputs(repo)
    isolate_mounts()
    network = isolate_network()
    pg = preflight["observations"]["pg17"]
    start_dedicated_pg17(pg)
    observations = {
        "namespaces": current,
        "host_namespaces": host_namespaces,
        "network": network,
        "socket": str(ENGINE_SOCKET),
        "socket_uid": ENGINE_SOCKET.lstat().st_uid,
        "uids": {str(uid): pwd.getpwuid(uid).pw_name for uid in UIDS},
    }
    schema_applied = False
    try:
        apply_independent_schema(pg)
        schema_applied = True
    except Hold as exc:
        observations["schema_hold"] = exc.args[0]
    catalog = observe_lab_catalog(pg)
    observations["catalog"] = catalog
    observations["schema_applied"] = schema_applied
    missing = independent_engine_ready(preflight, catalog)
    if missing:
        raise Hold("R4H_INDEPENDENT_PROVISION_INCOMPLETE")
    copy_independent_inputs()
    stage_lab_runtime(repo)
    drop = subprocess.run(
        ["setpriv", "--no-new-privs", "--bounding-set=-all", "--inh-caps=-all",
         "--ambient-caps=-all", sys.executable, "-I", "-B",
         str(STAGE / "md08f5n_r4h_minipc_launcher.py"),
         "--caps-dropped-observe"],
        check=False, capture_output=True, text=True, timeout=10,
    )
    require(drop.returncode == 0, "R4H_CAP_DROP")
    for scenario in SCENARIOS:
        review = json.loads((ENGINE_ROOT / "review.json").read_text(encoding="utf-8"))
        require(review.get("scenario") == scenario, "R4H_SCENARIO_MANIFEST_MISMATCH")
        record = {"scenario": scenario, "status": "ATTEMPTED_NO_RESULT"}
        attempted.append(record)
        result = invoke_existing_engine(scenario)
        record.update(result)
        if result["returncode"] != 0:
            raise Hold("R4H_SCENARIO_HOLD")
        run = review.get("run")
        require(type(run) is str and HEX64.fullmatch(run) is not None, "R4H_RUN_ID")
        if scenario != SCENARIOS[-1]:
            require(prior_closure_present(run), "R4H_INDEPENDENT_CLOSURE_NOT_PREISSUED")
            # Next review has to bind a fresh cluster baseline, live roles
            # and source generation. A pre-copied review is not authority.
            raise Hold("R4H_NEXT_DYNAMIC_REVIEW_NOT_CONNECTED")
    return {
        "purpose": PURPOSE,
        "mode": "execute",
        "status": "HOLD",
        "code": "R4H_ENGINE_RETURNED_WITHOUT_INDEPENDENT_ARCHIVE_REVIEW",
        "observations": observations,
        "scenarios_attempted": attempted,
        "production_admission": "HOLD",
        "automatic_retry": False,
        "actual_pass_claimed": False,
    }



def execute(repo, preflight, prepared):
    """Never treat a child return code, timeout or cleanup failure as PASS."""
    require(hostname() == HOST, "R4H_NOT_MINIPC_HOST")
    require(os.geteuid() == 0, "R4H_ROOT_REQUIRED")
    require(REAL_PROVISIONING_LINKED, "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
    if preflight["provision_holds"]:
        return execute_blocked(preflight, preflight["provision_holds"][0])
    host_ns = preflight["observations"]["host_namespaces"]
    evidence = Path(prepared["evidence"])
    attempted = []
    try:
        result = provision_and_execute(repo, preflight, host_ns, attempted)
    except (Hold, OSError, subprocess.SubprocessError) as exc:
        code = str(exc) if isinstance(exc, Hold) else type(exc).__name__
        result = execute_blocked(preflight, code)
        result["scenarios_attempted"] = attempted
    finally:
        try:
            cleanup_errors = cleanup_owned()
        except (Hold, OSError, subprocess.SubprocessError):
            cleanup_errors = ["R4H_CLEANUP_UNVERIFIED"]
    result["cleanup_errors"] = cleanup_errors
    if cleanup_errors:
        result["status"] = "HOLD"
        result["actual_pass_claimed"] = False
    result["holds"] = preflight["holds"]
    result["evidence"] = str(evidence)
    return result


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="md08f5n_r4h_minipc_launcher")
    parser.add_argument("--confirm", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--isolated-child", action="store_true")
    parser.add_argument("--caps-dropped-observe", action="store_true")
    parser.add_argument("--evidence", default="")
    return parser.parse_args(argv)


def default_repo():
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "backend/app/md08_f5n_r4g_validation.py").is_file():
            return parent
    return Path("/home/ramza/.foliosentry-archive/tools/reviewed-src")


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.caps_dropped_observe:
        _cap_zero()
        print(json.dumps({"capabilities": "zero", "nnp": True}, sort_keys=True))
        return 0
    repo = Path(args.repo) if args.repo else default_repo()
    if args.isolated_child:
        require(REAL_PROVISIONING_LINKED, "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
        require(os.environ.get("FOLIOSENTRY_R4H_ISOLATED") == "1", "R4H_NAMESPACE_REEXEC_REQUIRED")
        require(hostname() == HOST and os.geteuid() == 0, "R4H_ROOT_REQUIRED")
        preflight = json.loads(os.environ["FOLIOSENTRY_R4H_PREFLIGHT"])
        prepared = {"evidence": args.evidence}
        result = execute(repo, preflight, prepared)
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0 if result.get("status") != "HOLD" else 2
    preflight = collect_preflight(repo)
    if args.preflight_only or args.confirm != CONFIRM:
        print(json.dumps(preflight, sort_keys=True, indent=2))
        return 0 if not preflight["holds"] else 2
    if hostname() != HOST:
        result = execute_blocked(preflight, "R4H_NOT_MINIPC_HOST")
        print(json.dumps(result, sort_keys=True, indent=2))
        return 2
    if os.geteuid() != 0:
        result = execute_blocked(preflight, "R4H_ROOT_REQUIRED")
        print(json.dumps(result, sort_keys=True, indent=2))
        return 2
    # Do not reserve, stage, unshare or create any resource on a preflight HOLD.
    if preflight["provision_holds"] or not REAL_PROVISIONING_LINKED:
        reason = preflight["provision_holds"][0] if preflight["provision_holds"] else "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED"
        print(json.dumps(execute_blocked(preflight, reason), sort_keys=True, indent=2))
        return 2
    with operating_locks() as check:
        check()
        return _execute_confirmed(repo, preflight, check)


def _execute_confirmed(repo, preflight, check):
    require(REAL_PROVISIONING_LINKED, "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
    check()
    prepared = prepare(repo, preflight)
    host_ns = preflight["observations"]["host_namespaces"]
    env = dict(os.environ)
    env["FOLIOSENTRY_R4H_ISOLATED"] = "1"
    env["FOLIOSENTRY_R4H_HOST_NS"] = json.dumps(host_ns, sort_keys=True)
    env["FOLIOSENTRY_R4H_PREFLIGHT"] = json.dumps(preflight, sort_keys=True)
    check()
    completed = subprocess.run(
        ["unshare", "--mount", "--net", "--pid", "--user", "--fork",
         "--propagation", "private", "--mount-proc", "--kill-child=KILL", sys.executable, "-I", "-B",
         str(Path(__file__).resolve()), "--isolated-child",
         "--repo", str(repo), "--confirm", CONFIRM, "--evidence", prepared["evidence"]],
        check=False, capture_output=True, text=True, timeout=300, env=env,
    )
    try:
        result = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        result = execute_blocked(preflight, "R4H_ISOLATED_CHILD_UNREADABLE")
        result["stderr_sha256"] = digest((completed.stderr or "").encode())
    try:
        check()
    except (Hold, OSError, subprocess.SubprocessError):
        result["status"] = "HOLD"
        result["actual_pass_claimed"] = False
        result["postcheck"] = "HOLD"
    result["prepare"] = prepared
    evidence = Path(prepared["evidence"])
    try:
        name = "provision-observation.json" if result.get("observations") else "execute-hold.json"
        if not lexists(evidence / name):
            write_once(evidence / name, encode(result) + b"\n")
    except (Hold, OSError):
        result["evidence_write"] = "HOLD"
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result.get("status") != "HOLD" else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Hold as exc:
        code = exc.args[0] if exc.args and type(exc.args[0]) is str else "R4H_HOLD"
        print(json.dumps(hold_record(code), sort_keys=True, indent=2))
        raise SystemExit(2)

