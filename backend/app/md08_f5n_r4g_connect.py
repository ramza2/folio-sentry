"""Reviewed concrete existing-service connector and bounded monitor protocol.

No credential issuance, service name resolution, arbitrary SQL or route
changes. Missing separately staged root monitor/credential material is HOLD.
"""
from contextlib import contextmanager
import os
import socket
import stat
import time
from pathlib import Path
from types import SimpleNamespace

from . import md08_f5n_deadline as d, md08_f5n_prearm as p
from . import md08_f5n_r4g_checker as check, md08_f5n_transition as n
from .md08_f5d_transition import require
from .md08_f5d_evidence import encode
from . import md08_f5d_ops as ops

MONITOR_SOCKET = Path("/run/folio-sentry-f5n-r4g-monitor/observer.sock")
MONITOR_QUERIES = {"identity":check.ADMIN_SQL,"born":check.MONITOR_SQL,"absent":check.ABSENT_SQL}


def _private_passfile():
    path=p.RUNTIME/"checker"/"existing-service.pgpass"
    info=path.lstat()
    require(path.resolve(strict=True)==path and stat.S_ISREG(info.st_mode)
            and info.st_uid==0 and stat.S_IMODE(info.st_mode)==0o600 and info.st_nlink==1,
            "R4G_CONNECT_EXISTING_PASSFILE")
    return str(path)


class Connections:
    """Only the reviewed root runtime may construct the actual driver adapter."""
    def __init__(self, review, document):
        self.review,self.document=review,document
        self.guard()

    def guard(self):
        n._runtime_off()
        require(d.LIVE_ENABLED and os.geteuid()==0 and not any(k.startswith("PG") for k in os.environ),
                "R4G_CONNECT_OFF")
        n.validate_review(self.review,time.time())
        require(n.site._root_pin(n.ANCHOR)==ops.digest(encode(self.review)),
                "R4G_CONNECT_REVIEW")
        p.verify_runtime(self.document)

    @contextmanager
    def _open(self, end, *, local):
        self.guard()
        left=end-time.monotonic()
        require(2<=left<=d.FORWARD_SECONDS,"R4G_CONNECT_WINDOW")
        from . import md08_f5f_prepare as prep
        import psycopg
        options="-c default_transaction_read_only=on -c statement_timeout=500 -c lock_timeout=500 -c transaction_timeout=2000"
        if local:
            # Root checker is not UID1000; do not call the UID1000-only helper.
            node=prep.SOCKET/".s.PGSQL.5432"
            adm=prep.ADMIN.lstat()
            sock=node.lstat()
            require(prep.ADMIN.resolve(strict=True)==prep.ADMIN and stat.S_ISDIR(adm.st_mode)
                    and adm.st_uid==1000 and stat.S_IMODE(adm.st_mode)==0o700
                    and node.resolve(strict=True)==node and stat.S_ISSOCK(sock.st_mode)
                    and sock.st_uid==70,"R4G_CONNECT_LOCAL_SOCKET")
            target={"host":str(prep.SOCKET),"passfile":"/dev/null"}
        else:
            target={"hostaddr":self.review["db_ip"],"passfile":_private_passfile(),"sslmode":"disable"}
        with psycopg.connect(**target,port=5432,user="folio",dbname="folio",autocommit=True,
                             connect_timeout=min(3,int(left)),options=options) as conn:
            require(end>time.monotonic() and conn.info.server_version//10000==17,
                    "R4G_CONNECT_PG17")
            yield conn

    def admin(self,end):
        return self._open(end,local=True)

    def service(self,role,end):
        require(role in (*check.ROLES,"relay","comparison"),"R4G_CONNECT_ROLE")
        # Existing service roles only. The server-side peer observer must
        # independently establish the exact reviewed source, not assume it.
        spec=self.review["clients"].get(role)
        return self._open(end,local=spec is not None and spec["address"] is None)

    def observer(self,end):
        self.guard()
        return BoundedMonitorClient.connect(self.review,end)


class _Row:
    def __init__(self,row):self.row=tuple(row)
    def fetchone(self):return self.row


