"""R6 focused offline fault injection; no actual PostgreSQL/Docker/host access."""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import os
import tempfile

from app import md08_f5n_deadline as d, md08_f5n_authority as a
from app import md08_f5n_fence as fence, md08_f5n_ready as r
from app import md08_f5n_ownership as own, md08_f5d_transition as tx
from app import md08_f5d_ops as ops, md08_md06_ops_refresh as link
from app import md08_f5n_measured as measured
from app.md08_f5d_evidence import encode
from test_md08f5n_r4er5 import FakeDriver
import test_md08f5n_r4er3 as prior
import test_md08f5n_r1r2 as files


class ControlSQLTests(TestCase):
    def setUp(self):
        self.clock=[2.]
        self.raw=FakeDriver(self.clock)
        self.raw.timeout=100
        self.db=d.SQLBoundary(self.raw,lambda:self.clock[0],Mock(),initial_timeout=100)

    def test_reproduced_previous_1000ms_cap_never_dispatches_on_250ms_request(self):
        self.db.execute("SELECT first")
        self.assertEqual(self.raw.timeout,1000)
        self.clock[0]=.25
        calls=list(self.raw.calls)
        with self.assertRaisesRegex(tx.Hold,"DB_R6_SQL_PREVIOUS_CAP"):
            self.db.execute("SELECT second")
        self.assertEqual(self.raw.calls,calls)

    def test_previous_cap_fits_short_request(self):
        self.clock[0]=.25
        self.db.execute("SELECT short")
        self.assertEqual(self.raw.calls[0],(d.SET_TIMEOUT_SQL,("125ms",False),100))
        self.assertEqual(self.raw.calls[-1],("SELECT short",None,125))

    def test_setter_missing_or_wrong_receipt_blocks_even_readback(self):
        for row in (None,("5s",),("125",),(125,),("125ms","unexpected")):
            with self.subTest(row=row):
                raw=FakeDriver(self.clock);raw.timeout=100
                original=raw.execute
                def bad(sql,args=None):
                    result=original(sql,args)
                    if sql==d.SET_TIMEOUT_SQL:raw.rows=row
                    return result
                raw.execute=bad
                db=d.SQLBoundary(raw,lambda:self.clock[0],Mock(),initial_timeout=100)
                self.clock[0]=.25
                with self.assertRaisesRegex(tx.Hold,"DB_R6_SQL_SET_RECEIPT"):
                    db.execute("SELECT 1")
                self.assertEqual([x[0] for x in raw.calls],[d.SET_TIMEOUT_SQL])

    def test_setter_canonical_seconds_accepted(self):
        raw=self.raw;original=raw.execute
        def normalized(sql,args=None):
            result=original(sql,args)
            if sql==d.SET_TIMEOUT_SQL:raw.rows=("1s",)
            return result
        raw.execute=normalized
        self.db.execute("SELECT 1")
        self.assertEqual(raw.timeout,1000)

    def test_commit_restores_session_cap_not_shorter_local_cap(self):
        # BEGIN installs a 1000ms session cap. COMMIT is admitted under
        # a 600ms local cap; next request must still consider 1000ms.
        self.db.execute("BEGIN")
        self.clock[0]=1.2
        self.db.execute("COMMIT")
        self.assertEqual(self.db.timeout,1000)
        self.clock[0]=.8
        calls=list(self.raw.calls)
        with self.assertRaisesRegex(tx.Hold,"DB_R6_SQL_PREVIOUS_CAP"):
            self.db.execute("SELECT second")
        self.assertEqual(self.raw.calls,calls)

    def test_begin_guard_spends_previous_cap_before_set(self):
        self.db.execute("SELECT first")
        self.clock[0]=1.1
        def spend():self.clock[0]=1.01
        self.db.guard=spend
        calls=list(self.raw.calls)
        with self.assertRaisesRegex(tx.Hold,"DB_R6_SQL_PREVIOUS_CAP"):
            self.db.execute("BEGIN")
        self.assertEqual(self.raw.calls,calls)

    def test_prior_cap_failure_latches_no_retry(self):
        self.db.execute("SELECT first")
        self.clock[0]=.25
        with self.assertRaises(tx.Hold):self.db.execute("SELECT short")
        self.clock[0]=10.
        calls=list(self.raw.calls)
        with self.assertRaisesRegex(tx.Hold,"BOUNDARY_FAILED"):self.db.execute("SELECT retry")
        self.assertEqual(self.raw.calls,calls)

    def test_late_control_result_blocks_readback_and_domain(self):
        self.clock[0]=.25
        original=self.raw.execute
        def late(sql,args=None):
            result=original(sql,args)
            self.clock[0]=-.1
            return result
        self.raw.execute=late
        with self.assertRaises(tx.Hold):self.db.execute("SELECT 1")
        self.assertEqual([x[0] for x in self.raw.calls],[d.SET_TIMEOUT_SQL])

    def test_nested_failure_caught_by_callback_cannot_dispatch_outer(self):
        self.db.execute("BEGIN")
        def nested():
            self.clock[0]=.1
            try:self.db.execute("SELECT guard")
            except tx.Hold:pass
            self.clock[0]=2.
        with self.assertRaisesRegex(tx.Hold,"BOUNDARY_FAILED"):
            self.db.execute("COMMIT",before_dispatch=nested)
        self.assertNotIn("COMMIT",[x[0] for x in self.raw.calls])

    def test_unknown_or_disabled_startup_cap_refused(self):
        for cap in (None,0,-1,5001,True,100.0):
            with self.subTest(cap=cap),self.assertRaisesRegex(tx.Hold,"INITIAL_CAP"):
                d.SQLBoundary(self.raw,lambda:2.,Mock(),initial_timeout=cap)

    def test_startup_cap_must_still_fit_after_preparation(self):
        with self.assertRaisesRegex(tx.Hold,"STARTUP_CAP"):
            d.startup_options(lambda:.12,cap=100)


class FenceTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.target=self.root/"target";self.target.write_bytes(b"one")

    def test_readonly_fence_preserves_file_and_checks_once(self):
        prior=self.target.stat().st_ino
        with fence.watch((self.target,)) as check:
            self.assertEqual(self.target.read_bytes(),b"one")
            self.assertTrue(check())
            with self.assertRaisesRegex(tx.Hold,"FENCE_REUSE"):check()
        self.assertEqual(self.target.stat().st_ino,prior)

    def test_unrelated_single_name_event_not_a_mutation(self):
        with fence.watch((self.target,)) as check:
            (self.root/"unrelated").write_bytes(b"x")
            self.assertTrue(check())

    def test_whole_directory_unknown_entry_rejected(self):
        with fence.watch(directories=(self.root,)) as check:
            (self.root/"unreviewed").write_bytes(b"x")
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):check()

    def test_mutate_restore_bytes_detected(self):
        with fence.watch((self.target,)) as check:
            self.target.write_bytes(b"foreign")
            self.target.write_bytes(b"one")
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):check()

    def test_same_bytes_atomic_replacement_detected(self):
        with fence.watch((self.target,)) as check:
            tmp=self.root/"new";tmp.write_bytes(b"one");tmp.replace(self.target)
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):check()

    def test_named_path_removal_detected(self):
        with fence.watch((self.target,)) as check:
            self.target.unlink()
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):check()

    def test_directory_rename_detected(self):
        sub=self.root/"sub";sub.mkdir()
        p=sub/"pin";p.write_bytes(b"x")
        with fence.watch((p,)) as check:
            sub.rename(self.root/"moved")
            sub.mkdir()
            with self.assertRaises((tx.Hold,FileNotFoundError)):check()

    def test_queue_overflow_fails_closed(self):
        import struct
        with fence.watch((self.target,)) as check:
            with patch.object(fence.os,"read",return_value=struct.pack("iIII",-1,0x4000,0,0)):
                with self.assertRaisesRegex(tx.Hold,"FENCE_QUEUE"):check()

    def test_unavailable_inotify_fails_closed(self):
        with patch.object(fence.ctypes,"CDLL",side_effect=OSError):
            with self.assertRaisesRegex(tx.Hold,"FENCE_UNAVAILABLE"):
                with fence.watch((self.target,)):self.fail("cannot accept unwatched state")

    def test_partial_registration_closes_owned_descriptors(self):
        before=set(os.listdir("/proc/self/fd"))
        missing=self.root/"absent"/"pin"
        with self.assertRaises((tx.Hold,FileNotFoundError)):
            with fence.watch((self.target,missing)):self.fail("missing watch")
        self.assertEqual(set(os.listdir("/proc/self/fd")),before)


