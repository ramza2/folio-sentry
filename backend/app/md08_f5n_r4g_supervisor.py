"""R8 lab-only monitor, witness and last-process closure.

No provisioning, root approval/pin writer, production socket, reconnect, or
PostgreSQL mutation. A separately provisioned, pinned role parent owns its
children. The runner never creates the independent terminal originals.
"""
import json
import os
from pathlib import Path
import socket
import stat
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_checker as check, md08_f5n_r4g_connect as connect
from . import md08_f5n_r4g_completion as completion, md08_f5n_r4g_terminal as terminal
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from .md08_f5n_authority import process_identity, validate_process_identity
from .md08_f5n_prearm import _sig
from .md08_f5n_r4g_completion import backend_identity

# AF_UNIX sun_path has a 108-byte limit. A 64-hex run name in the old
# /var/lib path exceeded it. One independently reserved run, fixed short
# socket names; every request still binds run, manifest, review and peer.
SOCKET_ROOT=Path("/run/f5n-r4g-validation/ipc")


def socket_path(role):
    require(role in ("monitor","witness","lifecycle","commit","archive"),"R4G_R8_SOCKET_ROLE")
    path=SOCKET_ROOT/(role+".sock")
    require(len(os.fsencode(path))<108,"R4G_R8_SOCKET_LENGTH")
    return path


def socket_identity(path):
    from .md08_f5n_independent import root_parents
    root_parents(path.parent)
    parent=path.parent.lstat()
    info=path.lstat()
    require(path.resolve(strict=True)==path and parent.st_uid==0 and
            stat.S_ISDIR(parent.st_mode) and stat.S_IMODE(parent.st_mode)==0o700 and
            info.st_uid==0 and stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode)==0o600,
            "R4G_R8_SOCKET_IDENTITY")
    return _sig(info)


def peer_identity(channel):
    from .md08_f5n_ready import peer
    return process_identity(peer(channel,0))


def control_snapshot(path, validation):
    """Bind identity as well as bytes of BOTH dynamic control objects.

    The pin verifier individually checks each read; retain signatures across
    reads and across the lifetime, including same-byte atomic replacement.
    """
    from .md08_f5d_site import _root_pin
    pinpath=path.with_suffix(".sha256")
    def sig():
        return (_sig(path.lstat()),_sig(pinpath.lstat()),
                _sig(path.parent.lstat())[:6])
    first=sig()
    raw=validation._read(path,65536)
    pin=_root_pin(pinpath)
    require(sig()==first and validation._read(path,65536)==raw
            and _root_pin(pinpath)==pin and sig()==first,"R4G_R9_CONTROL_IDENTITY")
    return raw,pin,first


