"""Concrete isolated PG17 connection/dispatch primitives. No production switch.

The root-pinned namespace/runtime must exist independently. No provisioning,
credentials, Docker calls, or arbitrary SQL endpoints.
"""
from contextlib import contextmanager
import time
import math

from . import md08_f5n_deadline as d, md08_f5n_r4g_checker as check
from . import md08_f5d_ops as ops
from .md08_f5d_transition import require
from .md08_f5d_evidence import encode

DATA = "/run/f5n-r4g-validation/data"
CONFIG = "/run/f5n-r4g-validation/config"
IDENTITY = """SELECT system_identifier::text,pg_backend_pid(),
current_setting('server_version_num')::int/10000,current_setting('port')::int,
current_setting('data_directory'),current_setting('config_file'),
current_setting('hba_file'),current_user,session_user,inet_client_addr() IS NULL,
extract(epoch FROM pg_postmaster_start_time())::text
FROM pg_control_system()"""
STATUS = "SELECT pg_xact_status(%s::xid8)"
# Literal lab path only. No production config path passed through SQL.
LOADED_SQL = """SELECT extract(epoch FROM pg_postmaster_start_time())::text,
extract(epoch FROM (pg_stat_file(current_setting('hba_file'))).modification)::text,
pg_conf_load_time() >= (pg_stat_file(current_setting('hba_file'))).modification
AND pg_conf_load_time() >= (pg_stat_file('/run/f5n-r4g-validation/config/md08-tls.conf')).modification,
extract(epoch FROM (pg_stat_file('/run/f5n-r4g-validation/config/md08-tls.conf')).modification)::text,
encode(sha256(pg_read_binary_file(current_setting('hba_file'),0,1048577)),'hex'),
encode(sha256(pg_read_binary_file('/run/f5n-r4g-validation/config/md08-tls.conf',0,1048577)),'hex'),
extract(epoch FROM pg_conf_load_time())::text,
(SELECT json_agg(json_build_array(type,database,user_name,address,netmask,auth_method,options)
ORDER BY rule_number) FROM pg_hba_file_rules),extract(epoch FROM pg_conf_load_time())::float8"""


def loaded_metadata(db):
    from .md08_f5d_evidence import fingerprint
    row=db.execute(LOADED_SQL).fetchone()
    require(type(row) is tuple and len(row)==9 and row[2] is True and ops.hex64(row[4])
            and ops.hex64(row[5]) and type(row[7]) is list and row[7]
            and all(type(rule) is list and len(rule)==7 for rule in row[7])
            and type(row[8]) in (int,float) and math.isfinite(row[8]) and row[8]>0,"R4G_LAB_LOADED_METADATA")
    return fingerprint([*row[:2],*row[3:7]]),fingerprint(row[7]),row[8]



def identity(raw, manifest, guard):
    guard()
    row=raw.execute(IDENTITY).fetchone()
    guard()
    require(type(row) is tuple and len(row)==11 and row[:10]==(
        manifest["cluster"],check._driver_pid(raw),17,55432,DATA,
        CONFIG+"/postgresql.conf",CONFIG+"/pg_hba.conf","folio","folio",True)
        and type(row[10]) is str and bool(row[10]),"R4G_LAB_CLUSTER_IDENTITY")
    return {"cluster":row[0],"pid":row[1],"generation":ops.digest(encode([row[0],row[10]]))}


