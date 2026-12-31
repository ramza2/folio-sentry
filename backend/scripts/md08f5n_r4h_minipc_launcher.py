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
import secrets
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
# R2 permits only the fixed Lab-only peer connector delta from #114.
# Keep the actual-execution interlock until the remaining dynamic role
# publication and full real provisioning are connected and independently reviewed.
REAL_PROVISIONING_LINKED = False
FIXED_PEER_AUTH_HOLD = "R4H_FIXED_PEER_SCRAM_CREDENTIAL_UNAVAILABLE"
LAB_PEER_PATH = "backend/app/md08_f5n_r4g_lab_peer.py"
LAB_PEER_BASE_BLOB = "59a251e991d5e67d78c6783f21471c923e9b5a73"
LAB_PEER_R2_BLOB = "22f301325f33c2edfc670e85e37dc6482338aee7"
BASELINE_HBA_SHA = "af0fdb739b67d1a552cd82c19311b813e753d4f651a61e6b563f48b55dca5e74"
BASELINE_TLS_SHA = "69177b088bdccce6952e1ffacde80acb1c751bb2984e9219a08da19d44f96c4d"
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
LAB_DB_NETNS = "f5n-r4h-db"
LAB_OTHER_NETNS = "f5n-r4h-other"
LAB_DB_IP = "10.88.0.1"
LAB_RELAY_IP = "10.88.0.2"
LAB_COMPARISON_IP = "10.88.0.3"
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
    "catalog-schema.sha256",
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
    needed = ("unshare", "nsenter", "mount", "umount", "ip", "setpriv", "systemctl", "setfacl", "runuser")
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


