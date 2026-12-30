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

CONTEXT_ROOT = Path("/run/folio-sentry-f5n-r4g-contexts")
WITNESS_SOCKET = Path("/run/folio-sentry-f5n-r4g-witness/observer.sock")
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
        require(d.LIVE_ENABLED and os.geteuid()==0,"R4G_CONNECT_OFF")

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

    @contextmanager
    def service(self,role,end):
        require(role in (*check.ROLES,"relay","comparison"),"R4G_CONNECT_ROLE")
        spec=self.review["clients"].get(role)
        address=(self.review["source"] if role=="relay" else
                 check._comparison(self.review) if role=="comparison" else spec["address"])
        if address is None:
            with self._open(end,local=True) as conn:
                yield conn
            return
        # No host-default source substitution. Establish the TCP socket in
        # the fixed root-reviewed preexisting namespace, then restore the
        # worker namespace before exposing the connection to the checker.
        from contextlib import ExitStack
        with ExitStack() as stack:
            with source_context(self.review,role,address,end):
                conn=stack.enter_context(self._open(end,local=False))
                require(conn.execute("SELECT host(inet_client_addr())").fetchone()==(address,),
                        "R4G_CONNECT_SOURCE_MISMATCH")
                require(end>time.monotonic(),"R4G_CONNECT_WINDOW")
            yield conn

    def observer(self,end):
        from .md08_f5n_independent import _bounded_work
        wall=time.time()+end-time.monotonic()
        def verify():
            self.guard()
            return ops.digest(encode(self.review))
        _bounded_work(verify,min(wall-.2,time.time()+1),min(end-.2,time.monotonic()+1),
                      hard_end=(wall,end))
        return BoundedMonitorClient.connect(self.review,end)


