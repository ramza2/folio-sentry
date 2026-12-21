"""Synthetic F5H gate and artifact tests; no live resources or approval APIs."""
import base64
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import md08_f5h_prepare as h, md08_f5f_prepare as p, md08_f5d_transition as t
from app import md08_f5d_ops as ops

HBA = """local all all trust
host all all 127.0.0.1/32 trust
host all all ::1/128 trust
local replication all trust
host replication all 127.0.0.1/32 trust
host replication all ::1/128 trust
host all all all scram-sha-256
"""
ROOT = "/var/lib/docker"
ORIGIN = ROOT+"/volumes/"+p.PGDATA_NAME+"/_data"


def digest(s):
    return sha256(s.encode()).hexdigest()


def receipt():
    # Synthetic fixture; the genuine transcript is NOT committed or regenerated.
    rows = dict(F5G_R3_READONLY_UTC="2026-01-01T00:00:00+00:00",
                REVIEWED_MAIN=h.MAIN, OPERATING_GIT_EXPECTED=h.OPERATING,
                HISTORICAL_PASS_TESTS="F5D_R2_185,F5G_R2_159",
                F5G_PRIOR_HOLD="VOLUME_PATH;F5G_R1_DIAG=NSFS_NONABSOLUTE_ROOT_15",
                F5B_REVIEWED_EVIDENCE_DIGEST=h.HISTORICAL_EVIDENCE,
                F5G_R3_READONLY_BASELINE="MATCH", BASELINE_HOLD_ITEMS="NONE",
                HISTORIC_EVIDENCE_AND_LEDGER_UNCHANGED="PASS",
                PGDATA_NAME_DRIVER_SCOPE_OPTIONS_LABELS_ORIGIN="PASS",
                PGDATA_HOST_MOUNTINFO_ALIAS="PASS", NSFS_PGDATA_PLANNED_AND_EXISTING_BIND_BOUNDARIES="PASS",
                OPS_IDENTITY_STABLE="PASS", PGDATA_METADATA_STABLE="PASS", RELAY_ROUTE_STABLE="PASS",
                PRIOR_5_RECEIPTS_2_FAILURE_JOURNALS_AND_2_CONSUMED_APPROVAL_CHAINS="PASS",
                LATEST_DAILY_PAIR_VERIFIED="PASS", BACKUP_MATCH_F5C="PASS", FINAL_RESIDUAL_GUARD="PASS",
                FINAL_TIMER_600S="PASS", READINESS_EVALUATION="COMPLETE_READONLY",
                OPERATING_CHANGE="NO", GIT_UPDATE="NO", HISTORIC_EVIDENCE_WRITES="NO",
                IMAGE_WORK_ISOLATION_KIS_TOKEN_APPROVAL_ISSUE_CONSUME_ACTIVATION="NO",
                PRODUCTION_ADMISSION="HOLD", READINESS_GAPS=",".join(h.GAPS),
                READINESS_UNTESTED=",".join(h.UNTESTED))
    for key in ("NAMED_VOLUME", "HOST_PREREQUISITES", "DB_READONLY_DELTA", "RELAY_ROUTE", "DAILY_BACKUP"):
        rows["SECTION_"+key] = "COMPLETE_READONLY"
    return ("".join(k+"="+v+"\n" for k,v in rows.items())+
            "MIN_TIMER_MARGIN_SECONDS=601\nWATCHDOG_REGISTRY=PRIVATE_NO_PENDING\n"*3+h.END+"\n")


def mounts():
    prior = [{"Type":"volume", "Name":p.PGDATA_NAME, "Driver":"local", "Source":ORIGIN,
              "Destination":p.PGDATA_TARGET, "RW":True, "Mode":"rw"},
             {"Type":"bind", "Source":"/home/ramza/.config/folio-sentry/secrets/db",
              "Destination":"/run/secrets/folio_db_password", "RW":False, "Mode":"ro"}]
    return dict(before=prior, after=deepcopy(prior)+list(p.layout()), docker_root=ROOT,
                volume=dict(Name=p.PGDATA_NAME, Driver="local", Scope="local", HasOptions=False,
                            Project="foliosentry-prod", Volume="pgdata", Mountpoint=ORIGIN))