class MonitorClient:
    """Bounded socket proxy. Never inherit/share a live psycopg connection."""
    autocommit=True
    @classmethod
    def connect(cls,review,end):
        path=MONITOR_SOCKET
        info=path.lstat()
        parent=path.parent.lstat()
        require(path.resolve(strict=True)==path and parent.st_uid==0
                and stat.S_ISDIR(parent.st_mode) and stat.S_IMODE(parent.st_mode)==0o700
                and stat.S_ISSOCK(info.st_mode) and info.st_uid==0
                and stat.S_IMODE(info.st_mode)==0o600,"R4G_MONITOR_SOCKET")
        sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        try:
            sock.settimeout(max(.001,min(.5,end-time.monotonic())))
            sock.connect(str(path))
            from .md08_f5n_ready import peer
            require(peer(sock,0)!=os.getpid() and p._sig(info)==p._sig(path.lstat()),"R4G_MONITOR_PEER")
            obj=cls(sock,end,review["cluster"])
            row=obj.execute(check.ADMIN_SQL).fetchone()
            require(len(row)==7 and row[0]==review["cluster"],"R4G_MONITOR_CLUSTER")
            obj.info=SimpleNamespace(backend_pid=row[1])
            return obj
        except BaseException:
            sock.close()
            raise

    def __init__(self,sock,end,cluster):
        self.sock,self.end,self.cluster=sock,end,cluster
        self.wall_end=time.time()+end-time.monotonic()
        self.limit=self.end

    def tighten(self,end,wall_end):
        self.limit=min(self.end,end)
        self.wall_limit=min(self.wall_end,wall_end)

    def execute(self,sql,args=None):
        matching=[k for k,v in MONITOR_QUERIES.items() if v==sql]
        require(len(matching)==1,"R4G_MONITOR_QUERY")
        op=matching[0]
        require((op=="absent" and type(args) is tuple and len(args)==1 and type(args[0]) is int and args[0]>0)
                or (op!="absent" and args is None),"R4G_MONITOR_ARGS")
        end=min(self.limit,time.monotonic()+.5)
        wall=min(getattr(self,"wall_limit",self.wall_end),time.time()+.5)
        def left():return check._remaining(end,wall)
        d._send(self.sock,{"op":op,"pid":args[0] if args else None,"cluster":self.cluster},left)
        val=d._recv(self.sock,left)
        require(type(val) is dict and set(val)=={"row"} and type(val["row"]) is list,"R4G_MONITOR_RESPONSE")
        return _Row(val["row"])

    def close(self):self.sock.close()


GENERATION_SQL = """SELECT system_identifier::text,
extract(epoch FROM pg_postmaster_start_time())::text FROM pg_control_system()"""
STATUS_SQL = "SELECT pg_xact_status(%s::xid8)"


