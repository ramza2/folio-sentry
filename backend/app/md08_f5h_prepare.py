"""F5H offline handoff builder. No live interfaces, approval or apply mode."""
import argparse
import base64
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import PurePosixPath
import re
import sys

from . import md08_f5d_transition as tx
from . import md08_f5f_prepare as prep
from .md08_f5d_transition import require
from .md08_f5i_access import ConfigAccess, valid_uid

MAIN = "a0b56a7ea849a2c55dae7f70e4fd894a0d1ffd92"
OPERATING = "b7cc604858cf3bbff35167f1a553be01a1399e83"
RECEIPT_SHA256 = "13898a7363cd3ce6d2d3e96f72686c984b01bd1303a5c33b79586b3256ecd2eb"
HISTORICAL_EVIDENCE = "0c5b87b6c2934e716ac4273ec91ddf17a59a5334d135e8742827e9e6d72d8d48"
END = "FOLIOSENTRY_MD08C5F5G_R3_READONLY_BASELINE_MATCH"
MAX_INPUT = 1048576
VENV = "/home/ramza/.local/share/folio-sentry/f5d-venv"
PROJECTION = "/home/ramza/.local/state/folio-sentry/md06-ro-projection"
REVIEW_DIR = "/home/ramza/.config/folio-sentry/f5d"

GAPS = tuple("""ADMIN_SOCKET_BIND MANAGED_CONFIG_RO_BIND CERT_DIR_RO_BIND
DEDICATED_VENV_PROPOSED_PATH MD06_PROJECTION_DIR PG_ADMIN_PRIVATE_DIR
ADMIN_SOCKET_HOST PG_MANAGED_DIR MANAGED_HBA_FILE MANAGED_TLS_FRAGMENT
WRONG_CA_PUBLIC_FILE REVIEW_ANCHOR REVIEW_DIR REVIEW_METADATA EVIDENCE_METADATA
PROBE_RECEIPT_METADATA INDEPENDENT_PROBE_DIR PG_CA PG_LEAF
TLS_AND_WRITER_TRANSITION HBA_CONFIG_PATH TLS_FRAGMENT_PATH DB_CERT_METADATA
DB_KEY_METADATA""".split())
UNTESTED = tuple("""DEDICATED_ENV_IMPORT_AND_DEPENDENCY_VERSIONS
PROJECTION_GENERATION APPROVAL_BINDING INDEPENDENT_RECEIPT_GENERATION
ADMIN_SOCKET_CLUSTER_MATCH LOADED_HBA_TLS_KEY_UID WRITER_AND_WRONG_SOURCE_PROBES
ACL_INSTALL_ROLLBACK_RELOAD RESTORE_FAILOVER""".split())

