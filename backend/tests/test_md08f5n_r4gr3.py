"""R3 offline-only worker, IPC and evidence failure injection."""
import json
import os
from pathlib import Path
import socket
import tempfile
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_independent as ind, md08_f5n_ready as ready
from app import md08_f5n_r4g_connect as conn, md08_f5n_r4g_sessions as sessions
from app import md08_f5n_r4g_checker as checker, md08_f5n_r4g_trace as trace
from app import md08_f5n_r4g_validation as validation, md08_f5n_r4g_lab as lab
from app import md08_f5n_deadline as d, md08_f5n_authority as authority
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app.md08_f5d_evidence import encode
import test_md08f5n_r4gr2 as r2
import test_md08f5n_r4g as old

HEX="a"*64


class BoundedWorker(TestCase):
    def test_structured_receipt(self):
        now,mono=time.time(),time.monotonic()
        self.assertEqual(ind._bounded_work(lambda:{"pid":4},now+.5,mono+.5,
                    return_value=True,hard_end=(now+1,mono+1)),{"pid":4})

    def test_timeout_reaped_inside_absolute_hard_end(self):
        now,mono=time.time(),time.monotonic()
        with self.assertRaises(Exception):
            ind._bounded_work(lambda:time.sleep(3),now+.1,mono+.1,
                              hard_end=(now+.7,mono+.7))
        self.assertLess(time.monotonic(),mono+.7)

    def test_fsync_stall_bounded(self):
        now,mono=time.time(),time.monotonic()
        with patch.object(os,"fsync",side_effect=lambda fd:time.sleep(3)):
            with self.assertRaises(Exception):
                ind._bounded_work(lambda:os.fsync(1),now+.1,mono+.1,
                                  hard_end=(now+.7,mono+.7))
        self.assertLess(time.monotonic(),mono+.7)

    def test_no_reap_reserve(self):
        now,mono=time.time(),time.monotonic()
        with self.assertRaisesRegex(tx.Hold,"REAP_RESERVE"):
            ind._bounded_work(lambda:HEX,now+.5,mono+.5,hard_end=(now+.5,mono+.5))

    def test_exact_fd_is_preserved(self):
        a,b=socket.socketpair()
        try:
            now,mono=time.time(),time.monotonic()
            got=ind._bounded_work(lambda:os.fstat(a.fileno()).st_ino,now+.5,mono+.5,
                    keep_fds=(a.fileno(),),return_value=True,hard_end=(now+1,mono+1))
            self.assertEqual(got,os.fstat(a.fileno()).st_ino)
        finally:a.close();b.close()


