"""R12 D02: parent completion uses archive publish_verified_completion.

Non-session original tamper before/after publication is HOLD. Session-file
tamper is not a substitute. Gate stays OFF. TemporaryDirectory only.
"""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import os
import shutil
import tempfile
import time

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_r4g_archive as archive
from app import md08_f5n_r4g_coordinator as coord
from app import md08_f5n_r4g_machine as machine
from app import md08_f5n_r4g_refresh as refresh
from app import md08_f5n_r4g_validation as v
from app.md08_f5d_evidence import encode

RUN = "a" * 64
REVIEW = {"approval": None, "cluster": "1234567890123456789", "sql_generation": "b" * 64}
DOCUMENT = {"projection": "c" * 64}
BOUND = {"review": RUN}


def _private_dir():
    root = Path(tempfile.mkdtemp(prefix="r12d02-"))
    os.chmod(root, 0o700)
    return root


def _once(path, payload):
    path.write_bytes(payload)
    os.chmod(path, 0o600)


class ParentCompletionPublication(TestCase):
    def test_parent_run_uses_publish_verified_completion(self):
        source = Path(coord.__file__).read_text()
        body = source.split("def parent_run", 1)[1].split("def parent_publish_completion", 1)[0]
        helper = source.split("def parent_publish_completion", 1)[1]
        self.assertIn("parent_publish_completion(", body)
        self.assertIn("publish_verified_completion", helper)
        self.assertIn("final_left", helper)
        self.assertIn("verify_run_lock", helper)
        self.assertNotIn('ops.once(run_dir / "validation-complete.json", complete)', helper)
        self.assertNotIn('ops.once(run_dir / "validation-complete.json", complete)', body)
        reserved = Path(v.__file__).read_text()
        self.assertIn('validation-complete.json', reserved)
        self.assertIn("_prior_complete", reserved)
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(ops.ENABLED)
        self.assertFalse(v.tx.TRANSITION_ENABLED)

    def _layout(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        run_dir = root / ("run-" + RUN)
        observer = root / ("observer-" + RUN)
        projection = root / "md06-projection"
        shared = root / "md06-shared"
        for path in (run_dir, observer, projection, shared):
            path.mkdir(mode=0o700)
        capture = encode({"candidate": {"run": RUN, "scenario": "forward_verified"},
                          "production_admission": "HOLD"})
        receipt = encode({"run": RUN, "scope": "observer-receipt",
                          "production_admission": "HOLD"})
        sql = encode({"run": RUN, "phase": "forward", "production_admission": "HOLD"})
        _once(run_dir / "validation-capture.json", capture)
        _once(run_dir / "sql-forward.pid.json", sql)
        _once(run_dir / ops.LOCK, b"lock")
        _once(observer / "session-final.json", encode({"run": RUN}))
        _once(observer / "session-originals.json", encode({"run": RUN}))
        _once(observer / "terminal.root-receipt", receipt)
        from app.md08_f5n_md06 import _paths
        for name, path in _paths(projection, shared).items():
            _once(path, (name + "-original").encode())
        lock = run_dir / ops.LOCK
        info = lock.lstat()
        identity = (info.st_dev, info.st_ino, info.st_uid, 0o600, info.st_nlink)
        digest = ops.digest(capture)
        complete = encode({"purpose": v.PURPOSE, "run": RUN, "capture_sha": digest,
                           "production_admission": "HOLD"})
        return root, run_dir, observer, projection, shared, identity, digest, complete, capture, receipt

    def _run(self, mutate_before=None, mutate_after=None):
        root, run_dir, observer, projection, shared, identity, digest, complete, capture, receipt = (
            self._layout())
        scan = archive.trace._read_complete_archive

        def actual(path, uid):
            return scan(path, os.geteuid())

        def combine(run, reviewed, raw, independent):
            return {**raw, **independent}

        def audit(records, pin, *, review, document, bound):
            from app.md08_f5d_transition import require
            require(records["validation-capture.json"] == capture, "R4G_D02_CAPTURE")
            require(records["terminal.root-receipt"] == receipt, "R4G_D02_RECEIPT")
            if "validation-complete.json" in records:
                require(records["validation-complete.json"] == complete, "R4G_D02_COMPLETE")
            return {"run": RUN}

        once = ops.once

        def write(path, data):
            once(path, data)
            if mutate_after is not None and Path(path).name == "validation-complete.json":
                mutate_after(run_dir, observer)

        if mutate_before is not None:
            mutate_before(run_dir, observer)
        token = v.RUN_LOCK.set(identity)
        published = {"digest": "d" * 64}
        try:
            with patch.object(v, "ROOT", root), \
                 patch.object(refresh, "PROJECTION", projection), \
                 patch.object(refresh, "SHARED", shared), \
                 patch.object(v, "_read", side_effect=lambda path, cap: Path(path).read_bytes()), \
                 patch.object(archive.trace, "_read_complete_archive", side_effect=actual), \
                 patch.object(archive, "_combine", side_effect=combine), \
                 patch.object(archive.trace, "_audit_validation_records", side_effect=audit), \
                 patch.object(machine, "load_session_inventory", return_value={"run": RUN}), \
                 patch.object(machine, "readback_session_final", return_value=published), \
                 patch.object(machine, "require_live_session_originals", return_value={"run": RUN}), \
                 patch.object(machine, "verify_session_originals", return_value={"run": RUN}), \
                 patch.object(ops, "once", side_effect=write):
                wall, mono = time.time() + 8, time.monotonic() + 8
                return coord.parent_publish_completion(
                    {"run": RUN}, REVIEW, DOCUMENT, BOUND, run_dir, digest, published,
                    mono, wall), run_dir, observer, complete
        finally:
            v.RUN_LOCK.reset(token)

    def test_parent_completion_publishes_after_full_reaudit(self):
        result, run_dir, _observer, complete = self._run()
        self.assertEqual(result, ops.digest(
            (run_dir / "validation-capture.json").read_bytes()))
        self.assertEqual((run_dir / "validation-complete.json").read_bytes(), complete)

    def test_pre_publication_capture_tamper_holds(self):
        def mutate(run_dir, _observer):
            path = run_dir / "validation-capture.json"
            path.write_bytes(encode({"candidate": {"run": RUN, "scenario": "tampered"},
                                     "production_admission": "HOLD"}))
            os.chmod(path, 0o600)

        with self.assertRaises(tx.Hold):
            self._run(mutate_before=mutate)

    def test_pre_publication_observer_receipt_tamper_holds(self):
        def mutate(_run_dir, observer):
            path = observer / "terminal.root-receipt"
            path.write_bytes(encode({"run": RUN, "scope": "tampered-receipt",
                                     "production_admission": "HOLD"}))
            os.chmod(path, 0o600)

        with self.assertRaisesRegex(tx.Hold, "D02_RECEIPT|PRECOMPLETE"):
            self._run(mutate_before=mutate)

    def test_post_publication_observer_receipt_tamper_holds(self):
        def mutate(_run_dir, observer):
            path = observer / "terminal.root-receipt"
            path.write_bytes(encode({"run": RUN, "scope": "post-tamper",
                                     "production_admission": "HOLD"}))
            os.chmod(path, 0o600)

        with self.assertRaisesRegex(tx.Hold, "COMPLETION_DRIFT|D02"):
            result = self._run(mutate_after=mutate)
            self.fail("post-publication observer tamper published: " + repr(result))

    def test_post_publication_capture_inode_replace_holds(self):
        def mutate(run_dir, _observer):
            path = run_dir / "validation-capture.json"
            raw = path.read_bytes()
            replacement = run_dir / "validation-capture.replaced.json"
            _once(replacement, raw)
            os.replace(replacement, path)

        with self.assertRaisesRegex(tx.Hold, "COMPLETION_DRIFT"):
            result = self._run(mutate_after=mutate)
            self.fail("post-publication inode replace published: " + repr(result))

    def test_reserved_validation_still_reads_complete_for_prior_binding(self):
        source = Path(v.__file__).read_text()
        reserved = source.split("def _reserved_validation", 1)[1].split("def run_validation", 1)[0]
        prior = source.split("def _prior_complete", 1)[1].split("def ", 1)[0]
        self.assertIn('validation-complete.json', reserved)
        self.assertIn("verify_run_lock", reserved)
        self.assertIn('validation-complete.json', prior)
        self.assertIn("reviewed-closure-", prior)

    def test_handoff_publish_keeps_launch_control_path(self):
        from app import md08_f5n_r4g_handoff as handoff
        source = Path(handoff.__file__).read_text()
        body = source.split("def publish", 1)[1].split("def seal_and_serve", 1)[0]
        self.assertIn("for name,control_path in paths.items():", body)
        self.assertNotIn("for name,path in paths.items():", body)
        self.assertIn("sup.control_snapshot(path,v)==original", body)
        parent = Path(coord.__file__).read_text().split("def parent_run", 1)[1]
        setup = parent.split("witness_info = supervised_recv", 1)[0]
        self.assertIn('"checker_channel": checker_channel', setup)
        self.assertIn('"checker": checker', setup)
        drain = Path(coord.__file__).read_text().split("def drain_checker_ipc", 1)[1].split("def _app_rx", 1)[0]
        self.assertIn("_pull_app_rx", drain)
        self.assertIn("_checker_nested_msg", drain)
        self.assertIn("_rx_assembling", drain)
        self.assertNotIn("_bounded_nested_recv", drain)
        exact = Path(coord.__file__).read_text().split("def _supervised_exact", 1)[1].split(
            "def _supervised_recv_frame", 1)[0]
        self.assertIn("if len(buf) >= size:", exact)
        source = Path(coord.__file__).read_text()
        self.assertIn("drain_runner_ipc(state)", source)
        runner_drain = source.split("def drain_runner_ipc", 1)[1].split("def drain_checker_ipc", 1)[0]
        self.assertIn("_reserve_frame", runner_drain)
        self.assertIn("_handle_reserve", runner_drain)
        self.assertIn('msg.get("role") in ("admin", "acl")', runner_drain)
        self.assertIn("_register_slot", runner_drain)
        lab = Path(__import__("app.md08_f5n_r4g_lab", fromlist=["local_admin"]).__file__).read_text()
        self.assertIn("report_runner_session", lab)
        self.assertIn("report_runner_close", lab)
        self.assertIn('acquire_role == "admin"', lab)
        recv = source.split("def recv_runner", 1)[1].split("def _connect_ro", 1)[0]
        self.assertIn("_app_rx_has_frame(channel)", recv)
        self.assertIn("_supervised_recv_frame(channel)", recv)
        nested = source.split("def _forward_nested_ipc", 1)[1].split("def _checker_nested_msg", 1)[0]
        self.assertIn("if not _reserve_frame(msg):", nested)
        checker = source.split("def _dispatch_checker_ipc", 1)[1].split("def _forward_checker_ipc", 1)[0]
        self.assertIn("if not _reserve_frame(msg):", checker)
        register = source.split("def _register_slot", 1)[1].split("def _close_slot", 1)[0]
        self.assertIn('msg.get("acquire_role")', register)
        self.assertIn('acquired = record if intent_role == record["role"]', register)
        self.assertIn("_unused_acquire_intent", register)
        acquire = source.split("def _acquire_channel", 1)[1].split("def _request_parent_reservation", 1)[0]
        self.assertLess(acquire.find("ACQUIRE_CHANNEL.get()"), acquire.find("NESTED_IPC.get()"))
        parent = Path(coord.__file__).read_text().split("def parent_run", 1)[1]
        before_observer = parent.split("session_observer, session_seen = acquire_owned_ro", 1)[0]
        self.assertIn('PARENT_SUPERVISION.get()["session_admin"] = None', before_observer)
        self.assertGreater(before_observer.rfind('session_admin"] = None'),
                           before_observer.rfind("local_admin"))
