"""F5N-R1 offline failure injection only. No Docker, DB, KIS or operating credentials."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from app import md08_f5n_transition as n
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5d_site as site, md08_f5f_prepare as prep
from app.md08_f5d_evidence import encode, fingerprint
from app.md08_f5i_access import ConfigAccess

NOW = 1800000000
HBA = b"local all all trust\nhost all all 127.0.0.1/32 trust\nhost all all ::1/128 trust\nlocal replication all trust\nhost replication all 127.0.0.1/32 trust\nhost replication all ::1/128 trust\nhost all all all scram-sha-256\n"
BEFORE = tx.Config(HBA, b"ssl = off\n")


def review():
    r = {k: ops.digest(k.encode()) for k in n.DIGESTS}
    r.update(purpose=n.PURPOSE, approval="F5N-DB-"+32*"a", expires=NOW+300,
             cluster="123456789", db_ip="192.168.0.9", source="192.168.0.8",
             config_access=ConfigAccess(1000,70).record(), allow_inverse=True,
             production_admission="HOLD", clients={
                 k: {"user":"folio","address":"172.17.0.2","ssl":False}
                 for k in ("backend","md06","backup")})
    r["baseline_hba"], r["baseline_tls"] = ops.digest(HBA), ops.digest(BEFORE.tls)
    p = tx.Plan(BEFORE,r["source"],r["baseline_hba"],r["certificate"],r["installed_catalog"])
    target = p.candidate()
    r["candidate_hba"], r["candidate_tls"] = ops.digest(target.hba), ops.digest(target.tls)
    return r


class ContractTests(unittest.TestCase):
    def test_valid(self):
        r = review()
        self.assertEqual(n.validate_review(r,NOW),r)
        self.assertEqual(n.plan_from_review(r,BEFORE).before,BEFORE)

    def test_contract_rejects_runtime_or_overbroad_fields(self):
        for change in ({"purpose":"MD08_F5D_ONE_WINDOW"}, {"approval":"F5D-"+32*"a"},
                       {"approval":"F5N-DB-../bad"}, {"owner_sha256":"a"*64},
                       {"kis_ip":"192.168.0.1"}, {"allow_inverse":False},
                       {"production_admission":"PASS"}, {"expires":NOW},
                       {"expires":NOW+601}, {"expires":float(NOW+1)}, {"cluster":"x"},
                       {"source":"8.8.8.8"}, {"source":"192.168.0.9"},
                       {"db_ip":"127.0.0.1"}, {"baseline_catalog":"unreviewed"},
                       {"config_access":ConfigAccess(1000,71).record()},
                       {"forward_challenge":review()["rollback_challenge"]},
                       {"installed_catalog":review()["baseline_catalog"]}):
            with self.subTest(change=change), self.assertRaises((tx.Hold,ValueError)):
                n.validate_review({**review(),**change},NOW)

    def test_clients_must_be_exact(self):
        for key,value in (("user","other"),("ssl",True),("address","8.8.8.8"),
                          ("ssl","false"),("password","secret")):
            r = review()
            r["clients"]["backend"][key] = value
            with self.subTest(key=key,value=value), self.assertRaises(tx.Hold):
                n.validate_review(r,NOW)
        r = review()
        del r["clients"]["md06"]
        with self.assertRaises(tx.Hold):
            n.validate_review(r,NOW)

    def test_plan_hash_drift(self):
        for key in ("baseline_hba","baseline_tls","candidate_hba","candidate_tls"):
            with self.subTest(key=key),self.assertRaises(tx.Hold):
                n.plan_from_review({**review(),key:"0"*64},BEFORE)

    def test_gates_remain_off(self):
        self.assertFalse(tx.TRANSITION_ENABLED or ops.ENABLED)
        with self.assertRaisesRegex(tx.Hold,"TRANSITION_OFF"):
            tx.transition(Mock(),Mock())
        with self.assertRaisesRegex(tx.Hold,"TRANSITION_OFF"):
            tx.lease(Mock(),Mock(),b"x"*32)
        with self.assertRaisesRegex(tx.Hold,"TRANSITION_OFF"):
            tx.rollback_config_only(Mock(),Mock())
        with self.assertRaisesRegex(tx.Hold,"OFF"):
            prep.independent_checks(Mock(),Mock(),Mock(),NOW,True)
        with self.assertRaisesRegex(tx.Hold,"TLS_OFF"):
            site.verify_peer("x","x",b"x","0"*64)
        with self.assertRaisesRegex(tx.Hold,"RUNTIME_NOT_OFF"),patch.object(ops,"ENABLED",True):
            n._runtime_off()
        with self.assertRaisesRegex(tx.Hold,"RUNTIME_NOT_OFF"),patch.object(tx,"TRANSITION_ENABLED",True):
            n._runtime_off()

    def test_no_review_anchor_no_connection(self):
        with patch.object(n,"TransitionMachine",side_effect=tx.Hold("DB_TRUST_PIN")), \
                patch.object(n,"execute_once") as execute, self.assertRaises(tx.Hold):
            n.apply_reviewed("a"*64)
        execute.assert_not_called()

    def test_low_level_change_requires_live_reservation(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            m=Mock(root=root,review=review(),review_sha="a"*64)
            b=n.TransitionSite(m)
            b.observation=Mock()
            b._phase="forward"
            with self.assertRaisesRegex(tx.Hold,"DB_NOT_RESERVED"):
                b._change_enabled()
            b._reserved=True
            ops.once(root/n.ATTEMPT,encode({"purpose":n.PURPOSE,"review_sha":m.review_sha,
                     "approval":m.review["approval"],"production_admission":"HOLD"}))
            ops.once(root/n.FORWARD,encode({"review_sha":m.review_sha,"phase":"forward"}))
            self.assertTrue(b._change_enabled())
            ops.once(root/n.RESULT,b"result")
            with self.assertRaisesRegex(tx.Hold,"DB_NOT_RESERVED"):
                b._change_enabled()

    def test_catalog_absent_schema_safe_and_installed_digest_unchanged(self):
        self.assertNotIn("'md08_restricted'::regnamespace",site.CATALOG_SQL)
        self.assertIn("n.nspname IN ('public','md08_restricted')",site.CATALOG_SQL)
        self.assertIn("ORDER BY kind COLLATE",site.CATALOG_SQL)
        for rows in ([("schema","public","[]")],
                     [("role","folio_md08_writer","[]"),("schema","md08_restricted","[]")]):
            db = Mock()
            db.execute.return_value.fetchall.return_value = rows
            self.assertEqual(n.catalog_pin(db),fingerprint(rows))
            db.execute.assert_called_once_with(site.CATALOG_SQL)

    def test_catalog_error_sanitized(self):
        class DatabaseError(Exception):
            sqlstate = "3F000"
        db = Mock()
        db.execute.side_effect = DatabaseError("secret source text")
        with self.assertRaisesRegex(tx.Hold,"^CATALOG_SQLSTATE_3F000$"):
            n.catalog_pin(db)
        self.assertEqual(n.error_code(ValueError("private")), "UNCLASSIFIED_FAILURE")

    def test_readonly_catalog_uses_fixed_sql_and_no_approval(self):
        db=Mock()
        db.transaction.return_value=nullcontext()
        db.execute.return_value.fetchall.return_value=[("schema","public","[]")]
        self.assertTrue(ops.hex64(n.baseline_catalog_readonly(db)))
        sql=[call.args[0] for call in db.execute.call_args_list]
        self.assertEqual(sql[0],"SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        self.assertEqual(sql[-3:],[tx.IDENTITY,tx.PREFLIGHT,site.CATALOG_SQL])

    def test_readonly_catalog_rejects_nonbaseline(self):
        db=Mock()
        db.transaction.return_value=nullcontext()
        def command(sql):
            if sql==tx.PREFLIGHT:
                raise tx.Hold("BASELINE_DRIFT")
        db.execute.side_effect=command
        with self.assertRaisesRegex(tx.Hold,"BASELINE_DRIFT"):
            n.baseline_catalog_readonly(db)
        self.assertNotIn(site.CATALOG_SQL,[call.args[0] for call in db.execute.call_args_list])

    def test_catalog_limits_fail_closed(self):
        db=Mock()
        for rows in ([],[("schema","public","x"*2097153)],[("schema","public","x")]*8193):
            db.execute.return_value.fetchall.return_value=rows
            with self.subTest(count=len(rows)),self.assertRaises(tx.Hold):
                n.catalog_pin(db)

    def test_metadata_scope_reset_and_legacy_gates(self):
        m = object.__new__(n.TransitionMachine)
        m.check_trust = Mock()
        def read(*args,**kwargs):
            self.assertTrue(prep._metadata_allowed())
            self.assertFalse(ops.ENABLED or tx.TRANSITION_ENABLED)
            raise tx.Hold("TEST")
        with patch.object(prep,"verify_config_access",side_effect=read), self.assertRaises(tx.Hold):
            prep.transition_config_access(m)
        self.assertFalse(prep._metadata_allowed())
        with self.assertRaisesRegex(tx.Hold,"TRANSITION_METADATA"):
            prep.transition_config_access(Mock())

    def test_receipts_bound_to_direction_and_generation(self):
        r=review()
        p=dict(purpose=n.PURPOSE,review_sha="a"*64,phase="forward",cluster=r["cluster"],
               generation="g",hba="h",tls=True,challenge=r["forward_challenge"],
               db_cid=r["db_cid"],reload=NOW-2,started=NOW-1,observed=NOW,
               checks=dict.fromkeys(r["clients"],True))
        n.verify_receipt(p,r,"a"*64,"forward","g","h",NOW-2,NOW-3,NOW)
        for key,value in (("purpose","runtime"),("review_sha","b"*64),("phase","inverse"),
                          ("challenge",r["rollback_challenge"]),("generation","x"),
                          ("hba","x"),("db_cid","b"*64),("reload",NOW-3),("tls",False),
                          ("started",NOW-10),("observed",NOW+1),("checks",{})):
            with self.subTest(key=key),self.assertRaises(tx.Hold):
                n.verify_receipt({**p,key:value},r,"a"*64,"forward","g","h",NOW-2,NOW-3,NOW)
        with self.assertRaises(tx.Hold):
            n.verify_receipt(p,r,"a"*64,"inverse","g","h",NOW-2,NOW-3,NOW)
        inverse={**p,"phase":"inverse","challenge":r["rollback_challenge"],"tls":False}
        n.verify_receipt(inverse,r,"a"*64,"inverse","g","h",NOW-2,NOW-3,NOW)


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.m = Mock(root=self.root,review_sha="a"*64,review=review())
        self.m.locks.return_value=nullcontext()
        self.m.quiet.return_value=True
        self.boundary=Mock(mutation_started=False)
        self.plan=n.plan_from_review(self.m.review,BEFORE)
        def pre(reserve):
            reserve()
            return self.plan
        self.boundary.precheck.side_effect=pre
        def install(plan):
            self.assertTrue((self.root/n.ATTEMPT).is_file())
            self.boundary.mutation_started=True
        self.boundary.install.side_effect=install
        self.boundary.inverse.return_value="VERIFIED"

    def execute(self):
        return n.execute_once(self.m,self.boundary)

    def test_pass_and_replay(self):
        self.assertEqual(self.execute().status,"PASS_DB_TRANSITION_ONLY")
        before=(self.root/n.ATTEMPT).read_bytes(),(self.root/n.RESULT).read_bytes()
        with self.assertRaisesRegex(tx.Hold,"REPLAY"):
            self.execute()
        self.boundary.install.assert_called_once()
        self.boundary.inverse.assert_not_called()
        self.assertEqual(before,((self.root/n.ATTEMPT).read_bytes(),(self.root/n.RESULT).read_bytes()))

    def test_precheck_hold_does_not_consume(self):
        self.boundary.precheck.side_effect=tx.Hold("BASELINE")
        with self.assertRaisesRegex(tx.Hold,"BASELINE"):
            self.execute()
        self.assertFalse((self.root/n.ATTEMPT).exists())
        self.boundary.install.assert_not_called()

    def test_precheck_after_reserve_failure_no_mutation(self):
        def fail(reserve):
            reserve()
            raise tx.Hold("COMMIT_UNKNOWN")
        self.boundary.precheck.side_effect=fail
        result=self.execute()
        self.assertEqual((result.stage,result.inverse),("PRECHECK","NOT_STARTED"))
        self.boundary.install.assert_not_called()
        self.boundary.inverse.assert_not_called()

    def test_precheck_must_reserve(self):
        self.boundary.precheck.side_effect=None
        self.boundary.precheck.return_value=self.plan
        with self.assertRaisesRegex(tx.Hold,"DB_NOT_RESERVED"):
            self.execute()
        self.boundary.install.assert_not_called()

    def test_prior_reservation_blocks_new_review(self):
        (self.root/n.ATTEMPT).write_bytes(b"preserve")
        self.m.review_sha="b"*64
        with self.assertRaisesRegex(tx.Hold,"REPLAY"):
            self.execute()
        self.assertEqual((self.root/n.ATTEMPT).read_bytes(),b"preserve")

    def test_forward_failure_before_mutation_no_inverse(self):
        self.boundary.install.side_effect=tx.Hold("BASELINE_DRIFT")
        result=self.execute()
        self.assertEqual(result.inverse,"NOT_STARTED")
        self.boundary.inverse.assert_not_called()

    def test_partial_failure_inverse_once(self):
        def failure(plan):
            self.boundary.mutation_started=True
            raise tx.Hold("DB_APPLY")
        self.boundary.install.side_effect=failure
        result=self.execute()
        self.assertEqual((result.status,result.inverse),("HOLD","VERIFIED"))
        self.assertTrue((self.root/n.INVERSE).is_file())
        self.boundary.inverse.assert_called_once_with(self.plan)
        with self.assertRaisesRegex(tx.Hold,"REPLAY"):
            self.execute()

    def test_inverse_timer_or_unknown_state_hold(self):
        def failure(plan):
            self.boundary.mutation_started=True
            self.m.quiet.return_value=False
            raise tx.Hold("DB_APPLY")
        self.boundary.install.side_effect=failure
        self.assertEqual(self.execute().inverse,"HOLD_DB_PRIORITY")
        self.boundary.inverse.assert_not_called()

    def test_inverse_failure_preserves_record_no_retry(self):
        def failure(plan):
            self.boundary.mutation_started=True
            raise tx.Hold("DB_APPLY")
        self.boundary.install.side_effect=failure
        self.boundary.inverse.side_effect=tx.Hold("DB_UNKNOWN_CATALOG")
        self.assertEqual(self.execute().inverse,"HOLD_DB_UNKNOWN_CATALOG")
        self.boundary.inverse.assert_called_once()
        with self.assertRaisesRegex(tx.Hold,"REPLAY"):
            self.execute()

    def test_reservation_write_failure_no_forward(self):
        with patch.object(ops,"once",side_effect=OSError),self.assertRaises(OSError):
            self.execute()
        self.boundary.install.assert_not_called()

    def test_result_write_failure_replay_still_blocked(self):
        real=ops.once
        def write(path,data):
            if path.name==n.RESULT:
                raise OSError()
            real(path,data)
        with patch.object(ops,"once",side_effect=write),self.assertRaises(OSError):
            self.execute()
        self.assertTrue((self.root/n.ATTEMPT).exists())
        with self.assertRaisesRegex(tx.Hold,"REPLAY"):
            self.execute()

    def test_existing_lock_no_creation_or_alias(self):
        path=self.root/"lock"
        with self.assertRaises(FileNotFoundError),n.existing_locks((path,)):
            pass
        self.assertFalse(path.exists())
        path.touch(mode=0o600)
        with n.existing_locks((path,)):
            with self.assertRaises(BlockingIOError),n.existing_locks((path,)):
                pass
        link=self.root/"alias"
        link.symlink_to(path)
        with self.assertRaises(OSError),n.existing_locks((link,)):
            pass


class MutationBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.r=review()
        self.m=Mock(review=self.r,review_sha="a"*64)
        self.b=n.TransitionSite(self.m)
        self.p=n.plan_from_review(self.r,BEFORE)
        self.t=self.p.candidate()
        self.db=Mock()
        self.db.transaction.return_value=nullcontext()
        self.b.local_admin=Mock(side_effect=lambda:nullcontext(self.db))
        self.b._guard_change=Mock()
        self.b.compare_replace_reload=Mock(return_value=True)
        self.b.probes=Mock(return_value=("loaded",NOW))
        self.b.current=Mock(return_value=self.t)
        self.b._baseline=Mock()
        # This suite isolates mutation ordering; the R1-R1 suite exercises
        # the exact durable ACL intent/XID/ownership implementation.
        self.b.record_acl_intent=Mock()
        self.b.record_acl_ready=Mock()
        self.b.verify_acl_precommit=Mock()
        self.b.record_acl_inverse=Mock()
        self.b.verify_acl_inverse_precommit=Mock()
        self.b.config_owner=Mock()
        self.b.config_owner.no_mutation.return_value=True
        self.b.own_acl=Mock()
        self.b.acl_intent={"generation":"loaded","reload":NOW,"hba":"h"}
        self.b.acl_ready={"objects":"test"}
        self.b.machine.root=Path("/never-written")
        self.b._reserved=True
        self.b._phase_record=Mock()
        self.b.quiet=Mock(return_value=True)
        self.addCleanup(patch.stopall)
        patch.object(tx,"_admin").start()
        patch.object(site,"config_generation",return_value="loaded").start()
        patch.object(site,"reload_epoch",return_value=NOW).start()
        patch.object(site,"hba_digest",return_value="h").start()
        patch.object(ops,"once").start()

    def test_install_probes_before_acl(self):
        events=[]
        self.b.compare_replace_reload.side_effect=lambda *a:events.append("config") or True
        self.b.probes.side_effect=lambda *a:events.append("probes") or ("loaded",NOW)
        self.db.execute.side_effect=lambda sql:events.append(sql)
        with patch.object(n,"catalog_pin",side_effect=[self.r["baseline_catalog"],
                        self.r["installed_catalog"],self.r["installed_catalog"]]):
            self.b.install(self.p)
        self.assertLess(events.index("probes"),events.index(tx.INSTALL[2]))
        self.assertIn(tx.REVOKE_GUARD,events)
        self.assertFalse(any(" LOGIN PASSWORD " in x for x in events))

    def test_install_probe_generation_drift_denies_acl(self):
        self.b.probes.return_value=("different",NOW)
        with patch.object(n,"catalog_pin",return_value=self.r["baseline_catalog"]), \
                self.assertRaisesRegex(tx.Hold,"DB_PROBE_GENERATION_DRIFT"):
            self.b.install(self.p)
        self.assertNotIn(tx.INSTALL[2], [c.args[0] for c in self.db.execute.call_args_list])

    def inverse_ready(self):
        self.b._phase="forward"
        self.b.mutation_started=True

    def test_inverse_foreign_pair_denied(self):
        self.inverse_ready()
        for current in (tx.Config(b"foreign",BEFORE.tls),tx.Config(BEFORE.hba,self.t.tls)):
            self.inverse_ready()
            self.b.current.return_value=current
            with self.subTest(current=current),self.assertRaisesRegex(tx.Hold,"DB_INVERSE_PAIR"):
                self.b.inverse(self.p)
        self.b.compare_replace_reload.assert_not_called()

    def test_inverse_unrecognized_catalog_denied(self):
        self.inverse_ready()
        with patch.object(n,"catalog_pin",return_value="0"*64), \
                self.assertRaisesRegex(tx.Hold,"DB_UNKNOWN_CATALOG"):
            self.b.inverse(self.p)
        self.b.compare_replace_reload.assert_not_called()

    def test_inverse_config_only(self):
        self.inverse_ready()
        self.b.current.return_value=tx.Config(self.t.hba,BEFORE.tls)
        with patch.object(n,"catalog_pin",return_value=self.r["baseline_catalog"]):
            self.assertEqual(self.b.inverse(self.p),"VERIFIED")
        self.b.compare_replace_reload.assert_called_once_with(self.b.current.return_value,BEFORE)
        self.assertNotIn(tx.REMOVE[2],[c.args[0] for c in self.db.execute.call_args_list])

    def test_inverse_full_exact_catalog(self):
        self.inverse_ready()
        with patch.object(n,"catalog_pin",side_effect=[self.r["installed_catalog"],
                        self.r["rollback_catalog"],self.r["rollback_catalog"]]):
            self.assertEqual(self.b.inverse(self.p),"VERIFIED")
        self.b.compare_replace_reload.assert_called_once_with(self.t,BEFORE)
        self.assertIn(tx.REMOVE[2],[c.args[0] for c in self.db.execute.call_args_list])

    def test_inverse_wrong_restored_digest_stops_before_reload(self):
        self.inverse_ready()
        with patch.object(n,"catalog_pin",side_effect=[self.r["installed_catalog"],"0"*64]), \
                self.assertRaisesRegex(tx.Hold,"DB_INVERSE_CATALOG"):
            self.b.inverse(self.p)
        self.b.compare_replace_reload.assert_not_called()

    def test_inverse_exact_baseline_no_reload(self):
        self.inverse_ready()
        self.b.current.return_value=BEFORE
        with patch.object(n,"catalog_pin",return_value=self.r["baseline_catalog"]), \
                patch.object(site,"config_generation",return_value=self.r["load_generation"]):
            self.assertEqual(self.b.inverse(self.p),"NO_MUTATION_VERIFIED")
        self.b.compare_replace_reload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
