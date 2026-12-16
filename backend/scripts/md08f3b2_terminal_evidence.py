"""Pure evidence classifier for the disposable F3B2 CI fixture only.

Not imported by app, worker, relay or launcher. Never converts a socket
fault into EOF or authorizes an operational write/commit/activation.
"""
from __future__ import annotations

import errno

CLEAN_EOF = "CLEAN_EOF"
VERIFIED_TERMINAL_RESET = "VERIFIED_TERMINAL_RESET"
STREAM_FAILED = "STREAM_FAILED"
CLEANUP_FAILED = "CLEANUP_FAILED"
UNVERIFIED_TERMINATION = "UNVERIFIED_TERMINATION"

ACCEPTED_CI_TERMINATIONS = frozenset({CLEAN_EOF, VERIFIED_TERMINAL_RESET})

_MAX_RELAY_BYTES = 8 * 1024 * 1024


def _int(value, *, minimum=0):
    return type(value) is int and value >= minimum


def _exact_pair(value, expected):
    return (type(value) is tuple and len(value) == 2
            and all(type(a) is type(b) and a == b
                    for a, b in zip(value, expected)))


def classify_terminal(evidence: dict) -> str:
    """Fail closed on missing, malformed or contradictory CI evidence.

    The caller obtains evidence from actual fixture observations, not user
    input or a production receipt. SQL success alone is never sufficient.
    """
    if type(evidence) is not dict:
        return UNVERIFIED_TERMINATION

    # Explicit cleanup failures cannot be reclassified as transport success.
    for key in ("worker_close_completed", "relay_thread_stopped", "socket_removed"):
        if evidence.get(key) is False:
            return CLEANUP_FAILED
    remaining = evidence.get("writer_sessions_remaining")
    if _int(remaining, minimum=1):
        return CLEANUP_FAILED

    # Both clean EOF and the approved terminal-reset exception require the
    # same successful, authenticated, read-only fixture SQL and cleanup.
    for key in (
        "sql_verified", "terminate_traced", "server_disconnect_observed",
        "worker_close_completed", "relay_thread_stopped", "socket_removed",
        "reconnect_denied", "fixed_connection_policy", "within_deadline",
    ):
        if evidence.get(key) is not True:
            return UNVERIFIED_TERMINATION
    if not _int(evidence.get("backend_pid"), minimum=1):
        return UNVERIFIED_TERMINATION
    if not _int(remaining) or remaining != 0:
        return UNVERIFIED_TERMINATION
    for key in ("connect_calls", "relay_dials"):
        if not _int(evidence.get(key)) or evidence[key] != 1:
            return UNVERIFIED_TERMINATION

    errors = evidence.get("relay_errors")
    results = evidence.get("relay_result_count")
    clean = evidence.get("relay_clean")
    if type(errors) is not list or not _int(results) or type(clean) is not bool:
        return UNVERIFIED_TERMINATION
    if clean:
        return CLEAN_EOF if not errors and results == 1 else UNVERIFIED_TERMINATION

    # A reset is still a failed low-level stream. It must be the only error,
    # not a simultaneous clean result, and must match the observed state.
    if len(errors) != 1 or results != 0 or type(errors[0]) is not dict:
        return STREAM_FAILED
    error = errors[0]
    if (error.get("code") != "MD08_F2A_STREAM_FAILED"
            or error.get("phase") != "recv"
            or type(error.get("errno")) is not int
            or error["errno"] != errno.ECONNRESET
            or error.get("side") != "upstream"
            or error.get("after_close_started") is not True
            or not _exact_pair(error.get("eof"), (True, False))
            or not _exact_pair(error.get("fin"), (True, False))
            or not _exact_pair(error.get("pending"), (0, 0))):
        return STREAM_FAILED
    counts = error.get("bytes")
    if (type(counts) is not tuple or len(counts) != 2
            or not all(_int(n, minimum=1) for n in counts)
            or sum(counts) > _MAX_RELAY_BYTES):
        return UNVERIFIED_TERMINATION

    # Both independent, same-fixture controls must reproduce this reset.
    # No fallback or second attempt by the worker itself is allowed.
    if (evidence.get("direct_close_control") !=
            f"MD08_F3B2_CLOSE_FAILED:OSERROR_{errno.ECONNRESET}"
            or evidence.get("direct_close_no_extra_fin") !=
            f"OSERROR_{errno.ECONNRESET}"):
        return UNVERIFIED_TERMINATION
    return VERIFIED_TERMINAL_RESET
