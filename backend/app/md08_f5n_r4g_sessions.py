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


def read_original_bundle(run, candidate, phase_records, review):
    """Independent stable read of the fixed root session journal locations.
    Returns material for a separate immutable archive, does not publish it.
    """
    from . import md08_f5n_ready as ready, md08_f5n_transition as n
    from .md08_f5n_independent import root_parents
    from .md08_f5n_r4g_trace import _read_complete_archive, verify_session_bundle
    require(ops.hex64(run) and run==candidate["run"],"R4G_LEDGER_RUN")
    root=ready.channel_path(run).parent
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