class Scope:
    """Pinned static launch authority plus independently observed runtime IDs.

    Controls are external, validation-only, never written by this module.
    They bind the actual refreshed review independently from manifest.run.
    """
    def __init__(self,manifest,review,end,wall_end):
        from . import md08_f5n_r4g_validation as v
        from .md08_f5d_site import _root_pin
        require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
                and review["approval"] is None and review["cluster"]==manifest["cluster"],
                "R4G_R8_SUPERVISOR_OFF")
        self.v,self.manifest,self.review=v,manifest,review
        self.run=manifest["run"]
        require(ops.hex64(self.run),"R4G_R8_RUN")
        self.root=v.ROOT/("run-"+self.run)
        self.observer=v.ROOT/("observer-"+self.run)
        self.raw=v._read(v.MANIFEST,65536)
        self.pin=_root_pin(v.ANCHOR)
        self.review_sha=ops.digest(encode(review))
        self.end,self.wall_end=end,wall_end
        require(wall_end<=manifest["expires"] and wall_end<=manifest["timer_due"]-600 and
                0<check._remaining(end,wall_end)<=60,"R4G_R8_SUPERVISOR_WINDOW")
        self.facts=v._guard_manifest(manifest,self.raw,self.pin,None)
        ops.private(self.root.lstat(),True)
        require(self.root.resolve(strict=True)==self.root,"R4G_R8_RUN_DIRECTORY")
        ops.private(self.observer.lstat(),True)
        require(self.observer.resolve(strict=True)==self.observer,"R4G_R8_OBSERVER")
        self.originals={}
        self.seal=None
        self.guard()
        self._handoff()

    def _handoff(self):
        from . import md08_f5n_r4g_handoff as handoff
        path=self.v.ROOT/("role-handoff-"+self.run+".json")
        signature=_sig(path.lstat())
        raw=self.v._read(path,65536)
        info=json.loads(raw)
        names=handoff.NAMES
        if self.manifest["scenario"]=="commit_uncertain_inverse_verified":
            names=(*names,"commit-observer-review")
        controls={name:self.control(name)[1] for name in names}
        require(encode(info)==raw and info=={"purpose":handoff.PURPOSE,"run":self.run,
            "manifest_sha":self.pin,"review_sha":self.review_sha,"controls":controls,
            "production_admission":"HOLD"} and _sig(path.lstat())==signature,
            "R4G_R9_HANDOFF_REQUIRED")
        launch,_=self.control("launch-review")
        role_parent=self.lifecycle()["parent"]
        launcher=launch.get("parent")
        require(launch=={"purpose":handoff.PURPOSE,"run":self.run,"manifest_sha":self.pin,
                "parent":launcher,"initial_state_sha":self.manifest["initial_state_sha"],
                "production_admission":"HOLD"},"R4G_R9_LAUNCH_AUTHORITY")
        from .md08_f5n_r4g_handoff import process_ppid
        require(validate_process_identity(launcher)==launcher
                and process_identity(launcher["pid"])==launcher
                and process_identity(role_parent["pid"])==role_parent
                and process_ppid(role_parent["pid"])==launcher["pid"],
                "R4G_R12_LAUNCH_CHILD")
        self.seal=(path,raw,signature)
        self.guard()

    def _service_ipc(self):
        from .md08_f5n_r4g_coordinator import service_parent_ipc
        service_parent_ipc()

    def _accept_ready(self,listener):
        import select
        while True:
            self._service_ipc()
            left=self.guard()
            ready,_,_=select.select([listener],[],[],min(0.05,max(0.0,left)))
            if ready:
                return

    def guard(self):
        # Raw remaining only. IPC pump is owned by the parent event loop so
        # nested recv cannot re-enter drain and consume the same frame twice.
        self.v._guard_manifest(self.manifest,self.raw,self.pin,self.facts)
        for path,original in self.originals.items():
            require(control_snapshot(path,self.v)==original,"R4G_R8_CONTROL_DRIFT")
        if self.seal is not None:
            path,raw,signature=self.seal
            require(_sig(path.lstat())==signature and self.v._read(path,65536)==raw
                    and _sig(path.lstat())==signature,"R4G_R9_HANDOFF_DRIFT")
        return check._remaining(self.end,self.wall_end)

    def control(self,name):
        self.guard()
        require(name in ("runner-review","lifecycle-review","monitor-review","witness-review",
                         "launch-review","commit-observer-review"),"R4G_R9_CONTROL_NAME")
        path=self.v.ROOT/(("observer-review" if name=="commit-observer-review" else name)+"-"+self.run+".json")
        original=control_snapshot(path,self.v)
        raw,pin=original[:2]
        value=json.loads(raw)
        require(type(value) is dict and encode(value)==raw and ops.digest(raw)==pin
                and value["run"]==self.run and value["production_admission"]=="HOLD",
                "R4G_R8_CONTROL_PIN")
        require(path not in self.originals or self.originals[path]==original,"R4G_R8_CONTROL_DRIFT")
        self.originals[path]=original
        self.guard()
        return value,pin

    def runner(self):
        val,_=self.control("runner-review")
        require(set(val)=={"run","manifest_sha","review_sha","runner","production_admission"} and
                val["manifest_sha"]==self.pin and val["review_sha"]==self.review_sha,
                "R4G_R8_RUNNER_PIN")
        return validate_process_identity(val["runner"])

    def lifecycle(self):
        val,_=self.control("lifecycle-review")
        require(set(val)=={"run","manifest_sha","review_sha","parent","roles","production_admission"} and
                val["manifest_sha"]==self.pin and val["review_sha"]==self.review_sha and
                set(val["roles"])=={"monitor","witness"},"R4G_R8_LIFECYCLE_PIN")
        ids=[validate_process_identity(val["parent"]),self.runner()]
        for row in val["roles"].values():
            require(set(row)=={"process","backend"},"R4G_R8_ROLE_PIN")
            ids.extend(validate_process_identity(row[k]) for k in ("process","backend"))
        require(len({x["pid"] for x in ids})==len(ids) and len({x["boot"] for x in ids})==1,
                "R4G_R8_ROLE_ALIAS")
        return val

    def monitor(self):
        val,_=self.control("monitor-review")
        require(set(val)=={"run","manifest_sha","review_sha","monitor","backend_pid","production_admission"} and
                val["manifest_sha"]==self.pin and val["review_sha"]==self.review_sha and
                val["backend_pid"]==self.lifecycle()["roles"]["monitor"]["backend"]["pid"],
                "R4G_R8_MONITOR_PIN")
        worker=validate_process_identity(val["monitor"])
        require(worker["pid"] not in {self.runner()["pid"],self.lifecycle()["parent"]["pid"],
                    *(row[k]["pid"] for row in self.lifecycle()["roles"].values() for k in ("process","backend"))},
                "R4G_R8_MONITOR_ALIAS")
        return val

    def witness(self):
        val,pin=self.control("witness-review")
        role=self.lifecycle()["roles"]["witness"]
        require(set(val)=={"run","cluster","generation","process","backend_pid","born","production_admission"} and
                val["cluster"]==self.review["cluster"] and val["generation"]==self.review["sql_generation"] and
                val["process"]==role["process"] and val["backend_pid"]==role["backend"]["pid"] and
                completion._time(val["born"]),"R4G_R8_WITNESS_PIN")
        return val,pin

    def accept(self,listener,role,expected):
        path=socket_path(role)
        sig=socket_identity(path)
        require(type(listener) is socket.socket and listener.family==socket.AF_UNIX and
                listener.getsockname()==str(path),"R4G_R8_LISTENER")
        self._accept_ready(listener)
        channel,_=listener.accept()
        try:
            require(socket_identity(path)==sig and peer_identity(channel)==expected,"R4G_R8_PEER")
            self.guard()
            return channel
        except BaseException:
            channel.close()
            raise

    def terminal_intent(self,request):
        from . import md08_f5n_prearm as p, md08_f5n_transition as n
        raw=self.v._read(self.root/terminal.INTENT,65536)
        intent=json.loads(raw)
        common_raw=self.v._read(self.root/p.BUDGET_RECORD,65536)
        common=json.loads(common_raw)
        phase=intent["phase"]
        require(encode(intent)==raw and encode(common)==common_raw and phase in ("forward","inverse") and
                (phase=="inverse")==os.path.lexists(self.root/n.INVERSE) and
                intent["catalog_sha"]==ops.digest(self.v._read(self.observer/(phase+".root-catalog"),65536)) and
                not os.path.lexists(self.root/n.RESULT) and not os.path.lexists(self.root/d.LATE_RECORD),
                "R4G_R8_TERMINAL_SOURCE")
        def canonical(path):
            raw=self.v._read(path,65536);value=json.loads(raw)
            require(encode(value)==raw,"R4G_R8_TERMINAL_CANONICAL")
            return value
        catalog=canonical(self.observer/(phase+".root-catalog"))
        proof=canonical(self.observer/(phase+".root-proof"))
        challenge=canonical(self.root/check.CATALOG_REQUESTS[phase])
        phase_record=canonical(self.root/d.PHASE_RECORDS[phase])
        check.validate_catalog_request(challenge,phase,self.run,self.review,proof,phase_record,
            now=challenge["requested"],mono=challenge["requested_mono"])
        check.verify_catalog_receipt(catalog,challenge,self.review)
        require(challenge["expected"]==("installed" if phase=="forward" else
                "inverse" if os.path.lexists(self.root/n.ACL_INVERSE) else "baseline")
                and canonical(self.observer/(phase+".root-catalog-attempt"))=={
                  "purpose":check.CATALOG_PURPOSE,"run":self.run,"phase":phase,
                  "request_sha":ops.digest(encode(challenge)),"production_admission":"HOLD"},
                "R4G_R8_TERMINAL_CATALOG")
        terminal.validate_intent(intent,self.run,phase,common,now=time.time(),mono=time.monotonic(),
                expires=request["expires"],mono_end=request["mono_end"])
        require(request["run"]==self.run and request["cluster"]==self.review["cluster"] and
                request["generation"]==self.review["sql_generation"] and request["expires"]<=self.wall_end and
                request["mono_end"]<=self.end,"R4G_R8_TERMINAL_WINDOW")
        self.guard()
        return intent,raw


