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
R2_ROOT = EVIDENCE / "f5n-r4f-r2-3fa5cccf"
R2_PIN = "eb1d0c72d83f1c21d9e284116265f246c51d327e356dcef0c58d52b9c473c4be"
CANDIDATE_HISTORY = "38c386f68923f01e5361595fa2b91cee76ea6aa5d0eaec99cb9003e901134009"
ENGINE_ROOT = Path("/var/lib/folio-sentry/f5n-r4g-validation")
ENGINE_RUNTIME = Path("/opt/folio-sentry/f5n-r4g-validation")
ENGINE_ANCHOR = Path("/etc/folio-sentry/f5n-r4g-validation.sha256")
ENGINE_RUN = Path("/run/f5n-r4g-validation")
ENGINE_SOCKET = ENGINE_RUN / "pg/.s.PGSQL.55432"
PRODUCTION_RUNTIME = Path("/opt/folio-sentry/f5n-db-runtime")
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
MD06_SOURCE_CANDIDATES = (
    HOME / ".config/folio-sentry",
    HOME / ".local/state/folio-sentry",
)
MD06_PROJECTION_CANDIDATES = (
    HOME / ".local/state/folio-sentry/md06-ro",
    Path("/run/md06-ro"),
)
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
FORBIDDEN_EXECUTE = (
    "unittest.mock",
    "mock.patch",
    "docker pull",
    "docker build",
)
HEX64 = re.compile(r"[0-9a-f]{64}")
OWNED = {"pids": [], "mounts": [], "paths": []}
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


def read_bytes(path, cap, *, noatime=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    if noatime:
        flags |= os.O_NOATIME
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= cap,
                "R4H_FILE")
        data = os.read(fd, cap + 1)
        require(len(data) == info.st_size, "R4H_FILE_DRIFT")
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


def observe_operating_git():
    holds = []
    facts = {"path": str(OPERATING), "expected": OPERATING_GIT, "head": None, "clean": None}
    git_dir = OPERATING / ".git"
    if not lexists(OPERATING) or not lexists(git_dir):
        holds.append("R4H_OPERATING_GIT_MISSING")
        return facts, holds
    try:
        head = subprocess.run(
            ["git", "-C", str(OPERATING), "rev-parse", "HEAD"],
            check=False, capture_output=True, text=True, timeout=10,
        )
        status = subprocess.run(
            ["git", "-C", str(OPERATING), "status", "--porcelain"],
            check=False, capture_output=True, text=True, timeout=10,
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
        # Dedicated lab PG must run as UID 70. A different name is not fatal
        # if the numeric UID exists; the name is recorded only.
        facts["70"]["note"] = "UID70_PRESENT"
    return facts, holds


def observe_tools():
    holds = []
    needed = ("unshare", "mount", "umount", "ip", "setpriv", "systemctl")
    facts = {}
    for name in needed:
        path = shutil.which(name)
        facts[name] = path
        if path is None:
            holds.append("R4H_TOOL_MISSING")
    return facts, holds


def observe_pg17():
    holds = []
    facts = {"bin": None, "postgres": None, "initdb": None, "psql": None}
    for directory in PG_BIN_CANDIDATES:
        postgres = directory / "postgres"
        initdb = directory / "initdb"
        psql = directory / "psql"
        if postgres.is_file() and initdb.is_file() and psql.is_file():
            facts = {
                "bin": str(directory),
                "postgres": str(postgres),
                "initdb": str(initdb),
                "psql": str(psql),
            }
            break
    if facts["postgres"] is None:
        holds.append("R4H_PG17_BINARIES_MISSING")
    return facts, holds


def observe_engine_paths():
    holds = []
    facts = {}
    for path in (ENGINE_ROOT, ENGINE_RUNTIME, ENGINE_ANCHOR, ENGINE_RUN, ENGINE_SOCKET):
        facts[str(path)] = lexists(path)
        if lexists(path):
            holds.append("R4H_ENGINE_PATH_ALREADY_PRESENT")
    # Merged engine paths sit outside the archive prefixes. Host writes to
    # those locations are forbidden; isolated mount binds are the only
    # permitted mapping, and only after independent observation succeeds.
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
            children = {}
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
            for child in list(locals().get("children", {}).values()):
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
        require(len(data) == info.st_size, "R4H_R2_JOURNAL_RACE")
        return _journal_signature(info), digest(data), data
    finally:
        os.close(fd)


def observe_md06_sources():
    holds = []
    facts = {"source_dir": None, "projection_dir": None, "digests": {}}
    source = next((path for path in MD06_SOURCE_CANDIDATES if path.is_dir()), None)
    projection = next((path for path in MD06_PROJECTION_CANDIDATES if path.is_dir()), None)
    facts["source_dir"] = str(source) if source else None
    facts["projection_dir"] = str(projection) if projection else None
    if source is None:
        holds.append("R4H_MD06_SOURCE_MISSING")
        return facts, holds
    for name in ("md06-schedule.json", "md06-last-KR.json", "md06-last-US.json"):
        path = source / name
        try:
            raw, _info = read_bytes(path, 4096)
            facts["digests"][name] = digest(raw)
        except (Hold, OSError):
            holds.append("R4H_MD06_SOURCE_UNREADABLE")
    if projection is None:
        holds.append("R4H_MD06_PROJECTION_MISSING")
    else:
        for name in ("md06-ro-generation.json", "md06-host-observation.json", "md06-ops-link.json"):
            path = projection / name
            try:
                raw, _info = read_bytes(path, 65536)
                facts["digests"][name] = digest(raw)
            except (Hold, OSError):
                holds.append("R4H_MD06_PROJECTION_UNREADABLE")
    missing = [name for name in SIX_SOURCES if name not in facts["digests"]]
    if missing:
        holds.append("R4H_MD06_SIX_SOURCE_INCOMPLETE")
    return facts, holds


def _parse_show(text):
    props = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key] = value
    return props