def observe_merged_conflicts(repo=None):
    repo = default_repo() if repo is None else repo
    try:
        raw, _ = read_bytes(repo / LAB_PEER_PATH, 1048576, noatime=True)
        blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    except (Hold, OSError):
        blob = None
    fixed = blob == LAB_PEER_R2_BLOB
    return {
        "engine_root": str(ENGINE_ROOT),
        "engine_runtime": str(ENGINE_RUNTIME),
        "engine_anchor": str(ENGINE_ANCHOR),
        "engine_run": str(ENGINE_RUN),
        "forbidden_home": "/home/ramza",
        "catalog_baseline_rows": 189,
        "validation_catalog_scope": "ISOLATED_SYNTHETIC_INDEPENDENT_REVIEW",
        "archive_independent": str(ENGINE_ROOT / "independent-archives"),
        "fixed_peer_authentication": {
            "status": "CONNECTOR_SOURCE_PINNED_NOT_EXECUTED" if fixed else "HOLD",
            "code": None if fixed else FIXED_PEER_AUTH_HOLD,
            "reviewed_commit": REVIEWED_MAIN,
            "peer_blob": blob,
            "role": "folio",
            "required_peer_addresses": "DISTINCT_RFC1918",
            "hba_authentication": "scram-sha-256",
            "peer_secret_source": "ROOT_PRIVATE_RUN_SCOPED_LAB_ONLY",
            "actual_pg_connection_attempts": 0,
        },
    }, [] if fixed else [FIXED_PEER_AUTH_HOLD]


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
        head = git("rev-parse", "HEAD").strip().decode()
        require(re.fullmatch("[0-9a-f]{40}", head) is not None, "R4H_REVIEWED_SOURCE_COMMIT")
        require(git("merge-base", head, REVIEWED_MAIN).strip().decode() == REVIEWED_MAIN,
                "R4H_REVIEWED_SOURCE_COMMIT")
        facts["candidate_commit"] = head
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
            if path == LAB_PEER_PATH:
                require(sha == LAB_PEER_BASE_BLOB and actual == LAB_PEER_R2_BLOB,
                        "R4H_R2_PEER_BLOB_DRIFT")
            else:
                require(actual == sha, "R4H_SOURCE_BLOB_DRIFT")
            files[path] = actual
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
        ("merged_conflicts", lambda: observe_merged_conflicts(repo)),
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
        unique.extend(("R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED",
                       "R4H_DYNAMIC_REVIEW_ROLE_PUBLICATION_REQUIRED",
                       "R4H_LAB_FRESH_LINKED_MD06_REQUIRED"))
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
        require(INBOX.resolve(strict=True)==INBOX,"R4H_INPUT_ALIAS")
        dest=HOST_STAGE/"inbox"; dest.mkdir(mode=0o700)
        for source in INBOX.iterdir():
            if source.is_dir():
                continue  # runtime tree comes only from the verified candidate
            raw,info=read_bytes(source,2097152,noatime=True)
            require(info.st_uid==0 and not info.st_mode&0o022,"R4H_INDEPENDENT_INPUT_OWNER")
            write_once(dest/source.name,raw)
    records=verify_candidate(CANDIDATE_ROOT,CANDIDATE_HISTORY)
    shutil.copytree(CANDIDATE_ROOT/"venv",HOST_STAGE/"candidate-venv",symlinks=False)
    verify_candidate(CANDIDATE_ROOT,CANDIDATE_HISTORY)
    for name,item in records.items():
        if item[1]=="file":
            copied,_=read_bytes(HOST_STAGE/"candidate-venv"/name,64*1024*1024,allow_empty=True)
            require(digest(copied)==item[2],"R4H_CANDIDATE_STAGE_DRIFT")
    md06_files=HOST_STAGE/"md06";md06_files.mkdir(mode=0o700)
    facts,holds=observe_md06_sources()
    require(not holds,"R4H_MD06_SIX_SOURCE_INCOMPLETE")
    for name in SIX_SOURCES:
        parent=MD06_SHARED if name in SIX_SOURCES[-2:] else MD06_PROJECTION
        raw,info=read_bytes(parent/name,65536,noatime=True)
        require(info.st_uid==1000 and digest(raw)==facts["digests"][name],"R4H_MD06_SOURCE_DRIFT")
        write_once(md06_files/name,raw)
    require(observe_md06_sources()==(facts,[]),"R4H_MD06_SOURCE_DRIFT")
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
    os.chmod(ENGINE_ROOT, 0o700)
    os.chmod(ENGINE_RUN, 0o710)
    _mount(["-t","sysfs","-o","ro,nosuid,nodev,noexec","sysfs","/sys"],"/sys")
    try:
        os.setxattr(ENGINE_RUN, "system.posix_acl_access", ROOT_ACL)
    except OSError as exc:
        raise Hold("R4H_ROOT_ACL") from exc
    require(os.getxattr(ENGINE_RUN, "system.posix_acl_access") == ROOT_ACL, "R4H_ROOT_ACL")
    for forbidden in (HOME, Path("/run/docker.sock"), Path("/var/run/docker.sock"),
                      Path("/var/lib/docker"), PRODUCTION_RUNTIME):
        require(not lexists(forbidden), "R4H_FORBIDDEN_VISIBLE")