def config():
    return dict(before_hba=HBA, before_tls="ssl = off\n", before_hba_sha256=digest(HBA),
                source="172.17.0.1", wrong_source="172.17.0.2", db_ip="172.17.0.3",
                certificate_sha256="a"*64, leaf_der_sha256="e"*64, ca_sha256="c"*64,
                wrong_ca_sha256="d"*64, acl_sha256="b"*64, host_uid=1000, db_host_uid=1000)


def startup():
    return dict(argv=["postgres"], image_id=p.DB_IMAGE, data_directory=p.PGDATA_TARGET,
                config_file=p.PGDATA_TARGET+"/postgresql.conf", hba_file=p.PGDATA_TARGET+"/pg_hba.conf",
                config_sha256="c"*64, auto_conf_sha256="d"*64)


def compose():
    before = {"name":"foliosentry-prod", "services":{"db":{
        "image":"postgres:17-alpine", "volumes":[{"type":"volume", "source":"pgdata",
        "target":p.PGDATA_TARGET, "volume":{}}],"secrets":[{"source":"folio_db_password"}]},
        "backend":{"environment":{"MD08":"off"}}, "frontend":{"image":"synthetic"}},
        "volumes":{"pgdata":{"name":p.PGDATA_NAME}}, "networks":{"private":{}},
        "secrets":{"folio_db_password":{"file":"/example/private"}}}
    after = deepcopy(before)
    db = after["services"]["db"]
    db["command"] = h.startup_candidate(startup())["command"]
    db["pull_policy"] = "never"
    db["volumes"] += h.mount_proposal()["services"]["db"]["volumes"]
    return dict(before=before, after=after, startup=startup())


class Evidence(unittest.TestCase):
    def parse(self, raw):
        with patch.object(h, "RECEIPT_SHA256", digest(raw)):
            return h.plan_report(raw.encode())

    def test_real_pin_rejects_fabricated_receipt(self):
        with self.assertRaisesRegex(t.Hold, "EVIDENCE_SHA256"):
            h.plan_report(receipt().encode())

    def test_exact_coverage_and_dag(self):
        result = self.parse(receipt())
        self.assertEqual((result["gap_count"],result["untested_count"]), (24,9))
        prior = set()
        for stage in result["stages"]:
            self.assertLessEqual(set(stage["depends_on"]), prior)
            self.assertTrue(stage["status"].startswith("HOLD"))
            prior.add(stage["id"])
        self.assertCountEqual([g for s in result["stages"] for g in s["gaps"]], h.GAPS)
        self.assertCountEqual([g for s in result["stages"] for g in s["untested"]], h.UNTESTED)
        self.assertEqual(result["production_admission"],"HOLD")
        self.assertTrue(result["live_guard_required"])
        self.assertEqual(result["minimum_timer_margin_seconds"],600)
        self.assertFalse(result["approval_issued_or_consumed"])
        self.assertFalse(result["apply_enabled"])

    def test_missing_gap(self):
        with self.assertRaisesRegex(t.Hold,"EVIDENCE_COVERAGE"):
            self.parse(receipt().replace("ADMIN_SOCKET_BIND,",""))

    def test_extra_untested(self):
        with self.assertRaisesRegex(t.Hold,"EVIDENCE_COVERAGE"):
            self.parse(receipt().replace("RESTORE_FAILOVER","RESTORE_FAILOVER,NEW_GAP"))

    def test_duplicate_baseline(self):
        with self.assertRaisesRegex(t.Hold,"EVIDENCE_DUPLICATE"):
            self.parse(receipt().replace(h.END,"BASELINE_HOLD_ITEMS=NONE\n"+h.END))

    def test_bad_margin(self):
        with self.assertRaisesRegex(t.Hold,"HISTORICAL_GUARD"):
            self.parse(receipt().replace("=601","=599",1))

    def test_pending_history(self):
        with self.assertRaisesRegex(t.Hold,"HISTORICAL_GUARD"):
            self.parse(receipt().replace("PRIVATE_NO_PENDING","PENDING",1))

    def test_safety_marker_not_pass(self):
        with self.assertRaisesRegex(t.Hold,"EVIDENCE_BASELINE"):
            self.parse(receipt().replace("OPERATING_CHANGE=NO","OPERATING_CHANGE=YES"))

    def test_historical_hold_not_erased(self):
        with self.assertRaisesRegex(t.Hold,"EVIDENCE_BASELINE"):
            self.parse(receipt().replace("VOLUME_PATH;","NONE;"))

    def test_terminal_truncation(self):
        with self.assertRaisesRegex(t.Hold,"EVIDENCE_BOUNDARY"):
            self.parse(receipt().replace(h.END,"HOLD"))

    def test_missing_section(self):
        with self.assertRaisesRegex(t.Hold,"EVIDENCE_BASELINE"):
            self.parse(receipt().replace("SECTION_RELAY_ROUTE=COMPLETE_READONLY\n",""))


