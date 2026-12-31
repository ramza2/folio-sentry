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
import base64
import ast
import fcntl
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import posixpath
import resource
import tarfile
import re
import secrets
import select
import threading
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
# R2 permits only the fixed Lab-only peer and approved deadline deltas from #114.
# Actual execution remains interlocked until the newly connected physical
# PG17/runtime path is reviewed against MiniPC capabilities.
REAL_PROVISIONING_LINKED = False
FIXED_PEER_AUTH_HOLD = "R4H_FIXED_PEER_SCRAM_CREDENTIAL_UNAVAILABLE"
LAB_PEER_PATH = "backend/app/md08_f5n_r4g_lab_peer.py"
LAB_PEER_BASE_BLOB = "59a251e991d5e67d78c6783f21471c923e9b5a73"
LAB_PEER_R2_BLOB = "22f301325f33c2edfc670e85e37dc6482338aee7"
DEADLINE_PATH = "backend/app/md08_f5n_deadline.py"
DEADLINE_BASE_BLOB = "adedb5fd71f2de4963dc1971b433eb16bb604a29"
DEADLINE_R2_FIX_BLOB = "807910d2f5d12c27219f3899f97007877cf3f50e"
BASELINE_HBA_SHA = "af0fdb739b67d1a552cd82c19311b813e753d4f651a61e6b563f48b55dca5e74"
BASELINE_TLS_SHA = "69177b088bdccce6952e1ffacde80acb1c751bb2984e9219a08da19d44f96c4d"
CANDIDATE_ROOT = HOME / ".foliosentry-archive/candidate-f5n-r4b-r5-c384d75e"
DB_IMAGE = "sha256:526f86d93c6ea08fd3f1fe5605650cacc781b2c6013169a0ad8f42c7d3d84f32"
BASELINE_CATALOG_SHA = "9f64b93daff604ce9499298bbb6d97a61f35b7858c27ee62e3994d44aa013330"
R4A_REHEARSAL_PIN = "67d4d3978159c0078327bdbcb62599b541e263971a65ab89f6fa72070d6e40f3"
R4A_INSTALLED_CATALOG = "9e43b3c5a1ac22541a938ba3f3a195eb5491d02384e1d0f3fd93f54534b0e6fd"
R4A_INVERSE_CATALOG = "c19ce80b731d2b02b5c8d5ca22b538f6bad0ee6cb98d73759d17c99338a01925"
F5L_R4_MAPPED_PIN = "af94b855ba74b5d18d486b3a4f235e06d8d575fd7d5fae0ca33247535a902353"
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
PG_BIN_CANDIDATES = (Path("/usr/lib/postgresql/17/bin"),)
PG_PROGRAMS = ("postgres", "initdb", "psql", "pg_restore")
PG_IMAGE_BIN = "/usr/local/bin"
PG_IMAGE_ROOT = Path("/run/f5n-r4h-pg17-rootfs")
PG_IMAGE_TAR = "pg17-image.tar"
PG_IMAGE_LIMIT = 512 * 1024 * 1024
PG_IMAGE_TMPFS = {"/var/lib/postgresql/data": "rw,nosuid,nodev,noexec,size=8m,uid=70,gid=70,mode=0700"}
PG_IMAGE_LABEL = "org.foliosentry.f5n-r4h-image-export"
PG_DOCKER = ("/usr/bin/docker", "--host", "unix:///var/run/docker.sock")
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
OWNED_STAGE = None
ROLE_STOP_FDS = {}
RUN_OWNED_PATHS = {}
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
            if uid != 70: holds.append("R4H_UID_MISSING")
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


def pg17_versions(prefix_for):
    """No server start: all four tools must report the same PG17 release."""
    versions = {}
    for name in PG_PROGRAMS:
        q = subprocess.run([*prefix_for(name), "--version"], env=readonly_env(),
                           check=False, capture_output=True, text=True, timeout=5)
        match = re.fullmatch(r"[^\n]*\(PostgreSQL\) (17(?:\.[0-9]+)?)(?: [^\n]+)?\n?", q.stdout)
        require(q.returncode == 0 and not q.stderr and match is not None,
                "R4H_PG17_VERSION")
        versions[name] = match.group(1)
    require(len(set(versions.values())) == 1, "R4H_PG17_VERSION_MISMATCH")
    return versions


def inspect_pg17_image():
    # Inspect only the local immutable image ID, never an image tag or pull.
    q = subprocess.run([*PG_DOCKER, "image", "inspect", "--format",
                        "{{json .}}", DB_IMAGE], env=readonly_env(), check=False,
                       capture_output=True, text=True, timeout=5)
    require(q.returncode == 0 and not q.stderr and len(q.stdout) <= 2*1048576,
            "R4H_R4A_IMAGE_UNAVAILABLE")
    try:
        obj = json.loads(q.stdout)
        cfg = obj["Config"]
        require(type(obj) is dict and type(cfg) is dict and {"Id","Os","Architecture","Size"}<=set(obj)
                and isinstance(cfg.get("Volumes") or {},dict)
                and isinstance(cfg.get("Labels") or {},dict),"R4H_R4A_IMAGE_SCOPE")
    except (ValueError, KeyError, TypeError) as exc:
        raise Hold("R4H_R4A_IMAGE_SCOPE") from exc
    architecture = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine)
    require(obj["Id"] == DB_IMAGE and obj["Os"] == "linux" and architecture is not None
            and obj["Architecture"] == architecture
            and set(cfg.get("Volumes") or {}) <= set(PG_IMAGE_TMPFS)
            and type(obj["Size"]) is int and 0 < obj["Size"] <= PG_IMAGE_LIMIT
            and not any(k.startswith("com.docker.compose.") for k in (cfg.get("Labels") or {})),
            "R4H_R4A_IMAGE_SCOPE")
    return {"id": obj["Id"], "os": obj["Os"], "architecture": obj["Architecture"],
            "volumes": sorted(cfg.get("Volumes") or {}), "size_bytes": obj["Size"]}