def isolate_network():
    """Runner stays loopback-only. DB and two distinct peers use private
    point-to-point /32 veth routes in *other* owned network namespaces.
    No host bridge, published port, NAT, uplink or default route.
    """
    _isolated_lab_guard()
    def ip(*args):
        result=_run(["ip",*args])
        require(result.returncode==0,"R4H_LAB_NETWORK")
        return result.stdout
    ip("link","set","lo","up")
    require(set(os.listdir("/sys/class/net"))=={"lo"},"R4H_NETWORK_NOT_LOOPBACK")
    for name in (LAB_DB_NETNS,PEER_NETNS,LAB_OTHER_NETNS):
        require(not lexists(Path("/run/netns")/name),"R4H_PEER_NETNS_EXISTS")
        ip("netns","add",name)
        OWNED["netns"].append((name,_path_identity(Path("/run/netns")/name)))
        ip("-n",name,"link","set","lo","up")
    ip("-n",LAB_DB_NETNS,"address","add",LAB_DB_IP+"/32","dev","lo")
    for i,(name,address) in enumerate(((PEER_NETNS,LAB_RELAY_IP),
                                        (LAB_OTHER_NETNS,LAB_COMPARISON_IP))):
        left,right="r4hdb"+str(i),"r4hpeer"+str(i)
        ip("link","add",left,"type","veth","peer","name",right)
        ip("link","set",left,"netns",LAB_DB_NETNS)
        ip("link","set",right,"netns",name)
        ip("-n",LAB_DB_NETNS,"link","set",left,"up")
        ip("-n",name,"address","add",address+"/32","dev",right)
        ip("-n",name,"link","set",right,"up")
        ip("-n",LAB_DB_NETNS,"route","add",address+"/32","dev",left,"src",LAB_DB_IP)
        ip("-n",name,"route","add",LAB_DB_IP+"/32","dev",right,"src",address)
    require(set(os.listdir("/sys/class/net"))=={"lo"},"R4H_NETWORK_NOT_LOOPBACK")
    identities={"runner":os.readlink("/proc/self/ns/net")}
    for key,name,expected_ifaces in (
            ("db",LAB_DB_NETNS,{"lo","r4hdb0","r4hdb1"}),
            ("relay",PEER_NETNS,{"lo","r4hpeer0"}),
            ("comparison",LAB_OTHER_NETNS,{"lo","r4hpeer1"})):
        q=_run(["nsenter","--net=/run/netns/"+name,"readlink","/proc/self/ns/net"])
        require(q.returncode==0 and re.fullmatch(r"net:\[[0-9]+\]",q.stdout.strip()) is not None,
                "R4H_PEER_NETNS")
        identities[key]=q.stdout.strip()
        interfaces=json.loads(ip("-n",name,"-j","link","show"))
        require({x["ifname"] for x in interfaces}==expected_ifaces,"R4H_LAB_NETWORK_IFACES")
        for family in ("-4","-6"):
            require(not any(r.get("dst")=="default" for r in
                            json.loads(ip("-n",name,family,"-j","route","show","table","all"))),
                    "R4H_LAB_DEFAULT_ROUTE")
    require(len(set(identities.values()))==4,"R4H_PEER_NET_SAME")
    return identities


def _isolated_lab_guard():
    require(REAL_PROVISIONING_LINKED and OWNED_NS is not None and _namespaces() == OWNED_NS
            and os.getpid() == 1 and os.geteuid() == 0
            and not lexists(HOME) and not lexists(Path("/run/docker.sock"))
            and not lexists(PRODUCTION_RUNTIME), "R4H_NAMESPACE_NOT_ISOLATED")


def lab_psql(pg, database, sql, *, timeout=10):
    """Fixed isolated socket; never inherit credentials, endpoint or psqlrc."""
    _isolated_lab_guard()
    require(database in ("postgres", "folio") and type(sql) is bytes
            and 0 < len(sql) <= 2097152, "R4H_LAB_SQL_SCOPE")
    return subprocess.run(
        [str(pg["psql"]), "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
         "-h", str(LAB_PG), "-p", "55432", "-U", "folio", "-d", database],
        input=sql, check=False, capture_output=True, timeout=timeout,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "PGPASSFILE": "/nonexistent/r4h-passfile"})


def _lab_exclusive_bytes(path, raw, uid=0, gid=0, mode=0o600):
    _isolated_lab_guard()
    require(path.is_absolute() and path.parent.resolve(strict=True)==path.parent
            and (ENGINE_RUN in path.parents or ENGINE_ROOT in path.parents),
            "R4H_LAB_FILE_SCOPE")
    fd=os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC, mode)
    try:
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
        require(os.write(fd,raw)==len(raw),"R4H_LAB_FILE_SHORT")
        os.fsync(fd)
    finally:
        os.close(fd)


def _baseline_config_bytes():
    hba, _ = read_bytes(STAGE / "inbox/pg_hba.conf", 8192)
    tls, _ = read_bytes(STAGE / "inbox/md08-tls.conf", 8192)
    require(digest(hba) == BASELINE_HBA_SHA and digest(tls) == BASELINE_TLS_SHA
            and tls == b"ssl = off\n", "R4H_LAB_BASELINE_CONFIG_PIN")
    return hba,tls


