"""F5B2-R4 approval contract: reviewed evidence digests and one-shot consume.

Pure filesystem helpers for MiniPC isolated rehearsal. No Docker, KIS,
production DB, or live collector access. Existing failure journals are never
modified or deleted by these helpers.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat


SCHEMA_APPROVAL = "F5B2_R4_APPROVAL_V1"
SCHEMA_CONSUMED = "F5B2_R4_CONSUMED_V1"
SCOPE_SYNTHETIC = "SYNTHETIC_ISOLATED_ONLY"
REGISTRY_NAME = "approval-registry"
ISSUED_NAME = "issued"
CONSUMED_NAME = "consumed"
SPENT_NAME = "spent"
APPROVAL_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ApprovalHold(RuntimeError):
    """Contract failure; callers map this onto the F5B Hold surface."""


def need(ok, code):
    if not ok:
        raise ApprovalHold(code)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def registry_root(state: Path) -> Path:
    return state / REGISTRY_NAME


def issued_path(state: Path, approval_id: str) -> Path:
    return registry_root(state) / ISSUED_NAME / f"{approval_id}.json"


def consumed_path(state: Path, approval_id: str) -> Path:
    return registry_root(state) / CONSUMED_NAME / f"{approval_id}.json"


def _is_reserved_name(name: str) -> bool:
    return name == REGISTRY_NAME


def _file_digest(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _entry_digest(path: Path, *, rel: str) -> dict:
    st = path.lstat()
    need(not stat.S_ISLNK(st.st_mode), "EVIDENCE_SYMLINK_FORBIDDEN")
    if stat.S_ISREG(st.st_mode):
        need(st.st_nlink == 1, "EVIDENCE_HARD_LINK_FORBIDDEN")
        return {
            "path": rel,
            "kind": "file",
            "mode": stat.S_IMODE(st.st_mode),
            "size": st.st_size,
            "sha256": _file_digest(path),
        }
    if stat.S_ISDIR(st.st_mode):
        children = []
        for child in sorted(path.iterdir(), key=lambda p: p.name):
            need(child.name not in ("", ".", ".."), "EVIDENCE_NAME_INVALID")
            need(child.name == Path(child.name).name, "EVIDENCE_NAME_INVALID")
            children.append(_entry_digest(child, rel=f"{rel}/{child.name}"))
        return {
            "path": rel,
            "kind": "dir",
            "mode": stat.S_IMODE(st.st_mode),
            "children": children,
        }
    raise ApprovalHold("EVIDENCE_UNKNOWN_FILE_TYPE")


def inspect_state_layout(state: Path, *, active_root=None) -> tuple[list[dict], str]:
    """Return reviewed evidence entries and aggregate digest.

    Reserved approval-registry content is excluded from the digest but still
    validated when present. Symlinks and unknown node types HOLD.
    """
    need(state.exists(), "STATE_MISSING")
    st = state.lstat()
    need(stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode),
         "STATE_DIR_NOT_PRIVATE")
    need(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700,
         "STATE_DIR_NOT_PRIVATE")

    evidence = []
    for child in sorted(state.iterdir(), key=lambda p: p.name):
        name = child.name
        need(name not in ("", ".", "..") and name == Path(name).name,
             "EVIDENCE_NAME_INVALID")
        cst = child.lstat()
        if _is_reserved_name(name):
            need(stat.S_ISDIR(cst.st_mode) and not stat.S_ISLNK(cst.st_mode),
                 "APPROVAL_REGISTRY_INVALID")
            need(cst.st_uid == os.geteuid() and stat.S_IMODE(cst.st_mode) == 0o700,
                 "APPROVAL_REGISTRY_INVALID")
            _validate_registry(child)
            continue
        if child == active_root:
            need(stat.S_ISDIR(cst.st_mode) and cst.st_uid == os.geteuid()
                 and stat.S_IMODE(cst.st_mode) == 0o700, "EVIDENCE_REVIEW_INVALID")
            continue
        evidence.append(_entry_digest(child, rel=name))

    digest = _sha256_bytes(_canonical({"schema": "F5B2_R4_EVIDENCE_V1",
                                       "entries": evidence}))
    return evidence, digest


def read_record(path):
    def unique(pairs):
        need(len(dict(pairs)) == len(pairs), "APPROVAL_RECORD_INVALID")
        return dict(pairs)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(fd)
            need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and
                 st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o600
                 and 0 < st.st_size <= 1024**2, "APPROVAL_RECORD_INVALID")
            data = handle.read(st.st_size + 1)
            need(len(data) == st.st_size and os.path.samestat(st, path.lstat()),
                 "APPROVAL_RECORD_INVALID")
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        need(isinstance(value, dict), "APPROVAL_RECORD_INVALID")
        return value
    except (OSError, ValueError, RecursionError):
        raise ApprovalHold("APPROVAL_RECORD_INVALID") from None


def _validate_registry(registry: Path) -> None:
    allowed = {ISSUED_NAME, CONSUMED_NAME, SPENT_NAME}
    names = {p.name for p in registry.iterdir()}
    need(names <= allowed, "APPROVAL_REGISTRY_UNKNOWN_ENTRY")
    need(names == allowed, "APPROVAL_REGISTRY_INCOMPLETE")
    ids = {name: set() for name in allowed}
    for child in registry.iterdir():
        need(child.name in allowed, "APPROVAL_REGISTRY_UNKNOWN_ENTRY")
        st = child.lstat()
        need(stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode),
             "APPROVAL_REGISTRY_INVALID")
        need(st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700,
             "APPROVAL_REGISTRY_INVALID")
        for item in child.iterdir():
            need(item.name.endswith(".json"), "APPROVAL_RECORD_NAME_INVALID")
            aid = item.name[:-5]
            need(bool(APPROVAL_ID_RE.fullmatch(aid)), "APPROVAL_ID_INVALID")
            ids[child.name].add(aid)
            ist = item.lstat()
            need(stat.S_ISREG(ist.st_mode) and not stat.S_ISLNK(ist.st_mode),
                 "APPROVAL_RECORD_INVALID")
            need(ist.st_uid == os.geteuid() and stat.S_IMODE(ist.st_mode) == 0o600
                 and ist.st_nlink == 1, "APPROVAL_RECORD_INVALID")


    need(ids[SPENT_NAME] == ids[CONSUMED_NAME] <= ids[ISSUED_NAME],
         "APPROVAL_LEDGER_MISMATCH")
    for aid in ids[ISSUED_NAME]:
        issued = load_issued_approval(registry.parent, aid)
        if aid not in ids[CONSUMED_NAME]:
            continue
        record = read_record(consumed_path(registry.parent, aid))
        entries = record.get("reviewed_entries")
        stamp = record.get("consumed_at_utc")
        need(isinstance(entries, list) and entries and isinstance(stamp, str),
             "APPROVAL_RECORD_INVALID")
        digest = _sha256_bytes(_canonical({"schema": "F5B2_R4_EVIDENCE_V1", "entries": entries}))
        need(digest == issued["reviewed_evidence_digest"] and
             _parse_expiry(stamp) < _parse_expiry(issued["expires_at_utc"]) and
             record.get("automatic_retry_allowed") is False and
             record == build_consumed_record(approval=issued, evidence_entries=entries,
                                             consumed_at_utc=stamp),
             "APPROVAL_LEDGER_MISMATCH")
        marker = read_record(registry / SPENT_NAME / (aid + ".json"))
        need(marker == _marker(issued, record), "APPROVAL_LEDGER_MISMATCH")


def _marker(issued, record):
    return {"issued_sha256": _sha256_bytes(_canonical(issued)),
            "consumed_sha256": _sha256_bytes(_canonical(record))}


def build_approval(*, approval_id: str, candidate_sha: str,
                   reviewed_evidence_digest: str, expires_at_utc: str,
                   scope: str = SCOPE_SYNTHETIC) -> dict:
    need(bool(APPROVAL_ID_RE.fullmatch(approval_id)), "APPROVAL_ID_INVALID")
    need(bool(SHA1_RE.fullmatch(candidate_sha)), "APPROVAL_CANDIDATE_SHA_INVALID")
    need(bool(SHA256_RE.fullmatch(reviewed_evidence_digest)),
         "APPROVAL_EVIDENCE_DIGEST_INVALID")
    need(scope == SCOPE_SYNTHETIC, "APPROVAL_SCOPE_INVALID")
    _parse_expiry(expires_at_utc)
    return {
        "schema": SCHEMA_APPROVAL,
        "approval_id": approval_id,
        "candidate_sha": candidate_sha,
        "reviewed_evidence_digest": reviewed_evidence_digest,
        "scope": scope,
        "expires_at_utc": expires_at_utc,
        "automatic_retry_allowed": False,
    }


def _parse_expiry(value: str) -> datetime:
    need(isinstance(value, str) and value.endswith("Z"), "APPROVAL_EXPIRY_INVALID")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except ValueError as exc:
        raise ApprovalHold("APPROVAL_EXPIRY_INVALID") from exc
    return parsed


def load_issued_approval(state: Path, approval_id: str) -> dict:
    need(bool(APPROVAL_ID_RE.fullmatch(approval_id)), "APPROVAL_ID_INVALID")
    path = issued_path(state, approval_id)
    need(path.exists() and not path.is_symlink(), "APPROVAL_REQUIRED")
    st = path.lstat()
    need(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()
         and stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1,
         "APPROVAL_RECORD_INVALID")
    raw = read_record(path)
    need(isinstance(raw.get("candidate_sha"), str) and
         isinstance(raw.get("reviewed_evidence_digest"), str), "APPROVAL_RECORD_INVALID")
    expected_keys = {
        "schema", "approval_id", "candidate_sha", "reviewed_evidence_digest",
        "scope", "expires_at_utc", "automatic_retry_allowed",
    }
    need(set(raw) == expected_keys, "APPROVAL_RECORD_INVALID")
    need(raw["schema"] == SCHEMA_APPROVAL, "APPROVAL_RECORD_INVALID")
    need(raw["approval_id"] == approval_id, "APPROVAL_ID_MISMATCH")
    need(raw["automatic_retry_allowed"] is False, "APPROVAL_RETRY_FORBIDDEN")
    need(raw["scope"] == SCOPE_SYNTHETIC, "APPROVAL_SCOPE_INVALID")
    need(bool(SHA1_RE.fullmatch(raw["candidate_sha"])),
         "APPROVAL_CANDIDATE_SHA_INVALID")
    need(bool(SHA256_RE.fullmatch(raw["reviewed_evidence_digest"])),
         "APPROVAL_EVIDENCE_DIGEST_INVALID")
    _parse_expiry(raw["expires_at_utc"])
    return raw


def assert_approval_matches(*, approval: dict, candidate_sha: str,
                            evidence_digest: str, now: datetime | None = None) -> None:
    now = now or datetime.now(timezone.utc)
    need(now.tzinfo is not None, "APPROVAL_CLOCK_INVALID")
    need(approval["candidate_sha"] == candidate_sha, "APPROVAL_CANDIDATE_MISMATCH")
    need(approval["reviewed_evidence_digest"] == evidence_digest,
         "APPROVAL_EVIDENCE_DIGEST_MISMATCH")
    expires = _parse_expiry(approval["expires_at_utc"])
    need(now < expires, "APPROVAL_EXPIRED")


def ensure_registry_dirs(state: Path) -> None:
    """Create private registry dirs under an already-locked state root."""
    st = state.lstat()
    need(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
         and stat.S_IMODE(st.st_mode) == 0o700, "STATE_DIR_NOT_PRIVATE")
    registry = registry_root(state)
    if registry.exists() or registry.is_symlink():
        inspect_state_layout(state)
        return
    for path in (registry, registry / ISSUED_NAME, registry / CONSUMED_NAME,
                 registry / SPENT_NAME):
        path.mkdir(mode=0o700)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def write_issued_approval(state: Path, approval: dict) -> Path:
    """Operator/test helper: write-once issued approval. Never overwrites."""
    approval_id = approval["approval_id"]
    need(bool(APPROVAL_ID_RE.fullmatch(approval_id)), "APPROVAL_ID_INVALID")
    ensure_registry_dirs(state)
    path = issued_path(state, approval_id)
    data = _canonical(approval)
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=dfd)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return path


def write_consumed_record(state: Path, record: dict) -> Path:
    """Atomically persist consumption before any Docker mutation."""
    approval_id = record["approval_id"]
    need(bool(APPROVAL_ID_RE.fullmatch(approval_id)), "APPROVAL_ID_INVALID")
    issued = load_issued_approval(state, approval_id)
    registry = registry_root(state)
    marker = registry / SPENT_NAME / (approval_id + ".json")
    path = consumed_path(state, approval_id)
    # Claim first. A crash between writes leaves a blocking, unmatched marker.
    _persist_once(marker, _marker(issued, record))
    _persist_once(path, record)
    return path


def _persist_once(path, record):
    need(not path.exists() and not path.is_symlink(), "APPROVAL_ALREADY_CONSUMED")
    data = _canonical(record)
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(path.name,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=dfd)
        except FileExistsError as exc:
            raise ApprovalHold("APPROVAL_ALREADY_CONSUMED") from exc
        except OSError as exc:
            raise ApprovalHold("APPROVAL_CONSUME_WRITE_FAILED") from exc
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.fsync(dfd)
        except OSError as exc:
            raise ApprovalHold("APPROVAL_CONSUME_WRITE_FAILED") from exc
    finally:
        os.close(dfd)
    return path


def build_consumed_record(*, approval: dict, evidence_entries: list[dict],
                          consumed_at_utc: str | None = None) -> dict:
    stamp = consumed_at_utc or datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    _parse_expiry(stamp)  # same strict Z format
    return {
        "schema": SCHEMA_CONSUMED,
        "approval_id": approval["approval_id"],
        "candidate_sha": approval["candidate_sha"],
        "reviewed_evidence_digest": approval["reviewed_evidence_digest"],
        "reviewed_entries": evidence_entries,
        "scope": approval["scope"],
        "consumed_at_utc": stamp,
        "automatic_retry_allowed": False,
    }


def verify_reviewed_entries(state: Path, reviewed_entries: list[dict],
                            expected_digest: str) -> None:
    """Re-check only the previously reviewed evidence; ignore newer runs."""
    recomputed = []
    for entry in reviewed_entries:
        need(isinstance(entry, dict) and "path" in entry, "EVIDENCE_REVIEW_INVALID")
        name = entry["path"].split("/", 1)[0]
        need(name and name == Path(name).name and not _is_reserved_name(name),
             "EVIDENCE_REVIEW_INVALID")
        path = state / name
        need(path.exists(), "EVIDENCE_REVIEW_MISSING")
        # Only top-level reviewed roots are re-hashed in full.
        if "/" in entry["path"]:
            raise ApprovalHold("EVIDENCE_REVIEW_INVALID")
        recomputed.append(_entry_digest(path, rel=name))
    need(recomputed == reviewed_entries, "EVIDENCE_REVIEW_TAMPERED")
    digest = _sha256_bytes(_canonical({"schema": "F5B2_R4_EVIDENCE_V1",
                                       "entries": recomputed}))
    need(digest == expected_digest, "EVIDENCE_REVIEW_TAMPERED")


def consume_approval(*, state: Path, approval_id: str, candidate_sha: str,
                     now: datetime | None = None) -> dict:
    """Validate issued approval against current evidence and consume once.

    Must run under the caller's exclusive STATE flock. Records consumption
    before returning so crash/retry cannot reuse the approval.
    """
    need(bool(APPROVAL_ID_RE.fullmatch(approval_id or "")), "APPROVAL_ID_INVALID")
    if consumed_path(state, approval_id).exists():
        raise ApprovalHold("APPROVAL_ALREADY_CONSUMED")
    try:
        entries, digest = inspect_state_layout(state)
    except ApprovalHold:
        if (registry_root(state) / SPENT_NAME / (approval_id + ".json")).exists():
            raise ApprovalHold("APPROVAL_ALREADY_CONSUMED") from None
        raise
    need(entries, "APPROVAL_WITHOUT_EVIDENCE")
    approval = load_issued_approval(state, approval_id)
    assert_approval_matches(approval=approval, candidate_sha=candidate_sha,
                            evidence_digest=digest, now=now)
    record = build_consumed_record(
        approval=approval, evidence_entries=entries,
        consumed_at_utc=now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if now else None)
    write_consumed_record(state, record)
    return record


def require_no_unreviewed_evidence(state: Path) -> None:
    """Readonly/full preflight: any preserved evidence still requires review."""
    if not state.exists() and not state.is_symlink():
        return
    entries, _digest = inspect_state_layout(state)
    need(not entries, "PRIOR_FAILURE_EVIDENCE_REQUIRES_REVIEW")
