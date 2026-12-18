"""Pure fixture-only recovery predicates shared by F4C2 and F5B.

No Docker, database, runtime permission or environment manipulation.
"""
from __future__ import annotations


def never_started(state):
    return (
        state["Status"] == "created"
        and state["Running"] is False
        and state["StartedAt"].startswith("0001-01-01T00:00:00")
    )


def ordered_intents(removed, scoped, files):
    return (not scoped or removed) and (not files or scoped)


def abandonment_record(run_id, pending_sha256, receipt_sha256):
    return {
        "decision": "ABANDON_UNSTARTED_NO_RECOLLECT",
        "run_id": run_id,
        "pending_sha256": pending_sha256,
        "receipt_sha256": receipt_sha256,
    }
