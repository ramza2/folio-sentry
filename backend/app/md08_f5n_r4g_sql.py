"""Owned isolated SQL transport. No production Session entrypoint or DSN fallback.

The parent owns the real Session trace; the child owns one driver and never
sends an ACK for the reviewed post-COMMIT fault. A lost response is not proof
of commit. The independently observed original XID remains mandatory.
"""
from contextlib import contextmanager
import os
import signal
import socket
import subprocess
import time

from . import md08_f5n_deadline as d, md08_f5n_r4g_trace as trace
from . import md08_f5d_ops as ops, md08_f5d_transition as tx
from .md08_f5d_evidence import encode
from .md08_f5n_r4g_checker import _remaining, CleanupHold


class Child:
    """A waitpid-owned PID, never a name, arbitrary external PID or group."""
    def __init__(self,pid):
        tx.require(type(pid) is int and pid > 0, "R4G_R11_CHILD_PID")
        self.pid,self.status=pid,None
        self.owner=os.getpid()
        self.ipc=None

    def poll(self):
        # Fork-inherited handles are not authority to wait or signal.
        tx.require(os.getpid()==self.owner, "R4G_R11_CHILD_OWNER")
        if self.status is None:
            done,status=os.waitpid(self.pid,os.WNOHANG)
            tx.require(done in (0,self.pid), "R4G_R11_WAITPID_IDENTITY")
            if done:self.status=os.waitstatus_to_exitcode(status)
        return self.status

    def kill(self):
        if self.poll() is None:
            try:os.kill(self.pid,signal.SIGKILL)
            except ProcessLookupError:pass

    def wait(self,timeout):
        end=time.monotonic()+timeout
        while True:
            status=self.poll()
            if status is not None:return status
            if time.monotonic()>=end:raise subprocess.TimeoutExpired("isolated-sql",timeout)
            time.sleep(min(.005,max(0.,end-time.monotonic())))


def _fd_id(sock):
    info=os.fstat(sock.fileno())
    return (info.st_dev,info.st_ino)


def _clear_inherited_updates():
    from .md08_f5n_independent import _DEADLINE_UPDATE, _PHASE_UPDATE
    _PHASE_UPDATE.set(None)
    _DEADLINE_UPDATE.set(None)


NESTED_IPC = __import__("contextvars").ContextVar("r4g_r12_nested_ipc", default=None)


def _nested_left():
    from .md08_f5n_r4g_checker import _remaining
    from .md08_f5n_r4g_completion import WINDOW
    value = WINDOW.get()
    if value is None:
        return 1
    return _remaining(value[1], value[0])


def report_nested_session(role, backend_pid, *, phase):
    sock = NESTED_IPC.get()
    if sock is None:
        return
    d._send(sock, {"session": role, "role": role, "backend_pid": backend_pid,
                   "pid": os.getpid(), "phase": phase}, _nested_left)
    ack = d._recv(sock, _nested_left)
    tx.require(ack == {"session_ack": backend_pid, "role": role, "pid": os.getpid()},
               "R4G_R12_SESSION_ACK")


def report_runner_session(role, backend_pid, *, phase):
    """Runner-owned admin/ACL connects are reserved, then independently acquired."""
    from .md08_f5n_r4g_coordinator import ACQUIRE_CHANNEL, RUNNER_CHANNEL
    sock = ACQUIRE_CHANNEL.get()
    from .md08_f5n_r4g_machine import SESSION_HANDOFF
    if sock is None or sock is not RUNNER_CHANNEL.get() or SESSION_HANDOFF.get() is None:
        return
    d._send(sock, {"session": role, "role": role, "backend_pid": backend_pid,
                   "pid": os.getpid(), "phase": phase}, _nested_left)
    ack = d._recv(sock, _nested_left)
    tx.require(ack == {"session_ack": backend_pid, "role": role, "pid": os.getpid()},
               "R4G_R12_SESSION_ACK")


def report_runner_close(role, backend_pid):
    from .md08_f5n_r4g_coordinator import ACQUIRE_CHANNEL, RUNNER_CHANNEL
    sock = ACQUIRE_CHANNEL.get()
    from .md08_f5n_r4g_machine import SESSION_HANDOFF
    if sock is None or sock is not RUNNER_CHANNEL.get() or SESSION_HANDOFF.get() is None:
        return
    d._send(sock, {"session_close": role, "role": role, "backend_pid": backend_pid,
                   "pid": os.getpid()}, _nested_left)
    ack = d._recv(sock, _nested_left)
    tx.require(ack == {"session_close_ack": backend_pid, "role": role, "pid": os.getpid()},
               "R4G_R12_SESSION_CLOSE_ACK")


