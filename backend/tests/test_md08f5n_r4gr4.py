"""Offline fault injection only. No Docker, network peer, PG or root publication."""
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_ready as ready, md08_f5n_deadline as d
from app import md08_f5n_r4g_terminal as terminal, md08_f5n_r4g_connect as connect
from app import md08_f5n_r4g_trace as trace, md08_f5n_r4g_validation as v
from app import md08_f5n_r4g_archive as archive, md08_f5n_r4g_lab as lab
from app import md08_f5n_transition as n, md08_f5n_prearm as p
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app.md08_f5d_evidence import encode
import test_md08f5n_r4gr3 as r3

HEX="a"*64


class TerminalProtocol(TestCase):
    def setUp(self):
        self.base=r3.PhaseClose()
        self.base.setUp()
        self.final=Mock(return_value=HEX)

    def run_protocol(self,send=None):
        b=self.base
        def choose(sockets,*args):
            with_ready=[s for s in sockets if b.queues[b.lookup[s]]
                        and b.queues[b.lookup[s]][0]["op"]=="ready"]
            with_frame=[s for s in sockets if b.queues[b.lookup[s]]]
            return ((with_ready or with_frame or sockets)[:1],[],[])
        def recv(s,left):
            left();return b.queues[b.lookup[s]].pop(0)
        with patch("select.select",side_effect=choose),patch.object(ready,"peer",return_value=99),             patch.object(d,"_recv",side_effect=recv),patch.object(d,"_send",side_effect=send):
            return ready.serve_channels(b.channels,HEX,Mock(),Mock(),remaining=lambda:4,
                run=Mock(),catalog=Mock(),run_scoped=b.scoped,finalize=self.final)

    def test_forward_terminal_ack(self):
        self.base.append("forward","authorize","phase","catalog","finalize")
        self.assertEqual(self.run_protocol(),HEX)
        self.final.assert_called_once()
        self.assertEqual(self.final.call_args.args[:3],("forward",HEX,99))

    def test_no_catalog_no_terminal(self):
        self.base.append("forward","authorize","phase","finalize")
        with self.assertRaisesRegex(tx.Hold,"TERMINAL_UNVERIFIED"):self.run_protocol()
        self.final.assert_not_called()

    def test_eof_not_ack(self):
        self.base.append("forward","authorize","phase","catalog")
        with self.assertRaises(tx.Hold):self.run_protocol()
        self.final.assert_not_called()

    def test_local_forward_failure_inverse_terminal(self):
        self.base.append("forward","authorize","phase")
        self.base.append("inverse","authorize","phase","catalog","finalize")
        self.assertEqual(self.run_protocol(),HEX)
        self.assertEqual(self.final.call_args.args[0],"inverse")

    def test_terminal_callback_failure_never_ack(self):
        self.base.append("forward","authorize","phase","catalog","finalize")
        self.final.side_effect=tx.Hold("WITNESS_MISSING")
        with self.assertRaisesRegex(tx.Hold,"WITNESS_MISSING"):self.run_protocol()

    def test_terminal_ack_loss_no_retry(self):
        self.base.append("forward","authorize","phase","catalog","finalize")
        def send(sock,value,left):
            if value.get("op")=="finalize":raise TimeoutError
        with self.assertRaises(TimeoutError):self.run_protocol(send)
        self.final.assert_called_once()

    def test_forward_finalize_forbidden_after_inverse_authorized(self):
        self.base.append("forward","authorize","phase","catalog")
        self.base.append("inverse","authorize","phase","catalog","finalize")
        self.assertEqual(self.run_protocol(),HEX)
        self.assertEqual(self.final.call_args.args[0],"inverse")


