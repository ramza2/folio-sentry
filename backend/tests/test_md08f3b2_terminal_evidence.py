"""Pure CI receipt tests: no sockets, DB, Docker or production fixture."""
from copy import deepcopy
import errno

import pytest

from scripts.md08f3b2_terminal_evidence import (
    ACCEPTED_CI_TERMINATIONS, CLEANUP_FAILED, CLEAN_EOF, STREAM_FAILED,
    UNVERIFIED_TERMINATION, VERIFIED_TERMINAL_RESET, classify_terminal,
)


def terminal_reset():
    # Shape of the observed R5 evidence, synthetic for offline tests.
    return {
        "backend_pid": 42,
        "sql_verified": True,
        "terminate_traced": True,
        "server_disconnect_observed": True,
        "worker_close_completed": True,
        "relay_thread_stopped": True,
        "socket_removed": True,
        "reconnect_denied": True,
        "fixed_connection_policy": True,
        "within_deadline": True,
        "writer_sessions_remaining": 0,
        "connect_calls": 1,
        "relay_dials": 1,
        "relay_clean": False,
        "relay_result_count": 0,
        "relay_errors": [{
            "code": "MD08_F2A_STREAM_FAILED", "phase": "recv",
            "errno": errno.ECONNRESET, "side": "upstream",
            "after_close_started": True,
            "eof": (True, False), "fin": (True, False),
            "pending": (0, 0), "bytes": (3163, 2974),
        }],
        "direct_close_control": f"MD08_F3B2_CLOSE_FAILED:OSERROR_{errno.ECONNRESET}",
        "direct_close_no_extra_fin": f"OSERROR_{errno.ECONNRESET}",
    }


def test_verified_reset_is_distinct_and_does_not_mutate_raw_failure():
    evidence = terminal_reset()
    original = deepcopy(evidence)
    assert classify_terminal(evidence) == VERIFIED_TERMINAL_RESET
    assert evidence == original
    assert evidence["relay_clean"] is False
    assert evidence["relay_result_count"] == 0
    assert VERIFIED_TERMINAL_RESET != CLEAN_EOF
    assert ACCEPTED_CI_TERMINATIONS == {CLEAN_EOF, VERIFIED_TERMINAL_RESET}


def test_clean_eof_does_not_require_reset_controls():
    evidence = terminal_reset()
    evidence.update(relay_clean=True, relay_result_count=1, relay_errors=[])
    evidence.pop("direct_close_control")
    evidence.pop("direct_close_no_extra_fin")
    assert classify_terminal(evidence) == CLEAN_EOF


@pytest.mark.parametrize("key", list(terminal_reset()))
def test_every_missing_reset_field_is_rejected(key):
    evidence = terminal_reset()
    evidence.pop(key)
    assert classify_terminal(evidence) not in ACCEPTED_CI_TERMINATIONS


@pytest.mark.parametrize("key,value", [
    ("sql_verified", False), ("terminate_traced", False),
    ("server_disconnect_observed", False), ("worker_close_completed", False),
    ("relay_thread_stopped", False), ("socket_removed", False),
    ("reconnect_denied", False), ("fixed_connection_policy", False),
    ("within_deadline", False), ("backend_pid", 0), ("backend_pid", True),
    ("writer_sessions_remaining", 1), ("writer_sessions_remaining", False),
    ("writer_sessions_remaining", -1), ("connect_calls", 2),
    ("relay_dials", 2), ("relay_dials", True),
    ("relay_clean", True), ("relay_result_count", 1),
    ("relay_errors", []), ("relay_errors", [{}, {}]),
    ("direct_close_control", "CLEAN_EOF"),
    ("direct_close_control", "MD08_F3B2_CLOSE_FAILED:OSERROR_107"),
    ("direct_close_no_extra_fin", "TIMEOUT"),
    ("direct_close_no_extra_fin", "CLEAN_EOF"),
    ("terminate_traced", 1), ("sql_verified", "true"),
])
def test_contradictory_or_incomplete_receipt_rejected(key, value):
    evidence = terminal_reset()
    evidence[key] = value
    assert classify_terminal(evidence) not in ACCEPTED_CI_TERMINATIONS


@pytest.mark.parametrize("key,value", [
    ("code", "UNEXPECTED"), ("phase", "send"), ("phase", "shutdown"),
    ("errno", errno.EPIPE), ("errno", errno.ENOTCONN), ("errno", "104"),
    ("side", "client"), ("after_close_started", False),
    ("after_close_started", 1), ("eof", (False, False)),
    ("eof", (True, True)), ("fin", (False, False)),
    ("fin", (True, True)), ("pending", (1, 0)), ("pending", (0, 1)),
    ("pending", (False, False)), ("bytes", (0, 2974)),
    ("bytes", (3163, -1)), ("bytes", (True, 2)),
    ("bytes", (8*1024*1024, 1)), ("bytes", [3163, 2974]),
])
def test_reset_with_wrong_stream_state_rejected(key, value):
    evidence = terminal_reset()
    evidence["relay_errors"][0][key] = value
    assert classify_terminal(evidence) not in ACCEPTED_CI_TERMINATIONS


@pytest.mark.parametrize("key", list(terminal_reset()["relay_errors"][0]))
def test_missing_stream_metadata_rejected(key):
    evidence = terminal_reset()
    evidence["relay_errors"][0].pop(key)
    assert classify_terminal(evidence) not in ACCEPTED_CI_TERMINATIONS


def test_failure_classes_remain_distinct():
    evidence = terminal_reset()
    evidence["writer_sessions_remaining"] = 1
    assert classify_terminal(evidence) == CLEANUP_FAILED
    evidence = terminal_reset()
    evidence["relay_errors"][0]["after_close_started"] = False
    assert classify_terminal(evidence) == STREAM_FAILED
    evidence = terminal_reset()
    evidence.pop("terminate_traced")
    assert classify_terminal(evidence) == UNVERIFIED_TERMINATION
    assert classify_terminal(None) == UNVERIFIED_TERMINATION


def test_claimed_clean_eof_still_needs_cleanup_and_no_error():
    evidence = terminal_reset()
    evidence.update(relay_clean=True, relay_result_count=1)
    assert classify_terminal(evidence) == UNVERIFIED_TERMINATION
    evidence["relay_errors"] = []
    evidence["socket_removed"] = False
    assert classify_terminal(evidence) == CLEANUP_FAILED
