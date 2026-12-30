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

    def test_legacy_archive_set_without_session_final_stays_compatible(self):
        from app import md08_f5n_r4g_archive as archive
        self.assertIsNone(machine.verify_session_originals(RUN, {
            "fault.json": b"x", "session-ledger-bundle.json": b"y"}))
        source = Path(archive.__file__).read_text()
        self.assertIn("verify_session_originals", source)
        self.assertIn("session-originals.json", source)
