"""Independent read-only checker adapter for a separately reviewed root runtime.

No credential acquisition, DSN construction, process launch, root pin, or
listener installation. The root-owned checker supplies existing service
context managers from its own reviewed tree; no live call in development.
"""
from contextlib import contextmanager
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
MONITOR_SQL = """SELECT extract(epoch FROM backend_start)::float8
FROM pg_stat_activity WHERE pid=pg_backend_pid()"""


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


class CleanupHold(transition.tx.Hold):
    """Redacted primary/cleanup classification, never a DSN or SQL message."""
    def __init__(self, primary, cleanup):
        super().__init__("R4G_CHECKER_PRIMARY_AND_CLEANUP_HOLD" if primary else
                         "R4G_CHECKER_CLEANUP_HOLD")
        self.primary_code = transition.error_code(primary) if primary else "NONE"
        self.cleanup_codes = tuple(cleanup)


def _driver_pid(connection):
    # Capture immediately after entering the context, BEFORE any SQL or peer
    # validation. When even the driver identity is unavailable, do not infer
    # that no session exists.
    pid = getattr(getattr(connection, "info", None), "backend_pid", None)
    require(type(pid) is int and pid > 0, "R4G_CHECKER_PID_UNKNOWN")
    return pid


def _comparison(review):
    from .md08_f5d_transition import private_address
    candidates = sorted({private_address(spec["address"]) for spec in review["clients"].values()
                         if spec["address"] is not None and spec["address"] not in
                         (review["source"], review["db_ip"])})
    require(bool(candidates), "R4G_CHECKER_COMPARISON_SOURCE")
    return candidates[0]


@contextmanager
def _sessions(review, end, open_admin, open_service, admin_observer, *, peers=False, catalog_only=False):
    """One absolute dual-clock budget; retain primary and cleanup failures.

    admin_observer(end) supplies a separately reviewed, pre-existing local
    read-only observer of the same cluster, outside this owned session set.
    This adapter itself queries its server-side identity, start time and PID
    absence. The independently staged runtime owns the monitor lifecycle;
    newly opened monitor sessions and boolean cleanup assertions are rejected.
    """
    require(set(review["clients"]) == set(ROLES) and math.isfinite(end)
            and 0 < end-time.monotonic() <= deadline.FORWARD_SECONDS,
            "R4G_CHECKER_SCOPE")
    wall_end = time.time() + (end-time.monotonic())
    def guard():
        return _remaining(end, wall_end)
    begun = time.time()
    require(not (peers and catalog_only),"R4G_CHECKER_SCOPE")
    specs = {} if catalog_only else {role: review["clients"][role] for role in ROLES}
    if peers:
        specs.update(relay={"user": "folio", "address": review["source"], "ssl": False},
                     comparison={"user": "folio", "address": _comparison(review), "ssl": False})
    primary, failures = None, []
    owned, pids = [], set()
    admin = admin_pid = None
    admin_valid = False

    from .md08_f5n_r4g_sessions import ACTIVE
    ledger = ACTIVE.get()

    def enter(factory, *args):
        guard()
        slot = ledger.intent(args[0] if args else "admin") if ledger else None
        try:
            cm = factory(*args, end)
            db = cm.__enter__()
        except BaseException:
            failures.append("OPEN_OUTCOME_UNKNOWN")
            raise
        owned.append(cm)
        try:
            pid = _driver_pid(db)
        except BaseException:
            failures.append("PID_UNKNOWN")
            raise
        require(pid not in pids, "R4G_CHECKER_DUPLICATE_PID")
        pids.add(pid)
        if ledger: ledger.connected(slot,pid)
        return db, pid

    def close_one(cm):
        try:
            cm.__exit__(type(primary) if primary else None, primary,
                        primary.__traceback__ if primary else None)
        except BaseException:
            failures.append("CONTEXT_EXIT_FAILED")

    try:
        admin, admin_pid = enter(open_admin)
        require(_admin(admin, review, guard) == admin_pid, "R4G_CHECKER_ADMIN_PID")
        admin_valid = True
        sessions = {}
        for role, spec in specs.items():
            client, pid = enter(open_service, role)
            require(_client(admin, client, spec, review["cluster"], begun, guard) == pid,
                    "R4G_CHECKER_CLIENT_PID")
            sessions[role] = client
        yield admin, sessions
    except BaseException as exc:
        primary = exc
        raise
    finally:
        # All successfully entered contexts are closed even if identity
        # validation or an earlier __exit__ fails. No suppress/retry/terminate.
        while len(owned) > 1:
            close_one(owned.pop())
        if admin is not None and admin_pid is not None:
            for pid in sorted(pids - {admin_pid}):
                try:
                    require(_query(admin, ABSENT_SQL, guard, (pid,)) == (True,),
                            "R4G_CHECKER_SESSION_REMAINS")
                except BaseException:
                    failures.append("SESSION_REMAINS_OR_UNKNOWN")
            if admin_valid:
                try:
                    require(_admin(admin, review, guard) == admin_pid, "R4G_CHECKER_ADMIN_DRIFT")
                except BaseException:
                    failures.append("ADMIN_IDENTITY_UNKNOWN")
        elif pids:
            failures.append("ADMIN_IDENTITY_UNKNOWN")
        while owned:
            close_one(owned.pop())
        if admin_pid is not None and ledger is None:
            try:
                guard()
                monitor = admin_observer(end)
                monitor_pid = _driver_pid(monitor)
                require(monitor_pid not in pids and _admin(monitor,review,guard)==monitor_pid,
                        "R4G_CHECKER_MONITOR_ID")
                born = _query(monitor,MONITOR_SQL,guard)
                require(len(born)==1 and type(born[0]) in (float,int)
                        and math.isfinite(born[0]) and born[0] < begun, "R4G_CHECKER_MONITOR_NEW")
                require(_query(monitor,ABSENT_SQL,guard,(admin_pid,))==(True,),
                        "R4G_CHECKER_ADMIN_REMAINS")
                guard()
            except BaseException:
                failures.append("ADMIN_REMAINS_OR_UNKNOWN")
        if failures:
            raise CleanupHold(primary, failures) from None
    guard()