def report_nested_close(role, backend_pid):
    sock = NESTED_IPC.get()
    if sock is None:
        return
    d._send(sock, {"session_close": role, "role": role, "backend_pid": backend_pid,
                   "pid": os.getpid()}, _nested_left)
    ack = d._recv(sock, _nested_left)
    tx.require(ack == {"session_close_ack": backend_pid, "role": role, "pid": os.getpid()},
               "R4G_R12_SESSION_CLOSE_ACK")


CHECKER_PARENT = __import__("contextvars").ContextVar("r4g_r12_checker_parent", default=None)


def report_checker_session(role, backend_pid, *, phase, acquire_role=None):
    sock = CHECKER_PARENT.get()
    if sock is None:
        return
    frame = {"session": role, "role": role, "backend_pid": backend_pid,
             "pid": os.getpid(), "phase": phase}
    if acquire_role is not None:
        frame["acquire_role"] = acquire_role
    d._send(sock, frame, _nested_left)
    ack = d._recv(sock, _nested_left)
    tx.require(ack == {"session_ack": backend_pid, "role": role, "pid": os.getpid()},
               "R4G_R12_SESSION_ACK")


def report_checker_close(role, backend_pid):
    sock = CHECKER_PARENT.get()
    if sock is None:
        return
    d._send(sock, {"session_close": role, "role": role, "backend_pid": backend_pid,
                   "pid": os.getpid()}, _nested_left)
    ack = d._recv(sock, _nested_left)
    tx.require(ack == {"session_close_ack": backend_pid, "role": role, "pid": os.getpid()},
               "R4G_R12_SESSION_CLOSE_ACK")


def _install_nested_updates(sock, identity):
    from . import md08_f5n_deadline as deadline
    from .md08_f5n_independent import _DEADLINE_UPDATE, _PHASE_UPDATE
    from .md08_f5n_r4g_checker import _remaining
    tx.require(_fd_id(sock)==identity,"R4G_R12_NESTED_IPC")
    NESTED_IPC.set(sock)
    def left():
        from .md08_f5n_r4g_completion import WINDOW
        value=WINDOW.get()
        if value is None:
            return 1
        return _remaining(value[1], value[0])
    def phase_update(phase, wall, mono):
        deadline._send(sock, {"phase":[phase, wall, mono], "pid": os.getpid()}, left)
    def deadline_update(wall, mono):
        deadline._send(sock, {"deadline":[wall, mono], "pid": os.getpid()}, left)
    _PHASE_UPDATE.set(phase_update)
    _DEADLINE_UPDATE.set(deadline_update)


def launch(work, *, nested_ipc=False):
    import ctypes
    import threading
    tx.require(threading.active_count()==1,"R4G_LAB_SQL_THREADS")
    parent,child=socket.socketpair()
    ipc_parent=ipc_child=None
    ipc_id=None
    if nested_ipc:
        from .md08_f5n_independent import _DEADLINE_UPDATE, _PHASE_UPDATE
        tx.require(_PHASE_UPDATE.get() is not None or _DEADLINE_UPDATE.get() is not None,
                   "R4G_R12_NESTED_IPC")
        ipc_parent,ipc_child=socket.socketpair()
        ipc_id=_fd_id(ipc_child)
    owner=os.getpid()
    try:
        pid=os.fork()
    except BaseException:
        parent.close();child.close()
        if ipc_parent is not None:
            ipc_parent.close();ipc_child.close()
        raise
    if pid==0:
        try:
            parent.close()
            if ipc_parent is not None:
                ipc_parent.close()
            libc=ctypes.CDLL(None,use_errno=True)
            tx.require(libc.prctl(1,signal.SIGKILL,0,0,0)==0 and os.getppid()==owner,
                       "R4G_LAB_SQL_PARENT")
            keep={child.fileno()}
            if ipc_child is not None:
                keep.add(ipc_child.fileno())
            for value in os.listdir("/proc/self/fd"):
                fd=int(value)
                if fd>2 and fd not in keep:
                    try:os.close(fd)
                    except OSError:pass
            if ipc_child is not None:
                _install_nested_updates(ipc_child, ipc_id)
            else:
                _clear_inherited_updates()
            work(child)
        except BaseException:
            child.close();os._exit(1)
        child.close();os._exit(0)
    child.close()
    if ipc_child is not None:
        ipc_child.close()
    owned=Child(pid)
    owned.ipc=ipc_parent
    return parent,owned


