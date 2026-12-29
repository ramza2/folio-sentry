"""R2 independent timing/refresh readiness and live checker rendezvous.

No issuance API: consumes separate root-pinned evidence. The independent
checker server is never installed, started or admitted by a transition caller.
"""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import socket
import stat
import struct
import time

from . import md08_f5n_deadline as deadline, md08_f5n_prearm as prearm
from . import md08_f5d_ops as ops, md08_f5d_site as site
from .md08_f5d_evidence import encode
from .md08_f5d_transition import Hold, require

ANCHOR = Path("/etc/folio-sentry/f5n-db-r7-timing.sha256")
PURPOSE = "F5N_R2_INDEPENDENT_REAL_PATH_TIMING_V1"
REFRESH_ANCHOR = Path("/etc/folio-sentry/f5n-db-r7-refresh.sha256")
REFRESH_PURPOSE = "F5N_R2_INDEPENDENT_LINKED_REFRESH_V1"
BINDINGS = ("runtime_tree","checker_tree","acl_program","candidate_history")
PHASES = ("forward","inverse")


def validate_timing(raw, document):
    """Evidence must be independently pinned; no estimates or synthetic
    envelopes qualify. Maxima include all checks, COMMIT/readback and cleanup."""
    timing = json.loads(raw)
    require(type(timing) is dict and encode(timing) == raw
        and set(timing) == {"purpose","scope","source_receipt","sample_count",
                           "forward","inverse","final","refresh_to_reserve",*BINDINGS},
        "DB_R2_TIMING_SCHEMA")
    require(timing["purpose"] == PURPOSE and timing["scope"] == "REAL_REVIEWED_COMPLETE_PATH"
            and ops.hex64(timing["source_receipt"])
            and all(timing[k] == document[k] for k in BINDINGS)
            and type(timing["sample_count"]) is int and timing["sample_count"] > 0,
            "DB_R2_TIMING_BINDING")
    for name, cap in (("forward", deadline.FORWARD_SECONDS),("inverse",deadline.INVERSE_SECONDS),
                      ("final",deadline.FINAL_SECONDS),("refresh_to_reserve",deadline.ARM_AGE_SECONDS)):
        n = timing[name]
        require(type(n) in (int,float) and math.isfinite(n) and 0 < n <= cap,
                "DB_R2_TIMING_LIMIT")
    return timing


def _read_pinned(config,name,pin):
    if os.geteuid() == 0:
        from .md08_f5n_independent import _read_user
        _,raw=_read_user(config/name,65536)
        require(ops.digest(raw)==pin,"DB_R3_SOURCE_PIN")
        return raw
    return site.pinned(config/name,pin)


def load_timing(config, document):
    pin = site._root_pin(ANCHOR)
    if os.geteuid() == 0:
        from .md08_f5n_independent import _read_user
        _, raw = _read_user(config/"r7-timing.json", 65536)
        require(ops.digest(raw) == pin, "DB_R2_TIMING_PIN")
    else:
        raw = site.pinned(config/"r7-timing.json", pin)
    timing=validate_timing(raw,document)
    from .md08_f5n_measured import timing_source
    timing_source(_read_pinned(config,"r7-timing-source.json",timing["source_receipt"]),timing)
    return pin,timing



def refresh_material(before, after, document, source_receipt):
    """Called on independently captured before/after linked snapshots only.
    Returns review material in memory, does not refresh, approve or publish.
    """
    from .md08_c4b_oneshot import snapshot_digest
    result = {"purpose":REFRESH_PURPOSE,"source_receipt":source_receipt,
              "prior_projection":snapshot_digest(before),
              "prior_generation":before.generation.generation_id,
              "prior_observation":before.observation_written_at.isoformat(),
              "projection":snapshot_digest(after),"generation":after.generation.generation_id,
              "observation":after.observation_written_at.isoformat(),
              "refresh":document["md06_refresh_receipt"]}
    validate_refresh(encode(result),document)
    return result


def validate_refresh(raw, document):
    from datetime import datetime, timezone
    proof = json.loads(raw)
    require(type(proof) is dict and encode(proof) == raw and set(proof) ==
        {"purpose","source_receipt","prior_projection","prior_generation","prior_observation",
         "projection","generation","observation","refresh"}, "DB_R2_REFRESH_SCHEMA")
    require(proof["purpose"] == REFRESH_PURPOSE and ops.hex64(proof["source_receipt"])
            and proof["prior_projection"] == document["md06_previous_projection"]
            and proof["projection"] == document["projection"]
            and proof["generation"] == document["md06_generation"]
            and proof["observation"] == document["md06_observation"]
            and proof["refresh"] == document["md06_refresh_receipt"]
            and type(proof["prior_generation"]) is str and 0 < len(proof["prior_generation"]) <= 128
            and proof["prior_generation"] != proof["generation"], "DB_R2_REFRESH_BINDING")
    try:
        prior = datetime.fromisoformat(proof["prior_observation"])
        require(prior.tzinfo is not None and prior.utcoffset() == timezone.utc.utcoffset(prior)
                and prior.timestamp() < prearm.observation_epoch(document),"DB_R2_REFRESH_TIME")
    except (TypeError,ValueError,OverflowError):
        require(False,"DB_R2_REFRESH_TIME")
    return proof


