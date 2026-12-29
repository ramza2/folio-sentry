"""Isolated-only independent COMMIT evidence transport.

No service installation, namespace creation, credentials, production anchor
or SQL mutation. The separately staged observer owns the original record.
The runner cannot copy a self-observed XID into the independent source tree.
"""
import json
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

    def matches(self,value):
        from .md08_f5n_r4g_validation import _read
        root=_scope(self.manifest)
        from .md08_f5n_prearm import _sig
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
