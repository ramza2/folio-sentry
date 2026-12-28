"""Independent read-only checker adapter for a separately reviewed root runtime.

No credential acquisition, DSN construction, process launch, root pin, or
listener installation. The root-owned checker supplies existing service
context managers from its own reviewed tree; no live call in development.
"""
from contextlib import contextmanager, ExitStack
import math
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as deadline
from . import md08_f5n_transition as transition, md08_f5d_site as site
from .md08_f5d_evidence import fingerprint
from .md08_f5d_transition import require

ROLES = ("backend", "md06", "backup")
SELF_SQL = """SELECT pg_backend_pid(),extract(epoch FROM a.backend_start)::float8,
current_user,session_user,host(inet_client_addr()),s.ssl,
current_setting('transaction_read_only')='on',
(SELECT system_identifier::text FROM pg_control_system())
FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid)
WHERE a.pid=pg_backend_pid() AND current_database()='folio'"""
ADMIN_SQL = """SELECT system_identifier::text,pg_backend_pid(),
current_setting('transaction_read_only')='on',current_user,
session_user,inet_client_addr() IS NULL,current_setting('server_version_num')::int/10000
FROM pg_control_system()"""
PEER_SQL = """SELECT extract(epoch FROM backend_start)::float8,usename,host(client_addr),s.ssl
FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid)
WHERE a.pid=%s AND datname='folio' AND backend_type='client backend'"""
ABSENT_SQL = "SELECT NOT EXISTS(SELECT FROM pg_stat_activity WHERE pid=%s)"


def _remaining(end, wall_end):
    remain = min(end-time.monotonic(), wall_end-time.time())
    require(math.isfinite(remain) and remain > 0, "R4G_CHECKER_DEADLINE")
    return remain


def _query(db, sql, guard, args=None):
    guard()
    cursor = db.execute(sql) if args is None else db.execute(sql, args)
    row = cursor.fetchone()
    guard()
    require(type(row) is tuple, "R4G_CHECKER_ROW")
    return row


def _admin(admin, review, guard):
    require(getattr(admin, "autocommit", None) is True, "R4G_CHECKER_ADMIN_AUTOCOMMIT")
    row = _query(admin, ADMIN_SQL, guard)
    require(len(row) == 7 and row[0] == review["cluster"] and type(row[1]) is int and row[1] > 0
            and row[2:] == (True, "folio", "folio", True, 17), "R4G_CHECKER_ADMIN")
    return row[1]


def _client(admin, client, spec, cluster, begun, guard):
    row = _query(client, SELF_SQL, guard)
    require(len(row) == 8, "R4G_CHECKER_CLIENT")
    pid, born, user, session_user, address, encrypted, readonly, actual_cluster = row
    require(type(pid) is int and pid > 0 and type(born) in (float, int)
            and math.isfinite(born) and begun <= born <= time.time()
            and user == session_user == spec["user"] == "folio" and address == spec["address"]
            and type(encrypted) is bool and encrypted is spec["ssl"] and readonly is True
            and actual_cluster == cluster, "R4G_CHECKER_CLIENT")
    require(_query(admin, PEER_SQL, guard, (pid,)) == (born, user, address, encrypted),
            "R4G_CHECKER_CLUSTER")
    return pid


@contextmanager
def _sessions(review, end, open_admin, open_service):
    """Adapter core exercised only with mock clients in CI.

    Openers receive the same absolute deadline, not a new per-role budget.
    The R7 root checker already runs inside an owned bounded worker.
    """
    require(set(review["clients"]) == set(ROLES) and math.isfinite(end)
            and 0 < end-time.monotonic() <= deadline.FORWARD_SECONDS,
            "R4G_CHECKER_SCOPE")
    wall_end = time.time() + (end-time.monotonic())
    def guard():
        return _remaining(end, wall_end)
    begun = time.time()
    guard()
    with open_admin(end) as admin:
        admin_pid = _admin(admin, review, guard)
        pids = set()
        primary = None
        try:
            with ExitStack() as clients:
                sessions = {}
                for role in ROLES:
                    guard()
                    client = clients.enter_context(open_service(role, end))
                    pid = _client(admin, client, review["clients"][role], review["cluster"], begun, guard)
                    require(pid != admin_pid and pid not in pids, "R4G_CHECKER_DUPLICATE_PID")
                    pids.add(pid)
                    sessions[role] = client
                yield admin, sessions
        except BaseException as exc:
            primary = exc
            raise
        finally:
            # Active read-only snapshots must not hide server-side cleanup.
            # A separately reviewed opener must use autocommit for admin.
            # Missing/ambiguous PID evidence is HOLD, no server termination.
            try:
                for pid in sorted(pids):
                    require(_query(admin, ABSENT_SQL, guard, (pid,)) == (True,),
                            "R4G_CHECKER_SESSION_REMAINS")
                require(_admin(admin, review, guard) == admin_pid, "R4G_CHECKER_ADMIN_DRIFT")
            except Exception as cleanup:
                if primary is not None:
                    raise transition.tx.Hold("R4G_CHECKER_PRIMARY_AND_CLEANUP_HOLD") from cleanup
                raise
    guard()


