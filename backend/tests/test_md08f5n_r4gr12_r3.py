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
import socket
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


def _install_postmaster(test):
    data = Path(tempfile.mkdtemp(prefix="r12r3-pg-"))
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
        _install_postmaster(self)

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
            held = os.open(slot, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                slot.unlink()
                slot.write_bytes(original)
                os.chmod(slot, 0o600)
                require_new = slot.stat().st_ino != os.fstat(held).st_ino
                self.assertTrue(require_new)
            finally:
                os.close(held)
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
            machine.begin_session_acquisitions(RUN)
            for role in roles:
                pid, _fd = owned[role]
                record = machine.observe_backend_session(
                    admin, _manifest(), _review(), pid, lambda: 1, role=role,
                    owner_process=os.getpid())
                machine.register_observed_session(record)
                acquire_role = {"checker": "checker_admin",
                                "observer": "checker_observer"}.get(role, role)
                binding = machine.bind_kernel_backend({**record, "role": acquire_role})
                intent = machine.reserve_connect_intent(
                    _manifest(), acquire_role, record["owner_process"])
                machine.record_parent_acquisition(
                    _manifest(), {**record, "role": acquire_role}, binding,
                    intent=intent.name, source="parent")
            machine.seal_session_inventory(_manifest())
            acl_pid, _acl_fd = owned["acl"]
            acl = {"role": "acl", "pid": acl_pid, "backend_start": BORN, "cluster": CLUSTER,
                   "generation": GENERATION, "owner_process": 201}
            machine.append_acl_session(_manifest(), acl)
            acl_binding = machine.bind_kernel_backend(acl)
            acl_intent = machine.reserve_connect_intent(_manifest(), "acl", 201)
            machine.record_parent_acquisition(
                _manifest(), acl, acl_binding, intent=acl_intent.name, source="ipc")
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

    def test_rebind_closes_new_pidfd_and_parent_must_be_postmaster(self):
        backend, hold_w = _spawn_backend()
        self.addCleanup(lambda: _stop_backend(backend, hold_w))
        record = {"role": "acl", "pid": backend, "backend_start": BORN,
                  "cluster": CLUSTER, "generation": GENERATION, "owner_process": os.getpid()}
        first = machine.bind_kernel_backend(record)
        before = set(os.listdir("/proc/self/fd"))
        again = machine.bind_kernel_backend(record)
        after = set(os.listdir("/proc/self/fd"))
        self.assertIs(again, first)
        self.assertEqual(after, before)
        self.assertEqual(first["proc_parent"], os.getpid())
        self.assertEqual(first["postmaster_pid"], os.getpid())
        report_r, report_w = os.pipe()
        stop_r, stop_w = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(report_r)
            os.close(stop_w)
            nested_r, nested_w = os.pipe()
            nested_pid = os.fork()
            if nested_pid == 0:
                os.close(nested_w)
                os.close(report_w)
                os.close(stop_r)
                try:
                    os.read(nested_r, 1)
                finally:
                    os._exit(0)
            os.close(nested_r)
            os.write(report_w, str(nested_pid).encode())
            os.close(report_w)
            os.read(stop_r, 1)
            os.close(stop_r)
            os.write(nested_w, b"x")
            os.close(nested_w)
            os.waitpid(nested_pid, 0)
            os._exit(0)
        os.close(report_w)
        os.close(stop_r)
        nested_pid = int(os.read(report_r, 32).decode())
        os.close(report_r)
        try:
            with self.assertRaisesRegex(tx.Hold, "PID_PARENT"):
                machine.bind_kernel_backend({**record, "pid": nested_pid})
        finally:
            os.write(stop_w, b"x")
            os.close(stop_w)
            os.waitpid(child, 0)

    def test_unknown_proc_after_pidfd_is_hold(self):
        backend, hold_w = _spawn_backend()
        record = {"role": "acl", "pid": backend, "backend_start": BORN,
                  "cluster": CLUSTER, "generation": GENERATION, "owner_process": os.getpid()}
        machine.bind_kernel_backend(record)
        os.write(hold_w, b"x")
        os.close(hold_w)
        original = Path.read_text

        def blocked(self, *args, **kwargs):
            if str(self) == "/proc/" + str(backend) + "/stat":
                raise PermissionError("blocked")
            return original(self, *args, **kwargs)

        try:
            with patch.object(Path, "read_text", blocked):
                with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                    machine.wait_kernel_backend(backend, lambda: 2)
        finally:
            try:
                os.waitpid(backend, 0)
            except ChildProcessError:
                pass

    def test_unconfirmed_intent_cannot_publish_or_complete(self):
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
            machine.begin_session_acquisitions(RUN)
            ops.once(ledger / "connect-intent-checker_work-0.json", encode({
                "run": RUN, "role": "checker_work", "owner": 303, "seq": 0,
                "production_admission": "HOLD"}))
            machine.bind_kernel_backend({
                "role": "acl", "pid": backend, "backend_start": BORN, "cluster": CLUSTER,
                "generation": GENERATION, "owner_process": 201})
            digest = machine.SESSION_SEAL.get()["digest"]
            nonce = machine.SESSION_SEAL.get()["nonce"]
            machine.close_session_registry()
            machine.bind_session_handoff(_manifest(), digest, nonce)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|PIDFD"):
                machine.publish_session_final(_manifest())
            self.assertFalse((ledger / "session-final.json").exists())
            self.assertFalse((run_dir / "validation-complete.json").exists())
            _stop_backend(backend, hold_w)

    def test_monitor_close_error_is_not_swallowed(self):
        source = Path(coord.__file__).read_text()
        boot = source.split("def _monitor_worker_boot", 1)[1].split("def _monitor_main", 1)[0]
        self.assertNotIn("except Exception:\n                pass", boot)
        self.assertIn("DB_CLOSE_UNKNOWN", boot)
        self.assertIn("SOCKET_CLOSE_UNKNOWN", boot)
        self.assertIn("CleanupHold", boot)

    def test_repeated_checker_work_intents_match_unconfirmed_seq(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = _ledger(root)
        with patch.object(v, "ROOT", root):
            machine.begin_session_acquisitions(RUN)
            for _seq in (0, 1):
                machine.reserve_connect_intent(_manifest(), "checker_work", os.getpid())
            self.assertEqual(coord._match_acquire_intent(_manifest(), "checker_work", os.getpid()),
                             "connect-intent-checker_work-0.json")
            machine.record_parent_acquisition(
                _manifest(),
                {"role": "checker_work", "pid": 77, "backend_start": BORN, "cluster": CLUSTER,
                 "generation": GENERATION, "owner_process": os.getpid()},
                {"proc_start": "1", "proc_parent": os.getpid(), "postmaster_pid": os.getpid(),
                 "postmaster_start": "1", "namespace": machine.current_pid_namespace()},
                intent="connect-intent-checker_work-0.json", source="ipc")
            self.assertEqual(coord._match_acquire_intent(_manifest(), "checker_work", os.getpid()),
                             "connect-intent-checker_work-1.json")

    def test_peer_register_requires_ledger_pid_original(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = _ledger(root)
        with patch.object(v, "ROOT", root):
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                coord._require_connect_intent(_manifest(), "peer", "forward", 88)
            folder = ledger / ("r4g-" + RUN + "-sessions-1")
            folder.mkdir(mode=0o700)
            ops.once(folder / "2-pid.json", encode({
                "run": RUN, "cluster": CLUSTER, "value": {"pid": 88},
                "production_admission": "HOLD"}))
            coord._require_connect_intent(_manifest(), "peer", "forward", 88)

    def test_d03_synthetic_runtime_reach_without_root_or_pg(self):
        self.assertNotEqual(os.geteuid(), 0)
        self.assertFalse(v.ROOT.exists())
        self.assertFalse(Path("/run/f5n-r4g-validation").exists())
        self.assertFalse(Path("/var/lib/folio-sentry").exists())
        self.assertFalse(Path("/opt/folio-sentry").exists())
        with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_OFF_OR_RUNTIME"):
            v.run_validation()
        v.LAB_EXECUTION_READY = True
        self.addCleanup(lambda: setattr(v, "LAB_EXECUTION_READY", False))
        wall, mono = time.time() + 8, time.monotonic() + 8
        holds = []
        with common_window(wall, mono):
            for scenario in ("forward_verified", "forward_timeout_inverse_verified",
                             "commit_uncertain_inverse_verified"):
                try:
                    coord.parent_run({"run": RUN, "cluster": CLUSTER, "scenario": scenario,
                                      "initial_state_sha": "a" * 64},
                                     b"", RUN, None, v.ROOT / ("run-" + RUN))
                    holds.append("UNEXPECTED_COMPLETE")
                except Exception as exc:
                    holds.append(type(exc).__name__ + ":" + str(exc))
                self.assertFalse((v.ROOT / ("run-" + RUN) / "validation-complete.json").exists())
        self.assertTrue(all("UNEXPECTED_COMPLETE" not in item for item in holds))
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        runfs = root / "runfs"
        for path in (runfs, runfs / "ipc", runfs / "owner-journals", runfs / "md06-source",
                     runfs / "md06-projection", runfs / "md06-shared", runfs / "md06-locks",
                     runfs / "data", root / ("observer-" + RUN),
                     root / ("observer-ledgers-" + RUN), root / ("run-" + RUN)):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(path, 0o700)
        from app import md08_f5n_r4g_owner as owner
        from app import md08_f5n_r4g_refresh as refresh
        from app import md08_f5n_r4g_supervisor as sup
        from app import md08_f5n_r4g_owner_wire as wire
        patches = [
            patch.object(v, "ROOT", root),
            patch.object(owner, "ROOT", runfs),
            patch.object(owner, "REVIEW", runfs / "owner-review.json"),
            patch.object(owner, "JOURNALS", runfs / "owner-journals"),
            patch.object(wire, "SOCKET", runfs / "owner-journals" / "owner.sock"),
            patch.object(refresh, "ROOT", runfs),
            patch.object(refresh, "SOURCE", runfs / "md06-source"),
            patch.object(refresh, "PROJECTION", runfs / "md06-projection"),
            patch.object(refresh, "SHARED", runfs / "md06-shared"),
            patch.object(refresh, "LOCKS", runfs / "md06-locks"),
            patch.object(sup, "SOCKET_ROOT", runfs / "ipc"),
            patch.object(lab, "DATA", str(runfs / "data")),
            patch.object(coord, "CHECKER_SOCKET", runfs / "ipc" / "checker.sock"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        from app.md08_f5n_authority import process_identity
        parent = process_identity(os.getppid())
        launch = encode({"purpose": "F5N_R4G_ISOLATED_LAUNCH_HANDOFF_V1", "run": RUN,
                         "manifest_sha": RUN, "parent": parent,
                         "initial_state_sha": "a" * 64, "production_admission": "HOLD"})
        ops.once(root / ("launch-review-" + RUN + ".json"), launch)
        ops.once(root / ("launch-review-" + RUN + ".sha256"), (ops.digest(launch) + "\n").encode())
        for name in ("owner-review.json",):
            ops.once(runfs / name, b"{}")
            ops.once((runfs / name).with_suffix(".sha256"), (ops.digest(b"{}") + "\n").encode())
        process = encode({"run": RUN, "owner": parent, "production_admission": "HOLD"})
        ops.once(runfs / ("owner-process-" + RUN + ".json"), process)
        ops.once(runfs / ("owner-process-" + RUN + ".sha256"), (ops.digest(process) + "\n").encode())
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(runfs / "owner-journals" / "owner.sock"))
        self.addCleanup(sock.close)
        os.chmod(runfs / "owner-journals" / "owner.sock", 0o600)
        ops.once(root / ("peer-review-" + RUN + ".json"), b"{}")
        for name in ("initial-state-" + RUN + ".json", "timer-facts-" + RUN + ".json",
                     "catalog-evidence-" + RUN + ".json"):
            ops.once(root / name, b"{}")
        for name in ("md06-schedule.json", "md06-last-KR.json", "md06-last-US.json"):
            ops.once(runfs / "md06-source" / name, b"{}")
            ops.once(runfs / "md06-projection" / name, b"{}")
        ops.once(runfs / "md06-projection" / "md06-ro-generation.json", b"{}")
        ops.once(runfs / "md06-shared" / "md06-host-observation.json", b"{}")
        ops.once(runfs / "md06-shared" / "md06-ops-link.json", b"{}")
        ops.once(runfs / "md06-shared" / "md06-collector.lock", b"lock")
        ops.once(runfs / "md06-locks" / ops.LOCK, b"lock")
        ops.once(root / ("run-" + RUN) / ops.LOCK, b"lock")
        identity = (root / ("run-" + RUN) / ops.LOCK).lstat()
        token = v.RUN_LOCK.set((identity.st_dev, identity.st_ino, identity.st_uid,
                                0o600, identity.st_nlink))
        self.addCleanup(lambda: v.RUN_LOCK.reset(token))
        reached = None
        try:
            with common_window(time.time() + 8, time.monotonic() + 8):
                coord.parent_run({"run": RUN, "cluster": CLUSTER, "scenario": "forward_verified",
                                  "initial_state_sha": "a" * 64},
                                 encode({"run": RUN}), RUN, None, root / ("run-" + RUN))
            reached = "UNEXPECTED_COMPLETE"
        except Exception as exc:
            reached = type(exc).__name__ + ":" + str(exc)
        self.assertIsNotNone(reached)
        self.assertNotEqual(reached, "UNEXPECTED_COMPLETE")
        self.assertFalse((root / ("run-" + RUN) / "validation-complete.json").exists())
        self.assertFalse(Path("/run/f5n-r4g-validation").exists())
        self.assertFalse(Path("/tmp/r12-d03-reach.txt").exists())
