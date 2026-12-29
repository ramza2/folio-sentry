"""F5N DB-only maintenance. No owner approval, lease, token, worker or activation API.

An independently provisioned root pin authorizes exactly one bounded transition
and its conditional inverse. No entrypoint creates that authorization.
"""
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import time

from . import md08_f5d_ops as ops, md08_f5d_transition as tx
from . import md08_f5d_site as site, md08_f5f_prepare as prep
from .md08_f5d_evidence import encode, fingerprint
from .md08_f5d_transition import require
from . import md08_f5n_safety as safety
from . import md08_f5n_ownership as ownership
from . import md08_f5n_prearm as prearm
from . import md08_f5n_deadline as r2, md08_f5n_ready as ready, md08_f5n_authority as authority
from .md08_f5n_r4g_trace import note as timing_note
from .md08_f5n_r4g_terminal import INTENT as TERMINAL_INTENT

PURPOSE = "MD08_F5N_DB_TRANSITION_ONLY"
ANCHOR = Path("/etc/folio-sentry/f5n-db-transition.sha256")
REVIEW_DIR = Path("/home/ramza/.config/folio-sentry/f5n-db-transition")
ATTEMPT = "f5n-db-transition.attempt.json"
RESULT = "f5n-db-transition.result.json"
FORWARD = "f5n-db-transition.forward.json"
INVERSE = "f5n-db-transition.inverse.json"
ACL_INTENT = "f5n-db-transition.acl-intent.json"
ACL_READY = "f5n-db-transition.acl-ready.json"
ACL_COMMIT = "f5n-db-transition.acl-commit.json"
ACL_INVERSE = "f5n-db-transition.acl-inverse.json"
CATALOG_REQUESTS = {p: "f5n-db-r4g-"+p+".catalog-request.json" for p in ("forward","inverse")}
RECORDS = tuple(CATALOG_REQUESTS.values()) + (ATTEMPT, RESULT, FORWARD, INVERSE, ACL_INTENT, ACL_READY, ACL_COMMIT, ACL_INVERSE) + ownership.RECORDS + tuple(prearm.REQUEST_NAMES.values()) + (prearm.BUDGET_RECORD,) + tuple(r2.PHASE_RECORDS.values()) + tuple(r2.RELOAD_DISPATCH.values()) + (r2.FINAL_RECORD,r2.LATE_RECORD,TERMINAL_INTENT)
# These are independent from the runtime review / owner / approval file names.
DIGESTS = frozenset(("evidence", "prior_r4_journal", "baseline_catalog", "installed_catalog",
    "rollback_catalog", "baseline_hba", "baseline_tls", "candidate_hba", "candidate_tls",
    "certificate", "ca_sha256", "leaf_sha256", "sql_generation", "load_generation",
    "projection", "forward_challenge", "rollback_challenge", "db_cid", "mount_digest"))
FIELDS = DIGESTS | {"purpose", "approval", "expires", "cluster", "db_ip", "source",
                    "config_access", "clients", "allow_inverse", "production_admission"}


def validate_review(review, now):
    require(type(review) is dict and set(review) == FIELDS, "DB_REVIEW_SCHEMA")
    require(review["purpose"] == PURPOSE and review["production_admission"] == "HOLD"
            and review["allow_inverse"] is True, "DB_REVIEW_PURPOSE")
    require(type(review["approval"]) is str and
            re.fullmatch(r"F5N-DB-[0-9a-f]{32}", review["approval"]) is not None,
            "DB_APPROVAL_ID")
    require(type(review["expires"]) is int and 0 < review["expires"] - now <= 600,
            "DB_REVIEW_EXPIRY")
    require(all(ops.hex64(review[key]) for key in DIGESTS)
            and review["forward_challenge"] != review["rollback_challenge"]
            and review["baseline_catalog"] != review["installed_catalog"]
            and review["rollback_catalog"] != review["installed_catalog"], "DB_REVIEW_PINS")
    require(type(review["cluster"]) is str and
            re.fullmatch(r"[1-9][0-9]{0,19}", review["cluster"]) is not None, "DB_CLUSTER")
    require(tx.private_address(review["db_ip"]) == review["db_ip"]
            and tx.private_address(review["source"]) == review["source"]
            and review["source"] != review["db_ip"], "DB_ROUTE")
    from .md08_f5i_access import ConfigAccess
    policy = ConfigAccess.parse(review["config_access"])
    require(policy.host_uid == 1000 and policy.db_host_uid == 70, "DB_UID_PROFILE")
    require(type(review["clients"]) is dict and
            set(review["clients"]) == {"backend", "md06", "backup"}, "DB_CLIENTS")
    for spec in review["clients"].values():
        require(type(spec) is dict and set(spec) == {"user", "address", "ssl"}
                and spec["user"] == "folio" and type(spec["ssl"]) is bool
                and spec["ssl"] is False, "DB_CLIENT_SCOPE")
        # Existing plain TCP or a local Unix socket. Preserve this reviewed behavior.
        require(spec["address"] is None or
                tx.private_address(spec["address"]) == spec["address"], "DB_CLIENT_ADDRESS")
    return review


def plan_from_review(review, before):
    plan = tx.Plan(before, review["source"], review["baseline_hba"],
                   review["certificate"], review["installed_catalog"])
    target = prep.bootstrap(plan)["after"]
    require(ops.digest(before.tls) == review["baseline_tls"]
            and ops.digest(target.hba) == review["candidate_hba"]
            and ops.digest(target.tls) == review["candidate_tls"], "DB_CONFIG_PINS")
    return plan


def error_code(exc):
    """Never emit SQL, arguments, stderr, DSN or the exception's raw message."""
    sqlstate = getattr(exc, "sqlstate", None)
    if type(sqlstate) is str and re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
        return "SQLSTATE_" + sqlstate
    if isinstance(exc, tx.Hold) and len(exc.args) == 1 and type(exc.args[0]) is str:
        code = exc.args[0]
        if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
            return code
    return "UNCLASSIFIED_FAILURE"


def catalog_pin(db):
    """Exact existing catalog contract, including the pre-install absent schema."""
    try:
        return site.catalog_digest(db)
    except Exception as exc:
        raise tx.Hold("CATALOG_" + error_code(exc)) from None



def baseline_catalog_readonly(db):
    """For a later read-only review: fixed local PG17 catalog, digest only.

    The caller supplies an existing local admin connection. This never
    creates a connection, approval, journal or transition resource.
    """
    _runtime_off()
    try:
        with db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            db.execute("SET LOCAL statement_timeout='5s'")
            db.execute("SET LOCAL search_path=pg_catalog,pg_temp")
            db.execute(tx.IDENTITY)
            db.execute(tx.PREFLIGHT)
            return catalog_pin(db)
    except Exception as exc:
        raise tx.Hold(error_code(exc)) from None


def _runtime_off():
    # Legacy lease, supervisor and collector remain disabled; no flag is flipped.
    require(ops.ENABLED is False and tx.TRANSITION_ENABLED is False
            and not ops.recovering(), "RUNTIME_NOT_OFF")


def _same_file(path, fd):
    a, b = os.fstat(fd), path.lstat()
    ops.private(a)
    ops.private(b)
    require(os.path.samestat(a, b) and path.resolve(strict=True) == path, "LOCK_DRIFT")


