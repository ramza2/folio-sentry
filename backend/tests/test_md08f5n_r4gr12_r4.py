"""R12-R4: durable parent pins, six tamper HOLDs, archive original binding.

Real fork/pidfd/temp files only. Gate stays OFF. Does not write /tmp diagnostics
or operational paths.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json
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

RUN = "a" * 64
CLUSTER = "1234567890123456789"
START = "1700000000.1"
CATALOG_ROWS = [("role", "folio_md08_writer", "[false]")]
CATALOG = fingerprint(CATALOG_ROWS)
GENERATION = ops.digest(encode([CLUSTER, START]))
BORN = 1700000000.5


def _private_dir():
    root = Path(tempfile.mkdtemp(prefix="r12r4-"))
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

    def __init__(self, pid, *, live=None, absent=None):
        self.info = SimpleNamespace(backend_pid=pid)
        self.pid = pid
        self.live = {} if live is None else dict(live)
        self.absent = {} if absent is None else dict(absent)
        self.closed = False
        self._stop = None

    def execute(self, sql, args=None):
        text = " ".join(str(sql).split())
        if "system_identifier" in text:
            return _Cursor(one=(CLUSTER, self.pid, 17, 55432, lab.DATA,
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
        if "SHOW transaction_read_only" in text:
            return _Cursor(one=("on",))
        return _Cursor(many=CATALOG_ROWS)

    def close(self):
        self.closed = True
        if self._stop is not None:
            self._stop()


def _manifest():
    return {"run": RUN, "cluster": CLUSTER, "initial_state_sha": "a" * 64,
            "scenario": "forward_verified"}


def _review():
    return {"sql_generation": GENERATION, "baseline_catalog": CATALOG,
            "installed_catalog": CATALOG, "rollback_catalog": CATALOG,
            "approval": None}


def _spawn():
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


_ACQUIRE_ROLE = {
    "admin": "admin", "monitor": "monitor", "checker": "checker_admin",
    "witness": "witness", "peer": "peer", "parent_admin": "parent_admin",
    "observer": "checker_observer", "acl": "acl",
}


def _reserve_and_record(record, binding, *, source="parent"):
    acquired = {**record, "role": _ACQUIRE_ROLE[record["role"]]}
    intent = machine.reserve_connect_intent(
        _manifest(), acquired["role"], acquired["owner_process"])
    machine.record_parent_acquisition(
        _manifest(), acquired, binding, intent=intent.name, source=source)


def _stop(pid, hold_w):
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


class R12R4(TestCase):
    def setUp(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        self.addCleanup(lambda: machine.close_session_registry())
        self.addCleanup(lambda: machine.clear_session_final())
        self.addCleanup(lambda: machine.release_kernel_backends())
        self.addCleanup(lambda: coord.PARENT_SUPERVISION.set(None))
        data = Path(tempfile.mkdtemp(prefix="r12r4-pg-"))
        os.chmod(data, 0o700)
        (data / "postmaster.pid").write_text(str(os.getpid()) + "\n")
        os.chmod(data / "postmaster.pid", 0o600)
        patcher = patch.object(lab, "DATA", str(data))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: shutil.rmtree(data, ignore_errors=True))

    def test_lifecycle_uses_parent_final_phase_deadline(self):
        from app import md08_f5n_r4g_completion as completion
        from app import md08_f5n_r4g_supervisor as supervisor
        wall, mono = time.time(), time.monotonic()
        budget = d.Deadline(wall + 55, mono + 55, "forward")
        budget.begin_final(wall=wall, monotonic=mono)
        manifest, review, outcome = object(), object(), object()
        handle = SimpleNamespace(machine=SimpleNamespace(
            budget=budget, manifest=manifest, review=review))
        with completion.common_window(wall + 59, mono + 59), patch.object(
                supervisor, "finish_lifecycle") as finish:
            self.assertIs(machine.LabHandle.finalize(handle, outcome), outcome)
            finish.assert_called_once_with(manifest, review,
                                           budget.final_mono_end, budget.final_wall_end)

    def test_lifecycle_requires_live_final_phase(self):
        from app import md08_f5n_r4g_completion as completion
        from app import md08_f5n_r4g_supervisor as supervisor
        wall, mono = time.time(), time.monotonic()
        budget = d.Deadline(wall + 55, mono + 55, "forward")
        handle = SimpleNamespace(machine=SimpleNamespace(
            budget=budget, manifest=object(), review=object()))
        with completion.common_window(wall + 59, mono + 59), patch.object(
                supervisor, "finish_lifecycle") as finish:
            with self.assertRaises(tx.Hold):
                machine.LabHandle.finalize(handle, object())
            budget.begin_final(wall=wall - 6, monotonic=mono - 6)
            with self.assertRaises(tx.Hold):
                machine.LabHandle.finalize(handle, object())
            finish.assert_not_called()

    def test_pidfd_exit_race_esrch_only(self):
        # Linux may return ESRCH while the already-readable pidfd's
        # /proc entry disappears. Generic I/O/permission failures are not exit.
        import errno
        namespace = machine.current_pid_namespace()
        for where in ("stat", "namespace"):
            with self.subTest(where=where):
                backend, hold_w = _spawn()
                record = {"role": "acl", "pid": backend, "backend_start": BORN,
                          "cluster": CLUSTER, "generation": GENERATION,
                          "owner_process": os.getpid()}
                try:
                    binding = machine.bind_kernel_backend(record)
                    os.write(hold_w, b"x")
                    os.close(hold_w)
                    hold_w = None
                    original_read, original_link = Path.read_text, os.readlink
                    def read(path, *args, **kwargs):
                        if where == "stat" and str(path) == f"/proc/{backend}/stat":
                            raise ProcessLookupError(errno.ESRCH, "exited")
                        if where == "namespace" and str(path) == f"/proc/{backend}/stat":
                            # A valid stat from the instant before the exit.
                            fields = ["S"] + ["0"] * 18 + [binding["proc_start"]]
                            return f"{backend} (backend) " + " ".join(fields)
                        return original_read(path, *args, **kwargs)
                    def link(path, *args, **kwargs):
                        if where == "namespace" and str(path) == f"/proc/{backend}/ns/pid":
                            raise ProcessLookupError(errno.ESRCH, "exited")
                        return original_link(path, *args, **kwargs)
                    with patch.object(Path,"read_text",read), patch.object(os,"readlink",link):
                        receipt = machine.wait_kernel_backend(backend,lambda:2)
                    self.assertTrue(receipt["exited"])
                    self.assertTrue(binding["closed"])
                finally:
                    _stop(backend, hold_w) if hold_w is not None else os.waitpid(backend,0)
        with patch.object(Path,"read_text",side_effect=PermissionError(errno.EACCES,"blocked")):
            with self.assertRaisesRegex(tx.Hold,"R4G_R12_SESSION_UNKNOWN"):
                machine.kernel_backend_gone(123, "1", namespace)
        with patch.object(Path,"read_text",side_effect=OSError(errno.EIO,"unknown")):
            with self.assertRaisesRegex(tx.Hold,"R4G_R12_SESSION_UNKNOWN"):
                machine.kernel_backend_gone(123, "1", namespace)
        with self.assertRaisesRegex(tx.Hold,"R4G_R12_PID_NAMESPACE"):
            machine.kernel_backend_gone(123,"1","pid:[0]")

    def _clean(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = root / ("observer-ledgers-" + RUN)
        ledger.mkdir(mode=0o700)
        observer = root / ("observer-" + RUN)
        observer.mkdir(mode=0o700)
        roles = ("admin", "monitor", "checker", "witness", "peer", "parent_admin", "observer")
        owned = {role: _spawn() for role in roles + ("acl",)}
        first, first_w = _spawn()
        last, last_w = _spawn()
        stops = {pid: fd for pid, fd in owned.values()}
        stops[first] = first_w
        stops[last] = last_w
        self.addCleanup(lambda: [_stop(pid, fd) for pid, fd in list(stops.items())])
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

            def stopper():
                _stop(pid, hold)
                stops.pop(pid, None)

            conn._stop = stopper
            connects.append(pid)
            return conn, {"cluster": CLUSTER, "pid": pid, "generation": GENERATION}

        root_patch = patch.object(v, "ROOT", root)
        connect_patch = patch.object(coord, "_connect_ro", side_effect=connect)
        root_patch.start()
        connect_patch.start()
        self.addCleanup(root_patch.stop)
        self.addCleanup(connect_patch.stop)
        machine.begin_session_registry(_manifest(), _review())
        machine.begin_session_acquisitions(RUN)
        for role in roles:
            pid, _fd = owned[role]
            record = machine.observe_backend_session(
                admin, _manifest(), _review(), pid, lambda: 1, role=role,
                owner_process=os.getpid())
            machine.register_observed_session(record)
            acquired = {**record, "role": _ACQUIRE_ROLE[role]}
            binding = machine.bind_kernel_backend(acquired)
            _reserve_and_record(record, binding)
        machine.seal_session_inventory(_manifest())
        acl_pid, _acl_fd = owned["acl"]
        acl = {"role": "acl", "pid": acl_pid, "backend_start": BORN, "cluster": CLUSTER,
               "generation": GENERATION, "owner_process": 201}
        machine.append_acl_session(_manifest(), acl)
        _reserve_and_record(acl, machine.bind_kernel_backend(acl), source="ipc")
        machine.seal_session_records(_manifest())
        for pid, fd in list(owned.values()):
            _stop(pid, fd)
            stops.pop(pid, None)
        machine.close_session_registry()
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        coord.parent_final_sessions(_manifest(), _review(), run_dir,
                                    time.time() + 6, time.monotonic() + 6)
        published = machine.publish_session_final(_manifest())
        machine.readback_session_final(_manifest(), published)
        return root, ledger, observer, published

    def test_clean_publish_and_readback(self):
        _root, ledger, _observer, published = self._clean()
        self.assertTrue((ledger / "session-final.json").is_file())
        self.assertEqual(published["path"], str(ledger / "session-final.json"))
        self.assertFalse((_root / ("run-" + RUN) / "validation-complete.json").exists())
        final = json.loads((ledger / "session-final.json").read_text())
        acquired = machine.audit_ledger_acquisition_set(RUN)
        self.assertEqual(set(final["expected_pids"]), set(acquired))
        self.assertEqual(len(final["acquisitions"]), len(final["expected_pids"]))
        self.assertGreaterEqual(len(acquired), 10)

    def test_incomplete_inventory_acquisition_set_cannot_publish(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = root / ("observer-ledgers-" + RUN)
        ledger.mkdir(mode=0o700)
        roles = ("admin", "monitor", "checker", "witness", "peer", "parent_admin", "observer")
        owned = {role: _spawn() for role in roles + ("acl",)}
        first, first_w = _spawn()
        last, last_w = _spawn()
        stops = {pid: fd for pid, fd in owned.values()}
        stops[first] = first_w
        stops[last] = last_w
        self.addCleanup(lambda: [_stop(pid, fd) for pid, fd in list(stops.items())])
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

            def stopper():
                _stop(pid, hold)
                stops.pop(pid, None)

            conn._stop = stopper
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
            machine.begin_session_acquisitions(RUN)
            for pid, fd in list(owned.values()):
                _stop(pid, fd)
                stops.pop(pid, None)
            machine.close_session_registry()
            run_dir = root / ("run-" + RUN)
            run_dir.mkdir(mode=0o700)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                coord.parent_final_sessions(_manifest(), _review(), run_dir,
                                            time.time() + 6, time.monotonic() + 6)
            self.assertFalse((ledger / "session-final.json").exists())
            self.assertFalse((run_dir / "validation-complete.json").exists())

    def _hold(self, mutate):
        _root, ledger, _observer, published = self._clean()
        mutate(ledger)
        with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT|PIDFD"):
            machine.readback_session_final(_manifest(), published)
        self.assertFalse((_root / ("run-" + RUN) / "validation-complete.json").exists())

    def test_deleted_acquisition_is_hold(self):
        def mutate(ledger):
            next(ledger.glob("acquisition-final_confirm-*.json")).unlink()
        self._hold(mutate)

    def test_intent_owner_drift_is_hold(self):
        def mutate(ledger):
            path = next(ledger.glob("connect-intent-final_confirm-*.json"))
            value = json.loads(path.read_text())
            value["owner"] = 999999
            path.write_bytes(encode(value))
            os.chmod(path, 0o600)
        self._hold(mutate)

    def test_same_bytes_acquisition_inode_replace_is_hold(self):
        def mutate(ledger):
            path = next(ledger.glob("acquisition-final_confirm-*.json"))
            raw = path.read_bytes()
            path.unlink()
            path.write_bytes(raw)
            os.chmod(path, 0o600)
        self._hold(mutate)

    def test_extra_acquisition_file_is_hold(self):
        def mutate(ledger):
            ops.once(ledger / "acquisition-final_confirm-1.json", encode({"extra": True}))
        self._hold(mutate)

    def test_extra_kernel_pid_is_hold(self):
        def mutate(_ledger):
            kernel = machine.SESSION_KERNEL.get()
            sample = dict(next(iter(kernel.values())))
            sample["pid"] = 999999
            sample["closed"] = True
            kernel[999999] = sample
        self._hold(mutate)

    def test_closure_generation_drift_is_hold(self):
        def mutate(_ledger):
            machine.SESSION_FINAL.get()["closures"][0]["generation"] = "b" * 64
        self._hold(mutate)

    def test_session_originals_bind_and_reject_standalone_or_tamper(self):
        _root, ledger, observer, published = self._clean()
        inventory = machine.publish_session_originals(_manifest(), observer)
        originals = {
            "session-final.json": (observer / "session-final.json").read_bytes(),
            "session-originals.json": (observer / "session-originals.json").read_bytes(),
        }
        self.assertEqual(machine.verify_session_originals(RUN, originals)["run"], RUN)
        self.assertEqual(inventory["session_final_digest"], published["digest"])
        (ledger / "session-final.json").unlink()
        with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT"):
            machine.verify_session_originals(RUN, originals)
        self.assertIsNone(machine.verify_session_originals("b" * 64, {}))

    def test_trace_closes_exact_acquired_observer_monitor_witness_roles(self):
        from app import md08_f5n_r4g_trace as trace
        _root, _ledger, observer, _published = self._clean()
        machine.publish_session_originals(_manifest(), observer)
        originals = {
            name: (observer / name).read_bytes()
            for name in ("session-final.json", "session-originals.json")
        }
        review = {**_review(), "cluster": CLUSTER}
        roles = trace._sealed_role_pids(_manifest(), review)
        self.assertEqual(trace._archive_monitor_pid(roles[0], True, roles), roles[1])
        with self.assertRaisesRegex(tx.Hold, "VALIDATION_LEDGER_OBSERVER"):
            trace._archive_monitor_pid(roles[1], True, roles)
        trace._verify_session_closure(
            originals, _manifest(), review, *roles, {"entries": []})
        with self.assertRaisesRegex(tx.Hold, "SESSION_OBSERVER"):
            trace._verify_session_closure(
                originals, _manifest(), review, roles[1], roles[0],
                roles[2], {"entries": []})

    def test_trace_rejects_monitor_supervisor_instead_of_worker_owner(self):
        from app import md08_f5n_r4g_trace as trace
        _root, _ledger, observer, _published = self._clean()
        machine.publish_session_originals(_manifest(), observer)
        originals = {name: (observer / name).read_bytes()
                     for name in ("session-final.json", "session-originals.json")}
        review = {**_review(), "cluster": CLUSTER}
        roles = trace._sealed_role_pids(_manifest(), review)
        inventory, pids = machine.load_session_inventory(_manifest())
        monitor = inventory["sessions"]["monitor"]
        final = json.loads(originals["session-final.json"])
        acquired = next(item for item in final["acquisitions"] if item["pid"] == monitor["pid"])
        self.assertEqual(monitor["owner_process"], acquired["owner"])
        trace._verify_session_closure(originals, _manifest(), review, *roles, {"entries": []})
        # Exactly the previous synthetic run's divergence: backend PID and role
        # match, but the inventory names the supervisor rather than worker.
        wrong = {**inventory, "sessions": {
            **inventory["sessions"], "monitor": {
                **monitor, "owner_process": acquired["owner"] + 1}}}
        with patch.object(machine, "load_session_inventory", return_value=(wrong, pids)):
            with self.assertRaisesRegex(tx.Hold, "R4G_VALIDATION_SESSION_CLOSURE"):
                trace._verify_session_closure(originals, _manifest(), review, *roles, {"entries": []})

    def test_legacy_archive_set_without_session_final_stays_compatible(self):
        from app import md08_f5n_r4g_archive as archive
        self.assertIsNone(machine.verify_session_originals(RUN, {
            "fault.json": b"x", "session-ledger-bundle.json": b"y"}))
        source = Path(archive.__file__).read_text()
        self.assertIn("verify_session_originals", source)
        self.assertIn("session-originals.json", source)
        self.assertIn("require_live_session_originals", source)

    def test_live_completion_rejects_inactive_registry_and_standalone_final(self):
        from app import md08_f5n_r4g_archive as archive
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = root / ("observer-ledgers-" + RUN)
        ledger.mkdir(mode=0o700)
        observer = root / ("observer-" + RUN)
        observer.mkdir(mode=0o700)
        with patch.object(v, "ROOT", root):
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.require_live_session_originals(RUN, {})
        _root, ledger, observer, published = self._clean()
        inventory = machine.publish_session_originals(_manifest(), observer)
        originals = {
            "session-final.json": (observer / "session-final.json").read_bytes(),
            "session-originals.json": (observer / "session-originals.json").read_bytes(),
        }
        self.assertEqual(machine.require_live_session_originals(RUN, originals)["run"], RUN)
        standalone = {"session-final.json": originals["session-final.json"]}
        with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN|SESSION_SEAL_DRIFT"):
            machine.require_live_session_originals(RUN, standalone)
        (ledger / "session-registry.json").unlink()
        with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
            machine.require_live_session_originals(RUN, originals)
        source = Path(archive.__file__).read_text()
        self.assertIn("require_live_session_originals", source)
        prior = source.split("def verify_prior_archive", 1)[1]
        self.assertIn("_sources", prior)
        self.assertEqual(inventory["session_final_digest"], published["digest"])
        source = Path(archive.__file__).read_text()
        self.assertIn("require_live_session_originals", source)

    def test_marker_without_session_originals_is_not_legacy(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = root / ("observer-ledgers-" + RUN)
        ledger.mkdir(mode=0o700)
        with patch.object(v, "ROOT", root):
            machine.begin_session_acquisitions(RUN)
            self.assertTrue((ledger / "session-registry.json").is_file())
            self.assertFalse((ledger / "session-final.json").exists())
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.verify_session_originals(RUN, {})
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.require_live_session_originals(RUN, {})
            (ledger / "session-registry.json").unlink()
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.require_live_session_originals(RUN, {})

    def test_unreserved_intent_cannot_approve_acquisition(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ledger = root / ("observer-ledgers-" + RUN)
        ledger.mkdir(mode=0o700)
        with patch.object(v, "ROOT", root):
            machine.begin_session_acquisitions(RUN)
            ops.once(ledger / "connect-intent-checker_work-0.json", encode({
                "run": RUN, "role": "checker_work", "owner": os.getpid(), "seq": 0,
                "production_admission": "HOLD"}))
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.claim_connect_intent(_manifest(), "checker_work", os.getpid())
            ready_r, ready_w = os.pipe()
            done_r, done_w = os.pipe()
            child = os.fork()
            if child == 0:
                os.close(ready_r)
                os.close(done_w)
                os.read(done_r, 1)
                try:
                    claimed = machine.claim_connect_intent(
                        _manifest(), "final_observer", os.getpid())
                    os.write(ready_w, b"1" if claimed.name.startswith("connect-intent-final_observer-") else b"0")
                except Exception:
                    os.write(ready_w, b"E")
                os._exit(0)
            os.close(ready_w)
            os.close(done_r)
            machine.reserve_connect_intent(_manifest(), "final_observer", child)
            os.write(done_w, b"1")
            os.close(done_w)
            os.waitpid(child, 0)
            self.assertEqual(os.read(ready_r, 1), b"1")
            os.close(ready_r)
            with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                machine.record_parent_acquisition(
                    _manifest(),
                    {"role": "checker_work", "pid": 77, "backend_start": BORN,
                     "cluster": CLUSTER, "generation": GENERATION,
                     "owner_process": os.getpid()},
                    {"proc_start": "1", "proc_parent": os.getpid(),
                     "postmaster_pid": os.getpid(), "postmaster_start": "1",
                     "namespace": machine.current_pid_namespace()},
                    intent="connect-intent-checker_work-0.json", source="ipc")

    def test_socketpair_peercred_requires_live_child_and_channel(self):
        import socket
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        hold_r, hold_w = os.pipe()
        pid = os.fork()
        if pid == 0:
            left.close()
            os.close(hold_w)
            os.read(hold_r, 1)
            os._exit(0)
        right.close()
        os.close(hold_r)
        try:
            creds = left.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            import struct
            peer = struct.unpack("3i", creds)[0]
            self.assertEqual(peer, os.getpid())
            token = coord.PARENT_SUPERVISION.set({
                "parent_pid": os.getpid(), "runner_channel": left,
                "child": type("Child", (), {"pid": pid, "ipc": None})(),
                "manager": None, "checker_channel": None, "checker": None})
            try:
                self.assertEqual(coord._owned_channel_child(left), pid)
                self.assertEqual(coord._confirm_reserve_owner(
                    left, {"session_reserve": "acl", "role": "checker_work", "pid": pid}), pid)
                with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
                    coord._confirm_reserve_owner(
                        left, {"session_reserve": "checker_work", "role": "checker_work",
                               "pid": os.getpid()})
            finally:
                coord.PARENT_SUPERVISION.reset(token)
        finally:
            os.write(hold_w, b"x")
            os.close(hold_w)
            os.waitpid(pid, 0)


class CloseoutConnections(TestCase):
    def test_normal_runner_exit_consumed_before_monitor_wait(self):
        from app import md08_f5n_r4g_reap as reap
        with reap.ParentExecution(time.time()+8, time.monotonic()+8) as parent:
            channel, child = parent.launch("runner", lambda sock: d._send(
                sock, {"digest": RUN}, lambda: 1))
            state = {"manager": parent, "child": child, "runner_channel": channel,
                     "closed": True}
            token = coord.PARENT_SUPERVISION.set(state)
            try:
                self.assertEqual(coord.wait_supervised(child, 2), 0)
                reply = coord.recv_runner(channel, child, parent.guard)
                self.assertEqual(coord.retire_runner_channel(channel, child, reply), RUN)
                self.assertIsNone(state["runner_channel"])
                self.assertGreater(coord.parent_guard(), 0)
            finally:
                coord.PARENT_SUPERVISION.reset(token)

    def test_checker_wait_precedes_manager_exit_in_fixed_parent(self):
        import ast
        import inspect
        from app import md08_f5n_r4g_reap as reap, md08_f5n_r4g_sql as sql
        tree = ast.parse(inspect.getsource(coord.parent_run))
        scope = next(node for node in ast.walk(tree) if isinstance(node, ast.With)
                     and isinstance(node.items[0].context_expr, ast.Name)
                     and node.items[0].context_expr.id=="manager")
        checker_waits = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                         and isinstance(node.func, ast.Name) and node.func.id=="wait_supervised"
                         and isinstance(node.args[0], ast.Name) and node.args[0].id=="checker"]
        self.assertEqual(len(checker_waits), 1)
        self.assertIn(checker_waits[0], list(ast.walk(scope)))
        with reap.ParentExecution(time.time()+8, time.monotonic()+8) as parent:
            runner_channel, runner = parent.launch("runner", lambda sock: d._send(
                sock, {"digest": RUN}, lambda: 1))
            checker_channel, checker = sql.launch(lambda sock: None)
            state = {"manager": parent, "child": runner, "runner_channel": runner_channel,
                     "checker": checker, "checker_channel": checker_channel, "closed": True}
            token = coord.PARENT_SUPERVISION.set(state)
            try:
                self.assertEqual(coord.wait_supervised(runner, 2), 0)
                coord.retire_runner_channel(runner_channel, runner,
                                            coord.recv_runner(runner_channel, runner, parent.guard))
                self.assertEqual(coord.wait_supervised(checker, parent.guard()), 0)
            finally:
                coord.PARENT_SUPERVISION.reset(token)
                checker_channel.close()
                if checker.poll() is None:
                    reap.recover({"checker": checker}, time.time()+2, time.monotonic()+2)
        self.assertEqual(checker.poll(), 0)

    def test_abnormal_or_unconsumed_runner_never_retired(self):
        import socket
        for kind in ("early", "live", "failed", "reply", "trailing", "partial", "peer"):
            with self.subTest(kind=kind):
                left, right = socket.socketpair()
                child = SimpleNamespace(poll=lambda: None if kind=="live" else 1 if kind=="failed" else 0)
                state = {"child": child, "runner_channel": left, "closed": kind!="early"}
                token = coord.PARENT_SUPERVISION.set(state)
                try:
                    if kind=="trailing":
                        right.sendall(b"x")
                    if kind!="peer":
                        right.close()
                    if kind=="partial":
                        coord._app_rx(left).extend(b"x")
                    with self.assertRaises(tx.Hold):
                        coord.retire_runner_channel(left, child,
                            {"digest": "bad"} if kind=="reply" else {"digest": RUN})
                    self.assertIs(state["runner_channel"], left)
                finally:
                    coord.PARENT_SUPERVISION.reset(token)
                    left.close()
                    right.close()

    def test_timeout_final_observation_matches_baseline_not_inverse(self):
        review = {**_review(), "installed_catalog": "b"*64, "rollback_catalog": "c"*64}
        for scenario, expected in (("forward_verified", "b"*64),
                                   ("forward_timeout_inverse_verified", CATALOG),
                                   ("commit_uncertain_inverse_verified", "c"*64)):
            manifest = {**_manifest(), "scenario": scenario}
            self.assertEqual(machine.expected_session_catalog(manifest, review, final=False), CATALOG)
            self.assertEqual(machine.expected_session_catalog(manifest, review, final=True), expected)
            admin = _Admin(99, absent={42: True})
            if scenario=="forward_timeout_inverse_verified":
                self.assertEqual(machine.observe_owned_sessions(admin, manifest, review,
                                    [42], lambda: 1, final=True)[2], CATALOG)
            else:
                with self.assertRaisesRegex(tx.Hold, "CATALOG_DRIFT"):
                    machine.observe_owned_sessions(admin, manifest, review, [42], lambda: 1, final=True)

    def test_commit_witness_uses_monitor_not_ledger_observer(self):
        from app import md08_f5n_r4g_trace as trace
        from test_md08f5n_r4gr2 import CommitWitness
        fixture = CommitWitness()
        fixture.setUp()
        roles = (10, 9, 11)
        pid = trace._archive_monitor_pid(10, True, roles)
        trace.verify_commit_observation(fixture.observation, fixture.candidate, fixture.intent,
                                       fixture.proof, fixture.review, monitor_pid=pid)
        with self.assertRaisesRegex(tx.Hold, "PG_COMMIT_NOT_WITNESSED"):
            trace.verify_commit_observation(fixture.observation, fixture.candidate, fixture.intent,
                                           fixture.proof, fixture.review, monitor_pid=10)
        for invalid in (None, (10, 10, 11), (10, 9, 0)):
            with self.assertRaisesRegex(tx.Hold, "VALIDATION_ROLE_INVENTORY"):
                trace._archive_monitor_pid(10, True, invalid)
        self.assertEqual(trace._archive_monitor_pid(10, False, None), 10)


class InverseSQLConnection(TestCase):
    """Exercise the actual forked SQL protocol; no PG or production connection."""

    def run_sql(self, phase, scenario, work):
        from app import md08_f5n_r4g_sql as sql
        from test_md08f5n_r4gr6 import SyntheticDriver
        wall, mono = time.time()+20, time.monotonic()+20
        def left():
            return min(wall-time.time(), mono-time.monotonic())
        def verify(db, program, guard):
            guard()
            self.assertTrue(program.phase in (None, phase))
        channel, child = sql.launch(lambda sock: sql.serve(
            sock, SyntheticDriver(),
            {"pid": 55, "cluster": CLUSTER, "generation": GENERATION},
            phase, scenario, (wall, mono), left, verify_commit=verify))
        session = sql.ACLSession(channel, child, left, bind_deadline=True)
        session.acl_forward = phase == "forward"
        try:
            self.assertEqual(session.call({"op": "ready"}).fetchone(),
                             (55, CLUSTER, GENERATION))
            work(session)
        finally:
            session.close()
            self.assertIsNotNone(child.poll())

    def test_timeout_only_after_admin_and_preflight(self):
        from app import md08_f5n_r4g_trace as trace
        with patch.object(d, "SQL_MILLISECONDS", 200), trace.collect() as t:
            t.phase = "forward"
            def work(s):
                trace.note("session_open", s)
                s.execute("BEGIN")
                tx._admin(s)
                s.execute(tx.PREFLIGHT)
                self.assertIsNone(t.fault)
                with self.assertRaisesRegex(tx.Hold, "SQL_OUTCOME_UNCERTAIN"):
                    s.execute(tx.INSTALL[0])
                self.assertTrue(t.fault["timeout"])
                self.assertFalse(t.fault["fully_dispatched_commit"])
            self.run_sql("forward", "forward_timeout_inverse_verified", work)

    def test_aborted_inverse_preflight_and_empty_commit(self):
        def work(s):
            s.execute("BEGIN")
            tx._admin(s)
            s.execute(tx.PREFLIGHT)
            s.execute("COMMIT")
            self.assertFalse(s.failed)
        self.run_sql("inverse", "forward_timeout_inverse_verified", work)

    def test_committed_inverse_guard_and_full_remove(self):
        def work(s):
            s.execute("BEGIN")
            tx._admin(s)
            for statement in tx.REMOVE:
                s.execute(statement)
            s.execute(tx.PREFLIGHT)
            s.execute("COMMIT")
            self.assertFalse(s.failed)
        self.run_sql("inverse", "commit_uncertain_inverse_verified", work)

    def test_inverse_cannot_skip_revoke_guard(self):
        def work(s):
            s.execute("BEGIN")
            tx._admin(s)
            s.execute(tx.REMOVE[0])
            with self.assertRaises(tx.Hold):
                s.execute(tx.REMOVE[2])
        self.run_sql("inverse", "commit_uncertain_inverse_verified", work)
