"""R7 offline boundary faults. Actual local IPC/forks, no PostgreSQL/Docker."""
import json
import os
from pathlib import Path
import tempfile
import time
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_deadline as d, md08_f5d_ops as ops
from app import md08_f5d_transition as tx, md08_f5n_transition as n
from app import md08_f5n_r4g_completion as c, md08_f5n_r4g_archive as archive
from app import md08_f5n_r4g_validation as v, md08_f5n_r4g_trace as trace
from app import md08_f5n_r4g_sql as sql
from app.md08_f5d_evidence import encode
from app.md08_f5n_authority import process_identity

RUN = "a"*64
REVIEW = {"approval":None,"cluster":"123","sql_generation":"b"*64}
BOOT = "01234567-89ab-cdef-0123-456789abcdef"

def identity(pid):return {"pid":pid,"start":str(pid),"boot":BOOT}

def candidate(scenario="forward_verified"):
    return {"run":RUN,"scenario":scenario,
            "wall":{"forward_closed":120.,"inverse_closed":140.,"final":145.},
            "mono":{"reserved":1000.,"forward_closed":1020.,"inverse_closed":1040.,"final":1045.}}

def session_records(phase="forward"):
    a,b,t,e=c.sql_names(phase)
    pid,begun,observed,mono=(10,110.,119.,1019.) if phase=="forward" else (11,130.,139.,1039.)
    ar=encode({"run":RUN,"phase":phase,"begun":begun,"production_admission":"HOLD"})
    br=encode({"run":RUN,"phase":phase,"pid":pid,"production_admission":"HOLD"})
    return {a:ar,b:br,t:encode({"run":RUN,"phase":phase,"pid":pid,"pid_record":ops.digest(br),
             "scope":"RUNNER_TRANSCRIPT_NOT_INDEPENDENT_ARCHIVE","production_admission":"HOLD"}),
             e:encode({"scope":c.SQL_SCOPE,"run":RUN,"review_sha":ops.digest(encode(REVIEW)),
               "phase":phase,"cluster":"123","generation":"b"*64,"pid":pid,"monitor_pid":20,
               "monitor_born":100.,"intent_sha":ops.digest(ar),"pid_sha":ops.digest(br),
               "observed":observed,"observed_mono":mono,"production_admission":"HOLD"})}

class CommonDeadline(TestCase):
    def test_unreserved(self):
        with self.assertRaisesRegex(tx.Hold,"COMMON_WINDOW"):c.window()
    def test_reserve_once_under_parent(self):
        w,m=time.time(),time.monotonic()
        with c.common_window(w+59,m+59):
            b=c.reserve(w)
            self.assertLessEqual(b.wall_end,w+59)
            self.assertLessEqual(b.monotonic_end,m+59)
            with self.assertRaisesRegex(tx.Hold,"COMMON_WINDOW"):
                with c.common_window(w+60,m+60):pass
        with self.assertRaises(tx.Hold):c.window()
    def test_short_parent_cannot_reserve_inverse(self):
        w,m=time.time(),time.monotonic()
        with c.common_window(w+54,m+54):
            with self.assertRaisesRegex(tx.Hold,"FINAL_WINDOW"):c.reserve(w)
    def test_extended_cap_rejected(self):
        w,m=time.time(),time.monotonic()
        with self.assertRaisesRegex(tx.Hold,"COMMON_WINDOW"):
            with c.common_window(w+61,m+61):pass
    def test_attempt_cannot_extend_parent(self):
        w,m=time.time(),time.monotonic()
        machine=Mock();machine.budget.wall_end=w+60;machine.budget.monotonic_end=m+60
        with c.common_window(w+59,m+59),patch.object(ops,"once") as write:
            with self.assertRaisesRegex(tx.Hold,"COMMON_WINDOW"):v._attempt(machine,{"run":RUN})
            write.assert_not_called()