@contextmanager
def source_context(review,role,address,end):
    """Enter an independently pinned preexisting network namespace only.

    No namespace or route creation. Never look up a path provided by the
    caller. The server-observed address is checked independently afterwards.
    """
    from .md08_f5n_independent import root_parents
    from .md08_f5d_site import _root_pin
    require(d.LIVE_ENABLED and os.geteuid()==0 and hasattr(os,"setns"),"R4G_SOURCE_CONTEXT_OFF")
    root_parents(CONTEXT_ROOT)
    pin=_root_pin(CONTEXT_ROOT/"review.sha256")
    value,_=n._root_record_snapshot(CONTEXT_ROOT/"review.json")
    require(ops.digest(encode(value))==pin and value["run"]==ops.digest(encode(review))
            and value["production_admission"]=="HOLD","R4G_SOURCE_CONTEXT_PIN")
    contexts=value["contexts"]
    expected={k:s["address"] for k,s in review["clients"].items() if s["address"] is not None}
    expected.update(relay=review["source"],comparison=check._comparison(review))
    require(set(contexts)==set(expected) and role in contexts and address==expected[role],
            "R4G_SOURCE_CONTEXT_SET")
    for name,entry in contexts.items():
        require(set(entry)=={"address","dev","ino"} and entry["address"]==expected[name]
                and type(entry["dev"]) is int and type(entry["ino"]) is int and entry["ino"]>0,
                "R4G_SOURCE_CONTEXT_ID")
    require(all((a["dev"],a["ino"])!=(b["dev"],b["ino"])
                for a in contexts.values() for b in contexts.values() if a["address"]!=b["address"]),
            "R4G_SOURCE_CONTEXT_ALIAS")
    path=CONTEXT_ROOT/role
    require(path.resolve(strict=True)==path,"R4G_SOURCE_CONTEXT_PATH")
    original=os.open("/proc/self/ns/net",os.O_RDONLY|os.O_CLOEXEC)
    try:
        target=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC)
        try:
            ident=lambda st:(st.st_dev,st.st_ino)
            entry=contexts[role]
            require(ident(os.fstat(target))==ident(path.lstat())==(entry["dev"],entry["ino"]),
                    "R4G_SOURCE_CONTEXT_ID")
            require(end>time.monotonic(),"R4G_SOURCE_CONTEXT_DEADLINE")
            os.setns(target,0x40000000) # CLONE_NEWNET, not a namespace mutation
            try:
                require(ident(os.stat("/proc/self/ns/net"))==ident(os.fstat(target)),
                        "R4G_SOURCE_CONTEXT_ENTER")
                # UDP connect selects a local source without sending a packet.
                with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as probe:
                    probe.settimeout(check._remaining(end,time.time()+end-time.monotonic()))
                    probe.connect((review["db_ip"],5432))
                    require(probe.getsockname()[0]==address,"R4G_SOURCE_ROUTE_MISMATCH")
                yield
            finally:
                os.setns(original,0x40000000)
                require(ident(os.stat("/proc/self/ns/net"))==ident(os.fstat(original)),
                        "R4G_SOURCE_CONTEXT_RESTORE")
            require(ident(path.lstat())==ident(os.fstat(target)) and
                    _root_pin(CONTEXT_ROOT/"review.sha256")==pin and
                    n._root_record_snapshot(CONTEXT_ROOT/"review.json")[0]==value
                    and end>time.monotonic(),"R4G_SOURCE_CONTEXT_DRIFT")
        finally:os.close(target)
    finally:os.close(original)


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
        return cls._connect_reviewed(review,end,time.time()+end-time.monotonic(),
                                     MONITOR_SOCKET,ops.digest(encode(review)))

    @classmethod
    def connect_lab(cls,manifest,review,end,wall_end):
        """Validation-only transport with the reservation run, not review hash.
        The fixed short pathname cannot be redirected to the production socket.
        The independently reviewed supervisor, worker and live backend must
        agree before a client is returned. No fallback and no reconnect.
        """
        from . import md08_f5n_r4g_supervisor as supervisor
        scope=supervisor.Scope(manifest,review,end,wall_end)
        control=scope.lifecycle()
        from .md08_f5n_authority import process_identity
        require(process_identity(os.getpid())==scope.runner(), "R4G_R8_MONITOR_RUNNER")
        path=supervisor.socket_path("monitor")
        socket_sig=supervisor.socket_identity(path)
        obj=cls._connect_reviewed(review,end,wall_end,path,
                                  manifest["run"],expected_peer=control["roles"]["monitor"]["process"])
        try:
            monitor=scope.monitor()
            require(obj.worker_identity==monitor["monitor"] and
                    obj.info.backend_pid==monitor["backend_pid"]==control["roles"]["monitor"]["backend"]["pid"]
                    and supervisor.backend_identity(obj.info.backend_pid,manifest)==control["roles"]["monitor"]["backend"]
                    and supervisor.socket_identity(path)==socket_sig,
                    "R4G_R8_MONITOR_RUNTIME")
            scope.guard()
            obj.lab_terminal=True
            obj.strict_terminal=True
            return obj
        except BaseException:
            obj.invalid=True
            obj.close()
            raise

    @classmethod
    def _connect_reviewed(cls,review,end,wall,path,run,*,expected_peer=None):
        from .md08_f5n_ready import peer
        from .md08_f5n_authority import process_identity
        from .md08_f5n_independent import _bounded_work
        def inspect():
            info=path.lstat()
            parent=path.parent.lstat()
            require(path.resolve(strict=True)==path and parent.st_uid==0
                    and stat.S_ISDIR(parent.st_mode) and stat.S_IMODE(parent.st_mode)==0o700
                    and stat.S_ISSOCK(info.st_mode) and info.st_uid==0
                    and stat.S_IMODE(info.st_mode)==0o600,"R4G_MONITOR_SOCKET")
            return list(p._sig(info))
        info=_bounded_work(inspect,min(wall-.2,time.time()+.5),
            min(end-.2,time.monotonic()+.5),hard_end=(wall,end),return_value=True)
        sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        try:
            left=check._remaining(end,wall)
            sock.settimeout(min(.5,left))
            sock.connect(str(path))
            pid=peer(sock,0)
            require(pid!=os.getpid(),"R4G_MONITOR_PEER")
            obj=cls(sock,end,review["cluster"])
            obj.wall_end=min(obj.wall_end,wall)
            obj.run=run
            obj.generation=review["sql_generation"]
            obj.invalid=False
            obj.strict_terminal=True
            def handshake():
                require(inspect()==info,"R4G_MONITOR_SOCKET_DRIFT")
                obj.peer_identity=process_identity(pid)
                require(expected_peer is None or obj.peer_identity==expected_peer, "R4G_R8_MONITOR_PEER")
                row=obj.execute(check.ADMIN_SQL).fetchone()
                require(len(row)==7 and row[0]==review["cluster"] and row[2:]==
                        (True,"folio","folio",True,17),"R4G_MONITOR_CLUSTER")
                return {"peer":obj.peer_identity,"worker":obj.worker_identity,"pid":row[1]}
            result=_bounded_work(handshake,min(wall-.2,time.time()+1),
                min(end-.2,time.monotonic()+1),hard_end=(wall,end),
                keep_fds=(sock.fileno(),),return_value=True)
            obj.peer_identity,obj.worker_identity=result["peer"],result["worker"]
            obj.info=SimpleNamespace(backend_pid=result["pid"])
            check._remaining(end,wall)
            return obj
        except BaseException:
            sock.close()
            raise

    def execute(self,sql,args=None):
        import secrets
        from .md08_f5n_authority import process_identity
        queries={**MONITOR_QUERIES,"status":STATUS_SQL,"generation":GENERATION_SQL}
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

    def prove_absent(self,pid,begun,wall_end,mono_end):
        """Bounded handoff check on the *existing* independent monitor.
        Never acquire a replacement connection or extend its lifetime.
        """
        import math
        require(not self.invalid and type(pid) is int and pid>0
                and pid!=self.info.backend_pid and type(begun) in (int,float)
                and math.isfinite(begun) and begun<=time.time(),
                "R4G_MONITOR_ABSENCE_SCOPE")
        previous=(self.limit,getattr(self,"wall_limit",self.wall_end))
        self.tighten(min(previous[0],mono_end),min(previous[1],wall_end))
        def guard():return check._remaining(self.limit,self.wall_limit)
        try:
            first=check._query(self,check.ADMIN_SQL,guard)
            require(first==(self.cluster,self.info.backend_pid,True,"folio","folio",True,17),
                    "R4G_MONITOR_ABSENCE_ID")
            _monitor_generation(self,{"sql_generation":self.generation,"cluster":self.cluster},guard)
            born=check._query(self,check.MONITOR_SQL,guard)
            require(len(born)==1 and type(born[0]) in (int,float) and
                    math.isfinite(born[0]) and born[0]<begun,"R4G_MONITOR_NOT_PREEXISTING")
            require(check._query(self,check.ABSENT_SQL,guard,(pid,))==(True,),
                    "R4G_MONITOR_SESSION_REMAINS")
            require(check._query(self,check.ADMIN_SQL,guard)==first,"R4G_MONITOR_ABSENCE_ID")
            _monitor_generation(self,{"sql_generation":self.generation,"cluster":self.cluster},guard)
            guard()
            return True
        except BaseException:
            self.invalid=True
            self.close()
            raise
        finally:
            # Restore only the previously granted phase bound, not a new
            # lifetime. No further operations on a failed monitor.
            if not self.invalid:self.limit,self.wall_limit=previous

    def finish(self):
        """Require independently observed server-PID absence after worker reap.
        No retry or success inferred from closing a Unix socket.
        """
        import secrets
        from .md08_f5n_authority import process_identity
        require(not self.invalid,"R4G_MONITOR_INVALID")
        end=min(self.end,self.limit,time.monotonic()+3)
        wall=min(self.wall_end,getattr(self,"wall_limit",self.wall_end),time.time()+3)
        def left():return check._remaining(end,wall)
        request={"op":"finish","arg":self.info.backend_pid,"run":self.run,
                 "cluster":self.cluster,"generation":self.generation,
                 "nonce":secrets.token_hex(32),"expires":wall,"mono_end":end}
        try:
            d._send(self.sock,request,left)
            response=d._recv(self.sock,left)
            expected={"request":ops.digest(encode(request)),"monitor":self.peer_identity,
                    "closed_backend":self.info.backend_pid,"absent":True}
            if getattr(self,"strict_terminal",False):
                expected["witness"]=verify_witness(response["witness"],request,self.info.backend_pid)
                expected["finish_request"]=request
            require(response==expected
                    and process_identity(self.peer_identity["pid"])==self.peer_identity,
                    "R4G_MONITOR_FINAL_RECEIPT")
            left()
            if getattr(self,"lab_terminal",False):
                d._send(self.sock,{"terminal_ack":ops.digest(encode(response))},left)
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
    return _serve_monitor_loop(channel,review,monitor,end,wall_end=wall_end,
        supervisor=supervisor,run=ops.digest(encode(review)))