class TerminalReceipt(TestCase):
    def setUp(self):
        self.wall,self.mono=time.time(),time.monotonic()
        self.common={"wall_end":self.wall+5,"monotonic_end":self.mono+5}
        budget=SimpleNamespace(final_wall_end=self.wall+4,final_mono_end=self.mono+4)
        self.value=terminal.intent(HEX,"forward",self.common,
            n.Outcome("PASS_DB_TRANSITION_ONLY","POSTCHECK","NONE","NOT_REQUIRED"),budget,HEX)
        self.request={"op":"finish","arg":7,"run":HEX,"cluster":"123","generation":HEX,
                      "nonce":HEX,"expires":self.wall+2,"mono_end":self.mono+2}
        self.witness={"request":ops.digest(encode(self.request)),"run":HEX,"cluster":"123",
                "generation":HEX,"monitor_pid":7,"witness_pid":8,"witness_born":self.wall-20,
                "monitor_started":self.wall-10,"observed":self.wall+.1,"observed_mono":self.mono+.1,
                "witness_pin":HEX,"witness_process":{"pid":10,"start":"100","boot":"12345678-1234-1234-1234-123456789abc"},"absent":True,
                "scope":"PREEXISTING_INDEPENDENT_SESSION"}
        self.receipt={"purpose":terminal.PURPOSE,"run":HEX,"phase":"forward",
                "intent_sha":ops.digest(encode(self.value)),"monitor":{"request":self.witness["request"],
                "closed_backend":7,"absent":True,"monitor":{"pid":9,"start":"200","boot":"12345678-1234-1234-1234-123456789abc"},"witness":self.witness,
                "finish_request":self.request},"observed":self.wall+.2,"observed_mono":self.mono+.2,
                "production_admission":"HOLD"}

    def check(self):
        terminal.validate_intent(self.value,HEX,"forward",self.common,now=self.wall,mono=self.mono,
                                 expires=self.wall+3,mono_end=self.mono+3)
        return terminal.verify_receipt(self.receipt,self.value,7,now=self.wall+.3,mono=self.mono+.3)

    def test_complete_bound_receipt(self):self.assertTrue(ops.hex64(self.check()))

    def test_common_rebinding_rejected(self):
        self.common["wall_end"]+=1
        with self.assertRaisesRegex(tx.Hold,"TERMINAL_BINDING"):self.check()

    def test_late_receipt_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"TERMINAL_LATE"):
            terminal.verify_receipt(self.receipt,self.value,7,now=self.wall+4,mono=self.mono+.3)

    def test_mismatched_monitor_pid_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"TERMINAL_MONITOR"):
            terminal.verify_receipt(self.receipt,self.value,9,now=self.wall+.3,mono=self.mono+.3)

    def test_missing_raw_monitor_request_rejected(self):
        del self.receipt["monitor"]["finish_request"]
        with self.assertRaisesRegex(tx.Hold,"TERMINAL_MONITOR"):self.check()

    def test_witness_newly_connected_rejected(self):
        self.witness["witness_born"]=self.wall
        with self.assertRaisesRegex(tx.Hold,"WITNESS_RECEIPT"):self.check()

    def test_same_pid_witness_rejected(self):
        self.witness["witness_pid"]=7
        with self.assertRaisesRegex(tx.Hold,"WITNESS_RECEIPT"):self.check()

    def test_wrong_generation_rejected(self):
        self.witness["generation"]="b"*64
        with self.assertRaisesRegex(tx.Hold,"WITNESS_RECEIPT"):self.check()

    def test_monitor_request_digest_drift(self):
        self.request["nonce"]="b"*64
        with self.assertRaisesRegex(tx.Hold,"TERMINAL_MONITOR_REQUEST"):self.check()

    def test_unknown_inverse_does_not_qualify(self):
        self.value["phase"]="inverse"
        self.value["outcome"]={"status":"HOLD","stage":"FORWARD","code":"TIMEOUT","inverse":"HOLD_X"}
        with self.assertRaisesRegex(tx.Hold,"TERMINAL_OUTCOME"):
            terminal.validate_intent(self.value,HEX,"inverse",self.common,now=self.wall,mono=self.mono,
                                    expires=self.wall+3,mono_end=self.mono+3)