# A gate describes later, independently authorized work, not a success receipt.
STAGES = (
    ("HOST_STAGE", (), ("DEDICATED_VENV_PROPOSED_PATH", "MD06_PROJECTION_DIR"),
     ("DEDICATED_ENV_IMPORT_AND_DEPENDENCY_VERSIONS", "PROJECTION_GENERATION"),
     ("dedicated_environment", "publish_md06_ro_projection", "prerequisites"),
     "Separate hash-locked offline wheelhouse; isolated Python >=3.12; publish real linked MD06 generation.",
     "Preserve existing projection and dependencies; remove only new verified owned artifacts."),
    ("RESTORE_GATE", ("HOST_STAGE",), (), ("RESTORE_FAILOVER",),
     ("F5C backup checksum", "restore and failover acceptance"),
     "Fresh backup pair, restore/failover in separately approved nonproduction target; pin original startup/config identity.",
     "Never restore into live PGDATA; retain known rollback data and all evidence."),
    ("CONFIG_STAGE", ("RESTORE_GATE",),
     ("PG_ADMIN_PRIVATE_DIR", "PG_MANAGED_DIR", "MANAGED_HBA_FILE", "MANAGED_TLS_FRAGMENT",
      "PG_CA", "PG_LEAF", "WRONG_CA_PUBLIC_FILE", "DB_CERT_METADATA", "DB_KEY_METADATA"), (),
     ("bootstrap", "certificate", "ConfigFiles._read"),
     "Stage dedicated private socket parent, exact HBA and ssl-off fragment, reviewed public CA/leaf/wrong CA and protected key; prove effective UID and access.",
     "No PGDATA edits; no broad chmod/chown; discard only newly owned stage; retain original bytes."),
    ("DB_MAPPING", ("CONFIG_STAGE",),
     ("ADMIN_SOCKET_BIND", "MANAGED_CONFIG_RO_BIND", "CERT_DIR_RO_BIND", "ADMIN_SOCKET_HOST",
      "HBA_CONFIG_PATH", "TLS_FRAGMENT_PATH"),
     ("ADMIN_SOCKET_CLUSTER_MATCH", "LOADED_HBA_TLS_KEY_UID"),
     ("docker_map", "pgdata_mount", "verify_pgdata_volume", "verify_volume_origin",
      "verify_host_bind_identity", "mapped_bytes", "local_admin"),
     "Review full effective Compose diff and original launch; DB-only maintenance with existing image and PGDATA; prove same cluster and loaded generation with SSL off.",
     "Restore reviewed original DB launch, same image/volume; check new service connections and existing sessions; no volume deletion."),
    ("INDEPENDENT_REVIEW", ("DB_MAPPING",),
     ("REVIEW_ANCHOR", "REVIEW_DIR", "REVIEW_METADATA", "EVIDENCE_METADATA",
      "PROBE_RECEIPT_METADATA", "INDEPENDENT_PROBE_DIR"),
     ("INDEPENDENT_RECEIPT_GENERATION",),
     ("trusted_pin", "staged_review", "independent_checks", "connection_receipt"),
     "Pin new DB CID/cluster, actual route, certificate and configuration; independent backend/MD06/backup read-only new connections; root-owned generation-bound proof.",
     "Do not rewrite prior evidence or trust an old generation; no fabricated owner/approval/probe record."),
    ("ACL_TLS_TRANSITION", ("INDEPENDENT_REVIEW",), ("TLS_AND_WRITER_TRANSITION",),
     ("ACL_INSTALL_ROLLBACK_RELOAD",),
     ("transition_precheck", "transition", "rollback_config_only", "recovery"),
     "Separate transition authorization; before-pair ACL preflight and quiet locks before consumption; reload and independent probes; Writer NOLOGIN.",
     "Pending first; exact installed ACL plus candidate pair -> reviewed full reverse; PREFLIGHT with known pair -> reviewed config-only reverse; unknown -> HOLD."),
    ("ONE_WINDOW_ADMISSION", ("ACL_TLS_TRANSITION",), (),
     ("APPROVAL_BINDING", "WRITER_AND_WRONG_SOURCE_PROBES"),
     ("prerequisites", "writer_receipt", "F5D supervisor/watchdog"),
     "Separate one-window authorization; fresh 600s guard + MD06 priority; existing one-shot consume then lease and Writer probes; no KIS during preparation.",
     "Contain, revoke exact scope, reconcile Pending independently; no new grant or automatic retry."),
)


def _digest(data):
    return sha256(data).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode()