def reviewed_connections(review, end, open_admin, open_service, admin_observer, *, peers=False, catalog_only=False):
    """Only the reviewed root checker may use this connection boundary."""
    import os
    transition._runtime_off()
    require(deadline.LIVE_ENABLED and os.geteuid() == 0, "R4G_CHECKER_OFF")
    transition.validate_review(review, time.time())
    return _sessions(review, end, open_admin, open_service, admin_observer, peers=peers, catalog_only=catalog_only)


def catalog_observation(admin, review, phase, guard, *, validation_manifest=None):
    """Observe actual catalog only, never promote isolated predictions to pins.

    The caller supplies a live read-only admin connection in an independently
    authorized phase; forward pre-ACL and inverse post-ACL can only attest the
    baseline/rollback catalog. Installed catalog requires post-COMMIT audit.
    """
    expected = {"baseline": "baseline_catalog", "installed": "installed_catalog",
                "inverse": "rollback_catalog"}
    require(phase in expected, "R4G_CATALOG_PHASE")
    pid = _admin(admin, review, guard)
    if validation_manifest is not None:
        from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_lab as lab
        from .md08_f5d_site import _root_pin
        require(v.LAB_EXECUTION_READY and not deadline.LIVE_ENABLED and not ops.ENABLED,
                "R4G_LAB_CATALOG_OFF")
        raw=v._read(v.MANIFEST,65536)
        v._guard_manifest(validation_manifest,raw,_root_pin(v.ANCHOR),None)
        require(lab.identity(admin,validation_manifest,guard)["generation"]==review["sql_generation"],
                "R4G_LAB_CATALOG_ID")
        loaded=lab.loaded_metadata
    else:loaded=site.loaded_metadata
    guard()
    before = loaded(admin)
    guard()
    rows = admin.execute(site.CATALOG_SQL).fetchall()
    guard()
    require(type(rows) is list and 0 < len(rows) <= 8192, "R4G_CATALOG_ROWS")
    from .md08_f5d_evidence import encode
    require(len(encode(rows)) <= 2097152, "R4G_CATALOG_CAP")
    digest = fingerprint(rows)
    require(digest == review[expected[phase]] and ops.hex64(digest)
            and (phase != "baseline" or len(rows) == 189), "R4G_CATALOG_PIN")
    require(loaded(admin) == before and _admin(admin, review, guard) == pid,
            "R4G_CATALOG_GENERATION")
    guard()
    return {"scope": "OBSERVATION_NOT_INDEPENDENT_PIN", "phase": phase,
            "catalog": digest, "rows": len(rows), "loaded": list(before), "production_admission": "HOLD"}


