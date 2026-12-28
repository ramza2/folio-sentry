"""R4-E-R1: DB-only pre-arm contracts; never issue approvals or mutate MD06."""
from dataclasses import dataclass
from datetime import datetime, timezone
import math
import json
import os
from pathlib import Path
import stat
import sys
import time

from . import md08_f5d_ops as ops, md08_f5d_transition as tx, md08_f5n_safety as safety
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require

ANCHOR = Path("/etc/folio-sentry/f5n-db-prearm.sha256")
RUNTIME = Path("/opt/folio-sentry/f5n-db-runtime")
PURPOSE = "F5N_DB_ONLY_INDEPENDENT_PREARM_V1"
CATALOG_SCOPE = "ACTUAL_PRODUCTION_INDEPENDENT_REVIEW"
CANDIDATE_HISTORY = "38c386f68923f01e5361595fa2b91cee76ea6aa5d0eaec99cb9003e901134009"
OBSERVATION_SECONDS = 60
PROBE_SECONDS = 5
BUDGET_RECORD = "f5n-db-transition.budget.json"
REQUEST_NAMES = {p: "f5n-db-transition."+p+".request.json" for p in ("forward", "inverse")}
REVIEW_KEYS = ("db_cid", "sql_generation", "load_generation", "projection",
               "baseline_catalog", "installed_catalog", "rollback_catalog",
               "candidate_hba", "candidate_tls", "baseline_hba", "baseline_tls")
FIELDS = set(REVIEW_KEYS) | {"purpose", "review_sha", "catalog_scope", "catalog_evidence",
    "acl_program", "candidate_history", "runtime_tree", "md06_generation",
    "md06_observation", "checker_tree", "watchdog_identity",
    "md06_previous_projection", "md06_refresh_receipt"}


def sql_program_pin():
    # Bind statement order and all exact SQL bytes, not just counts.
    return ops.digest(encode({"install": list(tx.INSTALL), "remove": list(tx.REMOVE),
        "preflight": tx.PREFLIGHT, "revoke_guard": tx.REVOKE_GUARD}))


@dataclass(frozen=True)
class WorkEnvelope:
    forward: float
    inverse: float


def work_envelope():
    # Necessary reservation for the admitted per-step maximum. NOT a measured
    # end-to-end WCET: reload, COMMIT, history, checks and I/O add further work.
    return WorkEnvelope(len(tx.INSTALL)*safety.SQL_STEP_SECONDS,
                        len(tx.REMOVE)*safety.SQL_STEP_SECONDS)


def require_full_window(budget, *, wall=None, monotonic=None):
    workload = work_envelope()
    require(budget.phase == "forward", "DB_BUDGET_PHASE")
    require(budget.guard(wall=wall, monotonic=monotonic) >= workload.forward
            and safety.INVERSE_RESERVE_SECONDS >= workload.inverse,
            "DB_AGGREGATE_TIME_RESERVE")


def require_static_feasible():
    w = work_envelope()
    require(w.forward + max(w.inverse, safety.INVERSE_RESERVE_SECONDS)
            <= OBSERVATION_SECONDS and w.inverse <= safety.INVERSE_RESERVE_SECONDS,
            "DB_AGGREGATE_TIME_RESERVE")


def validate_prearm(document, review, review_sha):
    require(type(document) is dict and set(document) == FIELDS, "DB_PREARM_SCHEMA")
    require(document["purpose"] == PURPOSE and document["catalog_scope"] == CATALOG_SCOPE
            and document["review_sha"] == review_sha, "DB_PREARM_SCOPE")
    require(all(document[k] == review[k] for k in REVIEW_KEYS), "DB_PREARM_BINDING")
    require(all(ops.hex64(document[k]) for k in ("catalog_evidence", "acl_program",
        "candidate_history", "runtime_tree", "checker_tree", "watchdog_identity", "md06_previous_projection", "md06_refresh_receipt", "review_sha", *REVIEW_KEYS)),
        "DB_PREARM_DIGEST")
    require(document["acl_program"] == sql_program_pin()
            and document["candidate_history"] == CANDIDATE_HISTORY, "DB_PREARM_SOURCE")
    require(type(document["md06_generation"]) is str and 0 < len(document["md06_generation"]) <= 128
            and type(document["md06_observation"]) is str
            and 0 < len(document["md06_observation"]) <= 64, "DB_PREARM_MD06")
    require(document["md06_previous_projection"] != document["projection"], "DB_PREARM_MD06_NOT_REFRESHED")
    observation_epoch(document)
    return document


def observation_epoch(document):
    try:
        value = datetime.fromisoformat(document["md06_observation"])
        require(value.tzinfo is not None and value.utcoffset() == timezone.utc.utcoffset(value),
                "DB_PREARM_MD06_TIME")
        return value.timestamp()
    except (ValueError, OverflowError, TypeError):
        raise tx.Hold("DB_PREARM_MD06_TIME") from None