def _hex(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None and value != "0"*64


def _read_receipt(raw):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_INPUT, "EVIDENCE_SIZE")
    require(_digest(raw) == RECEIPT_SHA256, "EVIDENCE_SHA256")
    lines = raw.decode("utf-8").splitlines()
    require(lines[0].startswith("F5G_R3_READONLY_UTC=") and lines[-1] == END, "EVIDENCE_BOUNDARY")
    values = {}
    for line in lines[:-1]:
        k, sep, v = line.partition("=")
        require(bool(sep) and re.fullmatch("[A-Z0-9_]+", k) is not None, "EVIDENCE_RECORD")
        if k in ("WATCHDOG_REGISTRY", "MIN_TIMER_MARGIN_SECONDS"):
            values.setdefault(k, []).append(v)
        else:
            require(k not in values, "EVIDENCE_DUPLICATE")
            values[k] = v
    expected = dict(
        REVIEWED_MAIN=MAIN, OPERATING_GIT_EXPECTED=OPERATING,
        HISTORICAL_PASS_TESTS="F5D_R2_185,F5G_R2_159",
        F5G_PRIOR_HOLD="VOLUME_PATH;F5G_R1_DIAG=NSFS_NONABSOLUTE_ROOT_15",
        F5B_REVIEWED_EVIDENCE_DIGEST=HISTORICAL_EVIDENCE,
        F5G_R3_READONLY_BASELINE="MATCH", BASELINE_HOLD_ITEMS="NONE",
        HISTORIC_EVIDENCE_AND_LEDGER_UNCHANGED="PASS",
        PGDATA_NAME_DRIVER_SCOPE_OPTIONS_LABELS_ORIGIN="PASS",
        PGDATA_HOST_MOUNTINFO_ALIAS="PASS", NSFS_PGDATA_PLANNED_AND_EXISTING_BIND_BOUNDARIES="PASS",
        OPS_IDENTITY_STABLE="PASS", PGDATA_METADATA_STABLE="PASS", RELAY_ROUTE_STABLE="PASS",
        PRIOR_5_RECEIPTS_2_FAILURE_JOURNALS_AND_2_CONSUMED_APPROVAL_CHAINS="PASS",
        LATEST_DAILY_PAIR_VERIFIED="PASS", BACKUP_MATCH_F5C="PASS",
        FINAL_RESIDUAL_GUARD="PASS", FINAL_TIMER_600S="PASS",
        READINESS_EVALUATION="COMPLETE_READONLY",
        OPERATING_CHANGE="NO", GIT_UPDATE="NO", HISTORIC_EVIDENCE_WRITES="NO",
        IMAGE_WORK_ISOLATION_KIS_TOKEN_APPROVAL_ISSUE_CONSUME_ACTIVATION="NO",
        PRODUCTION_ADMISSION="HOLD")
    for key in ("NAMED_VOLUME", "HOST_PREREQUISITES", "DB_READONLY_DELTA", "RELAY_ROUTE", "DAILY_BACKUP"):
        expected["SECTION_"+key] = "COMPLETE_READONLY"
    require(all(values.get(k) == v for k, v in expected.items()), "EVIDENCE_BASELINE")
    require(tuple(values.get("READINESS_GAPS", "").split(",")) == GAPS
            and tuple(values.get("READINESS_UNTESTED", "").split(",")) == UNTESTED,
            "EVIDENCE_COVERAGE")
    margins = values.get("MIN_TIMER_MARGIN_SECONDS", [])
    require(len(margins) == 3 and all(re.fullmatch("[0-9]{1,9}", v) and int(v) >= 600 for v in margins)
            and values.get("WATCHDOG_REGISTRY") == ["PRIVATE_NO_PENDING"]*3, "HISTORICAL_GUARD")
    return values


def _hold():
    return {"production_admission": "HOLD", "apply_enabled": False, "activation": False,
            "approval_issued_or_consumed": False, "operating_change": False,
            "live_guard_required": True, "minimum_timer_margin_seconds": 600,
            "md06_priority": True, "automatic_retry": False}


def mount_proposal():
    # NOT a complete Compose file. No image/tag/command changes or new data volume.
    return {"services": {"db": {"pull_policy": "never", "volumes": [
        {"type": "bind", "source": m["Source"], "target": m["Destination"],
         "read_only": not m["RW"], "bind": {"create_host_path": False, "propagation": m["Propagation"]}}
        for m in prep.layout()]}}}


def plan_report(raw):
    _read_receipt(raw)
    stages = [{"id": k, "depends_on": list(deps), "gaps": list(gaps), "untested": list(untested),
               "reuse": list(reuse), "next_action": action, "rollback": rollback,
               "status": "HOLD_SEPARATE_AUTHORIZATION_REQUIRED"}
              for k, deps, gaps, untested, reuse, action, rollback in STAGES]
    require(sorted(g for s in stages for g in s["gaps"]) == sorted(GAPS)
            and sorted(g for s in stages for g in s["untested"]) == sorted(UNTESTED), "PLAN_COVERAGE")
    return dict(_hold(), source_main=MAIN, operating_baseline=OPERATING, receipt_sha256=RECEIPT_SHA256,
                historical_evidence_digest=HISTORICAL_EVIDENCE,
                historical_tests=[185, 159], historical_hold="VOLUME_PATH",
                gap_count=len(GAPS), untested_count=len(UNTESTED), stages=stages,
                proposed_venv=VENV, projection=PROJECTION, review_directory=REVIEW_DIR,
                mount_proposal=mount_proposal(),
                mount_proposal_status="INCOMPLETE_NOT_DEPLOYABLE",
                extra_conditions=["fresh backup and recovery proof", "same UID 0600 or independently reviewed exact named-user read ACL for separate mapped UID",
                                  "private shared admission lock (not provisioned in F5G-R3)",
                                  "prove O_TMPFILE writes in dedicated tmpfs during separately approved prep",
                                  "no unknown existing sessions or Pending", "fresh DB cluster/CID and generations",
                                  "verify actual relay AND different private source from PG",
                                  "full effective Compose and original startup rollback review",
                                  "no trust/approval or receipt generation from historical evidence"])


