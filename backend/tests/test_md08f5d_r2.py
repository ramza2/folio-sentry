"""Offline failure injection for emergency recovery and last-boundary checks."""
from contextlib import nullcontext
from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import md08_f5d_ops as o, md08_f5d_site as site, md08_f5d_transition as tx
from app import md08_f5d_docker as docker, md08_f5d_host as host


def schedule(margin):
    units = {}
    for timer, service in o.UNITS.items():
        units[timer] = dict(Id=timer, LoadState="loaded", ActiveState="active", SubState="waiting",
                            Unit=service, due_epoch=int(time.time())+margin)
        units[service] = dict(Id=service, LoadState="loaded", ActiveState="inactive", SubState="dead")
    return units, []


class FailureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base/"registry"
        self.root.mkdir(mode=0o700)
        self.pending = self.root/"pending.json"
        self.r = o.Run("F5D-"+"1"*32, "00000000-0000-4000-8000-000000000001",
                       "00000000-0000-4000-8000-000000000002", "KR:005930",
                       "00000000-0000-4000-8000-000000000003",
                       "2025-01-01", "2025-12-31", "2025-09-23", "2025-12-31",
                       int(time.time())+300, "a"*64, "sha256:"+"b"*64, "c"*40, "d"*64)
        self.cid = "a"*64
        self.machine = object.__new__(site.MiniPC)
        self.machine.root = self.root
        self.machine.review = {"owner_sha256":self.r.uid}
        self.directory = self.base/"volatile"
        self.machine.directory = lambda run: self.directory
        self.machine.absent = Mock(return_value=True)
        self.h = host.SupervisorHost(self.machine)
        self.h.verify_owner_and_release = Mock(return_value=True)
        self.h.schedule = Mock(return_value=schedule(900))
        self.h.snapshot = Mock(return_value=self.r.snapshot)
        self.h.md06_idle = Mock(return_value=True)
        self.db = Mock()
        self.db.transaction.side_effect = nullcontext
        self.db.execute.return_value.fetchone.return_value = (True,)
        self.db.execute.return_value.fetchall.return_value = [self.r.scope()]
        self.db.execute.return_value.rowcount = 1
        self.machine.local_admin = Mock(side_effect=lambda: nullcontext(self.db))
        self.machine.readback = Mock(return_value=o.Observation(
            self.r.uid,"NONE",0,"a"*64,"a"*64,"NONE","UNCHANGED","NEVER_STARTED"))
        self.machine.capture = Mock()
        self.machine.start_exact = Mock()

    def pending_records(self):
        for name in (self.r.approval, self.r.attempt, "pending.json"):
            o.once(self.root/name,self.r.encode())

    def recover(self):
        with o.locked(self.root):
            return o._recover_locked(self.root,self.h,self.r)

    def test_off_recovers_only_retained_run(self):
        self.pending_records()
        self.assertFalse(o.ENABLED or tx.TRANSITION_ENABLED)
        self.assertEqual(self.recover(),"UNSTARTED")
        self.assertFalse(o.recovering() or self.pending.exists())
        self.assertIn("ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL",
                      [call.args[0] for call in self.db.execute.call_args_list])
        self.assertEqual(o.read(self.root/self.r.approval),self.r.encode())
        self.machine.start_exact.assert_not_called()
        self.machine.capture.assert_not_called()
        with self.assertRaises(FileNotFoundError):
            self.recover()

    def test_emergency_public_dispatch_with_both_switches_off(self):
        state = self.base/".local/state"
        self.root = self.machine.root = state/"folio-sentry-md08-watchdog"
        self.root.mkdir(mode=0o700,parents=True)
        (state/"folio-sentry/md08-progress").mkdir(mode=0o700,parents=True)
        self.pending_records()
        self.machine.review_sha = "3"*64
        self.machine.review["approval"] = self.r.approval
        self.machine.load_review = Mock(return_value=self.machine.review)
        with patch.object(Path,"home",return_value=self.base), patch.object(
                site,"trusted_pin",return_value=self.machine.review_sha):
            self.assertEqual(o.supervise(self.h,self.r,recover=True),"UNSTARTED")
            with self.assertRaises(tx.Hold):
                o.supervise(self.h,self.r)

    def test_missing_spend_blocks_cleanup(self):
        o.once(self.pending,self.r.encode())
        with self.assertRaises(FileNotFoundError):
            self.recover()
        self.machine.local_admin.assert_not_called()

    def test_foreign_pending(self):
        self.pending_records()
        self.machine.review["owner_sha256"] = "0"*64
        with self.assertRaises(tx.Hold):
            self.recover()
        self.machine.local_admin.assert_not_called()

    def test_scoped_docker_and_context_reset(self):
        self.pending_records()
        o.once(self.root/(self.r.uid+".cid"),self.cid.encode())

        def fail(cid):
            self.assertTrue(o.recovering(site=self.machine,run=self.r,cid=cid))
            with self.assertRaises(tx.Hold):
                self.machine.inspect_full_id("b"*64)
            with self.assertRaises(tx.Hold):
                docker.command("start",cid)
            with self.assertRaises(tx.Hold):
                tx.lease(None,None,None)
            with self.assertRaises(tx.Hold):
                tx.revoke(None,replace(self.r,key="US:AAPL"))
            raise TimeoutError()

        with patch.object(self.h,"inspect",side_effect=fail), self.assertRaises(TimeoutError):
            self.recover()
        self.assertTrue(self.pending.exists())
        self.assertFalse(o.recovering())
        with self.assertRaises(tx.Hold):
            self.machine.inspect_full_id(self.cid)

    def test_credential_cleanup_after_every_publish(self):
        real = os.link
        for index in range(1,4):
            with self.subTest(index=index), tempfile.TemporaryDirectory(dir=self.base) as tmp:
                self.machine.root = Path(tmp)
                count = 0

                def interrupt(*args,**kw):
                    nonlocal count
                    real(*args,**kw)
                    count += 1
                    if count == index:
                        raise OSError("power loss")

                with patch.object(o,"ENABLED",True):
                    with patch.object(os,"link",side_effect=interrupt), self.assertRaises(OSError):
                        self.machine._stage(self.r,self.directory,b"fixture-secret",b"fixture-ca")
                    self.assertEqual(len(list(self.directory.iterdir())),index)
                    self.assertTrue(self.machine.clear_verified_tmpfs(self.r))
                    self.assertFalse(self.directory.exists())
                    for path in Path(tmp).iterdir():
                        self.assertNotIn(b"fixture-secret",path.read_bytes())

    def test_secret_not_published_without_receipt(self):
        original = o.once

        def fault(path,data):
            if path.name.endswith("writer.secret"):
                raise OSError("fsync")
            original(path,data)

        with patch.object(o,"ENABLED",True), patch.object(o,"once",side_effect=fault), self.assertRaises(OSError):
            self.machine._stage(self.r,self.directory,b"fixture-secret",b"fixture-ca")
        self.assertFalse((self.directory/"writer.secret").exists())
        self.pending_records()
        self.assertEqual(self.recover(),"UNSTARTED")
        self.assertFalse(self.directory.exists())

    def test_foreign_file_stops_entire_cleanup(self):
        with patch.object(o,"ENABLED",True):
            self.machine._stage(self.r,self.directory,b"fixture-secret",b"fixture-ca")
            replacement = self.base/"other"
            o.once(replacement,b"fixture-ca")
            replacement.replace(self.directory/"server-ca.crt")
            with self.assertRaisesRegex(tx.Hold,"RESOURCE_REPLACED"):
                self.machine.clear_verified_tmpfs(self.r)
        self.assertEqual(len(list(self.directory.iterdir())),3)

    def test_cleanup_interrupted_and_resumed(self):
        with patch.object(o,"ENABLED",True):
            self.machine._stage(self.r,self.directory,b"fixture-secret",b"fixture-ca")
            real = os.unlink

            def interrupt(*args,**kw):
                real(*args,**kw)
                raise OSError()

            with patch.object(os,"unlink",side_effect=interrupt),self.assertRaises(OSError):
                self.machine.clear_verified_tmpfs(self.r)
            self.assertFalse((self.directory/"writer.secret").exists())
            self.assertTrue(self.machine.clear_verified_tmpfs(self.r))

    def test_capture_failure_never_spends(self):
        self.machine.capture.side_effect = TimeoutError()
        with patch.object(o,"ENABLED",True),self.assertRaises(TimeoutError):
            o._supervise(self.root,self.h,self.r)
        self.assertEqual(list(self.root.iterdir()),[])
        self.machine.local_admin.assert_not_called()

    def test_partial_before_is_preserved(self):
        path = self.root/(self.r.uid+".before")

        def fault(run):
            o.once(path,b"partial")
            raise OSError()

        self.machine.capture.side_effect = fault
        with patch.object(o,"ENABLED",True),self.assertRaises(OSError):
            o._supervise(self.root,self.h,self.r)
        self.assertEqual(list(self.root.iterdir()),[path])
        self.assertEqual(o.read(path),b"partial")

    def test_writer_failure_contains_before_any_relay_or_worker(self):
        self.machine.db_ip, self.machine.kis_ip = "192.0.2.1", "192.0.2.2"
        self.machine.stage_private_tmpfs = Mock(return_value=self.directory)
        self.machine.review["acl_digest"] = "d"*64
        self.machine.catalog_digest = Mock(return_value="d"*64)
        self.machine.check_loaded = Mock()
        self.machine.create_worker = Mock()
        self.machine.clear_verified_tmpfs = Mock(return_value=True)
        leased = []
        def fail_probe(*args):
            self.assertEqual(leased,[self.r])
            self.assertEqual(o.read(self.pending),self.r.encode())
            raise tx.Hold("WRITER_TLS")
        self.machine.verify_writer = Mock(side_effect=fail_probe)
        with patch.object(o,"ENABLED",True),patch.object(tx,"TRANSITION_ENABLED",True), \
                patch.object(host,"lease",side_effect=lambda db,run,secret:leased.append(run)), \
                patch.object(host,"FixedRelay") as relay, self.assertRaisesRegex(tx.Hold,"WRITER_TLS"):
            o._supervise(self.root,self.h,self.r)
        relay.assert_not_called()
        self.machine.create_worker.assert_not_called()
        self.machine.start_exact.assert_not_called()
        self.machine.clear_verified_tmpfs.assert_called_once_with(self.r)
        self.assertIn("ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL",
                      [c.args[0] for c in self.db.execute.call_args_list])
        self.assertEqual(o.read(self.root/self.r.approval),self.r.encode())
        self.assertEqual(o.read(self.root/self.r.attempt),self.r.encode())
        self.assertEqual(o.read(self.pending),self.r.encode())
        with patch.object(o,"ENABLED",True),self.assertRaisesRegex(tx.Hold,"PENDING"):
            o._supervise(self.root,self.h,self.r)
        self.machine.verify_writer.assert_called_once()

    def test_shared_deadline_and_no_reset(self):
        self.machine.db_ip, self.machine.kis_ip = "192.0.2.1", "192.0.2.2"
        self.machine.stage_private_tmpfs = Mock(return_value=self.directory)
        self.machine.review["acl_digest"] = "d"*64
        self.machine.catalog_digest = Mock(return_value="d"*64)
        self.machine.check_loaded = Mock()
        self.machine.verify_writer = Mock(return_value=True)
        self.machine.record_socket = Mock()
        deadline = time.monotonic()+13
        with patch.object(o,"ENABLED",True),patch.object(host,"lease"), \
                patch.object(host,"FixedRelay") as relay,patch.object(host,"ThreadPoolExecutor"):
            self.h.lease(self.r,deadline)
            self.assertEqual([c.args[-1] for c in relay.call_args_list],[deadline,deadline])
            self.h.stack.close()

    def test_deadline_consumed_during_preparation(self):
        with patch.object(o,"ENABLED",True),patch.object(o.time,"monotonic",side_effect=[0,1,91]), \
                self.assertRaisesRegex(tx.Hold,"EXPIRED"):
            o._supervise(self.root,self.h,self.r)
        self.assertEqual(list(self.root.iterdir()),[])

    def maintenance(self):
        m = self.machine
        m.review["transition"] = dict(hba_path=str(self.base/"hba"),tls_include=str(self.base/"tls"),
                                      expires=int(time.time())+600)
        m.review_sha = self.r.uid
        m.priority_clear = Mock(return_value=True)
        m.load_review = Mock(return_value=m.review)
        helper = site.MaintenanceSite(m)
        helper._active = True
        return helper

    def test_every_swap_and_reload_boundary_in_both_directions(self):
        baseline = tx.Config(b"local all all reject\n"*7,b"ssl = off\n")
        candidate = tx.Config(b"new rules",b"ssl = on\n")
        for reverse in (False,True):
            for step in range(4):
                with self.subTest(reverse=reverse,step=step):
                    helper = self.maintenance()
                    old,new = (candidate,baseline) if reverse else (baseline,candidate)
                    helper._target = new
                    for path,data in ((helper.hba,old.hba),(helper.fragment,old.tls)):
                        path.write_bytes(data)
                        path.chmod(0o600)
                    self.db.reset_mock()
                    sequence = [schedule(800)]*step + [schedule(599)]
                    with patch.object(tx,"TRANSITION_ENABLED",True), \
                            patch.object(site,"trusted_pin",return_value=self.r.uid), \
                            patch.object(host,"system_schedule",side_effect=sequence), \
                            self.assertRaisesRegex(tx.Hold,"TIMER"):
                        helper.compare_replace_reload(old,new)
                    self.assertEqual(helper.hba.read_bytes(),new.hba if step else old.hba)
                    self.assertEqual(helper.fragment.read_bytes(),new.tls if step>=2 else old.tls)
                    self.assertFalse(any("pg_reload_conf" in c.args[0] for c in self.db.execute.call_args_list))

    def test_expired_before_reload(self):
        helper = self.maintenance()
        helper.review["expires"] = 1
        helper._target = tx.Config(b"x",b"y")
        with patch.object(tx,"TRANSITION_ENABLED",True),patch.object(site,"trusted_pin",return_value=self.r.uid), \
                patch.object(host,"system_schedule",return_value=schedule(900)), \
                self.assertRaisesRegex(tx.Hold,"NOT_QUIET"):
            helper.reload_pg()
        self.assertEqual(self.db.execute.call_count,1)

    def test_damaged_cid_retains_pending_but_revokes(self):
        self.pending_records()
        o.once(self.root/(self.r.uid+".cid"),b"partial")
        with patch.object(docker.subprocess,"run") as command, self.assertRaisesRegex(tx.Hold,"CID"):
            self.recover()
        command.assert_not_called()
        self.assertTrue(self.pending.exists())
        self.machine.local_admin.assert_called_once()

    def test_off_removes_only_exact_owned_id(self):
        import json
        self.pending_records()
        o.once(self.root/(self.r.uid+".cid"),self.cid.encode())
        obj = dict(Id=self.cid, Image=self.r.image, Name="/md08-f5d-"+self.r.uid,
                   Config={"Labels":{"folio.md08.f5d":self.r.uid}},State={"Status":"created"})
        calls = []
        def simulate(argv,**kwargs):
            args = argv[3:]
            calls.append(args)
            result = self.cid if args[0] == "ps" and len(calls)<6 else ""
            if args[0] == "inspect":
                result = json.dumps([obj])
            return Mock(returncode=0,stdout=result)
        with patch.object(docker.subprocess,"run",side_effect=simulate):
            self.assertEqual(self.recover(),"UNSTARTED")
        self.assertEqual([args for args in calls if args[0]=="rm"],[["rm","--force",self.cid]])
        self.assertEqual(set(args[0] for args in calls),{"ps","inspect","rm"})

    def test_replaced_pin_denied(self):
        self.pending_records()
        self.machine.review_sha = "1"*64
        with patch.object(site,"trusted_pin",return_value="2"*64), self.assertRaises(tx.Hold):
            self.machine.verify_recovery_pin(self.r)
        self.assertTrue(self.pending.exists())

    def test_expired_relay_never_creates_terminal(self):
        self.h.run = self.r
        self.h.deadline = time.monotonic()-1
        self.h.futures = [Mock(),Mock()]
        self.machine.poll_exact = Mock(return_value=0)
        with self.assertRaisesRegex(tx.Hold,"EXPIRED"):
            self.h.poll(self.cid,1)
        self.assertFalse((self.root/(self.r.uid+".terminal")).exists())

    def test_maintenance_pin_changed(self):
        helper = self.maintenance()
        helper._target = tx.Config(b"hba",b"tls")
        with patch.object(tx,"TRANSITION_ENABLED",True),patch.object(site,"trusted_pin",return_value="0"*64), \
                patch.object(host,"system_schedule",return_value=schedule(900)), \
                self.assertRaisesRegex(tx.Hold,"MAINTENANCE_DRIFT"):
            helper.reload_pg()
        self.assertEqual(self.db.execute.call_count,1)
