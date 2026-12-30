"""Offline ownership/IPC/independent-original fault injection; no DB, Docker,
real approval, operating service, or isolated PostgreSQL execution."""
import os
import socket
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5d_transition as tx, md08_f5d_ops as ops
from app import md08_f5n_fence as fence, md08_f5n_r4g_lifetime as life
from app import md08_f5n_r4g_fault as fault, md08_f5n_r4g_validation as v
from app import md08_f5n_r4g_handoff as handoff, md08_f5n_r4g_supervisor as sup
from app import md08_f5n_r4g_owner_wire as wire, md08_f5n_r4g_tail as tail
from app import md08_f5n_r4g_sql as sql, md08_f5n_transition as n
from app.md08_f5d_evidence import encode
from app.md08_f5n_authority import process_identity

RUN='a'*64
BOOT='01234567-89ab-cdef-0123-456789abcdef'
def proc(pid):
    return {"pid":pid,"start":str(pid),"boot":BOOT}

class Ownership(TestCase):
    def test_partial_acquire_still_closes(self):
        events=[]
        @contextmanager
        def resource():
            events.append("acquired")
            try:yield None
            finally:events.append("closed")
        with self.assertRaisesRegex(RuntimeError,"build"):
            with life.owned() as scope:
                scope.resource(resource())
                raise RuntimeError("build")
        self.assertEqual(events,["acquired","closed"])
        with self.assertRaises(tx.Hold):life.current()

    def test_fence_outlives_actor(self):
        events=[]
        @contextmanager
        def actor():
            try:yield None
            finally:events.append("actor")
        @contextmanager
        def source():
            try:yield {"verify":lambda:events.append("verify")}
            finally:events.append("source")
        with life.owned() as scope:
            scope.resource(actor());scope.fence(source())
            scope.close_actors();scope.verify()
        self.assertEqual(events,["actor","verify","verify","source"])

    def test_primary_and_cleanup_not_promoted(self):
        @contextmanager
        def broken():
            yield
            raise OSError("cleanup")
        with self.assertRaisesRegex(tx.Hold,"PRIMARY_AND_OWNERSHIP_CLEANUP") as caught:
            with life.owned() as scope:
                scope.resource(broken())
                raise ValueError("original")
        self.assertIsInstance(caught.exception.__cause__,ValueError)

    def test_nested_lifetime_refused(self):
        with life.owned():
            with self.assertRaises(tx.Hold):
                with life.owned():pass

    def test_actual_worker_build_failure(self):
        events=[]
        @contextmanager
        def acquired():
            try:yield None
            finally:events.append("closed")
        def build(*args):
            life.current().resource(acquired())
            raise tx.Hold("TEST_BUILD_FAILED")
        with patch.object(v,"_guard_manifest"),patch.object(v,"_load_provider",return_value=Mock(build=build)):
            with self.assertRaisesRegex(tx.Hold,"TEST_BUILD_FAILED"):
                v._worker({},b"",RUN,None,Path("/unused"))
        self.assertEqual(events,["closed"])

    def test_complete_looking_provider_without_fence_never_executes(self):
        lab=Mock();machine=lab.machine;lab.boundary.machine=machine
        machine.root=Path("/unused");machine.review_sha=RUN
        machine.review={"approval":None};machine.independent_sql=True
        machine.manifest={"run":RUN};lab.residual_sessions_absent.return_value=True
        provider=Mock(build=Mock(return_value=lab))
        with patch.object(v,"_guard_manifest"),patch.object(v,"_load_provider",return_value=provider), \
             patch.object(n,"_execute_once") as execute:
            with self.assertRaisesRegex(tx.Hold,"PROVIDER_HANDOFF_REQUIRED"):
                v._worker(machine.manifest,b"",RUN,None,machine.root)
            execute.assert_not_called()
        lab.close.assert_called_once()

