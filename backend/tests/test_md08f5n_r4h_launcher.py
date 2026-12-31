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
        q = SimpleNamespace(returncode=0, stdout=json.dumps({
            "Id":m.DB_IMAGE,"Os":"linux","Architecture":"amd64","Size":100000000,
            "Config":{"Volumes":{"/var/lib/postgresql/data":{}}}}), stderr="")
        with patch.object(m, "hostname", return_value=m.HOST), patch.object(m, "PG_BIN_CANDIDATES", ()), \
             patch.object(m.os,"uname",return_value=SimpleNamespace(machine="x86_64")), \
             patch.object(m.subprocess, "run", return_value=q) as call:
            facts, holds = m.observe_pg17()
        self.assertTrue(facts["local_image_present"])
        self.assertEqual(facts["source"],"r4a_image")
        self.assertFalse(facts["actual_execution_verified"])
        self.assertEqual(holds,[])
        self.assertFalse(m.REAL_PROVISIONING_LINKED)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[0][-4:], ["inspect", "--format", "{{json .}}", m.DB_IMAGE])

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

    def test_fixed_peer_connector_uses_only_run_scoped_password_and_launcher_holds(self):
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
        self.assertEqual(ast.unparse(kwargs["password"]), "password")
        self.assertNotIn("service", kwargs)
        self.assertEqual(ast.literal_eval(kwargs["passfile"]), "/dev/null")
        self.assertEqual(ast.literal_eval(kwargs["user"]), "folio")
        self.assertEqual(ast.literal_eval(kwargs["sslmode"]), "disable")
        runtime = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                       and n.name == "_peer_runtime")
        self.assertIn('not any(k.startswith("PG") for k in os.environ)',
                      ast.get_source_segment(peer_source, runtime))
        module = load()
        facts, holds = module.observe_merged_conflicts(ROOT)
        self.assertEqual(holds, [])
        self.assertEqual(facts["fixed_peer_authentication"]["status"],
                         "CONNECTOR_SOURCE_PINNED_NOT_EXECUTED")
        self.assertFalse(module.REAL_PROVISIONING_LINKED)
        self.assertEqual(facts["fixed_peer_authentication"]["actual_pg_connection_attempts"], 0)


class ReviewedAppSourcePins(unittest.TestCase):
    """D01: actual candidate file bytes with a fixed reviewed Git tree."""
    def setUp(self):
        self.mod = load()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.deadline = "backend/app/md08_f5n_deadline.py"
        self.peer = "backend/app/md08_f5n_r4g_lab_peer.py"
        self.other = "backend/app/md08_f5n_r4g_validation.py"
        self.base = {
            self.deadline: "adedb5fd71f2de4963dc1971b433eb16bb604a29",
            self.peer: "59a251e991d5e67d78c6783f21471c923e9b5a73",
            self.other: "517cf4a36e1b2c677579bfb61d0357c192db971a",
        }
        self.candidate = {
            self.deadline: "807910d2f5d12c27219f3899f97007877cf3f50e",
            self.peer: "22f301325f33c2edfc670e85e37dc6482338aee7",
            self.other: self.base[self.other],
        }
        for path in self.base:
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / path).read_bytes())

    def observe(self):
        m = self.mod
        def git(args, **kwargs):
            self.assertEqual(args[:5], ["/usr/bin/git", "-c",
                             "safe.directory=" + str(self.repo), "-C", str(self.repo)])
            commands = args[5:]
            if commands == ["rev-parse", "HEAD"]:
                raw = b"8558206537420a25b32ddf2847ac6449ddb6a9eb\n"
            elif commands == ["merge-base", "8558206537420a25b32ddf2847ac6449ddb6a9eb", m.REVIEWED_MAIN]:
                raw = (m.REVIEWED_MAIN + "\n").encode()
            elif commands == ["ls-tree", "-rz", m.REVIEWED_MAIN, "--", "backend/app"]:
                raw = b"".join(f"100644 blob {sha}\t{path}\0".encode()
                               for path, sha in sorted(self.base.items()))
            else:
                self.fail(f"Unexpected Git command: {commands}")
            return SimpleNamespace(returncode=0, stdout=raw, stderr=b"")
        with patch.object(m, "hostname", return_value=m.HOST), \
                patch.object(m.subprocess, "run", side_effect=git):
            return m.observe_repo(self.repo)

    def test_exact_approved_deadline_and_peer_blobs_pass(self):
        facts, holds = self.observe()
        self.assertEqual(holds, [])
        self.assertEqual(facts["app_blobs_verified"], 3)
        self.assertEqual(facts["app_tree_sha256"], self.mod.digest(self.mod.encode(self.candidate)))
        self.assertFalse(self.mod.REAL_PROVISIONING_LINKED)

    def test_deadline_baseline_pin_cannot_be_replaced_by_candidate(self):
        self.base[self.deadline] = self.candidate[self.deadline]
        facts, holds = self.observe()
        self.assertEqual(holds, ["R4H_REVIEWED_SOURCE_NOT_VERIFIED"])
        self.assertNotIn("app_tree_sha256", facts)

    def test_any_unapproved_candidate_blob_drift_holds(self):
        for path in (self.deadline, self.peer, self.other):
            with self.subTest(path=path):
                target = self.repo / path
                raw = target.read_bytes()
                try:
                    target.write_bytes(raw + b"\n# unapproved drift\n")
                    facts, holds = self.observe()
                    self.assertEqual(holds, ["R4H_REVIEWED_SOURCE_NOT_VERIFIED"])
                    self.assertNotIn("app_tree_sha256", facts)
                finally:
                    target.write_bytes(raw)