def observe_timers():
    holds = []
    facts = {"units": {}, "due": None, "margin": None}
    now = time.time()
    dues = []
    for unit in TIMER_UNITS + SERVICE_UNITS:
        try:
            completed = subprocess.run(
                ["systemctl", "--user", "show", unit,
                 "--property=" + ",".join(SHOW_PROPERTIES), "--no-page"],
                check=False, capture_output=True, text=True, timeout=10,
            )
            props = _parse_show(completed.stdout or "")
            facts["units"][unit] = props
            if completed.returncode != 0 or props.get("Id") != unit:
                holds.append("R4H_TIMER_UNREADABLE")
                continue
            if unit.endswith(".service"):
                if props.get("ActiveState") != "inactive" or props.get("SubState") != "dead":
                    holds.append("R4H_TIMER_SERVICE_ACTIVE")
            else:
                raw = props.get("NextElapseUSecRealtime") or ""
                if not raw.isdigit():
                    holds.append("R4H_TIMER_NEXT_UNKNOWN")
                    continue
                due = int(raw) / 1_000_000
                dues.append(due)
                if due - now < TIMER_MARGIN:
                    holds.append("R4H_TIMER_MARGIN")
        except (OSError, subprocess.TimeoutExpired):
            holds.append("R4H_TIMER_UNREADABLE")
    if dues:
        facts["due"] = int(min(dues))
        facts["margin"] = int(min(dues) - now)
        if facts["margin"] < TIMER_MARGIN:
            holds.append("R4H_TIMER_MARGIN")
    else:
        holds.append("R4H_TIMER_NEXT_UNKNOWN")
    return facts, holds


def observe_candidate_venv():
    holds = []
    facts = {"path": None, "expected": CANDIDATE_HISTORY, "present": False}
    candidates = (
        PRODUCTION_RUNTIME / "venv",
        ENGINE_RUNTIME / "venv",
        TOOLS / "candidate-venv",
    )
    for path in candidates:
        if path.is_dir():
            facts["path"] = str(path)
            facts["present"] = True
            break
    if not facts["present"]:
        holds.append("R4H_CANDIDATE_VENV_MISSING")
    else:
        # Tree pin verification requires root-owned immutable files. Host
        # observation records presence only; execute re-checks the pin.
        facts["pin_verified"] = False
        if os.geteuid() == 0:
            try:
                facts["tree"] = immutable_tree_digest(Path(facts["path"]).parent
                                                      if Path(facts["path"]).name == "venv"
                                                      else Path(facts["path"]))
            except (Hold, OSError):
                holds.append("R4H_CANDIDATE_VENV_PIN_UNVERIFIED")
            else:
                # The pinned digest is the candidate history tree, not a freshly
                # invented hash. Presence without an independent re-read match
                # remains HOLD.
                holds.append("R4H_CANDIDATE_VENV_PIN_UNVERIFIED")
        else:
            holds.append("R4H_CANDIDATE_VENV_PIN_UNVERIFIED")
    return facts, holds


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
        "installed_catalog_pin": lexists(EVIDENCE / "f5n-r4h-installed-catalog.sha256"),
        "reviewed_archive_input_template": False,
        "launch_review": False,
    }
    if not facts["installed_catalog_pin"]:
        holds.append("R4H_INSTALLED_CATALOG_PIN_MISSING")
    holds.append("R4H_INDEPENDENT_CLOSURE_NOT_PREISSUED")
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
            "Host writes remain archive-only; isolated mount binds map staged copies.",
            "FORBIDDEN includes /home/ramza, so the isolated mount namespace must hide it.",
            "Baseline catalog observation must be 189 rows; a fresh initdb cluster is HOLD.",
            "reviewed-closure and reviewed-archive-input cannot be fabricated.",
            "Merged gates stay OFF; only a staged immutable copy may flip LAB_EXECUTION_READY.",
        ],
    }, []


