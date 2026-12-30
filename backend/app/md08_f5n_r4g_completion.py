"""R4-G-R7 validation-only closing boundary.

No production anchor or approval is issued here. Runner transcripts are never
independent observations. The monitor's original absence records and the
independent supervisor's terminal process census are mandatory for new SQL
transcripts. Historical archives have their original schema; they are not
upgraded into R7 runtime evidence.
"""
import json
import math
import os
import time
from contextvars import ContextVar
from contextlib import contextmanager

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from .md08_f5n_authority import validate_process_identity
from .md08_f5n_r4g_checker import _remaining

LIFECYCLE = "terminal.lifecycle.json"
SCOPE = "ISOLATED_R7_INDEPENDENT_PROCESS_CLOSURE"
SQL_SCOPE = "ISOLATED_R7_MONITOR_SQL_ABSENCE"
WINDOW = ContextVar("r4g_r7_common_window", default=None)


@contextmanager
def common_window(wall, mono):
    """One parent-selected cap; nested work cannot reset or extend it."""
    require(WINDOW.get() is None and all(type(x) in (int, float) and math.isfinite(x)
                                          for x in (wall, mono)), "R4G_R7_COMMON_WINDOW")
    require(0 < _remaining(mono, wall) <= 60, "R4G_R7_COMMON_WINDOW")
    token = WINDOW.set((wall, mono))
    try:
        yield
    finally:
        WINDOW.reset(token)


def window():
    value = WINDOW.get()
    require(value is not None, "R4G_R7_COMMON_WINDOW")
    _remaining(value[1], value[0])
    return value


def reserve(observed):
    wall, mono = window()
    # Never start forward work unless inverse and final are still reserved.
    return d.Deadline.reserve(wall, mono, observed)


def sql_names(phase):
    require(phase in ("forward", "inverse"), "R4G_R7_PHASE")
    return tuple("sql-"+phase+suffix for suffix in
                 (".intent.json", ".pid.json", ".absence.json", ".root-absence.json"))


def _canonical(raw):
    value = json.loads(raw)
    require(type(value) is dict and encode(value) == raw, "R4G_R7_CANONICAL")
    return value


def _time(x):
    return type(x) in (float, int) and math.isfinite(x) and x > 0


def sql_originals(intent_raw, pid_raw, run, phase):
    intent, pid = _canonical(intent_raw), _canonical(pid_raw)
    require(set(intent) == {"run", "phase", "begun", "production_admission"}
            and intent == {"run":run,"phase":phase,"begun":intent["begun"],"production_admission":"HOLD"}
            and _time(intent["begun"]) and pid == {"run":run,"phase":phase,"pid":pid.get("pid"),
                                                   "production_admission":"HOLD"}
            and type(pid["pid"]) is int and pid["pid"] > 0, "R4G_R7_SQL_ORIGINALS")
    return intent, pid["pid"]


