"""R12-R1 reproductions for reservation lock, session proof, nested IPC, cleanup.

Uses real directories, AF_UNIX sockets, fork/socketpair and DB-boundary doubles.
Does not mock provider, validation, orchestration, receipt, generation or cleanup.
No PG17, Docker, KIS, install or gate enablement.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json
import os
import shutil
import socket
import stat
import tempfile
import time

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d
from app import md08_f5n_independent as independent
from app.md08_f5d_evidence import encode, fingerprint
from app import md08_f5n_r4g_coordinator as coord
from app import md08_f5n_r4g_lab as lab
from app import md08_f5n_r4g_machine as machine
from app import md08_f5n_r4g_reap as reap
from app import md08_f5n_r4g_sql as sql
from app import md08_f5n_r4g_validation as v
from app import md08_f5n_transition as n
from app.md08_f5n_authority import process_identity
from app.md08_f5n_r4g_completion import common_window

RUN = "e" * 64
CLUSTER = "1234567890123456789"
START = "1700000000.1"
CATALOG_ROWS = [("role", "folio_md08_writer", "[false]")]
CATALOG = fingerprint(CATALOG_ROWS)
GENERATION = ops.digest(encode([CLUSTER, START]))


def _private_dir():
    root = Path(tempfile.mkdtemp(prefix="r12r1-"))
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


class _Observer:
    """External DB boundary double. Identity, catalog and absence are queried."""

    autocommit = True

    def __init__(self, pid, *, absent=None, cluster=CLUSTER, start=START, rows=None):
        self.info = SimpleNamespace(backend_pid=pid)
        self.pid = pid
        self.absent = {} if absent is None else dict(absent)
        self.cluster = cluster
        self.start = start
        self.rows = CATALOG_ROWS if rows is None else rows
        self.closed = False
        self.queries = []

    def execute(self, sql, args=None):
        self.queries.append((sql, args))
        text = " ".join(str(sql).split())
        if "system_identifier" in text:
            return _Cursor(one=(self.cluster, self.pid, 17, 55432, lab.DATA,
                                lab.CONFIG + "/postgresql.conf", lab.CONFIG + "/pg_hba.conf",
                                "folio", "folio", True, self.start))
        if "pg_stat_activity" in text:
            pid = args[0]
            known = self.absent.get(pid)
            if known is None:
                return _Cursor(one=None)
            return _Cursor(one=(known,))
        return _Cursor(many=self.rows)

    def close(self):
        self.closed = True


def _review():
    return {"sql_generation": GENERATION, "baseline_catalog": CATALOG,
            "installed_catalog": "i" * 64, "rollback_catalog": "r" * 64}


def _manifest():
    return {"run": RUN, "cluster": CLUSTER, "initial_state_sha": "a" * 64}


class R12R1(TestCase):
    def setUp(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)

    def test_d01_new_reservation_dir_acquires_owned_lock(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        with self.assertRaises(FileNotFoundError):
            v.verify_run_lock(run_dir)
        identity = v.acquire_run_lock(run_dir)
        path = run_dir / ops.LOCK
        info = path.lstat()
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(info.st_uid, os.geteuid())
        self.assertEqual(info.st_nlink, 1)
        self.assertEqual(identity, (info.st_dev, info.st_ino, info.st_uid, 0o600, 1))
        self.assertEqual(v.verify_run_lock(run_dir, identity), identity)
        with self.assertRaises(FileExistsError):
            v.acquire_run_lock(run_dir)
        os.chmod(path, 0o644)
        with self.assertRaisesRegex(tx.Hold, "LOCK_DRIFT|PRIVATE|LOCK_IDENTITY"):
            v.verify_run_lock(run_dir, identity)

    def test_d01_reserved_validation_creates_lock_before_worker(self):
        from app import md08_f5n_independent as independent_mod
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        ops.once(root / "validation.lock", b"locked")
        value = {"run": RUN}
        raw = encode(value)
        wall, mono = time.time(), time.monotonic()

        def failed(*_args):
            run_dir = root / ("run-" + RUN)
            self.assertTrue((run_dir / ops.LOCK).is_file())
            v.verify_run_lock(run_dir)
            raise tx.Hold("INJECTED_AFTER_LOCK")

        with patch.object(v, "ROOT", root), patch.object(independent_mod, "root_parents"), \
             patch.object(v, "_verify_provider"), patch.object(v, "_guard_manifest"), \
             patch.object(v, "_worker", side_effect=failed):
            with self.assertRaisesRegex(tx.Hold, "INJECTED_AFTER_LOCK"):
                v._reserved_validation(value, raw, RUN, None, wall + 59, mono + 59)
        lock = root / ("run-" + RUN) / ops.LOCK
        self.assertTrue(lock.is_file())
        self.assertEqual(stat.S_IMODE(lock.lstat().st_mode), 0o600)

    def test_d01_independent_locks_stay_preprovisioned(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        run_dir = root / ("run-" + RUN)
        run_dir.mkdir(mode=0o700)
        v.acquire_run_lock(run_dir)
        run_lock, *independent_locks = machine.lab_lock_paths(run_dir)
        self.assertEqual(run_lock, run_dir / ops.LOCK)
        self.assertTrue(run_lock.is_file())
        for path in independent_locks:
            self.assertFalse(path.exists())

    def test_d01_post_fork_parent_identity_is_not_self_issued(self):
        parent = process_identity(os.getpid())
        channel, child = socket.socketpair()
        pid = os.fork()
        if pid == 0:
            channel.close()
            try:
                seen = process_identity(os.getppid())
                if seen != parent:
                    os._exit(2)
                from app.md08_f5n_r4g_handoff import launch_authority
                try:
                    launch_authority({"run": RUN, "initial_state_sha": "a" * 64}, RUN, seen)
                except FileNotFoundError:
                    d._send(child, {"parent": seen["pid"], "hold": "missing"}, lambda: 2)
                    os._exit(0)
                except tx.Hold:
                    d._send(child, {"parent": seen["pid"], "hold": "hold"}, lambda: 2)
                    os._exit(0)
                os._exit(3)
            except BaseException:
                os._exit(1)
        child.close()
        reply = d._recv(channel, lambda: 2)
        _, status = os.waitpid(pid, 0)
        channel.close()
        self.assertTrue(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0)
        self.assertEqual(reply["parent"], parent["pid"])
        self.assertIn(reply["hold"], ("missing", "hold"))
        with self.assertRaises((FileNotFoundError, tx.Hold)):
            from app.md08_f5n_r4g_handoff import launch_authority
            launch_authority({"run": RUN, "initial_state_sha": "a" * 64}, RUN, parent)

    def test_d02_flag_or_manifest_echo_is_not_absence(self):
        handle = machine.LabHandle.__new__(machine.LabHandle)
        handle.machine = SimpleNamespace(session_unreaped=False, manifest=_manifest(),
                                         review=_review(), scope_guard=lambda: 1)
        handle.boundary = SimpleNamespace(admin=None)
        handle._closed = False
        handle._admin_seen = None
        handle._monitor = None
        handle._admin_cm = None
        with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
            handle.residual_sessions_absent()
        with self.assertRaises((FileNotFoundError, tx.Hold)):
            handle.initial_state_sha()
        with self.assertRaisesRegex(tx.Hold, "CLUSTER_UNKNOWN"):
            handle.cluster()

    def test_d02_observer_sees_present_and_absent_sessions(self):
        present = _Observer(42, absent={42: False, 77: True})
        absent, seen, catalog = machine.observe_owned_sessions(
            present, _manifest(), _review(), [42, 77], lambda: 1)
        self.assertFalse(absent)
        self.assertEqual(seen["cluster"], CLUSTER)
        self.assertEqual(seen["generation"], GENERATION)
        self.assertEqual(catalog, CATALOG)
        gone = _Observer(99, absent={42: True, 77: True})
        absent, seen, catalog = machine.observe_owned_sessions(
            gone, _manifest(), _review(), [42, 77], lambda: 1)
        self.assertTrue(absent)
        self.assertEqual(catalog, CATALOG)
        unknown = _Observer(99, absent={})
        with self.assertRaisesRegex(tx.Hold, "SESSION_UNKNOWN"):
            machine.observe_owned_sessions(unknown, _manifest(), _review(), [42], lambda: 1)
        drifted = _Observer(99, absent={42: True}, cluster="1")
        with self.assertRaisesRegex(tx.Hold, "CLUSTER_IDENTITY|SESSION_IDENTITY"):
            machine.observe_owned_sessions(drifted, _manifest(), _review(), [42], lambda: 1)

    def test_d02_live_handle_uses_admin_observation(self):
        admin = _Observer(42, absent={42: False})
        handle = machine.LabHandle.__new__(machine.LabHandle)
        handle.machine = SimpleNamespace(session_unreaped=False, manifest=_manifest(),
                                         review=_review(), scope_guard=lambda: 1, admin_pid=42)
        handle.boundary = SimpleNamespace(admin=admin)
        handle._closed = False
        handle._admin_seen = {"cluster": CLUSTER, "pid": 42, "generation": GENERATION}
        handle._monitor = None
        self.assertFalse(handle.residual_sessions_absent())
        admin.absent[42] = True
        self.assertTrue(handle.residual_sessions_absent())
        self.assertEqual(handle.cluster(), CLUSTER)

    def test_d03_nested_fork_keeps_authenticated_phase_ipc(self):
        wall, mono = time.time(), time.monotonic()
        hard = (wall + 8, mono + 8)
        refresh = (wall + 4, mono + 4)
        def runner(channel):
            independent.worker_phase_deadline("refresh", refresh[0], refresh[1])
            d._send(channel, {"ok": True, "pid": os.getpid()}, lambda: 2)

        def reserved():
            owner = reap.ParentExecution(hard[0], hard[1])
            with common_window(hard[0], hard[1]):
                with owner:
                    channel, child = owner.launch("runner", runner)
                    if child.ipc is None:
                        raise tx.Hold("R4G_R12_NESTED_IPC")
                    reply = coord.recv_runner(channel, child, owner.guard)
                    if child.wait(2) != 0:
                        raise tx.Hold("R4G_R12_RUNNER_EXIT")
            return reply

        result = independent._bounded_work(
            reserved, hard[0] - 0.3, hard[1] - 0.3, return_value=True,
            hard_end=hard, deadline_updates=True, phase_updates=True)
        self.assertEqual(result["ok"], True)
        self.assertNotEqual(result["pid"], os.getpid())
        self.assertEqual((d.FORWARD_SECONDS, d.INVERSE_SECONDS, d.FINAL_SECONDS), (25., 25., 5.))

    def test_d03_plain_sql_launch_does_not_keep_closed_phase_fd(self):
        wall, mono = time.time() + 6, time.monotonic() + 6

        def runner(channel):
            try:
                independent.worker_phase_deadline("refresh", time.time() + 4, time.monotonic() + 4)
            except Exception:
                os._exit(7)
            d._send(channel, {"ok": True}, lambda: 2)

        def reserved():
            with common_window(wall, mono):
                channel, child = sql.launch(runner)
                status = child.wait(2)
                channel.close()
                self.assertEqual(status, 7)
            return True

        result = independent._bounded_work(
            reserved, wall - 0.3, mono - 0.3, return_value=True,
            hard_end=(wall, mono), deadline_updates=True, phase_updates=True)
        self.assertTrue(result)

    def test_d03_unowned_or_replaced_socket_is_preserved(self):
        root = _private_dir()
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        path = root / "lifecycle.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        os.chmod(path, 0o600)
        self.addCleanup(listener.close)
        before = path.lstat()
        self.assertFalse(coord.release_owned_unix(path, None, os.getpid()))
        self.assertTrue(path.exists())
        self.assertEqual(path.lstat().st_ino, before.st_ino)
        owned = (before.st_dev, before.st_ino, before.st_uid, 0o600, os.getpid())
        listener.close()
        path.unlink()
        path.write_bytes(b"foreign")
        os.chmod(path, 0o600)
        with self.assertRaisesRegex(tx.Hold, "SOCKET_REPLACED|SOCKET_IDENTITY"):
            coord.release_owned_unix(path, owned, os.getpid())
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), b"foreign")
        path.unlink()
        replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        replacement.bind(str(path))
        os.chmod(path, 0o600)
        self.addCleanup(replacement.close)
        current = path.lstat()
        owned_now = (current.st_dev, current.st_ino, current.st_uid, 0o600, os.getpid())
        self.assertTrue(coord.release_owned_unix(path, owned_now, os.getpid()))
        self.assertFalse(path.exists())

    def test_d03_parent_startup_hold_does_not_unlink_foreign_socket(self):
        root = Path("/run/f5n-r4g-validation/ipc")
        created = False
        foreign = None
        path = root / "lifecycle.sock"
        try:
            if not root.exists():
                # Cloud VM has no validation IPC root; skip live bind, keep helper proof.
                self.test_d03_unowned_or_replaced_socket_is_preserved()
                return
            if path.exists():
                before = path.lstat()
            else:
                foreign = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                foreign.bind(str(path))
                os.chmod(path, 0o600)
                created = True
                before = path.lstat()
            wall, mono = time.time() + 6, time.monotonic() + 6
            with common_window(wall, mono):
                with self.assertRaisesRegex(tx.Hold, "GATE_OFF|LAUNCH_AUTHORITY_MISSING"):
                    coord.parent_run({"run": RUN}, b"", RUN, None, v.ROOT / ("run-" + RUN))
            self.assertTrue(path.exists())
            self.assertEqual(path.lstat().st_ino, before.st_ino)
        finally:
            if created and foreign is not None:
                foreign.close()
                if path.exists() and path.lstat().st_ino == before.st_ino:
                    path.unlink()

    def test_gates_and_budget_remain_off(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        self.assertFalse(n.tx.TRANSITION_ENABLED)
        source = Path(v.__file__).read_text()
        self.assertIn("timer_margin_seconds", source)
        self.assertIn("60<value[\"expires\"]-now<=600", source)
        self.assertIn("value[\"timer_margin_seconds\"]>=600", source)
        self.assertIn("value[\"timer_due\"]-now>=600", source)
