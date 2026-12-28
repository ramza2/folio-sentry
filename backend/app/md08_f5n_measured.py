"""R7 consumes independently reviewed original time and linked snapshot bytes.

No sample collector, clock substitution, approval writer, or publisher.
Root pins in the existing readiness documents transitively bind these bytes.
"""
import hashlib
import json
import math
from datetime import datetime

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from .md08_f5d_evidence import encode
from .md08_f5d_transition import Hold, require

TIMING_PURPOSE = "F5N_R7_REAL_PATH_TIMELINES_V1"
REFRESH_PURPOSE = "F5N_R7_LINKED_SNAPSHOT_SOURCE_V1"
SCENARIOS = {"forward_verified","forward_timeout_inverse_verified","commit_uncertain_inverse_verified"}
BINDINGS = ("runtime_tree","checker_tree","acl_program","candidate_history")
CLOCK_PAIR_TOLERANCE_SECONDS = .05  # capture skew only; never added to phase limits
EVENTS = ("refresh","reserved","forward_work_end","forward_closed",
          "inverse_started","inverse_work_end","inverse_closed","final")


def timing_source(raw, summary):
    source = json.loads(raw)
    require(type(source) is dict and encode(source) == raw
            and ops.digest(raw) == summary["source_receipt"]
            and set(source) == {"purpose","scope","samples",*BINDINGS}
            and source["purpose"] == TIMING_PURPOSE
            and source["scope"] == "REAL_REVIEWED_COMPLETE_PATH"
            and all(source[k] == summary[k] for k in BINDINGS),"DB_R3_TIMING_SOURCE")
    samples = source["samples"]
    require(type(samples) is list and 3 <= len(samples) <= 100 and
            len(samples) == summary["sample_count"],"DB_R3_TIMING_SAMPLES")
    seen, scenarios = set(), set()
    cutoff_sample = False
    maxima = dict.fromkeys(("forward","inverse","final","refresh_to_reserve"),0.)
    for sample in samples:
        require(type(sample) is dict and set(sample) == {"run","scenario","wall","mono"}
                and ops.hex64(sample["run"]) and sample["run"] not in seen
                and sample["scenario"] in SCENARIOS,"DB_R3_TIMING_SAMPLE")
        seen.add(sample["run"])
        scenarios.add(sample["scenario"])
        inverse = sample["scenario"] != "forward_verified"
        cutoff_clocks = set()
        for clock in ("wall","mono"):
            events = sample[clock]
            names = set(EVENTS if inverse else tuple(k for k in EVENTS if not k.startswith("inverse")))
            require(type(events) is dict and set(events) == names and
                    all(type(v) in (int,float) and math.isfinite(v) and v >= 0 for v in events.values()),
                    "DB_R3_TIMING_EVENTS")
            ordered = [events[k] for k in EVENTS if k in events]
            require(all(a <= b for a,b in zip(ordered,ordered[1:])),"DB_R3_TIMING_ORDER")
            refresh,reserved,work,closed = (events[k] for k in EVENTS[:4])
            require(0 < reserved-refresh <= d.ARM_AGE_SECONDS
                    and 0 < work-reserved <= d.FORWARD_SECONDS-d.HANDOFF_SECONDS
                    and 0 < closed-reserved <= d.FORWARD_SECONDS,
                    "DB_R3_TIMING_FORWARD")
            if inverse:
                started,iw,ic = (events[k] for k in ("inverse_started","inverse_work_end","inverse_closed"))
                require(closed <= started <= reserved+d.FORWARD_SECONDS
                        and 0 < iw-started <= d.INVERSE_SECONDS-d.HANDOFF_SECONDS
                        and 0 < ic-started <= d.INVERSE_SECONDS,"DB_R3_TIMING_INVERSE")
                maxima["inverse"] = max(maxima["inverse"],ic-started)
                maxima["forward"] = max(maxima["forward"],started-reserved)
                if sample["scenario"] == "forward_timeout_inverse_verified" and work-reserved >= d.FORWARD_SECONDS-d.HANDOFF_SECONDS-.5:
                    cutoff_clocks.add(clock)
            else:
                ic=closed
            require(0 < events["final"]-ic <= d.FINAL_SECONDS
                    and events["final"]-reserved <= 55 and events["final"]-refresh <= 60,
                    "DB_R3_TIMING_FINAL")
            maxima["refresh_to_reserve"]=max(maxima["refresh_to_reserve"],reserved-refresh)
            maxima["forward"]=max(maxima["forward"],closed-reserved)
            maxima["final"]=max(maxima["final"],events["final"]-ic)
        # Pair intervals AND offsets since refresh, within the SAME run.
        # Do not pool near-cutoff evidence across two different samples.
        wall,mono=sample["wall"],sample["mono"]
        ordered=[k for k in EVENTS if k in wall]
        require(all(abs((wall[b]-wall[a])-(mono[b]-mono[a]))<=CLOCK_PAIR_TOLERANCE_SECONDS
                    for a,b in [(ordered[0],k) for k in ordered[1:]]+
                               list(zip(ordered,ordered[1:]))),"DB_R4_TIMING_CLOCK_DRIFT")
        if cutoff_clocks=={"wall","mono"}:cutoff_sample=True
    require(scenarios == SCENARIOS and cutoff_sample
            and all(maxima[k] <= summary[k] for k in maxima),
            "DB_R3_TIMING_COVERAGE")