def verify_sql(records, candidate, review, monitor_pid):
    """Check all durable runner records against separate actual PG observations.

    Exact phase set, exact original hashes and one preexisting monitor. SQL
    handoff/cleanup evidence must precede the trace's phase-close timestamp.
    Never treat the runner's 'absence' bit as an independently sampled fact.
    Returns the names to keep in the outer validation inventory only.
    """
    run = candidate["run"]
    phases = ("forward",) if candidate["scenario"] == "forward_verified" else ("forward", "inverse")
    expected = {name for phase in phases for name in sql_names(phase)}
    require({k for k in records if k.startswith("sql-")} == expected, "R4G_R7_SQL_SET")
    pids = set()
    for phase in phases:
        a,b,c,e = sql_names(phase)
        intent, pid = sql_originals(records[a], records[b], run, phase)
        transcript, proof = _canonical(records[c]), _canonical(records[e])
        require(transcript == {"run":run,"phase":phase,"pid":pid,
                    "pid_record":ops.digest(records[b]),"scope":"RUNNER_TRANSCRIPT_NOT_INDEPENDENT_ARCHIVE",
                    "production_admission":"HOLD"}, "R4G_R7_SQL_TRANSCRIPT")
        require(set(proof) == {"scope","run","review_sha","phase","cluster","generation","pid",
                    "monitor_pid","monitor_born","intent_sha","pid_sha","observed","observed_mono",
                    "production_admission"} and proof == {"scope":SQL_SCOPE,"run":run,
                    "review_sha":ops.digest(encode(review)),"phase":phase,"cluster":review["cluster"],
                    "generation":review["sql_generation"],"pid":pid,"monitor_pid":monitor_pid,
                    "monitor_born":proof["monitor_born"],"intent_sha":ops.digest(records[a]),
                    "pid_sha":ops.digest(records[b]),"observed":proof["observed"],
                    "observed_mono":proof["observed_mono"],"production_admission":"HOLD"},
                    "R4G_R7_SQL_PROOF")
        require(pid != monitor_pid and pid not in pids and all(_time(proof[k]) for k in
                    ("monitor_born","observed","observed_mono"))
                and proof["monitor_born"] < intent["begun"] <= proof["observed"]
                <= candidate["wall"][phase+"_closed"]
                and candidate["mono"]["reserved"] <= proof["observed_mono"] <= candidate["mono"][phase+"_closed"],
                "R4G_R7_SQL_PROOF_TIME")
        pids.add(pid)
    return expected


def observe_ledger(manifest, review, db, guard):
    """Independent monitor publishes the pending session-ledger absence receipt."""
    from . import md08_f5n_r4g_validation as v
    from .md08_f5n_r4g_sessions import seal_pending_ledger
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED,
            "R4G_R7_MONITOR_OFF")
    return seal_pending_ledger(manifest["run"], review, db, guard)


def request_ledger_absence(client, machine, wall_end, mono_end):
    """Runner asks the existing monitor to seal the pending ledger."""
    import secrets
    from .md08_f5n_authority import process_identity
    run=machine.manifest["run"]
    require(client.run==run and client.generation==machine.review["sql_generation"]
            and client.cluster==machine.manifest["cluster"] and not client.invalid,
            "R4G_R7_SQL_CLIENT")
    wall=min(wall_end,client.wall_end,getattr(client,"wall_limit",client.wall_end),time.time()+3)
    mono=min(mono_end,client.end,client.limit,time.monotonic()+3)
    def guard():return _remaining(mono,wall)
    req={"op":"ledger-absence","arg":None,"run":run,"cluster":client.cluster,
        "generation":client.generation,"nonce":secrets.token_hex(32),"expires":wall,"mono_end":mono}
    try:
        guard();require(process_identity(client.peer_identity["pid"])==client.peer_identity,"R4G_R7_MONITOR_PEER")
        d._send(client.sock,req,guard)
        response=d._recv(client.sock,guard)
        require(type(response) is dict and set(response)=={"request","row","monitor","worker"}
                and response["request"]==ops.digest(encode(req)) and response["monitor"]==client.peer_identity
                and response["worker"]==client.worker_identity
                and process_identity(client.worker_identity["pid"])==client.worker_identity
                and process_identity(client.peer_identity["pid"])==client.peer_identity
                and type(response["row"]) is list and len(response["row"])==1,"R4G_R7_MONITOR_RESPONSE")
        proof=response["row"][0]
        require(type(proof) is dict and proof.get("monitor_pid")==client.info.backend_pid
                and proof.get("run")==run and proof.get("scope")=="INDEPENDENT_SERVER_PID_ABSENCE"
                and proof.get("production_admission")=="HOLD","R4G_LEDGER_MONITOR")
        guard()
        return proof
    except BaseException:
        client.invalid=True;client.close();raise


