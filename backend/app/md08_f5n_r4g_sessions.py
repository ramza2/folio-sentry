"""Durable, root-side connection ownership across bounded worker termination.

Only the coordinator may clear a worker boundary, using a pre-existing
independent monitor. An unresolved connect intent is never treated as absence.
"""
from contextvars import ContextVar
import json
import os
import time

from . import md08_f5d_ops as ops
from .md08_f5d_evidence import encode
from .md08_f5d_transition import Hold, require

ACTIVE = ContextVar("r4g_session_ledger", default=None)


class UnsafeSessions(Hold):
    def __init__(self, primary=None):
        super().__init__("R4G_CHECKER_SESSIONS_UNRESOLVED")
        from .md08_f5n_transition import error_code
        self.primary_code = error_code(primary) if primary else "NONE"


class Ledger:
    """One directory per bounded work, never removed/reused."""
    def __init__(self, path, run, cluster, phase, operation):
        self.path, self.run, self.cluster = path, run, cluster
        require(phase in ("forward","inverse") and operation in ("authorize","phase","catalog"),
                "R4G_LEDGER_SCOPE")
        self.phase,self.operation=phase,operation
        require(ops.hex64(run), "R4G_LEDGER_RUN")
        path.mkdir(mode=0o700)
        ops.sync(path.parent)
        self.begin = time.time()
        self.index = 0
        self.write("start", {"begun":self.begin,"phase":self.phase,"operation":self.operation})

    def write(self, name, value):
        ops.once(self.path/(name+".json"), encode({
            "run":self.run,"cluster":self.cluster,"value":value,
            "production_admission":"HOLD"}))

    def intent(self, role):
        self.index += 1
        require(self.index <= 6 and role in ("admin","backend","md06","backup","relay","comparison"),
                "R4G_LEDGER_ROLE")
        self.write(str(self.index)+"-intent", {"role":role})
        return self.index

    def connected(self, slot, pid):
        require(type(slot) is int and 1 <= slot <= self.index and type(pid) is int and pid>0,
                "R4G_LEDGER_PID")
        self.write(str(slot)+"-pid", {"pid":pid})

    def verify(self, monitor, review, guard):
        from . import md08_f5n_r4g_checker as check
        from .md08_f5n_r4g_trace import _read_complete_archive
        records, pin = _read_complete_archive(self.path,os.geteuid())
        values = {}
        for name, raw in records.items():
            value=json.loads(raw)
            require(encode(value)==raw and value=={"run":self.run,"cluster":self.cluster,
                    "value":value["value"],"production_admission":"HOLD"}, "R4G_LEDGER_BINDING")
            values[name]=value["value"]
        require(values.pop("start.json")=={"begun":self.begin,"phase":self.phase,"operation":self.operation},"R4G_LEDGER_START")
        pids,roles=set(),set()
        for i in range(1,7):
            intent=values.pop(str(i)+"-intent.json",None)
            pid=values.pop(str(i)+"-pid.json",None)
            if intent is None or pid is None:
                require(intent is None and pid is None and not values,"R4G_LEDGER_OPEN_UNKNOWN")
                break
            require(set(intent)=={"role"} and intent["role"] not in roles
                    and intent["role"] in ("admin","backend","md06","backup","relay","comparison")
                    and set(pid)=={"pid"} and type(pid["pid"]) is int
                    and pid["pid"]>0 and pid["pid"] not in pids,"R4G_LEDGER_IDENTITY")
            roles.add(intent["role"]);pids.add(pid["pid"])
        require(not values,"R4G_LEDGER_RECORD")
        mpid=check._driver_pid(monitor)
        require(mpid not in pids and check._admin(monitor,review,guard)==mpid
                and check._query(monitor,check.MONITOR_SQL,guard)[0] < self.begin,
                "R4G_LEDGER_MONITOR")
        for pid in sorted(pids):
            require(check._query(monitor,check.ABSENT_SQL,guard,(pid,))==(True,),
                    "R4G_LEDGER_SESSION_REMAINS")
        require(check._admin(monitor,review,guard)==mpid and
                _read_complete_archive(self.path,os.geteuid())[1]==pin, "R4G_LEDGER_DRIFT")
        guard()
        return {"ledger_sha":pin,"content_sha":ops.digest(encode({k:ops.digest(v) for k,v in records.items()})),
                "run":self.run,"cluster":self.cluster,"phase":self.phase,"operation":self.operation,
                "begun":self.begin,"observed":time.time(),"pids":sorted(pids),"monitor_pid":mpid,
                "scope":"INDEPENDENT_SERVER_PID_ABSENCE","production_admission":"HOLD"}