class Mounts(unittest.TestCase):
    def test_proposal_and_exact_delta(self):
        d = mounts()
        for row in d["after"][2:]:
            row["Mode"] = "rw" if row["RW"] else "ro"
        d["after"].reverse()
        result = h.mount_review(d)
        self.assertEqual(result["status"],"STRUCTURAL_DELTA_ONLY")
        proposal = result["mount_proposal"]["services"]["db"]
        self.assertEqual(proposal["pull_policy"],"never")
        self.assertEqual(sum(v["read_only"] is False for v in proposal["volumes"]),1)
        self.assertTrue(all(v["bind"]["create_host_path"] is False for v in proposal["volumes"]))
        self.assertNotIn("image",proposal)

    def test_pgdata_switched(self):
        d=mounts(); d["after"][0]["Name"]="foreign"
        with self.assertRaises(t.Hold): h.mount_review(d)

    def test_volume_options(self):
        d=mounts(); d["volume"]["HasOptions"]=True
        with self.assertRaises(t.Hold): h.mount_review(d)

    def test_volume_driver(self):
        d=mounts(); d["volume"]["Driver"]="nfs"
        with self.assertRaises(t.Hold): h.mount_review(d)

    def test_nested_target(self):
        d=mounts(); d["after"][4]["Destination"]=p.PGDATA_TARGET+"/nested"
        with self.assertRaisesRegex(t.Hold,"MOUNT_OVERLAP"): h.mount_review(d)

    def test_source_parent_alias(self):
        d=mounts(); d["after"][4]["Source"]=str(Path(ORIGIN).parent)
        with self.assertRaisesRegex(t.Hold,"MOUNT_OVERLAP"): h.mount_review(d)

    def test_changed_secret(self):
        d=mounts(); d["after"][1]["RW"]=True
        with self.assertRaisesRegex(t.Hold,"MOUNT_DELTA"): h.mount_review(d)

    def test_removed_secret(self):
        d=mounts(); d["before"].pop(1); d["after"].pop(1)
        with self.assertRaisesRegex(t.Hold,"BASELINE_MOUNTS"): h.mount_review(d)

    def test_rw_bypass(self):
        d=mounts(); d["after"][3]["RW"]=True
        with self.assertRaisesRegex(t.Hold,"MOUNT_DELTA"): h.mount_review(d)

    def test_managed_extra_flag(self):
        d=mounts(); d["after"][3]["Mode"]="ro,Z"
        with self.assertRaisesRegex(t.Hold,"MANAGED_MOUNT_OPTIONS"): h.mount_review(d)

    def test_unrelated_mount_added(self):
        d=mounts(); d["after"].append(dict(Type="bind",Source="/arbitrary",Destination="/arbitrary",RW=False))
        with self.assertRaisesRegex(t.Hold,"MOUNT_DELTA"): h.mount_review(d)

    def test_duplicate_mount(self):
        d=mounts(); d["after"].append(deepcopy(d["after"][3]))
        with self.assertRaisesRegex(t.Hold,"MOUNT_OVERLAP"): h.mount_review(d)

    def test_noncanonical_path(self):
        d=mounts(); d["after"][3]["Source"]="//home/ramza"
        with self.assertRaisesRegex(t.Hold,"MOUNT_PATH"): h.mount_review(d)