@contextmanager
def local_admin(manifest, raw_manifest, manifest_pin, namespace_facts, end, wall_end, *, acquire_role="parent_admin"):
    """The reviewed fixed socket is the sole DB transport. No password lookup."""
    from . import md08_f5n_r4g_validation as v
    def guard():
        v._guard_manifest(manifest,raw_manifest,manifest_pin,namespace_facts)
        return check._remaining(end,wall_end)
    guard()
    initial=d.dispatch_timeout(guard)
    # Driver import occurs only behind the isolation/manifest gate.
    import psycopg
    remaining=guard()
    require(remaining>=2,"R4G_LAB_CONNECT_WINDOW")
    from .md08_f5n_r4g_coordinator import reserve_before_connect
    reserve_before_connect(manifest, acquire_role, end, wall_end)
    seen=None
    try:
        with psycopg.connect(host=str(v.SOCKET.parent),port=55432,user="folio",dbname="folio",
            passfile="/dev/null",connect_timeout=min(3,int(remaining)),
            autocommit=True,options=d.startup_options(guard,cap=initial)+
            " -c default_transaction_read_only=on") as raw:
            seen=identity(raw,manifest,guard)
            require(raw.execute("SHOW transaction_read_only").fetchone()==
                    ("on",),"R4G_LAB_READONLY")
            from .md08_f5n_r4g_machine import bind_kernel_backend
            row=raw.execute(check.PEER_SQL,(seen["pid"],)).fetchone()
            require(type(row) is tuple and len(row)==4 and type(row[0]) in (int,float),
                    "R4G_R12_SESSION_UNKNOWN")
            bind_kernel_backend({"role":acquire_role,"pid":seen["pid"],
                                 "backend_start":float(row[0]),"cluster":seen["cluster"],
                                 "generation":seen["generation"],"owner_process":__import__("os").getpid()},
                                expected_ns=None if not namespace_facts else namespace_facts[0].get("pid"))
            if acquire_role == "admin":
                from .md08_f5n_r4g_sql import report_runner_session
                report_runner_session("admin", seen["pid"], phase="forward")
            guard()
            yield raw,seen,guard,initial
            guard()
    finally:
        if seen is not None:
            from .md08_f5n_r4g_machine import wait_kernel_backend
            wait_kernel_backend(seen["pid"],lambda:check._remaining(end,wall_end))
            if acquire_role == "admin":
                from .md08_f5n_r4g_sql import report_runner_close
                report_runner_close("admin", seen["pid"])


def observe_commit(monitor, manifest, intent, *, expected_generation, guard):
    """Actual independent PG outcome, not IPC send completion.

    Only a confirmed committed XID can prove PostgreSQL processed COMMIT
    here. In-progress/aborted/unknown is HOLD rather than fault promotion.
    """
    from .md08_f5n_transition import xid8
    xid=xid8(intent["xid"])
    first=identity(monitor,manifest,guard)
    require(first["generation"]==expected_generation,"R4G_LAB_COMMIT_GENERATION")
    guard()
    status=monitor.execute(STATUS,(xid,)).fetchone()
    guard()
    require(status==("committed",),"R4G_LAB_COMMIT_NOT_OBSERVED")
    require(identity(monitor,manifest,guard)==first,"R4G_LAB_COMMIT_IDENTITY")
    from .md08_f5n_r4g_trace import pair
    wall,mono=pair()
    return {"scope":"INDEPENDENT_PG_XACT_STATUS","cluster":first["cluster"],
            "generation":first["generation"],"monitor_pid":first["pid"],
            "xid":xid,"intent_sha":ops.digest(encode(intent)),"status":"committed",
            "wall":wall,"mono":mono,"production_admission":"HOLD"}



def _write_scope(manifest, raw_manifest, manifest_pin, namespace_facts, run_dir, guard):
    """Mutation-only guard for the fixed isolated reservation. No prod path."""
    import os
    from . import md08_f5n_r4g_validation as v
    from pathlib import Path
    require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED,"R4G_VALIDATION_CONCRETE_PATH_NOT_READY")
    v._guard_manifest(manifest,raw_manifest,manifest_pin,namespace_facts)
    require(run_dir==v.ROOT/("run-"+manifest["run"]) and run_dir.resolve(strict=True)==run_dir,
            "R4G_LAB_RUN_SCOPE")
    ops.private(run_dir.lstat(),True)
    raw=v._read(run_dir/"validation-reservation.json",65536)
    require(raw==encode({"purpose":v.PURPOSE,"run":manifest["run"],"source":manifest_pin,
                          "production_admission":"HOLD"}),"R4G_LAB_RESERVATION")
    require(not os.path.lexists(run_dir/"validation-complete.json") and
            not os.path.lexists(run_dir/"validation-hold.json"),"R4G_LAB_RUN_TERMINAL")
    guard()


