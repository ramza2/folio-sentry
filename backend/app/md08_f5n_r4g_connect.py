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
        return MonitorClient.connect(self.review,end)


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


def serve_monitor(channel, review, monitor, end):
    """Fixed observer service request loop for an independently staged process.

    The existing local RO connection predates all phase workers. The client
    has its own I/O cap; if this service fails/stalls, inverse stays HOLD.
    """
    n._runtime_off()
    require(d.LIVE_ENABLED and os.geteuid()==0,"R4G_MONITOR_OFF")
    from .md08_f5n_ready import peer
    peer(channel,0)
    wall=time.time()+end-time.monotonic()
    def left():return check._remaining(end,wall)
    pid=check._admin(monitor,review,left)
    while True:
        try:
            req=d._recv(channel,left)
        except (EOFError,ConnectionResetError):
            return
        require(type(req) is dict and set(req)=={"op","pid","cluster"} and req["cluster"]==review["cluster"]
                and req["op"] in MONITOR_QUERIES,"R4G_MONITOR_SCOPE")
        op=req["op"]
        require((op=="absent" and type(req["pid"]) is int and req["pid"]>0 and req["pid"]!=pid)
                or (op!="absent" and req["pid"] is None),"R4G_MONITOR_ARGS")
        row=check._query(monitor,MONITOR_QUERIES[op],left,(req["pid"],) if op=="absent" else None)
        require(check._admin(monitor,review,left)==pid,"R4G_MONITOR_DRIFT")
        d._send(channel,{"row":list(row)},left)