class RunScopedLabScram(unittest.TestCase):
    def setUp(self):
        from app import md08_f5n_r4g_lab_peer as peer
        from app import md08_f5n_r4g_validation as validation
        self.peer, self.validation = peer, validation
        self.run = {"run": "a"*64}
        self.review = {"approval": None, "db_ip": "10.88.0.1"}
        self.row = {"address": "10.88.0.2"}

    def test_unix_socket_still_has_no_password(self):
        with patch.object(self.validation, "LAB_EXECUTION_READY", True), \
                patch.object(self.peer.os, "geteuid", return_value=0):
            self.assertIsNone(self.peer._lab_scram_password(
                self.run, "backend", {"address": None}, self.review))

    def test_disabled_lab_production_approval_and_public_address_fail_closed(self):
        for enabled, approval, address in (
                (False, None, "10.88.0.2"),
                (True, "a"*64, "10.88.0.2"),
                (True, None, "1.1.1.1")):
            with self.subTest(enabled=enabled, approval=approval, address=address), \
                    patch.object(self.validation, "LAB_EXECUTION_READY", enabled), \
                    patch.object(self.peer.os, "geteuid", return_value=0):
                with self.assertRaises(Exception):
                    self.peer._lab_scram_password(self.run, "relay", {"address": address},
                                        {**self.review, "approval": approval})

    def test_exact_run_file_owner_mode_format_and_identity(self):
        import stat
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); root.chmod(0o700)
            path=root/("peer-scram-"+self.run["run"]+".secret")
            path.write_bytes(b"b"*64+b"\n");path.chmod(0o600)
            real_lstat=Path.lstat
            # Simulate UID0 only; retain all actual inode/type/mode checks.
            def lstat(p):
                st=real_lstat(p)
                names=("st_dev","st_ino","st_mode","st_nlink","st_size",
                       "st_uid","st_gid","st_mtime_ns","st_ctime_ns")
                return SimpleNamespace(**{n:0 if n=="st_uid" else getattr(st,n) for n in names})
            with ExitStack() as stack:
                stack.enter_context(patch.object(self.validation,"LAB_EXECUTION_READY",True))
                stack.enter_context(patch.object(self.validation,"ROOT",root))
                stack.enter_context(patch.object(self.peer.os,"geteuid",return_value=0))
                stack.enter_context(patch.object(Path,"lstat",lstat))
                stack.enter_context(patch.object(self.validation,"_read",side_effect=lambda p,c:p.read_bytes()))
                self.assertEqual(self.peer._lab_scram_password(
                    self.run,"relay",self.row,self.review),"b"*64)
                with self.assertRaises(Exception):
                    self.peer._lab_scram_password({"run":"c"*64},"relay",self.row,self.review)
                path.chmod(0o644)
                with self.assertRaises(Exception):
                    self.peer._lab_scram_password(self.run,"relay",self.row,self.review)
                path.chmod(0o600);path.write_bytes(b"Z"*64+b"\n")
                with self.assertRaises(Exception):
                    self.peer._lab_scram_password(self.run,"relay",self.row,self.review)
                path.unlink();path.symlink_to("/dev/null")
                with self.assertRaises(Exception):
                    self.peer._lab_scram_password(self.run,"relay",self.row,self.review)

    def test_synthetic_credential_sql_stdin_only_and_exclusive_file(self):
        m=load()
        completed=SimpleNamespace(returncode=0,stderr=b"",stdout=b"t\n")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(m,"ENGINE_ROOT",Path(tmp)), \
                patch.object(m,"_isolated_lab_guard"), \
                patch.object(m,"lab_psql",return_value=completed) as sql, \
                patch.object(m,"_lab_exclusive_bytes") as write, \
                patch.object(m,"_path_identity",return_value=(1,2)):
            self.assertEqual(m.provision_peer_scram({},self.run["run"]),(1,2))
            self.assertEqual(sql.call_count,2)
            secret=write.call_args.args[1]
            self.assertRegex(secret,rb"^[a-f0-9]{64}\n$")
            self.assertIn(secret.strip(),sql.call_args_list[0].args[2])
            self.assertNotIn(secret.strip(),sql.call_args_list[1].args[2])
            self.assertEqual(write.call_args.args[0].name,"peer-scram-"+self.run["run"]+".secret")
            self.assertNotIn(secret.strip(),repr(write.call_args.kwargs).encode())

    def test_scram_set_failure_never_publishes_file(self):
        m=load()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(m,"ENGINE_ROOT",Path(tmp)), \
                patch.object(m,"_isolated_lab_guard"), \
                patch.object(m,"lab_psql",return_value=SimpleNamespace(
                    returncode=1,stderr=b"failure",stdout=b"")) as sql, \
                patch.object(m,"_lab_exclusive_bytes") as write:
            with self.assertRaisesRegex(m.Hold,"R4H_LAB_SCRAM_SET"):
                m.provision_peer_scram({},self.run["run"])
            sql.assert_called_once()
            write.assert_not_called()

    def test_fixed_peer_delta_pin_and_other_source_drift_hold(self):
        m=load()
        self.assertEqual(m.observe_merged_conflicts(ROOT)[1],[])
        with tempfile.TemporaryDirectory() as tmp:
            peer=Path(tmp)/m.LAB_PEER_PATH
            peer.parent.mkdir(parents=True);peer.write_text("changed")
            self.assertEqual(m.observe_merged_conflicts(Path(tmp))[1],[m.FIXED_PEER_AUTH_HOLD])