def observe_launcher_source():
    holds = []
    raw = Path(__file__).read_bytes()
    text = raw.decode("utf-8")
    facts = {"sha256": digest(raw), "forbidden_hits": []}
    for needle in FORBIDDEN_EXECUTE:
        if needle in text:
            facts["forbidden_hits"].append(needle)
            holds.append("R4H_LAUNCHER_FORBIDDEN_SOURCE")
    return facts, holds


def collect_preflight(repo):
    observations = {}
    holds = []
    for name, fn in (
        ("identity", observe_identity),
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
    ):
        facts, extra = fn()
        observations[name] = facts
        holds.extend(extra)
    # Unique, stable order.
    unique = []
    for code in holds:
        if code not in unique:
            unique.append(code)
    ready = not unique
    return {
        "purpose": PURPOSE,
        "mode": "preflight",
        "reviewed_main": REVIEWED_MAIN,
        "observations": observations,
        "holds": unique,
        "execution_ready": ready,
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


def ensure_archive_dirs():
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
    require(hostname() == HOST, "R4H_NOT_MINIPC_HOST")
    require(os.geteuid() == 0, "R4H_ROOT_REQUIRED")
    ensure_archive_dirs()
    staged = stage_launcher_copy()
    stamp = now_utc().strftime("%Y%m%dT%H%M%SZ")
    evidence = EVIDENCE / ("f5n-r4h-" + stamp)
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


def cleanup_owned():
    """Stop only resources recorded in OWNED. Never touch production paths."""
    errors = []
    for pid in list(OWNED["pids"]):
        try:
            os.kill(pid, 15)
        except OSError:
            errors.append("R4H_CLEANUP_PID")
    deadline = time.time() + 5
    for pid in list(OWNED["pids"]):
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.05)
        else:
            errors.append("R4H_CLEANUP_PID_REMAIN")
    for target in reversed(OWNED["mounts"]):
        result = _run(["umount", target], timeout=10)
        if result.returncode != 0:
            errors.append("R4H_CLEANUP_MOUNT")
    OWNED["pids"].clear()
    OWNED["mounts"].clear()
    return errors


def isolate_namespaces(host_namespaces):
    require(shutil.which("unshare") is not None, "R4H_TOOL_MISSING")
    # Re-exec inside new namespaces. The child continues this launcher.
    if os.environ.get("FOLIOSENTRY_R4H_ISOLATED") == "1":
        current = _namespaces()
        require(all(current[key] != host_namespaces[key] for key in NAMESPACES),
                "R4H_NAMESPACE_NOT_ISOLATED")
        return current
    raise Hold("R4H_NAMESPACE_REEXEC_REQUIRED")


