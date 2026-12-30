"""Isolated-only independent COMMIT evidence transport.

No service installation, namespace creation, credentials, production anchor
or SQL mutation. The separately staged observer owns the original record.
The runner cannot copy a self-observed XID into the independent source tree.
"""
import json
import math
import os
import socket
import stat
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_checker as check
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from .md08_f5n_authority import process_identity, validate_process_identity

NAME="pg-commit-observation.json"
REVIEW_NAME="pg-commit-observer-review.json"


def _review(manifest):
    from . import md08_f5n_r4g_validation as v
    from .md08_f5d_site import _root_pin
    from .md08_f5n_independent import root_parents
    run=manifest["run"]
    require(ops.hex64(run),"R4G_COMMIT_RUN")
    base=v.ROOT
    root_parents(base)
    path=base/("observer-review-"+run+".json")
    raw=v._read(path,65536)
    pin=_root_pin(path.with_suffix(".sha256"))
    value=json.loads(raw)
    require(encode(value)==raw and ops.digest(raw)==pin
            and set(value)=={"run","cluster","manifest_sha","runner","observer",
                             "backend_pid","production_admission"}
            and all(value[k]==manifest[k] for k in ("run","cluster"))
            and value["manifest_sha"]==ops.digest(encode(manifest))
            and type(value["backend_pid"]) is int and value["backend_pid"]>0
            and value["production_admission"]=="HOLD","R4G_COMMIT_OBSERVER_PIN")
    runner=validate_process_identity(value["runner"])
    observer=validate_process_identity(value["observer"])
    require(runner["pid"]!=observer["pid"] and runner["boot"]==observer["boot"],
            "R4G_COMMIT_OBSERVER_ALIAS")
    return value,pin


def _scope(manifest):
    from . import md08_f5n_r4g_validation as v
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED,
            "R4G_COMMIT_OBSERVER_OFF")
    raw=v._read(v.MANIFEST,65536)
    v._guard_manifest(manifest,raw,_root_pin(v.ANCHOR),None)
    return v.ROOT/("observer-"+manifest["run"])


def _request(value,manifest,review,pin):
    require(type(value) is dict and set(value)=={"run","manifest","review","intent","generation",
            "expires","mono_end"} and value["run"]==manifest["run"]
            and value["manifest"]==review["manifest_sha"] and value["review"]==pin
            and type(value["intent"]) is dict
            and value["intent"]["review_sha"]==manifest["run"]
            and value["intent"]["sql_generation"]==value["generation"]
            and ops.hex64(value["generation"]),"R4G_COMMIT_OBSERVER_REQUEST")
    import math
    require(all(type(value[k]) in (int,float) and math.isfinite(value[k]) for k in ("expires","mono_end"))
            and 0<value["expires"]-time.time()<=2 and 0<value["mono_end"]-time.monotonic()<=2,
            "R4G_COMMIT_OBSERVER_WINDOW")