def reviewed_connections(review, end, open_admin, open_service):
    """Use from a function in the immutable, independently reviewed checker tree.

    Existing live gates are checked before an opener can run; no alternate
    authorization, no token/lease/Writer LOGIN, no installation.
    """
    import os
    transition._runtime_off()
    require(deadline.LIVE_ENABLED and os.geteuid() == 0, "R4G_CHECKER_OFF")
    transition.validate_review(review, time.time())
    return _sessions(review, end, open_admin, open_service)


def catalog_observation(admin, review, phase, guard):
    """Observe actual catalog only, never promote isolated predictions to pins.

    The caller supplies a live read-only admin connection in an independently
    authorized phase; forward pre-ACL and inverse post-ACL can only attest the
    baseline/rollback catalog. Installed catalog requires post-COMMIT audit.
    """
    expected = {"baseline": "baseline_catalog", "installed": "installed_catalog",
                "inverse": "rollback_catalog"}
    require(phase in expected, "R4G_CATALOG_PHASE")
    pid = _admin(admin, review, guard)
    guard()
    before = site.loaded_metadata(admin)
    guard()
    rows = admin.execute(site.CATALOG_SQL).fetchall()
    guard()
    require(type(rows) is list and 0 < len(rows) <= 8192, "R4G_CATALOG_ROWS")
    from .md08_f5d_evidence import encode
    require(len(encode(rows)) <= 2097152, "R4G_CATALOG_CAP")
    digest = fingerprint(rows)
    require(digest == review[expected[phase]] and ops.hex64(digest)
            and (phase != "baseline" or len(rows) == 189), "R4G_CATALOG_PIN")
    require(site.loaded_metadata(admin) == before and _admin(admin, review, guard) == pid,
            "R4G_CATALOG_GENERATION")
    guard()
    return {"scope": "OBSERVATION_NOT_INDEPENDENT_PIN", "phase": phase,
            "catalog": digest, "rows": len(rows), "loaded": list(before), "production_admission": "HOLD"}


def peer_observation(admin, allowed_client, comparison_client, review, *, comparison_address, begun, guard):
    """Authenticated existing folio service peer observation only.

    Neither existing service access nor an unauthenticated SSLRequest can
    prove the NOLOGIN Writer policy. Never turn these observations into a
    Writer/wrong-source denial receipt. Two distinct actual PG seen addresses
    must be verified by the same admin and same loaded generation.
    """
    from .md08_f5d_transition import private_address
    source = private_address(review["source"])
    other = private_address(comparison_address)
    require(source != other and source != review["db_ip"] and other != review["db_ip"],
            "R4G_PEER_DISTINCT")
    admin_pid = _admin(admin, review, guard)
    before = site.loaded_metadata(admin)
    first = _client(admin, allowed_client, {"user": "folio", "address": source, "ssl": False},
                    review["cluster"], begun, guard)
    second = _client(admin, comparison_client, {"user": "folio", "address": other, "ssl": False},
                     review["cluster"], begun, guard)
    require(len({admin_pid, first, second}) == 3 and site.loaded_metadata(admin) == before
            and _admin(admin, review, guard) == admin_pid, "R4G_PEER_DRIFT")
    guard()
    return {"scope": "AUTHENTICATED_EXISTING_SERVICE_PEER_ONLY", "distinct_pg_seen": True,
            "writer_authentication": "NOT_TESTED", "wrong_source_denial": "NOT_TESTED",
            "production_admission": "HOLD"}
