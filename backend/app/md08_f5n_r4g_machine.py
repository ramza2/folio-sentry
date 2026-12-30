"""Concrete isolated LabMachine/LabBoundary for the shared transition engine.

Never instantiates production TransitionMachine or TransitionSite. Uses the
already reviewed ACLExecution, ReloadCoordinator, owner wire and a lab
Checker subclass that does not read production anchors or UID1000 locks.
No approval, production path, reconnect or retry.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import json
import math
import os
import socket
import stat
import tempfile
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_prearm as prearm, md08_f5n_ready as ready
from . import md08_f5n_transition as n, md08_f5d_transition as tx
from . import md08_f5n_r4g_lab as lab, md08_f5n_r4g_validation as v
from . import md08_f5n_r4g_refresh as refresh, md08_f5n_r4g_checker as check
from . import md08_f5n_r4g_connect as connect, md08_f5n_r4g_reload as reload
from . import md08_f5n_r4g_owner_wire as wire, md08_f5n_r4g_trace as trace
from . import md08_f5n_authority as authority
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from .md08_c4b_oneshot import load_linked_ops_snapshot, snapshot_digest

HBA = Path(lab.CONFIG) / "pg_hba.conf"
TLS = Path(lab.CONFIG) / "md08-tls.conf"
CHECKER_SOCKET = Path("/run/f5n-r4g-validation/ipc/checker.sock")
SESSION_ROLES = ("admin", "monitor", "checker", "witness", "acl", "peer",
                 "parent_admin", "observer")
HANDOFF_SESSION_ROLES = ("admin", "monitor", "checker", "witness", "peer",
                         "parent_admin", "observer")
SESSION_RECORD_FIELDS = ("role", "pid", "backend_start", "cluster", "generation",
                         "owner_process")
SESSION_SEAL = ContextVar("r4g_r12_session_seal", default=None)
SESSION_REGISTRY = ContextVar("r4g_r12_session_registry", default=None)
SESSION_HANDOFF = ContextVar("r4g_r12_session_handoff", default=None)
SESSION_FINAL = ContextVar("r4g_r12_session_final", default=None)
SESSION_KERNEL = ContextVar("r4g_r12_session_kernel", default=None)
SESSION_CLOSURES = ContextVar("r4g_r12_session_closures", default=None)
SESSION_ACQUIRED = ContextVar("r4g_r12_session_acquired", default=None)
SESSION_DURABLE = ContextVar("r4g_r12_session_durable", default=None)
ACL_SLOT_ROLES = ("acl", "peer")
DYNAMIC_ACQUIRE_ROLES = ("monitor", "witness", "peer", "checker_observer", "checker_admin",
                         "checker_work", "checker_catalog", "residual_observer",
                         "residual_confirm", "session_observer", "final_observer",
                         "final_confirm", "parent_admin", "admin", "acl",
                         "backend", "md06", "backup", "relay", "comparison")
REGISTRY_MARKER = "session-registry.json"
SESSION_CONTRACT = "F5N_R4G_R12_SESSION_REGISTRY_V1"
SESSION_MANIFEST = "session-manifest.json"
ACQUIRE_INTENT_FIELDS = ("run", "role", "owner", "seq", "production_admission")
RESERVE_INTENT_FIELDS = ("run", "role", "owner", "seq", "intent", "intent_digest",
                         "production_admission")
ACQUISITION_FIELDS = ("run", "role", "pid", "owner", "intent", "source", "backend_start",
                      "cluster", "generation", "proc_start", "proc_parent", "postmaster_pid",
                      "postmaster_start", "namespace", "production_admission")
CLOSURE_FIELDS = ("pid", "role", "backend_start", "cluster", "generation", "owner_process",
                  "proc_start", "proc_parent", "postmaster_pid", "postmaster_start",
                  "namespace", "exited", "production_admission")


def lab_lock_paths(root):
    return (root / ops.LOCK, refresh.LOCKS / ops.LOCK, refresh.SHARED / "md06-collector.lock")


def expected_session_catalog(manifest, review, *, final):
    scenario = manifest.get("scenario")
    require(scenario in v.SCENARIOS, "R4G_R12_CATALOG_UNKNOWN")
    if not final:
        catalog = review.get("baseline_catalog")
    elif scenario == "forward_verified":
        catalog = review.get("installed_catalog")
    else:
        catalog = review.get("rollback_catalog")
    require(type(catalog) is str and bool(catalog), "R4G_R12_CATALOG_UNKNOWN")
    return catalog


def session_ledger(run):
    require(ops.hex64(run), "R4G_R12_RUN")
    return v.ROOT / ("observer-ledgers-" + run)


def _session_sig(path):
    from .md08_f5n_prearm import _sig
    require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    return _sig(path.lstat())


def _validate_session_record(role, record, *, cluster=None, generation=None):
    require(type(record) is dict and set(record) == set(SESSION_RECORD_FIELDS)
            and record["role"] == role and type(record["pid"]) is int and record["pid"] > 0
            and type(record["backend_start"]) in (int, float)
            and math.isfinite(record["backend_start"]) and record["backend_start"] > 0
            and type(record["cluster"]) is str and bool(record["cluster"])
            and ops.hex64(record["generation"])
            and type(record["owner_process"]) is int and record["owner_process"] > 0,
            "R4G_R12_SESSION_UNKNOWN")
    if cluster is not None:
        require(record["cluster"] == cluster, "R4G_R12_SESSION_IDENTITY")
    if generation is not None:
        require(record["generation"] == generation, "R4G_R12_SESSION_IDENTITY")
    return record


def observe_backend_session(admin, manifest, review, pid, guard, *, role, owner_process):
    """Parent observes a live backend. Child self-report is not proof."""
    require(type(pid) is int and pid > 0 and type(owner_process) is int and owner_process > 0
            and role in SESSION_ROLES + DYNAMIC_ACQUIRE_ROLES, "R4G_R12_SESSION_UNKNOWN")
    seen = lab.identity(admin, manifest, guard)
    require(seen["cluster"] == manifest["cluster"]
            and seen["generation"] == review["sql_generation"], "R4G_R12_SESSION_IDENTITY")
    row = admin.execute(check.PEER_SQL, (pid,)).fetchone()
    guard()
    require(type(row) is tuple and len(row) == 4 and type(row[0]) in (int, float)
            and math.isfinite(row[0]) and row[0] > 0 and row[1] == "folio"
            and type(row[3]) is bool, "R4G_R12_SESSION_UNKNOWN")
    require(lab.identity(admin, manifest, guard) == seen, "R4G_R12_SESSION_DRIFT")
    return {"role": role, "pid": pid, "backend_start": float(row[0]),
            "cluster": seen["cluster"], "generation": seen["generation"],
            "owner_process": owner_process}


def observe_backend_absent(admin, manifest, review, pid, guard):
    """Parent close observation. Unknown or still-live backend is HOLD."""
    require(type(pid) is int and pid > 0, "R4G_R12_SESSION_UNKNOWN")
    seen = lab.identity(admin, manifest, guard)
    require(seen["cluster"] == manifest["cluster"]
            and seen["generation"] == review["sql_generation"], "R4G_R12_SESSION_IDENTITY")
    row = admin.execute(check.PEER_SQL, (pid,)).fetchone()
    guard()
    require(row is None, "R4G_R12_SESSION_UNREAPED")
    require(lab.identity(admin, manifest, guard) == seen, "R4G_R12_SESSION_DRIFT")
    return True


def begin_session_registry(manifest, review):
    require(SESSION_REGISTRY.get() is None and SESSION_SEAL.get() is None,
            "R4G_R12_SESSION_REPLAY")
    token = SESSION_REGISTRY.set({"run": manifest["run"], "cluster": manifest["cluster"],
                                  "generation": review["sql_generation"], "sessions": {}})
    return token


def register_observed_session(record):
    registry = SESSION_REGISTRY.get()
    require(registry is not None and SESSION_SEAL.get() is None, "R4G_R12_SESSION_SEALED")
    role = record["role"]
    _validate_session_record(role, record, cluster=registry["cluster"],
                             generation=registry["generation"])
    require(role not in registry["sessions"], "R4G_R12_SESSION_REPLAY")
    pids = [item["pid"] for item in registry["sessions"].values()]
    require(record["pid"] not in pids, "R4G_R12_SESSION_ALIAS")
    registry["sessions"][role] = dict(record)
    return registry["sessions"][role]


def _close_fd(fd):
    if type(fd) is int:
        try:
            os.close(fd)
        except OSError:
            require(False, "R4G_R12_SESSION_CLOSE")


def close_session_registry():
    """Drop parent seal FDs. SESSION_FINAL remains the post-close authority."""
    pin = SESSION_SEAL.get()
    errors = []
    if pin is not None:
        for fd in (pin.get("fd"), pin.get("records_fd")):
            try:
                _close_fd(fd)
            except Exception:
                errors.append(fd)
        for item in pin.get("slots", {}).values():
            for fd in (item.get("fd"), item.get("pin_fd")):
                try:
                    _close_fd(fd)
                except Exception:
                    errors.append(fd)
    SESSION_SEAL.set(None)
    SESSION_REGISTRY.set(None)
    SESSION_HANDOFF.set(None)
    require(not errors, "R4G_R12_SESSION_CLOSE")


def clear_session_final():
    durable = SESSION_DURABLE.get()
    if durable is not None:
        for pin in list(durable.get("pins", {}).values()):
            try:
                _close_fd(pin.get("fd"))
            except Exception:
                pass
    SESSION_FINAL.set(None)
    SESSION_CLOSURES.set(None)
    SESSION_ACQUIRED.set(None)
    SESSION_DURABLE.set(None)


def _inode(path):
    info = path.lstat()
    return (info.st_dev, info.st_ino, info.st_nlink)


def freeze_session_final(manifest):
    """Independent parent memory authority after the record-set seal.

    Survives FD close. File re-read alone is never a replacement for this pin.
    """
    pin = SESSION_SEAL.get()
    require(pin is not None and pin["value"]["run"] == manifest["run"]
            and pin.get("records_digest") is not None, "R4G_R12_SESSION_UNKNOWN")
    root = session_ledger(manifest["run"])
    records_path = root / "role-inventory.records.seal"
    require(records_path.is_file() and not records_path.is_symlink(),
            "R4G_R12_SESSION_UNKNOWN")
    slots = {}
    for key, item in pin["slots"].items():
        path = Path(item["path"])
        pin_path = Path(item["pin_path"])
        slots[key] = {
            "record": dict(item["record"]),
            "path": item["path"],
            "pin_path": item["pin_path"],
            "digest": item["digest"],
            "signature": tuple(item["signature"]),
            "inode": _inode(path),
            "pin_inode": _inode(pin_path),
            "pin_digest": ops.digest(ops.read(pin_path, limit=65536)),
        }
    value = {
        "run": manifest["run"],
        "handoff_digest": pin["digest"],
        "handoff_nonce": pin["nonce"],
        "handoff_signature": tuple(pin["signature"]),
        "handoff_path": pin["path"],
        "handoff_inode": _inode(Path(pin["path"])),
        "records_digest": pin["records_digest"],
        "records_signature": tuple(_session_sig(records_path)),
        "records_inode": _inode(records_path),
        "slots": slots,
        "cluster": pin["value"]["cluster"],
        "generation": pin["value"]["generation"],
        "closures": list(SESSION_CLOSURES.get() or []),
    }
    SESSION_FINAL.set(value)
    return value


def record_session_closure(receipt):
    final = SESSION_FINAL.get()
    require(final is not None and type(receipt) is dict, "R4G_R12_SESSION_UNKNOWN")
    require(receipt.get("pid") not in {item.get("pid") for item in final["closures"]},
            "R4G_R12_SESSION_REPLAY")
    final["closures"].append(dict(receipt))
    return receipt


def session_contract_value(run, *, phase):
    require(ops.hex64(run) and phase in ("begin", "final"), "R4G_R12_SESSION_UNKNOWN")
    return {"contract": SESSION_CONTRACT, "run": run, "phase": phase,
            "production_admission": "HOLD"}


def registry_active(run):
    require(ops.hex64(run), "R4G_R12_RUN")
    return os.path.lexists(session_ledger(run) / REGISTRY_MARKER)


def require_session_contract(run, *, live=False):
    """Live execution and prior completion require the versioned marker+manifest."""
    root = session_ledger(run)
    marker = root / REGISTRY_MARKER
    manifest_path = root / SESSION_MANIFEST
    require(os.path.lexists(marker) and os.path.lexists(manifest_path)
            and marker.is_file() and not marker.is_symlink()
            and manifest_path.is_file() and not manifest_path.is_symlink(),
            "R4G_R12_SESSION_UNKNOWN")
    raw = ops.read(marker, limit=65536)
    manifest_raw = ops.read(manifest_path, limit=65536)
    value = json.loads(raw)
    manifest = json.loads(manifest_raw)
    require(encode(value) == raw and value == session_contract_value(run, phase="begin")
            and encode(manifest) == manifest_raw and type(manifest) is dict
            and manifest.get("contract") == SESSION_CONTRACT
            and manifest.get("run") == run
            and manifest.get("marker_digest") == ops.digest(raw)
            and manifest.get("production_admission") == "HOLD",
            "R4G_R12_SESSION_UNKNOWN")
    if live:
        final = root / "session-final.json"
        require(os.path.lexists(final) and final.is_file() and not final.is_symlink(),
                "R4G_R12_SESSION_UNKNOWN")
        final_raw = ops.read(final, limit=65536)
        final_value = json.loads(final_raw)
        require(encode(final_value) == final_raw
                and final_value.get("contract") == SESSION_CONTRACT
                and final_value.get("run") == run
                and final_value.get("production_admission") == "HOLD",
                "R4G_R12_SESSION_UNKNOWN")
        require(manifest.get("session_final_digest") == ops.digest(final_raw)
                and manifest.get("session_final_inode") == list(_inode(final)),
                "R4G_R12_SESSION_SEAL_DRIFT")
    durable = SESSION_DURABLE.get()
    if durable is not None and durable.get("run") == run:
        for name in (REGISTRY_MARKER, SESSION_MANIFEST):
            pin = durable["pins"].get(name)
            require(pin is not None, "R4G_R12_SESSION_UNKNOWN")
            _revalidate_durable(pin)
    return manifest


def begin_session_acquisitions(run):
    require(ops.hex64(run) and SESSION_ACQUIRED.get() is None and SESSION_DURABLE.get() is None,
            "R4G_R12_SESSION_REPLAY")
    root = session_ledger(run)
    require(root.is_dir(), "R4G_R12_SESSION_UNKNOWN")
    marker = root / REGISTRY_MARKER
    manifest_path = root / SESSION_MANIFEST
    require(not os.path.lexists(marker) and not os.path.lexists(manifest_path),
            "R4G_R12_SESSION_REPLAY")
    marker_raw = encode(session_contract_value(run, phase="begin"))
    ops.once(marker, marker_raw)
    manifest_raw = encode({"contract": SESSION_CONTRACT, "run": run,
                           "marker_digest": ops.digest(marker_raw),
                           "production_admission": "HOLD"})
    ops.once(manifest_path, manifest_raw)
    SESSION_DURABLE.set({"run": run, "owner_pid": os.getpid(), "pins": {
        REGISTRY_MARKER: _pin_durable(marker),
        SESSION_MANIFEST: _pin_durable(manifest_path)}, "reserved": {}})
    return SESSION_ACQUIRED.set({"run": run, "items": {}})


def _durable(run):
    durable = SESSION_DURABLE.get()
    require(durable is not None and durable["run"] == run, "R4G_R12_SESSION_UNKNOWN")
    return durable


def _pin_durable(path):
    """Keep an open descriptor and the canonical identity of one ledger original."""
    require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    ops.private(path.lstat())
    fd, signature, digest = _open_pin(path)
    info = os.fstat(fd)
    require(info.st_nlink == 1 and info.st_uid == os.geteuid(), "R4G_R12_SESSION_SEAL_DRIFT")
    return {"path": str(path), "fd": fd, "signature": tuple(signature), "digest": digest,
            "inode": _inode(path), "owner": info.st_uid, "nlink": info.st_nlink,
            "mode": info.st_mode}


def _revalidate_durable(pin):
    path = Path(pin["path"])
    require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_SEAL_DRIFT")
    held = os.fstat(pin["fd"])
    live = path.lstat()
    raw = ops.read(path, limit=65536)
    require((held.st_dev, held.st_ino, held.st_nlink) == (live.st_dev, live.st_ino, 1)
            and held.st_uid == pin["owner"] == live.st_uid
            and held.st_nlink == pin["nlink"] == 1
            and held.st_mode == pin["mode"] == live.st_mode
            and tuple(_session_sig(path)) == pin["signature"]
            and _inode(path) == pin["inode"]
            and ops.digest(raw) == pin["digest"],
            "R4G_R12_SESSION_SEAL_DRIFT")
    return raw


def reserve_connect_intent(manifest, role, owner):
    """Parent writes and pins the acquisition intent before any connect."""
    require(role in DYNAMIC_ACQUIRE_ROLES and type(owner) is int and owner > 0,
            "R4G_R12_SESSION_UNKNOWN")
    store = _acquired_store(manifest["run"])
    durable = _durable(manifest["run"])
    root = session_ledger(manifest["run"])
    require(root.is_dir(), "R4G_R12_SESSION_UNKNOWN")
    seq = 0
    while os.path.lexists(root / ("connect-intent-" + role + "-" + str(seq) + ".json")):
        seq += 1
        require(seq < 64, "R4G_R12_SESSION_UNKNOWN")
    path = root / ("connect-intent-" + role + "-" + str(seq) + ".json")
    raw = encode({"run": manifest["run"], "role": role, "owner": owner, "seq": seq,
                  "production_admission": "HOLD"})
    ops.once(path, raw)
    reserve_path = root / ("connect-reserve-" + role + "-" + str(seq) + ".json")
    reserve_raw = encode({"run": manifest["run"], "role": role, "owner": owner, "seq": seq,
                          "intent": path.name, "intent_digest": ops.digest(raw),
                          "production_admission": "HOLD"})
    ops.once(reserve_path, reserve_raw)
    durable["pins"][path.name] = _pin_durable(path)
    durable["pins"][reserve_path.name] = _pin_durable(reserve_path)
    durable["reserved"][path.name] = {"role": role, "owner": owner, "seq": seq, "used": False,
                                      "reserve": reserve_path.name}
    require(store["run"] == manifest["run"], "R4G_R12_SESSION_UNKNOWN")
    return path


def _require_parent_reserve(run, intent_name, intent_value):
    root = session_ledger(run)
    reserve_name = ("connect-reserve-" + intent_value["role"] + "-"
                    + str(intent_value["seq"]) + ".json")
    reserve_path = root / reserve_name
    require(reserve_path.is_file() and not reserve_path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    raw = ops.read(reserve_path, limit=65536)
    value = json.loads(raw)
    intent_path = root / intent_name
    intent_raw = ops.read(intent_path, limit=65536)
    require(encode(value) == raw and set(value) == set(RESERVE_INTENT_FIELDS)
            and value["run"] == run and value["role"] == intent_value["role"]
            and value["owner"] == intent_value["owner"] and value["seq"] == intent_value["seq"]
            and value["intent"] == intent_name
            and value["intent_digest"] == ops.digest(intent_raw)
            and value["production_admission"] == "HOLD",
            "R4G_R12_SESSION_UNKNOWN")
    durable = SESSION_DURABLE.get()
    # Forked children inherit the parent's ContextVar snapshot. Only the
    # reserving parent process may demand the in-memory reservation map.
    if (durable is not None and durable.get("run") == run
            and durable.get("owner_pid") == os.getpid()):
        reserved = durable["reserved"].get(intent_name)
        require(reserved is not None and reserved.get("reserve") == reserve_name
                and reserved.get("role") == intent_value["role"]
                and reserved.get("owner") == intent_value["owner"],
                "R4G_R12_SESSION_UNKNOWN")
        pin = durable["pins"].get(reserve_name)
        require(pin is not None, "R4G_R12_SESSION_UNKNOWN")
        require(_revalidate_durable(pin) == raw, "R4G_R12_SESSION_SEAL_DRIFT")
    return value


def claim_connect_intent(manifest, role, owner):
    """Child may connect only after the parent reserved this exact intent."""
    require(role in DYNAMIC_ACQUIRE_ROLES and type(owner) is int and owner > 0,
            "R4G_R12_SESSION_UNKNOWN")
    root = session_ledger(manifest["run"])
    require(root.is_dir(), "R4G_R12_SESSION_UNKNOWN")
    hits = []
    for path in sorted(root.glob("connect-intent-" + role + "-*.json")):
        require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
        raw = ops.read(path, limit=65536)
        value = json.loads(raw)
        require(encode(value) == raw and set(value) == set(ACQUIRE_INTENT_FIELDS)
                and value["run"] == manifest["run"] and value["role"] == role
                and value["production_admission"] == "HOLD",
                "R4G_R12_SESSION_UNKNOWN")
        if value["owner"] != owner:
            continue
        _require_parent_reserve(manifest["run"], path.name, value)
        taken = False
        for acquired in root.glob("acquisition-*.json"):
            item = json.loads(ops.read(acquired, limit=65536))
            if item.get("intent") == path.name:
                taken = True
                break
        if not taken:
            hits.append(path)
    require(len(hits) == 1, "R4G_R12_SESSION_UNKNOWN")
    return hits[0]


def _acquired_store(run):
    store = SESSION_ACQUIRED.get()
    require(store is not None and store["run"] == run, "R4G_R12_SESSION_UNKNOWN")
    return store


def record_parent_acquisition(manifest, record, binding, *, intent, source):
    """Parent memory+durable pin of one independently confirmed acquisition."""
    require(type(record) is dict and type(binding) is dict
            and source in ("parent", "ipc", "observe")
            and type(intent) is str and intent.startswith("connect-intent-"),
            "R4G_R12_SESSION_UNKNOWN")
    store = _acquired_store(manifest["run"])
    pid = record["pid"]
    require(pid not in store["items"], "R4G_R12_SESSION_REPLAY")
    item = {"record": dict(record), "proc_start": binding["proc_start"],
            "proc_parent": binding["proc_parent"],
            "postmaster_pid": binding["postmaster_pid"],
            "postmaster_start": binding["postmaster_start"],
            "namespace": binding["namespace"], "intent": intent,
            "source": source, "owner": record["owner_process"], "closed": False}
    root = session_ledger(manifest["run"])
    intent_path = root / intent
    require(intent_path.is_file() and not intent_path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    intent_raw = ops.read(intent_path, limit=65536)
    intent_value = json.loads(intent_raw)
    require(encode(intent_value) == intent_raw and set(intent_value) == set(ACQUIRE_INTENT_FIELDS)
            and intent_value["run"] == manifest["run"] and intent_value["role"] == record["role"]
            and intent_value["owner"] == record["owner_process"]
            and intent_value["production_admission"] == "HOLD",
            "R4G_R12_SESSION_UNKNOWN")
    require(registry_active(manifest["run"]), "R4G_R12_SESSION_UNKNOWN")
    durable = SESSION_DURABLE.get()
    require(durable is not None and durable["run"] == manifest["run"],
            "R4G_R12_SESSION_UNKNOWN")
    reserved = durable["reserved"].get(intent)
    require(reserved is not None and reserved.get("used") is False
            and reserved.get("role") == record["role"]
            and reserved.get("owner") == record["owner_process"],
            "R4G_R12_SESSION_UNKNOWN")
    _require_parent_reserve(manifest["run"], intent, intent_value)
    if intent not in durable["pins"]:
        require(False, "R4G_R12_SESSION_UNKNOWN")
    require(_revalidate_durable(durable["pins"][intent]) == intent_raw,
            "R4G_R12_SESSION_SEAL_DRIFT")
    path = root / ("acquisition-" + record["role"] + "-" + str(pid) + ".json")
    raw = encode({"run": manifest["run"], "role": record["role"], "pid": pid,
                  "owner": record["owner_process"], "intent": intent, "source": source,
                  "backend_start": record["backend_start"], "cluster": record["cluster"],
                  "generation": record["generation"], "proc_start": binding["proc_start"],
                  "proc_parent": binding["proc_parent"],
                  "postmaster_pid": binding["postmaster_pid"],
                  "postmaster_start": binding["postmaster_start"],
                  "namespace": binding["namespace"], "production_admission": "HOLD"})
    ops.once(path, raw)
    require(ops.read(path, limit=65536) == raw, "R4G_R12_SESSION_SEAL_DRIFT")
    durable["pins"][path.name] = _pin_durable(path)
    if intent in durable["reserved"]:
        durable["reserved"][intent]["used"] = True
    store["items"][pid] = item
    return item


def record_parent_closure(pid):
    store = SESSION_ACQUIRED.get()
    if store is None or pid not in store["items"]:
        return
    store["items"][pid]["closed"] = True


def load_connect_intents(run):
    root = session_ledger(run)
    require(root.is_dir(), "R4G_R12_SESSION_UNKNOWN")
    found = []
    for path in sorted(root.glob("connect-intent-*.json")):
        require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
        ops.private(path.lstat())
        raw = ops.read(path, limit=65536)
        value = json.loads(raw)
        require(encode(value) == raw and type(value) is dict
                and set(value) == set(ACQUIRE_INTENT_FIELDS)
                and value["run"] == run and value["role"] in DYNAMIC_ACQUIRE_ROLES
                and type(value["owner"]) is int and value["owner"] > 0
                and type(value["seq"]) is int and value["seq"] >= 0
                and value["production_admission"] == "HOLD"
                and path.name == "connect-intent-" + value["role"] + "-" + str(value["seq"]) + ".json",
                "R4G_R12_SESSION_UNKNOWN")
        if registry_active(run):
            _require_parent_reserve(run, path.name, value)
        found.append((path.name, value))
    return found


def expected_session_pids(manifest):
    """Handoff inventory, ACL/peer slots, and every parent-confirmed acquisition."""
    _inventory, pids = load_session_inventory(manifest)
    store = SESSION_ACQUIRED.get()
    require(store is not None and store["run"] == manifest["run"], "R4G_R12_SESSION_UNKNOWN")
    acquired = list(store["items"])
    require(len(acquired) == len(set(acquired)), "R4G_R12_SESSION_ALIAS")
    expected = list(pids)
    for pid in acquired:
        if pid not in expected:
            expected.append(pid)
    return expected


def _ledger_original_names(run):
    root = session_ledger(run)
    require(root.is_dir() and not root.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    intents, acquisitions, reserves = [], [], []
    for path in sorted(root.iterdir()):
        if path.name.startswith("connect-intent-") and path.name.endswith(".json"):
            intents.append(path.name)
        elif path.name.startswith("acquisition-") and path.name.endswith(".json"):
            acquisitions.append(path.name)
        elif path.name.startswith("connect-reserve-") and path.name.endswith(".json"):
            reserves.append(path.name)
    return intents, acquisitions, reserves


def ledger_inventory_pids(run):
    """Handoff and ACL/peer slot PIDs recorded in the durable inventory."""
    root = session_ledger(run)
    path = root / "role-inventory.json"
    if not os.path.lexists(path):
        return []
    require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    raw = ops.read(path, limit=65536)
    value = json.loads(raw)
    require(encode(value) == raw and type(value) is dict and type(value.get("sessions")) is dict
            and set(value["sessions"]) == set(HANDOFF_SESSION_ROLES)
            and value.get("run") == run and value.get("production_admission") == "HOLD",
            "R4G_R12_SESSION_UNKNOWN")
    pids = []
    for role, record in value["sessions"].items():
        require(type(record) is dict and record.get("role") == role
                and type(record.get("pid")) is int and record["pid"] > 0,
                "R4G_R12_SESSION_UNKNOWN")
        pids.append(record["pid"])
    for role in ACL_SLOT_ROLES:
        for extra in sorted(root.glob("role-inventory-" + role + "-*.json")):
            if extra.name.endswith(".pin.json"):
                continue
            require(extra.is_file() and not extra.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
            slot_raw = ops.read(extra, limit=65536)
            slot = json.loads(slot_raw)
            require(encode(slot) == slot_raw and type(slot) is dict and slot.get("role") == role
                    and type(slot.get("pid")) is int and slot["pid"] > 0
                    and extra.name == "role-inventory-" + role + "-" + str(slot["pid"]) + ".json",
                    "R4G_R12_SESSION_UNKNOWN")
            pids.append(slot["pid"])
    require(len(pids) == len(set(pids)), "R4G_R12_SESSION_ALIAS")
    return pids


def audit_ledger_acquisition_set(run):
    """Archive and completion re-audit the exact reserve/intent/acquisition set."""
    require(ops.hex64(run) and registry_active(run), "R4G_R12_SESSION_UNKNOWN")
    root = session_ledger(run)
    require((root / SESSION_MANIFEST).is_file(), "R4G_R12_SESSION_UNKNOWN")
    intents = load_connect_intents(run)
    intent_names, acquisition_names, reserve_names = _ledger_original_names(run)
    require(intent_names == [name for name, _intent in intents], "R4G_R12_SESSION_UNKNOWN")
    expected_reserves = sorted(
        "connect-reserve-" + intent["role"] + "-" + str(intent["seq"]) + ".json"
        for _name, intent in intents)
    require(reserve_names == expected_reserves, "R4G_R12_SESSION_UNKNOWN")
    acquired = {}
    used_intents = set()
    for name in acquisition_names:
        path = root / name
        require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
        raw = ops.read(path, limit=65536)
        value = json.loads(raw)
        require(encode(value) == raw and set(value) == set(ACQUISITION_FIELDS)
                and value["run"] == run and value["production_admission"] == "HOLD"
                and type(value["pid"]) is int and value["pid"] > 0
                and name == "acquisition-" + value["role"] + "-" + str(value["pid"]) + ".json"
                and value["pid"] not in acquired and value["intent"] not in used_intents,
                "R4G_R12_SESSION_UNKNOWN")
        intent_path = root / value["intent"]
        require(intent_path.is_file() and not intent_path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
        intent = json.loads(ops.read(intent_path, limit=65536))
        require(intent.get("role") == value["role"] and intent.get("owner") == value["owner"]
                and intent.get("run") == run, "R4G_R12_SESSION_UNKNOWN")
        _require_parent_reserve(run, value["intent"], intent)
        acquired[value["pid"]] = value
        used_intents.add(value["intent"])
    require(used_intents == set(intent_names) and len(acquired) == len(intent_names),
            "R4G_R12_SESSION_UNKNOWN")
    inventory = ledger_inventory_pids(run)
    require(set(inventory) <= set(acquired), "R4G_R12_SESSION_UNKNOWN")
    final = root / "session-final.json"
    if os.path.lexists(final):
        require(final.is_file() and not final.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
        final_raw = ops.read(final, limit=65536)
        final_value = json.loads(final_raw)
        require(encode(final_value) == final_raw and type(final_value) is dict
                and final_value.get("run") == run
                and final_value.get("contract") == SESSION_CONTRACT
                and type(final_value.get("expected_pids")) is list
                and type(final_value.get("acquisitions")) is list,
                "R4G_R12_SESSION_SEAL_DRIFT")
        expected = final_value["expected_pids"]
        final_pids = [item.get("pid") for item in final_value["acquisitions"]
                      if type(item) is dict]
        require(len(expected) == len(set(expected)) and set(expected) == set(acquired)
                and len(final_pids) == len(set(final_pids)) and set(final_pids) == set(acquired)
                and set(inventory) <= set(expected),
                "R4G_R12_SESSION_UNKNOWN")
    return acquired


def require_complete_session_set(manifest):
    """Intent, acquisition, kernel bind and closure must be one exact set."""
    expected = expected_session_pids(manifest)
    store = SESSION_ACQUIRED.get()
    require(store is not None and store["run"] == manifest["run"], "R4G_R12_SESSION_UNKNOWN")
    durable = SESSION_DURABLE.get()
    require(durable is not None and durable["run"] == manifest["run"], "R4G_R12_SESSION_UNKNOWN")
    inventory, inventory_pids = load_session_inventory(manifest)
    require(set(inventory_pids) <= set(store["items"])
            and set(store["items"]) == set(expected),
            "R4G_R12_SESSION_UNKNOWN")
    audit_ledger_acquisition_set(manifest["run"])
    intents = load_connect_intents(manifest["run"])
    intent_names, acquisition_names, reserve_names = _ledger_original_names(manifest["run"])
    require(intent_names == [name for name, _intent in intents], "R4G_R12_SESSION_UNKNOWN")
    expected_reserves = sorted(
        "connect-reserve-" + intent["role"] + "-" + str(intent["seq"]) + ".json"
        for _name, intent in intents)
    require(reserve_names == expected_reserves, "R4G_R12_SESSION_UNKNOWN")
    matched = []
    for name, intent in intents:
        hits = [pid for pid, item in store["items"].items()
                if item["intent"] == name and item["record"]["role"] == intent["role"]
                and item["owner"] == intent["owner"]]
        require(len(hits) == 1, "R4G_R12_SESSION_UNKNOWN")
        _require_parent_reserve(manifest["run"], name, intent)
        pin = durable["pins"].get(name)
        require(pin is not None, "R4G_R12_SESSION_UNKNOWN")
        raw = _revalidate_durable(pin)
        value = json.loads(raw)
        require(value == intent and value["owner"] == store["items"][hits[0]]["owner"],
                "R4G_R12_SESSION_SEAL_DRIFT")
        matched.append(name)
    require(len(matched) == len(intents) == len(store["items"]), "R4G_R12_SESSION_UNKNOWN")
    expected_acquisitions = sorted(
        "acquisition-" + item["record"]["role"] + "-" + str(pid) + ".json"
        for pid, item in store["items"].items())
    require(acquisition_names == expected_acquisitions, "R4G_R12_SESSION_UNKNOWN")
    root = session_ledger(manifest["run"])
    for pid, item in store["items"].items():
        require(item["intent"] in {name for name, _intent in intents},
                "R4G_R12_SESSION_UNKNOWN")
        require(item.get("closed") is True, "R4G_R12_SESSION_UNREAPED")
        name = "acquisition-" + item["record"]["role"] + "-" + str(pid) + ".json"
        pin = durable["pins"].get(name)
        require(pin is not None, "R4G_R12_SESSION_UNKNOWN")
        raw = _revalidate_durable(pin)
        value = json.loads(raw)
        require(encode(value) == raw and set(value) == set(ACQUISITION_FIELDS)
                and value["pid"] == pid and value["role"] == item["record"]["role"]
                and value["owner"] == item["owner"] == item["record"]["owner_process"]
                and value["intent"] == item["intent"]
                and value["backend_start"] == item["record"]["backend_start"]
                and value["cluster"] == item["record"]["cluster"]
                and value["generation"] == item["record"]["generation"]
                and value["proc_start"] == item["proc_start"]
                and value["proc_parent"] == item["proc_parent"]
                and value["postmaster_pid"] == item["postmaster_pid"]
                and value["postmaster_start"] == item["postmaster_start"]
                and value["namespace"] == item["namespace"]
                and value["production_admission"] == "HOLD",
                "R4G_R12_SESSION_SEAL_DRIFT")
        require((root / name).is_file(), "R4G_R12_SESSION_UNKNOWN")
    kernel = SESSION_KERNEL.get() or {}
    require(set(kernel) == set(expected) and len(kernel) == len(expected),
            "R4G_R12_SESSION_UNKNOWN")
    closures = list((SESSION_FINAL.get() or {}).get("closures") or SESSION_CLOSURES.get() or [])
    closed = [item.get("pid") for item in closures]
    require(len(closed) == len(set(closed)) and set(closed) == set(expected)
            and len(closed) == len(expected), "R4G_R12_SESSION_UNKNOWN")
    inventory, _pids = load_session_inventory(manifest)
    for receipt in closures:
        pid = receipt.get("pid")
        binding = kernel.get(pid)
        require(binding is not None and binding.get("closed") is True
                and binding.get("owner") == os.getpid(), "R4G_R12_PIDFD")
        require(type(receipt) is dict and set(receipt) == set(CLOSURE_FIELDS)
                and receipt["exited"] is True and receipt["production_admission"] == "HOLD"
                and receipt["role"] == binding.get("role")
                and receipt["backend_start"] == binding.get("backend_start")
                and receipt["cluster"] == binding.get("cluster")
                and receipt["generation"] == binding.get("generation")
                and receipt["owner_process"] == binding.get("owner_process")
                and receipt["proc_start"] == binding.get("proc_start")
                and receipt["proc_parent"] == binding.get("proc_parent")
                and receipt["postmaster_pid"] == binding.get("postmaster_pid")
                and receipt["postmaster_start"] == binding.get("postmaster_start")
                and receipt["namespace"] == binding.get("namespace"),
                "R4G_R12_SESSION_SEAL_DRIFT")
        acquired = store["items"].get(pid)
        if acquired is not None:
            require(receipt["role"] == acquired["record"]["role"]
                    and receipt["backend_start"] == acquired["record"]["backend_start"]
                    and receipt["generation"] == acquired["record"]["generation"]
                    and receipt["owner_process"] == acquired["owner"]
                    and receipt["proc_start"] == acquired["proc_start"]
                    and receipt["namespace"] == acquired["namespace"],
                    "R4G_R12_SESSION_SEAL_DRIFT")
        else:
            slot = inventory["sessions"].get(receipt["role"])
            if slot is None or slot.get("pid") != pid:
                slot = inventory["slots"].get(receipt["role"] + ":" + str(pid))
            require(slot is not None and slot["generation"] == receipt["generation"]
                    and slot["owner_process"] == receipt["owner_process"]
                    and slot["pid"] == pid,
                    "R4G_R12_SESSION_SEAL_DRIFT")
    return expected


def publish_session_final(manifest):
    """Bind the frozen final set into an independent archive and read it back."""
    final = SESSION_FINAL.get()
    require(final is not None and final["run"] == manifest["run"], "R4G_R12_SESSION_UNKNOWN")
    expected = require_complete_session_set(manifest)
    root = session_ledger(manifest["run"])
    path = root / "session-final.json"
    require(not os.path.lexists(path), "R4G_R12_SESSION_REPLAY")
    slots = []
    for (role, pid), item in sorted(final["slots"].items()):
        slots.append({"role": role, "pid": pid, "digest": item["digest"],
                      "signature": list(item["signature"]),
                      "inode": list(item["inode"]),
                      "owner_process": item["record"]["owner_process"]})
    store = SESSION_ACQUIRED.get()
    acquisitions = []
    for pid, item in sorted(store["items"].items()):
        acquisitions.append({"role": item["record"]["role"], "pid": pid,
                             "owner": item["owner"], "intent": item["intent"],
                             "source": item["source"], "proc_start": item["proc_start"],
                             "postmaster_pid": item["postmaster_pid"],
                             "namespace": item["namespace"]})
    closures = sorted(final["closures"], key=lambda item: item["pid"])
    require({item["pid"] for item in closures} == set(expected)
            and len(closures) == len(expected), "R4G_R12_SESSION_UNKNOWN")
    value = {"contract": SESSION_CONTRACT, "run": manifest["run"],
             "handoff_digest": final["handoff_digest"],
             "handoff_nonce": final["handoff_nonce"],
             "records_digest": final["records_digest"],
             "records_inode": list(final["records_inode"]),
             "slots": slots, "acquisitions": acquisitions, "closures": closures,
             "expected_pids": expected,
             "cluster": final["cluster"], "generation": final["generation"],
             "production_admission": "HOLD"}
    raw = encode(value)
    ops.once(path, raw)
    require(ops.read(path, limit=65536) == raw, "R4G_R12_SESSION_SEAL_DRIFT")
    durable = _durable(manifest["run"])
    durable["pins"][path.name] = _pin_durable(path)
    durable["final"] = {"digest": ops.digest(raw), "inode": list(_inode(path)), "path": str(path)}
    manifest_path = root / SESSION_MANIFEST
    require(manifest_path.is_file() and not manifest_path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    marker_raw = ops.read(root / REGISTRY_MARKER, limit=65536)
    sealed = encode({"contract": SESSION_CONTRACT, "run": manifest["run"],
                     "marker_digest": ops.digest(marker_raw),
                     "session_final_digest": ops.digest(raw),
                     "session_final_inode": list(_inode(path)),
                     "production_admission": "HOLD"})
    fd, tmp = tempfile.mkstemp(prefix=".session-manifest.", dir=str(root))
    try:
        os.write(fd, sealed)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, manifest_path)
    ops.sync(root)
    require(ops.read(manifest_path, limit=65536) == sealed, "R4G_R12_SESSION_SEAL_DRIFT")
    old_pin = durable["pins"].get(SESSION_MANIFEST)
    if old_pin is not None:
        os.close(old_pin["fd"])
    durable["pins"][SESSION_MANIFEST] = _pin_durable(manifest_path)
    return dict(durable["final"])


def session_original_inventory(manifest):
    """Canonical inventory of every durable intent, acquisition and closure original."""
    require_complete_session_set(manifest)
    root = session_ledger(manifest["run"])
    durable = _durable(manifest["run"])
    files = {}
    for name in sorted(durable["pins"]):
        raw = _revalidate_durable(durable["pins"][name])
        files[name] = {"digest": ops.digest(raw), "inode": list(_inode(root / name)),
                       "owner": durable["pins"][name]["owner"],
                       "nlink": durable["pins"][name]["nlink"]}
    final = root / "session-final.json"
    require(final.is_file() and "session-final.json" in files, "R4G_R12_SESSION_UNKNOWN")
    return {"contract": SESSION_CONTRACT, "run": manifest["run"], "files": files,
            "session_final_digest": files["session-final.json"]["digest"],
            "session_final_inode": files["session-final.json"]["inode"],
            "production_admission": "HOLD"}


def publish_session_originals(manifest, observer):
    """Copy session-final and the original inventory into the independent observer set."""
    inventory = session_original_inventory(manifest)
    root = session_ledger(manifest["run"])
    final_raw = ops.read(root / "session-final.json", limit=65536)
    require(observer.is_dir() and not observer.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    ops.once(observer / "session-final.json", final_raw)
    ops.once(observer / "session-originals.json", encode(inventory))
    require(ops.read(observer / "session-final.json", limit=65536) == final_raw
            and ops.read(observer / "session-originals.json", limit=65536) == encode(inventory),
            "R4G_R12_SESSION_SEAL_DRIFT")
    return inventory


def require_live_session_originals(run, independent):
    """Fixed entry, archive and completion never accept a registry-inactive run."""
    require_session_contract(run, live=True)
    inventory = verify_session_originals(run, independent)
    require(inventory is not None, "R4G_R12_SESSION_UNKNOWN")
    return inventory


def verify_session_originals(run, independent):
    """Archive and completion accept session originals only with the ledger copies."""
    root = session_ledger(run)
    final = root / "session-final.json"
    present = type(independent) is dict and (
        "session-final.json" in independent or "session-originals.json" in independent)
    marked = registry_active(run) or os.path.lexists(root / SESSION_MANIFEST)
    if not present and not os.path.lexists(final):
        require(not marked, "R4G_R12_SESSION_UNKNOWN")
        return None
    require(present and os.path.lexists(final), "R4G_R12_SESSION_UNKNOWN")
    require_session_contract(run, live=True)
    audit_ledger_acquisition_set(run)
    raw = ops.read(final, limit=65536)
    require(independent.get("session-final.json") == raw, "R4G_R12_SESSION_SEAL_DRIFT")
    inventory_raw = independent.get("session-originals.json")
    require(type(inventory_raw) is bytes, "R4G_R12_SESSION_UNKNOWN")
    inventory = json.loads(inventory_raw)
    require(encode(inventory) == inventory_raw and inventory.get("run") == run
            and inventory.get("contract") == SESSION_CONTRACT
            and inventory.get("production_admission") == "HOLD"
            and inventory.get("session_final_digest") == ops.digest(raw)
            and inventory.get("session_final_inode") == list(_inode(final)),
            "R4G_R12_SESSION_SEAL_DRIFT")
    files = inventory.get("files")
    require(type(files) is dict and "session-final.json" in files, "R4G_R12_SESSION_UNKNOWN")
    intent_names, acquisition_names, reserve_names = _ledger_original_names(run)
    require(set(files) == (set(intent_names) | set(acquisition_names) | set(reserve_names)
                           | {"session-final.json", REGISTRY_MARKER, SESSION_MANIFEST}),
            "R4G_R12_SESSION_UNKNOWN")
    for name, item in files.items():
        path = root / name
        current = ops.read(path, limit=65536)
        require(type(item) is dict and item.get("digest") == ops.digest(current)
                and item.get("inode") == list(_inode(path))
                and item.get("nlink") == 1 and path.lstat().st_nlink == 1
                and path.lstat().st_uid == item.get("owner"),
                "R4G_R12_SESSION_SEAL_DRIFT")
    return inventory


def readback_session_final(manifest, published):
    """Completion may proceed only after the published digest and inode still match."""
    require(type(published) is dict and ops.hex64(published.get("digest"))
            and type(published.get("inode")) is list and len(published["inode"]) == 3,
            "R4G_R12_SESSION_UNKNOWN")
    path = session_ledger(manifest["run"]) / "session-final.json"
    require(published.get("path") == str(path) and path.is_file() and not path.is_symlink(),
            "R4G_R12_SESSION_UNKNOWN")
    raw = ops.read(path, limit=65536)
    require(ops.digest(raw) == published["digest"] and list(_inode(path)) == published["inode"],
            "R4G_R12_SESSION_SEAL_DRIFT")
    value = json.loads(raw)
    require(encode(value) == raw and value.get("run") == manifest["run"]
            and value.get("contract") == SESSION_CONTRACT
            and value.get("production_admission") == "HOLD",
            "R4G_R12_SESSION_SEAL_DRIFT")
    durable = _durable(manifest["run"])
    pin = durable["pins"].get("session-final.json")
    require(pin is not None and durable.get("final") == published, "R4G_R12_SESSION_SEAL_DRIFT")
    require(_revalidate_durable(pin) == raw, "R4G_R12_SESSION_SEAL_DRIFT")
    require_complete_session_set(manifest)
    return value


def bind_session_handoff(manifest, digest, nonce):
    """Child binds the parent-published handoff digest. File pair is not proof."""
    require(ops.hex64(manifest.get("run")) and ops.hex64(digest)
            and type(nonce) is str and len(nonce) == 32, "R4G_R12_SESSION_UNKNOWN")
    require(SESSION_HANDOFF.get() is None, "R4G_R12_SESSION_REPLAY")
    return SESSION_HANDOFF.set({"run": manifest["run"], "digest": digest, "nonce": nonce})


def _slot_names(role, pid):
    require(role in ACL_SLOT_ROLES and type(pid) is int and pid > 0, "R4G_R12_SESSION_UNKNOWN")
    stem = "role-inventory-" + role + "-" + str(pid)
    return stem + ".json", stem + ".pin.json"


def _open_pin(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(fd)
    live = path.lstat()
    require((info.st_dev, info.st_ino, info.st_nlink) == (live.st_dev, live.st_ino, 1),
            "R4G_R12_SESSION_SEAL_DRIFT")
    return fd, list(_session_sig(path)), ops.digest(ops.read(path, limit=65536))


def seal_session_inventory(manifest):
    """Exclusive parent seal. Replacement after seal is HOLD."""
    registry = SESSION_REGISTRY.get()
    require(registry is not None and registry["run"] == manifest["run"]
            and SESSION_SEAL.get() is None, "R4G_R12_SESSION_UNKNOWN")
    require(set(registry["sessions"]) >= set(HANDOFF_SESSION_ROLES)
            and "acl" not in registry["sessions"],
            "R4G_R12_SESSION_UNKNOWN")
    root = session_ledger(manifest["run"])
    require(root.is_dir(), "R4G_R12_SESSION_UNKNOWN")
    ops.private(root.lstat(), True)
    path = root / "role-inventory.json"
    seal_path = root / "role-inventory.seal"
    require(not os.path.lexists(path) and not os.path.lexists(seal_path),
            "R4G_R12_SESSION_REPLAY")
    nonce = os.urandom(16).hex()
    value = {"run": manifest["run"], "sessions": {role: registry["sessions"][role]
             for role in sorted(registry["sessions"])},
             "cluster": registry["cluster"], "generation": registry["generation"],
             "nonce": nonce, "production_admission": "HOLD"}
    raw = encode(value)
    ops.once(path, raw)
    fd, signature, digest = _open_pin(path)
    seal = {"run": manifest["run"], "digest": digest, "signature": signature,
            "nonce": nonce, "production_admission": "HOLD"}
    ops.once(seal_path, encode(seal))
    token = SESSION_SEAL.set({"path": str(path), "digest": digest,
                              "signature": tuple(signature), "value": value,
                              "nonce": nonce, "fd": fd, "slots": {},
                              "records_fd": None, "records_digest": None})
    return value, token


def append_owned_slot(manifest, record):
    """Durable per-PID ACL/peer slot. A later phase never overwrites an earlier pin."""
    pin = SESSION_SEAL.get()
    require(pin is not None, "R4G_R12_SESSION_UNKNOWN")
    require(pin.get("records_digest") is None, "R4G_R12_SESSION_SEALED")
    _validate_session_record(record["role"], record, cluster=pin["value"]["cluster"],
                             generation=pin["value"]["generation"])
    require(record["role"] in ACL_SLOT_ROLES, "R4G_R12_SESSION_UNKNOWN")
    existing = [item["pid"] for item in pin["value"]["sessions"].values()]
    existing.extend(item["record"]["pid"] for item in pin["slots"].values())
    require(record["pid"] not in existing, "R4G_R12_SESSION_ALIAS")
    root = session_ledger(manifest["run"])
    rec_name, pin_name = _slot_names(record["role"], record["pid"])
    path, pin_path = root / rec_name, root / pin_name
    require(not os.path.lexists(path) and not os.path.lexists(pin_path),
            "R4G_R12_SESSION_REPLAY")
    raw = encode(record)
    ops.once(path, raw)
    fd, signature, digest = _open_pin(path)
    pin_value = {"role": record["role"], "pid": record["pid"], "digest": digest,
                 "signature": signature, "owner_process": record["owner_process"],
                 "cluster": record["cluster"], "generation": record["generation"],
                 "production_admission": "HOLD"}
    ops.once(pin_path, encode(pin_value))
    pin_fd, _, _ = _open_pin(pin_path)
    pin["slots"][(record["role"], record["pid"])] = {
        "record": dict(record), "path": str(path), "pin_path": str(pin_path),
        "digest": digest, "signature": tuple(signature), "fd": fd, "pin_fd": pin_fd}
    return record


def append_acl_session(manifest, record):
    """ACL backends appear after the handoff seal; each phase is exclusive."""
    require(record.get("role") == "acl", "R4G_R12_SESSION_UNKNOWN")
    return append_owned_slot(manifest, record)


def append_peer_session(manifest, record):
    """Checker-observed peer backends are pinned independently of the handoff peer."""
    require(record.get("role") == "peer", "R4G_R12_SESSION_UNKNOWN")
    return append_owned_slot(manifest, record)


def seal_session_records(manifest):
    """Final exact ACL/peer record set. Missing or extra slots are HOLD."""
    pin = SESSION_SEAL.get()
    require(pin is not None and pin["value"]["run"] == manifest["run"]
            and pin.get("records_digest") is None, "R4G_R12_SESSION_UNKNOWN")
    root = session_ledger(manifest["run"])
    path = root / "role-inventory.records.seal"
    require(not os.path.lexists(path), "R4G_R12_SESSION_REPLAY")
    records = []
    for (role, pid), item in sorted(pin["slots"].items()):
        live = Path(item["path"])
        held = os.fstat(item["fd"])
        require(live.is_file() and not live.is_symlink()
                and (held.st_dev, held.st_ino, held.st_nlink) ==
                (live.lstat().st_dev, live.lstat().st_ino, 1)
                and ops.digest(ops.read(live, limit=65536)) == item["digest"]
                and tuple(item["signature"]) == _session_sig(live),
                "R4G_R12_SESSION_SEAL_DRIFT")
        records.append({"role": role, "pid": pid, "digest": item["digest"],
                        "signature": list(item["signature"]),
                        "owner_process": item["record"]["owner_process"]})
    value = {"run": manifest["run"], "cluster": pin["value"]["cluster"],
             "generation": pin["value"]["generation"],
             "handoff_digest": pin["digest"], "records": records,
             "production_admission": "HOLD"}
    raw = encode(value)
    ops.once(path, raw)
    fd, _, digest = _open_pin(path)
    pin["records_fd"] = fd
    pin["records_digest"] = digest
    freeze_session_final(manifest)
    return value


def _require_slot_file(path, expected_digest, expected_sig, memory_fd=None):
    require(path.is_file() and not path.is_symlink(), "R4G_R12_SESSION_UNKNOWN")
    ops.private(path.lstat())
    raw = ops.read(path, limit=65536)
    require(ops.digest(raw) == expected_digest and tuple(expected_sig) == _session_sig(path),
            "R4G_R12_SESSION_SEAL_DRIFT")
    if memory_fd is not None:
        held = os.fstat(memory_fd)
        live = path.lstat()
        require((held.st_dev, held.st_ino, held.st_nlink) == (live.st_dev, live.st_ino, 1),
                "R4G_R12_SESSION_SEAL_DRIFT")
    return raw


def load_session_inventory(manifest):
    """Sealed inventory only. Missing, unsigned, replaced, or stale is HOLD."""
    root = session_ledger(manifest["run"])
    path = root / "role-inventory.json"
    seal_path = root / "role-inventory.seal"
    require(root.is_dir() and path.is_file() and seal_path.is_file()
            and not path.is_symlink() and not seal_path.is_symlink(),
            "R4G_R12_SESSION_UNKNOWN")
    ops.private(root.lstat(), True)
    ops.private(path.lstat())
    ops.private(seal_path.lstat())
    raw = ops.read(path, limit=65536)
    seal_raw = ops.read(seal_path, limit=65536)
    value = json.loads(raw)
    seal = json.loads(seal_raw)
    require(encode(value) == raw and encode(seal) == seal_raw
            and type(value) is dict and type(seal) is dict
            and set(value) == {"run", "sessions", "cluster", "generation",
                               "nonce", "production_admission"}
            and set(seal) == {"run", "digest", "signature", "nonce",
                              "production_admission"}
            and value["run"] == seal["run"] == manifest["run"]
            and value["production_admission"] == seal["production_admission"] == "HOLD"
            and type(value["nonce"]) is str and value["nonce"] == seal["nonce"]
            and len(value["nonce"]) == 32
            and ops.digest(raw) == seal["digest"]
            and type(seal["signature"]) is list
            and tuple(seal["signature"]) == _session_sig(path)
            and type(value["sessions"]) is dict
            and set(value["sessions"]) == set(HANDOFF_SESSION_ROLES)
            and value["cluster"] == manifest["cluster"]
            and ops.hex64(value["generation"]),
            "R4G_R12_SESSION_UNKNOWN")
    memory = SESSION_SEAL.get()
    handoff = SESSION_HANDOFF.get()
    final = SESSION_FINAL.get()
    if memory is not None:
        require(memory["digest"] == seal["digest"]
                and memory["signature"] == tuple(seal["signature"])
                and memory["path"] == str(path) and memory["nonce"] == seal["nonce"],
                "R4G_R12_SESSION_SEAL_DRIFT")
        held = os.fstat(memory["fd"])
        live = path.lstat()
        require((held.st_dev, held.st_ino, held.st_nlink) == (live.st_dev, live.st_ino, 1),
                "R4G_R12_SESSION_SEAL_DRIFT")
    elif final is not None:
        require(final["run"] == manifest["run"]
                and final["handoff_digest"] == seal["digest"]
                and final["handoff_nonce"] == seal["nonce"]
                and final["handoff_signature"] == tuple(seal["signature"])
                and final["handoff_path"] == str(path)
                and final["handoff_inode"] == _inode(path),
                "R4G_R12_SESSION_SEAL_DRIFT")
    else:
        require(handoff is not None and handoff["run"] == manifest["run"]
                and handoff["digest"] == seal["digest"] and handoff["nonce"] == seal["nonce"],
                "R4G_R12_SESSION_SEAL_DRIFT")
    pids = []
    owners = []
    for role, record in value["sessions"].items():
        _validate_session_record(role, record, cluster=value["cluster"],
                                 generation=value["generation"])
        pids.append(record["pid"])
        owners.append((role, record["owner_process"]))
    require(len(set(pids)) == len(pids), "R4G_R12_SESSION_ALIAS")
    found = {}
    for role in ACL_SLOT_ROLES:
        for extra in sorted(root.glob("role-inventory-" + role + "-*.json")):
            if extra.name.endswith(".pin.json"):
                continue
            extra_raw = ops.read(extra, limit=65536)
            record = json.loads(extra_raw)
            require(encode(record) == extra_raw, "R4G_R12_SESSION_UNKNOWN")
            _validate_session_record(role, record, cluster=value["cluster"],
                                     generation=value["generation"])
            rec_name, pin_name = _slot_names(role, record["pid"])
            require(extra.name == rec_name, "R4G_R12_SESSION_UNKNOWN")
            pin_path = root / pin_name
            require(pin_path.is_file() and not pin_path.is_symlink(),
                    "R4G_R12_SESSION_UNKNOWN")
            pin_raw = ops.read(pin_path, limit=65536)
            pin_value = json.loads(pin_raw)
            require(encode(pin_value) == pin_raw
                    and set(pin_value) == {"role", "pid", "digest", "signature",
                                           "owner_process", "cluster", "generation",
                                           "production_admission"}
                    and pin_value["role"] == role and pin_value["pid"] == record["pid"]
                    and pin_value["owner_process"] == record["owner_process"]
                    and pin_value["cluster"] == value["cluster"]
                    and pin_value["generation"] == value["generation"]
                    and pin_value["production_admission"] == "HOLD"
                    and pin_value["digest"] == ops.digest(extra_raw)
                    and type(pin_value["signature"]) is list
                    and tuple(pin_value["signature"]) == _session_sig(extra),
                    "R4G_R12_SESSION_SEAL_DRIFT")
            require(record["pid"] not in pids, "R4G_R12_SESSION_ALIAS")
            found[(role, record["pid"])] = record
            pids.append(record["pid"])
        for pin_file in sorted(root.glob("role-inventory-" + role + "-*.pin.json")):
            pid_text = pin_file.name[len("role-inventory-" + role + "-"):-len(".pin.json")]
            require(pid_text.isdigit() and (role, int(pid_text)) in found,
                    "R4G_R12_SESSION_UNKNOWN")
    memory_slots = {} if memory is None else memory.get("slots", {})
    if memory is not None:
        require(set(memory_slots) == set(found), "R4G_R12_SESSION_SEAL_DRIFT")
        for key, item in memory_slots.items():
            _require_slot_file(Path(item["path"]), item["digest"], item["signature"], item["fd"])
    elif final is not None:
        require(set(final["slots"]) == set(found), "R4G_R12_SESSION_SEAL_DRIFT")
        for key, item in final["slots"].items():
            slot_path = Path(item["path"])
            _require_slot_file(slot_path, item["digest"], item["signature"])
            require(_inode(slot_path) == item["inode"]
                    and _inode(Path(item["pin_path"])) == item["pin_inode"]
                    and ops.digest(ops.read(Path(item["pin_path"]), limit=65536))
                    == item["pin_digest"],
                    "R4G_R12_SESSION_SEAL_DRIFT")
    records_path = root / "role-inventory.records.seal"
    require_records = (final is not None
                       or (memory is None and handoff is not None)
                       or (memory is not None and memory.get("records_digest") is not None))
    if os.path.lexists(records_path):
        require(records_path.is_file() and not records_path.is_symlink(),
                "R4G_R12_SESSION_UNKNOWN")
        records_raw = ops.read(records_path, limit=65536)
        sealed = json.loads(records_raw)
        require(encode(sealed) == records_raw
                and set(sealed) == {"run", "cluster", "generation", "handoff_digest",
                                    "records", "production_admission"}
                and sealed["run"] == manifest["run"]
                and sealed["cluster"] == value["cluster"]
                and sealed["generation"] == value["generation"]
                and sealed["handoff_digest"] == seal["digest"]
                and sealed["production_admission"] == "HOLD"
                and type(sealed["records"]) is list,
                "R4G_R12_SESSION_UNKNOWN")
        expected = {(item["role"], item["pid"]) for item in sealed["records"]}
        require(expected == set(found) and len(expected) == len(sealed["records"]),
                "R4G_R12_SESSION_SEAL_DRIFT")
        for item in sealed["records"]:
            record = found[(item["role"], item["pid"])]
            rec_name, _ = _slot_names(item["role"], item["pid"])
            require(item["digest"] == ops.digest(encode(record))
                    and tuple(item["signature"]) == _session_sig(root / rec_name)
                    and item["owner_process"] == record["owner_process"],
                    "R4G_R12_SESSION_SEAL_DRIFT")
        if memory is not None and memory.get("records_fd") is not None:
            held = os.fstat(memory["records_fd"])
            live = records_path.lstat()
            require((held.st_dev, held.st_ino, held.st_nlink) == (live.st_dev, live.st_ino, 1)
                    and memory.get("records_digest") == ops.digest(records_raw),
                    "R4G_R12_SESSION_SEAL_DRIFT")
        if final is not None:
            require(final["records_digest"] == ops.digest(records_raw)
                    and final["records_signature"] == tuple(_session_sig(records_path))
                    and final["records_inode"] == _inode(records_path),
                    "R4G_R12_SESSION_SEAL_DRIFT")
    else:
        require(not require_records, "R4G_R12_SESSION_UNKNOWN")
        if found:
            require(memory is not None, "R4G_R12_SESSION_UNKNOWN")
    require(ops.read(path, limit=65536) == raw and _session_sig(path) == tuple(seal["signature"]),
            "R4G_R12_SESSION_SEAL_DRIFT")
    value["slots"] = {role + ":" + str(pid): found[(role, pid)] for role, pid in found}
    if found:
        last_acl = [found[key] for key in found if key[0] == "acl"]
        if last_acl:
            value["sessions"]["acl"] = last_acl[-1]
    value["roles"] = {role: value["sessions"][role]["pid"] for role in value["sessions"]}
    return value, pids


def current_pid_namespace():
    try:
        value = os.readlink("/proc/self/ns/pid")
    except OSError:
        require(False, "R4G_R12_PID_NAMESPACE")
    require(type(value) is str and value.startswith("pid:[") and value.endswith("]"),
            "R4G_R12_PID_NAMESPACE")
    return value


def proc_backend_facts(pid, *, expected_ns=None):
    """Cross-bind a live kernel PID in the same isolated PID namespace."""
    require(type(pid) is int and pid > 0, "R4G_R12_SESSION_UNKNOWN")
    self_ns = current_pid_namespace()
    if expected_ns is not None:
        require(self_ns == expected_ns, "R4G_R12_PID_NAMESPACE")
    try:
        raw = Path("/proc/" + str(pid) + "/stat").read_text()
        status = Path("/proc/" + str(pid) + "/status").read_text()
        pid_ns = os.readlink("/proc/" + str(pid) + "/ns/pid")
    except OSError:
        require(False, "R4G_R12_PID_NAMESPACE")
    require(pid_ns == self_ns, "R4G_R12_PID_NAMESPACE")
    fields = raw.rsplit(")", 1)[-1].split()
    require(len(fields) > 19 and fields[19].isdigit(), "R4G_R12_PID_START")
    parents = [line.split(":", 1)[1].strip() for line in status.splitlines()
               if line.startswith("PPid:")]
    require(len(parents) == 1 and parents[0].isdigit() and int(parents[0]) > 0,
            "R4G_R12_PID_PARENT")
    return {"pid": pid, "start": fields[19], "parent": int(parents[0]), "namespace": pid_ns}


def observe_postmaster(*, expected_ns=None):
    """Bind the live postmaster identity from the isolated data directory."""
    path = Path(lab.DATA) / "postmaster.pid"
    try:
        raw = path.read_text()
    except OSError:
        require(False, "R4G_R12_POSTMASTER")
    lines = raw.splitlines()
    require(bool(lines) and lines[0].isdigit() and int(lines[0]) > 0, "R4G_R12_POSTMASTER")
    pid = int(lines[0])
    facts = proc_backend_facts(pid, expected_ns=expected_ns)
    try:
        again_raw = path.read_text()
    except OSError:
        require(False, "R4G_R12_POSTMASTER")
    again_lines = again_raw.splitlines()
    require(bool(again_lines) and again_lines[0] == lines[0], "R4G_R12_POSTMASTER")
    again = proc_backend_facts(pid, expected_ns=facts["namespace"])
    require(again == facts, "R4G_R12_POSTMASTER")
    return {"pid": pid, "start": facts["start"], "parent": facts["parent"],
            "namespace": facts["namespace"]}


def kernel_backend_gone(pid, start, namespace):
    """True only for a confirmed exit or PID reuse. Unknown /proc is HOLD."""
    require(type(pid) is int and pid > 0 and type(start) is str and start.isdigit()
            and type(namespace) is str, "R4G_R12_SESSION_UNKNOWN")
    require(current_pid_namespace() == namespace, "R4G_R12_PID_NAMESPACE")
    proc = Path("/proc/" + str(pid))
    try:
        raw = (proc / "stat").read_text()
        pid_ns = os.readlink(str(proc / "ns" / "pid"))
    except FileNotFoundError:
        return True
    except OSError:
        require(False, "R4G_R12_SESSION_UNKNOWN")
    require(pid_ns == namespace and ")" in raw, "R4G_R12_SESSION_UNKNOWN")
    fields = raw.rsplit(")", 1)[-1].split()
    require(len(fields) > 19 and fields[0] and fields[19].isdigit(),
            "R4G_R12_SESSION_UNKNOWN")
    if fields[19] != start:
        return True
    return fields[0] in ("Z", "X")


def bind_kernel_backend(record, *, expected_ns=None):
    """Open an independent pidfd for a PG-observed backend. Signals are forbidden."""
    require(type(record) is dict and type(record.get("pid")) is int, "R4G_R12_SESSION_UNKNOWN")
    pid = record["pid"]
    postmaster = observe_postmaster(expected_ns=expected_ns)
    facts = proc_backend_facts(pid, expected_ns=postmaster["namespace"])
    require(facts["parent"] == postmaster["pid"] and pid != postmaster["pid"],
            "R4G_R12_PID_PARENT")
    try:
        fd = os.pidfd_open(pid)
    except (AttributeError, OSError):
        require(False, "R4G_R12_PIDFD")
    try:
        again = proc_backend_facts(pid, expected_ns=facts["namespace"])
        require(again == facts, "R4G_R12_PID_DRIFT")
        require(observe_postmaster(expected_ns=facts["namespace"]) == postmaster,
                "R4G_R12_POSTMASTER")
        held = os.fstat(fd)
        require(stat.S_ISCHR(held.st_mode) or held.st_ino >= 0, "R4G_R12_PIDFD")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            require(False, "R4G_R12_SESSION_CLOSE")
        raise
    kernel = SESSION_KERNEL.get()
    if kernel is None:
        kernel = {}
        SESSION_KERNEL.set(kernel)
    existing = kernel.get(pid)
    if existing is not None and existing.get("closed") is not True:
        try:
            require(existing.get("proc_start") == facts["start"]
                    and existing.get("namespace") == facts["namespace"]
                    and existing.get("proc_parent") == postmaster["pid"]
                    and existing.get("postmaster_pid") == postmaster["pid"]
                    and existing.get("postmaster_start") == postmaster["start"]
                    and existing.get("owner") == os.getpid(), "R4G_R12_PID_DRIFT")
        finally:
            try:
                os.close(fd)
            except OSError:
                require(False, "R4G_R12_SESSION_CLOSE")
        return existing
    require(existing is None or existing.get("closed") is True, "R4G_R12_SESSION_REPLAY")
    binding = {"pid": pid, "backend_start": record.get("backend_start"),
               "cluster": record.get("cluster"), "generation": record.get("generation"),
               "role": record.get("role"), "owner_process": record.get("owner_process"),
               "proc_start": facts["start"], "proc_parent": facts["parent"],
               "postmaster_pid": postmaster["pid"], "postmaster_start": postmaster["start"],
               "namespace": facts["namespace"], "pidfd": fd, "owner": os.getpid(),
               "closed": False}
    kernel[pid] = binding
    return binding


def wait_kernel_backend(pid, guard):
    """Observe exact backend exit through the owned pidfd. Never signal."""
    kernel = SESSION_KERNEL.get()
    require(kernel is not None and pid in kernel, "R4G_R12_PIDFD")
    binding = kernel[pid]
    if binding.get("closed") is True:
        require(binding.get("owner") == os.getpid(), "R4G_R12_PIDFD")
        return {"pid": pid, "role": binding.get("role"),
                "backend_start": binding.get("backend_start"),
                "cluster": binding.get("cluster"), "generation": binding.get("generation"),
                "owner_process": binding.get("owner_process"),
                "proc_start": binding["proc_start"], "proc_parent": binding["proc_parent"],
                "postmaster_pid": binding["postmaster_pid"],
                "postmaster_start": binding["postmaster_start"],
                "namespace": binding["namespace"],
                "exited": True, "production_admission": "HOLD"}
    require(binding.get("owner") == os.getpid() and binding.get("closed") is False
            and type(binding.get("pidfd")) is int, "R4G_R12_PIDFD")
    require(current_pid_namespace() == binding["namespace"], "R4G_R12_PID_NAMESPACE")
    import select
    poller = select.poll()
    try:
        poller.register(binding["pidfd"], select.POLLIN)
    except Exception:
        require(False, "R4G_R12_PIDFD")
    while True:
        left = guard()
        require(type(left) in (int, float) and left > 0, "R4G_R12_PIDFD")
        ready = poller.poll(max(1, int(min(left, 0.05) * 1000)))
        if ready:
            events = ready[0][1]
            require(events & select.POLLIN and not (events & (select.POLLERR | select.POLLNVAL)),
                    "R4G_R12_PIDFD")
            break
    gone = kernel_backend_gone(pid, binding["proc_start"], binding["namespace"])
    require(gone, "R4G_R12_SESSION_UNREAPED")
    try:
        os.close(binding["pidfd"])
    except OSError:
        require(False, "R4G_R12_SESSION_CLOSE")
    binding["closed"] = True
    binding["pidfd"] = None
    receipt = {"pid": pid, "role": binding.get("role"),
               "backend_start": binding.get("backend_start"),
               "cluster": binding.get("cluster"), "generation": binding.get("generation"),
               "owner_process": binding.get("owner_process"),
               "proc_start": binding["proc_start"], "proc_parent": binding["proc_parent"],
               "postmaster_pid": binding["postmaster_pid"],
               "postmaster_start": binding["postmaster_start"],
               "namespace": binding["namespace"],
               "exited": True, "production_admission": "HOLD"}
    pending = SESSION_CLOSURES.get()
    if pending is None:
        pending = []
        SESSION_CLOSURES.set(pending)
    if receipt["pid"] not in {item.get("pid") for item in pending}:
        pending.append(dict(receipt))
    if SESSION_FINAL.get() is not None:
        if receipt["pid"] not in {item.get("pid") for item in SESSION_FINAL.get()["closures"]}:
            record_session_closure(receipt)
    record_parent_closure(pid)
    return receipt


def release_kernel_backends():
    kernel = SESSION_KERNEL.get()
    if kernel is None:
        return
    errors = []
    for binding in kernel.values():
        fd = binding.get("pidfd")
        if type(fd) is int and binding.get("closed") is not True:
            try:
                os.close(fd)
            except OSError:
                errors.append(binding.get("pid"))
            binding["closed"] = True
            binding["pidfd"] = None
    SESSION_KERNEL.set(None)
    require(not errors, "R4G_R12_SESSION_CLOSE")


def observe_owned_sessions(admin, manifest, review, pids, guard, *, final=False):
    """Independent admin observation of cluster/generation/catalog and PID absence.

    A missing driver identity, catalog mismatch, or unknown absence row is HOLD.
    Presence of any owned session returns False; it is never inferred from a flag.
    An observer cannot claim its own live backend absent.
    """
    require(type(pids) is list and pids and all(type(pid) is int and pid > 0 for pid in pids),
            "R4G_R12_SESSION_UNKNOWN")
    seen = lab.identity(admin, manifest, guard)
    require(seen["cluster"] == manifest["cluster"]
            and seen["generation"] == review["sql_generation"], "R4G_R12_SESSION_IDENTITY")
    catalog = n.catalog_pin(admin)
    require(catalog == expected_session_catalog(manifest, review, final=final),
            "R4G_R12_CATALOG_DRIFT")
    observer_pid = check._driver_pid(admin)
    absent = True
    for pid in sorted(set(pids)):
        row = admin.execute(check.ABSENT_SQL, (pid,)).fetchone()
        require(row in ((True,), (False,)), "R4G_R12_SESSION_UNKNOWN")
        if pid == observer_pid:
            require(row == (False,), "R4G_R12_SESSION_SELF")
        if row != (True,):
            absent = False
    guard()
    require(lab.identity(admin, manifest, guard) == seen, "R4G_R12_SESSION_DRIFT")
    return absent, seen, catalog


def lab_witness_state(manifest, review, document, bound, runner, checker, phase):
    """Independently recomputable lab phase witness. Never uses production
    attempt format, UID1000 locks, or production timing/refresh anchors.
    """
    from datetime import datetime, timezone
    require(phase in ready.PHASES and review.get("approval") is None, "R4G_R12_WITNESS_PHASE")
    root = v.ROOT / ("run-" + manifest["run"])
    parent = authority.process_identity(runner["pid"])
    checker_id = authority.process_identity(checker["pid"])
    require(parent == runner and checker_id == checker, "R4G_R12_WITNESS_IDENTITY")
    locks = authority.lock_snapshot(runner["pid"], lab_lock_paths(root), uid=0)
    attempt = json.loads(v._read(root / n.ATTEMPT, 65536))
    require(attempt == {"purpose": v.PURPOSE, "run": manifest["run"],
                        "scenario": manifest["scenario"], "production_admission": "HOLD"}
            and json.loads(v._read(root / n.FORWARD, 65536)) ==
            {"review_sha": manifest["run"], "phase": "forward"}
            and not os.path.lexists(root / n.RESULT), "R4G_R12_WITNESS_RESERVATION")
    if phase == "inverse":
        require(json.loads(v._read(root / n.INVERSE, 65536)) ==
                {"review_sha": manifest["run"], "phase": "inverse"}, "R4G_R12_WITNESS_PHASE")
    else:
        require(not os.path.lexists(root / n.INVERSE), "R4G_R12_WITNESS_PHASE")
    common = json.loads(v._read(root / prearm.BUDGET_RECORD, 65536))
    record = json.loads(v._read(root / d.PHASE_RECORDS[phase], 65536))
    prearm.verify_budget_record(common, {"wall_end": record["wall_end"],
                                        "monotonic_end": record["mono_end"]},
                                manifest["run"], ops.digest(encode(document)), document)
    now, mono = time.time(), time.monotonic()
    require(common["wall_end"] <= review["expires"] and common["wall_end"] - now <= 55
            and common["monotonic_end"] - mono <= 55, "R4G_R12_WITNESS_DEADLINE")
    left = d.verify_phase_record(record, common, bound, checker["pid"], phase, now=now, mono=mono)
    cap = (d.FORWARD_SECONDS if phase == "forward" else d.INVERSE_SECONDS) - d.HANDOFF_SECONDS
    require(left <= cap, "R4G_R12_WITNESS_CAP")
    require(authority.lock_snapshot(runner["pid"], lab_lock_paths(root), uid=0) == locks
            and authority.process_identity(runner["pid"]) == parent
            and authority.process_identity(checker["pid"]) == checker_id,
            "R4G_R12_WITNESS_DRIFT")
    datetime.now(timezone.utc)
    return {"purpose": "F5N_R3_ROOT_PHASE_WITNESS", "binding": bound, "phase": phase,
            "parent": parent, "locks": locks, "checker_pid": checker["pid"], "checker": checker_id,
            "common_sha": ops.digest(encode(common)), "phase_sha": ops.digest(encode(record)),
            "production_admission": "HOLD"}


class LabChecker(ready.Checker):
    """Same framed Checker protocol; lab authorize/finalize never touch production paths."""

    def authorize(self, phase, machine):
        require(phase in ready.PHASES and phase not in self.authorized and
                not (phase == "forward" and "inverse" in self.authorized), "DB_R3_AUTH_REPLAY")
        self.authorized.add(phase)
        expected = lab_witness_state(machine.manifest, machine.review, machine.prearm_document,
                                     self.bound, authority.process_identity(os.getpid()),
                                     authority.process_identity(self.pid), phase)
        digest = ops.digest(encode(expected))
        require(self._request("authorize", phase, digest, self.remaining) == digest,
                "DB_R3_WITNESS_DIGEST")
        from .md08_f5n_r4g_completion import request_ledger_absence, window
        wall, mono = window()
        request_ledger_absence(machine.monitor, machine, wall, mono)

    def finalize(self, machine, outcome):
        from . import md08_f5n_r4g_terminal as terminal
        require(not self.terminal_used, "R4G_TERMINAL_REPLAY")
        self.terminal_used = True
        phase = "inverse" if outcome.inverse == "VERIFIED" else "forward"
        require(phase in self.catalog_verified and
                not (phase == "forward" and "inverse" in self.authorized),
                "R4G_TERMINAL_UNVERIFIED")
        def left():
            machine.budget.final_guard()
            return min(machine.budget.final_wall_end - time.time(),
                       machine.budget.final_mono_end - time.monotonic())
        left()
        common = json.loads(ops.read(machine.root / prearm.BUDGET_RECORD))
        value = terminal.intent(machine.review_sha, phase, common, outcome, machine.budget,
                                self.catalog_verified[phase])
        ops.once(machine.root / terminal.INTENT, encode(value))
        machine.monitor.finish()
        digest = self._request("finalize", phase, ops.digest(encode(value)), left)
        observer = v.ROOT / ("observer-" + machine.review_sha)
        receipt = json.loads(v._read(observer / "terminal.root-receipt", 65536))
        require(ops.digest(encode(receipt)) == digest and
                ops.read(machine.root / terminal.INTENT) == encode(value),
                "R4G_TERMINAL_RECEIPT_DRIFT")
        terminal.verify_receipt(receipt, value, receipt["monitor"]["closed_backend"],
                                now=time.time(), mono=time.monotonic())
        left()
        return digest


def connect_lab_checker(bound, end, wall_end):
    require(CHECKER_SOCKET.resolve(strict=True) == CHECKER_SOCKET, "R4G_R12_CHECKER_PATH")
    info = CHECKER_SOCKET.lstat()
    require(info.st_uid == 0 and info.st_mode == stat.S_IFSOCK | 0o600, "R4G_R12_CHECKER_SOCKET")
    channels = {}
    try:
        for phase in ready.PHASES:
            sock = channels[phase] = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(min(2, check._remaining(end, wall_end)))
            sock.connect(str(CHECKER_SOCKET))
        checker = LabChecker(channels, bound, lambda: check._remaining(end, wall_end))
        checker.ping()
        return checker
    except BaseException:
        for sock in channels.values():
            sock.close()
        raise


class LabMachine:
    """Validation-only machine. Not a production TransitionMachine."""

    def __init__(self, manifest, raw_manifest, manifest_pin, facts, review, document, bound, checker):
        require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and review["approval"] is None
                and type(checker) is LabChecker, "R4G_R12_MACHINE_OFF")
        self.manifest = manifest
        self.raw_manifest = raw_manifest
        self.manifest_pin = manifest_pin
        self.namespace_facts = facts
        self.review = review
        self.review_sha = manifest["run"]
        self.root = v.ROOT / ("run-" + self.review_sha)
        self.prearm_document = document
        self.prearm_sha = ops.digest(encode(document))
        self.deadline_ready = checker
        self.independent_sql = True
        self.session_unreaped = False
        self.held = ()
        self.budget = None
        self.window_end = None
        self.window_monotonic_end = None
        self.latest_snapshot = None
        self.history = None
        self.bound = bound

    def scope_guard(self):
        v._guard_manifest(self.manifest, self.raw_manifest, self.manifest_pin, self.namespace_facts)
        return self.require_budget()

    def check_trust(self):
        self.scope_guard()
        require(self.review.get("approval") is None, "R4G_R12_APPROVAL")

    def require_budget(self, minimum=0):
        require(self.session_unreaped is not True, "DB_R2_OWNED_SESSION_UNREAPED")
        if self.budget is not None:
            return self.budget.guard(minimum)
        from .md08_f5n_r4g_completion import window
        wall, mono = window()
        left = min(wall - time.time(), mono - time.monotonic())
        require(left > 0 and left >= minimum, "DB_PHASE_DEADLINE")
        return left

    def require_acl_window(self, phase):
        require(self.budget.phase == phase, "DB_BUDGET_PHASE")
        return self.require_budget()

    def phase_sql_step(self):
        return self.require_budget()

    def io_timeout(self, seconds):
        return min(seconds, self.require_budget())

    def config_seal(self):
        require(getattr(self, "reload", None) is not None, "R4G_R10_RELOAD_UNRESOLVED")
        return self.reload.config_seal()

    def arm_budget(self):
        require(self.budget is None, "DB_BUDGET_STATE")
        self.deadline_ready.ping()
        self.check_trust()
        snapshot = load_linked_ops_snapshot(projection_dir=refresh.PROJECTION,
                                            kis_shared_dir=refresh.SHARED,
                                            now=__import__("datetime").datetime.now(
                                                __import__("datetime").timezone.utc))
        require(snapshot_digest(snapshot) == self.review["projection"], "PROJECTION")
        self.latest_snapshot = snapshot
        observed = prearm.observation_epoch(self.prearm_document)
        from .md08_f5n_r4g_completion import reserve
        self.budget = reserve(observed)
        self.window_end, self.window_monotonic_end = self.budget.wall_end, self.budget.monotonic_end
        self.budget.guard()

    def reserve_budget_record(self):
        require(self.prearm_document is not None and self.budget is not None, "DB_PREARM_REQUIRED")
        rec = prearm.budget_record(self.review_sha, self.prearm_sha, self.budget)
        ops.once(self.root / prearm.BUDGET_RECORD, encode(rec))
        ops.once(self.root / d.PHASE_RECORDS["forward"],
                 encode(d.phase_record(self.budget, self.deadline_ready.bound, self.deadline_ready.pid)))

    def select_inverse(self):
        require(self.budget is not None and self.session_unreaped is not True, "DB_BUDGET_STATE")
        wall, mono = time.time(), time.monotonic()
        self.budget.inverse(wall=wall, monotonic=mono)
        trace.note("inverse_start", self, (wall, mono))
        self.require_budget()
        ops.once(self.root / d.PHASE_RECORDS["inverse"],
                 encode(d.phase_record(self.budget, self.deadline_ready.bound, self.deadline_ready.pid)))

    def quiet(self):
        self.check_trust()
        require(len(self.held) == 3, "DB_LOCKS")
        snapshot = load_linked_ops_snapshot(projection_dir=refresh.PROJECTION,
                                            kis_shared_dir=refresh.SHARED,
                                            now=__import__("datetime").datetime.now(
                                                __import__("datetime").timezone.utc))
        require(snapshot_digest(snapshot) == self.review["projection"], "PROJECTION")
        prearm.verify_snapshot(self.prearm_document, snapshot, now=time.time())
        from .md08_c4b_oneshot import assert_linked_snapshot_allows_worker
        from datetime import datetime, timezone
        assert_linked_snapshot_allows_worker(snapshot, now=datetime.now(timezone.utc),
                                             run_budget_seconds=60.)
        self.latest_snapshot = snapshot
        self.require_budget()
        return True

    @contextmanager
    def locks(self):
        with n.existing_locks(lab_lock_paths(self.root)) as held:
            self.held = held
            try:
                self.quiet()
                yield
            finally:
                self.held = ()

    @contextmanager
    def local_admin(self):
        self.check_trust()
        require(not any(k.startswith("PG") for k in os.environ), "PG_ENV")
        end = self.budget.phase_mono_end if self.budget is not None else time.monotonic() + 5
        wall = self.budget.phase_wall_end if self.budget is not None else time.time() + 5
        with lab.local_admin(self.manifest, self.raw_manifest, self.manifest_pin,
                             self.namespace_facts, end, wall, acquire_role="admin") as (db, seen, guard, _):
            require(seen["generation"] == self.review["sql_generation"], "R4G_LAB_SQL_GENERATION")
            yield db

    def close(self):
        if self.deadline_ready is not None:
            self.deadline_ready.close()
            self.deadline_ready = None


class LabBoundary:
    """Validation-only config/ACL boundary. Not a production TransitionSite."""

    def __init__(self, machine, monitor, owner_client, admin):
        require(type(machine) is LabMachine and type(monitor) is connect.BoundedMonitorClient
                and type(owner_client) is wire.Client, "R4G_R12_BOUNDARY")
        self.machine = machine
        self.review = machine.review
        self.monitor = monitor
        self.admin = admin
        self._phase = None
        self.mutation_started = False
        self._reserved = False
        self.started = None
        machine.monitor = monitor
        machine.reload = reload.ReloadCoordinator(machine, owner_client, admin, monitor)
        machine.acl = lab.ACLExecution(machine, monitor, machine.reload.verify)

    def current(self):
        return tx.Config(HBA.read_bytes(), TLS.read_bytes())

    def quiet(self):
        return self.machine.quiet()

    @contextmanager
    def local_admin(self):
        with self.machine.local_admin() as db:
            yield db

    def precheck(self, reserve):
        require(self.quiet(), "DB_PRIORITY")
        before = self.current()
        require(ops.digest(before.hba) == self.review["baseline_hba"]
                and ops.digest(before.tls) == self.review["baseline_tls"], "DB_CONFIG_PINS")
        plan = n.plan_from_review(self.review, before)
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            db.execute(tx.PREFLIGHT)
            require(n.catalog_pin(db) == self.review["baseline_catalog"], "DB_BASELINE_CATALOG")
            seen = lab.identity(db, self.machine.manifest, self.machine.require_budget)
            require(seen["generation"] == self.review["sql_generation"], "DB_START_PIN")
            require(self.quiet() and self.current() == before, "DB_FINAL_GUARD")
            reserve()
            self._reserved = True
        return plan

    def _begin(self, phase, target):
        require((phase == "forward" and self._phase is None) or
                (phase == "inverse" and self._phase == "forward"), "DB_PHASE")
        self.machine.deadline_ready.authorize(phase, self.machine)
        self._phase, self.started = phase, time.time()
        self._target = target

    def probes(self, config):
        require(self.current() == config, "R4G_R12_CONFIG_DRIFT")
        with self.local_admin() as db:
            loaded = lab.loaded_metadata(db)
        request = prearm.phase_request(review=self.review, review_sha=self.machine.review_sha,
            phase=self._phase, generation=loaded[0], hba=loaded[1], loaded=loaded[2],
            started=self.started, budget=self.machine.budget)
        prearm.validate_request(request, self.review, self.machine.review_sha, self._phase,
                                now=time.time(), monotonic=time.monotonic())
        budget_record = json.loads(ops.read(self.machine.root / prearm.BUDGET_RECORD))
        prearm.verify_budget_record(budget_record, request, self.machine.review_sha,
                                    self.machine.prearm_sha, self.machine.prearm_document)
        ops.once(self.machine.root / prearm.REQUEST_NAMES[self._phase], encode(request))
        receipt = self.machine.deadline_ready.phase(self._phase, request)
        from .md08_f5n_r4g_completion import request_ledger_absence, window
        wall, mono = window()
        request_ledger_absence(self.machine.monitor, self.machine, wall, mono)
        observer = v.ROOT / ("observer-" + self.machine.review_sha)
        proof = json.loads(v._read(observer / (self._phase + ".root-proof"), 65536))
        require(ops.digest(encode(proof)) == receipt, "DB_R2_CHECKER_RECEIPT")
        check.verify_peer_observation(proof, self.review)
        n.verify_receipt(proof, self.review, self.machine.review_sha, self._phase,
                         loaded[0], loaded[1], loaded[2], self.started, time.time())
        return loaded[0], loaded[2]

    def _post_acl_catalog(self, phase, expected, generation, hba, loaded):
        observer = v.ROOT / ("observer-" + self.machine.review_sha)
        proof = json.loads(v._read(observer / (phase + ".root-proof"), 65536))
        request = check.request_catalog(self.machine, phase, expected, generation, hba, loaded, proof)
        ops.once(self.machine.root / n.CATALOG_REQUESTS[phase], encode(request))
        digest = self.machine.deadline_ready.catalog(phase, request)
        receipt = json.loads(v._read(observer / (phase + ".root-catalog"), 65536))
        require(ops.digest(encode(receipt)) == digest, "R4G_CATALOG_RECEIPT_DRIFT")
        check.verify_catalog_receipt(receipt, request, self.review)
        if phase == "inverse" or self.machine.manifest["scenario"] == "forward_verified":
            from .md08_f5n_r4g_completion import request_ledger_absence, window
            wall, mono = window()
            request_ledger_absence(self.machine.monitor, self.machine, wall, mono)

    def install(self, plan):
        target = plan.candidate()
        require(self._reserved and self._phase is None and self.quiet(), "DB_NOT_RESERVED")
        ops.once(self.machine.root / n.FORWARD,
                 encode({"review_sha": self.machine.review_sha, "phase": "forward"}))
        self._begin("forward", target)
        self.mutation_started = True
        loaded = self.machine.reload.apply("forward", plan.before, target)
        generation, reload_time = self.probes(target)
        require((generation, reload_time) == (loaded["generation"], loaded["reload"]),
                "R4G_R12_PROBE_LOAD")
        self.machine.acl.execute("forward")
        self._post_acl_catalog("forward", "installed", generation, loaded["hba"], reload_time)

    def inverse(self, plan):
        self._begin("inverse", plan.before)
        current = self.current()
        require(current in (plan.before, plan.candidate(),
                            tx.Config(plan.candidate().hba, plan.before.tls)), "DB_INVERSE_PAIR")
        result = self.machine.acl.execute("inverse")
        if current != plan.before:
            self.machine.reload.apply("inverse", current, plan.before)
        generation, reload_time = self.probes(plan.before)
        with self.local_admin() as db:
            tx._admin(db)
            expected = (self.review["rollback_catalog"] if result == "ACL_INVERSE_VERIFIED"
                        else self.review["baseline_catalog"])
            require(n.catalog_pin(db) == expected, "DB_INVERSE_VERIFY")
        self._post_acl_catalog("inverse",
            "inverse" if expected == self.review["rollback_catalog"]
            and os.path.lexists(self.machine.root / n.ACL_INVERSE) else "baseline",
            generation, lab.loaded_metadata(self.admin)[1], reload_time)
        return "VERIFIED" if result in ("ACL_INVERSE_VERIFIED", "NO_ACL_MUTATION") else result


class LabHandle:
    def __init__(self, machine, boundary, material, initial, catalog, refresh_receipt,
                 owner, monitor, admin_cm):
        self.machine = machine
        self.boundary = boundary
        self.refresh_material = (material["before"], material["after"], material["document"],
                                 material["proof"], material["source"])
        self.initial_material = (initial, catalog, refresh_receipt)
        self._owner = owner
        self._monitor = monitor
        self._admin_cm = admin_cm
        self._closed = False
        self._admin_seen = None

    def bind_admin_identity(self, seen):
        require(type(seen) is dict and set(seen) == {"cluster", "pid", "generation"}
                and seen["cluster"] == self.machine.manifest["cluster"]
                and seen["generation"] == self.machine.review["sql_generation"]
                and type(seen["pid"]) is int and seen["pid"] > 0, "R4G_R12_ADMIN_IDENTITY")
        self._admin_seen = dict(seen)
        self.machine.admin_pid = seen["pid"]

    def initial_state_sha(self):
        raw = v._read(v.ROOT / ("initial-state-" + self.machine.manifest["run"] + ".json"), 65536)
        digest = ops.digest(raw)
        require(digest == self.machine.manifest["initial_state_sha"], "R4G_R12_INITIAL_STATE")
        initial = json.loads(raw)
        require(encode(initial) == raw and initial.get("run") == self.machine.manifest["run"]
                and initial.get("production_admission") == "HOLD", "R4G_R12_INITIAL_STATE")
        return digest

    def cluster(self):
        require(not self._closed and self._admin_seen is not None, "R4G_R12_CLUSTER_UNKNOWN")
        admin = getattr(self.boundary, "admin", None)
        require(admin is not None, "R4G_R12_CLUSTER_UNKNOWN")
        seen = lab.identity(admin, self.machine.manifest, self.machine.scope_guard)
        require(seen == self._admin_seen and seen["cluster"] == self.machine.manifest["cluster"]
                and seen["generation"] == self.machine.review["sql_generation"],
                "R4G_R12_CLUSTER_DRIFT")
        catalog = n.catalog_pin(admin)
        require(catalog == expected_session_catalog(self.machine.manifest, self.machine.review,
                                                    final=self._closed),
                "R4G_R12_CATALOG_DRIFT")
        return seen["cluster"]

    def capture_commit(self, wall, mono):
        self.machine.acl.capture_commit(wall, mono)

    def verify_final_history(self):
        from datetime import datetime, timezone
        snapshot = load_linked_ops_snapshot(projection_dir=refresh.PROJECTION,
                                            kis_shared_dir=refresh.SHARED,
                                            now=datetime.now(timezone.utc))
        require(snapshot_digest(snapshot) == self.machine.review["projection"], "R4G_VALIDATION_HISTORY")
        return True

    def _owned_session_pids(self):
        require(self._admin_seen is not None, "R4G_R12_SESSION_UNKNOWN")
        inventory, pids = load_session_inventory(self.machine.manifest)
        require(inventory["sessions"]["admin"]["pid"] == self._admin_seen["pid"],
                "R4G_R12_SESSION_UNKNOWN")
        monitor = getattr(self._monitor, "info", None)
        backend = getattr(monitor, "backend_pid", None)
        if type(backend) is int and backend > 0:
            require(inventory["sessions"]["monitor"]["pid"] == backend, "R4G_R12_SESSION_UNKNOWN")
        return pids

    def residual_sessions_absent(self):
        """Independent observer/admin re-reads cluster, generation, catalog and
        recorded runner/admin backend absence. A flag or manifest echo is never
        proof. Unknown identity, catalog or absence is HOLD.
        """
        require(self.machine.session_unreaped is not True, "R4G_R12_SESSION_UNREAPED")
        require(self._admin_seen is not None, "R4G_R12_SESSION_UNKNOWN")
        pids = self._owned_session_pids()
        admin = None if self._closed else getattr(self.boundary, "admin", None)
        observer = None
        closed_observer_pid = None
        try:
            if admin is None:
                from .md08_f5n_r4g_completion import window
                from .md08_f5n_r4g_coordinator import acquire_owned_ro
                wall, mono = window()
                observer, seen = acquire_owned_ro(
                    self.machine.manifest, self.machine.review, mono, wall, "residual_observer")
                require(seen["cluster"] == self._admin_seen["cluster"]
                        and seen["generation"] == self._admin_seen["generation"],
                        "R4G_R12_SESSION_IDENTITY")
                admin = observer
                closed_observer_pid = seen["pid"]
            absent, seen, _catalog = observe_owned_sessions(
                admin, self.machine.manifest, self.machine.review, pids, self.machine.scope_guard,
                final=self._closed)
            if observer is None:
                require(seen == self._admin_seen, "R4G_R12_SESSION_DRIFT")
            result = absent is True
        finally:
            if observer is not None:
                from .md08_f5n_r4g_coordinator import close_owned_ro
                close_owned_ro(observer, closed_observer_pid, self.machine.scope_guard)
        if closed_observer_pid is not None:
            confirm = None
            confirm_pid = None
            try:
                from .md08_f5n_r4g_completion import window
                from .md08_f5n_r4g_coordinator import acquire_owned_ro, close_owned_ro
                wall, mono = window()
                confirm, seen2 = acquire_owned_ro(
                    self.machine.manifest, self.machine.review, mono, wall, "residual_confirm")
                confirm_pid = seen2["pid"]
                require(confirm_pid != closed_observer_pid, "R4G_R12_SESSION_SELF")
                gone, _, _ = observe_owned_sessions(
                    confirm, self.machine.manifest, self.machine.review, [closed_observer_pid],
                    self.machine.scope_guard, final=self._closed)
                require(gone is True, "R4G_R12_SESSION_UNREAPED")
                close_owned_ro(confirm, confirm_pid, self.machine.scope_guard)
                confirm = None
            finally:
                if confirm is not None:
                    from .md08_f5n_r4g_coordinator import close_owned_ro
                    close_owned_ro(confirm, confirm_pid, self.machine.scope_guard)
        return result

    def finalize(self, outcome):
        from .md08_f5n_r4g_supervisor import finish_lifecycle
        from .md08_f5n_r4g_completion import window
        wall, mono = window()
        budget = self.machine.budget
        # Parent scope is tightened to the supervised final deadline before
        # lifecycle. The original common window is no longer an accepted end.
        require(budget is not None and budget.final_wall_end > 0 and budget.final_mono_end > 0,
                "R4G_R8_LIFECYCLE_WINDOW")
        wall = min(wall, budget.final_wall_end)
        mono = min(mono, budget.final_mono_end)
        finish_lifecycle(self.machine.manifest, self.machine.review, mono, wall)
        return outcome

    def close(self):
        require(not self._closed, "R4G_R7_CLOSE_REENTRY")
        self._closed = True
        errors = []
        for closer in (getattr(self._owner, "close", None), getattr(self._monitor, "close", None),
                       self.machine.close):
            if closer is None:
                continue
            try:
                closer()
            except Exception:
                errors.append("LAB_CLOSE_UNKNOWN")
        try:
            if self._admin_cm is not None:
                self._admin_cm.__exit__(None, None, None)
        except Exception:
            errors.append("LAB_ADMIN_CLOSE_UNKNOWN")
        require(not errors, "R4G_R12_LAB_CLOSE")