class CommitObserver:
    """Fixed Unix peer with independent root process and original record pin."""
    def __init__(self,manifest):
        self.manifest=manifest
        self.used=False

    def capture(self,intent,generation,guard):
        from .md08_f5n_ready import peer
        from .md08_f5n_r4g_validation import _read
        root=_scope(self.manifest)
        reviewed,pin=_review(self.manifest)
        require(not self.used and process_identity(os.getpid())==reviewed["runner"],
                "R4G_COMMIT_OBSERVER_RUNNER")
        from . import md08_f5n_r4g_fault as fault
        if fault.enabled(self.manifest):
            return self._capture_monitor_original(root,reviewed,pin,intent,generation,guard)
        # Legacy primitive path; full validation always uses the preexisting
        # monitor original, never opens this second observer connection.
        # Burn the attempt before connecting. Failure cannot be retried.
        self.used=True
        from .md08_f5n_r4g_supervisor import socket_path,socket_identity
        path=socket_path("commit")
        socket_sig=socket_identity(path)
        info=path.lstat()
        require(path.resolve(strict=True)==path and info.st_uid==0 and
                info.st_mode==stat.S_IFSOCK|0o600,"R4G_COMMIT_OBSERVER_SOCKET")
        outer=guard()
        require(type(outer) in (float,int) and 0<outer,"R4G_COMMIT_OBSERVER_WINDOW")
        left=min(outer,2.)
        req={"run":self.manifest["run"],"manifest":reviewed["manifest_sha"],"review":pin,
             "intent":intent,"generation":generation,"expires":time.time()+left,
             "mono_end":time.monotonic()+left}
        def remaining():return min(guard(),check._remaining(req["mono_end"],req["expires"]))
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(remaining());sock.connect(str(path))
            require(process_identity(peer(sock,0))==reviewed["observer"],"R4G_COMMIT_OBSERVER_PEER")
            d._send(sock,req,remaining)
            response=d._recv(sock,remaining)
            raw=_read(root/NAME,65536)
            require(_read(root/REVIEW_NAME,65536)==encode(reviewed),"R4G_COMMIT_OBSERVER_DRIFT")
            value=json.loads(raw)
            require(encode(value)==raw and response=={"request":ops.digest(encode(req)),
                    "observation":ops.digest(raw)} and value["monitor_pid"]==reviewed["backend_pid"]
                    and value["intent_sha"]==ops.digest(encode(intent))
                    and value["generation"]==generation and value["status"]=="committed"
                    and process_identity(peer(sock,0))==reviewed["observer"]
                    and _review(self.manifest)==(reviewed,pin)
                    and socket_identity(path)==socket_sig,"R4G_COMMIT_OBSERVER_DRIFT")
            remaining()
            from .md08_f5n_prearm import _sig
            self.original=(raw,ops.digest(raw),_sig((root/NAME).lstat()))
            return value

    def _capture_monitor_original(self,root,reviewed,pin,intent,generation,guard):
        from .md08_f5n_r4g_validation import _read
        from .md08_f5n_ownership import read_record
        from . import md08_f5n_transition as n
        self.used=True
        guard()
        original=original_intent(self.manifest,intent)
        r=read_record(root,REVIEW_NAME);o=read_record(root,NAME)
        a=read_record(root,"sql-forward.root-absence.json")
        value=json.loads(o[0]);absence=json.loads(a[0])
        require(type(value) is dict and set(value)=={"scope","cluster","generation","monitor_pid",
                "xid","intent_sha","status","wall","mono","production_admission"} and
                type(absence) is dict and absence["scope"]=="ISOLATED_R7_MONITOR_SQL_ABSENCE" and
                absence["run"]==self.manifest["run"] and absence["phase"]=="forward" and
                absence["cluster"]==self.manifest["cluster"] and absence["generation"]==generation and
                absence["production_admission"]=="HOLD" and
                all(type(value[k]) in (float,int) and math.isfinite(value[k]) for k in ("wall","mono")) and
                all(type(absence[k]) in (float,int) and math.isfinite(absence[k]) for k in ("observed","observed_mono")) and
                absence["observed"]<=value["wall"]<=time.time() and
                absence["observed_mono"]<=value["mono"]<=time.monotonic() and
                r[0]==encode(reviewed) and encode(value)==o[0] and
                encode(absence)==a[0] and value["scope"]=="INDEPENDENT_PG_XACT_STATUS" and
                value["monitor_pid"]==reviewed["backend_pid"]==absence["monitor_pid"] and
                value["cluster"]==self.manifest["cluster"] and value["generation"]==generation and
                value["xid"]==n.xid8(intent["xid"]) and value["intent_sha"]==ops.digest(original[0]) and
                value["status"]=="committed" and value["production_admission"]=="HOLD" and
                process_identity(reviewed["observer"]["pid"])==reviewed["observer"],
                "R4G_R10_COMMIT_MONITOR_ORIGINAL")
        require(_review(self.manifest)==(reviewed,pin) and original_intent(self.manifest,intent)==original and
                read_record(root,REVIEW_NAME)==r and read_record(root,NAME)==o and
                read_record(root,"sql-forward.root-absence.json")==a,"R4G_R10_COMMIT_MONITOR_DRIFT")
        from .md08_f5n_prearm import _sig
        self.original=(o[0],ops.digest(o[0]),_sig((root/NAME).lstat()))
        require(_read(root/NAME,65536)==o[0],"R4G_R10_COMMIT_MONITOR_DRIFT")
        self.monitor_originals=(reviewed,pin,intent,original,r,a)
        guard();return value

    def matches(self,value):
        from .md08_f5n_r4g_validation import _read
        root=_scope(self.manifest)
        from .md08_f5n_prearm import _sig
        if hasattr(self,"monitor_originals"):
            from .md08_f5n_ownership import read_record
            reviewed,pin,intent,original,r,a=self.monitor_originals
            if not (_review(self.manifest)==(reviewed,pin) and
                    original_intent(self.manifest,intent)==original and
                    read_record(root,REVIEW_NAME)==r and
                    read_record(root,"sql-forward.root-absence.json")==a):
                return False
        first=_sig((root/NAME).lstat())
        raw=_read(root/NAME,65536)
        return (getattr(self,"original",None)==(raw,ops.digest(raw),first)
                and first==_sig((root/NAME).lstat()) and raw==encode(value))


def original_intent(manifest,intent):
    """Bind to the durable runner record, not just an IPC-provided XID."""
    from . import md08_f5n_r4g_validation as v, md08_f5n_transition as n
    from .md08_f5n_ownership import read_record
    path=v.ROOT/("run-"+manifest["run"])
    raw,ident=read_record(path,n.ACL_INTENT)
    require(intent.get("review_sha")==manifest["run"] and intent.get("phase")=="acl-install"
            and raw==encode(intent),"R4G_COMMIT_ORIGINAL_INTENT")
    return raw,ident


