"""R4: offline fault injection for end-to-end caps, root recheck and source pairing."""
import copy
import fcntl
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_deadline as d, md08_f5n_authority as a
from app import md08_f5n_measured as m, md08_f5n_ready as r
from app import md08_f5n_transition as n, md08_f5n_prearm as p
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_md06_ops_refresh as link
from app.md08_f5d_evidence import encode
import test_md08f5n_r4er3 as prior


class ParentChildDeadlineTests(TestCase):
    def setUp(self):
        self.wall=1000.
        self.mono=100.
        self.addCleanup(patch.stopall)
        patch.object(d.time,"time",side_effect=lambda:self.wall).start()
        patch.object(d.time,"monotonic",side_effect=lambda:self.mono).start()

    def capture(self,session,op):
        with patch.object(d,"_send") as send,patch.object(d,"_recv",return_value={"rows":[]}):
            session.call({"op":op})
            return send.call_args.args[1]

    def envelope(self,op,*,phase=None,transaction=None,request=None):
        return {"request":{"op":op},"phase_end":phase or [1023,123],
                "transaction_end":transaction,"request_end":request or [1005,105]}

    def test_reproduced_short_transaction_cap_transmitted(self):
        sess=d.Session(Mock(),Mock(),lambda:19.,bind_deadline=True)
        sess.tx_end=100.25;sess.tx_wall_end=1000.25
        frame=self.capture(sess,"commit")
        self.assertEqual(frame["request_end"],[1000.25,100.25])
        self.assertEqual(frame["transaction_end"],[1000.25,100.25])
        self.assertEqual(frame["phase_end"],[1019,119])

    def test_parent_request_never_exceeds_five_seconds(self):
        frame=self.capture(d.Session(Mock(),Mock(),lambda:19.,bind_deadline=True),"ready")
        self.assertEqual(frame["request_end"],[1005,105])

    def test_parent_wall_transaction_tighter_than_mono(self):
        sess=d.Session(Mock(),Mock(),lambda:19.,bind_deadline=True)
        sess.tx_wall_end=1000.3;sess.tx_end=104.
        self.assertEqual(self.capture(sess,"commit")["request_end"],[1000.3,104.])

    def test_parent_phase_tighter_than_request(self):
        frame=self.capture(d.Session(Mock(),Mock(),lambda:1.2,bind_deadline=True),"ready")
        self.assertEqual(frame["request_end"],[1001.2,101.2])

    def test_parent_expiry_prevents_send(self):
        sess=d.Session(Mock(),Mock(),lambda:19.,bind_deadline=True)
        sess.tx_wall_end=999.;sess.tx_end=102.
        with patch.object(d,"_send") as send,self.assertRaises(tx.Hold):sess.call({"op":"commit"})
        send.assert_not_called()

    def test_child_rejects_legacy_phase_only_envelope(self):
        child=d.ChildDeadline([1023,123])
        with self.assertRaisesRegex(tx.Hold,"DB_R3_CHILD_ENVELOPE"):
            child.receive({"request":{"op":"ready"},"wall_end":1019,"mono_end":119})

    def test_child_retains_transaction_cap_across_requests(self):
        child=d.ChildDeadline([1023,123])
        req=child.receive(self.envelope("begin",transaction=[1008,108]))
        child.finish(req)
        self.wall+=4;self.mono+=4
        req=child.receive(self.envelope("execute",transaction=[1050,150],request=[1040,140]))
        self.assertEqual(child.transaction_end,[1008,108])
        self.assertEqual(child.request_end,[1009,109])
        self.assertEqual(child.remaining(),4)

    def test_child_new_request_does_not_reuse_old_short_request(self):
        child=d.ChildDeadline([1023,123])
        req=child.receive(self.envelope("ready",request=[1000.2,100.2]))
        child.finish(req)
        self.wall+=1;self.mono+=1
        child.receive(self.envelope("ready",phase=[1100,200],request=[1006,106]))
        self.assertEqual(child.remaining(),5)
        self.assertEqual(child.phase_end,[1023,123])

    def test_child_transaction_cannot_be_omitted(self):
        child=d.ChildDeadline([1023,123])
        req=child.receive(self.envelope("begin",transaction=[1008,108]));child.finish(req)
        with self.assertRaisesRegex(tx.Hold,"DB_R4_CHILD_TX_STATE"):
            child.receive(self.envelope("execute"))

    def test_child_same_request_cannot_be_replaced_before_finish(self):
        child=d.ChildDeadline([1023,123])
        child.receive(self.envelope("ready"))
        with self.assertRaises(tx.Hold):child.receive(self.envelope("ready"))

    def test_child_late_commit_cannot_clear_transaction(self):
        child=d.ChildDeadline([1023,123])
        req=child.receive(self.envelope("begin",transaction=[1008,108]));child.finish(req)
        self.wall+=7;self.mono+=7
        req=child.receive(self.envelope("commit",transaction=[1008,108],request=[1012,112]))
        self.wall+=1;self.mono+=1
        with self.assertRaises(tx.Hold):child.finish(req)
        self.assertIsNotNone(child.transaction_end)

    def test_child_acknowledged_commit_clears_only_transaction(self):
        child=d.ChildDeadline([1023,123])
        req=child.receive(self.envelope("begin",transaction=[1008,108]));child.finish(req)
        req=child.receive(self.envelope("commit",transaction=[1008,108]));child.finish(req)
        self.assertIsNone(child.transaction_end)
        self.assertIsNone(child.request_end)
        self.assertEqual(child.phase_end,[1023,123])

    def test_child_own_clock_clamps_far_future_transaction(self):
        child=d.ChildDeadline([1023,123])
        child.receive(self.envelope("begin",transaction=[1100,200],request=[1100,200]))
        self.assertEqual(child.transaction_end,[1008,108])
        self.assertEqual(child.request_end,[1005,105])

    def test_child_expired_wall_or_mono_no_dispatch(self):
        for cap in ([1000,105],[1005,100]):
            with self.subTest(cap=cap),self.assertRaises(tx.Hold):
                d.ChildDeadline([1023,123]).receive(self.envelope("ready",request=cap))