@contextmanager
def write_admin(manifest,raw_manifest,manifest_pin,namespace_facts,run_dir,end,wall_end,*,on_connected=None):
    """Only the pre-provisioned lab PG17 socket, no credentials or role leases.
    Caller must run inside the owned, hard-bounded lab process.
    """
    from . import md08_f5n_r4g_validation as v
    def left():return check._remaining(end,wall_end)
    def guard():_write_scope(manifest,raw_manifest,manifest_pin,namespace_facts,run_dir,left)
    guard()
    initial=min(500,d.dispatch_timeout(left))
    import psycopg
    remain=left()
    require(remain>=2,"R4G_LAB_CONNECT_WINDOW")
    from .md08_f5n_r4g_coordinator import reserve_before_connect
    reserve_before_connect(manifest, "acl", end, wall_end)
    actual=None
    try:
        with psycopg.connect(host=str(v.SOCKET.parent),port=55432,user="folio",dbname="folio",
            passfile="/dev/null",connect_timeout=min(3,int(remain)),autocommit=True,
            options=d.startup_options(left,cap=initial)) as raw:
            if on_connected is not None:on_connected(check._driver_pid(raw))
            actual=identity(raw,manifest,guard)
            require(raw.execute("SHOW transaction_read_only").fetchone()==("off",),
                    "R4G_LAB_WRITE_SCOPE")
            from .md08_f5n_r4g_machine import bind_kernel_backend
            row=raw.execute(check.PEER_SQL,(actual["pid"],)).fetchone()
            require(type(row) is tuple and len(row)==4 and type(row[0]) in (int,float),
                    "R4G_R12_SESSION_UNKNOWN")
            bind_kernel_backend({"role":"acl","pid":actual["pid"],
                                 "backend_start":float(row[0]),"cluster":actual["cluster"],
                                 "generation":actual["generation"],"owner_process":__import__("os").getpid()},
                                expected_ns=None if not namespace_facts else namespace_facts[0].get("pid"))
            from .md08_f5n_r4g_sql import report_runner_session
            report_runner_session("acl", actual["pid"], phase="forward")
            guard()
            yield d.SQLBoundary(raw,left,guard,initial_timeout=initial),actual
            guard()
    finally:
        if actual is not None:
            from .md08_f5n_r4g_machine import wait_kernel_backend
            wait_kernel_backend(actual["pid"],left)
            from .md08_f5n_r4g_sql import report_runner_close
            report_runner_close("acl", actual["pid"])


