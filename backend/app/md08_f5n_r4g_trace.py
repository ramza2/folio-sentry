"""Passive, in-memory R7 execution measurement. Never issues a trusted pin.

The only public result is UNREVIEWED_CAPTURE. The live transition entry still
requires every existing root anchor and hard gate. No replay or lab override.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import math
import os
import time

from .md08_f5d_transition import Hold, require
from .md08_f5d_evidence import encode
from . import md08_f5d_ops as ops

ACTIVE = ContextVar("f5n_r4g_trace", default=None)
BINDINGS = ("runtime_tree", "checker_tree", "acl_program", "candidate_history")
PURPOSE = "F5N_R4G_UNREVIEWED_CAPTURE_V1"
TOLERANCE = .05


def pair():
    """Bound wall/monotonic sampling skew; never substitute an event time."""
    first = time.monotonic()
    wall = time.time()
    last = time.monotonic()
    require(all(math.isfinite(x) and x >= 0 for x in (first, wall, last))
            and 0 <= last-first <= TOLERANCE, "R4G_CLOCK_PAIR")
    return wall, (first+last)/2


class Trace:
    def __init__(self):
        self.pid = os.getpid()
        self.wall, self.mono = {}, {}
        self.bindings = None
        self.run = None
        self.refresh_digest = None
        self.refresh_pin = None
        self.refresh_binding = None
        self.published = False
        self.invalid = False
        self.phase = None
        self.failure = None
        self.fault = None
        self.acl_commit_session = None
        self.open_sessions = set()
        self.sessions = {"forward": 0, "inverse": 0}
        self.outcome = None
        self.final_receipts = None
        self.finished = False

    def _put(self, name, stamp=None):
        require(not self.invalid and not self.finished and self.pid == os.getpid()
                and name not in self.wall, "R4G_TRACE_STATE")
        wall, mono = pair() if stamp is None else stamp
        require(all(type(x) in (float, int) and math.isfinite(x) and x >= 0 for x in (wall, mono))
                and (not self.wall or (wall >= next(reversed(self.wall.values()))
                     and mono >= next(reversed(self.mono.values())))), "R4G_TRACE_ORDER")
        self.wall[name], self.mono[name] = wall, mono

    def refresh_clock(self):
        """Call at the actual shared-clock selection, not at journal review."""
        require(ACTIVE.get() is self and not self.wall, "R4G_REFRESH_ONCE")
        self._put("refresh")
        return datetime.fromtimestamp(self.wall["refresh"], timezone.utc)

    def bind_refresh(self, before, after, document, proof, source):
        """Only exact original linked snapshots; validate R7 source and proof.

        The caller supplies already captured original bytes, not a clock.
        This records candidate evidence only, never a readiness pin.
        """
        from . import md08_f5n_ready as ready, md08_f5n_measured as measured
        require(ACTIVE.get() is self and not self.published and set(self.wall) == {"refresh"},
                "R4G_REFRESH_STATE")
        require(ready.validate_refresh(encode(proof), document) == proof
                and ready.refresh_material(before, after, document, proof["source_receipt"]) == proof,
                "R4G_REFRESH_PROOF")
        digests = measured.refresh_source_digests(source, proof)
        require(abs(datetime.fromisoformat(proof["observation"]).timestamp()-self.wall["refresh"]) <= .000001,
                "R4G_REFRESH_CLOCK")
        self.refresh_digest = ops.digest(source)
        self.refresh_pin = ops.digest(encode(proof))
        self.refresh_binding = {k: document[k] for k in ("projection", "md06_generation",
            "md06_observation", "md06_refresh_receipt", "md06_previous_projection")}
        self.published = True
        return digests

    def reserved(self, machine):
        from . import md08_f5n_deadline as d
        budget = machine.budget
        require(self.published and set(self.wall) == {"refresh"} and type(budget) is d.Deadline
                and budget.phase == "forward" and ops.hex64(machine.review_sha),
                "R4G_RESERVE_STATE")
        doc = machine.prearm_document
        require(self.refresh_binding == {k: doc[k] for k in ("projection", "md06_generation",
                    "md06_observation", "md06_refresh_receipt", "md06_previous_projection")}
                and machine.deadline_ready.bound["refresh_evidence"] == self.refresh_pin,
                "R4G_RESERVE_REFRESH_PIN")
        self.bindings = {k: doc[k] for k in BINDINGS}
        require(all(ops.hex64(v) for v in self.bindings.values()), "R4G_TRACE_BINDINGS")
        # These are the exact absolute clock inputs of Deadline.reserve, not
        # a new measurement taken after durable reservation or a backdated guess.
        self._put("reserved", (budget.wall_end-55, budget.monotonic_end-55))
        require(abs(datetime.fromisoformat(doc["md06_observation"]).timestamp()-self.wall["refresh"]) <= .000001,
                "R4G_RESERVE_REFRESH")
        self.run, self.phase = machine.review_sha, "forward"
        self.sessions["forward"] += len(self.open_sessions)

    def session_open(self, session):
        require(id(session) not in self.open_sessions, "R4G_SESSION_REPLAY")
        self.open_sessions.add(id(session))
        if self.phase is not None:
            self.sessions[self.phase] += 1

    def session_closed(self, session):
        require(id(session) in self.open_sessions, "R4G_SESSION_ID")
        self.open_sessions.remove(id(session))
        if self.acl_commit_session == id(session):
            self.acl_commit_session = None

    def session_commit_ack(self,session):
        if self.acl_commit_session==id(session):
            self.acl_commit_session=None

    def acl_commit_expected(self, session):
        require(self.phase == "forward" and id(session) in self.open_sessions
                and self.acl_commit_session is None, "R4G_ACL_COMMIT_SESSION")
        self.acl_commit_session = id(session)

    def session_failure(self, session, commit_dispatched, timeout, operation=None):
        if self.phase == "forward" and id(session) in self.open_sessions:
            require(self.failure is None, "R4G_MULTIPLE_FAILURES")
            self.failure = (pair(), "COMMIT_UNCERTAIN" if commit_dispatched else
                            "TIMEOUT" if timeout else "OTHER")
            self.fault = {"operation": operation, "fully_dispatched_commit": commit_dispatched,
                          "timeout": timeout, "acl_commit": id(session) == self.acl_commit_session,
                          "wall": self.failure[0][0], "mono": self.failure[0][1]}

    def forward_end(self, machine, code=None):
        require(self.phase == "forward" and not self.open_sessions
                and not getattr(machine, "session_unreaped", False), "R4G_FORWARD_CLEANUP")
        if code is not None and self.failure is not None and code == "DB_R2_SQL_OUTCOME_UNCERTAIN":
            self._put("forward_work_end", self.failure[0])
        else:
            self._put("forward_work_end")
        self._put("forward_closed")

    def inverse_start(self, machine, stamp):
        require(self.phase == "forward" and "forward_closed" in self.wall
                and not self.open_sessions and machine.budget.phase == "inverse",
                "R4G_INVERSE_STATE")
        self._put("inverse_started", stamp)
        self.phase = "inverse"

    def inverse_end(self, machine):
        require(self.phase == "inverse" and not self.open_sessions
                and not getattr(machine, "session_unreaped", False), "R4G_INVERSE_CLEANUP")
        # Conservative: successful inverse work includes last admin close.
        self._put("inverse_work_end")
        self._put("inverse_closed")

    def complete(self, machine, outcome):
        from . import md08_f5n_deadline as d, md08_f5n_transition as n
        require(not self.open_sessions and not getattr(machine, "session_unreaped", False)
                and self.run == machine.review_sha and not os.path.lexists(machine.root/d.LATE_RECORD),
                "R4G_FINAL_STATE")
        result = ops.read(machine.root/n.RESULT)
        final = ops.read(machine.root/d.FINAL_RECORD)
        import json
        rec, obs = json.loads(result), json.loads(final)
        require(rec["status"] == "HOLD" and rec["candidate_status"] == outcome.status
                and rec["candidate_code"] == outcome.code and rec["review_sha"] == self.run
                and rec["production_admission"] == "HOLD" and obs["review_sha"] == self.run
                and obs["result_sha"] == ops.digest(result)
                and obs["candidate_status"] == outcome.status and obs["production_admission"] == "HOLD",
                "R4G_FINAL_RECEIPT")
        machine.budget.final_guard()
        self._put("final")
        self.outcome = outcome
        self.final_receipts = {"result": ops.digest(result), "observation": ops.digest(final)}
        self.finished = True

    def fault_capture(self):
        require(self.finished and not self.invalid, "R4G_TRACE_INCOMPLETE")
        return {"scope":"UNREVIEWED_FAULT_CAPTURE", "run":self.run,
                "fault":self.fault, "production_admission":"HOLD"}

    def candidate(self):
        """No ready-schema output or root publication, even on success."""
        from . import md08_f5n_measured as measured
        require(self.finished and not self.invalid and self.pid == os.getpid()
                and self.sessions["forward"] > 0,
                "R4G_TRACE_INCOMPLETE")
        if self.outcome.status == "PASS_DB_TRANSITION_ONLY" and self.outcome.inverse == "NOT_REQUIRED":
            require(self.failure is None and self.phase == "forward", "R4G_SCENARIO")
            scenario = "forward_verified"
        else:
            require(self.outcome.status == "HOLD" and self.outcome.stage == "FORWARD"
                    and self.outcome.code == "DB_R2_SQL_OUTCOME_UNCERTAIN"
                    and self.outcome.inverse == "VERIFIED" and self.failure is not None
                    and self.phase == "inverse" and self.sessions["inverse"] > 0, "R4G_SCENARIO")
            scenario = {"TIMEOUT": "forward_timeout_inverse_verified",
                        "COMMIT_UNCERTAIN": "commit_uncertain_inverse_verified"}.get(self.failure[1])
            require(scenario is not None and self.fault is not None
                    and (scenario != "commit_uncertain_inverse_verified" or
                         self.fault["acl_commit"] and self.fault["operation"] == "commit"),
                    "R4G_SCENARIO")
        names = tuple(k for k in measured.EVENTS if scenario != "forward_verified" or not k.startswith("inverse"))
        require(tuple(self.wall) == tuple(self.mono) == names, "R4G_TRACE_EVENTS")
        return {"purpose": PURPOSE, "scope": "UNREVIEWED_CAPTURE", "production_admission": "HOLD",
                "run": self.run, "scenario": scenario, "wall": dict(self.wall), "mono": dict(self.mono),
                "bindings": dict(self.bindings), "refresh_source": self.refresh_digest,
                "final_receipts": dict(self.final_receipts), "sessions": dict(self.sessions)}


@contextmanager
def collect():
    """One in-process trace. Does not invoke or permit any live operation."""
    require(ACTIVE.get() is None, "R4G_TRACE_NESTED")
    trace = Trace()
    token = ACTIVE.set(trace)
    try:
        yield trace
    except BaseException:
        trace.invalid = True
        raise
    finally:
        ACTIVE.reset(token)


def note(event, *args):
    """Passive hook: recorder failure invalidates evidence, not recovery.

    No callbacks, caller-provided clocks, disk I/O (except final readback),
    retries or gate bypass. Without an explicit trace it is a no-op.
    """
    trace = ACTIVE.get()
    if trace is None or trace.invalid:
        return
    try:
        require(trace.pid == os.getpid(), "R4G_TRACE_PROCESS")
        getattr(trace, event)(*args)
    except Exception:
        trace.invalid = True


def review_candidates(candidates, document):
    """Review independent captures for coverage and exact R7 bounds.

    It deliberately returns only a HOLD-scoped digest and statistics. The
    independent authority must establish actual path provenance separately.
    """
    from . import md08_f5n_measured as m, md08_f5n_ready as ready, md08_f5n_deadline as d
    require(type(candidates) is list and 3 <= len(candidates) <= 100,
            "R4G_SAMPLE_COUNT")
    bound = {k: document[k] for k in BINDINGS}
    require(all(ops.hex64(v) for v in bound.values()), "R4G_TRACE_BINDINGS")
    samples = []
    receipts, refreshes = set(), set()
    for c in candidates:
        require(type(c) is dict and set(c) == {"purpose", "scope", "production_admission",
                "run", "scenario", "wall", "mono", "bindings", "refresh_source", "final_receipts", "sessions"}
                and c["purpose"] == PURPOSE and c["scope"] == "UNREVIEWED_CAPTURE"
                and c["production_admission"] == "HOLD" and c["bindings"] == bound
                and ops.hex64(c["refresh_source"]) and c["refresh_source"] not in refreshes
                and type(c["final_receipts"]) is dict and set(c["final_receipts"]) == {"result", "observation"}
                and all(ops.hex64(x) and x not in receipts for x in c["final_receipts"].values())
                and len(set(c["final_receipts"].values())) == 2
                and type(c["sessions"]) is dict and set(c["sessions"]) == {"forward", "inverse"}
                and type(c["sessions"]["forward"]) is int and c["sessions"]["forward"] > 0
                and type(c["sessions"]["inverse"]) is int
                and (c["sessions"]["inverse"] == 0 if c["scenario"] == "forward_verified"
                     else c["sessions"]["inverse"] > 0), "R4G_SAMPLE_BINDING")
        refreshes.add(c["refresh_source"])
        receipts.update(c["final_receipts"].values())
        samples.append({k: c[k] for k in ("run", "scenario", "wall", "mono")})
    # Reuse the R7 validator internally. Never export the transient validation
    # representation or use it to satisfy an anchor or readiness gate.
    source = encode({"purpose": m.TIMING_PURPOSE, "scope": "REAL_REVIEWED_COMPLETE_PATH",
                     "samples": samples, **bound})
    summary = {"purpose": ready.PURPOSE, "scope": "REAL_REVIEWED_COMPLETE_PATH",
               "source_receipt": ops.digest(source), "sample_count": len(samples),
               "forward": d.FORWARD_SECONDS, "inverse": d.INVERSE_SECONDS,
               "final": d.FINAL_SECONDS, "refresh_to_reserve": d.ARM_AGE_SECONDS, **bound}
    ready.validate_timing(encode(summary), document)
    m.timing_source(source, summary)
    maxima = dict.fromkeys(("forward", "inverse", "final", "refresh_to_reserve"), 0.)
    for sample in samples:
        for clock in ("wall", "mono"):
            e = sample[clock]
            final_start = e.get("inverse_closed", e["forward_closed"])
            values = {"forward": e.get("inverse_started", e["forward_closed"])-e["reserved"],
                      "inverse": e["inverse_closed"]-e["inverse_started"] if "inverse_started" in e else 0.,
                      "final": e["final"]-final_start, "refresh_to_reserve": e["reserved"]-e["refresh"]}
            maxima = {k: max(maxima[k], v) for k, v in values.items()}
    return {"purpose": "F5N_R4G_CAPTURE_REVIEW_V1", "scope": "UNREVIEWED_CAPTURE",
            "candidate_digest": ops.digest(encode(candidates)), "sample_count": len(samples),
            "maxima": maxima, "independent_provenance": "REQUIRED",
            "production_admission": "HOLD"}


def _audit_phase_records(candidate, records, *, expected_pin, review, document, bound, validation=None):
    """Cross-check separately archived original execution records, no issuance.

    The expected bundle digest must be independently reviewed outside the
    measured process; this function cannot establish its provenance. A
    successful review is still not a timing anchor or authorization.
    """
    import json
    from . import md08_f5n_transition as n, md08_f5n_deadline as d, md08_f5n_prearm as p
    from . import md08_f5n_ready as ready
    run = candidate["run"]
    inverse = candidate["scenario"] != "forward_verified"
    phases = ("forward", "inverse") if inverse else ("forward",)
    required = {n.ATTEMPT, n.FORWARD, n.RESULT, d.FINAL_RECORD, p.BUDGET_RECORD}
    if inverse:
        required.add(n.INVERSE)
    for phase in phases:
        required.update((d.PHASE_RECORDS[phase], p.REQUEST_NAMES[phase],
                         phase+".root-proof", phase+".root-witness"))
    require(type(records) is dict and set(records) == required and all(type(v) is bytes
            and 0 < len(v) <= 65536 for v in records.values()), "R4G_RECORD_SET")
    require(ops.hex64(expected_pin) and expected_pin == ops.digest(encode(
        {k: ops.digest(v) for k, v in records.items()})), "R4G_RECORD_PIN")
    values = {k: json.loads(v) for k, v in records.items()}
    require(all(encode(v) == records[k] for k, v in values.items()), "R4G_RECORD_CANONICAL")
    require(candidate["purpose"] == PURPOSE and candidate["scope"] == "UNREVIEWED_CAPTURE"
            and candidate["production_admission"] == "HOLD"
            and candidate["bindings"] == {k: document[k] for k in BINDINGS}
            and run == bound["review"]
            and (ops.digest(encode(review))==run if validation is None else
                 document.get("review_sha",ops.digest(encode(review)))==run==validation["run"])
            and ops.digest(encode(document)) == bound["prearm"]
            and ready.binding(run, bound["prearm"], document, bound["timing"],
                              bound["refresh_evidence"]) == bound, "R4G_RECORD_BINDING")
    if validation is None:
        attempt={"purpose":n.PURPOSE,"review_sha":run,"approval":review["approval"],"production_admission":"HOLD"}
    else:
        from . import md08_f5n_r4g_validation as v
        require(review["approval"] is None and validation["run"]==run
                and validation["scenario"]==candidate["scenario"] and validation["purpose"]==v.PURPOSE,
                "R4G_VALIDATION_RECORD_SCOPE")
        attempt={"purpose":v.PURPOSE,"run":run,"scenario":candidate["scenario"],"production_admission":"HOLD"}
    require(values[n.ATTEMPT] == attempt
            and values[n.FORWARD] == {"review_sha": run, "phase": "forward"}
            and (not inverse or values[n.INVERSE] == {"review_sha": run, "phase": "inverse"}),
            "R4G_RECORD_RESERVATION")
    common, result, observation = (values[k] for k in (p.BUDGET_RECORD, n.RESULT, d.FINAL_RECORD))
    wall, mono = candidate["wall"], candidate["mono"]
    require(common["wall_end"] == wall["reserved"]+55 and common["monotonic_end"] == mono["reserved"]+55
            and datetime.fromisoformat(document["md06_observation"]).timestamp()-wall["refresh"] <= .000001
            and wall["refresh"]-datetime.fromisoformat(document["md06_observation"]).timestamp() <= .000001,
            "R4G_RECORD_COMMON")
    require(candidate["final_receipts"] == {"result": ops.digest(records[n.RESULT]),
            "observation": ops.digest(records[d.FINAL_RECORD])}
            and observation["result_sha"] == ops.digest(records[n.RESULT])
            and observation["review_sha"] == result["review_sha"] == run
            and result["purpose"] == n.PURPOSE and result["status"] == "HOLD"
            and result["code"] == "DB_R2_FINAL_CONFIRMATION_PENDING"
            and result["production_admission"] == observation["production_admission"] == "HOLD"
            and result["candidate_status"] == observation["candidate_status"] ==
                ("HOLD" if inverse else "PASS_DB_TRANSITION_ONLY")
            and result["candidate_code"] == ("DB_R2_SQL_OUTCOME_UNCERTAIN" if inverse else "NONE")
            and result["inverse"] == ("VERIFIED" if inverse else "NOT_REQUIRED")
            and result["stage"] == ("FORWARD" if inverse else "POSTCHECK"),
            "R4G_RECORD_RESULT")
    for clock, end, final_end, seen in (
            ("wall", "wall_end", "final_wall_end", "observed_wall"),
            ("mono", "monotonic_end", "final_monotonic_end", "observed_monotonic")):
        e = candidate[clock]
        require(observation[end] <= common[end]
                and e.get("inverse_closed", e["forward_closed"]) <= observation[seen] <= e["final"]
                < observation[final_end] <= observation[end], "R4G_RECORD_FINAL_TIME")
    witness_ids = []
    for phase in phases:
        record, req, proof, witness = (values[k] for k in (d.PHASE_RECORDS[phase],
            p.REQUEST_NAMES[phase], phase+".root-proof", phase+".root-witness"))
        start = "reserved" if phase == "forward" else "inverse_started"
        p.verify_budget_record(common, req, run, bound["prearm"], document)
        require(record["binding"] == bound and record["phase"] == phase
                and record["wall_end"] <= common["wall_end"] and record["mono_end"] <= common["monotonic_end"]
                and wall[start] <= req["phase_started"] <= req["requested"] <= proof["started"] <= proof["observed"]
                <= wall[phase+"_work_end"] and proof["observed"] < req["expires"] <= min(record["phase_wall_end"], req["requested"]+p.PROBE_SECONDS)
                and wall[start] < record["phase_wall_end"] <= min(wall[start]+23, record["wall_end"]-(32 if phase=="forward" else 7))
                and mono[start] < req["phase_monotonic_end"] <= record["phase_mono_end"]
                <= min(mono[start]+23, record["mono_end"]-(32 if phase=="forward" else 7))
                and proof["request_sha"] == ops.digest(records[p.REQUEST_NAMES[phase]]),
                "R4G_RECORD_PHASE")
        # Historical wall window is checked with actual receipt time. Monotonic
        # request expiration is checked against the archived phase cap above;
        # never reconstruct a hypothetical observed monotonic timestamp.
        n.verify_receipt(proof, review, run, phase, req["generation"], req["hba"], req["reload"],
                         req["phase_started"], proof["observed"])
        require(req["review_sha"] == run and req["phase"] == phase and req["purpose"] == p.PURPOSE
                and req["challenge"] == review["forward_challenge" if phase == "forward" else "rollback_challenge"]
                and witness["purpose"] == "F5N_R3_ROOT_PHASE_WITNESS" and witness["binding"] == bound
                and witness["phase"] == phase and witness["production_admission"] == "HOLD"
                and witness["checker_pid"] == record["checker_pid"] == witness["checker"]["pid"]
                and witness["common_sha"] == ops.digest(records[p.BUDGET_RECORD])
                and witness["phase_sha"] == ops.digest(records[d.PHASE_RECORDS[phase]])
                and len(witness["locks"]) == 3 and len({tuple(x) for x in witness["locks"]}) == 3,
                "R4G_RECORD_WITNESS")
        witness_ids.append((witness["parent"], witness["checker"], witness["locks"]))
    require(all(x == witness_ids[0] for x in witness_ids), "R4G_RECORD_WITNESS_DRIFT")
    return {"scope": "INDEPENDENT_RECORD_CONSISTENCY_NOT_AUTHORIZATION",
            "bundle_sha256": expected_pin, "run": run,
            "fault_provenance": "INDEPENDENT_WITNESS_REQUIRED", "production_admission": "HOLD"}


def _review_package(bundles, historical_r2):
    """Integrate independent original-source and run-record checks in memory.

    historical_r2 must be the separate stable re-read (review_r2()), not the
    console receipt. All data remains HOLD; no root anchor writer exists.
    """
    from . import md08_f5n_r4g_history as history, md08_f5n_ready as ready
    from . import md08_f5n_measured as m, md08_f5n_prearm as prearm
    require(historical_r2 == {"journal_sha256": history.PIN, "source_commit": history.SOURCE_COMMIT,
            "current_sha256": history.CURRENT, "production_admission": "HOLD",
            "scope": "HISTORICAL_PREPARATION_ONLY", "timing_evidence": False,
            "refresh_evidence": False}, "R4G_HISTORY_BINDING")
    require(type(bundles) is list and 3 <= len(bundles) <= 100, "R4G_SAMPLE_COUNT")
    candidates, verified = [], []
    for b in bundles:
        require(type(b) is dict and set(b) == {"candidate","archive","expected_pin","review",
                "document","bound","refresh_proof","refresh_source","catalog_evidence","refresh_receipt"},
                "R4G_PACKAGE_FIELDS")
        candidate, doc, review, bound = (b[k] for k in ("candidate","document","review","bound"))
        prearm.validate_prearm(doc, review, candidate["run"])
        proof = ready.validate_refresh(b["refresh_proof"], doc)
        require(ops.digest(b["refresh_proof"]) == bound["refresh_evidence"]
                and ops.digest(b["refresh_source"]) == candidate["refresh_source"] == proof["source_receipt"]
                and ops.digest(b["catalog_evidence"]) == doc["catalog_evidence"]
                and ops.digest(b["refresh_receipt"]) == doc["md06_refresh_receipt"],
                "R4G_PACKAGE_SOURCE_PIN")
        prearm.validate_catalog_evidence(b["catalog_evidence"], doc)
        prearm.validate_md06_refresh_receipt(b["refresh_receipt"], doc)
        m.refresh_source_digests(b["refresh_source"], proof)
        verified.append(audit_archive(candidate, b["archive"], expected_pin=b["expected_pin"],
                                      review=review, document=doc, bound=bound))
        candidates.append(candidate)
    timing = review_candidates(candidates, bundles[0]["document"])
    require(len({v["bundle_sha256"] for v in verified}) == len(verified), "R4G_PACKAGE_REPLAY")
    return {"scope": "INDEPENDENT_REVIEW_CANDIDATE_ONLY", "history": history.PIN,
            "timing": timing, "record_pins": [v["bundle_sha256"] for v in verified],
            "root_publication": "NOT_AUTHORIZED", "production_admission": "HOLD"}


def review_package(bundles):
    """Fixed historical pin must be independently re-read, not passed in."""
    from .md08_f5n_r4g_history import review_r2
    return _review_package(bundles, review_r2())


# A sealed root-owned archival copy is separate from the measured process.
# The pin includes every directory entry, its metadata, the exact candidate,
# the independently recorded fault and complete ownership/late inventory.
ARCHIVE_ROOT = "/home/ramza/.foliosentry-archive/evidence"
VALIDATION_ARCHIVE_ROOT = "/var/lib/folio-sentry/f5n-r4g-validation/independent-archives"
ARCHIVE_PURPOSE = "F5N_R4G_INDEPENDENT_COMPLETE_ARCHIVE_V1"


def _read_complete_archive(path, uid):
    import stat
    from pathlib import Path
    from .md08_f5n_r4g_history import signature
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path, "R4G_ARCHIVE_PATH")
    fd = os.open(path, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_NOATIME|os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        require(st.st_uid == uid and stat.S_IMODE(st.st_mode) == 0o700, "R4G_ARCHIVE_OWNER")
        names = sorted(os.listdir(fd))
        require(0 < len(names) <= 64, "R4G_ARCHIVE_COUNT")
        records, inventory = {}, {}
        for name in names:
            f = os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NOATIME|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=fd)
            with os.fdopen(f,"rb") as stream:
                first = os.fstat(stream.fileno())
                require(stat.S_ISREG(first.st_mode) and first.st_uid == uid and first.st_nlink == 1
                        and stat.S_IMODE(first.st_mode) == 0o600 and 0 < first.st_size <= 65536,
                        "R4G_ARCHIVE_FILE")
                raw = stream.read(65537)
                ident = signature(first)
                require(len(raw)==first.st_size and ident==signature(os.fstat(stream.fileno()))
                        ==signature(os.stat(name,dir_fd=fd,follow_symlinks=False)), "R4G_ARCHIVE_RACE")
                records[name] = raw
                inventory[name] = [list(ident),ops.digest(raw)]
        require(names == sorted(os.listdir(fd)) and signature(st) == signature(os.fstat(fd))
                == signature(path.lstat()), "R4G_ARCHIVE_RACE")
        for name, entry in inventory.items():
            require(entry[0] == list(signature(os.stat(name,dir_fd=fd,follow_symlinks=False))),
                    "R4G_ARCHIVE_RACE")
        return records, ops.digest(encode({"directory":list(signature(st)), "files":inventory}))
    finally:
        os.close(fd)


def _strict_records(candidate, records, *, review, document, bound, independent=False,
                    validation_run_lock=False, validation_role_pids=None):
    """No subset-archive acceptance; all records must be from one stable scan."""
    import json
    from . import md08_f5n_transition as n, md08_f5n_deadline as d, md08_f5n_prearm as p
    from . import md08_f5n_ownership as own, md08_f5n_r4g_checker as check
    from .md08_f5d_evidence import fingerprint
    scenario, run = candidate["scenario"], candidate["run"]
    inverse = scenario != "forward_verified"
    phases = ("forward","inverse") if inverse else ("forward",)
    require(records.get("capture.json") == encode(candidate) and d.LATE_RECORD not in records,
            "R4G_ARCHIVE_CAPTURE_OR_LATE")
    fault = json.loads(records["fault.json"])
    require(encode(fault) == records["fault.json"] and type(fault) is dict
            and set(fault) == {"purpose","run","scenario","capture_sha","event","observer","production_admission"}
            and fault["purpose"] == ARCHIVE_PURPOSE and fault["run"] == run and fault["scenario"] == scenario
            and fault["capture_sha"] == ops.digest(records["capture.json"])
            and fault["production_admission"] == "HOLD"
            and fault["observer"] == document["checker_tree"],
            "R4G_ARCHIVE_FAULT_BINDING")
    event = fault["event"]
    if inverse:
        require(type(event) is dict and set(event) == {"operation","fully_dispatched_commit","timeout","acl_commit","wall","mono"}
                and event["wall"] == candidate["wall"]["forward_work_end"]
                and event["mono"] == candidate["mono"]["forward_work_end"]
                and all(type(event[k]) is bool for k in ("fully_dispatched_commit","timeout","acl_commit")),
                "R4G_ARCHIVE_FAULT_TIME")
        if scenario == "commit_uncertain_inverse_verified":
            require(event["operation"] == "commit" and event["fully_dispatched_commit"] is True
                    and event["acl_commit"] is True, "R4G_ARCHIVE_COMMIT_FAULT")
        else:
            require(scenario == "forward_timeout_inverse_verified" and event["operation"] != "commit"
                    and event["timeout"] is True and event["fully_dispatched_commit"] is False,
                    "R4G_ARCHIVE_TIMEOUT_FAULT")
    else:
        require(event is None, "R4G_ARCHIVE_UNEXPECTED_FAULT")
    core = {n.ATTEMPT,n.FORWARD,n.RESULT,d.FINAL_RECORD,p.BUDGET_RECORD}
    if inverse:core.add(n.INVERSE)
    extras = {"capture.json","fault.json","inventory.json"}
    if validation_run_lock:
        # The reserved validation run retains its original lock in both inventories.
        from .md08_f5n_r4g_validation import RUN_LOCK_MARKER
        require(records.get(ops.LOCK)==RUN_LOCK_MARKER,"R4G_ARCHIVE_RUN_LOCK")
        extras.add(ops.LOCK)
    if independent:
        extras.add("session-ledger-bundle.json")
        if scenario=="commit_uncertain_inverse_verified":
            extras.update(("pg-commit-observation.json","pg-commit-observer-review.json"))
    for phase in phases:
        core.update((d.PHASE_RECORDS[phase],p.REQUEST_NAMES[phase],phase+".root-proof",phase+".root-witness"))
        extras.add(phase+".root-proof-attempt")
        for kind in ("hba","tls","reload"):
            extras.update((own.slot(phase,kind,"intent"),own.slot(phase,kind,"receipt")))
        extras.add(d.RELOAD_DISPATCH[phase])
        # Forward catalog proof follows confirmed COMMIT. An uncertain
        # forward may have no post-ACL observation; inverse always has one.
        if phase == "inverse" or not inverse:
            extras.update((check.CATALOG_REQUESTS[phase],phase+".root-catalog",phase+".root-catalog-attempt"))
    acl_optional = {n.ACL_INTENT,n.ACL_READY,n.ACL_COMMIT,n.ACL_INVERSE}
    acl_present = set(records)&acl_optional
    extras.update(acl_present)
    require(set(records)==core|extras, "R4G_COMPLETE_RECORD_SET")
    values = {k:json.loads(v) for k,v in records.items()}
    require(all(encode(v)==records[k] for k,v in values.items()), "R4G_COMPLETE_CANONICAL")
    inv = values["inventory.json"]
    require(inv == {"purpose":ARCHIVE_PURPOSE,"run":run,
                    "source_records":{k:ops.digest(v) for k,v in records.items() if k!="inventory.json"},
                    "late_record":"ABSENT_AT_INDEPENDENT_SOURCE_SCAN",
                    "production_admission":"HOLD"}, "R4G_COMPLETE_INVENTORY")
    for phase in phases:
        proof = values[phase+".root-proof"]
        check.verify_peer_observation(proof, review if independent else None)
        require(values[phase+".root-proof-attempt"] ==
                {"purpose":p.PURPOSE,"review_sha":run,"phase":phase,
                 "request_sha":ops.digest(records[p.REQUEST_NAMES[phase]])},
                "R4G_ARCHIVE_PROOF_ATTEMPT")
        witness=values[phase+".root-witness"]
        import uuid
        for identity in (witness["parent"],witness["checker"]):
            require(type(identity) is dict and set(identity)=={"pid","start","boot"}
                    and type(identity["pid"]) is int and identity["pid"]>0
                    and type(identity["start"]) is str and identity["start"].isdigit()
                    and int(identity["start"])>0 and str(uuid.UUID(identity["boot"]))==identity["boot"],
                    "R4G_ARCHIVE_PROCESS_IDENTITY")
        require(witness["parent"]["pid"]!=witness["checker"]["pid"]
                and witness["parent"]["boot"]==witness["checker"]["boot"]
                and type(witness["locks"]) is list and len(witness["locks"])==3
                and all(type(x) is list and len(x)==3 and all(type(v) is int and v>=0 for v in x)
                        and x[1]>0 and x[2]>0 for x in witness["locks"])
                and len({tuple(x[:2]) for x in witness["locks"]})==3,
                "R4G_ARCHIVE_LOCKS")
        for kind in ("hba","tls","reload"):
            intent=values[own.slot(phase,kind,"intent")]
            receipt=values[own.slot(phase,kind,"receipt")]
            require(intent["phase"]==receipt["phase"]==phase
                    and intent["binding"]==receipt["binding"]==
                    {"review_sha":run,"db_cid":review["db_cid"],"sql_generation":review["sql_generation"]},
                    "R4G_ARCHIVE_CONFIG_BINDING")
            payload={k:v for k,v in intent.items() if k not in ("binding","phase")}
            require(receipt["intent"] == fingerprint(payload), "R4G_ARCHIVE_CONFIG_INTENT")
            if kind=="reload":
                require(receipt["generation"] == proof["generation"] and receipt["epoch"] == proof["reload"]
                        and receipt["files"] == intent["files"]
                        and values[d.RELOAD_DISPATCH[phase]] ==
                        {"review_sha":run,"phase":phase,"intent_sha":ops.digest(records[own.slot(phase,kind,"intent")]),
                         "production_admission":"HOLD"}, "R4G_ARCHIVE_RELOAD")
            else:
                require(intent["file"]==receipt["file"]==("pg_hba.conf" if kind=="hba" else "md08-tls.conf")
                        and receipt["published"][0]==intent["staged"][0]
                        and receipt["published"][1][:-1]==intent["staged"][1][:-1]
                        and intent["staged"][0]==review[("candidate_" if phase=="forward" else "baseline_")+kind],
                        "R4G_ARCHIVE_CONFIG_OWNER")
        if phase=="inverse" or not inverse:
            req = values[check.CATALOG_REQUESTS[phase]]
            check.validate_catalog_request(req,phase,run,review,proof,values[d.PHASE_RECORDS[phase]],
                                           now=req["requested"],mono=req["requested_mono"])
            catalog = values[phase+".root-catalog"]
            check.verify_catalog_receipt(catalog,req,review)
            require(values[phase+".root-catalog-attempt"] ==
                    {"purpose":check.CATALOG_PURPOSE,"run":run,"phase":phase,
                     "request_sha":ops.digest(records[check.CATALOG_REQUESTS[phase]]),"production_admission":"HOLD"},
                    "R4G_ARCHIVE_CATALOG_ATTEMPT")
            start = "reserved" if phase=="forward" else "inverse_started"
            require(candidate["wall"][start] <= req["requested"] <= catalog["observed"]
                    <= candidate["wall"][phase+"_work_end"]
                    and candidate["mono"][start] <= req["requested_mono"] <= catalog["observed_mono"]
                    <= candidate["mono"][phase+"_work_end"], "R4G_ARCHIVE_CATALOG_TIME")
            require(req["expected"] == ("installed" if phase=="forward" else
                    "inverse" if n.ACL_INVERSE in records else "baseline"),
                    "R4G_ARCHIVE_CATALOG_PHASE")
    if not inverse or scenario=="commit_uncertain_inverse_verified":
        require({n.ACL_INTENT,n.ACL_READY} <= acl_present, "R4G_ARCHIVE_ACL_READY")
    if not inverse:
        require(acl_present == {n.ACL_INTENT,n.ACL_READY,n.ACL_COMMIT},"R4G_ARCHIVE_ACL_COMMIT")
    if n.ACL_INTENT in records:
        intent=values[n.ACL_INTENT]
        proof=values["forward.root-proof"]
        require(intent["review_sha"]==run and intent["db_cid"]==review["db_cid"]
                and intent["installed_catalog"]==review["installed_catalog"]
                and intent["baseline_catalog"]==review["baseline_catalog"]
                and [intent["generation"],intent["hba"],intent["reload"]]==
                    [proof["generation"],proof["hba"],proof["reload"]],"R4G_ARCHIVE_ACL_BINDING")
    if n.ACL_READY in records:
        require(n.ACL_INTENT in records and values[n.ACL_READY]["intent"]==ops.digest(records[n.ACL_INTENT]),
                "R4G_ARCHIVE_ACL_READY")
    if n.ACL_COMMIT in records:
        require(n.ACL_READY in records and records[n.ACL_COMMIT]==records[n.ACL_READY],
                "R4G_ARCHIVE_ACL_COMMIT")
    if independent:
        ledger_pid=verify_session_bundle(values["session-ledger-bundle.json"],candidate,values,review)
        monitor_pid=_archive_monitor_pid(ledger_pid,validation_run_lock,validation_role_pids)
    if independent and scenario=="commit_uncertain_inverse_verified":
        verify_commit_observation(values["pg-commit-observation.json"], candidate, values[n.ACL_INTENT],
                                  values["forward.root-proof"], review, monitor_pid=monitor_pid)
        from .md08_f5n_authority import validate_process_identity
        observer=values["pg-commit-observer-review.json"]
        require(observer["run"]==run and observer["cluster"]==review["cluster"]
                and observer["backend_pid"]==monitor_pid and observer["production_admission"]=="HOLD"
                and observer["runner"]==values["forward.root-witness"]["parent"]
                and validate_process_identity(observer["observer"])["pid"]!=observer["runner"]["pid"]
                and observer["observer"]["boot"]==observer["runner"]["boot"],
                "R4G_ARCHIVE_COMMIT_OBSERVER_IDENTITY")
    if n.ACL_INVERSE in records:
        require(inverse and n.ACL_READY in records and values[n.ACL_INVERSE]==
                {"ready":values[n.ACL_READY],"review_sha":run,"phase":"acl-inverse"},
                "R4G_ARCHIVE_ACL_INVERSE")
    return {k:records[k] for k in core}


def audit_archive(candidate, archive, *, expected_pin, review, document, bound):
    """Only an independently reviewed *complete* root archive is accepted.

    The supplied digest is an expected pin, not authority; output never arms
    production. The independent archivist must observe the original inventory,
    fault dispatch, child reaping, and pin the complete copy out of process.
    """
    from pathlib import Path
    path = Path(archive)
    require(path.parent == Path(ARCHIVE_ROOT) and path.name == "r4g-independent-"+candidate["run"],
            "R4G_ARCHIVE_SCOPE")
    records, pin = _read_complete_archive(path,0)
    require(ops.hex64(expected_pin) and pin==expected_pin, "R4G_ARCHIVE_PIN")
    core = _strict_records(candidate,records,review=review,document=document,bound=bound,independent=True)
    core_pin = ops.digest(encode({k:ops.digest(v) for k,v in core.items()}))
    result = _audit_phase_records(candidate,core,expected_pin=core_pin,review=review,document=document,bound=bound)
    return {**result,"bundle_sha256":pin,"fault_provenance":"INDEPENDENT_ARCHIVE_REVIEW_REQUIRED",
            "scope":"COMPLETE_ARCHIVE_CONSISTENCY_NOT_AUTHORIZATION"}


def verify_commit_observation(observation, candidate, intent, proof, review, *, monitor_pid=None):
    """An IPC write is never a DB dispatch witness. Only an independently
    observed committed XID on the same cluster before inverse may certify
    this particular lost-ack sample. All other outcomes remain HOLD.
    """
    from .md08_f5n_transition import xid8
    o=observation
    require(type(o) is dict and set(o)=={"scope","cluster","generation","monitor_pid",
            "xid","intent_sha","status","wall","mono","production_admission"}
            and o["scope"]=="INDEPENDENT_PG_XACT_STATUS" and o["cluster"]==review["cluster"]
            and o["generation"]==review["sql_generation"]
            and o["intent_sha"]==ops.digest(encode(intent))
            and o["xid"]==xid8(intent["xid"]) and o["status"]=="committed"
            and type(o["monitor_pid"]) is int and o["monitor_pid"]>0
            and (monitor_pid is None or o["monitor_pid"]==monitor_pid)
            and o["monitor_pid"] not in {proof["peer_observation"]["observed"][k]
                                        for k in ("admin_pid","relay_pid","comparison_pid")}
            and all(type(o[k]) in (int,float) and math.isfinite(o[k])
                and candidate[k]["forward_work_end"]<=o[k]<=candidate[k]["inverse_started"]
                for k in ("wall","mono"))
            and abs((o["wall"]-candidate["wall"]["forward_work_end"])-
                    (o["mono"]-candidate["mono"]["forward_work_end"]))<=TOLERANCE
            and o["production_admission"]=="HOLD","R4G_PG_COMMIT_NOT_WITNESSED")


def audit_validation_archive(archive, *, expected_pin, review, document, bound):
    """Read separately pinned original isolated records, not production review.

    No manufacture of production-shaped reservation or approval. The manifest,
    actual capture wrapper and completion must all match the independent scan.
    """
    import json
    from pathlib import Path
    from . import md08_f5n_r4g_validation as v
    from . import md08_f5n_transition as n, md08_f5n_prearm as prearm
    path=Path(archive)
    require(path.parent==Path(VALIDATION_ARCHIVE_ROOT) and path.name=="r4g-validation-independent-"+bound["review"],
            "R4G_VALIDATION_ARCHIVE_SCOPE")
    records,pin=_read_complete_archive(path,0)
    require(ops.hex64(expected_pin) and pin==expected_pin,"R4G_ARCHIVE_PIN")
    return _audit_validation_records(records,pin,review=review,document=document,bound=bound)


def _audit_validation_records(records,pin,*,review,document,bound):
    import json
    from . import md08_f5n_r4g_validation as v
    from . import md08_f5n_prearm as prearm
    required={"validation-manifest.json","validation-reservation.json","validation-complete.json",
              "validation-capture.json","validation-inventory.json",
              "validation-refresh-proof.json","validation-refresh-source.json",
              "validation-catalog-evidence.json","validation-md06-refresh.json",
              "validation-initial-state.json"}
    require(required<=set(records) and "validation-hold.json" not in records,"R4G_VALIDATION_ARCHIVE_RECORDS")
    values={k:json.loads(records[k]) for k in required}
    require(all(encode(values[k])==records[k] for k in required),"R4G_VALIDATION_ARCHIVE_CANONICAL")
    inventory=values["validation-inventory.json"]
    require(inventory=={"purpose":v.PURPOSE,"run":bound["review"],
            "source_records":{k:ops.digest(raw) for k,raw in records.items() if k!="validation-inventory.json"},
            "hold_and_late_records":"ABSENT_AT_INDEPENDENT_SOURCE_SCAN","production_admission":"HOLD"},
            "R4G_VALIDATION_ARCHIVE_INVENTORY")
    capture=values["validation-capture.json"]
    manifest=values["validation-manifest.json"]
    candidate=capture["candidate"]
    run=bound["review"]
    v.validate_manifest(manifest,manifest["timer_checked"])
    _validation_prearm(document,review,bound["review"])
    from .md08_f5n_r4g_lab import verify_initial_binding
    verify_initial_binding(manifest,values["validation-initial-state.json"],review,document)
    from . import md08_f5n_ready as ready, md08_f5n_measured as measured
    proof_raw=records["validation-refresh-proof.json"]
    proof=ready.validate_refresh(proof_raw,document)
    source_raw=records["validation-refresh-source.json"]
    require(bound==validation_binding(review,document,proof_raw)
            and ops.digest(source_raw)==candidate["refresh_source"]==proof["source_receipt"]
            and ops.digest(records["validation-catalog-evidence.json"])==document["catalog_evidence"]
            and ops.digest(records["validation-md06-refresh.json"])==document["md06_refresh_receipt"],
            "R4G_VALIDATION_SOURCE_PIN")
    _validation_catalog(records["validation-catalog-evidence.json"],document)
    prearm.validate_md06_refresh_receipt(records["validation-md06-refresh.json"],document)
    measured.refresh_source_digests(source_raw,proof)
    require(measured.capture_digests(json.loads(source_raw)["before"])==
            values["validation-initial-state.json"]["initial_sources"],"R4G_VALIDATION_INITIAL_SOURCES")
    manifest_sha=ops.digest(records["validation-manifest.json"])
    require(review["approval"] is None and manifest["run"]==run==candidate["run"]
            and manifest["cluster"]==review["cluster"]
            and all(manifest[k]==document[k] for k in ("candidate_history","acl_program","runtime_tree"))
            and manifest["scenario"]==candidate["scenario"]
            and capture=={"purpose":v.PURPOSE,"scope":"ISOLATED_VALIDATION_CANDIDATE_ONLY",
                "run":run,"candidate":candidate,"fault":capture["fault"],"manifest_sha":manifest_sha,
                "production_admission":"HOLD"} and records["capture.json"]==encode(candidate)
            and capture["fault"]=={"scope":"UNREVIEWED_FAULT_CAPTURE","run":run,
                "fault":json.loads(records["fault.json"])["event"],"production_admission":"HOLD"}
            and manifest["timer_checked"]<=candidate["wall"]["refresh"]
            and candidate["wall"]["final"]<manifest["expires"]
            and manifest["timer_due"]-candidate["wall"]["final"]>=600,
            "R4G_VALIDATION_ARCHIVE_BINDING")
    require(values["validation-reservation.json"]=={"purpose":v.PURPOSE,"run":run,
            "source":manifest_sha,"production_admission":"HOLD"}
            and values["validation-complete.json"]=={"purpose":v.PURPOSE,"run":run,
            "capture_sha":ops.digest(records["validation-capture.json"]),"production_admission":"HOLD"},
            "R4G_VALIDATION_ARCHIVE_RESERVATION")
    from . import md08_f5n_r4g_terminal as terminal
    terminal_names={terminal.INTENT,"terminal.root-receipt","terminal.witness-review.json"}
    require(terminal_names<=set(records),"R4G_VALIDATION_TERMINAL_MISSING")
    intent=json.loads(records[terminal.INTENT])
    receipt=json.loads(records["terminal.root-receipt"])
    require(encode(intent)==records[terminal.INTENT] and encode(receipt)==records["terminal.root-receipt"],
            "R4G_VALIDATION_TERMINAL_CANONICAL")
    phase="forward" if candidate["scenario"]=="forward_verified" else "inverse"
    common=json.loads(records[prearm.BUDGET_RECORD])
    terminal.validate_intent(intent,run,phase,common,now=receipt["observed"]-.000001,
        mono=receipt["observed_mono"]-.000001,expires=intent["wall_end"],mono_end=intent["mono_end"])
    ledgers=json.loads(records["session-ledger-bundle.json"])
    # Ledger absence is the sealed checker observer. Terminal close and phase
    # SQL absence are the separate monitor. Neither receipt PID is authority.
    observer_pid,monitor_pid,witness_pid=_sealed_role_pids(manifest,review)
    ledger_pid=verify_session_bundle(ledgers,candidate,{k:json.loads(raw) for k,raw in records.items()},review)
    require(ledger_pid==observer_pid and ledger_pid!=monitor_pid,"R4G_VALIDATION_LEDGER_OBSERVER")
    terminal.verify_receipt(receipt,intent,monitor_pid,now=candidate["wall"]["final"],mono=candidate["mono"]["final"])
    require(receipt["monitor"]["closed_backend"]==monitor_pid
            and receipt["monitor"]["witness"]["witness_pid"]==witness_pid,
            "R4G_VALIDATION_TERMINAL_ROLE")
    witness_raw=records["terminal.witness-review.json"]
    witness_review=json.loads(witness_raw)
    require(encode(witness_review)==witness_raw,"R4G_TERMINAL_WITNESS_REVIEW")
    terminal.verify_witness_review(witness_review,receipt,expected_pin=ops.digest(witness_raw))
    require(intent["catalog_sha"]==ops.digest(records[phase+".root-catalog"]) and
            receipt["monitor"]["finish_request"]["cluster"]==review["cluster"] and
            receipt["monitor"]["finish_request"]["generation"]==review["sql_generation"],
            "R4G_VALIDATION_TERMINAL_BINDING")
    from . import md08_f5n_transition as n, md08_f5n_deadline as d
    result=json.loads(records[n.RESULT])
    final=json.loads(records[d.FINAL_RECORD])
    require(intent["outcome"]=={"status":result["candidate_status"],"code":result["candidate_code"],
                "stage":result["stage"],"inverse":result["inverse"]}
            and intent["wall_end"]==final["final_wall_end"] and intent["mono_end"]==final["final_monotonic_end"]
            and candidate["wall"][phase+"_closed"]<=receipt["observed"]<=final["observed_wall"]
            and candidate["mono"][phase+"_closed"]<=receipt["observed_mono"]<=final["observed_monotonic"],
            "R4G_VALIDATION_TERMINAL_TIME")
    from . import md08_f5n_r4g_completion as completion
    extended={k for k in records if k.startswith("sql-") or k in
              (completion.LIFECYCLE,"terminal.lifecycle-review.json")}
    if extended:
        sql_names=completion.verify_sql(records,candidate,review,monitor_pid)
        require(extended==sql_names|{completion.LIFECYCLE,"terminal.lifecycle-review.json"},
                "R4G_R7_LIFECYCLE_MISSING")
        lifecycle=completion.verify_lifecycle(records[completion.LIFECYCLE],receipt,intent,candidate,review)
        completion.verify_lifecycle_review(records["terminal.lifecycle-review.json"],lifecycle,manifest,review)
        require(lifecycle["roles"]["monitor"]["backend"]["pid"]==monitor_pid
                and lifecycle["roles"]["witness"]["backend"]["pid"]==witness_pid,
                "R4G_VALIDATION_LIFECYCLE_ROLE")
    session_outer={"session-final.json","session-originals.json"}
    if session_outer & set(records):
        require(session_outer <= set(records),"R4G_VALIDATION_SESSION_OUTER")
        _verify_session_closure(records,manifest,review,observer_pid,monitor_pid,witness_pid,ledgers)
    r9=set()
    if "fault-originals.json" in records:
        from .md08_f5n_r4g_fault import validate_archived
        raw=records["fault-originals.json"]
        material=json.loads(raw)
        require(encode(material)==raw and validate_archived(material,candidate,
                json.loads(records["sql-forward.root-absence.json"]),records),"R4G_R9_ARCHIVED_FAULT")
        r9.add("fault-originals.json")
    original={k:raw for k,raw in records.items()
              if k not in required|terminal_names|extended|r9|session_outer}
    # The core inventory is bound to the pre-terminal source records. The
    # outer inventory binds both additional terminal originals as well.
    core=_strict_records(candidate,original,review=review,document=document,bound=bound,independent=True,
                         validation_run_lock=True,
                         validation_role_pids=(observer_pid,monitor_pid,witness_pid))
    core_pin=ops.digest(encode({k:ops.digest(raw) for k,raw in core.items()}))
    result=_audit_phase_records(candidate,core,expected_pin=core_pin,review=review,
                                document=document,bound=bound,validation=manifest)
    return {**result,"scope":"ISOLATED_VALIDATION_ARCHIVE_CONSISTENCY_ONLY",
            "bundle_sha256":pin,"candidate_sha256":ops.digest(encode(candidate)),
            "production_admission":"HOLD"}


def _archive_monitor_pid(ledger_pid, validation, role_pids):
    """Ledger absence belongs to the checker observer, COMMIT to the monitor."""
    if not validation:
        require(role_pids is None,"R4G_VALIDATION_ROLE_INVENTORY")
        return ledger_pid  # historical non-validation archive contract
    require(type(role_pids) is tuple and len(role_pids)==3
            and all(type(pid) is int and pid>0 for pid in role_pids)
            and len(set(role_pids))==3,"R4G_VALIDATION_ROLE_INVENTORY")
    observer,monitor,_witness=role_pids
    require(ledger_pid==observer,"R4G_VALIDATION_LEDGER_OBSERVER")
    return monitor


def _sealed_role_pids(manifest, review):
    """Role PIDs come from the verified handoff inventory, not a receipt claim."""
    from .md08_f5n_r4g_machine import load_session_inventory
    inventory, _pids = load_session_inventory(manifest)
    sessions = inventory["sessions"]
    observer = sessions["observer"]
    monitor = sessions["monitor"]
    witness = sessions["witness"]
    require(inventory["cluster"] == review["cluster"] == manifest["cluster"]
            and inventory["generation"] == review["sql_generation"]
            and observer["generation"] == monitor["generation"] == witness["generation"] == inventory["generation"]
            and observer["cluster"] == monitor["cluster"] == witness["cluster"] == inventory["cluster"]
            and len({observer["pid"], monitor["pid"], witness["pid"]}) == 3,
            "R4G_VALIDATION_ROLE_INVENTORY")
    return observer["pid"], monitor["pid"], witness["pid"]


def _verify_session_closure(records, manifest, review, observer_pid, monitor_pid, witness_pid, ledgers):
    """Outer session originals must close the exact acquired role set."""
    import json
    from .md08_f5n_r4g_machine import CLOSURE_FIELDS, session_ledger
    final = json.loads(records["session-final.json"])
    require(encode(final) == records["session-final.json"] and final.get("run") == manifest["run"]
            and final.get("cluster") == review["cluster"]
            and final.get("generation") == review["sql_generation"]
            and type(final.get("acquisitions")) is list and type(final.get("closures")) is list,
            "R4G_VALIDATION_SESSION_FINAL")
    acquired = {}
    for item in final["acquisitions"]:
        require(type(item) is dict and type(item.get("pid")) is int and item["pid"] > 0
                and item["pid"] not in acquired and type(item.get("role")) is str
                and type(item.get("owner")) is int and item["owner"] > 0,
                "R4G_VALIDATION_SESSION_ACQUIRED")
        acquired[item["pid"]] = item
    closed = {}
    for receipt in final["closures"]:
        require(type(receipt) is dict and set(receipt) == set(CLOSURE_FIELDS)
                and receipt["exited"] is True and receipt["production_admission"] == "HOLD"
                and receipt["pid"] in acquired and receipt["pid"] not in closed
                and receipt["role"] == acquired[receipt["pid"]]["role"]
                and receipt["owner_process"] == acquired[receipt["pid"]]["owner"]
                and receipt["cluster"] == review["cluster"]
                and receipt["generation"] == review["sql_generation"],
                "R4G_VALIDATION_SESSION_CLOSURE")
        closed[receipt["pid"]] = receipt
    require(set(closed) == set(acquired) and len(closed) == len(acquired),
            "R4G_VALIDATION_SESSION_CLOSURE")
    roles = {}
    for pid, item in acquired.items():
        roles.setdefault(item["role"], []).append(pid)
    # The handoff slot is "observer"; the exact parent-acquired role is
    # "checker_observer". Keep the original acquisition label in the receipt.
    require(roles.get("checker_observer") == [observer_pid], "R4G_VALIDATION_SESSION_OBSERVER")
    require(roles.get("monitor") == [monitor_pid] and roles.get("witness") == [witness_pid],
            "R4G_VALIDATION_SESSION_MONITOR")
    require(type(final.get("expected_pids")) is list
            and set(final["expected_pids"]) == set(acquired)
            and len(final["expected_pids"]) == len(acquired),
            "R4G_VALIDATION_SESSION_CLOSURE")
    from .md08_f5n_r4g_machine import load_session_inventory, verify_session_originals
    inventory, inventory_pids = load_session_inventory(manifest)
    require(set(inventory_pids) <= set(closed), "R4G_VALIDATION_SESSION_CLOSURE")
    for role, acquired_role in (("observer", "checker_observer"),
                                ("monitor", "monitor"), ("witness", "witness")):
        slot = inventory["sessions"][role]
        require(slot["pid"] in closed
                and closed[slot["pid"]]["role"] == acquired_role
                and closed[slot["pid"]]["owner_process"] == slot["owner_process"],
                "R4G_VALIDATION_SESSION_CLOSURE")
    require(verify_session_originals(manifest["run"], records) is not None,
            "R4G_VALIDATION_SESSION_OUTER")
    ledger_pids = {pid for entry in ledgers["entries"] for pid in entry["absence"]["pids"]}
    require(ledger_pids <= set(closed) and observer_pid not in ledger_pids
            and monitor_pid not in ledger_pids, "R4G_VALIDATION_SESSION_LEDGER")


def verify_session_bundle(bundle,candidate,values,review):
    """Independently archived original ledger contents + parent absence receipt.
    Missing/unknown sessions cannot be replaced by a reaped worker PID.
    """
    phases=("forward",) if candidate["scenario"]=="forward_verified" else ("forward","inverse")
    require(type(bundle) is dict and set(bundle)=={"run","entries","production_admission"}
            and bundle["run"]==candidate["run"] and bundle["production_admission"]=="HOLD"
            and type(bundle["entries"]) is list,"R4G_SESSION_BUNDLE")
    expected={(phase,op) for phase in phases for op in ("authorize","phase")}
    expected.update((phase,"catalog") for phase in phases if phase=="inverse" or len(phases)==1)
    seen=set();pins=set();monitor=None
    for entry in bundle["entries"]:
        require(type(entry) is dict and set(entry)=={"records","absence"},"R4G_SESSION_BUNDLE_ENTRY")
        records,receipt=entry["records"],entry["absence"]
        require(type(records) is dict and type(receipt) is dict
                and set(receipt)=={"ledger_sha","content_sha","run","cluster","phase","operation","begun",
                    "observed","pids","monitor_pid","scope","production_admission"}
                and receipt["scope"]=="INDEPENDENT_SERVER_PID_ABSENCE"
                and receipt["production_admission"]=="HOLD" and receipt["run"]==bundle["run"]
                and receipt["cluster"]==review["cluster"] and ops.hex64(receipt["ledger_sha"])
                and type(receipt["monitor_pid"]) is int and receipt["monitor_pid"]>0
                and type(receipt["pids"]) is list and type(receipt["begun"]) in (float,int)
                and type(receipt["observed"]) in (float,int),"R4G_SESSION_BUNDLE_RECEIPT")
        phase,op=receipt["phase"],receipt["operation"]
        key=(phase,op)
        require(key in expected and key not in seen,"R4G_SESSION_BUNDLE_SCOPE")
        seen.add(key)
        require(receipt["ledger_sha"] not in pins,"R4G_SESSION_BUNDLE_REPLAY")
        pins.add(receipt["ledger_sha"])
        if monitor is None:monitor=receipt["monitor_pid"]
        require(monitor==receipt["monitor_pid"] and
                receipt["content_sha"]==ops.digest(encode({k:ops.digest(encode(v)) for k,v in records.items()})),
                "R4G_SESSION_BUNDLE_PIN")
        begin="reserved" if phase=="forward" else "inverse_started"
        require(candidate["wall"][begin]<=receipt["begun"]<=receipt["observed"]<=candidate["wall"][phase+"_work_end"],
                "R4G_SESSION_BUNDLE_TIME")
        expected_record=lambda value:{"run":bundle["run"],"cluster":review["cluster"],"value":value,
                                       "production_admission":"HOLD"}
        require(records.get("start.json")==expected_record({"begun":receipt["begun"],"phase":phase,"operation":op}),
                "R4G_SESSION_BUNDLE_START")
        roles=() if op=="authorize" else ("admin",) if op=="catalog" else (
            "admin","backend","md06","backup","relay","comparison")
        names={"start.json"};pids={}
        for i,role in enumerate(roles,1):
            a,b=str(i)+"-intent.json",str(i)+"-pid.json"
            names.update((a,b))
            require(records.get(a)==expected_record({"role":role}) and b in records,"R4G_SESSION_BUNDLE_INTENT")
            pid=records[b]["value"]["pid"]
            require(type(pid) is int and pid>0 and pid not in pids.values() and pid!=monitor
                    and records[b]==expected_record({"pid":pid}),"R4G_SESSION_BUNDLE_PID")
            pids[role]=pid
        require(set(records)==names and receipt["pids"]==sorted(pids.values()),"R4G_SESSION_BUNDLE_RECORDS")
        if op=="phase":
            peer=values[phase+".root-proof"]["peer_observation"]["observed"]
            require([pids[k] for k in ("admin","relay","comparison")]==
                    [peer[k] for k in ("admin_pid","relay_pid","comparison_pid")],"R4G_SESSION_BUNDLE_PEER")
    require(seen==expected,"R4G_SESSION_BUNDLE_MISSING")
    return monitor


def validation_binding(review, document, refresh_proof):
    """Separate timing *binding*, not a production timing receipt or anchor."""
    from . import md08_f5n_ready as ready, md08_f5n_r4g_validation as validation
    require(review["approval"] is None,"R4G_VALIDATION_RECORD_SCOPE")
    # Reservation identity is pinned before refresh. Binding also includes
    # the full post-refresh review digest, which cannot be known beforehand.
    run=document["review_sha"]
    require(ops.hex64(run),"R4G_VALIDATION_RUN")
    marker=ops.digest(encode({"purpose":validation.PURPOSE,"run":run,
                             "review_sha":ops.digest(encode(review)),
                             "timing":"UNREVIEWED_VALIDATION_ONLY"}))
    return ready.binding(run,ops.digest(encode(document)),document,marker,
                         ops.digest(refresh_proof))


def _review_validation_package(bundles, historical):
    """Exactly three separately archived lab scenarios and original MD06 bytes.

    Never consult or publish production timing/refresh anchors. For each
    sample the complete original archive must have a separately reviewed pin.
    """
    from . import md08_f5n_r4g_history as history, md08_f5n_ready as ready
    from . import md08_f5n_prearm as p, md08_f5n_measured as m
    require(historical=={"journal_sha256":history.PIN,"source_commit":history.SOURCE_COMMIT,
                "current_sha256":history.CURRENT,"production_admission":"HOLD",
                "scope":"HISTORICAL_PREPARATION_ONLY","timing_evidence":False,
                "refresh_evidence":False},"R4G_HISTORY_BINDING")
    require(type(bundles) is list and len(bundles)==3,"R4G_VALIDATION_SAMPLE_COUNT")
    candidates,verified=[],[]
    for b in bundles:
        require(type(b) is dict and set(b)=={"candidate","archive","expected_pin","review",
                "document","bound","refresh_proof","refresh_source","catalog_evidence",
                "refresh_receipt"},"R4G_PACKAGE_FIELDS")
        candidate,doc,review,bound=(b[k] for k in ("candidate","document","review","bound"))
        require(review["approval"] is None and bound==validation_binding(review,doc,b["refresh_proof"]),
                "R4G_VALIDATION_BINDING")
        _validation_prearm(doc,review,candidate["run"])
        proof=ready.validate_refresh(b["refresh_proof"],doc)
        require(ops.digest(b["refresh_source"])==candidate["refresh_source"]==proof["source_receipt"]
                and ops.digest(b["catalog_evidence"])==doc["catalog_evidence"]
                and ops.digest(b["refresh_receipt"])==doc["md06_refresh_receipt"],
                "R4G_PACKAGE_SOURCE_PIN")
        _validation_catalog(b["catalog_evidence"],doc)
        p.validate_md06_refresh_receipt(b["refresh_receipt"],doc)
        m.refresh_source_digests(b["refresh_source"],proof)
        from . import md08_f5n_r4g_archive as archive
        from pathlib import Path
        require(Path(b["archive"])==archive.archive_path(candidate["run"]),
                "R4G_VALIDATION_ARCHIVE_SCOPE")
        checked,independent_review=archive.reviewed_originals(candidate["run"],b["expected_pin"])
        require(independent_review["review"]==review and independent_review["document"]==doc
                and independent_review["bound"]==bound,"R4G_ARCHIVE_REVIEW_DRIFT")
        require(checked["run"]==candidate["run"]
                and checked["candidate_sha256"]==ops.digest(encode(candidate)),
                "R4G_VALIDATION_CAPTURE_DRIFT")
        candidates.append(candidate)
        verified.append(checked)
    require(len({v["bundle_sha256"] for v in verified})==3
            and len({c["run"] for c in candidates})==3
            and {c["scenario"] for c in candidates}==m.SCENARIOS,"R4G_VALIDATION_PACKAGE_REPLAY")
    timing=review_candidates(candidates,bundles[0]["document"])
    return {"scope":"ISOLATED_VALIDATION_REVIEW_ONLY","history":history.PIN,
            "timing":timing,"record_pins":[v["bundle_sha256"] for v in verified],
            "production_timing":"NOT_ISSUED","root_publication":"NOT_AUTHORIZED",
            "production_admission":"HOLD"}


def review_validation_package(bundles):
    from .md08_f5n_r4g_history import review_r2
    return _review_validation_package(bundles,review_r2())

VALIDATION_PREARM = "F5N_R4G_ISOLATED_PREARM_V1"
VALIDATION_CATALOG = "ISOLATED_SYNTHETIC_INDEPENDENT_REVIEW"


def _validation_prearm(document,review,run):
    from . import md08_f5n_prearm as p
    require(document["purpose"]==VALIDATION_PREARM and document["catalog_scope"]==VALIDATION_CATALOG
            and review["approval"] is None,"R4G_VALIDATION_PREARM_SCOPE")
    p.validate_prearm({**document,"purpose":p.PURPOSE,"catalog_scope":p.CATALOG_SCOPE},review,run)


def _validation_catalog(raw,document):
    import json
    from . import md08_f5n_prearm as p
    evidence=json.loads(raw)
    require(encode(evidence)==raw and evidence["scope"]==VALIDATION_CATALOG,
            "R4G_VALIDATION_CATALOG_SCOPE")
    p.validate_catalog_evidence(encode({**evidence,"scope":p.CATALOG_SCOPE}),document)