class MutationDispatchTests(TestCase):
    def test_shortened_timeout_and_guard_before_exact_sql(self):
        db=Mock();db.execute.return_value.fetchone.side_effect=[("1s",),(1000,"ms"),(1000,"ms")];guard=Mock();final=Mock()
        d.bounded_mutation(db,"COMMIT",None,lambda:2.,guard,in_tx=True,initial_timeout=100,before_dispatch=final)
        self.assertEqual(db.execute.call_args_list[0].args,
            ("SELECT pg_catalog.set_config('statement_timeout', %s, %s)",("1000ms",True)))
        self.assertEqual(db.execute.call_args_list[1].args,("SELECT setting::int, unit FROM pg_catalog.pg_settings WHERE name='statement_timeout'",))
        self.assertEqual(db.execute.call_args_list[-1].args,("COMMIT",None))
        self.assertGreaterEqual(guard.call_count,2);final.assert_called_once()

    def test_no_mutation_if_setup_or_final_guard_consumes_remaining(self):
        db=Mock();db.execute.return_value.fetchone.return_value=("1s",);guard=Mock()
        with self.assertRaisesRegex(tx.Hold,"DB_R4_SQL_DISPATCH_DEADLINE"):
            d.bounded_mutation(db,"COMMIT",None,Mock(side_effect=[2.,2.,.9]),guard,in_tx=True,initial_timeout=100)
        self.assertEqual(db.execute.call_count,1)

    def test_final_ownership_drift_blocks_dispatch(self):
        db=Mock();db.execute.return_value.fetchone.side_effect=[("1s",),(1000,"ms"),(1000,"ms")];guard=Mock()
        with self.assertRaises(tx.Hold):
            d.bounded_mutation(db,"COMMIT",None,lambda:2.,guard,in_tx=True,initial_timeout=100,
                               before_dispatch=Mock(side_effect=tx.Hold("DRIFT")))
        self.assertEqual(db.execute.call_count,2)

    def test_root_pin_loss_after_timeout_setup_blocks_dispatch(self):
        db=Mock();db.execute.return_value.fetchone.side_effect=[("1s",),(1000,"ms"),(1000,"ms")];guard=Mock(side_effect=[None,None,tx.Hold("DB_R4_ROOT_PIN_DRIFT")])
        with self.assertRaises(tx.Hold):
            d.bounded_mutation(db,"SELECT pg_reload_conf()",None,lambda:2.,guard,in_tx=False,initial_timeout=100)
        self.assertEqual(db.execute.call_count,2)

    def test_timeout_readback_mismatch_blocks_dispatch(self):
        for row in (None,(5000,"ms"),(1000,"s"),(0,"ms")):
            with self.subTest(row=row):
                db=Mock();db.execute.return_value.fetchone.side_effect=[("1s",),row]
                with self.assertRaisesRegex(tx.Hold,"DB_R4_SQL_TIMEOUT_READBACK"):
                    d.bounded_mutation(db,"COMMIT",None,lambda:2.,Mock(),in_tx=True,initial_timeout=100)
                self.assertEqual(db.execute.call_count,2)

    def test_timeout_setting_failure_no_dispatch(self):
        db=Mock();db.execute.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            d.bounded_mutation(db,"COMMIT",None,lambda:2.,Mock(),in_tx=True,initial_timeout=100)
        self.assertEqual(db.execute.call_count,1)

    def test_impossible_short_request_no_sql_even_timeout_setup(self):
        db=Mock()
        with self.assertRaises(tx.Hold):
            d.bounded_mutation(db,"COMMIT",None,lambda:.04,Mock(),in_tx=True,initial_timeout=100)
        db.execute.assert_not_called()

    def test_timeout_never_exceeds_previous_server_limit(self):
        self.assertEqual(d.dispatch_timeout(lambda:80.),5000)


