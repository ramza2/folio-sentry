"""R4-G-R1 fault injection; no Docker/PG/production/approval access."""
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_r4g_trace as t, md08_f5n_r4g_checker as c
from app import md08_f5n_r4g_validation as v, md08_f5n_deadline as d
from app import md08_f5n_transition as n, md08_f5n_ownership as own
from app import md08_f5n_ready as ready, md08_f5n_prearm as p
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app.md08_f5d_evidence import encode,fingerprint
import test_md08f5n_r4g as old

HEX="a"*64
BOOT="65c56076-3e42-4a04-b819-05ba3b1bcb63"
PEER={"scope":"AUTHENTICATED_EXISTING_SERVICE_PEER_ONLY","distinct_pg_seen":True,
      "writer_authentication":"NOT_TESTED","wrong_source_denial":"NOT_TESTED","production_admission":"HOLD"}


class SessionFaults(TestCase):
    def setUp(self):
        self.x=old.Checker()
        self.x.setUp()

    def test_wrong_peer_pid_still_checked(self):
        x=self.x
        orig=x.admin.execute.side_effect
        absent=[]
        def query(sql,args=None):
            if sql==c.ABSENT_SQL:absent.append(args[0])
            return orig(sql,args)
        x.admin.execute.side_effect=query
        @contextmanager
        def leak(role,end):
            pid=2;born=time.time();addr="10.0.0.99"
            client=Mock();client.info.backend_pid=pid
            client.execute.return_value=old.Query((pid,born,"folio","folio",addr,False,True,"123"))
            yield client
        with self.assertRaises(c.CleanupHold) as info:
            with c._sessions(x.review,x.end,x.admin_open,leak,x.admin_observer):pass
        self.assertEqual(info.exception.primary_code,"R4G_CHECKER_CLIENT")
        self.assertIn("SESSION_REMAINS_OR_UNKNOWN",info.exception.cleanup_codes)
        self.assertEqual(absent,[2])

    def test_open_failure_unknown_not_clean(self):
        x=self.x
        @contextmanager
        def fail(role,end):
            raise OSError("redacted")
            yield
        with self.assertRaises(c.CleanupHold) as info:
            with c._sessions(x.review,x.end,x.admin_open,fail,x.admin_observer):pass
        self.assertIn("OPEN_OUTCOME_UNKNOWN",info.exception.cleanup_codes)

    def test_driver_pid_unknown_not_clean(self):
        x=self.x
        @contextmanager
        def missing(role,end):
            yield Mock()
        with self.assertRaises(c.CleanupHold) as info:
            with c._sessions(x.review,x.end,x.admin_open,missing,x.admin_observer):pass
        self.assertIn("PID_UNKNOWN",info.exception.cleanup_codes)

    def test_admin_residual_detected_after_close(self):
        x=self.x
        @contextmanager
        def admin(end):yield x.admin
        with self.assertRaises(c.CleanupHold) as info:
            with c._sessions(x.review,x.end,admin,x.service,x.admin_observer):pass
        self.assertIn("ADMIN_REMAINS_OR_UNKNOWN",info.exception.cleanup_codes)

    def test_boolean_observer_not_evidence(self):
        x=self.x
        with self.assertRaises(c.CleanupHold):
            with c._sessions(x.review,x.end,x.admin_open,x.service,lambda end:True):pass

    def test_new_monitor_not_allowed(self):
        x=self.x
        def new(end):
            ob=x.admin_observer(end);orig=ob.execute.side_effect
            ob.execute.side_effect=lambda sql,args=None: old.Query((time.time(),)) if sql==c.MONITOR_SQL else orig(sql,args)
            return ob
        with self.assertRaises(c.CleanupHold):
            with c._sessions(x.review,x.end,x.admin_open,x.service,new):pass

    def test_exit_failure_preserves_primary_and_other_closures(self):
        x=self.x
        @contextmanager
        def error_exit(role,end):
            with x.service(role,end) as db:
                yield db
            # a normal exit can also fail; original failure must not be hidden
            raise OSError("redacted")
        # Force __exit__ to fail independently of a thrown body error.
        class CM:
            def __init__(self,cm):self.cm=cm
            def __enter__(self):return self.cm.__enter__()
            def __exit__(self,*args):
                self.cm.__exit__(*args);raise OSError("redacted")
        with self.assertRaises(c.CleanupHold) as info:
            with c._sessions(x.review,x.end,x.admin_open,lambda r,e:CM(x.service(r,e)),x.admin_observer):
                raise tx.Hold("PRIMARY_TEST_FAILURE")
        self.assertEqual(info.exception.primary_code,"PRIMARY_TEST_FAILURE")
        self.assertIn("CONTEXT_EXIT_FAILED",info.exception.cleanup_codes)
        self.assertEqual(set(x.closed),{1,2,3,4})

    def test_catalog_only_opens_no_new_tcp_clients(self):
        x=self.x
        with c._sessions(x.review,x.end,x.admin_open,Mock(side_effect=AssertionError("unexpected TCP")),
                         x.admin_observer,catalog_only=True) as (admin,clients):
            self.assertEqual(clients,{})
        self.assertEqual(x.closed,[1])

    def test_comparison_must_be_distinct(self):
        x=self.x
        for spec in x.review["clients"].values():spec["address"]=x.review["source"]
        with self.assertRaisesRegex(tx.Hold,"COMPARISON_SOURCE"):c._comparison(x.review)