class ACLProgram:
    """Concrete fixed PostgreSQL SQL program and inverse ownership checks.

    Not an approval or standalone executable. Config generation/phase checks
    MUST be supplied by the isolated boundary, and independent observations
    must come from a separately owned PG session. No guessed result or retry.
    """
    def __init__(self,root,manifest,review,guard,verify_loaded):
        from . import md08_f5n_r4g_validation as v
        require(v.LAB_EXECUTION_READY and root==v.ROOT/("run-"+manifest["run"])
                and not d.LIVE_ENABLED and review["approval"] is None,"R4G_LAB_ACL_SCOPE")
        self.root,self.manifest,self.review=root,manifest,review
        self.guard,self.verify_loaded=guard,verify_loaded
        self.intent=None
        self.ready=None
        self.identities={}
        self.commit_observation=None
        self.commit_observer=None

    def _write(self,name,value):
        self.guard()
        ops.once(self.root/name,encode(value))
        from .md08_f5n_ownership import read_record
        raw,info=read_record(self.root,name)
        require(raw==encode(value),"R4G_LAB_ACL_RECORD")
        self.identities[name]=info
        self.guard()

    def _matches(self,name,value):
        from .md08_f5n_ownership import read_record
        return read_record(self.root,name)==(encode(value),self.identities[name])

    def _loaded(self,db):
        loaded=self.verify_loaded(db)
        require(type(loaded) is dict and set(loaded)=={"generation","reload","hba","config_seal"}
                and all(ops.hex64(loaded[k]) for k in ("generation","hba","config_seal"))
                and type(loaded["reload"]) in (float,int) and loaded["reload"]>0,
                "R4G_LAB_CONFIG_GENERATION")
        return loaded

    def forward(self,db,seen):
        from . import md08_f5n_transition as n, md08_f5d_transition as tx
        program=d.SQLProgram()
        self.guard()
        require(seen["cluster"]==self.manifest["cluster"] and
                seen["generation"]==self.review["sql_generation"],"R4G_LAB_ACL_ID")
        db.execute("BEGIN");program.begin()
        tx._admin(db)
        db.execute(tx.PREFLIGHT)
        loaded=self._loaded(db)
        require(n.catalog_pin(db)==self.review["baseline_catalog"],"R4G_LAB_BASELINE_CATALOG")
        xid=n.xid8(db.execute("SELECT pg_current_xact_id()::text").fetchone()[0])
        self.intent={"review_sha":self.manifest["run"],"phase":"acl-install",
                     "db_cid":self.review["db_cid"],"sql_generation":seen["generation"],"xid":xid,
                     "baseline_catalog":self.review["baseline_catalog"],
                     "installed_catalog":self.review["installed_catalog"],**loaded}
        self._write(n.ACL_INTENT,self.intent)
        for statement in tx.INSTALL:
            self.guard();program.statement(statement,"forward");db.execute(statement)
        db.execute(tx.REVOKE_GUARD)
        require(n.catalog_pin(db)==self.review["installed_catalog"],"R4G_LAB_INSTALLED_CATALOG")
        require(self._loaded(db)==loaded,"R4G_LAB_ACL_GENERATION")
        self.ready={"intent":ops.digest(encode(self.intent)),
                    "objects":n.acl_object_identity(db,xid)}
        self._write(n.ACL_READY,self.ready)
        def before_commit():
            self.guard()
            require(self._loaded(db)==loaded and self._matches(n.ACL_INTENT,self.intent)
                    and self._matches(n.ACL_READY,self.ready)
                    and n.catalog_pin(db)==self.review["installed_catalog"]
                    and n.acl_object_identity(db,xid)==self.ready["objects"]
                    and n.xid8(db.execute("SELECT pg_current_xact_id()::text").fetchone()[0])==xid,
                    "R4G_LAB_ACL_PRECOMMIT")
            program.commit()
        db.execute("COMMIT",before_dispatch=before_commit)
        # A driver COMMIT return alone isn't a post-commit catalogue proof.
        require(n.acl_xact_status(db,xid)=="committed" and self._loaded(db)==loaded
                and n.catalog_pin(db)==self.review["installed_catalog"]
                and n.acl_object_identity(db,xid)==self.ready["objects"],
                "R4G_LAB_COMMIT_READBACK")
        self._write(n.ACL_COMMIT,self.ready)

    def capture_commit(self,monitor,expected_generation):
        """Called in the forward->inverse handoff, before inverse dispatch.
        Retain the original independently observed XID, not merely its digest.
        """
        from . import md08_f5n_transition as n
        require(self.intent is not None and self.ready is not None and
                self.commit_observation is None and self._matches(n.ACL_INTENT,self.intent)
                and self._matches(n.ACL_READY,self.ready),"R4G_LAB_ACL_INVERSE_OWNERSHIP")
        from .md08_f5n_r4g_observer import CommitObserver
        require(type(monitor) is CommitObserver and monitor.manifest==self.manifest,
                "R4G_LAB_INDEPENDENT_COMMIT_OBSERVER")
        value=monitor.capture(self.intent,expected_generation,self.guard)
        require(monitor.matches(value),"R4G_LAB_COMMIT_WITNESS")
        self.commit_observer=monitor
        self.commit_observation=value
        return value

    def inverse(self,db,seen,monitor):
        """No DROP on absent or aborted work; committed work requires identity,
        exact config/reload seal and the original independent handoff record.
        """
        import os
        from . import md08_f5n_transition as n, md08_f5d_transition as tx
        self.guard()
        require(seen["generation"]==self.review["sql_generation"] and
                seen["cluster"]==self.manifest["cluster"],"R4G_LAB_ACL_ID")
        program=d.SQLProgram()
        db.execute("BEGIN");program.begin();tx._admin(db)
        # Only a committed, owned installation reaches REMOVE (whose second
        # statement is REVOKE_GUARD). Aborted/absent work has no roles to revoke.
        loaded=self._loaded(db)
        actual=n.catalog_pin(db)
        if self.intent is None:
            require(actual==self.review["baseline_catalog"] and not any(
                os.path.lexists(self.root/x) for x in (n.ACL_INTENT,n.ACL_READY,n.ACL_COMMIT,n.ACL_INVERSE)),
                "R4G_LAB_ACL_NOT_OWNED")
            db.execute(tx.PREFLIGHT)
            program.commit();db.execute("COMMIT")
            return "NO_ACL_MUTATION"
        require(self._matches(n.ACL_INTENT,self.intent) and
                loaded=={k:self.intent[k] for k in loaded},"R4G_LAB_ACL_INVERSE_OWNERSHIP")
        status=n.acl_xact_status(db,self.intent["xid"])
        if status=="aborted":
            require(actual==self.review["baseline_catalog"] and
                    not os.path.lexists(self.root/n.ACL_COMMIT) and
                    (self._matches(n.ACL_READY,self.ready) if self.ready is not None else
                     not os.path.lexists(self.root/n.ACL_READY)),
                    "R4G_LAB_ACL_ABORTED_DRIFT")
            db.execute(tx.PREFLIGHT)
            program.commit();db.execute("COMMIT")
            return "NO_ACL_MUTATION"
        require(status=="committed" and self.ready is not None and
                self._matches(n.ACL_READY,self.ready) and
                actual==self.review["installed_catalog"] and
                n.acl_object_identity(db,self.intent["xid"])==self.ready["objects"] and
                (not os.path.lexists(self.root/n.ACL_COMMIT) or self._matches(n.ACL_COMMIT,self.ready)),
                "R4G_LAB_ACL_INVERSE_OWNERSHIP")
        observation=self.commit_observation
        # Confirmed COMMIT has its own durable readback; an uncertain COMMIT
        # requires the pre-inverse independent raw witness.
        if not os.path.lexists(self.root/n.ACL_COMMIT):
            require(observation is not None and self.commit_observer is not None
                    and self.commit_observer.matches(observation)
                    and observation["monitor_pid"]!=seen["pid"]
                    and observation["intent_sha"]==ops.digest(encode(self.intent))
                    and observation["xid"]==self.intent["xid"] and observation["status"]=="committed"
                    and observation["generation"]==seen["generation"],
                    "R4G_LAB_COMMIT_WITNESS")
        record={"ready":self.ready,"review_sha":self.manifest["run"],"phase":"acl-inverse"}
        self._write(n.ACL_INVERSE,record)
        for statement in tx.REMOVE:
            self.guard();program.statement(statement,"inverse");db.execute(statement)
        db.execute(tx.PREFLIGHT)
        def before_commit():
            self.guard()
            require(self._loaded(db)==loaded and n.catalog_pin(db)==self.review["rollback_catalog"]
                    and n.acl_xact_status(db,self.intent["xid"])=="committed"
                    and self._matches(n.ACL_INTENT,self.intent) and self._matches(n.ACL_READY,self.ready)
                    and self._matches(n.ACL_INVERSE,record),"R4G_LAB_INVERSE_CATALOG")
            program.commit()
        db.execute("COMMIT",before_dispatch=before_commit)
        require(n.catalog_pin(db)==self.review["rollback_catalog"],"R4G_LAB_INVERSE_POSTCOMMIT")
        return "ACL_INVERSE_VERIFIED"


