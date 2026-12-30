"""Common absolute cleanup window for actual waitpid-owned lab actors.

A failed role is never reported as normally closed. No PID-name lookup,
reconnect, signal to arbitrary process group, retry, or production operation.
"""
from contextlib import contextmanager
import math
import time

from . import md08_f5n_deadline as d
from .md08_f5d_transition import require
from .md08_f5n_r4g_checker import CleanupHold
from .md08_f5n_r4g_sql import Child


def recover(children, wall_end, mono_end):
    """Signal all surviving owned children first, then reap without giving
    every child a new timeout. Return unresolved roles, not a PASS receipt.
    """
    require(type(children) is dict and bool(children) and
            all(type(role) is str and type(child) is Child for role,child in children.items()) and
            len({c.pid for c in children.values()})==len(children) and
            all(type(x) in (int,float) and math.isfinite(x) for x in (wall_end,mono_end)),
            "R4G_R10_RECOVERY_SCOPE")
    failed=set()
    # Child.kill calls waitpid via poll BEFORE sending a signal. An externally
    # owned or already reaped PID is not signalled even if it has been reused.
    for role,child in children.items():
        try:child.kill()
        except Exception:failed.add(role)
    while True:
        pending=set()
        for role,child in children.items():
            if role in failed:continue
            try:
                if child.poll() is None:pending.add(role)
            except Exception:
                failed.add(role)
        if not pending:return sorted(failed)
        left=min(wall_end-time.time(),mono_end-time.monotonic())
        if left<=0:return sorted(failed|pending)
        time.sleep(min(.005,left))


@contextmanager
def owned_children(children, wall_end, mono_end):
    """Success requires every actual child to have exited normally. Failure
    always targets only this exact owned set, including partially closed roles.
    """
    primary=None
    try:
        yield
        require(all(type(child) is Child and child.status==0
                    for child in children.values()),"R4G_R10_ACTOR_CLOSURE")
    except BaseException as exc:
        primary=exc
        # Cleanup has a bounded reserve inside the caller's outer cap. It
        # may not borrow time after that cap, even after a primary exception.
        failed=recover(children,min(wall_end,time.time()+d.REAP_SECONDS),
                         min(mono_end,time.monotonic()+d.REAP_SECONDS))
        if failed:
            raise CleanupHold(primary,["ACTOR_REAP_UNKNOWN"]) from None
        raise
