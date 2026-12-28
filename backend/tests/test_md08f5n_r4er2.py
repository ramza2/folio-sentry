"""Synthetic-only R2 regression: no production endpoints, DB, Docker or KIS."""
from datetime import datetime, timezone
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_deadline as d, md08_f5n_ready as r
from app import md08_f5n_transition as n, md08_f5n_prearm as p
from app import md08_f5n_safety as s, md08_f5n_independent as independent
from app import md08_f5d_transition as tx, md08_f5d_ops as ops
from app import md08_f5d_site as site, md08_f5f_prepare as prep
from app.md08_f5d_evidence import encode, fingerprint

SHA = "a"*64
PIN = "b"*64


class DeadlineTests(TestCase):
    def budget(self):
        return d.Deadline.reserve(1060,110,1000,wall=1005,monotonic=55)

    def test_exact_window(self):
        b = self.budget()
        self.assertEqual((b.wall_end,b.monotonic_end,b.remaining(wall=1005,monotonic=55)),
                         (1060,110,23))
    def test_stale_even_when_other_bound_later(self):
        with self.assertRaisesRegex(tx.Hold,"DB_R2_FINAL_WINDOW"):
            d.Deadline.reserve(2000,1000,1000,wall=1005.001,monotonic=55)
    def test_timer_bound_shorter(self):
        with self.assertRaisesRegex(tx.Hold,"DB_R2_FINAL_WINDOW"):
            d.Deadline.reserve(1059.9,110,1000,wall=1005,monotonic=55)
    def test_monotonic_bound_shorter(self):
        with self.assertRaisesRegex(tx.Hold,"DB_R2_FINAL_WINDOW"):
            d.Deadline.reserve(1060,109.9,1000,wall=1005,monotonic=55)
    def test_future_observation(self):
        with self.assertRaises(tx.Hold):
            d.Deadline.reserve(1060,110,1006,wall=1005,monotonic=55)
    def test_nonfinite(self):
        for value in (float("nan"),float("inf"),True):
            with self.subTest(value=value),self.assertRaises(tx.Hold):
                d.Deadline.reserve(value,110,1000,wall=1005,monotonic=55)
    def test_wall_moves_backward_monotonic_still_expires(self):
        with self.assertRaisesRegex(tx.Hold,"DB_PHASE_DEADLINE"):
            self.budget().guard(wall=900,monotonic=80)
    def test_wall_moves_forward(self):
        with self.assertRaisesRegex(tx.Hold,"DB_PHASE_DEADLINE"):
            self.budget().guard(wall=1030,monotonic=55)
    def test_inverse_exact_reserve(self):
        b=self.budget(); b.inverse(wall=1030,monotonic=80)
        self.assertEqual(b.remaining(wall=1030,monotonic=80),23)
        self.assertEqual((b.wall_end,b.monotonic_end),(1060,110))
    def test_early_inverse_cannot_spend_unused_forward(self):
        b=self.budget(); b.inverse(wall=1007,monotonic=57)
        self.assertEqual(b.remaining(wall=1007,monotonic=57),23)
        with self.assertRaises(tx.Hold): b.guard(wall=1032,monotonic=82)
    def test_second_inverse_blocked(self):
        b=self.budget(); b.inverse(wall=1007,monotonic=57)
        with self.assertRaises(tx.Hold): b.inverse(wall=1008,monotonic=58)
    def test_late_inverse_holds(self):
        with self.assertRaisesRegex(tx.Hold,"DB_R2_INVERSE_RESERVE"):
            self.budget().inverse(wall=1030.01,monotonic=80.01)
    def test_tightening_never_extends(self):
        b=self.budget(); b.tighten(1056,wall=1005,monotonic=55)
        self.assertEqual(b.remaining(wall=1005,monotonic=55),19)
        b.tighten(2000,wall=1005,monotonic=55)
        self.assertEqual(b.remaining(wall=1005,monotonic=55),19)
    def test_final_slack_no_mutation(self):
        b=self.budget(); b.inverse(wall=1030,monotonic=80)
        with self.assertRaises(tx.Hold): b.guard(wall=1055,monotonic=105)
        b.final_guard(wall=1059,monotonic=109)
        with self.assertRaises(tx.Hold): b.final_guard(wall=1060,monotonic=110)
    def test_old_600_second_guard_unchanged(self):
        self.assertEqual(s.window_cutoff(now=1000,expires=1100,observation=1000,
            max_age=60,timer_due=[1660,1800,1900],pressure=1700),1060)
        with self.assertRaises(tx.Hold):
            s.window_cutoff(now=1000,expires=1100,observation=1000,max_age=60,
                timer_due=[1600,1800,1900],pressure=1700)