@contextmanager
def existing_locks(paths):
    """Never create, replace or delete an operating lock; hold all through inverse."""
    with ExitStack() as stack:
        held = []
        for path in paths:
            require(path.parent.resolve(strict=True) == path.parent, "LOCK_PARENT")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            stack.callback(os.close, fd)
            _same_file(path, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _same_file(path, fd)
            held.append((path, fd))
        require(len({(os.fstat(fd).st_dev, os.fstat(fd).st_ino) for _, fd in held})
                == len(held), "LOCK_ALIAS")
        yield tuple(held)


class TransitionMachine:
    """Does not inherit MiniPC / DockerSite; no owner, runtime or KIS methods."""
    def __init__(self, review_sha):
        from .md08_path_contracts import host_layout
        _runtime_off()
        require(socket.gethostname().split(".")[0] == "ramzaminiserver"
                and Path.home() == Path("/home/ramza") and os.geteuid() == 1000
                and Path.home().stat().st_uid == 1000, "HOST")
        self.review_sha = review_sha
        self.config = REVIEW_DIR
        self.root = Path.home()/".local/state/folio-sentry-md08-watchdog"
        self.paths = host_layout()
        self.review = self.load_review()
        self.db_ip = self.review["db_ip"]
        self.deadline = time.monotonic() + self.review["expires"] - time.time()
        self.held = ()
        self.budget = None
        self.window_end = None
        self.window_monotonic_end = None
        self.history = None
        self.prearm_document = None
        self.prearm_sha = None
        self.deadline_ready = None
        self.history_identity = None
        self.latest_snapshot = None
        self.session_unreaped = False

    def load_review(self):
        require(ops.hex64(self.review_sha) and site._root_pin(ANCHOR) == self.review_sha,
                "DB_TRUST_PIN")
        data = site.pinned(self.config/"review.json", self.review_sha)
        review = json.loads(data)
        require(encode(review) == data, "DB_REVIEW_CANONICAL")
        return validate_review(review, time.time())

    def bind_prearm(self):
        """Independent root review, before entering any mutation-capable path."""
        self.prearm_sha = site._root_pin(prearm.ANCHOR)
        self.prearm_document = self.load_prearm()
        require(prearm.watchdog_identity(self.root.lstat()) ==
                self.prearm_document["watchdog_identity"], "DB_WATCHDOG_PIN")
        prearm.verify_runtime(self.prearm_document)

    def load_prearm(self):
        require(site._root_pin(prearm.ANCHOR) == self.prearm_sha, "DB_PREARM_TRUST")
        raw = site.pinned(self.config/"prearm.json", self.prearm_sha)
        document = json.loads(raw)
        require(encode(document) == raw, "DB_PREARM_CANONICAL")
        prearm.validate_prearm(document, self.review, self.review_sha)
        evidence = site.pinned(self.config/"catalog-evidence.json", document["catalog_evidence"])
        prearm.validate_catalog_evidence(evidence, document)
        refresh = site.pinned(self.config/"md06-refresh.json", document["md06_refresh_receipt"])
        prearm.validate_md06_refresh_receipt(refresh, document)
        return document

    def check_trust(self):
        _runtime_off()
        require(time.monotonic() < self.deadline and self.load_review() == self.review,
                "DB_REVIEW_DRIFT")
        self.require_budget()
        if getattr(self, "prearm_document", None) is not None:
            require(self.load_prearm() == self.prearm_document, "DB_PREARM_DRIFT")
            require(prearm.watchdog_identity(self.root.lstat()) ==
                    self.prearm_document["watchdog_identity"], "DB_WATCHDOG_PIN")
        evidence = site.pinned(self.config/"evidence.json", self.review["evidence"])
        if isinstance(getattr(self, "deadline_ready", None),ready.Checker):
            require(ready.load_timing(self.config,self.prearm_document)[0] == self.deadline_ready.bound["timing"]
                    and ready.load_refresh(self.config,self.prearm_document) == self.deadline_ready.bound["refresh_evidence"],
                    "DB_R2_READY_DRIFT")
            if self.history_identity is None:
                facts, self.history_identity = safety.bind_history(self.review, evidence)
            else:
                safety.verify_history_identity(safety.R4_ROOT, self.history_identity)
                facts = self.history
                require(evidence == encode(safety.evidence_document(self.review, facts)), "R4_EVIDENCE_BINDING")
        else:
            facts = safety.verify_history(self.review, evidence)
        if self.history is not None:
            require(facts == self.history, "R4_JOURNAL_DRIFT")
        self.history = facts
        self.require_budget()

    def require_budget(self, minimum=0):
        require(getattr(self,"session_unreaped",False) is not True,"DB_R2_OWNED_SESSION_UNREAPED")
        if self.budget is not None:
            return self.budget.guard(minimum)
        # This still enforces approval expiry during read-only preparation.
        left = min(self.deadline-time.monotonic(), self.review["expires"]-time.time())
        require(left > 0 and left >= minimum, "DB_PHASE_DEADLINE")
        return left

    def io_timeout(self, seconds):
        return min(seconds, self.require_budget())

    def arm_budget(self):
        require(self.budget is None and self.window_end is not None, "DB_BUDGET_STATE")
        wall, mono = time.time(), time.monotonic()
        require(self.window_monotonic_end is not None, "DB_BUDGET_STATE")
        end = min(self.window_end, wall+min(self.deadline,self.window_monotonic_end)-mono)
        if isinstance(getattr(self,"deadline_ready",None),ready.Checker):
            self.deadline_ready.ping()
            self.check_trust()
            from .md08_c4b_oneshot import load_and_bind_linked_snapshot_for_worker
            self.latest_snapshot = load_and_bind_linked_snapshot_for_worker(
                projection_dir=self.paths.md06_ro,kis_shared_dir=self.paths.kis_shared,
                now=datetime.now(timezone.utc),run_budget_seconds=90)
            with ready.live_refresh_guard(self.config,self.prearm_document,self.latest_snapshot,
                    self.paths.md06_ro,self.paths.kis_shared,
                    self.deadline_ready.bound["refresh_evidence"],guard=self.require_budget) as check:
                # Do not allow ping or final checks to shift time outside the fresh window.
                budget = ready.final_window(self.prearm_document,self.latest_snapshot,
                    now=time.time(),mono=time.monotonic(),wall_end=end,
                    mono_end=min(self.deadline,self.window_monotonic_end))
                check()
                # Charge final source validation to the already reserved
                # absolute window; never rebase it on a later clock.
                budget.guard()
                self.budget = budget
            return
        budget = safety.TimeBudget.arm(end, wall=wall, monotonic=mono)
        prearm.require_full_window(budget, wall=wall, monotonic=mono)
        self.budget = budget

    def reserve_budget_record(self):
        require(self.prearm_document is not None and self.budget is not None,
                "DB_PREARM_REQUIRED")
        rec = prearm.budget_record(self.review_sha, self.prearm_sha, self.budget)
        ops.once(self.root/prearm.BUDGET_RECORD, encode(rec))
        if isinstance(self.budget,r2.Deadline):
            ops.once(self.root/r2.PHASE_RECORDS["forward"],encode(r2.phase_record(
                self.budget,self.deadline_ready.bound,self.deadline_ready.pid)))

    def select_inverse(self):
        require(self.budget is not None, "DB_BUDGET_STATE")
        require(getattr(self,"session_unreaped",False) is not True,"DB_R2_OWNED_SESSION_UNREAPED")
        if isinstance(self.budget, r2.Deadline):
            wall, mono = time.time(), time.monotonic()
            self.budget.inverse(wall=wall, monotonic=mono)
            timing_note("inverse_start", self, (wall, mono))
        else:
            self.budget.inverse()
        self.require_budget()
        if isinstance(self.budget,r2.Deadline):
            ops.once(self.root/r2.PHASE_RECORDS["inverse"],encode(r2.phase_record(
                self.budget,self.deadline_ready.bound,self.deadline_ready.pid)))

    def require_acl_window(self, phase):
        if isinstance(getattr(self,"deadline_ready",None),ready.Checker):
            require(self.budget.phase == phase,"DB_BUDGET_PHASE")
            self.require_budget()  # whole transaction is bounded at BEGIN, including COMMIT
        else:
            self.require_budget(getattr(prearm.work_envelope(),phase))

    def phase_sql_step(self):
        self.require_budget(0 if isinstance(getattr(self,"deadline_ready",None),ready.Checker) else safety.SQL_STEP_SECONDS)

    def reviewed_ca_for_probe(self):
        return site.pinned(self.config/"server-ca.crt", self.review["ca_sha256"])

    @contextmanager
    def local_admin(self):
        self.check_trust()
        require(not any(k.startswith("PG") for k in os.environ), "PG_ENV")
        if isinstance(getattr(self,"deadline_ready",None),ready.Checker):
            with r2.owned_admin(self) as bounded:
                bounded.execute(tx.IDENTITY)
                require(bounded.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()
                        == (self.review["cluster"],), "CLUSTER")
                yield bounded
            return
        import psycopg
        self.require_budget(3)
        with psycopg.connect(host=prep.admin_socket(), port=5432, user="folio", dbname="folio",
                             passfile="/dev/null", connect_timeout=3, autocommit=True,
                             options="-c statement_timeout=5000 -c lock_timeout=1000 "
                                     "-c search_path=pg_catalog,pg_temp") as db:
            bounded = BudgetConnection(db, self)
            bounded.execute(tx.IDENTITY)
            require(bounded.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()
                    == (self.review["cluster"],), "CLUSTER")
            yield bounded

    def quiet(self):
        from .md08_f5d_host import system_schedule
        from .md08_c4b_oneshot import (load_and_bind_linked_snapshot_for_worker,
            snapshot_digest, DEFAULT_OBSERVATION_MAX_AGE, earliest_md06_pressure_at)
        self.check_trust()
        require(len(self.held) == 3, "DB_LOCKS")
        for path, fd in self.held:
            _same_file(path, fd)
        require(not os.path.lexists(self.root/"pending.json"), "PENDING")
        snapshot = load_and_bind_linked_snapshot_for_worker(
            projection_dir=self.paths.md06_ro, kis_shared_dir=self.paths.kis_shared,
            now=datetime.now(timezone.utc), run_budget_seconds=90)
        require(snapshot_digest(snapshot) == self.review["projection"], "PROJECTION")
        if getattr(self, "prearm_document", None) is not None:
            prearm.verify_snapshot(self.prearm_document, snapshot, now=time.time())
        from contextlib import nullcontext
        source_guard=(ready.live_refresh_guard(self.config,self.prearm_document,snapshot,
            self.paths.md06_ro,self.paths.kis_shared,self.deadline_ready.bound["refresh_evidence"],
            guard=self.require_budget) if isinstance(getattr(self,"deadline_ready",None),ready.Checker)
            else nullcontext(lambda:None))
        with source_guard as check:
            # Read-only list; never invoke the gated worker Docker transport.
            for label in ("folio.md08.f5d", "foliosentry.md08c4b=oneshot"):
                listed = subprocess.run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
                    "ps", "-aq", "--no-trunc", "--filter", "label="+label],
                    env={"LC_ALL": "C", "HOME": "/nonexistent", "DOCKER_CONFIG": "/nonexistent"},
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=self.io_timeout(4), check=True)
                require(not listed.stdout.strip() and not listed.stderr, "DB_WORKER_RESIDUE")
            units, jobs = (r2.schedule if isinstance(getattr(self,"deadline_ready",None),ready.Checker)
                           else system_schedule)(timeout=self.io_timeout)
            now, mono = time.time(), time.monotonic()
            ops.quiet(units, jobs, now)
            pressure = earliest_md06_pressure_at(snapshot)
            end = safety.window_cutoff(now=now, expires=self.review["expires"],
                observation=snapshot.observation_written_at.timestamp(),
                max_age=DEFAULT_OBSERVATION_MAX_AGE.total_seconds(),
                timer_due=[units[name]["due_epoch"] for name in ops.UNITS],
                pressure=None if pressure is None else pressure.timestamp())
            mono_end = mono + end - now
            check()
            self.latest_snapshot = snapshot
            self.window_end = end if self.window_end is None else min(self.window_end, end)
            self.window_monotonic_end = (mono_end if self.window_monotonic_end is None
                                         else min(self.window_monotonic_end, mono_end))
            if self.budget is not None:
                self.budget.tighten(self.window_end)
                self.budget.monotonic_end = min(self.budget.monotonic_end, self.window_monotonic_end)
            self.require_budget()
            return True

    @contextmanager
    def locks(self):
        for directory in (self.root, self.paths.md08_progress, self.paths.kis_shared):
            require(directory.resolve(strict=True) == directory, "LOCK_DIRECTORY")
            ops.private(directory.lstat(), True)
        paths = (self.root/ops.LOCK, self.paths.md08_progress/ops.LOCK,
                 self.paths.kis_shared/"md06-collector.lock")
        with existing_locks(paths) as held:
            self.held = held
            try:
                self.quiet()
                yield
            finally:
                self.held = ()


