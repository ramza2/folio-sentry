"""R12-R3: final session authority, pidfd closure, continuous engine fixture.

DB/OS doubles and real fork/pidfd/temp files only. Does not mock provider,
engine, receipt, monitor or cleanup. Gate stays OFF. Live PG17/uid-0 remains HOLD.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import os
import shutil
import tempfile
import time

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d
from app import md08_f5n_r4g_coordinator as coord
from app import md08_f5n_r4g_lab as lab
from app import md08_f5n_r4g_machine as machine
from app import md08_f5n_r4g_validation as v
from app.md08_f5d_evidence import encode, fingerprint
from app.md08_f5n_r4g_completion import common_window

RUN = "a" * 64
CLUSTER = "1234567890123456789"
START = "1700000000.1"
CATALOG_ROWS = [("role", "folio_md08_writer", "[false]")]
CATALOG = fingerprint(CATALOG_ROWS)
GENERATION = ops.digest(encode([CLUSTER, START]))
BORN = 1700000000.5


def _private_dir():
    root = Path(tempfile.mkdtemp(prefix="r12r3-"))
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

    def __init__(self, pid, *, live=None, absent=None, catalog=CATALOG_ROWS):
        self.info = SimpleNamespace(backend_pid=pid)
        self.pid = pid
        self.live = {} if live is None else dict(live)
        self.absent = {} if absent is None else dict(absent)
        self.catalog = catalog
        self.closed = False
        self._stop = None

    def execute(self, sql, args=None):
        text = " ".join(str(sql).split())
        if "system_identifier" in text:
            return _Cursor(one=(CLUSTER, self.pid, 17, 55432, lab.DATA,
                                lab.CONFIG + "/postgresql.conf", lab.CONFIG + "/pg_hba.conf",
                                "folio", "folio", True, START))
        if "backend_start" in text and args is not None:
            born = self.live.get(args[0], BORN if args[0] == self.pid else None)
            if born is None:
                return _Cursor(one=None)
            return _Cursor(one=(born, "folio", None, True))
        if "pg_stat_activity" in text and args is not None:
            known = self.absent.get(args[0])
            if known is None:
                return _Cursor(one=None)
            return _Cursor(one=(known,))
        if "SHOW transaction_read_only" in text:
            return _Cursor(one=("on",))
        return _Cursor(many=self.catalog)

    def close(self):
        self.closed = True
        if self._stop is not None:
            self._stop()


def _manifest(scenario="forward_verified"):
    return {"run": RUN, "cluster": CLUSTER, "initial_state_sha": "a" * 64,
            "scenario": scenario}


def _review():
    return {"sql_generation": GENERATION, "baseline_catalog": CATALOG,
            "installed_catalog": CATALOG, "rollback_catalog": CATALOG,
            "approval": None}


def _ledger(root):
    ledger = root / ("observer-ledgers-" + RUN)
    ledger.mkdir(mode=0o700)
    return ledger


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
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


def _seal_with_slot(admin, root, backend):
    token = machine.begin_session_registry(_manifest(), _review())
    owners = {"admin": 101, "monitor": 102, "checker": 103, "witness": 104,
              "peer": 105, "parent_admin": 106, "observer": 107}
    pids = {"admin": 42, "monitor": 43, "checker": 44, "witness": 45,
            "peer": 49, "parent_admin": 47, "observer": 48}
    for role, pid in pids.items():
        machine.register_observed_session(machine.observe_backend_session(
            admin, _manifest(), _review(), pid, lambda: 1, role=role,
            owner_process=owners[role]))
    machine.seal_session_inventory(_manifest())
    machine.append_acl_session(_manifest(), machine.observe_backend_session(
        admin, _manifest(), _review(), backend, lambda: 1, role="acl",
        owner_process=201))
    machine.seal_session_records(_manifest())
    return token


class R12R3(TestCase):
    def setUp(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        self.addCleanup(lambda: machine.close_session_registry())
        self.addCleanup(lambda: machine.clear_session_final())
        self.addCleanup(lambda: machine.release_kernel_backends())
        self.addCleanup(lambda: coord.PARENT_SUPERVISION.set(None))

    def test_final_authority_rejects_deleted_slots_and_inode_replace(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = _ledger(root)
        backend, hold_w = _spawn_backend()
        self.addCleanup(lambda: _stop_backend(backend, hold_w))
        admin = _Admin(40, live={pid: BORN for pid in range(42, 50)})
        admin.live[backend] = BORN
        with patch.object(v, "ROOT", root):
            _seal_with_slot(admin, root, backend)
            self.assertIsNotNone(machine.SESSION_FINAL.get())
            pin = machine.SESSION_SEAL.get()
            digest, nonce = pin["digest"], pin["nonce"]
            machine.close_session_registry()
            machine.bind_session_handoff(_manifest(), digest, nonce)
            loaded, pids = machine.load_session_inventory(_manifest())
            self.assertIn(backend, pids)
            slot = ledger / ("role-inventory-acl-" + str(backend) + ".json")
            pin_path = ledger / ("role-inventory-acl-" + str(backend) + ".pin.json")
            original = slot.read_bytes()
            slot.unlink()
            slot.write_bytes(original)
            os.chmod(slot, 0o600)
            with self.assertRaisesRegex(tx.Hold, "SESSION_SEAL_DRIFT|SESSION_UNKNOWN"):
                machine.load_session_inventory(_manifest())
            slot.unlink()
            pin_path.unlink()
            (ledger / "role-inventory.records.seal").unlink()
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT"):
                machine.load_session_inventory(_manifest())
            self.assertFalse((root / ("run-" + RUN) / "validation-complete.json").exists())

    def test_pidfd_observes_exact_backend_exit_without_signal(self):
        backend, hold_w = _spawn_backend()
        record = {"role": "acl", "pid": backend, "backend_start": BORN,
                  "cluster": CLUSTER, "generation": GENERATION, "owner_process": os.getpid()}
        binding = machine.bind_kernel_backend(record)
        self.assertEqual(binding["namespace"], machine.current_pid_namespace())
        self.assertEqual(binding["owner"], os.getpid())
        _stop_backend(backend, hold_w)
        receipt = machine.wait_kernel_backend(backend, lambda: 2)
        self.assertTrue(receipt["exited"])
        self.assertEqual(receipt["pid"], backend)
        with self.assertRaisesRegex(tx.Hold, "PID_NAMESPACE|PIDFD|SESSION_UNKNOWN"):
            machine.bind_kernel_backend({**record, "pid": 1}, expected_ns="pid:[0]")

    def test_last_observer_absence_uses_pidfd_not_reconnect(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        _ledger(root)
        roles = ("admin", "monitor", "checker", "witness", "peer", "parent_admin", "observer")
        owned = {}
        for role in roles + ("acl",):
            owned[role] = _spawn_backend()
        first, first_w = _spawn_backend()
        last, last_w = _spawn_backend()
        stops = {pid: fd for pid, fd in owned.values()}
        stops[first] = first_w
        stops[last] = last_w
        self.addCleanup(lambda: [_stop_backend(pid, fd) for pid, fd in list(stops.items())])
        admin = _Admin(40, live={pid: BORN for pid, _fd in owned.values()})
        connects = []
        owned_pids = [pid for pid, _fd in owned.values()]

        def connect(manifest, end, wall_end):
            pid = first if not connects else last
            hold = stops[pid]
            absent = {item: True for item in owned_pids}
            absent[first] = True
            absent[pid] = False
            conn = _Admin(pid, absent=absent)
            conn.live[pid] = BORN

            def stop():
                _stop_backend(pid, hold)
                stops.pop(pid, None)

            conn._stop = stop
            connects.append(pid)
            return conn, {"cluster": CLUSTER, "pid": pid, "generation": GENERATION}

        with patch.object(v, "ROOT", root), patch.object(coord, "_connect_ro", side_effect=connect):
            machine.begin_session_registry(_manifest(), _review())
            for role in roles:
                pid, _fd = owned[role]
                record = machine.observe_backend_session(
                    admin, _manifest(), _review(), pid, lambda: 1, role=role,
                    owner_process=os.getpid())
                machine.register_observed_session(record)
                machine.bind_kernel_backend(record)
            machine.seal_session_inventory(_manifest())
            acl_pid, _acl_fd = owned["acl"]
            machine.append_acl_session(_manifest(), {
                "role": "acl", "pid": acl_pid, "backend_start": BORN, "cluster": CLUSTER,
                "generation": GENERATION, "owner_process": 201})
            machine.bind_kernel_backend({
                "role": "acl", "pid": acl_pid, "backend_start": BORN, "cluster": CLUSTER,
                "generation": GENERATION, "owner_process": 201})
            machine.seal_session_records(_manifest())
            for pid, fd in owned.values():
                _stop_backend(pid, fd)
                stops.pop(pid, None)
            machine.close_session_registry()
            run_dir = root / ("run-" + RUN)
            run_dir.mkdir(mode=0o700)
            coord.parent_final_sessions(_manifest(), _review(), run_dir,
                                        time.time() + 6, time.monotonic() + 6)
            self.assertEqual(connects, [first, last])
            self.assertFalse((run_dir / "validation-complete.json").exists())

    def test_close_fd_error_is_hold(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        _ledger(root)
        admin = _Admin(40, live={pid: BORN for pid in range(42, 50)})
        with patch.object(v, "ROOT", root):
            machine.begin_session_registry(_manifest(), _review())
            for role, pid in {"admin": 42, "monitor": 43, "checker": 44, "witness": 45,
                              "peer": 49, "parent_admin": 47, "observer": 48}.items():
                machine.register_observed_session(machine.observe_backend_session(
                    admin, _manifest(), _review(), pid, lambda: 1, role=role,
                    owner_process=100 + pid))
            machine.seal_session_inventory(_manifest())
            fd = machine.SESSION_SEAL.get()["fd"]
            os.close(fd)
            with self.assertRaisesRegex(tx.Hold, "SESSION_CLOSE"):
                machine.close_session_registry()

    def test_continuous_parent_scenarios_and_faults_do_not_publish(self):
        with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
            v.run_validation()
        v.LAB_EXECUTION_READY = True
        self.addCleanup(lambda: setattr(v, "LAB_EXECUTION_READY", False))
        wall, mono = time.time() + 8, time.monotonic() + 8
        with common_window(wall, mono):
            for scenario in ("forward_verified", "forward_timeout_inverse_verified",
                             "commit_uncertain_inverse_verified"):
                with self.assertRaisesRegex(tx.Hold, "LAUNCH_AUTHORITY_MISSING|OWNER_NOT_PROVISIONED|RUNTIME_LAYOUT_MISSING|SESSION_UNKNOWN|GATE_OFF"):
                    coord.parent_run({"run": RUN, "cluster": CLUSTER, "scenario": scenario},
                                     b"", RUN, None, v.ROOT / ("run-" + RUN))
                self.assertFalse((v.ROOT / ("run-" + RUN) / "validation-complete.json").exists())
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = _ledger(root)
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        backend, hold_w = _spawn_backend()
        admin = _Admin(40, live={pid: BORN for pid in range(42, 50)})
        admin.live[backend] = BORN
        with patch.object(v, "ROOT", root):
            _seal_with_slot(admin, root, backend)
            machine.bind_kernel_backend({
                "role": "acl", "pid": backend, "backend_start": BORN, "cluster": CLUSTER,
                "generation": GENERATION, "owner_process": 201})
            digest = machine.SESSION_SEAL.get()["digest"]
            nonce = machine.SESSION_SEAL.get()["nonce"]
            machine.close_session_registry()
            (ledger / ("role-inventory-acl-" + str(backend) + ".json")).unlink()
            (ledger / ("role-inventory-acl-" + str(backend) + ".pin.json")).unlink()
            (ledger / "role-inventory.records.seal").unlink()
            machine.bind_session_handoff(_manifest(), digest, nonce)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT"):
                coord.parent_final_sessions(_manifest(), _review(), run_dir,
                                            time.time() + 4, time.monotonic() + 4)
            self.assertFalse((run_dir / "validation-complete.json").exists())
            _stop_backend(backend, hold_w)