class Config(unittest.TestCase):
    def test_preserve_bytes_and_exact_reverse(self):
        d=config(); d["before_hba"]="# comment\n"+HBA; d["before_hba_sha256"]=digest(d["before_hba"])
        plan, c=h.config_candidate(d)
        self.assertTrue(c["after"].hba.endswith(plan.before.hba))
        self.assertEqual(c["before"],plan.before)
        self.assertEqual(c["before"].tls,b"ssl = off\n")
        report=h.config_review(d)
        self.assertEqual(report["before"], report["rollback"])
        self.assertNotIn("comment",str(report))

    def test_wrong_hash(self):
        d=config(); d["before_hba_sha256"]="d"*64
        with self.assertRaises(t.Hold): h.config_review(d)

    def test_repin_unexpected_hba(self):
        d=config(); d["before_hba"]=HBA.replace("scram-sha-256","trust"); d["before_hba_sha256"]=digest(d["before_hba"])
        with self.assertRaisesRegex(t.Hold,"HBA_F5E"): h.config_review(d)

    def test_tls_not_off(self):
        d=config(); d["before_tls"]="ssl = on\n"
        with self.assertRaises(t.Hold): h.config_review(d)

    def test_uid_mismatch(self):
        d=config(); d["db_host_uid"]=70
        with self.assertRaisesRegex(t.Hold,"CONFIG_UID_MAPPING"): h.config_review(d)

    def test_root_uid_refused(self):
        d=config(); d["db_host_uid"]=d["host_uid"]=0
        with self.assertRaisesRegex(t.Hold,"CONFIG_UID_MAPPING"): h.config_review(d)

    def test_different_source_required(self):
        d=config(); d["wrong_source"]=d["source"]
        with self.assertRaisesRegex(t.Hold,"SOURCE_SEPARATION"): h.config_review(d)

    def test_public_source_refused(self):
        d=config(); d["source"]="8.8.8.8"
        with self.assertRaises(t.Hold): h.config_review(d)

    def test_dummy_zero_digest(self):
        d=config(); d["acl_sha256"]="0"*64
        with self.assertRaisesRegex(t.Hold,"CONFIG_PIN"): h.config_review(d)

    def test_wrong_ca_pin_reused(self):
        d=config(); d["wrong_ca_sha256"]=d["ca_sha256"]
        with self.assertRaisesRegex(t.Hold,"CERTIFICATE_PIN_SEPARATION"): h.config_review(d)

    def test_unexpected_approval_field(self):
        d=config(); d["approval"]="never"
        with self.assertRaisesRegex(t.Hold,"INPUT_FIELDS"): h.config_review(d)

    def test_pending_precedence_without_candidate(self):
        r=h.recovery_review(dict(candidate=None, observed_hba=None, observed_tls=None, acl=None,pending=True))
        self.assertEqual(r["status"],"RECONCILE_EXISTING_PENDING_ONLY")
        self.assertFalse(r["retry_allowed"])

    def test_config_only_recovery(self):
        d=config(); plan,c=h.config_candidate(d)
        r=h.recovery_review(dict(candidate=d, observed_hba=c["after"].hba.decode(),
            observed_tls=plan.before.tls.decode(), acl="PREFLIGHT_PASS", pending=False))
        self.assertEqual(r["status"],"CONFIG_ONLY_REVERSE_REQUIRES_REVIEW")

    def test_full_recovery(self):
        d=config(); _,c=h.config_candidate(d)
        r=h.recovery_review(dict(candidate=d, observed_hba=c["after"].hba.decode(),
            observed_tls=c["after"].tls.decode(), acl=d["acl_sha256"], pending=False))
        self.assertEqual(r["status"],"FULL_REVERSE_REQUIRES_REVIEW")

    def test_unknown_config_recovery(self):
        with self.assertRaises(t.Hold):
            h.recovery_review(dict(candidate=config(), observed_hba="unknown",
                observed_tls="ssl = off\n",acl="PREFLIGHT_PASS",pending=False))

    def test_original_pair_still_requires_reload(self):
        r=h.recovery_review(dict(candidate=config(), observed_hba=HBA,
            observed_tls="ssl = off\n",acl="PREFLIGHT_PASS",pending=False))
        self.assertEqual(r["status"],"CHECK_LOADED_GENERATION_AND_NEW_CONNECTIONS")