def peer_observation(admin, allowed_client, comparison_client, review, *, comparison_address, begun, guard, expected_loaded=None):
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
    require(expected_loaded is None or before == expected_loaded, "R4G_PEER_GENERATION")
    first = _client(admin, allowed_client, {"user": "folio", "address": source, "ssl": False},
                    review["cluster"], begun, guard)
    second = _client(admin, comparison_client, {"user": "folio", "address": other, "ssl": False},
                     review["cluster"], begun, guard)
    require(len({admin_pid, first, second}) == 3 and site.loaded_metadata(admin) == before
            and _admin(admin, review, guard) == admin_pid, "R4G_PEER_DRIFT")
    guard()
    from .md08_f5d_evidence import encode
    return {"scope": "AUTHENTICATED_EXISTING_SERVICE_PEER_ONLY", "distinct_pg_seen": True,
            "observed": {"cluster": review["cluster"], "loaded": list(before),
                "admin_pid": admin_pid, "relay_pid": first, "comparison_pid": second,
                "relay_sha": ops.digest(encode(source)), "comparison_sha": ops.digest(encode(other)),
                "observed_wall": time.time()},
            "writer_authentication": "NOT_TESTED", "wrong_source_denial": "NOT_TESTED",
            "production_admission": "HOLD"}


CATALOG_REQUESTS = transition.CATALOG_REQUESTS
CATALOG_PURPOSE = "F5N_R4G_POST_ACL_CATALOG_V1"


def catalog_path(run, phase):
    path = transition._proof_path(run, phase)
    return path.with_name(path.name+".r4g-catalog")


def request_catalog(machine, phase, expected, generation, hba, loaded, proof):
    """Build a post-COMMIT challenge using the same phase budget."""
    from .md08_f5d_evidence import encode
    now, mono = time.time(), time.monotonic()
    cap = min(5., machine.require_budget())
    require(machine.budget.phase == phase, "R4G_CATALOG_PHASE")
    value = {"purpose": CATALOG_PURPOSE, "run": machine.review_sha, "phase": phase,
             "expected": expected, "loaded": [generation,hba,loaded],
             "phase_proof": ops.digest(encode(proof)), "requested": now, "requested_mono": mono,
             "expires": now+cap, "mono_end": mono+cap, "production_admission": "HOLD"}
    return value