class BoundedMonitorClient(MonitorClient):
    """R3 strict protocol: one frame nonce, absolute dual clocks, pinned peer.
    A timed-out or malformed response invalidates the entire stream.
    The legacy in-memory query adapter is not accepted by the root coordinator.
    """
    @classmethod
    def connect(cls,review,end):
        from .md08_f5n_ready import peer
        from .md08_f5n_authority import process_identity
        path=MONITOR_SOCKET
        info=path.lstat()
        parent=path.parent.lstat()
        require(path.resolve(strict=True)==path and parent.st_uid==0
                and stat.S_ISDIR(parent.st_mode) and stat.S_IMODE(parent.st_mode)==0o700
                and stat.S_ISSOCK(info.st_mode) and info.st_uid==0
                and stat.S_IMODE(info.st_mode)==0o600,"R4G_MONITOR_SOCKET")
        sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        try:
            left=check._remaining(end,time.time()+end-time.monotonic())
            sock.settimeout(min(.5,left))
            sock.connect(str(path))
            pid=peer(sock,0)
            require(pid!=os.getpid() and p._sig(info)==p._sig(path.lstat()),"R4G_MONITOR_PEER")
            obj=cls(sock,end,review["cluster"])
            obj.peer_identity=process_identity(pid)
            obj.run=ops.digest(encode(review))
            obj.generation=review["sql_generation"]
            obj.invalid=False
            row=obj.execute(check.ADMIN_SQL).fetchone()
            require(len(row)==7 and row[0]==review["cluster"] and row[2:]==
                    (True,"folio","folio",True,17),"R4G_MONITOR_CLUSTER")
            obj.info=SimpleNamespace(backend_pid=row[1])
            return obj
        except BaseException:
            sock.close()
            raise

    def execute(self,sql,args=None):
        import secrets
        from .md08_f5n_authority import process_identity
        queries={**MONITOR_QUERIES,"status":STATUS_SQL}
        matching=[k for k,v in queries.items() if v==sql]
        require(not self.invalid and len(matching)==1,"R4G_MONITOR_QUERY")
        op=matching[0]
        arg=None
        if op=="absent":
            require(type(args) is tuple and len(args)==1 and type(args[0]) is int
                    and args[0]>0,"R4G_MONITOR_ARGS")
            arg=args[0]
        elif op=="status":
            require(type(args) is tuple and len(args)==1,"R4G_MONITOR_ARGS")
            arg=n.xid8(args[0])
        else:require(args is None,"R4G_MONITOR_ARGS")
        end=min(self.limit,time.monotonic()+.5)
        wall=min(getattr(self,"wall_limit",self.wall_end),time.time()+.5)
        def left():return check._remaining(end,wall)
        request={"op":op,"arg":arg,"run":self.run,"cluster":self.cluster,
                 "generation":self.generation,"nonce":secrets.token_hex(32),
                 "expires":wall,"mono_end":end}
        try:
            left()
            require(process_identity(self.peer_identity["pid"])==self.peer_identity,
                    "R4G_MONITOR_PEER_DRIFT")
            d._send(self.sock,request,left)
            val=d._recv(self.sock,left)
            require(type(val) is dict and set(val)=={"request","row","monitor","worker"}
                    and val["request"]==ops.digest(encode(request))
                    and val["monitor"]==self.peer_identity and type(val["row"]) is list
                    and type(val["worker"]) is dict and process_identity(val["worker"]["pid"])==val["worker"]
                    and getattr(self,"worker_identity",val["worker"])==val["worker"],
                    "R4G_MONITOR_RESPONSE")
            require(process_identity(self.peer_identity["pid"])==self.peer_identity,
                    "R4G_MONITOR_PEER_DRIFT")
            self.worker_identity=val["worker"]
            left()
            return _Row(val["row"])
        except BaseException:
            self.invalid=True
            self.close()
            raise

    def finish(self):
        """Require independently observed server-PID absence after worker reap.
        No retry or success inferred from closing a Unix socket.
        """
        import secrets
        from .md08_f5n_authority import process_identity
        require(not self.invalid,"R4G_MONITOR_INVALID")
        end=min(self.end,time.monotonic()+3)
        wall=min(self.wall_end,time.time()+3)
        def left():return check._remaining(end,wall)
        request={"op":"finish","arg":self.info.backend_pid,"run":self.run,
                 "cluster":self.cluster,"generation":self.generation,
                 "nonce":secrets.token_hex(32),"expires":wall,"mono_end":end}
        try:
            d._send(self.sock,request,left)
            response=d._recv(self.sock,left)
            require(response=={"request":ops.digest(encode(request)),"monitor":self.peer_identity,
                    "closed_backend":self.info.backend_pid,"absent":True}
                    and process_identity(self.peer_identity["pid"])==self.peer_identity,
                    "R4G_MONITOR_FINAL_RECEIPT")
            left()
            return response
        finally:
            self.invalid=True
            self.close()


def _monitor_generation(monitor,review,guard):
    from .md08_f5d_evidence import fingerprint
    row=check._query(monitor,GENERATION_SQL,guard)
    require(len(row)==2 and row[0]==review["cluster"] and
            fingerprint(row)==review["sql_generation"],"R4G_MONITOR_GENERATION")