def _keys(obj, expected):
    require(type(obj) is dict and set(obj) == set(expected), "INPUT_FIELDS")


def _path(value):
    require(type(value) is str and value.startswith("/") and not value.startswith("//")
            and str(PurePosixPath(value)) == value and ".." not in PurePosixPath(value).parts
            and not any(ord(c) < 32 for c in value), "MOUNT_PATH")
    return PurePosixPath(value)


def _overlap(a, b):
    return a == b or a in b.parents or b in a.parents


def _mount_set(mounts):
    require(type(mounts) is list and 1 <= len(mounts) <= 32, "MOUNT_LIST")
    pairs = []
    for item in mounts:
        require(type(item) is dict and item.get("Type") in ("bind", "volume")
                and type(item.get("RW")) is bool, "MOUNT_FIELDS")
        pairs.append((_path(item.get("Source")), _path(item.get("Destination"))))
    for i, (src, dst) in enumerate(pairs):
        require(all(not _overlap(src, s) and not _overlap(dst, d) for s, d in pairs[:i]),
                "MOUNT_OVERLAP")
    # Existing source-of-truth validator; never inspect volume contents.
    return prep.pgdata_mount(mounts)


def _managed_projection(mount):
    # Docker may report Mode as empty or as the equivalent explicit RO/RW.
    allowed = {"Type", "Source", "Destination", "RW", "Propagation", "Mode"}
    require(set(mount) <= allowed and mount.get("Mode", "") in (
        "", "rw" if mount["RW"] else "ro"), "MANAGED_MOUNT_OPTIONS")
    return {k: mount[k] for k in ("Type", "Source", "Destination", "RW", "Propagation")}


def mount_review(data):
    """Compare normalized snapshots offline; never substitute for actual inode/daemon checks."""
    _keys(data, ("before", "after", "volume", "docker_root"))
    before, after = data["before"], data["after"]
    old = _mount_set(before)
    new = _mount_set(after)
    require(old == new, "PGDATA_CHANGED")
    meta = data["volume"]
    _keys(meta, ("Name", "Driver", "Scope", "HasOptions", "Project", "Volume", "Mountpoint"))
    origin = prep.verify_pgdata_volume(old, meta, str(_path(data["docker_root"])))
    require(origin == prep.verify_pgdata_volume(new, meta, data["docker_root"]), "PGDATA_ORIGIN")
    secrets = [m for m in before if m["Destination"] == "/run/secrets/folio_db_password"]
    require(len(before) == 2 and len(secrets) == 1
            and secrets[0]["Type"] == "bind" and secrets[0]["RW"] is False,
            "BASELINE_MOUNTS")
    # Unchanged but contradictory metadata is not a safe baseline. Docker
    # may omit Mode or report empty; explicit Mode must be exactly RO.
    # Existing exact delta comparison also binds this record in the candidate.
    require(secrets[0].get("Mode", "") in ("", "ro"), "BASELINE_SECRET_MODE")
    proposed = list(prep.layout())
    targets = {m["Destination"] for m in proposed}
    legacy = [m for m in after if m["Destination"] not in targets]
    managed = [_managed_projection(m) for m in after if m["Destination"] in targets]
    require(sorted(map(_canonical, before)) == sorted(map(_canonical, legacy))
            and sorted(map(_canonical, proposed)) == sorted(map(_canonical, managed)), "MOUNT_DELTA")
    return dict(_hold(), status="STRUCTURAL_DELTA_ONLY", pgdata_unchanged=True,
                before_sha256=_digest(_canonical(before)), after_sha256=_digest(_canonical(after)),
                mount_proposal=mount_proposal(),
                still_required=["explicit volume options", "live mountinfo/nsfs + inode ancestry",
                                "daemon identity and actual effective Compose including non-DB services",
                                "DB cluster and loaded config, actual UID and read permissions"])


def config_access(data):
    uids = data["host_uid"], data["db_host_uid"]
    require(all(valid_uid(uid) for uid in uids), "CONFIG_UID_MAPPING")
    policy = ConfigAccess(*uids)
    if "config_access" in data:
        require(ConfigAccess.parse(data["config_access"]) == policy, "CONFIG_UID_MAPPING")
    else:
        require(not policy.split, "CONFIG_UID_MAPPING")
    return policy


