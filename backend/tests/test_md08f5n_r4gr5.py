"""R5 offline fault-injection: no Docker, PG, live worker or approval."""
import json
import os
from pathlib import Path
import tempfile
import time
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import Mock, patch

from app import md08_f5n_independent as ind, md08_f5n_deadline as d
from app import md08_f5n_transition as n, md08_f5d_transition as tx
from app import md08_f5n_r4g_archive as archive, md08_f5n_r4g_validation as v
from app import md08_f5n_r4g_owner as owner, md08_f5n_r4g_lab_peer as peer
from app import md08_f5n_r4g_observer as observer, md08_f5n_r4g_terminal as terminal
from app import md08_f5d_ops as ops
from app.md08_f5d_evidence import encode
from app.md08_f5n_authority import validate_process_identity
from app import md08_f5n_r4g_machine as machine
import test_md08f5n_r4gr4 as r4
import test_md08f5n_r4gr12_r4 as r12

HEX="a"*64
BOOT="12345678-1234-1234-1234-123456789abc"


def identity(pid):
    return {"pid":pid,"start":"1","boot":BOOT}


class Identity(TestCase):
    def test_exact(self):self.assertEqual(validate_process_identity(identity(3)),identity(3))
    def test_partial(self):
        with self.assertRaises(tx.Hold):validate_process_identity({"pid":3})
    def test_boolean(self):
        with self.assertRaises(tx.Hold):validate_process_identity({**identity(3),"pid":True})
    def test_zero_start(self):
        with self.assertRaises(tx.Hold):validate_process_identity({**identity(3),"start":"0"})
    def test_invalid_boot(self):
        with self.assertRaises(tx.Hold):validate_process_identity({**identity(3),"boot":"bad"})
    def test_terminal_pid_alias(self):
        f=r4.TerminalReceipt();f.setUp();f.witness["witness_process"]=f.receipt["monitor"]["monitor"]
        with self.assertRaisesRegex(tx.Hold,"PROCESS_ALIAS"):f.check()
    def test_terminal_cross_boot(self):
        f=r4.TerminalReceipt();f.setUp();f.witness["witness_process"]["boot"]="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        with self.assertRaisesRegex(tx.Hold,"PROCESS_ALIAS"):f.check()
    def test_witness_review_original_pin(self):
        f=r4.TerminalReceipt();f.setUp()
        original={"run":HEX,"cluster":"123","generation":HEX,"process":f.witness["witness_process"],
                  "backend_pid":8,"born":f.witness["witness_born"],"production_admission":"HOLD"}
        pin=ops.digest(encode(original));f.witness["witness_pin"]=pin
        self.assertEqual(terminal.verify_witness_review(original,f.receipt,expected_pin=pin),pin)
        with self.assertRaisesRegex(tx.Hold,"WITNESS_REVIEW"):
            terminal.verify_witness_review({**original,"backend_pid":9},f.receipt,expected_pin=pin)


class Deadline(TestCase):
    def run_worker(self,work,**kw):
        wall,mono=time.time(),time.monotonic()
        return ind._bounded_work(work,wall+1.8,mono+1.8,hard_end=(wall+2,mono+2),
                                 return_value=True,**kw)
    def test_shorten_and_return(self):
        def work():
            ind.tighten_worker_deadline(time.time()+.7,time.monotonic()+.7)
            return HEX
        self.assertEqual(self.run_worker(work,deadline_updates=True),HEX)
    def test_shorten_and_hang(self):
        start=time.monotonic()
        def work():
            ind.tighten_worker_deadline(time.time()+.5,time.monotonic()+.5)
            time.sleep(10)
        with self.assertRaises((tx.Hold,TimeoutError)):self.run_worker(work,deadline_updates=True)
        self.assertLess(time.monotonic()-start,1.4)
    def test_cannot_extend(self):
        def work():
            ind.tighten_worker_deadline(time.time()+10,time.monotonic()+10)
            return HEX
        with self.assertRaisesRegex(tx.Hold,"DEADLINE_UPDATE"):self.run_worker(work,deadline_updates=True)
    def test_cannot_signal_without_optin(self):
        def work():
            ind.tighten_worker_deadline(time.time()+.7,time.monotonic()+.7)
            return HEX
        with self.assertRaisesRegex(tx.Hold,"DEADLINE_CHANNEL"):self.run_worker(work)
    def test_nested_worker_cannot_inherit_channel(self):
        def work():
            def nested():
                ind.tighten_worker_deadline(time.time()+.7,time.monotonic()+.7)
                return HEX
            return ind._bounded_work(nested,time.time()+.8,time.monotonic()+.8)
        with self.assertRaisesRegex(tx.Hold,"DEADLINE_CHANNEL"):self.run_worker(work,deadline_updates=True)


