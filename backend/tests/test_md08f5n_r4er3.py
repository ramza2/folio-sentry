"""R3 regressions: only virtual time, temporary files, local socketpair and mocks."""
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import socket
import struct
import tempfile
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_deadline as d, md08_f5n_ready as r, md08_f5n_authority as a
from app import md08_f5n_measured as m, md08_f5n_transition as n, md08_f5n_prearm as p
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app.md08_f5d_evidence import encode
from test_md08f5n_r4er2 import document, timing, refresh, SHA, PIN


class HandoffTests(TestCase):
    def budget(self):
        return d.Deadline.reserve(1060,110,1000,wall=1005,monotonic=55)

    def test_forward_timeout_and_reap_preserve_inverse(self):
        b=self.budget()
        with self.assertRaises(tx.Hold):b.guard(wall=1028,monotonic=78)
        b.inverse(wall=1028.2,monotonic=78.2)
        self.assertAlmostEqual(b.remaining(wall=1028.2,monotonic=78.2),23)
        self.assertEqual((b.wall_end,b.monotonic_end),(1060,110))

    def test_max_handoff_retains_complete_inverse(self):
        b=self.budget()
        b.inverse(wall=1030,monotonic=80)
        self.assertEqual(b.remaining(wall=1030,monotonic=80),23)
        with self.assertRaises(tx.Hold):b.guard(wall=1053,monotonic=103)
        b.final_guard(wall=1055,monotonic=105)

    def test_early_completion_cannot_extend_final_five_seconds(self):
        b=self.budget();b.begin_final(wall=1010,monotonic=60)
        b.final_guard(wall=1014.9,monotonic=64.9)
        with self.assertRaises(tx.Hold):b.final_guard(wall=1015,monotonic=65)
        with self.assertRaises(tx.Hold):b.begin_final(wall=1015,monotonic=65)

    def test_handoff_overrun_never_borrows_inverse(self):
        with self.assertRaisesRegex(tx.Hold,"DB_R2_INVERSE_RESERVE"):
            self.budget().inverse(wall=1030.001,monotonic=80.001)

    def test_tightening_reserves_handoff(self):
        b=self.budget();b.tighten(1058,wall=1005,monotonic=55)
        self.assertEqual(b.remaining(wall=1005,monotonic=55),21)

    def test_root_record_cannot_spend_cleanup(self):
        b=self.budget()
        with patch.object(d.time,"time",return_value=1005),patch.object(d.time,"monotonic",return_value=55):
            record=d.phase_record(b,{},12)
        record["phase_wall_end"]+=2;record["phase_mono_end"]+=2
        with self.assertRaises(tx.Hold):
            d.verify_phase_record(record,{"wall_end":1060,"monotonic_end":110},{},12,"forward",
                                  now=1005,mono=55)

    def test_forward_float_boundary_preserves_strict_common_cap(self):
        # Crossing a binary exponent boundary can round the two equivalent
        # deadline expressions differently. Both clock domains must agree.
        cases = (
            ("monotonic", 1800000000., 8153.045066252865, "phase_mono_end"),
            ("wall", 1073741791.6293269, 1000., "phase_wall_end"),
        )
        reserve = d.INVERSE_SECONDS + d.FINAL_SECONDS + d.HANDOFF_SECONDS
        for name,wall,mono,key in cases:
            with self.subTest(clock=name):
                b = d.Deadline.reserve(wall+60,mono+60,wall,wall=wall,monotonic=mono)
                self.assertEqual((b.wall_end,b.monotonic_end),(wall+55,mono+55))
                common = {"wall_end":b.wall_end,"monotonic_end":b.monotonic_end}
                now, tick = wall+.001, mono+.001
                with patch.object(d.time,"time",return_value=now),patch.object(d.time,"monotonic",return_value=tick):
                    record = d.phase_record(b,{},12)
                self.assertGreater(d.verify_phase_record(record,common,{},12,"forward",now=now,mono=tick),0)
                self.assertLessEqual(record["phase_wall_end"],min(wall+d.FORWARD_SECONDS-d.HANDOFF_SECONDS,b.wall_end-reserve))
                self.assertLessEqual(record["phase_mono_end"],min(mono+d.FORWARD_SECONDS-d.HANDOFF_SECONDS,b.monotonic_end-reserve))
                cap = common["wall_end" if name == "wall" else "monotonic_end"]-reserve
                extended = {**record,key:math.nextafter(cap,math.inf)}
                with self.assertRaisesRegex(tx.Hold,"DB_R2_PHASE_EXTENSION"):
                    d.verify_phase_record(extended,common,{},12,"forward",now=now,mono=tick)

    def test_reaped_nonzero_exit_not_unreaped(self):
        session=d.Session(Mock(),Mock(),lambda:1.)
        session.process.wait.return_value=1
        with patch.object(session,"call"):
            session.close()
        self.assertTrue(session.failed)
        session.process.kill.assert_not_called()