def build(run_dir,socket,value,clock):
    """Fixed source entry; do not invoke external Provider code.

    Gate OFF still refuses. An enabled isolated entry requires independently
    pinned launch authority, runner IPC, refresh.prepared, then LabMachine
    and LabBoundary. The runner cannot manufacture launch authority or
    skip missing owner/peer/MD06 originals.
    """
    from . import md08_f5n_r4g_validation as v
    require(v.LAB_EXECUTION_READY and socket==v.SOCKET and
            run_dir==v.ROOT/("run-"+value["run"]),"R4G_VALIDATION_CONCRETE_PATH_NOT_READY")
    # Even a future enabled isolated entry must have a separately reviewed
    # independent launch parent. The runner cannot manufacture that authority.
    import os
    from .md08_f5n_authority import process_identity
    from .md08_f5d_site import _root_pin
    from .md08_f5n_r4g_handoff import bind_role_parent
    try:
        parent=process_identity(os.getppid())
        bind_role_parent(value,_root_pin(v.ANCHOR),parent)
        require(parent==process_identity(os.getppid()),"R4G_R12_LAUNCH_PARENT_DRIFT")
    except FileNotFoundError:
        require(False,"R4G_R12_LAUNCH_AUTHORITY_MISSING")
    from .md08_f5n_r4g_coordinator import runner_channel, independent_source_digests
    from .md08_f5n_r4g_lifetime import current
    from .md08_f5n_r4g_refresh import prepared
    from .md08_f5n_r4g_machine import LabMachine, LabBoundary, LabHandle, connect_lab_checker
    from .md08_f5n_r4g_connect import BoundedMonitorClient
    from .md08_f5n_r4g_owner_wire import Client
    from .md08_f5n_r4g_completion import window
    from .md08_f5n_r4g_trace import validation_binding
    channel=runner_channel()
    lifetime=current()
    wall,mono=window()
    left=lambda:check._remaining(mono,wall)
    # Fence checks re-enter lifetime.verify. The refresh guard must stay a
    # deadline check so the registered verify cannot recurse into itself.
    material=lifetime.fence(prepared(value,clock,left))
    digests=independent_source_digests(lifetime.verify)
    d._send(channel,{"op":"refresh","review":material["review"],"document":material["document"],
                    "proof":material["proof"],"source":material["source"].decode(),
                    "initial":material["initial"],"digests":digests},left)
    reply=d._recv(channel,left)
    require(type(reply) is dict and reply.get("handoff") is True
            and reply.get("review")==material["review"] and reply.get("document")==material["document"],
            "R4G_R12_RUNNER_HANDOFF")
    raw=v._read(v.MANIFEST,65536);pin=_root_pin(v.ANCHOR)
    facts=v._guard_manifest(value,raw,pin,None)
    bound=validation_binding(material["review"],material["document"],encode(material["proof"]))
    require(reply.get("bound")==bound,"R4G_R12_BOUND")
    catalog=v._read(v.ROOT/("catalog-evidence-"+value["run"]+".json"),65536)
    require(ops.digest(catalog)==material["document"]["catalog_evidence"],"R4G_R12_CATALOG_PIN")
    checker=monitor=owner_client=admin_cm=None
    entered=False
    try:
        checker=connect_lab_checker(bound,mono,wall)
        monitor=BoundedMonitorClient.connect_lab(value,material["review"],mono,wall)
        owner_client=Client(value,material["review"],mono,wall)
        admin_cm=local_admin(value,raw,pin,facts,mono,wall,acquire_role="admin")
        admin,seen,_,_=admin_cm.__enter__()
        entered=True
        require(seen["generation"]==material["review"]["sql_generation"],"R4G_LAB_SQL_GENERATION")
        machine=LabMachine(value,raw,pin,facts,material["review"],material["document"],bound,checker)
        boundary=LabBoundary(machine,monitor,owner_client,admin)
        handle=LabHandle(machine,boundary,material,material["initial"],catalog,material["receipt"],
                         owner_client,monitor,admin_cm)
        handle.bind_admin_identity(seen)
        d._send(channel,{"op":"sessions","admin":seen["pid"],"process":os.getpid()},left)
        sealed=d._recv(channel,left)
        require(type(sealed) is dict and set(sealed)=={"sealed","digest","nonce"}
                and sealed.get("sealed") is True and ops.hex64(sealed.get("digest"))
                and type(sealed.get("nonce")) is str and len(sealed["nonce"])==32,
                "R4G_R12_SESSION_SEAL")
        from .md08_f5n_r4g_machine import bind_session_handoff
        bind_session_handoff(value, sealed["digest"], sealed["nonce"])
        entered=False
        return handle
    except BaseException as primary:
        cleanup=[]
        if entered and admin_cm is not None:
            try:
                admin_cm.__exit__(None,None,None)
            except Exception:
                cleanup.append("LAB_ADMIN_CLOSE_UNKNOWN")
        for client in (owner_client, monitor, checker):
            closer=getattr(client, "close", None)
            if closer is not None:
                try:
                    closer()
                except Exception:
                    cleanup.append("LAB_CLOSE_UNKNOWN")
        if cleanup:
            from .md08_f5n_r4g_checker import CleanupHold
            raise CleanupHold(primary, cleanup) from None
        raise