def witness_reply(scope,db,message,left):
    """Only an actual, already born independent RO session observes absence."""
    value,pin=scope.witness()
    roles=scope.lifecycle()["roles"]
    require(type(message) is dict and type(message.get("finish")) is dict,
            "R4G_R8_WITNESS_REQUEST")
    req=message["finish"]
    require(set(message)=={"finish","monitor_started","pin"} and message["pin"]==pin and
            set(req)=={"op","arg","run","cluster","generation","nonce","expires","mono_end"} and
            req["op"]=="finish" and req["arg"]==roles["monitor"]["backend"]["pid"] and
            all(req[k]==value[k] for k in ("run","cluster","generation")) and
            ops.hex64(req["nonce"]) and completion._time(message["monitor_started"]) and
            value["born"]<message["monitor_started"]<time.time(),"R4G_R8_WITNESS_REQUEST")
    def guard():
        return min(left(),scope.guard(),check._remaining(req["mono_end"],req["expires"]))
    def identity():
        require(check._admin(db,scope.review,guard)==value["backend_pid"] and
                check._query(db,check.MONITOR_SQL,guard)==(value["born"],) and
                backend_identity(value["backend_pid"],scope.manifest)==roles["witness"]["backend"],
                "R4G_R8_WITNESS_IDENTITY")
        connect._monitor_generation(db,scope.review,guard)
    identity()
    require(check._query(db,check.ABSENT_SQL,guard,(req["arg"],))==(True,),"R4G_R8_MONITOR_SESSION_REMAINS")
    identity()
    require(scope.witness()==(value,pin),"R4G_R8_WITNESS_DRIFT")
    guard()
    receipt={"request":ops.digest(encode(req)),"run":req["run"],"cluster":req["cluster"],
             "generation":req["generation"],"monitor_pid":req["arg"],"witness_pid":value["backend_pid"],
             "witness_born":value["born"],"monitor_started":message["monitor_started"],
             "observed":time.time(),"observed_mono":time.monotonic(),"witness_pin":pin,
             "witness_process":value["process"],"absent":True,"scope":"PREEXISTING_INDEPENDENT_SESSION"}
    return connect.verify_witness(receipt,req,req["arg"])