class Closure(TestCase):
    def test_caller_pin_not_authority(self):
        raw={"validation-complete.json":b"x","validation-capture.json":b"y","validation-reservation.json":b"z"}
        reviewed={"source_sha":HEX}
        with patch.object(archive,"_input",return_value=(reviewed,HEX)),patch.object(archive,"_sources",return_value=(raw,{},HEX)),patch.object(v,"_read",side_effect=FileNotFoundError),patch.object(archive,"verify_prior_archive") as verify:
            with self.assertRaises(FileNotFoundError):archive.reviewed_originals(HEX,HEX)
            verify.assert_not_called()
    def test_closure_wrong_archive(self):
        raw={"validation-complete.json":b"x","validation-capture.json":b"y","validation-reservation.json":b"z"}
        reviewed={"source_sha":HEX}
        closure={"purpose":"F5N_R4G_INDEPENDENT_CLOSURE_V1","run":HEX,
            "complete_sha":ops.digest(b"x"),"archive_sha":"b"*64,
            "worker_reaped":True,"owned_sessions_absent":True,"production_admission":"HOLD"}
        data=encode(closure)
        with patch.object(archive,"_input",return_value=(reviewed,HEX)),patch.object(archive,"_sources",return_value=(raw,{},HEX)),patch.object(v,"_read",return_value=data),patch.object(archive.site,"_root_pin",return_value=ops.digest(data)),patch.object(archive,"verify_prior_archive") as verify:
            with self.assertRaisesRegex(tx.Hold,"CLOSURE_PIN"):archive.reviewed_originals(HEX,HEX)
            verify.assert_not_called()


class Roles(TestCase):
    def setUp(self):
        self.m={"run":HEX,"host_namespaces":{"net":"net:[1]"}}
        self.r={"source":"10.0.0.2","db_ip":"10.0.0.1","clients":{
            "backend":{"address":"10.0.0.3"},"md06":{"address":None},"backup":{"address":None}}}
        addresses={"backend":"10.0.0.3","md06":None,"backup":None,"relay":"10.0.0.2","comparison":"10.0.0.3"}
        self.value={"run":HEX,"manifest":ops.digest(encode(self.m)),"checker":identity(1),
            "roles":{k:{"process":identity(i+2),"net":f"net:[{i+5}]","address":a}
                     for i,(k,a) in enumerate(addresses.items())},"production_admission":"HOLD"}
    def test_exact(self):self.assertEqual(peer.validate_topology(self.value,self.m,self.r),self.value)
    def test_wrong_source(self):
        self.value["roles"]["relay"]["address"]="10.0.0.3"
        with self.assertRaisesRegex(tx.Hold,"PEER_ADDRESS"):peer.validate_topology(self.value,self.m,self.r)
    def test_host_net(self):
        self.value["roles"]["relay"]["net"]="net:[1]"
        with self.assertRaisesRegex(tx.Hold,"PEER_NAMESPACE"):peer.validate_topology(self.value,self.m,self.r)
    def test_shared_distinct_source_net(self):
        self.value["roles"]["relay"]["net"]=self.value["roles"]["comparison"]["net"]
        with self.assertRaisesRegex(tx.Hold,"NAMESPACE_ALIAS"):peer.validate_topology(self.value,self.m,self.r)
    def test_same_process(self):
        self.value["roles"]["relay"]["process"]=self.value["roles"]["comparison"]["process"]
        with self.assertRaisesRegex(tx.Hold,"PROCESS_ALIAS"):peer.validate_topology(self.value,self.m,self.r)
    def test_live_entrypoints_remain_off(self):
        with self.assertRaisesRegex(tx.Hold,"OWNER_OFF"):owner._review(HEX)
        with self.assertRaisesRegex(tx.Hold,"PEER_OFF"):peer._review(self.m,self.r)
        with self.assertRaisesRegex(tx.Hold,"OBSERVER_OFF"):observer._scope(self.m)