def validate_md06_refresh_receipt(raw, document):
    receipt = json.loads(raw)
    require(type(receipt) is dict and encode(receipt) == raw
            and set(receipt) == {"purpose","before","after","generation","observed"},
            "DB_MD06_REFRESH_SCHEMA")
    require(receipt == {"purpose":"MD06_LINKED_REFRESH_REVIEW_V1",
        "before":document["md06_previous_projection"], "after":document["projection"],
        "generation":document["md06_generation"], "observed":document["md06_observation"]},
        "DB_MD06_REFRESH_BINDING")
    require(receipt["before"] != receipt["after"], "DB_PREARM_MD06_NOT_REFRESHED")


def validate_catalog_evidence(raw, document):
    evidence = json.loads(raw)
    require(encode(evidence) == raw and type(evidence) is dict
            and set(evidence) == {"scope", "db_cid", "sql_generation", "load_generation",
                                  "acl_program", "baseline_catalog", "installed_catalog",
                                  "rollback_catalog", "source_receipt"},
            "DB_CATALOG_EVIDENCE_SCHEMA")
    require(evidence["scope"] == CATALOG_SCOPE
            and ops.hex64(evidence["source_receipt"])
            and all(evidence[k] == document[k] for k in ("db_cid","sql_generation",
                "load_generation","acl_program","baseline_catalog","installed_catalog",
                "rollback_catalog")), "DB_CATALOG_EVIDENCE_BINDING")


def verify_snapshot(document, snapshot, *, now):
    from .md08_c4b_oneshot import snapshot_digest
    written = snapshot.observation_written_at
    require(math.isfinite(now) and 0 <= now-written.timestamp() <= OBSERVATION_SECONDS,
            "DB_PREARM_MD06_STALE")
    require(document["projection"] == snapshot_digest(snapshot)
            and document["md06_generation"] == snapshot.generation.generation_id
            and document["md06_observation"] == written.isoformat(), "DB_PREARM_MD06_BINDING")


def _sig(s):
    return (s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)



def watchdog_identity(info):
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 1000
            and stat.S_IMODE(info.st_mode) == 0o700, "DB_WATCHDOG_IDENTITY")
    return ops.digest(encode([info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode]))

def _directory(path):
    s = path.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_uid == 0 and not s.st_mode & 0o022
            and path.resolve(strict=True) == path, "DB_RUNTIME_DIRECTORY")
    return s