def observe_sql(manifest, review, phase, db, guard):
    """Independent monitor process reads originals and queries PG itself.

    Actual publication is gated by the isolated manifest, immutable runtime
    and separately pinned monitor identity. No write to the runner directory.
    """
    from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_lab as lab
    from . import md08_f5n_r4g_checker as check, md08_f5n_r4g_connect as connect
    from .md08_f5n_authority import process_identity
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED,
            "R4G_R7_MONITOR_OFF")
    run = manifest["run"]
    raw = v._read(v.MANIFEST,65536)
    pin = _root_pin(v.ANCHOR)
    facts = v._guard_manifest(manifest,raw,pin,None)
    root = v.ROOT/("run-"+run)
    observer = v.ROOT/("observer-"+run)
    ops.private(observer.lstat(), True)
    require(observer.resolve(strict=True)==observer,"R4G_R7_OBSERVER_DIRECTORY")
    control = v.ROOT/("monitor-review-"+run+".json")
    control_raw = v._read(control,65536)
    control_pin = _root_pin(control.with_suffix(".sha256"))
    control_value = _canonical(control_raw)
    identity = process_identity(os.getpid())
    require(ops.digest(control_raw)==control_pin and control_value=={
        "run":run,"manifest_sha":pin,"review_sha":ops.digest(encode(review)),
        "monitor":identity,"backend_pid":check._driver_pid(db),"production_admission":"HOLD"},
        "R4G_R7_MONITOR_PIN")
    a,b,_,e = sql_names(phase)
    ar,br = v._read(root/a,65536),v._read(root/b,65536)
    intent,pid = sql_originals(ar,br,run,phase)
    guard()
    mpid = check._admin(db,review,guard)
    seen = lab.identity(db,manifest,guard)
    require(seen["generation"]==review["sql_generation"] and seen["pid"]==mpid!=pid,
            "R4G_R7_MONITOR_GENERATION")
    born, = check._query(db,check.MONITOR_SQL,guard)
    require(_time(born) and born<intent["begun"] and
            check._query(db,check.ABSENT_SQL,guard,(pid,))==(True,), "R4G_R7_SQL_SESSION_REMAINS")
    connect._monitor_generation(db,review,guard)
    require(check._admin(db,review,guard)==mpid and v._read(root/a,65536)==ar
            and v._read(root/b,65536)==br and v._read(control,65536)==control_raw
            and _root_pin(control.with_suffix(".sha256"))==control_pin
            and process_identity(os.getpid())==identity,"R4G_R7_SQL_OBSERVATION_DRIFT")
    v._guard_manifest(manifest,raw,pin,facts)
    from .md08_f5n_r4g_trace import pair
    wall,mono = pair()
    receipt={"scope":SQL_SCOPE,"run":run,"review_sha":ops.digest(encode(review)),"phase":phase,
             "cluster":review["cluster"],"generation":review["sql_generation"],"pid":pid,
             "monitor_pid":mpid,"monitor_born":born,"intent_sha":ops.digest(ar),"pid_sha":ops.digest(br),
             "observed":wall,"observed_mono":mono,"production_admission":"HOLD"}
    guard();ops.once(observer/e,encode(receipt))
    require(v._read(observer/e,65536)==encode(receipt),"R4G_R7_SQL_OBSERVATION_READBACK")
    from . import md08_f5n_r4g_fault as fault
    if phase=="forward" and fault.enabled(manifest):
        event=fault.observe(manifest,review,db,pid,receipt,guard)
        if manifest["scenario"]=="commit_uncertain_inverse_verified":
            from .md08_f5n_r4g_observer import publish_monitor_commit
            publish_monitor_commit(manifest,review,db,receipt,event,guard)
    guard()
    return receipt