class IndependentSQL(TestCase):
    def test_forward_and_inverse(self):
        for scenario,records in (("forward_verified",session_records()),
            ("forward_timeout_inverse_verified",{**session_records(),**session_records("inverse")}),
            ("commit_uncertain_inverse_verified",{**session_records(),**session_records("inverse")})):
            with self.subTest(scenario=scenario):self.assertEqual(c.verify_sql(records,candidate(scenario),REVIEW,20),set(records))
    def test_runner_transcript_only(self):
        records=session_records();del records[c.sql_names("forward")[-1]]
        with self.assertRaisesRegex(tx.Hold,"SQL_SET"):c.verify_sql(records,candidate(),REVIEW,20)
    def test_wrong_generation_run_original_or_late(self):
        name=c.sql_names("forward")[-1]
        for field,value in (("generation","c"*64),("run","d"*64),("pid_sha","e"*64),
            ("review_sha","f"*64),("cluster","999"),("monitor_pid",21),("pid",12),
            ("observed",121.),("observed_mono",1021.),("monitor_born",110.)):
            with self.subTest(field=field):
                records=session_records()
                proof=json.loads(records[name]);proof[field]=value;records[name]=encode(proof)
                with self.assertRaises(tx.Hold):c.verify_sql(records,candidate(),REVIEW,20)
    def test_wrong_runner_absence_digest(self):
        records=session_records();name=c.sql_names("forward")[2]
        row=json.loads(records[name]);row["pid_record"]="f"*64;records[name]=encode(row)
        with self.assertRaisesRegex(tx.Hold,"SQL_TRANSCRIPT"):c.verify_sql(records,candidate(),REVIEW,20)
    def test_unexpected_phase_records(self):
        with self.assertRaisesRegex(tx.Hold,"SQL_SET"):
            c.verify_sql({**session_records(),**session_records("inverse")},candidate(),REVIEW,20)
    def test_not_canonical(self):
        records=session_records();name=c.sql_names("forward")[0];records[name]+=b" "
        with self.assertRaisesRegex(tx.Hold,"CANONICAL"):c.verify_sql(records,candidate(),REVIEW,20)

class Lifecycle(TestCase):
    def material(self):
        terminal={"monitor":{"monitor":identity(20),"closed_backend":21,
                   "witness":{"witness_process":identity(22),"witness_pid":23}},
                  "observed":141.,"observed_mono":1041.}
        receipt={"scope":c.SCOPE,"run":RUN,"review_sha":ops.digest(encode(REVIEW)),
                 "terminal_sha":ops.digest(encode(terminal)),"roles":{
                  "monitor":{"process":identity(20),"backend":identity(21),"exit_code":0,"backend_absent":True},
                  "witness":{"process":identity(22),"backend":identity(23),"exit_code":0,"backend_absent":True}},
                  "observed":142.,"observed_mono":1042.,"production_admission":"HOLD"}
        return terminal,receipt,{"run":RUN,"wall_end":146.,"mono_end":1046.}
    def test_bound_lifecycle(self):
        terminal,receipt,intent=self.material()
        self.assertEqual(c.verify_lifecycle(encode(receipt),terminal,intent,candidate(),REVIEW),receipt)
    def test_wrong_terminal_or_time(self):
        for key,val in (("terminal_sha","f"*64),("observed",140.),("observed_mono",1046.),("run","f"*64)):
            with self.subTest(key=key):
                terminal,receipt,intent=self.material();receipt[key]=val
                with self.assertRaises(tx.Hold):c.verify_lifecycle(encode(receipt),terminal,intent,candidate(),REVIEW)
    def test_each_role_must_exit_and_backend_absent(self):
        for role in ("monitor","witness"):
            for key,val in (("exit_code",1),("backend_absent",False),("process",identity(99)),("backend",identity(98))):
                with self.subTest(role=role,key=key):
                    terminal,receipt,intent=self.material();receipt["roles"][role][key]=val
                    with self.assertRaises(tx.Hold):c.verify_lifecycle(encode(receipt),terminal,intent,candidate(),REVIEW)
    def test_pin_parent_and_original_roles(self):
        _,receipt,_=self.material();manifest={"run":RUN}
        row={"run":RUN,"manifest_sha":ops.digest(encode(manifest)),"review_sha":ops.digest(encode(REVIEW)),
             "parent":identity(24),"roles":{r:{k:x[k] for k in ("process","backend")} for r,x in receipt["roles"].items()},
             "production_admission":"HOLD"}
        self.assertEqual(c.verify_lifecycle_review(encode(row),receipt,manifest,REVIEW),row)
        row["parent"]=identity(20)
        with self.assertRaisesRegex(tx.Hold,"LIFECYCLE_PARENT"):
            c.verify_lifecycle_review(encode(row),receipt,manifest,REVIEW)
    def test_real_owned_reap_no_new_connection(self):
        # Four actual synthetic local processes, NOT database sessions.
        children={};roles={};backends={}
        try:
            for role in ("monitor","witness"):
                chan,child=sql.launch(lambda channel:channel.recv(1))
                self.addCleanup(chan.close)
                children[role]=child;roles[role]=process_identity(child.pid);chan.send(b"x")
                chan2,b=sql.launch(lambda channel:channel.recv(1))
                self.addCleanup(chan2.close);backends[role]=process_identity(b.pid);chan2.send(b"x")
                self.assertEqual(b.wait(1),0)
            end=time.monotonic()+1
            out=c.reap_roles(children,backends,roles,lambda:max(.001,end-time.monotonic()))
            self.assertEqual(set(out),{"monitor","witness"})
            self.assertTrue(all(row["backend_absent"] and row["exit_code"]==0 for row in out.values()))
        finally:
            for child in children.values():child.wait(1)
    def test_reap_nonzero_exit(self):
        kids={};roles={};backs={}
        try:
            for i,role in enumerate(("monitor","witness")):
                def fail(channel):raise RuntimeError("injected")
                chan,ch=sql.launch(fail)
                self.addCleanup(chan.close);kids[role]=ch;roles[role]=process_identity(ch.pid)
                backs[role]={**roles[role],"pid":2000000000+i}
            with self.assertRaisesRegex(tx.Hold,"CHILD_EXIT"):
                c.reap_roles(kids,backs,roles,lambda:1.)
        finally:
            for ch in kids.values():ch.wait(1)

