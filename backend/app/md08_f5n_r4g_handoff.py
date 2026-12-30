"""Independent lab-only dynamic role handoff.

The static launch review binds the *parent*, manifest and candidate runtime
before child startup. Actual live child and backend identities are then
observed by the parent and bound to the freshly derived review. This is a
validation-control publication, not an approval, production pin, or launcher.
No process, database, namespace or listener is created here.
"""
import json
import os
import time
from pathlib import Path

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_checker as check, md08_f5n_r4g_lab as lab
from . import md08_f5n_r4g_supervisor as sup, md08_f5n_r4g_validation as v
from .md08_f5d_evidence import encode
from .md08_f5d_transition import Hold, require
from .md08_f5n_authority import process_identity, validate_process_identity
from .md08_f5n_r4g_sql import Child

NAMES=("runner-review","lifecycle-review","monitor-review","witness-review")
PURPOSE="F5N_R4G_ISOLATED_LAUNCH_HANDOFF_V1"


def exact_child(child, parent):
    require(type(child) is Child and child.pid!=parent["pid"] and child.poll() is None,
            "R4G_R9_OWNED_CHILD")
    first=process_identity(child.pid)
    verify_parent(first,parent)
    require(child.poll() is None,"R4G_R9_CHILD_EXIT")
    return first


def verify_parent(child,parent):
    # /proc status is kernel-provided; corroborate both ends of the edge.
    status=Path("/proc")/str(child["pid"])/"status"
    values=[line.split(":",1)[1].strip() for line in status.read_text().splitlines()
            if line.startswith("PPid:")]
    require(values==[str(parent["pid"])] and process_identity(child["pid"])==child
            and process_identity(parent["pid"])==parent,"R4G_R9_CHILD_PARENT")


def control_values(run,manifest_pin,review, parent,runner,supervisor,worker,witness,
                   monitor_backend,witness_backend,witness_born):
    ids=(parent,runner,supervisor,worker,witness,monitor_backend,witness_backend)
    for value in ids:validate_process_identity(value)
    require(len({x["pid"] for x in ids})==len(ids) and len({x["boot"] for x in ids})==1,
            "R4G_R9_ROLE_ALIAS")
    require(sup.completion._time(witness_born) and witness_born<time.time()
            and review["approval"] is None and ops.hex64(run) and ops.hex64(manifest_pin),
            "R4G_R9_ROLE_BINDING")
    common={"run":run,"manifest_sha":manifest_pin,"review_sha":ops.digest(encode(review)),
            "production_admission":"HOLD"}
    return {
        "runner-review":{**common,"runner":runner},
        "lifecycle-review":{**common,"parent":parent,"roles":{
            "monitor":{"process":supervisor,"backend":monitor_backend},
            "witness":{"process":witness,"backend":witness_backend}}},
        "monitor-review":{**common,"monitor":worker,"backend_pid":monitor_backend["pid"]},
        "witness-review":{"run":run,"cluster":review["cluster"],"generation":review["sql_generation"],
            "process":witness,"backend_pid":witness_backend["pid"],"born":witness_born,
            "production_admission":"HOLD"}}


def process_ppid(pid):
    status=Path("/proc")/str(pid)/"status"
    values=[line.split(":",1)[1].strip() for line in status.read_text().splitlines()
            if line.startswith("PPid:")]
    require(len(values)==1 and values[0].isdigit() and int(values[0])>0,"R4G_R12_LAUNCH_PPID")
    return int(values[0])


def launch_authority(manifest,pin,parent):
    """No authority can be self-issued by the runner or a later child.

    The independent review pins the stable launcher identity. A later
    `_bounded_work` child PID cannot be known in advance and is bound only
    by kernel parent observation.
    """
    validate_process_identity(parent)
    path=v.ROOT/("launch-review-"+manifest["run"]+".json")
    original=sup.control_snapshot(path,v)
    authority=json.loads(original[0])
    require(encode(authority)==original[0] and ops.digest(original[0])==original[1]
            and authority=={"purpose":PURPOSE,"run":manifest["run"],"manifest_sha":pin,
            "parent":parent,"initial_state_sha":manifest["initial_state_sha"],
            "production_admission":"HOLD"},"R4G_R9_LAUNCH_AUTHORITY")
    return path,original


def bind_owned_launch_child(manifest,pin):
    """Bind the pre-pinned launcher to this owned fork child by kernel PPid."""
    child=process_identity(os.getpid())
    launcher=process_identity(os.getppid())
    path,original=launch_authority(manifest,pin,launcher)
    require(process_ppid(child["pid"])==launcher["pid"]
            and process_identity(launcher["pid"])==launcher
            and process_identity(child["pid"])==child,"R4G_R12_LAUNCH_CHILD")
    return launcher,child,path,original