def _serve_monitor_loop(channel,review,monitor,end,*,wall_end,supervisor,run,sql_absence=None,ledger_absence=None,scope_guard=None):
    """Shared fixed wire loop. Only scope-specific guarded wrappers call it."""
    import math
    from .md08_f5n_ready import peer
    from .md08_f5n_authority import process_identity
    from .md08_f5d_transition import Hold
    client=process_identity(peer(channel,0))
    identity=process_identity(os.getpid())
    if supervisor is not None:
        require(os.getppid()==supervisor["pid"] and process_identity(os.getppid())==supervisor,
                "R4G_MONITOR_SUPERVISOR")
    peer_identity=supervisor or identity
    wall=min(time.time()+end-time.monotonic(),wall_end if wall_end is not None else float("inf"))
    def left():
        if scope_guard is not None:scope_guard()
        return check._remaining(end,wall)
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
                    and (req["op"] in (*MONITOR_QUERIES,"status","generation","finish") or
                         (req["op"]=="sql-absence" and sql_absence is not None) or
                         (req["op"]=="ledger-absence" and ledger_absence is not None)),"R4G_MONITOR_SCOPE")
            now,mono=time.time(),time.monotonic()
            require(all(type(req[k]) in (int,float) and math.isfinite(req[k]) for k in ("expires","mono_end"))
                    and now<req["expires"]<=now+(3 if req["op"] in ("finish","ledger-absence") else .5)
                    and mono<req["mono_end"]<=mono+(3 if req["op"]=="finish" else .5),
                    "R4G_MONITOR_REQUEST_DEADLINE")
            seen.add(req["nonce"])
            cap,cap_mono=min(wall,req["expires"]),min(end,req["mono_end"])
            def remaining():
                if scope_guard is not None:scope_guard()
                return check._remaining(cap_mono,cap)
            require(process_identity(client["pid"])==client,"R4G_MONITOR_PEER_DRIFT")
            op,arg=req["op"],req["arg"]
            if op=="finish":
                require(arg==pid and check._admin(monitor,review,remaining)==pid,
                        "R4G_MONITOR_FINAL_PID")
                _monitor_generation(monitor,review,remaining)
                return req
            if op=="sql-absence":
                require(arg in ("forward","inverse"),"R4G_R7_SQL_PHASE")
                proof=sql_absence(arg,remaining)
                d._send(channel,{"request":ops.digest(encode(req)),"row":[proof],
                                 "monitor":peer_identity,"worker":identity},remaining)
                continue
            if op=="ledger-absence":
                require(arg is None,"R4G_MONITOR_ARGS")
                proof=ledger_absence(remaining)
                d._send(channel,{"request":ops.digest(encode(req)),"row":[proof],
                                 "monitor":peer_identity,"worker":identity},remaining)
                continue
            if op=="absent":
                require(type(arg) is int and arg>0 and arg!=pid,"R4G_MONITOR_ARGS")
            elif op=="status":n.xid8(arg)
            else:require(arg is None,"R4G_MONITOR_ARGS")
            _monitor_generation(monitor,review,remaining)
            sql=(STATUS_SQL if op=="status" else GENERATION_SQL if op=="generation"
                 else MONITOR_QUERIES[op])
            row=check._query(monitor,sql,remaining,(arg,) if arg is not None else None)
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
    started=time.time()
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
            return witness_absence(review,request,started,cap-.15,cap_mono-.15)
        witness=_bounded_work(verify,cap-.3,cap_mono-.3,hard_end=(cap-.1,cap_mono-.1),
                              return_value=True)
        verify_witness(witness,request,request["arg"])
        receipt=ops.digest(encode(request))
        d._send(channel,{"request":receipt,"monitor":supervisor,
                         "closed_backend":request["arg"],"absent":True,"witness":witness,"finish_request":request},remaining)
        return receipt
    finally:channel.close()