def load_refresh(config, document):
    return load_refresh_evidence(config,document)[0]


def load_refresh_evidence(config, document):
    pin = site._root_pin(REFRESH_ANCHOR)
    if os.geteuid() == 0:
        from .md08_f5n_independent import _read_user
        _, raw = _read_user(config/"r7-refresh.json",65536)
        require(ops.digest(raw) == pin,"DB_R2_REFRESH_PIN")
    else:
        raw = site.pinned(config/"r7-refresh.json",pin)
    proof=validate_refresh(raw,document)
    from .md08_f5n_measured import refresh_source_digests
    source_digests=refresh_source_digests(_read_pinned(config,"r7-refresh-source.json",proof["source_receipt"]),proof)
    return pin,source_digests


@contextmanager
def live_refresh_guard(config,document,snapshot,projection_dir,kis_shared_dir,expected_pin,
                       *,guard=lambda:None,extra_paths=(),extra_directories=()):
    """One monitored scope from full live source verification to final use.

    The independent R7 source pin includes the manifest and all five other
    original files. Register before rereading *any* live source. Callers may
    extend this same fence over config, root witnesses and locks, not adopt a
    later generation. All reads are bounded; no refresh or retry is performed.
    """
    from . import md08_f5n_fence as fence, md08_f5n_md06 as md06
    projection_dir,kis_shared_dir=Path(projection_dir),Path(kis_shared_dir)
    require(projection_dir!=kis_shared_dir and projection_dir!=config,
            "DB_R7_SOURCE_SCOPE")
    paths=(*md06.shared_paths(kis_shared_dir),REFRESH_ANCHOR,*extra_paths)
    directories=(projection_dir,config,*extra_directories)
    with fence.watch(paths,directories,guard=guard) as check:
        guard()
        pin,digests=load_refresh_evidence(config,document)
        require(pin==expected_pin,"DB_R5_REFRESH_PIN_DRIFT")
        root_identity=fence.identity(REFRESH_ANCHOR.lstat())
        now=time.time()
        prearm.verify_snapshot(document,snapshot,now=now)
        md06.verify_freshness(snapshot,now)
        first=md06.capture(projection_dir,kis_shared_dir,snapshot,digests,guard)
        require(site._root_pin(REFRESH_ANCHOR)==pin,"DB_R5_LIVE_LINK_RACE")
        # The second read must be exactly the same six originals, not merely
        # the same parsed generation or the same reserialized data.
        require(md06.capture(projection_dir,kis_shared_dir,snapshot,digests,guard,
                             expected=first)==first
                and site._root_pin(REFRESH_ANCHOR)==pin,"DB_R5_LIVE_LINK_RACE")
        used=False
        def final_check(*,before_drain=None):
            nonlocal used
            require(not used,"DB_R7_SOURCE_CHECK_REUSE")
            used=True
            guard()
            require(fence.identity(REFRESH_ANCHOR.lstat())==root_identity,
                    "DB_R6_REFRESH_PIN_IDENTITY")
            now=time.time()
            prearm.verify_snapshot(document,snapshot,now=now)
            md06.verify_freshness(snapshot,now)
            md06.verify_identities(projection_dir,kis_shared_dir,first,guard)
            # The R6 kernel FLOCK check must remain after the new MD06
            # filesystem IO: lock release itself emits no inotify event.
            if before_drain is not None:
                before_drain()
            check()
            return True
        yield final_check


def verify_live_refresh(config,document,snapshot,kis_shared_dir,expected_pin,
                        *,projection_dir,guard=lambda:None):
    """Read-only single-use acceptance of all current MD06 originals."""
    with live_refresh_guard(config,document,snapshot,projection_dir,kis_shared_dir,
                            expected_pin,guard=guard) as check:
        return check()


