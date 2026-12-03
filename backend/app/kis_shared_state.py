"""Offline-testable cross-process KIS quote/token gate. NEVER a scheduler.

Optional protection for the read-only KIS provider. Linux flock + protected
on-disk JSON keep shared state across process restarts. Tokens are stored as
plaintext inside owner-only 0700/0600 storage; protect home backups accordingly.

No implicit token issuance, retries, sleeps, API routes, or DB writes.
Read-only readiness inspection never debits quota, mutates token fields, or
creates MD06 attempt markers.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import stat
import time
from typing import Callable, Mapping, Protocol

from app.kis_readonly import (
    KR_DAILY_PATH, US_DAILY_PATH, KR_CURRENT_PATH, US_CURRENT_PATH,
    TOKEN_PATH, KisCredentials,
    KisReadOnlyError, Transport,
)

EXPECTED_TR = {
    KR_DAILY_PATH: "FHKST03010100",
    US_DAILY_PATH: "HHDFS76240000",
    KR_CURRENT_PATH: "FHKST01010100",
    US_CURRENT_PATH: "HHDFS00000300",
}
MAX_HTTP_REQUESTS_24H = 60
MIN_TOKEN_ISSUE_GAP = 24 * 3600
MIN_QUOTE_GAP = 1.25
MAX_STATE_BYTES = 16384
STATE_FILE = "kis-shared-state.json"
LOCK_FILE = "kis-shared-state.lock"
ISSUE_MARKER = "kis-ever-attempted-token.marker"

TOKEN_USABLE = "TOKEN_USABLE"
TOKEN_ISSUABLE = "TOKEN_ISSUABLE"
TOKEN_ISSUE_GAP_ACTIVE = "TOKEN_ISSUE_GAP_ACTIVE"
TOKEN_ISSUE_DENIED = "TOKEN_ISSUE_DENIED"
TOKEN_STATE_UNAVAILABLE = "TOKEN_STATE_UNAVAILABLE"

_READINESS_STATE_UNAVAILABLE = frozenset({
    "KIS_SHARED_DIR_UNAVAILABLE", "KIS_SHARED_DIR_UNSAFE",
    "KIS_SHARED_LOCK_UNAVAILABLE", "KIS_SHARED_LOCK_UNSAFE",
    "KIS_SHARED_LOCK_BUSY", "KIS_SHARED_STATE_UNAVAILABLE",
    "KIS_SHARED_STATE_INVALID", "KIS_SHARED_STATE_UNSAFE",
    "KIS_SHARED_CLOCK_INVALID", "KIS_SHARED_CLOCK_ROLLBACK",
    "KIS_SHARED_ISSUE_MARKER_UNAVAILABLE", "KIS_SHARED_ISSUE_MARKER_UNSAFE",
})
_READINESS_ISSUE_DENIED = frozenset({
    "KIS_SHARED_STATE_LOST_AFTER_ISSUE", "KIS_SHARED_CREDENTIAL_MISMATCH",
    "INVALID_KIS_CREDENTIALS",
})


class KisSharedStateError(KisReadOnlyError):
    """Only fixed status codes; never raw upstream or stored state."""


@dataclass(frozen=True)
class TokenReadiness:
    """Non-secret readiness verdict for collectors. Never carries token values."""

    code: str
    gap_ends_at: float | None = None


@dataclass(frozen=True)
class HttpPreflight:
    """Advisory under-flock snapshot only. Not a substitute for in-lock gates.

    MD05/MD06/other callers may consume budget after this returns. Authoritative
    MD08 checks must run inside call_quote via HttpCriticalGate.
    """

    used_requests_24h: int
    request_cap: int
    slots_remaining: int
    quote_spacing_ok: bool
    token_readiness: TokenReadiness
    needs_token: bool
    advisory_only: bool = True


@dataclass(frozen=True)
class HttpCriticalSnapshot:
    """Live ledger view while KisSharedState flock is held (no secrets)."""

    used_requests_24h: int
    request_cap: int
    slots_remaining: int
    quote_spacing_ok: bool
    token_readiness: TokenReadiness
    needs_token: bool
    phase: str  # "BEFORE_TOKEN_POST" | "BEFORE_QUOTE_GET"


class HttpCriticalGate(Protocol):
    """Optional in-lock callbacks for MD08. MD05/MD06 omit this (unchanged)."""

    def before_token_http(self, snap: HttpCriticalSnapshot) -> None:
        """Runs under KIS flock immediately before token POST debit/transport."""

    def before_quote_http(self, snap: HttpCriticalSnapshot) -> None:
        """Runs under KIS flock immediately before quote GET debit/transport."""


def _valid_token(value: object) -> bool:
    return isinstance(value, str) and 10 <= len(value) <= 4096 and not any(
        character.isspace() for character in value
    )


def _number(value: object, *, optional: bool = False) -> bool:
    return (optional and value is None) or (
        type(value) in (int, float) and math.isfinite(value)
        and 0 <= value < 10**12
    )


class KisSharedState:
    """One owner/host/filesystem state. New token issue is default-DENIED.

    Cross-host, NFS and unrelated user accounts are NOT coordinated. Caller
    must explicitly choose live_enabled=True AND allow_new_token=True to
    authorize an issuance. No default state is initialized on deployment.
    """

    def __init__(self, directory: str | Path, *,
                 clock: Callable[[], float] = time.time,
                 request_cap: int = MAX_HTTP_REQUESTS_24H):
        if type(request_cap) is not int or not 2 <= request_cap <= MAX_HTTP_REQUESTS_24H:
            raise KisSharedStateError("KIS_SHARED_INVALID_REQUEST_CAP")
        self._request_cap = request_cap
        self._dir = Path(directory)
        if not self._dir.is_absolute():
            raise KisSharedStateError("KIS_SHARED_DIR_MUST_BE_ABSOLUTE")
        self._clock = clock

    @property
    def directory(self) -> Path:
        """Absolute private state directory (same host path MD06/MD08 must share)."""
        return self._dir

    def _secure_dir(self):
        try:
            info = self._dir.lstat()
        except OSError:
            raise KisSharedStateError("KIS_SHARED_DIR_UNAVAILABLE") from None
        if (not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise KisSharedStateError("KIS_SHARED_DIR_UNSAFE")

    @contextmanager
    def _lock(self):
        self._secure_dir()
        try:
            fd = os.open(
                self._dir / LOCK_FILE,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                0o600,
            )
        except OSError:
            raise KisSharedStateError("KIS_SHARED_LOCK_UNAVAILABLE") from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() \
                    or stat.S_IMODE(info.st_mode) != 0o600:
                raise KisSharedStateError("KIS_SHARED_LOCK_UNSAFE")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise KisSharedStateError("KIS_SHARED_LOCK_BUSY") from None
            yield
        finally:
            os.close(fd)

    def _mark_token_attempt_once(self):
        """Durable marker retained independently of replaceable token cache.

        If the state file disappears after a token attempt, the marker stops
        accidental 'first run' reissuance. Never automatically remove it.
        """
        path = self._dir / ISSUE_MARKER
        try:
            fd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
        except FileExistsError:
            try:
                info = path.lstat()
            except OSError:
                raise KisSharedStateError("KIS_SHARED_ISSUE_MARKER_UNAVAILABLE") from None
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() \
                    or stat.S_IMODE(info.st_mode) != 0o600:
                raise KisSharedStateError("KIS_SHARED_ISSUE_MARKER_UNSAFE")
            return
        except OSError:
            raise KisSharedStateError("KIS_SHARED_ISSUE_MARKER_UNAVAILABLE") from None
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write("TOKEN_ATTEMPT_RECORDED\\n")
                stream.flush()
                os.fsync(stream.fileno())
            dirfd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except Exception:
            raise KisSharedStateError("KIS_SHARED_ISSUE_MARKER_WRITE_FAILED") from None

    def _read(self, fingerprint: str) -> dict:
        path = self._dir / STATE_FILE
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            try:
                marker_info = (self._dir / ISSUE_MARKER).lstat()
            except FileNotFoundError:
                pass
            except OSError:
                raise KisSharedStateError("KIS_SHARED_ISSUE_MARKER_UNAVAILABLE") from None
            else:
                # An older issue attempt existed but state was lost/deleted;
                # never silently permit a fresh token with a blank timestamp.
                raise KisSharedStateError("KIS_SHARED_STATE_LOST_AFTER_ISSUE")
            return {
                "version": 1, "fingerprint": fingerprint, "token": None,
                "expires_at": None, "last_token_attempt": None,
                "last_quote_attempt": None, "last_clock": None,
                "requests": [],
            }
        except OSError:
            raise KisSharedStateError("KIS_SHARED_STATE_UNAVAILABLE") from None
        try:
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() \
                        or stat.S_IMODE(info.st_mode) != 0o600:
                    raise KisSharedStateError("KIS_SHARED_STATE_UNSAFE")
                if not 1 <= info.st_size <= MAX_STATE_BYTES:
                    raise KisSharedStateError("KIS_SHARED_STATE_INVALID")
                raw = stream.read(MAX_STATE_BYTES + 1)
            state = json.loads(raw)
        except KisSharedStateError:
            raise
        except (OSError, UnicodeError, ValueError, TypeError):
            raise KisSharedStateError("KIS_SHARED_STATE_INVALID") from None
        if not isinstance(state, dict) or set(state) != {
            "version", "fingerprint", "token", "expires_at",
            "last_token_attempt", "last_quote_attempt", "last_clock",
            "requests",
        } or type(state["version"]) is not int or state["version"] != 1:
            raise KisSharedStateError("KIS_SHARED_STATE_INVALID")
        if state["fingerprint"] != fingerprint:
            raise KisSharedStateError("KIS_SHARED_CREDENTIAL_MISMATCH")
        if (state["token"] is not None and not _valid_token(state["token"])) \
                or not all(_number(state[name], optional=True) for name in (
                    "expires_at", "last_token_attempt", "last_quote_attempt",
                    "last_clock",
                )):
            raise KisSharedStateError("KIS_SHARED_STATE_INVALID")
        if not isinstance(state["requests"], list) or len(state["requests"]) > MAX_HTTP_REQUESTS_24H \
                or not all(_number(value) for value in state["requests"]):
            raise KisSharedStateError("KIS_SHARED_STATE_INVALID")
        if (state["token"] is None) != (state["expires_at"] is None):
            raise KisSharedStateError("KIS_SHARED_STATE_INVALID")
        return state

    def _write(self, state: dict):
        temp = self._dir / (".kis-shared-" + secrets.token_hex(12))
        try:
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(state, stream, separators=(",", ":"), ensure_ascii=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self._dir / STATE_FILE)
                dirfd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)
            except Exception:
                raise
        except Exception:
            raise KisSharedStateError("KIS_SHARED_STATE_WRITE_FAILED") from None
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _now(self, state: dict) -> float:
        try:
            now = self._clock()
        except Exception:
            raise KisSharedStateError("KIS_SHARED_CLOCK_INVALID") from None
        if not _number(now) or now < 1600000000:
            raise KisSharedStateError("KIS_SHARED_CLOCK_INVALID")
        if state["last_clock"] is not None and now < state["last_clock"]:
            raise KisSharedStateError("KIS_SHARED_CLOCK_ROLLBACK")
        return float(now)

    def _reserve(self, state: dict, now: float):
        recent = [ts for ts in state["requests"] if ts > now - 86400]
        if len(recent) >= self._request_cap:
            raise KisSharedStateError("KIS_SHARED_DAILY_CAP")
        recent.append(now)
        state["requests"] = recent
        state["last_clock"] = now
        self._write(state)  # durable reservation BEFORE an outbound request

    def _token_readiness_from_state(
        self, state: dict, now: float, *, allow_new_token: bool,
    ) -> tuple[TokenReadiness, bool, int, bool]:
        """Compute readiness from an already-locked state snapshot."""
        token = state["token"]
        needs_token = token is None or state["expires_at"] <= now + 60
        recent_count = sum(ts > now - 86400 for ts in state["requests"])
        spacing_ok = (
            state["last_quote_attempt"] is None
            or now - state["last_quote_attempt"] >= MIN_QUOTE_GAP
        )
        if not needs_token:
            if recent_count + 1 > self._request_cap:
                return TokenReadiness(TOKEN_ISSUE_DENIED), needs_token, recent_count, spacing_ok
            return TokenReadiness(TOKEN_USABLE), needs_token, recent_count, spacing_ok
        if recent_count + 2 > self._request_cap:
            return TokenReadiness(TOKEN_ISSUE_DENIED), needs_token, recent_count, spacing_ok
        if not allow_new_token:
            return TokenReadiness(TOKEN_ISSUE_DENIED), needs_token, recent_count, spacing_ok
        if state["last_token_attempt"] is not None \
                and now - state["last_token_attempt"] < MIN_TOKEN_ISSUE_GAP:
            return (
                TokenReadiness(
                    TOKEN_ISSUE_GAP_ACTIVE,
                    gap_ends_at=float(state["last_token_attempt"]) + MIN_TOKEN_ISSUE_GAP,
                ),
                needs_token,
                recent_count,
                spacing_ok,
            )
        return TokenReadiness(TOKEN_ISSUABLE), needs_token, recent_count, spacing_ok

    def inspect_token_readiness(
        self, credentials: KisCredentials, *, allow_new_token: bool = False,
    ) -> TokenReadiness:
        """Read-only issueability check under flock. No HTTP, quota, or writes.

        Usable cached tokens still require ≥1 remaining request slot for the
        first quote. New issue keeps the existing ≥2-slot preflight. Cap
        shortfall is DENIED (not GAP). Callers must still re-validate under
        call_quote before any real issue or quote.
        """
        if not isinstance(credentials, KisCredentials):
            return TokenReadiness(TOKEN_ISSUE_DENIED)
        fingerprint = hashlib.sha256(credentials.appkey.encode("utf-8")).hexdigest()
        try:
            with self._lock():
                state = self._read(fingerprint)
                now = self._now(state)
                readiness, _, _, _ = self._token_readiness_from_state(
                    state, now, allow_new_token=allow_new_token,
                )
                return readiness
        except KisSharedStateError as exc:
            code = str(exc)
            if code in _READINESS_STATE_UNAVAILABLE:
                return TokenReadiness(TOKEN_STATE_UNAVAILABLE)
            if code in _READINESS_ISSUE_DENIED:
                return TokenReadiness(TOKEN_ISSUE_DENIED)
            return TokenReadiness(TOKEN_STATE_UNAVAILABLE)

    def inspect_http_preflight(
        self, credentials: KisCredentials, *, allow_new_token: bool = False,
    ) -> HttpPreflight:
        """Advisory under-flock snapshot. No debit, no transport.

        Not authoritative for MD08 spend decisions — concurrent MD05/MD06 may
        consume slots after return. MD08 must re-validate via HttpCriticalGate
        inside call_quote under the same flock as each HTTP attempt.
        """
        if not isinstance(credentials, KisCredentials):
            raise KisSharedStateError("INVALID_KIS_CREDENTIALS")
        fingerprint = hashlib.sha256(credentials.appkey.encode("utf-8")).hexdigest()
        with self._lock():
            state = self._read(fingerprint)
            now = self._now(state)
            readiness, needs_token, used, spacing_ok = self._token_readiness_from_state(
                state, now, allow_new_token=allow_new_token,
            )
            return HttpPreflight(
                used_requests_24h=used,
                request_cap=self._request_cap,
                slots_remaining=max(self._request_cap - used, 0),
                quote_spacing_ok=spacing_ok,
                token_readiness=readiness,
                needs_token=needs_token,
                advisory_only=True,
            )

    def _critical_snap(
        self, state: dict, now: float, *, allow_new_token: bool, phase: str,
    ) -> HttpCriticalSnapshot:
        readiness, needs_token, used, spacing_ok = self._token_readiness_from_state(
            state, now, allow_new_token=allow_new_token,
        )
        return HttpCriticalSnapshot(
            used_requests_24h=used,
            request_cap=self._request_cap,
            slots_remaining=max(self._request_cap - used, 0),
            quote_spacing_ok=spacing_ok,
            token_readiness=readiness,
            needs_token=needs_token,
            phase=phase,
        )

    def call_quote(
        self, credentials: KisCredentials, transport: Transport, *,
        path: str, tr_id: str, params: Mapping[str, str],
        live_enabled: bool = False, allow_new_token: bool = False,
        critical_gate: HttpCriticalGate | None = None,
    ) -> Mapping[str, object]:
        """At most token POST + quote GET; never automatic retry.

        Optional critical_gate runs under this flock immediately before each
        outbound HTTP (token POST and quote GET). MD05/MD06 omit it — contract
        unchanged. Gate must not acquire locks that invert order vs KIS flock.
        """
        if not live_enabled:
            raise KisSharedStateError("KIS_LIVE_READ_DISABLED")
        if not isinstance(credentials, KisCredentials):
            raise KisSharedStateError("INVALID_KIS_CREDENTIALS")
        if path not in EXPECTED_TR or EXPECTED_TR[path] != tr_id \
                or not isinstance(params, Mapping) \
                or not all(isinstance(k, str) and isinstance(v, str)
                           for k, v in params.items()):
            raise KisSharedStateError("KIS_SHARED_QUOTE_NOT_ALLOWED")
        fingerprint = hashlib.sha256(credentials.appkey.encode("utf-8")).hexdigest()
        with self._lock():
            state = self._read(fingerprint)
            now = self._now(state)
            if state["last_quote_attempt"] is not None \
                    and now - state["last_quote_attempt"] < MIN_QUOTE_GAP:
                raise KisSharedStateError("KIS_SHARED_QUOTE_RATE_LIMIT")
            token = state["token"]
            needs_token = token is None or state["expires_at"] <= now + 60
            recent_count = sum(ts > now - 86400 for ts in state["requests"])
            if recent_count + (2 if needs_token else 1) > self._request_cap:
                raise KisSharedStateError("KIS_SHARED_DAILY_CAP")
            if token is None or state["expires_at"] <= now + 60:
                if not allow_new_token:
                    raise KisSharedStateError("KIS_SHARED_TOKEN_MISSING_ISSUE_DENIED")
                if state["last_token_attempt"] is not None \
                        and now - state["last_token_attempt"] < MIN_TOKEN_ISSUE_GAP:
                    raise KisSharedStateError("KIS_SHARED_TOKEN_ISSUE_TOO_SOON")
                if critical_gate is not None:
                    critical_gate.before_token_http(
                        self._critical_snap(
                            state, now, allow_new_token=allow_new_token,
                            phase="BEFORE_TOKEN_POST",
                        )
                    )
                # An independent marker survives state-file loss. Place it
                # BEFORE quota reservation/transport and fail closed on I/O.
                self._mark_token_attempt_once()
                state["token"] = None
                state["expires_at"] = None
                state["last_token_attempt"] = now
                self._reserve(state, now)
                try:
                    result = transport(
                        "POST", TOKEN_PATH, {"content-type": "application/json"},
                        body={"grant_type": "client_credentials",
                              "appkey": credentials.appkey,
                              "appsecret": credentials.appsecret},
                    )
                    token, ttl = result.get("access_token"), result.get("expires_in")
                    if isinstance(ttl, str) and ttl.isdecimal():
                        ttl = int(ttl)
                    if not _valid_token(token) or type(ttl) is not int \
                            or not 120 <= ttl <= 86400:
                        raise KisSharedStateError("KIS_SHARED_TOKEN_REPLY_INVALID")
                except KisSharedStateError:
                    raise
                except Exception:
                    raise KisSharedStateError("KIS_SHARED_TOKEN_REQUEST_FAILED") from None
                state["token"] = token
                state["expires_at"] = now + ttl - 60
                self._write(state)
            now = self._now(state)
            if critical_gate is not None:
                # Re-read after possible token POST; gate sees live ledger.
                state = self._read(fingerprint)
                now = self._now(state)
                critical_gate.before_quote_http(
                    self._critical_snap(
                        state, now, allow_new_token=allow_new_token,
                        phase="BEFORE_QUOTE_GET",
                    )
                )
                token = state["token"]
                if not _valid_token(token):
                    raise KisSharedStateError("KIS_SHARED_TOKEN_MISSING_ISSUE_DENIED")
            # Debit quota and timestamp before GET, including failed attempts.
            state["last_quote_attempt"] = now
            self._reserve(state, now)
            try:
                result = transport(
                    "GET", path,
                    {"authorization": "Bearer " + token,
                     "appkey": credentials.appkey,
                     "appsecret": credentials.appsecret,
                     "content-type": "application/json",
                     "tr_id": tr_id},
                    params=params,
                )
            except Exception:
                raise KisSharedStateError("KIS_SHARED_QUOTE_REQUEST_FAILED") from None
            if not isinstance(result, Mapping):
                raise KisSharedStateError("KIS_SHARED_QUOTE_REPLY_INVALID")
            return result
