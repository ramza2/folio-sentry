"""New-run fault source chain; no fabricated fault from a scenario label.

SQL child records a real driver return before withholding the response.
Runner records its actual trace failure. The independent existing monitor
corroborates the durable XID and backend absence before final publication.
No new TCP/session, approval or historical evidence write.
"""
import json
import os
import time
from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_trace as trace
from . import md08_f5n_r4g_checker as check, md08_f5n_transition as n
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from .md08_f5n_ownership import read_record

SCOPE="F5N_R4G_R9_FAULT_ORIGINAL_V1"


def path(run,kind):
    require(ops.hex64(run) and kind in ("dispatch","event","observation"),"R4G_R9_FAULT_SCOPE")
    return v.ROOT/("fault-"+kind+"-"+run+".json")


def enabled(manifest):
    # Legacy offline primitive tests have no handoff. New real validation
    # must have it; do not reinterpret historical receipts as R9 evidence.
    run=manifest.get("run")
    return ops.hex64(run) and os.path.lexists(v.ROOT/("role-handoff-"+run+".json"))


def record_dispatch(manifest,seen,operation,request_end,guard):
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and enabled(manifest),"R4G_R9_FAULT_OFF")
    scenario=manifest["scenario"]
    require((scenario,operation) in (("forward_timeout_inverse_verified","execute"),
                                     ("commit_uncertain_inverse_verified","commit")),
            "R4G_R9_FAULT_DISPATCH")
    guard()
    wall,mono=trace.pair()
    require(wall<request_end[0] and mono<request_end[1],"R4G_R9_FAULT_DISPATCH_LATE")
    value={"scope":SCOPE,"run":manifest["run"],"scenario":scenario,"pid":seen["pid"],
           "operation":operation,"wall":wall,"mono":mono,"wall_end":request_end[0],
           "mono_end":request_end[1],"production_admission":"HOLD"}
    ops.once(path(manifest["run"],"dispatch"),encode(value))
    guard()


def record_event(manifest,capture,guard):
    require(v.LAB_EXECUTION_READY and enabled(manifest),"R4G_R9_FAULT_OFF")
    event=capture.fault
    require(type(event) is dict,"R4G_R9_FAULT_EVENT")
    guard()
    value={"scope":SCOPE,"run":manifest["run"],"event":event,"production_admission":"HOLD"}
    ops.once(path(manifest["run"],"event"),encode(value))
    guard()


def _read(run,kind):
    p=path(run,kind)
    raw,sig=read_record(p.parent,p.name)
    obj=json.loads(raw)
    require(type(obj) is dict and encode(obj)==raw and obj["scope"]==SCOPE
            and obj["run"]==run and obj["production_admission"]=="HOLD","R4G_R9_FAULT_ORIGINAL")
    return obj,(raw,sig)


def verify_event(dispatch,event,scenario,pid):
    require(set(dispatch)=={"scope","run","scenario","pid","operation","wall","mono","wall_end",
                           "mono_end","production_admission"} and dispatch["scenario"]==scenario
            and dispatch["pid"]==pid and set(event)=={"operation","fully_dispatched_commit","timeout",
                           "acl_commit","wall","mono"} and event["operation"]==dispatch["operation"]
            and all(type(event[k]) is bool for k in ("fully_dispatched_commit","timeout","acl_commit"))
            and all(type(x) in (int,float) and __import__("math").isfinite(x) for x in
                    (dispatch["wall"],dispatch["mono"],dispatch["wall_end"],dispatch["mono_end"],
                     event["wall"],event["mono"]))
            and dispatch["wall"]<=event["wall"] and dispatch["mono"]<=event["mono"]
            and dispatch["wall"]<dispatch["wall_end"] and dispatch["mono"]<dispatch["mono_end"],
            "R4G_R9_FAULT_RELATION")
    if scenario=="commit_uncertain_inverse_verified":
        require(event["operation"]=="commit" and event["fully_dispatched_commit"] is True
                and event["acl_commit"] is True,"R4G_R9_FAULT_COMMIT")
        return "committed"
    require(scenario=="forward_timeout_inverse_verified" and event["operation"]=="execute"
            and event["fully_dispatched_commit"] is False and event["timeout"] is True
            and event["acl_commit"] is False
            and (event["wall"]>=dispatch["wall_end"] or event["mono"]>=dispatch["mono_end"]),
            "R4G_R9_FAULT_TIMEOUT")
    return "aborted"