class SharedEngineFaults(TestCase):
    """Synthetic boundaries, real shared orchestration/one-shot journal."""
    def run_case(self,step):
        with tempfile.TemporaryDirectory() as tmp:
            m=Mock();m.root=Path(tmp);m.review_sha=HEX;m.locks.return_value=nullcontext()
            m.quiet.return_value=True;m.budget=None
            m.deadline_ready=None
            def arm():m.budget=d.Deadline.reserve(time.time()+59,time.monotonic()+59,time.time()-.01)
            m.arm_budget.side_effect=arm
            b=Mock();b.mutation_started=False
            history=Mock();handoff=Mock()
            def precheck(reserve):
                if step=="before_reservation":raise tx.Hold("PRECHECK_BLOCKED")
                reserve()
                if step=="after_reservation":raise tx.Hold("PRECHECK_BLOCKED")
                return "plan"
            def install(plan):
                if step=="before_mutation":raise tx.Hold("FORWARD_BLOCKED")
                b.mutation_started=True
                if step in ("forward","handoff","inverse"):raise tx.Hold("FORWARD_BLOCKED")
            b.precheck.side_effect=precheck;b.install.side_effect=install
            b.inverse.return_value="VERIFIED"
            if step=="handoff":handoff.side_effect=tx.Hold("WITNESS_MISSING")
            if step=="inverse":b.inverse.side_effect=tx.Hold("INVERSE_BLOCKED")
            if step=="history":history.side_effect=tx.Hold("HISTORY_DRIFT")
            def attempt(machine):ops.once(machine.root/n.ATTEMPT,encode({"run":HEX}))
            if step=="before_reservation":
                with self.assertRaisesRegex(tx.Hold,"PRECHECK_BLOCKED"):n._execute_once(m,b,attempt,history,before_inverse=handoff)
                self.assertFalse((m.root/n.ATTEMPT).exists());b.install.assert_not_called();return
            outcome=n._execute_once(m,b,attempt,history,before_inverse=handoff)
            self.assertTrue((m.root/n.ATTEMPT).exists())
            with self.assertRaisesRegex(tx.Hold,"TRANSITION_REPLAY"):n._execute_once(m,b,attempt,history,before_inverse=handoff)
            if step in ("after_reservation","before_mutation","handoff"):
                b.inverse.assert_not_called()
            if step=="forward":
                b.inverse.assert_called_once_with("plan");self.assertEqual(outcome.inverse,"VERIFIED")
            if step=="inverse":self.assertEqual(outcome.inverse,"HOLD_INVERSE_BLOCKED")
            if step=="history":self.assertEqual(outcome.stage,"FINAL")
            if step=="normal":self.assertEqual(outcome.status,"PASS_DB_TRANSITION_ONLY")
            if step!="after_reservation":
                self.assertEqual(json.loads((m.root/n.RESULT).read_bytes())["status"],"HOLD")
    def test_before_reservation(self):self.run_case("before_reservation")
    def test_after_reservation(self):self.run_case("after_reservation")
    def test_before_mutation(self):self.run_case("before_mutation")
    def test_forward(self):self.run_case("forward")
    def test_handoff(self):self.run_case("handoff")
    def test_inverse(self):self.run_case("inverse")
    def test_history(self):self.run_case("history")
    def test_normal(self):self.run_case("normal")


