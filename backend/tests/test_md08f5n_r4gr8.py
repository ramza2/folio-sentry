"""Offline R8 boundary tests. No database driver, Docker, host service or
approval/production call; real local socketpair/fork & private-file tests.
"""
import json
import os
from pathlib import Path
import socket
import tempfile
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d, md08_f5n_r4g_checker as check
from app import md08_f5n_r4g_validation as v, md08_f5n_r4g_observer as observer
from app import md08_f5n_r4g_supervisor as sup, md08_f5n_r4g_completion as completion
from app import md08_f5n_r4g_lab_peer as peers, md08_f5n_r4g_refresh as refresh
from app import md08_f5n_r4g_archive as archive, md08_f5n_r4g_sql as sql
from app import md08_f5n_transition as n
from app.md08_f5d_evidence import encode
from app.md08_f5n_authority import process_identity

RUN="a"*64
GEN="b"*64
BOOT="01234567-89ab-cdef-0123-456789abcdef"
MANIFEST={"run":RUN,"cluster":"123","scenario":"forward_verified"}
REVIEW={"approval":None,"cluster":"123","sql_generation":GEN}

def proc(pid):
    return {"pid":pid,"start":str(pid),"boot":BOOT}

class SourceAndPeer(TestCase):
    def test_fixed_ipc_paths(self):
        for role in ("monitor","witness","lifecycle","commit"):
            self.assertLess(len(os.fsencode(sup.socket_path(role))),108)
        for phase in ("forward","inverse"):
            for role in peers.ROLES:
                self.assertLess(len(os.fsencode(peers.phase_socket(phase,role))),108)
        self.assertNotEqual(peers.phase_socket("forward","backend"),peers.phase_socket("inverse","backend"))
        with self.assertRaises(tx.Hold):peers.phase_socket("forward","../other")
        with self.assertRaises(tx.Hold):sup.socket_path("../other")
    def test_default_off_before_read_or_refresh(self):
        with patch.object(refresh.v if hasattr(refresh,"v") else v,"_read") as read:
            with self.assertRaisesRegex(tx.Hold,"REFRESH_OFF"):
                with refresh.prepared(MANIFEST,datetime.now(timezone.utc),lambda:1.):pass
            read.assert_not_called()
        with patch.object(v,"_read") as read:
            with self.assertRaisesRegex(tx.Hold,"SUPERVISOR_OFF"):sup.Scope(MANIFEST,REVIEW,0,0)
            read.assert_not_called()
    def test_ledger_original_before_connect_and_no_replay(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)):
            from app.md08_f5n_r4g_sessions import Ledger
            root=Path(tmp)/("observer-ledgers-"+RUN);root.mkdir(mode=0o700)
            ledger=Ledger(root/("r4g-"+RUN+"-sessions-1"),RUN,"123","forward","phase")
            slot=ledger.intent("backend")
            original=peers.ledger_intent(MANIFEST,"forward","backend",1,slot)
            self.assertEqual(original[0],ledger.path)
            ledger.connected(slot,100)
            with self.assertRaisesRegex(tx.Hold,"LEDGER_INTENT"):peers.ledger_intent(MANIFEST,"forward","backend",1,slot)
    def test_wrong_phase_or_role_does_not_authorize(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)):
            from app.md08_f5n_r4g_sessions import Ledger
            root=Path(tmp)/("observer-ledgers-"+RUN);root.mkdir(mode=0o700)
            ledger=Ledger(root/("r4g-"+RUN+"-sessions-1"),RUN,"123","forward","phase")
            ledger.intent("backend")
            for phase,role in (("inverse","backend"),("forward","relay")):
                with self.assertRaisesRegex(tx.Hold,"LEDGER_INTENT"):
                    peers.ledger_intent(MANIFEST,phase,role,1,1)
            with self.assertRaises(tx.Hold):peers.ledger_intent(MANIFEST,"forward","backend",7,1)
    def test_legacy_preconnected_peer_never_dispatches(self):
        connection=Mock()
        with patch.object(peers,"_review",return_value=({},RUN)):
            with self.assertRaisesRegex(tx.Hold,"PRECONNECTED_PEER_DISABLED"):
                peers.serve_peer(None,MANIFEST,REVIEW,"backend",connection,0,0)
        connection.execute.assert_not_called()
        connection.close.assert_called_once()
    def facts(self):
        from app.md08_md06_observation_writer import TIMER_UNITS,SERVICE_UNITS,BACKUP_TIMER,BACKUP_SERVICE,SHOW_PROPERTIES
        clock=datetime.now(timezone.utc);due=int(clock.timestamp())+900
        manifest={**MANIFEST,"timer_checked":int(clock.timestamp()),"timer_due":due}
        units={}
        for name in (*TIMER_UNITS.values(),*SERVICE_UNITS.values(),BACKUP_TIMER,BACKUP_SERVICE):
            unit={k:"" for k in SHOW_PROPERTIES}
            unit.update(Id=name,ActiveState="active" if name.endswith(".timer") else "inactive",
                        SubState="waiting" if name.endswith(".timer") else "dead",
                        UnitFileState="enabled" if name.endswith(".timer") else "static")
            units[name]=unit
        material={"run":RUN,"manifest_sha":ops.digest(encode(manifest)),"checked":manifest["timer_checked"],
                  "due":due,"units":units,"production_admission":"HOLD"}
        return manifest,material,clock
    def test_timer_pin_and_idle_service_validation(self):
        manifest,material,clock=self.facts()
        with self.assertRaisesRegex(tx.Hold,"TIMER_MARGIN"):refresh.timer_facts(manifest,material,clock)
        f=SimpleNamespace(clarity="KNOWN",timer_active=True,service_active=False,
                          next_fire_at=datetime.fromtimestamp(material["due"],timezone.utc))
        with patch.object(refresh.obs,"observe_unit_pair",return_value=f),patch.object(refresh.obs,"observe_backup_guard",return_value=f):
            show=refresh.timer_facts(manifest,material,clock)
            self.assertEqual(show(next(iter(material["units"])))["ActiveState"],"active")
            material["units"][next(k for k in material["units"] if k.endswith(".service"))]["ActiveState"]="active"
            with self.assertRaisesRegex(tx.Hold,"TIMER_SERVICE"):refresh.timer_facts(manifest,material,clock)
    def test_short_timer_or_wrong_due(self):
        manifest,material,clock=self.facts()
        for delta in (100,901):
            f=SimpleNamespace(clarity="KNOWN",timer_active=True,service_active=False,
                              next_fire_at=datetime.fromtimestamp(manifest["timer_checked"]+delta,timezone.utc))
            with patch.object(refresh.obs,"observe_unit_pair",return_value=f),patch.object(refresh.obs,"observe_backup_guard",return_value=f):
                with self.assertRaisesRegex(tx.Hold,"TIMER_MARGIN"):refresh.timer_facts(manifest,material,clock)