def serve_monitor(channel, review, monitor, end, *, wall_end=None, supervisor=None):
    """Serve fixed RO queries only in a separately supervised process.

    The socket is never reused after a faulty frame. The end of *each*
    request governs the SQL and reply; the caller owns process reaping.
    """
    import math
    from .md08_f5n_ready import peer
    from .md08_f5n_authority import process_identity
    from .md08_f5d_transition import Hold
    n._runtime_off()
    require(d.LIVE_ENABLED and os.geteuid()==0,"R4G_MONITOR_OFF")
    client=process_identity(peer(channel,0))
    identity=process_identity(os.getpid())
    if supervisor is not None:
        require(os.getppid()==supervisor["pid"] and process_identity(os.getppid())==supervisor,
                "R4G_MONITOR_SUPERVISOR")
    peer_identity=supervisor or identity
    wall=min(time.time()+end-time.monotonic(),wall_end if wall_end is not None else float("inf"))
    def left():return check._remaining(end,wall)
    run=ops.digest(encode(review))
    pid=check._admin(monitor,review,left)
    _monitor_generation(monitor,review,left)
    seen=set()
    try:
        while True:
            try:req=d._recv(channel,left)
            except (EOFError,ConnectionResetError):return
            except Hold as exc:
                if str(exc)=="DB_R2_SESSION_EOF":return
                raise
            require(type(req) is dict and set(req)=={"op","arg","run","cluster","generation",
                    "nonce","expires","mono_end"} and req["cluster"]==review["cluster"]
                    and req["run"]==run and req["generation"]==review["sql_generation"]
                    and ops.hex64(req["nonce"]) and req["nonce"] not in seen and len(seen)<256
                    and req["op"] in (*MONITOR_QUERIES,"status","finish"),"R4G_MONITOR_SCOPE")
            now,mono=time.time(),time.monotonic()
            require(all(type(req[k]) in (int,float) and math.isfinite(req[k]) for k in ("expires","mono_end"))
                    and now<req["expires"]<=now+(3 if req["op"]=="finish" else .5)
                    and mono<req["mono_end"]<=mono+(3 if req["op"]=="finish" else .5),
                    "R4G_MONITOR_REQUEST_DEADLINE")
            seen.add(req["nonce"])
            cap,cap_mono=min(wall,req["expires"]),min(end,req["mono_end"])
            def remaining():return check._remaining(cap_mono,cap)
            require(process_identity(client["pid"])==client,"R4G_MONITOR_PEER_DRIFT")
            op,arg=req["op"],req["arg"]
            if op=="finish":
                require(arg==pid and check._admin(monitor,review,remaining)==pid,
                        "R4G_MONITOR_FINAL_PID")
                _monitor_generation(monitor,review,remaining)
                return req
            if op=="absent":
                require(type(arg) is int and arg>0 and arg!=pid,"R4G_MONITOR_ARGS")
            elif op=="status":n.xid8(arg)
            else:require(arg is None,"R4G_MONITOR_ARGS")
            _monitor_generation(monitor,review,remaining)
            row=check._query(monitor,STATUS_SQL if op=="status" else MONITOR_QUERIES[op],
                             remaining,(arg,) if arg is not None else None)
            require(check._admin(monitor,review,remaining)==pid,"R4G_MONITOR_DRIFT")
            _monitor_generation(monitor,review,remaining)
            d._send(channel,{"request":ops.digest(encode(req)),"row":list(row),
                             "monitor":peer_identity,"worker":identity},remaining)
    finally:
        channel.close()


def supervise_monitor(review, channel, end, wall_end):
    """Bound the entire monitor lifetime including actual connection close.
    No driver FD is created in or shared with the supervisor.
    The endpoint must be independently staged; no service install or startup.
    """
    from .md08_f5n_independent import _bounded_work
    require(d.LIVE_ENABLED and os.geteuid()==0,"R4G_MONITOR_OFF")
    from .md08_f5n_authority import process_identity
    supervisor=process_identity(os.getpid())
    # Concrete local review and socket validation occur inside this worker.
    # No parent-side disk/driver calls are necessary after dispatch.
    def work():
        from .md08_f5n_independent import _review
        observed,doc,_=_review(ops.digest(encode(review)))
        require(observed==review,"R4G_CONNECT_REVIEW")
        adapter=Connections(review,doc)
        with adapter.admin(min(end,time.monotonic()+d.FORWARD_SECONDS)) as db:
            request=serve_monitor(channel,review,db,end-.2,wall_end=wall_end-.2,supervisor=supervisor)
        require(type(request) is dict and request["op"]=="finish","R4G_MONITOR_CLOSE_UNCERTAIN")
        check._remaining(end-.2,wall_end-.2)
        return request
    try:
        request=_bounded_work(work,wall_end-.2,end-.2,keep_fds=(channel.fileno(),),
                              hard_end=(wall_end,end),return_value=True)
        cap,cap_mono=min(request["expires"],wall_end),min(request["mono_end"],end)
        def remaining():return check._remaining(cap_mono,cap)
        def verify():
            from .md08_f5n_independent import _review
            observed,doc,_=_review(request["run"])
            require(observed==review,"R4G_CONNECT_REVIEW")
            with Connections(review,doc).admin(cap_mono-.2) as db:
                pid=check._admin(db,review,remaining)
                require(pid!=request["arg"],"R4G_MONITOR_FINAL_PID")
                _monitor_generation(db,review,remaining)
                require(check._query(db,check.ABSENT_SQL,remaining,(request["arg"],))==(True,),
                        "R4G_MONITOR_FINAL_SESSION_REMAINS")
            remaining()
            return ops.digest(encode(request))
        receipt=_bounded_work(verify,cap-.3,cap_mono-.3,hard_end=(cap-.1,cap_mono-.1))
        require(receipt==ops.digest(encode(request)),"R4G_MONITOR_FINAL_RECEIPT")
        d._send(channel,{"request":receipt,"monitor":supervisor,
                         "closed_backend":request["arg"],"absent":True},remaining)
        return receipt
    finally:channel.close()
