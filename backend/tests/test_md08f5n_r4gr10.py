"""R10 offline fault injection; no PG17, Docker, KIS or approval operations."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import os
import socket
import tempfile
import time

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d, md08_f5n_r4g_validation as v
from app import md08_f5n_transition as n, md08_f5n_ownership as own
from app import md08_f5n_r4g_owner_wire as wire, md08_f5n_r4g_reload as reload
from app import md08_f5n_r4g_reap as reap, md08_f5n_r4g_sql as sql
from app import md08_f5n_r4g_observer as observer, md08_f5n_r4g_supervisor as sup
from app import md08_f5n_r4g_tail as tail, md08_f5n_r4g_owner as owner
from app import md08_f5n_r4g_refresh as refresh
from app.md08_f5d_evidence import encode

RUN="1"*64
GEN="2"*64
PIN="3"*64

class OwnershipIPC(TestCase):
    def test_abstract_endpoint_exact_run(self):
        name=wire.endpoint(RUN)
        self.assertTrue(name.startswith("\0"))
        self.assertLess(len(os.fsencode(name)),108)
        self.assertNotEqual(name,wire.endpoint(GEN))
        with self.assertRaises(tx.Hold):wire.endpoint("../x")

    def test_real_abstract_socket_round_trip(self):
        # Synthetic test, no filesystem or externally reachable network.
        import secrets
        name=wire.endpoint(secrets.token_hex(32))
        try:a=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        except PermissionError:self.skipTest("executor disallows AF_UNIX socket creation; socketpair lifecycle tested")
        with a:
            try:a.bind(name);a.listen(1)
            except PermissionError:self.skipTest("executor disallows abstract socket bind")
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as b:
                b.connect(name)
                c,_=a.accept()
                with c:
                    self.assertEqual(a.getsockname(),os.fsencode(name))
                    self.assertEqual(b.getpeername(),os.fsencode(name))
                    b.sendall(b"r10")
                    self.assertEqual(c.recv(3),b"r10")

    def test_pending_requires_actual_intent(self):
        config=Mock(run=RUN)
        config.ownership.pending_reload=None
        req={"run":RUN,"sequence":1,"op":"pending"}
        with patch.object(wire.d,"_recv",return_value=req),patch.object(wire,"peer"),patch.object(wire,"process_identity",return_value=1):
            with self.assertRaisesRegex(tx.Hold,"OWNER_PENDING"):
                wire.serve_owned(config,None,lambda:1,1)
        config.snapshot.assert_not_called()

    def test_export_only_current_phase(self):
        config=object.__new__(owner.ConfigOwner)
        config.ownership=SimpleNamespace(phase="forward")
        config.guard=Mock(return_value=1)
        with self.assertRaisesRegex(tx.Hold,"RECORD_PHASE"):config.phase_originals("inverse")

    def test_final_close_does_not_mutate(self):
        config=object.__new__(owner.ConfigOwner)
        config.ownership=Mock(pending_reload=None)
        config.guard=Mock(return_value=1)
        config.snapshot=Mock(return_value="state")
        config.phase_end=(1,1)
        self.assertEqual(config.finish(),{"closed":True})
        self.assertIsNone(config.phase_end)
        config.ownership.verify_snapshot.assert_called_once_with("state")
        config.ownership.enter.assert_not_called()

    def test_final_close_rejects_pending(self):
        config=object.__new__(owner.ConfigOwner)
        config.ownership=Mock(pending_reload={})
        config.guard=Mock()
        with self.assertRaisesRegex(tx.Hold,"OWNER_CLOSE"):config.finish()
        config.guard.assert_not_called()

    def test_nonroot_control_rejects_before_creation(self):
        if os.geteuid()==0:self.skipTest("nonroot-specific")
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);root.chmod(0o711)
            with patch.object(owner,"ROOT",root):
                with self.assertRaisesRegex(tx.Hold,"CONTROL_DIRECTORY"):
                    reload._control_once(root/"loaded.json",b"{}")
            self.assertEqual(list(root.iterdir()),[])

class Reaping(TestCase):
    def _child(self,program):
        channel,child=sql.launch(program)
        self.addCleanup(channel.close)
        self.addCleanup(lambda: (child.kill(),child.wait(1)))
        return child

    def test_real_children_normal_exit(self):
        a=self._child(lambda _:None);b=self._child(lambda _:None)
        with reap.owned_children({"a":a,"b":b},time.time()+1,time.monotonic()+1):
            self.assertEqual(a.wait(1),0)
            self.assertEqual(b.wait(1),0)

    def test_primary_failure_reaps_all_actual_children(self):
        def blocked(_):time.sleep(10)
        a=self._child(blocked);b=self._child(blocked)
        with self.assertRaisesRegex(RuntimeError,"PRIMARY"):
            with reap.owned_children({"a":a,"b":b},time.time()+1,time.monotonic()+1):
                raise RuntimeError("PRIMARY")
        self.assertLess(a.status,0);self.assertLess(b.status,0)

    def test_success_cannot_infer_closure_from_return(self):
        a=self._child(lambda _:time.sleep(10))
        with self.assertRaisesRegex(tx.Hold,"ACTOR_CLOSURE"):
            with reap.owned_children({"a":a},time.time()+1,time.monotonic()+1):pass
        self.assertLess(a.status,0)

    def test_duplicate_child_not_signalled(self):
        a=self._child(lambda _:time.sleep(10))
        with self.assertRaisesRegex(tx.Hold,"RECOVERY_SCOPE"):
            reap.recover({"a":a,"b":a},time.time()+1,time.monotonic()+1)
        self.assertIsNone(a.poll())

    def test_nonchild_pid_never_signalled(self):
        a=sql.Child(os.getpid())
        with patch.object(sql.os,"kill") as kill:
            self.assertEqual(reap.recover({"a":a},time.time()+1,time.monotonic()+1),["a"])
            kill.assert_not_called()

    def test_tail_requires_completed_lifecycle_not_attempt(self):
        x=SimpleNamespace(scope=None,used=True,completed=False)
        with self.assertRaisesRegex(tx.Hold,"TAIL_BEFORE_LIFECYCLE"):tail.serve(x,None,None,None)

class ReloadExecution(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.old=tx.Config(b"old hba",b"old tls")
        self.new=tx.Config(b"new hba",b"new tls")
        self.review={"approval":None,"baseline_hba":ops.digest(self.old.hba),
            "baseline_tls":ops.digest(self.old.tls),"candidate_hba":ops.digest(self.new.hba),
            "candidate_tls":ops.digest(self.new.tls),"sql_generation":GEN,"db_cid":PIN}
        self.m=SimpleNamespace(manifest={"run":RUN},review_sha=RUN,review=self.review,root=self.root,
            raw_manifest=b"x",manifest_pin=RUN,namespace_facts=None,independent_sql=True,
            session_unreaped=False,scope_guard=Mock(),require_budget=Mock(return_value=1),
            budget=SimpleNamespace(phase="forward",phase_wall_end=time.time()+10,phase_mono_end=time.monotonic()+10))
        self.client=object.__new__(wire.Client);self.client.run=RUN
        self.client.identity={"review_pin":PIN}
        self.pending={"before":{"epoch":10.,"generation":GEN,"files":PIN},"files":RUN,"directory":[1,2]}
        self.client.publish=Mock(return_value=self.pending)
        self.client.pending=Mock(return_value=self.pending)
        self.client.loaded=Mock(return_value={"epoch":11.,"generation":PIN,"files":RUN})
        self.client.seal=Mock(return_value=GEN)
        from app.md08_f5n_r4g_connect import BoundedMonitorClient
        self.monitor=object.__new__(BoundedMonitorClient);self.monitor.run=RUN
        self.monitor.info=SimpleNamespace(backend_pid=99)
        self.monitor.prove_absent=Mock(return_value=True)
        self.before=(10.,self.review["baseline_hba"],self.review["baseline_tls"],False,True,True)
        self.dirty=(10.,self.review["candidate_hba"],self.review["candidate_tls"],False,True,True)
        self.after=(11.,self.review["candidate_hba"],self.review["candidate_tls"],True,True,True)
        self.admin=Mock();self.write=Mock()
        self.write.execute.return_value.fetchone.return_value=(True,)
        self.seen={"pid":7,"generation":GEN}
        @contextmanager
        def open_write(*args,on_connected,**kwargs):
            on_connected(8)
            yield self.write,{"pid":8,"generation":GEN}
        self.open_write=open_write
        self.enter=patch.object(v,"LAB_EXECUTION_READY",True);self.enter.start();self.addCleanup(self.enter.stop)
        self.adminmock=patch.object(reload.check,"_admin",return_value=7);self.adminmock.start();self.addCleanup(self.adminmock.stop)
        self.engine=reload.ReloadCoordinator(self.m,self.client,self.admin,self.monitor)
        def start(name,target,**kw):
            q=patch.object(target,name,**kw);x=q.start();self.addCleanup(q.stop);return x
        self.scope=start("_write_scope",reload.lab)
        self.physical=start("write_admin",reload.lab,side_effect=self.open_write)
        self.identity=start("identity",reload.lab,return_value=self.seen)
        self.states=start("state",reload,side_effect=[self.before,self.dirty,self.dirty,self.after,self.after,self.after])
        self.metadata=start("loaded_metadata",reload.lab,side_effect=[(GEN,PIN,10.),(PIN,GEN,11.),(PIN,GEN,11.)])
        self.control=start("_control_once",reload)
        self.read=start("_read",v,side_effect=lambda p,cap:p.read_bytes())
        self.mirror=start("_mirror",self.engine,return_value={own.slot("forward","reload","intent"):{"test":1}})

    def apply(self):return self.engine.apply("forward",self.old,self.new)
    def test_success_requires_real_reload_dispatch_and_independent_readback(self):
        value=self.apply()
        self.assertEqual(value,{"generation":PIN,"hba":GEN,"reload":11.,"config_seal":GEN})
        self.write.execute.assert_called_once_with(reload.RELOAD)
        self.monitor.prove_absent.assert_called_once()
        self.assertEqual(self.control.call_count,2)
        self.assertEqual(self.mirror.call_count,2)
        self.assertFalse(self.engine.unresolved)
        with self.assertRaisesRegex(tx.Hold,"RELOAD_PHASE"):self.apply()
        self.write.execute.assert_called_once()
    def test_wrong_target_no_owner_or_reload(self):
        with self.assertRaisesRegex(tx.Hold,"RELOAD_TARGET"):
            self.engine.apply("forward",self.old,tx.Config(b"x",b"y"))
        self.client.publish.assert_not_called();self.physical.assert_not_called()
    def test_epoch_drift_before_mutation(self):
        self.states.side_effect=[(9.,*self.before[1:])]
        with self.assertRaisesRegex(tx.Hold,"RELOAD_BASELINE"):self.apply()
        self.client.publish.assert_not_called()
    def test_owner_unknown_no_reload(self):
        self.client.publish.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):self.apply()
        self.assertTrue(self.engine.unresolved);self.physical.assert_not_called()
        with self.assertRaisesRegex(tx.Hold,"RELOAD_PHASE"):self.apply()
    def test_unexpected_dirty_pair_no_reload(self):
        self.states.side_effect=[self.before,self.before]
        with self.assertRaisesRegex(tx.Hold,"RELOAD_PUBLICATION"):self.apply()
        self.physical.assert_not_called()
    def test_false_reload_response_no_loaded_ack(self):
        self.write.execute.return_value.fetchone.return_value=(False,)
        with self.assertRaisesRegex(tx.Hold,"RELOAD_DISPATCH"):self.apply()
        self.client.loaded.assert_not_called();self.monitor.prove_absent.assert_called_once()
    def test_cleanup_unknown_no_inverse(self):
        self.monitor.prove_absent.side_effect=TimeoutError()
        with self.assertRaisesRegex(tx.Hold,"RELOAD_SESSION_UNRESOLVED"):self.apply()
        self.assertTrue(self.m.session_unreaped)
        self.assertTrue(self.engine.unresolved)
        self.client.loaded.assert_not_called()
    def test_ssl_not_loaded_no_ack(self):
        self.states.side_effect=[self.before,self.dirty,self.dirty,(11.,*self.after[1:3],False,True,True)]
        with self.assertRaisesRegex(tx.Hold,"RELOAD_SSL"):self.apply()
        self.client.loaded.assert_not_called()
    def test_loaded_ack_drift(self):
        self.client.loaded.return_value={"epoch":12.,"generation":PIN,"files":RUN}
        with self.assertRaisesRegex(tx.Hold,"RELOAD_ACK"):self.apply()
        self.assertTrue(self.engine.unresolved)
    def test_hard_gate_preserved(self):
        with patch.object(v,"LAB_EXECUTION_READY",False):
            with self.assertRaisesRegex(tx.Hold,"RELOAD_OFF"):
                reload.ReloadCoordinator(self.m,self.client,self.admin,self.monitor)

    def test_primary_and_cleanup_errors_are_distinct(self):
        self.write.execute.return_value.fetchone.return_value=(False,)
        self.monitor.prove_absent.side_effect=TimeoutError()
        with self.assertRaises(reload.check.CleanupHold) as got:
            self.apply()
        self.assertIn("RELOAD_DISPATCH",got.exception.primary_code)
        self.assertEqual(got.exception.cleanup_codes,("RELOAD_SESSION_UNRESOLVED",))
        self.assertTrue(self.m.session_unreaped)
        self.assertTrue(self.engine.unresolved)


class IndependentCommitOriginal(TestCase):
    def setup_original(self):
        self.manifest={"run":RUN,"cluster":"lab-cluster"}
        self.intent={"xid":"100","review_sha":RUN,"phase":"acl-install","sql_generation":GEN}
        self.reviewed={"backend_pid":99,"observer":{"pid":123}}
        self.observed={"scope":"INDEPENDENT_PG_XACT_STATUS","cluster":"lab-cluster",
                       "generation":GEN,"monitor_pid":99,"xid":"100",
                       "intent_sha":ops.digest(encode(self.intent)),"status":"committed",
                       "wall":time.time()-0.1,"mono":time.monotonic()-0.1,
                       "production_admission":"HOLD"}
        self.absence={"scope":"ISOLATED_R7_MONITOR_SQL_ABSENCE","run":RUN,
                      "phase":"forward","cluster":"lab-cluster","generation":GEN,
                      "monitor_pid":99,"observed":self.observed["wall"]-.1,
                      "observed_mono":self.observed["mono"]-.1,"production_admission":"HOLD"}
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.records={observer.NAME:self.observed,observer.REVIEW_NAME:self.reviewed,
                      "sql-forward.root-absence.json":self.absence}
        for name,val in self.records.items():ops.once(self.root/name,encode(val))
        def record(root,name):return (Path(root,name).read_bytes(),Path(root,name).stat().st_ino)
        def start(target,name,**kwargs):
            p=patch.object(target,name,**kwargs);m=p.start();self.addCleanup(p.stop);return m
        start(v,"_read",side_effect=lambda p,cap:p.read_bytes())
        start(observer,"_scope",return_value=self.root)
        start(observer,"_review",return_value=(self.reviewed,PIN))
        start(observer,"original_intent",return_value=(encode(self.intent),1234))
        start(observer,"process_identity",return_value=self.reviewed["observer"])
        start(own,"read_record",side_effect=record)
        self.capture=observer.CommitObserver(self.manifest)

    def test_same_monitor_original_and_absence_survive_to_final_recheck(self):
        self.setup_original()
        self.assertEqual(self.capture._capture_monitor_original(self.root,self.reviewed,PIN,
                         self.intent,GEN,lambda:1),self.observed)
        self.assertTrue(self.capture.matches(self.observed))
        name="sql-forward.root-absence.json"
        # Same bytes on a new inode are not the original.
        replacement=self.root/"replacement";ops.once(replacement,encode(self.absence))
        os.replace(replacement,self.root/name)
        self.assertFalse(self.capture.matches(self.observed))

    def test_alias_monitor_pid_rejected(self):
        self.setup_original()
        self.observed["monitor_pid"]=100
        (self.root/observer.NAME).write_bytes(encode(self.observed))
        with self.assertRaisesRegex(tx.Hold,"COMMIT_MONITOR_ORIGINAL"):
            self.capture._capture_monitor_original(self.root,self.reviewed,PIN,self.intent,GEN,lambda:1)

    def test_earlier_than_absence_rejected(self):
        self.setup_original()
        self.observed["wall"]=self.absence["observed"]-.01
        (self.root/observer.NAME).write_bytes(encode(self.observed))
        with self.assertRaisesRegex(tx.Hold,"COMMIT_MONITOR_ORIGINAL"):
            self.capture._capture_monitor_original(self.root,self.reviewed,PIN,self.intent,GEN,lambda:1)


class RuntimeRootACL(TestCase):
    def check_acl(self,*,bad=False,default=False,unsafe_parent=False):
        import errno
        import stat
        import struct
        path=owner.ROOT
        root=SimpleNamespace(st_mode=stat.S_IFDIR|0o710,st_uid=0,st_gid=0,st_ino=100,
            st_dev=1,st_nlink=2,st_size=1,st_mtime_ns=1,st_ctime_ns=2)
        parent=SimpleNamespace(**vars(root));parent.st_mode=stat.S_IFDIR|(0o777 if unsafe_parent else 0o755)
        entries=((1,7,0xffffffff),(2,1,70),(2,7 if bad else 1,1000),
                 (4,0,0xffffffff),(16,1,0xffffffff),(32,0,0xffffffff))
        acl=struct.pack("<I",2)+b"".join(struct.pack("<HHI",*e) for e in entries)
        def xattr(p,name):
            self.assertEqual(p,path)
            if name.endswith("_default"):
                if default:return acl
                raise OSError(errno.ENODATA,"not set")
            return acl
        with patch.object(Path,"lstat",lambda p:root if p==path else parent), \
             patch.object(Path,"resolve",lambda p,strict=False:p), \
             patch.object(os,"getxattr",side_effect=xattr):
            return owner.runtime_root()
    def test_exact_split_uid_traverse_only_metadata(self):
        self.assertEqual(self.check_acl()[:2],(1,100))
    def test_owner_write_or_default_acl_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"ROOT_ACL"):self.check_acl(bad=True)
        with self.assertRaisesRegex(tx.Hold,"ROOT_DEFAULT"):self.check_acl(default=True)
    def test_unsafe_ancestor_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"RUNTIME_PARENT"):self.check_acl(unsafe_parent=True)