def projection_manifest(raw, generation_id, digests):
    """Validate the exact archived/live generation manifest against all payloads."""
    from .md08_md06_ro_projection import (GENERATION_SCHEMA, POLICY_VERSION,
                                           REQUIRED_NAMES, MAX_FILE_BYTES)
    require(type(raw) is bytes and 0 < len(raw) <= MAX_FILE_BYTES,
            "DB_R7_MANIFEST_SIZE")
    try:
        manifest=json.loads(raw)
    except (ValueError,UnicodeError) as exc:
        raise Hold("DB_R7_MANIFEST_INVALID") from exc
    require(type(manifest) is dict and set(manifest)==
            {"schema","policy_version","generation_id","written_at","files"}
            and manifest["schema"]==GENERATION_SCHEMA
            and manifest["policy_version"]==POLICY_VERSION
            and manifest["generation_id"]==generation_id
            and set(digests)==set(REQUIRED_NAMES) and manifest["files"]==digests,
            "DB_R7_MANIFEST_BINDING")
    try:
        written=datetime.fromisoformat(manifest["written_at"])
    except (TypeError,ValueError,OverflowError) as exc:
        raise Hold("DB_R7_MANIFEST_CLOCK") from exc
    require(written.tzinfo is not None and written.utcoffset() is not None,
            "DB_R7_MANIFEST_CLOCK")
    return written


def capture_digests(capture):
    from .md08_md06_ro_projection import GENERATION_NAME
    from .md08_md06_ops_refresh import OPS_LINK_FILENAME
    from .md08_md06_observation_writer import HOST_OBSERVATION_FILENAME
    return {name:ops.digest(capture[key].encode()) for name,key in (
        (GENERATION_NAME,"manifest_raw"),("md06-schedule.json","schedule"),
        ("md06-last-KR.json","last_kr"),("md06-last-US.json","last_us"),
        (HOST_OBSERVATION_FILENAME,"observation_raw"),(OPS_LINK_FILENAME,"link_raw"))}


def _snapshot(capture):
    require(type(capture) is dict and set(capture) == {"generation","linked_generation",
            "observation","observation_raw","link_raw","schedule","last_kr","last_us","manifest_raw"},"DB_R3_REFRESH_CAPTURE")
    require(all(type(v) is str and 0 < len(v) <= 65536 for v in capture.values())
            and capture["generation"] == capture["linked_generation"],"DB_R3_REFRESH_LINK")
    obs=json.loads(capture["observation_raw"])
    timestamp=datetime.fromisoformat(capture["observation"])
    from .md08_md06_ops_refresh import parse_ops_link, OpsRefreshError
    try:
        link=parse_ops_link(capture["link_raw"].encode())
    except OpsRefreshError:
        require(False,"DB_R3_REFRESH_LINK_BYTES")
    require(link.projection_generation_id==capture["linked_generation"] and
            link.observation_written_at==timestamp and link.written_at==timestamp,
            "DB_R3_REFRESH_LINK_BYTES")
    require(type(obs) is dict and obs.get("schema") == "MD08C3_MD06_OBS_FILE_V1"
            and "KR" in obs and "US" in obs and timestamp.tzinfo is not None
            and datetime.fromisoformat(obs["written_at"]).isoformat() == timestamp.isoformat(),
            "DB_R3_REFRESH_OBSERVATION")
    for name in ("schedule","last_kr","last_us"):
        require(type(json.loads(capture[name])) is dict,"DB_R3_REFRESH_PAYLOAD")
    from .md08_md06_ro_projection import REQUIRED_NAMES, MAX_FILE_BYTES
    from .md08_c4b_oneshot import MAX_OBS_BYTES
    require(len(capture["observation_raw"].encode())<=MAX_OBS_BYTES and all(
        len(capture[k].encode())<=MAX_FILE_BYTES for k in ("schedule","last_kr","last_us")),
        "DB_R7_CAPTURE_SIZE")
    digests=capture_digests(capture)
    projection_manifest(capture["manifest_raw"].encode(),capture["generation"],
                        {name:digests[name] for name in REQUIRED_NAMES})
    # Keep the historical projection digest contract; the root-pinned R7
    # original source receipt additionally binds the exact manifest/link bytes.
    material=b"|".join([capture[k].encode() for k in
              ("generation","linked_generation","observation","schedule","last_kr","last_us")]
              +[hashlib.sha256(capture["observation_raw"].encode()).digest()])
    return ops.digest(material)


def refresh_source_digests(raw, proof):
    source=json.loads(raw)
    require(type(source) is dict and encode(source)==raw and ops.digest(raw)==proof["source_receipt"]
            and set(source)=={"purpose","before","after","refresh"}
            and source["purpose"]==REFRESH_PURPOSE and source["refresh"]==proof["refresh"],
            "DB_R3_REFRESH_SOURCE")
    for name,prefix in (("before","prior_"),("after","")):
        capture=source[name]
        require(_snapshot(capture)==proof[prefix+"projection"]
                and capture["generation"]==proof[prefix+"generation"]
                and capture["observation"]==proof[prefix+"observation"],"DB_R3_REFRESH_SOURCE_BINDING")
    return capture_digests(source["after"])


def refresh_source(raw, proof):
    """Preserve the legacy independent link-digest API; R7 uses all six digests."""
    from .md08_md06_ops_refresh import OPS_LINK_FILENAME
    return refresh_source_digests(raw,proof)[OPS_LINK_FILENAME]