def start_dedicated_pg17(pg):
    _isolated_lab_guard()
    postgres = Path(pg["postgres"])
    initdb = Path(pg["initdb"])
    require(postgres.is_file() and initdb.is_file(), "R4H_PG17_BINARIES_MISSING")
    require(not lexists(LAB_DATA / "PG_VERSION"), "R4H_PGDATA_EXISTS")
    uid70 = pwd.getpwuid(70)
    require(uid70.pw_gid == 70, "R4H_LAB_PG_GID")
    hba,tls=_baseline_config_bytes()
    # Dedicated socket is the only route used by the cap-zero engine.
    # The DB net namespace (not the runner's) carries the private peer routes.
    for path in (LAB_DATA, LAB_PG):
        os.chown(path, 70, uid70.pw_gid)
        os.chmod(path, 0o700)
    # Config owner UID1000; PostgreSQL UID70 has read/traverse only.
    os.chown(LAB_CONFIG, 1000, 1000)
    os.chmod(LAB_CONFIG, 0o750)
    def split_acl(directory):
        undef=0xffffffff
        access=5 if directory else 4
        return struct.pack("<I",2)+b"".join(struct.pack("<HHI",*e) for e in (
            (1,7 if directory else 6,undef),(2,access,70),(4,0,undef),
            (16,access,undef),(32,0,undef)))
    os.setxattr(LAB_CONFIG,"system.posix_acl_access",split_acl(True))
    config=("data_directory = '%s'\nhba_file = '%s'\n"
            "port = 55432\nunix_socket_directories = '%s'\n"
            "unix_socket_permissions = 0770\nlisten_addresses = '10.88.0.1'\n"
            "password_encryption = 'scram-sha-256'\nlog_statement = 'none'\n"
            "include = 'md08-tls.conf'\n") % (LAB_DATA,LAB_CONFIG/"pg_hba.conf",LAB_PG)
    for name,raw in (("pg_hba.conf",hba),("md08-tls.conf",tls),
                     ("postgresql.conf",config.encode())):
        path=LAB_CONFIG/name
        _lab_exclusive_bytes(path,raw,1000,1000,0o640)
        os.setxattr(path,"system.posix_acl_access",split_acl(False))
        require(os.getxattr(path,"system.posix_acl_access")==split_acl(False),
                "R4H_LAB_CONFIG_ACL")
    # UID1000 only needs to stat the socket; no directory write.
    os.setxattr(LAB_PG,"system.posix_acl_access",struct.pack("<I",2)+b"".join(
        struct.pack("<HHI",*e) for e in ((1,7,0xffffffff),(2,1,0),(2,1,1000),
        (4,0,0xffffffff),(16,1,0xffffffff),(32,0,0xffffffff))))
    # SCRAM for all generated host HBA rows; the actual server is started
    # against the seven pinned baseline rows, not initdb's HBA.
    drop=["setpriv","--reuid=70","--regid="+str(uid70.pw_gid),"--clear-groups","--no-new-privs"]
    init = subprocess.run(drop+[str(initdb), "-D", str(LAB_DATA),
         "--auth-local=trust", "--auth-host=scram-sha-256", "--username=folio",
         "--encoding=UTF8", "--no-locale"],
        check=False, capture_output=True, timeout=60,
        env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
    require(init.returncode == 0, "R4H_INITDB_FAILED")
    require(lexists(Path("/run/netns")/LAB_DB_NETNS),"R4H_LAB_DB_NETNS")
    proc = subprocess.Popen(
        ["nsenter","--net=/run/netns/"+LAB_DB_NETNS,*drop,str(postgres),
         "-D",str(LAB_DATA),"-c","config_file="+str(LAB_CONFIG/"postgresql.conf")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
    OWNED["pids"].append(proc)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if ENGINE_SOCKET.exists():
            info = ENGINE_SOCKET.lstat()
            require(stat.S_ISSOCK(info.st_mode) and info.st_uid == 70, "R4H_PG_SOCKET")
            ready=lab_psql(pg,"postgres",b"SELECT 1;")
            require(ready.returncode==0 and ready.stdout.strip()==b"1", "R4H_PG_READY")
            create=lab_psql(pg,"postgres",b"CREATE DATABASE folio OWNER folio;")
            require(create.returncode==0 and not create.stderr,"R4H_LAB_DATABASE_CREATE")
            return proc
        if proc.poll() is not None:
            raise Hold("R4H_PG_START_FAILED")
        time.sleep(0.1)
    raise Hold("R4H_PG_START_TIMEOUT")


def provision_peer_scram(pg, run):
    """Generate only this isolated cluster's synthetic folio password.
    No production KIS token/approval, command-line or environment secret.
    Store in tmpfs, excluded from durable archive; the engine uses its fixed path.
    """
    _isolated_lab_guard()
    require(type(run) is str and HEX64.fullmatch(run) is not None,"R4H_RUN_ID")
    path=ENGINE_ROOT/("peer-scram-"+run+".secret")
    require(not lexists(path),"R4H_LAB_SCRAM_REPLAY")
    password=secrets.token_hex(32)
    sql=("SET password_encryption='scram-sha-256'; "
         "ALTER ROLE folio PASSWORD '"+password+"';").encode()
    result=lab_psql(pg,"folio",sql)
    require(result.returncode==0 and not result.stderr,"R4H_LAB_SCRAM_SET")
    proof=lab_psql(pg,"folio",b"SELECT rolpassword LIKE 'SCRAM-SHA-256$%' FROM pg_authid WHERE rolname='folio';")
    require(proof.returncode==0 and not proof.stderr and proof.stdout.strip()==b"t",
            "R4H_LAB_SCRAM_FORMAT")
    _lab_exclusive_bytes(path,password.encode()+b"\n")
    return _path_identity(path)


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
           + CATALOG_SQL + ") reviewed; ROLLBACK;").encode()
    completed=lab_psql(pg,"folio",sql)
    require(completed.returncode==0 and not completed.stderr and
            len(completed.stdout)<=2097152,"R4H_CATALOG_UNREADABLE")
    return baseline_catalog(json.loads(completed.stdout))


def apply_independent_schema(pg):
    _isolated_lab_guard()
    schema = STAGE / "inbox" / "catalog-schema.sql"
    raw, info = read_bytes(schema, 2097152)
    pin, pin_info = read_bytes(schema.with_suffix(".sha256"),65)
    require(info.st_uid==0 and pin_info.st_uid==0 and
            not info.st_mode&0o022 and not pin_info.st_mode&0o022
            and pin==digest(raw).encode()+b"\n", "R4H_CATALOG_SCHEMA_PIN")
    # This is an independently reviewed SQL-only restore. Never execute
    # psql shell/include meta-commands from a schema artifact.
    require(not any(line.lstrip().startswith(b"\\") for line in raw.splitlines()),
            "R4H_CATALOG_SCHEMA_META")
    completed=lab_psql(pg,"folio",raw,timeout=30)
    require(completed.returncode==0 and not completed.stderr,"R4H_CATALOG_SCHEMA_APPLY")
    return digest(raw)


def stage_lab_md06():
    _isolated_lab_guard()
    staged=STAGE/"md06"
    projection=ENGINE_RUN/"md06-projection"
    source=ENGINE_RUN/"md06-source"
    shared=ENGINE_RUN/"md06-shared"
    locks=ENGINE_RUN/"md06-locks"
    for path in (projection,source,shared,locks):
        path.mkdir(mode=0o700)
    for name in SIX_SOURCES:
        raw,info=read_bytes(staged/name,65536)
        require(info.st_uid==0 and not info.st_mode&0o022,"R4H_MD06_STAGE_FILE")
        dest=shared if name in SIX_SOURCES[-2:] else projection
        _lab_exclusive_bytes(dest/name,raw)
        if name in SIX_SOURCES[:3]:
            _lab_exclusive_bytes(source/name,raw)
    for path in (locks/"md08c4b-launcher.lock",shared/"md06-collector.lock"):
        _lab_exclusive_bytes(path,b"")
    return {name:digest(read_bytes(staged/name,65536)[0]) for name in SIX_SOURCES}


def stage_lab_runtime(repo):
    require(REAL_PROVISIONING_LINKED and OWNED_NS is not None and _namespaces() == OWNED_NS,
            "R4H_NAMESPACE_NOT_ISOLATED")
    source_app = STAGE / "app"
    require(source_app.is_dir(), "R4H_LAB_SOURCE_MISSING")
    runtime_app = ENGINE_RUNTIME / "app"
    require(not lexists(runtime_app), "R4H_RUNTIME_APP_EXISTS")
    shutil.copytree(source_app, runtime_app, symlinks=False)
    venv_src = STAGE / "candidate-venv"
    require(venv_src.is_dir(), "R4H_CANDIDATE_VENV_MISSING")
    venv_dst = ENGINE_RUNTIME / "venv"
    require(not lexists(venv_dst), "R4H_RUNTIME_VENV_EXISTS")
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
    """Legacy static review copies are never launch/closure authority.
    A live per-scenario root publisher must bind actual IDs instead.
    """
    raise Hold("R4H_DYNAMIC_REVIEW_ROLE_PUBLICATION_REQUIRED")


def _engine_modules():
    """Load only from the already mounted root-owned immutable Lab runtime."""
    _isolated_lab_guard()
    require(bool(os.statvfs(ENGINE_RUNTIME).f_flag & os.ST_RDONLY),"R4H_RUNTIME_RO")
    sys.path.insert(0,str(ENGINE_RUNTIME))
    from app import md08_f5n_r4g_validation as v, md08_f5n_r4g_archive as archive
    from app import md08_f5n_r4g_trace as trace, md08_f5n_r4g_lab as lab
    from app import md08_f5n_r4g_coordinator as coordinator
    from app import md08_f5n_r4g_machine as machine
    from app.md08_f5n_authority import process_identity
    require(all(Path(m.__file__).resolve().is_relative_to(ENGINE_RUNTIME)
                for m in (v,archive,trace,lab,coordinator,machine))
            and v.LAB_EXECUTION_READY and not v.d.LIVE_ENABLED
            and not v.ops.ENABLED and not v.tx.TRANSITION_ENABLED,"R4H_LAB_ENGINE_SOURCE")
    return v,archive,trace,lab,coordinator,machine,process_identity


def _fixed_engine_cmd(code,*args):
    return ["setpriv","--regid=70","--clear-groups","--no-new-privs",
            "--bounding-set=-all","--inh-caps=-all","--ambient-caps=-all",
            str(ENGINE_RUNTIME/"venv/bin/python"),"-I","-B","-c",
            "import sys; sys.path.insert(0, '/opt/folio-sentry/f5n-r4g-validation'); "+code,*args]


def _reap_owned_process(proc,timeout=3):
    """Only the exact Popen child; never kill a PID taken from a journal."""
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        raise Hold("R4H_PROCESS_TIMEOUT")


def invoke_existing_engine(scenario):
    """Bind dynamic launch authority to the actual new cap-zero engine parent.
    The child blocks on an inherited one-byte pipe before invoking #114.
    """
    v,_,_,_,coordinator,_,process_identity=_engine_modules()
    manifest_raw=v._read(v.MANIFEST,65536)
    manifest=json.loads(manifest_raw)
    require(manifest_raw==encode(manifest) and manifest["scenario"]==scenario,
            "R4H_SCENARIO_MANIFEST_MISMATCH")
    from app.md08_f5n_r4g_handoff import PURPOSE as HANDOFF_PURPOSE
    require(v.validate_manifest(manifest,time.time())==manifest,"R4H_MANIFEST")
    raw_fd,release_fd=os.pipe2(os.O_CLOEXEC)
    proc=None
    try:
        code=("import os; "
              "release=os.read(int(sys.argv[1]),1); os.close(int(sys.argv[1])); "
              "release==b'R' or sys.exit(2); "
              "from app.md08_f5n_r4g_validation import run_validation; "
              "import json; print(json.dumps(run_validation(),sort_keys=True,separators=(',',':')))")
        proc=subprocess.Popen(_fixed_engine_cmd(code,str(raw_fd)),pass_fds=(raw_fd,),
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                              env={"PATH":"/usr/bin:/bin"})
        OWNED["pids"].append(proc)
        os.close(raw_fd);raw_fd=-1
        identity=process_identity(proc.pid)
        require(proc.poll() is None and proc.pid!=os.getpid(),"R4H_ENGINE_START")
        launch={"purpose":HANDOFF_PURPOSE,"run":manifest["run"],
                "manifest_sha":digest(manifest_raw),"parent":identity,
                "initial_state_sha":manifest["initial_state_sha"],"production_admission":"HOLD"}
        coordinator._publish_validation_control(v.ROOT/("launch-review-"+manifest["run"]+".json"),encode(launch))
        require(process_identity(proc.pid)==identity and proc.poll() is None,"R4H_ENGINE_PARENT_DRIFT")
        require(os.write(release_fd,b"R")==1,"R4H_ENGINE_RELEASE")
        os.close(release_fd);release_fd=-1
        try:
            out,err=proc.communicate(timeout=R7_TOTAL+2)
        except subprocess.TimeoutExpired as exc:
            try:
                _reap_owned_process(proc,0)
            except (Hold, OSError, subprocess.SubprocessError) as cleanup:
                raise Hold("R4H_ENGINE_TIMEOUT_CLEANUP_HOLD") from cleanup
            raise Hold("R4H_ENGINE_TIMEOUT") from exc
        require(proc.returncode==0 and not err and len(out)<=65536,"R4H_ENGINE_HOLD")
        parsed=json.loads(out)
        require(parsed=={"scope":"ISOLATED_VALIDATION_CANDIDATE_ONLY",
                         "capture_sha":parsed.get("capture_sha"),"production_admission":"HOLD"}
                and type(parsed["capture_sha"]) is str and HEX64.fullmatch(parsed["capture_sha"]) is not None,
                "R4H_ENGINE_RESULT")
        return proc,parsed
    finally:
        if raw_fd>=0:os.close(raw_fd)
        if release_fd>=0:os.close(release_fd)
        if proc is not None and proc.poll() is None:
            # Outer namespace cleanup owns this exact child and records its
            # outcome separately from the original launch/validation error.
            # Do not replace a primary failure with a second exception.
            if sys.exc_info()[0] is None:
                _reap_owned_process(proc,0)


def publish_independent_closure(pg,run,postmaster,processes,result):
    """After actual child wait and a separate local-socket PG query, re-read
    the #114 originals, independently audit with its existing verifier,
    publish the reviewed archive, then use the existing prior-run gate.
    No synthesized monitor/peer/session records and no credential archival.
    """
    _isolated_lab_guard()
    require(type(run) is str and HEX64.fullmatch(run) is not None,"R4H_RUN_ID")
    require(postmaster in OWNED["pids"] and postmaster.poll() is None
            and bool(processes) and postmaster not in processes
            and len({p.pid for p in processes})==len(processes)
            and set(processes)==set(OWNED["pids"])-{postmaster},
            "R4H_CLOSURE_PROCESS_OWNERSHIP")
    for proc in processes:
        require(_reap_owned_process(proc)==0 and proc.poll()==0
                and not Path("/proc",str(proc.pid)).exists(),"R4H_CLOSURE_PROCESS_REMAINS")
    v,archive,trace,lab,coordinator,machine,_identity=_engine_modules()
    root=v.ROOT/("run-"+run);observer=v.ROOT/("observer-"+run)
    raw,source_sha=trace._read_complete_archive(root,0)
    independent,independent_sha=trace._read_complete_archive(observer,0)
    require("validation-hold.json" not in raw and "validation-complete.json" in raw
            and not set(raw)&set(independent),"R4H_CLOSURE_ORIGINAL_SET")
    manifest=json.loads(raw["validation-manifest.json"])
    require(manifest["run"]==run and raw["validation-manifest.json"]==v._read(v.MANIFEST,65536)
            and json.loads(raw["validation-complete.json"])=={
                "purpose":v.PURPOSE,"run":run,"capture_sha":result["capture_sha"],
                "production_admission":"HOLD"}
            and result["capture_sha"]==digest(raw["validation-capture.json"]),"R4H_CLOSURE_RUN")
    # Actual post-run observation, no role backend may remain. Use the
    # separately scoped admin connection and exclude only its own backend.
    query=b"""SELECT json_build_array(system_identifier::text,
        (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend'
         AND pid<>pg_backend_pid())) FROM pg_control_system();"""
    observed=lab_psql(pg,"folio",query)
    require(observed.returncode==0 and not observed.stderr
            and json.loads(observed.stdout)==[manifest["cluster"],0]
            and postmaster.poll() is None,"R4H_CLOSURE_SESSION_REMAINS")
    initial=json.loads(raw["validation-initial-state.json"])
    require(raw["validation-initial-state.json"]==v._read(v.ROOT/("initial-state-"+run+".json"),65536),
            "R4H_CLOSURE_INITIAL")
    refresh_raw=raw["validation-md06-refresh.json"];refresh=json.loads(refresh_raw)
    review={**initial["review_template"],"projection":refresh["after"]}
    document={**initial["document_template"],"projection":refresh["after"],
              "md06_generation":refresh["generation"],"md06_observation":refresh["observed"],
              "md06_refresh_receipt":digest(refresh_raw)}
    lab.verify_initial_binding(manifest,initial,review,document)
    bound=trace.validation_binding(review,document,raw["validation-refresh-proof.json"])
    require(machine.verify_session_originals(run,independent) is not None,"R4H_CLOSURE_SESSION_ORIGINALS")
    material={"purpose":archive.PURPOSE,"run":run,"source_sha":source_sha,
              "independent_sha":independent_sha,"review":review,"document":document,
              "bound":bound,"production_admission":"HOLD"}
    # This audit uses independent originals, not worker-created review/closure.
    combined=archive._combine(run,material,raw,independent)
    archive.require_r7_records(combined)
    checked=trace._audit_validation_records(combined,source_sha,review=review,document=document,bound=bound)
    require(checked["run"]==run and trace._read_complete_archive(root,0)==(raw,source_sha)
            and trace._read_complete_archive(observer,0)==(independent,independent_sha),
            "R4H_CLOSURE_SOURCE_DRIFT")
    coordinator._publish_validation_control(v.ROOT/("reviewed-archive-input-"+run+".json"),encode(material))
    published=archive.publish_validation_archive(run)
    require(published["run"]==run and published["source_sha"]==source_sha
            and published["production_admission"]=="HOLD","R4H_CLOSURE_ARCHIVE")
    closure={"purpose":"F5N_R4G_INDEPENDENT_CLOSURE_V1","run":run,
             "complete_sha":digest(raw["validation-complete.json"]),"archive_sha":published["archive_sha"],
             "worker_reaped":True,"owned_sessions_absent":True,"production_admission":"HOLD"}
    archive.verify_prior_archive(run,published["archive_sha"],raw["validation-complete.json"],
                                raw["validation-capture.json"],raw["validation-reservation.json"])
    coordinator._publish_validation_control(v.ROOT/("reviewed-closure-"+run+".json"),encode(closure))
    v._prior_complete(root)
    return closure


def prior_closure_present(run):
    require(type(run) is str and HEX64.fullmatch(run) is not None, "R4H_RUN_ID")
    # Reuse the unchanged engine's strict archive auditor. Presence alone is
    # insufficient; this function does not issue closure or archive pins.
    command = ("import sys; sys.path.insert(0, '/opt/folio-sentry/f5n-r4g-validation'); "
               "from app import md08_f5n_r4g_validation as v; "
               "v._prior_complete(v.ROOT / ('run-' + sys.argv[1]))")
    result = subprocess.run(
        ["setpriv", "--regid=70", "--clear-groups", "--no-new-privs", "--bounding-set=-all", "--inh-caps=-all",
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
    observations["schema_sha"]=apply_independent_schema(pg)
    observations["catalog"]=observe_lab_catalog(pg)
    observations["md06_digests"]=stage_lab_md06()
    stage_lab_runtime(repo)
    # The dynamic role/manifest publisher must create all per-scenario
    # authority and observe live owner/peer processes. No pre-issued
    # independent review is accepted as a replacement.
    raise Hold("R4H_DYNAMIC_REVIEW_ROLE_PUBLICATION_REQUIRED")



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