def binding(review_sha, prearm_sha, document, timing_sha, refresh_sha):
    require(all(ops.hex64(x) for x in (review_sha,prearm_sha,timing_sha,refresh_sha)),
            "DB_R2_READY_PIN")
    return {"review":review_sha,"prearm":prearm_sha,"timing":timing_sha,
            "refresh_evidence":refresh_sha,
            "projection":document["projection"],"generation":document["md06_generation"],
            "observation":document["md06_observation"],"refresh":document["md06_refresh_receipt"]}


def final_window(document, snapshot, *, now, mono, wall_end, mono_end):
    prearm.verify_snapshot(document, snapshot, now=now)
    # Final reviewed snapshot must be the very same refresh, not a newer one
    # adopted after reservation. No in-run refresh or freshness extension.
    return deadline.Deadline.reserve(wall_end, mono_end, prearm.observation_epoch(document),
                                    wall=now, monotonic=mono)


def channel_path(review_sha):
    from . import md08_f5n_transition as transition
    return transition._proof_path(review_sha,"forward").with_name("r2-checker-"+review_sha[:24]+".sock")


def peer(sock, uid):
    pid, actual, _gid = struct.unpack("3i",sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
    require(pid > 0 and actual == uid, "DB_R2_CHECKER_PEER")
    return pid


class Checker:
    """Two preconnected, independently framed streams; never reconnect or retry.
    A timed-out/partial forward response is discarded with its own channel.
    """
    def __init__(self, channels, bound, remaining):
        require(set(channels) == set(PHASES), "DB_R3_CHECKER_CHANNELS")
        self.channels, self.bound, self.remaining = channels, bound, remaining
        pids = {peer(sock, 0) for sock in channels.values()}
        require(len(pids) == 1, "DB_R3_CHECKER_PEER")
        self.pid = pids.pop()
        self.used = set()
        self.authorized = set()
        self.failed = set()
        self.catalog_used = set()
        self.terminal_used = False
        self.catalog_verified = {}

    def _close_phase(self, phase):
        self.failed.add(phase)
        self.channels[phase].close()

    def ping(self):
        end = time.monotonic()+2
        def left():
            n = min(self.remaining(), end-time.monotonic())
            require(n > 0, "DB_R2_CHECKER_DEADLINE")
            return n
        for phase, sock in self.channels.items():
            deadline._send(sock, {"op":"ready","binding":self.bound,"phase":phase}, left)
            require(deadline._recv(sock,left) ==
                    {"ready":self.bound,"pid":self.pid,"phase":phase}, "DB_R2_CHECKER_NOT_READY")

    def _request(self, operation, phase, digest, remaining):
        sock = self.channels[phase]
        require(phase not in self.failed, "DB_R3_CHECKER_CLOSED")
        expected = {"op":operation,"phase":phase,"request":digest}
        try:
            wall,mono=time.time(),time.monotonic()
            cap=min(5.,remaining())
            expires,mono_end=wall+cap,mono+cap
            def left():
                n=min(remaining(),expires-time.time(),mono_end-time.monotonic())
                require(n>0,"DB_R3_CHECKER_IO")
                return n
            deadline._send(sock,{**expected,"expires":expires,"mono_end":mono_end},left)
            reply = deadline._recv(sock,left)
            require(type(reply) is dict and set(reply) == {"op","phase","request","receipt"}
                    and all(reply[k] == expected[k] for k in expected)
                    and ops.hex64(reply["receipt"]), "DB_R3_CHECKER_OUTCOME")
            return reply["receipt"]
        except BaseException:
            self._close_phase(phase)
            raise

    def authorize(self, phase, machine):
        from . import md08_f5n_authority as authority
        require(phase in PHASES and phase not in self.authorized and
                not (phase == "forward" and "inverse" in self.authorized),"DB_R3_AUTH_REPLAY")
        self.authorized.add(phase)
        expected, _ = authority.state(machine,os.getpid(),self.pid,phase)
        digest = ops.digest(encode(expected))
        require(self._request("authorize",phase,digest,self.remaining) == digest,
                "DB_R3_WITNESS_DIGEST")

    def phase(self, phase, request):
        require(phase in PHASES and phase in self.authorized and phase not in self.used and
                not (phase == "forward" and "inverse" in self.authorized), "DB_R2_CHECKER_REPLAY")
        self.used.add(phase)
        def left():
            value = min(self.remaining(),request["phase_monotonic_end"]-time.monotonic(),
                        request["expires"]-time.time())
            require(value > 0, "DB_R2_CHECKER_DEADLINE")
            return value
        return self._request("phase",phase,ops.digest(encode(request)),left)

    def catalog(self, phase, request):
        require(phase in PHASES and phase in self.used and phase not in self.catalog_used
                and not (phase == "forward" and "inverse" in self.authorized),
                "R4G_CATALOG_REPLAY")
        self.catalog_used.add(phase)
        def left():
            value = min(self.remaining(), request["expires"]-time.time(),
                        request["mono_end"]-time.monotonic())
            require(value > 0, "R4G_CATALOG_DEADLINE")
            return value
        result = self._request("catalog", phase, ops.digest(encode(request)), left)
        self.catalog_verified=getattr(self,"catalog_verified",{})
        self.catalog_verified[phase]=result
        return result

    def finalize(self, machine, outcome):
        from . import md08_f5n_r4g_terminal as terminal
        from . import md08_f5n_transition as n
        require(not self.terminal_used,"R4G_TERMINAL_REPLAY")
        self.terminal_used = True
        phase = "inverse" if outcome.inverse == "VERIFIED" else "forward"
        require(phase in self.catalog_verified and
                not (phase=="forward" and "inverse" in self.authorized),
                "R4G_TERMINAL_UNVERIFIED")
        def left():
            machine.budget.final_guard()
            return min(machine.budget.final_wall_end-time.time(),
                       machine.budget.final_mono_end-time.monotonic())
        left()
        common=json.loads(ops.read(machine.root/prearm.BUDGET_RECORD))
        value=terminal.intent(machine.review_sha,phase,common,outcome,machine.budget,self.catalog_verified[phase])
        ops.once(machine.root/terminal.INTENT,encode(value))
        digest=self._request("finalize",phase,ops.digest(encode(value)),left)
        # Receipt must already be durable and independently owned.
        receipt,identity=n._root_record_snapshot(terminal.root_path(machine.review_sha))
        require(ops.digest(encode(receipt))==digest and
                ops.read(machine.root/terminal.INTENT)==encode(value) and
                n._root_record_snapshot(terminal.root_path(machine.review_sha))==(receipt,identity),
                "R4G_TERMINAL_RECEIPT_DRIFT")
        terminal.verify_receipt(receipt,value,receipt["monitor"]["closed_backend"],
                                now=time.time(),mono=time.monotonic())
        left()
        return digest

    def close(self):
        for sock in self.channels.values():
            sock.close()


def connect_checker(machine):
    require(deadline.LIVE_ENABLED, "DB_R2_LIVE_OFF")
    timing_pin, _ = load_timing(machine.config,machine.prearm_document)
    refresh_pin = load_refresh(machine.config,machine.prearm_document)
    path = channel_path(machine.review_sha)
    require(path.resolve(strict=True) == path, "DB_R2_CHECKER_PATH")
    for parent in path.parents:
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and not info.st_mode&0o022, "DB_R2_CHECKER_PARENT")
    info = path.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == 0 and
            stat.S_IMODE(info.st_mode) == 0o660 and info.st_gid == 1000,
            "DB_R2_CHECKER_SOCKET")
    channels = {}
    try:
        for phase in PHASES:
            sock = channels[phase] = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            sock.settimeout(machine.io_timeout(2))
            sock.connect(str(path))
            require(prearm._sig(info) == prearm._sig(path.lstat()),"DB_R2_CHECKER_SOCKET_DRIFT")
        checker = Checker(channels,binding(machine.review_sha,machine.prearm_sha,
                            machine.prearm_document,timing_pin,refresh_pin),machine.require_budget)
        checker.ping()
        return checker
    except BaseException:
        for sock in channels.values(): sock.close()
        raise