class ConfigOwnerFilesystem(TestCase):
    """Actual file CAS/inode/journal with emulated POSIX ACL xattr.
    This runner maps only UID1000, so UID70 kernel ACL is not measurable.
    No live gate, root review or real database session.
    """
    def run_owner(self,fault):
        from app import md08_f5i_access as access
        ConfigAccess=access.ConfigAccess
        uid=os.geteuid()
        if not access.valid_uid(uid):
            self.skipTest("nonroot temporary file owner required")
        acl={}
        def key(fd):
            st=os.fstat(fd);return st.st_dev,st.st_ino
        def install(policy,fd,*,directory):
            acl[key(fd)]=policy.acl(directory)
            os.fchmod(fd,policy.mode(directory))
        def xattr(fd,name):
            return acl.get(key(fd)) if name==access.ACL else None
        with patch.object(ConfigAccess,"_install",install),patch.object(access,"_xattr",xattr):
            self.exercise_owner(fault,ConfigAccess(uid,70 if uid!=70 else 71))

    def exercise_owner(self,fault,policy):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);config=root/"config";config.mkdir(mode=0o700)
            journal=root/"journals";journal.mkdir(mode=0o700)
            (journal/("run-"+HEX)).mkdir(mode=0o700)
            fd=os.open(config,os.O_DIRECTORY|os.O_RDONLY)
            try:policy.publish_new_directory(fd)
            finally:os.close(fd)
            old=tx.Config(b"old hba",b"old tls");new=tx.Config(b"new hba",b"new tls")
            for name,raw in (("pg_hba.conf",old.hba),("md08-tls.conf",old.tls),("postgresql.conf",b"original")):
                fd=os.open(config/name,os.O_CREAT|os.O_EXCL|os.O_RDWR,0o600)
                try:os.write(fd,raw);policy.publish_new_file(fd)
                finally:os.close(fd)
            review={"binding":{"review_sha":HEX,"db_cid":HEX,"sql_generation":HEX},
                    "baseline_hba":ops.digest(old.hba),"baseline_tls":ops.digest(old.tls),
                    "candidate_hba":ops.digest(new.hba),"candidate_tls":ops.digest(new.tls)}
            phase="forward"
            obj=None
            def read(path):
                if path.name.startswith("owner-phase-"):
                    return encode({"run":HEX,"phase":phase,"owner_pin":HEX,
                        "wall_end":time.time()+10,"mono_end":time.monotonic()+10})
                return encode({"run":HEX,"phase":phase,"intent":ops.digest(encode(obj.ownership.pending_reload)),
                    "epoch":2 if phase=="forward" else 3,"generation":"b"*64 if phase=="forward" else "c"*64,
                    "production_admission":"HOLD"})
            with patch.object(owner,"ROOT",root),patch.object(owner,"CONFIG",config),patch.object(owner,"JOURNALS",journal),patch.object(owner,"_review",return_value=(review,HEX)),patch.object(owner,"_root_control",side_effect=read),patch.object(owner,"ConfigAccess",return_value=policy) as policy_factory:
                obj=owner.ConfigOwner(HEX,1,HEX,time.time()+54,time.monotonic()+54)
                policy_factory.assert_called_once_with(1000,70)
                if fault=="target":
                    with self.assertRaisesRegex(tx.Hold,"OWNER_TARGET"):obj.publish_phase(phase,old,tx.Config(b"other",new.tls))
                    self.assertEqual((config/"pg_hba.conf").read_bytes(),old.hba);return
                if fault=="foreign":
                    (config/"unexpected").write_bytes(b"x")
                    with self.assertRaisesRegex(tx.Hold,"OWNER_FILE_SET"):obj.publish_phase(phase,old,new)
                    self.assertEqual((config/"pg_hba.conf").read_bytes(),old.hba);return
                obj.publish_phase(phase,old,new)
                self.assertEqual((config/"pg_hba.conf").read_bytes(),new.hba)
                if fault=="pending":
                    with self.assertRaisesRegex(tx.Hold,"OWNER_PHASE"):obj.publish_phase("inverse",new,old)
                    self.assertEqual((config/"pg_hba.conf").read_bytes(),new.hba);return
                obj.finish_reload(2,"b"*64)
                phase="inverse"
                obj.publish_phase(phase,new,old)
                obj.finish_reload(3,"c"*64)
                self.assertEqual((config/"pg_hba.conf").read_bytes(),old.hba)
                self.assertEqual((config/"md08-tls.conf").read_bytes(),old.tls)
                self.assertEqual((config/"postgresql.conf").read_bytes(),b"original")
                self.assertEqual(len(obj.ownership.records),12)
    def test_forward_inverse_actual_cas(self):self.run_owner(None)
    def test_wrong_target_before_mutation(self):self.run_owner("target")
    def test_foreign_file_blocks(self):self.run_owner("foreign")
    def test_pending_reload_blocks_inverse(self):self.run_owner("pending")