class DispatchFaults(TestCase):
    def test_full_commit_bytes_before_expiration_is_uncertain(self):
        sock=Mock();sock.send.side_effect=lambda data:len(data)
        calls=iter((1.,0.))
        def remaining():
            value=next(calls)
            if not value:raise TimeoutError()
            return value
        marker=Mock()
        with self.assertRaises(TimeoutError):d._send(sock,{"op":"commit"},remaining,on_dispatched=marker)
        marker.assert_called_once()

    def test_partial_commit_never_marked_dispatched(self):
        sock=Mock();sock.send.side_effect=[1,TimeoutError()]
        marker=Mock()
        with self.assertRaises(TimeoutError):d._send(sock,{"op":"commit"},lambda:1.,on_dispatched=marker)
        marker.assert_not_called()

    def test_commit_ack_clears_acl_identity(self):
        session=d.Session(Mock(),Mock(),lambda:5.)
        with t.collect() as cap:
            cap.phase="forward";cap.open_sessions.add(id(session))
            t.note("acl_commit_expected",session)
            with patch.object(d,"_send"),patch.object(d,"_recv",return_value={"rows":[]}):
                session.call({"op":"commit"})
            self.assertIsNone(cap.acl_commit_session)

    def test_non_acl_commit_not_acl_fault(self):
        session=d.Session(Mock(),Mock(),lambda:5.)
        with t.collect() as cap:
            cap.phase="forward";cap.open_sessions.add(id(session))
            with patch.object(d,"_send"),patch.object(d,"_recv",side_effect=TimeoutError):
                with self.assertRaises(tx.Hold):session.call({"op":"commit"})
            self.assertFalse(cap.fault["acl_commit"])