def bind_role_parent(manifest,pin,role_parent):
    """Runner/children observe the role parent and its kernel launcher."""
    validate_process_identity(role_parent)
    require(process_identity(role_parent["pid"])==role_parent,"R4G_R12_LAUNCH_PARENT_DRIFT")
    launcher=process_identity(process_ppid(role_parent["pid"]))
    path,original=launch_authority(manifest,pin,launcher)
    require(process_ppid(role_parent["pid"])==launcher["pid"],"R4G_R12_LAUNCH_CHILD")
    return launcher,role_parent,path,original



def publish(manifest,review,document,initial,children,worker,monitor_pid,witness_pid,
            admin,end,wall_end,proof,source):
    """The independent launch parent publishes one set, never the runner.

    children are actual parent-owned Child objects. monitor worker is a live
    child of the supervisor, not a caller-asserted unrelated PID. The
    preexisting read-only local admin corroborates both live backend IDs
    before and after publishing. The parent independently reads the six actual
    linked files and checks the before/after binding, not a runner callback. A partial set remains permanently
    unarmed; consumers require the final exclusive seal.
    """
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and not v.tx.TRANSITION_ENABLED,"R4G_R9_HANDOFF_OFF")
    run=manifest["run"]; parent=process_identity(os.getpid())
    raw=v._read(v.MANIFEST,65536); pin=_root_pin(v.ANCHOR)
    facts=v._guard_manifest(manifest,raw,pin,None)
    launcher,owned,path,original=bind_owned_launch_child(manifest,pin)
    require(owned==parent,"R4G_R12_LAUNCH_CHILD")
    require(type(children) is dict and set(children)=={"runner","monitor","witness"}
            and len({child.pid for child in children.values() if type(child) is Child})==3,
            "R4G_R9_LAUNCH_ROLES")
    lab.verify_initial_binding(manifest,initial,review,document)
    require(wall_end<=min(manifest["expires"],manifest["timer_due"]-600)
            and 0<check._remaining(end,wall_end)<=60,"R4G_R9_LAUNCH_WINDOW")
    from datetime import datetime,timezone
    from . import md08_f5n_ready as ready, md08_f5n_measured as measured
    from . import md08_f5n_r4g_refresh as refresh
    from .md08_c4b_oneshot import snapshot_digest
    require(ready.validate_refresh(encode(proof),document)==proof
            and measured.capture_digests(json.loads(source)["before"])==initial["initial_sources"],
            "R4G_R9_REFRESH_BASELINE")
    digests=measured.refresh_source_digests(source,proof)
    # Re-read the actual linked observation; the parent never accepts the
    # runner's proposed projection digest in lieu of a live snapshot.
    def base_guard():
        v._guard_manifest(manifest,raw,pin,facts)
        require(sup.control_snapshot(path,v)==original and process_identity(os.getpid())==parent
                and process_identity(launcher["pid"])==launcher
                and process_ppid(parent["pid"])==launcher["pid"],
                "R4G_R9_LAUNCH_DRIFT")
        return check._remaining(end,wall_end)
    clock=datetime.now(timezone.utc)
    live,files,_=refresh.capture(digests,clock,base_guard)
    require(snapshot_digest(live)==document["projection"] and
            live.observation_written_at.isoformat()==document["md06_observation"] and
            0<=clock.timestamp()-live.observation_written_at.timestamp()<=5,
            "R4G_R9_REFRESH_LIVE")
    def guard():
        base_guard()
        refresh.md06.verify_identities(refresh.PROJECTION,refresh.SHARED,files,base_guard)
        return base_guard()
    guard()
    # A real driver is required for actual publication. No pretend adapter
    # can turn a review template or claimed PID into independent evidence.
    import psycopg
    require(type(admin) is psycopg.Connection and admin.autocommit and not admin.closed,
            "R4G_R9_HANDOFF_ADMIN")
    def observe():
        guard()
        ids={role:exact_child(child,parent) for role,child in children.items()}
        verify_parent(validate_process_identity(worker),ids["monitor"])
        require(lab.identity(admin,manifest,guard)["generation"]==review["sql_generation"],
                "R4G_R9_HANDOFF_GENERATION")
        apid=check._admin(admin,review,guard)
        require(apid not in (monitor_pid,witness_pid) and monitor_pid!=witness_pid,
                "R4G_R9_BACKEND_ALIAS")
        def backend(pid):
            row=check._query(admin,check.PEER_SQL,guard,(pid,))
            require(len(row)==4 and sup.completion._time(row[0]) and row[0]<time.time()
                    and row[1:]==("folio",None,False),"R4G_R9_LIVE_BACKEND")
            return sup.backend_identity(pid,manifest),row[0]
        mb,mt=backend(monitor_pid);wb,wt=backend(witness_pid)
        guard()
        require(check._admin(admin,review,guard)==apid,"R4G_R9_HANDOFF_ADMIN_DRIFT")
        return control_values(run,pin,review,parent,ids["runner"],ids["monitor"],worker,
                              ids["witness"],mb,wb,wt),mt
    # Reserve only new validation-specific objects. Never reuse an incomplete
    # handoff, even when the existing bytes happen to be identical.
    values,born=observe()
    paths={name:v.ROOT/(name+"-"+run+".json") for name in NAMES}
    if manifest["scenario"]=="commit_uncertain_inverse_verified":
        paths["commit-observer-review"]=v.ROOT/("observer-review-"+run+".json")
    seal=v.ROOT/("role-handoff-"+run+".json")
    claim=v.ROOT/("role-handoff-attempt-"+run+".json")
    require(not any(os.path.lexists(p) for p in [claim,seal,*paths.values(),
                *(p.with_suffix(".sha256") for p in paths.values())]),"R4G_R9_HANDOFF_REPLAY")
    guard();ops.once(claim,encode({"purpose":PURPOSE,"run":run,"production_admission":"HOLD"}))
    published={}
    # Keep the launch-authority path captured by base_guard unchanged.
    for name,control_path in paths.items():
        guard()
        if name=="commit-observer-review":
            value={"run":run,"cluster":manifest["cluster"],"manifest_sha":pin,
                   "runner":values["runner-review"]["runner"],"observer":values["monitor-review"]["monitor"],
                   "backend_pid":monitor_pid,"production_admission":"HOLD"}
        else:value=values[name]
        data=encode(value);digest=ops.digest(data)
        ops.once(control_path,data)
        ops.once(control_path.with_suffix(".sha256"),(digest+"\n").encode("ascii"))
        published[name]=sup.control_snapshot(control_path,v)
        require(published[name][:2]==(data,digest),"R4G_R9_HANDOFF_READBACK")
    require(observe()==(values,born) and all(sup.control_snapshot(paths[n],v)==published[n]
            for n in paths),"R4G_R9_HANDOFF_DRIFT")
    result={"purpose":PURPOSE,"run":run,"manifest_sha":pin,"review_sha":ops.digest(encode(review)),
            "controls":{name:published[name][1] for name in paths},"production_admission":"HOLD"}
    guard();ops.once(seal,encode(result))
    signed=sup._sig(seal.lstat())
    require(v._read(seal,65536)==encode(result) and observe()==(values,born)
            and all(sup.control_snapshot(paths[n],v)==published[n] for n in paths)
            and sup._sig(seal.lstat())==signed,"R4G_R9_HANDOFF_SEAL")
    guard()
    return result