class SplitTransportTests(TestCase):
    def pairs(self):
        clients,servers={},{}
        for phase in r.PHASES:
            clients[phase],servers[phase]=socket.socketpair()
            self.addCleanup(clients[phase].close);self.addCleanup(servers[phase].close)
        with patch.object(r,"peer",return_value=123):
            c=r.Checker(clients,{},lambda:2.)
        c.authorized.add("forward")
        return c,servers

    def request(self,sec=1.):
        return {"expires":time.time()+sec,"phase_monotonic_end":time.monotonic()+sec}

    def test_partial_forward_frame_timeout_does_not_poison_inverse(self):
        c,servers=self.pairs()
        # Incomplete length header on forward. Real local stream read times out.
        servers["forward"].sendall(struct.pack("!I",100)[:2])
        with self.assertRaises(TimeoutError):c.phase("forward",self.request(.035))
        self.assertEqual(c.channels["forward"].fileno(),-1)
        c.authorized.add("inverse")
        req=self.request()
        d._send(servers["inverse"],{"op":"phase","phase":"inverse",
            "request":ops.digest(encode(req)),"receipt":SHA},lambda:1)
        self.assertEqual(c.phase("inverse",req),SHA)

    def test_wrong_phase_response_not_accepted(self):
        c,servers=self.pairs();req=self.request()
        d._send(servers["forward"],{"op":"phase","phase":"inverse",
            "request":ops.digest(encode(req)),"receipt":SHA},lambda:1)
        with self.assertRaisesRegex(tx.Hold,"DB_R3_CHECKER_OUTCOME"):c.phase("forward",req)

    def test_wrong_request_digest_not_accepted(self):
        c,servers=self.pairs();req=self.request()
        d._send(servers["forward"],{"op":"phase","phase":"forward",
            "request":PIN,"receipt":SHA},lambda:1)
        with self.assertRaisesRegex(tx.Hold,"DB_R3_CHECKER_OUTCOME"):c.phase("forward",req)

    def test_authority_requires_separate_root_witness(self):
        c,_=self.pairs()
        with self.assertRaises(tx.Hold):c.phase("inverse",self.request())

    def test_distinct_root_peers_rejected(self):
        with patch.object(r,"peer",side_effect=[2,3]):
            with self.assertRaisesRegex(tx.Hold,"DB_R3_CHECKER_PEER"):
                r.Checker({phase:Mock() for phase in r.PHASES},{},lambda:1)


class AuthorityTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.paths=tuple(root/("lock"+str(i)) for i in range(3))
        for path in self.paths:
            fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_RDONLY,0o600);os.close(fd)

    def test_kernel_locks_owned(self):
        with n.existing_locks(self.paths):
            self.assertEqual(len(a.lock_snapshot(os.getpid(),self.paths,uid=os.geteuid())),3)

    def test_unlocked_files_not_authority(self):
        with self.assertRaises(tx.Hold):
            a.lock_snapshot(os.getpid(),self.paths,uid=os.geteuid())

    def test_wrong_pid_not_authority(self):
        with n.existing_locks(self.paths),self.assertRaises(tx.Hold):
            a.lock_snapshot(os.getpid()+1,self.paths,uid=os.geteuid())

    def test_replaced_inode_not_authority(self):
        with n.existing_locks(self.paths):
            self.paths[0].rename(self.paths[0].with_suffix(".old"))
            fd=os.open(self.paths[0],os.O_CREAT|os.O_EXCL|os.O_RDONLY,0o600);os.close(fd)
            with self.assertRaises(tx.Hold):a.lock_snapshot(os.getpid(),self.paths,uid=os.geteuid())

    def test_duplicate_lock_not_authority(self):
        with n.existing_locks(self.paths),self.assertRaises(tx.Hold):
            a.lock_snapshot(os.getpid(),(self.paths[0],)*3,uid=os.geteuid())

    def test_root_witness_must_match_parent_and_checker(self):
        record={"parent":{"pid":21},"checker_pid":22}
        with patch.object(a,"state",return_value=(record,10)),patch.object(a,"read_root",
                return_value=({"parent":{"pid":21},"checker_pid":23},("synthetic",))):
            with self.assertRaisesRegex(tx.Hold,"DB_R3_ROOT_WITNESS"):
                a.confirm(Mock(),21,22,"forward")

    def test_expired_witness_no_authority(self):
        with patch.object(a,"state",return_value=({},0)),patch.object(a,"read_root",return_value=({},("synthetic",))):
            with self.assertRaisesRegex(tx.Hold,"DB_R3_ROOT_WITNESS"):
                a.confirm(Mock(),21,22,"forward")

    def test_child_uses_independent_checker_pid_not_record_pid(self):
        with patch.object(a,"confirm",return_value=12) as confirm,patch.object(d.os.path,"lexists",return_value=False):
            machine=Mock();machine.root=Path("/synthetic")
            self.assertEqual(d._child_phase(machine,21,22),("forward",12))
            confirm.assert_called_once_with(machine,21,22,"forward")


class ChildTests(TestCase):
    def program(self,phase="forward"):
        q=d.SQLProgram();q.begin()
        for sql in q.programs[phase]:q.statement(sql,phase)
        return q

    def test_complete_program_still_needs_advisory(self):
        cb=Mock()
        with self.assertRaisesRegex(tx.Hold,"DB_R3_SQL_PHASE"):
            d.verify_child_commit(self.program(),False,lambda:"forward",cb,lambda:10)
        cb.assert_not_called()

    def test_commit_revalidates_after_acl_readback(self):
        cb=Mock()
        with self.assertRaisesRegex(tx.Hold,"DB_R3_SQL_COMMIT_DEADLINE"):
            d.verify_child_commit(self.program(),True,Mock(side_effect=["forward","inverse"]),cb,lambda:10)
        cb.assert_called_once_with("forward")

    def test_commit_no_time_left_after_acl_readback(self):
        with self.assertRaisesRegex(tx.Hold,"DB_R3_SQL_COMMIT_DEADLINE"):
            d.verify_child_commit(self.program(),True,lambda:"forward",Mock(),lambda:.099)

    def test_commit_catalog_mismatch_prevents_program_commit(self):
        program=self.program()
        with self.assertRaisesRegex(tx.Hold,"DB_R3_ACL_CATALOG"):
            d.verify_child_commit(program,True,lambda:"forward",
                                  Mock(side_effect=tx.Hold("DB_R3_ACL_CATALOG")),lambda:10)
        self.assertTrue(program.in_tx)

    def test_inverse_exact_precommit(self):
        q=self.program("inverse");cb=Mock()
        d.verify_child_commit(q,True,lambda:"inverse",cb,lambda:8)
        cb.assert_called_once_with("inverse");self.assertFalse(q.in_tx)

    def test_child_envelope_cannot_extend_deadline(self):
        end=d.ChildDeadline([1050,100])
        with patch.object(d.time,"time",return_value=1000),patch.object(d.time,"monotonic",return_value=50):
            req={"op":"ready"}
            self.assertEqual(end.receive({"request":req,"phase_end":[2000,900],
                "transaction_end":None,"request_end":[2000,900]}),req)
            self.assertEqual(end.phase_end,[1050,100])
            self.assertEqual(end.request_end,[1005,55])
            end.finish(req)
            end.receive({"request":{},"phase_end":[1020,70],"transaction_end":None,
                         "request_end":[2000,900]})
            self.assertEqual(end.phase_end,[1020,70])

    def test_child_expired_envelope_no_operation(self):
        with patch.object(d.time,"time",return_value=1000),patch.object(d.time,"monotonic",return_value=50):
            with self.assertRaisesRegex(tx.Hold,"DB_R3_CHILD_DEADLINE"):
                d.ChildDeadline([1050,100]).receive({"request":{},"phase_end":[1000,100],
                    "transaction_end":None,"request_end":[1005,55]})

    def test_hard_off_before_socket_db(self):
        with patch.object(d.socket,"socket") as sock:
            with self.assertRaisesRegex(tx.Hold,"DB_R2_LIVE_OFF"):d._session_child(100,SHA,101)
        sock.assert_not_called()