class BudgetConnection:
    """Conservative admission for each existing 5s SQL statement/transaction step."""
    def __init__(self, db, machine):
        self.db, self.machine = db, machine

    def execute(self, *args, **kwargs):
        self.machine.require_budget(safety.SQL_STEP_SECONDS)
        result = self.db.execute(*args, **kwargs)
        self.machine.require_budget()
        return result

    @contextmanager
    def transaction(self):
        self.machine.require_budget(safety.SQL_STEP_SECONDS)
        with self.db.transaction():
            yield
            # If this raises, the transaction context rolls back instead of committing.
            self.machine.require_budget(safety.SQL_STEP_SECONDS)
        self.machine.require_budget()


def _proof_path(review_sha, phase):
    require(ops.hex64(review_sha) and phase in ("forward", "inverse"), "DB_PROBE_PHASE")
    return Path("/run/folio-sentry")/(review_sha+".f5n-db-"+phase+".probe")


def _root_probe(review_sha, phase):
    return _root_record(_proof_path(review_sha, phase))


def _root_record(path):
    return _root_record_snapshot(path)[0]


def root_record_identity(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid,
            st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _root_record_snapshot(path):
    require(path.resolve(strict=True) == path, "DB_PROBE_ALIAS")
    for parent in path.parents:
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and not info.st_mode & 0o022, "DB_PROBE_PARENT")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and not info.st_mode & 0o022 and 0 < info.st_size <= 8192, "DB_PROBE_OWNER")
        raw = os.read(fd, 8193)
        after, current = os.fstat(fd), path.lstat()
        require(len(raw) == info.st_size and root_record_identity(after) == root_record_identity(info)
                == root_record_identity(current), "DB_PROBE_RACE")
        value = json.loads(raw)
        require(encode(value) == raw, "DB_PROBE_CANONICAL")
        return value, root_record_identity(info)
    finally:
        os.close(fd)


def phase_review(review, phase):
    require(phase in ("forward", "inverse"), "DB_PROBE_PHASE")
    return {**review, "probe_challenge": review[
        "forward_challenge" if phase == "forward" else "rollback_challenge"]}


def independent_receipt(review, review_sha, phase, admin, connections, started):
    """Root-side observer only. Supplied connections must be fresh read-only clients.

    No connection creation, credential access, approval issuance or file publication.
    The distinct root-owned receipt is provisioned by the independent operator.
    """
    _runtime_off()
    require(os.geteuid() == 0 and ops.digest(encode(review)) == review_sha
            and site._root_pin(ANCHOR) == review_sha, "DB_PROBE_TRUST")
    validate_review(review, time.time())
    admin.execute(tx.IDENTITY)
    proof = prep._independent_checks(admin, connections, phase_review(review, phase),
                                     started, phase == "forward")
    return {**proof, "purpose": PURPOSE, "review_sha": review_sha, "phase": phase}


def verify_receipt(proof, review, review_sha, phase, generation, hba, loaded, started, now):
    require(proof.get("purpose") == PURPOSE and proof.get("review_sha") == review_sha
            and proof.get("phase") == phase, "DB_PROBE_SCOPE")
    prep.connection_receipt(proof, phase_review(review, phase), generation, hba,
                            phase == "forward", loaded, now, transition_start=started)