class Fences(TestCase):
    def test_continuous_same_byte_rename_sticky(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"current";path.write_bytes(b"x")
            with fence.watch_continuous([path]) as check:
                self.assertTrue(check());self.assertTrue(check())
                p=path.with_name("next");p.write_bytes(b"x");os.replace(p,path)
                with self.assertRaises(tx.Hold):check()
                with self.assertRaisesRegex(tx.Hold,"FENCE_REUSE"):check()

    def test_existing_fence_one_shot_unchanged(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"current";path.write_bytes(b"x")
            with fence.watch([path]) as check:
                self.assertTrue(check())
                with self.assertRaisesRegex(tx.Hold,"FENCE_REUSE"):check()

    def test_guard_error_sticky(self):
        guard=Mock()
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"current";path.write_bytes(b"x")
            with fence.watch_continuous([path],guard=guard) as check:
                self.assertTrue(check())
                guard.side_effect=RuntimeError()
                with self.assertRaises(RuntimeError):check()
                guard.side_effect=None
                with self.assertRaises(tx.Hold):check()

class Roles(TestCase):
    def test_same_byte_control_inode_change(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"role.json";path.write_bytes(b"{}")
            pin=path.with_suffix(".sha256");pin.write_text(RUN)
            with patch("app.md08_f5d_site._root_pin",return_value=RUN),patch.object(v,"_read",side_effect=lambda p,c:p.read_bytes()):
                before=sup.control_snapshot(path,v)
                new=path.with_name("new");new.write_bytes(b"{}");os.replace(new,path)
                after=sup.control_snapshot(path,v)
                self.assertEqual(before[:2],after[:2])
                self.assertNotEqual(before,after)

    def test_actual_child_parent_and_exit(self):
        read,write=os.pipe();pid=os.fork()
        if pid==0:
            os.close(write)
            try:os.read(read,1)
            finally:os._exit(0)
        os.close(read);child=sql.Child(pid)
        try:
            parent=process_identity(os.getpid());observed=handoff.exact_child(child,parent)
            self.assertEqual(observed["pid"],pid)
            with self.assertRaises(tx.Hold):handoff.verify_parent(observed,observed)
        finally:
            os.close(write);child.wait(2)
        with self.assertRaises(tx.Hold):handoff.exact_child(child,parent)

    def test_roles_unique(self):
        review={"approval":None,"cluster":"123","sql_generation":"b"*64}
        args=[proc(i) for i in range(10,17)]
        data=handoff.control_values(RUN,RUN,review,*args,time.time()-1)
        self.assertEqual(set(data),set(handoff.NAMES))
        args[-1]=args[0]
        with self.assertRaisesRegex(tx.Hold,"ROLE_ALIAS"):
            handoff.control_values(RUN,RUN,review,*args,time.time()-1)

    def test_handoff_publish_keeps_launch_pin_during_each_control_write(self):
        # Only external SQL/process/MD06 observations are synthetic. Real
        # exclusive files, snapshots, and the publish loop are exercised.
        from contextlib import ExitStack
        from types import SimpleNamespace
        from datetime import datetime, timezone
        from app import md08_f5n_r4g_refresh as refresh
        from app import md08_f5n_ready as ready, md08_f5n_measured as measured
        from app import md08_c4b_oneshot as oneshot
        from app import md08_f5d_site as site
        class FakeConnection:
            autocommit = True
            closed = False
        parent, launcher = proc(os.getpid()), proc(os.getppid())
        children = {name: sql.Child(os.getpid()+101+i)
                    for i, name in enumerate(("runner", "monitor", "witness"))}
        worker, monitor, witness = (proc(os.getpid()+i) for i in (104,105,106))
        now = time.time()
        review = {"approval":None,"cluster":"123","sql_generation":"b"*64}
        proof = {"synthetic":True}
        initial = {"initial_sources":{}}
        for scenario in ("forward_verified","forward_timeout_inverse_verified",
                         "commit_uncertain_inverse_verified"):
            for tamper in (False, True):
                with self.subTest(scenario=scenario,tamper=tamper), tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp); manifest={"run":RUN,"cluster":"123","scenario":scenario,
                        "initial_state_sha":"c"*64,"expires":now+300,"timer_due":now+900}
                    raw=encode(manifest); pin=ops.digest(raw)
                    mpath=root/"manifest.json"; anchor=root/"manifest.sha256"
                    ops.once(mpath,raw); ops.once(anchor,(pin+"\n").encode())
                    launch=root/("launch-review-"+RUN+".json")
                    launch_raw=encode({"purpose":handoff.PURPOSE,"run":RUN,
                        "manifest_sha":pin,"parent":launcher,"initial_state_sha":"c"*64,
                        "production_admission":"HOLD"})
                    ops.once(launch,launch_raw)
                    ops.once(launch.with_suffix(".sha256"),(ops.digest(launch_raw)+"\n").encode())
                    clock=datetime.now(timezone.utc)
                    document={"projection":RUN,"md06_observation":clock.isoformat()}
                    def capture(_digests,_clock,guard):
                        guard()
                        return SimpleNamespace(observation_written_at=clock),{},None
                    original_once=ops.once
                    def once(path,data):
                        original_once(path,data)
                        if tamper and path.name.startswith("role-handoff-attempt-"):
                            replacement=root/"launch.next"
                            original_once(replacement,launch_raw)
                            os.replace(replacement,launch)
                    with ExitStack() as stack:
                        def mock(module,name,**kwargs):
                            stack.enter_context(patch.object(module,name,**kwargs))
                        for name,value in (("ROOT",root),("MANIFEST",mpath),("ANCHOR",anchor),
                                           ("LAB_EXECUTION_READY",True)):
                            stack.enter_context(patch.object(v,name,value))
                        mock(v,"_read",side_effect=lambda p,_limit:p.read_bytes())
                        mock(v,"_guard_manifest",return_value=None)
                        mock(site,"_root_pin",side_effect=lambda p:p.read_text().strip())
                        mock(handoff,"process_identity",side_effect=lambda pid:proc(pid))
                        mock(handoff,"process_ppid",return_value=launcher["pid"])
                        mock(handoff,"exact_child",side_effect=lambda c,p:proc(c.pid))
                        mock(handoff,"verify_parent",return_value=None)
                        mock(handoff.lab,"verify_initial_binding",return_value=None)
                        mock(handoff.lab,"identity",return_value={"generation":review["sql_generation"]})
                        mock(ready,"validate_refresh",return_value=proof)
                        mock(measured,"capture_digests",return_value={})
                        mock(measured,"refresh_source_digests",return_value={})
                        mock(refresh,"capture",side_effect=capture)
                        mock(refresh.md06,"verify_identities",side_effect=lambda p,s,f,g:g())
                        mock(oneshot,"snapshot_digest",return_value=RUN)
                        mock(handoff.check,"_admin",return_value=os.getpid()+107)
                        mock(handoff.check,"_query",return_value=(now-1,"folio",None,False))
                        mock(sup,"backend_identity",side_effect=lambda pid,m:proc(pid))
                        mock(ops,"once",side_effect=once)
                        stack.enter_context(patch.dict("sys.modules",{"psycopg":SimpleNamespace(
                            Connection=FakeConnection)}))
                        def publish():
                            return handoff.publish(manifest,review,document,initial,children,worker,
                                monitor["pid"],witness["pid"],FakeConnection(),
                                time.monotonic()+30,time.time()+30,proof,b'{"before":{}}')
                        seal=root/("role-handoff-"+RUN+".json")
                        if tamper:
                            with self.assertRaisesRegex(tx.Hold,"LAUNCH_DRIFT"):
                                publish()
                            self.assertFalse(seal.exists())
                        else:
                            result=publish()
                            expected=set(handoff.NAMES)
                            if scenario.startswith("commit_uncertain"):
                                expected.add("commit-observer-review")
                            self.assertEqual(set(result["controls"]),expected)
                            self.assertEqual(seal.read_bytes(),encode(result))
                            self.assertEqual(launch.read_bytes(),launch_raw)

    def test_handoff_gate_off(self):
        with patch.object(v,"_read") as read:
            with self.assertRaisesRegex(tx.Hold,"HANDOFF_OFF"):
                handoff.publish({},None,None,None,None,None,None,None,None,0,0,None,None)
            read.assert_not_called()

class Originals(TestCase):
    def sample(self,scenario):
        commit=scenario.startswith("commit")
        event={"operation":"commit" if commit else "execute","fully_dispatched_commit":commit,
               "timeout":not commit,"acl_commit":commit,"wall":4.,"mono":5.}
        dispatch={"scope":fault.SCOPE,"run":RUN,"scenario":scenario,"pid":55,"operation":event["operation"],
                  "wall":1.,"mono":2.,"wall_end":3.,"mono_end":4.,"production_admission":"HOLD"}
        return dispatch,event
    def test_timeout_and_commit_distinct(self):
        for case,expected in (("forward_timeout_inverse_verified","aborted"),("commit_uncertain_inverse_verified","committed")):
            dispatch,event=self.sample(case)
            self.assertEqual(fault.verify_event(dispatch,event,case,55),expected)
    def test_early_timeout_rejected(self):
        case="forward_timeout_inverse_verified";dispatch,event=self.sample(case)
        event.update(wall=2.,mono=3.)
        with self.assertRaisesRegex(tx.Hold,"FAULT_TIMEOUT"):fault.verify_event(dispatch,event,case,55)
    def test_wrong_pid_rejected(self):
        case="commit_uncertain_inverse_verified";dispatch,event=self.sample(case)
        with self.assertRaises(tx.Hold):fault.verify_event(dispatch,event,case,56)
    def test_missing_commit_dispatch_rejected(self):
        case="commit_uncertain_inverse_verified";dispatch,event=self.sample(case)
        event["fully_dispatched_commit"]=False
        with self.assertRaisesRegex(tx.Hold,"FAULT_COMMIT"):fault.verify_event(dispatch,event,case,55)
    def test_no_reconstructed_original(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)):
            with self.assertRaises((OSError,tx.Hold)):
                fault.archive_material({"run":RUN},{"scenario":"forward_verified"},{"pid":55})
    def test_archive_commit_receipt_mismatch(self):
        case="commit_uncertain_inverse_verified";dispatch,event=self.sample(case)
        absence={"pid":55,"monitor_pid":56}
        wrapper={"scope":fault.SCOPE,"run":RUN,"event":event,"production_admission":"HOLD"}
        intent=encode({"xid":"42"})
        observation={"scope":fault.SCOPE,"run":RUN,"scenario":case,"event":event,
          "originals":{"dispatch":ops.digest(encode(dispatch)),"event":ops.digest(encode(wrapper)),
                       "intent":ops.digest(intent)},"xid":"42","status":"committed",
          "absence_sha":ops.digest(encode(absence)),"monitor_pid":56,"production_admission":"HOLD"}
        material={"observation":observation,"sources":{"dispatch":dispatch,"event":wrapper},"production_admission":"HOLD"}
        candidate={"run":RUN,"scenario":case,"wall":{"forward_work_end":4.},"mono":{"forward_work_end":5.}}
        records={"fault.json":encode({"event":event}),n.ACL_INTENT:intent,
                 "pg-commit-observation.json":encode({"xid":"42","status":"committed"})}
        self.assertTrue(fault.validate_archived(material,candidate,absence,records))
        records["pg-commit-observation.json"]=encode({"xid":"42","status":"aborted"})
        with self.assertRaisesRegex(tx.Hold,"COMMIT_WITNESS"):fault.validate_archived(material,candidate,absence,records)
    def test_tail_off_before_publication(self):
        with patch.object(ops,"once") as once:
            with self.assertRaisesRegex(tx.Hold,"TAIL_PARENT"):
                tail.publish(None,None,None,None,None,None)
            once.assert_not_called()

class OwnerProtocol(TestCase):
    def test_config_bytes_exact(self):
        value=tx.Config(b"hba\n",b"tls\n")
        self.assertEqual(wire.parse_config(wire.config_wire(value)),value)
    def test_config_extra_field(self):
        with self.assertRaises(tx.Hold):
            wire.parse_config({"hba":"YQ==","tls":"Yg==","path":"/etc/passwd"})
    def test_config_limit(self):
        with self.assertRaises(tx.Hold):wire.config_wire(tx.Config(b"x"*(wire.MAX_CONFIG+1),b""))
    def test_sequence_boolean_refused(self):
        config=Mock(run=RUN)
        with patch.object(wire.d,"_recv",return_value={"run":RUN,"sequence":True,"op":"close"}):
            with self.assertRaisesRegex(tx.Hold,"OWNER_SEQUENCE"):wire.serve_owned(config,None,lambda:1,proc(1))
        config.ownership.verify_snapshot.assert_not_called()
    def test_unknown_operation_no_mutation(self):
        config=Mock(run=RUN)
        with patch.object(wire.d,"_recv",return_value={"run":RUN,"sequence":1,"op":"arbitrary"}),              patch.object(wire,"peer",return_value=1),patch.object(wire,"process_identity",return_value=proc(1)):
            with self.assertRaisesRegex(tx.Hold,"OWNER_OPERATION"):wire.serve_owned(config,None,lambda:1,proc(1))
        config.publish_phase.assert_not_called()
    def test_close_pending_refused(self):
        config=Mock(run=RUN)
        with patch.object(wire.d,"_recv",return_value={"run":RUN,"sequence":1,"op":"close"}),              patch.object(wire,"peer",return_value=1),patch.object(wire,"process_identity",return_value=proc(1)):
            with self.assertRaisesRegex(tx.Hold,"OWNER_CLOSE"):wire.serve_owned(config,None,lambda:1,proc(1))
        config.ownership.verify_snapshot.assert_not_called()