def serve_witness(manifest,review,listener,db,end,wall_end):
    """Own the independently established, preexisting RO session from entry.

    Never create a replacement session to satisfy a preexisting PID pin.
    The owning parent must still reap this process after the terminal ACK.
    """
    primary=None
    try:
        scope=Scope(manifest,review,end,wall_end)
        expected,pin=scope.witness()
        roles=scope.lifecycle()["roles"]
        require(process_identity(os.getpid())==expected["process"],"R4G_R8_WITNESS_OWNER")
        import psycopg
        require(type(db) is psycopg.Connection and db.autocommit and not db.closed,
                "R4G_R8_WITNESS_DRIVER")
        with scope.accept(listener,"witness",roles["monitor"]["process"]) as channel:
            message=d._recv(channel,scope.guard)
            require(type(message) is dict and type(message.get("finish")) is dict,
                    "R4G_R8_WITNESS_REQUEST")
            req=message["finish"]
            def left():return min(scope.guard(),check._remaining(req["mono_end"],req["expires"]))
            receipt=witness_reply(scope,db,message,left)
            db.close()
            require(db.closed is True,"R4G_R8_WITNESS_CLOSE")
            left()
            d._send(channel,receipt,left)
            left()
            # Keep the preexisting listener until the monitor finishes the
            # post-response socket identity check. Early unlink races that check.
            channel.settimeout(left())
            require(channel.recv(1)==b"","R4G_R8_WITNESS_HOLD")
            left()
    except BaseException as exc:
        primary=exc
        raise
    finally:
        try:
            if not db.closed:db.close()
            require(db.closed is True,"R4G_R8_WITNESS_CLOSE")
        except BaseException:
            raise check.CleanupHold(primary,["WITNESS_CLOSE_UNKNOWN"]) from None