class ACLSession(d.Session):
    """Map the actual ACLProgram calls to the shared bounded IPC Session.
    Pre-COMMIT revalidation runs before the physical frame; the trace marks
    ACL COMMIT only after it passes, never by inspecting a returned digest.
    """
    def execute(self,statement,args=None,*,before_dispatch=None):
        if statement=="BEGIN":
            tx.require(self.tx_end is None and self.budget()>=d.TRANSACTION_SECONDS,"DB_R2_TRANSACTION_RESERVE")
            self.tx_end=time.monotonic()+d.TRANSACTION_SECONDS
            self.tx_wall_end=time.time()+d.TRANSACTION_SECONDS
            return self.call({"op":"begin"})
        if statement=="COMMIT":
            tx.require(self.tx_end is not None,"DB_R4_CHILD_TX_STATE")
            try:
                if before_dispatch is not None:before_dispatch()
                self.remaining()
                if getattr(self,"acl_forward",False) and before_dispatch is not None:
                    trace.note("acl_commit_expected",self)
                return self.call({"op":"commit"})
            except BaseException:
                self.failed=True
                raise
            finally:self.tx_end=self.tx_wall_end=None
        tx.require(before_dispatch is None,"R4G_LAB_SQL_CALLBACK")
        return super().execute(statement,args)


def acl_statements():
    from . import md08_f5n_transition as n, md08_f5d_site as site
    from . import md08_f5n_r4g_lab as lab
    from .md08_f5n_r4g_reload import STATE_SQL
    return frozenset({tx.IDENTITY,tx.PREFLIGHT,tx.REVOKE_GUARD,site.CATALOG_SQL,
        n.ACL_OBJECT_SQL,*tx.INSTALL,*tx.REMOVE,lab.LOADED_SQL,STATE_SQL,
        "SET LOCAL lock_timeout='1s'",d.LEGACY_LOCAL_TIMEOUT,
        "SET LOCAL search_path=pg_catalog,pg_temp","SELECT pg_try_advisory_xact_lock(80505)",
        "SELECT pg_current_xact_id()::text",lab.STATUS})


def precommit(db,phase,program,root,review,run,guard,config_seal):
    """The child checks durable ownership and the actual SQL state again
    inside the raw driver's last pre-dispatch callback. No partial COMMIT.
    """
    import json
    from . import md08_f5n_transition as n, md08_f5n_r4g_lab as lab
    from .md08_f5n_ownership import read_record
    def record(name):
        guard()
        raw,info=read_record(root,name)
        val=json.loads(raw)
        tx.require(encode(val)==raw,"R4G_LAB_SQL_RECORD")
        return val,info
    guard()
    if program.phase is None:
        tx.require(phase=="inverse" and n.catalog_pin(db)==review["baseline_catalog"],
                   "R4G_LAB_SQL_EMPTY_COMMIT")
        return
    intent,info=record(n.ACL_INTENT)
    ready,ready_info=record(n.ACL_READY)
    tx.require(intent["review_sha"]==run and intent["phase"]=="acl-install"
               and intent["sql_generation"]==review["sql_generation"]
               and intent["db_cid"]==review["db_cid"]
               and intent["baseline_catalog"]==review["baseline_catalog"]
               and intent["installed_catalog"]==review["installed_catalog"]
               and ready["intent"]==ops.digest(encode(intent)),"R4G_LAB_SQL_OWNERSHIP")
    gen,hba,epoch=lab.loaded_metadata(db)
    tx.require((gen,hba,epoch,config_seal())==(intent["generation"],intent["hba"],
               intent["reload"],intent["config_seal"]),"R4G_LAB_SQL_LOADED_DRIFT")
    xid=n.xid8(intent["xid"])
    if phase=="forward":
        tx.require(n.catalog_pin(db)==review["installed_catalog"] and
                   n.acl_object_identity(db,xid)==ready["objects"] and
                   db.execute("SELECT pg_current_xact_id()::text").fetchone()==(xid,),
                   "R4G_LAB_SQL_COMMIT_CATALOG")
    else:
        inverse,inverse_info=record(n.ACL_INVERSE)
        tx.require(inverse=={"ready":ready,"review_sha":run,"phase":"acl-inverse"} and
                   n.catalog_pin(db)==review["rollback_catalog"] and
                   n.acl_xact_status(db,xid)=="committed" and
                   record(n.ACL_INVERSE)==(inverse,inverse_info),"R4G_LAB_SQL_INVERSE_CATALOG")
    tx.require(record(n.ACL_INTENT)==(intent,info) and record(n.ACL_READY)==(ready,ready_info),
               "R4G_LAB_SQL_RECORD_DRIFT")
    guard()