def immutable_tree(path):
    """Root-controlled staged tree, not the existing user-writable venv.
    Reject aliases, mutable entries, duplicate inodes and unbounded inventories.
    The root reviewer separately establishes provenance before pinning.
    """
    path = Path(path)
    require(path.is_absolute(), "DB_RUNTIME_DIRECTORY")
    for parent in (path, *path.parents):
        _directory(parent)
    files, seen, total = {}, set(), 0
    directories = {}
    def visit(directory):
        nonlocal total
        s = _directory(directory)
        names = sorted(os.listdir(directory))
        require(len(names) <= 10000 and len(directories) < 10000, "DB_RUNTIME_CAP")
        relative = directory.relative_to(path).as_posix()
        directories[relative] = {"mode": stat.S_IMODE(s.st_mode), "names": names}
        for name in names:
            p = directory/name
            info = p.lstat()
            if stat.S_ISDIR(info.st_mode):
                visit(p)
                continue
            require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
                    and not info.st_mode & 0o022 and info.st_nlink == 1
                    and (info.st_dev, info.st_ino) not in seen
                    and info.st_size <= 128*1024*1024, "DB_RUNTIME_FILE")
            seen.add((info.st_dev, info.st_ino))
            total += info.st_size
            require(len(files) < 10000 and total <= 512*1024*1024, "DB_RUNTIME_CAP")
            fd = os.open(p, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as stream:
                require(_sig(info) == _sig(os.fstat(stream.fileno())), "DB_RUNTIME_RACE")
                raw = stream.read(info.st_size+1)
                require(len(raw) == info.st_size and _sig(info) == _sig(os.fstat(stream.fileno()))
                        == _sig(p.lstat()), "DB_RUNTIME_RACE")
            files[p.relative_to(path).as_posix()] = {
                "mode": stat.S_IMODE(info.st_mode), "size": info.st_size, "sha256": ops.digest(raw)}
        require(_sig(s) == _sig(directory.lstat()) and names == sorted(os.listdir(directory)),
                "DB_RUNTIME_RACE")
    visit(path)
    require(bool(files), "DB_RUNTIME_EMPTY")
    return ops.digest(encode({"directories": directories, "files": files}))


def verify_runtime(document):
    require(sys.flags.isolated == 1 and sys.dont_write_bytecode
            and Path(sys.prefix) == RUNTIME/"venv"
            and Path(sys.executable).is_relative_to(RUNTIME/"venv")
            and Path(__file__).resolve().is_relative_to(RUNTIME), "DB_RUNTIME_BINDING")
    require(immutable_tree(RUNTIME) == document["runtime_tree"], "DB_RUNTIME_PIN")
    require(immutable_tree(RUNTIME/"checker") == document["checker_tree"], "DB_CHECKER_PIN")


def phase_request(*, review, review_sha, phase, generation, hba, loaded, started, budget):
    require(phase in REQUEST_NAMES and budget.phase == phase, "DB_REQUEST_PHASE")
    now, mono = time.time(), time.monotonic()
    # Forward may not borrow from inverse; both share hard wall/monotonic end.
    left = budget.guard(wall=now, monotonic=mono)
    reserve = safety.INVERSE_RESERVE_SECONDS if phase == "forward" else 0
    phase_end = min(now+PROBE_SECONDS, now+left, budget.wall_end-reserve)
    return {"purpose": PURPOSE, "review_sha": review_sha, "phase": phase,
            "challenge": review["forward_challenge" if phase == "forward" else "rollback_challenge"],
            "generation": generation, "hba": hba, "reload": loaded, "phase_started": started,
            "requested": now, "expires": phase_end,
            "wall_end": budget.wall_end, "monotonic_end": budget.monotonic_end,
            "phase_monotonic_end": min(mono+left, mono+PROBE_SECONDS, budget.monotonic_end-reserve)}


def validate_request(request, review, review_sha, phase, *, now, monotonic):
    require(type(request) is dict and set(request) == {"purpose","review_sha","phase","challenge",
        "generation","hba","reload","phase_started","requested","expires","wall_end",
        "monotonic_end","phase_monotonic_end"}, "DB_REQUEST_SCHEMA")
    require(phase in REQUEST_NAMES and request["purpose"] == PURPOSE
            and request["review_sha"] == review_sha and request["phase"] == phase
            and request["challenge"] == review["forward_challenge" if phase == "forward"
                                               else "rollback_challenge"], "DB_REQUEST_BINDING")
    require(all(ops.hex64(request[k]) for k in ("generation", "hba")), "DB_REQUEST_GENERATION")
    require(all(type(request[k]) in (int,float) and math.isfinite(request[k]) for k in
        ("reload","phase_started","requested","expires","wall_end","monotonic_end",
         "phase_monotonic_end")), "DB_REQUEST_CLOCK")
    reserve = safety.INVERSE_RESERVE_SECONDS if phase == "forward" else 0
    require(request["phase_started"] <= request["reload"] <= request["requested"] <= now
            < request["expires"] <= request["requested"]+PROBE_SECONDS
            and request["expires"] <= request["wall_end"]-reserve
            and request["wall_end"] <= review["expires"]
            and monotonic < request["phase_monotonic_end"] <= request["monotonic_end"]-reserve,
            "DB_REQUEST_DEADLINE")


def verify_request_receipt(proof, request, review, review_sha, phase, *, now, monotonic):
    validate_request(request, review, review_sha, phase, now=now, monotonic=monotonic)
    require(proof.get("request_sha") == ops.digest(encode(request))
            and type(proof.get("started")) in (int,float)
            and proof["started"] >= request["requested"], "DB_PROBE_REQUEST_BINDING")


def budget_record(review_sha, prearm_sha, budget):
    require(ops.hex64(review_sha) and ops.hex64(prearm_sha) and budget.phase == "forward",
            "DB_BUDGET_BINDING")
    budget.guard()
    return {"purpose": PURPOSE, "review_sha": review_sha, "prearm_sha": prearm_sha,
            "wall_end": budget.wall_end, "monotonic_end": budget.monotonic_end,
            "inverse_reserve": safety.INVERSE_RESERVE_SECONDS}


def verify_budget_record(record, request, review_sha, prearm_sha, document=None):
    require(type(record) is dict and set(record) == {"purpose","review_sha","prearm_sha",
        "wall_end","monotonic_end","inverse_reserve"}, "DB_BUDGET_RECORD_SCHEMA")
    require(record["purpose"] == PURPOSE and record["review_sha"] == review_sha
            and record["prearm_sha"] == prearm_sha
            and record["inverse_reserve"] == safety.INVERSE_RESERVE_SECONDS,
            "DB_BUDGET_BINDING")
    require(all(type(record[k]) in (float,int) and math.isfinite(record[k])
                for k in ("wall_end","monotonic_end"))
            and request["wall_end"] <= record["wall_end"]
            and request["monotonic_end"] <= record["monotonic_end"], "DB_BUDGET_EXTENSION")
    if document is not None:
        require(record["wall_end"] <= observation_epoch(document)+OBSERVATION_SECONDS,
                "DB_BUDGET_MD06_EXTENSION")