def request_witness(scope,request,started):
    value,pin=scope.witness()
    path=socket_path("witness")
    sig=socket_identity(path)
    def left():return min(scope.guard(),check._remaining(request["mono_end"],request["expires"]))
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as channel:
        channel.settimeout(left());channel.connect(str(path))
        require(peer_identity(channel)==value["process"],"R4G_R8_WITNESS_PEER")
        d._send(channel,{"finish":request,"monitor_started":started,"pin":pin},left)
        receipt=connect.verify_witness(d._recv(channel,left),request,request["arg"])
        require(receipt["witness_pin"]==pin and receipt["witness_process"]==value["process"] and
                receipt["witness_pid"]==value["backend_pid"] and receipt["witness_born"]==value["born"] and
                receipt["monitor_started"]==started and socket_identity(path)==sig and
                scope.witness()==(value,pin),"R4G_R8_WITNESS_DRIFT")
        left()
        return receipt


def finish_ack(scope,channel,request,started,supervisor):
    """After owned monitor worker reaping, produce independent terminal bytes
    from the existing witness. Never infer absence from EOF or send success
    if durable publication failed."""
    intent,raw=scope.terminal_intent(request)
    def left():return min(scope.guard(),check._remaining(request["mono_end"],request["expires"]))
    witness=request_witness(scope,request,started)
    observed={"request":ops.digest(encode(request)),"monitor":supervisor,
              "closed_backend":request["arg"],"absent":True,"witness":witness,"finish_request":request}
    receipt={"purpose":terminal.PURPOSE,"run":scope.run,"phase":intent["phase"],
             "intent_sha":ops.digest(raw),"monitor":observed,"observed":time.time(),
             "observed_mono":time.monotonic(),"production_admission":"HOLD"}
    terminal.verify_receipt(receipt,intent,request["arg"],now=time.time(),mono=time.monotonic())
    witness_review,pin=scope.witness()
    terminal.verify_witness_review(witness_review,receipt,expected_pin=pin)
    require(scope.terminal_intent(request)==(intent,raw),"R4G_R8_TERMINAL_DRIFT")
    left()
    ops.once(scope.observer/"terminal.witness-review.json",encode(witness_review))
    ops.once(scope.observer/"terminal.root-receipt",encode(receipt))
    require(scope.v._read(scope.observer/"terminal.root-receipt",65536)==encode(receipt) and
            scope.v._read(scope.observer/"terminal.witness-review.json",65536)==encode(witness_review) and
            scope.terminal_intent(request)==(intent,raw),"R4G_R8_TERMINAL_DRIFT")
    left();d._send(channel,observed,left)
    require(d._recv(channel,left)=={"terminal_ack":ops.digest(encode(observed))},
            "R4G_R8_MONITOR_FINAL_ACK")
    left()
    return receipt


def supervise_monitor(manifest,review,channel,worker,result_channel,started,end,wall_end):
    """Finish an *already launched* owned monitor worker.

    The parent owns the accepted channel and worker. This API cannot create
    a new worker after its PID was independently pinned. Provisioning must
    supply the worker and a private child result socket; no fake pin writer.
    """
    from .md08_f5n_r4g_sql import Child
    from .md08_f5n_r4g_reap import owned_children
    # Own the worker and result socket before any scope, control or peer
    # validation. A corrupted/missing handoff cannot strand the worker.
    require(type(worker) is Child,"R4G_R8_MONITOR_RUNTIME")
    with owned_children({"monitor-worker":worker},wall_end,end), result_channel:
        scope=Scope(manifest,review,end,wall_end)
        lifecycle=scope.lifecycle()
        identity=process_identity(os.getpid())
        require(identity==lifecycle["roles"]["monitor"]["process"] and
                process_identity(os.getppid())==lifecycle["parent"],"R4G_R8_MONITOR_OWNER")
        control=scope.monitor()
        require(worker.pid==control["monitor"]["pid"] and
                worker.status is None and completion._time(started) and
                scope.witness()[0]["born"]<started<time.time() and
                peer_identity(channel)==scope.runner(),"R4G_R8_MONITOR_RUNTIME")
        return finish_owned_monitor(scope,channel,worker,result_channel,started,identity)