class EntryAndFinalization(TestCase):
    def test_fixed_entry_default_off(self):
        with patch.object(v.os,"geteuid",return_value=0),patch.object(v.site,"_root_pin",return_value=ops.digest(encode({"run":RUN}))), \
             patch.object(v,"_read",return_value=encode({"run":RUN})),patch.object(v,"validate_manifest",return_value={"run":RUN}), \
             patch.object(v,"_guard_manifest",return_value=([],RUN,[1,2,3])),patch.object(v,"_reserved_validation") as reserve:
            with self.assertRaises(Exception):v.run_validation()
            reserve.assert_not_called()
    def test_reservation_hold_without_completion_or_retry(self):
        from app import md08_f5n_independent as independent
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)), \
             patch.object(independent,"root_parents"),patch.object(v,"_verify_provider"),patch.object(v,"_guard_manifest"):
            root=Path(tmp);ops.once(root/"validation.lock",b"locked")
            value={"run":RUN};raw=encode(value);w,m=time.time(),time.monotonic()
            def failed(*args):
                self.assertEqual(c.window(),(w+59,m+59))
                raise tx.Hold("INJECTED_CLOSURE_FAILURE")
            with patch.object(v,"_worker",side_effect=failed) as worker:
                with self.assertRaisesRegex(tx.Hold,"INJECTED_CLOSURE_FAILURE"):
                    v._reserved_validation(value,raw,RUN,None,w+59,m+59)
                worker.assert_called_once()
            run=root/("run-"+RUN)
            self.assertEqual(json.loads((run/"validation-hold.json").read_bytes())["automatic_retry"],False)
            self.assertFalse((run/"validation-complete.json").exists())
            with patch.object(v,"_worker") as worker:
                with self.assertRaises(tx.Hold):v._reserved_validation(value,raw,RUN,None,w+59,m+59)
                worker.assert_not_called()
    def test_worker_requires_independent_mode_and_closes_once(self):
        lab=Mock();m=lab.machine;lab.boundary.machine=m
        m.root=Path("/isolated/run");m.review_sha=RUN;m.review={"approval":None};m.independent_sql=False
        lab.residual_sessions_absent.return_value=True;provider=Mock();provider.build.return_value=lab
        with patch.object(v,"_guard_manifest"),patch.object(v,"_load_provider",return_value=provider):
            with self.assertRaisesRegex(tx.Hold,"VALIDATION_MACHINE"):
                v._worker({"run":RUN},b"",RUN,None,m.root)
        lab.close.assert_called_once();lab.residual_sessions_absent.assert_called_once()
    def test_worker_unknown_close_never_retried(self):
        lab=Mock();lab.close.side_effect=RuntimeError("close unknown")
        provider=Mock();provider.build.return_value=lab
        with patch.object(v,"_guard_manifest"),patch.object(v,"_load_provider",return_value=provider):
            with self.assertRaisesRegex(tx.Hold,"PRIMARY_AND_CLEANUP"):
                v._worker({"run":RUN},b"",RUN,None,Path("/isolated/run"))
        lab.close.assert_called_once();lab.residual_sessions_absent.assert_not_called()
    def engine(self, fault):
        with tempfile.TemporaryDirectory() as tmp:
            m=Mock();m.root=Path(tmp);m.review_sha=RUN;m.locks.return_value=nullcontext()
            m.quiet.return_value=True;m.deadline_ready=None;m.session_unreaped=False
            def arm():
                w,mono=time.time(),time.monotonic();m.budget=d.Deadline.reserve(w+59,mono+59,w-.01)
            m.arm_budget.side_effect=arm
            b=Mock();b.precheck.side_effect=lambda reserve:(reserve(),"plan")[1]
            def attempt(machine):ops.once(machine.root/n.ATTEMPT,encode({"run":RUN}))
            order=[]
            def finish(machine,outcome):
                machine.budget.final_guard();order.append("closure")
                self.assertFalse((m.root/n.RESULT).exists())
                if fault:raise tx.Hold("INDEPENDENT_CLOSURE_MISSING")
            outcome=n._execute_once(m,b,attempt,lambda machine:order.append("history"),validation_finish=finish)
            self.assertEqual(order,["history","closure"])
            self.assertEqual(json.loads((m.root/n.RESULT).read_bytes())["status"],"HOLD")
            self.assertEqual(outcome.status,"HOLD" if fault else "PASS_DB_TRANSITION_ONLY")
            if fault:self.assertEqual(outcome.stage,"FINAL")
            b.inverse.assert_not_called()
    def test_closure_before_provisional_result(self):self.engine(False)
    def test_closure_failure_holds_without_inverse(self):self.engine(True)