class PublicationBoundaryTests(TestCase):
    """Actual ConfigFiles._swap, ownership journal, CAS and kernel watch.
    Only root authority / DB / mount observations are synthetic.
    """
    def setUp(self):
        self.f=files.FileTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.b=self.f.b
        machine=self.b.machine
        machine.deadline_ready=Mock(spec=r.Checker);machine.deadline_ready.pid=123
        machine.config=self.f.root/"review";machine.config.mkdir()
        progress=self.f.root/"progress";progress.mkdir()
        shared=self.f.root/"shared";projection=self.f.root/"projection"
        import time
        _,source=prior.SourceTests().refresh_fixture(time.time())
        machine.latest_snapshot,machine.prearm_document,digests=prior.live_sources(projection,shared,source)
        machine.paths=SimpleNamespace(md08_progress=progress,kis_shared=shared,md06_ro=projection)
        self.source=source
        for path in a.lock_paths(machine.root,machine.paths):
            path.write_bytes(b"lock");path.chmod(0o600)
        root=self.f.root/"pins";root.mkdir()
        self.pins=[]
        for n in range(4):
            p=root/str(n);p.write_bytes(b"pin")
            self.pins.append((p,files.n.root_record_identity(p.lstat())))
        self.witness_path=root/"witness";self.witness_path.write_bytes(b"witness")
        self.witness={"phase":"forward","binding":{"review":machine.review_sha,
                      "refresh_evidence":"a"*64}}
        self.seal=(self.witness,files.n.root_record_identity(self.witness_path.lstat()),tuple(self.pins))
        self.addCleanup(patch.stopall)
        patch.object(a,"root_path",return_value=self.witness_path).start()
        patch.object(a,"confirm",return_value=(10.,self.seal)).start()
        patch.object(a,"state",return_value=(self.witness,10.)).start()
        anchor=root/"refresh";anchor.write_text("a"*64)
        patch.object(r,"REFRESH_ANCHOR",anchor).start()
        patch.object(r,"load_refresh_evidence",return_value=("a"*64,digests)).start()
        patch.object(r.site,"_root_pin",return_value="a"*64).start()
        patch.object(a,"verify_publication_owners").start()

    def receipt(self):
        return (self.b.machine.root/own.slot("forward","hba","receipt")).exists()

    def test_normal_owned_publication_pass(self):
        self.f.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),self.f.candidate.hba)
        self.assertTrue(self.receipt())
        self.assertIsNone(self.b._publication_witness)

    def test_foreign_config_during_final_pin_check_not_overwritten(self):
        foreign=b"# foreign configuration\n";original=a.verify_publication_pins
        def race(pins):
            original(pins)
            self.f.replace(self.b.hba,foreign)
        with patch.object(a,"verify_publication_pins",side_effect=race):
            with self.assertRaisesRegex(tx.Hold,"CONFIG_RACE|FENCE_MUTATION"):
                self.f.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),foreign)
        self.assertFalse(self.receipt())
        self.assertIsNone(self.b._publication_witness)

    def test_other_managed_file_change_during_final_pin_check(self):
        foreign=b"# foreign wrapper\n";original=a.verify_publication_pins
        def race(pins):
            original(pins)
            self.f.replace(self.f.wrapper,foreign)
        with patch.object(a,"verify_publication_pins",side_effect=race):
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):
                self.f.swap_hba()
        self.assertEqual(self.f.wrapper.read_bytes(),foreign)
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)
        self.assertFalse(self.receipt())

    def test_root_pin_revoked_during_last_config_read(self):
        from app import md08_f5i_access as access
        original=access.read_file
        def race(fd,name,policy):
            result=original(fd,name,policy)
            if hasattr(self.b,"_publication_witness") and self.b._publication_witness is None and name==self.b.hba.name:
                self.pins[0][0].write_bytes(b"revoked")
            return result
        with patch.object(access,"read_file",side_effect=race):
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):self.f.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)
        self.assertFalse(self.receipt())

    def test_pending_appears_during_final_cas(self):
        from app import md08_f5i_access as access
        original=access.read_file
        pending=self.b.machine.root/"pending.json"
        def race(fd,name,policy):
            result=original(fd,name,policy)
            if hasattr(self.b,"_publication_witness") and self.b._publication_witness is None and name==self.b.hba.name:
                pending.write_bytes(b"pending")
            return result
        with patch.object(access,"read_file",side_effect=race):
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):self.f.swap_hba()
        self.assertEqual(pending.read_bytes(),b"pending")
        self.assertFalse(self.receipt())

    def test_lock_release_at_final_check_refuses_publication(self):
        with patch.object(a,"verify_publication_owners",side_effect=tx.Hold("OWNER_DRIFT")):
            with self.assertRaisesRegex(tx.Hold,"OWNER_DRIFT"):self.f.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)
        self.assertFalse(self.receipt())

    def test_link_change_during_final_cas_after_refresh_check(self):
        from app import md08_f5i_access as access
        original=access.read_file
        path=self.b.machine.paths.kis_shared/link.OPS_LINK_FILENAME
        def race(fd,name,policy):
            result=original(fd,name,policy)
            if hasattr(self.b,"_publication_witness") and self.b._publication_witness is None and name==self.b.hba.name:
                path.write_bytes(b"new source")
            return result
        with patch.object(access,"read_file",side_effect=race):
            with self.assertRaises((link.OpsRefreshError,tx.Hold)):self.f.swap_hba()
        self.assertEqual(path.read_bytes(),b"new source")
        self.assertFalse(self.receipt())

    def test_changed_authority_after_registration_refuses_rename(self):
        with patch.object(a,"state",return_value=({"phase":"inverse"},10.)):
            with self.assertRaisesRegex(tx.Hold,"PUBLICATION_AUTHORITY"):self.f.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)
        self.assertFalse(self.receipt())


class LiveLinkBoundaryTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.config=self.root/"review";self.config.mkdir(mode=0o700)
        self.shared=self.root/"shared";self.projection=self.root/"projection"
        self.anchor=self.root/"refresh.sha256"
        self.pin="a"*64;self.anchor.write_text(self.pin)
        import time
        self.proof,self.source=prior.SourceTests().refresh_fixture(time.time())
        self.snapshot,self.doc,self.digests=prior.live_sources(self.projection,self.shared,self.source)
        self.raw=self.source["after"]["link_raw"].encode()
        self.path=self.shared/link.OPS_LINK_FILENAME

    def run_check(self,pin_read=None):
        with patch.object(r,"REFRESH_ANCHOR",self.anchor),patch.object(r,"load_refresh_evidence",return_value=(self.pin,self.digests)),patch.object(r.site,"_root_pin",side_effect=pin_read or (lambda path:self.pin)):
            return r.verify_live_refresh(self.config,self.doc,self.snapshot,self.shared,self.pin,projection_dir=self.projection)

    def test_exact_original_live_bytes_and_identity(self):
        self.assertTrue(self.run_check())

    def test_reproduced_last_pin_read_mutation_rejected(self):
        reads=[0]
        def read_pin(path):
            reads[0]+=1
            if reads[0]==2:self.path.write_bytes(self.raw+b" ")
            return self.pin
        with self.assertRaises((link.OpsRefreshError,tx.Hold)):self.run_check(read_pin)
        self.assertEqual(self.path.read_bytes(),self.raw+b" ")

    def test_same_bytes_replacement_at_final_pin_read(self):
        reads=[0]
        def read_pin(path):
            reads[0]+=1
            if reads[0]==2:
                p=self.shared/"new";p.write_bytes(self.raw);p.chmod(0o600);p.replace(self.path)
            return self.pin
        with self.assertRaises((link.OpsRefreshError,tx.Hold)):self.run_check(read_pin)
        self.assertEqual(self.path.read_bytes(),self.raw)

    def test_pin_change_during_final_live_identity_check(self):
        original=link.verify_ops_link_identity
        def race(path,expected):
            original(path,expected)
            self.anchor.write_text("b"*64)
        with patch.object(link,"verify_ops_link_identity",side_effect=race):
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):self.run_check()

    def test_review_source_changes_during_final_live_identity_check(self):
        original=link.verify_ops_link_identity
        def race(path,expected):
            original(path,expected)
            (self.config/"r7-refresh-source.json").write_bytes(b"changed")
        with patch.object(link,"verify_ops_link_identity",side_effect=race):
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):self.run_check()

    def test_previous_r5_source_purpose_cannot_be_relabelled(self):
        proof,source=prior.SourceTests().refresh_fixture()
        source["purpose"]="F5N_R5_LINKED_SNAPSHOT_SOURCE_V1"
        proof["source_receipt"]=ops.digest(encode(source))
        with self.assertRaisesRegex(tx.Hold,"REFRESH_SOURCE"):
            measured.refresh_source(encode(source),proof)

class KernelOwnerBoundaryTests(TestCase):
    def test_released_actual_temp_lock_blocks_final_publication(self):
        import fcntl
        f=prior.RootWitnessIntegrationTests("test_exact_reserved_witness_and_kernel_locks")
        f.setUp();self.addCleanup(f.doCleanups)
        with files.n.existing_locks(f.locks) as held:
            witness,_=f.witness()
            a.verify_publication_owners(f.machine,witness,os.getpid(),os.getpid())
            fcntl.flock(held[0][1],fcntl.LOCK_UN)
            with self.assertRaises(tx.Hold):
                a.verify_publication_owners(f.machine,witness,os.getpid(),os.getpid())