def finish_owned_monitor(scope,channel,worker,result_channel,started,identity):
    from .md08_f5n_r4g_sql import Child
    require(type(worker) is Child and worker.status is None and
            worker.pid==scope.monitor()["monitor"]["pid"],"R4G_R8_MONITOR_OWNERSHIP")
    require(type(result_channel) is socket.socket and result_channel.family==socket.AF_UNIX
            and result_channel.getsockname()=="" and result_channel.getpeername()==""
            and result_channel.fileno()!=channel.fileno(),"R4G_R8_MONITOR_RESULT_CHANNEL")
    with result_channel:
        message=d._recv(result_channel,scope.guard)
        require(type(message) is dict and set(message)=={"worker","finish"} and
                message["worker"]==scope.monitor()["monitor"],"R4G_R8_MONITOR_RESULT")
        req=message["finish"]
        require(type(req) is dict and set(req)=={"op","arg","run","cluster","generation","nonce","expires","mono_end"}
                and req["op"]=="finish" and req["arg"]==scope.monitor()["backend_pid"],
                "R4G_R8_MONITOR_CLOSE")
        def left():return min(scope.guard(),check._remaining(req["mono_end"],req["expires"]))
        require(worker.wait(left())==0,"R4G_R8_MONITOR_WORKER_EXIT")
        left()
        return finish_ack(scope,channel,req,started,identity)


def monitor_worker(manifest,review,channel,result_channel,db,end,wall_end):
    """The owned worker publishes a result only after actual driver closure.
    Its external parent must establish the independent runtime pins first.
    """
    primary=None
    try:
        scope=Scope(manifest,review,end,wall_end)
        expected=scope.monitor()
        supervisor=scope.lifecycle()["roles"]["monitor"]["process"]
        require(process_identity(os.getpid())==expected["monitor"] and
                process_identity(os.getppid())==supervisor,"R4G_R8_MONITOR_WORKER")
        import psycopg
        require(type(db) is psycopg.Connection and db.autocommit and not db.closed and
                check._driver_pid(db)==expected["backend_pid"],"R4G_R8_MONITOR_DRIVER")
        require(backend_identity(expected["backend_pid"],manifest)==
                scope.lifecycle()["roles"]["monitor"]["backend"],"R4G_R8_MONITOR_RUNTIME")
        req=completion.serve_lab_monitor(channel,manifest,review,db,end,wall_end,supervisor=supervisor)
        db.close()
        require(db.closed is True,"R4G_R8_MONITOR_CLOSE")
        d._send(result_channel,{"worker":expected["monitor"],"finish":req},scope.guard)
        scope.guard()
    except BaseException as exc:
        primary=exc
        raise
    finally:
        try:
            if not db.closed:db.close()
            require(db.closed is True,"R4G_R8_MONITOR_CLOSE")
        except BaseException:
            raise check.CleanupHold(primary,["MONITOR_CLOSE_UNKNOWN"]) from None