def verify_lifecycle(raw, terminal, intent, candidate, review):
    """Strict terminal receipt binding; no PID-only/reap-only completion."""
    value = _canonical(raw)
    monitor = terminal["monitor"]
    witness = monitor["witness"]
    require(set(value)=={"scope","run","review_sha","terminal_sha","roles","observed","observed_mono",
                            "production_admission"} and value["scope"]==SCOPE
            and value["run"]==candidate["run"]==intent["run"]
            and value["review_sha"]==ops.digest(encode(review))
            and value["terminal_sha"]==ops.digest(encode(terminal)) and value["production_admission"]=="HOLD"
            and set(value["roles"])=={"monitor","witness"}, "R4G_R7_LIFECYCLE_BINDING")
    roles=value["roles"]
    expected={"monitor":(monitor["monitor"],monitor["closed_backend"]),
              "witness":(witness["witness_process"],witness["witness_pid"])}
    identities=[]
    for role,(process,pid) in expected.items():
        row=roles[role]
        require(set(row)=={"process","backend","exit_code","backend_absent"}
                and validate_process_identity(row["process"])==process
                and validate_process_identity(row["backend"])["pid"]==pid
                and type(row["exit_code"]) is int and row["exit_code"]==0
                and row["backend_absent"] is True,"R4G_R7_LIFECYCLE_ROLE")
        identities.extend((process,row["backend"]))
    require(len({x["pid"] for x in identities})==4 and len({x["boot"] for x in identities})==1,
            "R4G_R7_LIFECYCLE_ALIAS")
    require(_time(value["observed"]) and _time(value["observed_mono"])
            and terminal["observed"]<=value["observed"]<=candidate["wall"]["final"]<intent["wall_end"]
            and terminal["observed_mono"]<=value["observed_mono"]<=candidate["mono"]["final"]<intent["mono_end"],
            "R4G_R7_LIFECYCLE_TIME")
    return value


def serve_lab_monitor(channel,manifest,review,db,end,wall_end,*,supervisor):
    """Lab-only fixed local PG read-only monitor; production serve_monitor
    keeps its original LIVE gate. No production path or caller-selected SQL.
    The separately owned parent must close/reap and obtain the witness proof.
    """
    from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_lab as lab
    from . import md08_f5n_r4g_connect as connect
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and review["approval"] is None,"R4G_R7_MONITOR_OFF")
    raw=v._read(v.MANIFEST,65536);pin=_root_pin(v.ANCHOR)
    facts=v._guard_manifest(manifest,raw,pin,None)
    def guard():
        v._guard_manifest(manifest,raw,pin,facts)
        return _remaining(end,wall_end)
    seen=lab.identity(db,manifest,guard)
    require(seen["generation"]==review["sql_generation"],"R4G_R7_MONITOR_GENERATION")
    req=connect._serve_monitor_loop(channel,review,db,end,wall_end=wall_end,
               supervisor=supervisor,run=manifest["run"],
               sql_absence=lambda phase,left:observe_sql(manifest,review,phase,db,left),
               ledger_absence=lambda left:observe_ledger(manifest,review,db,left),scope_guard=guard)
    require(type(req) is dict and req["op"]=="finish","R4G_R7_MONITOR_CLOSE_UNKNOWN")
    guard()
    return req


def prove_owned_absence(client,machine,phase,wall_end,mono_end):
    """R7 client request: server, not client, generates original absence.
    No reconnect/fallback. The receipt is bound to the independent file.
    """
    import secrets
    from . import md08_f5n_r4g_validation as v
    from .md08_f5n_authority import process_identity
    run=machine.manifest["run"]
    require(client.run==run and client.generation==machine.review["sql_generation"]
            and client.cluster==machine.manifest["cluster"] and not client.invalid,
            "R4G_R7_SQL_CLIENT")
    a,b,_,e=sql_names(phase)
    ar,br=v._read(machine.root/a,65536),v._read(machine.root/b,65536)
    intent,pid=sql_originals(ar,br,run,phase)
    wall=min(wall_end,client.wall_end,getattr(client,"wall_limit",client.wall_end),time.time()+.5)
    mono=min(mono_end,client.end,client.limit,time.monotonic()+.5)
    def guard():return _remaining(mono,wall)
    req={"op":"sql-absence","arg":phase,"run":run,"cluster":client.cluster,
        "generation":client.generation,"nonce":secrets.token_hex(32),"expires":wall,"mono_end":mono}
    try:
        guard();require(process_identity(client.peer_identity["pid"])==client.peer_identity,"R4G_R7_MONITOR_PEER")
        d._send(client.sock,req,guard)
        response=d._recv(client.sock,guard)
        require(type(response) is dict and set(response)=={"request","row","monitor","worker"}
                and response["request"]==ops.digest(encode(req)) and response["monitor"]==client.peer_identity
                and response["worker"]==client.worker_identity
                and process_identity(client.worker_identity["pid"])==client.worker_identity
                and process_identity(client.peer_identity["pid"])==client.peer_identity
                and type(response["row"]) is list and len(response["row"])==1,"R4G_R7_MONITOR_RESPONSE")
        proof=response["row"][0]
        require(type(proof) is dict and set(proof)=={"scope","run","review_sha","phase","cluster","generation","pid",
                    "monitor_pid","monitor_born","intent_sha","pid_sha","observed","observed_mono","production_admission"}
                and proof.get("scope")==SQL_SCOPE and proof.get("run")==run
                and proof.get("phase")==phase and proof.get("pid")==pid
                and proof.get("monitor_pid")==client.info.backend_pid
                and proof.get("review_sha")==ops.digest(encode(machine.review))
                and proof.get("intent_sha")==ops.digest(ar) and proof.get("pid_sha")==ops.digest(br)
                and proof.get("cluster")==client.cluster and proof.get("generation")==client.generation
                and _time(proof.get("observed")) and _time(proof.get("observed_mono"))
                and _time(proof.get("monitor_born")) and proof["monitor_born"]<intent["begun"]<=proof["observed"]<wall
                and proof["observed_mono"]<mono and proof.get("production_admission")=="HOLD",
                "R4G_R7_SQL_PROOF")
        require(v._read(v.ROOT/("observer-"+run)/e,65536)==encode(proof)
                and v._read(machine.root/a,65536)==ar and v._read(machine.root/b,65536)==br,
                "R4G_R7_SQL_OBSERVATION_READBACK")
        guard()
        return True
    except BaseException:
        client.invalid=True;client.close();raise


