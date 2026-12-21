"""Offline only. No Docker daemon, credentials, network, DB or existing registry."""
import ast
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import md08_f5d_ops as o, md08_f5d_transition as t, md08_f5d_worker as w
from app.md08_f5d_host import SupervisorHost
from app.md08_f5d_relay import writer_options, FixedRelay, DB, HTTPS


def run_spec():
    return o.Run("F5D-"+"1"*32, *["00000000-0000-4000-8000-00000000000"+i for i in "12"],
                 "KR:005930", "00000000-0000-4000-8000-000000000003",
                 "2025-01-01", "2025-12-31", "2025-09-23", "2025-12-31",
                 int(time.time())+300, "a"*64, "sha256:"+"b"*64, "c"*40, "d"*64)


def units():
    result = {}
    for name, service in o.UNITS.items():
        result[name] = dict(Id=name, Unit=service, LoadState="loaded", ActiveState="active",
                            SubState="waiting", due_epoch=int(time.time())+800)
        result[service] = dict(Id=service, LoadState="loaded", ActiveState="inactive", SubState="dead")
    return result


class Cases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.pending = self.root / "pending.json"
        self.r = run_spec()
        self.cid = "e"*64
        self.obj = dict(Id=self.cid, Image=self.r.image, Name="/md08-f5d-"+self.r.uid,
                        Config={"Labels": {"folio.md08.f5d": self.r.uid}},
                        State={"Status": "created"},
                        HostConfig=dict(NetworkMode="none", ReadonlyRootfs=True, Privileged=False,
                                        RestartPolicy={"Name": "no"}, LogConfig=o.LOG))
        self.good = o.Observation(self.r.uid, "REQUEST_ATTEMPTED", 1, "f"*64, "f"*64,
                                  "CONFIRMED", "ADVANCED_ONCE", "EXIT_0")
        h = self.h = Mock()
        h.schedule.return_value = units(), []
        h.snapshot.return_value = self.r.snapshot
        for name in ("verify_owner_and_release", "verify_policy", "lease", "absent",
                     "md06_idle", "revoke_and_check"):
            getattr(h, name).return_value = True
        h.create_stopped.return_value = self.cid
        h.inspect.return_value = self.obj
        h.poll.return_value = 0
        h.observe.return_value = self.good

    def launch(self, spec=None):
        with patch.object(o, "ENABLED", True):
            return o._supervise(self.root, self.h, spec or self.r)

    def recover(self):
        with patch.object(o, "ENABLED", True):
            return o._finish(self.root, self.h, self.r, True)

    def test_off(self):
        for call in (lambda: o.supervise(self.h, self.r), lambda: t.transition(None, None),
                     lambda: t.lease(None, None, None), lambda: t.revoke(None, None),
                     lambda: w.collect(*([None]*6))):
            with self.assertRaises(o.Hold):
                call()
        self.assertEqual(self.h.mock_calls, [])

    def test_exactly_once(self):
        self.assertEqual(self.launch(), "COMMITTED")
        self.assertFalse(self.pending.exists())
        self.h.remove_exact.assert_called_once_with(self.r, self.cid)
        for spec in (self.r, replace(self.r, approval="F5D-"+"2"*32)):
            with self.assertRaises(FileExistsError):
                self.launch(spec)
        self.h.start.assert_called_once()

    def test_reject_pins(self):
        for change in [dict(key="KR:OTHER"), dict(start="2025-09-24"), dict(snapshot=""),
                       dict(approval="F5B"), dict(expiry=0), dict(expiry=int(time.time())+900)]:
            with self.assertRaises(o.Hold):
                self.launch(replace(self.r, **change))
        self.h.lease.assert_not_called()

    def test_schedule(self):
        for timer in o.UNITS:
            facts = units()
            facts[timer]["due_epoch"] = 1600
            o.quiet(facts, [], 1000)
            with self.assertRaises(o.Hold):
                o.quiet(facts, [], 1000.01)
            facts[timer]["Unit"] = "unknown"
            with self.assertRaises(o.Hold):
                o.quiet(facts, [], 1000)
        with self.assertRaises(o.Hold):
            o.quiet(units(), ["backup"], 0)

    def test_priority(self):
        self.h.md06_idle.side_effect = [True, False]
        with self.assertRaises(o.Hold):
            self.launch()
        self.h.start.assert_not_called()
        self.h.inspect.return_value = None
        self.h.observe.return_value = replace(self.good, intent="NONE", charged=0, commit="NONE",
                                               progress="UNCHANGED", terminal="NEVER_STARTED")
        self.assertEqual(self.recover(), "UNSTARTED")
        self.h.lease.assert_called_once()

    def test_partial_lease(self):
        self.h.lease.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.launch()
        self.assertTrue(self.pending.exists())
        self.h.revoke_and_check.assert_called_once()
        self.h.remove_exact.assert_not_called()

    def test_foreign(self):
        self.obj["Image"] = "wrong"
        with self.assertRaises(o.Hold):
            self.launch()
        self.h.remove_exact.assert_not_called()
        self.assertTrue(self.pending.exists())

    def test_after_commit(self):
        self.h.observe.return_value = replace(self.good, progress="UNCHANGED")
        with self.assertRaises(o.Hold):
            self.launch()
        with self.assertRaises(o.Hold):
            self.launch()
        self.assertEqual(o.read(self.pending), self.r.encode())
        self.h.start.assert_called_once()

    def test_partial_receipt(self):
        path = self.root / (self.r.uid + ".result")
        o.once(path, b"x")
        with self.assertRaises(o.Hold):
            self.launch()
        self.assertTrue(self.pending.exists())
        self.assertEqual(o.read(path), b"x")

    def test_unlink_crash(self):
        with patch.object(Path, "unlink", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.launch()
        self.h.inspect.return_value = None
        self.assertEqual(self.recover(), "COMMITTED")
        self.h.start.assert_called_once()

    def test_reconciliation(self):
        for change in [dict(charged=True), dict(charged=2), dict(commit="UNKNOWN"),
                       dict(binding="other"), dict(database_rows="a"*64),
                       dict(terminal="STREAM_FAILED"), dict(intent="NONE")]:
            with self.assertRaises(o.Hold):
                o.reconcile(self.r, replace(self.good, **change), True)

    def test_guard(self):
        with o.locked(self.root):
            with self.assertRaises(BlockingIOError), o.locked(self.root):
                self.fail()
        self.pending.symlink_to("missing")
        with self.assertRaises(o.Hold):
            self.launch()
        self.h.lease.assert_not_called()

    def test_timeout(self):
        self.h.poll.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.launch()
        self.h.revoke_and_check.assert_called_once()
        self.h.remove_exact.assert_called_once()
        self.assertTrue(self.pending.exists())

    def test_binding(self):
        self.h.owner_record.return_value = self.r.encode()
        self.h.current_binding.return_value = self.r.release, self.r.image, self.r.evidence
        self.h.reviewed_state_matches.return_value = True
        host = SupervisorHost(self.h)
        self.assertTrue(host.matches_binding(self.r))
        self.assertFalse(host.matches_binding(replace(self.r, expiry=1)))

    def test_tls(self):
        options = writer_options(5555)
        self.assertEqual((options["sslmode"], options["channel_binding"], options["hostaddr"]),
                         ("verify-full", "require", "127.0.0.1"))
        for name, ip in [(DB, "8.8.8.8"), (HTTPS, "127.0.0.1"), (HTTPS, "192.168.1.1")]:
            with self.assertRaises(o.Hold):
                FixedRelay(self.root, name, ip, time.monotonic()+10)

    def test_hba(self):
        raw = b"local all all reject\n"*7
        plan = t.Plan(t.Config(raw, b"ssl = off\n"), "10.1.1.2", o.digest(raw), "b"*64, "c"*64)
        result = plan.candidate()
        self.assertTrue(result.hba.endswith(raw))
        self.assertIn(b"10.1.1.2/32 scram-sha-256", result.hba)
        self.assertEqual(len(result.hba.splitlines()), 12)
        with self.assertRaises(o.Hold):
            replace(plan, before_digest="a"*64).candidate()

    def test_sql_parity(self):
        src = ast.parse((ROOT/"app/md08_c5f2c2_restricted_db.py").read_text())
        expected = next(ast.literal_eval(x.value) for x in src.body if isinstance(x, ast.Assign)
                        and getattr(x.targets[0], "id", None) == "CANDIDATE_SQL")
        self.assertEqual(t.INSTALL[-len(expected):], expected)
        self.assertIn("NOLOGIN", t.INSTALL[2])
        self.assertNotIn("CASCADE", " ".join(t.REMOVE))
        self.assertNotIn("_ci", " ".join(t.INSTALL))

    def test_transaction_order(self):
        site = Mock()
        db = Mock()
        db.transaction.return_value = nullcontext()
        db.execute.return_value.fetchone.return_value = (True,)
        site.local_admin.side_effect = lambda: nullcontext(db)
        site.maintenance.side_effect = lambda *a: nullcontext()
        for method in ("quiet", "config_matches", "verify_certificate_and_source", "compare_replace_reload",
                       "probe_new_connections"):
            getattr(site, method).return_value = True
        site.catalog_digest.return_value = "c"*64
        raw = b"local all all reject\n"*7
        plan = t.Plan(t.Config(raw, b"ssl = off\n"), "10.1.1.2", o.digest(raw), "b"*64, "c"*64)
        with patch.object(t, "TRANSITION_ENABLED", True):
            t.transition(site, plan)
            t.transition(site, plan, reverse=True)
        site.compare_replace_reload.assert_called_with(plan.candidate(), plan.before)
        db.execute.assert_called_with(t.PREFLIGHT)

    def test_tls_only_rollback(self):
        site = Mock()
        db = Mock()
        site.maintenance.return_value = nullcontext()
        site.local_admin.return_value = nullcontext(db)
        site.quiet.return_value = True
        db.transaction.return_value = nullcontext()
        db.execute.return_value.fetchone.return_value = (True,)
        raw = b"local all all reject\n"*7
        plan = t.Plan(t.Config(raw, b"ssl = off\n"), "10.1.1.2", o.digest(raw), "b"*64, "c"*64)
        site.compare_replace_reload.return_value = True
        site.probe_new_connections.return_value = True
        site.config_matches.side_effect = [True, False, False]
        with patch.object(t, "TRANSITION_ENABLED", True):
            t.rollback_config_only(site, plan)
        site.compare_replace_reload.assert_called_once_with(plan.candidate(), plan.before)
        db.execute.assert_called_with(t.PREFLIGHT)

    def test_revocation_interrupted(self):
        self.h.revoke_and_check.return_value = False
        with self.assertRaisesRegex(o.Hold, "REVOCATION"):
            self.launch()
        self.h.inspect.return_value = None
        self.h.revoke_and_check.return_value = True
        self.assertEqual(self.recover(), "COMMITTED")
        self.h.start.assert_called_once()

    def test_scope_replaced(self):
        db = Mock()
        db.transaction.side_effect = nullcontext
        db.execute.return_value.fetchone.return_value = (True,)
        db.execute.return_value.fetchall.return_value = [replace(self.r, key="US:AAPL").scope()]
        with patch.object(t, "TRANSITION_ENABLED", True), self.assertRaisesRegex(o.Hold, "FOREIGN_SCOPE"):
            t.revoke(db, self.r)
        self.assertFalse(any("ALTER ROLE" in c.args[0] for c in db.execute.call_args_list))

    def test_snapshot_change_after_create(self):
        self.h.snapshot.side_effect = [self.r.snapshot, "changed"]
        with self.assertRaisesRegex(o.Hold, "PRIORITY"):
            self.launch()
        self.h.start.assert_not_called()
        self.h.remove_exact.assert_called_once_with(self.r, self.cid)

    def test_unknown_create(self):
        self.h.create_stopped.side_effect = TimeoutError()
        self.h.absent.return_value = False
        with self.assertRaisesRegex(o.Hold, "RESIDUAL"):
            self.launch()
        self.h.remove_exact.assert_not_called()
        self.assertTrue(self.pending.exists())

    def test_db_scope_checked_before_and_after_empty_window(self):
        db = Mock()
        db.transaction.return_value = nullcontext()
        db.execute.return_value.fetchone.return_value = (True,)
        check = Mock()
        with patch.object(o, "ENABLED", True):
            self.assertEqual(w.persist(db, self.r, (), check), (0, 0))
        check.assert_called_once()
        self.assertEqual(db.execute.call_count, 2)

    def test_files_roundtrip(self):
        hba, tls = self.root/"hba", self.root/"fragment"
        old = t.Config(b"local all all reject\n"*7, b"ssl = off\n")
        o.once(hba, old.hba)
        o.once(tls, old.tls)
        target = t.Plan(old, "10.1.1.2", o.digest(old.hba), "b"*64, "c"*64).candidate()
        reload = Mock(return_value=True)
        files = t.ConfigFiles(hba, tls, reload)
        with patch.object(t, "TRANSITION_ENABLED", True):
            self.assertTrue(files.compare_replace_reload(old, target))
            with self.assertRaises(o.Hold):
                files.compare_replace_reload(old, target)
            self.assertTrue(files.compare_replace_reload(target, old))
        self.assertTrue(files.config_matches(old))
        self.assertEqual(reload.call_count, 2)
        self.assertEqual(set(self.root.iterdir()), {hba, tls})

    def test_pid1_off(self):
        from app.md08_f5d_pid1 import main
        with self.assertRaisesRegex(o.Hold, "F5D_OFF"):
            main()

    def test_abort_before_commit(self):
        db = Mock()
        db.transaction.return_value = nullcontext()
        db.execute.return_value.fetchone.return_value = (True,)
        with patch.object(o, "ENABLED", True), self.assertRaisesRegex(o.Hold, "COMMIT_REVIEW"):
            w.persist(db, self.r, (), Mock(side_effect=TimeoutError()))
        self.assertEqual(db.execute.call_count, 1)

    def test_secret_cleanup(self):
        from app.md08_f5d_docker import DockerSite
        site = DockerSite()
        folder = self.root/"run"
        folder.mkdir(mode=0o700)
        site.directory = lambda run: folder
        site.absent = lambda run: True
        o.once(folder/"run.json", self.r.encode())
        o.once(folder/"writer.secret", b"fixture")
        o.once(folder/"server-ca.crt", b"fixture")
        with patch.object(o, "ENABLED", True):
            site.pin_resources(self.r, folder)
        (folder/"unexpected").symlink_to("absent")
        with patch.object(o, "ENABLED", True):
            with self.assertRaises(o.Hold):
                site.clear_verified_tmpfs(self.r)
            self.assertTrue((folder/"writer.secret").exists())
            (folder/"unexpected").unlink()
            self.assertTrue(site.clear_verified_tmpfs(self.r))
            self.assertFalse(folder.exists())

    def test_docker_off(self):
        from app.md08_f5d_docker import command
        with patch("subprocess.run") as process, self.assertRaises(o.Hold):
            command("version")
        process.assert_not_called()
