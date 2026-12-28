"""R4-E-R2 candidate: common monotonic/wall deadline, owned session and host reads.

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
TRANSACTION_SECONDS = 8.
SQL_MILLISECONDS = 5000
LOCK_MILLISECONDS = 1000
FRAME_CAP = 4 * 1024 * 1024
PHASE_RECORDS = {p:"f5n-db-r2-"+p+".deadline.json" for p in ("forward","inverse")}
FINAL_RECORD = "f5n-db-r2.final-observation.json"
LATE_RECORD = "f5n-db-r2.final-late.json"
# Session startup is restricted, not a new service principal or approval.
OPTIONS = ("-c statement_timeout=5000 -c lock_timeout=1000 "
           "-c transaction_timeout=8000 -c search_path=pg_catalog,pg_temp")


@dataclass
class Deadline(safety.TimeBudget):
    phase_wall_end: float = 0.
    phase_mono_end: float = 0.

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
        return cls(wall+need, mono+need, "forward",
                   wall+FORWARD_SECONDS, mono+FORWARD_SECONDS)

    def remaining(self, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if monotonic is None else monotonic
        require(all(math.isfinite(v) for v in (wall, mono)), "DB_BUDGET_CLOCK")
        reserve = FINAL_SECONDS + (INVERSE_SECONDS if self.phase == "forward" else 0)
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
        self.phase_wall_end = min(self.wall_end-FINAL_SECONDS, wall+INVERSE_SECONDS)
        self.phase_mono_end = min(self.monotonic_end-FINAL_SECONDS, mono+INVERSE_SECONDS)
        self.guard(wall=wall, monotonic=mono)

    def final_guard(self, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if monotonic is None else monotonic
        require(min(self.wall_end-wall, self.monotonic_end-mono) > 0,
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
    reserve = FINAL_SECONDS+(INVERSE_SECONDS if phase == "forward" else 0)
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


def _send(sock, obj, remaining):
    raw = json.dumps(obj, ensure_ascii=True, allow_nan=False,
                     separators=(",", ":")).encode("ascii")
    require(0 < len(raw) <= FRAME_CAP, "DB_R2_FRAME_SIZE")
    data = memoryview(struct.pack("!I", len(raw))+raw)
    while data:
        sock.settimeout(remaining())
        n = sock.send(data)
        require(n > 0, "DB_R2_SESSION_EOF")
        data = data[n:]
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
    def __init__(self, sock, process, budget):
        self.sock, self.process, self.budget = sock, process, budget
        self.tx_end = None
        self.failed = False
        self.request_end = None

    def remaining(self):
        left = self.budget()
        if self.tx_end is not None:
            left = min(left, self.tx_end-time.monotonic())
        if self.request_end is not None:
            left = min(left,self.request_end-time.monotonic())
        require(math.isfinite(left) and left > 0, "DB_R2_TRANSACTION_DEADLINE")
        return left

    def call(self, request):
        require(not self.failed, "DB_R2_SESSION_FAILED")
        self.request_end = time.monotonic()+SQL_MILLISECONDS/1000
        try:
            _send(self.sock, request, self.remaining)
            reply = _recv(self.sock, self.remaining)
            require(type(reply) is dict and set(reply) == {"rows"}, "DB_R2_SQL_OUTCOME_UNCERTAIN")
            return Result(reply["rows"])
        except Exception as exc:
            self.failed = True
            raise Hold("DB_R2_SQL_OUTCOME_UNCERTAIN") from exc
        finally:
            self.request_end = None

    def execute(self, statement, args=None):
        # Five seconds remains a maximum, not an aggregate reservation per SQL.
        return self.call({"op":"execute","sql":statement,"args":args})

    @contextmanager
    def transaction(self):
        require(self.tx_end is None and self.budget() >= TRANSACTION_SECONDS,
                "DB_R2_TRANSACTION_RESERVE")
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
            self.tx_end = None

    def close(self):
        # The child owns exactly one fresh connection. Closing the IPC socket
        # cannot establish server-side transaction status.
        try:
            if not self.failed:
                self.call({"op":"close"})
        except Exception:
            self.failed = True
        finally:
            self.sock.close()
        if not self.failed:
            try:
                require(self.process.wait(timeout=.2) == 0,"DB_R2_SESSION_EXIT")
                return
            except subprocess.TimeoutExpired:
                self.failed = True
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=.2)
        except subprocess.TimeoutExpired:
            raise Hold("DB_R2_OWNED_SESSION_UNREAPED") from None


@contextmanager
def owned_admin(machine):
    require(LIVE_ENABLED, "DB_R2_LIVE_OFF")
    require(machine.deadline_ready is not None, "DB_R2_CHECKER_NOT_READY")
    parent, child = socket.socketpair()
    try:
        process = subprocess.Popen([sys.executable,"-I","-B","-m","app.md08_f5n_deadline",
            str(child.fileno()),machine.review_sha], pass_fds=(child.fileno(),),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, env={"LC_ALL":"C","HOME":"/home/ramza"})
    except BaseException:
        parent.close()
        raise
    finally:
        child.close()
    session = Session(parent, process, machine.require_budget)
    try:
        session.call({"op":"ready"})
        yield session
    except BaseException:
        session.failed = True
        try:
            session.close()
        except Exception as cleanup:
            # Unreaped child is a distinct unsafe condition; retain causal chain.
            machine.session_unreaped = True
            raise Hold("DB_R2_OWNED_SESSION_UNREAPED") from cleanup
        raise
    else:
        try:
            session.close()
        except Hold:
            machine.session_unreaped = True
            raise
        require(not session.failed,"DB_R2_SESSION_CLEANUP")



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


def _child_phase(machine):
    from . import md08_f5n_transition as n
    require(not os.path.lexists(machine.root/n.RESULT)
            and ops.read(machine.root/n.ATTEMPT) == n.encode({"purpose":n.PURPOSE,
                "review_sha":machine.review_sha,"approval":machine.review["approval"],
                "production_admission":"HOLD"}),"DB_R2_SQL_RESERVATION")
    require(ops.read(machine.root/n.FORWARD) == n.encode({"review_sha":machine.review_sha,
            "phase":"forward"}),"DB_R2_SQL_PHASE")
    if os.path.lexists(machine.root/n.INVERSE):
        require(ops.read(machine.root/n.INVERSE) == n.encode({"review_sha":machine.review_sha,
                "phase":"inverse"}),"DB_R2_SQL_PHASE")
        phase = "inverse"
    else:
        phase = "forward"
    # No late mutation even if the parent transport is interrupted.
    from . import md08_f5n_ready as ready
    timing = ready.load_timing(machine.config,machine.prearm_document)[0]
    refresh = ready.load_refresh(machine.config,machine.prearm_document)
    bound = ready.binding(machine.review_sha,machine.prearm_sha,machine.prearm_document,timing,refresh)
    common = json.loads(ops.read(machine.root/n.prearm.BUDGET_RECORD))
    record = json.loads(ops.read(machine.root/PHASE_RECORDS[phase]))
    require(common["review_sha"] == machine.review_sha and common["prearm_sha"] == machine.prearm_sha,
            "DB_R2_PHASE_RECORD")
    verify_phase_record(record,common,bound,record["checker_pid"],phase,now=time.time(),mono=time.monotonic())
    return phase


def _session_child(fd, review_sha):
    # Not a general-purpose SQL CLI. This implementation and its caller are
    # immutable OFF; server qualification and final review must precede enabling.
    require(LIVE_ENABLED, "DB_R2_LIVE_OFF")
    from . import md08_f5n_transition as transition, md08_f5f_prepare as prep
    import psycopg
    machine = transition.TransitionMachine(review_sha)
    machine.prearm_sha = transition.site._root_pin(transition.prearm.ANCHOR)
    machine.prearm_document = machine.load_prearm()
    require(not any(k.startswith("PG") for k in os.environ), "PG_ENV")
    with socket.socket(fileno=fd) as channel, psycopg.connect(
            host=prep.admin_socket(), port=5432,user="folio",dbname="folio",
            passfile="/dev/null",connect_timeout=3,autocommit=True,options=OPTIONS) as db:
        require(db.info.server_version//10000 == 17, "DB_R2_PG17")
        # Child has no access to parent's lock descriptors. A wall/monotonic
        # expiry kills only this owned process; server timeout bounds its xact.
        def remaining():
            return min(8., machine.require_budget())
        statements = allowed_sql()
        program = SQLProgram()
        while True:
            req = _recv(channel, remaining)
            op = req.get("op")
            rows = []
            if req == {"op":"ready"}:
                pass
            elif req == {"op":"close"}:
                db.close()
                _send(channel,{"rows":[]},remaining)
                return
            elif req == {"op":"begin"}:
                program.begin()
                db.execute("BEGIN")
            elif req == {"op":"commit"}:
                if program.phase is not None:
                    require(_child_phase(machine) == program.phase,"DB_R2_SQL_PHASE")
                program.commit()
                db.execute("COMMIT")
            else:
                require(op == "execute" and set(req) == {"op","sql","args"}
                        and type(req["sql"]) is str, "DB_R2_SESSION_PROTOCOL")
                sql = req["sql"]
                verified_sql(sql,req["args"],statements)
                if sql == "SELECT pg_reload_conf()" or any(sql in seq for seq in program.programs.values()):
                    program.statement(sql,_child_phase(machine))
                result = db.execute(sql,req["args"])
                if result.description is not None:
                    rows = result.fetchall()
            _send(channel, {"rows":rows}, remaining)


if __name__ == "__main__":
    require(LIVE_ENABLED and len(sys.argv) == 3, "DB_R2_LIVE_OFF")
    _session_child(int(sys.argv[1]), sys.argv[2])