def probe():
    review=dict(cluster="12345678",db_cid="e"*64,probe_challenge="f"*64)
    proof=dict(cluster=review["cluster"],db_cid=review["db_cid"],challenge=review["probe_challenge"],
               generation="a"*64,hba="b"*64,tls=True,reload=100,started=101,observed=103,
               checks=dict(backend=True,md06=True,backup=True))
    return dict(proof=proof,review=review,generation="a"*64,hba="b"*64,tls=True,
                loaded=100,now=104,transition_start=100)


class IndependentProbe(unittest.TestCase):
    def test_review_is_not_receipt_generation(self):
        r=h.probe_review(probe())
        self.assertEqual(r["status"],"STRUCTURAL_RECEIPT_ONLY")
        self.assertFalse(r["actual_connections_observed"])
        self.assertFalse(r["apply_enabled"])

    def test_generation_drift(self):
        d=probe(); d["generation"]="c"*64
        with self.assertRaisesRegex(t.Hold,"PROBE_BINDING"): h.probe_review(d)

    def test_stale_transition_receipt(self):
        d=probe(); d["now"]=109
        with self.assertRaisesRegex(t.Hold,"STALE_PROBE"): h.probe_review(d)

    def test_missing_md06(self):
        d=probe(); del d["proof"]["checks"]["md06"]
        with self.assertRaisesRegex(t.Hold,"SERVICE_PROBES"): h.probe_review(d)

    def test_other_cluster(self):
        d=probe(); d["proof"]["cluster"]="9999999"
        with self.assertRaisesRegex(t.Hold,"PROBE_BINDING"): h.probe_review(d)

    def test_nonfinite_time(self):
        d=probe(); d["now"]=float("inf")
        with self.assertRaisesRegex(t.Hold,"PROBE_TIME"): h.probe_review(d)