class CommitOriginal(TestCase):
    def test_actual_original_and_same_bytes_replacement(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)):
            root=Path(tmp)/("run-"+RUN);root.mkdir(mode=0o700)
            intent={"review_sha":RUN,"phase":"acl-install","xid":"42"}
            ops.once(root/n.ACL_INTENT,encode(intent))
            first=observer.original_intent(MANIFEST,intent)
            with self.assertRaisesRegex(tx.Hold,"ORIGINAL_INTENT"):observer.original_intent(MANIFEST,{**intent,"xid":"43"})
            other=root/"replacement";ops.once(other,encode(intent));os.replace(other,root/n.ACL_INTENT)
            self.assertNotEqual(first,observer.original_intent(MANIFEST,intent))
    def test_missing_original_never_promoted(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)):
            root=Path(tmp)/("run-"+RUN);root.mkdir(mode=0o700)
            with self.assertRaises(FileNotFoundError):
                observer.original_intent(MANIFEST,{"review_sha":RUN,"phase":"acl-install"})

class Closure(TestCase):
    def run_child(self,mode):
        scope=Mock();end=time.monotonic()+2;wall=time.time()+2
        # Child owns result channel; separate runner wire. No PG session.
        req={"run":RUN,"arg":13,"op":"finish","cluster":"123","generation":GEN,
             "nonce":"c"*64,"expires":wall,"mono_end":end}
        def left():return check._remaining(end,wall)
        def work(channel):
            worker=process_identity(os.getpid())
            if mode=="wrong":worker={**worker,"pid":999}
            if mode=="missing":return
            d._send(channel,{"worker":worker,"finish":req},left)
            if mode=="nonzero":raise RuntimeError("injected")
            if mode=="sleep":time.sleep(5)
        result,child=sql.launch(work)
        self.addCleanup(result.close)
        self.addCleanup(lambda:(child.kill(),child.wait(1)))
        scope.monitor.return_value={"monitor":process_identity(child.pid),"backend_pid":13}
        scope.guard.side_effect=left
        runner,peer=socket.socketpair()
        self.addCleanup(runner.close);self.addCleanup(peer.close)
        with patch.object(sup,"finish_ack",return_value="observed") as ack:
            if mode=="ok":
                self.assertEqual(sup.finish_owned_monitor(scope,peer,child,result,time.time()-1,proc(12)),"observed")
                self.assertEqual(child.status,0);ack.assert_called_once()
            else:
                with self.assertRaises(Exception):sup.finish_owned_monitor(scope,peer,child,result,time.time()-1,proc(12))
                ack.assert_not_called()
    def test_actual_child_zero_then_ack(self):self.run_child("ok")
    def test_wrong_worker_no_ack(self):self.run_child("wrong")
    def test_missing_worker_result_no_ack(self):self.run_child("missing")
    def test_nonzero_worker_no_ack(self):self.run_child("nonzero")
    def test_timeout_worker_no_ack(self):self.run_child("sleep")
    def test_witness_precheck_failure_closes(self):
        db=Mock();db.closed=False
        def close():db.closed=True
        db.close.side_effect=close
        with patch.object(sup,"Scope",side_effect=tx.Hold("INJECTED_SCOPE")):
            with self.assertRaisesRegex(tx.Hold,"INJECTED_SCOPE"):sup.serve_witness(MANIFEST,REVIEW,None,db,0,0)
        db.close.assert_called_once()
    def test_witness_close_unknown_preserves_primary(self):
        db=Mock();db.closed=False;db.close.side_effect=OSError()
        with patch.object(sup,"Scope",side_effect=tx.Hold("INJECTED_SCOPE")):
            with self.assertRaises(check.CleanupHold) as error:sup.serve_witness(MANIFEST,REVIEW,None,db,0,0)
        self.assertEqual(error.exception.primary_code,"INJECTED_SCOPE")
        self.assertEqual(error.exception.cleanup_codes,("WITNESS_CLOSE_UNKNOWN",))
    def test_monitor_guard_failure_closes_existing_connection(self):
        db=Mock();db.closed=False
        def close():db.closed=True
        db.close.side_effect=close
        with patch.object(sup,"Scope",side_effect=tx.Hold("INJECTED_SCOPE")):
            with self.assertRaisesRegex(tx.Hold,"INJECTED_SCOPE"):sup.monitor_worker(MANIFEST,REVIEW,None,None,db,0,0)
        db.close.assert_called_once()

