"""F5N-R1-R1: offline budget and read-only historical evidence contracts."""
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import stat
import time

from . import md08_f5d_ops as ops
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require

# The existing 60-second observation window is NOT extended. Admission needs
# both portions still available, even after all slow read-only preparation.
FORWARD_MIN_SECONDS = 20.0
INVERSE_RESERVE_SECONDS = 25.0
SQL_STEP_SECONDS = 5.0
R4_ROOT = Path("/home/ramza/.foliosentry-f5l-r4-c384d75e")
R4_PIN = "af94b855ba74b5d18d486b3a4f235e06d8d575fd7d5fae0ca33247535a902353"
R4_FILES = frozenset(("run-start.json", "compose-runtime-created.json",
    "isolated-compose-version-return.json", "render-base-precheck-json-return.json",
    "render-base-precheck-hash-return.json", "db-mapping.override.json",
    "render-mapped-json-return.json", "render-mapped-hash-return.json", "candidate-review.json",
    "dry-run-forward-return.json", "dry-run-forward-plan-summary.json", "dry-run-forward-verified.json",
    "socket-pre-repair-intent.json", "socket-pre-repair-receipt.json", "observation-intent.json",
    "observation-published.json", "forward-intent.json", "forward-return.json",
    "mapped-receipt.json", "compose-runtime-cleanup.json", "result.json"))
LINK_NAMES = frozenset(("md06-host-observation.json", "md06-ops-link.json"))
EVIDENCE_PURPOSE = "MD08_F5N_R1_R1_R4_BOUND_REVIEW"


def window_cutoff(*, now, expires, observation, max_age, timer_due, pressure):
    """The earliest original approval, freshness or 600s maintenance boundary."""
    require(len(timer_due) == len(ops.UNITS), "DB_WINDOW_TIMERS")
    values = [now, expires, observation, max_age, *timer_due]
    if pressure is not None:
        values.append(pressure)
    require(all(math.isfinite(v) for v in values) and 0 <= now-observation <= max_age
            and max_age == 60, "DB_OBSERVATION_AGE")
    ends = [expires, observation+max_age, *(due-600 for due in timer_due)]
    if pressure is not None:
        ends.append(pressure-600)
    end = min(ends)
    require(end > now, "DB_WINDOW_EXHAUSTED")
    return end