class LabR2LinkBoundary(unittest.TestCase):
    def test_no_engine_archive_if_owned_process_missing(self):
        from unittest.mock import Mock
        m=load()
        postmaster=Mock();postmaster.pid=10;postmaster.poll.return_value=None
        engine=Mock();engine.pid=11
        owner=Mock();owner.pid=12
        with patch.object(m,"_isolated_lab_guard"), \
                patch.object(m,"OWNED",{"pids":[postmaster,engine,owner]}), \
                patch.object(m,"_engine_modules") as modules:
            with self.assertRaisesRegex(m.Hold,"R4H_CLOSURE_PROCESS_OWNERSHIP"):
                m.publish_independent_closure({},"a"*64,postmaster,[engine],{})
            modules.assert_not_called()

    def test_failed_child_exit_cannot_publish_archive(self):
        from unittest.mock import Mock
        m=load()
        postmaster=Mock();postmaster.pid=10;postmaster.poll.return_value=None
        engine=Mock();engine.pid=11;engine.wait.return_value=1
        with patch.object(m,"_isolated_lab_guard"), \
                patch.object(m,"OWNED",{"pids":[postmaster,engine]}), \
                patch.object(m,"_engine_modules") as modules:
            with self.assertRaisesRegex(m.Hold,"R4H_CLOSURE_PROCESS_REMAINS"):
                m.publish_independent_closure({},"a"*64,postmaster,[engine],{})
            modules.assert_not_called()

    def test_unverified_hba_or_tls_cannot_start_lab(self):
        m=load()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/"inbox").mkdir()
            (root/"inbox"/"pg_hba.conf").write_bytes(b"host all all all trust\n")
            (root/"inbox"/"md08-tls.conf").write_bytes(b"ssl = off\n")
            with patch.object(m,"STAGE",root):
                with self.assertRaisesRegex(m.Hold,"R4H_LAB_BASELINE_CONFIG_PIN"):
                    m._baseline_config_bytes()

    def test_static_review_cannot_be_used_as_live_authority(self):
        m=load()
        with self.assertRaisesRegex(m.Hold,"R4H_DYNAMIC_REVIEW_ROLE_PUBLICATION_REQUIRED"):
            m.copy_independent_inputs()