def seal_pending_ledger(run, review, monitor, guard):
    """Independent monitor seals the one ledger that still lacks absence.

    The checker records connect originals. Absence must be observed by the
    same monitor backend later closed in the terminal receipt.
    """
    from .md08_f5n_r4g_validation import ROOT
    from .md08_f5n_independent import root_parents
    require(ops.hex64(run),"R4G_LEDGER_RUN")
    root=ROOT/("observer-ledgers-"+run)
    root_parents(root)
    prefix="r4g-"+run+"-sessions-"
    pending=[]
    for path in sorted(root.glob(prefix+"*")):
        suffix=path.name[len(prefix):]
        if path.is_dir() and suffix.isdigit() and not path.with_name(path.name+".absence.json").exists():
            pending.append(path)
    require(len(pending)==1,"R4G_LEDGER_PENDING")
    path=pending[0]
    start=json.loads((path/"start.json").read_text())
    require(encode(start)==(path/"start.json").read_bytes()
            and start=={"run":run,"cluster":review["cluster"],"value":start["value"],
                        "production_admission":"HOLD"}
            and set(start["value"])=={"begun","phase","operation"},"R4G_LEDGER_START")
    ledger=object.__new__(Ledger)
    ledger.path,ledger.run,ledger.cluster=path,run,review["cluster"]
    ledger.phase,ledger.operation=start["value"]["phase"],start["value"]["operation"]
    ledger.begin,ledger.index=start["value"]["begun"],0
    receipt=ledger.verify(monitor,review,guard)
    ops.once(path.with_name(path.name+".absence.json"),encode(receipt))
    guard()
    return receipt


def guarded_work(ledger, monitor, review, work, expires, mono_end, runner):
    """The monitor is owned by the parent; child never borrows its driver FD."""
    from .md08_f5n_r4g_checker import _remaining
    primary=None
    token=ACTIVE.set(ledger)
    try:
        result=runner(work,expires-.25,mono_end-.25)
    except BaseException as exc:
        primary=exc
    finally:
        ACTIVE.reset(token)
    try:
        receipt=ledger.verify(monitor,review,lambda:_remaining(mono_end,expires))
        # Separate sibling record; immutable scanned directory stays untouched.
        ops.once(ledger.path.with_name(ledger.path.name+".absence.json"),encode(receipt))
        _remaining(mono_end,expires)
    except BaseException:
        raise UnsafeSessions(primary) from None
    if primary is not None:
        raise primary
    return result


def read_validation_bundle(run,candidate,phase_records,review):
    """Fixed original lab ledger root, never the production channel path."""
    from .md08_f5n_r4g_validation import ROOT
    require(ops.hex64(run),"R4G_LEDGER_RUN")
    return _read_original_bundle(ROOT/("observer-ledgers-"+run),run,candidate,phase_records,review)


def read_original_bundle(run, candidate, phase_records, review):
    """Independent stable read of the fixed root session journal locations.
    Returns material for a separate immutable archive, does not publish it.
    """
    from . import md08_f5n_ready as ready
    require(ops.hex64(run),"R4G_LEDGER_RUN")
    return _read_original_bundle(ready.channel_path(run).parent,run,candidate,phase_records,review)


