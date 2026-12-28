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

