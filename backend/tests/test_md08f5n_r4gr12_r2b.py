"""R12-R2 follow-up: live session ACK, slot pins, partial IO pump, completion order.

Real parent/engine functions, fork/socketpair and temp files. DB/OS doubles only.
Does not mock provider, receipt, monitor or cleanup. Gate stays OFF.
Live PG17/uid-0 parent_run success remains HOLD.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json
import os
import shutil
import socket
import struct
import tempfile
import time

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d
from app import md08_f5n_r4g_coordinator as coord
from app import md08_f5n_r4g_lab as lab
from app import md08_f5n_r4g_machine as machine
from app import md08_f5n_r4g_sql as sql
from app import md08_f5n_r4g_validation as v
from app.md08_f5d_evidence import encode, fingerprint
from app.md08_f5n_r4g_completion import common_window

RUN = "f" * 64
CLUSTER = "1234567890123456789"
START = "1700000000.1"
CATALOG_ROWS = [("role", "folio_md08_writer", "[false]")]
CATALOG = fingerprint(CATALOG_ROWS)
GENERATION = ops.digest(encode([CLUSTER, START]))
BORN = 1700000000.5


def _private_dir():
    root = Path(tempfile.mkdtemp(prefix="r12r2b-"))
    os.chmod(root, 0o700)
    return root


class _Cursor:
    def __init__(self, one=None, many=None):
        self._one = one
        self._many = many

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._many or ())


class _Admin:
    autocommit = True

    def __init__(self, pid, *, live=None, absent=None, cluster=CLUSTER):
        self.info = SimpleNamespace(backend_pid=pid)
        self.pid = pid
        self.live = {} if live is None else dict(live)
        self.absent = {} if absent is None else dict(absent)
        self.cluster = cluster
        self.closed = False

    def execute(self, sql, args=None):
        text = " ".join(str(sql).split())
        if "system_identifier" in text:
            return _Cursor(one=(self.cluster, self.pid, 17, 55432, lab.DATA,
                                lab.CONFIG + "/postgresql.conf", lab.CONFIG + "/pg_hba.conf",
                                "folio", "folio", True, START))
        if "backend_start" in text and args is not None:
            born = self.live.get(args[0])
            if born is None:
                return _Cursor(one=None)
            return _Cursor(one=(born, "folio", None, True))
        if "pg_stat_activity" in text and args is not None:
            known = self.absent.get(args[0])
            if known is None:
                return _Cursor(one=None)
            return _Cursor(one=(known,))
        return _Cursor(many=CATALOG_ROWS)

    def close(self):
        self.closed = True


def _manifest():
    return {"run": RUN, "cluster": CLUSTER, "initial_state_sha": "a" * 64,
            "scenario": "forward_verified"}


def _review():
    return {"sql_generation": GENERATION, "baseline_catalog": CATALOG,
            "installed_catalog": "i" * 64, "rollback_catalog": "r" * 64,
            "approval": None}


def _ledger(root):
    ledger = root / ("observer-ledgers-" + RUN)
    ledger.mkdir(mode=0o700)
    return ledger


def _live_map():
    return {pid: BORN + pid / 1000.0 for pid in range(41, 70)}


def _install_postmaster(test):
    data = Path(tempfile.mkdtemp(prefix="r12r2b-pg-"))
    os.chmod(data, 0o700)
    (data / "postmaster.pid").write_text(str(os.getpid()) + "\n")
    os.chmod(data / "postmaster.pid", 0o600)
    patcher = patch.object(lab, "DATA", str(data))
    patcher.start()
    test.addCleanup(patcher.stop)
    test.addCleanup(lambda: shutil.rmtree(data, ignore_errors=True))
    return data


def _spawn_backend():
    hold_r, hold_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(hold_w)
        try:
            os.read(hold_r, 1)
        finally:
            os._exit(0)
    os.close(hold_r)
    return pid, hold_w


def _stop_backend(pid, hold_w):
    try:
        os.write(hold_w, b"x")
    except OSError:
        pass
    try:
        os.close(hold_w)
    except OSError:
        pass
    os.waitpid(pid, 0)


def _seal_handoff(admin):
    token = machine.begin_session_registry(_manifest(), _review())
    owners = {"admin": 101, "monitor": 102, "checker": 103, "witness": 104,
              "peer": 105, "parent_admin": 106, "observer": 107}
    pids = {"admin": 42, "monitor": 43, "checker": 44, "witness": 45,
            "peer": 49, "parent_admin": 47, "observer": 48}
    for role, pid in pids.items():
        machine.register_observed_session(machine.observe_backend_session(
            admin, _manifest(), _review(), pid, lambda: 1, role=role,
            owner_process=owners[role]))
    value, seal_token = machine.seal_session_inventory(_manifest())
    return token, seal_token, value


class R12R2B(TestCase):
    def setUp(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        self.addCleanup(lambda: machine.close_session_registry())
        self.addCleanup(lambda: machine.clear_session_final())
        self.addCleanup(lambda: machine.release_kernel_backends())
        self.addCleanup(lambda: coord.PARENT_SUPERVISION.set(None))
        self.addCleanup(lambda: sql.NESTED_IPC.set(None))
        self.addCleanup(lambda: sql.CHECKER_PARENT.set(None))
        _install_postmaster(self)

    def test_gate_off_and_three_parent_scenarios_still_hold(self):
        with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
            v.run_validation()
        v.LAB_EXECUTION_READY = True
        self.addCleanup(lambda: setattr(v, "LAB_EXECUTION_READY", False))
        wall, mono = time.time() + 8, time.monotonic() + 8
        with common_window(wall, mono):
            for scenario in ("forward_verified", "forward_timeout_inverse_verified",
                             "commit_uncertain_inverse_verified"):
                with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                    coord.parent_run({"run": RUN, "cluster": CLUSTER, "scenario": scenario},
                                     b"", RUN, None, v.ROOT / ("run-" + RUN))
                self.assertFalse((v.ROOT / ("run-" + RUN) / "validation-complete.json").exists())

    def test_acl_register_requires_live_observer_intent_and_ack_before_work(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        _ledger(root)
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        admin = _Admin(40, live=_live_map())
        parent, child_end = socket.socketpair()
        self.addCleanup(parent.close)
        self.addCleanup(child_end.close)
        child = SimpleNamespace(ipc=parent, pid=os.getpid())
        with patch.object(v, "ROOT", root):
            _seal_handoff(admin)
            supervision = coord.PARENT_SUPERVISION.set({
                "manager": None, "child": child, "raw": lambda: 2.0,
                "guard": coord.parent_guard, "pumping": False, "frames": [],
                "closed": False, "manifest": _manifest(), "review": _review(),
                "session_admin": None, "parent_pid": os.getpid()})
            self.addCleanup(lambda: coord.PARENT_SUPERVISION.reset(supervision))
            d._send(child_end, {"session": "acl", "role": "acl", "backend_pid": 50,
                                "pid": os.getpid(), "phase": "forward"}, lambda: 2)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                coord.drain_nested_ipc(child, coord.raw_parent_guard)
            coord.PARENT_SUPERVISION.get()["session_admin"] = admin
            coord.PARENT_SUPERVISION.get()["frames"] = []
            d._send(child_end, {"session": "acl", "role": "acl", "backend_pid": 51,
                                "pid": os.getpid(), "phase": "forward"}, lambda: 2)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                coord.drain_nested_ipc(child, coord.raw_parent_guard)
            ops.once(run_dir / "sql-forward.intent.json", encode({
                "run": RUN, "phase": "forward", "begun": 1.0, "production_admission": "HOLD"}))
            backend, hold_w = _spawn_backend()
            self.addCleanup(lambda: _stop_backend(backend, hold_w))
            admin.live[backend] = BORN
            work_started = []
            pid = os.fork()
            if pid == 0:
                parent.close()
                try:
                    sql.NESTED_IPC.set(child_end)
                    sql.report_nested_session("acl", backend, phase="forward")
                    work_started.append(True)
                    os._exit(0 if work_started else 2)
                except BaseException:
                    os._exit(1)
            child_end.close()
            child.pid = pid
            deadline = time.monotonic() + 2
            status = None
            while time.monotonic() < deadline:
                coord.drain_nested_ipc(child, coord.raw_parent_guard)
                waited, status = os.waitpid(pid, os.WNOHANG)
                if waited:
                    break
                time.sleep(0.01)
            self.assertTrue(status is not None and os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0)
            loaded, pids = machine.load_session_inventory(_manifest())
            self.assertIn(backend, pids)
            self.assertEqual(loaded["slots"]["acl:" + str(backend)]["pid"], backend)

    def test_acl_slot_delete_and_child_paired_replace_are_hold(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = _ledger(root)
        admin = _Admin(40, live=_live_map())
        with patch.object(v, "ROOT", root):
            _seal_handoff(admin)
            for pid in (58, 59):
                machine.append_acl_session(_manifest(), machine.observe_backend_session(
                    admin, _manifest(), _review(), pid, lambda: 1, role="acl",
                    owner_process=201))
            machine.append_peer_session(_manifest(), machine.observe_backend_session(
                admin, _manifest(), _review(), 61, lambda: 1, role="peer",
                owner_process=202))
            machine.seal_session_records(_manifest())
            loaded, pids = machine.load_session_inventory(_manifest())
            self.assertEqual({58, 59, 61} <= set(pids), True)
            (ledger / "role-inventory-acl-58.json").unlink()
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT"):
                machine.load_session_inventory(_manifest())
        root2 = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root2, ignore_errors=True))
        ledger2 = _ledger(root2)
        with patch.object(v, "ROOT", root2):
            machine.close_session_registry()
            _seal_handoff(admin)
            pin = machine.SESSION_SEAL.get()
            digest, nonce = pin["digest"], pin["nonce"]
            machine.seal_session_records(_manifest())
            machine.close_session_registry()
            machine.load_session_inventory(_manifest())
            machine.bind_session_handoff(_manifest(), digest, nonce)
            machine.load_session_inventory(_manifest())
            path = ledger2 / "role-inventory.json"
            original = path.read_bytes()
            forged = json.loads(original)
            forged["sessions"]["admin"]["pid"] = 62
            forged_raw = encode(forged)
            path.unlink()
            (ledger2 / "role-inventory.seal").unlink()
            path.write_bytes(forged_raw)
            os.chmod(path, 0o600)
            from app.md08_f5n_prearm import _sig
            (ledger2 / "role-inventory.seal").write_bytes(encode({
                "run": RUN, "digest": ops.digest(forged_raw),
                "signature": list(_sig(path.lstat())), "nonce": nonce,
                "production_admission": "HOLD"}))
            os.chmod(ledger2 / "role-inventory.seal", 0o600)
            with self.assertRaisesRegex(tx.Hold, "SESSION_SEAL_DRIFT"):
                machine.load_session_inventory(_manifest())

    def test_partial_application_frame_pumps_nested_phase(self):
        app_parent, app_child = socket.socketpair()
        nested_parent, nested_child = socket.socketpair()
        self.addCleanup(app_parent.close)
        self.addCleanup(app_child.close)
        self.addCleanup(nested_parent.close)
        self.addCleanup(nested_child.close)
        child = SimpleNamespace(ipc=nested_parent, pid=os.getpid())
        seen = []
        from app.md08_f5n_independent import _PHASE_UPDATE
        token = _PHASE_UPDATE.set(lambda phase, wall, mono: seen.append(phase))
        self.addCleanup(lambda: _PHASE_UPDATE.reset(token))
        supervision = coord.PARENT_SUPERVISION.set({
            "manager": None, "child": child, "raw": lambda: 2.0,
            "guard": coord.parent_guard, "pumping": False, "frames": [],
            "closed": False})
        self.addCleanup(lambda: coord.PARENT_SUPERVISION.reset(supervision))
        payload = json.dumps({"ok": True, "n": 1}, separators=(",", ":")).encode("ascii")
        frame = struct.pack("!I", len(payload)) + payload
        app_child.send(frame[:1])
        wall, mono = time.time() + 2, time.monotonic() + 2
        parent_pid = os.getpid()
        pid = os.fork()
        if pid == 0:
            try:
                time.sleep(0.05)
                d._send(nested_child, {"phase": ["refresh", wall, mono], "pid": parent_pid},
                        lambda: 2)
                time.sleep(0.05)
                app_child.send(frame[1:])
            finally:
                os._exit(0)
        started = time.monotonic()
        reply = coord.supervised_recv(app_parent, lambda: 2)
        os.waitpid(pid, 0)
        self.assertEqual(reply, {"ok": True, "n": 1})
        self.assertEqual(seen, ["refresh"])
        self.assertLess(time.monotonic() - started, 2)

    def test_completion_publishes_only_after_cleanup_and_tightened_deadlines(self):
        source = Path(coord.__file__).read_text()
        body = source.split("def parent_run", 1)[1].split("def parent_publish_completion", 1)[0]
        once_at = body.rfind("parent_publish_completion(")
        finally_at = body.find("finally:")
        close_at = body.find("close_session_registry")
        self.assertGreater(once_at, finally_at)
        self.assertGreater(once_at, close_at)
        helper = source.split("def parent_publish_completion", 1)[1]
        self.assertIn("publish_verified_completion", helper)
        self.assertNotIn('ops.once(run_dir / "validation-complete.json", complete)', helper)
        self.assertNotIn('ops.once(run_dir / "validation-complete.json", complete)', body)
        self.assertIn("final_wall, final_mono = manager.wall_end, manager.mono_end", body)
        self.assertIn("check._remaining(final_mono, final_wall)", helper)
        self.assertNotIn('PARENT_SUPERVISION.get()["session_admin"] = None\n            scope', body)
        worker = Path(v.__file__).read_text()
        self.assertIn("live_parent = LAB_EXECUTION_READY and _fixed_lab_provider", worker)
        self.assertIn("RUNNER_CHANNEL.get() is None and not live_parent", worker)
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        self.assertFalse((run_dir / "validation-complete.json").exists())

    def test_integrated_parent_engine_acl_close_and_no_complete_on_hold(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        _ledger(root)
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        ops.once(run_dir / "sql-forward.intent.json", encode({
            "run": RUN, "phase": "forward", "begun": 1.0, "production_admission": "HOLD"}))
        live = _live_map()
        admin = _Admin(40, live=live)
        parent, child_end = socket.socketpair()
        self.addCleanup(parent.close)
        child = SimpleNamespace(ipc=parent, pid=os.getpid())
        with patch.object(v, "ROOT", root):
            _seal_handoff(admin)
            supervision = coord.PARENT_SUPERVISION.set({
                "manager": None, "child": child, "raw": lambda: 3.0,
                "guard": coord.parent_guard, "pumping": False, "frames": [],
                "closed": False, "manifest": _manifest(), "review": _review(),
                "session_admin": admin, "parent_pid": os.getpid()})
            self.addCleanup(lambda: coord.PARENT_SUPERVISION.reset(supervision))
            backend, hold_w = _spawn_backend()
            admin.live[backend] = BORN
            ready_r, ready_w = os.pipe()
            pid = os.fork()
            if pid == 0:
                parent.close()
                os.close(ready_w)
                try:
                    sql.NESTED_IPC.set(child_end)
                    sql.report_nested_session("acl", backend, phase="forward")
                    os.read(ready_r, 1)
                    sql.report_nested_close("acl", backend)
                    os._exit(0)
                except BaseException:
                    os._exit(1)
            child_end.close()
            os.close(ready_r)
            child.pid = pid
            deadline = time.monotonic() + 2
            status = None
            registered = False
            while time.monotonic() < deadline:
                coord.drain_nested_ipc(child, coord.raw_parent_guard)
                if not registered and (root / ("observer-ledgers-" + RUN) /
                                       ("role-inventory-acl-" + str(backend) + ".json")).exists():
                    admin.live.pop(backend, None)
                    _stop_backend(backend, hold_w)
                    os.write(ready_w, b"x")
                    os.close(ready_w)
                    registered = True
                waited, status = os.waitpid(pid, os.WNOHANG)
                if waited:
                    break
                time.sleep(0.01)
            if not registered:
                _stop_backend(backend, hold_w)
                try:
                    os.close(ready_w)
                except OSError:
                    pass
            self.assertTrue(status is not None and os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0)
            machine.seal_session_records(_manifest())
            pin = machine.SESSION_SEAL.get()
            digest, nonce = pin["digest"], pin["nonce"]
            machine.close_session_registry()
            machine.bind_session_handoff(_manifest(), digest, nonce)
            loaded, pids = machine.load_session_inventory(_manifest())
            self.assertIn(backend, pids)
            self.assertFalse((run_dir / "validation-complete.json").exists())
            gone = _Admin(99, absent={item: True for item in pids})
            absent, seen, _ = machine.observe_owned_sessions(
                gone, _manifest(), _review(), pids, lambda: 1)
            self.assertTrue(absent)
            self.assertNotEqual(seen["pid"], backend)
            parent.close()