def observe(manifest,review,db,pid,absence,guard):
    """Called by the preexisting independent monitor after real PID absence."""
    run=manifest["run"]; scenario=manifest["scenario"]
    require(v.LAB_EXECUTION_READY and enabled(manifest),"R4G_R9_FAULT_OFF")
    if scenario=="forward_verified":
        require(not any(os.path.lexists(path(run,k)) for k in ("dispatch","event","observation")),
                "R4G_R9_UNEXPECTED_FAULT")
        event=None; originals={}; xid=None; status=None
    else:
        dispatch,ds=_read(run,"dispatch");wrapper,es=_read(run,"event")
        require(set(wrapper)=={"scope","run","event","production_admission"},"R4G_R9_FAULT_EVENT")
        event=wrapper["event"]; status=verify_event(dispatch,event,scenario,pid)
        root=v.ROOT/("run-"+run)
        intent_raw,intent_sig=read_record(root,n.ACL_INTENT)
        intent=json.loads(intent_raw)
        require(encode(intent)==intent_raw and intent["review_sha"]==run
                and intent["sql_generation"]==review["sql_generation"],"R4G_R9_FAULT_XID")
        xid=n.xid8(intent["xid"])
        require(check._query(db,"SELECT pg_xact_status(%s::xid8)",guard,(xid,))==(status,),
                "R4G_R9_FAULT_XACT_STATUS")
        require(_read(run,"dispatch")[1]==ds and _read(run,"event")[1]==es
                and read_record(root,n.ACL_INTENT)==(intent_raw,intent_sig),"R4G_R9_FAULT_DRIFT")
        originals={"dispatch":ops.digest(ds[0]),"event":ops.digest(es[0]),
                   "intent":ops.digest(intent_raw)}
    require(absence["pid"]==pid and absence["monitor_pid"]==check._admin(db,review,guard)
            and check._query(db,check.ABSENT_SQL,guard,(pid,))==(True,),"R4G_R9_FAULT_ABSENCE")
    guard()
    value={"scope":SCOPE,"run":run,"scenario":scenario,"event":event,"originals":originals,
           "xid":xid,"status":status,"absence_sha":ops.digest(encode(absence)),
           "monitor_pid":absence["monitor_pid"],"production_admission":"HOLD"}
    ops.once(path(run,"observation"),encode(value))
    require(_read(run,"observation")[0]==value,"R4G_R9_FAULT_OBSERVATION_DRIFT")
    guard()
    return value


def original(manifest,candidate,absence):
    run=manifest["run"]; value,record=_read(run,"observation")
    require(set(value)=={"scope","run","scenario","event","originals","xid","status",
            "absence_sha","monitor_pid","production_admission"} and value["scenario"]==candidate["scenario"]
            and value["absence_sha"]==ops.digest(encode(absence))
            and value["monitor_pid"]==absence["monitor_pid"],"R4G_R9_FAULT_OBSERVATION")
    if candidate["scenario"]=="forward_verified":
        require(value["event"] is None and value["originals"]=={} and value["xid"] is None
                and value["status"] is None,"R4G_R9_UNEXPECTED_FAULT")
    else:
        dispatch,ds=_read(run,"dispatch");wrapper,es=_read(run,"event")
        root=v.ROOT/("run-"+run)
        intent_raw,_=read_record(root,n.ACL_INTENT)
        require(value["originals"]=={"dispatch":ops.digest(ds[0]),"event":ops.digest(es[0]),
                   "intent":ops.digest(intent_raw)} and wrapper["event"]==value["event"]
                and json.loads(intent_raw)["xid"]==value["xid"]
                and verify_event(dispatch,value["event"],candidate["scenario"],absence["pid"])==value["status"]
                and value["event"]["wall"]==candidate["wall"]["forward_work_end"]
                and value["event"]["mono"]==candidate["mono"]["forward_work_end"],
                "R4G_R9_FAULT_OBSERVATION_DRIFT")
    require(_read(run,"observation")[1]==record,"R4G_R9_FAULT_OBSERVATION_DRIFT")
    return value,record


def archive_material(manifest,candidate,absence):
    observation,record=original(manifest,candidate,absence)
    entries={}
    if candidate["scenario"]!="forward_verified":
        for kind in ("dispatch","event"):
            entries[kind]=_read(manifest["run"],kind)[0]
    return {"observation":observation,"sources":entries,"production_admission":"HOLD"}


def validate_archived(material,candidate,absence,records):
    """Verify archived original chain without consulting deleted live files."""
    require(type(material) is dict and set(material)=={"observation","sources","production_admission"}
            and material["production_admission"]=="HOLD","R4G_R9_ARCHIVED_FAULT")
    value=material["observation"]
    require(set(value)=={"scope","run","scenario","event","originals","xid","status",
            "absence_sha","monitor_pid","production_admission"} and value["scope"]==SCOPE
            and value["run"]==candidate["run"] and value["production_admission"]=="HOLD"
            and value["scenario"]==candidate["scenario"] and value["absence_sha"]==ops.digest(encode(absence))
            and value["monitor_pid"]==absence["monitor_pid"]
            and json.loads(records["fault.json"])["event"]==value["event"],"R4G_R9_ARCHIVED_FAULT_BINDING")
    sources=material["sources"]
    if candidate["scenario"]=="forward_verified":
        require(sources=={} and value["event"] is None and value["originals"]=={}
                and value["status"] is None and value["xid"] is None,"R4G_R9_ARCHIVED_FAULT_UNEXPECTED")
    else:
        require(set(sources)=={"dispatch","event"} and all(
            s["scope"]==SCOPE and s["run"]==candidate["run"] and s["production_admission"]=="HOLD"
            for s in sources.values()),"R4G_R9_ARCHIVED_FAULT_SOURCE")
        dispatch,wrapper=sources["dispatch"],sources["event"]
        require(set(wrapper)=={"scope","run","event","production_admission"}
                and wrapper["event"]==value["event"]
                and value["originals"]=={"dispatch":ops.digest(encode(dispatch)),
                "event":ops.digest(encode(wrapper)),"intent":ops.digest(records[n.ACL_INTENT])}
                and value["xid"]==json.loads(records[n.ACL_INTENT])["xid"]
                and value["status"]==verify_event(dispatch,value["event"],candidate["scenario"],absence["pid"])
                and value["event"]["wall"]==candidate["wall"]["forward_work_end"]
                and value["event"]["mono"]==candidate["mono"]["forward_work_end"],
                "R4G_R9_ARCHIVED_FAULT_DRIFT")
        if candidate["scenario"]=="commit_uncertain_inverse_verified":
            committed=json.loads(records["pg-commit-observation.json"])
            require(committed["xid"]==value["xid"] and committed["status"]==value["status"],
                    "R4G_R9_ARCHIVED_COMMIT_WITNESS")
    return True