def backend_identity(pid, manifest):
    """Capture actual PG backend process in the same reviewed PID namespace.
    A PID from a different namespace must never be used for kernel absence.
    """
    from .md08_f5n_authority import process_identity
    require(type(pid) is int and pid>0 and os.readlink(f"/proc/{pid}/ns/pid")==manifest["namespaces"]["pid"]
            and os.readlink("/proc/self/ns/pid")==manifest["namespaces"]["pid"],"R4G_R7_BACKEND_NAMESPACE")
    first=process_identity(pid)
    require(os.readlink(f"/proc/{pid}/ns/pid")==manifest["namespaces"]["pid"]
            and process_identity(pid)==first,"R4G_R7_BACKEND_DRIFT")
    return first


def reap_roles(children, backends, role_processes, guard):
    """Independent parent only: actual waitpid-owned children, zero exit,
    and absent PG backend processes; never kill/retry or infer from EOF.
    Child task must already have explicitly closed its driver connection.
    """
    from .md08_f5n_r4g_sql import Child
    require(set(children)==set(backends)==set(role_processes)=={"monitor","witness"},"R4G_R7_REAP_ROLES")
    result={}
    ids=[]
    for role in ("monitor","witness"):
        child=children[role]; process=validate_process_identity(role_processes[role])
        backend=validate_process_identity(backends[role])
        require(type(child) is Child and child.pid==process["pid"] and child.status is None,
                "R4G_R7_REAP_OWNERSHIP")
        ids.extend((process,backend))
    require(len({x["pid"] for x in ids})==4 and len({x["boot"] for x in ids})==1,
            "R4G_R7_REAP_ALIAS")
    for role in ("monitor","witness"):
        child=children[role]; backend=backends[role]
        require(child.wait(guard())==0,"R4G_R7_CHILD_EXIT")
        guard()
        # A visible PID, including reuse, is conservative HOLD. No new PG
        # connection is opened to check the last observer's closure.
        while True:
            guard()
            try:os.stat(f"/proc/{backend['pid']}")
            except FileNotFoundError:break
            time.sleep(min(.005,guard()))
        result[role]={"process":role_processes[role],"backend":backend,"exit_code":0,"backend_absent":True}
    guard()
    return result