class SourceTests(TestCase):
    def timing_fixture(self):
        summary=timing(document())
        samples=[]
        for i,scenario in enumerate(sorted(m.SCENARIOS)):
            events={"refresh":100,"reserved":104,"forward_work_end":125,"forward_closed":126}
            if scenario=="forward_timeout_inverse_verified":
                events.update(forward_work_end=127,forward_closed=128,inverse_started=129,
                              inverse_work_end=150,inverse_closed=151,final=155)
            elif scenario!="forward_verified":events.update(inverse_started=127,inverse_work_end=147,inverse_closed=148,final=152)
            else:events["final"]=130
            samples.append({"run":str(i+1)*64,"scenario":scenario,"wall":events,
                            "mono":{k:v-100 for k,v in events.items()}})
        source={"purpose":m.TIMING_PURPOSE,"scope":"REAL_REVIEWED_COMPLETE_PATH",
                "samples":samples,**{k:summary[k] for k in m.BINDINGS}}
        summary["source_receipt"]=ops.digest(encode(source))
        return summary,source

    def check(self,summary,source):
        summary["source_receipt"]=ops.digest(encode(source))
        m.timing_source(encode(source),summary)

    def test_raw_complete_path_samples(self):
        summary,source=self.timing_fixture()
        self.check(summary,source)

    def test_timing_digest_mismatch(self):
        summary,source=self.timing_fixture();summary["source_receipt"]=PIN
        with self.assertRaises(tx.Hold):m.timing_source(encode(source),summary)

    def test_no_fault_coverage(self):
        summary,source=self.timing_fixture()
        source["samples"].pop(0);summary["sample_count"]=2
        with self.assertRaises(tx.Hold):self.check(summary,source)

    def test_duplicate_run_rejected(self):
        summary,source=self.timing_fixture();source["samples"][1]["run"]=source["samples"][0]["run"]
        with self.assertRaises(tx.Hold):self.check(summary,source)

    def test_forward_work_borrows_handoff(self):
        summary,source=self.timing_fixture()
        source["samples"][0]["wall"]["forward_work_end"]=128
        source["samples"][0]["wall"]["forward_closed"]=129
        with self.assertRaises(tx.Hold):self.check(summary,source)

    def test_inverse_work_borrows_cleanup(self):
        summary,source=self.timing_fixture()
        sample=next(x for x in source["samples"] if "inverse_work_end" in x["wall"])
        sample["wall"]["inverse_work_end"]=sample["wall"]["inverse_started"]+24
        sample["wall"]["inverse_closed"]=sample["wall"]["inverse_started"]+25
        sample["wall"]["final"]=sample["wall"]["inverse_closed"]+1
        with self.assertRaises(tx.Hold):self.check(summary,source)

    def test_missing_inverse_start(self):
        summary,source=self.timing_fixture()
        next(x for x in source["samples"] if "inverse_started" in x["wall"])["wall"].pop("inverse_started")
        with self.assertRaises(tx.Hold):self.check(summary,source)

    def test_timeout_sample_must_reach_soft_cutoff(self):
        summary,source=self.timing_fixture()
        sample=next(x for x in source["samples"] if x["scenario"]=="forward_timeout_inverse_verified")
        sample["mono"]["forward_work_end"]=25
        with self.assertRaisesRegex(tx.Hold,"DB_R4_TIMING_CLOCK_DRIFT"):self.check(summary,source)

    def test_claimed_max_smaller_than_observed(self):
        summary,source=self.timing_fixture();summary["forward"]=20
        with self.assertRaises(tx.Hold):self.check(summary,source)

    def test_monotonic_order_rejected(self):
        summary,source=self.timing_fixture();source["samples"][0]["mono"]["reserved"]=0
        with self.assertRaises(tx.Hold):self.check(summary,source)

    def test_timing_requires_raw_source_loader(self):
        summary,source=self.timing_fixture()
        raw=encode(summary)
        with patch.object(r.site,"_root_pin",return_value=ops.digest(raw)),patch.object(r.os,"geteuid",return_value=1000),patch.object(r.site,"pinned",return_value=raw),patch.object(r,"_read_pinned",side_effect=FileNotFoundError):
            with self.assertRaises(FileNotFoundError):r.load_timing(Path("/synthetic"),document())

    def refresh_fixture(self,epoch=1000):
        def capture(gen,sec):
            stamp=datetime.fromtimestamp(sec,timezone.utc).isoformat()
            item={"generation":gen,"linked_generation":gen,"observation":stamp,
                    "observation_raw":json.dumps({"schema":"MD08C3_MD06_OBS_FILE_V1","written_at":stamp,
                         "KR":{},"US":{}}),
                    "link_raw":json.dumps({"schema":"MD08C4A_OPS_LINK_V1",
                        "projection_generation_id":gen,"observation_written_at":stamp,"written_at":stamp}),
                    "schedule":"{}","last_kr":"{}","last_us":"{}"}
            from app.md08_md06_ro_projection import GENERATION_SCHEMA, POLICY_VERSION
            item["manifest_raw"]=json.dumps({"schema":GENERATION_SCHEMA,"policy_version":POLICY_VERSION,
                "generation_id":gen,"written_at":stamp,"files":{
                    name:ops.digest(item[key].encode()) for name,key in (
                        ("md06-schedule.json","schedule"),("md06-last-KR.json","last_kr"),
                        ("md06-last-US.json","last_us"))}})
            return item
        before,after=capture("old",epoch-10),capture("new",epoch)
        proof={"prior_projection":m._snapshot(before),"projection":m._snapshot(after),
               "prior_generation":"old","generation":"new","prior_observation":before["observation"],
               "observation":after["observation"],"refresh":PIN}
        source={"purpose":m.REFRESH_PURPOSE,"before":before,"after":after,"refresh":PIN}
        proof["source_receipt"]=ops.digest(encode(source))
        return proof,source

    def test_original_linked_snapshot_bytes(self):
        proof,source=self.refresh_fixture();m.refresh_source(encode(source),proof)

    def test_changed_snapshot_bytes_even_with_new_source_hash(self):
        proof,source=self.refresh_fixture()
        source["before"]["schedule"]='{"unexpected":true}'
        proof["source_receipt"]=ops.digest(encode(source))
        with self.assertRaises(tx.Hold):m.refresh_source(encode(source),proof)

    def test_broken_link_generation_rejected(self):
        proof,source=self.refresh_fixture()
        source["after"]["linked_generation"]="old";proof["source_receipt"]=ops.digest(encode(source))
        with self.assertRaises(tx.Hold):m.refresh_source(encode(source),proof)

    def test_original_link_bytes_must_match_generation(self):
        proof,source=self.refresh_fixture()
        link=json.loads(source["after"]["link_raw"]);link["projection_generation_id"]="old"
        source["after"]["link_raw"]=json.dumps(link)
        proof["source_receipt"]=ops.digest(encode(source))
        with self.assertRaisesRegex(tx.Hold,"DB_R3_REFRESH_LINK_BYTES"):m.refresh_source(encode(source),proof)

    def test_observation_time_drift_rejected(self):
        proof,source=self.refresh_fixture()
        source["after"]["observation"]=source["before"]["observation"]
        proof["source_receipt"]=ops.digest(encode(source))
        with self.assertRaises(tx.Hold):m.refresh_source(encode(source),proof)


