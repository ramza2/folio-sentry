"""R12-R2 parent engine: sealed sessions, single IPC pump, parent completion.

Real fork/socketpair/waitpid and temp files. DB/OS boundary doubles only.
Does not mock engine, provider, receipt, monitor or cleanup. Gate stays OFF.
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
from app import md08_f5n_r4g_supervisor as sup
from app import md08_f5n_r4g_validation as v
from app.md08_f5d_evidence import encode, fingerprint
from app.md08_f5n_prearm import _sig

RUN = "f" * 64
CLUSTER = "1234567890123456789"
START = "1700000000.1"
CATALOG_ROWS = [("role", "folio_md08_writer", "[false]")]
CATALOG = fingerprint(CATALOG_ROWS)
GENERATION = ops.digest(encode([CLUSTER, START]))
BORN = 1700000000.5


def _private_dir():
    root = Path(tempfile.mkdtemp(prefix="r12r2-"))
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
    """DB boundary double: identity, peer start, catalog and absence."""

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
    return {pid: BORN + pid / 1000.0 for pid in range(41, 50)}


class R12R2(TestCase):
    def setUp(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        self.addCleanup(lambda: machine.SESSION_REGISTRY.set(None))
        def _clear_seal():
            pin = machine.SESSION_SEAL.get()
            if pin is not None and type(pin.get("fd")) is int:
                try:
                    os.close(pin["fd"])
                except OSError:
                    pass
            machine.SESSION_SEAL.set(None)
        self.addCleanup(_clear_seal)
        self.addCleanup(lambda: coord.PARENT_SUPERVISION.set(None))

    def test_run_validation_entry_stays_hold_with_gates_off(self):
        with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
            v.run_validation()
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(v.ROOT.exists())

    def test_enabled_parent_run_holds_before_complete_publication(self):
        from app.md08_f5n_r4g_completion import common_window
        v.LAB_EXECUTION_READY = True
        self.addCleanup(lambda: setattr(v, "LAB_EXECUTION_READY", False))
        wall, mono = time.time() + 8, time.monotonic() + 8
        with common_window(wall, mono):
            with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                coord.parent_run({"run": RUN, "cluster": CLUSTER, "scenario": "forward_verified"},
                                 b"", RUN, None, v.ROOT / ("run-" + RUN))
            with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                coord.parent_run({"run": RUN, "cluster": CLUSTER,
                                  "scenario": "forward_timeout_inverse_verified"},
                                 b"", RUN, None, v.ROOT / ("run-" + RUN))
            with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING"):
                coord.parent_run({"run": RUN, "cluster": CLUSTER,
                                  "scenario": "commit_uncertain_inverse_verified"},
                                 b"", RUN, None, v.ROOT / ("run-" + RUN))
        self.assertFalse((v.ROOT / ("run-" + RUN) / "validation-complete.json").exists())

    def test_partial_bind_records_owned_inode_and_unwinds(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        path = root / "partial.sock"
        listener, owned = coord._bind_unix_at(path, production_root=False)
        self.assertTrue(path.exists())
        self.assertEqual(owned[4], os.getpid())
        listener.close()
        self.assertTrue(coord.release_owned_unix(path, owned, os.getpid()))
        self.assertFalse(path.exists())
        path.write_bytes(b"foreign")
        os.chmod(path, 0o600)
        with self.assertRaisesRegex(tx.Hold, "SOCKET_REPLACED|SOCKET_IDENTITY"):
            coord.release_owned_unix(path, owned, os.getpid())
        self.assertEqual(path.read_bytes(), b"foreign")

    def test_inventory_writer_observes_seals_and_blocks_replace(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        _ledger(root)
        admin = _Admin(40, live=_live_map())
        with patch.object(v, "ROOT", root):
            token = machine.begin_session_registry(_manifest(), _review())
            self.addCleanup(lambda: machine.SESSION_REGISTRY.reset(token))
            owners = {"admin": 101, "monitor": 102, "checker": 103, "witness": 104,
                      "peer": 105, "parent_admin": 106, "observer": 107}
            pids = {"admin": 42, "monitor": 43, "checker": 44, "witness": 45,
                    "peer": 49, "parent_admin": 47, "observer": 48}
            for role, pid in pids.items():
                record = machine.observe_backend_session(
                    admin, _manifest(), _review(), pid, lambda: 1, role=role,
                    owner_process=owners[role])
                machine.register_observed_session(record)
            value, seal_token = machine.seal_session_inventory(_manifest())
            self.addCleanup(lambda: machine.SESSION_SEAL.reset(seal_token))
            loaded, loaded_pids = machine.load_session_inventory(_manifest())
            self.assertEqual(set(loaded_pids), set(pids.values()))
            self.assertEqual(loaded["sessions"]["admin"]["backend_start"], BORN + 0.042)
            path = root / ("observer-ledgers-" + RUN) / "role-inventory.json"
            original = path.read_bytes()
            path.unlink()
            forged = {**json.loads(original), "sessions": {
                role: {**rec, "pid": rec["pid"] + 20}
                for role, rec in json.loads(original)["sessions"].items()}}
            path.write_bytes(encode(forged))
            os.chmod(path, 0o600)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT"):
                machine.load_session_inventory(_manifest())
            path.unlink()
            replacement = path.with_name("role-inventory.replaced.json")
            replacement.write_bytes(original)
            os.chmod(replacement, 0o600)
            replacement.rename(path)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT"):
                machine.load_session_inventory(_manifest())

    def test_alias_stale_and_missing_backend_are_hold(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        _ledger(root)
        admin = _Admin(40, live={42: BORN})
        with patch.object(v, "ROOT", root):
            token = machine.begin_session_registry(_manifest(), _review())
            self.addCleanup(lambda: machine.SESSION_REGISTRY.reset(token))
            first = machine.observe_backend_session(
                admin, _manifest(), _review(), 42, lambda: 1, role="admin", owner_process=9)
            machine.register_observed_session(first)
            with self.assertRaisesRegex(tx.Hold, "SESSION_ALIAS"):
                machine.register_observed_session({**first, "role": "monitor"})
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.observe_backend_session(
                    admin, _manifest(), _review(), 99, lambda: 1, role="monitor",
                    owner_process=9)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.seal_session_inventory(_manifest())
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.load_session_inventory(_manifest())

    def test_last_observer_cannot_claim_own_absence(self):
        admin = _Admin(42, absent={42: True})
        with self.assertRaisesRegex(tx.Hold, "SESSION_SELF"):
            machine.observe_owned_sessions(
                admin, _manifest(), _review(), [42], lambda: 1)
        gone = _Admin(99, absent={42: True, 43: True})
        absent, seen, catalog = machine.observe_owned_sessions(
            gone, _manifest(), _review(), [42, 43], lambda: 1)
        self.assertTrue(absent)
        self.assertEqual(seen["pid"], 99)
        self.assertEqual(catalog, CATALOG)

    def test_parent_final_failure_does_not_publish_complete(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        _ledger(root)
        with patch.object(v, "ROOT", root):
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                coord.parent_final_sessions(_manifest(), _review(), run_dir,
                                            time.time() + 8, time.monotonic() + 8)
            self.assertFalse((run_dir / "validation-complete.json").exists())

    def test_single_pump_does_not_reenter_or_duplicate_frame(self):
        parent, child_end = socket.socketpair()
        self.addCleanup(parent.close)
        self.addCleanup(child_end.close)
        child = SimpleNamespace(ipc=parent, pid=os.getpid())
        seen = []

        def phase_update(phase, wall, mono):
            seen.append((phase, wall, mono))

        from app.md08_f5n_independent import _PHASE_UPDATE
        token = _PHASE_UPDATE.set(phase_update)
        self.addCleanup(lambda: _PHASE_UPDATE.reset(token))
        wall, mono = time.time() + 4, time.monotonic() + 4
        d._send(child_end, {"phase": ["refresh", wall, mono], "pid": os.getpid()}, lambda: 2)
        supervision = coord.PARENT_SUPERVISION.set({
            "manager": None, "child": child, "raw": lambda: 2.0, "guard": coord.parent_guard,
            "pumping": False, "frames": [], "closed": False})
        self.addCleanup(lambda: coord.PARENT_SUPERVISION.reset(supervision))

        def reentering():
            coord.service_parent_ipc()
            return 2.0

        coord.drain_nested_ipc(child, coord.raw_parent_guard)
        self.assertEqual(len(seen), 1)
        self.assertFalse(coord._ipc_has_frame(parent))
        d._send(child_end, {"phase": ["refresh", wall, mono], "pid": os.getpid()}, lambda: 2)
        with self.assertRaisesRegex(tx.Hold, "NESTED_DUPLICATE"):
            coord.drain_nested_ipc(child, reentering)

    def test_partial_late_forged_nested_frames_hold(self):
        parent, child_end = socket.socketpair()
        self.addCleanup(parent.close)
        self.addCleanup(child_end.close)
        child = SimpleNamespace(ipc=parent, pid=os.getpid())
        supervision = coord.PARENT_SUPERVISION.set({
            "manager": None, "child": child, "raw": lambda: 1.5, "guard": coord.parent_guard,
            "pumping": False, "frames": [], "closed": False})
        self.addCleanup(lambda: coord.PARENT_SUPERVISION.reset(supervision))
        payload = json.dumps({"phase": ["refresh", 1.0, 1.0], "pid": os.getpid()},
                             separators=(",", ":")).encode("ascii")
        frame = struct.pack("!I", len(payload)) + payload
        child_end.send(frame[:3])
        started = time.monotonic()
        # Completing a partial frame is bounded by the raw deadline.
        def finish():
            time.sleep(0.02)
            child_end.send(frame[3:])
        pid = os.fork()
        if pid == 0:
            try:
                finish()
            finally:
                os._exit(0)
        from app.md08_f5n_independent import _PHASE_UPDATE
        token = _PHASE_UPDATE.set(lambda *a: None)
        try:
            coord.drain_nested_ipc(child, coord.raw_parent_guard)
        finally:
            _PHASE_UPDATE.reset(token)
            os.waitpid(pid, 0)
        self.assertLess(time.monotonic() - started, 1.5)
        d._send(child_end, {"phase": ["forward", 1.0, 1.0], "pid": os.getpid() + 1}, lambda: 2)
        with self.assertRaisesRegex(tx.Hold, "NESTED_IPC"):
            coord.drain_nested_ipc(child, coord.raw_parent_guard)
        coord.PARENT_SUPERVISION.get()["closed"] = True
        d._send(child_end, {"deadline": [1.0, 1.0], "pid": os.getpid()}, lambda: 2)
        with self.assertRaisesRegex(tx.Hold, "NESTED_LATE"):
            coord.drain_nested_ipc(child, coord.raw_parent_guard)

    def test_scope_guard_is_raw_and_accept_still_pumps(self):
        source = Path(sup.__file__).read_text()
        guard = source.split("def guard(self):", 1)[1].split("def control", 1)[0]
        self.assertNotIn("service_parent_ipc", guard)
        self.assertIn("_service_ipc", source.split("def _accept_ready", 1)[1].split("def guard", 1)[0])

    def test_nested_fork_pump_survives_runner_wait(self):
        from app.md08_f5n_independent import _bounded_work
        from app.md08_f5n_r4g_reap import ParentExecution
        from app.md08_f5n_r4g_completion import common_window
        wall, mono = time.time() + 8, time.monotonic() + 8
        hard = (wall, mono)
        refresh = (wall - 4, mono - 4)

        def runner(channel):
            from app.md08_f5n_independent import worker_phase_deadline
            worker_phase_deadline("refresh", refresh[0], refresh[1])
            d._send(channel, {"ok": True, "pid": os.getpid()}, lambda: 2)

        def reserved():
            owner = ParentExecution(hard[0], hard[1])
            with common_window(hard[0], hard[1]):
                with owner:
                    channel, child = owner.launch("runner", runner)
                    token = coord.PARENT_SUPERVISION.set({
                        "manager": owner, "child": child, "raw": owner.guard,
                        "guard": coord.parent_guard, "pumping": False,
                        "frames": [], "closed": False})
                    try:
                        reply = coord.recv_runner(channel, child, coord.parent_guard)
                        if coord.wait_supervised(child, 2) != 0:
                            raise tx.Hold("R4G_R12_RUNNER_EXIT")
                    finally:
                        coord.PARENT_SUPERVISION.reset(token)
            return reply

        result = _bounded_work(
            reserved, hard[0] - 0.3, hard[1] - 0.3, return_value=True,
            hard_end=hard, deadline_updates=True, phase_updates=True)
        self.assertEqual(result["ok"], True)
        self.assertNotEqual(result["pid"], os.getpid())

    def test_runner_channel_forbids_complete_publication(self):
        source = Path(v.__file__).read_text()
        self.assertIn("RUNNER_CHANNEL.get() is None", source)
        self.assertIn("R4G_VALIDATION_RUNNER_COMPLETION", source)
        parent = Path(coord.__file__).read_text()
        self.assertIn("verify_precompletion", parent)
        self.assertIn("ops.once(run_dir / \"validation-complete.json\", complete)", parent)
        self.assertNotIn("complete = v._read(run_dir / \"validation-complete.json\"", parent)

    def test_integrated_observe_seal_absence_after_real_close(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        _ledger(root)
        live = _live_map()
        admin = _Admin(40, live=live, absent={pid: False for pid in live})
        parent, child_end = socket.socketpair()
        self.addCleanup(parent.close)
        self.addCleanup(child_end.close)
        pid = os.fork()
        if pid == 0:
            parent.close()
            try:
                d._send(child_end, {"admin": 42, "process": os.getpid()}, lambda: 2)
            finally:
                child_end.close()
                os._exit(0)
        child_end.close()
        hint = d._recv(parent, lambda: 2)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(status, 0)
        with patch.object(v, "ROOT", root):
            token = machine.begin_session_registry(_manifest(), _review())
            owners = {"admin": hint["process"], "monitor": 102, "checker": 103,
                      "witness": 104, "peer": 105, "parent_admin": os.getpid(),
                      "observer": 107}
            pids = {"admin": hint["admin"], "monitor": 43, "checker": 44, "witness": 45,
                    "peer": 49, "parent_admin": 47, "observer": 48}
            for role, backend in pids.items():
                machine.register_observed_session(machine.observe_backend_session(
                    admin, _manifest(), _review(), backend, lambda: 1, role=role,
                    owner_process=owners[role]))
            machine.seal_session_inventory(_manifest())
            machine.SESSION_REGISTRY.reset(token)
            loaded, owned = machine.load_session_inventory(_manifest())
            self.assertIn(42, owned)
            present, _, _ = machine.observe_owned_sessions(
                admin, _manifest(), _review(), owned, lambda: 1)
            self.assertFalse(present)
            admin.absent = {item: True for item in owned}
            gone, seen, _ = machine.observe_owned_sessions(
                _Admin(99, absent=admin.absent), _manifest(), _review(), owned, lambda: 1)
            self.assertTrue(gone)
            self.assertNotEqual(seen["pid"], 42)
            self.assertFalse((root / ("run-" + RUN) / "validation-complete.json").exists())
