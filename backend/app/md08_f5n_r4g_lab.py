"""Concrete isolated PG17 connection/dispatch primitives. No production switch.

The root-pinned namespace/runtime must exist independently. No provisioning,
credentials, Docker calls, or arbitrary SQL endpoints.
"""
from contextlib import contextmanager
import time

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
def local_admin(manifest, raw_manifest, manifest_pin, namespace_facts, end, wall_end):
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
    with psycopg.connect(host=str(v.SOCKET.parent),port=55432,user="folio",dbname="folio",
        passfile="/dev/null",connect_timeout=min(3,int(remaining)),
        autocommit=True,options=d.startup_options(guard,cap=initial)+
        " -c default_transaction_read_only=on") as raw:
        seen=identity(raw,manifest,guard)
        require(raw.execute("SHOW transaction_read_only").fetchone()==
                ("on",),"R4G_LAB_READONLY")
        guard()
        yield raw,seen,guard,initial
        guard()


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
def write_admin(manifest,raw_manifest,manifest_pin,namespace_facts,run_dir,end,wall_end):
    """Only the pre-provisioned lab PG17 socket, no credentials or role leases.
    Caller must run inside the owned, hard-bounded lab process.
    """
    from . import md08_f5n_r4g_validation as v
    def left():return check._remaining(end,wall_end)
    def guard():_write_scope(manifest,raw_manifest,manifest_pin,namespace_facts,run_dir,left)
    guard()
    initial=d.dispatch_timeout(left)
    import psycopg
    remain=left()
    require(remain>=2,"R4G_LAB_CONNECT_WINDOW")
    with psycopg.connect(host=str(v.SOCKET.parent),port=55432,user="folio",dbname="folio",
        passfile="/dev/null",connect_timeout=min(3,int(remain)),autocommit=True,
        options=d.startup_options(left,cap=initial)) as raw:
        actual=identity(raw,manifest,guard)
        require(raw.execute("SHOW transaction_read_only").fetchone()==("off",),
                "R4G_LAB_WRITE_SCOPE")
        guard()
        yield d.SQLBoundary(raw,left,guard,initial_timeout=initial),actual
        guard()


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

    def _write(self,name,value):
        self.guard()
        ops.once(self.root/name,encode(value))
        require(ops.read(self.root/name,limit=65536)==encode(value),"R4G_LAB_ACL_RECORD")
        self.guard()

    def forward(self,db,seen):
        from . import md08_f5n_transition as n, md08_f5d_transition as tx
        program=d.SQLProgram()
        self.guard()
        require(seen["cluster"]==self.manifest["cluster"] and
                seen["generation"]==self.review["sql_generation"],"R4G_LAB_ACL_ID")
        db.execute("BEGIN");program.begin()
        tx._admin(db)
        db.execute(tx.PREFLIGHT)
        self.verify_loaded(db)
        require(n.catalog_pin(db)==self.review["baseline_catalog"],"R4G_LAB_BASELINE_CATALOG")
        xid=n.xid8(db.execute("SELECT pg_current_xact_id()::text").fetchone()[0])
        self.intent={"run":self.manifest["run"],"cluster":seen["cluster"],
                     "generation":seen["generation"],"xid":xid,
                     "baseline":self.review["baseline_catalog"],"installed":self.review["installed_catalog"],
                     "production_admission":"HOLD"}
        self._write("lab-acl-intent.json",self.intent)
        for statement in tx.INSTALL:
            self.guard();program.statement(statement,"forward");db.execute(statement)
        db.execute(tx.REVOKE_GUARD)
        require(n.catalog_pin(db)==self.review["installed_catalog"],"R4G_LAB_INSTALLED_CATALOG")
        self.ready={"intent_sha":ops.digest(encode(self.intent)),
                    "objects":n.acl_object_identity(db,xid),"production_admission":"HOLD"}
        self._write("lab-acl-ready.json",self.ready)
        def before_commit():
            self.guard();self.verify_loaded(db)
            require(ops.read(self.root/"lab-acl-intent.json")==encode(self.intent)
                    and ops.read(self.root/"lab-acl-ready.json")==encode(self.ready)
                    and n.catalog_pin(db)==self.review["installed_catalog"]
                    and n.acl_object_identity(db,xid)==self.ready["objects"]
                    and n.xid8(db.execute("SELECT pg_current_xact_id()::text").fetchone()[0])==xid,
                    "R4G_LAB_ACL_PRECOMMIT")
            program.commit()
        db.execute("COMMIT",before_dispatch=before_commit)
        self._write("lab-acl-commit.json",self.ready)

    def inverse(self,db,seen,monitor):
        """Only exact independently observed committed forward XID and owned objects."""
        from . import md08_f5n_transition as n, md08_f5d_transition as tx
        self.guard()
        require(self.intent is not None and self.ready is not None,"R4G_LAB_ACL_INVERSE_OWNERSHIP")
        observation=observe_commit(monitor,self.manifest,self.intent,
                                     expected_generation=seen["generation"],guard=self.guard)
        require(seen["generation"]==self.review["sql_generation"]
                and seen["cluster"]==self.manifest["cluster"]
                and observation["cluster"]==seen["cluster"]
                and observation["generation"]==seen["generation"]
                and observation["monitor_pid"]!=seen["pid"]
                and observation["intent_sha"]==ops.digest(encode(self.intent))
                and observation["xid"]==self.intent["xid"] and observation["status"]=="committed"
                and ops.read(self.root/"lab-acl-intent.json")==encode(self.intent)
                and ops.read(self.root/"lab-acl-ready.json")==encode(self.ready),
                "R4G_LAB_ACL_INVERSE_OWNERSHIP")
        program=d.SQLProgram()
        db.execute("BEGIN");program.begin();tx._admin(db)
        db.execute(tx.REVOKE_GUARD)
        self.verify_loaded(db)
        require(n.catalog_pin(db)==self.review["installed_catalog"] and
                n.acl_object_identity(db,self.intent["xid"])==self.ready["objects"],
                "R4G_LAB_ACL_INVERSE_OWNERSHIP")
        self._write("lab-acl-inverse.json",{"ready":self.ready,"observation_sha":ops.digest(encode(observation)),
                                           "production_admission":"HOLD"})
        for statement in tx.REMOVE:
            self.guard();program.statement(statement,"inverse");db.execute(statement)
        db.execute(tx.PREFLIGHT)
        def before_commit():
            self.guard();self.verify_loaded(db)
            require(n.catalog_pin(db)==self.review["rollback_catalog"],"R4G_LAB_INVERSE_CATALOG")
            program.commit()
        db.execute("COMMIT",before_dispatch=before_commit)
        self._write("lab-acl-inverse-commit.json",{"ready":self.ready,"production_admission":"HOLD"})


def build(run_dir,socket,value,clock):
    """Fixed source entry; do not invoke external Provider code.

    A complete independently reviewed six-source refresh, isolated config
    publication and peer-context lifecycle are still required to adapt this
    concrete SQL boundary to the shared R7 full-path trace. Do not manufacture
    those receipts or execute a partial mutation sequence.
    """
    from . import md08_f5n_r4g_validation as v
    require(v.LAB_EXECUTION_READY and socket==v.SOCKET and
            run_dir==v.ROOT/("run-"+value["run"]),"R4G_VALIDATION_CONCRETE_PATH_NOT_READY")
    require(False,"R4G_LAB_CONFIG_PEER_REFRESH_BINDING_REQUIRED")