class LifecycleOwner:
    """Independent *parent*, not the runner or monitor supervisor.

    Snapshot actual live backend identities before phase work; after the
    terminal receipt only existing waitpid children and /proc are consulted.
    """
    def __init__(self,scope,children):
        from .md08_f5n_r4g_sql import Child
        self.scope,self.children=scope,dict(children)
        self.review=scope.lifecycle()
        require(self.review["parent"]==process_identity(os.getpid()) and
                set(children)=={"monitor","witness"},"R4G_R8_LIFECYCLE_PARENT")
        for role,child in children.items():
            row=self.review["roles"][role]
            require(type(child) is Child and child.pid==row["process"]["pid"] and child.poll() is None and
                    process_identity(child.pid)==row["process"] and
                    backend_identity(row["backend"]["pid"],scope.manifest)==row["backend"],
                    "R4G_R8_LIVE_ROLE")
        self.used=False
        self.completed=False

    @classmethod
    def run_owned(cls,manifest,review,children,lifecycle_listener,archive_listener,document,bound,end,wall_end):
        """Take exact waitpid ownership before the first scope/control read.

        This entry cannot provision or arm roles. It is the post-handoff
        path for a launch parent that already owns the actual children.
        """
        from .md08_f5n_r4g_reap import owned_children
        with owned_children(children,wall_end,end):
            scope=Scope(manifest,review,end,wall_end)
            instance=cls(scope,children)
            instance.serve(lifecycle_listener)
            from .md08_f5n_r4g_tail import serve
            return serve(instance,archive_listener,document,bound)

    def serve(self,listener):
        scope=self.scope
        require(not self.used,"R4G_R8_LIFECYCLE_REPLAY")
        self.used=True
        with scope.accept(listener,"lifecycle",scope.runner()) as channel:
            from .md08_f5n_r4g_coordinator import supervised_recv, supervised_send
            request=supervised_recv(channel,scope.guard)
            require(type(request) is dict and set(request)=={"run","review","terminal_sha","wall_end","mono_end"} and
                    request["run"]==scope.run and request["review"]==scope.review_sha and
                    ops.hex64(request["terminal_sha"]) and scope.lifecycle()==self.review and
                    completion._time(request["wall_end"]) and completion._time(request["mono_end"]) and
                    request["wall_end"]<=scope.wall_end and request["mono_end"]<=scope.end,
                    "R4G_R8_LIFECYCLE_REQUEST")
            def left():return min(scope.guard(),check._remaining(request["mono_end"],request["wall_end"]))
            raw=scope.v._read(scope.observer/"terminal.root-receipt",65536)
            require(ops.digest(raw)==request["terminal_sha"],"R4G_R8_LIFECYCLE_TERMINAL")
            from .md08_f5n_r4g_machine import SESSION_SEAL, seal_session_records
            if SESSION_SEAL.get() is not None:
                seal_session_records(scope.manifest)
            result=completion.publish_lifecycle(scope.manifest,scope.review,self.children,left)
            require(result["terminal_sha"]==request["terminal_sha"],"R4G_R8_LIFECYCLE_TERMINAL")
            # No archive request may be served on a failed or merely attempted
            # lifecycle. Confirm the monitor grandchild is also gone.
            require(not os.path.lexists("/proc/"+str(scope.monitor()["monitor"]["pid"])),
                    "R4G_R10_MONITOR_WORKER_RESIDUE")
            left();supervised_send(channel,{"receipt":ops.digest(encode(result))},left);left()
            self.completed=True
            return result

    def serve_full(self, lifecycle_listener, archive_listener, document, bound):
        """Same independently owned parent stays alive through final sealing."""
        from .md08_f5n_r4g_reap import owned_children
        with owned_children(self.children,self.scope.wall_end,self.scope.end):
            self.serve(lifecycle_listener)
            from .md08_f5n_r4g_tail import serve
            return serve(self,archive_listener,document,bound)


def finish_lifecycle(manifest,review,end,wall_end):
    """Runner asks independent parent to reap; never claims its own closure."""
    scope=Scope(manifest,review,end,wall_end)
    raw=scope.v._read(scope.observer/"terminal.root-receipt",65536)
    req={"run":scope.run,"review":scope.review_sha,"terminal_sha":ops.digest(raw),"wall_end":wall_end,"mono_end":end}
    path=socket_path("lifecycle");sig=socket_identity(path)
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as channel:
        channel.settimeout(scope.guard());channel.connect(str(path))
        require(peer_identity(channel)==scope.lifecycle()["parent"],"R4G_R8_LIFECYCLE_PEER")
        d._send(channel,req,scope.guard)
        ack=d._recv(channel,scope.guard)
        result=scope.v._read(scope.observer/completion.LIFECYCLE,65536)
        require(ack=={"receipt":ops.digest(result)} and socket_identity(path)==sig and
                json.loads(result)["terminal_sha"]==req["terminal_sha"],"R4G_R8_LIFECYCLE_ACK")
        scope.guard()
        return result
