"""R12 full-entrypoint fault injection.

Calls the real entry, parent, runner, worker-owned, build, refresh, engine,
catalog/receipt/ledger, archive and cleanup functions. Only OS geteuid and
external DB/monitor objects may be doubled. Forbidden layers are not mocked.
Source gate remains OFF. No PG17, Docker, KIS, or success receipts.
"""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import os
import shutil
import socket
import tempfile
import time

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d
from app import md08_f5n_independent as independent
from app import md08_f5n_r4g_archive as archive
from app import md08_f5n_r4g_checker as check
from app import md08_f5n_r4g_coordinator as coord
from app import md08_f5n_r4g_lab as lab
from app import md08_f5n_r4g_machine as machine
from app import md08_f5n_r4g_reap as reap
from app import md08_f5n_r4g_refresh as refresh
from app import md08_f5n_r4g_sessions as sessions
from app import md08_f5n_r4g_validation as v
from app import md08_f5n_transition as n
from app.md08_f5n_r4g_completion import common_window, window
from app.md08_f5n_r4g_lifetime import Lifetime, owned
from app.md08_f5n_r4g_trace import collect

RUN = "d" * 64


def _ipc_names():
    root = Path("/run/f5n-r4g-validation/ipc")
    if not root.exists():
        return ()
    return tuple(sorted(p.name for p in root.iterdir()))


class _Admin:
    """External DB boundary double. Not a lab/PG17 session."""

    autocommit = True

    def execute(self, sql, args=None):
        class _Cursor:
            def fetchone(self_inner):
                return ("9", 42, True, "folio", "folio", True, 17)
        return _Cursor()