def _witness_review(review):
    """Root-owned external observation session identity, not issued here."""
    path=WITNESS_SOCKET.parent
    from .md08_f5n_independent import root_parents
    from .md08_f5d_site import _root_pin
    root_parents(path)
    pin=_root_pin(path/"review.sha256")
    value,_=n._root_record_snapshot(path/"review.json")
    require(ops.digest(encode(value))==pin and set(value)=={"run","cluster","generation",
            "process","backend_pid","born","production_admission"}
            and value["run"]==ops.digest(encode(review)) and value["cluster"]==review["cluster"]
            and value["generation"]==review["sql_generation"] and value["production_admission"]=="HOLD"
            and type(value["backend_pid"]) is int and value["backend_pid"]>0
            and type(value["born"]) in (float,int) and 0<value["born"]<time.time(),
            "R4G_WITNESS_REVIEW")
    from .md08_f5n_authority import validate_process_identity
    validate_process_identity(value["process"])
    return value,pin


def verify_witness(value,request,monitor_pid):
    import math
    require(type(value) is dict and set(value)=={"request","run","cluster","generation",
            "monitor_pid","witness_pid","witness_born","monitor_started","observed","observed_mono",
            "witness_pin","witness_process","absent","scope"}
            and value["request"]==ops.digest(encode(request))
            and all(value[k]==request[k] for k in ("run","cluster","generation"))
            and value["monitor_pid"]==monitor_pid and type(value["witness_pid"]) is int
            and value["witness_pid"]>0 and value["witness_pid"]!=monitor_pid
            and value["scope"]=="PREEXISTING_INDEPENDENT_SESSION"
            and value["absent"] is True and ops.hex64(value["witness_pin"])
            and all(type(value[k]) in (float,int) and math.isfinite(value[k]) for k in
                    ("witness_born","monitor_started","observed","observed_mono"))
            and 0<value["witness_born"]<value["monitor_started"]<=value["observed"]<request["expires"]
            and 0<value["observed_mono"]<request["mono_end"],
            "R4G_WITNESS_RECEIPT")
    from .md08_f5n_authority import validate_process_identity
    validate_process_identity(value["witness_process"])
    return value