class LauncherRehearsalConnections(unittest.TestCase):
    def setUp(self):
        self.m=load()

    def toc(self):
        return (b";     dbname: folio\n"
                b"1; 1262 1 DATABASE - folio folio\n"
                b"2; 0 0 ACL - DATABASE folio folio\n"
                b"3; 2615 2 SCHEMA - public pg_database_owner\n"
                b"4; 1259 3 TABLE public price_bar folio\n")

    def test_reuses_r4a_split_toc_and_preserves_entries(self):
        plan=self.m.split_restore_toc(self.toc())
        self.assertEqual((plan["database_count"],plan["schema_count"]), (2,2))
        self.assertIn(b"DATABASE - folio folio",plan["database"])
        self.assertIn(b"SCHEMA - public pg_database_owner",plan["schema"])

    def test_toc_rejects_data_foreign_database_duplicate_and_missing_public(self):
        m=self.m
        for raw in (self.toc()+b"5; 0 3 TABLE DATA public price_bar folio\n",
                    self.toc().replace(b"DATABASE - folio folio",b"DATABASE - other folio"),
                    self.toc().replace(b"4; 1259",b"3; 1259"),
                    self.toc().replace(b"SCHEMA - public",b"SCHEMA - other")):
            with self.subTest(raw=raw),self.assertRaises(m.Hold):
                m.split_restore_toc(raw)

    def test_reused_acl_plan_refuses_non_acl_or_unknown_principal(self):
        m=self.m
        def snap(acl,rls=False):
            return {"rows":[["relation","public.price_bar",json.dumps(["folio",acl,rls])]],
                    "relations":[["public.price_bar","r","folio"]],"database_owner":"folio"}
        desired=snap(["folio=arwdDxt/folio"])
        self.assertEqual(len(m.catalog_repair_plan(desired,snap(None))),1)
        for other in (snap(None,True),snap(["stranger=r/folio"])):
            with self.assertRaises(m.Hold):
                m.catalog_repair_plan(desired,other)

    def timer(self):
        m=self.m
        facts={"checked":1000,"due":2000,"margin":1000,"units":{}}
        for name in (*m.TIMER_UNITS,*m.SERVICE_UNITS):
            timer=name in m.TIMER_UNITS
            facts["units"][name]={k:"" for k in m.SHOW_PROPERTIES}
            facts["units"][name].update(Id=name,ActiveState="active" if timer else "inactive",
                SubState="waiting" if timer else "dead",NextElapseUSecRealtime="2000000000" if timer else "")
        return facts

    def test_exact_timer_and_stale_fractional_boundary(self):
        m=self.m; facts=self.timer()
        self.assertEqual(m.fresh_timer_material(facts,1000.4),facts)
        for clock in (999.9,1005.1,1400.1):
            with self.assertRaises(m.Hold):m.fresh_timer_material(facts,clock)
        facts["margin"]=999
        with self.assertRaises(m.Hold):m.fresh_timer_material(facts,1000.)

    def test_timer_live_service_and_due_mismatch_hold(self):
        m=self.m; facts=self.timer()
        facts["units"][m.SERVICE_UNITS[0]]["ActiveState"]="active"
        with self.assertRaises(m.Hold):m.fresh_timer_material(facts,1000.)
        facts=self.timer()
        facts["units"][m.TIMER_UNITS[0]]["NextElapseUSecRealtime"]="1999000000"
        with self.assertRaises(m.Hold):m.fresh_timer_material(facts,1000.)

    def export(self):
        m=self.m; import base64
        raw=b"complete"
        capture=b"capture"
        run="a"*64
        return {"run":run,"original_archive_sha256":"b"*64,
                "closure":{"run":run,"archive_sha":"b"*64,"complete_sha":m.digest(raw)},
                "files":{name:{"sha256":m.digest(value),"base64":base64.b64encode(value).decode()}
                         for name,value in (("validation-complete.json",raw),("validation-capture.json",capture))}}

    def test_archive_copy_retains_exact_bytes_no_overwrite_or_inode_claim(self):
        m=self.m
        with tempfile.TemporaryDirectory() as td,patch.object(m,"EVIDENCE",Path(td)):
            root=Path(td)/"new";root.mkdir()
            value=self.export()
            self.assertEqual(m.retain_archives(root,[value]),1)
            self.assertEqual((root/("archive-"+"a"*64)/"validation-complete.json").read_bytes(),b"complete")
            record=json.loads((root/("archive-copy-"+"a"*64+".json")).read_text())
            self.assertFalse(record["copy_preserves_original_inode"])
            with self.assertRaises(FileExistsError):m.retain_archives(root,[value])

    def test_archive_copy_bad_hash_and_traversal_no_directory(self):
        m=self.m
        for kind in ("hash","path","hold"):
            with tempfile.TemporaryDirectory() as td,patch.object(m,"EVIDENCE",Path(td)):
                root=Path(td)/"new";root.mkdir();item=self.export()
                if kind=="hash":item["files"]["validation-capture.json"]["sha256"]="c"*64
                elif kind=="path":item["files"]["../escape"]=item["files"]["validation-capture.json"]
                else:item["files"]["validation-hold.json"]=item["files"]["validation-capture.json"]
                with self.assertRaises(m.Hold):m.retain_archives(root,[item])
                self.assertEqual(list(root.iterdir()),[])

    def test_host_channel_actual_local_ipc_only_locked_timer_and_archive(self):
        import socket,threading,struct
        m=self.m; facts=self.timer(); errors=[];retained=[]
        a,b=socket.socketpair()
        with tempfile.TemporaryDirectory() as td,patch.object(m,"EVIDENCE",Path(td)),patch.object(m.time,"time",return_value=1000):
            root=Path(td)/"new";root.mkdir()
            def server():
                try:m.serve_host_timers(a,lambda:facts,root,retained)
                except Exception as exc:errors.append(str(exc))
            t=threading.Thread(target=server);t.start()
            try:
                b.sendall(b"T")
                with b.makefile("rb") as stream:self.assertEqual(json.loads(stream.readline()),facts)
                raw=m.encode(self.export());b.sendall(b"A"+struct.pack("!I",len(raw))+raw)
                self.assertEqual(b.recv(1),b"R")
            finally:b.close();t.join(5)
            self.assertFalse(t.is_alive());self.assertEqual(errors,[])
            self.assertEqual(retained,["a"*64])

    def run_fake_pipeline(self,failure=None,source="native"):
        # OS/DB boundaries mocked; use actual launcher sequencing, no fake PASS
        # in production code and no real PG17, Docker or namespaces.
        from contextlib import ExitStack
        m=self.m;seen=[];attempts=[];exports=[]
        host={k:k+":[1]" for k in m.NAMESPACES}
        local={k:k+":[2]" for k in m.NAMESPACES}
        def start(pg,baseline):
            seen.append("start");return object()
        def restore(pg,archive,expected):
            seen.append("restore");return {"schema":"receipt"}
        def execute(pg,postmaster,scenario,*args):
            seen.append(scenario)
            if scenario==failure:raise m.Hold("INJECTED_ENGINE_HOLD")
            return {"scenario":scenario,"run":scenario},{"scenario":scenario}
        def relay(export):seen.append("archive:"+export["scenario"])
        def retire(pg,postmaster,run,dirs):seen.append("retire:"+run)
        replacements={"REAL_PROVISIONING_LINKED":True,"_namespaces":lambda:local,"install_identity_maps":lambda:None,
            "capture_rehearsal_inputs":lambda:(b"archive",{},(b"hba",b"tls")),
             "stage_host_inputs":lambda repo:None,"isolate_mounts":lambda pg:None,"isolate_network":lambda:{},
            "export_pg17_image":lambda pg:seen.append("image-export"),
            "attach_pg17_image":lambda pg:(seen.append("image-attach") or {}),
            "stage_lab_md06":lambda:{},"stage_lab_runtime":lambda repo:None,"stage_lab_certificate":lambda:"pin",
            "pg17_versions":lambda prefix:{}, "request_fresh_host_timers":lambda:{},
            "start_dedicated_pg17":start,"_path_identity":lambda path:("owned",),"apply_rehearsal_schema":restore,
            "execute_lab_scenario":execute,"relay_archive_to_host":relay,"retire_scenario":retire}
        with ExitStack() as stack:
            for key,value in replacements.items():stack.enter_context(patch.object(m,key,value))
            stack.enter_context(patch.object(m.os,"getpid",return_value=1))
            stack.enter_context(patch.dict(m.os.environ,{"FOLIOSENTRY_R4H_ISOLATED":"1"}))
            if failure:
                with self.assertRaisesRegex(m.Hold,"INJECTED_ENGINE_HOLD"):
                    m.provision_and_execute(ROOT,{"observations":{"pg17":{"source":source,"native_versions":{}}}},host,attempts,exports)
            else:
                result=m.provision_and_execute(ROOT,{"observations":{"pg17":{"source":source,"native_versions":{}}}},host,attempts,exports)
                self.assertEqual(result["status"],"PASS")
        return seen,attempts,exports

    def test_three_scenarios_sequential_restore_archive_then_retire(self):
        seen,attempts,exports=self.run_fake_pipeline()
        expected=[]
        for scenario in self.m.SCENARIOS:expected.extend(["start","restore",scenario,"archive:"+scenario,"retire:"+scenario])
        self.assertEqual(seen,expected)
        self.assertEqual(attempts,list(self.m.SCENARIOS))
        self.assertEqual(exports,list(self.m.SCENARIOS))

    def test_failure_stops_later_scenario_preserves_prior_archive(self):
        m=self.m
        seen,attempts,exports=self.run_fake_pipeline(m.SCENARIOS[1])
        self.assertEqual(attempts,list(m.SCENARIOS[:2]))
        self.assertEqual(exports,[m.SCENARIOS[0]])
        self.assertNotIn(m.SCENARIOS[2],seen)

    def test_three_scenarios_reuse_one_image_runtime(self):
        seen,attempts,exports=self.run_fake_pipeline(source="r4a_image")
        self.assertEqual(seen[:2],["image-export","image-attach"])
        self.assertEqual(seen.count("image-export"),1)
        self.assertEqual(seen.count("image-attach"),1)
        self.assertEqual(attempts,list(self.m.SCENARIOS))
        self.assertEqual(exports,list(self.m.SCENARIOS))



