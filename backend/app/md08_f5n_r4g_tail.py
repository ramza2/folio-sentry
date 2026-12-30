"""Independent post-lifecycle producer and runner handoff.

An already existing parent survives Monitor/Witness closure. It assembles the
last originals using the independently observed fault and actual session
ledgers. Prospective strict archive audit precedes exclusive publication.
The runner never writes fault or ledger proofs. No new DB connections.
"""
import json
import os
import socket

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_archive as archive, md08_f5n_r4g_trace as trace
from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_supervisor as sup
from . import md08_f5n_r4g_fault as fault, md08_f5n_r4g_completion as completion
from .md08_f5n_authority import process_identity
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from .md08_f5n_ownership import read_record

NAMES=("fault.json","fault-originals.json","session-ledger-bundle.json")


def prepare(scope,document,bound,request,guard):
    """Pure preparation from actual durable current originals."""
    guard()
    raw,pin=trace._read_complete_archive(scope.root,0)
    independent,ipin=trace._read_complete_archive(scope.observer,0)
    require(not set(raw)&set(independent) and not any(k in independent for k in NAMES)
            and "validation-complete.json" not in raw and "validation-hold.json" not in raw
            and completion.LIFECYCLE in independent,"R4G_R9_TAIL_SOURCE")
    capture=json.loads(raw["validation-capture.json"]);candidate=capture["candidate"]
    require(encode(capture)==raw["validation-capture.json"] and candidate["run"]==scope.run
            and candidate["scenario"]==scope.manifest["scenario"] and
            raw["capture.json"]==encode(candidate) and capture["manifest_sha"]==scope.pin
            and request["capture_sha"]==ops.digest(raw["validation-capture.json"]),
            "R4G_R9_TAIL_CAPTURE")
    evidence=fault.archive_material(scope.manifest,candidate,
                        json.loads(independent["sql-forward.root-absence.json"]))
    from .md08_f5n_r4g_sessions import read_validation_bundle
    bundle=read_validation_bundle(
        scope.run,candidate,{k:json.loads(data) for k,data in independent.items() if k.endswith(".root-proof")},
        scope.review)
    event=evidence["observation"]["event"]
    require(capture["fault"]=={"scope":"UNREVIEWED_FAULT_CAPTURE","run":scope.run,
                "fault":event,"production_admission":"HOLD"},"R4G_R9_TAIL_FAULT")
    additions={"fault.json":encode({"purpose":trace.ARCHIVE_PURPOSE,"run":scope.run,
        "scenario":candidate["scenario"],"capture_sha":ops.digest(raw["capture.json"]),
        "event":event,"observer":document["checker_tree"],"production_admission":"HOLD"}),
        "fault-originals.json":encode(evidence),"session-ledger-bundle.json":encode(bundle)}
    complete=encode({"purpose":v.PURPOSE,"run":scope.run,"capture_sha":request["capture_sha"],
                     "production_admission":"HOLD"})
    records=archive._combine(scope.run,{"review":scope.review,"document":document,"bound":bound},
                             {**raw,"validation-complete.json":complete},{**independent,**additions})
    result=trace._audit_validation_records(records,pin,review=scope.review,document=document,bound=bound)
    require(result["run"]==scope.run,"R4G_R9_TAIL_AUDIT")
    guard()
    require(trace._read_complete_archive(scope.root,0)==(raw,pin)
            and trace._read_complete_archive(scope.observer,0)==(independent,ipin),
            "R4G_R9_TAIL_DRIFT")
    return additions,raw,pin,independent,ipin


def publish(scope,children,document,bound,request,guard):
    from .md08_f5n_r4g_sql import Child
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and process_identity(os.getpid())==scope.lifecycle()["parent"]
            and set(children)=={"monitor","witness"}
            and all(type(child) is Child
                    and child.status==0 and child.pid==scope.lifecycle()["roles"][role]["process"]["pid"]
                    for role,child in children.items()),"R4G_R9_TAIL_PARENT")
    for row in scope.lifecycle()["roles"].values():
        for identity in (row["process"],row["backend"]):
            require(not os.path.lexists("/proc/"+str(identity["pid"])),"R4G_R9_TAIL_RESIDUE")
    require(not os.path.lexists("/proc/"+str(scope.monitor()["monitor"]["pid"])),
            "R4G_R10_MONITOR_WORKER_RESIDUE")
    guard()
    additions,raw,pin,independent,ipin=prepare(scope,document,bound,request,guard)
    originals={name:read_record(scope.observer,name) for name in independent}
    require(all(originals[n][0]==data for n,data in independent.items()),"R4G_R9_TAIL_DRIFT")
    for name in NAMES:
        guard();ops.once(scope.observer/name,additions[name])
    guard()
    expected={**independent,**additions}
    require(trace._read_complete_archive(scope.observer,0)[0]==expected
            and trace._read_complete_archive(scope.root,0)==(raw,pin)
            and all(read_record(scope.observer,n)==record for n,record in originals.items()),
            "R4G_R9_TAIL_DRIFT")
    # Repeat the complete existing independent audit with actual published
    # originals; no acceptance based only on a successful fsync or ACK.
    complete=encode({"purpose":v.PURPOSE,"run":scope.run,"capture_sha":request["capture_sha"],
                     "production_admission":"HOLD"})
    result=archive.verify_precompletion(scope.run,scope.root,complete,scope.review,document,bound,guard)
    require(result["run"]==scope.run,"R4G_R9_TAIL_AUDIT")
    return {name:ops.digest(additions[name]) for name in NAMES}