def witness_absence(review,request,started,wall_end,mono_end):
    """No new PG connection during terminal verification. The independent
    observer is an already existing, externally managed session, not owned
    by this run. No recursive last-connection verification.
    """
    from .md08_f5n_authority import process_identity
    from .md08_f5n_ready import peer
    def left():return check._remaining(mono_end,wall_end)
    value,pin=_witness_review(review)
    info=WITNESS_SOCKET.lstat()
    require(WITNESS_SOCKET.resolve(strict=True)==WITNESS_SOCKET and stat.S_ISSOCK(info.st_mode)
            and info.st_uid==0 and stat.S_IMODE(info.st_mode)==0o600,"R4G_WITNESS_SOCKET")
    require(value["born"]<started and value["backend_pid"]!=request["arg"],"R4G_WITNESS_PREEXISTING")
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
        sock.settimeout(left());sock.connect(str(WITNESS_SOCKET))
        require(process_identity(peer(sock,0))==value["process"],"R4G_WITNESS_PEER")
        d._send(sock,{"finish":request,"monitor_started":started,"pin":pin},left)
        receipt=verify_witness(d._recv(sock,left),request,request["arg"])
        require(receipt["witness_pin"]==pin and receipt["witness_pid"]==value["backend_pid"]
                and receipt["witness_born"]==value["born"] and receipt["monitor_started"]==started
                and receipt["witness_process"]==value["process"]
                and process_identity(peer(sock,0))==value["process"]
                and p._sig(info)==p._sig(WITNESS_SOCKET.lstat()) and _witness_review(review)==(value,pin),
                "R4G_WITNESS_DRIFT")
        left()
        return receipt