class Catalog(TestCase):
    def setUp(self):
        x=old.ArchivedRun();x.setUp()
        self.review=x.review;self.run=x.candidate["run"];self.proof=x.values["forward.root-proof"]
        self.phase=x.values[d.PHASE_RECORDS["forward"]]
        self.req={"purpose":c.CATALOG_PURPOSE,"run":self.run,"phase":"forward","expected":"installed",
                  "loaded":[self.proof["generation"],self.proof["hba"],self.proof["reload"]],
                  "phase_proof":ops.digest(encode(self.proof)),"requested":1010.,"requested_mono":60.,
                  "expires":1014.,"mono_end":64.,"production_admission":"HOLD"}
        self.obs={"scope":"OBSERVATION_NOT_INDEPENDENT_PIN","phase":"installed",
                  "catalog":self.review["installed_catalog"],"rows":190,"loaded":self.req["loaded"],
                  "production_admission":"HOLD"}
    def check(self):
        return c.validate_catalog_request(self.req,"forward",self.run,self.review,self.proof,self.phase,now=1010.1,mono=60.1)
    def test_exact_request_and_receipt(self):
        self.assertEqual(self.check(),self.req)
        rec=c.catalog_receipt(self.req,self.obs,1011.,61.)
        self.assertEqual(c.verify_catalog_receipt(rec,self.req,self.review),rec)
    def test_pre_phase_request_cannot_be_post_acl(self):
        self.req["requested"]=1008.
        with self.assertRaises(tx.Hold):self.check()
    def test_generation_drift(self):
        self.req["loaded"][0]="b"*64
        with self.assertRaises(tx.Hold):self.check()
    def test_monotonic_cap_not_extended(self):
        self.req["mono_end"]=80.
        with self.assertRaises(tx.Hold):self.check()
    def test_catalog_wrong_digest(self):
        self.obs["catalog"]="b"*64
        with self.assertRaises(tx.Hold):c.verify_catalog_receipt(c.catalog_receipt(self.req,self.obs,1011.,61.),self.req,self.review)
    def test_catalog_late_observation(self):
        with self.assertRaises(tx.Hold):c.verify_catalog_receipt(c.catalog_receipt(self.req,self.obs,1014.,64.),self.req,self.review)
    def test_catalog_both_clocks_required(self):
        with self.assertRaises(tx.Hold):c.verify_catalog_receipt(c.catalog_receipt(self.req,self.obs,1011.,62.),self.req,self.review)
    def test_peer_not_writer_proof(self):
        c.verify_peer_observation({"peer_observation":PEER})
        with self.assertRaises(tx.Hold):c.verify_peer_observation({"peer_observation":{**PEER,"wrong_source_denial":"PASS"}})
    def test_catalog_channel_one_shot(self):
        checker=object.__new__(ready.Checker);checker.catalog_used=set();checker.used={"forward"};checker.authorized={"forward"}
        checker.remaining=lambda:5.;checker._request=Mock(return_value=HEX)
        self.assertEqual(checker.catalog("forward",self.req),HEX)
        with self.assertRaises(tx.Hold):checker.catalog("forward",self.req)
        checker._request.assert_called_once()
    def test_post_commit_reader_checks_independent_root_receipt(self):
        with tempfile.TemporaryDirectory() as f:
            checker=object.__new__(ready.Checker)
            checker.catalog=Mock()
            machine=Mock();machine.deadline_ready=checker;machine.root=Path(f);machine.review_sha=self.run
            boundary=object.__new__(n.TransitionSite);boundary.machine=machine;boundary.review=self.review
            rec=c.catalog_receipt(self.req,self.obs,1011.,61.)
            checker.catalog.return_value=ops.digest(encode(rec))
            with patch.object(n,"_root_probe",return_value=self.proof),patch.object(c,"request_catalog",return_value=self.req),patch.object(n,"_root_record_snapshot",return_value=(rec,("identity",))):
                boundary._post_acl_catalog("forward","installed",*self.req["loaded"])
            checker.catalog.assert_called_once_with("forward",self.req)
            self.assertEqual((Path(f)/c.CATALOG_REQUESTS["forward"]).read_bytes(),encode(self.req))
    def test_post_commit_reader_mismatched_root_receipt_holds(self):
        with tempfile.TemporaryDirectory() as f:
            checker=object.__new__(ready.Checker);checker.catalog=Mock(return_value="b"*64)
            machine=Mock();machine.deadline_ready=checker;machine.root=Path(f);machine.review_sha=self.run
            boundary=object.__new__(n.TransitionSite);boundary.machine=machine;boundary.review=self.review
            rec=c.catalog_receipt(self.req,self.obs,1011.,61.)
            with patch.object(n,"_root_probe",return_value=self.proof),patch.object(c,"request_catalog",return_value=self.req),patch.object(n,"_root_record_snapshot",return_value=(rec,("identity",))):
                with self.assertRaisesRegex(tx.Hold,"CATALOG_RECEIPT_DRIFT"):
                    boundary._post_acl_catalog("forward","installed",*self.req["loaded"])
            checker.catalog.assert_called_once()
            self.assertTrue((Path(f)/c.CATALOG_REQUESTS["forward"]).is_file())
    def test_catalog_before_phase_denied(self):
        checker=object.__new__(ready.Checker);checker.catalog_used=set();checker.used=set();checker.authorized={"forward"}
        checker._request=Mock()
        with self.assertRaises(tx.Hold):checker.catalog("forward",self.req)
        checker._request.assert_not_called()


