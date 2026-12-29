"""Explicit final handshake. EOF is never a successful terminal observation.

The user-side intent and independently published root receipt are separate
append-only records. The final window is part of the existing 55s budget.
No DB, approval, or configuration mutation is performed here.
"""
import math
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require

INTENT = "f5n-db-r4g.terminal-intent.json"
PURPOSE = "F5N_R4G_TERMINAL_V2"


def root_path(run):
    from .md08_f5n_ready import channel_path
    return channel_path(run).with_name("r4g-"+run+"-terminal.json")


def intent(run, phase, common, outcome, budget, catalog_sha):
    return {"purpose":PURPOSE,"run":run,"phase":phase,
            "common_sha":ops.digest(encode(common)),"catalog_sha":catalog_sha,
            "wall_end":budget.final_wall_end,"mono_end":budget.final_mono_end,
            "outcome":dict(outcome.__dict__),"production_admission":"HOLD"}


def validate_intent(value, run, phase, common, *, now, mono, expires, mono_end):
    require(type(value) is dict and set(value)=={"purpose","run","phase","common_sha",
                "wall_end","mono_end","outcome","catalog_sha","production_admission"}
            and value["purpose"]==PURPOSE and value["run"]==run and value["phase"]==phase
            and value["common_sha"]==ops.digest(encode(common)) and ops.hex64(value["catalog_sha"])
            and value["production_admission"]=="HOLD","R4G_TERMINAL_BINDING")
    require(all(type(x) in (int,float) and math.isfinite(x) for x in
                (value["wall_end"],value["mono_end"],expires,mono_end))
            and now<expires<=value["wall_end"]<=min(common["wall_end"],now+d.FINAL_SECONDS)
            and mono<mono_end<=value["mono_end"]<=min(common["monotonic_end"],mono+d.FINAL_SECONDS),
            "R4G_TERMINAL_WINDOW")
    out=value["outcome"]
    require(type(out) is dict and set(out)=={"status","stage","code","inverse"}
            and ((phase=="forward" and out=={"status":"PASS_DB_TRANSITION_ONLY",
                        "stage":"POSTCHECK","code":"NONE","inverse":"NOT_REQUIRED"})
                 or (phase=="inverse" and out["status"]=="HOLD" and out["stage"]=="FORWARD"
                     and out["inverse"]=="VERIFIED" and out["code"]!="NONE")),
            "R4G_TERMINAL_OUTCOME")


def verify_receipt(receipt, value, monitor_pid, *, now, mono):
    require(type(receipt) is dict and set(receipt)=={"purpose","run","phase","intent_sha",
                "monitor","observed","observed_mono","production_admission"}
            and receipt["purpose"]==PURPOSE and receipt["run"]==value["run"]
            and receipt["phase"]==value["phase"] and receipt["intent_sha"]==ops.digest(encode(value))
            and receipt["production_admission"]=="HOLD",
            "R4G_TERMINAL_RECEIPT")
    m=receipt["monitor"]
    require(type(m) is dict and set(m)=={"request","monitor","closed_backend","absent",
                "witness","finish_request"} and m["closed_backend"]==monitor_pid
            and m["absent"] is True and ops.hex64(m["request"]),"R4G_TERMINAL_MONITOR")
    request=m["finish_request"]
    require(type(request) is dict and set(request)=={"op","arg","run","cluster","generation",
            "nonce","expires","mono_end"} and request["op"]=="finish" and request["arg"]==monitor_pid
            and request["run"]==value["run"] and ops.hex64(request["nonce"])
            and ops.digest(encode(request))==m["request"]
            and request["expires"]<=value["wall_end"] and request["mono_end"]<=value["mono_end"],
            "R4G_TERMINAL_MONITOR_REQUEST")
    from .md08_f5n_r4g_connect import verify_witness
    witness=verify_witness(m["witness"],request,monitor_pid)
    from .md08_f5n_authority import validate_process_identity
    monitor=validate_process_identity(m["monitor"])
    observer=validate_process_identity(witness["witness_process"])
    require(monitor["pid"]!=observer["pid"] and monitor["boot"]==observer["boot"],
            "R4G_TERMINAL_PROCESS_ALIAS")
    require(witness["observed"]<=receipt["observed"] and witness["observed_mono"]<=receipt["observed_mono"],
            "R4G_TERMINAL_MONITOR_TIME")
    require(all(type(x) in (int,float) and math.isfinite(x) for x in
                (receipt["observed"],receipt["observed_mono"]))
            and receipt["observed"]<=now<value["wall_end"]
            and receipt["observed_mono"]<=mono<value["mono_end"],
            "R4G_TERMINAL_LATE")
    return ops.digest(encode(receipt))


def verify_witness_review(review, receipt, *, expected_pin):
    """Archive must retain the independently pinned original witness review.
    A hash-shaped value in the receipt is not the reviewed process identity.
    """
    from .md08_f5n_authority import validate_process_identity
    witness=receipt["monitor"]["witness"]
    request=receipt["monitor"]["finish_request"]
    require(type(review) is dict and set(review)=={"run","cluster","generation","process",
            "backend_pid","born","production_admission"}
            and ops.digest(encode(review))==expected_pin==witness["witness_pin"]
            and all(review[k]==request[k] for k in ("run","cluster","generation"))
            and review["backend_pid"]==witness["witness_pid"]
            and review["born"]==witness["witness_born"]
            and validate_process_identity(review["process"])==witness["witness_process"]
            and review["production_admission"]=="HOLD","R4G_TERMINAL_WITNESS_REVIEW")
    return expected_pin