class Precompletion(TestCase):
    def test_no_sql_never_audited(self):
        with patch.object(trace,"_read_complete_archive",side_effect=[({"other":b"x"},RUN),({},RUN)]), \
             patch.object(archive,"_combine") as combine:
            with self.assertRaisesRegex(tx.Hold,"PRECOMPLETE_SET"):
                archive.verify_precompletion(RUN,v.ROOT/("run-"+RUN),b"x",REVIEW,{}, {},lambda:None)
            combine.assert_not_called()
    def test_independent_collision_rejected(self):
        raw={"sql-forward.pid.json":b"x"}
        with patch.object(trace,"_read_complete_archive",side_effect=[(raw,RUN),(raw,RUN)]):
            with self.assertRaisesRegex(tx.Hold,"PRECOMPLETE_SET"):
                archive.verify_precompletion(RUN,v.ROOT/("run-"+RUN),b"x",REVIEW,{}, {},lambda:None)
    def test_failed_audit_not_promoted(self):
        raw={"sql-forward.pid.json":b"x"}
        with patch.object(trace,"_read_complete_archive",side_effect=[(raw,RUN),({"proof":b"y"},RUN)]), \
             patch("app.md08_f5n_r4g_machine.require_live_session_originals",return_value={"run":RUN}), \
             patch.object(archive,"_combine",return_value={}),patch.object(trace,"_audit_validation_records",side_effect=tx.Hold("AUDIT_FAULT")):
            with self.assertRaisesRegex(tx.Hold,"AUDIT_FAULT"):
                archive.verify_precompletion(RUN,v.ROOT/("run-"+RUN),b"x",REVIEW,{}, {},lambda:None)
    def test_after_audit_source_drift_holds(self):
        raw={"sql-forward.pid.json":b"x"};obs={"proof":b"y"}
        with patch.object(trace,"_read_complete_archive",side_effect=[(raw,RUN),(obs,RUN),({**raw,"changed":b"z"},RUN)]), \
             patch("app.md08_f5n_r4g_machine.require_live_session_originals",return_value={"run":RUN}), \
             patch.object(archive,"_combine",return_value={}),patch.object(trace,"_audit_validation_records",return_value={"run":RUN}):
            with self.assertRaisesRegex(tx.Hold,"PRECOMPLETE_DRIFT"):
                archive.verify_precompletion(RUN,v.ROOT/("run-"+RUN),b"x",REVIEW,{}, {},lambda:None)
    def test_old_archive_not_new_measurement(self):
        records={"terminal.root-receipt":b"legacy",**session_records()}
        with self.assertRaisesRegex(tx.Hold,"INDEPENDENT_CLOSURE_REQUIRED"):
            archive.require_r7_records(records)
        records.update({c.LIFECYCLE:b"actual receipt", "terminal.lifecycle-review.json":b"actual review"})
        # This only checks required names; the independent audit is mandatory.
        archive.require_r7_records(records)
    def test_publish_no_new_dir_when_lifecycle_missing(self):
        with patch.object(archive.os,"geteuid",return_value=0),patch.object(archive,"_input",return_value=({},RUN)), \
             patch.object(archive,"_sources",return_value=({}, {},RUN)),patch.object(archive,"archive_path") as path:
            with self.assertRaisesRegex(tx.Hold,"INDEPENDENT_CLOSURE_REQUIRED"):archive._publish(RUN,lambda:None)
            path.assert_not_called()