class Archive(TestCase):
    def setUp(self):
        x=old.ArchivedRun();x.setUp()
        self.x=x;self.candidate=x.candidate;self.values=x.values;self.run=x.candidate["run"]
        self.values["forward.root-proof"]["peer_observation"]=PEER
        witness=self.values["forward.root-witness"]
        witness.update(parent={"pid":8,"start":"123","boot":BOOT},checker={"pid":9,"start":"124","boot":BOOT})
        proof=self.values["forward.root-proof"]
        binding={"review_sha":self.run,"db_cid":x.review["db_cid"],"sql_generation":x.review["sql_generation"]}
        for kind in ("hba","tls","reload"):
            if kind=="reload":
                intent={"before":{"epoch":1000},"files":HEX,"directory":[1,2,3,4,5,6]}
                rec={"intent":fingerprint(intent),"epoch":proof["reload"],"generation":proof["generation"],"files":HEX}
            else:
                name="pg_hba.conf" if kind=="hba" else "md08-tls.conf"
                intent={"file":name,"old":[x.review["baseline_"+kind],[1,2,3,4,5,6,7,8,9]],
                        "staged":[x.review["candidate_"+kind],[1,3,3,4,5,6,7,8,9]],
                        "prior_load":{},"pair":HEX,"directory":[1,2,3,4,5,6]}
                rec={"intent":fingerprint(intent),"file":name,
                     "published":[x.review["candidate_"+kind],[1,3,3,4,5,6,7,8,10]],"prior_load":{}}
            self.values[own.slot("forward",kind,"intent")]={"binding":binding,"phase":"forward",**intent}
            self.values[own.slot("forward",kind,"receipt")]={"binding":binding,"phase":"forward",**rec}
        self.values[d.RELOAD_DISPATCH["forward"]]={"review_sha":self.run,"phase":"forward",
            "intent_sha":ops.digest(encode(self.values[own.slot("forward","reload","intent")])),
            "production_admission":"HOLD"}
        intent={**binding,"phase":"acl-install","generation":proof["generation"],"hba":proof["hba"],"reload":proof["reload"],
                "baseline_catalog":x.review["baseline_catalog"],"installed_catalog":x.review["installed_catalog"],
                "config_seal":HEX,"xid":"100"}
        self.values[n.ACL_INTENT]=intent
        self.values[n.ACL_READY]={"intent":ops.digest(encode(intent)),"objects":HEX}
        self.values[n.ACL_COMMIT]=deepcopy(self.values[n.ACL_READY])
        req={"purpose":c.CATALOG_PURPOSE,"run":self.run,"phase":"forward","expected":"installed",
             "loaded":[proof["generation"],proof["hba"],proof["reload"]],
             "phase_proof":ops.digest(encode(proof)),"requested":1010.,"requested_mono":60.,
             "expires":1014.,"mono_end":64.,"production_admission":"HOLD"}
        obs={"scope":"OBSERVATION_NOT_INDEPENDENT_PIN","phase":"installed","catalog":x.review["installed_catalog"],
             "rows":190,"loaded":req["loaded"],"production_admission":"HOLD"}
        self.values[c.CATALOG_REQUESTS["forward"]]=req
        self.values["forward.root-catalog"]=c.catalog_receipt(req,obs,1011.,61.)
        self.values["forward.root-proof-attempt"]={"purpose":p.PURPOSE,"review_sha":self.run,
            "phase":"forward","request_sha":ops.digest(encode(self.values[p.REQUEST_NAMES["forward"]]))}
        self.values["forward.root-catalog-attempt"]={"purpose":c.CATALOG_PURPOSE,"run":self.run,
            "phase":"forward","request_sha":ops.digest(encode(req)),"production_admission":"HOLD"}
        self.values["capture.json"]=deepcopy(self.candidate)
        self.values["fault.json"]={"purpose":t.ARCHIVE_PURPOSE,"run":self.run,"scenario":"forward_verified",
            "capture_sha":ops.digest(encode(self.candidate)),"event":None,"observer":x.doc["checker_tree"],
            "production_admission":"HOLD"}

    def records(self):
        rec={k:encode(v) for k,v in self.values.items() if k!="inventory.json"}
        rec["inventory.json"]=encode({"purpose":t.ARCHIVE_PURPOSE,"run":self.run,
             "source_records":{k:ops.digest(v) for k,v in rec.items()},
             "late_record":"ABSENT_AT_INDEPENDENT_SOURCE_SCAN","production_admission":"HOLD"})
        return rec

    def check(self, *, validation_run_lock=False):
        records=self.records()
        core=t._strict_records(self.candidate,records,review=self.x.review,document=self.x.doc,bound=self.x.bound,
                               validation_run_lock=validation_run_lock)
        pin=ops.digest(encode({k:ops.digest(v) for k,v in core.items()}))
        return t._audit_phase_records(self.candidate,core,expected_pin=pin,review=self.x.review,
                                      document=self.x.doc,bound=self.x.bound)
    def test_complete_archive(self):
        self.assertEqual(self.check()["production_admission"],"HOLD")
    def test_validation_archive_retains_original_lock(self):
        self.values[ops.LOCK]=json.loads(v.RUN_LOCK_MARKER)
        rec=self.records()
        self.assertEqual(json.loads(rec["inventory.json"])["source_records"][ops.LOCK],
                         ops.digest(v.RUN_LOCK_MARKER))
        self.assertEqual(self.check(validation_run_lock=True)["production_admission"],"HOLD")
    def test_validation_archive_missing_lock(self):
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_RUN_LOCK"):
            self.check(validation_run_lock=True)
    def test_validation_archive_altered_lock(self):
        self.values[ops.LOCK]={**json.loads(v.RUN_LOCK_MARKER),"unexpected":True}
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_RUN_LOCK"):
            self.check(validation_run_lock=True)
    def test_nonvalidation_archive_rejects_validation_lock(self):
        self.values[ops.LOCK]=json.loads(v.RUN_LOCK_MARKER)
        with self.assertRaisesRegex(tx.Hold,"COMPLETE_RECORD_SET"):
            self.check()
    def test_altered_time_with_same_original_capture(self):
        self.candidate["wall"]["final"]+=.5
        self.candidate["mono"]["final"]+=.5
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_CAPTURE_OR_LATE"):self.check()
    def test_late_record_cannot_be_omitted(self):
        self.values[d.LATE_RECORD]={"production_admission":"HOLD"}
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_CAPTURE_OR_LATE"):self.check()
    def test_missing_acl_commit(self):
        del self.values[n.ACL_COMMIT]
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_ACL_COMMIT"):self.check()
    def test_missing_reload_receipt(self):
        del self.values[own.slot("forward","reload","receipt")]
        with self.assertRaisesRegex(tx.Hold,"COMPLETE_RECORD_SET"):self.check()
    def test_foreign_record(self):
        self.values["unexpected.json"]={}
        with self.assertRaisesRegex(tx.Hold,"COMPLETE_RECORD_SET"):self.check()
    def test_wrong_dispatch_intent(self):
        self.values[d.RELOAD_DISPATCH["forward"]]["intent_sha"]="b"*64
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_RELOAD"):self.check()
    def test_cross_run_ownership(self):
        self.values[own.slot("forward","hba","intent")]["binding"]={"review_sha":"b"*64}
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_CONFIG_BINDING"):self.check()
    def test_unverified_fault_label(self):
        self.values["fault.json"]["scenario"]="commit_uncertain_inverse_verified"
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_FAULT_BINDING"):self.check()
    def test_missing_root_proof_attempt(self):
        del self.values["forward.root-proof-attempt"]
        with self.assertRaisesRegex(tx.Hold,"COMPLETE_RECORD_SET"):self.check()
    def test_wrong_root_catalog_attempt(self):
        self.values["forward.root-catalog-attempt"]["request_sha"]="b"*64
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_CATALOG_ATTEMPT"):self.check()
    def test_wrong_witness_identity(self):
        self.values["forward.root-witness"]["checker"]["boot"]="00000000-0000-0000-0000-000000000000"
        with self.assertRaisesRegex(tx.Hold,"ARCHIVE_LOCKS"):self.check()
    def test_archive_identity_pin_includes_late_file(self):
        with tempfile.TemporaryDirectory() as f:
            root=Path(f)/"sealed";root.mkdir(mode=0o700)
            for name,raw in self.records().items():
                path=root/name;path.write_bytes(raw);path.chmod(0o600)
            _,first=t._read_complete_archive(root,os.geteuid())
            path=root/d.LATE_RECORD;path.write_bytes(b"{}");path.chmod(0o600)
            _,second=t._read_complete_archive(root,os.geteuid())
            self.assertNotEqual(first,second)
    def test_archive_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as f:
            root=Path(f)/"sealed";root.mkdir(mode=0o700)
            (root/"one").symlink_to("/dev/null")
            with self.assertRaises(OSError):t._read_complete_archive(root,os.geteuid())