def observe_pg17():
    """Read-only inventory; candidate selection is not a real Lab PASS."""
    facts = {"bin": None, **{name: None for name in PG_PROGRAMS},
             "pinned_local_image": DB_IMAGE, "local_image_present": False,
             "source": None, "native_versions": None, "image": None,
             "actual_execution_verified": False}
    if hostname() == HOST:
        try:
            facts["image"] = inspect_pg17_image()
            facts["local_image_present"] = True
        except (Hold, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
    for directory in PG_BIN_CANDIDATES:
        paths = {name: directory/name for name in PG_PROGRAMS}
        if not all(path.is_file() and os.access(path, os.X_OK) for path in paths.values()):
            continue
        try:
            versions = pg17_versions(lambda name: [str(paths[name])])
        except (Hold, OSError, subprocess.SubprocessError):
            continue
        facts.update(bin=str(directory), **{name: str(path) for name,path in paths.items()},
                     source="native", native_versions=versions)
        return facts, []
    if facts["local_image_present"]:
        facts.update(bin=PG_IMAGE_BIN, **{name: PG_IMAGE_BIN+"/"+name for name in PG_PROGRAMS},
                     source="r4a_image")
        return facts, []
    return facts, ["R4H_PG17_BINARIES_MISSING", "R4H_R4A_IMAGE_UNAVAILABLE"]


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
        facts.update({"checked": int(now), "due": min(dues), "margin": min(dues) - int(now)})
        require(min(dues) - now >= TIMER_MARGIN, "R4H_TIMER_MARGIN")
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
    """Re-use the exact R4-A archived independent PASS instead of nonexistent
    pre-issued runtime/role identities. Deleted raw F5B logs are not rebuilt."""
    facts={"installed_catalog_pin":False,"missing_inputs":[],"launch_review":False,
           "reviewed_archive_input_template":False,"r4a_journal":None}
    folder=EVIDENCE/"f5n-r4a-r5-r5-c384d75e"
    try:
        require(folder.resolve(strict=True)==folder,"R4H_R4A_ARCHIVE_PATH")
        fd=os.open(folder,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_NOATIME|os.O_CLOEXEC)
        try:
            before=os.fstat(fd)
            require(before.st_uid==1000 and stat.S_IMODE(before.st_mode)==0o700,"R4H_R4A_ARCHIVE_DIRECTORY")
            names=sorted(os.listdir(fd))
            require(0<len(names)<=64,"R4H_R4A_ARCHIVE_SET")
            records={}
            for name in names:
                info,sha,raw=_read_journal_file(fd,name,1048576)
                records[name]=(info,sha)
            require(_journal_signature(before)==_journal_signature(os.fstat(fd))==
                    _journal_signature(folder.lstat()) and names==sorted(os.listdir(fd)) and
                    all(_journal_signature(os.stat(n,dir_fd=fd,follow_symlinks=False))==records[n][0]
                        for n in names),"R4H_R4A_ARCHIVE_DRIFT")
            pin=digest(encode_journal({"directory":_journal_signature(before),"files":records}))
            require(pin==R4A_REHEARSAL_PIN,"R4H_R4A_ARCHIVE_PIN")
            facts.update(installed_catalog_pin=True,r4a_journal=pin,
                         installed_catalog=R4A_INSTALLED_CATALOG,rollback_catalog=R4A_INVERSE_CATALOG)
        finally:os.close(fd)
        return facts,[]
    except (Hold,OSError):
        facts["missing_inputs"]=["R4A_R5_R5_PINNED_REHEARSAL"]
        return facts,["R4H_INSTALLED_CATALOG_PIN_MISSING","R4H_INDEPENDENT_INPUTS_MISSING"]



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
            elif path == DEADLINE_PATH:
                require(sha == DEADLINE_BASE_BLOB and actual == DEADLINE_R2_FIX_BLOB,
                        "R4H_R2_DEADLINE_BLOB_DRIFT")
            else:
                require(actual == sha, "R4H_SOURCE_BLOB_DRIFT")
            files[path] = actual
        actual = {str(path.relative_to(resolved)) for path in (resolved / "backend/app").rglob("*")
                  if path.is_file() or path.is_symlink()}
        require(bool(files) and actual == set(files), "R4H_SOURCE_TREE_EXTRA")
        facts["app_blobs_verified"] = len(files)
        facts["app_tree_sha256"] = digest(encode(files))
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
        raw, info = read_bytes(target, 2_000_000)
        current, _ = read_bytes(source, 2_000_000)
        require(info.st_uid==0 and stat.S_IMODE(info.st_mode)==0o700 and raw == current, "R4H_TOOLS_LAUNCHER_DRIFT")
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
    for fd in ROLE_STOP_FDS.values():
        os.close(fd)
    ROLE_STOP_FDS.clear()
    if OWNED_STAGE is not None:
        try:
            remove_host_stage()
        except (Hold,OSError):
            errors.append("R4H_STAGE_CLEANUP_HOLD")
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
    """The root unshare parent installs the explicit numeric maps before exec.
    Never deny setgroups: the fixed PG/owner cap-zero children clear groups."""
    require(Path("/proc/self/uid_map").read_text().split()==["0","0","1001"]
            and Path("/proc/self/gid_map").read_text().split()==["0","0","1001"]
            and Path("/proc/self/setgroups").read_text().strip()=="allow"
            and os.geteuid()==0,"R4H_USERNS_MAP")



def _mount(args, target):
    result = _run(["mount", *args], timeout=15)
    require(result.returncode == 0, "R4H_MOUNT_FAILED")
    OWNED["mounts"].append((str(target), _mount_identity(target)))


def stage_host_inputs(repo):
    global OWNED_STAGE
    """Copy reviewed sources and independent inbox into archive staging before overlays."""
    require(TOOLS.is_dir(), "R4H_ARCHIVE_DIR")
    require(not lexists(HOST_STAGE), "R4H_STAGE_ALREADY_EXISTS")
    HOST_STAGE.mkdir(mode=0o700)
    OWNED_STAGE=_path_identity(HOST_STAGE)
    app_src = repo / "backend/app"
    require(app_src.is_dir(), "R4H_LAB_SOURCE_MISSING")
    reviewed,holds=observe_repo(repo)
    require(not holds and HEX64.fullmatch(reviewed.get("app_tree_sha256","")) is not None,
            "R4H_SOURCE_STAGE_PIN")
    shutil.copytree(app_src, HOST_STAGE / "app", symlinks=False)
    copied={}
    for path in (HOST_STAGE/"app").rglob("*"):
        if path.is_file():
            raw,_=read_bytes(path,8*1024*1024,allow_empty=True)
            copied["backend/app/"+path.relative_to(HOST_STAGE/"app").as_posix()]=hashlib.sha1(
                b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()
    require(digest(encode(copied))==reviewed["app_tree_sha256"] and observe_repo(repo)==(reviewed,[]),
            "R4H_SOURCE_STAGE_DRIFT")
    shutil.copy2(Path(__file__).resolve(), HOST_STAGE / "md08f5n_r4h_minipc_launcher.py")
    etc_dst = HOST_STAGE / "etc"
    etc_dst.mkdir(mode=0o700)
    for name in ("passwd", "group", "nsswitch.conf", "localtime"):
        source = Path("/etc") / name
        if source.is_file():
            shutil.copy2(source, etc_dst / name)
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


def remove_host_stage():
    global OWNED_STAGE
    require(OWNED_STAGE is not None and HOST_STAGE.resolve(strict=True)==HOST_STAGE
            and _path_identity(HOST_STAGE)==OWNED_STAGE,"R4H_STAGE_CLEANUP_IDENTITY")
    shutil.rmtree(HOST_STAGE)
    require(not lexists(HOST_STAGE),"R4H_STAGE_CLEANUP_REMAINS")
    OWNED_STAGE=None


def _image_export_scope():
    # The stopped image helper can only be created by the already gated,
    # separately owned child, before hiding the Docker socket. No image pull
    # or container start; no host/production volume is ever mounted.
    require(REAL_PROVISIONING_LINKED and hostname()==HOST and os.getpid()==1
            and os.geteuid()==0 and OWNED_NS is not None and _namespaces()==OWNED_NS
            and os.environ.get("FOLIOSENTRY_R4H_ISOLATED")=="1"
            and OWNED_STAGE is not None and _path_identity(HOST_STAGE)==OWNED_STAGE
            and HOST_STAGE.resolve(strict=True)==HOST_STAGE, "R4H_IMAGE_EXPORT_SCOPE")


def _image_docker(args, *, timeout=10, stdout=subprocess.PIPE, preexec_fn=None):
    _image_export_scope()
    return subprocess.run([*PG_DOCKER, *args], env=readonly_env(), check=False,
                          stdout=stdout, stderr=subprocess.PIPE, timeout=timeout,
                          preexec_fn=preexec_fn)


def _image_helper_identity(cid, name, nonce):
    require(re.fullmatch("[0-9a-f]{64}",cid) is not None,"R4H_IMAGE_HELPER_CID")
    q=_image_docker(["container","inspect",cid])
    require(q.returncode==0 and not q.stderr and len(q.stdout)<=1048576,
            "R4H_IMAGE_HELPER_INSPECT")
    items=json.loads(q.stdout)
    require(type(items) is list and len(items)==1,"R4H_IMAGE_HELPER_INSPECT")
    row=items[0]; h=row["HostConfig"]; cfg=row["Config"]; st=row["State"]
    labels=cfg.get("Labels") or {}
    require(row["Id"]==cid and row["Name"]=="/"+name and row["Image"]==DB_IMAGE
            and cfg["Image"]==DB_IMAGE and labels.get(PG_IMAGE_LABEL)==nonce
            and not any(k.startswith("com.docker.compose.") for k in labels)
            and cfg["User"]=="70:70" and cfg["Entrypoint"]==["/bin/false"]
            and st["Status"]=="created" and st["Running"] is False and st["Pid"]==0
            and row["RestartCount"]==0 and h["NetworkMode"]=="none"
            and h["ReadonlyRootfs"] is True and h["Privileged"] is False
            and h.get("CapDrop")==["ALL"] and not h.get("CapAdd")
            and h.get("SecurityOpt") in (["no-new-privileges"],["no-new-privileges=true"])
            and h.get("Tmpfs")==PG_IMAGE_TMPFS and not h.get("Binds") and not h.get("Mounts")
            and not h.get("VolumesFrom") and not h.get("Devices") and not h.get("DeviceRequests")
            and h.get("PidMode") in (None,"") and h.get("IpcMode") in ("private","",None)
            and h.get("UTSMode") in ("",None) and not h.get("PortBindings")
            and not h.get("PublishAllPorts") and h["RestartPolicy"]["Name"] in ("","no")
            and h["Memory"]==768*1048576 and h["PidsLimit"]==80 and h["NanoCpus"]==1000000000
            and all(m.get("Type")=="tmpfs" and m.get("Destination") in PG_IMAGE_TMPFS
                    for m in row.get("Mounts",[]))
            and set(row["NetworkSettings"].get("Networks") or {}) <= {"none"}
            and not any(n.get("IPAddress") or n.get("GlobalIPv6Address")
                        for n in (row["NetworkSettings"].get("Networks") or {}).values()),
            "R4H_IMAGE_HELPER_IDENTITY")
    return row


def export_pg17_image(pg):
    """Reuse exactly the R4-A image. Export one never-started helper to a
    capped private temporary archive, then remove only the verified helper.
    No docker exec/run/start, no mounted PGDATA, no tag or image deletion.
    """
    _image_export_scope()
    require(pg.get("source")=="r4a_image" and inspect_pg17_image()==pg["image"],
            "R4H_R4A_IMAGE_DRIFT")
    require(shutil.disk_usage(HOST_STAGE).free>=PG_IMAGE_LIMIT+64*1048576,
            "R4H_IMAGE_EXPORT_DISK")
    target=HOST_STAGE/PG_IMAGE_TAR
    require(not lexists(target),"R4H_IMAGE_EXPORT_REPLAY")
    nonce=secrets.token_hex(16)
    name="foliosentry-f5n-r4h-export-"+nonce
    cmd=["create","--pull=never","--name",name,"--label",PG_IMAGE_LABEL+"="+nonce,
         "--network","none","--read-only","--user","70:70","--cap-drop","ALL",
         "--security-opt","no-new-privileges","--restart","no","--memory","768m",
         "--pids-limit","80","--cpus","1","--log-driver","local","--log-opt","max-size=1m",
         "--log-opt","max-file=1","--log-opt","compress=false",
         "--tmpfs","/var/lib/postgresql/data:"+PG_IMAGE_TMPFS["/var/lib/postgresql/data"],
         "--entrypoint","/bin/false",DB_IMAGE]
    # Use the existing one-shot evidence directory, not a separate store.
    # The nonce is durable before daemon contact, including ambiguous creates.
    write_once(RESERVATION/"pg17-export-intent.json",encode({
        "name":name,"label":PG_IMAGE_LABEL,"nonce":nonce,"image":DB_IMAGE,
        "container_start_allowed":False,"automatic_retry":False})+b"\n")
    cid=None
    try:
        q=_image_docker(cmd,timeout=20)
        require(q.returncode==0 and not q.stderr,"R4H_IMAGE_HELPER_CREATE")
        cid=q.stdout.decode("ascii").strip()
        _image_helper_identity(cid,name,nonce)
        fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        try:
            # Limit only the Docker CLI child; bounded output on disk even if
            # the image's filesystem or tar size differs from inspect.Size.
            def bound():
                resource.setrlimit(resource.RLIMIT_FSIZE,(PG_IMAGE_LIMIT,PG_IMAGE_LIMIT))
            q=_image_docker(["export",cid],timeout=45,stdout=fd,preexec_fn=bound)
            require(q.returncode==0 and not q.stderr and 0<os.fstat(fd).st_size<=PG_IMAGE_LIMIT,
                    "R4H_IMAGE_EXPORT")
            os.fsync(fd)
        finally:
            os.close(fd)
        _image_helper_identity(cid,name,nonce)
        require(inspect_pg17_image()==pg["image"],"R4H_R4A_IMAGE_DRIFT")
    except (Hold,OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        # Preserve the initial failure even if limited cleanup also fails.
        code=str(exc) if isinstance(exc,Hold) else type(exc).__name__
        write_once(RESERVATION/"pg17-export-hold.json",encode({
            "name":name,"cid":cid,"code":code,"automatic_retry":False})+b"\n")
        raise Hold(code) from exc
    finally:
        # Ambiguous create response is discoverable only by this newly
        # generated exact name; never remove an existing/unverified container.
        if cid is None or re.fullmatch("[0-9a-f]{64}",cid) is None:
            q=_image_docker(["container","ls","-aq","--no-trunc","--filter","name=^/"+name+"$"])
            require(q.returncode==0 and not q.stderr,"R4H_IMAGE_HELPER_DISCOVERY")
            matches=q.stdout.decode("ascii").splitlines()
            require(len(matches)<=1,"R4H_IMAGE_HELPER_DISCOVERY")
            cid=matches[0] if matches else None
        if cid is not None:
            _image_helper_identity(cid,name,nonce)
            q=_image_docker(["container","rm",cid])
            require(q.returncode==0 and not q.stderr and q.stdout.decode("ascii").strip()==cid,
                    "R4H_IMAGE_HELPER_CLEANUP")
            q=_image_docker(["container","ls","-aq","--no-trunc","--filter","name=^/"+name+"$"])
            require(q.returncode==0 and not q.stderr and not q.stdout.strip(),
                    "R4H_IMAGE_HELPER_REMAINS")
        write_once(RESERVATION/"pg17-export-cleanup.json",encode({
            "name":name,"cid":cid,"label":PG_IMAGE_LABEL,"nonce":nonce,
            "image":DB_IMAGE,"container_absent":True,"started":False})+b"\n")


def _extract_image_archive(archive, root):
    require(root.resolve(strict=True)==root and root.is_dir() and not any(root.iterdir()),
            "R4H_IMAGE_ROOT_EMPTY")
    count=size=0
    seen=set()
    def image_filter(member,dest):
        nonlocal count,size
        count+=1
        raw=member.name
        path=posixpath.normpath(raw)
        require(count<=50000 and not raw.startswith("/") and ".." not in raw.split("/")
                and path not in seen and "\x00" not in raw
                and (member.isdir() or member.isreg() or member.issym() or member.islnk())
                and not member.issparse(),"R4H_IMAGE_TAR_MEMBER")
        seen.add(path)
        size+=member.size
        require(0<=member.size and size<=PG_IMAGE_LIMIT,"R4H_IMAGE_TAR_SIZE")
        if member.issym() and member.linkname.startswith("/"):
            target=member.linkname.lstrip("/")
            require(".." not in target.split("/"),"R4H_IMAGE_TAR_LINK")
            member=member.replace(linkname=posixpath.relpath(target or ".",posixpath.dirname(path) or "."))
        # data_filter refuses all paths/links resolving outside root and
        # strips owner/setuid/capability metadata. No custom extraction.
        filtered=tarfile.data_filter(member,dest)
        # data_filter leaves directory modes unspecified. The archive is
        # extracted under umask 077; explicitly allow read/traverse by UID70.
        return filtered.replace(mode=0o755) if filtered.isdir() else filtered
    archive.errorlevel=2
    archive.extractall(root,filter=image_filter)


def extract_pg17_rootfs(source, root):
    """Standard safe tar extraction of the fixed image, into fresh private
    tmpfs. Image absolute symlinks are translated to equivalent in-root
    relative links; reject escaping links, devices, sparse and oversized data.
    """
    require(root.resolve(strict=True)==root and root.is_dir() and not any(root.iterdir()),
            "R4H_IMAGE_ROOT_EMPTY")
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        st=os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid==0 and st.st_nlink==1
                and stat.S_IMODE(st.st_mode)==0o600 and 0<st.st_size<=PG_IMAGE_LIMIT,
                "R4H_IMAGE_EXPORT_FILE")
        try:
            with os.fdopen(os.dup(fd),"rb") as stream, tarfile.open(fileobj=stream,mode="r:") as archive:
                _extract_image_archive(archive,root)
        except tarfile.TarError as exc:
            raise Hold("R4H_IMAGE_TAR_INVALID") from exc
        require(_journal_signature(st)==_journal_signature(os.fstat(fd))==
                _journal_signature(source.lstat()),"R4H_IMAGE_EXPORT_DRIFT")
    finally:
        os.close(fd)


def _rootfs_target(path, *, directory=True):
    target=PG_IMAGE_ROOT/str(path).lstrip("/")
    require(target.parent.resolve(strict=False)==target.parent
            and not target.is_symlink(),"R4H_IMAGE_MOUNT_ALIAS")
    if directory:
        target.mkdir(mode=0o755,parents=True,exist_ok=True)
        require(target.is_dir(),"R4H_IMAGE_MOUNT_TARGET")
    else:
        if not lexists(target):
            target.touch(mode=0o600,exist_ok=False)
        require(target.is_file() and not target.is_symlink(),"R4H_IMAGE_MOUNT_TARGET")
    require(target.resolve(strict=True)==target,"R4H_IMAGE_MOUNT_ALIAS")
    return target


# Executed only inside the already owned user/pid/mount namespace. Drop
# bounding and effective/permitted/inheritable capabilities before exec.
# Root clients retain UID0 only to read root-owned TOC, GID70 for PG socket.
_IMAGE_EXEC = r"""
import ctypes, os, sys
libc=ctypes.CDLL(None,use_errno=True)
last=int(open('/proc/sys/kernel/cap_last_cap').read())
root,uid,program=sys.argv[1:4]; uid=int(uid)
if uid not in (0,70) or not 0<=last<=63: raise RuntimeError('R4H_CHROOT_UID')
os.chroot(root); os.chdir('/')
for cap in range(last+1):
    if libc.prctl(24,cap,0,0,0)!=0: raise RuntimeError('R4H_CHROOT_CAPBSET')
if libc.prctl(38,1,0,0,0)!=0: raise RuntimeError('R4H_CHROOT_NNP')
os.setgroups([]); os.setresgid(70,70,70); os.setresuid(uid,uid,uid)
class Header(ctypes.Structure):
    _fields_=[('version',ctypes.c_uint32),('pid',ctypes.c_int)]
class Data(ctypes.Structure):
    _fields_=[('effective',ctypes.c_uint32),('permitted',ctypes.c_uint32),('inheritable',ctypes.c_uint32)]
if libc.capset(ctypes.byref(Header(0x20080522,0)),(Data*2)())!=0: raise RuntimeError('R4H_CHROOT_CAPSET')
os.execve(program,[program,*sys.argv[4:]],{'PATH':'/usr/local/bin:/usr/bin:/bin','LC_ALL':'C','HOME':'/nonexistent','PGPASSFILE':'/nonexistent/r4h-passfile'})
"""


def pg_command(pg, name, *, server=False):
    _isolated_lab_guard()
    require(name in PG_PROGRAMS and type(server) is bool
            and server==(name in ("postgres","initdb")),"R4H_PG_COMMAND")
    if pg.get("source")=="r4a_image":
        require(pg[name]==PG_IMAGE_BIN+"/"+name and PG_IMAGE_ROOT.is_dir()
                and bool(os.statvfs(PG_IMAGE_ROOT).f_flag & os.ST_RDONLY),
                "R4H_IMAGE_RUNTIME_RO")
        return [sys.executable,"-I","-B","-c",_IMAGE_EXEC,str(PG_IMAGE_ROOT),
                "70" if server else "0",pg[name]]
    require(pg.get("source")=="native" and Path(pg[name])==Path(pg["bin"])/name
            and Path(pg["bin"]) in PG_BIN_CANDIDATES and Path(pg[name]).is_file(),
            "R4H_PG17_BINARIES_MISSING")
    return (["setpriv","--reuid=70","--regid=70","--clear-groups","--no-new-privs"]
            if server else [])+[pg[name]]


def attach_pg17_image(pg):
    _isolated_lab_guard()
    require(pg.get("source")=="r4a_image" and PG_IMAGE_ROOT.resolve(strict=True)==PG_IMAGE_ROOT
            and PG_IMAGE_ROOT.is_dir() and PG_IMAGE_ROOT.lstat().st_uid==0
            and (str(PG_IMAGE_ROOT),_mount_identity(PG_IMAGE_ROOT)) in OWNED["mounts"],"R4H_IMAGE_RUNTIME")
    for name in PG_PROGRAMS:
        binary=PG_IMAGE_ROOT/(PG_IMAGE_BIN+"/"+name).lstrip("/")
        require(binary.resolve(strict=True).is_relative_to(PG_IMAGE_ROOT)
                and binary.is_file() and os.access(binary,os.X_OK),"R4H_IMAGE_PG17_BINARY")
    # Bind only the new Lab work directory and dedicated cert directory.
    # ENGINE_RUN is re-used for all three clean clusters, so its binding
    # remains valid after each data/config/socket child directory is reset.
    for path in (ENGINE_RUN,Path("/run/md08-tls")):
        require(path.resolve(strict=True)==path and path.is_dir(),"R4H_IMAGE_LAB_BIND")
        target=_rootfs_target(path)
        require(not any(target.iterdir()),"R4H_IMAGE_MOUNT_TARGET")
        _mount(["--bind",str(path),str(target)],target)
        require(_path_identity(path)==_path_identity(target),"R4H_IMAGE_LAB_BIND")
    # No host /dev tree or /proc bind. Only PostgreSQL's standard character
    # devices and a private bounded shm filesystem are made available.
    for name,major,minor in (("null",1,3),("zero",1,5),("random",1,8),("urandom",1,9)):
        path=Path("/dev")/name
        st=path.lstat()
        require(stat.S_ISCHR(st.st_mode) and (os.major(st.st_rdev),os.minor(st.st_rdev))==(major,minor),
                "R4H_IMAGE_DEVICE")
        target=_rootfs_target(path,directory=False)
        _mount(["--bind",str(path),str(target)],target)
        require(stat.S_ISCHR(target.lstat().st_mode) and target.lstat().st_rdev==st.st_rdev,
                "R4H_IMAGE_DEVICE_BIND")
    target=_rootfs_target(Path("/dev/shm"))
    _mount(["-t","tmpfs","-o","mode=1777,nosuid,nodev,noexec,size=64m","tmpfs",str(target)],target)
    require(_run(["mount","-o","remount,ro,nosuid,nodev",str(PG_IMAGE_ROOT)]).returncode==0
            and bool(os.statvfs(PG_IMAGE_ROOT).f_flag & os.ST_RDONLY),"R4H_IMAGE_RUNTIME_RO")
    versions=pg17_versions(lambda name:pg_command(pg,name,server=name in ("postgres","initdb")))
    return versions


def isolate_mounts(pg):
    require(REAL_PROVISIONING_LINKED and OWNED_NS is not None and _namespaces() == OWNED_NS,
            "R4H_NAMESPACE_NOT_ISOLATED")
    require(_run(["mount", "--make-rprivate", "/"]).returncode == 0, "R4H_MOUNT_PRIVATE")
    for parent in (Path("/opt"), Path("/var/lib"), Path("/etc"), Path("/run"), Path("/home")):
        require(parent.is_dir(), "R4H_OVERLAY_PARENT_MISSING")
    require(HOST_STAGE.is_dir() and HOST_STAGE.resolve(strict=True)==HOST_STAGE
            and OWNED_STAGE is not None and _path_identity(HOST_STAGE)==OWNED_STAGE
            and HOST_STAGE.lstat().st_uid==0 and stat.S_IMODE(HOST_STAGE.lstat().st_mode)==0o700,
            "R4H_STAGE_MISSING")
    require(lexists(HOST_STAGE/PG_IMAGE_TAR)==(pg.get("source")=="r4a_image"),
            "R4H_PG17_SOURCE_DRIFT")
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/opt"], "/opt")
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/var/lib"], "/var/lib")
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/etc"], "/etc")
    for name in ("passwd", "group", "nsswitch.conf", "localtime"):
        source = HOST_STAGE / "etc" / name
        if source.is_file():
            target = Path("/etc") / name
            target.write_bytes(source.read_bytes())
            os.chmod(target, 0o644)
    for name,index,line in (("passwd",2,"folio-lab-pg:x:70:70:Lab PostgreSQL:/nonexistent:/usr/sbin/nologin"),
                            ("group",2,"folio-lab-pg:x:70:")):
        target=Path("/etc")/name
        entries=target.read_text().splitlines()
        require(not any(row.startswith("folio-lab-pg:") for row in entries),"R4H_LAB_NSS_ALIAS")
        target.write_text("\n".join(row for row in entries if row.split(":")[index]!="70")+"\n"+line+"\n")
    _mount(["-t", "tmpfs", "-o", "mode=0755,uid=0,gid=0", "tmpfs", "/run"], "/run")
    STAGE.mkdir(mode=0o700)
    for child in HOST_STAGE.iterdir():
        if child.name==PG_IMAGE_TAR:
            require(not lexists(PG_IMAGE_ROOT),"R4H_IMAGE_ROOT_REPLAY")
            PG_IMAGE_ROOT.mkdir(mode=0o755)
            _mount(["-t","tmpfs","-o","mode=0755,uid=0,gid=0,nosuid,nodev,size=512m",
                    "tmpfs",str(PG_IMAGE_ROOT)],PG_IMAGE_ROOT)
            extract_pg17_rootfs(child,PG_IMAGE_ROOT)
            continue
        target = STAGE / child.name
        if child.is_dir():
            shutil.copytree(child, target, symlinks=False)
        else:
            shutil.copy2(child, target)
    remove_host_stage()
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
            and 0 < len(sql) <= 8*1048576, "R4H_LAB_SQL_SCOPE")
    return subprocess.run(
        [*pg_command(pg,"psql"), "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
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


def start_dedicated_pg17(pg, baseline=None):
    _isolated_lab_guard()
    postgres=pg_command(pg,"postgres",server=True)
    initdb=pg_command(pg,"initdb",server=True)
    require(not lexists(LAB_DATA / "PG_VERSION"), "R4H_PGDATA_EXISTS")
    uid70 = pwd.getpwuid(70)
    require(uid70.pw_gid == 70, "R4H_LAB_PG_GID")
    hba,tls=_baseline_config_bytes() if baseline is None else baseline
    require(digest(hba)==BASELINE_HBA_SHA and digest(tls)==BASELINE_TLS_SHA and tls==b"ssl = off\n","R4H_LAB_BASELINE_CONFIG_PIN")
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
            "shared_buffers = '32MB'\nmax_connections = 12\nlogging_collector = off\n"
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
    init = subprocess.run(initdb+["-D", str(LAB_DATA),
         "--auth-local=trust", "--auth-host=scram-sha-256", "--username=folio",
         "--encoding=UTF8", "--no-locale"],
        check=False, capture_output=True, timeout=60,
        env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
    require(init.returncode == 0, "R4H_INITDB_FAILED")
    require(lexists(Path("/run/netns")/LAB_DB_NETNS),"R4H_LAB_DB_NETNS")
    proc = subprocess.Popen(
        ["nsenter","--net=/run/netns/"+LAB_DB_NETNS,*postgres,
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


# R4-A-R5-R5 reviewed schema-only TOC and ACL reconstruction primitives.
# Keep the exact row scope, ordering and allowable ACL principals.
def catalog_fingerprint(value):
    return digest(encode(value))

def split_restore_toc(toc):
    # Parse entry IDs and the narrow DB/SCHEMA descriptors only. Retain every
    # remaining entry verbatim, preserving order and all object ACL/owner DDL.
    require(type(toc) is bytes and 0<len(toc)<=1048576 and b'\r' not in toc and b'\x00' not in toc
         and toc.endswith(b'\n'),'LAB_TOC_FORMAT')
    headers=re.findall(rb'(?m)^; +dbname: ([^\n]+)$',toc)
    require(headers==[b'folio'],'LAB_TOC_DATABASE_HEADER')
    db=[];schema=[];seen=set();database_count=public_count=0
    for line in toc.split(b'\n')[:-1]:
        require(len(line)<=8192 and not any(c<32 or c==127 for c in line),'LAB_TOC_LINE')
        if not line or line.startswith(b';'):continue
        m=re.fullmatch(rb'([1-9][0-9]*); ([0-9]+) ([0-9]+) (.+)',line)
        require(m is not None,'LAB_TOC_ENTRY')
        id_,tableoid,objoid,desc=m.groups()
        require(len(id_)<=10 and int(id_)<=2**31-1 and id_ not in seen,'LAB_TOC_DUPLICATE_ID')
        seen.add(id_);require(len(seen)<=8192,'LAB_TOC_COUNT')
        require(not re.search(rb'\b(?:TABLE DATA|SEQUENCE SET|BLOBS?|BLOB DATA|LARGE OBJECT(?: DATA|S)?)\b',desc),
             'LAB_ARCHIVE_DATA_FORBIDDEN')
        # These are the only database-scoped entries; require exact folio target.
        dbkind=re.match(rb'^(DATABASE(?: PROPERTIES)?|(?:COMMENT|ACL|SECURITY LABEL) - DATABASE)(?: |$)',desc)
        if dbkind:
            kind=dbkind.group(1)
            expected=rb'DATABASE(?: PROPERTIES)? - folio folio' if kind.startswith(b'DATABASE') else rb'(?:COMMENT|ACL|SECURITY LABEL) - DATABASE folio folio'
            require(re.fullmatch(expected,desc) is not None,'LAB_TOC_DATABASE_SCOPE')
            if kind==b'DATABASE':database_count+=1
            db.append(line);continue
        # A schema-only dump of public must contain exactly one public SCHEMA entry.
        if desc.startswith(b'SCHEMA '):
            require(re.fullmatch(rb'SCHEMA - public (?:folio|pg_database_owner)',desc) is not None,'LAB_TOC_SCHEMA_SCOPE')
            public_count+=1
        schema.append(line)
    require(database_count==1 and public_count==1 and len(schema)>1 and len(db)+len(schema)==len(seen),'LAB_TOC_REQUIRED_ENTRIES')
    return {'database':b'\n'.join(db)+b'\n','schema':b'\n'.join(schema)+b'\n',
            'database_count':len(db),'schema_count':len(schema),'entries':len(seen)}

CAT_SCOPE_SQL="""SELECT coalesce(json_agg(json_build_array(c.oid::regclass::text,c.relkind::text,pg_get_userbyid(c.relowner))
 ORDER BY c.oid::regclass::text COLLATE "C"),'[]'::json)
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'"""

CAT_DB_OWNER_SQL="""SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database()"""

CAT_KINDS={'role','schema','function','trigger','relation','column','constraint','database'}

ACL_LETTERS={'schema':{'U':'USAGE','C':'CREATE'},
 'database':{'C':'CREATE','T':'TEMPORARY','c':'CONNECT'},
 'function':{'X':'EXECUTE'},
 'table':{'a':'INSERT','r':'SELECT','w':'UPDATE','d':'DELETE','D':'TRUNCATE','x':'REFERENCES','t':'TRIGGER','m':'MAINTAIN'},
 'sequence':{'r':'SELECT','w':'UPDATE','U':'USAGE'},
 'column':{'a':'INSERT','r':'SELECT','w':'UPDATE','x':'REFERENCES'}}

FUNCTION_ALLOW={'public.folio_md04c4_block_reference_mutation()','public.folio_md06_block_conflict_mutation()'}

ACL_OWNER_ALLOW={'folio','pg_database_owner'}

CAT_REPAIR_MAX=32

def catalog_row_map(rows):
    require(type(rows) is list and 0<len(rows)<=8192 and len(encode(rows))<=2097152,'CAT_COMPARE_ROWS_BOUND')
    out={}
    for row in rows:
        require(type(row) is list and len(row)==3 and type(row[0]) is str and row[0] in CAT_KINDS and
             type(row[1]) is str and 0<len(row[1])<=1024 and (type(row[2]) is str or row[2] is None),'CAT_COMPARE_ROW')
        key=tuple(row[:2]);require(key not in out,'CAT_COMPARE_DUPLICATE_KEY')
        out[key]=row
    return out

def catalog_scope_map(scope):
    require(type(scope) is list and len(scope)<=8192 and len(encode(scope))<=1048576,'CAT_SCOPE_BOUND')
    result={}
    for item in scope:
        require(type(item) is list and len(item)==3 and all(type(v) is str and 0<len(v)<=1024 for v in item)
             and len(item[1])==1 and item[0] not in result,'CAT_SCOPE_ROW')
        result[item[0]]=item[1:]
    return result

def validate_catalog_snapshot(s):
    require(type(s) is dict and set(s)=={'rows','relations','database_owner'},'CAT_SNAPSHOT_SHAPE')
    mapping=catalog_row_map(s['rows']);scope=catalog_scope_map(s['relations'])
    require(s['database_owner']=='folio' and {n for k,n in mapping if k=='relation'}==set(scope),'CAT_SNAPSHOT_SCOPE')
    # Cross-check owner carried by the original relation catalog material.
    for name,(_kind,owner) in scope.items():
        raw=json.loads(mapping[('relation',name)][2])
        require(type(raw) is list and len(raw)==3 and raw[0]==owner,'CAT_SCOPE_OWNER')
    return s

def sql_ident(text):
    require(type(text) is str and re.fullmatch('[a-z_][a-z0-9_]{0,62}',text) is not None,'CAT_REPAIR_IDENTIFIER')
    return '"'+text+'"'

def parse_database_acl(raw):
    if raw is None:return None
    require(type(raw) is str and raw.startswith('{') and raw.endswith('}') and len(raw)<=4096,'CAT_DB_ACL_FORMAT')
    # Deliberately no quoted/escaped/complex ACL principals in repair scope.
    return raw[1:-1].split(',') if raw!='{}' else []

def acl_row_info(row,scope,db_owner):
    kind,name,raw=row
    column=None
    if kind=='database':
        require(name=='folio' and db_owner=='folio','CAT_REPAIR_DATABASE')
        owner=db_owner;typ='database';target='DATABASE "folio"';acl=parse_database_acl(raw);other=[owner]
    else:
        require(type(raw) is str,'CAT_REPAIR_MATERIAL')
        obj=json.loads(raw)
        if kind=='schema':
            require(name=='public' and type(obj) is list and len(obj)==2,'CAT_REPAIR_SCHEMA')
            owner,acl=obj;typ='schema';target='SCHEMA "public"';other=[owner]
        elif kind=='function':
            require(name in FUNCTION_ALLOW and type(obj) is list and len(obj)==3 and type(obj[2]) is str,'CAT_REPAIR_FUNCTION')
            owner,acl,definition=obj;typ='function';target='FUNCTION "public".'+sql_ident(name.split('.')[1][:-2])+'()';other=[owner,definition]
        elif kind in ('relation','column'):
            if kind=='relation':
                rel=name;require(type(obj) is list and len(obj)==3 and type(obj[2]) is bool,'CAT_REPAIR_RELATION')
                owner,acl,rls=obj;other=[owner,rls]
            else:
                require(type(obj) is list and len(obj)==3 and type(obj[1]) is str and type(obj[2]) is bool,'CAT_REPAIR_COLUMN')
                require(name.count('.')==2,'CAT_REPAIR_COLUMN_NAME')
                rel,col=name.rsplit('.',1);column=sql_ident(col);acl,fmt,notnull=obj
                require(rel in scope,'CAT_REPAIR_COLUMN_RELATION')
                owner=scope[rel][1];other=[owner,fmt,notnull]
            require(rel.startswith('public.') and rel.count('.')==1 and rel in scope,'CAT_REPAIR_RELATION_SCOPE')
            rkind,role=scope[rel]
            require(role==owner and owner=='folio' and rkind in ('r','p','v','m','f','S'),'CAT_REPAIR_RELKIND')
            require(kind!='column' or rkind!='S','CAT_REPAIR_COLUMN_SEQUENCE')
            typ=('sequence' if rkind=='S' else 'table') if kind=='relation' else 'column'
            target=('SEQUENCE' if typ=='sequence' else 'TABLE')+' "public".'+sql_ident(rel.split('.')[1])
        else:raise Hold('CAT_REPAIR_NON_ACL_KIND')
    require(owner in ACL_OWNER_ALLOW and (owner=='folio' or typ=='schema'),'CAT_REPAIR_OWNER')
    require(acl is None or (type(acl) is list and len(acl)<=2 and all(type(x) is str and 0<len(x)<=128 for x in acl)),'CAT_REPAIR_ACL_SHAPE')
    return {'owner':owner,'type':typ,'target':target,'column':column,'acl':acl,'other':other}

def parse_acl_entries(info,*,defaults=False):
    acl=info['acl'];typ=info['type'];owner=info['owner']
    if acl is None:
        if not defaults:return None
        # PostgreSQL default object ACLs; column ACLs have no default entries.
        if typ=='column':return []
        public={'database':'Tc','function':'X'}.get(typ,'')
        return [(owner,''.join(ACL_LETTERS[typ]))]+([('',public)] if public else [])
    seen=set();out=[]
    for item in acl:
        m=re.fullmatch(r'(folio|pg_database_owner|)=([a-zA-Z]+)/([a-z_]+)',item)
        require(m is not None,'CAT_REPAIR_ACL_ITEM')
        grantee,letters,grantor=m.groups()
        require(grantor==owner and grantee in ('',owner) and grantee not in seen
             and len(set(letters))==len(letters) and set(letters)<=set(ACL_LETTERS[typ]),'CAT_REPAIR_PRINCIPAL_PRIVILEGE')
        # All source preflight PUBLIC grants are narrowly known: DB CONNECT/TEMP,
        # schema USAGE, two invoker functions EXECUTE. No other grantee/option.
        if not grantee:
            permissible={'database':set('Tc'),'schema':{'U'},'function':{'X'}}.get(typ,set())
            require(set(letters)<=permissible,'CAT_REPAIR_PUBLIC_SCOPE')
        seen.add(grantee);out.append((grantee,letters))
    return out

def comparable_acl_pair(e,a,scope,db_owner):
    require(e[:2]==a[:2],'CAT_REPAIR_KEY')
    ei=acl_row_info(e,scope,db_owner);ai=acl_row_info(a,scope,db_owner)
    require(all(ei[k]==ai[k] for k in ('owner','type','target','column','other')),'CAT_REPAIR_NON_ACL_CHANGE')
    parse_acl_entries(ei);parse_acl_entries(ai)
    return ei,ai

def catalog_repair_plan(expected,actual):
    # All-or-nothing plan; no mutation before complete structural comparison.
    validate_catalog_snapshot(expected);validate_catalog_snapshot(actual)
    em=catalog_row_map(expected['rows']);am=catalog_row_map(actual['rows'])
    require(set(em)==set(am) and expected['relations']==actual['relations']
         and expected['database_owner']==actual['database_owner'],'CAT_REPAIR_STRUCTURE')
    scope=catalog_scope_map(expected['relations']);out=[]
    for key in sorted(em):
        e,a=em[key],am[key]
        if e==a:continue
        ei,ai=comparable_acl_pair(e,a,scope,expected['database_owner'])
        require(ei['acl']!=ai['acl'],'CAT_REPAIR_UNEXPLAINED_RAW_CHANGE')
        # Regular GRANT/REVOKE cannot safely force a non-column raw ACL to NULL.
        # For columns an empty privilege list may collapse to NULL; still demand
        # exact post-DDL rows in the same transaction, never update pg_catalog.
        require(ei['acl'] is not None or ei['type']=='column','CAT_REPAIR_NULL_TARGET_UNSUPPORTED')
        items=parse_acl_entries(ei) or []
        target=ei['target'];col=ei['column'];owner=sql_ident(ei['owner'])
        revoke='REVOKE ALL PRIVILEGES'+(' ('+col+')' if col else '')+' ON '+target+' FROM PUBLIC, '+owner+' RESTRICT'
        commands=['SET LOCAL ROLE '+owner,revoke]
        for grantee,letters in items:
            perms=', '.join(ACL_LETTERS[ei['type']][p]+(' ('+col+')' if col else '') for p in letters)
            commands.append('GRANT '+perms+' ON '+target+' TO '+(sql_ident(grantee) if grantee else 'PUBLIC'))
        commands.append('RESET ROLE')
        out.append({'key_sha256':catalog_fingerprint(list(key)),'kind':key[0],
                    'expected_row_sha256':catalog_fingerprint(e),'actual_row_sha256':catalog_fingerprint(a),'commands':commands})
    require(0<len(out)<=CAT_REPAIR_MAX,'CAT_REPAIR_COUNT')
    return out

def catalog_snapshot_sql():
    aggregate = ("SELECT coalesce(json_agg(json_build_array(kind,name,material) "
                 "ORDER BY kind COLLATE \"C\",name COLLATE \"C\",material COLLATE \"C\"),'[]'::json) FROM ("
                 + CATALOG_SQL + ") reviewed")
    return ("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SET LOCAL search_path=pg_catalog,pg_temp; "
            "SELECT json_build_object('rows',("+aggregate+"),'relations',("+CAT_SCOPE_SQL+
            "),'database_owner',("+CAT_DB_OWNER_SQL+"),'read_only',current_setting('transaction_read_only')='on',"
            "'local_socket',inet_client_addr() IS NULL,'no_xid_allocated',pg_current_xact_id_if_assigned() IS NULL); ROLLBACK;").encode()


def decode_catalog_snapshot(completed):
    require(completed.returncode==0 and not completed.stderr and len(completed.stdout)<=2097152,
            "R4H_CATALOG_SNAPSHOT")
    value=json.loads(completed.stdout)
    require(type(value) is dict and set(value)=={"rows","relations","database_owner","read_only","local_socket","no_xid_allocated"}
            and all(value[key] is True for key in ("read_only","local_socket","no_xid_allocated")), "R4H_CATALOG_READONLY")
    return validate_catalog_snapshot({key:value[key] for key in ("rows","relations","database_owner")})


def restore_command(pg, database, archive, *options):
    _isolated_lab_guard()
    require(database in ("postgres","folio") and archive.startswith(b"PGDMP")
            and 100<len(archive)<=4194304,"R4H_SCHEMA_ARCHIVE")
    command=[*pg_command(pg,"pg_restore"),"--exit-on-error","--no-password","--host",str(LAB_PG),
             "--port","55432","--username","folio","--dbname",database,*options]
    result=subprocess.run(command,input=archive,check=False,capture_output=True,timeout=30,
                          env={"PATH":"/usr/bin:/bin","LC_ALL":"C","PGPASSFILE":"/nonexistent/r4h-passfile"})
    require(result.returncode==0 and not result.stderr and not result.stdout,"R4H_SCHEMA_RESTORE")


def lab_identity(pg):
    result=lab_psql(pg,"folio",b"""SELECT json_build_array(current_database(),current_user,
       current_setting('data_directory'),current_setting('hba_file'),current_setting('unix_socket_directories'),
       system_identifier::text,extract(epoch FROM pg_postmaster_start_time())::text,
       (SELECT oid::text FROM pg_database WHERE datname=current_database())) FROM pg_control_system();""")
    require(result.returncode==0 and not result.stderr,"R4H_LAB_IDENTITY")
    value=json.loads(result.stdout)
    require(type(value) is list and len(value)==8 and value[:5]==["folio","folio",str(LAB_DATA),str(LAB_CONFIG/"pg_hba.conf"),str(LAB_PG)]
            and all(type(v) is str and re.fullmatch(r"[1-9][0-9]{0,19}",v) for v in (value[5],value[7]))
            and type(value[6]) is str and re.fullmatch(r"[1-9][0-9]{0,11}\.[0-9]{6}",value[6]) is not None,"R4H_LAB_IDENTITY")
    return value


def identity_assertion(identity):
    return ("current_database() <> 'folio' OR current_user <> 'folio' OR session_user <> 'folio' "
            "OR current_setting('data_directory') <> '"+str(LAB_DATA)+"' "
            "OR current_setting('hba_file') <> '"+str(LAB_CONFIG/"pg_hba.conf")+"' "
            "OR current_setting('unix_socket_directories') <> '"+str(LAB_PG)+"' "
            "OR (SELECT system_identifier::text FROM pg_control_system()) <> '"+identity[5]+"' "
            "OR extract(epoch FROM pg_postmaster_start_time())::text <> '"+identity[6]+"' "
            "OR (SELECT oid::text FROM pg_database WHERE datname=current_database()) <> '"+identity[7]+"'")


def apply_rehearsal_schema(pg, archive, expected):
    """R4-A split TOC, empty template reset, exact raw catalog repair.
    No application rows are captured or restored and there is no retry.
    """
    _isolated_lab_guard()
    validate_catalog_snapshot(expected)
    baseline_catalog(expected["rows"])
    require(type(archive) is bytes and archive.startswith(b"PGDMP") and 100<len(archive)<=4194304,
            "R4H_SCHEMA_ARCHIVE")
    listed=subprocess.run([*pg_command(pg,"pg_restore"),"--list","--create"],input=archive,
                          check=False,capture_output=True,timeout=15,
                          env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
    require(listed.returncode==0 and not listed.stderr,"R4H_SCHEMA_TOC")
    plan=split_restore_toc(listed.stdout)
    # The list files exist only in the newly owned namespace tmpfs.
    for kind in ("database","schema"):
        _lab_exclusive_bytes(ENGINE_RUN/("restore-"+kind+".toc"),plan[kind])
    restore_command(pg,"postgres",archive,"--create","--use-list="+str(ENGINE_RUN/"restore-database.toc"))
    identity=lab_identity(pg)
    # The same identity + emptiness check and RESTRICT-only reset as R4-A.
    empty_public=("EXISTS(SELECT 1 FROM pg_namespace n WHERE nspname='public' AND pg_get_userbyid(nspowner)='pg_database_owner' "
        "AND NOT EXISTS(SELECT 1 FROM pg_depend WHERE refclassid='pg_namespace'::regclass AND refobjid=n.oid) "
        "AND NOT EXISTS(SELECT 1 FROM pg_class WHERE relnamespace=n.oid) "
        "AND NOT EXISTS(SELECT 1 FROM pg_proc WHERE pronamespace=n.oid) "
        "AND NOT EXISTS(SELECT 1 FROM pg_type WHERE typnamespace=n.oid))")
    reset=("BEGIN; SET LOCAL search_path=pg_catalog,pg_temp; DO $r4h$ BEGIN IF "+identity_assertion(identity)+
           " OR NOT "+empty_public+" THEN RAISE EXCEPTION 'R4H_PUBLIC_NOT_EMPTY'; END IF; "
           "DROP SCHEMA public RESTRICT; END $r4h$; COMMIT;").encode()
    completed=lab_psql(pg,"folio",reset)
    require(completed.returncode==0 and not completed.stderr and lab_identity(pg)==identity,"R4H_PUBLIC_RESET")
    restore_command(pg,"folio",archive,"--use-list="+str(ENGINE_RUN/"restore-schema.toc"))
    require(lab_identity(pg)==identity,"R4H_RESTORE_GENERATION")
    actual=decode_catalog_snapshot(lab_psql(pg,"folio",catalog_snapshot_sql()))
    if actual!=expected:
        plan_acl=catalog_repair_plan(expected,actual)
        def pinned_json(value):
            return "convert_from(decode('"+encode(value).hex()+"','hex'),'UTF8')::jsonb"
        rows_expr=("SELECT coalesce(json_agg(json_build_array(kind,name,material) ORDER BY kind COLLATE \"C\","
                   "name COLLATE \"C\",material COLLATE \"C\"),'[]'::json) FROM ("+CATALOG_SQL+") reviewed")
        def assert_exact(snapshot):
            return ("DO $r4h$ BEGIN IF "+identity_assertion(identity)+
                    " OR ("+rows_expr+")::jsonb IS DISTINCT FROM "+pinned_json(snapshot["rows"])+
                    " OR ("+CAT_SCOPE_SQL+")::jsonb IS DISTINCT FROM "+pinned_json(snapshot["relations"])+
                    " THEN RAISE EXCEPTION 'R4H_CATALOG_TX_DRIFT'; END IF; END $r4h$;")
        sql=("BEGIN ISOLATION LEVEL REPEATABLE READ; SET LOCAL search_path=pg_catalog,pg_temp; "
             +assert_exact(actual)+";".join(stmt for item in plan_acl for stmt in item["commands"])+";"
             +assert_exact(expected)+"COMMIT;").encode()
        completed=lab_psql(pg,"folio",sql,timeout=30)
        require(completed.returncode==0 and not completed.stderr and not completed.stdout,"R4H_CATALOG_REPAIR")
    require(lab_identity(pg)==identity and
            decode_catalog_snapshot(lab_psql(pg,"folio",catalog_snapshot_sql()))==expected,"R4H_CATALOG_EXACT_RESTORE")
    # Only the synthetic revision marker used by the reviewed rehearsal.
    seed=lab_psql(pg,"folio",b"INSERT INTO public.alembic_version(version_num) VALUES ('20261210_conflict01');")
    require(seed.returncode==0 and not seed.stderr,"R4H_LAB_REVISION_SEED")
    return {"archive_sha256":digest(archive),"catalog":baseline_catalog(expected["rows"]),
            "database_toc_sha256":digest(plan["database"]),"schema_toc_sha256":digest(plan["schema"])}


def capture_rehearsal_inputs():
    """R4-A's reviewed schema-only capture, before production paths are hidden.
    Only called within the separately authorized child while parent owns locks.
    The custom archive, catalog rows and config are passed in memory, never
    written to the host or printed. No application data, TCP or approval.
    """
    require(REAL_PROVISIONING_LINKED and hostname()==HOST and os.getpid()==1
            and os.geteuid()==0 and OWNED_NS is not None and _namespaces()==OWNED_NS
            and os.environ.get("FOLIOSENTRY_R4H_ISOLATED")=="1","R4H_SCHEMA_CAPTURE_SCOPE")
    base=["/usr/bin/docker","--host","unix:///var/run/docker.sock"]
    def read(args, cap, data=None, timeout=10):
        result=subprocess.run(base+args,input=data,check=False,capture_output=True,
                              timeout=timeout,env=readonly_env())
        require(result.returncode==0 and len(result.stdout)<=cap and
                (not result.stderr or (len(result.stderr)==55 and
                 digest(result.stderr)=="88cb46494b3249cb7cc354338357ec6718eae891e2a2bbf86715ce129869ecff")),
                "R4H_SCHEMA_CAPTURE_COMMAND")
        return result.stdout
    def identity():
        ids=read(["ps","-q","--no-trunc","--filter","label=com.docker.compose.project=foliosentry-prod",
                 "--filter","label=com.docker.compose.service=db"],256).splitlines()
        require(len(ids)==1 and re.fullmatch(rb"[0-9a-f]{64}",ids[0]) is not None,"R4H_SCHEMA_DB_UNIQUE")
        cid=ids[0].decode()
        raw=read(["inspect","--format","{{.Image}}|{{.State.StartedAt}}|{{.State.Health.Status}}",cid],512)
        value=raw.decode().strip().split("|")
        require(len(value)==3 and value[0]==DB_IMAGE and value[2]=="healthy","R4H_SCHEMA_DB_IDENTITY")
        return cid,raw
    before=identity()
    cid=before[0]
    prefix=["exec","-i",cid,"env","-i","PATH=/usr/local/bin:/usr/bin:/bin","LC_ALL=C",
            "PGPASSFILE=/dev/null","PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000"]
    conn=["--no-password","-h","/var/run/postgresql","-p","5432","-U","folio","-d","folio"]
    def snapshot():
        raw=read(prefix+["psql","-X","-qAt","-v","ON_ERROR_STOP=1",*conn],2097152,catalog_snapshot_sql())
        value=decode_catalog_snapshot(type("ReadOnlyResult",(),{"returncode":0,"stderr":b"","stdout":raw})())
        baseline_catalog(value["rows"])
        return value
    expected=snapshot()
    archive=read(prefix+["pg_dump","--schema-only","--schema=public","--create","--format=custom",
                        "--lock-wait-timeout=2s",*conn],4194304,timeout=30)
    require(archive.startswith(b"PGDMP") and len(archive)>100,"R4H_SCHEMA_ARCHIVE")
    # Previously reviewed dedicated config, not volume files or credentials.
    config=HOME/".config/folio-sentry/pg-managed"
    hba,_=read_bytes(config/"pg_hba.conf",8192,noatime=True)
    tls,_=read_bytes(config/"md08-tls.conf",8192,noatime=True)
    require(digest(hba)==BASELINE_HBA_SHA and digest(tls)==BASELINE_TLS_SHA,"R4H_LAB_BASELINE_CONFIG_PIN")
    require(snapshot()==expected and identity()==before,"R4H_SCHEMA_CAPTURE_DRIFT")
    return archive,expected,(hba,tls)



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


def fresh_timer_material(facts, now=None):
    """Same exact R7 facts and 600-second margin, no stale preflight reuse."""
    now=time.time() if now is None else now
    require(type(facts) is dict and set(facts)=={"units","due","margin","checked"}
            and type(facts["checked"]) is int and type(facts["due"]) is int
            and 0<=now-facts["checked"]<=5 and facts["due"]-now>=TIMER_MARGIN
            and facts["margin"]==facts["due"]-facts["checked"]
            and set(facts["units"])==set(TIMER_UNITS)|set(SERVICE_UNITS),"R4H_LIVE_TIMER_FACTS")
    for name,row in facts["units"].items():
        require(set(row)==set(SHOW_PROPERTIES) and row["Id"]==name
                and all(type(value) is str and len(value)<=256 for value in row.values()),
                "R4H_LIVE_TIMER_FACTS")
        if name in SERVICE_UNITS:
            require(row["ActiveState"]=="inactive" and row["SubState"]=="dead","R4H_LIVE_TIMER_SERVICE")
    require(min(_timer_epoch(facts["units"][name]["NextElapseUSecRealtime"] or
                            facts["units"][name]["NextElapseRealtime"]) for name in TIMER_UNITS)==facts["due"],
            "R4H_LIVE_TIMER_DUE")
    return facts


def request_fresh_host_timers():
    _isolated_lab_guard()
    fd=int(os.environ["FOLIOSENTRY_R4H_TIMER_FD"])
    with socket.socket(fileno=os.dup(fd)) as channel:
        channel.settimeout(15)
        channel.sendall(b"T")
        with channel.makefile("rb") as stream:
            line=stream.readline(16385)
        require(0<len(line)<=16384 and line.endswith(b"\n"),"R4H_HOST_TIMER_REPLY")
        return fresh_timer_material(json.loads(line))


def recv_exact(channel,count):
    require(type(count) is int and 0<count<=6*1024*1024,"R4H_HOST_FRAME_BOUND")
    result=bytearray()
    while len(result)<count:
        raw=channel.recv(min(65536,count-len(result)))
        require(bool(raw),"R4H_HOST_FRAME_EOF")
        result.extend(raw)
    return bytes(result)


def relay_archive_to_host(export):
    """Retain a completed independent archive before the next scenario starts."""
    _isolated_lab_guard()
    raw=encode(export)
    require(0<len(raw)<=6*1024*1024,"R4H_EXPORT_FRAME")
    with socket.socket(fileno=os.dup(int(os.environ["FOLIOSENTRY_R4H_TIMER_FD"]))) as channel:
        channel.settimeout(15)
        channel.sendall(b"A"+struct.pack("!I",len(raw))+raw)
        require(recv_exact(channel,1)==b"R","R4H_DURABLE_ARCHIVE_COPY")


def serve_host_timers(channel, check, evidence=None, retained=None):
    """Only two fixed commands: locked timer query and verified archive copy."""
    timers=archives=0
    with channel:
        channel.settimeout(300)
        while True:
            request=channel.recv(1)
            if not request:
                return
            if request==b"T":
                timers+=1
                require(timers<=2*len(SCENARIOS),"R4H_HOST_TIMER_REQUEST_LIMIT")
                value=fresh_timer_material(check())
                channel.sendall(encode(value)+b"\n")
            elif request==b"A":
                archives+=1
                require(archives<=len(SCENARIOS) and evidence is not None and retained is not None,
                        "R4H_EXPORT_REQUEST_LIMIT")
                size=struct.unpack("!I",recv_exact(channel,4))[0]
                item=json.loads(recv_exact(channel,size))
                require(item["run"] not in retained,"R4H_EXPORT_REPLAY")
                check()
                require(retain_archives(evidence,[item])==1,"R4H_DURABLE_ARCHIVE_COPY")
                retained.append(item["run"])
                channel.sendall(b"R")
            else:
                raise Hold("R4H_HOST_TIMER_REQUEST")



def refresh_lab_sources(facts):
    """Refresh only the six copied originals inside the dedicated namespace."""
    _isolated_lab_guard()
    fresh_timer_material(facts)
    _engine_modules()
    from app import md08_f5n_r4g_refresh as lab_refresh
    from app.md08_c4b_oneshot import snapshot_digest
    clock=datetime.now(timezone.utc)
    def show(name):
        require(name in facts["units"],"R4H_LIVE_TIMER_UNKNOWN_UNIT")
        return dict(facts["units"][name])
    lab_refresh.refresh.refresh_projection_and_observation(
        source_config_dir=lab_refresh.SOURCE,projection_dir=lab_refresh.PROJECTION,
        kis_shared_dir=lab_refresh.SHARED,lock_root=lab_refresh.LOCKS,
        show=show,now=clock,validate_fire=True)
    snapshot=lab_refresh.load_linked_ops_snapshot(projection_dir=lab_refresh.PROJECTION,
                    kis_shared_dir=lab_refresh.SHARED,now=clock)
    require(snapshot.generation.written_at==snapshot.observation_written_at==clock,"R4H_LAB_MD06_CLOCK")
    # Use the original R7 reader/fence input rather than generating a receipt.
    sources=lab_refresh._current_digests(lambda:True)
    for name in SIX_SOURCES[:3]:
        require(digest(read_bytes(lab_refresh.SOURCE/name,65536)[0])==sources[name],
                "R4H_LAB_MD06_SOURCE_DRIFT")
    return snapshot_digest(snapshot),sources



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


def stage_lab_certificate():
    _isolated_lab_guard()
    path=Path("/run/md08-tls")
    require(not lexists(path),"R4H_LAB_CERT_EXISTS")
    path.mkdir(mode=0o700)
    os.chown(path,70,70)
    command=["/usr/bin/openssl","req","-x509","-newkey","rsa:2048","-nodes","-sha256","-days","1",
             "-config","/dev/null","-subj","/CN=md08-db.internal","-addext","subjectAltName=DNS:md08-db.internal",
             "-addext","basicConstraints=critical,CA:TRUE","-keyout",str(path/"server.key"),
             "-out",str(path/"server.crt")]
    result=subprocess.run(command,check=False,capture_output=True,timeout=10,
                          env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
    require(result.returncode==0,"R4H_LAB_CERT_GENERATION")
    for name in ("server.key","server.crt"):
        item=path/name
        require(stat.S_ISREG(item.lstat().st_mode) and item.lstat().st_nlink==1,"R4H_LAB_CERT_FILE")
        os.chown(item,70,70)
        os.chmod(item,0o600)
    cert=read_bytes(path/"server.crt",16384)[0]
    return digest(cert)


def publish_scenario_material(pg,run,scenario,host_namespaces,projection,sources,cert,restore_receipt):
    """Bind the existing R7 contracts to actual isolated catalog, server and
    runtime observations. The final timer is fetched after role startup.
    Uses the exact R4-A predictions, never a synthetic or production approval.
    """
    _isolated_lab_guard()
    v,_,trace,lab,coordinator,_,process_identity=_engine_modules()
    from app import md08_f5n_prearm as p, md08_f5n_transition as n, md08_f5d_transition as tx
    from app import md08_f5n_r4g_reload as reload, md08_f5n_r4g_owner as owner
    from app.md08_f5i_access import ConfigAccess
    require(restore_receipt["catalog"]=={"observed_rows":189,"catalog_sha256":BASELINE_CATALOG_SHA,
            "required_baseline_rows":189,"production_admission":"HOLD"},"R4H_RESTORE_RECEIPT")
    require(observe_lab_catalog(pg)==restore_receipt["catalog"],"R4H_CATALOG_DRIFT")
    identity=lab_identity(pg)
    sql_generation=digest(encode([identity[5],identity[6]]))
    # Same query/order and hash definition as #114 loaded_metadata.
    query=("SELECT json_build_array(a,b,c,d,e,f,g,h,i) FROM ("+lab.LOADED_SQL+
           ") AS loaded(a,b,c,d,e,f,g,h,i);").encode()
    raw=lab_psql(pg,"folio",query)
    require(raw.returncode==0 and not raw.stderr,"R4H_LOAD_GENERATION")
    row=json.loads(raw.stdout)
    require(type(row) is list and len(row)==9 and row[2] is True
            and row[4:6]==[BASELINE_HBA_SHA,BASELINE_TLS_SHA] and len(row[7])==7,"R4H_LOAD_GENERATION")
    load_generation=digest(encode([*row[:2],*row[3:7]]))
    before=tx.Config(read_bytes(LAB_CONFIG/"pg_hba.conf",8192)[0],read_bytes(LAB_CONFIG/"md08-tls.conf",8192)[0])
    target=tx.Plan(before,LAB_RELAY_IP,BASELINE_HBA_SHA,cert,R4A_INSTALLED_CATALOG).candidate()
    runtime_tree=p.immutable_tree(v.RUNTIME)
    mount_sha=digest(Path("/proc/self/mountinfo").read_bytes())
    acl_program=p.sql_program_pin()
    db_cid=digest(encode({"cluster":identity[5],"generation":sql_generation,
                          "pgdata":_path_identity(LAB_DATA)}))
    facts=request_fresh_host_timers()
    expires=facts["checked"]+180
    review={"purpose":n.PURPOSE,"approval":None,"expires":expires,"cluster":identity[5],
            "db_ip":LAB_DB_IP,"source":LAB_RELAY_IP,"config_access":ConfigAccess(1000,70).record(),
            "clients":{key:{"user":"folio","address":LAB_COMPARISON_IP if key=="backend" else None,"ssl":False}
                       for key in ("backend","md06","backup")},
            "allow_inverse":True,"production_admission":"HOLD",
            "evidence":digest(encode(restore_receipt)),"prior_r4_journal":F5L_R4_MAPPED_PIN,
            "baseline_catalog":BASELINE_CATALOG_SHA,"installed_catalog":R4A_INSTALLED_CATALOG,"rollback_catalog":R4A_INVERSE_CATALOG,
            "baseline_hba":BASELINE_HBA_SHA,"baseline_tls":BASELINE_TLS_SHA,
            "candidate_hba":digest(target.hba),"candidate_tls":digest(target.tls),
            "certificate":cert,"ca_sha256":cert,"leaf_sha256":cert,
            "sql_generation":sql_generation,"load_generation":load_generation,
            "forward_challenge":secrets.token_hex(32),"rollback_challenge":secrets.token_hex(32),
            "db_cid":db_cid,"mount_digest":mount_sha}
    require(set(review)==n.FIELDS-{"projection"},"R4H_LAB_REVIEW_FIELDS")
    catalog={"scope":trace.VALIDATION_CATALOG,"db_cid":db_cid,"sql_generation":sql_generation,
             "load_generation":load_generation,"acl_program":acl_program,"baseline_catalog":BASELINE_CATALOG_SHA,
             "installed_catalog":R4A_INSTALLED_CATALOG,"rollback_catalog":R4A_INVERSE_CATALOG,
             "source_receipt":R4A_REHEARSAL_PIN}
    catalog_raw=encode(catalog)
    document={k:review[k] for k in p.REVIEW_KEYS if k!="projection"}
    document.update(purpose=trace.VALIDATION_PREARM,review_sha=run,catalog_scope=trace.VALIDATION_CATALOG,
                    catalog_evidence=digest(catalog_raw),acl_program=acl_program,candidate_history=CANDIDATE_HISTORY,
                    runtime_tree=runtime_tree,checker_tree=runtime_tree,
                    watchdog_identity=digest(encode(process_identity(os.getpid()))),md06_previous_projection=projection)
    initial={"run":run,"review_template":review,"document_template":document,
             "initial_sources":sources,"production_admission":"HOLD"}
    manifest={"purpose":v.PURPOSE,"run":run,"scenario":scenario,"expires":expires,
              "runtime_tree":runtime_tree,"provider_sha":digest(v._read(v.PROVIDER,1048576)),
              "namespaces":_namespaces(),"host_namespaces":host_namespaces,"mount_sha":mount_sha,
              "cluster":identity[5],"candidate_history":CANDIDATE_HISTORY,"acl_program":acl_program,
              "initial_state_sha":digest(encode(initial)),"timer_checked":facts["checked"],"timer_due":facts["due"],
              "timer_margin_seconds":facts["margin"],"production_admission":"HOLD"}
    v.validate_manifest(manifest,time.time())
    for name,data in (("initial-state-"+run+".json",encode(initial)),
                      ("catalog-evidence-"+run+".json",catalog_raw),
                      ("timer-facts-"+run+".json",encode({"run":run,"manifest_sha":digest(encode(manifest)),
                       "checked":facts["checked"],"due":facts["due"],"units":facts["units"],"production_admission":"HOLD"}))):
        coordinator._publish_validation_control(v.ROOT/name,data)
    raw=encode(manifest)
    _lab_exclusive_bytes(v.MANIFEST,raw)
    # The anchor is created only in the private /etc tmpfs by the root parent.
    require(v.ANCHOR==ENGINE_ANCHOR and not lexists(v.ANCHOR),"R4H_LAB_ANCHOR_REPLAY")
    fd=os.open(v.ANCHOR,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
    try:
        data=digest(raw).encode()+b"\n"
        require(os.write(fd,data)==len(data),"R4H_LAB_ANCHOR_WRITE")
        os.fsync(fd)
    finally:os.close(fd)
    reload._control_once(owner.REVIEW,encode({"run":run,"manifest":digest(raw),
                  "binding":{"review_sha":run,"db_cid":db_cid,"sql_generation":sql_generation},
                  "namespaces":manifest["namespaces"],"mount_sha":mount_sha,"timer_due":facts["due"],"expires":expires,
                  **{k:review[k] for k in ("baseline_hba","baseline_tls","candidate_hba","candidate_tls")},
                  "production_admission":"HOLD"}))
    v.validate_manifest(manifest,time.time())
    return manifest



def launch_lab_role(run, phase, role, network):
    """Launch the existing wire service in a pinned, independently observed process."""
    v,_,_,_,_,_,process_identity=_engine_modules()
    from app import md08_f5n_r4g_lab_peer as peers
    from app import md08_f5n_r4g_owner as owner
    from app import md08_f5n_r4g_owner_wire as wire
    from app import md08_f5n_r4g_supervisor as sup
    require(type(run) is str and HEX64.fullmatch(run) is not None,"R4H_RUN_ID")
    owner_role=role=="owner"
    require((owner_role and phase is None) or (role in peers.ROLES and phase in ("forward","inverse")),
            "R4H_LAB_ROLE_SCOPE")
    path=wire.SOCKET if owner_role else peers.phase_socket(phase,role)
    require(not lexists(path),"R4H_ROLE_SOCKET_REPLAY")
    read_fd,write_fd=os.pipe2(os.O_CLOEXEC)
    stop_read,stop_write=os.pipe2(os.O_CLOEXEC)
    # The child reports readiness only after actually binding its socket. The
    # engine later publishes the checker/runner identity; never guessed here.
    code="""
import os,json,socket,time,select
from app import md08_f5n_r4g_validation as v, md08_f5n_r4g_owner_wire as wire
from app import md08_f5n_r4g_owner as owner, md08_f5n_r4g_lab_peer as peers
run,phase,role,ready,stop=sys.argv[1:]
ready=int(ready);stop=int(stop)
os.umask(0o077)
end=time.monotonic()+100
wall=time.time()+100
def left():
    remaining=min(end-time.monotonic(),wall-time.time())
    if remaining<=0: raise RuntimeError("R4H_ROLE_WINDOW")
    return remaining
with socket.socket(socket.AF_UNIX) as listener:
    if role=="owner":
        with socket.socket(socket.AF_UNIX) as sentinel:
            sentinel.bind(str(wire.SOCKET))
            os.chmod(wire.SOCKET,0o600)
            listener.bind(wire.endpoint(run)); listener.listen(1)
            os.write(ready,b"R");os.close(ready)
            authority=owner.ROOT/("owner-peer-"+run+".json")
            while not authority.with_suffix(".sha256").is_file():
                time.sleep(min(.02,left()))
            wire.serve(run,listener,wall,end)
    else:
        path=peers.phase_socket(phase,role)
        listener.bind(str(path)); os.chmod(path,0o600);listener.listen(1)
        os.write(ready,b"R");os.close(ready)
        listener.settimeout(left())
        readable=select.select([listener,stop],[],[],left())[0]
        if listener not in readable:
            # Cancellation is only for a never-accepted peer after #114's
            # independently verified complete. A claimed peer cannot be cancelled.
            claim=v.ROOT/("peer-claim-"+run+"-"+phase+"-"+role+".json")
            if stop not in readable or os.read(stop,1)!=b"X" or claim.exists() or not (v.ROOT/("run-"+run)/"validation-complete.json").is_file():
                raise RuntimeError("R4H_PEER_NOT_REAPED")
            sys.exit(0)
        with listener.accept()[0] as channel:
            manifest=json.loads(v._read(v.MANIFEST,65536))
            if manifest["run"]!=run: raise RuntimeError("R4H_ROLE_RUN")
            initial=json.loads(v._read(v.ROOT/("initial-state-"+run+".json"),65536))
            peers.serve_phase_peer(channel,manifest,initial["review_template"],phase,role,end,wall)
"""
    command=_fixed_engine_cmd(code,run,phase or "",role,str(write_fd),str(stop_read))
    if owner_role:
        command[1:2]=["--reuid=1000","--regid=1000"]
        expected=network["runner"]
    elif role in ("relay","comparison","backend"):
        netns=PEER_NETNS if role=="relay" else LAB_OTHER_NETNS
        command=["nsenter","--net=/run/netns/"+netns,*command]
        expected=network["relay" if role=="relay" else "comparison"]
    else:
        expected=network["runner"]
    try:
        proc=subprocess.Popen(command,pass_fds=(write_fd,stop_read),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                              env={"PATH":"/usr/bin:/bin"})
        OWNED["pids"].append(proc)
        os.close(write_fd);write_fd=-1
        os.close(stop_read);stop_read=-1
        ROLE_STOP_FDS[proc.pid]=stop_write;stop_write=-1
        require(bool(select.select([read_fd],[],[],5)[0]) and os.read(read_fd,1)==b"R"
                and proc.poll() is None,"R4H_LAB_ROLE_START")
        identity=process_identity(proc.pid)
        info=path.lstat()
        require(stat.S_ISSOCK(info.st_mode) and info.st_uid==(1000 if owner_role else 0)
                and stat.S_IMODE(info.st_mode)==0o600 and
                os.readlink("/proc/"+str(proc.pid)+"/ns/net")==expected,"R4H_LAB_ROLE_IDENTITY")
        RUN_OWNED_PATHS[path]=_path_identity(path)
        return proc,{"process":identity,"net":expected,"address":
                    LAB_RELAY_IP if role=="relay" else LAB_COMPARISON_IP if role in ("backend","comparison") else None}
    finally:
        os.close(read_fd)
        if write_fd>=0:os.close(write_fd)
        if stop_read>=0:os.close(stop_read)
        if stop_write>=0:os.close(stop_write)


def publish_lab_roles(run,scenario,network):
    """Actual per-run role identities, not saved static review files."""
    _isolated_lab_guard()
    v,_,_,_,coordinator,_,_=_engine_modules()
    from app import md08_f5n_r4g_owner as owner, md08_f5n_r4g_lab_peer as peers
    from app import md08_f5n_r4g_supervisor as sup, md08_f5n_r4g_reload as reload
    require(scenario in SCENARIOS,"R4H_SCENARIO")
    for path in (sup.SOCKET_ROOT,owner.JOURNALS,v.ROOT/("observer-"+run),
                 v.ROOT/("observer-ledgers-"+run),v.ROOT/"independent-archives"):
        if not lexists(path):
            path.mkdir(mode=0o700)
        require(path.resolve(strict=True)==path and stat.S_ISDIR(path.lstat().st_mode)
                and stat.S_IMODE(path.lstat().st_mode)==0o700,"R4H_LAB_ROLE_DIRECTORY")
    if owner.JOURNALS.lstat().st_uid==0:
        os.chown(owner.JOURNALS,1000,1000)
    require(owner.JOURNALS.lstat().st_uid==1000,"R4H_OWNER_JOURNAL_UID")
    own_run=owner.JOURNALS/("run-"+run)
    own_run.mkdir(mode=0o700)
    os.chown(own_run,1000,1000)
    owner_proc,owner_identity=launch_lab_role(run,None,"owner",network)
    reload._control_once(owner.ROOT/("owner-process-"+run+".json"),encode(
        {"run":run,"owner":owner_identity["process"],"production_admission":"HOLD"}))
    templates={"production_admission":"HOLD"}
    processes=[owner_proc]
    phases=("forward",) if scenario=="forward_verified" else ("forward","inverse")
    for phase in phases:
        roles={}
        for role in peers.ROLES:
            proc,row=launch_lab_role(run,phase,role,network)
            processes.append(proc)
            roles[role]=row
        templates[phase]={"roles":roles,"production_admission":"HOLD"}
    require(len({p.pid for p in processes})==len(processes),"R4H_LAB_ROLE_ALIAS")
    coordinator._publish_validation_control(v.ROOT/("peer-template-"+run+".json"),encode(templates))
    return processes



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


def verified_archive_export(run,closure):
    """Preserve independent reviewed originals before the lab tmpfs disappears."""
    v,archive,trace,_,_,_,_=_engine_modules()
    v._prior_complete(v.ROOT/("run-"+run))
    path=archive.archive_path(run)
    data,pin=trace._read_complete_archive(path,0)
    require(pin==closure["archive_sha"] and closure["run"]==run,"R4H_EXPORT_ARCHIVE_PIN")
    return {"run":run,"original_archive_sha256":pin,"closure":closure,
            "files":{name:{"sha256":digest(raw),"base64":base64.b64encode(raw).decode("ascii")}
                     for name,raw in sorted(data.items())}}


def retain_archives(evidence,exports):
    """Host copy is byte-exact, not a claim to preserve Lab inode identity."""
    require(type(exports) is list and len(exports)<=len(SCENARIOS),"R4H_EXPORT_SCOPE")
    seen=set()
    for item in exports:
        require(type(item) is dict and set(item)=={"run","original_archive_sha256","closure","files"}
                and type(item["run"]) is str and HEX64.fullmatch(item["run"]) is not None
                and item["run"] not in seen and item["closure"]["run"]==item["run"]
                and item["closure"]["archive_sha"]==item["original_archive_sha256"]
                and HEX64.fullmatch(item["original_archive_sha256"]) is not None,"R4H_EXPORT_SCOPE")
        seen.add(item["run"])
        files=item["files"]
        require(type(files) is dict and 0<len(files)<=64,"R4H_EXPORT_FILE_COUNT")
        copied={}
        for name,record in files.items():
            require(type(name) is str and re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}",name) is not None and name not in (".","..")
                    and type(record) is dict and set(record)=={"sha256","base64"}
                    and type(record["base64"]) is str and len(record["base64"])<=87384,
                    "R4H_EXPORT_FILE")
            raw=base64.b64decode(record["base64"],validate=True)
            require(0<len(raw)<=65536 and digest(raw)==record["sha256"],"R4H_EXPORT_FILE_PIN")
            copied[name]=raw
        require("validation-complete.json" in copied and "validation-capture.json" in copied
                and "validation-hold.json" not in copied and
                digest(copied["validation-complete.json"])==item["closure"]["complete_sha"],
                "R4H_EXPORT_COMPLETION")
        target=evidence/("archive-"+item["run"])
        target.mkdir(mode=0o700)
        for name,raw in copied.items():
            write_once(target/name,raw)
        write_once(evidence/("archive-copy-"+item["run"]+".json"),encode({
            "original_archive_sha256":item["original_archive_sha256"],"closure":item["closure"],
            "files":{name:digest(raw) for name,raw in copied.items()},
            "copy_preserves_original_inode":False,"production_admission":"HOLD"})+b"\n")
    return len(seen)


def execute_lab_scenario(pg,postmaster,scenario,network,host_namespaces,restore_receipt,cert):
    """One immutable #114 engine invocation and independent archive audit."""
    run=secrets.token_hex(32)
    projection,sources=refresh_lab_sources(request_fresh_host_timers())
    provision_peer_scram(pg,run)
    roles=publish_lab_roles(run,scenario,network)
    publish_scenario_material(pg,run,scenario,host_namespaces,projection,sources,cert,restore_receipt)
    from app import md08_f5n_r4g_owner as owner
    for path in (ENGINE_ROOT/"review.json",ENGINE_ANCHOR,owner.REVIEW,owner.REVIEW.with_suffix(".sha256"),
                 ENGINE_RUN/"restore-database.toc",ENGINE_RUN/"restore-schema.toc",
                 ENGINE_ROOT/("peer-scram-"+run+".secret")):
        RUN_OWNED_PATHS[path]=_path_identity(path)
    engine,result=invoke_existing_engine(scenario)
    for role in roles:
        fd=ROLE_STOP_FDS.pop(role.pid)
        try:
            # Accepted peers and owner finish their own protocol. The stop
            # pipe only releases unaccepted peers after verified completion.
            if role is not roles[0] and role.poll() is None:
                try: os.write(fd,b"X")
                except BrokenPipeError: pass
        finally:os.close(fd)
    closure=publish_independent_closure(pg,run,postmaster,[*roles,engine],result)
    export=verified_archive_export(run,closure)
    return {"scenario":scenario,"run":run,"closure":closure},export



def retire_scenario(pg,postmaster,run,owned_dirs):
    _isolated_lab_guard()
    v,_,_,_,_,_,_=_engine_modules()
    from app import md08_f5n_r4g_owner as owner, md08_f5n_r4g_owner_wire as wire
    from app import md08_f5n_r4g_lab_peer as peers
    from app import md08_f5n_r4g_supervisor as sup
    v._prior_complete(v.ROOT/("run-"+run))
    require(postmaster in OWNED["pids"] and postmaster.poll() is None
            and all(p is postmaster or p.poll()==0 for p in OWNED["pids"]),
            "R4H_SCENARIO_REAP")
    postmaster.terminate()
    require(postmaster.wait(timeout=10)==0 and not Path("/proc",str(postmaster.pid)).exists(),
            "R4H_PG_NORMAL_STOP")
    require(not lexists(ENGINE_SOCKET),"R4H_PG_SOCKET_REMAINS")
    # Remove only the exact new Lab roots whose inodes were captured before
    # initialization. Previous per-run journals, ledgers and archives remain.
    for path,ident in owned_dirs.items():
        require(path in (LAB_DATA,LAB_CONFIG,LAB_PG) and path.resolve(strict=True)==path
                and _path_identity(path)==ident,"R4H_SCENARIO_RESET_IDENTITY")
        shutil.rmtree(path)
        path.mkdir(mode=0o755)
    sockets={peers.phase_socket(phase,role) for phase in ("forward","inverse") for role in peers.ROLES}
    require(set(sup.SOCKET_ROOT.iterdir())<=sockets,"R4H_SCENARIO_IPC_REMAINS")
    for path in (*sockets,wire.SOCKET):
        if lexists(path):
            info=path.lstat()
            require(stat.S_ISSOCK(info.st_mode) and info.st_uid==(1000 if path==wire.SOCKET else 0)
                    and stat.S_IMODE(info.st_mode)==0o600 and RUN_OWNED_PATHS.get(path)==_path_identity(path),
                    "R4H_SCENARIO_SOCKET_IDENTITY")
            path.unlink()
    for path in (v.MANIFEST,v.ANCHOR,owner.REVIEW,owner.REVIEW.with_suffix(".sha256"),
                 ENGINE_RUN/"restore-database.toc",ENGINE_RUN/"restore-schema.toc",
                 v.ROOT/("peer-scram-"+run+".secret")):
        info=path.lstat()
        require(path.resolve(strict=True)==path and stat.S_ISREG(info.st_mode)
                and info.st_uid==0 and info.st_nlink==1 and not info.st_mode&0o022
                and RUN_OWNED_PATHS.get(path)==_path_identity(path),"R4H_SCENARIO_CONTROL_IDENTITY")
        path.unlink()
    OWNED["pids"].clear()
    RUN_OWNED_PATHS.clear()
    v._prior_complete(v.ROOT/("run-"+run))



def provision_and_execute(repo, preflight, host_namespaces, attempted, exports=None):
    global OWNED_NS
    require(REAL_PROVISIONING_LINKED, "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
    require(os.environ.get("FOLIOSENTRY_R4H_ISOLATED") == "1", "R4H_NAMESPACE_REEXEC_REQUIRED")
    current = _namespaces()
    require(os.getpid() == 1 and all(current[key] != host_namespaces[key] for key in NAMESPACES),
            "R4H_NAMESPACE_NOT_ISOLATED")
    install_identity_maps()
    OWNED_NS = current
    archive,expected,baseline=capture_rehearsal_inputs()
    stage_host_inputs(repo)
    pg = preflight["observations"]["pg17"]
    if pg.get("source")=="r4a_image":
        export_pg17_image(pg)
    isolate_mounts(pg)
    network = isolate_network()
    observations={"namespaces":current,"host_namespaces":host_namespaces,"network":network}
    observations["md06_digests"]=stage_lab_md06()
    stage_lab_runtime(repo)
    cert=stage_lab_certificate()
    if pg.get("source")=="r4a_image":
        observations["pg17_image_versions"]=attach_pg17_image(pg)
    elif pg.get("source")=="native":
        require(pg17_versions(lambda name:pg_command(pg,name,server=name in ("postgres","initdb")))
                ==pg["native_versions"],"R4H_PG17_VERSION_DRIFT")
    else:
        raise Hold("R4H_PG17_SOURCE_UNAVAILABLE")
    observations["pg17_source"]=pg["source"]
    results=[]
    exports=[] if exports is None else exports
    for scenario in SCENARIOS:
        # Each uses a fresh cluster; forward success cannot leak installed ACL
        # into the next scenario. Exact prior closure checked before reset.
        request_fresh_host_timers()
        attempted.append(scenario)
        postmaster=start_dedicated_pg17(pg,baseline)
        owned_dirs={path:_path_identity(path) for path in (LAB_DATA,LAB_CONFIG,LAB_PG)}
        receipt=apply_rehearsal_schema(pg,archive,expected)
        item,export=execute_lab_scenario(pg,postmaster,scenario,network,host_namespaces,receipt,cert)
        results.append(item)
        relay_archive_to_host(export)
        exports.append(item["run"])
        retire_scenario(pg,postmaster,item["run"],owned_dirs)
    require([item["scenario"] for item in results]==list(SCENARIOS),"R4H_SCENARIO_SET")
    return {"purpose":PURPOSE,"mode":"execute","status":"PASS","actual_pass_claimed":True,
            "scenarios_attempted":list(attempted),"scenarios":results,"observations":observations,
            "archive_exports":exports,"production_admission":"HOLD","automatic_retry":False}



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
    exports=[]
    try:
        result = provision_and_execute(repo, preflight, host_ns, attempted, exports)
    except (Hold, OSError, subprocess.SubprocessError) as exc:
        code = str(exc) if isinstance(exc, Hold) else type(exc).__name__
        result = execute_blocked(preflight, code)
        result["scenarios_attempted"] = attempted
    finally:
        try:
            cleanup_errors = cleanup_owned()
        except (Hold, OSError, subprocess.SubprocessError):
            cleanup_errors = ["R4H_CLEANUP_UNVERIFIED"]
    result["archive_exports"]=exports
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
    parent,child=socket.socketpair()
    errors=[]
    retained=[]
    def serve():
        try:
            serve_host_timers(parent,check,Path(prepared["evidence"]),retained)
        except (Hold,OSError,subprocess.SubprocessError,ValueError,KeyError,TypeError) as exc:
            errors.append(str(exc) if isinstance(exc,Hold) else type(exc).__name__)
    env["FOLIOSENTRY_R4H_TIMER_FD"]=str(child.fileno())
    proc=None
    thread=None
    try:
        proc=subprocess.Popen(
            ["unshare", "--mount", "--net", "--pid", "--user", "--fork",
             "--map-users=0:0:1001","--map-groups=0:0:1001","--setgroups=allow",
             "--propagation", "private", "--mount-proc", "--kill-child=KILL", sys.executable, "-I", "-B",
             prepared["staged_launcher"], "--isolated-child",
             "--repo", str(repo), "--confirm", CONFIRM, "--evidence", prepared["evidence"]],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env,pass_fds=(child.fileno(),))
        child.close()
        thread=threading.Thread(target=serve)
        thread.start()
        try:
            out,err=proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            out,err=proc.communicate(timeout=10)
            errors.append("R4H_NAMESPACE_TIMEOUT")
        completed=subprocess.CompletedProcess(proc.args,proc.returncode,out,err)
    finally:
        child.close()
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if thread is not None:
            thread.join(timeout=20)
            if thread.is_alive():
                parent.shutdown(socket.SHUT_RDWR)
                thread.join(timeout=5)
                errors.append("R4H_HOST_TIMER_IPC_REAP")
        parent.close()
    try:
        result = json.loads(completed.stdout or "{}")
        if type(result) is not dict or result.get("status") not in ("PASS","HOLD"):
            raise ValueError("R4H_CHILD_RESULT")
    except (json.JSONDecodeError,ValueError):
        result = execute_blocked(preflight, "R4H_ISOLATED_CHILD_UNREADABLE")
        result["stderr_sha256"] = digest((completed.stderr or "").encode())
    try:
        check()
    except (Hold, OSError, subprocess.SubprocessError):
        result["status"] = "HOLD"
        result["actual_pass_claimed"] = False
        result["postcheck"] = "HOLD"
    exports=result.pop("archive_exports",[])
    result["archives_retained"]=len(retained)
    result["archive_runs_retained"]=retained
    if exports!=retained or completed.returncode!=0 or completed.stderr or (result.get("status")=="PASS" and
            (len(retained)!=len(SCENARIOS) or result.get("scenarios_attempted")!=list(SCENARIOS))):
        result["status"]="HOLD"
        result["actual_pass_claimed"]=False
        if exports!=retained:
            errors.append("R4H_DURABLE_ARCHIVE_COPY")
    if errors:
        result["status"]="HOLD"
        result["actual_pass_claimed"]=False
        result["host_timer_errors"]=errors
    result["prepare"] = prepared
    evidence = Path(prepared["evidence"])
    try:
        name = "provision-observation.json" if result.get("observations") else "execute-hold.json"
        if not lexists(evidence / name):
            write_once(evidence / name, encode(result) + b"\n")
    except (Hold, OSError):
        result["evidence_write"] = "HOLD"
        result["status"]="HOLD"
        result["actual_pass_claimed"]=False
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result.get("status") != "HOLD" else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Hold as exc:
        code = exc.args[0] if exc.args and type(exc.args[0]) is str else "R4H_HOLD"
        print(json.dumps(hold_record(code), sort_keys=True, indent=2))
        raise SystemExit(2)