def verify_initial_binding(manifest,initial,review,document):
    """Separate immutable reservation from a freshly measured review digest.

    The initial material must be independently pinned before refresh; only
    the linked observation/projection fields may be derived afterwards.
    The new review digest is bound in validation_binding, never an approval.
    """
    from . import md08_f5n_prearm as p, md08_f5n_r4g_trace as trace
    from . import md08_f5n_transition as n
    dynamic={"projection","md06_generation","md06_observation","md06_refresh_receipt"}
    require(type(initial) is dict and set(initial)=={"run","review_template","document_template",
                "initial_sources","production_admission"}
            and initial["run"]==manifest["run"]==document["review_sha"]
            and initial["production_admission"]=="HOLD"
            and ops.digest(encode(initial))==manifest["initial_state_sha"],
            "R4G_LAB_INITIAL_STATE_PIN")
    require(set(review)==n.FIELDS and set(document)==p.FIELDS and review["approval"] is None
            and review["cluster"]==manifest["cluster"] and
            initial["review_template"]=={k:v for k,v in review.items() if k!="projection"}
            and initial["document_template"]=={k:v for k,v in document.items() if k not in dynamic},
            "R4G_LAB_INITIAL_REVIEW_DRIFT")
    require(all(manifest[k]==document[k] for k in ("runtime_tree","acl_program","candidate_history")),
            "R4G_LAB_INITIAL_SOURCE")
    require(type(initial["initial_sources"]) is dict and set(initial["initial_sources"])==
            {"md06-schedule.json","md06-last-KR.json","md06-last-US.json","md06-ro-generation.json",
             "md06-host-observation.json","md06-ops-link.json"}
            and all(ops.hex64(x) for x in initial["initial_sources"].values()),"R4G_LAB_INITIAL_SOURCES")
    trace._validation_prearm(document,review,manifest["run"])
    return True