class WholeCheckerWorkerTests(TestCase):
    def run_worker(self,script):
        import subprocess,sys
        # Isolate the fork/reap test in a disposable Python process. All work
        # is synthetic and local; no root/user training or database calls.
        proc=subprocess.run([sys.executable,"-B","-c",script],
            cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,
            timeout=5,env={**os.environ,"PYTHONDONTWRITEBYTECODE":"1"})
        self.assertEqual(proc.returncode,0,proc.stderr)
        return proc.stdout.strip()

    def test_blocked_entire_forward_worker_reaped_before_inverse(self):
        output=self.run_worker("""
import os,time
from app.md08_f5n_independent import _bounded_work
from app.md08_f5d_transition import Hold
try:
    _bounded_work(lambda:time.sleep(3),time.time()+.07,time.monotonic()+.07)
except (TimeoutError,Hold):pass
else:raise AssertionError("late work accepted")
try:os.waitpid(-1,os.WNOHANG)
except ChildProcessError:pass
else:raise AssertionError("worker not reaped")
assert _bounded_work(lambda:"a"*64,time.time()+1,time.monotonic()+1)=="a"*64
print("REAPED_AND_INVERSE_WORK_AVAILABLE")
""")
        self.assertEqual(output,"REAPED_AND_INVERSE_WORK_AVAILABLE")

    def test_failed_worker_has_no_success_receipt(self):
        output=self.run_worker("""
import time
from app.md08_f5n_independent import _bounded_work
from app.md08_f5d_transition import Hold
def fail():raise RuntimeError("SYNTHETIC")
try:_bounded_work(fail,time.time()+1,time.monotonic()+1)
except Hold:print("HOLD")
else:raise AssertionError("failed worker accepted")
""")
        self.assertEqual(output,"HOLD")

    def test_session_unknown_reap_blocks_inverse(self):
        session=d.Session(Mock(),Mock(),lambda:1.)
        session.failed=True
        session.process.poll.side_effect=OSError("synthetic")
        with self.assertRaisesRegex(tx.Hold,"DB_R2_OWNED_SESSION_UNREAPED"):session.close()


class RootWitnessIntegrationTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name);root=base/"watchdog";progress=base/"progress";shared=base/"shared"
        for path in (root,progress,shared):path.mkdir(mode=0o700)
        self.paths=SimpleNamespace(md08_progress=progress,kis_shared=shared)
        self.locks=a.lock_paths(root,self.paths)
        for path in self.locks:ops.once(path,b"lock")
        now,mono=time.time(),time.monotonic()
        self.doc=document()
        if os.geteuid()!=1000:
            def identity(info):
                self.assertEqual(info.st_uid,os.geteuid())
                return ops.digest(encode([info.st_dev,info.st_ino,info.st_uid,info.st_gid,info.st_mode]))
            patch.object(p,"watchdog_identity",side_effect=identity).start()
            self.addCleanup(patch.stopall)
        self.doc.update(md06_observation=datetime.fromtimestamp(now,timezone.utc).isoformat(),
                        watchdog_identity=p.watchdog_identity(root.lstat()))
        self.machine=SimpleNamespace(root=root,paths=self.paths,config=base,review_sha=SHA,
                 prearm_sha=PIN,review={"approval":"synthetic","expires":now+60},prearm_document=self.doc)
        self.b=d.Deadline.reserve(now+60,mono+60,now,wall=now,monotonic=mono)
        self.bound=r.binding(SHA,PIN,self.doc,PIN,SHA)
        self.record=d.phase_record(self.b,self.bound,os.getpid())
        self.common=p.budget_record(SHA,PIN,self.b)
        for name,value in ((n.ATTEMPT,{"purpose":n.PURPOSE,"review_sha":SHA,"approval":"synthetic","production_admission":"HOLD"}),
                           (n.FORWARD,{"review_sha":SHA,"phase":"forward"}),
                           (p.BUDGET_RECORD,self.common),(d.PHASE_RECORDS["forward"],self.record)):
            ops.once(root/name,encode(value))
        self.addCleanup(patch.stopall)
        patch.object(n.site,"_root_pin",side_effect=lambda path: SHA if path in (n.ANCHOR,r.REFRESH_ANCHOR) else PIN).start()
        patch.object(a,"verify_witness_identity").start()
        patch.object(r,"load_timing",return_value=(PIN,{})).start()
        patch.object(r,"load_refresh",return_value=SHA).start()
        # Hosted CI and the local runner may have UID other than the production
        # 1000. Keep actual kernel lock/identity checks; map only fixture UID.
        actual_lock=a.lock_snapshot
        patch.object(a,"lock_snapshot",side_effect=lambda pid,paths:actual_lock(pid,paths,uid=os.geteuid())).start()
        from app import md08_f5n_independent as independent
        # On arbitrary-UID CI, the fixture is NOT a root/user production claim.
        # Keep canonical byte/directory validation via stable private reads.
        if os.geteuid()!=1000:
            from app import md08_f5n_safety as safety
            def read(name,cap=8192,*,dir_fd=None):
                raw,_=safety._file(dir_fd,name,cap)
                value=json.loads(raw);self.assertEqual(encode(value),raw)
                return value,raw
            patch.object(independent,"_read_user",side_effect=read).start()

    def witness(self):
        return a.state(self.machine,os.getpid(),os.getpid(),"forward")

    def test_exact_reserved_witness_and_kernel_locks(self):
        with n.existing_locks(self.locks):
            witness,left=self.witness()
            self.assertGreater(left,0)
            self.assertEqual(witness["checker_pid"],os.getpid())
            self.assertEqual(witness["common_sha"],ops.digest(encode(self.common)))
            with patch.object(a,"read_root",return_value=(witness,("synthetic",))):
                self.assertGreater(a.confirm(self.machine,os.getpid(),os.getpid(),"forward"),0)

    def test_old_root_witness_cannot_authorize_changed_common(self):
        with n.existing_locks(self.locks):
            witness,_=self.witness()
            self.common["monotonic_end"]+=1
            (self.machine.root/p.BUDGET_RECORD).write_bytes(encode(self.common))
            with patch.object(a,"read_root",return_value=(witness,("synthetic",))),self.assertRaises(tx.Hold):
                a.confirm(self.machine,os.getpid(),os.getpid(),"forward")

    def test_pending_blocks_root_witness(self):
        with n.existing_locks(self.locks):
            ops.once(self.machine.root/"pending.json",b"{}")
            with self.assertRaisesRegex(tx.Hold,"DB_R3_RESERVATION"):self.witness()

    def test_inverse_marker_blocks_forward_witness(self):
        with n.existing_locks(self.locks):
            ops.once(self.machine.root/n.INVERSE,encode({"review_sha":SHA,"phase":"inverse"}))
            with self.assertRaisesRegex(tx.Hold,"DB_R3_PHASE"):self.witness()