class ObserverAndArchive(TestCase):
    def test_commit_request_rejects_wrong_generation(self):
        m={"run":HEX}
        reviewed={"manifest_sha":HEX}
        req={"run":HEX,"manifest":HEX,"review":HEX,"intent":{"review_sha":HEX,"sql_generation":"b"*64},
             "generation":HEX,"expires":time.time()+1,"mono_end":time.monotonic()+1}
        with self.assertRaisesRegex(tx.Hold,"OBSERVER_REQUEST"):
            observer._request(req,m,reviewed,HEX)
    def test_commit_request_rejects_expired(self):
        m={"run":HEX}
        req={"run":HEX,"manifest":HEX,"review":HEX,"intent":{"review_sha":HEX,"sql_generation":HEX},
             "generation":HEX,"expires":time.time()-1,"mono_end":time.monotonic()+1}
        with self.assertRaisesRegex(tx.Hold,"OBSERVER_WINDOW"):
            observer._request(req,m,{"manifest_sha":HEX},HEX)
    def test_commit_request_handoff_bounded(self):
        m={"run":HEX}
        req={"run":HEX,"manifest":HEX,"review":HEX,"intent":{"review_sha":HEX,"sql_generation":HEX},
             "generation":HEX,"expires":time.time()+1,"mono_end":time.monotonic()+1}
        observer._request(req,m,{"manifest_sha":HEX},HEX)
    def test_observer_original_replacement(self):
        from app.md08_f5n_prearm import _sig
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);file=root/observer.NAME
            val={"status":"committed"};raw=encode(val);file.write_bytes(raw)
            client=observer.CommitObserver({"run":HEX})
            client.original=(raw,ops.digest(raw),_sig(file.lstat()))
            with patch.object(observer,"_scope",return_value=root),patch.object(v,"_read",side_effect=lambda p,c:p.read_bytes()):
                self.assertTrue(client.matches(val))
                replacement=root/"other";replacement.write_bytes(raw);os.replace(replacement,file)
                self.assertFalse(client.matches(val))
    def _live_session_originals(self):
        helper=r12.R12R4(methodName="test_clean_publish_and_readback")
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        _root,_ledger,observer,_published=helper._clean()
        machine.publish_session_originals(r12._manifest(),observer)
        return {
            "session-final.json":(observer/"session-final.json").read_bytes(),
            "session-originals.json":(observer/"session-originals.json").read_bytes(),
        }
    def test_copied_terminal_witness_not_original(self):
        originals=self._live_session_originals()
        candidate={"scenario":"forward_verified"}
        raw={"validation-capture.json":encode({"candidate":candidate})}
        names={"fault.json","session-ledger-bundle.json","terminal.root-receipt","terminal.witness-review.json",
               "forward.root-proof","forward.root-proof-attempt","forward.root-witness","forward.root-catalog","forward.root-catalog-attempt"}
        independent={name:b"x" for name in names}
        independent.update(originals)
        with patch.object(archive.trace,"_read_complete_archive",side_effect=[(raw,HEX),(independent,HEX)]),patch.object(v,"_read",return_value=b"real"),patch.object(archive.site,"_root_pin",return_value=ops.digest(b"real")):
            with self.assertRaisesRegex(tx.Hold,"WITNESS_ORIGINAL_PIN"):
                archive._sources(HEX,{"source_sha":HEX,"independent_sha":HEX})
    def test_copied_ledger_not_original(self):
        from app import md08_f5n_r4g_sessions as sessions
        originals=self._live_session_originals()
        candidate={"scenario":"forward_verified"}
        raw={"validation-capture.json":encode({"candidate":candidate})}
        names={"fault.json","session-ledger-bundle.json","terminal.root-receipt","terminal.witness-review.json",
               "forward.root-proof","forward.root-proof-attempt","forward.root-witness","forward.root-catalog","forward.root-catalog-attempt"}
        independent={name:b"{}" for name in names}
        independent.update(originals)
        with patch.object(archive.trace,"_read_complete_archive",side_effect=[(raw,HEX),(independent,HEX)]),patch.object(v,"_read",return_value=b"{}"),patch.object(archive.site,"_root_pin",return_value=ops.digest(b"{}")),patch.object(sessions,"read_validation_bundle",return_value={"actual":"original"}):
            with self.assertRaisesRegex(tx.Hold,"ORIGINAL_LEDGER_DRIFT"):
                archive._sources(HEX,{"source_sha":HEX,"independent_sha":HEX,"review":{}})
