"""F5N-R1-R1: offline failure injection, no real DB or operating filesystem."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import md08_f5n_safety as s, md08_f5n_transition as n
from app import md08_f5d_ops as ops, md08_f5d_transition as tx, md08_f5d_site as site
from app.md08_f5d_evidence import encode, fingerprint
from test_md08f5n_transition import review, BEFORE, NOW


class BudgetTests(unittest.TestCase):
    def test_exact_minimum_and_fixed_inverse_reserve(self):
        b = s.TimeBudget.arm(145, wall=100, monotonic=10)
        self.assertEqual(b.guard(20, wall=100, monotonic=10), 20)
        with self.assertRaisesRegex(tx.Hold, "DB_PHASE_DEADLINE"):
            b.guard(wall=120, monotonic=30)
        b.inverse()
        self.assertEqual(b.guard(25, wall=120, monotonic=30), 25)
        with self.assertRaisesRegex(tx.Hold, "DB_BUDGET_PHASE"):
            b.inverse()
        with self.assertRaisesRegex(tx.Hold, "DB_PHASE_DEADLINE"):
            b.guard(wall=145, monotonic=55)

    def test_insufficient_reserve(self):
        for end in (100, 144.999, float("nan"), float("inf")):
            with self.subTest(end=end), self.assertRaises(tx.Hold):
                s.TimeBudget.arm(end, wall=100, monotonic=10)

    def test_wall_rollback_cannot_extend_monotonic(self):
        b = s.TimeBudget.arm(160, wall=100, monotonic=10)
        self.assertEqual(b.remaining(wall=80, monotonic=40), 5)
        b.tighten(200, wall=80, monotonic=40)
        self.assertEqual(b.monotonic_end, 70)

    def test_wall_forward_cannot_extend(self):
        b = s.TimeBudget.arm(160, wall=100, monotonic=10)
        self.assertEqual(b.remaining(wall=135, monotonic=20), 0)

    def test_tighten_only_and_inverse_obeys_new_cutoff(self):
        b = s.TimeBudget.arm(160, wall=100, monotonic=10)
        b.tighten(150, wall=110, monotonic=20)
        b.tighten(300, wall=110, monotonic=20)
        self.assertEqual((b.wall_end, b.monotonic_end), (150, 60))
        b.inverse()
        self.assertEqual(b.remaining(wall=125, monotonic=35), 25)

    def test_cutoff_uses_observation_sixty_seconds(self):
        self.assertEqual(s.window_cutoff(now=100, expires=700, observation=95,
            max_age=60, timer_due=[1000]*len(ops.UNITS), pressure=None),155)

    def test_cutoff_preserves_timer_600_seconds(self):
        self.assertEqual(s.window_cutoff(now=100, expires=700, observation=100,
            max_age=60, timer_due=[745,1000,1000], pressure=None),145)

    def test_cutoff_preserves_md06_pressure_600_seconds(self):
        self.assertEqual(s.window_cutoff(now=100, expires=700, observation=100,
            max_age=60, timer_due=[1000]*len(ops.UNITS), pressure=746),146)

    def test_cutoff_uses_approval_expiry(self):
        self.assertEqual(s.window_cutoff(now=100, expires=148, observation=100,
            max_age=60, timer_due=[1000]*len(ops.UNITS), pressure=None),148)

    def test_cutoff_rejects_stale_observation_or_relaxed_age(self):
        for obs,age in ((39,60),(101,60),(100,61)):
            with self.subTest(obs=obs,age=age),self.assertRaises(tx.Hold):
                s.window_cutoff(now=100,expires=700,observation=obs,max_age=age,
                                timer_due=[1000]*len(ops.UNITS),pressure=None)

    def test_cutoff_exact_six_hundred_no_mutation_window(self):
        with self.assertRaisesRegex(tx.Hold,"DB_WINDOW_EXHAUSTED"):
            s.window_cutoff(now=100,expires=700,observation=100,max_age=60,
                            timer_due=[700,1000,1000],pressure=None)

    def test_prearm_backward_wall_cannot_restore_time(self):
        m=object.__new__(n.TransitionMachine)
        m.budget=None
        m.window_end=160
        m.window_monotonic_end=70
        m.deadline=600
        with patch.object(n.time,"time",return_value=80), \
                patch.object(n.time,"monotonic",return_value=30), \
                self.assertRaisesRegex(tx.Hold,"DB_TIME_RESERVE"):
            m.arm_budget()

    def test_budget_timeout_is_clamped(self):
        m = object.__new__(n.TransitionMachine)
        m.budget = Mock()
        m.budget.guard.return_value = .25
        self.assertEqual(m.io_timeout(4), .25)

    def test_sql_precheck_stops_before_command(self):
        db, m = Mock(), Mock()
        m.require_budget.side_effect = tx.Hold("DB_PHASE_DEADLINE")
        with self.assertRaises(tx.Hold):
            n.BudgetConnection(db, m).execute("not executed")
        db.execute.assert_not_called()

    def test_sql_overrun_detected(self):
        db, m = Mock(), Mock()
        m.require_budget.side_effect = [5, tx.Hold("DB_PHASE_DEADLINE")]
        with self.assertRaises(tx.Hold):
            n.BudgetConnection(db, m).execute("simulated query")
        db.execute.assert_called_once()

    def test_precommit_cutoff_aborts(self):
        events = []
        @contextmanager
        def transaction():
            try:
                yield
            except Exception:
                events.append("rollback")
                raise
            else:
                events.append("commit")
        db, m = Mock(), Mock()
        db.transaction.side_effect = transaction
        m.require_budget.side_effect = [5, tx.Hold("DB_PHASE_DEADLINE")]
        with self.assertRaises(tx.Hold), n.BudgetConnection(db, m).transaction():
            events.append("body")
        self.assertEqual(events, ["body", "rollback"])

    def test_postcommit_overrun_detected(self):
        db, m = Mock(), Mock()
        db.transaction.return_value = nullcontext()
        m.require_budget.side_effect = [5, 5, tx.Hold("DB_PHASE_DEADLINE")]
        with self.assertRaises(tx.Hold), n.BudgetConnection(db, m).transaction():
            pass

    def test_insufficient_budget_makes_no_attempt(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            m = Mock(root=root, review=review(), review_sha="a"*64)
            m.locks.return_value = nullcontext()
            m.quiet.return_value = True
            m.arm_budget.side_effect = tx.Hold("DB_TIME_RESERVE")
            b = Mock()
            b.precheck.side_effect = lambda reserve: reserve()
            with self.assertRaisesRegex(tx.Hold, "DB_TIME_RESERVE"):
                n.execute_once(m, b)
            self.assertEqual(list(root.iterdir()), [])
            b.install.assert_not_called()

    def test_inverse_selection_before_guard_and_no_retry(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            m = Mock(root=root, review=review(), review_sha="a"*64)
            m.locks.return_value = nullcontext()
            m.quiet.return_value = True
            b = Mock(mutation_started=True)
            b.precheck.side_effect = lambda reserve: reserve()
            b.install.side_effect = tx.Hold("DB_PHASE_DEADLINE")
            m.select_inverse.side_effect = tx.Hold("DB_PHASE_DEADLINE")
            result = n.execute_once(m, b)
            self.assertEqual(result.inverse, "HOLD_DB_PHASE_DEADLINE")
            m.select_inverse.assert_called_once()
            b.inverse.assert_not_called()
            self.assertFalse((root/n.INVERSE).exists())
            with self.assertRaisesRegex(tx.Hold, "REPLAY"):
                n.execute_once(m, b)


class ACLTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.r = review()
        self.m = Mock(root=self.root, review=self.r, review_sha="a"*64)
        self.b = n.TransitionSite(self.m)
        self.b.config_owner = Mock()
        self.b.config_owner.loaded_seal.return_value = "c"*64
        self.b._phase = "forward"
        self.b.sql_generation = ("123456789", "1800000000.000000")
        self.p = n.plan_from_review(self.r, BEFORE)
        self.db = Mock()
        self.xid = str(2**32 + 123)
        self.rows = [(k,v,str(100+i),"123") for i,(k,v) in enumerate(sorted(n.ACL_OBJECT_NAMES))]
        self.status = "committed"
        self.gen = ops.digest(b"generation")
        self.hba = ops.digest(b"hba")
        self.db.execute.side_effect = self.query
        self.addCleanup(patch.stopall)
        self.g = patch.object(site,"config_generation",return_value=self.gen).start()
        self.h = patch.object(site,"hba_digest",return_value=self.hba).start()
        self.l = patch.object(site,"reload_epoch",return_value=NOW).start()

    def query(self, sql, args=None):
        if sql == "SELECT pg_current_xact_id()::text":
            return Mock(**{"fetchone.return_value": (self.xid,)})
        if sql == "SELECT pg_xact_status(%s::xid8)":
            self.assertEqual(args, (self.xid,))
            return Mock(**{"fetchone.return_value": (self.status,)})
        if sql == n.ACL_OBJECT_SQL:
            return Mock(**{"fetchall.return_value": self.rows})
        return Mock()

    def intent(self):
        self.b.record_acl_intent(self.db, self.p, self.gen, NOW)

    def ready(self):
        self.intent()
        self.b.record_acl_ready(self.db)

    def test_durable_intent_ready_and_owned_committed(self):
        self.ready()
        self.b.own_acl(self.db, installed=True)
        self.assertEqual(ops.read(self.root/n.ACL_INTENT), encode(self.b.acl_intent))
        self.assertEqual(ops.read(self.root/n.ACL_READY), encode(self.b.acl_ready))
        self.assertEqual(self.b.acl_intent["xid"], self.xid)
        self.assertEqual(self.b.acl_ready["objects"], fingerprint(self.rows))

    def test_no_intent_foreign_catalog_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.own_acl(self.db, installed=True)

    def test_no_intent_baseline_config_only(self):
        self.b.own_acl(self.db, installed=False)
        self.db.execute.assert_not_called()

    def test_residual_marker_without_intent(self):
        ops.once(self.root/n.ACL_READY, b"prior")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.own_acl(self.db, installed=False)

    def test_aborted_xid_only_baseline(self):
        self.ready()
        self.status = "aborted"
        self.b.own_acl(self.db, installed=False)
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.own_acl(self.db, installed=True)

    def test_committed_xid_baseline_is_uncertain(self):
        self.ready()
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_BASELINE_UNCERTAIN"):
            self.b.own_acl(self.db, installed=False)

    def test_in_progress_or_unknown_commit_not_owned(self):
        self.ready()
        for value in (None, "in progress", "unexpected"):
            self.status = value
            with self.subTest(value=value), self.assertRaisesRegex(tx.Hold,"DB_ACL_XACT_UNKNOWN"):
                self.b.own_acl(self.db, installed=True)

    def test_intent_only_committed_does_not_allow_drop(self):
        self.intent()
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.own_acl(self.db, installed=True)

    def test_foreign_object_xmin(self):
        self.ready()
        self.rows[-1] = (*self.rows[-1][:3], "124")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_OBJECT_XID"):
            self.b.own_acl(self.db, installed=True)

    def test_foreign_object_oid_same_xid(self):
        self.ready()
        self.rows[-1] = (*self.rows[-1][:2], "999", "123")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.own_acl(self.db, installed=True)

    def test_missing_or_extra_object_denied(self):
        self.intent()
        self.rows.pop()
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_OBJECT_SET"):
            self.b.record_acl_ready(self.db)

    def test_config_generation_drift(self):
        self.ready()
        self.g.return_value = "f"*64
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_GENERATION"):
            self.b.own_acl(self.db, installed=True)

    def test_reload_epoch_drift(self):
        self.ready()
        self.l.return_value = NOW+1
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_GENERATION"):
            self.b.own_acl(self.db, installed=True)

    def test_hba_drift(self):
        self.ready()
        self.h.return_value = "f"*64
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_GENERATION"):
            self.b.own_acl(self.db, installed=True)

    def test_marker_tamper(self):
        self.ready()
        (self.root/n.ACL_INTENT).write_bytes(b"tampered")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_INTENT_DRIFT"):
            self.b.own_acl(self.db, installed=True)

    def test_ready_marker_tamper(self):
        self.ready()
        (self.root/n.ACL_READY).write_bytes(b"tampered")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.own_acl(self.db, installed=True)

    def test_commit_marker_tamper(self):
        self.ready()
        ops.once(self.root/n.ACL_COMMIT,b"tampered")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_COMMIT_DRIFT"):
            self.b.own_acl(self.db, installed=True)

    def test_sql_generation_drift(self):
        self.ready()
        self.b.sql_generation = ("123456789", "1800000001.000000")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_INTENT_DRIFT"):
            self.b.own_acl(self.db, installed=True)

    def test_invalid_xids(self):
        for value in ("0","2","01","-4","18446744073709551616",123):
            with self.subTest(value=value), self.assertRaises(tx.Hold):
                n.xid8(value)

    def test_install_marker_write_failure_before_ddl(self):
        self.b._phase = None
        self.b._reserved = True
        self.b._baseline = Mock()
        self.b._guard_change = Mock()
        self.b._phase_record = Mock()
        self.b.quiet = Mock(return_value=True)
        self.b.local_admin = Mock(side_effect=lambda:nullcontext(self.db))
        self.db.transaction.return_value = nullcontext()
        self.b.compare_replace_reload = Mock(return_value=True)
        self.b.probes = Mock(return_value=(self.gen,NOW))
        real = ops.once
        def write(path,data):
            if path.name==n.ACL_INTENT:
                raise OSError("injected")
            real(path,data)
        with patch.object(ops,"once",side_effect=write), patch.object(tx,"_admin"), \
                patch.object(n,"catalog_pin",return_value=self.r["baseline_catalog"]), self.assertRaises(OSError):
            self.b.install(self.p)
        self.assertTrue(self.b.mutation_started)
        self.assertIsNone(self.b.acl_intent)
        self.assertFalse((set(tx.INSTALL)-{tx.PREFLIGHT,tx.IDENTITY}) & {c.args[0] for c in self.db.execute.call_args_list})

    def test_ready_write_failure_not_owned_even_if_catalog_matches(self):
        self.intent()
        with patch.object(ops,"once",side_effect=OSError), self.assertRaises(OSError):
            self.b.record_acl_ready(self.db)
        self.assertIsNone(self.b.acl_ready)
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.own_acl(self.db,installed=True)

    def test_inverse_matching_foreign_acl_never_executes_remove(self):
        self.b._reserved=True
        self.b.mutation_started=True
        self.b._phase_record=Mock()
        self.b.current=Mock(return_value=self.p.candidate())
        self.b.local_admin=Mock(side_effect=lambda:nullcontext(self.db))
        self.db.transaction.return_value=nullcontext()
        self.b._guard_change=Mock()
        self.b.compare_replace_reload=Mock()
        with patch.object(tx,"_admin"), patch.object(n,"catalog_pin",return_value=self.p.acl_digest), \
                self.assertRaisesRegex(tx.Hold,"DB_ACL_NOT_OWNED"):
            self.b.inverse(self.p)
        self.assertFalse(set(tx.REMOVE) & {c.args[0] for c in self.db.execute.call_args_list})
        self.b.compare_replace_reload.assert_not_called()


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/"journal"
        self.root.mkdir(mode=0o700)
        self.sub = self.root/"observation-prior"
        self.sub.mkdir(mode=0o700)
        self.r = review()
        self.facts = {"db_cid":self.r["db_cid"],
                      "cluster":ops.digest(self.r["cluster"].encode()),
                      "postmaster_generation":"a"*64,"load_generation":"b"*64}
        for name in s.R4_FILES:
            self.write(self.root/name,{})
        for name in s.LINK_NAMES:
            self.write(self.sub/name,{"historical":True})
        self.write(self.root/"result.json",dict(result="PASS",stage="POSTCHECK",code="NONE",
            final_evidence_verified=True,forward_attempted=True,inverse_attempted=False,
            production_admission="HOLD"))
        self.write(self.root/"mapped-receipt.json",dict(db_cid=self.facts["db_cid"],
            cluster={k:v for k,v in self.facts.items() if k!="db_cid"},
            original_pgdata_and_secret_preserved=True,backend_frontend_unchanged=True,
            ssl_off=True,production_admission="HOLD"))
        # Independent reference hash: same original F5M receipt contract.
        def signature(path):
            st=path.lstat()
            return tuple(getattr(st,key) for key in ("st_dev","st_ino","st_uid","st_gid",
                "st_mode","st_nlink","st_size","st_mtime_ns","st_ctime_ns"))
        files={}
        for path in self.root.rglob("*"):
            if path.is_file():
                files[str(path.relative_to(self.root))]=(signature(path),
                    hashlib.sha256(path.read_bytes()).hexdigest())
        raw=(json.dumps(dict(directory=signature(self.root),prior_observation_directory=signature(self.sub),
                             files=files),sort_keys=True,separators=(",",":"))+"\n").encode()
        self.pin=hashlib.sha256(raw).hexdigest()
        self.r["prior_r4_journal"]=self.pin
        self.evidence=encode(s.evidence_document(self.r,self.facts))

    def write(self,path,obj):
        path.write_bytes((json.dumps(obj,sort_keys=True,separators=(",",":"))+"\n").encode())
        path.chmod(0o600)

    def verify(self,r=None,raw=None):
        with patch.object(s,"R4_PIN",self.pin):
            return s.verify_history(self.r if r is None else r,
                    self.evidence if raw is None else raw,root=self.root)

    def test_exact_reference_and_no_metadata_change(self):
        before={p:(p.stat().st_atime_ns,p.stat().st_mtime_ns,p.stat().st_ctime_ns)
                for p in [self.root,*self.root.rglob("*")]}
        self.assertEqual(self.verify(),self.facts)
        self.assertEqual(before,{p:(p.stat().st_atime_ns,p.stat().st_mtime_ns,p.stat().st_ctime_ns)
                                  for p in before})

    def test_live_baseline_postmaster_drift(self):
        m=Mock(review=self.r,history=self.facts)
        b=n.TransitionSite(m)
        b.sql_generation=(self.r["cluster"],"1800000000.000000")
        db=Mock()
        db.execute.return_value.fetchone.return_value=("1800000001.000000",)
        self.facts["load_generation"]=ops.digest(b"1800000001.000000")
        with patch.object(n,"catalog_pin",return_value=self.r["baseline_catalog"]), \
                self.assertRaisesRegex(tx.Hold,"R4_LIVE_GENERATION"):
            b._baseline(db,n.plan_from_review(self.r,BEFORE))

    def test_live_baseline_reload_drift(self):
        m=Mock(review=self.r,history=self.facts)
        b=n.TransitionSite(m)
        b.sql_generation=(self.r["cluster"],"1800000000.000000")
        self.facts["postmaster_generation"]=ops.digest(b"1800000000.000000")
        db=Mock()
        db.execute.return_value.fetchone.return_value=("1800000001.000000",)
        with patch.object(n,"catalog_pin",return_value=self.r["baseline_catalog"]), \
                self.assertRaisesRegex(tx.Hold,"R4_LIVE_GENERATION"):
            b._baseline(db,n.plan_from_review(self.r,BEFORE))

    def test_runtime_trust_revalidates_history_each_time(self):
        m=object.__new__(n.TransitionMachine)
        m.review=self.r
        m.config=self.root
        m.deadline=999
        m.history=None
        m.load_review=Mock(return_value=self.r)
        m.require_budget=Mock()
        with patch.object(n,"_runtime_off"), patch.object(n.time,"monotonic",return_value=1), \
                patch.object(site,"pinned",return_value=self.evidence), \
                patch.object(s,"verify_history",side_effect=[self.facts,tx.Hold("R4_JOURNAL_BINDING")]) as check:
            m.check_trust()
            with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_BINDING"):
                m.check_trust()
        self.assertEqual(check.call_count,2)

    def test_historical_pin_not_just_shape(self):
        with self.assertRaisesRegex(tx.Hold,"R4_HISTORICAL_PIN"):
            s.verify_history(self.r,self.evidence,root=self.root)

    def test_mutated_bytes(self):
        self.write(self.root/"run-start.json",{"changed":True})
        with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_BINDING"):
            self.verify()

    def test_same_bytes_new_inode_rejected(self):
        p=self.root/"run-start.json"
        p.unlink()
        self.write(p,{})
        with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_BINDING"):
            self.verify()

    def test_prior_observation_mutation(self):
        self.write(self.sub/next(iter(s.LINK_NAMES)),{"changed":True})
        with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_BINDING"):
            self.verify()

    def test_unexpected_file(self):
        self.write(self.root/"unknown.json",{})
        with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_FILE_SET"):
            self.verify()

    def test_missing_file(self):
        (self.root/"run-start.json").unlink()
        with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_FILE_SET"):
            self.verify()

    def test_wrong_file_mode(self):
        (self.root/"run-start.json").chmod(0o664)
        with self.assertRaisesRegex(tx.Hold,"PRIVATE"):
            self.verify()

    def test_symlink_rejected(self):
        p=self.root/"run-start.json"
        p.unlink()
        p.symlink_to(self.root/"result.json")
        with self.assertRaises(OSError):
            self.verify()

    def test_hardlink_rejected(self):
        p=self.root/"run-start.json"
        p.unlink()
        os.link(self.root/"result.json",p)
        with self.assertRaisesRegex(tx.Hold,"PRIVATE"):
            self.verify()

    def test_cid_mismatch(self):
        with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_BINDING"):
            self.verify({**self.r,"db_cid":"f"*64})

    def test_cluster_mismatch(self):
        with self.assertRaisesRegex(tx.Hold,"R4_JOURNAL_BINDING"):
            self.verify({**self.r,"cluster":"987654321"})

    def test_evidence_binds_all_review_fields(self):
        with self.assertRaisesRegex(tx.Hold,"R4_EVIDENCE_BINDING"):
            self.verify({**self.r,"projection":"f"*64})

    def test_evidence_not_arbitrary_pinned_bytes(self):
        with self.assertRaisesRegex(tx.Hold,"R4_EVIDENCE_BINDING"):
            self.verify(raw=b"{}\n")


if __name__=="__main__":
    unittest.main()