def serve_absence_witness(channel,review,db,end,wall_end):
    """One request on the separately managed preexisting observer.

    The owner must supervise this process independently. This function
    never opens, closes, or replaces the externally owned DB session.
    """
    from .md08_f5n_ready import peer
    from .md08_f5n_authority import process_identity
    import psycopg
    require(d.LIVE_ENABLED and os.geteuid()==0 and type(db) is psycopg.Connection,
            "R4G_WITNESS_OFF")
    def left():return check._remaining(end,wall_end)
    value,pin=_witness_review(review)
    require(value["process"]==process_identity(os.getpid()),"R4G_WITNESS_OWNER")
    client=process_identity(peer(channel,0))
    message=d._recv(channel,left)
    require(type(message) is dict and set(message)=={"finish","monitor_started","pin"}
            and message["pin"]==pin,"R4G_WITNESS_REQUEST")
    req=message["finish"]
    require(type(req) is dict and set(req)=={"op","arg","run","cluster","generation",
            "nonce","expires","mono_end"} and req["op"]=="finish"
            and all(req[k]==value[k] for k in ("run","cluster","generation"))
            and type(req["arg"]) is int and req["arg"]>0 and req["arg"]!=value["backend_pid"]
            and ops.hex64(req["nonce"]),"R4G_WITNESS_REQUEST")
    end=min(end,req["mono_end"]);wall_end=min(wall_end,req["expires"])
    started=message["monitor_started"]
    require(value["born"]<started<time.time(),"R4G_WITNESS_PREEXISTING")
    def identity():
        require(check._admin(db,review,left)==value["backend_pid"] and
                check._query(db,check.MONITOR_SQL,left)==(value["born"],),"R4G_WITNESS_IDENTITY")
        _monitor_generation(db,review,left)
    identity()
    require(check._query(db,check.ABSENT_SQL,left,(req["arg"],))==(True,),"R4G_WITNESS_SESSION_REMAINS")
    identity()
    require(_witness_review(review)==(value,pin) and process_identity(peer(channel,0))==client,
            "R4G_WITNESS_DRIFT")
    receipt={"request":ops.digest(encode(req)),"run":req["run"],"cluster":req["cluster"],
             "generation":req["generation"],"monitor_pid":req["arg"],"witness_pid":value["backend_pid"],
             "witness_born":value["born"],"monitor_started":started,"observed":time.time(),
             "observed_mono":time.monotonic(),"witness_pin":pin,"witness_process":value["process"],
             "absent":True,"scope":"PREEXISTING_INDEPENDENT_SESSION"}
    d._send(channel,verify_witness(receipt,req,req["arg"]),left)


def serve_concrete_monitor(review_sha,listener):
    """Fixed one-shot entry for the separately pre-staged monitor listener.

    No service creation, install, start, approval or re-connection.
    """
    from .md08_f5n_independent import _bounded_work,_review,root_parents
    require(d.LIVE_ENABLED and os.geteuid()==0 and ops.hex64(review_sha),"R4G_MONITOR_OFF")
    wall,mono=time.time(),time.monotonic()
    hard=(wall+60,mono+60)
    def startup():
        review,doc,_=_review(review_sha)
        root_parents(MONITOR_SOCKET.parent)
        info=MONITOR_SOCKET.lstat()
        require(MONITOR_SOCKET.resolve(strict=True)==MONITOR_SOCKET and
                stat.S_ISSOCK(info.st_mode) and info.st_uid==0 and stat.S_IMODE(info.st_mode)==0o600,
                "R4G_MONITOR_SOCKET")
        expires=min(hard[0],review["expires"],p.observation_epoch(doc)+60)
        return review,expires,list(p._sig(info))
    review,expires,identity=_bounded_work(startup,wall+2,mono+2,return_value=True,
                                          hard_end=(wall+2.2,mono+2.2))
    end=mono+expires-wall
    require(type(listener) is socket.socket and listener.family==socket.AF_UNIX
            and listener.getsockname()==str(MONITOR_SOCKET),"R4G_MONITOR_LISTENER")
    listener.settimeout(check._remaining(end,expires))
    channel,_=listener.accept()
    try:
        # Path revalidation charged to same absolute deadline in a reaped worker.
        def same():
            require(list(p._sig(MONITOR_SOCKET.lstat()))==identity,"R4G_MONITOR_SOCKET_DRIFT")
            return ops.digest(encode(identity))
        _bounded_work(same,min(expires-.2,time.time()+.5),min(end-.2,time.monotonic()+.5),
                      hard_end=(expires,end))
        return supervise_monitor(review,channel,end,expires)
    finally:channel.close()