# Fixed metadata only: never select password/verifier or arbitrary catalog data.
ACL_OBJECT_SQL = """
SELECT kind,name,oid,xmin FROM (
 SELECT 'role' AS kind,rolname::text AS name,oid::text AS oid,xmin::text AS xmin
 FROM pg_authid WHERE rolname IN ('folio_md08_writer','folio_md08_definer')
 UNION ALL SELECT 'schema',nspname::text,oid::text,xmin::text
 FROM pg_namespace WHERE nspname='md08_restricted'
 UNION ALL SELECT 'table',c.relname::text,c.oid::text,c.xmin::text
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='md08_restricted' AND c.relkind='r'
 UNION ALL SELECT 'function',p.proname::text,p.oid::text,p.xmin::text
 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname='md08_restricted'
) s ORDER BY kind COLLATE "C",name COLLATE "C"
"""
ACL_OBJECT_NAMES = {("role","folio_md08_writer"), ("role","folio_md08_definer"),
    ("schema","md08_restricted"), ("table","approved_window"),
    ("function","write_bar"), ("function","scope_matches")}


def xid8(value):
    require(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None
            and 2 < int(value) < 2**64 and int(value) % 2**32 > 2, "DB_ACL_XID")
    return value


def acl_object_identity(db, xid):
    # xmin is the low 32-bit physical xid; also bind exact object identities.
    rows = db.execute(ACL_OBJECT_SQL).fetchall()
    require(len(rows) == len(ACL_OBJECT_NAMES)
            and {(row[0], row[1]) for row in rows} == ACL_OBJECT_NAMES, "DB_ACL_OBJECT_SET")
    low = int(xid8(xid)) % 2**32
    for row in rows:
        require(len(row) == 4 and type(row[2]) is str
                and re.fullmatch(r"[1-9][0-9]{0,9}", row[2]) is not None
                and type(row[3]) is str and row[3] == str(low), "DB_ACL_OBJECT_XID")
    return fingerprint(rows)


def acl_xact_status(db, transaction):
    result = db.execute("SELECT pg_xact_status(%s::xid8)", (xid8(transaction),)).fetchone()
    require(type(result) is tuple and len(result) == 1
            and result[0] in ("aborted", "committed"), "DB_ACL_XACT_UNKNOWN")
    return result[0]


@dataclass(frozen=True)
class Outcome:
    status: str
    stage: str
    code: str
    inverse: str


