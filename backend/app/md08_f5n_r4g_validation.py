"""Separate validation-only execution boundary, never a production entrypoint.

Uses the shared R7 orchestration in a separately, independently provisioned
isolated runtime. Does not install/start a lab, issue any approval, construct
credentials, or load/produce production timing/refresh anchors. No CLI override.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from . import md08_f5n_deadline as d, md08_f5n_transition as n
from . import md08_f5n_prearm as p, md08_f5n_r4g_trace as trace
from . import md08_f5d_ops as ops, md08_f5d_site as site
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from . import md08_f5d_transition as tx

ROOT = Path("/var/lib/folio-sentry/f5n-r4g-validation")
RUNTIME = Path("/opt/folio-sentry/f5n-r4g-validation")
ANCHOR = Path("/etc/folio-sentry/f5n-r4g-validation.sha256")
MANIFEST = ROOT/"review.json"
PROVIDER = Path(__file__).with_name("md08_f5n_r4g_lab.py").resolve()
SOCKET = Path("/run/f5n-r4g-validation/pg/.s.PGSQL.55432")
PURPOSE = "F5N_R4G_ISOLATED_VALIDATION_ONLY_V1"
RUN_LOCK = ContextVar("r4g_r12_run_lock", default=None)
RUN_LOCK_MARKER = encode({"purpose":"F5N_R4G_RUN_LOCK_V1","production_admission":"HOLD"})
# Full isolated ownership/config/SQL orchestration is not yet concrete.
# Do not invoke an arbitrary provider against even a provisioned lab.
LAB_EXECUTION_READY = False
SCENARIOS = {"forward_verified","forward_timeout_inverse_verified","commit_uncertain_inverse_verified"}
NAMESPACES = ("mnt","net","pid","user")
FORBIDDEN = (Path("/home/ramza"),Path("/run/docker.sock"),Path("/var/run/docker.sock"),
             Path("/var/lib/docker"),Path("/run/md08-progress"),n.ANCHOR,p.ANCHOR,Path("/opt/folio-sentry/f5n-db-runtime"),
             Path("/etc/folio-sentry/f5n-db-r7-timing.sha256"),Path("/etc/folio-sentry/f5n-db-r7-refresh.sha256"))
FIELDS = {"purpose","run","scenario","expires","runtime_tree","provider_sha","namespaces",
          "host_namespaces","mount_sha","cluster","candidate_history","acl_program",
          "initial_state_sha","timer_checked","timer_due","timer_margin_seconds","production_admission"}


def _read(path, cap):
    require(path.resolve(strict=True)==path,"R4G_VALIDATION_PATH")
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_NOATIME|os.O_CLOEXEC)
    try:
        st=os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid==0 and st.st_nlink==1
                and not st.st_mode&0o022 and 0<st.st_size<=cap,"R4G_VALIDATION_FILE")
        with os.fdopen(os.dup(fd),"rb") as stream:
            raw=stream.read(cap+1)
        require(len(raw)==st.st_size and p._sig(st)==p._sig(os.fstat(fd))==p._sig(path.lstat()),
                "R4G_VALIDATION_FILE_DRIFT")
        return raw
    finally:os.close(fd)


def _kernel_facts():
    # Kernel namespace/mount facts, not caller-provided flags. Only loopback
    # is allowed; a dedicated local PG socket is the sole intended DB route.
    namespaces={key:os.readlink("/proc/self/ns/"+key) for key in NAMESPACES}
    status=Path("/proc/self/status").read_text()
    caps={k:v.strip() for line in status.splitlines() if ":" in line
          for k,v in [line.split(":",1)]}
    require(all(int(caps[k],16)==0 for k in ("CapInh","CapPrm","CapEff","CapBnd","CapAmb"))
            and caps["NoNewPrivs"]=="1","R4G_VALIDATION_CAPABILITIES")
    require(set(os.listdir("/sys/class/net"))=={"lo"},"R4G_VALIDATION_NETWORK")
    mount=Path("/proc/self/mountinfo").read_bytes()
    require(0<len(mount)<=1048576,"R4G_VALIDATION_MOUNT_CAP")
    require(not any(os.path.lexists(x) for x in FORBIDDEN),"R4G_VALIDATION_PRODUCTION_PATH")
    socket=SOCKET.lstat()
    require(SOCKET.resolve(strict=True)==SOCKET and stat.S_ISSOCK(socket.st_mode)
            and socket.st_uid==70,"R4G_VALIDATION_SOCKET")
    return namespaces,ops.digest(mount),(socket.st_dev,socket.st_ino,socket.st_uid)


def validate_manifest(value, now):
    require(type(value) is dict and set(value)==FIELDS and value["purpose"]==PURPOSE
            and value["production_admission"]=="HOLD" and value["scenario"] in SCENARIOS,
            "R4G_VALIDATION_SCOPE")
    require(all(ops.hex64(value[x]) for x in ("run","runtime_tree","provider_sha","mount_sha",
                "candidate_history","acl_program","initial_state_sha"))
            and value["candidate_history"]==p.CANDIDATE_HISTORY
            and value["acl_program"]==p.sql_program_pin(),"R4G_VALIDATION_PINS")
    require(type(value["expires"]) is int and 60<value["expires"]-now<=600
            and type(value["timer_margin_seconds"]) is int and value["timer_margin_seconds"]>=600
            and type(value["timer_checked"]) is int and type(value["timer_due"]) is int
            and 0<=now-value["timer_checked"]<=5
            and value["timer_due"]-value["timer_checked"]==value["timer_margin_seconds"]
            and value["timer_due"]-now>=600,
            "R4G_VALIDATION_WINDOW")
    require(type(value["cluster"]) is str and re.fullmatch("[1-9][0-9]{0,19}",value["cluster"]) is not None,
            "R4G_VALIDATION_CLUSTER")
    for name in ("namespaces","host_namespaces"):
        require(type(value[name]) is dict and set(value[name])==set(NAMESPACES)
                and all(type(v) is str and re.fullmatch(k+r":\[[0-9]+\]",v)
                        for k,v in value[name].items()),"R4G_VALIDATION_NAMESPACE")
    require(all(value["namespaces"][k]!=value["host_namespaces"][k] for k in NAMESPACES),
            "R4G_VALIDATION_HOST_NAMESPACE")
    return value


def _guard_manifest(value, raw, pin, initial):
    require(ops.ENABLED is False and not d.LIVE_ENABLED and not n.tx.TRANSITION_ENABLED
            and os.geteuid()==0 and sys.flags.isolated==1 and sys.dont_write_bytecode
            and Path(sys.prefix)==RUNTIME/"venv" and Path(__file__).resolve().is_relative_to(RUNTIME)
            and not any(k.startswith("PG") for k in os.environ),"R4G_VALIDATION_OFF_OR_RUNTIME")
    require(site._root_pin(ANCHOR)==pin and _read(MANIFEST,65536)==raw
            and ops.digest(raw)==pin and encode(value)==raw,"R4G_VALIDATION_REVIEW_DRIFT")
    require(time.time()<value["expires"] and value["timer_due"]-time.time()>=600,
            "R4G_VALIDATION_EXPIRED")
    facts=_kernel_facts()
    require(facts[0]==value["namespaces"] and facts[1]==value["mount_sha"]
            and (initial is None or initial==facts),"R4G_VALIDATION_BOUNDARY_DRIFT")
    return facts


def _verify_provider(value):
    require(bool(os.statvfs(RUNTIME).f_flag & os.ST_RDONLY), "R4G_VALIDATION_RUNTIME_RO")
    require(p.immutable_tree(RUNTIME)==value["runtime_tree"]
            and ops.digest(_read(PROVIDER,1048576))==value["provider_sha"],
            "R4G_VALIDATION_PROVIDER_PIN")


def _load_provider(value):
    _verify_provider(value)
    # Only repository-owned module, from this exact immutable staged tree.
    from . import md08_f5n_r4g_lab as module
    require(Path(module.__file__).resolve()==PROVIDER and PROVIDER.is_relative_to(RUNTIME),
            "R4G_VALIDATION_PROVIDER")
    require(callable(getattr(module,"build",None)),"R4G_VALIDATION_PROVIDER")
    return module


def _attempt(machine, manifest):
    from .md08_f5n_r4g_completion import window
    wall,mono=window()
    require(machine.budget.wall_end<=wall and machine.budget.monotonic_end<=mono,
            "R4G_R7_COMMON_WINDOW")
    ops.once(machine.root/n.ATTEMPT,encode({"purpose":PURPOSE,"run":manifest["run"],
             "scenario":manifest["scenario"],"production_admission":"HOLD"}))


def _fixed_lab_provider(provider):
    from types import ModuleType
    return (type(provider) is ModuleType and getattr(provider,"__file__",None) is not None
            and Path(provider.__file__).resolve()==PROVIDER)


def _worker(value, raw, pin, facts, run_dir):
    provider=_load_provider(value)
    if LAB_EXECUTION_READY and _fixed_lab_provider(provider):
        from .md08_f5n_r4g_coordinator import parent_run
        return parent_run(value,raw,pin,facts,run_dir)
    from .md08_f5n_r4g_lifetime import owned
    with owned() as lifetime:
        return _worker_owned(value,raw,pin,facts,run_dir,lifetime)


def _worker_owned(value, raw, pin, facts, run_dir, lifetime):
    """The provider supplies the concrete isolated PG17 boundary, not clocks
    or results. Its immutable independently reviewed code is required to use
    real R7 ownership/SQL/session/checker primitives. Physical provisioning
    and equivalence to production are separate evidence, never assumed here.
    """
    def guard():
        _guard_manifest(value,raw,pin,facts)
        lifetime.verify()
    guard()
    provider = _load_provider(value)
    guard()

    with trace.collect() as capture:
        clock=capture.refresh_clock()
        from .md08_f5n_independent import worker_phase_deadline, _PHASE_UPDATE
        supervised=_PHASE_UPDATE.get() is not None
        if supervised:
            worker_phase_deadline("refresh",capture.wall["refresh"]+d.ARM_AGE_SECONDS,
                                  capture.mono["refresh"]+d.ARM_AGE_SECONDS)
        # Fixed signature. No approval/production path or timing pin input.
        lab=provider.build(run_dir,SOCKET,value,clock)
        # The outer lifetime already owns registered acquisitions. Even if
        # build fails, its scope unwinds; unresolved external ownership is HOLD.
        primary=None
        closed=False
        def close_once():
            nonlocal closed
            require(not closed,"R4G_R7_CLOSE_REENTRY")
            closed=True  # unknown close outcome is not retryable
            try:
                lab.close()
                require(lab.residual_sessions_absent() is True,"R4G_VALIDATION_RESIDUE")
            finally:
                lifetime.close_actors()
        try:
            machine,boundary=lab.machine,lab.boundary
            require(type(machine) is not n.TransitionMachine and not isinstance(machine,n.TransitionMachine)
                    and not isinstance(boundary,n.TransitionSite) and machine.root==run_dir
                    and boundary.machine is machine and machine.review_sha==value["run"]
                    and machine.review.get("approval") is None
                    and getattr(machine,"independent_sql",False) is True
                    and machine.manifest==value,"R4G_VALIDATION_MACHINE")
            # The executable worker must not adopt the historical primitive
            # fixtures as an R9 provider. Before any transition, insist on a
            # run-owned live source fence and independently sealed role set.
            from .md08_f5n_r4g_fault import enabled
            from .md08_f5n_r4g_completion import window
            from .md08_f5n_r4g_supervisor import Scope
            require(bool(lifetime.checks) and enabled(value),"R4G_R9_PROVIDER_HANDOFF_REQUIRED")
            handoff_wall,handoff_mono=window()
            role_scope=Scope(value,machine.review,handoff_mono,handoff_wall)
            role_scope.guard()
            before,after,document,proof,source=lab.refresh_material
            require(document["runtime_tree"]==value["runtime_tree"]
                    and document["candidate_history"]==value["candidate_history"]
                    and document["acl_program"]==value["acl_program"],"R4G_VALIDATION_SOURCE_BINDING")
            capture.bind_refresh(before,after,document,proof,source)
            initial,catalog,refresh=lab.initial_material
            provider.verify_initial_binding(value,initial,machine.review,document)
            trace._validation_catalog(catalog,document)
            require(ops.digest(catalog)==document["catalog_evidence"] and
                    ops.digest(refresh)==document["md06_refresh_receipt"],"R4G_VALIDATION_CATALOG_REFRESH_PIN")
            p.validate_md06_refresh_receipt(refresh,document)
            for name,data in (("validation-initial-state.json",encode(initial)),
                    ("validation-refresh-proof.json",encode(proof)),
                    ("validation-refresh-source.json",source),
                    ("validation-catalog-evidence.json",catalog),
                    ("validation-md06-refresh.json",refresh)):
                guard()
                ops.once(run_dir/name,data)
            require(machine.prearm_document==document and lab.initial_state_sha()==value["initial_state_sha"]
                    and lab.cluster()==value["cluster"],"R4G_VALIDATION_BASELINE")
            guard()
            def final_history(m):
                m.budget.final_guard()
                guard()
                require(lab.verify_final_history() is True,"R4G_VALIDATION_HISTORY")
                m.budget.final_guard()
            def final_start(budget):
                from .md08_f5n_independent import tighten_worker_deadline
                wall,mono=time.time(),time.monotonic()
                tighten_worker_deadline(min(budget.wall_end,wall+d.FINAL_SECONDS),
                                        min(budget.monotonic_end,mono+d.FINAL_SECONDS))
                budget.begin_final(wall=wall,monotonic=mono)
            def phase_start(budget):
                # Include work, session teardown and handoff, not just SQL.
                reserve=d.FINAL_SECONDS+(d.INVERSE_SECONDS if budget.phase=="forward" else 0)
                if supervised:
                    worker_phase_deadline(budget.phase,
                        min(budget.wall_end-reserve,budget.phase_wall_end+d.HANDOFF_SECONDS),
                        min(budget.monotonic_end-reserve,budget.phase_mono_end+d.HANDOFF_SECONDS))
            def before_inverse(m,code):
                if value["scenario"]!="commit_uncertain_inverse_verified":
                    return
                fault=capture.fault
                require(code=="DB_R2_SQL_OUTCOME_UNCERTAIN" and fault is not None and
                        fault["operation"]=="commit" and fault["fully_dispatched_commit"] is True
                        and fault["acl_commit"] is True,"R4G_LAB_COMMIT_FAULT")
                wall=min(m.budget.wall_end-d.INVERSE_SECONDS-d.FINAL_SECONDS,
                         time.time()+d.HANDOFF_SECONDS)
                mono=min(m.budget.monotonic_end-d.INVERSE_SECONDS-d.FINAL_SECONDS,
                         time.monotonic()+d.HANDOFF_SECONDS)
                from .md08_f5n_r4g_checker import _remaining
                require(_remaining(mono,wall)>0,"R4G_LAB_COMMIT_HANDOFF")
                if supervised:worker_phase_deadline("handoff",wall,mono)
                lab.capture_commit(wall,mono)
                _remaining(mono,wall)
            def validation_finish(m,outcome):
                from . import md08_f5n_r4g_completion as completion
                m.budget.final_guard()
                lab.finalize(outcome)
                close_once()
                completion.verify_live_terminal(m,capture,outcome)
                m.budget.final_guard()
            outcome=n._execute_once(machine,boundary,lambda m:_attempt(m,value),final_history,
                                    final_start=final_start,before_inverse=before_inverse,phase_start=phase_start,
                                    validation_finish=validation_finish)
        except BaseException as exc:
            primary=exc
            raise
        finally:
            try:
                if not closed:close_once()
            except BaseException:
                if primary is not None:
                    raise tx.Hold("R4G_VALIDATION_PRIMARY_AND_CLEANUP") from primary
                raise
        guard()
        trace.note("complete",machine,outcome)
        candidate=capture.candidate()
        require(candidate["scenario"]==value["scenario"],"R4G_VALIDATION_SCENARIO")
        guard()
        machine.budget.final_guard()
        # Separate scope cannot be supplied to production timing_source or
        # root review. Preserve the raw capture without promoting it.
        result={"purpose":PURPOSE,"scope":"ISOLATED_VALIDATION_CANDIDATE_ONLY","run":value["run"],
                "candidate":candidate,"fault":capture.fault_capture(),"manifest_sha":pin,
                "production_admission":"HOLD"}
        data=encode(result)
        ops.once(run_dir/"capture.json",encode(candidate))
        ops.once(run_dir/"validation-capture.json",data)
        machine.budget.final_guard()
        # Completion belongs to the same tightened, supervised final window.
        digest=ops.digest(data)
        require(_read(run_dir/"capture.json",65536)==encode(candidate)
                and _read(run_dir/"validation-capture.json",65536)==data,
                "R4G_VALIDATION_CAPTURE_DRIFT")
        machine.budget.final_guard()
        _guard_manifest(value,raw,pin,facts)
        complete=encode({"purpose":PURPOSE,"run":value["run"],
                         "capture_sha":digest,"production_admission":"HOLD"})
        bound=trace.validation_binding(machine.review,document,encode(proof))
        from .md08_f5n_r4g_tail import request
        role_scope.guard()
        request(value,machine.review,digest,machine.budget.final_mono_end,machine.budget.final_wall_end)
        def final_guard():
            guard()
            return machine.budget.final_guard()
        from .md08_f5n_r4g_coordinator import RUNNER_CHANNEL
        live_parent = LAB_EXECUTION_READY and _fixed_lab_provider(_load_provider(value))
        if RUNNER_CHANNEL.get() is None and not live_parent:
            from .md08_f5n_r4g_machine import require_live_session_originals
            observer=ROOT/("observer-"+value["run"])
            originals={}
            if observer.is_dir():
                for name in ("session-final.json","session-originals.json"):
                    path=observer/name
                    if path.is_file():
                        originals[name]=path.read_bytes()
            require_live_session_originals(value["run"], originals)
            from .md08_f5n_r4g_archive import publish_verified_completion
            publish_verified_completion(value["run"],run_dir,complete,machine.review,document,bound,
                                 final_guard)
            require(_read(run_dir/"validation-complete.json",65536)==complete,
                    "R4G_VALIDATION_COMPLETION_DRIFT")
        else:
            require(not os.path.lexists(run_dir/"validation-complete.json"),
                    "R4G_VALIDATION_RUNNER_COMPLETION")
        machine.budget.final_guard()
        return digest


@contextmanager
def _exclusive():
    path=ROOT/"validation.lock"
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        ops.private(os.fstat(fd))
        require(p._sig(os.fstat(fd))==p._sig(path.lstat()),"R4G_VALIDATION_LOCK_IDENTITY")
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        require(p._sig(os.fstat(fd))==p._sig(path.lstat()),"R4G_VALIDATION_LOCK_IDENTITY")
        yield
        require(p._sig(os.fstat(fd))==p._sig(path.lstat()),"R4G_VALIDATION_LOCK_IDENTITY")
    finally:
        os.close(fd)


def _prior_complete(prior):
    """A standalone completion filename is not proof of terminal safety.
    Require the separately reviewed closure pin, not issued by this runner.
    """
    require(prior.is_dir() and not prior.is_symlink() and
            not os.path.lexists(prior/"validation-hold.json"),"R4G_VALIDATION_PRIOR_UNRESOLVED")
    run=prior.name.removeprefix("run-")
    require(ops.hex64(run),"R4G_VALIDATION_PRIOR_UNRESOLVED")
    raw=_read(prior/"validation-complete.json",65536)
    result=json.loads(raw)
    capture=_read(prior/"validation-capture.json",65536)
    reservation_raw=_read(prior/"validation-reservation.json",65536)
    reservation=json.loads(reservation_raw)
    require(encode(result)==raw and result=={"purpose":PURPOSE,"run":run,
            "capture_sha":ops.digest(capture),"production_admission":"HOLD"}
            and reservation["run"]==run and reservation["purpose"]==PURPOSE
            and json.loads(capture)["manifest_sha"]==reservation["source"],
            "R4G_VALIDATION_PRIOR_UNRESOLVED")
    # Independent archive review is intentionally outside the run directory.
    closure=ROOT/("reviewed-closure-"+run+".json")
    data=_read(closure,65536)
    pin=site._root_pin(ROOT/("reviewed-closure-"+run+".sha256"))
    checked=json.loads(data)
    require(ops.digest(data)==pin and encode(checked)==data and checked=={
        "purpose":"F5N_R4G_INDEPENDENT_CLOSURE_V1","run":run,
        "complete_sha":ops.digest(raw),"archive_sha":checked["archive_sha"],
        "worker_reaped":True,"owned_sessions_absent":True,"production_admission":"HOLD"}
        and ops.hex64(checked["archive_sha"]),"R4G_VALIDATION_PRIOR_UNRESOLVED")
    from .md08_f5n_r4g_archive import verify_prior_archive
    verify_prior_archive(run,checked["archive_sha"],raw,capture,reservation_raw)



def acquire_run_lock(run_dir):
    """Create the new run-owned lock after exclusive reservation.

    Independent MD06/shared locks stay pre-provisioned and are never created
    here. Replay or identity drift is HOLD. The lock file is retained.
    """
    require(run_dir.resolve(strict=True)==run_dir,"R4G_VALIDATION_PATH")
    ops.private(run_dir.lstat(),True)
    path=run_dir/ops.LOCK
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
    try:
        info=os.fstat(fd)
        ops.private(info)
        require(os.path.samestat(info,path.lstat()) and path.resolve(strict=True)==path
                and stat.S_IMODE(info.st_mode)==0o600 and info.st_nlink==1,
                "R4G_R12_LOCK_IDENTITY")
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        # The retained lock is part of the independent run archive. A zero-byte
        # file fails the archive reader, so the lock original must be non-empty.
        marker=RUN_LOCK_MARKER
        require(os.write(fd,marker)==len(marker),"R4G_R12_LOCK_IDENTITY")
        identity=(info.st_dev,info.st_ino,info.st_uid,stat.S_IMODE(info.st_mode),info.st_nlink)
        os.fsync(fd)
        return identity
    finally:
        os.close(fd)


def verify_run_lock(run_dir, identity):
    """Acquired inode must be supplied. identity=None is not a substitute."""
    require(type(identity) is tuple and len(identity)==5
            and all(type(x) is int for x in identity),"R4G_R12_LOCK_IDENTITY")
    path=run_dir/ops.LOCK
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        n._same_file(path,fd)
        info=os.fstat(fd)
        seen=(info.st_dev,info.st_ino,info.st_uid,stat.S_IMODE(info.st_mode),info.st_nlink)
        require(seen==identity and seen[3]==0o600 and seen[4]==1,"R4G_R12_LOCK_DRIFT")
        return seen
    finally:
        os.close(fd)


def _reserved_validation(value,raw,pin,facts,expires,mono_end):
    from .md08_f5n_independent import root_parents
    from .md08_f5n_r4g_checker import _remaining
    guard=lambda:_remaining(mono_end,expires)
    root_parents(ROOT)
    if LAB_EXECUTION_READY:
        from .md08_f5n_r4g_owner import runtime_root
        runtime_root()
    else:
        # Only the disabled primitive reservation uses this private layout.
        # The fixed live lab entry must corroborate the exact split-UID ACL.
        require(stat.S_IMODE(ROOT.lstat().st_mode)==0o700,"R4G_VALIDATION_ROOT")
    with _exclusive():
        for prior in ROOT.glob("run-*"):
            guard()
            _prior_complete(prior)
        _verify_provider(value)
        _guard_manifest(value,raw,pin,facts)
        guard()
        run_dir=ROOT/("run-"+value["run"])
        run_dir.mkdir(mode=0o700)
        ops.sync(ROOT)
        lock_id=acquire_run_lock(run_dir)
        token=RUN_LOCK.set(lock_id)
        try:
            ops.once(run_dir/"validation-reservation.json",encode({"purpose":PURPOSE,
                      "run":value["run"],"source":pin,"production_admission":"HOLD"}))
            verify_run_lock(run_dir,lock_id)
            try:
                guard()
                ops.once(run_dir/"validation-manifest.json",raw)
                from .md08_f5n_r4g_completion import common_window
                with common_window(expires,mono_end):
                    digest=_worker(value,raw,pin,facts,run_dir)
                guard()
                verify_run_lock(run_dir,lock_id)
                require(digest==ops.digest(_read(run_dir/"validation-capture.json",65536)),
                        "R4G_VALIDATION_CAPTURE_DRIFT")
                _guard_manifest(value,raw,pin,facts)
                guard()
                require(_read(run_dir/"validation-complete.json",65536)==encode({
                    "purpose":PURPOSE,"run":value["run"],"capture_sha":digest,
                    "production_admission":"HOLD"}),"R4G_VALIDATION_COMPLETION_DRIFT")
                guard()
                verify_run_lock(run_dir,lock_id)
                return digest
            except Exception as exc:
                # A timeout/failed fsync can prevent recording HOLD. The exclusive
                # reservation remains unresolved even then; never infer completion.
                try:
                    guard()
                    ops.once(run_dir/"validation-hold.json",encode({"purpose":PURPOSE,
                        "run":value["run"],"code":n.error_code(exc),"cleanup":"INDEPENDENT_REVIEW_REQUIRED",
                        "production_admission":"HOLD","automatic_retry":False}))
                except Exception:
                    # Preserve original fault; unresolved reservation remains HOLD.
                    pass
                raise
        finally:
            RUN_LOCK.reset(token)


def run_validation():
    """No production approval consumed. Fixed, disabled isolated entrypoint.
    No root filesystem I/O runs in the coordinator after worker dispatch.
    """
    from .md08_f5n_independent import _bounded_work
    require(os.geteuid()==0 and not d.LIVE_ENABLED,"R4G_VALIDATION_OFF_OR_RUNTIME")
    wall,mono=time.time(),time.monotonic()
    hard_wall,hard_mono=wall+60,mono+60
    def read_preflight():
        try:
            pin=site._root_pin(ANCHOR)
            raw=_read(MANIFEST,65536)
        except FileNotFoundError:
            return {"missing":True}
        value=validate_manifest(json.loads(raw),time.time())
        require(encode(value)==raw and ops.digest(raw)==pin,"R4G_VALIDATION_MANIFEST")
        facts=_guard_manifest(value,raw,pin,None)
        require(LAB_EXECUTION_READY,"R4G_VALIDATION_CONCRETE_PATH_NOT_READY")
        return {"value":value,"pin":pin,"facts":facts}
    prepared=_bounded_work(read_preflight,wall+2,mono+2,hard_end=(wall+2.2,mono+2.2),
                           return_value=True)
    if prepared=={"missing":True}:
        raise FileNotFoundError("R4G_VALIDATION_REVIEW_MISSING")
    value,pin=prepared["value"],prepared["pin"]
    facts=tuple(prepared["facts"]);facts=(facts[0],facts[1],tuple(facts[2]))
    raw=encode(value)
    expires=min(value["expires"],hard_wall,value["timer_due"]-600)
    end=mono+expires-wall
    require(min(expires-time.time(),end-time.monotonic())>=55.2,"R4G_VALIDATION_WINDOW")
    digest=_bounded_work(lambda:_reserved_validation(value,raw,pin,facts,expires-.2,end-.2),
                        expires-.2,end-.2,hard_end=(expires,end),deadline_updates=True,phase_updates=True)
    check_time=min(expires-time.time(),end-time.monotonic())
    require(check_time>0,"R4G_VALIDATION_READBACK_LATE")
    return {"scope":"ISOLATED_VALIDATION_CANDIDATE_ONLY","capture_sha":digest,
            "production_admission":"HOLD"}
