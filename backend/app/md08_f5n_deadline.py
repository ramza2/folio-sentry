"""R4-E-R6 candidate: common monotonic/wall deadline, owned session and host reads.

The live entry remains hard OFF until independent real-path timing/readiness
evidence has been reviewed. No environment or CLI override exists.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import time

from . import md08_f5n_safety as safety
from . import md08_f5d_ops as ops
from .md08_f5d_transition import Hold, require

LIVE_ENABLED = False
FORWARD_SECONDS = 25.
INVERSE_SECONDS = 25.
FINAL_SECONDS = 5.
ARM_AGE_SECONDS = 5.
HANDOFF_SECONDS = 2.
REAP_SECONDS = .2
TRANSACTION_SECONDS = 8.
SQL_MILLISECONDS = 5000
LOCK_MILLISECONDS = 1000
# Internal dispatch must retain time for timeout setup/revalidation/readback.
# Server timeout is shortened, never increased beyond the original 5s.
DISPATCH_MARGIN_SECONDS = .05
FRAME_CAP = 4 * 1024 * 1024
PHASE_RECORDS = {p:"f5n-db-r2-"+p+".deadline.json" for p in ("forward","inverse")}
RELOAD_DISPATCH = {p:"f5n-db-r3-"+p+".reload-dispatch.json" for p in ("forward","inverse")}
FINAL_RECORD = "f5n-db-r2.final-observation.json"
LATE_RECORD = "f5n-db-r2.final-late.json"
# Session startup is restricted, not a new service principal or approval.
OPTIONS = ("-c statement_timeout=5000 -c lock_timeout=1000 "
           "-c transaction_timeout=8000 -c search_path=pg_catalog,pg_temp")


@dataclass
class Deadline(safety.TimeBudget):
    phase_wall_end: float = 0.
    phase_mono_end: float = 0.
    final_wall_end: float = 0.
    final_mono_end: float = 0.

    @classmethod
    def reserve(cls, wall_end, mono_end, observation, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if monotonic is None else monotonic
        require(all(type(n) in (float, int) and math.isfinite(n)
                    for n in (wall_end, mono_end, observation, wall, mono)), "DB_BUDGET_CLOCK")
        need = FORWARD_SECONDS + INVERSE_SECONDS + FINAL_SECONDS
        left = min(wall_end-wall, mono_end-mono, observation+60-wall)
        require(0 <= wall-observation <= ARM_AGE_SECONDS and left >= need,
                "DB_R2_FINAL_WINDOW")
        # Existing external deadlines are never extended. Deliberately reserve
        # exactly 55s; extra freshness cannot be borrowed by the forward path.
        # Match the verifier's common-deadline cap exactly, even when
        # equivalent floating-point expressions round differently.
        reserved_wall, reserved_mono = wall+need, mono+need
        reserve = FINAL_SECONDS+HANDOFF_SECONDS+INVERSE_SECONDS
        return cls(reserved_wall, reserved_mono, "forward",
                   min(wall+FORWARD_SECONDS-HANDOFF_SECONDS, reserved_wall-reserve),
                   min(mono+FORWARD_SECONDS-HANDOFF_SECONDS, reserved_mono-reserve))

    def remaining(self, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if monotonic is None else monotonic
        require(all(math.isfinite(v) for v in (wall, mono)), "DB_BUDGET_CLOCK")
        reserve = FINAL_SECONDS + HANDOFF_SECONDS + (INVERSE_SECONDS if self.phase == "forward" else 0)
        return min(self.wall_end-wall-reserve, self.monotonic_end-mono-reserve,
                   self.phase_wall_end-wall, self.phase_mono_end-mono)

    def inverse(self, *, wall=None, monotonic=None):
        require(self.phase == "forward", "DB_BUDGET_PHASE")
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if monotonic is None else monotonic
        require(all(math.isfinite(v) for v in (wall, mono)), "DB_BUDGET_CLOCK")
        require(min(self.wall_end-wall, self.monotonic_end-mono) >=
                INVERSE_SECONDS + FINAL_SECONDS, "DB_R2_INVERSE_RESERVE")
        self.phase = "inverse"
        self.phase_wall_end = min(self.wall_end-FINAL_SECONDS-HANDOFF_SECONDS, wall+INVERSE_SECONDS-HANDOFF_SECONDS)
        self.phase_mono_end = min(self.monotonic_end-FINAL_SECONDS-HANDOFF_SECONDS, mono+INVERSE_SECONDS-HANDOFF_SECONDS)
        self.guard(wall=wall, monotonic=mono)

    def begin_final(self, *, wall=None, monotonic=None):
        require(self.final_wall_end == self.final_mono_end == 0., "DB_R3_FINAL_REENTRY")
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if monotonic is None else monotonic
        require(all(math.isfinite(v) for v in (wall,mono)), "DB_BUDGET_CLOCK")
        self.final_wall_end=min(self.wall_end,wall+FINAL_SECONDS)
        self.final_mono_end=min(self.monotonic_end,mono+FINAL_SECONDS)

    def final_guard(self, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if monotonic is None else monotonic
        require(min(self.wall_end-wall,self.monotonic_end-mono,
                    (self.final_wall_end or self.wall_end)-wall,
                    (self.final_mono_end or self.monotonic_end)-mono) > 0,
                "DB_R2_FINAL_DEADLINE")



def phase_record(budget, bound, pid):
    require(type(pid) is int and pid > 0 and type(budget) is Deadline,"DB_R2_PHASE_RECORD")
    budget.guard()
    return {"phase":budget.phase,"binding":bound,"checker_pid":pid,
            "wall_end":budget.wall_end,"mono_end":budget.monotonic_end,
            "phase_wall_end":budget.phase_wall_end,"phase_mono_end":budget.phase_mono_end}


def verify_phase_record(record, common, bound, pid, phase, *, now, mono, request=None):
    require(type(record) is dict and set(record) == {"phase","binding","checker_pid",
        "wall_end","mono_end","phase_wall_end","phase_mono_end"} and record["phase"] == phase
        and record["binding"] == bound and record["checker_pid"] == pid,
        "DB_R2_PHASE_RECORD")
    require(all(type(record[k]) in (int,float) and math.isfinite(record[k]) for k in
                ("wall_end","mono_end","phase_wall_end","phase_mono_end")),"DB_R2_PHASE_CLOCK")
    reserve = FINAL_SECONDS+HANDOFF_SECONDS+(INVERSE_SECONDS if phase == "forward" else 0)
    require(record["wall_end"] <= common["wall_end"] and record["mono_end"] <= common["monotonic_end"]
            and now < record["phase_wall_end"] <= common["wall_end"]-reserve
            and mono < record["phase_mono_end"] <= common["monotonic_end"]-reserve,
            "DB_R2_PHASE_EXTENSION")
    require(now < record["wall_end"]-reserve and mono < record["mono_end"]-reserve,
            "DB_R2_PHASE_EXTENSION")
    if request is not None:
        require(request["expires"] <= min(record["phase_wall_end"],request["wall_end"]-reserve)
                and request["phase_monotonic_end"] <= min(record["phase_mono_end"],
                                                         request["monotonic_end"]-reserve),
                "DB_R2_PHASE_REQUEST_EXTENSION")
    return min(record["phase_wall_end"]-now,record["phase_mono_end"]-mono,
               record["wall_end"]-now-reserve,record["mono_end"]-mono-reserve)


def run_bounded(args, *, timeout, input=None):
    """Fixed callers use read-only commands; not a shell or retry transport."""
    output = subprocess.run(args, input=input, capture_output=True,
        check=True, timeout=timeout(2), text=True,
        env={"LC_ALL":"C", "XDG_RUNTIME_DIR":f"/run/user/{os.geteuid()}"})
    timeout(2)  # reject results that arrived outside the common window
    require(not output.stderr, "DB_R2_HOST_STDERR")
    return output.stdout.strip()


def schedule(*, timeout):
    """Same six units and before/after job fence; 4 calls, not 11."""
    jobs_cmd = ("/usr/bin/systemctl","--user","list-jobs","--no-legend","--no-pager")
    names = (*ops.UNITS, *ops.UNITS.values())
    before = run_bounded(jobs_cmd, timeout=timeout).splitlines()
    raw = run_bounded(("/usr/bin/systemctl","--user","show","--all","--no-pager",
        "--property=Id,LoadState,ActiveState,SubState,Unit,NextElapseUSecRealtime",
        *names), timeout=timeout)
    units = {}
    for block in re.split(r"\n[ \t]*\n", raw):
        fields = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            require(sep and key not in fields and key in
                    ("Id","LoadState","ActiveState","SubState","Unit","NextElapseUSecRealtime"),
                    "DB_R2_UNIT_FIELDS")
            fields[key] = value
        name = fields.get("Id")
        require(name in names and name not in units, "DB_R2_UNIT_ID")
        units[name] = fields
    require(set(units) == set(names), "DB_R2_UNIT_SET")
    stamps = [units[name].get("NextElapseUSecRealtime") for name in ops.UNITS]
    require(all(type(stamp) is str and stamp and stamp not in ("n/a","infinity")
                and "\n" not in stamp for stamp in stamps), "TIMER")
    due = run_bounded(("/usr/bin/date","--file=-","+%s"), timeout=timeout,
                      input="\n".join(stamps)+"\n").splitlines()
    require(len(due) == len(stamps) and all(re.fullmatch(r"[0-9]{1,18}", item)
                for item in due), "DB_R2_TIMER_PARSE")
    for name, epoch in zip(ops.UNITS, due):
        units[name]["due_epoch"] = int(epoch)
    return units, before + run_bounded(jobs_cmd, timeout=timeout).splitlines()


def _send(sock, obj, remaining, *, on_dispatched=None):
    raw = json.dumps(obj, ensure_ascii=True, allow_nan=False,
                     separators=(",", ":")).encode("ascii")
    require(0 < len(raw) <= FRAME_CAP, "DB_R2_FRAME_SIZE")
    data = memoryview(struct.pack("!I", len(raw))+raw)
    while data:
        sock.settimeout(remaining())
        n = sock.send(data)
        require(n > 0, "DB_R2_SESSION_EOF")
        data = data[n:]
    # Preserve full-frame dispatch even if the final deadline check raises.
    if on_dispatched is not None:
        on_dispatched()
    remaining()


def _recv(sock, remaining):
    def exact(size):
        data = bytearray()
        while len(data) < size:
            sock.settimeout(remaining())
            part = sock.recv(size-len(data))
            require(bool(part), "DB_R2_SESSION_EOF")
            data.extend(part)
        return bytes(data)
    size, = struct.unpack("!I", exact(4))
    require(0 < size <= FRAME_CAP, "DB_R2_FRAME_SIZE")
    value = json.loads(exact(size))
    remaining()
    return value


class Result:
    def __init__(self, rows):
        require(type(rows) is list and all(type(row) is list for row in rows),
                "DB_R2_SQL_ROWS")
        self.rows = [tuple(row) for row in rows]

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Session:
    """One owned child, no automatic reconnect. The enclosing phase is the
    outer bound even when the driver or COMMIT does not return.

    A lost response is uncertain, never evidence of rollback. Existing XID
    ownership checks must determine whether the conditional inverse is allowed.
    """
    def __init__(self, sock, process, budget, *, bind_deadline=False):
        self.sock, self.process, self.budget = sock, process, budget
        self.bind_deadline = bind_deadline
        self.tx_end = None
        self.tx_wall_end = None
        self.failed = False
        self.request_end = None
        self.request_wall_end = None
        self.backend_pid = None

    def remaining(self):
        left = self.budget()
        if self.tx_end is not None:
            left = min(left, self.tx_end-time.monotonic(),self.tx_wall_end-time.time())
        if self.request_end is not None:
            left = min(left,self.request_end-time.monotonic(),self.request_wall_end-time.time())
        require(math.isfinite(left) and left > 0, "DB_R2_TRANSACTION_DEADLINE")
        return left

    def call(self, request):
        require(not self.failed, "DB_R2_SESSION_FAILED")
        wall,mono=time.time(),time.monotonic()
        self.request_end = mono+SQL_MILLISECONDS/1000
        self.request_wall_end = wall+SQL_MILLISECONDS/1000
        original_op = request.get("op")
        dispatched = False
        def mark_dispatched():
            nonlocal dispatched
            dispatched = True
        try:
            if self.bind_deadline:
                # Separate phase, transaction and per-call absolute caps.
                # No call may extend an earlier phase or transaction bound.
                left=self.budget()
                require(math.isfinite(left) and left>0,"DB_R3_CHILD_DEADLINE")
                phase=[wall+left,mono+left]
                tx_end=None if self.tx_end is None else [self.tx_wall_end,self.tx_end]
                self.remaining()
                effective=[min(phase[0],self.request_wall_end),min(phase[1],self.request_end)]
                if tx_end is not None:effective=[min(a,b) for a,b in zip(effective,tx_end)]
                request={"request":request,"phase_end":phase,"transaction_end":tx_end,
                         "request_end":effective}
            _send(self.sock, request, self.remaining, on_dispatched=mark_dispatched)
            dispatched = True
            reply = _recv(self.sock, self.remaining)
            require(type(reply) is dict and set(reply) == {"rows"}, "DB_R2_SQL_OUTCOME_UNCERTAIN")
            result = Result(reply["rows"])
            self.remaining()
            if original_op == "commit":
                from .md08_f5n_r4g_trace import note
                note("session_commit_ack", self)
            return result
        except Exception as exc:
            from .md08_f5n_r4g_trace import note
            note("session_failure", self, original_op == "commit" and dispatched,
                 original_op != "commit" and (isinstance(exc, TimeoutError) or
                    (isinstance(exc, Hold) and str(exc) in
                    ("DB_PHASE_DEADLINE", "DB_R2_TRANSACTION_DEADLINE"))), original_op)
            self.failed = True
            raise Hold("DB_R2_SQL_OUTCOME_UNCERTAIN") from exc
        finally:
            self.request_end = self.request_wall_end = None

    def execute(self, statement, args=None):
        # Five seconds remains a maximum, not an aggregate reservation per SQL.
        return self.call({"op":"execute","sql":statement,"args":args})

    @contextmanager
    def transaction(self):
        require(self.tx_end is None and self.budget() >= TRANSACTION_SECONDS,
                "DB_R2_TRANSACTION_RESERVE")
        self.tx_wall_end = time.time()+TRANSACTION_SECONDS
        self.tx_end = time.monotonic()+TRANSACTION_SECONDS
        try:
            self.call({"op":"begin"})
            try:
                yield
            except BaseException:
                # Disconnect the owned session on failure, never try another
                # command or COMMIT on an uncertain connection.
                self.failed = True
                raise
            self.remaining()
            self.call({"op":"commit"})
        except BaseException:
            self.failed = True
            raise
        finally:
            self.tx_end = self.tx_wall_end = None

    def close(self):
        # A bounded graceful close, then exact owned process termination/reap.
        # No server-side commit/rollback inference from a closed socket.
        try:
            if not self.failed:
                self.call({"op":"close"})
        except Exception:
            self.failed = True
        finally:
            try:self.sock.close()
            except OSError:self.failed = True
        try:
            if not self.failed:
                try:
                    self.failed = self.process.wait(timeout=REAP_SECONDS) != 0
                    return
                except subprocess.TimeoutExpired:
                    self.failed = True
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait(timeout=REAP_SECONDS)
        except Exception:
            # Unknown process state must not be downgraded to a regular SQL
            # error that permits inverse with a potentially live child.
            raise Hold("DB_R2_OWNED_SESSION_UNREAPED") from None


@contextmanager
def owned_admin(machine):
    require(LIVE_ENABLED, "DB_R2_LIVE_OFF")
    require(machine.deadline_ready is not None, "DB_R2_CHECKER_NOT_READY")
    phase = machine.budget.phase if machine.budget is not None else "forward"
    checker_fd = machine.deadline_ready.channels[phase].fileno()
    require(checker_fd >= 0,"DB_R3_CHECKER_FD")
    parent, child = socket.socketpair()
    try:
        process = subprocess.Popen([sys.executable,"-I","-B","-m","app.md08_f5n_deadline",
            str(child.fileno()),machine.review_sha,str(checker_fd)],
            pass_fds=(child.fileno(),checker_fd),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, env={"LC_ALL":"C","HOME":"/home/ramza"})
    except BaseException:
        parent.close()
        raise
    finally:
        child.close()
    session = Session(parent, process, machine.require_budget, bind_deadline=True)
    from .md08_f5n_r4g_trace import note
    note("session_open", session)
    try:
        identity = session.call({"op":"ready"}).fetchall()
        require(len(identity)==1 and len(identity[0])==1 and type(identity[0][0]) is int
                and identity[0][0]>0,"DB_R5_BACKEND_IDENTITY")
        session.backend_pid=identity[0][0]
        yield session
    except BaseException:
        session.failed = True
        finish_owned_session(machine,session)
        note("session_closed", session)
        raise
    else:
        finish_owned_session(machine,session)
        note("session_closed", session)
        require(not session.failed,"DB_R2_SESSION_CLEANUP")



def cleanup_window(machine, *, wall=None, mono=None):
    """One read-only absence check, within the existing 2s handoff.
    Reserve process reap time; never borrow inverse or final time.
    """
    wall=time.time() if wall is None else wall
    mono=time.monotonic() if mono is None else mono
    budget=machine.budget
    require(type(budget) is Deadline,"DB_R5_CLEANUP_WINDOW")
    reserve=FINAL_SECONDS+(INVERSE_SECONDS if budget.phase=="forward" else 0)
    ends=(min(wall+HANDOFF_SECONDS,budget.phase_wall_end+HANDOFF_SECONDS,
              budget.wall_end-reserve)-REAP_SECONDS,
          min(mono+HANDOFF_SECONDS,budget.phase_mono_end+HANDOFF_SECONDS,
              budget.monotonic_end-reserve)-REAP_SECONDS)
    require(ends[0]>wall and ends[1]>mono,"DB_R5_CLEANUP_WINDOW")
    return ends


def backend_absent(machine, pid):
    """Separate bounded, read-only observation of the owned backend PID.
    A lost ready receipt, reused PID, uncertain probe or unreaped worker
    is HOLD. No server cancellation, termination, restart or retry.
    """
    require(LIVE_ENABLED and type(pid) is int and pid>0,"DB_R5_BACKEND_IDENTITY")
    from . import md08_f5n_transition as n, md08_f5f_prepare as prep, md08_f5n_authority as a
    from .md08_f5n_independent import _bounded_work
    from .md08_f5d_evidence import encode, fingerprint
    wall_end,mono_end=cleanup_window(machine)
    parent=os.getpid()
    identity=a.process_identity(parent)
    locks=a.lock_snapshot(parent,a.lock_paths(machine.root,machine.paths))
    def remaining():
        left=min(wall_end-time.time(),mono_end-time.monotonic())
        require(left>0,"DB_R5_CLEANUP_WINDOW")
        return left
    def guard():
        remaining()
        require(os.getppid()==parent and a.process_identity(parent)==identity
                and a.lock_snapshot(parent,a.lock_paths(machine.root,machine.paths))==locks
                and machine.load_review()==machine.review
                and machine.load_prearm()==machine.prearm_document,"DB_R5_CLEANUP_TRUST")
        remaining()
    receipt=ops.digest(encode({"owned_backend":pid,"review":machine.review_sha,
                               "generation":machine.review["sql_generation"],"absent":True}))
    def probe():
        import psycopg
        guard()
        # libpq allows only whole-second connect timeouts (minimum 2s).
        # The owned worker and outer absolute window are the tighter cap.
        initial=dispatch_timeout(remaining)
        with psycopg.connect(host=prep.admin_socket(),port=5432,user="folio",dbname="folio",
                passfile="/dev/null",connect_timeout=2,autocommit=True,
                options=startup_options(remaining,cap=initial)) as raw:
            db=SQLBoundary(raw,remaining,guard,initial_timeout=initial)
            require(raw.info.server_version//10000==17 and
                    fingerprint(prep.sql_postmaster_generation(db,machine.review["cluster"]))==
                    machine.review["sql_generation"],"DB_R5_CLEANUP_GENERATION")
            # Even a recycled PID means HOLD. Never infer absence from a
            # missing client process or query cancellation.
            require(db.execute("SELECT NOT EXISTS(SELECT FROM pg_catalog.pg_stat_activity WHERE pid=%s)",
                              (pid,)).fetchone()==(True,),"DB_R5_BACKEND_STILL_PRESENT")
            guard()
        remaining()
        return receipt
    require(_bounded_work(probe,wall_end,mono_end)==receipt,"DB_R5_BACKEND_ABSENCE")
    remaining()
    return True


def finish_owned_session(machine,session):
    try:
        session.close()
    except BaseException as cleanup:
        machine.session_unreaped=True
        raise Hold("DB_R2_OWNED_SESSION_UNREAPED") from cleanup
    if session.failed:
        # Reaping libpq is not proof that its server backend stopped.
        # Preserve the original failure if the separate proof succeeds;
        # otherwise do not admit inverse or further SQL.
        try:
            require(backend_absent(machine,session.backend_pid),"DB_R5_BACKEND_ABSENCE")
        except BaseException as cleanup:
            machine.session_unreaped=True
            raise Hold("DB_R5_BACKEND_ABSENCE_UNPROVEN") from cleanup


def allowed_sql():
    """Derive only exact literals from the reviewed DB-only boundary. No SQL
    from legacy lease/writer/collector methods, no generic SQL CLI."""
    import ast
    import inspect
    import textwrap
    from . import md08_f5n_transition as n, md08_f5d_transition as tx
    from . import md08_f5d_site as site, md08_f5f_prepare as prep
    functions = (n.TransitionMachine.local_admin,n.TransitionSite._baseline,
        n.TransitionSite.reload_pg,n.TransitionSite.probes,n.TransitionSite.record_acl_intent,
        n.TransitionSite.verify_acl_precommit,n.acl_object_identity,n.acl_xact_status,
        tx._admin,site.config_generation,site.hba_digest,site.reload_epoch,site.loaded_metadata,
        prep.sql_postmaster_generation,prep.mapped_bytes,prep.certificate)
    statements = {tx.IDENTITY,tx.PREFLIGHT,tx.REVOKE_GUARD,site.CATALOG_SQL,n.ACL_OBJECT_SQL,
                  *tx.INSTALL,*tx.REMOVE}
    for function in functions:
        source = ast.parse(textwrap.dedent(inspect.getsource(function)))
        for call in ast.walk(source):
            if (isinstance(call,ast.Call) and isinstance(call.func,ast.Attribute)
                    and call.func.attr == "execute" and call.args
                    and isinstance(call.args[0],ast.Constant)
                    and type(call.args[0].value) is str):
                statements.add(call.args[0].value)
    return frozenset(statements)


def verified_sql(statement, args, statements):
    from . import md08_f5f_prepare as prep
    require(type(statement) is str and statement in statements,"DB_R2_SQL_SCOPE")
    # All parameterized DB-only statements take the exact managed paths,
    # or a validated xid8 for readback. No secret/auth or arbitrary paths.
    if statement == "SELECT pg_xact_status(%s::xid8)":
        from .md08_f5n_transition import xid8
        require(type(args) is list and len(args)==1 and xid8(args[0]) == args[0],"DB_R2_SQL_ARGS")
    elif "%s" in statement and "pg_stat_file" in statement:
        require(args == [str(prep.TLS)]*3,"DB_R2_SQL_ARGS")
    elif "%s" in statement and "pg_read_binary_file" in statement:
        require(args == [str(prep.HBA),str(prep.TLS)],"DB_R2_SQL_ARGS")
    else:
        require(args is None,"DB_R2_SQL_ARGS")


class SQLProgram:
    """Reject out-of-order ACL SQL and COMMIT of a partial reviewed program."""
    def __init__(self):
        from . import md08_f5d_transition as tx
        self.programs = {"forward":tuple(tx.INSTALL),"inverse":tuple(tx.REMOVE)}
        self.phase = None
        self.index = 0
        self.in_tx = False

    def begin(self):
        require(not self.in_tx,"DB_R2_SQL_TRANSACTION")
        self.in_tx = True
        self.phase = None
        self.index = 0

    def statement(self, sql, phase):
        if not any(sql in program for program in self.programs.values()):
            return
        require(self.in_tx and phase in self.programs
                and self.phase in (None,phase),"DB_R2_SQL_PROGRAM")
        program = self.programs[phase]
        require(self.index < len(program) and program[self.index] == sql,"DB_R2_SQL_ORDER")
        self.phase = phase
        self.index += 1

    def commit(self):
        require(self.in_tx and (self.phase is None or
                    self.index == len(self.programs[self.phase])),"DB_R2_SQL_PARTIAL")
        self.in_tx = False


def _child_phase(machine, parent_pid, checker_pid):
    from . import md08_f5n_transition as n, md08_f5n_authority as authority
    phase = "inverse" if os.path.lexists(machine.root/n.INVERSE) else "forward"
    return phase, authority.confirm(machine,parent_pid,checker_pid,phase)


def _config_snapshot(machine):
    from . import md08_f5f_prepare as prep, md08_f5n_ownership as own
    from .md08_f5i_access import ConfigAccess, directory_fd, parent_matches, read_file, file_identity
    policy = ConfigAccess.parse(machine.review["config_access"])
    with directory_fd(prep.HBA.parent,policy) as fd:
        require(set(os.listdir(fd)) == own.ALL_FILES,"DB_R3_CONFIG_SET")
        rows = []
        for name in sorted(own.ALL_FILES):
            raw,info = read_file(fd,name,policy)
            rows.append((name,ops.digest(raw),file_identity(info)))
        require(set(os.listdir(fd)) == own.ALL_FILES and all(
            file_identity(os.stat(name,dir_fd=fd,follow_symlinks=False)) == identity
            for name,_,identity in rows),"DB_R3_CONFIG_DRIFT")
        parent_matches(prep.HBA.parent,fd,policy)
        return own.snapshot((file_identity(os.fstat(fd)),tuple(rows)))


def _forward_config_seal(machine,intent):
    from . import md08_f5n_ownership as own
    from .md08_f5d_evidence import fingerprint
    directory,files = _config_snapshot(machine)
    require(files["pg_hba.conf"][0] == machine.review["candidate_hba"]
            and files["md08-tls.conf"][0] == machine.review["candidate_tls"],"DB_R3_CONFIG_PIN")
    records = {}
    for name in own.RECORDS:
        if ".config-forward-" in name:
            raw,identity = own.read_record(machine.root,name)
            records[name] = (ops.digest(raw),identity)
        else:
            require(not os.path.lexists(machine.root/name),"DB_R3_CONFIG_INVERSE_DRIFT")
    load = {"epoch":intent["reload"],"generation":intent["generation"],"files":fingerprint(files)}
    require(fingerprint({"directory":directory,"files":files,"load":load,"records":records})
            == intent["config_seal"],"DB_R3_CONFIG_SEAL")


def _verify_reload_intent(machine,db,phase):
    from . import md08_f5n_ownership as own, md08_f5d_site as site
    from .md08_f5d_evidence import encode, fingerprint
    name=own.slot(phase,"reload","intent")
    raw,identity=own.read_record(machine.root,name)
    record=json.loads(raw)
    directory,files=_config_snapshot(machine)
    prefix="candidate" if phase == "forward" else "baseline"
    require(encode(record)==raw and not os.path.lexists(machine.root/own.slot(phase,"reload","receipt"))
            and record["binding"] == {"review_sha":machine.review_sha,"db_cid":machine.review["db_cid"],
                                      "sql_generation":machine.review["sql_generation"]}
            and record["phase"] == phase and record["directory"] == list(directory)
            and record["files"] == fingerprint(files)
            and record["before"]["epoch"] == site.reload_epoch(db)
            and files["pg_hba.conf"][0] == machine.review[prefix+"_hba"]
            and files["md08-tls.conf"][0] == machine.review[prefix+"_tls"]
            and own.read_record(machine.root,name)==(raw,identity),"DB_R3_RELOAD_INTENT")


def _acl_records(machine, db, phase, *, commit):
    """Independent same-transaction ACL guard: root-observed generation,
    original transaction/object ownership, catalog and durable intent records.
    No new SQL procedure or privilege; existing exact readback SQL only.
    """
    from . import md08_f5n_transition as n, md08_f5n_ownership as own
    from . import md08_f5d_site as site, md08_f5d_transition as tx, md08_f5f_prepare as prep
    from .md08_f5d_evidence import encode, fingerprint
    def read(name):
        raw, identity = own.read_record(machine.root,name)
        value = json.loads(raw)
        require(encode(value) == raw,"DB_R3_ACL_RECORD")
        return value, identity

    intent, intent_id = read(n.ACL_INTENT)
    review = machine.review
    require(intent["review_sha"] == machine.review_sha and intent["phase"] == "acl-install"
            and intent["db_cid"] == review["db_cid"]
            and intent["sql_generation"] == review["sql_generation"]
            and intent["baseline_catalog"] == review["baseline_catalog"]
            and intent["installed_catalog"] == review["installed_catalog"]
            and ops.hex64(intent["config_seal"]), "DB_R3_ACL_INTENT")
    _forward_config_seal(machine,intent)
    require(fingerprint(prep.sql_postmaster_generation(db,review["cluster"])) == review["sql_generation"],
            "DB_R3_SQL_GENERATION")
    generation,hba,reload_epoch = site.loaded_metadata(db)
    require((generation,hba,reload_epoch) == (intent["generation"],intent["hba"],intent["reload"]),
            "DB_R3_ACL_GENERATION")
    # The forward independent inspection precedes all ACL writes. Its exact
    # historical receipt remains usable for this same loaded generation only.
    request, request_id = read(n.prearm.REQUEST_NAMES["forward"])
    proof = n._root_probe(machine.review_sha,"forward")
    require(proof["request_sha"] == ops.digest(encode(request))
            and request["generation"] == generation and request["hba"] == hba
            and request["reload"] == reload_epoch
            and request["requested"] <= proof["started"] <= proof["observed"] <= request["expires"]
            and proof["observed"] <= time.time(),"DB_R3_ACL_PROBE")
    n.verify_receipt(proof,review,machine.review_sha,"forward",generation,hba,reload_epoch,
                     request["phase_started"],proof["observed"])
    ready = ready_id = inverse = inverse_id = None
    if phase == "forward":
        require(n.xid8(db.execute("SELECT pg_current_xact_id()::text").fetchone()[0]) == intent["xid"]
                and not any(os.path.lexists(machine.root/name) for name in (n.ACL_COMMIT,n.ACL_INVERSE)),
                "DB_R3_ACL_XID")
        if commit:
            ready,ready_id = read(n.ACL_READY)
            require(ready["intent"] == ops.digest(encode(intent)) and
                    ready["objects"] == n.acl_object_identity(db,intent["xid"]),"DB_R3_ACL_OBJECTS")
            db.execute(tx.REVOKE_GUARD)
        expected = review["installed_catalog" if commit else "baseline_catalog"]
    else:
        ready,ready_id = read(n.ACL_READY)
        inverse,inverse_id = read(n.ACL_INVERSE)
        require(ready["intent"] == ops.digest(encode(intent)) and
                inverse == {"ready":ready,"review_sha":machine.review_sha,"phase":"acl-inverse"}
                and n.acl_xact_status(db,intent["xid"]) == "committed",
                "DB_R3_ACL_INVERSE")
        if not commit:
            require(n.acl_object_identity(db,intent["xid"]) == ready["objects"],"DB_R3_ACL_OBJECTS")
            db.execute(tx.REVOKE_GUARD)
        else:
            db.execute(tx.PREFLIGHT)
        if os.path.lexists(machine.root/n.ACL_COMMIT):
            require(read(n.ACL_COMMIT)[0] == ready,"DB_R3_ACL_COMMIT_DRIFT")
        expected = review["rollback_catalog" if commit else "installed_catalog"]
    require(n.catalog_pin(db) == expected and site.loaded_metadata(db) == (generation,hba,reload_epoch),
            "DB_R3_ACL_CATALOG")
    _forward_config_seal(machine,intent)
    require(read(n.ACL_INTENT) == (intent,intent_id)
            and read(n.prearm.REQUEST_NAMES["forward"]) == (request,request_id)
            and (ready is None or read(n.ACL_READY) == (ready,ready_id))
            and (inverse is None or read(n.ACL_INVERSE) == (inverse,inverse_id)),
            "DB_R3_ACL_RECORD_DRIFT")


class ChildDeadline:
    """Separate persistent phase/transaction and non-sliding request limits.

    The parent supplies absolute values, not durations to restart on receive.
    The child further caps them using its own clocks; a new request can only
    reset the per-request cap, not extend an active transaction or phase.
    """
    def __init__(self, phase_end):
        self.phase_end=list(phase_end)
        self.transaction_end=None
        self.request_end=None

    @staticmethod
    def pair(value):
        require(type(value) is list and len(value)==2 and
                all(type(x) in (int,float) and math.isfinite(x) for x in value),
                "DB_R3_CHILD_ENVELOPE")
        return value

    @staticmethod
    def tighten(a,b):
        return [min(x,y) for x,y in zip(a,b)]

    def remaining(self, *, wall=None, mono=None):
        wall=time.time() if wall is None else wall
        mono=time.monotonic() if mono is None else mono
        ends=[self.phase_end]
        if self.transaction_end is not None:ends.append(self.transaction_end)
        if self.request_end is not None:ends.append(self.request_end)
        left=min(min(x-wall,y-mono) for x,y in ends)
        require(math.isfinite(left) and left>0,"DB_R3_CHILD_DEADLINE")
        return left

    def receive(self,envelope):
        require(self.request_end is None and type(envelope) is dict and
                set(envelope)=={"request","phase_end","transaction_end","request_end"} and
                type(envelope["request"]) is dict,"DB_R3_CHILD_ENVELOPE")
        req=envelope["request"]
        wall,mono=time.time(),time.monotonic()
        self.phase_end=self.tighten(self.phase_end,self.pair(envelope["phase_end"]))
        self.request_end=self.tighten(self.pair(envelope["request_end"]),
                                     [wall+SQL_MILLISECONDS/1000,mono+SQL_MILLISECONDS/1000])
        tx_end=envelope["transaction_end"]
        if req=={"op":"begin"}:
            require(self.transaction_end is None and tx_end is not None,"DB_R4_CHILD_TX_STATE")
            self.transaction_end=self.tighten(self.pair(tx_end),
                [wall+TRANSACTION_SECONDS,mono+TRANSACTION_SECONDS])
        elif self.transaction_end is not None:
            require(tx_end is not None,"DB_R4_CHILD_TX_STATE")
            self.transaction_end=self.tighten(self.transaction_end,self.pair(tx_end))
        else:
            require(tx_end is None and req!={"op":"commit"},"DB_R4_CHILD_TX_STATE")
        self.remaining(wall=wall,mono=mono)
        return req

    def finish(self,req):
        # Only an acknowledged COMMIT releases the transaction limit. Failed
        # transactions terminate the owned session; no retry or reconnect.
        self.remaining()
        if req=={"op":"commit"}:self.transaction_end=None
        self.request_end=None


def dispatch_timeout(remaining):
    """Reserve a bounded positive server timeout within the actual request.
    Half the remaining time is a conservative setup/guard/readback reserve.
    A fixed 5s minimum would make a 5s end-to-end request impossible.
    """
    left=remaining()
    millis=min(SQL_MILLISECONDS,math.floor(left*500))
    require(millis>=1 and left>=millis/1000+DISPATCH_MARGIN_SECONDS,
            "DB_R4_SQL_DISPATCH_DEADLINE")
    return millis


def bounded_mutation(db, sql, args, remaining, guard, *, in_tx, initial_timeout,
                     before_dispatch=None):
    """Compatibility adapter with explicit already-established server cap."""
    boundary=SQLBoundary(db,remaining,guard,initial_timeout=initial_timeout)
    boundary.in_tx=in_tx
    return boundary.execute(sql,args,before_dispatch=before_dispatch)


SET_TIMEOUT_SQL="SELECT pg_catalog.set_config('statement_timeout', %s, %s)"
READ_TIMEOUT_SQL="SELECT setting::int, unit FROM pg_catalog.pg_settings WHERE name='statement_timeout'"
LEGACY_LOCAL_TIMEOUT="SET LOCAL statement_timeout='5s'"


def startup_options(remaining, *, cap=None):
    millis=dispatch_timeout(remaining) if cap is None else cap
    require(type(millis) is int and 0 < millis <= SQL_MILLISECONDS and
            remaining()>=millis/1000+DISPATCH_MARGIN_SECONDS,
            "DB_R6_SQL_STARTUP_CAP")
    return OPTIONS.replace("statement_timeout=5000","statement_timeout="+str(millis),1)


class SQLBoundary:
    """Only raw driver boundary, including the timeout-control SQL itself.

    The SET command starts with the PREVIOUS server cap. Never send it if
    that already-active cap cannot fit the current request. The startup
    cap is supplied from the exact connection options, not guessed. Keep
    the session cap separately from the transaction-local cap; COMMIT
    restores the former. Fail closed on any uncertain driver/guard outcome.
    """
    def __init__(self,raw,remaining,guard,*,initial_timeout):
        require(type(initial_timeout) is int and 0 < initial_timeout <= SQL_MILLISECONDS,
                "DB_R6_SQL_INITIAL_CAP")
        self.raw,self.remaining,self.guard=raw,remaining,guard
        self.in_tx=False
        self.session_timeout=self.timeout=initial_timeout
        self.failed=False

    def _cover(self,millis,code="DB_R4_SQL_DISPATCH_DEADLINE"):
        require(type(millis) is int and 0<millis<=SQL_MILLISECONDS and
                self.remaining()>=millis/1000+DISPATCH_MARGIN_SECONDS,code)

    def _readback(self):
        self._cover(self.timeout)
        row=self.raw.execute(READ_TIMEOUT_SQL).fetchone()
        require(row==(self.timeout,"ms"),"DB_R4_SQL_TIMEOUT_READBACK")
        self._cover(self.timeout)

    def _prepare(self):
        self.guard()
        millis=dispatch_timeout(self.remaining)
        # Control SQL is dispatched under its old cap until PostgreSQL
        # processes SET. A shorter requested cap is not proof of safety.
        self._cover(self.timeout,"DB_R6_SQL_PREVIOUS_CAP")
        row=self.raw.execute(SET_TIMEOUT_SQL,(str(millis)+"ms",self.in_tx)).fetchone()
        expected={str(millis)+"ms"}
        if millis%1000==0:expected.add(str(millis//1000)+"s")
        require(type(row) is tuple and len(row)==1 and type(row[0]) is str
                and row[0] in expected,"DB_R6_SQL_SET_RECEIPT")
        self.timeout=millis
        if not self.in_tx:self.session_timeout=millis
        self._readback()
        self.guard()
        self._cover(self.timeout)

    def execute(self,sql,args=None,*,guard=None,before_dispatch=None):
        require(not self.failed,"DB_R6_SQL_BOUNDARY_FAILED")
        try:
            return self._execute(sql,args,guard,before_dispatch)
        except BaseException:
            self.failed=True
            raise

    def _execute(self,sql,args,guard,before_dispatch):
        if sql=="BEGIN":
            require(not self.in_tx,"DB_R5_SQL_TX")
        elif sql=="COMMIT" or sql==LEGACY_LOCAL_TIMEOUT:
            require(self.in_tx,"DB_R5_SQL_TX")
        phase_guard=guard or self.guard
        phase_guard()
        self._prepare()
        phase_guard()
        if before_dispatch is not None:
            before_dispatch()
            require(not self.failed,"DB_R6_SQL_BOUNDARY_FAILED")
            self._readback()
            phase_guard()
        self._cover(self.timeout)
        if sql==LEGACY_LOCAL_TIMEOUT:
            require(self.in_tx and args is None,"DB_R5_LOCAL_TIMEOUT_SCOPE")
            return None
        result=self.raw.execute(sql,args)
        self.remaining()
        if sql=="BEGIN":
            self.in_tx=True
        elif sql=="COMMIT":
            self.in_tx=False
            # PG restores the non-local setting after a successful COMMIT.
            # The next control command is governed by THIS cap, not the
            # smaller final transaction-local setting.
            self.timeout=self.session_timeout
        return result


def verify_child_commit(program, advisory, phase_guard, verify_acl, remaining):
    if program.phase is not None:
        require(advisory and phase_guard() == program.phase,"DB_R3_SQL_PHASE")
        verify_acl(program.phase)
        require(phase_guard() == program.phase and remaining()>2*DISPATCH_MARGIN_SECONDS,
                "DB_R3_SQL_COMMIT_DEADLINE")
    dispatch_timeout(remaining)
    program.commit()
    remaining()


def _session_child(fd, review_sha, checker_fd=None):
    # No generic SQL CLI or untrusted parent. Hard OFF even with an FD.
    require(LIVE_ENABLED, "DB_R2_LIVE_OFF")
    from . import md08_f5n_transition as n, md08_f5f_prepare as prep
    from . import md08_f5n_ready as ready, md08_f5n_authority as authority
    from .md08_f5d_evidence import fingerprint
    import psycopg
    machine = n.TransitionMachine(review_sha)
    machine.prearm_sha = n.site._root_pin(n.prearm.ANCHOR)
    machine.prearm_document = machine.load_prearm()
    require(not any(k.startswith("PG") for k in os.environ), "PG_ENV")
    require(type(checker_fd) is int and checker_fd != fd,"DB_R3_CHECKER_FD")
    with socket.socket(fileno=fd) as channel, socket.socket(fileno=checker_fd) as checker:
        parent_pid = ready.peer(channel,1000)
        checker_pid = ready.peer(checker,0)
        parent = authority.process_identity(parent_pid)
        paths = authority.lock_paths(machine.root,machine.paths)
        locks = authority.lock_snapshot(parent_pid,paths)
        require(parent_pid == os.getppid(),"DB_R3_PARENT_PID")
        # An absolute observation cap applies even during the read-only precheck.
        wall_end = min(machine.review["expires"],n.prearm.observation_epoch(machine.prearm_document)+60)
        mono_end = min(machine.deadline,time.monotonic()+wall_end-time.time())
        child_budget = ChildDeadline([wall_end,mono_end])
        def parent_guard():
            require(os.getppid() == parent_pid and authority.process_identity(parent_pid) == parent
                    and authority.lock_snapshot(parent_pid,paths) == locks
                    and ready.peer(checker,0) == checker_pid,"DB_R3_PARENT_DRIFT")
        def remaining():
            left = min(child_budget.remaining(),machine.require_budget())
            require(left > 0,"DB_R3_CHILD_DEADLINE")
            return left
        def phase_guard():
            wall,mono=time.time(),time.monotonic()
            parent_guard()
            require(machine.load_review()==machine.review and
                    machine.load_prearm()==machine.prearm_document,"DB_R4_SQL_TRUST_DRIFT")
            phase,left = _child_phase(machine,parent_pid,checker_pid)
            # Rebase from the instant BEFORE confirmation, never after slow I/O.
            child_budget.phase_end=child_budget.tighten(child_budget.phase_end,[wall+left,mono+left])
            parent_guard()
            remaining()
            return phase
        parent_guard()
        require(child_budget.receive(_recv(channel,remaining))=={"op":"ready"},"DB_R5_READY_FIRST")
        parent_guard()
        initial=dispatch_timeout(remaining)
        with psycopg.connect(host=prep.admin_socket(), port=5432,user="folio",dbname="folio",
                passfile="/dev/null",connect_timeout=min(3,max(2,int(remaining()))),
                autocommit=True,options=startup_options(remaining,cap=initial)) as raw:
            db=SQLBoundary(raw,remaining,parent_guard,initial_timeout=initial)
            require(raw.info.server_version//10000 == 17 and
                    fingerprint(prep.sql_postmaster_generation(db,machine.review["cluster"])) ==
                    machine.review["sql_generation"],"DB_R3_SQL_GENERATION")
            identity=db.execute("SELECT pg_backend_pid()").fetchone()
            require(type(identity) is tuple and len(identity)==1 and type(identity[0]) is int
                    and identity[0]>0 and identity[0]==raw.info.backend_pid,"DB_R5_BACKEND_IDENTITY")
            _send(channel,{"rows":[identity]},remaining)
            child_budget.finish({"op":"ready"})
            statements = allowed_sql()
            program = SQLProgram()
            advisory = False
            reload_sent = False
            while True:
                req = child_budget.receive(_recv(channel,remaining))
                parent_guard()
                remaining()
                op = req.get("op")
                rows = []
                if req == {"op":"close"}:
                    require(not program.in_tx and not db.in_tx,"DB_R5_CLOSE_TX")
                    raw.close()
                    _send(channel,{"rows":[]},remaining)
                    return
                elif req == {"op":"begin"}:
                    program.begin()
                    advisory = False
                    db.execute("BEGIN")
                elif req == {"op":"commit"}:
                    mutation_phase=program.phase
                    def commit_guard():
                        if mutation_phase is not None:
                            require(phase_guard()==mutation_phase,"DB_R3_SQL_PHASE")
                        else:parent_guard()
                    def precommit():
                        verify_child_commit(program,advisory,phase_guard,
                            lambda phase:_acl_records(machine,db,phase,commit=True),remaining)
                    db.execute("COMMIT",guard=commit_guard,before_dispatch=precommit)
                else:
                    require(op == "execute" and set(req) == {"op","sql","args"}
                            and type(req["sql"]) is str, "DB_R2_SESSION_PROTOCOL")
                    sql = req["sql"]
                    verified_sql(sql,req["args"],statements)
                    mutation_phase=None
                    before_dispatch=None
                    if sql == "SELECT pg_reload_conf()":
                        phase = phase_guard()
                        from . import md08_f5n_ownership as own
                        require(not reload_sent and not program.in_tx
                                and os.path.lexists(machine.root/own.slot(phase,"reload","intent"))
                                and not os.path.lexists(machine.root/own.slot(phase,"reload","receipt")),
                                "DB_R3_RELOAD_INTENT")
                        _verify_reload_intent(machine,db,phase)
                        # Durable one-shot dispatch BEFORE signalling. Uncertain
                        # outcome cannot be replayed by another child/session.
                        from .md08_f5d_evidence import encode
                        ops.once(machine.root/RELOAD_DISPATCH[phase],encode({
                            "review_sha":review_sha,"phase":phase,
                            "intent_sha":ops.digest(own.read_record(machine.root,own.slot(phase,"reload","intent"))[0]),
                            "production_admission":"HOLD"}))
                        def before_dispatch():
                            _verify_reload_intent(machine,db,phase)
                            require(phase_guard()==phase,"DB_R3_SQL_PHASE")
                        mutation_phase=phase
                        reload_sent = True
                    elif any(sql in seq for seq in program.programs.values()):
                        phase = phase_guard()
                        require(advisory,"DB_R3_SQL_ADVISORY")
                        if program.index == 0:
                            def before_dispatch():
                                _acl_records(machine,db,phase,commit=False)
                                require(phase_guard()==phase,"DB_R3_SQL_PHASE")
                        program.statement(sql,phase)
                        require(phase_guard() == phase,"DB_R3_SQL_PHASE")
                        mutation_phase=phase
                    remaining()
                    if mutation_phase is not None:
                        def mutation_guard():
                            require(phase_guard()==mutation_phase,"DB_R3_SQL_PHASE")
                        result=db.execute(sql,req["args"],guard=mutation_guard,
                                          before_dispatch=before_dispatch)
                    else:
                        result = db.execute(sql,req["args"])
                    if result is not None and result.description is not None:
                        rows = result.fetchall()
                    remaining()
                    if sql == "SELECT pg_try_advisory_xact_lock(80505)":
                        require(program.in_tx and rows == [(True,)],"DB_R3_SQL_ADVISORY")
                        advisory = True
                _send(channel, {"rows":rows}, remaining)
                child_budget.finish(req)


if __name__ == "__main__":
    require(LIVE_ENABLED and len(sys.argv) == 4, "DB_R2_LIVE_OFF")
    _session_child(int(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
