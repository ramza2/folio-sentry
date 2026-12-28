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

ANCHOR = Path("/etc/folio-sentry/f5n-db-r2-timing.sha256")
PURPOSE = "F5N_R2_INDEPENDENT_REAL_PATH_TIMING_V1"
REFRESH_ANCHOR = Path("/etc/folio-sentry/f5n-db-r2-refresh.sha256")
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


def load_timing(config, document):
    pin = site._root_pin(ANCHOR)
    if os.geteuid() == 0:
        from .md08_f5n_independent import _read_user
        _, raw = _read_user(config/"r2-timing.json", 65536)
        require(ops.digest(raw) == pin, "DB_R2_TIMING_PIN")
    else:
        raw = site.pinned(config/"r2-timing.json", pin)
    return pin, validate_timing(raw, document)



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
    pin = site._root_pin(REFRESH_ANCHOR)
    if os.geteuid() == 0:
        from .md08_f5n_independent import _read_user
        _, raw = _read_user(config/"r2-refresh.json",65536)
        require(ops.digest(raw) == pin,"DB_R2_REFRESH_PIN")
    else:
        raw = site.pinned(config/"r2-refresh.json",pin)
    validate_refresh(raw,document)
    return pin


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
    def __init__(self, sock, bound, remaining):
        self.sock, self.bound, self.remaining = sock, bound, remaining
        self.pid = peer(sock, 0)
        self.used = set()

    def ping(self):
        end = time.monotonic()+2
        def left():
            n = min(self.remaining(), end-time.monotonic())
            require(n > 0, "DB_R2_CHECKER_DEADLINE")
            return n
        deadline._send(self.sock, {"op":"ready","binding":self.bound}, left)
        require(deadline._recv(self.sock,left) ==
                {"ready":self.bound,"pid":self.pid}, "DB_R2_CHECKER_NOT_READY")

    def phase(self, phase, request):
        require(phase in PHASES and phase not in self.used and
                not (phase == "forward" and "inverse" in self.used), "DB_R2_CHECKER_REPLAY")
        self.used.add(phase)  # failure cannot re-use a challenge
        def left():
            value = min(self.remaining(),request["phase_monotonic_end"]-time.monotonic(),
                        request["expires"]-time.time())
            require(value > 0, "DB_R2_CHECKER_DEADLINE")
            return value
        deadline._send(self.sock, {"op":"phase","phase":phase,"request":ops.digest(encode(request))},left)
        response = deadline._recv(self.sock,left)
        require(type(response) is dict and set(response) == {"receipt"}
                and ops.hex64(response["receipt"]), "DB_R2_CHECKER_OUTCOME")
        return response["receipt"]

    def close(self):
        # No additional mutation/phase. Normal exit closes only this channel.
        self.sock.close()


def connect_checker(machine):
    require(deadline.LIVE_ENABLED, "DB_R2_LIVE_OFF")
    timing_pin, _ = load_timing(machine.config,machine.prearm_document)
    refresh_pin = load_refresh(machine.config,machine.prearm_document)
    path = channel_path(machine.review_sha)
    # A user-owned proxy is not a valid root checker. Parent path and socket
    # identity are fixed; SO_PEERCRED checks the actual peer.
    require(path.resolve(strict=True) == path, "DB_R2_CHECKER_PATH")
    for parent in path.parents:
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and not info.st_mode&0o022, "DB_R2_CHECKER_PARENT")
    info = path.lstat()
    require(stat.S_ISSOCK(info.st_mode) and info.st_uid == 0 and
            stat.S_IMODE(info.st_mode) == 0o660 and info.st_gid == 1000,
            "DB_R2_CHECKER_SOCKET")
    sock = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
    try:
        sock.settimeout(machine.io_timeout(2))
        sock.connect(str(path))
        require(prearm._sig(info) == prearm._sig(path.lstat()),"DB_R2_CHECKER_SOCKET_DRIFT")
        checker = Checker(sock,binding(machine.review_sha,machine.prearm_sha,
                            machine.prearm_document,timing_pin,refresh_pin),machine.require_budget)
        checker.ping()
        return checker
    except BaseException:
        sock.close()
        raise


def serve_connection(channel, review, document, review_sha, prearm_sha, timing_sha, refresh_sha,
                     publish, *, remaining):
    """Root-side protocol for one accepted uid1000 connection. The reviewed
    caller preloads connector/runtime before listening. No credentials on IPC."""
    pid = os.getpid()
    peer(channel,1000)
    bound = binding(review_sha,prearm_sha,document,timing_sha,refresh_sha)
    used = set()
    request = deadline._recv(channel,remaining)
    require(request == {"op":"ready","binding":bound}, "DB_R2_CHECKER_BINDING")
    deadline._send(channel,{"ready":bound,"pid":pid},remaining)
    # A second ping is allowed only before phase execution (reservation guard).
    request = deadline._recv(channel,remaining)
    require(request == {"op":"ready","binding":bound}, "DB_R2_CHECKER_BINDING")
    deadline._send(channel,{"ready":bound,"pid":pid},remaining)
    while "inverse" not in used:
        try:
            request = deadline._recv(channel,remaining)
        except Hold as exc:
            if str(exc) == "DB_R2_SESSION_EOF" and "forward" in used:
                return
            raise
        if request == {"op":"close"} and "forward" in used:
            return
        phase = request.get("phase")
        require(type(request) is dict and set(request) == {"op","phase","request"}
                and request["op"] == "phase" and phase in PHASES and phase not in used
                and not (phase == "forward" and "inverse" in used)
                and ops.hex64(request["request"]), "DB_R2_CHECKER_PHASE")
        used.add(phase)
        try:
            digest = publish(phase,request["request"])
            require(ops.hex64(digest),"DB_R2_CHECKER_OUTCOME")
        except Exception:
            # A failed forward receipt remains failed. A separately owned
            # conditional inverse may still be requested on this connection.
            deadline._send(channel,{"hold":phase},remaining)
        else:
            deadline._send(channel,{"receipt":digest},remaining)