def start_dedicated_pg17(pg, data, sockdir):
    postgres = Path(pg["postgres"])
    initdb = Path(pg["initdb"])
    require(postgres.is_file() and initdb.is_file(), "R4H_PG17_BINARIES_MISSING")
    require(not lexists(data), "R4H_PGDATA_EXISTS")
    data.mkdir(mode=0o700)
    OWNED["paths"].append(str(data))
    init = subprocess.run(
        [str(initdb), "-D", str(data), "--auth=trust", "--username=folio",
         "--encoding=UTF8", "--no-locale"],
        check=False, capture_output=True, text=True, timeout=60,
    )
    require(init.returncode == 0, "R4H_INITDB_FAILED")
    sockdir.mkdir(mode=0o700, exist_ok=True)
    proc = subprocess.Popen(
        [str(postgres), "-D", str(data), "-k", str(sockdir), "-p", "55432",
         "-c", "listen_addresses=", "-c", "unix_socket_permissions=0700"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    OWNED["pids"].append(proc.pid)
    deadline = time.time() + 15
    socket_path = sockdir / ".s.PGSQL.55432"
    while time.time() < deadline:
        if socket_path.exists():
            info = socket_path.lstat()
            require(stat.S_ISSOCK(info.st_mode), "R4H_PG_SOCKET")
            return proc.pid
        if proc.poll() is not None:
            raise Hold("R4H_PG_START_FAILED")
        time.sleep(0.1)
    raise Hold("R4H_PG_START_TIMEOUT")


def observe_lab_catalog(pg, sockdir):
    psql = Path(pg["psql"])
    sql = "SELECT count(*) FROM (SELECT 1) s;"
    # Catalog contract is the merged CATALOG_SQL 189-row baseline. This
    # launcher records only the independently counted observation; it never
    # invents a digest or imports production schema.
    sql_text = CATALOG_SQL
    require("md08_restricted" in sql_text and "folio_md08_writer" in sql_text,
            "R4H_CATALOG_SQL_CONTRACT")
    completed = subprocess.run(
        [str(psql), "-h", str(sockdir), "-p", "55432", "-U", "folio", "-d", "folio",
         "-Atc", "SELECT count(*) FROM (" + sql_text + ") s"],
        check=False, capture_output=True, text=True, timeout=10,
        env={**os.environ, "PGPASSFILE": "/dev/null"},
    )
    require(completed.returncode == 0, "R4H_CATALOG_UNREADABLE")
    text = (completed.stdout or "").strip()
    require(text.isdigit(), "R4H_CATALOG_UNREADABLE")
    rows = int(text)
    return {"observed_rows": rows, "required_baseline_rows": 189,
            "production_admission": "HOLD"}


def execute(repo, preflight, prepared):
    """Real MiniPC path. Any missing observation or merged conflict stops.

    This function does not invent catalog/launch/peer/timer/MD06 originals.
    Independent archive/closure pins are required between scenarios.
    """
    require(hostname() == HOST, "R4H_NOT_MINIPC_HOST")
    require(os.geteuid() == 0, "R4H_ROOT_REQUIRED")
    if preflight["holds"]:
        return execute_blocked(preflight, preflight["holds"][0])
    host_ns = preflight["observations"]["host_namespaces"]
    evidence = Path(prepared["evidence"])
    attempted = []
    try:
        isolate_namespaces(host_ns)
        _cap_zero()
        pg = preflight["observations"]["pg17"]
        stage = TOOLS / "r4h-runtime"
        data = stage / "data"
        sockdir = stage / "pg"
        start_dedicated_pg17(pg, data, sockdir)
        catalog = observe_lab_catalog(pg, sockdir)
        write_once(evidence / "catalog-observation.json", encode(catalog) + b"\n")
        if catalog["observed_rows"] != 189:
            raise Hold("R4H_CATALOG_BASELINE_ROWS")
        # Even with 189 observed rows, installed catalog / launch / peer /
        # closure originals must already exist as independent pins. This
        # launcher does not mint them.
        raise Hold("R4H_INDEPENDENT_PROVISION_INCOMPLETE")
    except Hold as exc:
        cleanup_errors = cleanup_owned()
        code = exc.args[0] if exc.args and type(exc.args[0]) is str else "R4H_HOLD"
        result = execute_blocked(preflight, code)
        result["scenarios_attempted"] = attempted
        result["cleanup_errors"] = cleanup_errors
        return result
    finally:
        cleanup_owned()


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="md08f5n_r4h_minipc_launcher")
    parser.add_argument("--confirm", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--preflight-only", action="store_true")
    return parser.parse_args(argv)


def default_repo():
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "backend/app/md08_f5n_r4g_validation.py").is_file():
            return parent
    return Path("/home/ramza/folio-sentry")


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    repo = Path(args.repo) if args.repo else default_repo()
    preflight = collect_preflight(repo)
    if args.preflight_only or args.confirm != CONFIRM:
        print(json.dumps(preflight, sort_keys=True, indent=2))
        return 0 if not preflight["holds"] else 2
    if hostname() != HOST:
        result = execute_blocked(preflight, "R4H_NOT_MINIPC_HOST")
        print(json.dumps(result, sort_keys=True, indent=2))
        return 2
    if preflight["holds"]:
        prepared = prepare(repo, preflight) if os.geteuid() == 0 else None
        result = execute_blocked(preflight, preflight["holds"][0])
        if prepared is not None:
            result["prepare"] = prepared
        print(json.dumps(result, sort_keys=True, indent=2))
        return 2
    if os.environ.get("FOLIOSENTRY_R4H_ISOLATED") != "1":
        host_ns = preflight["observations"]["host_namespaces"]
        env = dict(os.environ)
        env["FOLIOSENTRY_R4H_ISOLATED"] = "1"
        env["FOLIOSENTRY_R4H_HOST_NS"] = json.dumps(host_ns, sort_keys=True)
        os.execvpe("unshare",
                   ["unshare", "--mount", "--net", "--pid", "--user", "--fork",
                    "--propagation", "private", sys.executable, "-I", "-B",
                    str(Path(__file__).resolve()), *(argv if argv is not None else sys.argv[1:])],
                   env)
    prepared = prepare(repo, preflight)
    result = execute(repo, preflight, prepared)
    result["prepare"] = prepared
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result.get("status") != "HOLD" else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Hold as exc:
        code = exc.args[0] if exc.args and type(exc.args[0]) is str else "R4H_HOLD"
        print(json.dumps(hold_record(code), sort_keys=True, indent=2))
        raise SystemExit(2)