def _read_original_bundle(root,run,candidate,phase_records,review):
    from . import md08_f5n_transition as n
    from .md08_f5n_independent import root_parents
    from .md08_f5n_r4g_trace import _read_complete_archive, verify_session_bundle
    require(ops.hex64(run) and run==candidate["run"],"R4G_LEDGER_RUN")
    root_parents(root)
    prefix="r4g-"+run+"-sessions-"
    paths=sorted(root.glob(prefix+"*"))
    directories=[path for path in paths if path.name[len(prefix):].isdigit()]
    require(0<len(directories)<=6 and {path.name for path in paths}==
            {name for i in range(1,len(directories)+1) for name in
             (prefix+str(i),prefix+str(i)+".absence.json")},
            "R4G_LEDGER_SOURCE_SET")
    entries=[]; snapshots=[]
    for path in directories:
        raw,pin=_read_complete_archive(path,0)
        receipt_path=path.with_name(path.name+".absence.json")
        receipt,ident=n._root_record_snapshot(receipt_path)
        require(receipt["ledger_sha"]==pin,"R4G_LEDGER_SOURCE_PIN")
        records={k:json.loads(v) for k,v in raw.items()}
        require(all(encode(v)==raw[k] for k,v in records.items()),"R4G_LEDGER_SOURCE_CANONICAL")
        entries.append({"records":records,"absence":receipt})
        snapshots.append((path,pin,receipt_path,receipt,ident))
    bundle={"run":run,"entries":entries,"production_admission":"HOLD"}
    verify_session_bundle(bundle,candidate,phase_records,review)
    require(paths==sorted(root.glob(prefix+"*")),"R4G_LEDGER_SOURCE_DRIFT")
    for path,pin,receipt_path,receipt,ident in snapshots:
        require(_read_complete_archive(path,0)[1]==pin and
                n._root_record_snapshot(receipt_path)==(receipt,ident),"R4G_LEDGER_SOURCE_DRIFT")
    return bundle


class VerifiedWorkFailure(Hold):
    """The single work process failed, was reaped and all owned DB PIDs are absent."""
    def __init__(self, primary):
        from .md08_f5n_transition import error_code
        super().__init__(error_code(primary))


def bounded_scoped_work(path, run, review, phase, operation, monitor, work,
                        expires, mono_end, runner):
    """No filesystem or database I/O in the coordinating process.

    A separate bounded worker creates the exclusive journal, another performs
    the work without inheriting the monitor FD, and a third reads originals,
    verifies absence through the independent monitor and durably records it.
    All use the same absolute request cutoff. A partial journal or uncertain
    monitor frame permanently invalidates this coordinator, not just its phase.
    """
    from . import md08_f5n_deadline as d
    from .md08_f5n_r4g_checker import _remaining
    primary = None
    try:
        # Leave explicit time for cleanup verification, reaping and caller ACK.
        # Never borrow inverse or final time, even when preparation takes longer.
        guard=lambda:_remaining(mono_end,expires)
        require(guard()>=2.5,"R4G_SCOPED_WINDOW")
        ack=(expires-.1,mono_end-.1)
        cleanup=(ack[0]-.2,ack[1]-.2)
        work_hard=(cleanup[0]-1.3,cleanup[1]-1.3)
        work_end=(work_hard[0]-.2,work_hard[1]-.2)
        prep_hard=(min(work_end[0]-.1,time.time()+.6),
                   min(work_end[1]-.1,time.monotonic()+.6))
        prep_end=(prep_hard[0]-.2,prep_hard[1]-.2)
        def prepare():
            ledger=Ledger(path,run,review["cluster"],phase,operation)
            return ledger.begin
        begun=runner(prepare,*prep_end,return_value=True,hard_end=prep_hard)
        require(type(begun) in (int,float) and 0<begun<=time.time(),
                "R4G_LEDGER_PREPARE")
        ledger=object.__new__(Ledger)
        ledger.path,ledger.run,ledger.cluster=path,run,review["cluster"]
        ledger.phase,ledger.operation,ledger.begin,ledger.index=phase,operation,begun,0
        token=ACTIVE.set(ledger)
        try:
            result=runner(work,*work_end,hard_end=work_hard)
        except Exception as exc:
            # A worker whose exit is unknown must not overlap the inverse.
            require(str(exc)!="DB_R2_CHECKER_UNREAPED","DB_R2_CHECKER_UNREAPED")
            primary=exc
        finally:
            ACTIVE.reset(token)
        def verify():
            monitor.tighten(cleanup[1],cleanup[0])
            receipt=ledger.verify(monitor,review,lambda:_remaining(cleanup[1],cleanup[0]))
            ops.once(path.with_name(path.name+".absence.json"),encode(receipt))
            _remaining(cleanup[1],cleanup[0])
            return ops.digest(encode(receipt))
        runner(verify,*cleanup,keep_fds=(monitor.sock.fileno(),),hard_end=ack)
        guard()
    except BaseException as exc:
        # Close the stream even if a late response or failed fsync remains.
        try:monitor.close()
        finally:raise UnsafeSessions(primary or exc) from None
    if primary is not None:
        raise VerifiedWorkFailure(primary)
    return result
