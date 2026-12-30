"""R11 parent ownership and bootstrap failure coverage; no actual PG17."""
import os
import socket
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_f5n_deadline as d
from app import md08_f5n_r4g_reap as reap, md08_f5n_r4g_sql as sql
from app import md08_f5n_r4g_supervisor as sup, md08_f5n_r4g_validation as v
from app import md08_f5n_r4g_handoff as handoff, md08_f5n_r4g_lab as lab
from app import md08_f5n_r4g_checker as check, md08_f5n_r4g_connect as connect
from app.md08_f5n_authority import process_identity
from app.md08_f5d_evidence import encode

RUN="1"*64

def blocked(_):
    time.sleep(30)

def ends():
    return time.time()+3,time.monotonic()+3


class ParentOwnership(TestCase):
    def test_invalid_pid_never_waitpid_or_signal(self):
        with patch.object(sql.os,"waitpid") as wait,patch.object(sql.os,"kill") as kill:
            for pid in (0,-1,-9,True,"2"):
                with self.subTest(pid=pid),self.assertRaisesRegex(tx.Hold,"CHILD_PID"):
                    sql.Child(pid)
            wait.assert_not_called();kill.assert_not_called()

    def test_fork_inherited_handle_cannot_be_used(self):
        owner=reap.ParentExecution(*ends())
        with self.assertRaisesRegex(tx.Hold,"INJECTED_PARENT_FAILURE"):
            with owner:
                a,child=owner.launch("worker",blocked)
                def attempt(channel):
                    try:child.kill()
                    except tx.Hold as exc:
                        d._send(channel,{"code":str(exc)},lambda:1)
                b,other=owner.launch("unrelated",attempt)
                self.assertEqual(d._recv(b,owner.guard),{"code":"R4G_R11_CHILD_OWNER"})
                self.assertEqual(other.wait(owner.guard()),0)
                self.assertIsNone(child.poll())
                raise tx.Hold("INJECTED_PARENT_FAILURE")
        self.assertLess(child.status,0);self.assertEqual(other.status,0)

    def test_partial_launch_failure_reaps_acquired_roles(self):
        owner=reap.ParentExecution(*ends())
        with self.assertRaisesRegex(RuntimeError,"SECOND_FORK_FAILED"):
            with owner:
                a,child=owner.launch("runner",blocked)
                with patch.object(sql,"launch",side_effect=RuntimeError("SECOND_FORK_FAILED")):
                    owner.launch("monitor",blocked)
        self.assertLess(child.status,0)
        self.assertEqual(a.fileno(),-1)

    def test_parent_success_requires_all_reaped_normally(self):
        owner=reap.ParentExecution(*ends())
        with owner:
            a,child=owner.launch("runner",lambda _:None)
            b,witness=owner.launch("witness",lambda _:None)
            self.assertEqual(child.wait(owner.guard()),0)
            self.assertEqual(witness.wait(owner.guard()),0)
        self.assertEqual(a.fileno(),-1);self.assertEqual(b.fileno(),-1)

    def test_parent_success_without_normal_reap_is_hold(self):
        owner=reap.ParentExecution(*ends())
        with self.assertRaisesRegex(tx.Hold,"ACTOR_CLOSURE"):
            with owner:
                a,child=owner.launch("runner",blocked)
        self.assertLess(child.status,0);self.assertEqual(a.fileno(),-1)

    def test_duplicate_role_is_replay_and_reaps_first(self):
        owner=reap.ParentExecution(*ends())
        with self.assertRaisesRegex(tx.Hold,"ROLE_REPLAY"):
            with owner:
                a,child=owner.launch("monitor",blocked)
                owner.launch("monitor",blocked)
        self.assertLess(child.status,0);self.assertEqual(a.fileno(),-1)

    def test_invalid_mapping_blocks_operation_before_yield(self):
        hit=[]
        with self.assertRaisesRegex(tx.Hold,"RECOVERY_SCOPE"):
            with reap.owned_children({"role":object()},*ends()):
                hit.append(True)
        self.assertEqual(hit,[])

    def test_expired_owner_does_not_launch(self):
        owner=reap.ParentExecution(time.time()-1,time.monotonic()-1)
        with patch.object(sql,"launch") as spawn:
            with self.assertRaisesRegex(tx.Hold,"PARENT_DEADLINE"):
                with owner:pass
            spawn.assert_not_called()

    def test_scope_failure_reaps_monitor_before_any_peer_io(self):
        channel,worker=sql.launch(blocked)
        a,b=socket.socketpair()
        self.addCleanup(channel.close);self.addCleanup(b.close)
        wall,mono=ends()
        with patch.object(sup,"Scope",side_effect=tx.Hold("BAD_SCOPE")):
            with self.assertRaisesRegex(tx.Hold,"BAD_SCOPE"):
                sup.supervise_monitor({}, {}, channel,worker,a,time.time(),mono,wall)
        self.assertLess(worker.status,0)
        self.assertEqual(a.fileno(),-1)

    def test_lifecycle_scope_failure_reaps_both_roles(self):
        a,monitor=sql.launch(blocked); b,witness=sql.launch(blocked)
        self.addCleanup(a.close);self.addCleanup(b.close)
        wall,mono=ends()
        with patch.object(sup,"Scope",side_effect=tx.Hold("BAD_SCOPE")):
            with self.assertRaisesRegex(tx.Hold,"BAD_SCOPE"):
                sup.LifecycleOwner.run_owned({}, {}, {"monitor":monitor,"witness":witness},
                                           None,None,{},None,mono,wall)
        self.assertLess(monitor.status,0);self.assertLess(witness.status,0)

    def test_launch_handoff_off_reaps_all_three_roles(self):
        owner=reap.ParentExecution(*ends())
        with self.assertRaisesRegex(tx.Hold,"HANDOFF_OFF"):
            with owner:
                for role in ("runner","monitor","witness"):owner.launch(role,blocked)
                handoff.seal_and_serve(owner,{}, {}, {}, {},{},1,2,{},b"",None,None)
        self.assertTrue(all(c.status<0 for c in owner.children.values()))

    def test_handoff_failure_closes_independent_admin_and_reaps_all(self):
        from contextlib import contextmanager
        state=[]
        @contextmanager
        def admin(*args):
            state.append("open")
            try:yield object(),{},lambda:1,1
            finally:state.append("close")
        owner=reap.ParentExecution(*ends())
        with self.assertRaisesRegex(tx.Hold,"SEAL_FAILED"):
            with owner:
                for role in ("runner","monitor","witness"):owner.launch(role,blocked)
                with patch.object(v,"LAB_EXECUTION_READY",True),patch.object(v,"_read",return_value=b"manifest"), \
                     patch.object(v.site,"_root_pin",return_value=RUN),patch.object(v,"_guard_manifest"), \
                     patch.object(lab,"local_admin",admin),patch.object(handoff,"publish",side_effect=tx.Hold("SEAL_FAILED")), \
                     patch.object(sup,"LifecycleOwner") as lifecycle:
                    handoff.seal_and_serve(owner,{}, {}, {}, {},{},1,2,{},b"",None,None)
                lifecycle.assert_not_called()
        self.assertEqual(state,["open","close"])
        self.assertTrue(all(c.status<0 for c in owner.children.values()))

    def test_static_parent_pin_rejects_different_identity(self):
        parent=process_identity(os.getpid())
        m={"run":RUN,"initial_state_sha":"2"*64}
        value={"purpose":handoff.PURPOSE,"run":RUN,"manifest_sha":RUN,"parent":parent,
               "initial_state_sha":m["initial_state_sha"],"production_admission":"HOLD"}
        raw=encode(value)
        with patch.object(sup,"control_snapshot",return_value=(raw,ops.digest(raw),())):
            self.assertEqual(handoff.launch_authority(m,RUN,parent)[1][0],raw)
            with self.assertRaisesRegex(tx.Hold,"LAUNCH_AUTHORITY"):
                handoff.launch_authority(m,RUN,{**parent,"pid":parent["pid"]+1})

    def test_sql_bootstrap_failure_reaps_and_blocks_inverse(self):
        with tempfile.TemporaryDirectory() as root:
            wall,mono=time.time(),time.monotonic()
            budget=SimpleNamespace(phase="forward",phase_wall_end=wall+25,phase_mono_end=mono+25,
                                    wall_end=wall+55,monotonic_end=mono+55)
            machine=SimpleNamespace(root=Path(root),review_sha=RUN,require_budget=lambda:1,
                        budget=budget,manifest={"cluster":"123"},review={"sql_generation":RUN},
                        session_unreaped=False)
            a,b=socket.socketpair()
            self.addCleanup(a.close);self.addCleanup(b.close)
            monitor=connect.BoundedMonitorClient(a,mono+55,"123")
            monitor.invalid=False;monitor.generation=RUN
            channel,child=sql.launch(blocked)
            self.addCleanup(channel.close)
            with patch.object(v,"LAB_EXECUTION_READY",True),patch.object(sql,"launch",return_value=(channel,child)), \
                 patch.object(sql,"ACLSession",side_effect=tx.Hold("INJECTED_CONSTRUCTOR")):
                with self.assertRaises(check.CleanupHold) as raised:
                    with sql.owned_acl_session(machine,"forward",monitor):pass
            self.assertEqual(raised.exception.primary_code,"INJECTED_CONSTRUCTOR")
            self.assertIn("LAB_SQL_BOOTSTRAP_ABSENCE_UNKNOWN",raised.exception.cleanup_codes)
            self.assertTrue(machine.session_unreaped)
            self.assertLess(child.status,0);self.assertEqual(channel.fileno(),-1)
            self.assertFalse((machine.root/"sql-forward.absence.json").exists())

    def test_fixed_entry_still_disabled(self):
        self.assertFalse(v.LAB_EXECUTION_READY)
        self.assertFalse(d.LIVE_ENABLED)