def publish_lifecycle(manifest,review,children,guard):
    """Independently reviewed supervisor completes the last owned roles.

    The original lifecycle review is produced separately BEFORE the run; it
    fixes parent, role and same-PID-namespace PG backend identities. This
    function cannot issue that review, invent process IDs or publish a root
    closure pin. A disconnected or unknown role remains HOLD.
    """
    from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_terminal as terminal
    from .md08_f5n_authority import process_identity
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED
            and review["approval"] is None,"R4G_R7_LIFECYCLE_OFF")
    run=manifest["run"];raw=v._read(v.MANIFEST,65536);pin=_root_pin(v.ANCHOR)
    facts=v._guard_manifest(manifest,raw,pin,None)
    control=v.ROOT/("lifecycle-review-"+run+".json")
    control_raw=v._read(control,65536);control_pin=_root_pin(control.with_suffix(".sha256"))
    value=_canonical(control_raw)
    require(ops.digest(control_raw)==control_pin and set(value)=={"run","manifest_sha","review_sha",
            "parent","roles","production_admission"} and value["run"]==run and value["manifest_sha"]==pin
            and value["review_sha"]==ops.digest(encode(review)) and value["parent"]==process_identity(os.getpid())
            and value["production_admission"]=="HOLD" and set(value["roles"])=={"monitor","witness"},
            "R4G_R7_LIFECYCLE_PIN")
    require(all(type(row) is dict and set(row)=={"process","backend"} for row in value["roles"].values()),
            "R4G_R7_LIFECYCLE_ROLES")
    roles={k:row["process"] for k,row in value["roles"].items()}
    backends={k:row["backend"] for k,row in value["roles"].items()}
    root=v.ROOT/("run-"+run);observer=v.ROOT/("observer-"+run)
    ops.private(observer.lstat(),True);require(observer.resolve(strict=True)==observer,"R4G_R7_OBSERVER_DIRECTORY")
    intent_raw=v._read(root/terminal.INTENT,65536);intent=_canonical(intent_raw)
    receipt_raw=v._read(observer/"terminal.root-receipt",65536);receipt=_canonical(receipt_raw)
    terminal.verify_receipt(receipt,intent,backends["monitor"]["pid"],now=time.time(),mono=time.monotonic())
    require(roles["monitor"]==receipt["monitor"]["monitor"] and
            roles["witness"]==receipt["monitor"]["witness"]["witness_process"] and
            backends["witness"]["pid"]==receipt["monitor"]["witness"]["witness_pid"],"R4G_R7_LIFECYCLE_ROLES")
    def left():
        outer=guard()
        require(_time(outer), "R4G_R8_LIFECYCLE_WINDOW")
        return min(outer,_remaining(intent["mono_end"],intent["wall_end"]))
    completed=reap_roles(children,backends,roles,left)
    require(v._read(control,65536)==control_raw and _root_pin(control.with_suffix(".sha256"))==control_pin
            and v._read(root/terminal.INTENT,65536)==intent_raw
            and v._read(observer/"terminal.root-receipt",65536)==receipt_raw,"R4G_R7_LIFECYCLE_DRIFT")
    v._guard_manifest(manifest,raw,pin,facts)
    from .md08_f5n_r4g_trace import pair
    wall,mono=pair()
    result={"scope":SCOPE,"run":run,"review_sha":ops.digest(encode(review)),
            "terminal_sha":ops.digest(receipt_raw),"roles":completed,"observed":wall,
            "observed_mono":mono,"production_admission":"HOLD"}
    left();ops.once(observer/"terminal.lifecycle-review.json",control_raw)
    ops.once(observer/LIFECYCLE,encode(result))
    require(v._read(observer/LIFECYCLE,65536)==encode(result),"R4G_R7_LIFECYCLE_READBACK")
    left()
    return result


def verify_lifecycle_review(raw, receipt, manifest, review):
    value=_canonical(raw)
    require(set(value)=={"run","manifest_sha","review_sha","parent","roles","production_admission"}
            and value["run"]==manifest["run"]==receipt["run"] and value["manifest_sha"]==ops.digest(encode(manifest))
            and value["review_sha"]==ops.digest(encode(review)) and value["production_admission"]=="HOLD"
            and value["roles"]=={k:{x:row[x] for x in ("process","backend")} for k,row in receipt["roles"].items()},
            "R4G_R7_LIFECYCLE_REVIEW")
    parent=validate_process_identity(value["parent"])
    for row in value["roles"].values():
        for identity in row.values():
            require(identity["pid"]!=parent["pid"] and identity["boot"]==parent["boot"],"R4G_R7_LIFECYCLE_PARENT")
    return value


