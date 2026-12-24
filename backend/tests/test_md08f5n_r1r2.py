"""Offline file ownership and commit fault injection. No live DB/Docker/network."""
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import md08_f5n_transition as n, md08_f5n_ownership as own
from app import md08_f5d_ops as ops, md08_f5d_transition as tx, md08_f5d_site as site
from app.md08_f5d_evidence import encode
from app.md08_f5i_access import ConfigAccess, file_identity
from test_md08f5n_transition import review, BEFORE, NOW


def observe(directory):
    return (file_identity(directory.lstat()), tuple(
        (path.name, ops.digest(path.read_bytes()), file_identity(path.lstat()))
        for path in sorted(directory.iterdir())))


class FileBoundary(n.TransitionSite):
    """Real managed-file CAS/ownership and inverse; synthetic DB/mount boundary."""
    def _guard_change(self, expected, *, db=None, pending_epoch=None):
        self._verify_config_snapshot()
        tx.require(self.config_matches(expected), "DB_CONFIG_PAIR_DRIFT")
        owner = self.config_owner
        if pending_epoch is not None:
            tx.require(pending_epoch == self.epoch, "DB_RELOAD_GENERATION_DRIFT")
            owner.verify_load(self.epoch, pending=True)
        else:
            owner.verify_load(self.epoch, None if owner.load_dirty() else self.gen)

    def _observe(self, **kw):
        return Mock(binding=self.observation.binding, files=observe(self.hba.parent))


class FileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        journal, config = self.root/"journal", self.root/"config"
        journal.mkdir(mode=0o700)
        config.mkdir(mode=0o700)
        r = self.r = review()
        m = Mock(root=journal, review=r, review_sha="a"*64)
        b = self.b = FileBoundary(m)
        self.p = n.plan_from_review(r, BEFORE)
        self.candidate = self.p.candidate()
        b.hba, b.fragment = config/"pg_hba.conf", config/"md08-tls.conf"
        self.wrapper = config/"postgresql.conf"
        for path, raw in ((b.hba, BEFORE.hba), (b.fragment, BEFORE.tls), (self.wrapper,b"wrapper\n")):
            path.write_bytes(raw)
            path.chmod(0o600)
        b.access = ConfigAccess(os.geteuid(),os.geteuid())
        b.observation = Mock(binding=("reviewed",))
        b.sql_generation = (r["cluster"],"1800000000.000000")
        b.config_owner = own.ConfigOwnership(journal, {"review_sha":m.review_sha},
                  observe(config), NOW, r["load_generation"])
        b.epoch, b.gen = NOW, r["load_generation"]
        b._phase_record = Mock()
        b._change_enabled = Mock(return_value=True)
        b._reserved = True
        self.db=Mock()
        self.db.transaction.return_value=nullcontext()
        b.local_admin=Mock(side_effect=lambda:nullcontext(self.db))
        b.reload=Mock(side_effect=self.mock_reload)
        b.probes=Mock(side_effect=lambda conf:(b.gen,b.epoch))
        b.begin("forward",self.candidate)
        b.mutation_started = True
        self.addCleanup(patch.stopall)
        patch.object(tx,"_admin").start()
        patch.object(n,"catalog_pin",return_value=r["baseline_catalog"]).start()
        patch.object(site,"config_generation",side_effect=lambda db:b.gen).start()
        patch.object(site,"reload_epoch",side_effect=lambda db:b.epoch).start()

    def mock_reload(self):
        o=self.b.config_owner
        o.start_reload()
        self.b.epoch+=1
        self.b.gen=ops.digest(str(self.b.epoch).encode())
        o.finish_reload(self.b.epoch,self.b.gen)
        return True

    def swap_hba(self):
        self.b._swap(self.b.hba,BEFORE.hba,self.candidate.hba,BEFORE)

    def replace(self,path,raw):
        tmp=self.root/"foreign"
        tmp.write_bytes(raw)
        tmp.chmod(0o600)
        os.replace(tmp,path)

    def inverse(self):
        return self.b.inverse(self.p)

    def test_foreign_identical_candidate_before_first_rename(self):
        self.replace(self.b.hba,self.candidate.hba)
        self.replace(self.b.fragment,self.candidate.tls)
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_OWNER_DRIFT"):
            self.inverse()
        self.b.reload.assert_not_called()
        self.assertEqual(self.b.current(),self.candidate)

    def test_foreign_same_baseline_bytes_different_inode(self):
        self.replace(self.b.hba,BEFORE.hba)
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_OWNER_DRIFT"):
            self.inverse()
        self.b.reload.assert_not_called()

    def test_foreign_identical_published_hba_replacement(self):
        self.swap_hba()
        self.replace(self.b.hba,self.candidate.hba)
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_OWNER_DRIFT"):
            self.inverse()
        self.b.reload.assert_not_called()

    def test_inplace_same_bytes_detected(self):
        self.swap_hba()
        path=self.b.hba
        mtime=path.stat().st_mtime_ns
        os.utime(path,ns=(mtime,mtime+1_000_000))
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_OWNER_DRIFT"):
            self.inverse()

    def test_wrapper_same_bytes_replaced(self):
        self.replace(self.wrapper,b"wrapper\n")
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_OWNER_DRIFT"):
            self.inverse()

    def test_partial_owned_hba_only_inverse_preserves_tls_inode(self):
        tls_before=file_identity(self.b.fragment.stat())
        self.swap_hba()
        self.assertEqual(self.inverse(),"VERIFIED")
        self.assertEqual(self.b.current(),BEFORE)
        self.assertEqual(file_identity(self.b.fragment.stat()),tls_before)
        self.b.reload.assert_called_once()
        self.assertTrue((self.b.machine.root/own.slot("inverse","hba","receipt")).is_file())
        self.assertFalse((self.b.machine.root/own.slot("inverse","tls","intent")).exists())

    def test_full_owned_forward_and_inverse(self):
        self.assertTrue(self.b.compare_replace_reload(BEFORE,self.candidate))
        self.assertEqual(self.b.current(),self.candidate)
        self.assertEqual(self.inverse(),"VERIFIED")
        self.assertEqual(self.b.current(),BEFORE)
        self.assertEqual(self.b.reload.call_count,2)
        self.assertEqual(len(self.b.config_owner.records),12)

    def test_no_mutation_baseline_never_reloaded(self):
        self.assertEqual(self.inverse(),"NO_MUTATION_VERIFIED")
        self.b.reload.assert_not_called()

    def test_intent_written_rename_failure_baseline_not_reloaded(self):
        with patch.object(os,"replace",side_effect=OSError),self.assertRaises(OSError):
            self.swap_hba()
        self.assertTrue((self.b.machine.root/own.slot("forward","hba","intent")).is_file())
        self.assertEqual(self.b.current(),BEFORE)
        self.assertEqual(self.inverse(),"NO_MUTATION_VERIFIED")
        self.b.reload.assert_not_called()

    def test_receipt_failure_after_rename_holds_without_inverse(self):
        real=ops.once
        def write(path,raw):
            if path.name==own.slot("forward","hba","receipt"):
                raise OSError("injected")
            real(path,raw)
        with patch.object(ops,"once",side_effect=write),self.assertRaises(OSError):
            self.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),self.candidate.hba)
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_OWNER_DRIFT"):
            self.inverse()
        self.b.reload.assert_not_called()

    def test_failed_intent_write_does_not_rename(self):
        with patch.object(ops,"once",side_effect=OSError),self.assertRaises(OSError):
            self.swap_hba()
        self.assertEqual(self.b.current(),BEFORE)

    def test_partial_intent_write_holds(self):
        real=ops.once
        def write(path,raw):
            real(path,b"partial")
            raise OSError("fsync failure")
        with patch.object(ops,"once",side_effect=write),self.assertRaises(OSError):
            self.swap_hba()
        self.assertEqual(self.b.current(),BEFORE)
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_FOREIGN_RECORD"):
            self.inverse()

    def test_intent_tamper_after_publication(self):
        self.swap_hba()
        path=self.b.machine.root/own.slot("forward","hba","intent")
        path.write_bytes(b"tampered")
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_RECORD_DRIFT"):
            self.inverse()

    def test_receipt_same_bytes_different_inode(self):
        self.swap_hba()
        path=self.b.machine.root/own.slot("forward","hba","receipt")
        self.replace(path,path.read_bytes())
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_RECORD_DRIFT"):
            self.inverse()

    def test_receipt_deleted(self):
        self.swap_hba()
        (self.b.machine.root/own.slot("forward","hba","receipt")).unlink()
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_RECORD_DRIFT"):
            self.inverse()

    def test_unowned_record_replay_denied(self):
        ops.once(self.b.machine.root/own.slot("forward","tls","receipt"),b"foreign")
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_FOREIGN_RECORD"):
            self.inverse()

    def test_external_reload_on_unchanged_baseline_holds(self):
        self.b.epoch+=1
        with self.assertRaisesRegex(tx.Hold,"DB_RELOAD_GENERATION_DRIFT"):
            self.inverse()
        self.b.reload.assert_not_called()

    def test_external_reload_after_partial_publish_holds(self):
        self.swap_hba()
        self.b.epoch+=1
        with self.assertRaisesRegex(tx.Hold,"DB_RELOAD_GENERATION_DRIFT"):
            self.inverse()

    def test_external_reload_after_confirmed_forward_holds(self):
        self.b.compare_replace_reload(BEFORE,self.candidate)
        self.b.epoch+=1
        with self.assertRaisesRegex(tx.Hold,"DB_RELOAD_GENERATION_DRIFT"):
            self.inverse()
        self.assertEqual(self.b.reload.call_count,1)

    def test_changed_loaded_digest_same_epoch_holds(self):
        self.b.gen="f"*64
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_LOADED_DRIFT"):
            self.inverse()

    def test_pending_reload_blocks_inverse_even_if_epoch_unchanged(self):
        self.swap_hba()
        self.b.config_owner.start_reload()
        with self.assertRaisesRegex(tx.Hold,"DB_RELOAD_UNCERTAIN"):
            self.inverse()
        self.b.reload.assert_not_called()

    def test_inverse_replay_denied(self):
        self.swap_hba()
        self.assertEqual(self.inverse(),"VERIFIED")
        with self.assertRaises(tx.Hold):
            self.inverse()

    def test_production_guard_detects_late_same_byte_inode_drift(self):
        # Execute the production guard, with only the actual DB/Docker
        # reads simulated; replace the file between the two local checks.
        self.b.quiet=Mock(return_value=True)
        self.b._generation=Mock()
        def late(*args):
            self.replace(self.b.hba,BEFORE.hba)
            return self.b.observation.generation
        with patch.object(n.prep,"mapped_bytes"), \
                patch.object(n.prep,"transition_database_generation",side_effect=late), \
                self.assertRaisesRegex(tx.Hold,"DB_CONFIG_OWNER_DRIFT"):
            n.TransitionSite._guard_change(self.b,BEFORE,db=self.db)

    def test_production_guard_accepts_exact_baseline(self):
        self.b.quiet=Mock(return_value=True)
        self.b._generation=Mock()
        with patch.object(n.prep,"mapped_bytes"), \
                patch.object(n.prep,"transition_database_generation",
                             return_value=self.b.observation.generation):
            n.TransitionSite._guard_change(self.b,BEFORE,db=self.db)

    def test_reload_second_session_epoch_drift_blocks_receipt(self):
        self.swap_hba()
        self.b._target=self.b.current()
        def query(sql):
            self.b.epoch+=1
            self.b.gen=ops.digest(b"loaded")
            return Mock(**{"fetchone.return_value":(True,)})
        self.db.execute.side_effect=query
        calls=0
        def session():
            nonlocal calls
            calls+=1
            if calls==3:
                self.b.epoch+=1
            return nullcontext(self.db)
        self.b.local_admin.side_effect=session
        with self.assertRaisesRegex(tx.Hold,"DB_RELOAD_GENERATION_DRIFT"):
            self.b.reload_pg()
        self.db.execute.assert_called_once()
        self.assertIsNotNone(self.b.config_owner.pending_reload)
        self.assertFalse((self.b.machine.root/own.slot("forward","reload","receipt")).exists())

    def test_loaded_seal_requires_both_publications_and_reload(self):
        self.swap_hba()
        with self.assertRaisesRegex(tx.Hold,"DB_CONFIG_NOT_LOADED_OWNED"):
            self.b.config_owner.loaded_seal()

    def test_loaded_seal_same_through_inverse_entry(self):
        self.b.compare_replace_reload(BEFORE,self.candidate)
        pin=self.b.config_owner.loaded_seal()
        self.b.config_owner.enter("inverse")
        self.assertEqual(pin,self.b.config_owner.loaded_seal())

    def test_real_reload_boundary_fresh_session_receipt(self):
        self.swap_hba()
        self.b._target=self.b.current()
        def query(sql):
            self.assertEqual(sql,"SELECT pg_reload_conf()")
            self.b.epoch+=1
            self.b.gen=ops.digest(b"new-loaded-files")
            return Mock(**{"fetchone.return_value":(True,)})
        self.db.execute.side_effect=query
        self.assertTrue(self.b.reload_pg())
        self.db.execute.assert_called_once_with("SELECT pg_reload_conf()")
        self.assertEqual(self.b.local_admin.call_count,3)
        self.assertEqual(self.b.config_owner.generation,self.b.gen)
        self.assertIsNone(self.b.config_owner.pending_reload)

    def test_reload_command_unknown_no_retry_or_inverse(self):
        self.swap_hba()
        self.b._target=self.b.current()
        self.db.execute.side_effect=OSError
        with self.assertRaises(OSError):
            self.b.reload_pg()
        self.db.execute.assert_called_once()
        with self.assertRaisesRegex(tx.Hold,"DB_RELOAD_UNCERTAIN"):
            self.inverse()

    def test_reload_receipt_failure_no_retry(self):
        self.swap_hba()
        self.b._target=self.b.current()
        def query(sql):
            self.b.epoch+=1
            self.b.gen=ops.digest(b"loaded")
            return Mock(**{"fetchone.return_value":(True,)})
        self.db.execute.side_effect=query
        real=ops.once
        def write(path,raw):
            if path.name==own.slot("forward","reload","receipt"):
                raise OSError
            real(path,raw)
        with patch.object(ops,"once",side_effect=write),self.assertRaises(OSError):
            self.b.reload_pg()
        self.db.execute.assert_called_once()
        with self.assertRaisesRegex(tx.Hold,"DB_RELOAD_UNCERTAIN"):
            self.inverse()


class CommitTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.r=review()
        self.b=n.TransitionSite(Mock(root=self.root, review=self.r,review_sha="a"*64))
        self.b._phase="forward"
        self.b.config_owner=Mock()
        self.b.config_owner.loaded_seal.return_value="c"*64
        self.b.sql_generation=(self.r["cluster"],"1800000000.000000")
        self.b._guard_change=Mock()
        self.b._verify_config_snapshot=Mock()
        self.p=n.plan_from_review(self.r,BEFORE)
        self.xid=str(2**32+123)
        self.rows=[(k,v,str(100+i),"123") for i,(k,v) in enumerate(sorted(n.ACL_OBJECT_NAMES))]
        self.gen=ops.digest(b"generation")
        self.hba=ops.digest(b"hba")
        self.db=Mock()
        self.db.execute.side_effect=self.query
        self.addCleanup(patch.stopall)
        self.epoch=patch.object(site,"reload_epoch",return_value=NOW).start()
        self.loaded=patch.object(site,"config_generation",return_value=self.gen).start()
        patch.object(site,"hba_digest",return_value=self.hba).start()
        self.catalog=patch.object(n,"catalog_pin",return_value=self.r["installed_catalog"]).start()
        self.b.record_acl_intent(self.db,self.p,self.gen,NOW)
        self.b.record_acl_ready(self.db)

    def query(self,sql,args=None):
        if sql=="SELECT pg_current_xact_id()::text":
            return Mock(**{"fetchone.return_value":(self.xid,)})
        if sql=="SELECT pg_xact_status(%s::xid8)":
            return Mock(**{"fetchone.return_value":("committed",)})
        if sql==n.ACL_OBJECT_SQL:
            return Mock(**{"fetchall.return_value":self.rows})
        return Mock()

    def check(self):
        self.b.verify_acl_precommit(self.db,self.p)

    def test_exact_precommit_receipts(self):
        self.check()
        self.b._verify_config_snapshot.assert_called_once()

    def test_intent_tamper_before_commit(self):
        (self.root/n.ACL_INTENT).write_bytes(b"tampered")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT_RECORD"):
            self.check()

    def test_ready_same_bytes_new_inode_before_commit(self):
        path=self.root/n.ACL_READY
        replacement=self.root/"replacement"
        replacement.write_bytes(path.read_bytes())
        replacement.chmod(0o600)
        os.replace(replacement,path)
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT_RECORD"):
            self.check()

    def test_ready_missing_before_commit(self):
        (self.root/n.ACL_READY).unlink()
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT_RECORD"):
            self.check()

    def test_xid_drift_before_commit(self):
        self.xid=str(2**32+124)
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT"):
            self.check()

    def test_object_drift_before_commit(self):
        self.rows[-1]=(*self.rows[-1][:2],"999","123")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT"):
            self.check()

    def test_catalog_drift_before_commit(self):
        self.catalog.return_value="0"*64
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT"):
            self.check()

    def test_reload_drift_before_commit(self):
        self.epoch.return_value=NOW+1
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_GENERATION"):
            self.check()

    def test_foreign_commit_marker_denied(self):
        ops.once(self.root/n.ACL_COMMIT,b"foreign")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT_RECORD"):
            self.check()

    def test_precommit_guard_failure_aborts_transaction(self):
        events=[]
        @contextmanager
        def transaction():
            try:
                yield
            except Exception:
                events.append("rollback")
                raise
            else:
                events.append("commit")
        self.db.transaction.side_effect=transaction
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT_RECORD"):
            with n.BudgetConnection(self.db,self.b.machine).transaction():
                (self.root/n.ACL_READY).write_bytes(b"tampered")
                self.check()
        self.assertEqual(events,["rollback"])

    def test_config_seal_drift_before_commit(self):
        self.b.config_owner.loaded_seal.return_value="d"*64
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_CONFIG_SEAL"):
            self.check()

    def test_install_invokes_guard_inside_acl_transaction(self):
        root=self.root/"fresh"
        root.mkdir(mode=0o700)
        b=n.TransitionSite(Mock(root=root,review=self.r,review_sha="a"*64))
        b.config_owner=Mock()
        b.config_owner.loaded_seal.return_value="c"*64
        b.sql_generation=self.b.sql_generation
        b._reserved=True
        b._phase_record=Mock()
        b._baseline=Mock()
        b._guard_change=Mock()
        b._verify_config_snapshot=Mock()
        b.quiet=Mock(return_value=True)
        b.compare_replace_reload=Mock(return_value=True)
        b.probes=Mock(return_value=(self.gen,NOW))
        b.local_admin=Mock(side_effect=lambda:nullcontext(self.db))
        events=[]
        @contextmanager
        def transaction():
            try:
                yield
            except Exception:
                events.append("rollback")
                raise
            else:
                events.append("commit")
        self.db.transaction.side_effect=transaction
        actual=b.record_acl_ready
        def tamper(db):
            actual(db)
            (root/n.ACL_READY).write_bytes(b"changed before commit")
        b.record_acl_ready=tamper
        self.catalog.side_effect=[self.r["baseline_catalog"],self.r["installed_catalog"],
                                  self.r["installed_catalog"]]
        with patch.object(tx,"_admin"),self.assertRaisesRegex(tx.Hold,"DB_ACL_PRECOMMIT_RECORD"):
            b.install(self.p)
        self.assertEqual(events,["commit","rollback"])
        self.assertFalse((root/n.ACL_COMMIT).exists())

    def test_inverse_exact_precommit_record(self):
        self.catalog.return_value=self.r["rollback_catalog"]
        record=self.b.record_acl_inverse()
        self.b.verify_acl_inverse_precommit(self.db,self.p.candidate(),record)

    def test_inverse_record_drift_before_commit(self):
        self.catalog.return_value=self.r["rollback_catalog"]
        record=self.b.record_acl_inverse()
        (self.root/n.ACL_INVERSE).write_bytes(b"foreign")
        with self.assertRaisesRegex(tx.Hold,"DB_ACL_INVERSE_RECORD_DRIFT"):
            self.b.verify_acl_inverse_precommit(self.db,self.p.candidate(),record)


if __name__=="__main__":
    unittest.main()
