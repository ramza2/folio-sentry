"""Pre-staged isolated peer worker; no setns, route change or production call.

A peer process already in its reviewed network context can report only the
fixed self-identity query of an actual read-only PG connection. The root
checker still has to corroborate the address and PID through pg_stat_activity.
No synthetic address, reconnect or caller-supplied credentials accepted.
Private TCP uses only a newly provisioned, run-scoped Lab SCRAM secret.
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


def _review(manifest,review,phase=None):
    from . import md08_f5n_r4g_validation as v
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and os.geteuid()==0,"R4G_LAB_PEER_OFF")
    require(phase in (None,"forward","inverse"),"R4G_LAB_PEER_PHASE")
    path=v.ROOT/("peer-review-"+manifest["run"]+("-"+phase if phase else "")+".json")
    raw=v._read(path,65536)
    value=json.loads(raw)
    pin=_root_pin(path.with_suffix(".sha256"))
    require(encode(value)==raw and ops.digest(raw)==pin,"R4G_LAB_PEER_PIN")
    if phase is not None:
        require(value.get("phase")==phase,"R4G_R8_PEER_PHASE_PIN")
        topology=validate_topology({k:x for k,x in value.items() if k!="phase"},manifest,review)
        if manifest["scenario"]!="forward_verified":
            other="inverse" if phase=="forward" else "forward"
            opath=v.ROOT/("peer-review-"+manifest["run"]+"-"+other+".json")
            oraw=v._read(opath,65536);other_value=json.loads(oraw)
            require(encode(other_value)==oraw and ops.digest(oraw)==_root_pin(opath.with_suffix(".sha256"))
                    and other_value.get("phase")==other,"R4G_R8_PEER_PHASE_PIN")
            opposite=validate_topology({k:x for k,x in other_value.items() if k!="phase"},manifest,review)
            require(not ({x["process"]["pid"] for x in topology["roles"].values()} &
                    {x["process"]["pid"] for x in opposite["roles"].values()}),"R4G_R8_PEER_PHASE_ALIAS")
        return topology,pin
    return validate_topology(value,manifest,review),pin


def phase_socket(phase,role):
    from .md08_f5n_r4g_supervisor import SOCKET_ROOT
    require(phase in ("forward","inverse") and role in ROLES,"R4G_R8_PEER_SCOPE")
    path=SOCKET_ROOT/(phase+"-"+role+".sock")
    require(len(os.fsencode(path))<108,"R4G_R8_PEER_SOCKET")
    return path


def ledger_intent(manifest,phase,role,sequence,slot):
    """The peer must see the actual original intent BEFORE a connection.
    No missing or already resolved slot may be dispatched a second time.
    """
    from . import md08_f5n_r4g_validation as v
    from .md08_f5n_ownership import read_record
    require(ops.hex64(manifest["run"]) and phase in ("forward","inverse") and role in ROLES
            and type(sequence) is int and 1<=sequence<=6 and type(slot) is int and 1<=slot<=6,
            "R4G_R8_PEER_LEDGER_SCOPE")
    path=v.ROOT/("observer-ledgers-"+manifest["run"])/("r4g-"+manifest["run"]+"-sessions-"+str(sequence))
    def record(name):
        raw,sig=read_record(path,name)
        row=json.loads(raw)
        require(encode(row)==raw and row=={"run":manifest["run"],"cluster":manifest["cluster"],
                "value":row["value"],"production_admission":"HOLD"},"R4G_R8_PEER_LEDGER_BINDING")
        return row["value"],raw,sig
    start=record("start.json");intent=record(str(slot)+"-intent.json")
    require(set(start[0])=={"begun","phase","operation"} and start[0]["phase"]==phase
            and start[0]["operation"]=="phase" and type(start[0]["begun"]) in (float,int)
            and math.isfinite(start[0]["begun"]) and 0<=time.time()-start[0]["begun"]<=d.FORWARD_SECONDS
            and intent[0]=={"role":role} and not os.path.lexists(path/(str(slot)+"-pid.json")),
            "R4G_R8_PEER_LEDGER_INTENT")
    return path,start,intent


def _peer_runtime(manifest,role,reviewed):
    """Distinct network contexts share only the independently pinned isolated
    mnt/pid/user boundaries. Do not use the runner's loopback-only guard here.
    """
    from . import md08_f5n_r4g_validation as v
    from .md08_f5d_site import _root_pin
    import sys
    from pathlib import Path
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and not v.tx.TRANSITION_ENABLED and os.geteuid()==0 and sys.flags.isolated==1
            and sys.dont_write_bytecode and Path(sys.prefix)==v.RUNTIME/"venv"
            and Path(__file__).resolve().is_relative_to(v.RUNTIME)
            and not any(k.startswith("PG") for k in os.environ),"R4G_R8_PEER_RUNTIME")
    raw=v._read(v.MANIFEST,65536)
    require(raw==encode(manifest) and ops.digest(raw)==_root_pin(v.ANCHOR)
            and time.time()<manifest["expires"] and manifest["timer_due"]-time.time()>=600,
            "R4G_R8_PEER_MANIFEST")
    status=Path("/proc/self/status").read_text()
    caps={k:x.strip() for line in status.splitlines() if ":" in line for k,x in [line.split(":",1)]}
    require(all(int(caps[k],16)==0 for k in ("CapInh","CapPrm","CapEff","CapBnd","CapAmb"))
            and caps["NoNewPrivs"]=="1" and not any(os.path.lexists(x) for x in v.FORBIDDEN)
            and all(os.readlink("/proc/self/ns/"+k)==manifest["namespaces"][k] and
                    manifest["namespaces"][k]!=manifest["host_namespaces"][k] for k in ("mnt","pid","user"))
            and os.readlink("/proc/self/ns/net")==reviewed["roles"][role]["net"]
            and reviewed["roles"][role]["net"]!=manifest["host_namespaces"]["net"]
            and ops.digest(Path("/proc/self/mountinfo").read_bytes())==manifest["mount_sha"],
            "R4G_R8_PEER_NAMESPACE")


def _lab_scram_password(manifest, role, row, review):
    """Fixed root-only Lab credential; never an IPC input or PG environment.
    The caller has already verified the live manifest, peer identity, durable
    one-shot claim and remaining deadline. Unix socket roles retain trust.
    """
    from . import md08_f5n_r4g_validation as v
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and not v.tx.TRANSITION_ENABLED and os.geteuid()==0
            and review["approval"] is None and role in ROLES
            and ops.hex64(manifest["run"]), "R4G_LAB_PEER_SCRAM_SCOPE")
    if row["address"] is None:
        return None
    private_address(row["address"])
    private_address(review["db_ip"])
    path=v.ROOT/("peer-scram-"+manifest["run"]+".secret")
    root=v.ROOT.lstat()
    require(v.ROOT.resolve(strict=True)==v.ROOT and root.st_uid==0
            and root.st_mode==stat.S_IFDIR|0o700, "R4G_LAB_PEER_SCRAM_ROOT")
    try:
        first=path.lstat()
        require(first.st_mode==stat.S_IFREG|0o600 and first.st_uid==0
                and first.st_nlink==1 and first.st_size==65, "R4G_LAB_PEER_SCRAM_FILE")
        raw=v._read(path,65)
        last=path.lstat()
        from .md08_f5n_prearm import _sig
        require(_sig(first)==_sig(last) and len(raw)==65 and raw[-1:]==b"\n"
                and ops.hex64(raw[:-1].decode("ascii")), "R4G_LAB_PEER_SCRAM_FILE")
        return raw[:-1].decode("ascii")
    except (OSError, UnicodeError):
        require(False,"R4G_LAB_PEER_SCRAM_FILE")


def serve_phase_peer(channel,manifest,review,phase,role,end,wall_end):
    """Fixed one-shot actual connection only after a durable original intent.
    Requires independently provisioned phase role + network; no reconnect.
    """
    from .md08_f5n_ready import peer
    from . import md08_f5n_r4g_validation as v
    value,pin=_review(manifest,review,phase)
    identity=process_identity(os.getpid())
    row=value["roles"][role]
    require(identity==row["process"] and process_identity(peer(channel,0))==value["checker"]
            and review["approval"] is None,"R4G_R8_PEER_IDENTITY")
    def left():
        _peer_runtime(manifest,role,value)
        require(_review(manifest,review,phase)==(value,pin) and process_identity(os.getpid())==identity,
                "R4G_R8_PEER_DRIFT")
        return check._remaining(end,wall_end)
    req=d._recv(channel,left)
    require(type(req) is dict and set(req)=={"run","role","pin","expires","mono_end","phase","started","nonce","sequence","slot"}
            and req["run"]==manifest["run"] and req["phase"]==phase and req["role"]==role and req["pin"]==pin
            and ops.hex64(req["nonce"]) and all(type(req[k]) in (int,float) and math.isfinite(req[k]) for k in
                ("expires","mono_end","started")) and 0<=time.time()-req["started"]<=d.FORWARD_SECONDS,
            "R4G_R8_PEER_REQUEST")
    end=min(end,req["mono_end"]);wall_end=min(wall_end,req["expires"])
    original=ledger_intent(manifest,phase,role,req["sequence"],req["slot"])
    require(original[1][0]["begun"]<=time.time() and req["started"]<=time.time(),"R4G_R8_PEER_START")
    from .md08_f5n_r4g_coordinator import reserve_before_connect
    from .md08_f5n_r4g_machine import registry_active
    if registry_active(manifest["run"]):
        # Parent already reserved this role for the checker owner before dispatch.
        from .md08_f5n_r4g_machine import load_connect_intents
        require(any(item["role"] == role for _name, item in load_connect_intents(manifest["run"])),
                "R4G_R12_SESSION_UNKNOWN")
    # Claim outside the scanned ledger directory; preserve on error.
    claim=v.ROOT/("peer-claim-"+manifest["run"]+"-"+phase+"-"+role+".json")
    left();ops.once(claim,encode({"request":ops.digest(encode(req)),"production_admission":"HOLD"}))
    require(ledger_intent(manifest,phase,role,req["sequence"],req["slot"])==original,"R4G_R8_PEER_LEDGER_DRIFT")
    import psycopg
    remain=left();require(remain>=2,"R4G_R8_PEER_CONNECT_WINDOW")
    host=str(v.SOCKET.parent) if row["address"] is None else private_address(review["db_ip"])
    # No host port, production endpoint, caller credentials or arbitrary query.
    password=_lab_scram_password(manifest,role,row,review)
    remain=left();require(remain>=2,"R4G_R8_PEER_CONNECT_WINDOW")
    with psycopg.connect(host=host,port=55432,user="folio",dbname="folio",passfile="/dev/null",
            password=password,sslmode="disable",connect_timeout=min(3,int(remain)),autocommit=True,
            options=d.startup_options(left,cap=d.dispatch_timeout(left))+" -c default_transaction_read_only=on") as db:
        pid=check._driver_pid(db)
        require(ledger_intent(manifest,phase,role,req["sequence"],req["slot"])==original,"R4G_R8_PEER_LEDGER_DRIFT")
        # The independently owned peer writes its actual PID immediately;
        # checker reads exact original before corroborating via pg_stat_activity.
        ops.once(original[0]/(str(req["slot"])+"-pid.json"),encode({"run":manifest["run"],"cluster":manifest["cluster"],
                    "value":{"pid":pid},"production_admission":"HOLD"}))
        actual=check._query(db,check.SELF_SQL,left)
        require(len(actual)==8 and actual[0]==pid and type(actual[1]) in (int,float)
                and max(req["started"],original[1][0]["begun"])<=actual[1]<=time.time()
                and actual[2:5]==("folio","folio",row["address"]) and actual[5] is False and actual[6] is True
                and actual[7]==manifest["cluster"],"R4G_R8_PEER_OBSERVATION")
        from .md08_f5n_r4g_machine import bind_kernel_backend
        bind_kernel_backend({"role":"peer","pid":pid,"backend_start":float(actual[1]),
                             "cluster":manifest["cluster"],"generation":review["sql_generation"],
                             "owner_process":__import__("os").getpid()})
        receipt={"request":ops.digest(encode(req)),"process":identity,"row":list(actual)}
        d._send(channel,receipt,left)
        require(d._recv(channel,left)=={"observed":ops.digest(encode(receipt))},"R4G_R8_PEER_ACK")
    require(db.closed is True,"R4G_R8_PEER_CLOSE")
    from .md08_f5n_r4g_machine import wait_kernel_backend
    wait_kernel_backend(pid,left)
    d._send(channel,{"closed":pid,"request":receipt["request"]},left)
    left()


def serve_peer(channel,manifest,review,role,connection,end,wall_end):
    """Preexisting peer owned by this process. A bounded caller owns reaping.
    The channel conveys no arbitrary SQL and permits exactly one query.
    """
    primary=None
    try:
        _review(manifest,review)
        require(False,"R4G_R8_PRECONNECTED_PEER_DISABLED")
    except BaseException as exc:
        primary=exc
        raise
    finally:
        try:connection.close()
        except BaseException:
            raise check.CleanupHold(primary,["PEER_CLOSE_UNKNOWN"]) from None


def inspect_peer(manifest,review,role,admin,monitor,end,wall_end,*,phase,started,ledger):
    """Root checker consumes the exact role observation, corroborates via
    PG, then requires monitor-observed absence after the close handshake.
    The role supervisor must independently reap the peer process.
    """
    from .md08_f5n_ready import peer
    from .md08_f5n_r4g_validation import ROOT
    from .md08_f5n_prearm import _sig
    def remaining():return check._remaining(end,wall_end)
    val,pin=_review(manifest,review,phase)
    require(role in ROLES and process_identity(os.getpid())==val["checker"],
            "R4G_LAB_PEER_CHECKER")
    row=val["roles"][role]
    from .md08_f5n_r4g_supervisor import socket_identity
    path=phase_socket(phase,role)
    socket_sig=socket_identity(path)
    info=path.lstat()
    require(path.resolve(strict=True)==path and info.st_uid==0 and
            info.st_mode==stat.S_IFSOCK|0o600,"R4G_LAB_PEER_SOCKET")
    from .md08_f5n_r4g_sessions import Ledger
    require(type(ledger) is Ledger and ledger.phase==phase and ledger.operation=="phase"
            and ledger.run==manifest["run"] and ledger.cluster==manifest["cluster"]
            and phase in ("forward","inverse") and type(started) in (int,float)
            and math.isfinite(started) and 0<=time.time()-started<=d.FORWARD_SECONDS,
            "R4G_LAB_PEER_PHASE")
    prefix="r4g-"+manifest["run"]+"-sessions-"
    suffix=ledger.path.name.removeprefix(prefix)
    require(suffix.isdigit() and 1<=int(suffix)<=6 and ledger.path==ROOT/("observer-ledgers-"+manifest["run"])/(prefix+suffix),"R4G_R8_PEER_LEDGER_SCOPE")
    req={"run":manifest["run"],"role":role,"pin":pin,"expires":wall_end,"mono_end":end,
         "phase":phase,"started":started,"nonce":secrets.token_hex(32),"sequence":int(suffix)}
    begun=started
    from .md08_f5n_r4g_connect import _monitor_generation
    monitor_pid=check._admin(monitor,review,remaining)
    _monitor_generation(monitor,review,remaining)
    require(check._query(monitor,check.MONITOR_SQL,remaining)[0]<begun,"R4G_LAB_PEER_MONITOR")
    admin_pid=check._admin(admin,review,remaining)
    require(admin_pid!=monitor_pid,"R4G_LAB_PEER_MONITOR_ALIAS")
    # Durable intent before dispatch. A missing PID is unresolved, not absent.
    slot=ledger.intent(role)
    req["slot"]=slot
    from .md08_f5n_r4g_machine import registry_active
    if registry_active(manifest["run"]):
        from .md08_f5n_r4g_coordinator import _request_parent_reservation
        from .md08_f5n_r4g_sql import CHECKER_PARENT
        parent = CHECKER_PARENT.get()
        require(parent is not None, "R4G_R12_SESSION_UNKNOWN")
        left = remaining
        d._send(parent, {"session_reserve": role, "role": role, "pid": os.getpid()}, left)
        ack = d._recv(parent, left)
        require(type(ack) is dict and ack.get("session_reserve_ack") == role
                and ack.get("pid") == os.getpid() and type(ack.get("intent")) is str,
                "R4G_R12_SESSION_UNKNOWN")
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
        from .md08_f5n_ownership import read_record
        pidraw,pid_identity=read_record(ledger.path,str(slot)+"-pid.json")
        require(pidraw==encode({"run":manifest["run"],"cluster":manifest["cluster"],"value":{"pid":pid},
                "production_admission":"HOLD"}),"R4G_R8_PEER_PID_ORIGINAL")
        require(pid not in (admin_pid,monitor_pid) and type(born) in (int,float)
                and started<=born<=time.time() and user==session=="folio" and address==row["address"] and ssl is False
                and readonly is True and cluster==manifest["cluster"]
                and check._query(admin,check.PEER_SQL,remaining,(pid,))==(born,user,address,ssl),
                "R4G_LAB_PEER_OBSERVATION")
        from .md08_f5n_r4g_sql import report_checker_session, report_checker_close
        report_checker_session("peer", pid, phase=phase, acquire_role=role)
        d._send(channel,{"observed":ops.digest(encode(received))},remaining)
        require(d._recv(channel,remaining)=={"closed":pid,"request":received["request"]},
                "R4G_LAB_PEER_CLOSE")
        require(socket_identity(path)==socket_sig and _sig(path.lstat())==_sig(info)
                and _review(manifest,review,phase)==(val,pin) and
                read_record(ledger.path,str(slot)+"-pid.json")==(pidraw,pid_identity),
                "R4G_LAB_PEER_DRIFT")
        require(check._query(monitor,check.ABSENT_SQL,remaining,(pid,))==(True,)
                and check._admin(monitor,review,remaining)==monitor_pid,"R4G_LAB_PEER_REMAINS")
        report_checker_close("peer", pid)
        _monitor_generation(monitor,review,remaining)
        remaining()
        return tuple(received["row"])
