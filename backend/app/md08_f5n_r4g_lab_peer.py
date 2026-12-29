"""Pre-staged isolated peer worker; no setns, route change or production call.

A peer process already in its reviewed network context can report only the
fixed self-identity query of an actual read-only PG connection. The root
checker still has to corroborate the address and PID through pg_stat_activity.
No synthetic address, reconnect or credentials accepted by this protocol.
"""
import json
import math
import secrets
import os
import socket
import stat
import time
from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_checker as check
from .md08_f5n_authority import process_identity, validate_process_identity
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require,private_address

ROLES=(*check.ROLES,"relay","comparison")


def validate_topology(value,manifest,review):
    require(type(value) is dict and set(value)=={"run","manifest","checker","roles","production_admission"}
            and value["run"]==manifest["run"]
            and value["manifest"]==ops.digest(encode(manifest))
            and value["production_admission"]=="HOLD" and set(value["roles"])==set(ROLES),
            "R4G_LAB_PEER_REVIEW")
    owner=validate_process_identity(value["checker"])
    expected={k:review["clients"][k]["address"] for k in check.ROLES}
    expected.update(relay=review["source"],comparison=check._comparison(review))
    seen=set()
    contexts={}
    for role,row in value["roles"].items():
        require(type(row) is dict and set(row)=={"process","net","address"}
                and row["address"]==expected[role],"R4G_LAB_PEER_ADDRESS")
        process=validate_process_identity(row["process"])
        require(process["pid"]!=owner["pid"] and process["pid"] not in seen
                and process["boot"]==owner["boot"],"R4G_LAB_PEER_PROCESS_ALIAS")
        seen.add(process["pid"])
        import re
        require(type(row["net"]) is str and re.fullmatch(r"net:\[[0-9]+\]",row["net"])
                and row["net"]!=manifest["host_namespaces"]["net"],"R4G_LAB_PEER_NAMESPACE")
        if row["address"] is not None:
            private_address(row["address"])
            require(row["net"] not in contexts or contexts[row["net"]]==row["address"],
                    "R4G_LAB_PEER_NAMESPACE_ALIAS")
            contexts[row["net"]]=row["address"]
    return value


def _review(manifest,review):
    from . import md08_f5n_r4g_validation as v
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and os.geteuid()==0,"R4G_LAB_PEER_OFF")
    path=v.ROOT/("peer-review-"+manifest["run"]+".json")
    raw=v._read(path,65536)
    value=json.loads(raw)
    pin=_root_pin(path.with_suffix(".sha256"))
    require(encode(value)==raw and ops.digest(raw)==pin,"R4G_LAB_PEER_PIN")
    return validate_topology(value,manifest,review),pin


def serve_peer(channel,manifest,review,role,connection,end,wall_end):
    """Preexisting peer owned by this process. A bounded caller owns reaping.
    The channel conveys no arbitrary SQL and permits exactly one query.
    """
    primary=None
    try:
        from .md08_f5n_ready import peer
        value,pin=_review(manifest,review)
        require(role in ROLES,"R4G_LAB_PEER_ROLE")
        row=value["roles"][role]
        identity=process_identity(os.getpid())
        require(identity==row["process"] and os.readlink("/proc/self/ns/net")==row["net"]
                and process_identity(peer(channel,0))==value["checker"],"R4G_LAB_PEER_IDENTITY")
        import psycopg
        require(type(connection) is psycopg.Connection and connection.autocommit,
                "R4G_LAB_PEER_DRIVER")
        def remaining():return check._remaining(end,wall_end)
        req=d._recv(channel,remaining)
        require(type(req) is dict and set(req)=={"run","role","pin","expires","mono_end","phase","started","nonce"}
                and req["run"]==manifest["run"] and req["role"]==role and req["pin"]==pin
                and req["phase"] in ("forward","inverse") and ops.hex64(req["nonce"])
                and type(req["started"]) in (int,float) and math.isfinite(req["started"])
                and 0<=time.time()-req["started"]<=d.FORWARD_SECONDS,
                "R4G_LAB_PEER_REQUEST")
        require(all(type(req[k]) in (int,float) and math.isfinite(req[k]) for k in ("expires","mono_end")),
                "R4G_LAB_PEER_DEADLINE")
        end=min(end,req["mono_end"]);wall_end=min(wall_end,req["expires"])
        pid=check._driver_pid(connection)
        actual=check._query(connection,check.SELF_SQL,remaining)
        require(len(actual)==8 and actual[0]==pid and type(actual[1]) in (int,float)
                and req["started"]<=actual[1]<=time.time() and actual[2:5]==("folio","folio",row["address"])
                and actual[5] is False and actual[6] is True and actual[7]==manifest["cluster"],
                "R4G_LAB_PEER_OBSERVATION")
        require(_review(manifest,review)==(value,pin)
                and process_identity(os.getpid())==identity and os.readlink("/proc/self/ns/net")==row["net"]
                and process_identity(peer(channel,0))==value["checker"],"R4G_LAB_PEER_DRIFT")
        receipt={"request":ops.digest(encode(req)),"process":identity,"row":list(actual)}
        d._send(channel,receipt,remaining)
        require(d._recv(channel,remaining)=={"observed":ops.digest(encode(receipt))},
                "R4G_LAB_PEER_ACK")
    except BaseException as exc:
        primary=exc
        raise
    finally:
        try:connection.close()
        except BaseException:
            raise check.CleanupHold(primary,["PEER_CLOSE_UNKNOWN"]) from None
    d._send(channel,{"closed":pid,"request":receipt["request"]},remaining)
    remaining()


