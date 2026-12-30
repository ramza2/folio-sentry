"""Focused offline checks for the R4H MiniPC launcher. No PG/Docker/KIS."""
from pathlib import Path
import ast
import importlib.util
import io
import os
import sys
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


if __name__ == "__main__":
    unittest.main()
