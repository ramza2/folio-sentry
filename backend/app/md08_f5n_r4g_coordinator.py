"""R12 independent parent orchestration for the fixed isolated validation entry.

No approval issuance, production path, self-witness, retry, or gate enablement.
External UID1000 owner, separately networked peers, launch-review and MD06
sources must already exist. Missing trust is an explicit HOLD.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import socket
import stat
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_lab as lab
from . import md08_f5n_r4g_handoff as handoff, md08_f5n_r4g_refresh as refresh
from . import md08_f5n_r4g_owner as owner, md08_f5n_r4g_owner_wire as wire
from . import md08_f5n_r4g_supervisor as sup, md08_f5n_r4g_lab_peer as peers
from . import md08_f5n_r4g_reap as reap, md08_f5n_r4g_sql as sql
from . import md08_f5n_r4g_checker as check, md08_f5n_measured as measured
from . import md08_f5n_prearm as prearm, md08_f5n_transition as n
from .md08_f5d_evidence import encode
from .md08_f5d_transition import Hold, require
from .md08_f5n_authority import process_identity, validate_process_identity

RUNNER_CHANNEL = ContextVar("r4g_r12_runner_channel", default=None)
ACQUIRE_CHANNEL = ContextVar("r4g_r12_acquire_channel", default=None)
PARENT_SUPERVISION = ContextVar("r4g_r12_parent_supervision", default=None)
CHECKER_PHASE = ContextVar("r4g_r12_checker_phase", default=None)
CHECKER_SOCKET = Path("/run/f5n-r4g-validation/ipc/checker.sock")
PARENT_SELF_ACQUIRE = ("peer", "session_observer", "final_observer", "final_confirm")
CHECKER_IPC_ACQUIRE = ("checker_work", "checker_catalog")
NESTED_IPC_ACQUIRE = ("residual_observer", "residual_confirm")
DEFERRED_OBSERVE_ACQUIRE = ("monitor", "witness", "checker_observer", "checker_admin")
DYNAMIC_SLOT_ROLES = ("acl", "peer", "checker_work", "checker_catalog",
                      "residual_observer", "residual_confirm")
SIX_SOURCES = ("md06-schedule.json", "md06-last-KR.json", "md06-last-US.json",
               "md06-ro-generation.json", "md06-host-observation.json", "md06-ops-link.json")


def runner_channel():
    channel = RUNNER_CHANNEL.get()
    require(channel is not None, "R4G_R12_RUNNER_CHANNEL")
    return channel


def _exists(path):
    return os.path.lexists(path)


def _parent_may_reserve():
    from .md08_f5n_r4g_machine import SESSION_FINAL
    return _session_authority_process() or (
        PARENT_SUPERVISION.get() is None and SESSION_FINAL.get() is not None)


def _acquire_channel():
    from .md08_f5n_r4g_sql import CHECKER_PARENT, NESTED_IPC
    if CHECKER_PARENT.get() is not None:
        return CHECKER_PARENT.get()
    # ACL children inherit the runner nested socket, which launch() closes.
    # Their own acquire channel is the live parent socketpair.
    if ACQUIRE_CHANNEL.get() is not None:
        return ACQUIRE_CHANNEL.get()
    return NESTED_IPC.get()


def _request_parent_reservation(role, end, wall_end):
    channel = _acquire_channel()
    require(channel is not None, "R4G_R12_SESSION_UNKNOWN")
    left = lambda: check._remaining(end, wall_end)
    d._send(channel, {"session_reserve": role, "role": role, "pid": os.getpid()}, left)
    ack = d._recv(channel, left)
    require(type(ack) is dict and ack.get("session_reserve_ack") == role
            and ack.get("pid") == os.getpid() and type(ack.get("intent")) is str,
            "R4G_R12_SESSION_UNKNOWN")
    return ack["intent"]


PARENT_SELF_RESERVE = PARENT_SELF_ACQUIRE + (
    "parent_admin", "admin", "acl", "backend", "md06", "backup", "relay", "comparison")
FORWARDED_OWNER_ROLES = ("monitor", "backend", "md06", "backup", "relay", "comparison", "acl")


def registry_required(manifest):
    from .md08_f5n_r4g_machine import registry_active
    return registry_active(manifest["run"])


def _connect_intent(manifest, role, end, wall_end):
    from .md08_f5n_r4g_machine import (SESSION_ACQUIRED, claim_connect_intent,
                                       registry_active, reserve_connect_intent)
    if SESSION_ACQUIRED.get() is None and not registry_active(manifest["run"]):
        # Historical fixtures that never opened the parent registry still write
        # a local intent. Live parent_run always opens the registry first.
        ledger = v.ROOT / ("observer-ledgers-" + manifest["run"])
        require(ledger.is_dir(), "R4G_R12_SESSION_UNKNOWN")
        seq = 0
        while True:
            path = ledger / ("connect-intent-" + role + "-" + str(seq) + ".json")
            if not os.path.lexists(path):
                break
            seq += 1
            require(seq < 64, "R4G_R12_SESSION_UNKNOWN")
        ops.once(path, encode({"run": manifest["run"], "role": role, "owner": os.getpid(),
                               "seq": seq, "production_admission": "HOLD"}))
        return path
    if _parent_may_reserve() and role in PARENT_SELF_RESERVE:
        return reserve_connect_intent(manifest, role, os.getpid())
    if registry_active(manifest["run"]) and SESSION_ACQUIRED.get() is None:
        _request_parent_reservation(role, end, wall_end)
        return claim_connect_intent(manifest, role, os.getpid())
    _request_parent_reservation(role, end, wall_end)
    return claim_connect_intent(manifest, role, os.getpid())


def reserve_before_connect(manifest, role, end, wall_end):
    """Parent approval before any registry-active DB connect. Legacy stays local."""
    from .md08_f5n_r4g_machine import registry_active
    if not registry_active(manifest["run"]):
        return None
    return _connect_intent(manifest, role, end, wall_end)


def _session_authority_process():
    state = PARENT_SUPERVISION.get()
    return state is not None and state.get("parent_pid") == os.getpid()


def _confirm_parent_acquisition(manifest, review, record, intent, *, source, expected_ns=None):
    from .md08_f5n_r4g_machine import (bind_kernel_backend, observe_backend_session,
                                       record_parent_acquisition)
    state = PARENT_SUPERVISION.get()
    observer = None if state is None else state.get("session_admin")
    if observer is not None and review is not None:
        observed = observe_backend_session(
            observer, manifest, review, record["pid"], raw_parent_guard,
            role=record["role"], owner_process=record["owner_process"])
        require(observed["backend_start"] == record["backend_start"]
                and observed["cluster"] == record["cluster"]
                and observed["generation"] == record["generation"],
                "R4G_R12_SESSION_IDENTITY")
        record = observed
    binding = bind_kernel_backend(record, expected_ns=expected_ns)
    record_parent_acquisition(manifest, record, binding, intent=intent.name, source=source)
    return record


def acquire_owned_ro(manifest, review, end, wall_end, role, *, expected_ns=None, phase=None):
    """Intent, RO connect, PG identity, same-namespace /proc bind, pidfd.

    The acquiring process may bind a local pidfd, but the parent must also
    confirm the same backend through IPC ACK or an independent observation.
    """
    from .md08_f5n_r4g_machine import (DYNAMIC_ACQUIRE_ROLES, bind_kernel_backend,
                                       SESSION_FINAL)
    from .md08_f5n_r4g_sql import (CHECKER_PARENT, NESTED_IPC, report_checker_session,
                                   report_nested_session)
    require(role in DYNAMIC_ACQUIRE_ROLES, "R4G_R12_SESSION_UNKNOWN")
    intent = _connect_intent(manifest, role, end, wall_end)
    raw, seen = _connect_ro(manifest, end, wall_end)
    try:
        row = raw.execute(check.PEER_SQL, (seen["pid"],)).fetchone()
        require(type(row) is tuple and len(row) == 4 and type(row[0]) in (int, float),
                "R4G_R12_SESSION_UNKNOWN")
        require(seen["cluster"] == manifest["cluster"], "R4G_R12_SESSION_IDENTITY")
        if review is not None:
            require(seen["generation"] == review["sql_generation"], "R4G_R12_SESSION_IDENTITY")
        record = {"role": role, "pid": seen["pid"], "backend_start": float(row[0]),
                  "cluster": seen["cluster"], "generation": seen["generation"],
                  "owner_process": os.getpid()}
        bind_kernel_backend(record, expected_ns=expected_ns)
        if _session_authority_process() or (
                PARENT_SUPERVISION.get() is None and role in PARENT_SELF_ACQUIRE
                and SESSION_FINAL.get() is not None):
            _confirm_parent_acquisition(manifest, review, record, intent,
                                        source="parent", expected_ns=expected_ns)
        elif role in CHECKER_IPC_ACQUIRE:
            require(CHECKER_PARENT.get() is not None, "R4G_R12_SESSION_UNKNOWN")
            report_checker_session(role, seen["pid"],
                                   phase=phase or CHECKER_PHASE.get() or "forward")
        elif role in NESTED_IPC_ACQUIRE:
            require(NESTED_IPC.get() is not None, "R4G_R12_SESSION_UNKNOWN")
            report_nested_session(role, seen["pid"], phase=phase or "close")
        elif role in DEFERRED_OBSERVE_ACQUIRE:
            pass
        else:
            require(False, "R4G_R12_SESSION_UNKNOWN")
    except Exception:
        try:
            raw.close()
        except Exception:
            require(False, "R4G_R12_SESSION_CLOSE")
        raise
    return raw, seen


def close_owned_ro(conn, pid, guard):
    from .md08_f5n_r4g_machine import SESSION_KERNEL, wait_kernel_backend
    from .md08_f5n_r4g_sql import report_checker_close, report_nested_close
    require(conn is not None, "R4G_R12_SESSION_UNKNOWN")
    kernel = SESSION_KERNEL.get() or {}
    binding = kernel.get(pid) or {}
    role = binding.get("role")
    try:
        conn.close()
    except Exception:
        require(False, "R4G_R12_SESSION_CLOSE")
    receipt = wait_kernel_backend(pid, guard)
    if role in CHECKER_IPC_ACQUIRE and not _session_authority_process():
        report_checker_close(role, pid)
    elif role in NESTED_IPC_ACQUIRE and not _session_authority_process():
        report_nested_close(role, pid)
    return receipt


def confirm_deferred_acquisition(manifest, review, admin, role, pid, owner, guard,
                                 *, expected_ns=None):
    """Parent independently observes a child acquisition that could not ACK yet."""
    from .md08_f5n_r4g_machine import (bind_kernel_backend, load_connect_intents,
                                       observe_backend_session, record_parent_acquisition,
                                       SESSION_ACQUIRED)
    require(role in DEFERRED_OBSERVE_ACQUIRE, "R4G_R12_SESSION_UNKNOWN")
    intents = [(name, item) for name, item in load_connect_intents(manifest["run"])
               if item["role"] == role]
    require(len(intents) == 1, "R4G_R12_SESSION_UNKNOWN")
    name, intent = intents[0]
    record = observe_backend_session(admin, manifest, review, pid, guard, role=role,
                                     owner_process=owner)
    require(intent["owner"] == record["owner_process"], "R4G_R12_SESSION_UNKNOWN")
    binding = bind_kernel_backend(record, expected_ns=expected_ns)
    store = SESSION_ACQUIRED.get()
    if store is None or pid not in store["items"]:
        record_parent_acquisition(manifest, record, binding, intent=name, source="observe")
    return record


def parent_final_sessions(manifest, review, run_dir, wall_end, mono_end):
    """Independent parent confirmation after every owned role has exited.

    Owned backends are proven exited by the pidfds bound at acquire. The first
    observer confirms PG absence; a second observer confirms the first. The
    last observer's own exit is proven by its pidfd, never by reconnect.
    """
    from .md08_f5n_r4g_machine import (expected_session_pids, observe_owned_sessions,
                                       wait_kernel_backend, SESSION_KERNEL)
    require(run_dir == v.ROOT / ("run-" + manifest["run"]), "R4G_R12_RUN")
    pids = expected_session_pids(manifest)
    guard = lambda: check._remaining(mono_end, wall_end)
    kernel = SESSION_KERNEL.get() or {}
    for pid in pids:
        binding = kernel.get(pid)
        require(binding is not None and binding.get("owner") == os.getpid(),
                "R4G_R12_PIDFD")
        if binding.get("closed") is not True:
            wait_kernel_backend(pid, guard)
    observer = None
    confirm = None
    observer_pid = confirm_pid = None
    try:
        observer, seen = acquire_owned_ro(manifest, review, mono_end, wall_end, "final_observer")
        observer_pid = seen["pid"]
        absent, _, _catalog = observe_owned_sessions(
            observer, manifest, review, pids, guard, final=True)
        require(absent is True, "R4G_R12_SESSION_UNREAPED")
        close_owned_ro(observer, observer_pid, guard)
        observer = None
        confirm, seen2 = acquire_owned_ro(manifest, review, mono_end, wall_end, "final_confirm")
        confirm_pid = seen2["pid"]
        require(confirm_pid != observer_pid, "R4G_R12_SESSION_SELF")
        gone, _, _ = observe_owned_sessions(
            confirm, manifest, review, [observer_pid], guard, final=True)
        require(gone is True, "R4G_R12_SESSION_UNREAPED")
        close_owned_ro(confirm, confirm_pid, guard)
        confirm = None
        from .md08_f5n_r4g_machine import require_complete_session_set
        require_complete_session_set(manifest)
    finally:
        for conn, pid in ((observer, observer_pid), (confirm, confirm_pid)):
            if conn is not None:
                try:
                    if type(pid) is int:
                        close_owned_ro(conn, pid, guard)
                    else:
                        conn.close()
                except Exception:
                    require(False, "R4G_R12_SESSION_UNREAPED")


def require_external_provision(manifest):
    """Fail closed before any role launch when independent trust is absent."""
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and not v.tx.TRANSITION_ENABLED, "R4G_R12_GATE_OFF")
    run = manifest["run"]
    require(ops.hex64(run), "R4G_R12_RUN")
    launch = v.ROOT / ("launch-review-" + run + ".json")
    require(_exists(launch) and _exists(launch.with_suffix(".sha256")),
            "R4G_R12_LAUNCH_AUTHORITY_MISSING")
    require(_exists(owner.REVIEW) and _exists(owner.REVIEW.with_suffix(".sha256")),
            "R4G_R12_OWNER_NOT_PROVISIONED")
    require(_exists(owner.JOURNALS) and owner.JOURNALS.is_dir(),
            "R4G_R12_OWNER_NOT_PROVISIONED")
    process = owner.ROOT / ("owner-process-" + run + ".json")
    require(_exists(process) and _exists(process.with_suffix(".sha256")),
            "R4G_R12_OWNER_NOT_PROVISIONED")
    require(_exists(wire.SOCKET), "R4G_R12_OWNER_NOT_PROVISIONED")
    peer = v.ROOT / ("peer-template-" + run + ".json")
    review = v.ROOT / ("peer-review-" + run + ".json")
    require(_exists(peer) or _exists(review) or
            _exists(v.ROOT / ("peer-review-" + run + "-forward.json")),
            "R4G_R12_PEER_NOT_PROVISIONED")
    require(_exists(v.ROOT / ("initial-state-" + run + ".json"))
            and _exists(v.ROOT / ("timer-facts-" + run + ".json"))
            and _exists(v.ROOT / ("catalog-evidence-" + run + ".json")),
            "R4G_R12_REFRESH_INPUT_MISSING")
    require(_exists(v.ROOT / ("observer-" + run)) and _exists(v.ROOT / ("observer-ledgers-" + run)),
            "R4G_R12_OBSERVER_MISSING")
    require(_exists(sup.SOCKET_ROOT) and _exists(refresh.SOURCE)
            and _exists(refresh.PROJECTION) and _exists(refresh.SHARED) and _exists(refresh.LOCKS),
            "R4G_R12_RUNTIME_LAYOUT_MISSING")
    from . import md08_f5n_md06 as md06
    for name, path in md06._paths(refresh.PROJECTION, refresh.SHARED).items():
        require(_exists(path), "R4G_R12_MD06_SOURCE_MISSING")
    for name in ("md06-schedule.json", "md06-last-KR.json", "md06-last-US.json"):
        require(_exists(refresh.SOURCE / name), "R4G_R12_MD06_SOURCE_MISSING")
    from .md08_f5n_r4g_machine import lab_lock_paths
    run_lock, *independent = lab_lock_paths(v.ROOT / ("run-" + run))
    for path in independent:
        require(_exists(path), "R4G_R12_LOCK_MISSING")
    require(_exists(run_lock), "R4G_R12_LOCK_MISSING")
    identity = v.RUN_LOCK.get()
    require(identity is not None, "R4G_R12_LOCK_IDENTITY")
    v.verify_run_lock(v.ROOT / ("run-" + run), identity)
    return True


def independent_source_digests(guard):
    """Parent re-reads the six staged originals; runner bytes are not accepted."""
    from . import md08_f5n_md06 as md06
    from .md08_md06_ro_projection import MAX_FILE_BYTES
    from .md08_c4b_oneshot import MAX_OBS_BYTES
    from .md08_md06_observation_writer import HOST_OBSERVATION_FILENAME
    result = {}
    for name, path in md06._paths(refresh.PROJECTION, refresh.SHARED).items():
        guard()
        raw, _ = md06._read(path, MAX_OBS_BYTES if name == HOST_OBSERVATION_FILENAME else MAX_FILE_BYTES)
        result[name] = ops.digest(raw)
    require(set(result) == set(SIX_SOURCES), "R4G_R12_MD06_SOURCE_SET")
    return result


def socket_sig(path, owner_pid):
    info = path.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and type(owner_pid) is int
            and owner_pid > 0, "R4G_R12_SOCKET_IDENTITY")
    return (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode), owner_pid)


def bound_inode(path, owner_pid):
    info = path.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid()
            and type(owner_pid) is int and owner_pid > 0, "R4G_R12_SOCKET_IDENTITY")
    return (info.st_dev, info.st_ino, info.st_uid, owner_pid)


def release_owned_unix(path, owned, owner_pid):
    """Unlink only the socket this parent acquired. Unknown or replaced files stay.

    An acquired identity whose path is gone or replaced is HOLD, never success.
    """
    require(type(owner_pid) is int and os.getpid() == owner_pid, "R4G_R12_SOCKET_OWNER")
    if owned is None:
        return False
    require(_exists(path), "R4G_R12_SOCKET_ABSENT")
    info = path.lstat()
    if len(tuple(owned)) == 4:
        current = (info.st_dev, info.st_ino, info.st_uid, owner_pid)
        require(stat.S_ISSOCK(info.st_mode) and current == tuple(owned), "R4G_R12_SOCKET_REPLACED")
    else:
        current = (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode), owner_pid)
        require(stat.S_ISSOCK(info.st_mode) and current == tuple(owned), "R4G_R12_SOCKET_REPLACED")
    path.unlink()
    return True


def _unwind_bound(path, owned, listener, owner_pid):
    if listener is not None:
        try:
            listener.close()
        except Exception:
            pass
    if owned is not None and _exists(path):
        info = path.lstat()
        if (info.st_dev, info.st_ino, info.st_uid) == owned[:3] and os.getpid() == owner_pid:
            path.unlink()


def _bind_unix_at(path, *, production_root=True):
    owner_pid = os.getpid()
    listener = None
    owned = None
    try:
        if production_root:
            require(path.parent == sup.SOCKET_ROOT and path.parent.resolve(strict=True) == path.parent,
                    "R4G_R12_SOCKET_ROOT")
            info = path.parent.lstat()
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
                    "R4G_R12_SOCKET_ROOT")
        else:
            require(path.parent.resolve(strict=True) == path.parent
                    and not str(path).startswith("/run/"), "R4G_R12_SOCKET_ROOT")
            info = path.parent.lstat()
            require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700,
                    "R4G_R12_SOCKET_ROOT")
        require(not _exists(path), "R4G_R12_SOCKET_REPLAY")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        owned = bound_inode(path, owner_pid)
        os.chmod(path, 0o600)
        listener.listen(4)
        owned = socket_sig(path, owner_pid)
        return listener, owned
    except BaseException:
        _unwind_bound(path, owned, listener, owner_pid)
        raise


def _bind_unix(path):
    listener, owned = _bind_unix_at(path, production_root=True)
    return listener, owned


def raw_parent_guard():
    """Deadline/ownership remaining without pumping IPC. Nested recv uses this."""
    state = PARENT_SUPERVISION.get()
    if state is None:
        return 1.0
    manager = state.get("manager")
    if manager is not None:
        return manager.guard()
    guard = state.get("raw")
    require(callable(guard), "R4G_R12_PARENT_GUARD")
    return guard()


def service_parent_ipc():
    state = PARENT_SUPERVISION.get()
    if state is None:
        return
    if state.get("pumping"):
        return
    state["pumping"] = True
    try:
        drain_nested_ipc(state["child"], raw_parent_guard)
        drain_checker_ipc(state)
        drain_runner_ipc(state)
    finally:
        state["pumping"] = False


def parent_guard():
    service_parent_ipc()
    return raw_parent_guard()


def _tighten_parent(wall, mono):
    state = PARENT_SUPERVISION.get()
    if state is None:
        return
    manager = state.get("manager")
    if manager is not None:
        manager.tighten(wall, mono)
    scope = state.get("scope")
    if scope is not None:
        scope.wall_end = wall
        scope.end = mono


def _bounded_nested_recv(ipc, guard):
    """Assemble one nested frame with the raw guard. Partial I/O stays bounded."""
    def exact(size):
        data = bytearray()
        while len(data) < size:
            left = guard()
            require(left > 0, "R4G_R12_NESTED_IPC")
            ipc.settimeout(min(0.05, left))
            try:
                part = ipc.recv(size - len(data))
            except socket.timeout:
                continue
            require(bool(part), "DB_R2_SESSION_EOF")
            data.extend(part)
        return bytes(data)
    import struct
    try:
        size, = struct.unpack("!I", exact(4))
        require(0 < size <= d.FRAME_CAP, "DB_R2_FRAME_SIZE")
        value = json.loads(exact(size))
        guard()
        return value
    finally:
        ipc.settimeout(None)


def _require_connect_intent(manifest, role, phase, backend_pid=None):
    require(phase in ("forward", "inverse"), "R4G_R12_SESSION_UNKNOWN")
    run_dir = v.ROOT / ("run-" + manifest["run"])
    if role == "acl":
        intent = run_dir / ("sql-" + phase + ".intent.json")
        require(os.path.lexists(intent), "R4G_R12_SESSION_UNKNOWN")
        return
    ledger = v.ROOT / ("observer-ledgers-" + manifest["run"])
    require(ledger.is_dir(), "R4G_R12_SESSION_UNKNOWN")
    require(role == "peer" and type(backend_pid) is int and backend_pid > 0,
            "R4G_R12_SESSION_UNKNOWN")
    found = False
    prefix = "r4g-" + manifest["run"] + "-sessions-"
    for folder in sorted(ledger.glob(prefix + "*")):
        if not folder.is_dir() or folder.is_symlink():
            continue
        for path in sorted(folder.glob("*-pid.json")):
            require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
            raw = ops.read(path, limit=65536)
            value = json.loads(raw)
            if (encode(value) == raw and type(value) is dict
                    and value.get("run") == manifest["run"]
                    and value.get("cluster") == manifest["cluster"]
                    and value.get("production_admission") == "HOLD"
                    and type(value.get("value")) is dict
                    and value["value"].get("pid") == backend_pid):
                found = True
    require(found, "R4G_R12_SESSION_UNKNOWN")


def _ack_nested(ipc, payload):
    d._send(ipc, payload, raw_parent_guard)


def _match_acquire_intent(manifest, role, owner):
    from .md08_f5n_r4g_machine import SESSION_ACQUIRED, load_connect_intents
    store = SESSION_ACQUIRED.get()
    used = set() if store is None else {item["intent"] for item in store["items"].values()}
    hits = [(name, item) for name, item in load_connect_intents(manifest["run"])
            if item["role"] == role and item["owner"] == owner and name not in used]
    require(bool(hits), "R4G_R12_SESSION_UNKNOWN")
    hits.sort(key=lambda item: item[1]["seq"])
    return hits[0][0]


def _unused_acquire_intent(manifest, role):
    """ACL SQL child owns the reserved intent; the runner only forwards the report."""
    from .md08_f5n_r4g_machine import SESSION_ACQUIRED, load_connect_intents
    store = SESSION_ACQUIRED.get()
    used = set() if store is None else {item["intent"] for item in store["items"].values()}
    hits = [(name, item) for name, item in load_connect_intents(manifest["run"])
            if item["role"] == role and name not in used]
    require(len(hits) == 1, "R4G_R12_SESSION_UNKNOWN")
    return hits[0]


def _register_slot(msg, pid, ipc, *, expect_role):
    state = PARENT_SUPERVISION.get()
    require(msg.get("session") == expect_role and msg.get("role") == expect_role
            and type(msg.get("backend_pid")) is int and msg["backend_pid"] > 0
            and msg.get("phase") in ("forward", "inverse", "close"),
            "R4G_R12_NESTED_IPC")
    observer = None if state is None else state.get("session_admin")
    manifest = None if state is None else state.get("manifest")
    review = None if state is None else state.get("review")
    require(observer is not None and manifest is not None and review is not None,
            "R4G_R12_SESSION_UNKNOWN")
    from .md08_f5n_r4g_machine import (observe_backend_session, append_owned_slot,
                                       bind_kernel_backend, record_parent_acquisition)
    runner = None if state is None else state.get("runner_channel")
    if expect_role == "admin" or (expect_role == "acl" and ipc is runner):
        require(msg.get("phase") in ("forward", "inverse", "close"), "R4G_R12_NESTED_IPC")
        owner = msg["pid"]
        record = observe_backend_session(observer, manifest, review, msg["backend_pid"],
                                         raw_parent_guard, role=expect_role, owner_process=owner)
        binding = bind_kernel_backend(record)
        from .md08_f5n_r4g_machine import registry_active, SESSION_ACQUIRED
        if registry_active(manifest["run"]):
            intent = _match_acquire_intent(manifest, expect_role, owner)
            store = SESSION_ACQUIRED.get()
            if store is None or msg["backend_pid"] not in store["items"]:
                record_parent_acquisition(manifest, record, binding, intent=intent, source="ipc")
    elif expect_role in ("acl", "peer"):
        require(msg.get("phase") in ("forward", "inverse"), "R4G_R12_NESTED_IPC")
        _require_connect_intent(manifest, expect_role, msg["phase"], msg["backend_pid"])
        owner = msg["pid"] if expect_role == "acl" else pid
        intent = None
        if expect_role == "acl":
            from .md08_f5n_r4g_machine import registry_active
            if registry_active(manifest["run"]):
                intent, reserved = _unused_acquire_intent(manifest, "acl")
                owner = reserved["owner"]
                require(owner == msg["pid"] or owner == pid
                        or proc_backend_facts_parent(owner) == pid,
                        "R4G_R12_SESSION_UNKNOWN")
        record = observe_backend_session(observer, manifest, review, msg["backend_pid"],
                                         raw_parent_guard, role=expect_role, owner_process=owner)
        append_owned_slot(manifest, record)
        from .md08_f5n_r4g_machine import registry_active, SESSION_ACQUIRED
        intent_role = None
        if registry_active(manifest["run"]):
            intent_role = "acl" if expect_role == "acl" else msg.get("acquire_role")
            require(expect_role == "acl" or intent_role in (
                "backend", "md06", "backup", "relay", "comparison"),
                    "R4G_R12_SESSION_UNKNOWN")
        # Slot inventory stays role=peer. Closure receipts must carry the
        # concrete reserved role so the final session set can match acquisition.
        bound = record if intent_role in (None, record["role"]) else {**record, "role": intent_role}
        binding = bind_kernel_backend(bound)
        if registry_active(manifest["run"]):
            if intent is None:
                intent = _match_acquire_intent(manifest, intent_role, owner)
            store = SESSION_ACQUIRED.get()
            if store is None or msg["backend_pid"] not in store["items"]:
                acquired = record if intent_role == record["role"] else {**record, "role": intent_role}
                record_parent_acquisition(manifest, acquired, binding, intent=intent, source="ipc")
    else:
        require(expect_role in CHECKER_IPC_ACQUIRE + NESTED_IPC_ACQUIRE,
                "R4G_R12_NESTED_IPC")
        intent = _match_acquire_intent(manifest, expect_role, pid)
        record = observe_backend_session(observer, manifest, review, msg["backend_pid"],
                                         raw_parent_guard, role=expect_role, owner_process=pid)
        binding = bind_kernel_backend(record)
        record_parent_acquisition(manifest, record, binding, intent=intent, source="ipc")
    _ack_nested(ipc, {"session_ack": msg["backend_pid"], "role": expect_role, "pid": pid})


def _close_slot(msg, pid, ipc, *, expect_role):
    state = PARENT_SUPERVISION.get()
    require(msg.get("session_close") == expect_role and msg.get("role") == expect_role
            and type(msg.get("backend_pid")) is int and msg["backend_pid"] > 0,
            "R4G_R12_NESTED_IPC")
    observer = None if state is None else state.get("session_admin")
    manifest = None if state is None else state.get("manifest")
    review = None if state is None else state.get("review")
    require(observer is not None and manifest is not None and review is not None,
            "R4G_R12_SESSION_UNKNOWN")
    from .md08_f5n_r4g_machine import observe_backend_absent, wait_kernel_backend
    observe_backend_absent(observer, manifest, review, msg["backend_pid"], raw_parent_guard)
    wait_kernel_backend(msg["backend_pid"], raw_parent_guard)
    _ack_nested(ipc, {"session_close_ack": msg["backend_pid"], "role": expect_role, "pid": pid})


def proc_backend_facts_parent(pid):
    from .md08_f5n_r4g_machine import proc_backend_facts
    return proc_backend_facts(pid)["parent"]


def _socket_peercred_pid(sock):
    import struct
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, _uid, _gid = struct.unpack("3i", creds)
    require(type(pid) is int and pid > 0, "R4G_R12_SESSION_UNKNOWN")
    return pid


def _owned_channel_child(sock):
    """Socketpair SO_PEERCRED can report the pre-fork creator. Bind the live child."""
    state = PARENT_SUPERVISION.get()
    require(state is not None, "R4G_R12_SESSION_UNKNOWN")
    owned = None
    checker_channel = state.get("checker_channel")
    checker = state.get("checker")
    if checker_channel is not None and sock is checker_channel and checker is not None:
        owned = checker.pid
    runner_channel = state.get("runner_channel")
    child = state.get("child")
    if owned is None and runner_channel is not None and sock is runner_channel and child is not None:
        owned = child.pid
    manager = state.get("manager")
    if owned is None and manager is not None:
        for role, channel in getattr(manager, "_channels", {}).items():
            if channel is sock:
                owned = manager.children[role].pid
                break
        if owned is None and child is not None and getattr(child, "ipc", None) is sock:
            owned = child.pid
    require(type(owned) is int and owned > 0, "R4G_R12_SESSION_UNKNOWN")
    identity = process_identity(owned)
    require(identity["pid"] == owned, "R4G_R12_SESSION_UNKNOWN")
    peercred = _socket_peercred_pid(sock)
    require(peercred in (owned, os.getpid(), state.get("parent_pid")),
            "R4G_R12_SESSION_UNKNOWN")
    return owned


def _confirm_reserve_owner(sock, msg, *, channel_pid=None):
    owned = channel_pid if channel_pid is not None else _owned_channel_child(sock)
    require(process_identity(owned)["pid"] == owned, "R4G_R12_SESSION_UNKNOWN")
    claimed = msg["pid"]
    if msg["role"] in FORWARDED_OWNER_ROLES:
        from .md08_f5n_r4g_machine import proc_backend_facts
        facts = proc_backend_facts(claimed)
        require(claimed == owned or facts["parent"] == owned, "R4G_R12_SESSION_UNKNOWN")
        require(process_identity(claimed)["pid"] == claimed, "R4G_R12_SESSION_UNKNOWN")
        return claimed
    require(claimed == owned, "R4G_R12_SESSION_UNKNOWN")
    return owned


def _reserve_frame(msg):
    return (type(msg) is dict and set(msg) == {"session_reserve", "role", "pid"}
            and msg.get("session_reserve") == msg.get("role")
            and msg.get("role") in machine_dynamic_roles()
            and type(msg.get("pid")) is int and msg["pid"] > 0)


def machine_dynamic_roles():
    from .md08_f5n_r4g_machine import DYNAMIC_ACQUIRE_ROLES
    return DYNAMIC_ACQUIRE_ROLES


def _handle_reserve(sock, msg, owner_pid):
    from .md08_f5n_r4g_machine import reserve_connect_intent
    state = PARENT_SUPERVISION.get()
    manifest = None if state is None else state.get("manifest")
    require(manifest is not None and _reserve_frame(msg), "R4G_R12_SESSION_UNKNOWN")
    role = msg["role"]
    owner = msg["pid"]
    if role in FORWARDED_OWNER_ROLES:
        require(owner_pid > 0, "R4G_R12_SESSION_UNKNOWN")
    else:
        require(owner == owner_pid, "R4G_R12_SESSION_UNKNOWN")
    path = reserve_connect_intent(manifest, role, owner)
    _ack_nested(sock, {"session_reserve_ack": role, "pid": owner, "intent": path.name})


def _forward_nested_ipc(ipc, pid, guard):
    from .md08_f5n_independent import _DEADLINE_UPDATE, _PHASE_UPDATE
    state = PARENT_SUPERVISION.get()
    msg = _bounded_nested_recv(ipc, guard if guard is not None else raw_parent_guard)
    require(type(msg) is dict and (msg.get("pid") == pid or (
        msg.get("role") == "acl" and type(msg.get("pid")) is int and msg["pid"] > 0)),
            "R4G_R12_NESTED_IPC")
    if state is not None:
        require(state.get("closed") is not True, "R4G_R12_NESTED_LATE")
        # Sequential admin re-acquire repeats the same reserve payload.
        # Intent sequencing, not frame identity, rejects reserve replay.
        if not _reserve_frame(msg):
            seen = state.setdefault("frames", [])
            marker = encode(msg)
            require(marker not in seen, "R4G_R12_NESTED_DUPLICATE")
            seen.append(marker)
    if set(msg) == {"phase", "pid"}:
        update = _PHASE_UPDATE.get()
        require(update is not None, "R4G_PHASE_CHANNEL")
        data = msg["phase"]
        require(type(data) is list and len(data) == 3, "R4G_PHASE_CHANNEL")
        update(data[0], data[1], data[2])
        _tighten_parent(data[1], data[2])
        return
    if set(msg) == {"deadline", "pid"}:
        update = _DEADLINE_UPDATE.get()
        require(update is not None, "R4G_DEADLINE_CHANNEL")
        data = msg["deadline"]
        require(type(data) is list and len(data) == 2, "R4G_DEADLINE_CHANNEL")
        update(data[0], data[1])
        _tighten_parent(data[0], data[1])
        return
    if set(msg) == {"session", "role", "backend_pid", "pid", "phase"}:
        role = msg.get("role")
        require(role in ("acl",) + NESTED_IPC_ACQUIRE, "R4G_R12_NESTED_IPC")
        _register_slot(msg, pid, ipc, expect_role=role)
        return
    if set(msg) == {"session_close", "role", "backend_pid", "pid"}:
        role = msg.get("role")
        require(role in ("acl",) + NESTED_IPC_ACQUIRE, "R4G_R12_NESTED_IPC")
        _close_slot(msg, pid, ipc, expect_role=role)
        return
    if _reserve_frame(msg):
        require(process_identity(pid)["pid"] == pid, "R4G_R12_NESTED_IPC")
        owner = _confirm_reserve_owner(ipc, msg, channel_pid=pid)
        _handle_reserve(ipc, msg, owner)
        return
    require(False, "R4G_R12_NESTED_IPC")


def _checker_nested_msg(msg):
    if _reserve_frame(msg):
        return True
    if type(msg) is not dict:
        return False
    keys = set(msg)
    return keys in ({"session", "role", "backend_pid", "pid", "phase"},
                    {"session", "role", "backend_pid", "pid", "phase", "acquire_role"},
                    {"session_close", "role", "backend_pid", "pid"})


def _pull_app_rx(sock):
    buf = _app_rx(sock)
    sock.settimeout(0)
    try:
        while True:
            try:
                part = sock.recv(65536)
            except (BlockingIOError, TimeoutError, socket.timeout):
                break
            if not part:
                require(bool(buf), "DB_R2_SESSION_EOF")
                break
            buf.extend(part)
    finally:
        sock.settimeout(None)
    return buf


def _peek_app_frame(buf):
    import struct
    if len(buf) < 4:
        return None
    size, = struct.unpack("!I", buf[:4])
    require(0 < size <= d.FRAME_CAP, "DB_R2_FRAME_SIZE")
    if len(buf) < 4 + size:
        return None
    return json.loads(bytes(buf[4:4 + size]))


def _take_app_frame(buf):
    import struct
    size, = struct.unpack("!I", buf[:4])
    raw = bytes(buf[4:4 + size])
    del buf[:4 + size]
    return json.loads(raw)


def _dispatch_checker_ipc(channel, pid, msg):
    state = PARENT_SUPERVISION.get()
    require(type(msg) is dict and msg.get("pid") == pid, "R4G_R12_NESTED_IPC")
    if state is not None:
        require(state.get("closed") is not True, "R4G_R12_NESTED_LATE")
        if not _reserve_frame(msg):
            seen = state.setdefault("frames", [])
            marker = encode(msg)
            require(marker not in seen, "R4G_R12_NESTED_DUPLICATE")
            seen.append(marker)
    if set(msg) in ({"session", "role", "backend_pid", "pid", "phase"},
                    {"session", "role", "backend_pid", "pid", "phase", "acquire_role"}):
        role = msg.get("role")
        require(role in ("peer",) + CHECKER_IPC_ACQUIRE, "R4G_R12_NESTED_IPC")
        if "acquire_role" in msg:
            require(msg.get("acquire_role") in ("peer", "backend", "md06", "backup", "relay", "comparison"),
                    "R4G_R12_NESTED_IPC")
        _register_slot(msg, pid, channel, expect_role=role)
        return
    if set(msg) == {"session_close", "role", "backend_pid", "pid"}:
        role = msg.get("role")
        require(role in ("peer",) + CHECKER_IPC_ACQUIRE, "R4G_R12_NESTED_IPC")
        _close_slot(msg, pid, channel, expect_role=role)
        return
    if _reserve_frame(msg):
        require(process_identity(pid)["pid"] == pid, "R4G_R12_NESTED_IPC")
        owner = _confirm_reserve_owner(channel, msg, channel_pid=pid)
        _handle_reserve(channel, msg, owner)
        return
    require(False, "R4G_R12_NESTED_IPC")


def _forward_checker_ipc(channel, pid):
    msg = _bounded_nested_recv(channel, raw_parent_guard)
    _dispatch_checker_ipc(channel, pid, msg)


def drain_runner_ipc(state):
    channel = None if state is None else state.get("runner_channel")
    child = None if state is None else state.get("child")
    if channel is None or child is None:
        return
    buf = _pull_app_rx(channel)
    if _rx_assembling(channel):
        return
    while True:
        msg = _peek_app_frame(buf)
        if msg is None:
            return
        if _reserve_frame(msg):
            _take_app_frame(buf)
            owner = _confirm_reserve_owner(channel, msg, channel_pid=child.pid)
            _handle_reserve(channel, msg, owner)
            continue
        if type(msg) is dict and msg.get("role") in ("admin", "acl") and (
                set(msg) == {"session", "role", "backend_pid", "pid", "phase"}
                or set(msg) == {"session_close", "role", "backend_pid", "pid"}):
            _take_app_frame(buf)
            require(msg.get("pid") == child.pid, "R4G_R12_SESSION_UNKNOWN")
            if "session" in msg:
                _register_slot(msg, child.pid, channel, expect_role=msg["role"])
            else:
                _close_slot(msg, child.pid, channel, expect_role=msg["role"])
                from .md08_f5n_r4g_machine import record_parent_closure
                record_parent_closure(msg["backend_pid"])
            continue
        return


def drain_checker_ipc(state):
    channel = None if state is None else state.get("checker_channel")
    checker = None if state is None else state.get("checker")
    if channel is None or checker is None:
        return
    try:
        buf = _pull_app_rx(channel)
    except Hold as exc:
        # Checker closes its channel after the finalize receipt. An empty EOF
        # is the normal end of that preexisting checker, not a lost session.
        if str(exc) == "DB_R2_SESSION_EOF":
            status = checker.poll()
            if status is None:
                # The checker closes its channel before waitpid observes exit.
                try:
                    status = checker.wait(min(0.2, max(0.0, raw_parent_guard())))
                except Exception:
                    status = checker.poll()
            if status == 0:
                return
        raise
    if _rx_assembling(channel):
        return
    while True:
        msg = _peek_app_frame(buf)
        if msg is None or not _checker_nested_msg(msg):
            return
        _take_app_frame(buf)
        _dispatch_checker_ipc(channel, checker.pid, msg)


def _app_rx(sock):
    state = PARENT_SUPERVISION.get()
    require(state is not None, "R4G_R12_PARENT_GUARD")
    bufs = state.setdefault("app_rx", {})
    return bufs.setdefault(sock.fileno(), bytearray())


def _rx_assembling(sock):
    state = PARENT_SUPERVISION.get()
    if state is None:
        return False
    return state.get("app_rx_assembling", {}).get(sock.fileno()) is True


def _set_rx_assembling(sock, value):
    state = PARENT_SUPERVISION.get()
    require(state is not None, "R4G_R12_PARENT_GUARD")
    state.setdefault("app_rx_assembling", {})[sock.fileno()] = value is True


def _supervised_exact(sock, size):
    buf = _app_rx(sock)
    while len(buf) < size:
        service_parent_ipc()
        if len(buf) >= size:
            break
        left = raw_parent_guard()
        require(left > 0, "R4G_R12_PARENT_DEADLINE")
        sock.settimeout(min(0.05, left))
        try:
            part = sock.recv(size - len(buf))
        except socket.timeout:
            continue
        require(bool(part), "DB_R2_SESSION_EOF")
        buf.extend(part)
    data = bytes(buf[:size])
    del buf[:size]
    return data


def _supervised_recv_frame(sock):
    import struct
    _set_rx_assembling(sock, True)
    try:
        while True:
            size, = struct.unpack("!I", _supervised_exact(sock, 4))
            require(0 < size <= d.FRAME_CAP, "DB_R2_FRAME_SIZE")
            value = json.loads(_supervised_exact(sock, size))
            raw_parent_guard()
            sock.settimeout(None)
            if _reserve_frame(value):
                owner = _confirm_reserve_owner(sock, value)
                _handle_reserve(sock, value, owner)
                continue
            state = PARENT_SUPERVISION.get()
            if (state is not None and sock is state.get("checker_channel")
                    and state.get("checker") is not None and _checker_nested_msg(value)):
                _dispatch_checker_ipc(sock, state["checker"].pid, value)
                continue
            return value
    finally:
        _set_rx_assembling(sock, False)


def _supervised_send_frame(sock, obj):
    import struct
    raw = json.dumps(obj, ensure_ascii=True, allow_nan=False,
                     separators=(",", ":")).encode("ascii")
    require(0 < len(raw) <= d.FRAME_CAP, "DB_R2_FRAME_SIZE")
    data = memoryview(struct.pack("!I", len(raw)) + raw)
    while data:
        service_parent_ipc()
        left = raw_parent_guard()
        require(left > 0, "R4G_R12_PARENT_DEADLINE")
        _, writable, _ = select.select([], [sock], [], min(0.05, left))
        if not writable:
            continue
        sock.settimeout(min(0.05, left))
        try:
            sent = sock.send(data)
        except socket.timeout:
            continue
        require(sent > 0, "DB_R2_SESSION_EOF")
        data = data[sent:]
    raw_parent_guard()
    sock.settimeout(None)


def supervised_recv(sock, remaining):
    """Parent-side recv that keeps nested phase/deadline IPC serviced."""
    state = PARENT_SUPERVISION.get()
    if state is None:
        return d._recv(sock, remaining)
    return _supervised_recv_frame(sock)


def supervised_send(sock, obj, remaining):
    state = PARENT_SUPERVISION.get()
    if state is None:
        return d._send(sock, obj, remaining)
    return _supervised_send_frame(sock, obj)


def wait_supervised(child, timeout):
    end = time.monotonic() + timeout
    while True:
        service_parent_ipc()
        raw_parent_guard()
        status = child.poll()
        if status is not None:
            return status
        if time.monotonic() >= end:
            raise TimeoutError("R4G_R12_WAIT")
        time.sleep(min(0.005, max(0.0, end - time.monotonic())))


def _ipc_has_frame(sock):
    """Readable AF_UNIX hangup is not a frame. Only a peeked payload is."""
    try:
        peeked = sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
    except (BlockingIOError, TimeoutError, socket.timeout):
        return False
    return bool(peeked)


def drain_nested_ipc(child, guard):
    ipc = getattr(child, "ipc", None)
    if ipc is None:
        return
    while True:
        ready, _, _ = select.select([ipc], [], [], 0)
        if not ready or not _ipc_has_frame(ipc):
            return
        _forward_nested_ipc(ipc, child.pid, raw_parent_guard)


def _app_rx_has_frame(sock):
    """A drain may already have pulled a complete application frame."""
    state = PARENT_SUPERVISION.get()
    if state is None:
        return False
    buf = (state.get("app_rx") or {}).get(sock.fileno())
    if not buf:
        return False
    return _peek_app_frame(buf) is not None


def recv_runner(channel, child, guard):
    ipc = getattr(child, "ipc", None)
    supervised = PARENT_SUPERVISION.get() is not None
    while True:
        if supervised:
            service_parent_ipc()
            raw_parent_guard()
            if _app_rx_has_frame(channel):
                return _supervised_recv_frame(channel)
        watch = [channel] + ([ipc] if ipc is not None else [])
        left = raw_parent_guard() if supervised else guard()
        ready, _, _ = select.select(watch, [], [], min(0.05, max(0.0, left)) if supervised else max(0.0, left))
        if supervised and not ready:
            continue
        require(bool(ready), "R4G_R12_RUNNER_IPC")
        nested = raw_parent_guard if supervised else guard
        if ipc is not None and ipc in ready and _ipc_has_frame(ipc):
            _forward_nested_ipc(ipc, child.pid, nested)
            continue
        if channel in ready:
            if supervised:
                return _supervised_recv_frame(channel)
            return d._recv(channel, nested)
        if ipc is not None and ipc in ready:
            ipc = None


def retire_runner_channel(channel, child, reply):
    """Stop pumping only a normally exited runner with its final frame consumed."""
    state = PARENT_SUPERVISION.get()
    require(state is not None and state.get("closed") is True
            and state.get("runner_channel") is channel and state.get("child") is child
            and child.poll() == 0, "R4G_R12_RUNNER_EXIT")
    require(type(reply) is dict and set(reply) == {"digest"}
            and ops.hex64(reply["digest"]), "R4G_R12_RUNNER_DIGEST")
    # A trailing or partial frame, or an inherited live peer, is not EOF.
    require(not _app_rx(channel) and not _rx_assembling(channel), "R4G_R12_RUNNER_IPC")
    try:
        tail = channel.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
    except (BlockingIOError, TimeoutError, socket.timeout):
        require(False, "R4G_R12_RUNNER_IPC")
    require(tail == b"", "R4G_R12_RUNNER_IPC")
    state["runner_channel"] = None
    return reply["digest"]


def _connect_ro(manifest, end, wall_end):
    import psycopg
    remaining = check._remaining(end, wall_end)
    require(remaining >= 2, "R4G_R12_CONNECT_WINDOW")
    raw = psycopg.connect(host=str(v.SOCKET.parent), port=55432, user="folio", dbname="folio",
                          passfile="/dev/null", connect_timeout=min(3, int(remaining)),
                          autocommit=True, options=d.startup_options(lambda: check._remaining(end, wall_end), cap=500)
                          + " -c default_transaction_read_only=on")
    seen = lab.identity(raw, manifest, lambda: check._remaining(end, wall_end))
    require(raw.execute("SHOW transaction_read_only").fetchone() == ("on",), "R4G_LAB_READONLY")
    return raw, seen


def _send_fds(channel, socks):
    import array
    fds = array.array("i", [sock.fileno() for sock in socks])
    channel.sendmsg([b"F"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)])


def _recv_fds(channel, count):
    import array
    item = array.array("i").itemsize
    _msg, anc, _flags, _addr = channel.recvmsg(1, socket.CMSG_SPACE(item * count))
    found = []
    for level, kind, data in anc:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            fds = array.array("i")
            fds.frombytes(data[:len(data) - (len(data) % item)])
            found.extend(fds.tolist())
    require(len(found) == count, "R4G_R12_FD_TRANSFER")
    return found


def _finish_ledger(ledger, monitor, review, guard):
    receipt = ledger.verify(monitor, review, guard)
    ops.once(ledger.path.with_name(ledger.path.name + ".absence.json"), encode(receipt))
    return receipt


def _peer_observation_from_inspect(admin, review, loaded, relay, comparison, begun, guard):
    """Build the peer receipt from inspect_peer rows already corroborated by PG.
    Dummy peer clients are forbidden. loaded comes from lab.loaded_metadata.
    """
    admin_pid = check._admin(admin, review, guard)
    require(type(relay) is tuple and type(comparison) is tuple and len(relay) == 8 and len(comparison) == 8,
            "R4G_R12_PEER_ROW")
    require(relay[4] == review["source"] and comparison[4] == check._comparison(review),
            "R4G_R12_PEER_ADDRESS")
    require(len({admin_pid, relay[0], comparison[0]}) == 3, "R4G_PEER_DRIFT")
    observed = time.time()
    require(begun <= observed, "R4G_R12_PEER_TIME")
    value = {"scope": "AUTHENTICATED_EXISTING_SERVICE_PEER_ONLY", "distinct_pg_seen": True,
             "observed": {"cluster": review["cluster"], "loaded": list(loaded),
                          "admin_pid": admin_pid, "relay_pid": relay[0], "comparison_pid": comparison[0],
                          "relay_sha": ops.digest(encode(review["source"])),
                          "comparison_sha": ops.digest(encode(check._comparison(review))),
                          "observed_wall": observed},
             "writer_authentication": "NOT_TESTED", "wrong_source_denial": "NOT_TESTED",
             "production_admission": "HOLD"}
    guard()
    return value


def _checker_main(channel, manifest, end, wall_end):
    """Independent phase checker. Never launched as a ParentExecution role."""
    from . import md08_f5n_ready as ready
    from .md08_f5n_r4g_sessions import Ledger
    from .md08_f5n_r4g_machine import lab_witness_state
    listener = None
    owned = None
    owner_pid = os.getpid()
    db = None
    checker_db = None
    channels = {}
    primary = None
    cleanup = []
    try:
        listener, owned = _bind_unix(CHECKER_SOCKET)
        from .md08_f5n_r4g_sql import CHECKER_PARENT
        CHECKER_PARENT.set(channel)
        ACQUIRE_CHANNEL.set(channel)
        d._send(channel, {"ready": True, "pid": os.getpid()}, lambda: check._remaining(end, wall_end))
        ready_msg = d._recv(channel, lambda: check._remaining(end, wall_end))
        require(type(ready_msg) is dict and ready_msg.get("handoff") is True
                and type(ready_msg.get("review")) is dict and type(ready_msg.get("document")) is dict
                and type(ready_msg.get("bound")) is dict and type(ready_msg.get("runner")) is dict,
                "R4G_R12_CHECKER_HANDOFF")
        review, document, bound, runner = (ready_msg["review"], ready_msg["document"],
                                           ready_msg["bound"], ready_msg["runner"])
        # One observer backend lives for the whole checker so every ledger
        # receipt shares the same monitor_pid and that backend predates work.
        db, observer_seen = acquire_owned_ro(manifest, review, end, wall_end, "checker_observer")
        checker_db, checker_seen = acquire_owned_ro(manifest, review, end, wall_end, "checker_admin")
        require(checker_seen["pid"] != observer_seen["pid"], "R4G_R12_SESSION_ALIAS")
        d._send(channel, {"sessions": True, "observer": observer_seen["pid"],
                          "checker": checker_seen["pid"], "process": os.getpid()},
                lambda: check._remaining(end, wall_end))
        listener.settimeout(check._remaining(end, wall_end))
        for phase in ready.PHASES:
            channels[phase], _ = listener.accept()
            require(process_identity(__import__("app.md08_f5n_ready", fromlist=["peer"]).peer(
                channels[phase], 0)) == runner, "R4G_R12_CHECKER_RUNNER")
        used, authorized, catalog_used = set(), set(), set()
        pid = os.getpid()
        checker_id = process_identity(pid)
        observer = v.ROOT / ("observer-" + manifest["run"])
        ops.private(observer.lstat(), True)
        ledger_root = v.ROOT / ("observer-ledgers-" + manifest["run"])
        sequence = 0
        while True:
            left_now = check._remaining(end, wall_end)
            readable, _, _ = select.select(list(channels.values()), [], [], min(0.2, left_now))
            if not readable:
                if all(sock.fileno() < 0 for sock in channels.values()):
                    break
                continue
            sock = readable[0]
            phase = "forward" if sock is channels["forward"] else "inverse"
            def left():
                return check._remaining(end, wall_end)
            try:
                msg = d._recv(sock, left)
            except Exception:
                break
            if msg == {"op": "ready", "binding": bound, "phase": phase}:
                d._send(sock, {"ready": bound, "pid": pid, "phase": phase}, left)
                continue
            require(type(msg) is dict and msg.get("phase") == phase and ops.hex64(msg.get("request")),
                    "R4G_R12_CHECKER_REQUEST")
            op = msg["op"]
            if op == "authorize":
                require(phase not in authorized, "R4G_R12_CHECKER_REPLAY")
                authorized.add(phase)
                expected = lab_witness_state(manifest, review, document, bound, runner, checker_id, phase)
                digest = ops.digest(encode(expected))
                require(msg["request"] == digest, "R4G_R12_CHECKER_WITNESS")
                sequence += 1
                ledger = Ledger(ledger_root / ("r4g-" + manifest["run"] + "-sessions-" + str(sequence)),
                                manifest["run"], manifest["cluster"], phase, "authorize")
                _finish_ledger(ledger, db, review, left)
                ops.once(observer / (phase + ".root-witness"), encode(expected))
                d._send(sock, {"op": op, "phase": phase, "request": msg["request"],
                               "receipt": digest}, left)
                continue
            if op == "phase":
                require(phase in authorized and phase not in used, "R4G_R12_CHECKER_REPLAY")
                used.add(phase)
                started = time.time()
                phase_token = CHECKER_PHASE.set(phase)
                request_name = prearm.REQUEST_NAMES[phase]
                request_raw = v._read(v.ROOT / ("run-" + manifest["run"]) / request_name, 65536)
                request = json.loads(request_raw)
                require(ops.digest(request_raw) == msg["request"], "R4G_R12_CHECKER_REQUEST_PIN")
                ops.once(observer / (phase + ".root-proof-attempt"), encode({
                    "purpose": prearm.PURPOSE, "review_sha": manifest["run"], "phase": phase,
                    "request_sha": msg["request"]}))
                sequence += 1
                ledger = Ledger(ledger_root / ("r4g-" + manifest["run"] + "-sessions-" + str(sequence)),
                                manifest["run"], manifest["cluster"], phase, "phase")
                work, work_seen = acquire_owned_ro(manifest, review, end, wall_end, "checker_work")
                try:
                    loaded = lab.loaded_metadata(work)
                    ledger.intent("admin")
                    admin_pid = check._admin(work, review, left)
                    ledger.connected(1, admin_pid)
                    observed_peers = {}
                    for role in peers.ROLES:
                        observed_peers[role] = peers.inspect_peer(
                            manifest, review, role, work, db, end, wall_end,
                            phase=phase, started=started, ledger=ledger)
                    relay, comparison = observed_peers["relay"], observed_peers["comparison"]
                    peer_obs = _peer_observation_from_inspect(work, review, loaded, relay, comparison,
                                                              started, left)
                finally:
                    close_owned_ro(work, work_seen["pid"], left)
                    CHECKER_PHASE.reset(phase_token)
                _finish_ledger(ledger, db, review, left)
                proof = {"purpose": n.PURPOSE, "review_sha": manifest["run"],
                         "phase": phase,
                         "challenge": review["forward_challenge" if phase == "forward" else "rollback_challenge"],
                         "db_cid": review["db_cid"], "cluster": review["cluster"],
                         "generation": request["generation"], "hba": request["hba"],
                         "tls": phase == "forward", "reload": request["reload"],
                         "started": started, "observed": time.time(),
                         "checks": {"backend": True, "md06": True, "backup": True},
                         "request_sha": msg["request"], "peer_observation": peer_obs,
                         "production_admission": "HOLD"}
                n.verify_receipt(proof, review, manifest["run"], phase, request["generation"],
                                 request["hba"], request["reload"], request["phase_started"],
                                 proof["observed"])
                check.verify_peer_observation(proof, review)
                raw = encode(proof)
                ops.once(observer / (phase + ".root-proof"), raw)
                d._send(sock, {"op": op, "phase": phase, "request": msg["request"],
                               "receipt": ops.digest(raw)}, left)
                continue
            if op == "catalog":
                require(phase in used and phase not in catalog_used, "R4G_CATALOG_REPLAY")
                catalog_used.add(phase)
                phase_token = CHECKER_PHASE.set(phase)
                request_raw = v._read(v.ROOT / ("run-" + manifest["run"]) / check.CATALOG_REQUESTS[phase], 65536)
                request = json.loads(request_raw)
                require(ops.digest(request_raw) == msg["request"], "R4G_R12_CATALOG_REQUEST_PIN")
                ops.once(observer / (phase + ".root-catalog-attempt"), encode({
                    "purpose": check.CATALOG_PURPOSE, "run": manifest["run"], "phase": phase,
                    "request_sha": msg["request"], "production_admission": "HOLD"}))
                record_ledger = phase == "inverse" or manifest["scenario"] == "forward_verified"
                ledger = None
                if record_ledger:
                    sequence += 1
                    ledger = Ledger(ledger_root / ("r4g-" + manifest["run"] + "-sessions-" + str(sequence)),
                                    manifest["run"], manifest["cluster"], phase, "catalog")
                work, work_seen = acquire_owned_ro(manifest, review, end, wall_end, "checker_catalog")
                try:
                    if ledger is not None:
                        ledger.intent("admin")
                        ledger.connected(1, check._admin(work, review, left))
                    observation = check.catalog_observation(work, review, request["expected"], left,
                                                            validation_manifest=manifest)
                    observed, observed_mono = time.time(), time.monotonic()
                    receipt = check.catalog_receipt(request, observation, observed, observed_mono)
                    check.verify_catalog_receipt(receipt, request, review)
                finally:
                    close_owned_ro(work, work_seen["pid"], left)
                    CHECKER_PHASE.reset(phase_token)
                if ledger is not None:
                    _finish_ledger(ledger, db, review, left)
                raw = encode(receipt)
                ops.once(observer / (phase + ".root-catalog"), raw)
                d._send(sock, {"op": op, "phase": phase, "request": msg["request"],
                               "receipt": ops.digest(raw)}, left)
                continue
            if op == "finalize":
                raw = v._read(observer / "terminal.root-receipt", 65536)
                d._send(sock, {"op": op, "phase": phase, "request": msg["request"],
                               "receipt": ops.digest(raw)}, left)
                break
            raise Hold("R4G_R12_CHECKER_OP")
    except BaseException as exc:
        primary = exc
    finally:
        for sock in channels.values():
            try:
                sock.close()
            except Exception:
                cleanup.append("SOCKET_CLOSE_UNKNOWN")
        for conn, seen in ((db, locals().get("observer_seen")),
                           (checker_db, locals().get("checker_seen"))):
            if conn is not None and not conn.closed:
                try:
                    if type(seen) is dict and type(seen.get("pid")) is int:
                        close_owned_ro(conn, seen["pid"], lambda: check._remaining(end, wall_end))
                    else:
                        conn.close()
                except Exception:
                    cleanup.append("DB_CLOSE_UNKNOWN")
        if listener is not None:
            try:
                listener.close()
            except Exception:
                cleanup.append("SOCKET_CLOSE_UNKNOWN")
        try:
            release_owned_unix(CHECKER_SOCKET, owned, owner_pid)
        except Exception:
            cleanup.append("SOCKET_RELEASE_UNKNOWN")
    if cleanup:
        from .md08_f5n_r4g_checker import CleanupHold
        raise CleanupHold(primary, cleanup)
    if primary is not None:
        raise primary


def _witness_main(channel, manifest, end, wall_end):
    db = None
    seen = None
    listener = None
    owned = None
    owner_pid = os.getpid()
    path = sup.socket_path("witness")
    primary = None
    cleanup = []
    try:
        listener, owned = _bind_unix(path)
        ACQUIRE_CHANNEL.set(channel)
        db, seen = acquire_owned_ro(manifest, None, end, wall_end, "witness")
        born = check._query(db, check.MONITOR_SQL, lambda: check._remaining(end, wall_end))[0]
        d._send(channel, {"backend_pid": seen["pid"], "born": born, "process": process_identity(os.getpid()),
                          "ready": True},
                lambda: check._remaining(end, wall_end))
        msg = d._recv(channel, lambda: check._remaining(end, wall_end))
        require(type(msg) is dict and msg.get("handoff") is True and type(msg.get("review")) is dict,
                "R4G_R12_WITNESS_HANDOFF")
        sup.serve_witness(manifest, msg["review"], listener, db, end, wall_end)
        close_owned_ro(db, seen["pid"], lambda: check._remaining(end, wall_end))
        db = None
    except BaseException as exc:
        primary = exc
    finally:
        if db is not None and not db.closed:
            try:
                if type(seen) is dict and type(seen.get("pid")) is int:
                    close_owned_ro(db, seen["pid"], lambda: check._remaining(end, wall_end))
                else:
                    db.close()
            except Exception:
                cleanup.append("DB_CLOSE_UNKNOWN")
        if listener is not None:
            try:
                listener.close()
            except Exception:
                cleanup.append("SOCKET_CLOSE_UNKNOWN")
        try:
            release_owned_unix(path, owned, owner_pid)
        except Exception:
            cleanup.append("SOCKET_RELEASE_UNKNOWN")
    if cleanup:
        from .md08_f5n_r4g_checker import CleanupHold
        raise CleanupHold(primary, cleanup)
    if primary is not None:
        raise primary


def _monitor_worker_boot(channel, manifest, end, wall_end):
    db = None
    seen = None
    runner = None
    result = None
    primary = None
    cleanup = []
    try:
        ACQUIRE_CHANNEL.set(channel)
        db, seen = acquire_owned_ro(manifest, None, end, wall_end, "monitor")
        born = check._query(db, check.MONITOR_SQL, lambda: check._remaining(end, wall_end))[0]
        d._send(channel, {"backend_pid": seen["pid"], "born": born},
                lambda: check._remaining(end, wall_end))
        msg = d._recv(channel, lambda: check._remaining(end, wall_end))
        require(type(msg) is dict and msg.get("handoff") is True and type(msg.get("review")) is dict,
                "R4G_R12_MONITOR_HANDOFF")
        fds = _recv_fds(channel, 2)
        runner = socket.socket(fileno=fds[0])
        result = socket.socket(fileno=fds[1])
        sup.monitor_worker(manifest, msg["review"], runner, result, db, end, wall_end)
        close_owned_ro(db, seen["pid"], lambda: check._remaining(end, wall_end))
        db = None
        runner = None
        result = None
    except BaseException as exc:
        primary = exc
    finally:
        if db is not None and not getattr(db, "closed", False):
            try:
                if type(seen) is dict and type(seen.get("pid")) is int:
                    close_owned_ro(db, seen["pid"], lambda: check._remaining(end, wall_end))
                else:
                    db.close()
            except Exception:
                cleanup.append("DB_CLOSE_UNKNOWN")
        for sock in (runner, result):
            if sock is not None and not getattr(sock, "closed", False):
                try:
                    sock.close()
                except Exception:
                    cleanup.append("SOCKET_CLOSE_UNKNOWN")
    if cleanup:
        from .md08_f5n_r4g_checker import CleanupHold
        raise CleanupHold(primary, cleanup)
    if primary is not None:
        raise primary


def _monitor_main(channel, manifest, end, wall_end):
    worker_channel = worker = listener = runner = result_parent = result_child = None
    owned = None
    owner_pid = os.getpid()
    path = sup.socket_path("monitor")
    primary = None
    cleanup = []
    try:
        listener, owned = _bind_unix(path)
        worker_channel, worker = sql.launch(lambda ch: _monitor_worker_boot(ch, manifest, end, wall_end))
        while True:
            info = d._recv(worker_channel, lambda: check._remaining(end, wall_end))
            if _reserve_frame(info):
                require(info["role"] == "monitor" and info["pid"] == worker.pid,
                        "R4G_R12_SESSION_UNKNOWN")
                d._send(channel, info, lambda: check._remaining(end, wall_end))
                ack = d._recv(channel, lambda: check._remaining(end, wall_end))
                d._send(worker_channel, ack, lambda: check._remaining(end, wall_end))
                continue
            break
        require(type(info) is dict and type(info.get("backend_pid")) is int, "R4G_R12_MONITOR_BACKEND")
        d._send(channel, {"backend_pid": info["backend_pid"], "born": info["born"],
                          "worker": process_identity(worker.pid),
                          "process": process_identity(os.getpid()), "ready": True},
                lambda: check._remaining(end, wall_end))
        msg = d._recv(channel, lambda: check._remaining(end, wall_end))
        require(type(msg) is dict and msg.get("handoff") is True and type(msg.get("review")) is dict,
                "R4G_R12_MONITOR_HANDOFF")
        d._send(worker_channel, msg, lambda: check._remaining(end, wall_end))
        listener.settimeout(check._remaining(end, wall_end))
        runner, _ = listener.accept()
        require(sup.peer_identity(runner)["pid"] != os.getpid(), "R4G_R12_MONITOR_PEER")
        result_parent, result_child = socket.socketpair()
        _send_fds(worker_channel, (runner, result_child))
        result_child.close()
        result_child = None
        started = time.time()
        sup.supervise_monitor(manifest, msg["review"], runner, worker, result_parent,
                              started, end, wall_end)
        result_parent = None
        require(worker.wait(check._remaining(end, wall_end)) == 0, "R4G_R12_MONITOR_WORKER_EXIT")
        d._send(channel, {"monitor_done": True}, lambda: check._remaining(end, wall_end))
    except BaseException as exc:
        primary = exc
    finally:
        for sock in (worker_channel, listener, runner, result_parent, result_child):
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    cleanup.append("SOCKET_CLOSE_UNKNOWN")
        if worker is not None:
            try:
                failed = reap.recover({"worker": worker}, min(wall_end, time.time() + d.REAP_SECONDS),
                                      min(end, time.monotonic() + d.REAP_SECONDS))
                if failed or worker.poll() is None:
                    cleanup.append("ACTOR_REAP_UNKNOWN")
                elif worker.poll() != 0:
                    cleanup.append("MONITOR_WORKER_NONZERO")
            except Exception:
                cleanup.append("ACTOR_REAP_UNKNOWN")
        try:
            release_owned_unix(path, owned, owner_pid)
        except Exception:
            cleanup.append("SOCKET_RELEASE_UNKNOWN")
    if cleanup:
        from .md08_f5n_r4g_checker import CleanupHold
        raise CleanupHold(primary, cleanup)
    if primary is not None:
        raise primary


def _runner_main(channel, value, raw, pin, facts, run_dir):
    token = RUNNER_CHANNEL.set(channel)
    acquire = ACQUIRE_CHANNEL.set(channel)
    try:
        from .md08_f5n_r4g_lifetime import owned
        with owned() as lifetime:
            digest = v._worker_owned(value, raw, pin, facts, run_dir, lifetime)
        d._send(channel, {"digest": digest}, lambda: 5)
    finally:
        ACQUIRE_CHANNEL.reset(acquire)
        RUNNER_CHANNEL.reset(token)


def _owner_review_pin(run):
    raw = v._read(owner.REVIEW, 65536)
    from .md08_f5d_site import _root_pin
    pin = _root_pin(owner.REVIEW.with_suffix(".sha256"))
    require(ops.digest(raw) == pin, "R4G_R12_OWNER_REVIEW_PIN")
    return raw, pin


def _publish_owner_peer(manifest, runner, admin, guard):
    run = manifest["run"]
    path = owner.ROOT / ("owner-process-" + run + ".json")
    raw = v._read(path, 65536)
    from .md08_f5d_site import _root_pin
    require(ops.digest(raw) == _root_pin(path.with_suffix(".sha256")), "R4G_R12_OWNER_PROCESS_PIN")
    value = json.loads(raw)
    require(encode(value) == raw and set(value) == {"run", "owner", "production_admission"}
            and value["run"] == run and value["production_admission"] == "HOLD",
            "R4G_R12_OWNER_PROCESS")
    owner_id = validate_process_identity(value["owner"])
    require(process_identity(owner_id["pid"]) == owner_id, "R4G_R12_OWNER_PROCESS_DRIFT")
    _raw, review_pin = _owner_review_pin(run)
    loaded = lab.loaded_metadata(admin)
    record = {"run": run, "runner": runner, "owner": owner_id, "review_pin": review_pin,
              "epoch": loaded[2], "generation": loaded[0], "production_admission": "HOLD"}
    guard()
    from .md08_f5n_r4g_reload import _control_once
    _control_once(owner.ROOT / ("owner-peer-" + run + ".json"), encode(record))
    return record


def _publish_validation_control(path, raw):
    """Root validation-control write under the fixed validation root.

    Peer reviews live on the validation root, which is distinct from the
    owner runtime root. The owner-only control writer cannot publish them.
    """
    from .md08_f5d_site import _root_pin
    require(path.parent == v.ROOT and path.resolve() == path and os.geteuid() == 0,
            "R4G_R10_CONTROL_DIRECTORY")
    require(type(raw) is bytes and 0 < len(raw) <= 65536, "R4G_R10_CONTROL_BYTES")
    require(not os.path.lexists(path) and not os.path.lexists(path.with_suffix(".sha256")),
            "R4G_R10_CONTROL_REPLAY")
    for name, data in ((path, raw), (path.with_suffix(".sha256"), (ops.digest(raw) + "\n").encode())):
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            first = os.fstat(fd)
            require(first.st_uid == 0 and first.st_nlink == 1 and stat.S_ISREG(first.st_mode),
                    "R4G_R10_CONTROL_ID")
            require(os.write(fd, data) == len(data), "R4G_R10_CONTROL_SHORT")
            os.fchmod(fd, 0o644)
            os.fsync(fd)
        finally:
            os.close(fd)
        ops.sync(path.parent)
    require(v._read(path, 65536) == raw and _root_pin(path.with_suffix(".sha256")) == ops.digest(raw),
            "R4G_R10_CONTROL_READBACK")


def _publish_peer_reviews(manifest, review, checker):
    run = manifest["run"]
    template_path = v.ROOT / ("peer-template-" + run + ".json")
    if not _exists(template_path):
        require(_exists(v.ROOT / ("peer-review-" + run + ".json"))
                or _exists(v.ROOT / ("peer-review-" + run + "-forward.json")),
                "R4G_R12_PEER_NOT_PROVISIONED")
        return
    raw = v._read(template_path, 65536)
    template = json.loads(raw)
    require(encode(template) == raw and template.get("production_admission") == "HOLD",
            "R4G_R12_PEER_TEMPLATE")
    from .md08_f5n_r4g_reload import _control_once
    phases = ("forward",) if manifest["scenario"] == "forward_verified" else ("forward", "inverse")
    if "roles" in template:
        value = {**template, "checker": checker, "run": run,
                 "manifest": ops.digest(encode(manifest)), "production_admission": "HOLD"}
        peers.validate_topology({k: x for k, x in value.items() if k != "phase"}, manifest, review)
        _publish_validation_control(v.ROOT / ("peer-review-" + run + ".json"), encode(value))
        return
    for phase in phases:
        item = template[phase]
        value = {**item, "phase": phase, "checker": checker, "run": run,
                 "manifest": ops.digest(encode(manifest)), "production_admission": "HOLD"}
        peers.validate_topology({k: x for k, x in value.items() if k != "phase"}, manifest, review)
        _publish_validation_control(v.ROOT / ("peer-review-" + run + "-" + phase + ".json"), encode(value))


def parent_run(value, raw, pin, facts, run_dir):
    """Fixed parent: launch roles, independently corroborate refresh, serve
    lifecycle/tail, wait every owned child including the runner, then read back.
    """
    from .md08_f5n_r4g_completion import window
    require_external_provision(value)
    from .md08_f5n_r4g_machine import begin_session_acquisitions
    begin_session_acquisitions(value["run"])
    wall_end, mono_end = window()
    try:
        handoff.bind_owned_launch_child(value, pin)
    except FileNotFoundError:
        require(False, "R4G_R12_LAUNCH_AUTHORITY_MISSING")
    listeners = {}
    owned = {}
    owner_pid = os.getpid()
    checker = checker_channel = None
    manager = reap.ParentExecution(wall_end, mono_end)
    cleanup_errors = []
    primary = None
    digest = None
    supervision = None
    review = document = bound = None
    session_observer = None
    session_observer_pid = None
    handoff_bind = None
    published = None
    final_wall, final_mono = wall_end, mono_end
    try:
        for role in ("lifecycle", "archive"):
            path = sup.socket_path(role)
            listeners[role], owned[role] = _bind_unix(path)
        checker_channel, checker = sql.launch(
            lambda ch: _checker_main(ch, value, mono_end, wall_end))
        ready_msg = d._recv(checker_channel, lambda: check._remaining(mono_end, wall_end))
        require(ready_msg == {"ready": True, "pid": checker.pid}, "R4G_R12_CHECKER_START")
        with manager:
            def runner(ch):
                _runner_main(ch, value, raw, pin, facts, run_dir)
            runner_ch, launched = manager.launch("runner", runner)
            manager.launch("witness", lambda ch: _witness_main(ch, value, mono_end, wall_end))
            manager.launch("monitor", lambda ch: _monitor_main(ch, value, mono_end, wall_end))
            def guard():
                return parent_guard()
            supervision = PARENT_SUPERVISION.set({"manager": manager, "child": launched,
                                                  "runner_channel": runner_ch,
                                                  "checker_channel": checker_channel,
                                                  "checker": checker,
                                                  "guard": guard, "raw": manager.guard,
                                                  "scope": None, "pumping": False,
                                                  "frames": [], "closed": False,
                                                  "manifest": value, "review": None,
                                                  "session_admin": None,
                                                  "parent_pid": os.getpid()})
            witness_info = supervised_recv(manager._channels["witness"], guard)
            monitor_info = supervised_recv(manager._channels["monitor"], guard)
            material = recv_runner(runner_ch, launched, guard)
            require(type(material) is dict and material.get("op") == "refresh"
                    and type(material.get("source")) is str, "R4G_R12_REFRESH_HANDSHAKE")
            live = independent_source_digests(guard)
            source = material["source"].encode()
            parsed = json.loads(source)
            require(measured.capture_digests(parsed["after"]) == live, "R4G_R12_SOURCE_DRIFT")
            clock = datetime.now(timezone.utc)
            snapshot, _files, captured = refresh.capture(live, clock, guard)
            require(measured.capture_digests(captured) == live, "R4G_R12_SOURCE_DRIFT")
            review, document = material["review"], material["document"]
            proof, initial = material["proof"], material["initial"]
            require(snapshot.observation_written_at.isoformat() == document["md06_observation"],
                    "R4G_R12_REFRESH_LIVE")
            from .md08_f5n_r4g_machine import (begin_session_registry, observe_backend_session,
                                               register_observed_session, seal_session_inventory,
                                               bind_kernel_backend)
            begin_session_registry(value, review)
            PARENT_SUPERVISION.get()["review"] = review
            PARENT_SUPERVISION.get()["manifest"] = value
            peer_admin = None
            peer_pid = None
            expected_ns = None if not facts else facts[0].get("pid")
            with lab.local_admin(value, raw, pin, facts, mono_end - d.REAP_SECONDS,
                                 wall_end - d.REAP_SECONDS) as (admin, admin_seen, aguard, _):
                PARENT_SUPERVISION.get()["session_admin"] = admin
                parent_admin_record = observe_backend_session(
                    admin, value, review, admin_seen["pid"], aguard, role="parent_admin",
                    owner_process=os.getpid())
                register_observed_session(parent_admin_record)
                parent_admin_binding = bind_kernel_backend(parent_admin_record, expected_ns=expected_ns)
                from .md08_f5n_r4g_machine import record_parent_acquisition, registry_active
                if registry_active(value["run"]):
                    record_parent_acquisition(
                        value, parent_admin_record, parent_admin_binding,
                        intent=_match_acquire_intent(value, "parent_admin", os.getpid()),
                        source="parent")
                peer_admin, peer_seen = acquire_owned_ro(
                    value, review, mono_end - d.REAP_SECONDS, wall_end - d.REAP_SECONDS,
                    "peer", expected_ns=expected_ns)
                peer_pid = peer_seen["pid"]
                peer_record = observe_backend_session(
                    admin, value, review, peer_seen["pid"], aguard, role="peer",
                    owner_process=os.getpid())
                register_observed_session(peer_record)
                confirm_deferred_acquisition(
                    value, review, admin, "monitor", monitor_info["backend_pid"],
                    monitor_info["worker"]["pid"], aguard, expected_ns=expected_ns)
                confirm_deferred_acquisition(
                    value, review, admin, "witness", witness_info["backend_pid"],
                    manager.children["witness"].pid, aguard, expected_ns=expected_ns)
                for role, info, owner in (
                        ("monitor", monitor_info, manager.children["monitor"].pid),
                        ("witness", witness_info, manager.children["witness"].pid)):
                    record = observe_backend_session(
                        admin, value, review, info["backend_pid"], aguard, role=role,
                        owner_process=owner)
                    register_observed_session(record)
                    bind_kernel_backend(record, expected_ns=expected_ns)
                _publish_owner_peer(value, process_identity(manager.children["runner"].pid), admin, aguard)
                _publish_peer_reviews(value, review, process_identity(checker.pid))
                handoff.publish(value, review, document, initial, manager.children,
                                monitor_info["worker"], monitor_info["backend_pid"],
                                witness_info["backend_pid"], admin, mono_end - d.REAP_SECONDS,
                                wall_end - d.REAP_SECONDS, proof, source)
                from . import md08_f5n_r4g_trace as trace
                bound = trace.validation_binding(review, document, encode(proof))
                runner_id = process_identity(manager.children["runner"].pid)
                supervised_send(checker_channel, {"handoff": True, "review": review, "document": document,
                                          "bound": bound, "runner": runner_id}, guard)
                checker_sessions = supervised_recv(checker_channel, guard)
                require(type(checker_sessions) is dict and checker_sessions.get("sessions") is True
                        and type(checker_sessions.get("observer")) is int
                        and type(checker_sessions.get("checker")) is int
                        and checker_sessions.get("process") == checker.pid,
                        "R4G_R12_CHECKER_SESSIONS")
                confirm_deferred_acquisition(
                    value, review, admin, "checker_admin", checker_sessions["checker"],
                    checker.pid, aguard, expected_ns=expected_ns)
                confirm_deferred_acquisition(
                    value, review, admin, "checker_observer", checker_sessions["observer"],
                    checker.pid, aguard, expected_ns=expected_ns)
                checker_record = observe_backend_session(
                    admin, value, review, checker_sessions["checker"], aguard, role="checker",
                    owner_process=checker.pid)
                register_observed_session(checker_record)
                bind_kernel_backend(checker_record, expected_ns=expected_ns)
                observer_record = observe_backend_session(
                    admin, value, review, checker_sessions["observer"], aguard, role="observer",
                    owner_process=checker.pid)
                register_observed_session(observer_record)
                bind_kernel_backend(observer_record, expected_ns=expected_ns)
                for role in ("witness", "monitor"):
                    supervised_send(manager._channels[role], {"handoff": True, "review": review}, guard)
                supervised_send(runner_ch, {"handoff": True, "review": review, "document": document,
                                    "bound": bound, "checker_pid": checker.pid}, guard)
                runner_sessions = recv_runner(runner_ch, launched, guard)
                require(type(runner_sessions) is dict and runner_sessions.get("op") == "sessions"
                        and type(runner_sessions.get("admin")) is int
                        and runner_sessions.get("process") == manager.children["runner"].pid,
                        "R4G_R12_RUNNER_SESSIONS")
                admin_record = observe_backend_session(
                    admin, value, review, runner_sessions["admin"], aguard, role="admin",
                    owner_process=manager.children["runner"].pid)
                register_observed_session(admin_record)
                admin_binding = bind_kernel_backend(admin_record, expected_ns=expected_ns)
                if registry_active(value["run"]):
                    record_parent_acquisition(
                        value, admin_record, admin_binding,
                        intent=_match_acquire_intent(value, "admin", manager.children["runner"].pid),
                        source="observe")
                seal_session_inventory(value)
                from .md08_f5n_r4g_machine import SESSION_SEAL
                sealed_pin = SESSION_SEAL.get()
                require(sealed_pin is not None, "R4G_R12_SESSION_UNKNOWN")
                handoff_bind = (sealed_pin["digest"], sealed_pin["nonce"])
                supervised_send(runner_ch, {"sealed": True, "digest": sealed_pin["digest"],
                                            "nonce": sealed_pin["nonce"]}, guard)
                if peer_admin is not None:
                    close_owned_ro(peer_admin, peer_pid, aguard)
                    peer_admin = None
            PARENT_SUPERVISION.get()["session_admin"] = None
            from .md08_f5n_r4g_machine import wait_kernel_backend
            wait_kernel_backend(admin_seen["pid"], lambda: check._remaining(
                mono_end - d.REAP_SECONDS, wall_end - d.REAP_SECONDS))
            session_observer, session_seen = acquire_owned_ro(
                value, review, mono_end - d.REAP_SECONDS, wall_end - d.REAP_SECONDS,
                "session_observer", expected_ns=expected_ns)
            session_observer_pid = session_seen["pid"]
            PARENT_SUPERVISION.get()["session_admin"] = session_observer
            PARENT_SUPERVISION.get()["session_admin_pid"] = session_observer_pid
            PARENT_SUPERVISION.get()["checker_channel"] = checker_channel
            PARENT_SUPERVISION.get()["checker"] = checker
            scope = sup.Scope(value, review, mono_end - d.REAP_SECONDS, wall_end - d.REAP_SECONDS)
            PARENT_SUPERVISION.get()["scope"] = scope
            lifecycle = sup.LifecycleOwner(scope, {k: manager.children[k] for k in ("monitor", "witness")})
            lifecycle.serve(listeners["lifecycle"])
            from .md08_f5n_r4g_tail import serve
            serve(lifecycle, listeners["archive"], document, bound)
            service_parent_ipc()
            PARENT_SUPERVISION.get()["closed"] = True
            require(wait_supervised(manager.children["runner"], guard()) == 0, "R4G_R12_RUNNER_EXIT")
            reply = recv_runner(runner_ch, launched, guard)
            digest = retire_runner_channel(runner_ch, launched, reply)
            require(wait_supervised(manager.children["monitor"], guard()) == 0
                    and wait_supervised(manager.children["witness"], guard()) == 0,
                    "R4G_R12_ROLE_EXIT")
            # Checker IPC is supervised by this manager until its normal exit.
            final_wall, final_mono = manager.wall_end, manager.mono_end
            require(wait_supervised(checker, guard()) == 0, "R4G_R12_CHECKER_EXIT")
    except BaseException as exc:
        primary = exc
        if checker is not None:
            try:
                failed = reap.recover({"checker": checker},
                                      min(manager.wall_end, time.time() + d.REAP_SECONDS),
                                      min(manager.mono_end, time.monotonic() + d.REAP_SECONDS))
                if failed or checker.poll() is None:
                    cleanup_errors.append("ACTOR_REAP_UNKNOWN")
                elif checker.poll() != 0:
                    cleanup_errors.append("CHECKER_EXIT_NONZERO")
            except Exception:
                cleanup_errors.append("ACTOR_REAP_UNKNOWN")
    finally:
        if session_observer is not None:
            try:
                close_owned_ro(session_observer, session_observer_pid,
                               lambda: check._remaining(manager.mono_end, manager.wall_end))
            except Exception:
                cleanup_errors.append("SESSION_CLOSE_UNKNOWN")
            session_observer = None
            if PARENT_SUPERVISION.get() is not None:
                PARENT_SUPERVISION.get()["session_admin"] = None
                PARENT_SUPERVISION.get()["session_admin_pid"] = None
        try:
            from .md08_f5n_r4g_machine import close_session_registry
            close_session_registry()
        except Exception:
            cleanup_errors.append("SESSION_REGISTRY_CLOSE_UNKNOWN")
        if primary is not None:
            try:
                from .md08_f5n_r4g_machine import SESSION_KERNEL, wait_kernel_backend
                kernel = SESSION_KERNEL.get() or {}
                for pid, binding in list(kernel.items()):
                    if binding.get("closed") is not True:
                        try:
                            wait_kernel_backend(pid, lambda: min(1.0, check._remaining(
                                manager.mono_end, manager.wall_end)))
                        except Exception:
                            cleanup_errors.append("SESSION_PIDFD_UNKNOWN")
            except Exception:
                cleanup_errors.append("SESSION_PIDFD_UNKNOWN")
        if supervision is not None:
            PARENT_SUPERVISION.reset(supervision)
        if checker_channel is not None:
            try:
                checker_channel.close()
            except Exception:
                cleanup_errors.append("SOCKET_CLOSE_UNKNOWN")
        for listener in listeners.values():
            try:
                listener.close()
            except Exception:
                cleanup_errors.append("SOCKET_CLOSE_UNKNOWN")
        for role in ("lifecycle", "archive"):
            try:
                release_owned_unix(sup.socket_path(role), owned.get(role), owner_pid)
            except Exception:
                cleanup_errors.append("SOCKET_RELEASE_UNKNOWN")
    if cleanup_errors:
        from .md08_f5n_r4g_checker import CleanupHold
        raise CleanupHold(primary, cleanup_errors)
    if primary is not None:
        raise primary
    require(digest is not None and review is not None and document is not None and bound is not None
            and handoff_bind is not None, "R4G_R12_READBACK")
    from .md08_f5n_r4g_machine import (bind_session_handoff, publish_session_final,
                                       readback_session_final, SESSION_FINAL)
    require(SESSION_FINAL.get() is not None, "R4G_R12_SESSION_UNKNOWN")
    bind_session_handoff(value, handoff_bind[0], handoff_bind[1])
    parent_final_sessions(value, review, run_dir, final_wall, final_mono)
    published = publish_session_final(value)
    from .md08_f5n_r4g_machine import publish_session_originals, verify_session_originals
    observer = v.ROOT / ("observer-" + value["run"])
    publish_session_originals(value, observer)
    return parent_publish_completion(
        value, review, document, bound, run_dir, digest, published, final_mono, final_wall)


def parent_publish_completion(value, review, document, bound, run_dir, digest, published,
                              final_mono, final_wall):
    """Fixed parent completion: full snapshot/inode/post-audit publication.

    Session-only re-read is not sufficient. The same archive publisher used by
    the isolated worker path re-audits runner and observer originals before
    and after exclusive completion bytes. Final dual-clock guard and later
    prior binding remain the reservation's responsibility.
    """
    from .md08_f5n_r4g_machine import (load_session_inventory, readback_session_final,
                                       require_live_session_originals, verify_session_originals)
    from .md08_f5n_r4g_archive import publish_verified_completion, verify_precompletion
    observer = v.ROOT / ("observer-" + value["run"])
    identity = v.RUN_LOCK.get()
    require(identity is not None, "R4G_R12_LOCK_IDENTITY")
    v.verify_run_lock(run_dir, identity)
    load_session_inventory(value)
    readback_session_final(value, published)
    independent_source_digests(lambda: check._remaining(final_mono, final_wall))
    capture = v._read(run_dir / "validation-capture.json", 65536)
    require(digest == ops.digest(capture), "R4G_R12_READBACK")
    require(not os.path.lexists(run_dir / "validation-complete.json"),
            "R4G_R12_RUNNER_COMPLETION")
    complete = encode({"purpose": v.PURPOSE, "run": value["run"],
                       "capture_sha": digest, "production_admission": "HOLD"})
    final_left = lambda: check._remaining(final_mono, final_wall)
    require_live_session_originals(value["run"], {
        "session-final.json": ops.read(observer / "session-final.json", limit=65536),
        "session-originals.json": ops.read(observer / "session-originals.json", limit=65536),
    })
    verify_precompletion(value["run"], run_dir, complete, review, document, bound, final_left)
    v.verify_run_lock(run_dir, identity)
    load_session_inventory(value)
    readback_session_final(value, published)
    independent_source_digests(final_left)
    require(not os.path.lexists(run_dir / "validation-complete.json"),
            "R4G_R12_RUNNER_COMPLETION")
    publish_verified_completion(value["run"], run_dir, complete, review, document, bound,
                                final_left)
    require(v._read(run_dir / "validation-complete.json", 65536) == complete,
            "R4G_R12_READBACK")
    v.verify_run_lock(run_dir, identity)
    final_left()
    readback_session_final(value, published)
    originals = {}
    for name in ("session-final.json", "session-originals.json"):
        originals[name] = ops.read(observer / name, limit=65536)
    verify_session_originals(value["run"], originals)
    independent_source_digests(final_left)
    final_left()
    return digest