class TransitionSite(tx.ConfigFiles):
    def __init__(self, machine):
        self.machine = machine
        self.review = machine.review
        super().__init__(prep.HBA, prep.TLS, self.reload_pg)
        self.observation = None
        self.sql_generation = None
        self._phase = None
        self._target = None
        self.started = None
        self.mutation_started = False
        self._reserved = False
        self.acl_intent = None
        self.acl_ready = None
        self.acl_record_ids = {}
        self.config_owner = None

    def quiet(self):
        return self.machine.quiet()

    @contextmanager
    def local_admin(self):
        with self.machine.local_admin() as db:
            if self.sql_generation is not None:
                self._generation(db)
            yield db

    def _generation(self, db):
        require(self.sql_generation == prep.sql_postmaster_generation(db, self.review["cluster"]),
                "DB_SQL_GENERATION_DRIFT")

    def _phase_record(self, phase):
        require(self._reserved and not os.path.lexists(self.machine.root/RESULT),
                "DB_NOT_RESERVED")
        require(ops.read(self.machine.root/ATTEMPT) == encode({"purpose": PURPOSE,
            "review_sha": self.machine.review_sha, "approval": self.review["approval"],
            "production_admission": "HOLD"}), "DB_ATTEMPT_DRIFT")
        require(ops.read(self.machine.root/FORWARD) == encode({
            "review_sha": self.machine.review_sha, "phase": "forward"}), "DB_FORWARD_DRIFT")
        if phase == "inverse":
            require(self.mutation_started is True and ops.read(self.machine.root/INVERSE) ==
                    encode({"review_sha": self.machine.review_sha, "phase": "inverse"}),
                    "DB_INVERSE_DRIFT")
        else:
            require(phase == "forward" and not os.path.lexists(self.machine.root/INVERSE),
                    "DB_PHASE_DRIFT")

    def _change_enabled(self):
        self.machine.check_trust()
        if self._phase not in ("forward", "inverse") or self.observation is None:
            return False
        self._phase_record(self._phase)
        self.machine.require_budget()
        return True

    def _owned_config(self):
        require(self.config_owner is not None, "DB_CONFIG_OWNERSHIP_MISSING")
        return self.config_owner

    def _prepare_publication(self, path, old, new, before, staged):
        self.machine.require_budget()
        self._owned_config().prepare(path.name, old, new, before, staged)
        if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
            _,self._publication_witness=authority.confirm(
                self.machine,os.getpid(),self.machine.deadline_ready.pid,self._phase,return_seal=True)
        self.machine.require_budget()

    def _record_publication(self, path, raw, info):
        # Record an already completed rename even if time ran out during fsync.
        # No further mutation is authorized by recording this receipt.
        self._owned_config().published(path.name, raw, info)
        self.machine.require_budget()

    @contextmanager
    def _publication_guard(self,path,staged):
        if not isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
            yield lambda:None
            return
        seal=getattr(self,"_publication_witness",None)
        require(seal is not None,"DB_R5_PUBLICATION_WITNESS")
        witness,identity,pins=seal
        paths=[pin for pin,_ in pins]+[authority.root_path(self.machine.review_sha,self._phase)]
        paths+=list(authority.lock_paths(self.machine.root,self.machine.paths))
        # Register one combined fence for all six MD06 originals, review
        # and config/intent/lock/authority paths, before their revalidation.
        # Do not close the source fence early or adopt a different snapshot.
        directories=(path.parent,self.machine.root)
        try:
            with ready.live_refresh_guard(self.machine.config,self.machine.prearm_document,
                    self.machine.latest_snapshot,self.machine.paths.md06_ro,
                    self.machine.paths.kis_shared,witness["binding"]["refresh_evidence"],
                    guard=self.machine.require_budget,extra_paths=paths,
                    extra_directories=directories) as check:
                self._inflight=staged
                try:self._verify_config_snapshot()
                finally:self._inflight=None
                current,left=authority.state(self.machine,os.getpid(),
                    self.machine.deadline_ready.pid,self._phase)
                require(current==witness and left>0,"DB_R6_PUBLICATION_AUTHORITY")
                def final_check():
                    # Check the kernel owners AFTER MD06's last metadata IO,
                    # before the final combined event drain and rename.
                    check(before_drain=lambda:authority.verify_publication_owners(
                        self.machine,witness,os.getpid(),self.machine.deadline_ready.pid))
                yield final_check
        finally:
            self._publication_witness=None

    def _before_publish(self):
        if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
            seal=getattr(self,"_publication_witness",None)
            require(seal is not None,"DB_R5_PUBLICATION_WITNESS")
            witness,identity,pins=seal
            require(witness["phase"]==self._phase and
                    witness["binding"]["review"]==self.machine.review_sha,
                    "DB_R5_PUBLICATION_WITNESS")
            authority.verify_publication_pins(pins)
            authority.verify_witness_identity(self.machine.review_sha,self._phase,identity)
            self._publication_witness=None
        self.machine.require_budget()

    def current(self):
        return tx.Config(self._read(self.hba)[0], self._read(self.fragment)[0])

    def _observe(self, **kwargs):
        return prep.transition_config_access(self.machine, **kwargs)

    def _verify_config_snapshot(self):
        """Final local inode guard after slow metadata/SQL checks."""
        from .md08_f5i_access import directory_fd, parent_matches, read_file, file_identity
        inflight = getattr(self, "_inflight", None)
        names = ownership.ALL_FILES | ({inflight} if inflight is not None else set())
        policy = self._policy()
        with directory_fd(self.hba.parent, policy) as fd:
            require(set(os.listdir(fd)) == names, "DB_CONFIG_FILE_SET")
            rows = []
            for name in sorted(names):
                raw, info = read_file(fd, name, policy)
                rows.append((name, ops.digest(raw), file_identity(info)))
            require(set(os.listdir(fd)) == names and all(
                file_identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) == identity
                for name, _, identity in rows), "DB_CONFIG_OWNER_DRIFT")
            parent_matches(self.hba.parent, fd, policy)
            self._owned_config().verify_snapshot((file_identity(os.fstat(fd)), tuple(rows)), inflight)

    def _guard_change(self, expected, *, db=None, pending_epoch=None):
        from contextlib import nullcontext
        require(self._change_enabled() and self.quiet(), "DB_CHANGE_GUARD")
        obs = self._observe(key=self._phase == "forward",
                            inflight=getattr(self, "_inflight", None), expected=expected)
        require(obs.binding == self.observation.binding, "DB_MOUNT_OR_PROCESS_DRIFT")
        owner = self._owned_config()
        owner.verify_snapshot(obs.files, getattr(self, "_inflight", None))
        with (self.local_admin() if db is None else nullcontext(db)) as connection:
            self._generation(connection)
            prep.mapped_bytes(connection, expected)
            require(prep.transition_database_generation(self.machine, self.access)
                    == self.observation.generation, "DB_PROCESS_DRIFT")
            require(self.quiet(), "DB_PRIORITY")
            super()._guard_change(expected)
            self._generation(connection)
            epoch = site.reload_epoch(connection)
            if pending_epoch is not None:
                require(epoch == pending_epoch, "DB_RELOAD_GENERATION_DRIFT")
                owner.verify_load(epoch, pending=True)
            else:
                generation = None if owner.load_dirty() else site.config_generation(connection)
                owner.verify_load(epoch, generation)
            self._verify_config_snapshot()

    def compare_replace_reload(self, old, new):
        require(new == self._target and self._change_enabled() and old != new, "DB_TARGET")
        self._guard_change(old)
        # Inverse never replaces an unchanged file (including a partial HBA-only
        # forward publication). The shared legacy helper's contract is unchanged.
        if old.hba != new.hba:
            self._swap(self.hba, old.hba, new.hba, old)
        if old.tls != new.tls:
            self._swap(self.fragment, old.tls, new.tls, tx.Config(new.hba, old.tls))
        self._guard_change(new)
        return self.reload() is True

    def reload_pg(self):
        owner = self._owned_config()
        with self.local_admin() as db:
            self._guard_change(self._target, db=db)
            before = owner.epoch
            require(site.reload_epoch(db) == before, "DB_RELOAD_GENERATION_DRIFT")
            self.machine.require_budget(safety.SQL_STEP_SECONDS)
            owner.start_reload()
            # Bind the intent to the same files / prior epoch before signalling.
            # No retry even on ambiguous command or receipt failure.
            last = self._observe(expected=self._target)
            require(last.binding == self.observation.binding, "DB_MOUNT_OR_PROCESS_DRIFT")
            owner.verify_snapshot(last.files)
            require(site.reload_epoch(db) == before, "DB_RELOAD_GENERATION_DRIFT")
            self._verify_config_snapshot()
            require(db.execute("SELECT pg_reload_conf()").fetchone() == (True,), "DB_RELOAD")
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            self.machine.require_budget()
            # Use a new session: a session alive during SIGHUP can observe its
            # own reload time rather than the postmaster's canonical epoch.
            with self.local_admin() as db:
                epoch = site.reload_epoch(db)
                if epoch != before:
                    require(epoch > before, "DB_RELOAD_GENERATION_DRIFT")
                    self._guard_change(self._target, db=db, pending_epoch=epoch)
                    generation = site.config_generation(db)
                    require(site.reload_epoch(db) == epoch, "DB_RELOAD_GENERATION_DRIFT")
            if epoch != before:
                # Corroborate the first changed epoch in a second new session.
                # Do not adopt a later epoch if another reload raced ours.
                with self.local_admin() as db:
                    self._guard_change(self._target, db=db, pending_epoch=epoch)
                    require(site.config_generation(db) == generation
                            and site.reload_epoch(db) == epoch, "DB_RELOAD_GENERATION_DRIFT")
                    owner.finish_reload(epoch, generation)
                    self._guard_change(self._target, db=db)
                    return True
            time.sleep(.1)
        return False

    def certificate_and_route(self, plan):
        cert = site.pinned(self.machine.config/"server.crt", plan.certificate_digest)
        with self.local_admin() as db:
            prep.certificate(self.machine.reviewed_ca_for_probe(), cert, self.review["leaf_sha256"], db)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((self.machine.db_ip, 5432))
            require(sock.getsockname()[0] == plan.source, "DB_RELAY_ROUTE")

    def precheck(self, reserve):
        """All slow checks precede the one durable attempt reservation."""
        prep.dedicated_environment()
        require(self.quiet(), "DB_PRIORITY")
        self.observation = self._observe(key=True)
        self.access = self.observation.policy
        require(self.observation.volume == self.review["mount_digest"], "DB_VOLUME_PIN")
        plan = plan_from_review(self.review, self.observation.config)
        self.certificate_and_route(plan)
        for phase in ("forward", "inverse"):
            proof_path = _proof_path(self.machine.review_sha, phase)
            require(not os.path.lexists(proof_path)
                    and not os.path.lexists(proof_path.with_name(proof_path.name+".attempt"))
                    and not os.path.lexists(authority.root_path(self.machine.review_sha,phase)),
                    "DB_PROBE_REPLAY")
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            self.sql_generation = prep.sql_postmaster_generation(db, self.review["cluster"])
            require(fingerprint(self.sql_generation) == self.review["sql_generation"], "DB_START_PIN")
            self._baseline(db, plan)
            final = self._observe(key=True, expected=plan.before)
            require(final == self.observation and self.quiet(), "DB_PRECHECK_DRIFT")
            self._baseline(db, plan)
            self._generation(db)
            require(self.quiet() and self.config_matches(plan.before), "DB_FINAL_GUARD")
            # Consume the DB-only review under the advisory lock and all
            # host locks, not before the final checked SQL transaction.
            epoch, generation = site.reload_epoch(db), site.config_generation(db)
            require(generation == self.review["load_generation"], "DB_LOAD_PIN")
            self.config_owner = ownership.ConfigOwnership(self.machine.root,
                {"review_sha": self.machine.review_sha, "db_cid": self.review["db_cid"],
                 "sql_generation": fingerprint(self.sql_generation)},
                final.files, epoch, generation)
            reserve()
            self._reserved = True
        return plan

    def _baseline(self, db, plan):
        db.execute(tx.PREFLIGHT)
        require(catalog_pin(db) == self.review["baseline_catalog"], "DB_BASELINE_CATALOG")
        # Historical R4 epoch strings have a different hash contract from the
        # new composite fingerprints; verify both rather than equating them.
        history = self.machine.history
        self.machine.check_trust()
        row = db.execute("SELECT extract(epoch FROM pg_conf_load_time())::text").fetchone()
        require(history == self.machine.history and self.sql_generation is not None
                and ops.digest(self.sql_generation[1].encode()) == history["postmaster_generation"]
                and type(row) is tuple and len(row) == 1 and type(row[0]) is str
                and ops.digest(row[0].encode()) == history["load_generation"], "R4_LIVE_GENERATION")
        prep.mapped_bytes(db, plan.before)
        require(self.config_matches(plan.before) and site.config_generation(db) ==
                self.review["load_generation"], "DB_LOAD_PIN")
        require(db.execute("SELECT current_setting('ssl'), NOT EXISTS("
                           "SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL), NOT EXISTS("
                           "SELECT FROM pg_settings WHERE pending_restart)").fetchone()
                == ("off", True, True), "DB_BASELINE_LOADED")

    def begin(self, phase, target):
        require((phase == "forward" and self._phase is None) or
                (phase == "inverse" and self._phase == "forward"), "DB_PHASE")
        self._phase_record(phase)
        if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
            self.machine.deadline_ready.authorize(phase, self.machine)
            authority.confirm(self.machine,os.getpid(),self.machine.deadline_ready.pid,phase)
        self._owned_config().enter(phase)
        self._phase, self._target, self.started = phase, target, time.time()

    def probes(self, config):
        tls = self._phase == "forward"
        with self.local_admin() as db:
            self._guard_change(config, db=db)
            state = db.execute("""SELECT current_setting('ssl')='on',
                NOT EXISTS(SELECT FROM pg_settings WHERE pending_restart),
                NOT EXISTS(SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL),
                current_setting('ssl')='off' OR
                (current_setting('ssl_cert_file')='/run/md08-tls/server.crt'
                 AND current_setting('ssl_key_file')='/run/md08-tls/server.key'
                 AND current_setting('ssl_min_protocol_version') IN ('TLSv1.2','TLSv1.3'))""").fetchone()
            require(state == (tls, True, True, True), "DB_RELOAD_STATE")
            if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
                generation, hba, loaded = site.loaded_metadata(db)
            else:
                generation, hba, loaded = site.config_generation(db), site.hba_digest(db), site.reload_epoch(db)
        if tls:
            site._verify_peer(self.machine.db_ip, self.review["source"],
                              self.machine.reviewed_ca_for_probe(), self.review["leaf_sha256"],
                              timeout=self.machine.io_timeout)
        request = prearm.phase_request(review=self.review, review_sha=self.machine.review_sha,
            phase=self._phase, generation=generation, hba=hba, loaded=loaded,
            started=self.started, budget=self.machine.budget)
        prearm.validate_request(request, self.review, self.machine.review_sha, self._phase,
                                now=time.time(), monotonic=time.monotonic())
        budget_record = json.loads(ops.read(self.machine.root/prearm.BUDGET_RECORD))
        prearm.verify_budget_record(budget_record, request, self.machine.review_sha,
                                    self.machine.prearm_sha, self.machine.prearm_document)
        ops.once(self.machine.root/prearm.REQUEST_NAMES[self._phase], encode(request))
        limit = request["phase_monotonic_end"]
        if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
            receipt = self.machine.deadline_ready.phase(self._phase,request)
            proof = _root_probe(self.machine.review_sha,self._phase)
            require(ops.digest(encode(proof)) == receipt,"DB_R2_CHECKER_RECEIPT")
            from .md08_f5n_r4g_checker import verify_peer_observation
            verify_peer_observation(proof)
        else:
            while True:
                self.machine.require_budget()
                try:
                    proof = _root_probe(self.machine.review_sha, self._phase)
                    break
                except FileNotFoundError:
                    require(time.monotonic() < limit, "DB_PROBE_MISSING")
                    time.sleep(.1)
        require(ops.read(self.machine.root/prearm.REQUEST_NAMES[self._phase]) == encode(request),
                "DB_PROBE_REQUEST_DRIFT")
        prearm.verify_request_receipt(proof, request, self.review, self.machine.review_sha,
            self._phase, now=time.time(), monotonic=time.monotonic())
        verify_receipt(proof, self.review, self.machine.review_sha, self._phase,
                       generation, hba, loaded, self.started, time.time())
        with self.local_admin() as db:
            self._guard_change(config, db=db)
            require(site.config_generation(db) == generation and site.reload_epoch(db) == loaded,
                    "DB_PROBE_DRIFT")
        return generation, loaded

    def record_acl_intent(self, db, plan, generation, reload_time):
        require(self._phase == "forward" and self.acl_intent is None
                and self.acl_ready is None and type(reload_time) in (int, float)
                and math.isfinite(reload_time) and reload_time > 0, "DB_ACL_INTENT_STATE")
        generation_now = site.config_generation(db)
        require(ops.hex64(generation) and generation_now == generation
                and site.reload_epoch(db) == reload_time, "DB_ACL_GENERATION")
        xid = xid8(db.execute("SELECT pg_current_xact_id()::text").fetchone()[0])
        record = {"review_sha": self.machine.review_sha, "phase": "acl-install",
                  "db_cid": self.review["db_cid"], "sql_generation": fingerprint(self.sql_generation),
                  "generation": generation, "reload": reload_time, "hba": site.hba_digest(db),
                  "config_seal": self._owned_config().loaded_seal(),
                  "baseline_catalog": self.review["baseline_catalog"],
                  "installed_catalog": plan.acl_digest, "xid": xid}
        self.machine.require_budget(safety.SQL_STEP_SECONDS)
        self._write_acl_record(ACL_INTENT, record)
        self.acl_intent = record

    def record_acl_ready(self, db):
        intent = self.acl_intent
        require(intent is not None and self.acl_ready is None, "DB_ACL_NOT_STARTED")
        require(site.config_generation(db) == intent["generation"]
                and site.reload_epoch(db) == intent["reload"]
                and site.hba_digest(db) == intent["hba"], "DB_ACL_GENERATION")
        require(self._owned_config().loaded_seal() == intent["config_seal"],
                "DB_ACL_CONFIG_SEAL")
        ready = {"intent": ops.digest(encode(intent)),
                 "objects": acl_object_identity(db, intent["xid"])}
        self.machine.require_budget(safety.SQL_STEP_SECONDS)
        self._write_acl_record(ACL_READY, ready)
        self.acl_ready = ready

    def _write_acl_record(self, name, record):
        data = encode(record)
        ops.once(self.machine.root/name, data)
        actual, identity = ownership.read_record(self.machine.root, name)
        require(data == actual, "DB_ACL_RECORD_DRIFT")
        self.acl_record_ids[name] = identity

    def _acl_record_matches(self, name, record):
        try:
            actual, identity = ownership.read_record(self.machine.root, name)
            return actual == encode(record) and self.acl_record_ids.get(name) == identity
        except (OSError, tx.Hold):
            return False

    def verify_acl_precommit(self, db, plan):
        """Last in-transaction guard; a missing or changed receipt means abort."""
        intent, ready = self.acl_intent, self.acl_ready
        require(intent is not None and ready is not None, "DB_ACL_READY_DRIFT")
        self._guard_change(plan.candidate(), db=db)
        require(site.config_generation(db) == intent["generation"]
                and site.reload_epoch(db) == intent["reload"]
                and site.hba_digest(db) == intent["hba"], "DB_ACL_GENERATION")
        require(xid8(db.execute("SELECT pg_current_xact_id()::text").fetchone()[0]) == intent["xid"]
                and catalog_pin(db) == plan.acl_digest
                and acl_object_identity(db, intent["xid"]) == ready["objects"], "DB_ACL_PRECOMMIT")
        self._verify_config_snapshot()
        require(self._owned_config().loaded_seal() == intent["config_seal"], "DB_ACL_CONFIG_SEAL")
        # Read both durable records last, immediately before BudgetConnection's
        # existing COMMIT time guard. No SQL mutation follows this check.
        require(self._acl_record_matches(ACL_INTENT, intent)
                and self._acl_record_matches(ACL_READY, ready)
                and ready["intent"] == ops.digest(encode(intent))
                and not any(os.path.lexists(self.machine.root/name)
                            for name in (ACL_COMMIT, ACL_INVERSE)), "DB_ACL_PRECOMMIT_RECORD")
        self.machine.require_budget(safety.SQL_STEP_SECONDS)

    def record_acl_inverse(self):
        record = {"ready": self.acl_ready, "review_sha": self.machine.review_sha,
                  "phase": "acl-inverse"}
        self._write_acl_record(ACL_INVERSE, record)
        return record

    def verify_acl_inverse_precommit(self, db, current, record):
        self._guard_change(current, db=db)
        intent, ready = self.acl_intent, self.acl_ready
        require(intent is not None and ready is not None
                and acl_xact_status(db, intent["xid"]) == "committed"
                and catalog_pin(db) == self.review["rollback_catalog"]
                and site.config_generation(db) == intent["generation"]
                and site.reload_epoch(db) == intent["reload"]
                and site.hba_digest(db) == intent["hba"], "DB_ACL_INVERSE_PRECOMMIT")
        self._verify_config_snapshot()
        require(self._owned_config().loaded_seal() == intent["config_seal"], "DB_ACL_CONFIG_SEAL")
        require(self._acl_record_matches(ACL_INTENT, intent)
                and self._acl_record_matches(ACL_READY, ready)
                and self._acl_record_matches(ACL_INVERSE, record)
                and (not os.path.lexists(self.machine.root/ACL_COMMIT) or
                     ops.read(self.machine.root/ACL_COMMIT) == encode(ready)),
                "DB_ACL_INVERSE_RECORD_DRIFT")
        self.machine.require_budget(safety.SQL_STEP_SECONDS)

    def own_acl(self, db, *, installed):
        """Never remove an ACL just because it happens to match the target digest."""
        if self.acl_intent is None:
            require(not any(os.path.lexists(self.machine.root/name)
                            for name in (ACL_INTENT, ACL_READY, ACL_COMMIT, ACL_INVERSE))
                    and not installed, "DB_ACL_NOT_OWNED")
            return
        intent = self.acl_intent
        require(self._acl_record_matches(ACL_INTENT, intent)
                and intent["review_sha"] == self.machine.review_sha
                and intent["db_cid"] == self.review["db_cid"]
                and intent["sql_generation"] == fingerprint(self.sql_generation), "DB_ACL_INTENT_DRIFT")
        require(self._owned_config().loaded_seal() == intent["config_seal"], "DB_ACL_CONFIG_SEAL")
        status = acl_xact_status(db, intent["xid"])
        if not installed:
            require(status == "aborted"
                    and not os.path.lexists(self.machine.root/ACL_COMMIT), "DB_ACL_BASELINE_UNCERTAIN")
            if self.acl_ready is None:
                require(not os.path.lexists(self.machine.root/ACL_READY), "DB_ACL_READY_DRIFT")
            else:
                require(self._acl_record_matches(ACL_READY, self.acl_ready),
                        "DB_ACL_READY_DRIFT")
            return
        require(status == "committed" and self.acl_ready is not None
                and self._acl_record_matches(ACL_READY, self.acl_ready)
                and self.acl_ready["intent"] == ops.digest(encode(intent))
                and acl_object_identity(db, intent["xid"]) == self.acl_ready["objects"],
                "DB_ACL_NOT_OWNED")
        require(site.config_generation(db) == intent["generation"]
                and site.reload_epoch(db) == intent["reload"]
                and site.hba_digest(db) == intent["hba"], "DB_ACL_GENERATION")
        if os.path.lexists(self.machine.root/ACL_COMMIT):
            require(ops.read(self.machine.root/ACL_COMMIT) == encode(self.acl_ready),
                    "DB_ACL_COMMIT_DRIFT")

    def _post_acl_catalog(self, phase, expected, generation, hba, loaded):
        if not isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
            return  # legacy/offline path still gated separately; no live promotion
        from . import md08_f5n_r4g_checker as check
        proof = _root_probe(self.machine.review_sha,phase)
        request = check.request_catalog(self.machine,phase,expected,generation,hba,loaded,proof)
        path = self.machine.root/CATALOG_REQUESTS[phase]
        ops.once(path,encode(request))
        digest = self.machine.deadline_ready.catalog(phase,request)
        receipt, identity = _root_record_snapshot(check.catalog_path(self.machine.review_sha,phase))
        self.machine.require_budget()
        require(ops.digest(encode(receipt)) == digest and ops.read(path) == encode(request),
                "R4G_CATALOG_RECEIPT_DRIFT")
        check.verify_catalog_receipt(receipt,request,self.review)
        require(_root_record_snapshot(check.catalog_path(self.machine.review_sha,phase))
                == (receipt,identity), "R4G_CATALOG_RECEIPT_DRIFT")
        self.machine.require_budget()

    def install(self, plan):
        target = plan.candidate()
        require(self._reserved and self._phase is None and self.quiet(), "DB_NOT_RESERVED")
        # Durable phase record precedes any potential config mutation.
        ops.once(self.machine.root/FORWARD, encode({"review_sha": self.machine.review_sha,
                                                  "phase": "forward"}))
        self.begin("forward", target)
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            self._baseline(db, plan)
            self._guard_change(plan.before, db=db)
        self.mutation_started = True
        require(self.compare_replace_reload(plan.before, target), "DB_APPLY")
        generation, reload_time = self.probes(target)
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            db.execute(tx.PREFLIGHT)
            require(catalog_pin(db) == self.review["baseline_catalog"], "DB_BASELINE_CATALOG")
            self._guard_change(target, db=db)
            loaded = site.config_generation(db)
            require(loaded == generation and site.reload_epoch(db) == reload_time,
                    "DB_PROBE_GENERATION_DRIFT")
            self.record_acl_intent(db, plan, generation, reload_time)
            (self.machine.require_acl_window("forward") if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker)
                 else self.machine.require_budget(prearm.work_envelope().forward))
            for statement in tx.INSTALL:
                (self.machine.phase_sql_step() if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker)
                 else self.machine.require_budget(safety.SQL_STEP_SECONDS))
                db.execute(statement)
            db.execute(tx.REVOKE_GUARD)
            require(catalog_pin(db) == plan.acl_digest, "DB_INSTALLED_CATALOG")
            self._guard_change(target, db=db)
            require(site.config_generation(db) == loaded, "DB_LOAD_DRIFT")
            self.record_acl_ready(db)
            self.verify_acl_precommit(db, plan)
            timing_note("acl_commit_expected", db)
        # Confirm commit, no lease/login or approved window.
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            db.execute(tx.REVOKE_GUARD)
            require(catalog_pin(db) == plan.acl_digest, "DB_INSTALLED_CATALOG")
            self._guard_change(target, db=db)
            require(site.config_generation(db) == loaded, "DB_LOAD_DRIFT")
            self.own_acl(db, installed=True)
        self.machine.require_budget()
        ops.once(self.machine.root/ACL_COMMIT, encode(self.acl_ready))
        self.machine.require_budget()
        self._post_acl_catalog("forward","installed",generation,self.acl_intent["hba"],reload_time)

    def inverse(self, plan):
        """One conditional inverse, including ambiguous commit/readback failures.

        Unknown ACL, bytes, generation, locks, timer or pending state => HOLD.
        No DROP CASCADE, termination, restart, retry or fresh approval.
        """
        target = plan.candidate()
        self.begin("inverse", plan.before)
        current = self.current()
        require(current in (plan.before, target, tx.Config(target.hba, plan.before.tls)),
                "DB_INVERSE_PAIR")
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            self._guard_change(current, db=db)
            actual = catalog_pin(db)
            if actual == self.review["baseline_catalog"] and current == plan.before:
                self.own_acl(db, installed=False)
                db.execute(tx.PREFLIGHT)
                require(self._owned_config().no_mutation()
                        and site.config_generation(db) == self.review["load_generation"],
                        "DB_CONFIG_BASELINE_UNCERTAIN")
                # Exact original inodes and generation: do not rewrite or reload.
                return "NO_MUTATION_VERIFIED"
            if actual == plan.acl_digest:
                require(current == target, "DB_INVERSE_ACL_PAIR")
                self.own_acl(db, installed=True)
                db.execute(tx.REVOKE_GUARD)
                self.machine.require_budget(safety.SQL_STEP_SECONDS)
                inverse_record = self.record_acl_inverse()
                (self.machine.require_acl_window("inverse") if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker)
                 else self.machine.require_budget(prearm.work_envelope().inverse))
                for statement in tx.REMOVE:
                    (self.machine.phase_sql_step() if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker)
                     else self.machine.require_budget(safety.SQL_STEP_SECONDS))
                    db.execute(statement)
                db.execute(tx.PREFLIGHT)
                require(catalog_pin(db) == self.review["rollback_catalog"], "DB_INVERSE_CATALOG")
                require(site.config_generation(db) == self.acl_intent["generation"]
                        and site.reload_epoch(db) == self.acl_intent["reload"]
                        and site.hba_digest(db) == self.acl_intent["hba"], "DB_ACL_GENERATION")
                expected_final = self.review["rollback_catalog"]
                self.verify_acl_inverse_precommit(db, current, inverse_record)
            else:
                require(actual == self.review["baseline_catalog"], "DB_UNKNOWN_CATALOG")
                self.own_acl(db, installed=False)
                db.execute(tx.PREFLIGHT)
                expected_final = self.review["baseline_catalog"]
                self._guard_change(current, db=db)
        # Always reload, including exact original bytes after an interrupted swap.
        require(self.compare_replace_reload(current, plan.before), "DB_INVERSE_CONFIG")
        generation, loaded = self.probes(plan.before)
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            self._guard_change(plan.before, db=db)
            db.execute(tx.PREFLIGHT)
            require(catalog_pin(db) == expected_final
                    and site.config_generation(db) == generation and site.reload_epoch(db) == loaded,
                    "DB_INVERSE_VERIFY")
        if isinstance(getattr(self.machine,"deadline_ready",None),ready.Checker):
            proof = _root_probe(self.machine.review_sha,"inverse")
            self._post_acl_catalog("inverse",
                "inverse" if expected_final == self.review["rollback_catalog"]
                and os.path.lexists(self.machine.root/ACL_INVERSE) else "baseline",
                generation,proof["hba"],loaded)
        return "VERIFIED"