class Bundle(unittest.TestCase):
    def test_startup_foreign_image(self):
        d=startup(); d["image_id"]="sha256:"+"1"*64
        with self.assertRaisesRegex(t.Hold,"ORIGINAL_STARTUP"): h.startup_candidate(d)

    def test_startup_wrong_data_path(self):
        d=startup(); d["data_directory"]="/var/lib/alternative"
        with self.assertRaisesRegex(t.Hold,"ORIGINAL_STARTUP"): h.startup_candidate(d)

    def test_startup_nondefault_refused(self):
        d=startup(); d["argv"]=["postgres","-c","ssl=off"]
        with self.assertRaisesRegex(t.Hold,"ORIGINAL_STARTUP"): h.startup_candidate(d)

    def test_bundle_hashes_and_no_live_interfaces(self):
        raw=receipt()
        with patch.object(h,"RECEIPT_SHA256",digest(raw)), \
             patch.object(t,"transition",side_effect=AssertionError("must not apply")), \
             patch.object(t,"rollback_config_only",side_effect=AssertionError("must not rollback")), \
             patch.object(p,"independent_checks",side_effect=AssertionError("must not probe")):
            result=h.candidate_bundle(dict(receipt=raw,mounts=mounts(),config=config(),startup=startup()))
        self.assertFalse(result["apply_enabled"])
        artifacts=result["artifacts"]
        for value in artifacts.values():
            self.assertEqual(sha256(base64.b64decode(value["base64"])).hexdigest(),value["sha256"])
        self.assertEqual(artifacts["bootstrap/pg_hba.conf"],artifacts["rollback/pg_hba.conf"])
        self.assertEqual(artifacts["bootstrap/md08-tls.conf"],artifacts["rollback/md08-tls.conf"])
        self.assertIn(b"include = '/var/lib/postgresql/data/postgresql.conf'",
                      base64.b64decode(artifacts["bootstrap/postgresql.conf"]["base64"]))
        self.assertTrue(all("key" not in n and "owner" not in n and "approval" not in n for n in artifacts))

    def test_compose_delta(self):
        d=compose(); d["after"]["services"]["db"]["volumes"].reverse()
        self.assertEqual(h.compose_review(d)["status"],"STRUCTURAL_COMPOSE_DELTA_ONLY")

    def test_compose_backend_changed(self):
        d=compose(); d["after"]["services"]["backend"]["environment"]["MD08"]="on"
        with self.assertRaisesRegex(t.Hold,"COMPOSE_DELTA"): h.compose_review(d)

    def test_compose_type_coercion_refused(self):
        d=compose(); d["before"]["services"]["backend"]["read_only"]=True
        d["after"]["services"]["backend"]["read_only"]=1
        with self.assertRaisesRegex(t.Hold,"COMPOSE_DELTA"): h.compose_review(d)

    def test_compose_db_image_changed(self):
        d=compose(); d["after"]["services"]["db"]["image"]="different"
        with self.assertRaisesRegex(t.Hold,"COMPOSE_DELTA"): h.compose_review(d)

    def test_compose_volume_driver_changed(self):
        d=compose(); d["after"]["volumes"]["pgdata"]["driver_opts"]={"type":"nfs"}
        with self.assertRaisesRegex(t.Hold,"COMPOSE_DELTA"): h.compose_review(d)

    def test_compose_secret_changed(self):
        d=compose(); d["after"]["secrets"]["folio_db_password"]["file"]="/foreign"
        with self.assertRaisesRegex(t.Hold,"COMPOSE_DELTA"): h.compose_review(d)

    def test_compose_auto_create_host_path(self):
        d=compose(); d["after"]["services"]["db"]["volumes"][1]["bind"]["create_host_path"]=True
        with self.assertRaisesRegex(t.Hold,"COMPOSE_DELTA"): h.compose_review(d)

    def test_json_duplicate_and_nonfinite(self):
        for raw in (b'{"a":1,"a":2}',b'{"a":NaN}'):
            with self.assertRaises(t.Hold): h._json(raw)

    def test_existing_hard_gates_off(self):
        self.assertFalse(ops.ENABLED)
        self.assertFalse(t.TRANSITION_ENABLED)