class MonitorWire(TestCase):
    """Real process/socket and immutable original files; local PG queries
    substituted at the driver boundary. No real DB connections."""
    def run_wire(self, *, absent=True, wrong_pin=False, handoff=False):
        from app import md08_f5n_r4g_lab as lab, md08_f5n_r4g_connect as connect
        from app import md08_f5n_r4g_checker as check, md08_f5n_ready as ready
        from app import md08_f5d_site as site
        from types import SimpleNamespace
        import secrets
        from app.md08_f5d_evidence import fingerprint
        generation_row=("123","1700000000.1")
        review={**REVIEW,"sql_generation":fingerprint(generation_row)}
        manifest={"run":RUN,"cluster":"123"}
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)), \
             patch.object(v,"MANIFEST",Path(tmp)/"review.json"),patch.object(v,"LAB_EXECUTION_READY",True), \
             patch.object(v,"_guard_manifest",return_value=None),patch.object(v,"_read",side_effect=lambda path,cap:path.read_bytes()), \
             patch.object(site,"_root_pin",side_effect=lambda path:ops.digest(encode(manifest)) if path==v.ANCHOR
                          else path.read_text().strip()),patch.object(ready,"peer",side_effect=lambda channel,uid:os.getppid()), \
             patch.object(check,"_admin",return_value=4321),patch.object(check,"_driver_pid",return_value=4321), \
             patch.object(lab,"identity",return_value={"generation":review["sql_generation"],"pid":4321}):
            root=v.ROOT/("run-"+RUN);root.mkdir(mode=0o700)
            observer=v.ROOT/("observer-"+RUN);observer.mkdir(mode=0o700)
            ops.once(v.MANIFEST,encode(manifest))
            a,b,_,e=c.sql_names("forward")
            begun=time.time()-.1;born=begun-1
            ops.once(root/a,encode({"run":RUN,"phase":"forward","begun":begun,"production_admission":"HOLD"}))
            ops.once(root/b,encode({"run":RUN,"phase":"forward","pid":1234,"production_admission":"HOLD"}))
            def query(db,statement,guard,args=None):
                guard()
                if statement==connect.GENERATION_SQL:return generation_row
                if statement==check.ADMIN_SQL:return ("123",4321,True,"folio","folio",True,17)
                if statement==check.MONITOR_SQL:return (born,)
                if statement==check.ABSENT_SQL:
                    if args!=(1234,):raise AssertionError("wrong PID")
                    return (absent,)
                raise AssertionError("unexpected SQL")
            w,m=time.time()+3,time.monotonic()+3
            def work(channel):
                if channel.recv(1)!=b"x":raise RuntimeError("start")
                c.serve_lab_monitor(channel,manifest,review,Mock(),m,w,supervisor=None)
            with patch.object(check,"_query",side_effect=query):
                chan,child=sql.launch(work)
            client=connect.BoundedMonitorClient(chan,m,"123");client.run=RUN
            client.generation=review["sql_generation"];client.invalid=False
            client.peer_identity=client.worker_identity=process_identity(child.pid)
            client.info=SimpleNamespace(backend_pid=4321)
            machine=SimpleNamespace(root=root,manifest=manifest,review=review)
            control=v.ROOT/("monitor-review-"+RUN+".json")
            control_bytes=encode({"run":RUN,"manifest_sha":ops.digest(encode(manifest)),
                "review_sha":ops.digest(encode(review)),"monitor":client.peer_identity,"backend_pid":4321,
                "production_admission":"HOLD"})
            ops.once(control,control_bytes);ops.once(control.with_suffix(".sha256"),
                (("f"*64 if wrong_pin else ops.digest(control_bytes))+"\n").encode())
            try:
                chan.send(b"x")
                if handoff:
                    with self.assertRaisesRegex(tx.Hold,"R4G_MONITOR_QUERY"):
                        client.execute("SELECT 1")
                    with self.assertRaisesRegex(tx.Hold,"R4G_MONITOR_ARGS"):
                        client.execute(connect.GENERATION_SQL,(1234,))
                    self.assertTrue(client.prove_absent(1234,begun,w,m))
                if not absent or wrong_pin:
                    with self.assertRaises(Exception):c.prove_owned_absence(client,machine,"forward",w,m)
                    self.assertTrue(client.invalid);self.assertFalse((observer/e).exists())
                    self.assertNotEqual(child.wait(2),0)
                else:
                    self.assertTrue(c.prove_owned_absence(client,machine,"forward",w,m))
                    self.assertEqual(json.loads((observer/e).read_bytes())["pid"],1234)
                    request={"op":"finish","arg":4321,"run":RUN,"cluster":"123",
                        "generation":review["sql_generation"],"nonce":secrets.token_hex(32),
                        "expires":min(w,time.time()+1),"mono_end":min(m,time.monotonic()+1)}
                    d._send(chan,request,lambda:.5)
                    self.assertEqual(child.wait(2),0)
            finally:
                chan.close()
                if child.poll() is None:child.kill();child.wait(2)
    def test_independent_actual_wire_original(self):self.run_wire()
    def test_backend_still_present_blocks_original(self):self.run_wire(absent=False)
    def test_bad_root_pin_blocks_original(self):self.run_wire(wrong_pin=True)
    def test_handoff_generation_fixed_query(self):self.run_wire(handoff=True)