def _production_attempt(machine):
    ops.once(machine.root/ATTEMPT, encode({"purpose": PURPOSE,
        "review_sha": machine.review_sha, "approval": machine.review["approval"],
        "production_admission": "HOLD"}))


def _production_final_history(machine):
    evidence = site.pinned(machine.config/"evidence.json",machine.review["evidence"])
    facts, identity = safety.bind_history(machine.review,evidence)
    require(facts == machine.history and identity == machine.history_identity,"R4_JOURNAL_DRIFT")


def execute_once(machine, boundary):
    """Production engine always selects fixed production reservation/history."""
    return _execute_once(machine,boundary,_production_attempt,_production_final_history)


def _execute_once(machine, boundary, record_attempt, final_history, *, final_start=None, before_inverse=None, phase_start=None, validation_finish=None):
    """Shared execution engine. Only the separate, pinned validation runtime
    may call this private core with its own isolated reservation/history.
    apply_reviewed never accepts injectable callbacks or a validation switch.
    """
    with machine.locks():
        require(not any(os.path.lexists(machine.root/name)
                        for name in RECORDS), "DB_TRANSITION_REPLAY")
        reserved = False
        def reserve():
            nonlocal reserved
            require(not reserved and machine.quiet(), "DB_RESERVATION")
            machine.arm_budget()
            if phase_start is not None:phase_start(machine.budget)
            timing_note("reserved", machine)
            machine.reserve_budget_record()
            # O_EXCL + fsync before the first possible DB/config mutation.
            record_attempt(machine)
            reserved = True
        try:
            plan = boundary.precheck(reserve)
            require(reserved, "DB_NOT_RESERVED")
        except Exception as exc:
            if not reserved:
                raise
            outcome = Outcome("HOLD", "PRECHECK", error_code(exc), "NOT_STARTED")
            ops.once(machine.root/RESULT, encode({**outcome.__dict__, "purpose": PURPOSE,
                "review_sha": machine.review_sha, "production_admission": "HOLD"}))
            return outcome
        try:
            boundary.install(plan)
        except Exception as exc:
            code = error_code(exc)
            timing_note("forward_end", machine, code)
            if boundary.mutation_started is not True:
                outcome = Outcome("HOLD", "FORWARD", code, "NOT_STARTED")
            else:
                try:
                    require(getattr(machine,"session_unreaped",False) is not True,"DB_R2_OWNED_SESSION_UNREAPED")
                    if before_inverse is not None:
                        before_inverse(machine,code)
                    machine.select_inverse()
                    if phase_start is not None:phase_start(machine.budget)
                    require(machine.quiet(), "DB_PRIORITY")
                    ops.once(machine.root/INVERSE, encode({"review_sha": machine.review_sha,
                                                          "phase": "inverse"}))
                    inverse = boundary.inverse(plan)
                    require(inverse in ("VERIFIED", "NO_MUTATION_VERIFIED"), "DB_INVERSE_RESULT")
                    timing_note("inverse_end", machine)
                except Exception as inverse_error:
                    outcome = Outcome("HOLD", "FORWARD", code, "HOLD_"+error_code(inverse_error))
                else:
                    outcome = Outcome("HOLD", "FORWARD", code, inverse)
        else:
            timing_note("forward_end", machine)
            outcome = Outcome("PASS_DB_TRANSITION_ONLY", "POSTCHECK", "NONE", "NOT_REQUIRED")
        finally:
            boundary._phase = None
        # Final slack protects full historical readback and result publication.
        if isinstance(getattr(machine,"budget",None),r2.Deadline):
            try:
                if final_start is None:machine.budget.begin_final()
                else:final_start(machine.budget)
                machine.budget.final_guard()
                final_history(machine)
                machine.budget.final_guard()
                if isinstance(getattr(machine,"deadline_ready",None),ready.Checker):
                    machine.deadline_ready.finalize(machine,outcome)
                    machine.budget.final_guard()
                if validation_finish is not None:
                    validation_finish(machine,outcome)
                    machine.budget.final_guard()
            except Exception as exc:
                outcome = Outcome("HOLD","FINAL",error_code(exc),outcome.inverse)
        # R2 RESULT is provisional even when all SQL checks passed. Never
        # persist a standalone PASS which could have completed after a blocked
        # fsync. Final adjudication consumes the separate timing observation.
        if isinstance(getattr(machine,"budget",None),r2.Deadline):
            provisional = encode({**outcome.__dict__, "status":"HOLD",
                "candidate_status":outcome.status, "candidate_code":outcome.code,
                "code":"DB_R2_FINAL_CONFIRMATION_PENDING", "purpose":PURPOSE,
                "review_sha":machine.review_sha,"production_admission":"HOLD"})
            ops.once(machine.root/RESULT,provisional)
            try:
                machine.budget.final_guard()
                ops.once(machine.root/r2.FINAL_RECORD,encode({"result_sha":ops.digest(provisional),
                    "review_sha":machine.review_sha,"wall_end":machine.budget.wall_end,
                    "monotonic_end":machine.budget.monotonic_end,
                    "final_wall_end":machine.budget.final_wall_end,
                    "final_monotonic_end":machine.budget.final_mono_end,
                    "observed_wall":time.time(),"observed_monotonic":time.monotonic(),
                    "candidate_status":outcome.status,"production_admission":"HOLD"}))
                machine.budget.final_guard()
            except Exception as exc:
                ops.once(machine.root/r2.LATE_RECORD,encode({"result_sha":ops.digest(provisional),
                    "code":error_code(exc),"production_admission":"HOLD"}))
                return Outcome("HOLD","FINAL",error_code(exc),outcome.inverse)
            return outcome
        # If result publication fails, reservation still prevents any replay.
        ops.once(machine.root/RESULT, encode({**outcome.__dict__,
            "purpose": PURPOSE, "review_sha": machine.review_sha, "production_admission": "HOLD"}))
        return outcome


def apply_reviewed(review_sha):
    """Explicit DB-only entrypoint; absent separate root pin is default HOLD."""
    try:
        machine = TransitionMachine(review_sha)
        # Existing per-statement limits cannot fit the 60s freshness window.
        # Stop before checks that could write, before any reservation or root publication.
        if not r2.LIVE_ENABLED:
            prearm.require_static_feasible()
        machine.bind_prearm()
        require(r2.LIVE_ENABLED,"DB_R2_LIVE_OFF")
        machine.deadline_ready = ready.connect_checker(machine)
        try:
            outcome = execute_once(machine, TransitionSite(machine))
        finally:
            machine.deadline_ready.close()
        timing_note("complete", machine, outcome)
        return outcome
    except Exception as exc:
        raise tx.Hold(error_code(exc)) from None