def serve_channels(channels, bound, authorize, publish, *, remaining, run, catalog=None, run_scoped=None, finalize=None):
    """Root coordinator. Accept exactly two streams from one kernel peer.
    A broken frame/late response closes only its own phase. An unreaped
    checker child is a global unsafe boundary and blocks further work.
    """
    import select
    require(set(channels) == set(PHASES),"DB_R3_CHECKER_CHANNELS")
    parent_pids = {peer(sock,1000) for sock in channels.values()}
    require(len(parent_pids) == 1,"DB_R3_CHECKER_PEER")
    parent_pid = parent_pids.pop()
    ready_count = dict.fromkeys(PHASES,0)
    authorized, used, catalog_used = set(), set(), set()
    catalog_verified = {}
    active = dict(channels)
    def bounded(seconds):
        end = time.monotonic()+seconds
        def left():
            value = min(remaining(),end-time.monotonic())
            require(value > 0,"DB_R3_CHECKER_IO")
            return value
        return left
    while active:
        readable, _, _ = select.select(list(active.values()),[],[],remaining())
        require(bool(readable),"DB_R2_CHECKER_DEADLINE")
        # Each channel is owned by a phase; inverse cannot consume forward bytes.
        for phase in PHASES:
            sock = active.get(phase)
            if sock is None or sock not in readable:
                continue
            scoped_verified = False
            try:
                if run_scoped is not None:
                    # Distinguish clean frame-boundary EOF from a truncated
                    # length/body. Only completed or unused inverse streams
                    # may close normally; ambiguous work never enables inverse.
                    import socket
                    sock.settimeout(bounded(1.)())
                    if not sock.recv(1,socket.MSG_PEEK):
                        if finalize is not None:
                            # Forward may be abandoned after a local failure;
                            # only an explicit inverse terminal ACK can finish.
                            require(phase=="forward" and ready_count[phase]==2
                                    and phase in authorized,"R4G_TERMINAL_EOF")
                            active.pop(phase).close()
                            continue
                        require(ready_count[phase]==2 and
                            (phase in catalog_used or (phase=="inverse" and
                             phase not in authorized and "forward" in catalog_used)),
                            "R4G_CHECKER_INCOMPLETE_CLOSE")
                        active.pop(phase).close()
                        continue
                request = deadline._recv(sock,bounded(1.))
                if request == {"op":"ready","binding":bound,"phase":phase}:
                    require(ready_count[phase] < 2 and not authorized,"DB_R2_CHECKER_BINDING")
                    ready_count[phase] += 1
                    deadline._send(sock,{"ready":bound,"pid":os.getpid(),"phase":phase},bounded(.2))
                    continue
                require(type(request) is dict and set(request) == {"op","phase","request","expires","mono_end"}
                        and request["phase"] == phase and ops.hex64(request["request"])
                        and all(v == 2 for v in ready_count.values())
                        and not (phase == "forward" and "inverse" in authorized),
                        "DB_R2_CHECKER_PHASE")
                op = request["op"]
                wall,mono=time.time(),time.monotonic()
                require(all(type(request[k]) in (float,int) and math.isfinite(request[k])
                            for k in ("expires","mono_end"))
                        and wall<request["expires"]<=wall+5
                        and mono<request["mono_end"]<=mono+5,"DB_R3_CHECKER_REQUEST_TIME")
                expires=min(request["expires"],wall+remaining())
                mono_end=min(request["mono_end"],mono+remaining())
                def execute(work):
                    return (run_scoped(phase,op,work,expires,mono_end) if run_scoped else
                            run(work,expires,mono_end))
                if op == "authorize":
                    require(phase not in authorized,"DB_R3_AUTH_REPLAY")
                    authorized.add(phase)
                    digest = execute(lambda:authorize(phase,request["request"],parent_pid))
                elif op == "catalog":
                    require(catalog is not None and phase in used and phase not in catalog_used,
                            "R4G_CATALOG_REPLAY")
                    catalog_used.add(phase)
                    digest = execute(lambda:catalog(phase,request["request"],parent_pid))
                    catalog_verified[phase]=digest
                elif op == "finalize":
                    require(finalize is not None and phase in catalog_verified,
                            "R4G_TERMINAL_UNVERIFIED")
                    digest=finalize(phase,request["request"],parent_pid,expires,mono_end,catalog_verified[phase])
                else:
                    require(op == "phase" and phase in authorized and phase not in used,
                            "DB_R2_CHECKER_PHASE")
                    used.add(phase)
                    digest = execute(lambda:publish(phase,request["request"],parent_pid))
                scoped_verified = True
                require(ops.hex64(digest),"DB_R2_CHECKER_OUTCOME")
                ack = bounded(.2)
                def ack_remaining():
                    left=min(ack(),expires-time.time(),mono_end-time.monotonic())
                    require(left>0,"R4G_CHECKER_ACK_DEADLINE")
                    return left
                deadline._send(sock,{"op":op,"phase":phase,"request":request["request"],"receipt":digest},ack_remaining)
                if op == "finalize":
                    return digest
            except Exception as exc:
                # Never send an ambiguous late frame on the inverse stream.
                active.pop(phase).close()
                if run_scoped is not None:
                    from .md08_f5n_r4g_sessions import VerifiedWorkFailure
                    # Only a positively verified, reaped failed phase can leave
                    # the inverse route available. Lost/late ACK, invalid frames,
                    # ledger faults and unknown monitor state invalidate both.
                    if scoped_verified or not isinstance(exc,VerifiedWorkFailure):
                        for other in active.values():other.close()
                        active.clear()
                        raise
                elif isinstance(exc,Hold) and str(exc) in ("DB_R2_CHECKER_UNREAPED",
                        "R4G_CHECKER_SESSIONS_UNRESOLVED"):
                    raise

    require(finalize is None,"R4G_TERMINAL_MISSING")
