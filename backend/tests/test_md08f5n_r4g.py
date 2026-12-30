"""R4-G offline fixtures: real private files/FDs and mock SQL/clock only."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_r4g_history as h, md08_f5n_r4g_trace as t, md08_f5n_r4g_checker as c
from app import md08_f5n_deadline as d, md08_f5n_transition as n, md08_f5d_transition as tx
from app import md08_f5d_ops as ops, md08_f5n_measured as m
from app.md08_f5d_evidence import encode, fingerprint
import test_md08f5n_r4er3 as prior

HEX = "a"*64
BOUND = dict.fromkeys(t.BINDINGS, HEX)


class History(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)/"run"; self.root.mkdir(mode=0o700)
        prior = {}
        for folder, names in h.ARCHIVES.items():
            p = self.root/folder; p.mkdir(mode=0o700)
            for name in names:
                f = p/name; f.write_bytes(b"old:"+name.encode()); f.chmod(0o600)
                prior[name] = {"identity": list(h.signature(f.lstat())), "sha256": h.sha(f.read_bytes())}
        self.current = {k: h.sha(b"new:"+k.encode()) for k in prior}
        new = {k: {"identity": v["identity"], "sha256": self.current[k]} for k, v in prior.items()}
        self.docs = {
            "run-start.json": dict(purpose="F5N_R4F_R2_MD06_PREPARATION_NOT_DB_APPROVAL",
                                  source_commit=h.SOURCE_COMMIT, refresh_limit=1, automatic_retry=False,
                                  production_admission="HOLD", prior_md06=prior, canonical_source={}),
            "exchange-intent.json": dict(old=prior,new=new,source={},order=list(prior),common_clock="clock",
                                         method="RENAME_EXCHANGE",no_retry=True),
            "verification.json": dict(prior=prior,current=new,canonical_source={},common_clock="clock",
                                      prior_inodes_preserved=True,baseline="PASS",
                                      acceptance="PROVISIONAL_UNTIL_FENCES_AND_RESULT",production_admission="HOLD"),
            "result.json": dict(result="PASS_PREPARATION_WITH_DEFERRED_GATES",code="NONE",refresh_attempts=1,
                                forward_exchange_returns=6,reverse_exchange_returns=0,inverse_status="NOT_NEEDED",
                                accepted=True,post_verified=True,source_verified=True,actual_db_transition_attempts=0,
                                automatic_retry=False,production_admission="HOLD"),
        }
        self.write()
        self.pin = self.digest()

    def write(self):
        for name, value in self.docs.items():
            path=self.root/name;path.write_bytes(h.canonical(value));path.chmod(0o600)

    def digest(self):
        return h._snapshot(self.root,os.geteuid())[0]

    def check(self,pin=None):
        return h._review(self.root,pin or self.pin,self.current,os.geteuid())

    def test_original_history_only(self):
        result=self.check()
        self.assertEqual(result["scope"],"HISTORICAL_PREPARATION_ONLY")
        self.assertFalse(result["timing_evidence"])
        self.assertFalse(result["refresh_evidence"])
        self.assertEqual(self.pin,self.digest())

    def test_changed_bytes_rejected(self):
        self.docs["result.json"]["automatic_retry"]=True;self.write()
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_PIN"):self.check()

    def test_repin_does_not_accept_failed_result(self):
        self.docs["result.json"]["result"]="HOLD";self.write()
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_RESULT"):self.check(self.digest())

    def test_repin_does_not_accept_db_transition(self):
        self.docs["result.json"]["actual_db_transition_attempts"]=1;self.write()
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_RESULT"):self.check(self.digest())

    def test_extra_file(self):
        (self.root/"stray").touch()
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_SET"):self.check()

    def test_missing_record(self):
        (self.root/"verification.json").unlink()
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_SET"):self.check()

    def test_symlink_file(self):
        p=self.root/"result.json";p.unlink();p.symlink_to("run-start.json")
        with self.assertRaises(OSError):self.check()

    def test_hardlink_file(self):
        os.link(self.root/"result.json",self.root.parent/"alias")
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_FILE"):self.check()

    def test_group_read_file(self):
        (self.root/"result.json").chmod(0o640)
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_FILE"):self.check()

    def test_extra_archive(self):
        (self.root/"projection-prior"/"foreign").touch()
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_SET"):self.check()

    def test_wrong_current_pin(self):
        self.current["md06-schedule.json"]="b"*64
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_ORIGINAL"):self.check()

    def test_prior_replaced_even_with_repin(self):
        file=self.root/"projection-prior"/"md06-schedule.json"
        raw=file.read_bytes()
        before=list(h.signature(file.lstat()))
        # Allocate the replacement while the original inode is still linked.
        # Immediate unlink+recreate can reuse the same inode and timestamps,
        # which is not a visible prior replacement for the journal identity check.
        replacement=file.with_name(file.name+".replacement")
        replacement.write_bytes(raw);replacement.chmod(0o600)
        file.unlink()
        os.replace(replacement,file)
        self.assertEqual(file.read_bytes(),raw)
        self.assertNotEqual(list(h.signature(file.lstat())),before)
        with self.assertRaisesRegex(tx.Hold,"JOURNAL_ORIGINAL"):self.check(self.digest())


def candidates():
    summary,source=prior.SourceTests().timing_fixture()
    out=[]
    for i,x in enumerate(source["samples"]):
        out.append(dict(purpose=t.PURPOSE,scope="UNREVIEWED_CAPTURE",production_admission="HOLD",
                        **x,bindings={k:summary[k] for k in t.BINDINGS},refresh_source=h.sha(f"refresh{i}".encode()),
                        final_receipts={k:h.sha(f"{k}{i}".encode()) for k in ("result","observation")},
                        sessions={"forward":2,"inverse":0 if x["scenario"]=="forward_verified" else 1}))
    return out, summary


class Candidates(TestCase):
    def test_three_scenarios_never_publish(self):
        data,doc=candidates()
        result=t.review_candidates(data,doc)
        self.assertEqual(result["scope"],"UNREVIEWED_CAPTURE")
        self.assertEqual(result["independent_provenance"],"REQUIRED")
        self.assertEqual(result["sample_count"],len(data))
        self.assertNotIn("source_receipt",result)

    def mutate(self,f):
        data,doc=candidates();f(data)
        with self.assertRaises(tx.Hold):t.review_candidates(data,doc)

    def test_missing_scenario(self):self.mutate(lambda x:x.pop())
    def test_reused_run(self):self.mutate(lambda x:x[1].update(run=x[0]["run"]))
    def test_bad_binding(self):self.mutate(lambda x:x[1]["bindings"].update(runtime_tree="b"*64))
    def test_reviewed_scope_not_accepted(self):self.mutate(lambda x:x[0].update(scope="REAL_REVIEWED_COMPLETE_PATH"))
    def test_reused_refresh(self):self.mutate(lambda x:x[1].update(refresh_source=x[0]["refresh_source"]))
    def test_reused_final(self):self.mutate(lambda x:x[1].update(final_receipts=x[0]["final_receipts"]))
    def test_no_inverse_sessions(self):self.mutate(lambda x:x[1]["sessions"].update(inverse=0))
    def test_late_final(self):self.mutate(lambda x:x[0]["mono"].update(final=x[0]["mono"]["final"]+6))
    def test_clock_drift(self):self.mutate(lambda x:x[0]["wall"].update(final=x[0]["wall"]["final"]+.1))


class Trace(TestCase):
    def test_inactive_hook_noop(self):
        t.note("anything",None)
        self.assertIsNone(t.ACTIVE.get())

    def test_nested_trace(self):
        with t.collect():
            with self.assertRaisesRegex(tx.Hold,"TRACE_NESTED"):
                with t.collect():pass
        self.assertIsNone(t.ACTIVE.get())

    def test_capture_never_claims_incomplete(self):
        with t.collect() as trace:
            trace.refresh_clock()
            with self.assertRaisesRegex(tx.Hold,"TRACE_INCOMPLETE"):trace.candidate()

    def test_recorder_failure_does_not_interrupt_work(self):
        with t.collect() as trace:
            t.note("forward_end",SimpleNamespace())
            self.assertTrue(trace.invalid)

    def test_pre_reservation_session_is_counted(self):
        with t.collect() as trace:
            with patch.object(t,"pair",return_value=(1000.,50.)):
                clock=trace.refresh_clock()
            trace.published=True
            trace.refresh_binding={k:HEX for k in ("projection","md06_generation","md06_refresh_receipt","md06_previous_projection")}
            trace.refresh_binding["md06_observation"]=clock.isoformat()
            trace.refresh_pin=HEX
            machine=SimpleNamespace(budget=d.Deadline.reserve(1060,110,1000,wall=1004,monotonic=54),
                 prearm_document={**BOUND,**trace.refresh_binding},review_sha=HEX,
                 deadline_ready=SimpleNamespace(bound={"refresh_evidence":HEX}))
            session=object()
            t.note("session_open",session)
            t.note("reserved",machine)
            t.note("session_closed",session)
            self.assertFalse(trace.invalid)
            self.assertEqual(trace.sessions["forward"],1)

    def test_unclosed_session_blocks_forward_capture(self):
        with t.collect() as trace:
            trace.phase="forward";trace.open_sessions.add(1)
            t.note("forward_end",SimpleNamespace())
            self.assertTrue(trace.invalid)

    def test_failure_before_cleanup_timestamp(self):
        with t.collect() as trace:
            trace.phase="forward";session=object();trace.open_sessions.add(id(session))
            trace.wall={"refresh":1000,"reserved":1005};trace.mono={"refresh":50,"reserved":55}
            with patch.object(t,"pair",side_effect=[(1027.8,77.8),(1028.4,78.4)]):
                t.note("session_failure",session,False,True)
                t.note("session_closed",session)
                t.note("forward_end",SimpleNamespace(),"DB_R2_SQL_OUTCOME_UNCERTAIN")
            self.assertEqual(trace.wall["forward_work_end"],1027.8)
            self.assertEqual(trace.wall["forward_closed"],1028.4)

    def test_commit_dispatched_separate(self):
        with t.collect() as trace:
            trace.phase="forward";s=object();trace.open_sessions.add(id(s))
            t.note("session_failure",s,True,True)
            self.assertEqual(trace.failure[1],"COMMIT_UNCERTAIN")

    def test_unknown_failure_not_timeout(self):
        with t.collect() as trace:
            trace.phase="forward";s=object();trace.open_sessions.add(id(s))
            t.note("session_failure",s,False,False)
            self.assertEqual(trace.failure[1],"OTHER")

    def test_clock_pair_skew(self):
        with patch.object(t.time,"monotonic",side_effect=[1.,1.1]):
            with self.assertRaisesRegex(tx.Hold,"CLOCK_PAIR"):t.pair()

    def test_live_flag_off(self):
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(ops.ENABLED)
        self.assertFalse(tx.TRANSITION_ENABLED)


class Query:
    def __init__(self,row):self.row=row
    def fetchone(self):return self.row


class Checker(TestCase):
    def setUp(self):
        self.now=time.time()
        self.end=time.monotonic()+10
        self.review={"cluster":"123","source":"10.0.0.2","db_ip":"10.0.0.3",
                     "clients":{k:{"user":"folio","address":"10.0.0."+str(i+5),"ssl":False}
                                for i,k in enumerate(c.ROLES)}}
        self.rows={};self.closed=[]
        self.admin=Mock();self.admin.autocommit=True;self.admin.info.backend_pid=1
        def execute(sql,args=None):
            if sql==c.ADMIN_SQL:return Query(("123",1,True,"folio","folio",True,17))
            if sql==c.PEER_SQL:return Query(self.rows[args[0]])
            if sql==c.ABSENT_SQL:return Query((args[0] in self.closed,))
            raise AssertionError(sql)
        self.admin.execute.side_effect=execute

    @contextmanager
    def admin_open(self,end):
        self.assertEqual(end,self.end)
        try:yield self.admin
        finally:self.closed.append(1)

    def admin_observer(self,end):
        self.assertEqual(end,self.end)
        monitor=Mock();monitor.autocommit=True;monitor.info.backend_pid=10
        def execute(sql,args=None):
            if sql==c.ADMIN_SQL:return Query(("123",10,True,"folio","folio",True,17))
            if sql==c.MONITOR_SQL:return Query((self.now-1.,))
            if sql==c.ABSENT_SQL:return Query((args[0] in self.closed,))
            raise AssertionError(sql)
        monitor.execute.side_effect=execute
        return monitor

    @contextmanager
    def service(self,role,end):
        self.assertEqual(end,self.end)
        pid=c.ROLES.index(role)+2;born=time.time()
        addr=self.review["clients"][role]["address"]
        self.rows[pid]=(born,"folio",addr,False)
        client=Mock();client.info.backend_pid=pid;client.execute.return_value=Query((pid,born,"folio","folio",addr,False,True,"123"))
        try:yield client
        finally:self.closed.append(pid)

    def test_open_close_and_verify_all(self):
        with c._sessions(self.review,self.end,self.admin_open,self.service,self.admin_observer) as (admin,clients):
            self.assertEqual(set(clients),set(c.ROLES))
            self.assertEqual(self.closed,[])
        self.assertEqual(set(self.closed),{1,2,3,4})

    def test_live_gate_blocks_open(self):
        with self.assertRaisesRegex(tx.Hold,"CHECKER_OFF"):
            c.reviewed_connections(self.review,self.end,self.admin_open,self.service,self.admin_observer)

    def test_admin_autocommit_required(self):
        self.admin.autocommit=False
        with self.assertRaisesRegex(tx.Hold,"AUTOCOMMIT"):
            with c._sessions(self.review,self.end,self.admin_open,self.service,self.admin_observer):pass

    def test_residual_session_hold(self):
        orig=self.service
        @contextmanager
        def residue(role,end):
            try:
                with orig(role,end) as client:yield client
            finally:self.closed.clear()
        with self.assertRaisesRegex(tx.Hold,"CHECKER_CLEANUP_HOLD"):
            with c._sessions(self.review,self.end,self.admin_open,residue,self.admin_observer):pass

    def test_primary_not_promoted_on_cleanup_failure(self):
        orig=self.service
        @contextmanager
        def residue(role,end):
            try:
                with orig(role,end) as client:yield client
            finally:self.closed.clear()
        with self.assertRaisesRegex(tx.Hold,"PRIMARY_AND_CLEANUP"):
            with c._sessions(self.review,self.end,self.admin_open,residue,self.admin_observer):raise ValueError("redacted")

    def test_late_deadline(self):
        with self.assertRaises(tx.Hold):
            with c._sessions(self.review,time.monotonic()-1,self.admin_open,self.service,self.admin_observer):pass

    def test_wrong_peer_address(self):
        original=self.admin.execute.side_effect
        self.admin.execute.side_effect=lambda sql,args=None:Query((time.time(),"folio","10.0.0.99",False)) if sql==c.PEER_SQL else original(sql,args)
        with self.assertRaisesRegex(tx.Hold,"CHECKER_CLUSTER"):
            with c._sessions(self.review,self.end,self.admin_open,self.service,self.admin_observer):pass
        self.assertEqual(self.closed,[2,1])

    def test_catalog_actual_rows_not_prediction(self):
        rows=[("role",str(i),"metadata") for i in range(189)]
        original=self.admin.execute.side_effect
        self.admin.execute.side_effect=lambda sql,args=None:SimpleNamespace(fetchall=lambda:rows) if sql==c.site.CATALOG_SQL else original(sql,args)
        self.review["baseline_catalog"]=fingerprint(rows)
        with patch.object(c.site,"loaded_metadata",return_value=(HEX,HEX,123.)):
            observed=c.catalog_observation(self.admin,self.review,"baseline",lambda:None)
        self.assertEqual(observed["scope"],"OBSERVATION_NOT_INDEPENDENT_PIN")
        self.assertEqual(observed["rows"],189)

    def test_equal_peer_denied_before_queries(self):
        with self.assertRaisesRegex(tx.Hold,"PEER_DISTINCT"):
            c.peer_observation(self.admin,Mock(),Mock(),self.review,comparison_address=self.review["source"],
                               begun=self.now,guard=lambda:None)


class ArchivedRun(TestCase):
    def setUp(self):
        from app import md08_f5n_prearm as p, md08_f5n_ready as ready
        import test_md08f5n_transition as old
        self.p=p;self.review=old.review()
        self.doc={**BOUND,"projection":HEX,"md06_generation":"gen","md06_observation":
                  datetime.fromtimestamp(1000,timezone.utc).isoformat(),"md06_refresh_receipt":HEX}
        run=ops.digest(encode(self.review))
        self.bound=ready.binding(run,ops.digest(encode(self.doc)),self.doc,"b"*64,"c"*64)
        wall={"refresh":1000.,"reserved":1004.,"forward_work_end":1015.,
              "forward_closed":1016.,"final":1018.}
        mono={k:v-950 for k,v in wall.items()}
        self.candidate=dict(purpose=t.PURPOSE,scope="UNREVIEWED_CAPTURE",production_admission="HOLD",
                run=run,scenario="forward_verified",wall=wall,mono=mono,bindings=BOUND)
        common=dict(purpose=p.PURPOSE,review_sha=run,prearm_sha=self.bound["prearm"],
                    wall_end=1059.,monotonic_end=109.,inverse_reserve=p.safety.INVERSE_RESERVE_SECONDS)
        result=dict(status="HOLD",candidate_status="PASS_DB_TRANSITION_ONLY",candidate_code="NONE",
                    code="DB_R2_FINAL_CONFIRMATION_PENDING",purpose=n.PURPOSE,review_sha=run,
                    production_admission="HOLD",stage="POSTCHECK",inverse="NOT_REQUIRED")
        final=dict(result_sha=ops.digest(encode(result)),review_sha=run,wall_end=1059.,monotonic_end=109.,
                   final_wall_end=1021.,final_monotonic_end=71.,observed_wall=1017.,observed_monotonic=67.,
                   candidate_status="PASS_DB_TRANSITION_ONLY",production_admission="HOLD")
        phase=dict(phase="forward",binding=self.bound,checker_pid=9,wall_end=1059.,mono_end=109.,
                   phase_wall_end=1027.,phase_mono_end=77.)
        req=dict(purpose=p.PURPOSE,review_sha=run,phase="forward",challenge=self.review["forward_challenge"],
                 generation=HEX,hba=HEX,reload=1006.,phase_started=1005.,requested=1007.,expires=1012.,
                 wall_end=1059.,monotonic_end=109.,phase_monotonic_end=62.)
        proof=dict(purpose=n.PURPOSE,review_sha=run,phase="forward",challenge=req["challenge"],
                   generation=HEX,hba=HEX,reload=1006.,started=1008.,observed=1009.,tls=True,
                   cluster=self.review["cluster"],db_cid=self.review["db_cid"],
                   checks=dict.fromkeys(c.ROLES,True),request_sha=ops.digest(encode(req)))
        witness=dict(purpose="F5N_R3_ROOT_PHASE_WITNESS",binding=self.bound,phase="forward",
                     production_admission="HOLD",checker_pid=9,checker={"pid":9},parent={"pid":8},
                     locks=[[1,2,3],[4,5,6],[7,8,9]],common_sha=ops.digest(encode(common)),
                     phase_sha=ops.digest(encode(phase)))
        self.values={n.ATTEMPT:dict(purpose=n.PURPOSE,review_sha=run,approval=self.review["approval"],
                                    production_admission="HOLD"),n.FORWARD:dict(review_sha=run,phase="forward"),
                     n.RESULT:result,d.FINAL_RECORD:final,p.BUDGET_RECORD:common,
                     d.PHASE_RECORDS["forward"]:phase,p.REQUEST_NAMES["forward"]:req,
                     "forward.root-proof":proof,"forward.root-witness":witness}
        self.candidate["final_receipts"]={"result":ops.digest(encode(result)),"observation":ops.digest(encode(final))}
        self.pin=self.pin_for(self.records())

    def records(self):return {k:encode(v) for k,v in self.values.items()}

    def pin_for(self,records):return ops.digest(encode({k:ops.digest(v) for k,v in records.items()}))

    def check(self,pin=None):
        records=self.records()
        return t._audit_phase_records(self.candidate,records,expected_pin=pin or self.pin,review=self.review,
                               document=self.doc,bound=self.bound)

    def test_independent_archive_consistency_only(self):
        self.assertEqual(self.check()["scope"],"INDEPENDENT_RECORD_CONSISTENCY_NOT_AUTHORIZATION")

    def test_modified_receipt_rejected(self):
        self.values["forward.root-proof"]["observed"]+=.1
        with self.assertRaisesRegex(tx.Hold,"RECORD_PIN"):self.check()

    def test_repin_bad_witness_still_holds(self):
        self.values["forward.root-witness"]["phase_sha"]="d"*64
        with self.assertRaisesRegex(tx.Hold,"RECORD_WITNESS"):self.check(self.pin_for(self.records()))

    def test_missing_phase_receipt(self):
        del self.values["forward.root-proof"]
        with self.assertRaisesRegex(tx.Hold,"RECORD_SET"):self.check(self.pin_for(self.records()))

    def test_final_after_recorded_deadline(self):
        self.candidate["wall"]["final"]=1022.
        with self.assertRaisesRegex(tx.Hold,"RECORD_FINAL_TIME"):self.check()

    def test_borrowed_reserve(self):
        self.candidate["wall"]["reserved"]=1003.
        with self.assertRaisesRegex(tx.Hold,"RECORD_COMMON"):self.check()

    def test_wrong_root_review(self):
        self.bound={**self.bound,"prearm":"e"*64}
        with self.assertRaisesRegex(tx.Hold,"RECORD_BINDING"):self.check()

    def test_missing_root_witness(self):
        del self.values["forward.root-witness"]
        with self.assertRaisesRegex(tx.Hold,"RECORD_SET"):self.check(self.pin_for(self.records()))


class SessionHooks(TestCase):
    def test_commit_send_complete_missing_response(self):
        session=d.Session(Mock(),Mock(),lambda:5.)
        with t.collect() as trace:
            trace.phase="forward";trace.open_sessions.add(id(session))
            with patch.object(d,"_send"),patch.object(d,"_recv",side_effect=TimeoutError):
                with self.assertRaisesRegex(tx.Hold,"SQL_OUTCOME_UNCERTAIN"):
                    session.call({"op":"commit"})
            self.assertEqual(trace.failure[1],"COMMIT_UNCERTAIN")

    def test_commit_send_partial_not_timeout_sample(self):
        session=d.Session(Mock(),Mock(),lambda:5.)
        with t.collect() as trace:
            trace.phase="forward";trace.open_sessions.add(id(session))
            with patch.object(d,"_send",side_effect=TimeoutError):
                with self.assertRaisesRegex(tx.Hold,"SQL_OUTCOME_UNCERTAIN"):
                    session.call({"op":"commit"})
            self.assertEqual(trace.failure[1],"OTHER")

    def test_noncommit_actual_timeout(self):
        session=d.Session(Mock(),Mock(),lambda:5.)
        with t.collect() as trace:
            trace.phase="forward";trace.open_sessions.add(id(session))
            with patch.object(d,"_send"),patch.object(d,"_recv",side_effect=TimeoutError):
                with self.assertRaisesRegex(tx.Hold,"SQL_OUTCOME_UNCERTAIN"):
                    session.call({"op":"execute","sql":"SELECT 1"})
            self.assertEqual(trace.failure[1],"TIMEOUT")

    def test_failed_trace_does_not_change_sql_result(self):
        session=d.Session(Mock(),Mock(),lambda:5.)
        with t.collect() as trace:
            trace.invalid=True
            with patch.object(d,"_send"),patch.object(d,"_recv",return_value={"rows":[[1]]}):
                result=session.call({"op":"execute","sql":"SELECT 1"})
            self.assertEqual(result.fetchone(),(1,))

    def test_final_readback_late_invalidates(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/d.LATE_RECORD).touch()
            with t.collect() as trace:
                trace.run=HEX
                timing_machine=SimpleNamespace(root=root,review_sha=HEX)
                t.note("complete",timing_machine,Mock())
                self.assertTrue(trace.invalid)


class Package(TestCase):
    def test_public_review_reads_fixed_original(self):
        with patch.object(h,"review_r2",side_effect=FileNotFoundError) as check:
            with self.assertRaises(FileNotFoundError):t.review_package([])
        check.assert_called_once_with()

    def test_historical_console_receipt_not_sufficient(self):
        with self.assertRaisesRegex(tx.Hold,"HISTORY_BINDING"):t._review_package([],{"journal_sha256":h.PIN})

    def test_history_cannot_be_promoted(self):
        hist={"journal_sha256":h.PIN,"source_commit":h.SOURCE_COMMIT,
              "current_sha256":h.CURRENT,"production_admission":"HOLD",
              "scope":"HISTORICAL_PREPARATION_ONLY","timing_evidence":True,"refresh_evidence":False}
        with self.assertRaisesRegex(tx.Hold,"HISTORY_BINDING"):t._review_package([],hist)