class ProgramTests(TestCase):
    def test_full_forward(self):
        q=d.SQLProgram(); q.begin()
        for sql in tx.INSTALL:q.statement(sql,"forward")
        q.commit()
    def test_full_inverse(self):
        q=d.SQLProgram(); q.begin()
        for sql in tx.REMOVE:q.statement(sql,"inverse")
        q.commit()
    def test_partial_commit_rejected(self):
        q=d.SQLProgram();q.begin();q.statement(tx.INSTALL[0],"forward")
        with self.assertRaisesRegex(tx.Hold,"DB_R2_SQL_PARTIAL"):q.commit()
    def test_mutation_outside_transaction(self):
        with self.assertRaises(tx.Hold):d.SQLProgram().statement(tx.INSTALL[0],"forward")
    def test_out_of_order(self):
        q=d.SQLProgram();q.begin()
        with self.assertRaisesRegex(tx.Hold,"DB_R2_SQL_ORDER"):q.statement(tx.INSTALL[1],"forward")
    def test_phase_mix(self):
        q=d.SQLProgram();q.begin();q.statement(tx.INSTALL[0],"forward")
        with self.assertRaises(tx.Hold):q.statement(tx.REMOVE[0],"inverse")
    def test_replay(self):
        q=d.SQLProgram();q.begin()
        for sql in tx.INSTALL:q.statement(sql,"forward")
        with self.assertRaises(tx.Hold):q.statement(tx.INSTALL[0],"forward")
    def test_exact_sql_allowlist(self):
        allowed=d.allowed_sql()
        self.assertTrue(set(tx.INSTALL+tx.REMOVE).issubset(allowed))
        self.assertTrue({tx.PREFLIGHT,tx.REVOKE_GUARD,site.CATALOG_SQL,n.ACL_OBJECT_SQL}.issubset(allowed))
        for malicious in ("DROP DATABASE folio","SELECT pg_terminate_backend(1)",
                          "SELECT * FROM pg_authid","ALTER ROLE folio_md08_writer LOGIN",
                          "COMMIT","SET transaction_timeout=0"):
            with self.subTest(sql=malicious),self.assertRaises(tx.Hold):d.verified_sql(malicious,None,allowed)
    def test_paths_no_substitution(self):
        allowed=d.allowed_sql()
        sql=next(q for q in allowed if "%s" in q and "pg_stat_file" in q)
        d.verified_sql(sql,[str(prep.TLS)]*3,allowed)
        with self.assertRaises(tx.Hold):d.verified_sql(sql,["/etc/passwd"]*3,allowed)
    def test_xid_only(self):
        allowed=d.allowed_sql(); sql="SELECT pg_xact_status(%s::xid8)"
        d.verified_sql(sql,["123"],allowed)
        with self.assertRaises(tx.Hold):d.verified_sql(sql,["1; DROP"],allowed)
    def test_no_args_on_unparameterized(self):
        with self.assertRaises(tx.Hold):d.verified_sql(tx.IDENTITY,["other"],d.allowed_sql())
    def test_server_timeout_options(self):
        self.assertIn("transaction_timeout=8000",d.OPTIONS)
        self.assertIn("statement_timeout=5000",d.OPTIONS)
        self.assertIn("lock_timeout=1000",d.OPTIONS)
    def test_hard_off_all_entrypoints(self):
        self.assertIs(d.LIVE_ENABLED,False)
        with patch.object(n,"TransitionMachine"),patch.object(n,"execute_once") as run:
            with self.assertRaisesRegex(tx.Hold,"DB_AGGREGATE_TIME_RESERVE"):n.apply_reviewed(SHA)
            run.assert_not_called()
        with self.assertRaisesRegex(tx.Hold,"DB_R2_LIVE_OFF"):r.connect_checker(Mock())
        with self.assertRaisesRegex(tx.Hold,"DB_R2_LIVE_OFF"):independent.serve_reviewed_r2(SHA,None,None)
        with self.assertRaisesRegex(tx.Hold,"DB_R2_LIVE_OFF"):d._session_child(-1,SHA)
        with self.assertRaisesRegex(tx.Hold,"DB_R2_LIVE_OFF"):
            with d.owned_admin(Mock()):pass