class R1Hba(unittest.TestCase):
    def reviewed(self, raw):
        d = config()
        d["before_hba"] = raw
        d["before_hba_sha256"] = digest(raw)
        return d

    def direct_plan(self, raw):
        return t.Plan(t.Config(raw.encode(), b"ssl = off\n"), config()["source"],
                      digest(raw), config()["certificate_sha256"], config()["acl_sha256"])

    def test_comment_continuation(self):
        d = self.reviewed("# comment continues \\\n"+HBA)
        with self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            h.config_review(d)

    def test_inline_comment_continuation(self):
        raw = HBA.replace("local all all trust\n", "local all all trust # comment \\\n", 1)
        with self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            h.config_candidate(self.reviewed(raw))

    def test_crlf_comment_continuation(self):
        raw = ("# comment \\\n"+HBA).replace("\n", "\r\n")
        with self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            h.config_candidate(self.reviewed(raw))

    def test_trailing_space_after_backslash_conservatively_held(self):
        raw = "# ambiguous \\ \t\n"+HBA
        with self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            h.config_candidate(self.reviewed(raw))

    def test_eof_backslash_comment_held(self):
        with self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            h.config_candidate(self.reviewed(HBA+"# unfinished \\"))

    def test_unsupported_whitespace(self):
        for sep in ("\v", "\f", "\r", "\x1c", "\x7f"):
            with self.subTest(sep=repr(sep)):
                raw = HBA.replace("local all", "local"+sep+"all", 1)
                with self.assertRaisesRegex(t.Hold, "HBA_CONTROL"):
                    h.config_candidate(self.reviewed(raw))

    def test_lone_cr_line_ends(self):
        with self.assertRaisesRegex(t.Hold, "HBA_CONTROL"):
            h.config_candidate(self.reviewed(HBA.replace("\n", "\r")))

    def test_direct_transition_plan_uses_same_syntax_guard(self):
        for raw, code in (("# comment \\\n"+HBA, "HBA_CONTINUATION"),
                          (HBA.replace("local all", "local\v all", 1), "HBA_CONTROL")):
            with self.subTest(code=code), self.assertRaisesRegex(t.Hold, code):
                self.direct_plan(raw).candidate()

    def test_shared_bootstrap_and_recovery_fail_closed(self):
        plan = self.direct_plan("# comment \\\n"+HBA)
        with self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            p.bootstrap(plan)
        with self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            p.recovery(plan, plan.before, "PREFLIGHT_PASS", False)

    def test_candidate_bundle_does_not_emit_invalid_hba(self):
        raw = receipt()
        with patch.object(h, "RECEIPT_SHA256", digest(raw)), self.assertRaisesRegex(t.Hold, "HBA_CONTINUATION"):
            h.candidate_bundle(dict(receipt=raw, mounts=mounts(), startup=startup(),
                                    config=self.reviewed("# comment \\\n"+HBA)))

    def test_lf_crlf_tabs_unicode_comments_preserve_exact_bytes(self):
        raw = "# 정상 설명; literal backslash \\ inside comment\n"+HBA.replace(
            "local all all trust", "local\tall all trust # keep", 1)
        for text in (raw, raw.replace("\n", "\r\n"), raw.rstrip("\n")):
            with self.subTest(crlf="\r\n" in text, newline=text.endswith("\n")):
                plan, result = h.config_candidate(self.reviewed(text))
                self.assertEqual(plan.before.hba, text.encode())
                self.assertEqual(result["before"].hba, text.encode())
                self.assertTrue(result["after"].hba.endswith(text.encode()))
                self.assertEqual(result["before"].tls, b"ssl = off\n")


