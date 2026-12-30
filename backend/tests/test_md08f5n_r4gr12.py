"""R12 continuous-entry fault injection. No actual PG17, Docker or KIS."""
from pathlib import Path
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch
import os
import time

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d
from app import md08_f5n_r4g_validation as v, md08_f5n_r4g_lab as lab
from app import md08_f5n_r4g_coordinator as coord, md08_f5n_r4g_machine as machine
from app import md08_f5n_transition as n, md08_f5n_r4g_reap as reap
from app.md08_f5n_r4g_completion import common_window

RUN = "c" * 64


class R12Entry(TestCase):
    def test_gates_remain_off(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        with self.assertRaisesRegex(tx.Hold, "CONCRETE_PATH_NOT_READY"):
            lab.build(None, None, {}, None)

    def test_budget_constants_unchanged(self):
        self.assertEqual((d.FORWARD_SECONDS, d.INVERSE_SECONDS, d.FINAL_SECONDS), (25., 25., 5.))
        self.assertEqual((d.ARM_AGE_SECONDS, d.HANDOFF_SECONDS, d.REAP_SECONDS), (5., 2., .2))

    def test_mock_provider_keeps_worker_owned_path(self):
        provider = Mock()
        provider.build.side_effect = tx.Hold("INJECTED_BUILD")
        with patch.object(v, "_guard_manifest"), patch.object(v, "_load_provider", return_value=provider), \
             patch.object(v, "LAB_EXECUTION_READY", True):
            with self.assertRaisesRegex(tx.Hold, "INJECTED_BUILD"):
                v._worker({"run": RUN}, b"", RUN, None, Path("/isolated/run"))
        provider.build.assert_called()

    def test_real_lab_dispatch_holds_without_external_trust(self):
        module = ModuleType("md08_f5n_r4g_lab")
        module.__file__ = str(v.PROVIDER)
        module.build = lab.build
        wall, mono = time.time() + 8, time.monotonic() + 8
        with patch.object(v, "_load_provider", return_value=module), \
             patch.object(v, "LAB_EXECUTION_READY", True), \
             patch.object(coord, "LAB_EXECUTION_READY", True, create=True):
            with common_window(wall, mono):
                with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING|GATE_OFF"):
                    v._worker({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))

    def test_missing_launch_owner_peer_md06_catalog(self):
        manifest = {"run": RUN}
        with patch.object(v, "LAB_EXECUTION_READY", True):
            with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                coord.require_external_provision(manifest)

    def test_build_enabled_without_runner_channel_or_launch(self):
        with patch.object(v, "LAB_EXECUTION_READY", True):
            with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                lab.build(v.ROOT / ("run-" + RUN), v.SOCKET, {"run": RUN}, None)

    def test_lab_types_are_not_production_engine(self):
        self.assertFalse(issubclass(machine.LabMachine, n.TransitionMachine))
        self.assertFalse(issubclass(machine.LabBoundary, n.TransitionSite))
        self.assertTrue(issubclass(machine.LabChecker, __import__("app.md08_f5n_ready", fromlist=["Checker"]).Checker))

    def test_coordinator_forbids_fake_evidence(self):
        source = Path(coord.__file__).read_text()
        self.assertNotIn("[[1, 1, 1]", source)
        self.assertNotIn("type(\"C\"", source)
        self.assertIn("Dummy peer clients are forbidden", source)
        self.assertIn("inspect_peer", source)
        self.assertIn("independent_source_digests", source)
        self.assertIn("SCM_RIGHTS", source)

    def test_parent_nonzero_child_is_hold(self):
        wall, mono = time.time() + 3, time.monotonic() + 3
        owner = reap.ParentExecution(wall, mono)
        def boom(_):
            os._exit(2)
        with self.assertRaisesRegex(tx.Hold, "ACTOR_CLOSURE|R4G_R10"):
            with owner:
                owner.launch("runner", boom)
                owner.children["runner"].wait(1)

    def test_source_digest_set(self):
        self.assertEqual(set(coord.SIX_SOURCES), {
            "md06-schedule.json", "md06-last-KR.json", "md06-last-US.json",
            "md06-ro-generation.json", "md06-host-observation.json", "md06-ops-link.json"})

    def test_parent_run_holds_before_role_launch(self):
        wall, mono = time.time() + 8, time.monotonic() + 8
        with patch.object(v, "LAB_EXECUTION_READY", True):
            with common_window(wall, mono):
                with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                    coord.parent_run({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))

    def test_checker_keeps_one_observer_and_closes_work_admin(self):
        source = Path(coord.__file__).read_text()
        self.assertIn("One observer backend lives for the whole checker", source)
        self.assertIn("close_owned_ro(work, work_seen[\"pid\"], left)", source)
        self.assertNotIn("_finish_ledger(ledger, db, review, left)", source)
        self.assertIn("request_ledger_absence", Path(__file__).resolve().parents[1].joinpath(
            "app/md08_f5n_r4g_machine.py").read_text())
        self.assertIn("record_ledger = phase == \"inverse\" or manifest[\"scenario\"] == \"forward_verified\"",
                      source)

    def test_fixed_worker_still_requires_handoff_on_mock_lab(self):
        handle = Mock()
        handle.machine.root = Path("/isolated/run")
        handle.residual_sessions_absent.return_value = True
        provider = Mock()
        provider.build.return_value = handle
        with patch.object(v, "_guard_manifest"), patch.object(v, "_load_provider", return_value=provider):
            with self.assertRaisesRegex(tx.Hold, "VALIDATION_MACHINE"):
                v._worker({"run": RUN}, b"", RUN, None, Path("/isolated/run"))
        handle.close.assert_called()