class Validation(TestCase):
    def manifest(self):
        return {"purpose":v.PURPOSE,"run":HEX,"scenario":"forward_verified","expires":1300,
                "runtime_tree":HEX,"provider_sha":HEX,"mount_sha":HEX,"cluster":"123",
                "candidate_history":p.CANDIDATE_HISTORY,"acl_program":p.sql_program_pin(),
                "initial_state_sha":HEX,"timer_checked":1000,"timer_due":1600,"timer_margin_seconds":600,"production_admission":"HOLD",
                "namespaces":{k:k+":[2]" for k in v.NAMESPACES},
                "host_namespaces":{k:k+":[1]" for k in v.NAMESPACES}}
    def test_manifest_not_production_approval(self):
        self.assertEqual(v.validate_manifest(self.manifest(),1000)["purpose"],v.PURPOSE)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertNotEqual(v.ANCHOR,n.ANCHOR)
    def test_shared_host_namespace_rejected(self):
        m=self.manifest();m["namespaces"]["net"]=m["host_namespaces"]["net"]
        with self.assertRaisesRegex(tx.Hold,"HOST_NAMESPACE"):v.validate_manifest(m,1000)
    def test_timer_margin_not_relaxed(self):
        m=self.manifest();m["timer_margin_seconds"]=599
        with self.assertRaisesRegex(tx.Hold,"VALIDATION_WINDOW"):v.validate_manifest(m,1000)
    def test_production_approval_forbidden(self):
        m=self.manifest();m["approval"]="F5N-DB-"+"a"*32
        with self.assertRaisesRegex(tx.Hold,"VALIDATION_SCOPE"):v.validate_manifest(m,1000)
    def test_missing_separate_pin_blocks_provider(self):
        with patch.object(v.os,"geteuid",return_value=0),patch.object(v.site,"_root_pin",side_effect=FileNotFoundError),patch.object(v,"_load_provider") as load:
            with self.assertRaises(FileNotFoundError):v.run_validation()
            load.assert_not_called()
    def test_production_wrapper_keeps_fixed_callbacks(self):
        machine,boundary=Mock(),Mock()
        with patch.object(n,"_execute_once",return_value="fixed") as execute:
            self.assertEqual(n.execute_once(machine,boundary),"fixed")
        execute.assert_called_once_with(machine,boundary,n._production_attempt,n._production_final_history)

    def test_timer_receipt_stale_or_insufficient_at_entry(self):
        for now in (1001, 1006):
            with self.subTest(now=now), self.assertRaisesRegex(tx.Hold,"VALIDATION_WINDOW"):
                v.validate_manifest(self.manifest(),now)
    def test_exclusive_lock_content_preserved_and_contention(self):
        with tempfile.TemporaryDirectory() as f, patch.object(v,"ROOT",Path(f)):
            lock=Path(f)/"validation.lock";lock.write_bytes(b"sentinel");lock.chmod(0o600)
            with v._exclusive():
                with self.assertRaises(BlockingIOError):
                    with v._exclusive():pass
            self.assertEqual(lock.read_bytes(),b"sentinel")
    def test_lock_missing_not_created(self):
        with tempfile.TemporaryDirectory() as f, patch.object(v,"ROOT",Path(f)):
            with self.assertRaises(FileNotFoundError):
                with v._exclusive():pass
            self.assertFalse((Path(f)/"validation.lock").exists())
    def test_provider_returned_lab_closed_on_precheck_failure(self):
        lab=Mock();lab.machine.root=Path("/isolated/other")
        provider=Mock();provider.build.return_value=lab
        lab.residual_sessions_absent.return_value=True
        with patch.object(v,"_guard_manifest"),patch.object(v,"_load_provider",return_value=provider):
            with self.assertRaisesRegex(tx.Hold,"VALIDATION_MACHINE"):
                v._worker(self.manifest(),b"",HEX,None,Path("/isolated/run"))
        lab.close.assert_called_once();lab.residual_sessions_absent.assert_called_once()