class LauncherPG17Image(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m=load()

    def image(self, **delta):
        return {"Id":self.m.DB_IMAGE,"Os":"linux","Architecture":"amd64",
                "Size":100000000,"Config":{"Volumes":{"/var/lib/postgresql/data":{}}},**delta}

    def test_image_metadata_rejects_wrong_id_architecture_and_volume(self):
        m=self.m
        for delta in ({"Id":"sha256:"+"0"*64},{"Architecture":"arm64"},
                      {"Config":{"Volumes":{"/home/ramza":{}}}},
                      {"Size":m.PG_IMAGE_LIMIT+1}):
            with self.subTest(delta=delta),patch.object(m.os,"uname",return_value=SimpleNamespace(machine="x86_64")),                  patch.object(m.subprocess,"run",return_value=SimpleNamespace(
                    returncode=0,stderr="",stdout=json.dumps(self.image(**delta)))),                  self.assertRaises(m.Hold):
                m.inspect_pg17_image()

    def test_native_priority_all_four_same_release_without_docker_start(self):
        m=self.m
        with tempfile.TemporaryDirectory() as t:
            base=Path(t)
            for name in m.PG_PROGRAMS:
                (base/name).write_text("fixture");(base/name).chmod(0o755)
            def run(args,**kw):
                self.assertEqual(args[-1],"--version")
                return SimpleNamespace(returncode=0,stderr="",stdout=f"{Path(args[0]).name} (PostgreSQL) 17.7\n")
            with patch.object(m,"hostname",return_value=m.HOST),                  patch.object(m,"PG_BIN_CANDIDATES",(base,)),                  patch.object(m,"inspect_pg17_image",return_value={"id":m.DB_IMAGE}),                  patch.object(m.subprocess,"run",side_effect=run) as call:
                facts,holds=m.observe_pg17()
            self.assertEqual(facts["source"],"native")
            self.assertEqual(set(facts["native_versions"].values()),{"17.7"})
            self.assertEqual(call.call_count,4);self.assertEqual(holds,[])
            self.assertFalse(facts["actual_execution_verified"])

    def test_native_mixed_patch_release_refused(self):
        m=self.m
        def run(args,**kw):
            return SimpleNamespace(returncode=0,stderr="",stdout=(
                args[0]+" (PostgreSQL) "+("17.8" if args[0]=="psql" else "17.7")+"\n"))
        with patch.object(m.subprocess,"run",side_effect=run),              self.assertRaisesRegex(m.Hold,"R4H_PG17_VERSION_MISMATCH"):
            m.pg17_versions(lambda name:[name])

    def test_fixed_image_command_server_and_client_uid_not_host_binary(self):
        m=self.m
        pg={"source":"r4a_image",**{name:m.PG_IMAGE_BIN+"/"+name for name in m.PG_PROGRAMS}}
        with tempfile.TemporaryDirectory() as t,              patch.object(m,"PG_IMAGE_ROOT",Path(t)),patch.object(m,"_isolated_lab_guard"),              patch.object(m.os,"statvfs",return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            for name in m.PG_PROGRAMS:
                server=name in ("postgres","initdb")
                command=m.pg_command(pg,name,server=server)
                self.assertEqual(command[-2:],["70" if server else "0",pg[name]])
                self.assertEqual(command[:4],[sys.executable,"-I","-B","-c"])
            with self.assertRaises(m.Hold):
                m.pg_command({**pg,"postgres":"/usr/bin/evil"},"postgres",server=True)
            with self.assertRaises(m.Hold):
                m.pg_command(pg,"postgres",server=False)
            with patch.object(m.os,"statvfs",return_value=SimpleNamespace(f_flag=0)),                  self.assertRaises(m.Hold):
                m.pg_command(pg,"psql")

    def make_tar(self,source,entry,kind="regular",link=""):
        import tarfile
        with tarfile.open(source,"w") as f:
            item=tarfile.TarInfo(entry)
            if kind=="regular":
                raw=b"verified image fixture";item.size=len(raw);f.addfile(item,io.BytesIO(raw))
            else:
                item.type=tarfile.SYMTYPE if kind=="symlink" else tarfile.CHRTYPE
                item.linkname=link;f.addfile(item)
        source.chmod(0o600)

    def test_rootfs_safe_extract_valid_and_escape_rejected(self):
        import tarfile
        m=self.m
        with tempfile.TemporaryDirectory() as t:
            t=Path(t);source=t/"image.tar";root=t/"root";root.mkdir()
            self.make_tar(source,"usr/local/bin/postgres")
            with tarfile.open(source) as archive:
                m._extract_image_archive(archive,root)
            self.assertEqual((root/"usr/local/bin/postgres").read_bytes(),b"verified image fixture")
            for i,(entry,kind,link) in enumerate((("../outside","regular",""),("device","device",""),
                                    ("escape","symlink","../../outside"))):
                target=t/("rejected"+str(i));target.mkdir()
                self.make_tar(source,entry,kind,link)
                with tarfile.open(source) as archive,self.assertRaises((m.Hold,tarfile.TarError)):
                    m._extract_image_archive(archive,target)
            self.assertFalse((t/"outside").exists())

    def test_export_never_starts_and_removes_only_verified_helper(self):
        m=self.m;cid="c"*64;seen=[]
        def fake(args,**kwargs):
            seen.append(args)
            if args[0]=="create":
                self.assertIn("--pull=never",args)
                self.assertEqual(args[-2:],["/bin/false",m.DB_IMAGE])
                self.assertNotIn("--volume",args)
                return SimpleNamespace(returncode=0,stdout=(cid+"\n").encode(),stderr=b"")
            if args[0]=="export":
                self.assertEqual(args,["export",cid])
                os.write(kwargs["stdout"],b"fixture tar")
                return SimpleNamespace(returncode=0,stderr=b"")
            if args[:2]==["container","rm"]:
                self.assertEqual(args,["container","rm",cid])
                return SimpleNamespace(returncode=0,stdout=(cid+"\n").encode(),stderr=b"")
            self.assertEqual(args[:2],["container","ls"])
            return SimpleNamespace(returncode=0,stdout=b"",stderr=b"")
        with tempfile.TemporaryDirectory() as t,patch.object(m,"HOST_STAGE",Path(t)), \
             patch.object(m,"_image_export_scope"),patch.object(m,"write_once"),patch.object(m,"inspect_pg17_image",return_value={"id":m.DB_IMAGE}), \
             patch.object(m,"_image_docker",side_effect=fake),patch.object(m,"_image_helper_identity",return_value={}) as identity:
            m.export_pg17_image({"source":"r4a_image","image":{"id":m.DB_IMAGE}})
            self.assertEqual((Path(t)/m.PG_IMAGE_TAR).read_bytes(),b"fixture tar")
            self.assertEqual(identity.call_count,3)
        self.assertEqual([r[0] for r in seen],["create","export","container","container"])

    def test_owner_identity_rejects_running_foreign_or_volume(self):
        import copy
        m=self.m;cid="c"*64;nonce="n";name="own"
        row={"Id":cid,"Name":"/"+name,"Image":m.DB_IMAGE,"RestartCount":0,
             "Config":{"Image":m.DB_IMAGE,"Labels":{m.PG_IMAGE_LABEL:nonce},
                       "User":"70:70","Entrypoint":["/bin/false"]},
             "State":{"Status":"created","Running":False,"Pid":0},
             "HostConfig":{"NetworkMode":"none","ReadonlyRootfs":True,"Privileged":False,
                           "CapDrop":["ALL"],"SecurityOpt":["no-new-privileges"],"Tmpfs":m.PG_IMAGE_TMPFS,
                           "Memory":768*1048576,"PidsLimit":80,"NanoCpus":1000000000,
                           "RestartPolicy":{"Name":"no"}},
             "Mounts":[],"NetworkSettings":{"Networks":{"none":{}}}}
        def check(value):
            with patch.object(m,"_image_docker",return_value=SimpleNamespace(
                        returncode=0,stderr=b"",stdout=json.dumps([value]).encode())):
                return m._image_helper_identity(cid,name,nonce)
        self.assertEqual(check(row),row)
        for field,key,value in (("State","Running",True),("Config","Labels",{m.PG_IMAGE_LABEL:"other"}),
                                ("HostConfig","Mounts",[{"Type":"bind","Source":"/home/ramza"}])):
            changed=copy.deepcopy(row);changed[field][key]=value
            with self.subTest(field=field,key=key),self.assertRaisesRegex(m.Hold,"R4H_IMAGE_HELPER_IDENTITY"):
                check(changed)


    def test_unverified_helper_not_removed_or_exported(self):
        m=self.m;cid="c"*64
        q=SimpleNamespace(returncode=0,stdout=(cid+"\n").encode(),stderr=b"")
        with tempfile.TemporaryDirectory() as t,patch.object(m,"HOST_STAGE",Path(t)), \
             patch.object(m,"_image_export_scope"),patch.object(m,"write_once"),patch.object(m,"inspect_pg17_image",return_value={"id":m.DB_IMAGE}), \
             patch.object(m,"_image_docker",return_value=q) as command, \
             patch.object(m,"_image_helper_identity",side_effect=m.Hold("R4H_IMAGE_HELPER_IDENTITY")):
            with self.assertRaisesRegex(m.Hold,"R4H_IMAGE_HELPER_IDENTITY"):
                m.export_pg17_image({"source":"r4a_image","image":{"id":m.DB_IMAGE}})
            self.assertEqual(command.call_count,1)
            self.assertFalse((Path(t)/m.PG_IMAGE_TAR).exists())


if __name__ == "__main__":
    unittest.main()