class Scoped(TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/"ledger"
        self.monitor=Mock()
        self.monitor.sock.fileno.return_value=42
        self.now,self.mono=time.time(),time.monotonic()
        self.ok=Mock(return_value=HEX)

    def run_scope(self,runner,seconds=4):
        return sessions.bounded_scoped_work(self.path,HEX,{"cluster":"123"},
            "forward","phase",self.monitor,self.ok,self.now+seconds,
            self.mono+seconds,runner)

    def test_three_children_and_exact_fd_boundary(self):
        runner=Mock(side_effect=[self.now,HEX,HEX])
        self.assertEqual(self.run_scope(runner),HEX)
        first,work,verify=runner.call_args_list
        self.assertTrue(first.kwargs["return_value"])
        self.assertNotIn("keep_fds",work.kwargs)
        self.assertEqual(verify.kwargs["keep_fds"],(42,))
        self.assertLess(work.args[1],verify.args[1])
        self.assertLess(verify.kwargs["hard_end"][1],self.mono+4)
        self.monitor.close.assert_not_called()

    def test_create_failure_never_dispatches_work(self):
        runner=Mock(side_effect=tx.Hold("LEDGER_FSYNC"))
        with self.assertRaises(sessions.UnsafeSessions):
            self.run_scope(runner)
        runner.assert_called_once()
        self.monitor.close.assert_called_once()

    def test_unreaped_child_blocks_inverse_without_observation(self):
        runner=Mock(side_effect=[self.now,tx.Hold("DB_R2_CHECKER_UNREAPED")])
        with self.assertRaises(sessions.UnsafeSessions):
            self.run_scope(runner)
        self.assertEqual(runner.call_count,2)

    def test_absence_failure_blocks_inverse(self):
        runner=Mock(side_effect=[self.now,HEX,tx.Hold("R4G_LEDGER_SESSION_REMAINS")])
        with self.assertRaises(sessions.UnsafeSessions):
            self.run_scope(runner)
        self.monitor.close.assert_called_once()

    def test_verified_failure_preserves_primary(self):
        runner=Mock(side_effect=[self.now,tx.Hold("SQL_TIMEOUT"),HEX])
        with self.assertRaisesRegex(sessions.VerifiedWorkFailure,"SQL_TIMEOUT"):
            self.run_scope(runner)
        self.monitor.close.assert_not_called()

    def test_primary_failure_with_cleanup_failure(self):
        runner=Mock(side_effect=[self.now,tx.Hold("SQL_TIMEOUT"),tx.Hold("FSYNC_FAILED")])
        with self.assertRaises(sessions.UnsafeSessions) as cm:self.run_scope(runner)
        self.assertEqual(cm.exception.primary_code,"SQL_TIMEOUT")

    def test_short_window_never_dispatches(self):
        runner=Mock()
        with self.assertRaises(sessions.UnsafeSessions):self.run_scope(runner,1)
        runner.assert_not_called()

    def test_close_error_cannot_mask_boundary_hold(self):
        runner=Mock(side_effect=tx.Hold("PREP_FAILED"))
        self.monitor.close.side_effect=OSError()
        with self.assertRaises(sessions.UnsafeSessions):self.run_scope(runner)


class StrictMonitor(TestCase):
    def setUp(self):
        self.sock=Mock()
        self.client=conn.BoundedMonitorClient(self.sock,time.monotonic()+4,"123")
        self.client.run=HEX;self.client.generation="b"*64;self.client.invalid=False
        self.peer={"pid":42,"start":"1","boot":"2"}
        self.worker={"pid":43,"start":"3","boot":"2"}
        self.client.peer_identity=self.peer
        self.client.info=Mock(backend_pid=7)
        self.request=None
        self.addCleanup(patch.stopall)
        patch.object(authority,"process_identity",side_effect=lambda x:
                     self.peer if x==42 else self.worker).start()
        patch.object(d,"_send",side_effect=self.send).start()

    def send(self,sock,value,left):
        left();self.request=value

    def reply(self,*_):
        return {"request":ops.digest(encode(self.request)),
                "row":[True],"monitor":self.peer,"worker":self.worker}

    def test_exact_request_response(self):
        with patch.object(d,"_recv",side_effect=self.reply):
            self.assertEqual(self.client.execute(checker.ABSENT_SQL,(8,)).fetchone(),(True,))
        self.assertEqual(self.request["arg"],8)
        self.assertEqual(self.request["generation"],"b"*64)

    def test_bad_digest_invalidates_socket(self):
        with patch.object(d,"_recv",return_value={"request":HEX,"row":[True],
                         "monitor":self.peer,"worker":self.worker}):
            with self.assertRaises(tx.Hold):self.client.execute(checker.ABSENT_SQL,(8,))
        self.assertTrue(self.client.invalid)
        self.sock.close.assert_called()
        with self.assertRaises(tx.Hold):self.client.execute(checker.ADMIN_SQL)

    def test_peer_drift_before_send(self):
        with patch.object(authority,"process_identity",return_value={}):
            with self.assertRaises(tx.Hold):self.client.execute(checker.ADMIN_SQL)
        self.assertIsNone(self.request)

    def test_late_response_invalidates_socket(self):
        def late(*a):
            time.sleep(.55)
            return self.reply()
        with patch.object(d,"_recv",side_effect=late):
            with self.assertRaises(tx.Hold):self.client.execute(checker.ADMIN_SQL)
        self.assertTrue(self.client.invalid)

    def test_worker_identity_change_rejected(self):
        self.client.worker_identity={"pid":44}
        with patch.object(d,"_recv",side_effect=self.reply):
            with self.assertRaises(tx.Hold):self.client.execute(checker.ADMIN_SQL)

    def test_arbitrary_query_never_sent(self):
        with self.assertRaises(tx.Hold):self.client.execute("select 42")
        self.assertIsNone(self.request)

    def test_finish_requires_exact_absence(self):
        def final(*_):
            return {"request":ops.digest(encode(self.request)),"monitor":self.peer,
                    "closed_backend":7,"absent":True}
        with patch.object(d,"_recv",side_effect=final):
            self.assertTrue(self.client.finish()["absent"])
        self.assertTrue(self.client.invalid)

    def test_finish_rejects_false_absence(self):
        def final(*_):
            return {"request":ops.digest(encode(self.request)),"monitor":self.peer,
                    "closed_backend":7,"absent":False}
        with patch.object(d,"_recv",side_effect=final):
            with self.assertRaisesRegex(tx.Hold,"FINAL_RECEIPT"):self.client.finish()


class EvidenceScope(TestCase):
    def test_sorted_json_roles_still_fixed_order(self):
        x=old.Checker();x.setUp()
        x.review=json.loads(json.dumps(x.review,sort_keys=True))
        opened=[]
        def service(role,end):
            opened.append(role);return x.service(role,end)
        with checker._sessions(x.review,x.end,x.admin_open,service,x.admin_observer):
            pass
        self.assertEqual(opened,list(checker.ROLES))

    def test_commit_monitor_must_match_recorded_ledger(self):
        x=r2.CommitWitness();x.setUp()
        with self.assertRaises(tx.Hold):
            trace.verify_commit_observation(x.observation,x.candidate,x.intent,x.proof,
                                             x.review,monitor_pid=10)
        trace.verify_commit_observation(x.observation,x.candidate,x.intent,x.proof,
                                         x.review,monitor_pid=9)

    def test_validation_prearm_not_production_scope(self):
        with self.assertRaisesRegex(tx.Hold,"VALIDATION_PREARM_SCOPE"):
            trace._validation_prearm({"purpose":"production","catalog_scope":"production"},
                                      {"approval":None},HEX)

    def test_production_approval_never_validation_binding(self):
        with self.assertRaisesRegex(tx.Hold,"VALIDATION_RECORD_SCOPE"):
            trace.validation_binding({"approval":HEX},{},b"")

    def test_prior_pending_reservation_blocks_new_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            prior=Path(tmp)/("run-"+HEX);prior.mkdir()
            (prior/"validation-hold.json").write_text("{}")
            with self.assertRaisesRegex(tx.Hold,"PRIOR_UNRESOLVED"):
                validation._prior_complete(prior)

    def test_fixed_lab_paths_and_gates_off(self):
        self.assertFalse(validation.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertEqual(validation.PROVIDER.name,"md08_f5n_r4g_lab.py")
        with self.assertRaisesRegex(tx.Hold,"CONCRETE_PATH_NOT_READY"):
            lab.build(None,None,{},None)

    def test_mutating_acl_constructor_off_before_any_io(self):
        with self.assertRaisesRegex(tx.Hold,"ACL_SCOPE"):
            lab.ACLProgram(None,{}, {},Mock(),Mock())


class PhaseClose(TestCase):
    def setUp(self):
        self.channels={p:Mock() for p in ready.PHASES}
        self.queues={p:[{"op":"ready","binding":HEX,"phase":p} for _ in range(2)]
                     for p in ready.PHASES}
        self.lookup={s:p for p,s in self.channels.items()}
        for p,s in self.channels.items():
            s.recv.side_effect=lambda *a,p=p: b"x" if self.queues[p] else b""
        self.scoped=Mock(return_value=HEX)

    def append(self,phase,*ops_):
        for op in ops_:
            self.queues[phase].append({"op":op,"phase":phase,"request":HEX,
                       "expires":time.time()+4,"mono_end":time.monotonic()+4})

    def run_channels(self,send=None):
        # Deliver all four ready frames before dispatching any work.
        def select_(sockets,*args):
            with_ready=[s for s in sockets if self.queues[self.lookup[s]]
                       and self.queues[self.lookup[s]][0]["op"]=="ready"]
            with_frame=[s for s in sockets if self.queues[self.lookup[s]]]
            return ((with_ready or with_frame or sockets)[:1],[],[])
        def recv(s,left):
            left();return self.queues[self.lookup[s]].pop(0)
        with patch("select.select",side_effect=select_),patch.object(ready,"peer",return_value=99),\
             patch.object(d,"_recv",side_effect=recv),patch.object(d,"_send",side_effect=send):
            ready.serve_channels(self.channels,HEX,Mock(),Mock(),
                   remaining=lambda:4,run=Mock(),catalog=Mock(),run_scoped=self.scoped)

    def test_completed_forward_and_unused_inverse_clean_eof(self):
        self.append("forward","authorize","phase","catalog")
        self.run_channels()
        self.assertEqual(self.scoped.call_count,3)

    def test_incomplete_stream_close_fails_both(self):
        self.append("forward","authorize","phase")
        with self.assertRaisesRegex(tx.Hold,"INCOMPLETE_CLOSE"):self.run_channels()
        for s in self.channels.values():s.close.assert_called_once()

    def test_unsafe_ledger_failure_blocks_inverse(self):
        self.append("forward","authorize")
        self.append("inverse","authorize","phase","catalog")
        self.scoped.side_effect=sessions.UnsafeSessions(tx.Hold("FSYNC"))
        with self.assertRaises(sessions.UnsafeSessions):self.run_channels()
        self.scoped.assert_called_once()

    def test_proven_failure_allows_inverse(self):
        self.append("forward","authorize")
        self.append("inverse","authorize","phase","catalog")
        self.scoped.side_effect=[sessions.VerifiedWorkFailure(tx.Hold("SQL_TIMEOUT")),HEX,HEX,HEX]
        self.run_channels()
        self.assertEqual(self.scoped.call_count,4)

    def test_failed_ack_blocks_inverse(self):
        self.append("forward","authorize")
        self.append("inverse","authorize","phase","catalog")
        def send(sock,value,left):
            if "receipt" in value:raise TimeoutError
        with self.assertRaises(TimeoutError):self.run_channels(send)
        self.scoped.assert_called_once()