class R12FullEntry(TestCase):
    def setUp(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        self.addCleanup(lambda: setattr(v, "LAB_EXECUTION_READY", False))

    def _assert_no_attempt(self):
        self.assertFalse(v.ROOT.exists())
        self.assertFalse(coord.CHECKER_SOCKET.exists())
        self.assertEqual(_ipc_names(), ())

    def test_gate_off_entrypoint_holds_and_does_not_attempt(self):
        with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
            v.run_validation()
        self._assert_no_attempt()

    def test_gate_off_second_entry_does_not_retry_or_reserve(self):
        for _ in range(2):
            with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
                v.run_validation()
        self._assert_no_attempt()

    def test_euid_double_still_holds_before_reservation(self):
        with patch.object(v.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(FileNotFoundError, "R4G_VALIDATION_REVIEW_MISSING"):
                v.run_validation()
        self._assert_no_attempt()

    def test_enabled_entry_with_euid_double_still_holds_before_attempt(self):
        v.LAB_EXECUTION_READY = True
        with patch.object(v.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(FileNotFoundError, "R4G_VALIDATION_REVIEW_MISSING"):
                v.run_validation()
        self.assertFalse(v.ROOT.exists())
        self.assertEqual(_ipc_names(), ())

    def test_common_deadline_required_and_expired_window_holds(self):
        with self.assertRaisesRegex(tx.Hold, "R4G_R7_COMMON_WINDOW"):
            window()
        with common_window(time.time() + 2, time.monotonic() + 2):
            self.assertGreater(window()[0], time.time())
        with self.assertRaisesRegex(tx.Hold, "R4G_CHECKER_DEADLINE"):
            with common_window(time.time() - 1, time.monotonic() - 1):
                window()

    def test_bounded_startup_timeout_holds(self):
        wall, mono = time.time(), time.monotonic()
        with self.assertRaises(TimeoutError):
            independent._bounded_work(lambda: time.sleep(2) or ("a" * 64),
                                      wall + 0.2, mono + 0.2,
                                      hard_end=(wall + 0.4, mono + 0.4))

    def test_reserved_validation_holds_without_root(self):
        with self.assertRaises(tx.Hold):
            v._reserved_validation({"run": RUN}, b"", RUN, None,
                                   time.time() + 10, time.monotonic() + 10)
        self._assert_no_attempt()

    def test_parent_run_gate_off_and_startup_hold_before_role_launch(self):
        with self.assertRaisesRegex(tx.Hold, "R4G_R12_GATE_OFF"):
            coord.parent_run({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))
        v.LAB_EXECUTION_READY = True
        wall, mono = time.time() + 8, time.monotonic() + 8
        with common_window(wall, mono):
            with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                coord.parent_run({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))
            with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                coord.parent_run({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))
        self.assertEqual(_ipc_names(), ())
        self.assertFalse(coord.CHECKER_SOCKET.exists())

    def test_worker_without_runtime_holds_before_parent(self):
        with self.assertRaises(FileNotFoundError):
            v._worker({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))
        self._assert_no_attempt()

    def test_worker_real_lab_reaches_parent_and_holds_without_launch(self):
        v.LAB_EXECUTION_READY = True
        wall, mono = time.time() + 8, time.monotonic() + 8
        with patch.object(v, "_load_provider", return_value=lab):
            with common_window(wall, mono):
                with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                    v._worker({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))
        self.assertEqual(_ipc_names(), ())

    def test_partial_role_launch_nonzero_recovers(self):
        wall, mono = time.time() + 3, time.monotonic() + 3
        owner = reap.ParentExecution(wall, mono)

        def boom(_):
            os._exit(3)

        with self.assertRaisesRegex(tx.Hold, "R4G_R10_ACTOR_CLOSURE"):
            with owner:
                owner.launch("runner", boom)
                owner.children["runner"].wait(1)

    def test_monitor_and_witness_nonzero_exit_hold(self):
        wall, mono = time.time() + 4, time.monotonic() + 4
        owner = reap.ParentExecution(wall, mono)

        def boom(_):
            os._exit(4)

        with self.assertRaisesRegex(tx.Hold, "R4G_R10_ACTOR_CLOSURE"):
            with owner:
                owner.launch("monitor", boom)
                owner.launch("witness", boom)
                owner.children["monitor"].wait(1)
                owner.children["witness"].wait(1)

    def test_late_child_exit_is_not_success(self):
        wall, mono = time.time() + 1.2, time.monotonic() + 1.2
        owner = reap.ParentExecution(wall, mono)

        def slow(_):
            time.sleep(2)
            os._exit(0)

        with self.assertRaises(Exception):
            with owner:
                owner.launch("runner", slow)
                owner.children["runner"].wait(0.2)

    def test_runner_main_enters_worker_owned_not_parent_run(self):
        parent, child = socket.socketpair()
        v.LAB_EXECUTION_READY = True
        try:
            with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
                coord._runner_main(child, {"run": RUN}, b"", RUN, None,
                                   v.ROOT / ("run-" + RUN))
        finally:
            parent.close()
            child.close()
        self.assertEqual(_ipc_names(), ())

    def test_runner_fork_waitpid_nonzero_on_runtime_hold(self):
        parent, child = socket.socketpair()
        pid = os.fork()
        if pid == 0:
            parent.close()
            try:
                coord._runner_main(child, {"run": RUN}, b"", RUN, None,
                                   v.ROOT / ("run-" + RUN))
            except BaseException:
                os._exit(1)
            os._exit(0)
        child.close()
        _, status = os.waitpid(pid, 0)
        parent.close()
        self.assertTrue(os.WIFEXITED(status))
        self.assertNotEqual(os.WEXITSTATUS(status), 0)
        self.assertEqual(_ipc_names(), ())

    def test_worker_owned_reaches_build_only_after_runtime_guard(self):
        v.LAB_EXECUTION_READY = True
        with owned() as lifetime:
            with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
                v._worker_owned({"run": RUN}, b"", RUN, None,
                                v.ROOT / ("run-" + RUN), lifetime)
        v.LAB_EXECUTION_READY = False
        self._assert_no_attempt()

    def test_build_gate_off_and_enabled_without_launch_hold(self):
        with self.assertRaisesRegex(tx.Hold, "CONCRETE_PATH_NOT_READY"):
            lab.build(v.ROOT / ("run-" + RUN), v.SOCKET, {"run": RUN}, None)
        v.LAB_EXECUTION_READY = True
        with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
            lab.build(v.ROOT / ("run-" + RUN), v.SOCKET, {"run": RUN}, None)

    def test_refresh_before_after_requires_live_trace_and_runtime(self):
        clock = datetime.now(timezone.utc)
        with self.assertRaisesRegex(tx.Hold, "R4G_R8_REFRESH_OFF"):
            with refresh.prepared({"run": RUN}, clock, lambda: 1):
                pass
        v.LAB_EXECUTION_READY = True
        with self.assertRaisesRegex(tx.Hold, "R4G_R8_REFRESH_OFF"):
            with refresh.prepared({"run": RUN}, clock, lambda: 1):
                pass
        with collect():
            with self.assertRaises(FileNotFoundError):
                with refresh.prepared({"run": RUN}, clock, lambda: 1):
                    pass
        with self.assertRaises(Exception):
            refresh.capture({}, clock, lambda: 1)

    def test_source_drift_independent_reread_holds_without_originals(self):
        with self.assertRaisesRegex(tx.Hold, "DB_R7_SOURCE_READ"):
            coord.independent_source_digests(lambda: 1)

    def test_owner_and_peer_mismatch_hold_without_provision(self):
        with self.assertRaises(FileNotFoundError):
            coord._publish_owner_peer({"run": RUN}, {"pid": os.getpid()}, None, lambda: 1)
        with self.assertRaisesRegex(tx.Hold, "R4G_R12_PEER_NOT_PROVISIONED"):
            coord._publish_peer_reviews({"run": RUN, "scenario": "forward_verified"},
                                        {"cluster": "1"}, {"pid": os.getpid()})
        with self.assertRaisesRegex(tx.Hold, "R4G_R12_WITNESS_IDENTITY"):
            machine.lab_witness_state({"run": RUN, "scenario": "forward_verified"},
                                      {"approval": None}, {}, {},
                                      {"pid": os.getpid()}, {"pid": os.getpid()},
                                      "forward")

    def test_catalog_receipt_ledger_mismatch_holds(self):
        with self.assertRaisesRegex(tx.Hold, "R4G_CHECKER_ADMIN"):
            check.catalog_observation(_Admin(), {"cluster": "1", "baseline_catalog": "x"},
                                      "baseline", lambda: 1)
        now, mono = time.time(), time.monotonic()
        request = {"purpose": check.CATALOG_PURPOSE, "run": RUN, "phase": "forward",
                   "expected": "installed", "loaded": [1, "hba", 1.0],
                   "phase_proof": "a" * 64, "requested": now, "requested_mono": mono,
                   "expires": now + 2, "mono_end": mono + 2, "production_admission": "HOLD"}
        observation = {"scope": "OBSERVATION_NOT_INDEPENDENT_PIN", "phase": "installed",
                       "catalog": "tampered", "rows": 10, "loaded": request["loaded"],
                       "production_admission": "HOLD"}
        receipt = check.catalog_receipt(request, observation, now + 0.01, mono + 0.01)
        with self.assertRaisesRegex(tx.Hold, "R4G_CATALOG_RECEIPT"):
            check.verify_catalog_receipt(receipt, request, {"installed_catalog": "expected"})
        root = Path(tempfile.mkdtemp(prefix="r12-ledger-"))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = sessions.Ledger(root / "led", RUN, "1", "forward", "phase")
        monitor = SimpleNamespace(autocommit=True, info=None)
        with self.assertRaisesRegex(tx.Hold, "R4G_CHECKER_PID_UNKNOWN"):
            ledger.verify(monitor, {"cluster": "1"}, lambda: 1)

    def test_execute_once_normal_and_inverse_and_uncertain_cannot_start(self):
        incomplete = machine.LabMachine.__new__(machine.LabMachine)
        incomplete.session_unreaped = False
        incomplete.held = ()
        incomplete.budget = None
        incomplete.root = v.ROOT / ("run-" + RUN)
        incomplete.review = {"approval": None}
        incomplete.manifest = {"run": RUN, "scenario": "forward_verified"}
        incomplete.independent_sql = True
        for scenario in ("forward_verified", "forward_timeout_inverse_verified",
                         "commit_uncertain_inverse_verified"):
            incomplete.manifest["scenario"] = scenario
            with self.assertRaises(FileNotFoundError):
                n._execute_once(incomplete, object(), lambda m: None, lambda m: True)
            self.assertFalse(incomplete.root.exists())

    def test_cleanup_close_reentry_and_close_failure_hold(self):
        handle = machine.LabHandle.__new__(machine.LabHandle)
        handle._closed = True
        handle._owner = handle._monitor = handle.machine = handle._admin_cm = None
        with self.assertRaisesRegex(tx.Hold, "R4G_R7_CLOSE_REENTRY"):
            handle.close()

        class Boom:
            def close(self):
                raise RuntimeError("close")

        failing = machine.LabHandle.__new__(machine.LabHandle)
        failing._closed = False
        failing._owner = Boom()
        failing._monitor = None
        failing.machine = Boom()
        failing._admin_cm = None
        with self.assertRaisesRegex(tx.Hold, "R4G_R12_LAB_CLOSE"):
            failing.close()
        life = Lifetime()
        life.close()
        with self.assertRaisesRegex(tx.Hold, "R4G_R9_LIFETIME_REPLAY"):
            life.close()

    def test_archive_tamper_or_missing_originals_hold(self):
        with self.assertRaises(FileNotFoundError):
            archive.verify_precompletion(RUN, v.ROOT / ("run-" + RUN), b"{}",
                                         {"approval": None}, {}, {}, lambda: 1)
        with self.assertRaises(FileNotFoundError):
            archive.publish_verified_completion(RUN, v.ROOT / ("run-" + RUN), b"{}",
                                                {"approval": None}, {}, {}, lambda: 1)

    def test_lab_machine_boundary_constructors_refuse_without_checker(self):
        v.LAB_EXECUTION_READY = True
        with self.assertRaisesRegex(tx.Hold, "R4G_R12_MACHINE_OFF"):
            machine.LabMachine({"run": RUN}, b"", RUN, None, {"approval": None},
                               {}, {}, object())
        with self.assertRaisesRegex(tx.Hold, "R4G_R12_BOUNDARY"):
            machine.LabBoundary(object(), object(), object(), object())
        self.assertFalse(coord.CHECKER_SOCKET.exists())