class SessionTests(TestCase):
    def mock_session(self):
        return d.Session(Mock(),Mock(),lambda:25.)

    def test_rows_shape(self):
        rows=d.Result([[1,["a"],True]])
        self.assertEqual(rows.fetchone(),(1,["a"],True))
        self.assertEqual(rows.fetchall(),[(1,["a"],True)])
    def test_begin_and_commit_same_child(self):
        session=self.mock_session()
        with patch.object(session,"call") as call:
            with session.transaction():session.execute("SQL")
        self.assertEqual([c.args[0]["op"] for c in call.call_args_list],["begin","execute","commit"])
    def test_failure_inside_never_commit(self):
        session=self.mock_session()
        with patch.object(session,"call") as call:
            with self.assertRaises(ValueError):
                with session.transaction():raise ValueError()
        self.assertEqual([c.args[0]["op"] for c in call.call_args_list],["begin"])
        self.assertTrue(session.failed)
    def test_no_partial_reserve(self):
        session=d.Session(Mock(),Mock(),lambda:7.99)
        with patch.object(session,"call") as call:
            with self.assertRaises(tx.Hold):
                with session.transaction():pass
            call.assert_not_called()
    def test_transaction_deadline_before_commit(self):
        session=self.mock_session()
        with patch.object(session,"call") as call,patch.object(d.time,"monotonic",side_effect=[10.,18.]):
            with self.assertRaisesRegex(tx.Hold,"DB_R2_TRANSACTION_DEADLINE"):
                with session.transaction():pass
        self.assertEqual([c.args[0]["op"] for c in call.call_args_list],["begin"])
    def test_commit_ambiguous_no_reconnect(self):
        session=self.mock_session()
        with patch.object(d,"_send"),patch.object(d,"_recv",side_effect=[{"rows":[]},TimeoutError()]):
            with self.assertRaisesRegex(tx.Hold,"DB_R2_SQL_OUTCOME_UNCERTAIN"):
                with session.transaction():pass
            with self.assertRaisesRegex(tx.Hold,"DB_R2_SESSION_FAILED"):session.execute("SQL")
    def test_frame_bad_shape(self):
        session=self.mock_session()
        with patch.object(d,"_send"),patch.object(d,"_recv",return_value={"unexpected":True}):
            with self.assertRaises(tx.Hold):session.execute("SQL")
        self.assertTrue(session.failed)
    def test_real_local_socket_roundtrip(self):
        a,b=socket.socketpair()
        with a,b:
            d._send(a,{"rows":[[True,1,"x"]]},lambda:1)
            self.assertEqual(d._recv(b,lambda:1),{"rows":[[True,1,"x"]]})
    def test_real_eof(self):
        a,b=socket.socketpair();b.close()
        with a,self.assertRaisesRegex(tx.Hold,"DB_R2_SESSION_EOF"):d._recv(a,lambda:.1)
    def test_real_frame_limit(self):
        import struct
        a,b=socket.socketpair()
        with a,b:
            b.sendall(struct.pack("!I",d.FRAME_CAP+1))
            with self.assertRaisesRegex(tx.Hold,"DB_R2_FRAME_SIZE"):d._recv(a,lambda:.1)
    def test_real_blocked_child_timeout_and_exact_reap(self):
        a,b=socket.socketpair()
        child=subprocess.Popen([sys.executable,"-I","-B","-c","import time;time.sleep(20)"],
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        end=time.monotonic()+.15
        sess=d.Session(a,child,lambda:end-time.monotonic())
        try:
            with self.assertRaisesRegex(tx.Hold,"DB_R2_SQL_OUTCOME_UNCERTAIN"):sess.execute("synthetic")
            sess.close()
            self.assertIsNotNone(child.poll())
        finally:
            b.close()
            if child.poll() is None:child.kill();child.wait()
    def test_unreaped_child_holds(self):
        sess=self.mock_session();sess.failed=True
        sess.process.poll.return_value=None
        sess.process.wait.side_effect=subprocess.TimeoutExpired("synthetic",.2)
        with self.assertRaisesRegex(tx.Hold,"DB_R2_OWNED_SESSION_UNREAPED"):sess.close()
        sess.process.kill.assert_called_once()


def unit_output():
    return "\n\n".join("\n".join((f"Id={name}","LoadState=loaded",
         "ActiveState=active" if name in ops.UNITS else "ActiveState=inactive",
         "SubState=waiting" if name in ops.UNITS else "SubState=dead",
         "Unit="+ops.UNITS.get(name,""),"NextElapseUSecRealtime=stamp"))
         for name in (*ops.UNITS,*ops.UNITS.values()))


class MetadataTests(TestCase):
    def test_schedule_four_commands_exact_guard(self):
        with patch.object(d,"run_bounded",side_effect=["",unit_output(),"1660\n1700\n1800",""]) as run:
            units,jobs=d.schedule(timeout=lambda _:2)
        ops.quiet(units,jobs,1000)
        self.assertEqual(run.call_count,4)
        self.assertEqual(set(run.call_args_list[1].args[0][-6:]),set(ops.UNITS)|set(ops.UNITS.values()))
    def test_duplicate_unit_rejected(self):
        with patch.object(d,"run_bounded",side_effect=["",unit_output()+"\n\n"+unit_output()]):
            with self.assertRaises(tx.Hold):d.schedule(timeout=lambda _:2)
    def test_missing_unit(self):
        with patch.object(d,"run_bounded",side_effect=["",unit_output().rsplit("\n\n",1)[0]]):
            with self.assertRaises(tx.Hold):d.schedule(timeout=lambda _:2)
    def test_duplicate_field(self):
        with patch.object(d,"run_bounded",side_effect=["","Id=x\nId=x"]):
            with self.assertRaises(tx.Hold):d.schedule(timeout=lambda _:2)
    def test_missing_due(self):
        with patch.object(d,"run_bounded",side_effect=["",unit_output(),"1660\n1700"]):
            with self.assertRaises(tx.Hold):d.schedule(timeout=lambda _:2)
    def test_job_after_observation_holds(self):
        with patch.object(d,"run_bounded",side_effect=["",unit_output(),"1660\n1700\n1800","job"]) :
            units,jobs=d.schedule(timeout=lambda _:2)
        with self.assertRaises(tx.Hold):ops.quiet(units,jobs,1000)
    def test_exact_600_margin(self):
        with patch.object(d,"run_bounded",side_effect=["",unit_output(),"1599\n1700\n1800",""]):
            units,jobs=d.schedule(timeout=lambda _:2)
        with self.assertRaises(tx.Hold):ops.quiet(units,jobs,1000)
    def test_loaded_metadata_equivalence(self):
        row=("100.000000","101.000000",True,"101.000000",SHA,PIN,"102.000000")
        hba=[["host",["all"],["all"],"192.0.2.1","255.255.255.255","scram-sha-256",None]]
        db=Mock();db.execute.return_value.fetchone.return_value=row+(hba,102.)
        self.assertEqual(site.loaded_metadata(db),(fingerprint([*row[:2],*row[3:]]),fingerprint([tuple(x) for x in hba]),102.))
        self.assertEqual(db.execute.call_count,1)
    def test_loaded_metadata_hba_not_loaded(self):
        db=Mock();db.execute.return_value.fetchone.return_value=("1","2",False,"2",SHA,PIN,"3",[],3.)
        with self.assertRaises(tx.Hold):site.loaded_metadata(db)
    def test_loaded_metadata_bad_row(self):
        db=Mock();db.execute.return_value.fetchone.return_value=("1","2",True,"2",SHA,PIN,"3",[[1]],3.)
        with self.assertRaises(tx.Hold):site.loaded_metadata(db)
    def test_combined_inspect_fields(self):
        obj={"Id":SHA,"Image":PIN,"State":{"Running":True},"pid":70,"started":"stamp",
             "privileged":False,"pid_mode":""}
        with patch.object(prep,"_metadata_allowed",return_value=True),patch.object(prep,"_docker_json",return_value=obj) as inspect:
            container,process=prep.combined_metadata(SimpleNamespace(review={"db_cid":SHA}))
        self.assertIs(container,obj)
        self.assertEqual(process,{"id":SHA,"image":PIN,"running":True,
                         "pid":70,"started":"stamp","privileged":False,"pid_mode":""})
        self.assertEqual(inspect.call_count,1)
        self.assertNotIn(".Config.Env",inspect.call_args.args[3])


def document():
    return {**dict.fromkeys(r.BINDINGS,SHA),"projection":SHA,
            "md06_previous_projection":PIN,"md06_generation":"new",
            "md06_observation":datetime.fromtimestamp(1000,timezone.utc).isoformat(),
            "md06_refresh_receipt":PIN}


def timing(doc):
    return {"purpose":r.PURPOSE,"scope":"REAL_REVIEWED_COMPLETE_PATH","source_receipt":SHA,
            "sample_count":3,"forward":25,"inverse":25,"final":5,"refresh_to_reserve":5,
            **{k:doc[k] for k in r.BINDINGS}}


def refresh(doc):
    return {"purpose":r.REFRESH_PURPOSE,"source_receipt":SHA,"prior_projection":PIN,
            "prior_generation":"old","prior_observation":datetime.fromtimestamp(990,timezone.utc).isoformat(),
            "projection":doc["projection"],"generation":doc["md06_generation"],
            "observation":doc["md06_observation"],"refresh":doc["md06_refresh_receipt"]}


class ReadyTests(TestCase):
    def test_timing_exact(self):
        doc=document();proof=timing(doc)
        self.assertEqual(r.validate_timing(encode(proof),doc),proof)
    def test_synthetic_timing_rejected(self):
        doc=document();proof=timing(doc);proof["scope"]="SYNTHETIC"
        with self.assertRaises(tx.Hold):r.validate_timing(encode(proof),doc)
    def test_timing_excess_any_phase(self):
        for field in ("forward","inverse","final","refresh_to_reserve"):
            doc=document();proof=timing(doc);proof[field]+=.001
            with self.subTest(field=field),self.assertRaises(tx.Hold):r.validate_timing(encode(proof),doc)
    def test_timing_runtime_drift(self):
        doc=document();proof=timing(doc);proof["runtime_tree"]=PIN
        with self.assertRaises(tx.Hold):r.validate_timing(encode(proof),doc)
    def test_no_fake_zero_time(self):
        doc=document();proof=timing(doc);proof["inverse"]=0
        with self.assertRaises(tx.Hold):r.validate_timing(encode(proof),doc)
    def test_refresh_exact(self):
        doc=document();proof=refresh(doc)
        self.assertEqual(r.validate_refresh(encode(proof),doc),proof)
    def test_projection_refresh_but_same_generation_holds(self):
        doc=document();proof=refresh(doc);proof["prior_generation"]="new"
        with self.assertRaises(tx.Hold):r.validate_refresh(encode(proof),doc)
    def test_generation_refresh_but_same_observation_holds(self):
        doc=document();proof=refresh(doc);proof["prior_observation"]=proof["observation"]
        with self.assertRaises(tx.Hold):r.validate_refresh(encode(proof),doc)
    def test_refresh_source_receipt_drift(self):
        doc=document();proof=refresh(doc);proof["refresh"]=SHA
        with self.assertRaises(tx.Hold):r.validate_refresh(encode(proof),doc)
    def test_final_window_matches_current_snapshot(self):
        doc=document();snapshot=Mock()
        with patch.object(p,"verify_snapshot") as verify:
            b=r.final_window(doc,snapshot,now=1005,mono=55,wall_end=1060,mono_end=110)
        verify.assert_called_once_with(doc,snapshot,now=1005)
        self.assertEqual(b.remaining(wall=1005,monotonic=55),23)
    def test_final_window_snapshot_drift_stops_before_arm(self):
        with patch.object(p,"verify_snapshot",side_effect=tx.Hold("DRIFT")),patch.object(d.Deadline,"reserve") as reserve:
            with self.assertRaises(tx.Hold):
                r.final_window(document(),Mock(),now=1005,mono=55,wall_end=1060,mono_end=110)
            reserve.assert_not_called()
    def test_peer_credential_actual_socket(self):
        a,b=socket.socketpair()
        with a,b:
            self.assertEqual(r.peer(a,os.geteuid()),os.getpid())
            with self.assertRaises(tx.Hold):r.peer(a,os.geteuid()+1)
    def checker(self):
        with patch.object(r,"peer",return_value=123):
            return r.Checker({phase:Mock() for phase in r.PHASES},
                             r.binding(SHA,PIN,document(),PIN,SHA),lambda:25)
    def test_ready_ping_matches_root_pid_and_binding(self):
        checker=self.checker()
        replies=[{"ready":checker.bound,"pid":123,"phase":phase} for phase in r.PHASES]
        with patch.object(d,"_send") as send,patch.object(d,"_recv",side_effect=replies):
            checker.ping()
            self.assertEqual(send.call_args.args[1],{"op":"ready","binding":checker.bound,"phase":"inverse"})
    def test_fake_ready_pid_rejected(self):
        checker=self.checker()
        with patch.object(d,"_send"),patch.object(d,"_recv",return_value={"ready":checker.bound,"pid":124,"phase":"forward"}):
            with self.assertRaises(tx.Hold):checker.ping()
    def phase_reply(self,phase,req):
        return {"op":"phase","phase":phase,"request":ops.digest(encode(req)),"receipt":SHA}
    def test_phase_receipt_and_no_repeat(self):
        checker=self.checker();req={"expires":time.time()+5,"phase_monotonic_end":time.monotonic()+5}
        checker.authorized.add("forward")
        with patch.object(d,"_send"),patch.object(d,"_recv",side_effect=[self.phase_reply(p,req) for p in r.PHASES]):
            self.assertEqual(checker.phase("forward",req),SHA)
            with self.assertRaises(tx.Hold):checker.phase("forward",req)
            checker.authorized.add("inverse")
            self.assertEqual(checker.phase("inverse",req),SHA)
    def test_early_inverse_owned_root_phase_may_be_first_request(self):
        checker=self.checker();req={"expires":time.time()+5,"phase_monotonic_end":time.monotonic()+5}
        checker.authorized.add("inverse")
        with patch.object(d,"_send"),patch.object(d,"_recv",return_value=self.phase_reply("inverse",req)):
            self.assertEqual(checker.phase("inverse",req),SHA)
            with self.assertRaises(tx.Hold):checker.phase("forward",req)
    def test_failed_phase_cannot_retry(self):
        checker=self.checker();req={"expires":time.time()+5,"phase_monotonic_end":time.monotonic()+5}
        checker.authorized.add("forward")
        with patch.object(d,"_send"),patch.object(d,"_recv",return_value={"hold":"forward"}):
            with self.assertRaises(tx.Hold):checker.phase("forward",req)
            with self.assertRaises(tx.Hold):checker.phase("forward",req)
            checker.channels["forward"].close.assert_called_once()
            checker.channels["inverse"].close.assert_not_called()
    def test_expired_checker_request(self):
        checker=self.checker();req={"expires":time.time()-1,"phase_monotonic_end":time.monotonic()-1}
        checker.authorized.add("forward")
        with self.assertRaisesRegex(tx.Hold,"DB_R2_CHECKER_DEADLINE"):checker.phase("forward",req)
        checker.channels["forward"].send.assert_not_called()



class PhaseRecordTests(TestCase):
    def setUp(self):
        self.b=d.Deadline.reserve(1060,110,1000,wall=1005,monotonic=55)
        self.bound=r.binding(SHA,PIN,document(),PIN,SHA)
        self.common={"wall_end":1060,"monotonic_end":110}
        with patch.object(d.time,"time",return_value=1005),patch.object(d.time,"monotonic",return_value=55):
            self.rec=d.phase_record(self.b,self.bound,10)
    def check(self,rec=None,req=None):
        return d.verify_phase_record(self.rec if rec is None else rec,self.common,self.bound,10,
                                     "forward",now=1005,mono=55,request=req)
    def test_record_exact(self):
        self.assertEqual(self.check(),23)
    def test_record_extension(self):
        for key in ("wall_end","mono_end","phase_wall_end","phase_mono_end"):
            with self.subTest(key=key),self.assertRaises(tx.Hold):self.check({**self.rec,key:self.rec[key]+1})
    def test_root_pid_binding(self):
        with self.assertRaises(tx.Hold):self.check({**self.rec,"checker_pid":11})
    def test_root_refresh_binding(self):
        with self.assertRaises(tx.Hold):self.check({**self.rec,"binding":{**self.bound,"refresh_evidence":PIN}})
    def test_final_five_seconds_not_borrowed_by_request(self):
        with self.assertRaisesRegex(tx.Hold,"DB_R2_PHASE_REQUEST_EXTENSION"):
            self.check(req={"expires":1031,"phase_monotonic_end":81,"wall_end":1060,"monotonic_end":110})
    def test_retightened_budget_guard(self):
        with self.assertRaises(tx.Hold):
            self.check(req={"expires":1030,"phase_monotonic_end":80,"wall_end":1059,"monotonic_end":109})
    def test_unreaped_child_blocks_inverse(self):
        machine=object.__new__(n.TransitionMachine);machine.budget=self.b;machine.session_unreaped=True
        with self.assertRaisesRegex(tx.Hold,"DB_R2_OWNED_SESSION_UNREAPED"):machine.select_inverse()
        self.assertEqual(self.b.phase,"forward")


class HistoryTests(TestCase):
    def setUp(self):
        import test_md08f5n_r1r1 as baseline
        self.fixture=baseline.JournalTests("test_exact_reference_and_no_metadata_change")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        with patch.object(s,"R4_PIN",self.fixture.pin):
            self.facts,self.identity=s.bind_history(self.fixture.r,self.fixture.evidence,root=self.fixture.root)
    def test_exact_pin_and_metadata_only_recheck(self):
        self.assertEqual(self.facts,self.fixture.facts)
        with patch.object(s,"_file",side_effect=AssertionError("no repeated byte reads")):
            s.verify_history_identity(self.fixture.root,self.identity)
    def test_same_bytes_new_inode_rejected(self):
        path=self.fixture.root/"result.json";raw=path.read_bytes()
        path.unlink();path.write_bytes(raw);path.chmod(0o600)
        with self.assertRaises(tx.Hold):s.verify_history_identity(self.fixture.root,self.identity)
    def test_prior_receipt_modified_rejected(self):
        path=self.fixture.sub/next(iter(s.LINK_NAMES));path.write_bytes(b"changed")
        with self.assertRaises(tx.Hold):s.verify_history_identity(self.fixture.root,self.identity)


class RootProtocolTests(TestCase):
    def run_protocol(self, requests, expected_calls=1, fail=False, bad=False):
        import threading
        doc=document();bound=r.binding(SHA,PIN,doc,PIN,SHA)
        publish=Mock(return_value=PIN); authorize=Mock(return_value=SHA)
        if fail:publish.side_effect=[tx.Hold("PROBE"),PIN]
        clients,servers={},{}
        for phase in r.PHASES: clients[phase],servers[phase]=socket.socketpair()
        stop=time.monotonic()+3
        def remaining():
            left=stop-time.monotonic()
            if left<=0:raise tx.Hold("SYNTHETIC_TIMEOUT")
            return left
        errors=[]
        def server():
            try: r.serve_channels(servers,bound,authorize,publish,remaining=remaining,run=lambda f,w,m:f())
            except Exception as exc: errors.append(exc)
            finally:
                for sock in servers.values():sock.close()
        replies=[]
        with patch.object(r,"peer",return_value=os.getpid()):
            worker=threading.Thread(target=server);worker.start()
            try:
                if bad:
                    d._send(clients["forward"],{"op":"ready","binding":{},"phase":"forward"},remaining)
                    with self.assertRaises(tx.Hold):d._recv(clients["forward"],remaining)
                else:
                    for _ in range(2):
                        for phase in r.PHASES:
                            d._send(clients[phase],{"op":"ready","binding":bound,"phase":phase},remaining)
                            self.assertEqual(d._recv(clients[phase],remaining)["phase"],phase)
                    authorized=set()
                    for phase in requests:
                        sock=clients[phase]
                        if phase not in authorized:
                            d._send(sock,{"op":"authorize","phase":phase,"request":SHA,
                                    "expires":time.time()+1,"mono_end":time.monotonic()+1},remaining)
                            self.assertEqual(d._recv(sock,remaining)["receipt"],SHA)
                            authorized.add(phase)
                        msg={"op":"phase","phase":phase,"request":SHA,
                             "expires":time.time()+1,"mono_end":time.monotonic()+1}
                        d._send(sock,msg,remaining)
                        try: replies.append(d._recv(sock,remaining))
                        except tx.Hold:replies.append(None)
            finally:
                for sock in clients.values():sock.close()
                worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors,[])
        self.assertEqual(publish.call_count,expected_calls)
        return replies
    def test_root_ready_and_owned_forward_inverse(self):
        replies=self.run_protocol(["forward","inverse"],2)
        self.assertEqual(replies[-1],{"op":"phase","phase":"inverse","request":SHA,"receipt":PIN})
    def test_root_forward_error_independent_inverse_no_retry(self):
        replies=self.run_protocol(["forward","inverse"],2,True)
        self.assertIsNone(replies[0])
        self.assertEqual(replies[1]["receipt"],PIN)
    def test_root_early_inverse(self):
        self.run_protocol(["inverse"])
    def test_root_replay_blocked(self):
        self.assertIsNone(self.run_protocol(["forward","forward"])[-1])
    def test_root_bad_initial_binding_no_phase(self):
        self.run_protocol([],0,bad=True)


