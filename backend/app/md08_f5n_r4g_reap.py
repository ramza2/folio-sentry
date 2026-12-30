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


def validate_scope(children, wall_end, mono_end, *, empty=False):
    require(type(children) is dict and (empty or bool(children)) and
            all(type(role) is str and role and type(child) is Child for role,child in children.items()) and
            len({c.pid for c in children.values()})==len(children) and
            all(type(x) in (int,float) and math.isfinite(x) for x in (wall_end,mono_end)),
            "R4G_R10_RECOVERY_SCOPE")


def recover(children, wall_end, mono_end):
    """Signal all surviving owned children first, then reap without giving
    every child a new timeout. Return unresolved roles, not a PASS receipt.
    """
    validate_scope(children, wall_end, mono_end)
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
    # Invalid mappings must never enter the protected operation.
    validate_scope(children,wall_end,mono_end)
    children=dict(children)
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


class ParentExecution:
    """Private lab launch parent. Own each successful fork immediately.

    All roles share a single absolute deadline; no PID adoption and no
    per-role timeout reset. Registration, handoff, terminal proof and reap
    errors remain HOLD. A mutable mapping is never handed to callers.
    """
    def __init__(self, wall_end, mono_end):
        import os
        validate_scope({},wall_end,mono_end,empty=True)
        self.wall_end,self.mono_end=wall_end,mono_end
        self.hard_wall,self.hard_mono=wall_end,mono_end
        self.owner=os.getpid()
        self._children={}
        self._channels={}
        self._finished=False
        self._entered=False

    def tighten(self, wall, mono):
        import math
        require(all(type(x) in (int,float) and math.isfinite(x) for x in (wall,mono))
                and 0<wall<=self.hard_wall and 0<mono<=self.hard_mono,"R4G_R12_PARENT_CLOCK")
        self.wall_end,self.mono_end=wall,mono

    def guard(self):
        import os
        require(self._entered and not self._finished and os.getpid()==self.owner,
                "R4G_R11_PARENT_OWNER")
        left=min(self.wall_end-time.time(),self.mono_end-time.monotonic())
        require(left>d.REAP_SECONDS,"R4G_R11_PARENT_DEADLINE")
        return left-d.REAP_SECONDS

    @property
    def children(self):
        return dict(self._children)

    def launch(self,role,work):
        from .md08_f5n_r4g_sql import launch
        from .md08_f5n_independent import _DEADLINE_UPDATE, _PHASE_UPDATE
        self.guard()
        require(type(role) is str and bool(role) and role not in self._children,
                "R4G_R11_PARENT_ROLE_REPLAY")
        nested=role=="runner" and (_PHASE_UPDATE.get() is not None or _DEADLINE_UPDATE.get() is not None)
        channel,child=launch(work, nested_ipc=nested)
        # First operation after fork return: transfer ownership. Even a
        # validation/phase/IPC failure hereafter unwinds all acquired roles.
        self._children[role]=child
        self._channels[role]=channel
        validate_scope(self._children,self.wall_end,self.mono_end)
        self.guard()
        return channel,child

    def __enter__(self):
        require(not self._entered and not self._finished,"R4G_R11_PARENT_REPLAY")
        self._entered=True
        self.guard()
        return self

    def __exit__(self,typ,primary,tb):
        import os
        require(self._entered and not self._finished and os.getpid()==self.owner,
                "R4G_R11_PARENT_OWNER")
        self._finished=True
        failure=primary
        errors=[]
        # A failed launch may have no children. Successful completion must
        # have observed ordinary exit of every child, not inferred from EOF.
        if failure is None:
            try:
                require(bool(self._children) and all(c.poll()==0 for c in self._children.values()),
                        "R4G_R10_ACTOR_CLOSURE")
                require(min(self.wall_end-time.time(),self.mono_end-time.monotonic())>0,
                        "R4G_R11_PARENT_DEADLINE")
            except BaseException as exc:
                failure=exc
        for channel in self._channels.values():
            try:channel.close()
            except Exception:errors.append("ACTOR_CHANNEL_CLOSE_UNKNOWN")
        for child in self._children.values():
            ipc=getattr(child,"ipc",None)
            if ipc is None:continue
            try:
                ipc.close()
            except Exception:
                errors.append("ACTOR_CHANNEL_CLOSE_UNKNOWN")
            child.ipc=None
        if failure is not None and self._children:
            try:
                failed=recover(self._children,min(self.wall_end,time.time()+d.REAP_SECONDS),
                               min(self.mono_end,time.monotonic()+d.REAP_SECONDS))
                if failed:errors.append("ACTOR_REAP_UNKNOWN")
            except Exception:
                errors.append("ACTOR_REAP_UNKNOWN")
        if errors:
            raise CleanupHold(failure,sorted(set(errors))) from None
        if primary is None and failure is not None:raise failure
        return False