def live_sources(projection,shared,source):
    """Six exact temporary source files plus a worker-style validated snapshot."""
    from app.md08_c4b_oneshot import LinkedOpsSnapshot, snapshot_digest
    from app.md08_md06_ro_projection import ProjectionGeneration, GENERATION_NAME, REQUIRED_NAMES
    from app.md08_md06_ops_refresh import OPS_LINK_FILENAME, parse_ops_link
    from app.md08_md06_observation_writer import HOST_OBSERVATION_FILENAME
    for path in (projection,shared):
        path.mkdir(mode=0o700,exist_ok=True)
    item=source["after"]
    files={GENERATION_NAME:item["manifest_raw"].encode(),
           "md06-schedule.json":item["schedule"].encode(),
           "md06-last-KR.json":item["last_kr"].encode(),
           "md06-last-US.json":item["last_us"].encode(),
           HOST_OBSERVATION_FILENAME:item["observation_raw"].encode(),
           OPS_LINK_FILENAME:item["link_raw"].encode()}
    for name,raw in files.items():
        path=(shared if name in (HOST_OBSERVATION_FILENAME,OPS_LINK_FILENAME) else projection)/name
        path.write_bytes(raw);path.chmod(0o600)
    digests=m.capture_digests(item)
    payloads={name:files[name] for name in REQUIRED_NAMES}
    gen=ProjectionGeneration(item["generation"],
         datetime.fromisoformat(json.loads(item["manifest_raw"])["written_at"]),
         {name:digests[name] for name in REQUIRED_NAMES},True,payloads)
    parsed=parse_ops_link(files[OPS_LINK_FILENAME])
    snapshot=LinkedOpsSnapshot(gen,parsed,parsed.observation_written_at,files[HOST_OBSERVATION_FILENAME],
                 files["md06-schedule.json"],files["md06-last-KR.json"],files["md06-last-US.json"])
    doc={"projection":snapshot_digest(snapshot),"md06_generation":gen.generation_id,
         "md06_observation":snapshot.observation_written_at.isoformat()}
    return snapshot,doc,digests