class IndependentArchive(TestCase):
    def test_closure_re_reads_actual_archive(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(v,"ROOT",Path(tmp)):
            prior=Path(tmp)/("run-"+HEX);prior.mkdir()
            def write(path,value):path.write_bytes(encode(value));path.chmod(0o600)
            source="b"*64
            capture={"manifest_sha":source}
            complete={"purpose":v.PURPOSE,"run":HEX,"capture_sha":ops.digest(encode(capture)),"production_admission":"HOLD"}
            reservation={"purpose":v.PURPOSE,"run":HEX,"source":source}
            closure={"purpose":"F5N_R4G_INDEPENDENT_CLOSURE_V1","run":HEX,
                "complete_sha":ops.digest(encode(complete)),"archive_sha":HEX,
                "worker_reaped":True,"owned_sessions_absent":True,"production_admission":"HOLD"}
            for name,val in (("validation-capture.json",capture),("validation-complete.json",complete),
                             ("validation-reservation.json",reservation)):write(prior/name,val)
            write(Path(tmp)/("reviewed-closure-"+HEX+".json"),closure)
            with patch.object(v.os,"geteuid",return_value=0),patch.object(v.site,"_root_pin",return_value=ops.digest(encode(closure))),                 patch.object(v,"_read",side_effect=lambda path,cap:path.read_bytes()),                 patch.object(archive,"verify_prior_archive",side_effect=tx.Hold("R4G_PRIOR_ARCHIVE_DRIFT")) as verify:
                with self.assertRaisesRegex(tx.Hold,"PRIOR_ARCHIVE_DRIFT"):v._prior_complete(prior)
                verify.assert_called_once_with(HEX,HEX,encode(complete),encode(capture),encode(reservation))

    def test_prior_archive_wrong_actual_pin(self):
        reviewed={}
        with patch.object(archive,"_input",return_value=(reviewed,HEX)),             patch.object(archive,"_sources",return_value=({}, {},HEX)),             patch.object(trace,"_read_complete_archive",return_value=({},"b"*64)):
            with self.assertRaisesRegex(tx.Hold,"PRIOR_ARCHIVE_DRIFT"):
                archive.verify_prior_archive(HEX,HEX,b"x",b"x",b"x")

    def test_worker_cannot_supply_independent_proof(self):
        reviewed={"source_sha":HEX,"independent_sha":HEX}
        with patch.object(trace,"_read_complete_archive",side_effect=[
            ({"fault.json":b"x"},HEX),({"fault.json":b"x"},HEX)]):
            with self.assertRaisesRegex(tx.Hold,"INDEPENDENT_PIN"):archive._sources(HEX,reviewed)

    def test_archive_not_under_user_home(self):
        self.assertTrue(archive.archive_path(HEX).is_relative_to(v.ROOT))
        with self.assertRaises(tx.Hold):archive.archive_path("../other")

    def test_archive_off_when_operating_enabled(self):
        with patch.object(d,"LIVE_ENABLED",True),patch.object(archive.os,"geteuid",return_value=0),             patch.object(archive,"_input") as read:
            with self.assertRaisesRegex(tx.Hold,"ARCHIVE_SCOPE"):archive._publish(HEX,Mock())
            read.assert_not_called()


class IsolatedBinding(TestCase):
    def test_post_refresh_digest_distinct_from_reservation(self):
        review={"approval":None,"projection":"b"*64}
        document={"review_sha":HEX,"projection":"b"*64,"md06_generation":"g",
                  "md06_observation":"time","md06_refresh_receipt":HEX}
        a=trace.validation_binding(review,document,b"proof")
        b=trace.validation_binding({**review,"projection":"c"*64},document,b"proof")
        self.assertEqual(a["review"],HEX)
        self.assertNotEqual(a["timing"],b["timing"])

    def test_source_context_gate_off(self):
        with self.assertRaisesRegex(tx.Hold,"SOURCE_CONTEXT_OFF"):
            with connect.source_context({}, "relay", "127.0.0.2", time.monotonic()+3):pass

    def test_monitor_entry_off(self):
        with self.assertRaisesRegex(tx.Hold,"MONITOR_OFF"):connect.serve_concrete_monitor(HEX,Mock())

    def test_lab_gate_still_off(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
        self.assertFalse(tx.TRANSITION_ENABLED)
        self.assertFalse(ops.ENABLED)

    def test_initial_material_drift_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"INITIAL_STATE_PIN"):
            lab.verify_initial_binding({}, {}, {}, {})

    def test_prior_commit_observation_retains_raw_content(self):
        program=object.__new__(lab.ACLProgram)
        program.intent={"xid":"123"};program.ready={"intent":HEX}
        program.commit_observation=None
        program.manifest={"run":HEX}
        program.guard=Mock();program._matches=Mock(return_value=True);program._write=Mock()
        observation={"status":"committed","xid":"123"}
        from app.md08_f5n_r4g_observer import CommitObserver
        observer=CommitObserver(program.manifest)
        with patch.object(observer,"capture",return_value=observation),patch.object(observer,"matches",return_value=True):
            self.assertEqual(program.capture_commit(observer,HEX),observation)
        program._write.assert_not_called()
        with self.assertRaisesRegex(tx.Hold,"INVERSE_OWNERSHIP"):program.capture_commit(observer,HEX)