class R1Json(unittest.TestCase):
    def test_exponent_overflow_rejected_recursively(self):
        for raw in (b'{"value":1e309}', b'{"value":-1e999}', b'{"nested":[{"value":2e9999}]}'):
            with self.subTest(raw=raw), self.assertRaisesRegex(t.Hold, "JSON_NONFINITE"):
                h._json(raw)

    def test_nonfinite_literal_rejected(self):
        for raw in (b'{"value":NaN}', b'{"value":Infinity}', b'{"value":-Infinity}'):
            with self.subTest(raw=raw), self.assertRaisesRegex(t.Hold, "JSON_NONFINITE"):
                h._json(raw)

    def test_compose_overflow_equal_before_after_is_not_a_delta_pass(self):
        d = compose()
        for key in ("before", "after"):
            d[key]["services"]["backend"]["x-number"] = "overflow-placeholder"
        raw = json.dumps(d).replace('"overflow-placeholder"', "1e309").encode()
        with self.assertRaisesRegex(t.Hold, "JSON_NONFINITE"):
            h.compose_review(h._json(raw))

    def test_direct_canonical_nonfinite_refused(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                h._canonical({"nested": [value]})

    def test_direct_compose_nonfinite_refused_even_if_equal(self):
        d = compose()
        for key in ("before", "after"):
            d[key]["services"]["backend"]["x-number"] = float("inf")
        with self.assertRaises(ValueError):
            h.compose_review(d)

    def test_finite_exponents_allowed_and_canonical(self):
        parsed = h._json(b'{"large":1e308,"small":-2.5e-10,"integer":3}')
        self.assertEqual(parsed, {"large":1e308, "small":-2.5e-10, "integer":3})
        self.assertEqual(h._json(h._canonical(parsed)), parsed)

    def test_cli_nonfinite_returns_hold_without_input_leak(self):
        out, err = io.StringIO(), io.StringIO()
        fake = SimpleNamespace(buffer=io.BytesIO(b'{"secret":"not-for-output","value":1e309}'))
        with patch.object(sys, "stdin", fake), redirect_stdout(out), redirect_stderr(err):
            rc = h.main(["compose-review"])
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue(), "")
        report = json.loads(err.getvalue())
        self.assertEqual(report["hold_code"], "JSON_NONFINITE")
        self.assertEqual(report["production_admission"], "HOLD")
        self.assertFalse(report["apply_enabled"])
        self.assertNotIn("not-for-output", err.getvalue())


class R1SecretMount(unittest.TestCase):
    def test_unchanged_contradictory_rw_mode_held(self):
        d = mounts()
        for key in ("before", "after"):
            d[key][1]["Mode"] = "rw"
        with self.assertRaisesRegex(t.Hold, "BASELINE_SECRET_MODE"):
            h.mount_review(d)

    def test_unsupported_secret_mode_held(self):
        for mode in ("ro,rw", "rw,ro", "ro,Z", None, False, [], "RO", " ro"):
            with self.subTest(mode=mode):
                d = mounts()
                for key in ("before", "after"):
                    d[key][1]["Mode"] = mode
                with self.assertRaisesRegex(t.Hold, "BASELINE_SECRET_MODE"):
                    h.mount_review(d)

    def test_candidate_secret_mode_change_is_delta_hold(self):
        d = mounts()
        d["after"][1]["Mode"] = "rw"
        with self.assertRaisesRegex(t.Hold, "MOUNT_DELTA"):
            h.mount_review(d)

    def test_baseline_explicit_rw_is_not_read_only(self):
        d = mounts()
        for key in ("before", "after"):
            d[key][1]["RW"] = True
        with self.assertRaisesRegex(t.Hold, "BASELINE_MOUNTS"):
            h.mount_review(d)

    def test_valid_secret_read_only_mode_forms(self):
        for mode in ("ro", "", None):
            with self.subTest(mode=mode):
                d = mounts()
                for key in ("before", "after"):
                    if mode is None:
                        d[key][1].pop("Mode")
                    else:
                        d[key][1]["Mode"] = mode
                result = h.mount_review(d)
                self.assertEqual(result["status"], "STRUCTURAL_DELTA_ONLY")
                self.assertFalse(result["apply_enabled"])
                self.assertTrue(result["pgdata_unchanged"])

    def test_bundle_rejects_invalid_baseline_before_config_generation(self):
        raw, d = receipt(), mounts()
        for key in ("before", "after"):
            d[key][1]["Mode"] = "rw"
        with patch.object(h, "RECEIPT_SHA256", digest(raw)), \
             patch.object(h, "config_candidate") as config_candidate, \
             self.assertRaisesRegex(t.Hold, "BASELINE_SECRET_MODE"):
            h.candidate_bundle(dict(receipt=raw, mounts=d, startup=startup(), config=config()))
        config_candidate.assert_not_called()

if __name__ == "__main__":
    unittest.main()
