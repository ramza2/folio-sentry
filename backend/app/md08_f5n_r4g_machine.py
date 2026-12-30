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
            and role in SESSION_ROLES, "R4G_R12_SESSION_UNKNOWN")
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


def seal_session_inventory(manifest):
    """Exclusive parent seal. Replacement after seal is HOLD."""
    registry = SESSION_REGISTRY.get()
    require(registry is not None and registry["run"] == manifest["run"]
            and SESSION_SEAL.get() is None, "R4G_R12_SESSION_UNKNOWN")
    require(set(registry["sessions"]) >= set(HANDOFF_SESSION_ROLES),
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
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    signature = list(_session_sig(path))
    seal = {"run": manifest["run"], "digest": ops.digest(raw), "signature": signature,
            "nonce": nonce, "production_admission": "HOLD"}
    ops.once(seal_path, encode(seal))
    token = SESSION_SEAL.set({"path": str(path), "digest": seal["digest"],
                              "signature": tuple(signature), "value": value,
                              "nonce": nonce, "fd": fd})
    return value, token


def append_acl_session(manifest, record):
    """ACL backends appear after the handoff seal; each phase is exclusive."""
    pin = SESSION_SEAL.get()
    require(pin is not None, "R4G_R12_SESSION_UNKNOWN")
    _validate_session_record(record["role"], record, cluster=pin["value"]["cluster"],
                             generation=pin["value"]["generation"])
    require(record["role"] == "acl", "R4G_R12_SESSION_UNKNOWN")
    existing = [item["pid"] for item in pin["value"]["sessions"].values()]
    require(record["pid"] not in existing, "R4G_R12_SESSION_ALIAS")
    root = session_ledger(manifest["run"])
    path = root / ("role-inventory-acl-" + str(record["pid"]) + ".json")
    require(not os.path.lexists(path), "R4G_R12_SESSION_REPLAY")
    ops.once(path, encode(record))
    pin["value"]["sessions"]["acl"] = dict(record)
    return record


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
            and set(HANDOFF_SESSION_ROLES) <= set(value["sessions"])
            and set(value["sessions"]) <= set(SESSION_ROLES)
            and value["cluster"] == manifest["cluster"]
            and ops.hex64(value["generation"]),
            "R4G_R12_SESSION_UNKNOWN")
    memory = SESSION_SEAL.get()
    if memory is not None:
        require(memory["digest"] == seal["digest"]
                and memory["signature"] == tuple(seal["signature"])
                and memory["path"] == str(path) and memory["nonce"] == seal["nonce"],
                "R4G_R12_SESSION_SEAL_DRIFT")
        held = os.fstat(memory["fd"])
        live = path.lstat()
        require((held.st_dev, held.st_ino, held.st_nlink) == (live.st_dev, live.st_ino, 1),
                "R4G_R12_SESSION_SEAL_DRIFT")
    pids = []
    owners = []
    for role, record in value["sessions"].items():
        _validate_session_record(role, record, cluster=value["cluster"],
                                 generation=value["generation"])
        pids.append(record["pid"])
        owners.append((role, record["owner_process"]))
    require(len(set(pids)) == len(pids), "R4G_R12_SESSION_ALIAS")
    for extra in sorted(root.glob("role-inventory-acl-*.json")):
        extra_raw = ops.read(extra, limit=65536)
        record = json.loads(extra_raw)
        require(encode(record) == extra_raw, "R4G_R12_SESSION_UNKNOWN")
        _validate_session_record("acl", record, cluster=value["cluster"],
                                 generation=value["generation"])
        require(record["pid"] not in pids, "R4G_R12_SESSION_ALIAS")
        value["sessions"]["acl"] = record
        pids.append(record["pid"])
    require(ops.read(path, limit=65536) == raw and _session_sig(path) == tuple(seal["signature"]),
            "R4G_R12_SESSION_SEAL_DRIFT")
    value["roles"] = {role: value["sessions"][role]["pid"] for role in value["sessions"]}
    return value, pids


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
                             self.namespace_facts, end, wall) as (db, seen, guard, _):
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
                from .md08_f5n_r4g_coordinator import _connect_ro
                wall, mono = window()
                observer, seen = _connect_ro(self.machine.manifest, mono, wall)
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
                observer.close()
        if closed_observer_pid is not None:
            confirm = None
            try:
                from .md08_f5n_r4g_completion import window
                from .md08_f5n_r4g_coordinator import _connect_ro
                wall, mono = window()
                confirm, seen2 = _connect_ro(self.machine.manifest, mono, wall)
                require(seen2["pid"] != closed_observer_pid, "R4G_R12_SESSION_SELF")
                gone, _, _ = observe_owned_sessions(
                    confirm, self.machine.manifest, self.machine.review, [closed_observer_pid],
                    self.machine.scope_guard, final=self._closed)
                require(gone is True, "R4G_R12_SESSION_UNREAPED")
            finally:
                if confirm is not None:
                    confirm.close()
        return result

    def finalize(self, outcome):
        from .md08_f5n_r4g_supervisor import finish_lifecycle
        from .md08_f5n_r4g_completion import window
        wall, mono = window()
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