def bind_refreshed_review(manifest,initial,before,after,source_before,source_after):
    """Derive only the dynamically selected clock/snapshot fields from the
    validated six-source captures. Does not refresh, trust a synthetic clock,
    publish a root pin, or touch PostgreSQL.
    """
    from . import md08_f5n_ready as ready, md08_f5n_measured as measured
    from .md08_c4b_oneshot import snapshot_digest
    require(ops.digest(encode(initial))==manifest["initial_state_sha"] and
            measured.capture_digests(source_before)==initial["initial_sources"],
            "R4G_LAB_INITIAL_STATE_PIN")
    review={**initial["review_template"],"projection":snapshot_digest(after)}
    doc={**initial["document_template"],"projection":review["projection"],
         "md06_generation":after.generation.generation_id,
         "md06_observation":after.observation_written_at.isoformat()}
    require(doc["md06_previous_projection"]==snapshot_digest(before),"R4G_LAB_PRIOR_PROJECTION")
    refresh=encode({"purpose":"MD06_LINKED_REFRESH_REVIEW_V1","before":doc["md06_previous_projection"],
                    "after":doc["projection"],"generation":doc["md06_generation"],"observed":doc["md06_observation"]})
    doc["md06_refresh_receipt"]=ops.digest(refresh)
    verify_initial_binding(manifest,initial,review,doc)
    source=encode({"purpose":measured.REFRESH_PURPOSE,"before":source_before,
                  "after":source_after,"refresh":doc["md06_refresh_receipt"]})
    proof=ready.refresh_material(before,after,doc,ops.digest(source))
    measured.refresh_source_digests(source,proof)
    from .md08_f5n_prearm import validate_md06_refresh_receipt
    validate_md06_refresh_receipt(refresh,doc)
    return review,doc,proof,source,refresh


