"""R7 original-source and publication boundary: only synthetic private files.

Actual inotify, stat, config CAS, original-source hashes and fixture receipt
validation; no production files, DB, Docker, KIS or approvals.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import json
import os
from pathlib import Path
import tempfile
import time
from unittest import TestCase
from unittest.mock import patch, Mock

from app import md08_f5n_ready as r, md08_f5n_measured as m
from app import md08_f5n_md06 as md06, md08_f5n_authority as authority
from app import md08_f5d_ops as ops, md08_f5d_transition as tx
from app import md08_md06_ops_refresh as link
from app import md08_f5i_access as access
from app import md08_f5n_ownership as own, md08_f5n_transition as n
from app import md08_f5n_deadline as deadline
from app.md08_c4b_oneshot import load_and_bind_linked_snapshot_for_worker
from app.md08_f5d_evidence import encode
from app.md08_md06_ro_projection import GENERATION_NAME, REQUIRED_NAMES
from app.md08_md06_observation_writer import HOST_OBSERVATION_FILENAME
import test_md08f5n_r4er3 as prior
import test_md08f5n_r4er6 as r6
import test_md08f5n_r1r2 as files

ERRORS=(tx.Hold,link.OpsRefreshError,OSError)


class WholeSourceTests(TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.config=self.root/"review";self.config.mkdir(mode=0o700)
        self.projection=self.root/"projection";self.shared=self.root/"shared"
        self.proof,self.source=prior.SourceTests().refresh_fixture(time.time())
        self.snapshot,self.doc,self.digests=prior.live_sources(self.projection,self.shared,self.source)
        self.proof["purpose"]=r.REFRESH_PURPOSE
        self.doc.update(md06_previous_projection=self.proof["prior_projection"],
                        md06_refresh_receipt=self.proof["refresh"])
        self.anchor=self.root/"root-refresh-pin"
        self._write_evidence()

    def _write_evidence(self):
        raw=encode(self.source)
        self.proof["source_receipt"]=ops.digest(raw)
        self.pin=ops.digest(encode(self.proof))
        for path,data in ((self.config/"r7-refresh-source.json",raw),
                          (self.config/"r7-refresh.json",encode(self.proof)),
                          (self.anchor,self.pin.encode())):
            path.write_bytes(data);path.chmod(0o600)

    def check(self,callback=None,pin_read=None,guard=lambda:None):
        # Only privileged root pathname trust is simulated; verify actual
        # private receipt bytes, digests and source files with production code.
        reader=pin_read or (lambda path:path.read_text())
        with patch.object(r,"REFRESH_ANCHOR",self.anchor),patch.object(r.site,"_root_pin",side_effect=reader):
            with r.live_refresh_guard(self.config,self.doc,self.snapshot,self.projection,self.shared,
                    self.pin,guard=guard) as final:
                if callback is not None:callback()
                return final()

    def path(self,name):
        return (self.shared if name in (HOST_OBSERVATION_FILENAME,link.OPS_LINK_FILENAME)
                else self.projection)/name

    def test_six_independently_pinned_originals_pass(self):
        self.assertEqual(m.refresh_source_digests(encode(self.source),self.proof),self.digests)
        before={n:(p.read_bytes(),p.stat().st_ino) for n in self.digests for p in [self.path(n)]}
        self.assertTrue(self.check())
        self.assertEqual(before,{n:(p.read_bytes(),p.stat().st_ino)
                                 for n in self.digests for p in [self.path(n)]})

    def test_prior_r6_receipt_not_promoted(self):
        self.source["purpose"]="F5N_R6_LINKED_SNAPSHOT_SOURCE_V1"
        self._write_evidence()
        with self.assertRaisesRegex(tx.Hold,"REFRESH_SOURCE"):self.check()

    def test_prior_r6_timing_source_not_promoted(self):
        summary,source=prior.SourceTests().timing_fixture()
        source["purpose"]="F5N_R6_REAL_PATH_TIMELINES_V1"
        summary["source_receipt"]=ops.digest(encode(source))
        with self.assertRaisesRegex(tx.Hold,"TIMING_SOURCE"):m.timing_source(encode(source),summary)

    def test_original_manifest_missing_from_archive(self):
        del self.source["after"]["manifest_raw"];self._write_evidence()
        with self.assertRaisesRegex(tx.Hold,"REFRESH_CAPTURE"):self.check()

    def test_wrong_archived_manifest_generation(self):
        manifest=json.loads(self.source["after"]["manifest_raw"]);manifest["generation_id"]="other"
        self.source["after"]["manifest_raw"]=json.dumps(manifest);self._write_evidence()
        with self.assertRaisesRegex(tx.Hold,"MANIFEST_BINDING"):self.check()

    def test_wrong_archived_manifest_payload_digest(self):
        manifest=json.loads(self.source["after"]["manifest_raw"])
        manifest["files"]["md06-last-US.json"]="a"*64
        self.source["after"]["manifest_raw"]=json.dumps(manifest);self._write_evidence()
        with self.assertRaisesRegex(tx.Hold,"MANIFEST_BINDING"):self.check()

    def test_wrong_archived_manifest_written_at(self):
        manifest=json.loads(self.source["after"]["manifest_raw"]);manifest["written_at"]=None
        self.source["after"]["manifest_raw"]=json.dumps(manifest);self._write_evidence()
        with self.assertRaisesRegex(tx.Hold,"MANIFEST_CLOCK"):self.check()

    def test_live_reserialized_manifest_rejected(self):
        p=self.path(GENERATION_NAME)
        p.write_bytes(p.read_bytes()+b" ")
        with self.assertRaisesRegex(tx.Hold,"SOURCE_PIN_DRIFT"):self.check()

    def test_missing_observation_before_watch(self):
        self.path(HOST_OBSERVATION_FILENAME).unlink()
        with self.assertRaises(ERRORS):self.check()

    def test_missing_manifest_before_watch(self):
        self.path(GENERATION_NAME).unlink()
        with self.assertRaises(ERRORS):self.check()

    def test_changed_projection_before_watch(self):
        self.path("md06-last-KR.json").write_bytes(b'{"changed":true}')
        with self.assertRaisesRegex(tx.Hold,"SOURCE_PIN_DRIFT"):self.check()

    def test_reproduced_observation_deleted_on_last_pin_read(self):
        count=[0]
        def read(path):
            count[0]+=1
            if count[0]==3:self.path(HOST_OBSERVATION_FILENAME).unlink()
            return path.read_text()
        with self.assertRaises(ERRORS):self.check(pin_read=read)
        self.assertEqual(count[0],3)
        self.assertFalse(self.path(HOST_OBSERVATION_FILENAME).exists())

    def test_each_source_mutation_after_initial_reads_rejected(self):
        for name in self.digests:
            with self.subTest(name=name):
                p=self.path(name);before=p.read_bytes()
                with self.assertRaises(ERRORS):self.check(lambda:p.write_bytes(before+b" "))
                p.write_bytes(before)

    def test_each_source_same_bytes_replacement_rejected(self):
        for name in self.digests:
            with self.subTest(name=name):
                p=self.path(name)
                def race():
                    tmp=p.with_name(".replacement")
                    tmp.write_bytes(p.read_bytes());tmp.chmod(0o600);tmp.replace(p)
                with self.assertRaises(ERRORS):self.check(race)

    def test_each_source_mutate_restore_rejected(self):
        for name in self.digests:
            with self.subTest(name=name):
                p=self.path(name);before=p.read_bytes()
                def race():
                    p.write_bytes(before+b" ");p.write_bytes(before)
                with self.assertRaises(ERRORS):self.check(race)

    def test_projection_foreign_entry_appears_and_disappears(self):
        p=self.projection/".unexpected"
        def race():
            p.write_bytes(b"x");p.unlink()
        with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):self.check(race)

    def test_projection_foreign_entry_before_watch_refused(self):
        (self.projection/".unexpected").write_bytes(b"x")
        with self.assertRaisesRegex(tx.Hold,"PROJECTION_SET"):self.check()

    def test_observation_hardlink_rejected(self):
        os.link(self.path(HOST_OBSERVATION_FILENAME),self.shared/"other")
        with self.assertRaisesRegex(tx.Hold,"SOURCE_IDENTITY"):self.check()

    def test_projection_symlink_rejected(self):
        p=self.path("md06-last-US.json")
        target=self.root/"nonproject";target.write_bytes(p.read_bytes())
        p.unlink();p.symlink_to(target)
        with self.assertRaisesRegex(tx.Hold,"SOURCE_PATH"):self.check()

    def test_wrong_observation_file_mode_refused(self):
        self.path(HOST_OBSERVATION_FILENAME).chmod(0o640)
        with self.assertRaisesRegex(tx.Hold,"SOURCE_IDENTITY"):self.check()

    def test_snapshot_observation_bytes_not_adopted(self):
        self.snapshot=replace(self.snapshot,observation_raw=b"foreign")
        with self.assertRaises(tx.Hold):self.check()

    def test_manifest_freshness_cannot_extend(self):
        with patch.object(md06,"MAX_GENERATION_AGE",timedelta(seconds=0)):
            with self.assertRaisesRegex(tx.Hold,"GENERATION_STALE"):self.check()

    def test_final_guard_time_charged_and_no_retry_after_failure(self):
        with patch.object(r,"REFRESH_ANCHOR",self.anchor),patch.object(r.site,"_root_pin",side_effect=lambda p:p.read_text()):
            expired=[False]
            def guard():
                if expired[0]:raise tx.Hold("EXPIRED")
            with r.live_refresh_guard(self.config,self.doc,self.snapshot,self.projection,self.shared,
                    self.pin,guard=guard) as final:
                expired[0]=True
                with self.assertRaisesRegex(tx.Hold,"EXPIRED"):final()
                expired[0]=False
                with self.assertRaisesRegex(tx.Hold,"CHECK_REUSE"):final()

    def test_projection_change_after_final_link_identity(self):
        original=link.verify_ops_link_identity
        p=self.path("md06-schedule.json")
        def race(path,identity):
            original(path,identity)
            p.write_bytes(b"foreign")
        with patch.object(link,"verify_ops_link_identity",side_effect=race):
            with self.assertRaisesRegex(tx.Hold,"FENCE_MUTATION"):self.check()


    def _worker_sources(self):
        for item in (self.source["before"],self.source["after"]):
            stamp=item["observation"]
            fire=(datetime.fromisoformat(stamp)+timedelta(hours=1)).isoformat()
            item["schedule"]=json.dumps({"enabled":True,"allow_new_token":False,"backend_image":"synthetic"})
            for key in ("last_kr","last_us"):
                item[key]=json.dumps({"market":key[-2:].upper(),"recorded_at":stamp,"status":"SUCCESS"})
            obs=json.loads(item["observation_raw"])
            block={"clarity":"KNOWN","timer_active":True,"service_active":False,
                   "unit_file_state":"enabled","next_fire_at":fire}
            obs.update(KR=block,US=block,backup={**block,"imminent":False,"observed_at":stamp})
            item["observation_raw"]=json.dumps(obs)
            manifest=json.loads(item["manifest_raw"])
            manifest["files"]={name:ops.digest(item[key].encode()) for name,key in
                    (("md06-schedule.json","schedule"),("md06-last-KR.json","last_kr"),
                     ("md06-last-US.json","last_us"))}
            item["manifest_raw"]=json.dumps(manifest)
        self.proof["prior_projection"]=m._snapshot(self.source["before"])
        self.proof["projection"]=m._snapshot(self.source["after"])
        self.snapshot,self.doc,self.digests=prior.live_sources(self.projection,self.shared,self.source)
        self.doc.update(md06_previous_projection=self.proof["prior_projection"],
                        md06_refresh_receipt=self.proof["refresh"])
        self._write_evidence()

    def test_actual_worker_linked_parser_and_independent_guard_agree(self):
        self._worker_sources()
        loaded=load_and_bind_linked_snapshot_for_worker(projection_dir=self.projection,
            kis_shared_dir=self.shared,now=datetime.now(timezone.utc),run_budget_seconds=90)
        self.assertEqual(loaded,self.snapshot)
        self.snapshot=loaded
        self.assertTrue(self.check())

    def _machine(self):
        machine=object.__new__(n.TransitionMachine)
        machine.config=self.config;machine.prearm_document=self.doc
        machine.paths=SimpleNamespace(md06_ro=self.projection,kis_shared=self.shared)
        machine.deadline_ready=Mock(spec=r.Checker)
        machine.deadline_ready.bound={"refresh_evidence":self.pin}
        machine.check_trust=Mock();machine.require_budget=Mock(return_value=100.)
        machine.io_timeout=lambda v:v
        machine.root=self.root/"journal";machine.root.mkdir(mode=0o700)
        machine.review={"projection":self.doc["projection"],"expires":time.time()+100}
        machine.held=[(self.root,i) for i in range(3)]
        machine.window_end=None;machine.window_monotonic_end=None
        machine.budget=None;machine.latest_snapshot=None
        machine.deadline=time.monotonic()+100
        return machine

    def test_quiet_covers_slow_scheduler_observation(self):
        self._worker_sources()
        machine=self._machine()
        def schedule(*args,**kwargs):
            self.path(HOST_OBSERVATION_FILENAME).unlink()
            units={}
            for timer,service in ops.UNITS.items():
                units[timer]={"Id":timer,"LoadState":"loaded","ActiveState":"active","SubState":"waiting",
                              "due_epoch":int(time.time())+3600,"Unit":service}
                units[service]={"Id":service,"LoadState":"loaded","ActiveState":"inactive","SubState":"dead"}
            return units,[]
        with patch.object(r,"REFRESH_ANCHOR",self.anchor),patch.object(r.site,"_root_pin",side_effect=lambda p:p.read_text()),patch.object(n,"_same_file"),patch.object(n.subprocess,"run",return_value=SimpleNamespace(stdout=b"",stderr=b"")),patch.object(deadline,"schedule",side_effect=schedule):
            with self.assertRaises(ERRORS):machine.quiet()
        self.assertIsNone(machine.latest_snapshot)
        self.assertIsNone(machine.window_end)

    def test_arm_guard_drift_does_not_publish_budget(self):
        self._worker_sources()
        machine=self._machine()
        machine.window_end=self.snapshot.observation_written_at.timestamp()+60
        machine.window_monotonic_end=time.monotonic()+100
        original=r.final_window
        def race(*args,**kwargs):
            budget=original(*args,**kwargs)
            self.path("md06-last-KR.json").write_bytes(b"foreign")
            return budget
        with patch.object(r,"REFRESH_ANCHOR",self.anchor),patch.object(r.site,"_root_pin",side_effect=lambda p:p.read_text()),patch.object(r,"final_window",side_effect=race):
            with self.assertRaises(ERRORS):machine.arm_budget()
        self.assertIsNone(machine.budget)


class WholePublicationTests(TestCase):
    def setUp(self):
        self.fixture=r6.PublicationBoundaryTests()
        self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.b=self.fixture.b
        self.paths=self.b.machine.paths

    def _race(self,change,phase="forward"):
        original=access.read_file
        fired=[False]
        def race(fd,name,policy):
            result=original(fd,name,policy)
            if (hasattr(self.b,"_publication_witness") and self.b._publication_witness is None
                and name==self.b.hba.name and not fired[0]):
                change();fired[0]=True
            return result
        with patch.object(access,"read_file",side_effect=race):
            with self.assertRaises(ERRORS):
                if phase=="forward":self.fixture.f.swap_hba()
                else:self.b._swap(self.b.hba,self.fixture.f.candidate.hba,files.BEFORE.hba,
                                  tx.Config(self.fixture.f.candidate.hba,files.BEFORE.tls))
        self.assertTrue(fired[0])
        self.assertFalse((self.b.machine.root/own.slot(phase,"hba","receipt")).exists())

    def test_reproduced_projection_drift_during_final_cas(self):
        p=self.paths.md06_ro/"md06-schedule.json"
        self._race(lambda:p.write_bytes(b"foreign"))
        self.assertEqual(p.read_bytes(),b"foreign")
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)

    def test_observation_deleted_during_final_cas(self):
        p=self.paths.kis_shared/HOST_OBSERVATION_FILENAME
        self._race(p.unlink)
        self.assertFalse(p.exists())
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)

    def test_manifest_same_bytes_replaced_during_final_cas(self):
        p=self.paths.md06_ro/GENERATION_NAME
        def change():
            q=p.with_name(".new");q.write_bytes(p.read_bytes());q.chmod(0o600);q.replace(p)
        self._race(change)
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)

    def test_drift_before_fence_registration_refused(self):
        p=self.paths.md06_ro/"md06-last-US.json"
        p.write_bytes(b"foreign")
        with self.assertRaisesRegex(tx.Hold,"SOURCE_PIN_DRIFT"):self.fixture.f.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)
        self.assertFalse(self.fixture.receipt())

    def test_drift_during_authority_revalidation_refused(self):
        p=self.paths.md06_ro/"md06-last-KR.json"
        def race(*args):
            p.write_bytes(b"foreign")
            return self.fixture.witness,10.
        with patch.object(authority,"state",side_effect=race):
            with self.assertRaises(ERRORS):self.fixture.f.swap_hba()
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)
        self.assertFalse(self.fixture.receipt())

    def test_inverse_drift_no_unowned_rollback_or_receipt(self):
        self.fixture.f.swap_hba()
        self.b._owned_config().enter("inverse")
        self.b._phase="inverse"
        self.fixture.witness["phase"]="inverse"
        # Same exact forward owner and reviewed source, inverse only.
        p=self.paths.md06_ro/"md06-last-KR.json"
        self._race(lambda:p.write_bytes(b"foreign"),phase="inverse")
        self.assertEqual(self.b.hba.read_bytes(),self.fixture.f.candidate.hba)
        self.assertTrue(self.fixture.receipt())

    def test_owner_check_after_last_source_identity_io(self):
        original=link.verify_ops_link_identity
        owner_lost=[False]
        def drop(path,identity):
            original(path,identity)
            owner_lost[0]=True
        def owners(*args):
            if owner_lost[0]:raise tx.Hold("OWNER_DRIFT")
        with patch.object(link,"verify_ops_link_identity",side_effect=drop),patch.object(authority,"verify_publication_owners",side_effect=owners):
            with self.assertRaisesRegex(tx.Hold,"OWNER_DRIFT"):self.fixture.f.swap_hba()
        self.assertTrue(owner_lost[0])
        self.assertEqual(self.b.hba.read_bytes(),files.BEFORE.hba)
        self.assertFalse(self.fixture.receipt())