class ResultIntegrationTests(TestCase):
    def setUp(self):
        import test_md08f5n_transition as baseline
        self.fixture=baseline.StateMachineTests("test_pass_and_replay")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.m=self.fixture.m
        now,mono=time.time(),time.monotonic()
        self.m.budget=d.Deadline.reserve(now+60,mono+60,now,wall=now,monotonic=mono)
        self.m.history={"pinned":True};self.m.history_identity=("identity",)
        self.root=self.fixture.root;self.m.config=self.root
    def execute(self):
        with patch.object(site,"pinned",return_value=b"synthetic"),patch.object(s,"bind_history",
                return_value=(self.m.history,self.m.history_identity)):
            return self.fixture.execute()
    def test_result_provisional_and_final_observation(self):
        self.assertEqual(self.execute().status,"PASS_DB_TRANSITION_ONLY")
        import json
        result=json.loads((self.root/n.RESULT).read_bytes())
        self.assertEqual(result["status"],"HOLD")
        self.assertEqual(result["candidate_status"],"PASS_DB_TRANSITION_ONLY")
        self.assertTrue((self.root/d.FINAL_RECORD).is_file())
        self.assertFalse((self.root/d.LATE_RECORD).exists())
    def test_final_overrun_never_returns_pass(self):
        with patch.object(self.m.budget,"final_guard",side_effect=[None,None,None,tx.Hold("DB_R2_FINAL_DEADLINE")]):
            self.assertEqual(self.execute().status,"HOLD")
        self.assertTrue((self.root/d.LATE_RECORD).is_file())
        self.fixture.boundary.inverse.assert_not_called()
    def test_candidate_forward_failure_inverse_single(self):
        def fail(_):
            self.fixture.boundary.mutation_started=True
            raise tx.Hold("COMMIT_UNKNOWN")
        self.fixture.boundary.install.side_effect=fail
        outcome=self.execute()
        self.assertEqual((outcome.status,outcome.inverse),("HOLD","VERIFIED"))
        self.fixture.boundary.inverse.assert_called_once()
        history=(self.root/n.RESULT).read_bytes()
        with self.assertRaises(tx.Hold):self.execute()
        self.assertEqual((self.root/n.RESULT).read_bytes(),history)