class ACLExecution:
    """Own the ACL portion of a shared lab phase, including the independent
    COMMIT handoff and backend absence. The configuration/peer coordinator
    must supply the independently observed loaded seal. No public entrypoint.
    """
    def __init__(self,machine,monitor,verify_loaded):
        from .md08_f5n_r4g_connect import BoundedMonitorClient
        from .md08_f5n_r4g_observer import CommitObserver
        require(type(monitor) is BoundedMonitorClient and not monitor.invalid
                and monitor.cluster==machine.manifest["cluster"]
                and monitor.generation==machine.review["sql_generation"],
                "R4G_LAB_SQL_MONITOR")
        self.machine,self.monitor=machine,monitor
        self.program=ACLProgram(machine.root,machine.manifest,machine.review,
                                machine.require_budget,verify_loaded)
        self.observer=CommitObserver(machine.manifest)
        self.started=set()
        self.closed=set()
        self.handoff=False

    def execute(self,phase):
        from .md08_f5n_r4g_sql import owned_acl_session
        m=self.machine
        require(phase in ("forward","inverse") and phase==m.budget.phase
                and phase not in self.started and not m.session_unreaped
                and (phase=="forward" or "forward" in self.closed),
                "R4G_LAB_SQL_PHASE_REPLAY")
        if phase=="inverse" and m.manifest["scenario"]=="commit_uncertain_inverse_verified":
            require(self.handoff,"R4G_LAB_COMMIT_WITNESS")
        self.started.add(phase)
        primary=None
        try:
            with owned_acl_session(m,phase,self.monitor) as (db,seen):
                if phase=="forward":return self.program.forward(db,seen)
                return self.program.inverse(db,seen,self.monitor)
        except BaseException as exc:
            primary=exc
            raise
        finally:
            if not m.session_unreaped:
                # Original durable absence is required even when the parent
                # saw a successful close ACK or an expected fault.
                from .md08_f5n_r4g_validation import _read
                import json
                try:
                    raw=_read(m.root/("sql-"+phase+".absence.json"),65536)
                    receipt=json.loads(raw)
                    pidraw=_read(m.root/("sql-"+phase+".pid.json"),65536)
                    pid=json.loads(pidraw)["pid"]
                    require(raw==encode(receipt) and receipt=={
                        "run":m.review_sha,"phase":phase,"pid":pid,
                        "pid_record":ops.digest(pidraw),"scope":"RUNNER_TRANSCRIPT_NOT_INDEPENDENT_ARCHIVE","production_admission":"HOLD"},
                        "R4G_LAB_SQL_ABSENCE_RECORD")
                    self.closed.add(phase)
                except BaseException:
                    m.session_unreaped=True
                    raise check.CleanupHold(primary,["LAB_SQL_ABSENCE_RECORD_UNKNOWN"]) from None

    def capture_commit(self,wall_end,mono_end):
        m=self.machine
        require(not self.handoff and "forward" in self.closed and not m.session_unreaped
                and m.manifest["scenario"]=="commit_uncertain_inverse_verified",
                "R4G_LAB_COMMIT_HANDOFF")
        def guard():
            m.scope_guard()
            return check._remaining(mono_end,wall_end)
        previous=self.program.guard
        self.program.guard=guard
        try:
            self.program.capture_commit(self.observer,m.review["sql_generation"])
            guard()
            self.handoff=True
        finally:self.program.guard=previous
