"""One reviewed window per execution. No automatic replay or pending clearance."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Protocol
from uuid import UUID

from .md08_f5d_transition import require, Hold

ENABLED = False
UNITS = {"foliosentry-collect-kr.timer": "foliosentry-collect@KR.service",
         "foliosentry-collect-us.timer": "foliosentry-collect@US.service",
         "foliosentry-backup.timer": "foliosentry-backup.service"}
LOG = {"Type": "local", "Config": {"max-size": "1m", "max-file": "1", "compress": "false"}}
LOCK = "md08c4b-launcher.lock"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hex64(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


@dataclass(frozen=True)
class Run:
    approval: str
    job: str
    attempt: str
    key: str
    instrument: str
    first: str
    last: str
    start: str
    end: str
    expiry: int
    snapshot: str
    image: str
    release: str
    evidence: str

    def scope(self):
        return (self.approval, self.job, self.attempt, self.key, self.instrument,
                *map(date.fromisoformat, (self.first, self.last, self.start, self.end)), self.expiry)

    def expiry_iso(self):
        return datetime.fromtimestamp(self.expiry, timezone.utc).isoformat()

    def encode(self):
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()

    @property
    def uid(self):
        return digest(self.encode())

    def validate(self):
        require(bool(re.fullmatch("F5D-[0-9a-f]{32}", self.approval)), "APPROVAL")
        for value in (self.job, self.attempt, self.instrument):
            require(str(UUID(value)) == value and UUID(value).int > 0, "UUID")
        require(self.key in ("KR:005930", "US:AAPL") and type(self.expiry) is int, "PILOT")
        require(all(map(hex64, (self.snapshot, self.evidence))) and
                bool(re.fullmatch("sha256:[a-f0-9]{64}", self.image)) and
                bool(re.fullmatch("[a-f0-9]{40}", self.release)), "PINS")
        first, last, start, end = self.scope()[5:9]
        require((self.first, self.last, self.start, self.end) ==
                tuple(d.isoformat() for d in (first, last, start, end)), "DATE_FORMAT")
        require((last-first).days == 364 and first <= start <= end <= last and
                (last-end).days % 100 == 0 and (end-start).days == min(99, (end-first).days),
                "WINDOW")


def quiet(units, jobs, now):
    require(jobs == [] and set(units) == set(UNITS) | set(UNITS.values()), "JOBS")
    for timer, service in UNITS.items():
        for name, active, sub in ((timer, "active", "waiting"), (service, "inactive", "dead")):
            item = units[name]
            require(tuple(item.get(k) for k in ("Id", "LoadState", "ActiveState", "SubState"))
                    == (name, "loaded", active, sub), "UNIT")
        due = units[timer].get("due_epoch")
        require(units[timer].get("Unit") == service and type(due) is int and
                due - now >= 600, "TIMER")


def private(info, directory=False):
    require(info.st_uid == os.geteuid() and
            (info.st_mode == stat.S_IFDIR | 0o700 if directory else
             info.st_mode == stat.S_IFREG | 0o600 and info.st_nlink == 1), "PRIVATE")


@contextmanager
def locked(path):
    require(path.resolve(strict=True) == path, "ALIAS")
    private(path.lstat(), True)
    fd = os.open(path / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        private(os.fstat(fd))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def sync(root):
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def once(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        private(os.fstat(fd))
        require(os.write(fd, data) == len(data), "SHORT_WRITE")
        os.fsync(fd)
    finally:
        os.close(fd)
    sync(path.parent)


def read(path, *, limit=8192):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        private(info)
        data = os.read(fd, limit + 1)
        require(len(data) == info.st_size <= limit and bool(data), "RECORD")
        return data
    finally:
        os.close(fd)


def owned(run, cid, obj):
    require(hex64(cid) and obj["Id"] == cid and obj["Image"] == run.image and
            obj["Name"] == "/md08-f5d-" + run.uid and
            obj["Config"]["Labels"].get("folio.md08.f5d") == run.uid, "FOREIGN")


def watchdog(host, run, deadline):
    units, jobs = host.schedule()
    current = host.snapshot()
    priority = host.md06_idle()
    now = time.time()
    quiet(units, jobs, now)
    require(current == run.snapshot and priority is True, "PRIORITY")
    require(time.monotonic() < deadline and 0 < run.expiry - now <= 600, "EXPIRED")


class Host(Protocol):
    """Privileged adapters must be deadline bounded, never accept worker-supplied targets."""
    def schedule(self): ...
    def snapshot(self): ...
    def md06_idle(self): ...
    def verify_owner_and_release(self, run): ...
    def prepare(self, run, deadline): ...
    def lease(self, run, deadline): ...
    def create_stopped(self, run, deadline): ...
    def inspect(self, cid): ...
    def verify_policy(self, run, obj): ...
    def start(self, cid): ...
    def poll(self, cid, timeout): ...
    def remove_exact(self, run, cid): ...
    def absent(self, run): ...
    def revoke_and_check(self, run): ...
    def observe(self, run): ...


@dataclass(frozen=True)
class Observation:
    binding: str
    intent: str
    charged: int
    expected_rows: str
    database_rows: str
    commit: str
    progress: str
    terminal: str


def reconcile(run, facts, started):
    require(facts.binding == run.uid and type(facts.charged) is int and
            hex64(facts.expected_rows) and facts.expected_rows == facts.database_rows, "DB_DRIFT")
    if not started:
        require((facts.intent, facts.charged, facts.commit, facts.progress, facts.terminal)
                == ("NONE", 0, "NONE", "UNCHANGED", "NEVER_STARTED"), "START_UNKNOWN")
        return "UNSTARTED"
    require((facts.intent, facts.charged, facts.commit, facts.progress, facts.terminal)
            == ("REQUEST_ATTEMPTED", 1, "CONFIRMED", "ADVANCED_ONCE", "EXIT_0"),
            "REVIEW_REQUIRED")
    return "COMMITTED"


# Only recovery under the registry and launcher locks can bind this context.
# Never change execution/transition constants. No context propagation to a worker.
_recovery = ContextVar("f5d_recovery", default=None)


def recovering(*, site=None, run=None, cid=None):
    binding = _recovery.get()
    if binding is None:
        return False
    machine, target, saved = binding
    return ((site is None or machine is site) and (run is None or target == run)
            and (cid is None or (hex64(cid) and cid == saved)))


def _recover_locked(root, host, run):
    require(not recovering() and host.site.root == root and
            host.site.review["owner_sha256"] == run.uid, "RECOVERY_BINDING")
    for name in ("pending.json", run.approval, run.attempt):
        require(read(root/name) == run.encode(), "RECOVERY_RECORD")
    # A damaged CID forbids removal, but must not prevent exact SQL revocation.
    path = root/(run.uid+".cid")
    try:
        cid = read(path).decode("ascii")
    except (OSError, UnicodeError, Hold):
        cid = None
    if not hex64(cid):
        cid = None
    token = _recovery.set((host.site, run, cid))
    try:
        return _finish(root, host, run, True)
    finally:
        _recovery.reset(token)


def _contain(root, host, run):
    pending = root / "pending.json"
    require((ENABLED or recovering(run=run)) and read(root / run.approval) == run.encode() and
            read(root / run.attempt) == run.encode(), "SPENT")
    require((ENABLED or recovering(run=run)) and read(pending) == run.encode(), "PENDING")
    identity = pending.lstat()
    prefix = root / run.uid
    cid_file = prefix.with_suffix(".cid")
    started = os.path.lexists(prefix.with_suffix(".start"))
    try:
        if os.path.lexists(cid_file):
            cid = read(cid_file).decode()
            require(hex64(cid), "CID")
            obj = host.inspect(cid)
            if obj is not None:
                owned(run, cid, obj)
                if not started:
                    require(obj["State"]["Status"] == "created", "UNEXPECTED_START")
                host.remove_exact(run, cid)
        require(host.absent(run), "RESIDUAL")
    finally:
        require(host.revoke_and_check(run), "REVOCATION")
    return pending, prefix, cid_file, started, identity


def _finish(root, host, run, recovery):
    pending, prefix, cid_file, started, identity = _contain(root, host, run)
    require(read(root / run.approval) == run.encode() and
            read(root / run.attempt) == run.encode(), "SPENT")
    if started:
        require(read(prefix.with_suffix(".start")) == read(cid_file), "START")
    verdict = reconcile(run, host.observe(run), started)
    require(recovery or verdict == "COMMITTED", "NOT_COMMITTED")
    receipt = prefix.with_suffix(".result")
    data = run.encode() + b"\n" + verdict.encode()
    if not os.path.lexists(receipt):
        once(receipt, data)
    require(read(receipt) == data and read(pending) == run.encode(), "RESULT_DRIFT")
    sync(root)
    require(os.path.samestat(identity, pending.lstat()), "PENDING_REPLACED")
    pending.unlink()
    sync(root)
    return verdict


def _supervise(root, host, run):
    require(ENABLED and not recovering(), "F5D_OFF")
    run.validate()
    deadline = time.monotonic() + 90
    require(not os.path.lexists(root / "pending.json"), "PENDING")
    if os.path.lexists(root/run.attempt) or os.path.lexists(root/run.approval):
        raise FileExistsError("ALREADY_SPENT")
    require(host.verify_owner_and_release(run), "UNREVIEWED")
    watchdog(host, run, deadline)
    # Before any spend, credential, Docker create or pending. Capture failures
    # leave neither a consumed authorization nor a pending with no baseline.
    host.prepare(run, deadline)
    require(time.monotonic() < deadline and 0 < run.expiry - time.time() <= 600, "EXPIRED")
    once(root / run.approval, run.encode())
    once(root / run.attempt, run.encode())
    once(root / "pending.json", run.encode())
    try:
        require(host.lease(run, deadline), "CREDENTIALS")
        require(time.monotonic() < deadline and time.time() < run.expiry, "EXPIRED")
        cid = host.create_stopped(run, deadline)
        require(hex64(cid), "CID")
        obj = host.inspect(cid)
        owned(run, cid, obj)
        once(root / (run.uid + ".cid"), cid.encode())
        config = obj["HostConfig"]
        require(obj["State"]["Status"] == "created" and config["LogConfig"] == LOG and
                config["NetworkMode"] == "none" and config["ReadonlyRootfs"] is True and
                config["Privileged"] is False and config["RestartPolicy"]["Name"] == "no",
                "ISOLATION")
        require(host.verify_policy(run, obj), "POLICY")
        watchdog(host, run, deadline)
        once(root / (run.uid + ".start"), cid.encode())
        watchdog(host, run, deadline)
        host.start(cid)
        while True:
            watchdog(host, run, deadline)
            remaining = deadline - time.monotonic()
            require(remaining > 0, "EXPIRED")
            status = host.poll(cid, timeout=min(1, remaining))
            if status is not None:
                require(type(status) is int and status == 0, "WORKER")
                require(time.monotonic() < deadline, "EXPIRED")
                break
    except BaseException:
        # Contain immediately, but never adjudicate an exceptional exit automatically.
        _contain(root, host, run)
        raise
    return _finish(root, host, run, False)


def supervise(host: Host, run: Run, *, recover=False):
    require(type(recover) is bool and (ENABLED or recover) and not recovering(), "F5D_OFF")
    from .md08_f5d_host import SupervisorHost
    from .md08_f5d_site import MiniPC
    require(type(host) is SupervisorHost and type(host.site) is MiniPC, "SITE")
    state = Path.home() / ".local/state"
    root = state / "folio-sentry-md08-watchdog"
    run.validate()
    with locked(root), locked(state / "folio-sentry/md08-progress"):
        if recover:
            host.site.verify_recovery_pin(run)
            return _recover_locked(root, host, run)
        return _supervise(root, host, run)