def serve(channel,db,seen,phase,scenario,ends,guard,*,verify_commit,record_fault=None):
    """The fixed lab child command loop. Driver and scope are opened by
    `owned_acl_session`, not received from the IPC wire. Only reviewed SQL.
    """
    from . import md08_f5n_r4g_lab as lab
    clock=d.ChildDeadline(list(ends))
    statements=acl_statements()
    program=d.SQLProgram()
    first=True
    locked=False
    def remaining():
        guard()
        return clock.remaining()
    if isinstance(db,d.SQLBoundary):
        previous=db.guard
        db.remaining=remaining
        db.guard=lambda:(previous(),remaining())
    while True:
        envelope=d._recv(channel,remaining)
        req=clock.receive(envelope)
        if first:
            tx.require(req=={"op":"ready"},"R4G_LAB_SQL_READY")
            rows=[[seen["pid"],seen["cluster"],seen["generation"]]];first=False
        elif req=={"op":"close"}:
            tx.require(not program.in_tx,"R4G_LAB_SQL_CLOSE_TX")
            d._send(channel,{"rows":[]},remaining);return
        elif req=={"op":"begin"}:
            program.begin();db.execute("BEGIN");rows=[];locked=False
        elif req=={"op":"commit"}:
            tx.require(locked,"R4G_LAB_SQL_ADVISORY_LOCK")
            def before():
                verify_commit(db,program,remaining)
                program.commit()
            db.execute("COMMIT",before_dispatch=before);rows=[];locked=False
            if phase=="forward" and scenario=="commit_uncertain_inverse_verified":
                # PostgreSQL processed COMMIT. Deliberately lose the response;
                # independent pg_xact_status, not this branch, decides inverse.
                if record_fault is not None:record_fault("commit",clock.request_end,remaining)
                return
        else:
            tx.require(set(req)=={"op","sql","args"} and req["op"]=="execute","R4G_LAB_SQL_REQUEST")
            sql,args=req["sql"],req["args"]
            from .md08_f5n_r4g_reload import STATE_SQL
            if sql in (lab.LOADED_SQL,STATE_SQL):tx.require(args is None,"R4G_LAB_SQL_ARGS")
            else:
                # The production allowlist contains path/role operations not
                # usable here. Never accept production paths or reload SQL.
                tx.require(type(sql) is str and "pg_reload_conf" not in sql and
                           "pg_stat_file" not in sql and "pg_read_binary_file" not in sql,
                           "R4G_LAB_SQL_SCOPE")
                d.verified_sql(sql,args,statements)
            # _admin sends IDENTITY before the advisory lock, and forward()
            # probes PREFLIGHT before replaying the reviewed INSTALL sequence.
            if sql in (*tx.INSTALL,*tx.REMOVE) and sql!=tx.IDENTITY:
                tx.require(locked,"R4G_LAB_SQL_ADVISORY_LOCK")
            replay = program.programs[phase]
            if (sql==tx.REVOKE_GUARD and program.index==len(replay)
                    or phase=="inverse" and sql==tx.PREFLIGHT
                    and program.index in (0,len(replay))):
                # Inverse no-mutation and post-REMOVE baseline checks are
                # read-only guards, not forward replay statements.
                pass
            elif not (program.index==0 and sql in replay and sql!=replay[0]
                    and sql in (tx.IDENTITY, tx.PREFLIGHT)):
                if not (sql==tx.IDENTITY and not locked):
                    program.statement(sql,phase)
            result=db.execute(sql,args) if args is not None else db.execute(sql)
            rows=result.fetchall() if getattr(result,"description",None) is not None else []
            if sql=="SELECT pg_try_advisory_xact_lock(80505)":
                tx.require(program.in_tx and rows==[(True,)],"R4G_LAB_SQL_ADVISORY_LOCK")
                locked=True
            if (phase=="forward" and scenario=="forward_timeout_inverse_verified"
                    and sql==tx.INSTALL[0] and locked and program.phase=="forward"
                    and program.index==1):
                # Only the ordered INSTALL after ACL_INTENT/XID is durable,
                # never the earlier _admin IDENTITY. Timeout at this request's
                # fixed wall/mono cap. Parent must reap and prove PID absent.
                # Stay unacknowledged a short bounded interval beyond the
                # parent cutoff; PDeathSig and exact reaping still apply.
                # Exiting first would falsely classify a timeout as EOF.
                if record_fault is not None:record_fault("execute",clock.request_end,remaining)
                stop=clock.request_end[1]+.1
                while time.monotonic()<stop:
                    time.sleep(min(.01,max(0.,stop-time.monotonic())))
                return
        remaining()
        d._send(channel,{"rows":[list(row) for row in rows]},remaining)
        clock.finish(req)