def _serve_commit(channel,manifest,db,end,wall_end):
    """Single request from the pinned runner; db is an already owned RO
    independent PG session. Caller supervises this process under both ends.
    """
    from .md08_f5n_ready import peer
    from .md08_f5n_r4g_lab import observe_commit
    from .md08_f5n_r4g_validation import _read
    root=_scope(manifest)
    reviewed,pin=_review(manifest)
    import psycopg
    require(type(db) is psycopg.Connection and db.autocommit,
            "R4G_COMMIT_OBSERVER_DRIVER")
    require(process_identity(os.getpid())==reviewed["observer"] and
            process_identity(peer(channel,0))==reviewed["runner"],"R4G_COMMIT_OBSERVER_PEER")
    ops.private(root.lstat(),True)
    require(root.resolve(strict=True)==root and not os.path.lexists(root/NAME),
            "R4G_COMMIT_OBSERVER_REPLAY")
    def left():return check._remaining(end,wall_end)
    req=d._recv(channel,left)
    _request(req,manifest,reviewed,pin)
    end=min(end,req["mono_end"]);wall_end=min(wall_end,req["expires"])
    require(check._query(db,"SHOW transaction_read_only",left)==("on",),
            "R4G_COMMIT_OBSERVER_READONLY")
    original=original_intent(manifest,req["intent"])
    value=observe_commit(db,manifest,req["intent"],expected_generation=req["generation"],guard=left)
    require(value["monitor_pid"]==reviewed["backend_pid"] and
            _review(manifest)==(reviewed,pin),"R4G_COMMIT_OBSERVER_DRIFT")
    left()
    ops.once(root/REVIEW_NAME,encode(reviewed))
    ops.once(root/NAME,encode(value))
    require(_read(root/REVIEW_NAME,65536)==encode(reviewed),"R4G_COMMIT_OBSERVER_DRIFT")
    raw=_read(root/NAME,65536)
    require(raw==encode(value) and process_identity(peer(channel,0))==reviewed["runner"]
            and original_intent(manifest,req["intent"])==original,
            "R4G_COMMIT_OBSERVER_DRIFT")
    d._send(channel,{"request":ops.digest(encode(req)),"observation":ops.digest(raw)},left)
    left()


def serve_commit(channel,manifest,db,end,wall_end):
    """Own the RO driver from entry, including failed manifest or IPC checks."""
    primary=None
    try:
        return _serve_commit(channel,manifest,db,end,wall_end)
    except BaseException as exc:
        primary=exc
        raise
    finally:
        try:db.close()
        except BaseException:
            raise check.CleanupHold(primary,["COMMIT_OBSERVER_CLOSE_UNKNOWN"]) from None


def publish_monitor_commit(manifest,review,db,absence,event,guard):
    """Use the very same preexisting read-only Monitor that observed the
    original ACL backend absence, not a new connection with a different PID.
    """
    from . import md08_f5n_r4g_supervisor as sup, md08_f5n_r4g_validation as v
    from . import md08_f5n_transition as n, md08_f5n_r4g_lab as lab
    from .md08_f5n_ownership import read_record
    root=_scope(manifest)
    require(manifest["scenario"]=="commit_uncertain_inverse_verified" and
            event["status"]=="committed" and event["monitor_pid"]==absence["monitor_pid"],
            "R4G_R10_COMMIT_MONITOR_SCOPE")
    reviewed,pin=_review(manifest)
    # Bind root controls and durable originals before and after the actual query.
    guard()
    control=sup.control_snapshot(v.ROOT/("monitor-review-"+manifest["run"]+".json"),v)
    monitor=json.loads(control[0])
    require(ops.digest(control[0])==control[1] and monitor["monitor"]==reviewed["observer"]==
            process_identity(os.getpid()) and monitor["backend_pid"]==reviewed["backend_pid"]==
            check._driver_pid(db)==absence["monitor_pid"],"R4G_R10_COMMIT_MONITOR_ID")
    iraw,info=read_record(v.ROOT/("run-"+manifest["run"]),n.ACL_INTENT)
    intent=json.loads(iraw)
    require(encode(intent)==iraw and event["originals"]["intent"]==ops.digest(iraw) and
            event["xid"]==intent["xid"] and event["absence_sha"]==ops.digest(encode(absence)),
            "R4G_R10_COMMIT_MONITOR_INTENT")
    original=read_record(root,"sql-forward.root-absence.json")
    require(original[0]==encode(absence),"R4G_R10_COMMIT_MONITOR_ABSENCE")
    value=lab.observe_commit(db,manifest,intent,expected_generation=review["sql_generation"],guard=guard)
    require(value["monitor_pid"]==reviewed["backend_pid"] and
            _review(manifest)==(reviewed,pin) and
            sup.control_snapshot(v.ROOT/("monitor-review-"+manifest["run"]+".json"),v)==control and
            original_intent(manifest,intent)==(iraw,info) and
            read_record(root,"sql-forward.root-absence.json")==original,
            "R4G_R10_COMMIT_MONITOR_DRIFT")
    guard()
    ops.once(root/REVIEW_NAME,encode(reviewed))
    ops.once(root/NAME,encode(value))
    require(v._read(root/REVIEW_NAME,65536)==encode(reviewed) and
            v._read(root/NAME,65536)==encode(value),"R4G_R10_COMMIT_MONITOR_READBACK")
    guard()
    return value