class RootRecheckTests(TestCase):
    def setUp(self):
        self.f=prior.RootWitnessIntegrationTests("test_exact_reserved_witness_and_kernel_locks")
        self.f.setUp();self.addCleanup(self.f.doCleanups)

    def confirm(self):
        return a.confirm(self.f.machine,os.getpid(),os.getpid(),"forward")

    def test_reproduced_kernel_lock_released_during_root_read(self):
        with n.existing_locks(self.f.locks) as held:
            witness,_=self.f.witness()
            def read(*_):
                fcntl.flock(held[0][1],fcntl.LOCK_UN)
                return witness,("synthetic",)
            with patch.object(a,"read_root",side_effect=read),self.assertRaises(tx.Hold):
                self.confirm()

    def test_root_pin_revoked_during_root_read(self):
        with n.existing_locks(self.f.locks):
            witness,_=self.f.witness()
            revoked=False
            def pin(path):
                if path==n.ANCHOR:return prior.PIN if revoked else prior.SHA
                return prior.SHA if path==r.REFRESH_ANCHOR else prior.PIN
            def read(*_):
                nonlocal revoked
                revoked=True
                return witness,("synthetic",)
            with patch.object(n.site,"_root_pin",side_effect=pin),patch.object(a,"read_root",side_effect=read):
                with self.assertRaisesRegex(tx.Hold,"DB_R4_ROOT_PIN_DRIFT"):self.confirm()

    def test_prearm_pin_drift_during_root_read(self):
        with n.existing_locks(self.f.locks):
            witness,_=self.f.witness()
            revoked=False
            def pin(path):
                return prior.SHA if path in (n.ANCHOR,r.REFRESH_ANCHOR) or (path==p.ANCHOR and revoked) else prior.PIN
            def read(*_):
                nonlocal revoked
                revoked=True
                return witness,("synthetic",)
            with patch.object(n.site,"_root_pin",side_effect=pin),patch.object(a,"read_root",side_effect=read):
                with self.assertRaisesRegex(tx.Hold,"DB_R4_ROOT_PIN_DRIFT"):self.confirm()

    def test_pending_record_appears_during_root_read(self):
        with n.existing_locks(self.f.locks):
            witness,_=self.f.witness()
            def read(*_):
                ops.once(self.f.machine.root/"pending.json",b"{}")
                return witness,("synthetic",)
            with patch.object(a,"read_root",side_effect=read),self.assertRaises(tx.Hold):
                self.confirm()

    def test_checker_identity_changed_during_root_read(self):
        with n.existing_locks(self.f.locks):
            witness,_=self.f.witness()
            real=a.process_identity
            changed=False
            def identity(pid):
                result=real(pid)
                if changed:result["start"]="changed"
                return result
            def read(*_):
                nonlocal changed
                changed=True
                return witness,("synthetic",)
            with patch.object(a,"process_identity",side_effect=identity),patch.object(a,"read_root",side_effect=read),self.assertRaises(tx.Hold):
                self.confirm()

    def test_elapsed_root_read_cannot_refresh_relative_deadline(self):
        clock=[100.]
        def read(*_):
            clock[0]+=1.1
            return {"valid":True},("synthetic",)
        with patch.object(a,"state",return_value=({"valid":True},1.)),patch.object(a,"read_root",side_effect=read),patch.object(a.time,"time",side_effect=lambda:clock[0]),patch.object(a.time,"monotonic",side_effect=lambda:clock[0]):
            with self.assertRaisesRegex(tx.Hold,"DB_R4_ROOT_WITNESS_DEADLINE"):self.confirm()