def serve(owner,listener,document,bound,handoff_bind=None):
    scope=owner.scope
    require(owner.used is True and owner.completed is True,"R4G_R9_TAIL_BEFORE_LIFECYCLE")
    with scope.accept(listener,"archive",scope.runner()) as channel:
        from .md08_f5n_r4g_coordinator import supervised_recv, supervised_send, parent_final_sessions
        request=supervised_recv(channel,scope.guard)
        require(type(request) is dict and set(request)=={"run","review","capture_sha","wall_end","mono_end"}
                and request["run"]==scope.run and request["review"]==scope.review_sha
                and ops.hex64(request["capture_sha"]) and completion._time(request["wall_end"])
                and completion._time(request["mono_end"]),"R4G_R9_TAIL_REQUEST")
        from .md08_f5n_r4g_terminal import INTENT
        intent=json.loads(v._read(scope.root/INTENT,65536))
        require(request["wall_end"]<=min(scope.wall_end,intent["wall_end"])
                and request["mono_end"]<=min(scope.end,intent["mono_end"]),"R4G_R9_TAIL_WINDOW")
        def guard():
            return min(scope.guard(),sup.check._remaining(request["mono_end"],request["wall_end"]))
        # The live parent path seals sessions only after the runner has closed
        # them and requested the archive. Older supervisor entries omit this.
        if handoff_bind is not None:
            from .md08_f5n_r4g_machine import (bind_session_handoff, publish_session_final,
                                               publish_session_originals, SESSION_FINAL)
            require(type(handoff_bind) is tuple and len(handoff_bind)==2
                    and SESSION_FINAL.get() is not None,"R4G_R12_SESSION_UNKNOWN")
            bind_session_handoff(scope.manifest,handoff_bind[0],handoff_bind[1])
            from .md08_f5n_r4g_coordinator import PARENT_SUPERVISION, close_owned_ro
            state=PARENT_SUPERVISION.get()
            observer=None if state is None else state.get("session_admin")
            observer_pid=None if state is None else state.get("session_admin_pid")
            if observer is not None:
                close_owned_ro(observer,observer_pid,guard)
                state["session_admin"]=None
                state["session_admin_pid"]=None
            parent_final_sessions(scope.manifest,scope.review,scope.root,scope.wall_end,scope.end)
            published=publish_session_final(scope.manifest)
            publish_session_originals(scope.manifest,scope.observer)
            require(type(published) is dict,"R4G_R12_SESSION_UNKNOWN")
        result=publish(scope,owner.children,document,bound,request,guard)
        guard();supervised_send(channel,{"request":ops.digest(encode(request)),"records":result},guard)
        guard()
        return result


def request(manifest,review,capture_sha,end,wall_end):
    scope=sup.Scope(manifest,review,end,wall_end)
    require(process_identity(os.getpid())==scope.runner(),"R4G_R9_TAIL_RUNNER")
    req={"run":scope.run,"review":scope.review_sha,"capture_sha":capture_sha,
         "wall_end":wall_end,"mono_end":end}
    path=sup.socket_path("archive");identity=sup.socket_identity(path)
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
        sock.settimeout(scope.guard());sock.connect(str(path))
        require(sup.peer_identity(sock)==scope.lifecycle()["parent"],"R4G_R9_TAIL_PEER")
        d._send(sock,req,scope.guard)
        ack=d._recv(sock,scope.guard)
        expected={n:ops.digest(v._read(scope.observer/n,65536)) for n in NAMES}
        require(ack=={"request":ops.digest(encode(req)),"records":expected}
                and sup.socket_identity(path)==identity,"R4G_R9_TAIL_ACK")
        scope.guard()
        return expected