def validate_catalog_request(value, phase, run, review, proof, phase_record, *, now, mono):
    from .md08_f5d_evidence import encode
    require(type(value) is dict and set(value) == {"purpose","run","phase","expected","loaded",
            "phase_proof","requested","requested_mono","expires","mono_end","production_admission"}
            and value["purpose"] == CATALOG_PURPOSE and value["run"] == run
            and value["phase"] == phase and value["production_admission"] == "HOLD"
            and value["phase_proof"] == ops.digest(encode(proof))
            and value["loaded"] == [proof["generation"],proof["hba"],proof["reload"]],
            "R4G_CATALOG_REQUEST")
    allowed = {"forward": {"installed"}, "inverse": {"baseline","inverse"}}
    require(value["expected"] in allowed[phase], "R4G_CATALOG_EXPECTED")
    require(all(type(value[k]) in (float,int) and math.isfinite(value[k])
                for k in ("requested","requested_mono","expires","mono_end"))
            and proof["observed"] <= value["requested"] <= now < value["expires"]
            <= min(value["requested"]+5,phase_record["phase_wall_end"],review["expires"])
            and value["requested_mono"] <= mono < value["mono_end"] <=
            min(value["requested_mono"]+5,phase_record["phase_mono_end"]),
            "R4G_CATALOG_DEADLINE")
    return value


def catalog_receipt(request, observation, observed, observed_mono):
    from .md08_f5d_evidence import encode
    return {"purpose": CATALOG_PURPOSE, "request_sha": ops.digest(encode(request)),
            "run": request["run"], "phase": request["phase"], "observation": observation,
            "observed": observed, "observed_mono": observed_mono,
            "production_admission": "HOLD"}


def verify_catalog_receipt(receipt, request, review):
    obs = receipt["observation"]
    expected = {"baseline": "baseline_catalog", "installed": "installed_catalog",
                "inverse": "rollback_catalog"}
    observed, mono = receipt["observed"], receipt["observed_mono"]
    require(all(type(v) in (float,int) and math.isfinite(v) for v in (observed,mono))
            and request["requested"] <= observed < request["expires"]
            and request["requested_mono"] <= mono < request["mono_end"]
            and abs((observed-request["requested"])-(mono-request["requested_mono"])) <= .05
            and receipt == catalog_receipt(request, obs, observed, mono) and type(obs) is dict
            and set(obs) == {"scope","phase","catalog","rows","loaded","production_admission"}
            and obs["scope"] == "OBSERVATION_NOT_INDEPENDENT_PIN"
            and obs["production_admission"] == "HOLD"
            and obs["phase"] == request["expected"] and obs["loaded"] == request["loaded"]
            and obs["catalog"] == review[expected[obs["phase"]]]
            and type(obs["rows"]) is int and 0 < obs["rows"] <= 8192
            and (obs["phase"] != "baseline" or obs["rows"] == 189), "R4G_CATALOG_RECEIPT")
    return receipt


def verify_peer_observation(proof, review=None):
    value=proof.get("peer_observation")
    legacy={"scope": "AUTHENTICATED_EXISTING_SERVICE_PEER_ONLY", "distinct_pg_seen": True,
        "writer_authentication": "NOT_TESTED", "wrong_source_denial": "NOT_TESTED",
        "production_admission": "HOLD"}
    require(type(value) is dict and {k:v for k,v in value.items() if k!="observed"}==legacy,
            "R4G_PEER_RECEIPT")
    if review is None and "observed" not in value:
        # Legacy historical shape only, not an independent measured review.
        return
    from .md08_f5d_evidence import encode
    o=value.get("observed")
    require(type(o) is dict and set(o)=={"cluster","loaded","admin_pid","relay_pid","comparison_pid",
            "relay_sha","comparison_sha","observed_wall"} and review is not None
            and o["cluster"]==review["cluster"]==proof["cluster"]
            and o["loaded"]==[proof["generation"],proof["hba"],proof["reload"]]
            and o["relay_sha"]==ops.digest(encode(review["source"]))
            and o["comparison_sha"]==ops.digest(encode(_comparison(review)))
            and o["relay_sha"]!=o["comparison_sha"]
            and all(type(o[k]) is int and o[k]>0 for k in ("admin_pid","relay_pid","comparison_pid"))
            and len({o[k] for k in ("admin_pid","relay_pid","comparison_pid")})==3
            and type(o["observed_wall"]) in (int,float)
            and proof["started"]<=o["observed_wall"]<=proof["observed"],
            "R4G_PEER_SERVER_WITNESS")
