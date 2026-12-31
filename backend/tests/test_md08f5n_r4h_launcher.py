"""Focused offline checks for the R4H MiniPC launcher. No PG/Docker/KIS."""
from pathlib import Path
import ast
import importlib.util
import io
import os
import sys
import json
import fcntl
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import unittest
from contextlib import redirect_stdout


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "backend/scripts/md08f5n_r4h_minipc_launcher.py"
APP = ROOT / "backend/app"


def load():
    spec = importlib.util.spec_from_file_location("md08f5n_r4h_minipc_launcher", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LauncherOffline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load()
        cls.source = SCRIPT.read_text(encoding="utf-8")

    def test_compile_and_parse(self):
        ast.parse(self.source)
        compile(self.source, str(SCRIPT), "exec")

    def test_merged_gates_remain_off(self):
        validation = (APP / "md08_f5n_r4g_validation.py").read_text(encoding="utf-8")
        deadline = (APP / "md08_f5n_deadline.py").read_text(encoding="utf-8")
        ops = (APP / "md08_f5d_ops.py").read_text(encoding="utf-8")
        transition = (APP / "md08_f5d_transition.py").read_text(encoding="utf-8")
        self.assertIn("LAB_EXECUTION_READY = False", validation)
        self.assertIn("LIVE_ENABLED = False", deadline)
        self.assertIn("ENABLED = False", ops)
        self.assertIn("TRANSITION_ENABLED = False", transition)
        self.assertNotIn("LAB_EXECUTION_READY = True", validation)

    def test_launcher_source_has_no_mock_or_live_side_effects(self):
        tree = ast.parse(self.source)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertNotIn("unittest.mock", imported)
        self.assertNotIn("mock", imported)
        self.assertNotIn("docker", imported)
        self.assertIn('replace("LAB_EXECUTION_READY = False", "LAB_EXECUTION_READY = True", 1)',
                      self.source)
        validation = (APP / "md08_f5n_r4g_validation.py").read_text(encoding="utf-8")
        self.assertIn("LAB_EXECUTION_READY = False", validation)
        self.assertNotIn("LAB_EXECUTION_READY = True", validation)
        self.assertNotRegex(self.source, r"(?m)^\s*(from unittest|import mock)")

    def test_contract_constants(self):
        m = self.mod
        self.assertEqual(m.CONFIRM, "F5N_R4H_MINIPC_ISOLATED_PREPARE_AND_EXECUTE")
        self.assertEqual(m.HOST, "ramzaminiserver")
        self.assertEqual(m.USER, "ramza")
        self.assertEqual(m.REVIEWED_MAIN, "1281d1484024dd8b324ebe2c478b29e3a0d594cf")
        self.assertEqual(m.OPERATING_GIT, "b7cc604858cf3bbff35167f1a553be01a1399e83")
        self.assertEqual(m.CANDIDATE_HISTORY,
                         "38c386f68923f01e5361595fa2b91cee76ea6aa5d0eaec99cb9003e901134009")
        self.assertEqual(m.R2_PIN,
                         "eb1d0c72d83f1c21d9e284116265f246c51d327e356dcef0c58d52b9c473c4be")
        self.assertEqual(m.TIMER_MARGIN, 600)
        self.assertEqual((m.R7_FORWARD, m.R7_INVERSE, m.R7_FINAL, m.R7_TOTAL), (25, 25, 5, 60))
        self.assertEqual(m.SCENARIOS, (
            "forward_verified",
            "forward_timeout_inverse_verified",
            "commit_uncertain_inverse_verified",
        ))
        self.assertEqual(str(m.TOOLS), "/home/ramza/.foliosentry-archive/tools")
        self.assertEqual(str(m.EVIDENCE), "/home/ramza/.foliosentry-archive/evidence")
        self.assertEqual(str(m.ENGINE_ROOT), "/var/lib/folio-sentry/f5n-r4g-validation")
        self.assertEqual(str(m.ENGINE_SOCKET), "/run/f5n-r4g-validation/pg/.s.PGSQL.55432")
        self.assertEqual(str(m.INBOX), "/home/ramza/.foliosentry-archive/evidence/f5n-r4h-independent-inputs")
        self.assertIn("md08_restricted", m.CATALOG_SQL)
        self.assertEqual(m.ROOT_ACL[:4], b"\x02\x00\x00\x00")

    def test_default_is_preflight_and_holds_off_minipc(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.mod.main(["--repo", str(ROOT)])
        payload = __import__("json").loads(buf.getvalue())
        self.assertEqual(payload["mode"], "preflight")
        self.assertEqual(payload["production_admission"], "HOLD")
        self.assertFalse(payload["execution_ready"])
        self.assertIn("R4H_NOT_MINIPC_HOST", payload["holds"])
        self.assertEqual(code, 2)

    def test_confirm_on_non_minipc_refuses_without_prepare(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.mod.main(["--repo", str(ROOT), "--confirm", self.mod.CONFIRM])
        payload = __import__("json").loads(buf.getvalue())
        self.assertEqual(payload["mode"], "execute")
        self.assertEqual(payload["status"], "HOLD")
        self.assertEqual(payload["code"], "R4H_NOT_MINIPC_HOST")
        self.assertFalse(payload["actual_pass_claimed"])
        self.assertEqual(payload["scenarios_attempted"], [])
        self.assertEqual(code, 2)
        self.assertFalse(Path("/home/ramza/.foliosentry-archive/tools").exists()
                         and os.geteuid() != 0)

    def test_wrong_confirm_stays_preflight(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.mod.main(["--repo", str(ROOT), "--confirm", "yes"])
        payload = __import__("json").loads(buf.getvalue())
        self.assertEqual(payload["mode"], "preflight")

    def test_write_scope_rejects_operating_tree(self):
        with self.assertRaises(self.mod.Hold):
            self.mod.write_once(Path("/home/ramza/folio-sentry/nope"), b"x")

    def test_preflight_records_merged_path_conflict(self):
        report = self.mod.collect_preflight(ROOT)
        conflicts = report["observations"]["merged_conflicts"]
        self.assertEqual(conflicts["catalog_baseline_rows"], 189)
        self.assertTrue(conflicts["merged_paths_outside_archive"]
                        if "merged_paths_outside_archive" in conflicts
                        else report["observations"]["engine_paths"]["merged_paths_outside_archive"])
        self.assertIn("R4H_INSTALLED_CATALOG_PIN_MISSING", report["holds"])
        self.assertIn("R4H_INDEPENDENT_INPUTS_MISSING", report["holds"])
        self.assertIn("R4H_NOT_MINIPC_HOST", report["provision_holds"])
        self.assertFalse(report["provision_ready"])
        gates = report["observations"]["merged_gates"]
        self.assertTrue(all(gates.values()))

class LauncherR1Connections(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load()

    def report(self, *, holds=()):
        return {"holds": list(holds), "provision_holds": list(holds), "observations": {}}

    def test_confirm_with_missing_independent_inputs_creates_no_resources(self):
        m = self.m
        with patch.object(m, "hostname", return_value=m.HOST), patch.object(m.os, "geteuid", return_value=0), \
             patch.object(m, "collect_preflight", return_value=self.report(holds=["R4H_INDEPENDENT_INPUTS_MISSING"])), \
             patch.object(m, "prepare") as prepare, patch.object(m, "_execute_confirmed") as execute, \
             redirect_stdout(io.StringIO()) as out:
            self.assertEqual(m.main(["--repo", str(ROOT), "--confirm", m.CONFIRM]), 2)
        self.assertEqual(json.loads(out.getvalue())["code"], "R4H_INDEPENDENT_INPUTS_MISSING")
        prepare.assert_not_called()
        execute.assert_not_called()

    def test_link_not_implemented_never_promotes_clean_preflight(self):
        m = self.m
        with patch.object(m, "hostname", return_value=m.HOST), patch.object(m.os, "geteuid", return_value=0), \
             patch.object(m, "collect_preflight", return_value=self.report()), \
             patch.object(m, "prepare") as prepare, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(m.main(["--repo", str(ROOT), "--confirm", m.CONFIRM]), 2)
        self.assertEqual(json.loads(out.getvalue())["code"], "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED")
        prepare.assert_not_called()

    def test_internal_child_flag_and_env_do_not_bypass_hold(self):
        m = self.m
        with patch.dict(os.environ, {"FOLIOSENTRY_R4H_ISOLATED": "1"}), \
             patch.object(m, "hostname", return_value=m.HOST), patch.object(m.os, "geteuid", return_value=0), \
             patch.object(m, "execute") as execute:
            with self.assertRaisesRegex(m.Hold, "R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED"):
                m.main(["--isolated-child", "--confirm", m.CONFIRM])
        execute.assert_not_called()

    def timer_fixture(self, *, wrong_target=False, job=False, due=2000):
        m = self.m
        def command(*args):
            if args[0] == "list-jobs":
                return SimpleNamespace(returncode=0, stdout="1 collect.service start running" if job else "", stderr="")
            unit = args[1]
            timer = unit in m.TIMER_UNITS
            data = {"Id": unit, "LoadState": "loaded", "ActiveState": "active" if timer else "inactive",
                    "SubState": "waiting" if timer else "dead", "UnitFileState": "enabled" if timer else "static",
                    "NextElapseUSecRealtime": str(due * 1000000) if timer else "",
                    "NextElapseRealtime": "", "Unit": (m.SERVICE_UNITS[m.TIMER_UNITS.index(unit)]
                                                       if timer and not wrong_target else "")}
            return SimpleNamespace(returncode=0, stdout="\n".join(k+"="+v for k,v in data.items()), stderr="")
        return command

    def test_timers_require_exact_mapping_and_margin_and_no_jobs(self):
        m = self.m
        with patch.object(m.time, "time", return_value=1000):
            for kwargs, hold in (({}, None), ({"wrong_target": True}, "R4H_TIMER_TARGET"),
                                 ({"job": True}, "R4H_SYSTEMD_JOBS"),
                                 ({"due": 1599}, "R4H_TIMER_MARGIN")):
                with self.subTest(kwargs=kwargs), patch.object(m, "_systemctl_user", side_effect=self.timer_fixture(**kwargs)):
                    facts, errors = m.observe_timers()
                    self.assertEqual(errors, [hold] if hold else [])
                    if not hold:
                        self.assertEqual(facts["margin"], 1000)
                        self.assertEqual(len(facts["units"]), 6)

    def test_human_timer_timestamp_uses_exact_date_not_relative(self):
        m = self.m
        self.assertEqual(m._timer_epoch("Thu 2026-12-31 00:00:00 UTC"), 1798675200)
        with self.assertRaisesRegex(m.Hold, "R4H_TIMER_NEXT_UNKNOWN"):
            m._timer_epoch("tomorrow")

    def test_catalog_count_without_exact_digest_is_hold(self):
        m = self.m
        rows = [["kind", str(i), None] for i in range(189)]
        expected = m.digest(m.encode(rows))
        with patch.object(m, "BASELINE_CATALOG_SHA", expected):
            self.assertEqual(m.baseline_catalog(rows)["catalog_sha256"], expected)
            with self.assertRaisesRegex(m.Hold, "R4H_CATALOG_BASELINE_ROWS"):
                m.baseline_catalog(rows[:-1])
            rows[-1][1] = "different"
            with self.assertRaisesRegex(m.Hold, "R4H_CATALOG_BASELINE_DIGEST"):
                m.baseline_catalog(rows)

    def test_candidate_original_manifest_not_root_runtime_digest(self):
        m = self.m
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            root.chmod(0o700)
            venv = root / "venv"; venv.mkdir(mode=0o700)
            data = venv / "empty.py"; data.write_bytes(b"")
            item = [m._journal_signature(data.lstat()), "file", m.digest(b"")]
            manifest = m.encode_journal({"empty.py": item})
            for name, content in (("run-start.json", b"{}"), ("result.json", b"{}"),
                                  ("candidate-manifest.json", manifest)):
                f = root / name; f.write_bytes(content); f.chmod(0o600)
            with patch.object(m, "OPERATOR_UID", os.geteuid()):
                self.assertEqual(m.verify_candidate(root, m.digest(manifest)), {"empty.py": item})
                data.write_bytes(b"changed")
                with self.assertRaisesRegex(m.Hold, "R4H_CANDIDATE_FILE_DRIFT"):
                    m.verify_candidate(root, m.digest(manifest))

    def test_candidate_symlink_cannot_escape(self):
        m = self.m
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve(); root.chmod(0o700)
            venv = root / "venv"; venv.mkdir(mode=0o700)
            link = venv / "link"; link.symlink_to("/etc/passwd")
            manifest = m.encode_journal({"link": [m._journal_signature(link.lstat()), "link",
                                                 m.digest(b"/etc/passwd")]})
            for name, content in (("run-start.json", b"{}"), ("result.json", b"{}"),
                                  ("candidate-manifest.json", manifest)):
                f = root / name; f.write_bytes(content); f.chmod(0o600)
            with patch.object(m, "OPERATOR_UID", os.geteuid()), self.assertRaisesRegex(m.Hold, "R4H_CANDIDATE_LINK"):
                m.verify_candidate(root, m.digest(manifest))

    def test_existing_stage_is_not_deleted(self):
        m = self.m
        with tempfile.TemporaryDirectory() as temp:
            tools = Path(temp).resolve(); stage = tools / "r4h-stage"; stage.mkdir()
            old = stage / "old-hold"; old.write_bytes(b"retained")
            with patch.object(m, "TOOLS", tools), patch.object(m, "HOST_STAGE", stage):
                with self.assertRaisesRegex(m.Hold, "R4H_STAGE_ALREADY_EXISTS"):
                    m.stage_host_inputs(ROOT)
            self.assertEqual(old.read_bytes(), b"retained")

    def test_local_image_check_is_inspect_only_and_not_pg_ready(self):
        m = self.m
        q = SimpleNamespace(returncode=0, stdout=m.DB_IMAGE+"\n", stderr="")
        with patch.object(m, "hostname", return_value=m.HOST), patch.object(m, "PG_BIN_CANDIDATES", ()), \
             patch.object(m.subprocess, "run", return_value=q) as call:
            facts, holds = m.observe_pg17()
        self.assertTrue(facts["local_image_present"])
        self.assertIn("R4H_DOCKER_PG17_NAMESPACE_LINK_NOT_IMPLEMENTED", holds)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[0][-4:], ["inspect", "--format", "{{.Id}}", m.DB_IMAGE])

    def test_lock_contention_does_not_create_or_mutate_locks(self):
        m = self.m
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve(); root.chmod(0o700)
            lock = root / "lock"; lock.write_bytes(b"existing"); lock.chmod(0o600)
            before = m._journal_signature(lock.lstat())
            with lock.open("rb") as owner:
                fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(m, "LOCKS", (lock,)), patch.object(m, "OPERATOR_UID", os.geteuid()):
                    with self.assertRaises(BlockingIOError):
                        with m.operating_locks():
                            self.fail("contended lock acquired")
            self.assertEqual(m._journal_signature(lock.lstat()), before)

    def test_archive_closure_checks_existing_engine_not_file_presence(self):
        m = self.m
        with patch.object(m.subprocess, "run", return_value=SimpleNamespace(returncode=1)) as run:
            self.assertFalse(m.prior_closure_present("a"*64))
        argv = run.call_args.args[0]
        self.assertIn("-I", argv)
        self.assertTrue(any("v._prior_complete" in arg for arg in argv))
        self.assertEqual(argv[-1], "a"*64)




class FixedPeerAuthenticationContract(unittest.TestCase):
    """Source-level reproduction against #114; no DB or network connection."""

    def test_reviewed_seven_rule_hba_requires_scram_for_both_private_peers(self):
        from ipaddress import ip_address, ip_network
        with patch.object(sys, "path", [str(ROOT / "backend"), *sys.path]):
            from app import md08_f5d_transition as tx, md08_f5f_prepare as prep
            from app import md08_f5n_r4g_checker as checker

        # Representative exact seven-rule structure from the fixed bootstrap
        # contract. This is not a substitute for original production bytes.
        hba = b"".join(
            f"local {db} all trust\n"
            f"host {db} all 127.0.0.1/32 trust\n"
            f"host {db} all ::1/128 trust\n".encode()
            for db in ("all", "replication")
        ) + b"host all all all scram-sha-256\n"
        before = tx.Config(hba, b"ssl = off\n")
        review = {"source": "10.88.0.2", "db_ip": "10.88.0.1",
                  "clients": {"backend": {"address": "10.88.0.3"}}}
        addresses = (tx.private_address(review["source"]), checker._comparison(review))
        self.assertNotEqual(*addresses)
        for address in ("127.0.0.1", "::1"):
            with self.assertRaises((tx.Hold, ValueError)):
                tx.private_address(address)
        plan = tx.Plan(before, review["source"], load().digest(hba), "a"*64, "b"*64)
        candidate = prep.bootstrap(plan)["after"]

        def first_method(config, address):
            # Only the exact reviewed HBA subset, plain TCP, folio DB/user.
            # Postgres selects the first matching row; local/hostssl,
            # replication-only, and MD08 role-only rules cannot match.
            for row in tx.hba_rows(config.hba):
                if row[0] != b"host" or row[1] not in (b"all", b"folio"):
                    continue
                if row[2] not in (b"all", b"folio"):
                    continue
                if row[3] == b"all" or ip_address(address) in ip_network(row[3].decode()):
                    return row[4]
            self.fail("No matching reviewed HBA rule")

        for phase, config in (("baseline", before), ("forward", candidate), ("inverse", before)):
            for address in addresses:
                with self.subTest(phase=phase, address=address):
                    self.assertEqual(first_method(config, address), b"scram-sha-256")

    def test_fixed_peer_connector_disallows_password_sources_and_launcher_holds(self):
        peer_source = (APP / "md08_f5n_r4g_lab_peer.py").read_text()
        tree = ast.parse(peer_source)
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                        and n.name == "serve_phase_peer")
        calls = [n for n in ast.walk(function) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute) and n.func.attr == "connect"
                 and isinstance(n.func.value, ast.Name) and n.func.value.id == "psycopg"]
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call.args, [])
        kwargs = {kw.arg: kw.value for kw in call.keywords}
        self.assertNotIn(None, kwargs)  # no hidden **kwargs credential source
        self.assertNotIn("password", kwargs)
        self.assertNotIn("service", kwargs)
        self.assertEqual(ast.literal_eval(kwargs["passfile"]), "/dev/null")
        self.assertEqual(ast.literal_eval(kwargs["user"]), "folio")
        self.assertEqual(ast.literal_eval(kwargs["sslmode"]), "disable")
        runtime = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                       and n.name == "_peer_runtime")
        self.assertIn('not any(k.startswith("PG") for k in os.environ)',
                      ast.get_source_segment(peer_source, runtime))
        module = load()
        facts, holds = module.observe_merged_conflicts()
        self.assertEqual(holds, ["R4H_FIXED_PEER_SCRAM_CREDENTIAL_UNAVAILABLE"])
        self.assertFalse(module.REAL_PROVISIONING_LINKED)
        self.assertEqual(facts["fixed_peer_authentication"]["actual_pg_connection_attempts"], 0)

if __name__ == "__main__":
    unittest.main()