def config_candidate(data):
    """Build exact forward/rollback bytes in memory, never load files or issue approval.

    The caller supplies future independently reviewed values; a digest format is not trust.
    CLI reports only their hashes, so raw HBA comments are not leaked.
    """
    require(type(data) is dict, "INPUT_FIELDS")
    fields = ("before_hba", "before_tls", "before_hba_sha256", "source", "wrong_source",
              "db_ip", "certificate_sha256", "leaf_der_sha256", "ca_sha256", "wrong_ca_sha256",
              "acl_sha256", "host_uid", "db_host_uid")
    _keys(data, (*fields, "config_access") if "config_access" in data else fields)
    for key in ("before_hba", "before_tls"):
        require(type(data[key]) is str and 0 < len(data[key].encode()) <= MAX_INPUT
                and "\x00" not in data[key], "CONFIG_BYTES")
    for key in ("before_hba_sha256", "certificate_sha256", "leaf_der_sha256",
                "ca_sha256", "wrong_ca_sha256", "acl_sha256"):
        require(_hex(data[key]), "CONFIG_PIN")
    require(len({data[k] for k in ("certificate_sha256", "ca_sha256", "wrong_ca_sha256")}) == 3,
            "CERTIFICATE_PIN_SEPARATION")
    config_access(data)
    addresses = tuple(tx.private_address(data[k]) for k in ("source", "wrong_source", "db_ip"))
    require(len(set(addresses)) == 3 and addresses == tuple(data[k] for k in ("source", "wrong_source", "db_ip")),
            "SOURCE_SEPARATION")
    plan = tx.Plan(tx.Config(data["before_hba"].encode(), data["before_tls"].encode()),
                   addresses[0], data["before_hba_sha256"], data["certificate_sha256"], data["acl_sha256"])
    return plan, prep.bootstrap(plan)


def config_review(data):
    plan, candidate = config_candidate(data)
    def hashes(config):
        return {"hba_sha256": _digest(config.hba), "tls_sha256": _digest(config.tls)}
    return dict(_hold(), status="UNAPPROVED_CONFIG_CANDIDATE", before=hashes(plan.before),
                after=hashes(candidate["after"]), rollback=hashes(candidate["before"]),
                hba_file=candidate["hba_file"], required_include=candidate["include"],
                supplied_pins={k: data[k] for k in ("certificate_sha256", "leaf_der_sha256",
                                                   "ca_sha256", "wrong_ca_sha256", "acl_sha256")},
                initial_tls="ssl = off\n", config_access=config_access(data).describe(),
                still_required=["actual original config and launch identity",
                                "actual UID mapping and key ownership/chain/leaf match",
                                "independent catalog digest and pinned sources",
                                "separate transition approval and fresh guard"])


def startup_candidate(data):
    """Only the known default launch; non-default original configuration is HOLD."""
    _keys(data, ("argv", "image_id", "data_directory", "config_file", "config_sha256",
                 "hba_file", "auto_conf_sha256"))
    require(data["argv"] == ["postgres"] and data["image_id"] == prep.DB_IMAGE
            and data["data_directory"] == prep.PGDATA_TARGET
            and data["config_file"] == prep.PGDATA_TARGET+"/postgresql.conf"
            and data["hba_file"] == prep.PGDATA_TARGET+"/pg_hba.conf"
            and _hex(data["config_sha256"]) and _hex(data["auto_conf_sha256"]), "ORIGINAL_STARTUP")
    # An external wrapper references PGDATA's unchanged original file. No editing it.
    path = str(prep.CONFIG/"postgresql.conf")
    raw = prep.startup_wrapper()
    return {"path": path, "bytes": raw, "command": ["postgres", "-c", "config_file="+path],
            "original_argv": data["argv"], "original_config_sha256": data["config_sha256"],
            "original_auto_conf_sha256": data["auto_conf_sha256"], "image_id": data["image_id"]}