class OriginalEvidenceTests(TestCase):
    def setUp(self):
        self.f=prior.SourceTests()

    def timing(self):
        return self.f.timing_fixture()

    def test_reproduced_inconsistent_clocks_rejected(self):
        summary,source=self.timing()
        sample=next(x for x in source["samples"] if x["scenario"]=="forward_timeout_inverse_verified")
        sample["mono"]["forward_work_end"]=sample["mono"]["reserved"]+.1
        with self.assertRaisesRegex(tx.Hold,"DB_R4_TIMING_CLOCK_DRIFT"):self.f.check(summary,source)

    def test_cross_run_cutoff_cannot_be_pooled_even_with_small_skew(self):
        summary,source=self.timing()
        sample=next(x for x in source["samples"] if x["scenario"]=="forward_timeout_inverse_verified")
        other=copy.deepcopy(sample);other["run"]="9"*64
        sample["wall"]["forward_work_end"]=sample["wall"]["reserved"]+22.51
        sample["mono"]["forward_work_end"]=sample["mono"]["reserved"]+22.49
        other["wall"]["forward_work_end"]=other["wall"]["reserved"]+22.49
        other["mono"]["forward_work_end"]=other["mono"]["reserved"]+22.51
        source["samples"].append(other);summary["sample_count"]=len(source["samples"])
        with self.assertRaisesRegex(tx.Hold,"DB_R3_TIMING_COVERAGE"):self.f.check(summary,source)

    def test_realistic_small_clock_capture_skew_allowed_not_added_to_caps(self):
        summary,source=self.timing()
        for sample in source["samples"]:
            sample["wall"]["forward_work_end"]-=.02
        self.f.check(summary,source)

    def test_cumulative_clock_drift_rejected(self):
        summary,source=self.timing()
        sample=next(x for x in source["samples"] if x["scenario"]=="forward_verified")
        sample["wall"]["reserved"]+=.04
        sample["wall"]["forward_work_end"]+=.08
        with self.assertRaisesRegex(tx.Hold,"DB_R4_TIMING_CLOCK_DRIFT"):self.f.check(summary,source)

    def test_old_r3_original_source_not_accepted(self):
        summary,source=self.timing()
        source["purpose"]="F5N_R3_REAL_PATH_TIMELINES_V1"
        with self.assertRaises(tx.Hold):self.f.check(summary,source)

    def link_test(self,change,expected_pass=False):
        proof,source=self.f.refresh_fixture()
        value=json.loads(source["after"]["link_raw"]);change(value)
        source["after"]["link_raw"]=json.dumps(value)
        proof["source_receipt"]=ops.digest(encode(source))
        if expected_pass:m.refresh_source(encode(source),proof)
        else:
            with self.assertRaisesRegex(tx.Hold,"DB_R3_REFRESH_LINK_BYTES"):m.refresh_source(encode(source),proof)

    def test_reproduced_missing_link_written_at_rejected(self):
        self.link_test(lambda v:v.pop("written_at"))

    def test_link_non_string_written_at_rejected(self):
        self.link_test(lambda v:v.update(written_at=123))

    def test_link_naive_written_at_rejected(self):
        self.link_test(lambda v:v.update(written_at="2026-12-28T00:00:00"))

    def test_link_time_before_observation_rejected(self):
        self.link_test(lambda v:v.update(written_at="1970-01-01T00:00:00+00:00"))

    def test_shared_parser_and_live_reader_agree(self):
        _,source=self.f.refresh_fixture();raw=source["after"]["link_raw"].encode()
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);path=root/link.OPS_LINK_FILENAME
            ops.once(path,raw)
            self.assertEqual(link.parse_ops_link(raw),link.read_ops_link(root))
            value=json.loads(raw);value.pop("written_at")
            bad=json.dumps(value).encode()
            path.write_bytes(bad)
            for parser,arg in ((link.parse_ops_link,bad),(link.read_ops_link,root)):
                with self.assertRaisesRegex(link.OpsRefreshError,"MD08_C4A_OPS_LINK_INVALID"):parser(arg)

    def test_new_separate_root_anchor_locations(self):
        self.assertEqual(r.ANCHOR.name,"f5n-db-r6-timing.sha256")
        self.assertEqual(r.REFRESH_ANCHOR.name,"f5n-db-r6-refresh.sha256")