@contextmanager
def owned_acl_session(machine,phase,monitor):
    """Wire the actual bounded SQL/trace primitives to a fixed lab reservation.
    The monitor is a separate preexisting connection proxy, never inherited
    by the SQL child. Unknown PID or cleanup prevents any subsequent inverse.
    """
    from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_lab as lab
    from . import md08_f5n_r4g_checker as check
    tx.require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
               and machine.budget.phase==phase,"R4G_LAB_SQL_OFF")
    from .md08_f5n_r4g_connect import BoundedMonitorClient
    tx.require(type(monitor) is BoundedMonitorClient and not monitor.invalid
               and monitor.cluster==machine.manifest["cluster"]
               and monitor.generation==machine.review["sql_generation"],"R4G_LAB_SQL_MONITOR")
    root=machine.root
    intent=root/("sql-"+phase+".intent.json")
    pid_path=root/("sql-"+phase+".pid.json")
    absence=root/("sql-"+phase+".absence.json")
    begun=time.time();machine.require_budget()
    ops.once(intent,encode({"run":machine.review_sha,"phase":phase,"begun":begun,"production_admission":"HOLD"}))
    ends=(machine.budget.phase_wall_end,machine.budget.phase_mono_end)
    def child(channel):
        def connected(pid):
            ops.once(pid_path,encode({"run":machine.review_sha,"phase":phase,"pid":pid,"production_admission":"HOLD"}))
        from .md08_f5n_r4g_coordinator import ACQUIRE_CHANNEL
        token = ACQUIRE_CHANNEL.set(channel)
        try:
            _serve_acl(channel, connected)
        finally:
            ACQUIRE_CHANNEL.reset(token)
    def _serve_acl(channel, connected):
        with lab.write_admin(machine.manifest,machine.raw_manifest,machine.manifest_pin,
             machine.namespace_facts,root,ends[1],ends[0],on_connected=connected) as (db,seen):
            from . import md08_f5n_r4g_fault as fault
            record_fault=(lambda operation,request_end,guard:fault.record_dispatch(
                    machine.manifest,seen,operation,request_end,guard)) if fault.enabled(machine.manifest) else None
            serve(channel,db,seen,phase,machine.manifest["scenario"],ends,machine.require_budget,
                verify_commit=lambda conn,program,guard:precommit(conn,phase,program,root,
                    machine.review,machine.review_sha,guard,machine.config_seal),record_fault=record_fault)
    channel,process=launch(child)
    from .md08_f5n_r4g_machine import registry_active
    run = machine.manifest.get("run") if type(machine.manifest) is dict else None
    if type(run) is str and registry_active(run):
        left = machine.require_budget
        msg = d._recv(channel, left)
        tx.require(type(msg) is dict and msg.get("session_reserve") == "acl"
                   and msg.get("role") == "acl" and msg.get("pid") == process.pid,
                   "R4G_R12_SESSION_UNKNOWN")
        nested = NESTED_IPC.get()
        tx.require(nested is not None, "R4G_R12_SESSION_UNKNOWN")
        d._send(nested, msg, left)
        ack = d._recv(nested, left)
        tx.require(type(ack) is dict and ack.get("session_reserve_ack") == "acl"
                   and ack.get("pid") == process.pid and type(ack.get("intent")) is str,
                   "R4G_R12_SESSION_UNKNOWN")
        d._send(channel, ack, left)
    # Ownership starts at fork return, not after session construction or
    # trace registration. A failed constructor has no usable Session.close.
    primary=None
    try:
        session=ACLSession(channel,process,machine.require_budget,bind_deadline=True)
        session.acl_forward=phase=="forward"
        trace.note("session_open",session)
    except BaseException as exc:
        from .md08_f5n_r4g_reap import recover
        machine.session_unreaped=True
        errors=["LAB_SQL_BOOTSTRAP_ABSENCE_UNKNOWN"]
        try:channel.close()
        except Exception:errors.append("ACTOR_CHANNEL_CLOSE_UNKNOWN")
        try:
            # Even a successful waitpid cannot prove an unidentified DB
            # session absent. Do not permit inverse after bootstrap failure.
            reserve=d.FINAL_SECONDS+(d.INVERSE_SECONDS if phase=="forward" else 0)
            failed=recover({"acl-"+phase:process},
                    min(machine.budget.wall_end-reserve,ends[0]+d.HANDOFF_SECONDS,time.time()+d.REAP_SECONDS),
                    min(machine.budget.monotonic_end-reserve,ends[1]+d.HANDOFF_SECONDS,time.monotonic()+d.REAP_SECONDS))
            if failed:errors.append("ACTOR_REAP_UNKNOWN")
        except Exception:errors.append("ACTOR_REAP_UNKNOWN")
        raise CleanupHold(exc,errors) from None
    try:
        row=session.call({"op":"ready"}).fetchone()
        tx.require(type(row) is tuple and len(row)==3 and type(row[0]) is int and row[0]>0
                   and row[1:]==(machine.manifest["cluster"],machine.review["sql_generation"]),"R4G_LAB_SQL_ID")
        session.backend_pid=row[0]
        report_nested_session("acl", session.backend_pid, phase=phase)
        yield session,{"pid":row[0],"cluster":row[1],"generation":row[2]}
    except BaseException as exc:
        primary=exc;session.failed=True;raise
    finally:
        try:
            session.close()
            tx.require(process.poll() is not None,"DB_R2_OWNED_SESSION_UNREAPED")
            # Only the handoff reserve may be used for teardown/absence.
            wall=min(machine.budget.wall_end-d.FINAL_SECONDS-(d.INVERSE_SECONDS if phase=="forward" else 0),
                     machine.budget.phase_wall_end+d.HANDOFF_SECONDS)
            mono=min(machine.budget.monotonic_end-d.FINAL_SECONDS-(d.INVERSE_SECONDS if phase=="forward" else 0),
                     machine.budget.phase_mono_end+d.HANDOFF_SECONDS)
            left=lambda:_remaining(mono,wall)
            import json
            raw=v._read(pid_path,65536);record=json.loads(raw)
            pid=record["pid"]
            tx.require(encode(record)==raw and record=={"run":machine.review_sha,"phase":phase,"pid":pid,"production_admission":"HOLD"}
                       and type(pid) is int and pid>0 and session.backend_pid in (None,pid),"R4G_LAB_SQL_PID_UNKNOWN")
            if getattr(machine,"independent_sql",False) is True:
                from . import md08_f5n_r4g_fault as fault
                if phase=="forward" and fault.enabled(machine.manifest) and machine.manifest["scenario"]!="forward_verified":
                    fault.record_event(machine.manifest,trace.ACTIVE.get(),left)
                from .md08_f5n_r4g_completion import prove_owned_absence
                tx.require(prove_owned_absence(monitor,machine,phase,wall,mono) is True,"R4G_R7_SQL_ABSENCE")
            else:
                # Legacy fixture/primitive callers are not R7 complete paths.
                tx.require(monitor.prove_absent(pid,begun,wall,mono) is True,"R4G_LAB_SQL_ABSENCE")
            left()
            ops.once(absence,encode({"run":machine.review_sha,"phase":phase,"pid":pid,
                          "pid_record":ops.digest(raw),"scope":"RUNNER_TRANSCRIPT_NOT_INDEPENDENT_ARCHIVE","production_admission":"HOLD"}))
            left();trace.note("session_closed",session)
            report_nested_close("acl", pid)
        except BaseException:
            machine.session_unreaped=True
            raise CleanupHold(primary,["LAB_SQL_ABSENCE_OR_REAP_UNKNOWN"]) from None
        if primary is None:tx.require(not session.failed,"R4G_LAB_SQL_CLOSE_FAILED")