def inspect_peer(manifest,review,role,admin,monitor,end,wall_end,*,phase,started,ledger):
    """Root checker consumes the exact role observation, corroborates via
    PG, then requires monitor-observed absence after the close handshake.
    The role supervisor must independently reap the peer process.
    """
    from .md08_f5n_ready import peer
    from .md08_f5n_r4g_validation import ROOT
    from .md08_f5n_prearm import _sig
    def remaining():return check._remaining(end,wall_end)
    val,pin=_review(manifest,review)
    require(role in ROLES and process_identity(os.getpid())==val["checker"],
            "R4G_LAB_PEER_CHECKER")
    row=val["roles"][role]
    path=ROOT/("peer-"+manifest["run"]+"-"+role+".sock")
    info=path.lstat()
    require(path.resolve(strict=True)==path and info.st_uid==0 and
            info.st_mode==stat.S_IFSOCK|0o600,"R4G_LAB_PEER_SOCKET")
    from .md08_f5n_r4g_sessions import Ledger
    require(type(ledger) is Ledger and ledger.phase==phase and ledger.operation=="phase"
            and ledger.run==manifest["run"] and ledger.cluster==manifest["cluster"]
            and phase in ("forward","inverse") and type(started) in (int,float)
            and math.isfinite(started) and 0<=time.time()-started<=d.FORWARD_SECONDS,
            "R4G_LAB_PEER_PHASE")
    req={"run":manifest["run"],"role":role,"pin":pin,"expires":wall_end,"mono_end":end,
         "phase":phase,"started":started,"nonce":secrets.token_hex(32)}
    begun=started
    from .md08_f5n_r4g_connect import _monitor_generation
    monitor_pid=check._admin(monitor,review,remaining)
    _monitor_generation(monitor,review,remaining)
    require(check._query(monitor,check.MONITOR_SQL,remaining)[0]<begun,"R4G_LAB_PEER_MONITOR")
    admin_pid=check._admin(admin,review,remaining)
    require(admin_pid!=monitor_pid,"R4G_LAB_PEER_MONITOR_ALIAS")
    # Durable intent before dispatch. A missing PID is unresolved, not absent.
    slot=ledger.intent(role)
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as channel:
        channel.settimeout(remaining());channel.connect(str(path))
        require(process_identity(peer(channel,0))==row["process"],"R4G_LAB_PEER_IDENTITY")
        d._send(channel,req,remaining)
        received=d._recv(channel,remaining)
        require(type(received) is dict and set(received)=={"request","process","row"}
                and received["request"]==ops.digest(encode(req)) and received["process"]==row["process"]
                and type(received["row"]) is list and len(received["row"])==8,
                "R4G_LAB_PEER_RESPONSE")
        pid,born,user,session,address,ssl,readonly,cluster=received["row"]
        require(type(pid) is int and pid>0,"R4G_LAB_PEER_PID")
        ledger.connected(slot,pid)
        require(pid not in (admin_pid,monitor_pid) and type(born) in (int,float)
                and started<=born<=time.time() and user==session=="folio" and address==row["address"] and ssl is False
                and readonly is True and cluster==manifest["cluster"]
                and check._query(admin,check.PEER_SQL,remaining,(pid,))==(born,user,address,ssl),
                "R4G_LAB_PEER_OBSERVATION")
        d._send(channel,{"observed":ops.digest(encode(received))},remaining)
        require(d._recv(channel,remaining)=={"closed":pid,"request":received["request"]},
                "R4G_LAB_PEER_CLOSE")
        require(_sig(path.lstat())==_sig(info) and _review(manifest,review)==(val,pin),
                "R4G_LAB_PEER_DRIFT")
        require(check._query(monitor,check.ABSENT_SQL,remaining,(pid,))==(True,)
                and check._admin(monitor,review,remaining)==monitor_pid,"R4G_LAB_PEER_REMAINS")
        _monitor_generation(monitor,review,remaining)
        remaining()
        return tuple(received["row"])
