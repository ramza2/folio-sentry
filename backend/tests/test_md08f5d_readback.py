"""Pure fixtures only. No external connections or real approval records."""
from copy import deepcopy
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import md08_f5d_evidence as ev, md08_f5d_site as site
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app.md08_f5d_host import SupervisorHost


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.r = ops.Run("F5D-"+"1"*32, "00000000-0000-4000-8000-000000000001",
                         "00000000-0000-4000-8000-000000000002", "KR:005930",
                         "00000000-0000-4000-8000-000000000003",
                         "2025-01-01", "2025-12-31", "2025-09-23", "2025-12-31",
                         1900000010, "a"*64, "sha256:"+"b"*64, "c"*40, "d"*64)
        self.r.validate()
        r = self.r
        self.p = NS(job_id=r.job, instrument_key=r.key, state="RUNNING",
                    current_attempt_id=r.attempt, target_start=r.first, target_end=r.last,
                    http_intent_phase="REQUEST_ATTEMPTED", http_intent_window_index=3,
                    http_intent_attempt_id=r.attempt, windows_done=3, next_window_index=3,
                    windows=((r.first,"2025-03-06"), ("2025-03-07","2025-06-14"),
                             ("2025-06-15","2025-09-22"), (r.start,r.end)),
                    inserted_count=2, unchanged_count=3, conflict_count=0,
                    coverage_verified=False, history_end_proven=False)
        self.store = Mock()
        self.store.load_progress.return_value = self.p
        self.bar = NS(session_date=date(2025,10,1), open=3, high=5, low=2, close=4, volume=100)
        self.before = dict(binding=r.uid, rows={}, other="same", state="a", counts=[2,3,0],
                           ledger=dict(times=[1899900000,1899999997], last=1899999997, token_epoch=5),
                           observed=1900000000)
        self.after = dict(binding=r.uid, rows={"2025-10-01":ev.prices([3,5,2,4,100])},
                          other="same", counts=[3,3,0], state="b", observed=1900000005,
                          ledger=dict(times=[1899999997,1900000001], last=1900000001, token_epoch=5))

    def record(self, bars=None, counts=(1,0)):
        with patch.object(ops, "ENABLED", True):
            return ev.commit_window(self.root, self.store, self.r,
                                    [self.bar] if bars is None else bars, lambda: counts)

    def finish(self):
        facts = ev.result(self.r, self.before, self.after, self.root, True)
        return ops.reconcile(self.r, facts, True)

    def test_rolling_expiry_one_debit(self):
        self.record()
        self.assertEqual(self.finish(), "COMMITTED")

    def test_empty_window(self):
        self.record([], (0,0))
        self.after.update(rows={}, counts=[2,3,0])
        self.assertEqual(self.finish(), "COMMITTED")

    def test_unchanged_bar(self):
        self.before["rows"] = deepcopy(self.after["rows"])
        self.record(counts=(0,1))
        self.after["counts"] = [2,4,0]
        self.assertEqual(self.finish(), "COMMITTED")

    def test_conflict_and_database_drift(self):
        self.record()
        self.after["rows"]["2025-10-01"] = "a"*64
        with self.assertRaisesRegex(tx.Hold, "DB_DRIFT"):
            self.finish()
        self.before["rows"] = self.after["rows"]
        with self.assertRaises(tx.Hold):
            self.finish()

    def test_cross_attempt(self):
        self.p.http_intent_attempt_id = "other"
        with self.assertRaisesRegex(tx.Hold, "INTENT"):
            self.record()
        self.assertFalse(list(self.root.iterdir()))

    def test_missing_commit(self):
        with patch.object(ops, "ENABLED", True), self.assertRaises(TimeoutError):
            ev.commit_window(self.root, self.store, self.r, [self.bar], Mock(side_effect=TimeoutError))
        with self.assertRaises(FileNotFoundError):
            self.finish()
        with self.assertRaises(FileExistsError):
            self.record()

    def test_debit_mismatch(self):
        self.record()
        original = self.after["ledger"]
        for changes in (dict(times=[]),dict(times=[1900000001]*2),dict(token_epoch=6),
                        dict(last=1900000006),dict(last=1899999999)):
            self.after["ledger"] = dict(original, **changes)
            with self.assertRaisesRegex(tx.Hold, "DEBIT"):
                self.finish()

    def test_wrong_progress(self):
        self.record()
        self.after["counts"] = [2,3,0]
        with self.assertRaisesRegex(tx.Hold, "COUNTERS"):
            self.finish()

    def test_unstarted(self):
        current = dict(self.before, observed=1900000007)
        obs = ev.result(self.r, self.before, current, self.root, False)
        self.assertEqual(ops.reconcile(self.r, obs, False), "UNSTARTED")
        current["state"] = "drift"
        with self.assertRaises(tx.Hold):
            ev.result(self.r, self.before, current, self.root, False)

    def test_malformed_or_duplicate_bar(self):
        with self.assertRaises(tx.Hold):
            self.record([self.bar, self.bar])
        with self.assertRaises(tx.Hold):
            ev.prices([1,2,3,4,float("inf")])

    def test_order_and_progress(self):
        p = self.p
        p.http_intent_phase = "NONE"
        state = NS(instruments={self.r.key:p}, job=NS(job_id=self.r.job, approval_id=self.r.approval,
                   target_depth="1Y", approval_scope="PILOT_1Y_005930_AAPL", state="RUNNING"))
        self.assertEqual(ev.progress(state, self.r), [2,3,0])
        p.next_window_index = p.windows_done = 4
        p.processing_complete = p.unverified_coverage = True
        p.state = "PROCESSING_COMPLETE"
        self.assertEqual(ev.progress(state, self.r, 1), [2,3,0])
        p.coverage_verified = True
        with self.assertRaises(tx.Hold):
            ev.progress(state, self.r, 1)

    def test_db_scope(self):
        db = Mock()
        db.execute.return_value.fetchall.return_value = [(date(2025,10,1),3,5,2,4,100,True)]
        self.assertEqual(ev.database_rows(db, self.r), self.after["rows"])
        self.assertEqual(db.execute.call_args.args[1], (self.r.instrument, *self.r.scope()[7:9]))

    def test_redaction_and_cap(self):
        path = self.root/"ledger"
        ops.once(path,ev.encode(dict(requests=list(range(1,41)), last_quote_attempt=40,
                                     last_token_attempt=0,token="redacted")))
        self.assertNotIn("redacted", str(ev.ledger(path)))
        ops.once(self.root/"overflow",ev.encode(dict(requests=list(range(1,42)))))
        with self.assertRaisesRegex(tx.Hold, "LEDGER"):
            ev.ledger(self.root/"overflow")

    def test_terminal_before_remove(self):
        machine = Mock(root=self.root)
        host = SupervisorHost(machine)
        host.run = self.r
        host.futures = [Mock(), Mock()]
        cid = "a"*64
        machine.poll_exact.return_value = 0
        machine.inspect_full_id.return_value = dict(Id=cid, Image=self.r.image,
            Name="/md08-f5d-"+self.r.uid, Config={"Labels":{"folio.md08.f5d":self.r.uid}},
            State=dict(Status="exited",ExitCode=0,OOMKilled=False,Error=""))
        self.assertEqual(host.poll(cid,1), 0)
        self.assertEqual(ops.read(self.root/(self.r.uid+".terminal")),
                         ev.encode([self.r.uid,cid,"EXIT_0","RELAYS_OK"]))
        machine.kill_remove_full_id.assert_not_called()

    def test_stream_failure_never_terminal(self):
        machine = Mock(root=self.root)
        machine.poll_exact.return_value = 0
        host = SupervisorHost(machine)
        host.futures = [Mock(), Mock()]
        host.futures[0].result.side_effect = RuntimeError("STREAM_FAILED")
        with self.assertRaises(RuntimeError):
            host.poll("a"*64,1)
        self.assertFalse(list(self.root.iterdir()))

    def test_pinned_external_file(self):
        path = self.root/"fixture"
        ops.once(path, b"fixture")
        self.assertEqual(site.pinned(path,ops.digest(b"fixture")),b"fixture")
        with self.assertRaises(tx.Hold):
            site.pinned(path,"0"*64)
        (self.root/"alias").symlink_to(path)
        with self.assertRaises(tx.Hold):
            site.pinned(self.root/"alias",ops.digest(b"fixture"))

    def test_hba_probe_matrix(self):
        checks = dict.fromkeys(("backend","md06","backup","writer_tls","plaintext_denied",
                                "wrong_source_denied","replication_denied","wrong_ca_denied"),True)
        proof = dict(cluster="A", generation="B", hba="C", tls=True, checks=checks)
        site.verify_probes(proof,"A","B","C",True)
        for key in checks:
            with self.assertRaises(tx.Hold):
                site.verify_probes(dict(proof,checks=dict(checks, **{key:1})),"A","B","C",True)
        with self.assertRaises(tx.Hold):
            site.verify_probes(proof,"A","old","C",True)

    def test_no_live_ports(self):
        with patch("socket.socket") as sock, patch("subprocess.run") as proc:
            with self.assertRaises(tx.Hold):
                site.verify_peer("10.0.0.1","10.0.0.2",b"", "a"*64)
            with self.assertRaises(tx.Hold):
                site.supervise_reviewed("a"*64)
            sock.assert_not_called()
            proc.assert_not_called()

    def test_reject_noncanonical_dates(self):
        with self.assertRaises(tx.Hold):
            replace(self.r, start="20250923").validate()

    def test_duplicate_or_ambient_env(self):
        for items in (["A=1","A=2"], ["PGSERVICE=prod"], ["LD_PRELOAD=x"]):
            with self.assertRaises(tx.Hold):
                site.environment_matches(self.r, {"Config":{"Env":items}}, "FOLIOSENTRY_MD08_D", 5)

    def test_flock_owner_is_device_and_inode_specific(self):
        records = ("4: FLOCK ADVISORY WRITE 45 08:11:450 0 EOF\n"
                   "5: FLOCK ADVISORY WRITE 47 08:12:450 0 EOF\n"
                   "6: -> FLOCK ADVISORY WRITE 48 08:11:450 0 EOF\n")
        info = NS(st_dev=site.os.makedev(8,17), st_ino=450)
        self.assertEqual(site.lock_owners(records,info), {45})

    def test_readback_requires_retained_terminal(self):
        machine = object.__new__(site.MiniPC)
        machine.root = self.root
        prefix = self.root/self.r.uid
        ops.once(prefix.with_suffix(".before"), ev.encode(self.before))
        ops.once(prefix.with_suffix(".start"), b"a"*64)
        ops.once(prefix.with_suffix(".cid"), b"a"*64)
        with self.assertRaises(FileNotFoundError):
            machine.readback(self.r)
        ops.once(prefix.with_suffix(".terminal"), ev.encode([self.r.uid,"b"*64,"EXIT_0","RELAYS_OK"]))
        with self.assertRaisesRegex(tx.Hold, "EXIT"):
            machine.readback(self.r)

    def test_recovered_commit_has_independent_db_readback(self):
        machine = object.__new__(site.MiniPC)
        machine.root = self.root
        machine.paths = NS(md08_progress=self.root)
        machine.observe_window = Mock(return_value=self.after)
        self.record()
        prefix = self.root/self.r.uid
        for suffix, content in ((".before", ev.encode(self.before)), (".start", b"a"*64),
                                (".cid", b"a"*64), (".terminal", ev.encode(
                                 [self.r.uid,"a"*64,"EXIT_0","RELAYS_OK"]))):
            ops.once(prefix.with_suffix(suffix),content)
        self.assertEqual(ops.reconcile(self.r, machine.readback(self.r), True), "COMMITTED")
        machine.observe_window.assert_called_once_with(self.r, True)

    def test_admin_identity_guard(self):
        machine = object.__new__(site.MiniPC)
        with self.assertRaisesRegex(tx.Hold, "OFF"), machine.local_admin():
            self.fail()

    def test_stale_config_generation(self):
        db = Mock()
        db.execute.return_value.fetchone.return_value = ("1","2",False)
        with self.assertRaisesRegex(tx.Hold, "HBA_NOT_LOADED"):
            site.config_generation(db)