def seal_and_serve(manager,manifest,review,document,initial,worker,monitor_pid,witness_pid,
                   proof,source,lifecycle_listener,archive_listener):
    """Fixed parent path from independent refresh corroboration to archive.

    The manager must already own runner, monitor supervisor and witness,
    before any handoff read. Local read-only admin is acquired and closed
    here, not supplied by the runner. No producer callback or fake receipt.
    The caller's outer manager must still observe the runner's exit and
    completion readback; this function cannot mark a run complete.
    """
    from .md08_f5n_r4g_reap import ParentExecution
    from .md08_f5d_site import _root_pin
    from . import md08_f5n_r4g_trace as trace
    require(type(manager) is ParentExecution and set(manager.children)=={"runner","monitor","witness"},
            "R4G_R11_PARENT_ROLE_SET")
    manager.guard()
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and not v.tx.TRANSITION_ENABLED,"R4G_R9_HANDOFF_OFF")
    raw=v._read(v.MANIFEST,65536);pin=_root_pin(v.ANCHOR)
    facts=v._guard_manifest(manifest,raw,pin,None)
    end,wall=manager.mono_end,manager.wall_end
    with lab.local_admin(manifest,raw,pin,facts,end-d.REAP_SECONDS,wall-d.REAP_SECONDS) as (admin,_,guard,_):
        manager.guard()
        publish(manifest,review,document,initial,manager.children,worker,monitor_pid,witness_pid,
                admin,end-d.REAP_SECONDS,wall-d.REAP_SECONDS,proof,source)
        guard()
    manager.guard()
    bound=trace.validation_binding(review,document,encode(proof))
    scope=sup.Scope(manifest,review,end-d.REAP_SECONDS,wall-d.REAP_SECONDS)
    owner=sup.LifecycleOwner(scope,{k:manager.children[k] for k in ("monitor","witness")})
    owner.serve(lifecycle_listener)
    from .md08_f5n_r4g_tail import serve
    result=serve(owner,archive_listener,document,bound)
    manager.guard()
    return result