def compose_review(data):
    """Compare complete normalized effective Compose objects, never call Compose."""
    _keys(data, ("before", "after", "startup"))
    before, after = data["before"], data["after"]
    require(type(before) is dict and type(after) is dict and before.get("name") == "foliosentry-prod"
            and set(before.get("services", {})) == {"db", "backend", "frontend"}, "COMPOSE_PROJECT")
    db = before["services"]["db"]
    require(db.get("image") == "postgres:17-alpine" and db.get("command") in (None, ["postgres"])
            and db.get("pull_policy") in (None, "missing", "never"), "COMPOSE_STARTUP")
    require(set(before.get("volumes", {})) == {"pgdata"}, "COMPOSE_VOLUME")
    vol = before["volumes"]["pgdata"]
    require(type(vol) is dict and set(vol) <= {"name", "driver", "driver_opts", "labels"}
            and vol.get("name") == prep.PGDATA_NAME and vol.get("driver", "local") == "local"
            and vol.get("driver_opts") in (None, {}), "COMPOSE_VOLUME")
    specs = db.get("volumes")
    require(type(specs) is list and len(specs) == 1 and type(specs[0]) is dict, "COMPOSE_VOLUME_SPEC")
    spec = specs[0]
    require(set(spec) <= {"type", "source", "target", "read_only", "volume"}
            and spec.get("type") == "volume" and spec.get("source") == "pgdata"
            and spec.get("target") == prep.PGDATA_TARGET and spec.get("read_only", False) is False
            and spec.get("volume") in (None, {}), "COMPOSE_VOLUME_SPEC")
    require(db.get("secrets") in (["folio_db_password"], [{"source": "folio_db_password"}]),
            "COMPOSE_SECRET")
    start = startup_candidate(data["startup"])
    expected = deepcopy(before)
    change = expected["services"]["db"]
    change["command"] = start["command"]
    change["pull_policy"] = "never"
    change["volumes"] += mount_proposal()["services"]["db"]["volumes"]
    supplied = deepcopy(after)
    # Order of normalized volume entries is immaterial; all other fields are exact.
    for obj in (expected, supplied):
        mounts = obj["services"]["db"]["volumes"]
        require(type(mounts) is list and len(mounts) == 4
                and len({m["target"] for m in mounts}) == 4, "COMPOSE_TARGETS")
        mounts.sort(key=lambda m: m["target"])
    require(_canonical(expected) == _canonical(supplied), "COMPOSE_DELTA")
    return dict(_hold(), status="STRUCTURAL_COMPOSE_DELTA_ONLY",
                before_sha256=_digest(_canonical(before)), after_sha256=_digest(_canonical(after)),
                still_required=["actual Compose and image ID identity", "live mount and UID verification",
                                "reviewed restore and startup/load compatibility"])


def candidate_bundle(data):
    """Generate review artifacts, not files in the operating tree or deploy instructions."""
    _keys(data, ("receipt", "mounts", "config", "startup"))
    require(type(data["receipt"]) is str, "EVIDENCE_RECORD")
    history = plan_report(data["receipt"].encode())
    mapping = mount_review(data["mounts"])
    plan, materials = config_candidate(data["config"])
    start = startup_candidate(data["startup"])
    proposal = mount_proposal()
    proposal["services"]["db"]["command"] = start["command"]
    # Explicit artifact mode. The caller must keep output private: exact HBA
    # bytes may include comments. No private key, DB password, approval, or receipt.
    objects = {
        "bootstrap/pg_hba.conf": plan.before.hba,
        "bootstrap/md08-tls.conf": plan.before.tls,
        "bootstrap/postgresql.conf": start["bytes"],
        "transition/pg_hba.conf": materials["after"].hba,
        "transition/md08-tls.conf": materials["after"].tls,
        "rollback/pg_hba.conf": plan.before.hba,
        "rollback/md08-tls.conf": plan.before.tls,
        "compose.override.candidate.json": _canonical(proposal) + b"\n",
    }
    artifacts = {name: {"sha256": _digest(raw), "base64": base64.b64encode(raw).decode("ascii")}
                 for name, raw in objects.items()}
    return dict(_hold(), status="PRIVATE_UNAPPROVED_BUNDLE", history=history["receipt_sha256"],
                config=config_review(data["config"]), mounts=mapping,
                original_config_sha256=start["original_config_sha256"],
                original_argv=start["original_argv"], original_auto_conf_sha256=start["original_auto_conf_sha256"],
                image_id=start["image_id"], artifacts=artifacts,
                review_input_sha256=_digest(_canonical(data)),
                artifact_manifest_sha256=_digest(_canonical({
                    "history": history["receipt_sha256"], "input": _digest(_canonical(data)),
                    "artifacts": {k: v["sha256"] for k, v in artifacts.items()}})),
                still_required=["independently reviewed original startup/configuration and ACL/certificate pins",
                                "effective Compose diff with original secret/volume and all non-DB fields unchanged",
                                "separately authorized restore test and actual wrapper/auto.conf/UID compatibility",
                                "separately authorized DB-only mapping and loaded generation readback",
                                "no execution using this bundle alone"])


