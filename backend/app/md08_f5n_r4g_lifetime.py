"""Run-wide ownership, including partially constructed providers.

The worker owns this scope *before* invoking build. Resources register cleanup
as soon as acquired. Source fences are not actor resources: they remain open
until the independent archive has been checked and the final acceptance gate
has returned. No authority, retry, approval or production path is introduced.
"""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from .md08_f5d_transition import Hold, require

ACTIVE = ContextVar("r4g_provider_lifetime", default=None)


class Lifetime:
    def __init__(self):
        self.resources = ExitStack()
        self.fences = ExitStack()
        self.checks = []
        self.actor_closed = False
        self.finished = False

    def resource(self, context):
        require(not self.actor_closed and not self.finished, "R4G_R9_RESOURCE_CLOSED")
        return self.resources.enter_context(context)

    def fence(self, context):
        require(not self.actor_closed and not self.finished, "R4G_R9_FENCE_CLOSED")
        material = self.fences.enter_context(context)
        self.checks.append(material["verify"])
        return material

    def verify(self):
        require(not self.finished, "R4G_R9_LIFETIME_CLOSED")
        for verify in self.checks:
            verify()

    def close_actors(self):
        require(not self.actor_closed, "R4G_R9_ACTOR_CLOSE_REPLAY")
        # An uncertain close is never retried.
        self.actor_closed = True
        self.resources.close()

    def close(self):
        require(not self.finished, "R4G_R9_LIFETIME_REPLAY")
        self.finished = True
        try:
            if not self.actor_closed:
                self.close_actors()
        finally:
            self.fences.close()


@contextmanager
def owned():
    require(ACTIVE.get() is None, "R4G_R9_LIFETIME_REPLAY")
    lifetime = Lifetime()
    token = ACTIVE.set(lifetime)
    primary = None
    try:
        yield lifetime
        lifetime.verify()
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            lifetime.close()
        except BaseException:
            if primary is not None:
                raise Hold("R4G_R9_PRIMARY_AND_OWNERSHIP_CLEANUP") from primary
            raise
        finally:
            ACTIVE.reset(token)


def current():
    scope = ACTIVE.get()
    require(type(scope) is Lifetime and not scope.finished, "R4G_R9_NO_OWNERSHIP")
    return scope