def verify_live_terminal(machine,capture,outcome):
    """Last gate inside the shared engine's final deadline, before result
    publication. Read original observer files, not a claimed success flag.
    The later independent archival audit repeats these checks on exact bytes.
    """
    from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_terminal as terminal
    from . import md08_f5n_prearm as p
    from .md08_f5d_site import _root_pin
    run=machine.manifest["run"];root=machine.root;observer=v.ROOT/("observer-"+run)
    budget=machine.budget
    budget.final_guard()
    scope=machine.manifest["scenario"]
    phase="forward" if scope=="forward_verified" else "inverse"
    require((outcome.status=="PASS_DB_TRANSITION_ONLY" and phase=="forward") or
            (outcome.inverse=="VERIFIED" and phase=="inverse"),"R4G_R7_TERMINAL_OUTCOME")
    originals={}
    def read(directory,name):
        budget.final_guard();data=v._read(directory/name,65536);originals[(directory,name)]=data;return data
    intent=_canonical(read(root,terminal.INTENT));common=_canonical(read(root,p.BUDGET_RECORD))
    receipt=_canonical(read(observer,"terminal.root-receipt"))
    witness_raw=read(observer,"terminal.witness-review.json")
    witness=_canonical(witness_raw)
    witness_path=v.ROOT/("witness-review-"+run+".json")
    require(v._read(witness_path,65536)==witness_raw and _root_pin(witness_path.with_suffix(".sha256"))==ops.digest(witness_raw),
            "R4G_R7_TERMINAL_WITNESS_PIN")
    terminal.verify_witness_review(witness,receipt,expected_pin=ops.digest(witness_raw))
    require(intent==terminal.intent(run,phase,common,outcome,budget,
                                      ops.digest(read(observer,phase+".root-catalog"))),"R4G_R7_TERMINAL_INTENT")
    now,mono=time.time(),time.monotonic()
    terminal.validate_intent(intent,run,phase,common,now=now,mono=mono,
                             expires=budget.final_wall_end,mono_end=budget.final_mono_end)
    mpid=receipt["monitor"]["closed_backend"]
    terminal.verify_receipt(receipt,intent,mpid,now=now,mono=mono)
    require(receipt["monitor"]["finish_request"]["cluster"]==machine.review["cluster"]
            and receipt["monitor"]["finish_request"]["generation"]==machine.review["sql_generation"],"R4G_R7_TERMINAL_GENERATION")
    candidate={"run":run,"scenario":scope,"wall":{**capture.wall,"final":now},
               "mono":{**capture.mono,"final":mono}}
    require(candidate["wall"][phase+"_closed"]<=receipt["observed"] and
            candidate["mono"][phase+"_closed"]<=receipt["observed_mono"],"R4G_R7_TERMINAL_TIME")
    records={}
    for step in (("forward",) if phase=="forward" else ("forward","inverse")):
        for name in sql_names(step):
            records[name]=read(observer if name.endswith(".root-absence.json") else root,name)
    verify_sql(records,candidate,machine.review,mpid)
    lifecycle=verify_lifecycle(read(observer,LIFECYCLE),receipt,intent,candidate,machine.review)
    lifecycle_raw=read(observer,"terminal.lifecycle-review.json")
    control=v.ROOT/("lifecycle-review-"+run+".json")
    require(v._read(control,65536)==lifecycle_raw and _root_pin(control.with_suffix(".sha256"))==ops.digest(lifecycle_raw),
            "R4G_R7_LIFECYCLE_REVIEW_PIN")
    verify_lifecycle_review(lifecycle_raw,lifecycle,machine.manifest,machine.review)
    for (directory,name),data in originals.items():
        budget.final_guard();require(v._read(directory/name,65536)==data,"R4G_R7_TERMINAL_DRIFT")
    budget.final_guard()