class CompletionPublication(TestCase):
    def run_case(self,fault):
        with tempfile.TemporaryDirectory() as tmp,patch.object(v,"ROOT",Path(tmp)):
            root=Path(tmp)/("run-"+RUN);root.mkdir(mode=0o700)
            independent=Path(tmp)/("observer-"+RUN);independent.mkdir(mode=0o700)
            ops.once(root/"capture.json",b"capture")
            ops.once(independent/"terminal.root-receipt",b"receipt")
            scan=archive.trace._read_complete_archive
            def actual(path,uid):return scan(path,os.geteuid())
            once=ops.once
            def write(path,data):
                once(path,data)
                if fault=="observer":(independent/"terminal.root-receipt").write_bytes(b"changed")
                if fault=="inode":
                    new=root/"other";once(new,b"capture");os.replace(new,root/"capture.json")
            with patch.object(archive.trace,"_read_complete_archive",side_effect=actual), \
                 patch("app.md08_f5n_r4g_machine.require_live_session_originals",return_value={"run":RUN}), \
                 patch.object(archive,"verify_precompletion",return_value={"run":RUN}), \
                 patch.object(archive,"_combine",return_value={}), \
                 patch.object(archive.trace,"_audit_validation_records",return_value={"run":RUN}), \
                 patch.object(ops,"once",side_effect=write):
                if fault:
                    with self.assertRaisesRegex(tx.Hold,"COMPLETION_DRIFT"):
                        archive.publish_verified_completion(RUN,root,b"complete",REVIEW,{}, {},lambda:1.)
                else:
                    self.assertEqual(archive.publish_verified_completion(RUN,root,b"complete",REVIEW,{}, {},lambda:1.),
                                     {"run":RUN})
            # A failed post-publication review retains the bytes for HOLD;
            # the outer reservation records the HOLD (existing R7 test).
            self.assertEqual((root/"validation-complete.json").read_bytes(),b"complete")
    def test_coherent_publication(self):self.run_case(None)
    def test_post_publication_observer_drift(self):self.run_case("observer")
    def test_post_publication_same_bytes_inode_replacement(self):self.run_case("inode")