def probe_review(data):
    """Offline receipt contract check; no receipt creation or authenticity claim."""
    _keys(data, ("proof", "review", "generation", "hba", "tls", "loaded", "now", "transition_start"))
    review, proof = data["review"], data["proof"]
    _keys(review, ("cluster", "db_cid", "probe_challenge"))
    _keys(proof, ("cluster", "generation", "hba", "tls", "challenge", "db_cid",
                  "reload", "started", "observed", "checks"))
    require(isinstance(review["cluster"], str) and re.fullmatch("[1-9][0-9]{0,19}", review["cluster"])
            is not None and all(_hex(v) for v in (review["db_cid"], review["probe_challenge"],
                                                data["generation"], data["hba"]))
            and type(data["tls"]) is bool, "PROBE_FIELDS")
    times = [data["loaded"], data["now"], proof["reload"], proof["started"], proof["observed"]]
    if data["transition_start"] is not None:
        times.append(data["transition_start"])
    require(all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in times), "PROBE_TIME")
    prep.connection_receipt(proof, review, data["generation"], data["hba"], data["tls"],
                            data["loaded"], data["now"], transition_start=data["transition_start"])
    return dict(_hold(), status="STRUCTURAL_RECEIPT_ONLY", actual_connections_observed=False,
                still_required=["independent root-owned receipt provenance", "current reload/cluster and time",
                                "real read-only backend, MD06 and backup sessions"])


def recovery_review(data):
    _keys(data, ("candidate", "observed_hba", "observed_tls", "acl", "pending"))
    require(type(data["pending"]) is bool, "PENDING_UNKNOWN")
    if data["pending"]:
        return dict(_hold(), status="RECONCILE_EXISTING_PENDING_ONLY", retry_allowed=False)
    plan, _ = config_candidate(data["candidate"])
    for key in ("observed_hba", "observed_tls"):
        require(type(data[key]) is str and 0 < len(data[key].encode()) <= MAX_INPUT
                and "\x00" not in data[key], "CONFIG_BYTES")
    observed = tx.Config(data["observed_hba"].encode(), data["observed_tls"].encode())
    result = prep.recovery(plan, observed, data["acl"], data["pending"])
    return dict(_hold(), status=result, retry_allowed=False,
                still_required=["live Pending and ACL verification", "fresh safety guard",
                                "separate reviewed reverse authorization", "reload and new connections"])


def _json(raw):
    def pairs(items):
        result = {}
        for k, v in items:
            require(k not in result, "JSON_DUPLICATE")
            result[k] = v
        return result
    def invalid(_):
        raise tx.Hold("JSON_NONFINITE")
    def finite(value):
        number = float(value)
        # parse_constant does not catch valid JSON exponents that overflow
        # IEEE-754 (e.g. 1e309), including inside nested Compose fields.
        require(math.isfinite(number), "JSON_NONFINITE")
        return number
    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                      parse_constant=invalid, parse_float=finite)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "mount-review", "config-review", "recovery-review", "candidate-bundle", "compose-review", "probe-review"))
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        require(0 < len(raw) <= MAX_INPUT, "INPUT_SIZE")
        if args.mode == "plan":
            output = plan_report(raw)
        else:
            output = {"mount-review": mount_review, "config-review": config_review,
                      "recovery-review": recovery_review, "candidate-bundle": candidate_bundle,
                      "compose-review": compose_review, "probe-review": probe_review}[args.mode](_json(raw))
        print(json.dumps(output, sort_keys=True, indent=2, allow_nan=False))
    except tx.Hold as exc:
        code = str(exc)
        print(json.dumps(dict(_hold(), status="INPUT_HOLD",
                              hold_code=code if re.fullmatch("[A-Z0-9_]{1,64}", code) else "VALIDATION")),
              file=sys.stderr)
        return 1
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError, OverflowError, RecursionError):
        # Never echo arbitrary input, source paths, secrets or exception text.
        print(json.dumps(dict(_hold(), status="INPUT_HOLD")), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