@dataclass
class TimeBudget:
    wall_end: float
    monotonic_end: float
    phase: str = "forward"

    @classmethod
    def arm(cls, wall_end, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        monotonic = time.monotonic() if monotonic is None else monotonic
        require(all(math.isfinite(v) for v in (wall_end, wall, monotonic)), "DB_BUDGET_CLOCK")
        require(wall_end - wall >= FORWARD_MIN_SECONDS + INVERSE_RESERVE_SECONDS,
                "DB_TIME_RESERVE")
        return cls(wall_end, monotonic + wall_end - wall)

    def tighten(self, wall_end, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        monotonic = time.monotonic() if monotonic is None else monotonic
        require(all(math.isfinite(v) for v in (wall_end, wall, monotonic)), "DB_BUDGET_CLOCK")
        self.wall_end = min(self.wall_end, wall_end)
        self.monotonic_end = min(self.monotonic_end, monotonic + self.wall_end - wall)

    def remaining(self, *, wall=None, monotonic=None):
        wall = time.time() if wall is None else wall
        monotonic = time.monotonic() if monotonic is None else monotonic
        left = min(self.wall_end - wall, self.monotonic_end - monotonic)
        return left - (INVERSE_RESERVE_SECONDS if self.phase == "forward" else 0)

    def guard(self, minimum=0, **clock):
        left = self.remaining(**clock)
        require(math.isfinite(left) and left > 0 and left >= minimum, "DB_PHASE_DEADLINE")
        return left

    def inverse(self):
        require(self.phase == "forward", "DB_BUDGET_PHASE")
        # Cannot extend either wall or monotonic deadline. Only releases the
        # pre-reserved inverse portion, once, on the existing attempt.
        self.phase = "inverse"


def _canon(obj):
    # F5M/F5N previously reviewed this exact newline-terminated encoding.
    return (json.dumps(obj, sort_keys=True, separators=(",", ":"))+"\n").encode()


def _signature(st):
    return (st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_mode,
            st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _directory(path, *, parent=None):
    require(path.resolve(strict=True) == path, "R4_JOURNAL_PATH")
    fd = os.open(path if parent is None else path.name,
                 os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NOATIME | os.O_CLOEXEC,
                 dir_fd=parent)
    try:
        st = os.fstat(fd)
        ops.private(st, True)
        require(_signature(st) == _signature(path.lstat()), "R4_JOURNAL_DIR_DRIFT")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _file(fd, name, cap):
    f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK |
                os.O_NOATIME | os.O_CLOEXEC, dir_fd=fd)
    with os.fdopen(f, "rb") as stream:
        st = os.fstat(stream.fileno())
        ops.private(st)
        require(0 < st.st_size <= cap, "R4_JOURNAL_SIZE")
        raw = stream.read(cap+1)
        sig = _signature(st)
        require(len(raw) == st.st_size and sig == _signature(os.fstat(stream.fileno()))
                == _signature(os.stat(name, dir_fd=fd, follow_symlinks=False)), "R4_JOURNAL_FILE_DRIFT")
        return raw, sig


def _unique_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "R4_JOURNAL_JSON_DUPLICATE")
            result[key] = value
        return result
    obj = json.loads(raw, object_pairs_hook=pairs)
    require(type(obj) is dict and _canon(obj) == raw, "R4_JOURNAL_CANONICAL")
    return obj


def read_r4_journal(root, *, include_identity=False):
    """Reproduce the F5M independent receipt digest, including inode metadata.

    Never writes or creates a path; no atime changes; only fixed file names.
    Returns only the digest and bounded receipt fields, not raw journal bytes.
    """
    fd = _directory(root)
    try:
        st = _signature(os.fstat(fd))
        names = R4_FILES | {"observation-prior"}
        require(set(os.listdir(fd)) == names, "R4_JOURNAL_FILE_SET")
        records, objects = {}, {}
        for name in sorted(R4_FILES):
            raw, info = _file(fd, name, 1048576)
            objects[name] = _unique_json(raw)
            records[name] = (info, ops.digest(raw))
        sub = root/"observation-prior"
        child = _directory(sub, parent=fd)
        try:
            prior = _signature(os.fstat(child))
            require(set(os.listdir(child)) == LINK_NAMES, "R4_PRIOR_FILE_SET")
            for name in sorted(LINK_NAMES):
                raw, info = _file(child, name, 32768)
                records["observation-prior/"+name] = (info, ops.digest(raw))
            for name in LINK_NAMES:
                require(records["observation-prior/"+name][0] ==
                        _signature(os.stat(name, dir_fd=child, follow_symlinks=False)),
                        "R4_PRIOR_DRIFT")
            require(prior == _signature(os.fstat(child)) == _signature(sub.lstat())
                    and set(os.listdir(child)) == LINK_NAMES, "R4_PRIOR_DIR_DRIFT")
        finally:
            os.close(child)
        for name in R4_FILES:
            require(records[name][0] == _signature(os.stat(name, dir_fd=fd, follow_symlinks=False)),
                    "R4_JOURNAL_FILE_DRIFT")
        require(st == _signature(os.fstat(fd)) == _signature(root.lstat())
                and set(os.listdir(fd)) == names
                and prior == _signature(sub.lstat()), "R4_JOURNAL_DRIFT")
        digest = ops.digest(_canon(dict(directory=st, prior_observation_directory=prior, files=records)))
        result = objects["result.json"]
        receipt = objects["mapped-receipt.json"]
        require(result["result"] == "PASS" and result["stage"] == "POSTCHECK"
                and result["code"] == "NONE" and result["final_evidence_verified"] is True
                and result["forward_attempted"] is True and result["inverse_attempted"] is False
                and result["production_admission"] == receipt["production_admission"] == "HOLD"
                and receipt["original_pgdata_and_secret_preserved"] is True
                and receipt["backend_frontend_unchanged"] is True
                and receipt["ssl_off"] is True, "R4_JOURNAL_RESULT")
        cluster = receipt["cluster"]
        require(set(cluster) == {"cluster", "postmaster_generation", "load_generation"}
                and all(ops.hex64(v) for v in cluster.values())
                and ops.hex64(receipt["db_cid"]), "R4_JOURNAL_GENERATION")
        facts = {"db_cid": receipt["db_cid"], **cluster}
        if include_identity:
            return digest, facts, (st, prior, tuple(sorted((n, v[0]) for n,v in records.items())))
        return digest, facts
    finally:
        os.close(fd)


def evidence_document(review, history):
    """Exact evidence contract; no circular evidence hash or implicit pins."""
    return {"purpose": EVIDENCE_PURPOSE, "prior_r4_journal": review["prior_r4_journal"],
            "r4": history, "review_binding": {k: v for k, v in review.items() if k != "evidence"}}


def verify_history(review, evidence_raw, *, root=R4_ROOT):
    require(review["prior_r4_journal"] == R4_PIN, "R4_HISTORICAL_PIN")
    digest, facts = read_r4_journal(root)
    require(digest == R4_PIN and facts["db_cid"] == review["db_cid"]
            and facts["cluster"] == ops.digest(review["cluster"].encode()), "R4_JOURNAL_BINDING")
    require(evidence_raw == encode(evidence_document(review, facts)), "R4_EVIDENCE_BINDING")
    return facts


def verify_history_identity(root, identity):
    """The independently pinned digest includes these exact inode signatures.
    No re-hashing is needed between full checks if every signature (including
    ctime), name and directory identity still matches on both sides.
    """
    st, prior, items = identity
    records = dict(items)
    fd = _directory(root)
    try:
        child = _directory(root/"observation-prior", parent=fd)
        try:
            def verify():
                require(_signature(os.fstat(fd)) == st == _signature(root.lstat())
                        and _signature(os.fstat(child)) == prior ==
                            _signature((root/"observation-prior").lstat())
                        and set(os.listdir(fd)) == R4_FILES | {"observation-prior"}
                        and set(os.listdir(child)) == LINK_NAMES, "R4_JOURNAL_DRIFT")
                for name in R4_FILES:
                    require(_signature(os.stat(name,dir_fd=fd,follow_symlinks=False)) ==
                            records[name], "R4_JOURNAL_FILE_DRIFT")
                for name in LINK_NAMES:
                    require(_signature(os.stat(name,dir_fd=child,follow_symlinks=False)) ==
                            records["observation-prior/"+name], "R4_PRIOR_DRIFT")
            verify()
            verify()
        finally:
            os.close(child)
    finally:
        os.close(fd)


def bind_history(review, evidence_raw, *, root=R4_ROOT):
    digest, facts, identity = read_r4_journal(root, include_identity=True)
    require(review["prior_r4_journal"] == digest == R4_PIN
            and facts["db_cid"] == review["db_cid"]
            and facts["cluster"] == ops.digest(review["cluster"].encode())
            and evidence_raw == encode(evidence_document(review, facts)), "R4_EVIDENCE_BINDING")
    return facts, identity