class RealEntrypoint(TestCase):
    def test_actual_supervised_entry_build_failure_preserves_reservation(self):
        """Actual entrypoint, parent/child supervision, existing lock and
        immutable attempt records; only safety preflight and provider are
        substituted in the local non-root synthetic fixture."""
        from app import md08_f5n_independent as independent
        from app import md08_f5n_r4g_owner as owner
        import stat
        uid=os.geteuid()
        def private(info,directory=False):
            tx.require(info.st_uid==uid and
                (info.st_mode==stat.S_IFDIR|0o700 if directory
                 else info.st_mode==stat.S_IFREG|0o600 and info.st_nlink==1),"PRIVATE")
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);value={"run":RUN,"expires":time.time()+60,"timer_due":time.time()+1000}
            raw=encode(value);ops.once(root/"validation.lock",b"sentinel")
            ops.once(root/"review.json",raw)
            provider=Mock();provider.build.side_effect=tx.Hold("R4G_SYNTHETIC_BUILD_FAILURE")
            with patch.object(v,"ROOT",root),patch.object(v,"MANIFEST",root/"review.json"), \
                 patch.object(v.os,"geteuid",return_value=0),patch.object(ops,"private",side_effect=private), \
                 patch.object(v.site,"_root_pin",return_value=ops.digest(raw)), \
                 patch.object(v,"_read",side_effect=lambda path,cap:path.read_bytes()), \
                 patch.object(v,"validate_manifest",return_value=value), \
                 patch.object(v,"_guard_manifest",return_value=({},RUN,(1,2,3))), \
                 patch.object(v,"LAB_EXECUTION_READY",True),patch.object(v,"_verify_provider"), \
                 patch.object(independent,"root_parents"),patch.object(owner,"runtime_root"), \
                 patch.object(v,"_load_provider",return_value=provider):
                with self.assertRaises(Exception):v.run_validation()
                run=root/("run-"+RUN)
                self.assertTrue((run/"validation-reservation.json").exists())
                hold=json.loads((run/"validation-hold.json").read_bytes())
                self.assertEqual(hold["code"],"R4G_SYNTHETIC_BUILD_FAILURE")
                self.assertFalse((run/"validation-complete.json").exists())
                self.assertEqual((root/"validation.lock").read_bytes(),b"sentinel")
