"""R4-E-R3 candidate: common monotonic/wall deadline, owned session and host reads.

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
        return cls(wall+need, mono+need, "forward",
                   wall+FORWARD_SECONDS-HANDOFF_SECONDS, mono+FORWARD_SECONDS-HANDOFF_SECONDS)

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
    def __init__(self, sock, process, budget, *, bind_deadline=False):
        self.sock, self.process, self.budget = sock, process, budget
        self.bind_deadline = bind_deadline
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
            if self.bind_deadline:
                wall,mono=time.time(),time.monotonic()
                left=self.budget()
                require(math.isfinite(left) and left>0,"DB_R3_CHILD_DEADLINE")
                request={"request":request,"wall_end":wall+left,"mono_end":mono+left}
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


def clamp_child_deadline(envelope, phase_end):
    require(type(envelope) is dict and set(envelope)=={"request","wall_end","mono_end"}
            and type(envelope["request"]) is dict
            and all(type(envelope[k]) in (float,int) and math.isfinite(envelope[k])
                    for k in ("wall_end","mono_end")),"DB_R3_CHILD_ENVELOPE")
    phase_end[0]=min(phase_end[0],envelope["wall_end"])
    phase_end[1]=min(phase_end[1],envelope["mono_end"])
    require(time.time()<phase_end[0] and time.monotonic()<phase_end[1],"DB_R3_CHILD_DEADLINE")
    return envelope["request"]


def verify_child_commit(program, advisory, phase_guard, verify_acl, remaining):
    if program.phase is not None:
        require(advisory and phase_guard() == program.phase,"DB_R3_SQL_PHASE")
        verify_acl(program.phase)
        require(phase_guard() == program.phase and remaining() >= SQL_MILLISECONDS/1000,
                "DB_R3_SQL_COMMIT_DEADLINE")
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
        phase_end = [wall_end,mono_end]
        def parent_guard():
            require(os.getppid() == parent_pid and authority.process_identity(parent_pid) == parent
                    and authority.lock_snapshot(parent_pid,paths) == locks
                    and ready.peer(checker,0) == checker_pid,"DB_R3_PARENT_DRIFT")
        def remaining():
            left = min(phase_end[0]-time.time(),phase_end[1]-time.monotonic(),machine.require_budget())
            require(left > 0,"DB_R3_CHILD_DEADLINE")
            return left
        def phase_guard():
            parent_guard()
            phase,left = _child_phase(machine,parent_pid,checker_pid)
            # No sliding extension: bound every remaining SQL exchange to the
            # root-attested phase, including time spent on independent checks.
            phase_end[0] = min(phase_end[0],time.time()+left)
            phase_end[1] = min(phase_end[1],time.monotonic()+left)
            remaining()
            return phase
        parent_guard()
        with psycopg.connect(host=prep.admin_socket(), port=5432,user="folio",dbname="folio",
                passfile="/dev/null",connect_timeout=min(3,max(1,int(remaining()))),
                autocommit=True,options=OPTIONS) as db:
            require(db.info.server_version//10000 == 17 and
                    fingerprint(prep.sql_postmaster_generation(db,machine.review["cluster"])) ==
                    machine.review["sql_generation"],"DB_R3_SQL_GENERATION")
            statements = allowed_sql()
            program = SQLProgram()
            advisory = False
            reload_sent = False
            while True:
                req = clamp_child_deadline(_recv(channel,remaining),phase_end)
                parent_guard()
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
                    advisory = False
                    db.execute("BEGIN")
                elif req == {"op":"commit"}:
                    verify_child_commit(program,advisory,phase_guard,
                                        lambda phase:_acl_records(machine,db,phase,commit=True),remaining)
                    db.execute("COMMIT")
                else:
                    require(op == "execute" and set(req) == {"op","sql","args"}
                            and type(req["sql"]) is str, "DB_R2_SESSION_PROTOCOL")
                    sql = req["sql"]
                    verified_sql(sql,req["args"],statements)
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
                        _verify_reload_intent(machine,db,phase)
                        require(phase_guard() == phase and remaining() >= SQL_MILLISECONDS/1000,
                                "DB_R3_SQL_MUTATION_DEADLINE")
                        reload_sent = True
                    elif any(sql in seq for seq in program.programs.values()):
                        phase = phase_guard()
                        require(advisory,"DB_R3_SQL_ADVISORY")
                        if program.index == 0:
                            _acl_records(machine,db,phase,commit=False)
                        program.statement(sql,phase)
                        require(phase_guard() == phase and remaining() >= SQL_MILLISECONDS/1000,
                                "DB_R3_SQL_MUTATION_DEADLINE")
                    remaining()
                    result = db.execute(sql,req["args"])
                    if result.description is not None:
                        rows = result.fetchall()
                    if sql == "SELECT pg_try_advisory_xact_lock(80505)":
                        require(program.in_tx and rows == [(True,)],"DB_R3_SQL_ADVISORY")
                        advisory = True
                _send(channel, {"rows":rows}, remaining)


if __name__ == "__main__":
    require(LIVE_ENABLED and len(sys.argv) == 4, "DB_R2_LIVE_OFF")
    _session_child(int(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
