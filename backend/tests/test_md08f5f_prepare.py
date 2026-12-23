"""Synthetic data only. No DB, Docker, KIS, systemd or certificate issuance."""
from dataclasses import replace
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import md08_f5f_prepare as p, md08_f5d_site as site, md08_f5d_relay as relay
from app import md08_f5d_transition as t, md08_f5d_ops as ops

HBA = b"""local all all trust
host all all 127.0.0.1/32 trust
host all all ::1/128 trust
local replication all trust
host replication all 127.0.0.1/32 trust
host replication all ::1/128 trust
host all all all scram-sha-256
"""
CID = "d"*64
DB = "172.23.0.4"
SRC = "172.23.0.1"
BASE = t.Config(HBA, b"ssl = off\n")
PLAN = t.Plan(BASE, SRC, ops.digest(HBA), "b"*64, "c"*64)


class Prepare(unittest.TestCase):
    def setUp(self):
        self.obj = dict(Id=CID, Image=p.DB_IMAGE, State=dict(Running=True, Health=dict(Status="healthy")),
                        Config={"Labels":{"com.docker.compose.project":"foliosentry-prod",
                                          "com.docker.compose.service":"db"}},
                        NetworkSettings={"Networks":{"foliosentry-prod_private":{"IPAddress":DB}}},
                        Mounts=list(p.layout()))
        self.target = PLAN.candidate()

    def test_off(self):
        with patch("subprocess.run") as proc, patch("socket.socket") as sock:
            for fn,args in ((p.inspect_database,(None,)), (t.transition,(None,PLAN)),
                            (t.rollback_config_only,(None,PLAN)),
                            (p.independent_checks,(None,None,None,None,None))):
                with self.assertRaises(t.Hold):
                    fn(*args)
            proc.assert_not_called()
            sock.assert_not_called()

    def test_blueprint(self):
        result = p.bootstrap(PLAN)
        self.assertEqual(result["after"].hba.count(b"\n"),12)
        self.assertIn((SRC+"/32").encode(),result["after"].hba)
        self.assertEqual(result["before"],BASE)
        self.assertEqual([x["RW"] for x in result["mounts"]],[True,False,False])
        self.assertTrue(ops.hex64(p.docker_map(self.obj,CID,DB)))

    def test_bad_hba_even_if_repinned(self):
        bad = HBA.replace(b"scram-sha-256",b"trust")
        with self.assertRaisesRegex(t.Hold,"HBA_F5E"):
            p.bootstrap(replace(PLAN,before=t.Config(bad,BASE.tls),before_digest=ops.digest(bad)))

    def test_wrong_cid_image_or_network(self):
        for args in ((self.obj,CID[:12],DB),(dict(self.obj,Image="other"),CID,DB),
                     (self.obj,CID,SRC)):
            with self.assertRaises(t.Hold):
                p.docker_map(*args)

    def test_shadow_mount(self):
        self.obj["Mounts"].append(dict(Destination=str(p.HBA)))
        with self.assertRaises(t.Hold):
            p.docker_map(self.obj,CID,DB)

    def test_bad_volume(self):
        for change in (dict(Type="volume"),dict(RW=True),dict(RW=0),dict(Source="/tmp"),
                       dict(Propagation="shared")):
            self.obj["Mounts"][1] = dict(p.layout()[1],**change)
            with self.assertRaises(t.Hold):
                p.docker_map(self.obj,CID,DB)

    def test_partial_recovery(self):
        for hba in (BASE.hba,self.target.hba):
            for tls in (BASE.tls,self.target.tls):
                result = p.recovery(PLAN,t.Config(hba,tls),"PREFLIGHT_PASS",False)
                self.assertTrue(result.startswith("CHECK" if (hba,tls)==(HBA,BASE.tls) else "CONFIG_ONLY"))
        self.assertTrue(p.recovery(PLAN,self.target,PLAN.acl_digest,False).startswith("FULL_REVERSE"))

    def test_pending_precedence(self):
        self.assertEqual(p.recovery(PLAN,None,None,True),"RECONCILE_EXISTING_PENDING_ONLY")

    def test_foreign_pair_or_acl(self):
        for pair,acl in ((BASE,PLAN.acl_digest),(BASE,"unknown"),(t.Config(b"extra",BASE.tls),"PREFLIGHT_PASS")):
            with self.assertRaises(t.Hold):
                p.recovery(PLAN,pair,acl,False)

    def test_db_readback(self):
        db = Mock()
        row = (str(p.HBA),[str(p.TLS)],True,ops.digest(HBA),ops.digest(BASE.tls))
        db.execute.return_value.fetchone.return_value = row
        p.mapped_bytes(db,BASE)
        for i in range(len(row)):
            db.execute.return_value.fetchone.return_value = row[:i]+(None,)+row[i+1:]
            with self.assertRaises(t.Hold):
                p.mapped_bytes(db,BASE)

    def test_certificate_bad_input(self):
        with patch("subprocess.run") as proc, self.assertRaises(t.Hold):
            p.certificate(b"private",b"not-leaf","1"*64,None)
        proc.assert_not_called()

    def test_certificate_san_chain_and_db_pin(self):
        ca,leaf = [b"-----BEGIN CERTIFICATE-----\n"+x+b"\n-----END CERTIFICATE-----\n"
                   for x in (b"YWJj",b"ZGVm")]
        db = Mock()
        db.execute.return_value.fetchone.return_value = (ops.digest(leaf),True)
        with patch("subprocess.run") as proc, patch("ssl.PEM_cert_to_DER_cert",return_value=b"public"):
            proc.return_value.returncode = 0
            proc.return_value.stdout = b"DNS:md08-db.internal"
            p.certificate(ca,leaf,ops.digest(b"public"),db)
            db.execute.return_value.fetchone.return_value = ("x",True)
            with self.assertRaisesRegex(t.Hold,"DB_CERT"):
                p.certificate(ca,leaf,ops.digest(b"public"),db)
            proc.return_value.stdout += b".invalid"
            with self.assertRaisesRegex(t.Hold,"SAN"):
                p.certificate(ca,leaf,ops.digest(b"public"),db)
            proc.return_value.returncode = 1
            with self.assertRaisesRegex(t.Hold,"CERT_CHAIN"):
                p.certificate(ca,leaf,ops.digest(b"public"),db)

    def test_source_bound(self):
        obj = Mock(target=(DB,5432),source=SRC)
        sock = Mock(family=socket.AF_INET)
        sock.getpeername.return_value = obj.target
        sock.getsockname.return_value = (SRC,123)
        relay.FixedRelay._validate_upstream(obj,sock)
        sock.getsockname.return_value = ("172.23.0.2",123)
        with self.assertRaisesRegex(t.Hold,"RELAY_SOURCE"):
            relay.FixedRelay._validate_upstream(obj,sock)

    def test_interpreter(self):
        with patch.object(sys,"prefix",sys.base_prefix),self.assertRaises(t.Hold):
            p.dedicated_environment()

    def test_projection_mismatch(self):
        machine = Mock()
        machine.paths.md06_ro.resolve.return_value = machine.paths.md06_ro
        with patch.object(p,"dedicated_environment"),patch.object(ops,"private"), \
                patch("app.md08_f5d_host.SupervisorHost.snapshot",return_value="old"),self.assertRaisesRegex(t.Hold,"PROJECTION"):
            p.prerequisites(machine,Mock(snapshot="new"))

    def test_history(self):
        s = """REVIEWED_MAIN=3b16b268a938fb028adb6643ab0d5c0c7181bb45
EXPECTED_OPERATING_GIT=b7cc604858cf3bbff35167f1a553be01a1399e83
F5E_BASELINE=MATCH
BASELINE_HOLD_ITEMS=NONE
OPS_IDENTITY_STABLE=PASS
BACKUP_MATCH_F5C=PASS
READINESS_GAPS={}
PRODUCTION_ADMISSION=HOLD
FOLIOSENTRY_MD08C5F5E_READONLY_BASELINE_MATCH""".format(",".join(p.GAPS))
        result = p.evidence_plan(s)
        self.assertEqual(result["production"],"HOLD")
        self.assertEqual(len(set(sum(result["unresolved"].values(),[]))),18)
        for bad in (s+s,s.replace("NONE","DB"),s.replace("=HOLD","=PASS"),s.replace(p.GAPS[0],"")):
            with self.assertRaises(t.Hold):
                p.evidence_plan(bad)


class Probe(unittest.TestCase):
    def setUp(self):
        self.keys = ("backend","md06","backup")
        self.review = dict(cluster="123",clients={k:dict(user="folio",address=SRC,ssl=True) for k in self.keys},
                           db_cid=CID,source=SRC,leaf_sha256="e"*64,hba_digest="b"*64,probe_challenge="f"*64)
        self.rows = [(i,99.5,"folio",SRC,True,True) for i in range(1,4)]
        self.expected = [(99.5,"folio",SRC,True)]*3

    def observe(self, generation="a"):
        clients = {k:Mock() for k in self.keys}
        for key,row in zip(self.keys,self.rows):
            clients[key].execute.return_value.fetchone.return_value = row
        db = Mock()
        identity = ("123",True,98)
        db.execute.return_value.fetchone.side_effect = [identity,*self.expected,identity]
        with patch.object(t,"TRANSITION_ENABLED",True),patch.object(site,"config_generation",side_effect=["a",generation]), \
                patch.object(site,"hba_digest",return_value="b"*64),patch.object(p.time,"time",return_value=100):
            return p.independent_checks(db,clients,self.review,99,True)

    def test_new_sessions(self):
        self.assertEqual(self.observe()["checks"],dict.fromkeys(self.keys,True))

    def test_duplicate_pid(self):
        self.rows[1] = self.rows[0]
        with self.assertRaises(t.Hold):
            self.observe()

    def test_stale_session(self):
        self.rows[0] = (1,90,*self.rows[0][2:])
        with self.assertRaises(t.Hold):
            self.observe()

    def test_wrong_cluster_session(self):
        self.expected[1] = None
        with self.assertRaises(t.Hold):
            self.observe()

    def test_generation_changed(self):
        with self.assertRaises(t.Hold):
            self.observe("changed")

    def test_writer(self):
        receipt = dict(self.observe(),db_cid=CID,pg_client_addr=SRC,leaf_sha256="e"*64)
        with self.assertRaises(t.Hold):
            p.writer_receipt(receipt,self.review,100)
        for k in ("writer_tls","plaintext_denied","wrong_source_denied","replication_denied","wrong_ca_denied"):
            receipt["checks"][k] = True
        p.writer_receipt(receipt,self.review,100)
        for bad in (dict(receipt,observed=101),dict(receipt,observed=-501),
                    dict(receipt,db_cid="x"),dict(receipt,pg_client_addr=DB)):
            with self.assertRaises(t.Hold):
                p.writer_receipt(bad,self.review,100)


class MaintenanceBoundary(unittest.TestCase):
    def setUp(self):
        from contextlib import nullcontext
        self.machine = m = Mock()
        m.review_sha = CID
        m.root = Path("/synthetic/no-ops")
        m.review = {"cluster":"12345","transition":dict(hba_path=str(p.HBA),tls_include=str(p.TLS),action="install",
                    before=PLAN.before_digest,source=SRC,acl=PLAN.acl_digest,
                    certificate=PLAN.certificate_digest,expires=4102444800)}
        self.db = Mock()
        self.db.transaction.side_effect = nullcontext
        m.local_admin.side_effect = lambda:nullcontext(self.db)
        self.db.execute.return_value.fetchone.return_value = (str(p.HBA),True,True)
        self.helper = site.MaintenanceSite(m)
        self.helper._read = Mock(side_effect=lambda path:(HBA if path==p.HBA else BASE.tls,None))
        self.helper.verify_certificate_and_source = Mock(return_value=True)
        self.helper.quiet = Mock(return_value=True)
        for obj,key,value in ((t,"TRANSITION_ENABLED",True),(site,"trusted_pin",Mock(return_value=CID)),
                              (ops,"locked",Mock(side_effect=lambda path:nullcontext())),
                              (p,"dedicated_environment",Mock()),(p,"staged_review",Mock()),
                              (p,"inspect_database",Mock()),(p,"mapped_bytes",Mock()),
                              (t,"_admin",Mock()),
                              (ops,"once",Mock()),(site.os.path,"lexists",Mock(return_value=False))):
            self.enterContext(patch.object(obj,key,value))
        # Existing tests model the new live UID/ACL observation as a stable
        # policy, while still exercising the previous live mapping boundary.
        from app.md08_f5i_access import ConfigAccess
        import os
        self.policy = ConfigAccess(os.geteuid(), os.geteuid())
        self.generation = p.DatabaseGeneration(CID,p.DB_IMAGE,123,"started","111",
                                               ("host",),("inside",),"uidmap","gidmap",70)
        self.enterContext(patch.object(p, "database_generation", return_value=self.generation))
        self.enterContext(patch.object(p, "sql_postmaster_generation",
                                       return_value=("12345","1800000000.000001")))
        def access(machine, **kwargs):
            p.inspect_database(machine)
            current = t.Config(self.helper._read(p.HBA)[0],self.helper._read(p.TLS)[0])
            if "expected" in kwargs:
                t.require(current == kwargs["expected"],"CONFIG_PAIR_DRIFT")
            return p.ConfigObservation(self.policy,self.generation,"volume",current,())
        self.access_observation = access
        self.enterContext(patch.object(p, "verify_config_access", side_effect=access))

    def refused(self, code):
        with self.assertRaisesRegex(t.Hold,code), self.helper.maintenance(PLAN,False):
            self.fail("unexpected admission")
        ops.once.assert_not_called()

    def test_uid_acl_refusal_before_consumption(self):
        p.verify_config_access.side_effect = t.Hold("CONFIG_ACCESS_ACL")
        self.refused("CONFIG_ACCESS_ACL")

    def test_uid_access_drift_before_consumption(self):
        from app.md08_f5i_access import ConfigAccess
        from dataclasses import replace
        baseline = self.access_observation(self.machine)
        p.verify_config_access.side_effect = [replace(baseline,policy=ConfigAccess(1000,70)),
                                              replace(baseline,policy=ConfigAccess(1000,71))]
        self.refused("CONFIG_ACCESS_DRIFT")

    def test_pair_changes_after_final_access_check_before_consumption(self):
        def access_then_change(machine, **kwargs):
            observed = self.access_observation(machine, **kwargs)
            if "expected" in kwargs:
                self.helper._read.side_effect = lambda path:(b"drift" if path==p.HBA else BASE.tls,None)
            return observed
        p.verify_config_access.side_effect = access_then_change
        self.refused("CONFIG_DRIFT")

    def test_mapped_bytes_change_after_last_access_before_consumption(self):
        p.mapped_bytes.side_effect = [None,None,t.Hold("PG_MAPPING_DRIFT")]
        self.refused("PG_MAPPING_DRIFT")

    def test_install_acl_changes_after_last_access_before_consumption(self):
        with patch.object(p,"transition_precheck",side_effect=[
            None,None,t.Hold("ACL_LAST_AFTER_ACCESS")]) as guard:
            self.refused("ACL_LAST_AFTER_ACCESS")
            self.assertEqual(guard.call_count,3)

    def test_rollback_acl_changes_after_last_access_before_consumption(self):
        self.helper.review["action"] = "rollback"
        self.helper._read.side_effect = lambda path:(PLAN.candidate().hba if path==p.HBA else PLAN.candidate().tls,None)
        self.helper.catalog_digest = Mock(side_effect=[PLAN.acl_digest,PLAN.acl_digest,"changed"])
        with self.assertRaisesRegex(t.Hold,"ACL_DRIFT"),self.helper.maintenance(PLAN,True):
            self.fail()
        ops.once.assert_not_called()

    def test_config_only_rollback_pair_changes_after_final_access(self):
        self.helper.review["action"] = "rollback_config_only"
        self.helper._read.side_effect = lambda path:(PLAN.candidate().hba if path==p.HBA else BASE.tls,None)
        def access_then_change(machine, **kwargs):
            observed = self.access_observation(machine, **kwargs)
            if "expected" in kwargs:
                self.helper._read.side_effect = lambda path:(b"foreign" if path==p.HBA else BASE.tls,None)
            return observed
        p.verify_config_access.side_effect = access_then_change
        with self.assertRaisesRegex(t.Hold,"CONFIG_DRIFT"),self.helper.maintenance(PLAN,True,config_only=True):
            self.fail()
        ops.once.assert_not_called()

    def test_same_cid_restart_before_consumption(self):
        from dataclasses import replace
        p.database_generation.return_value = replace(self.generation,started="restarted",pid=124)
        self.refused("DB_GENERATION_DRIFT")

    def test_same_cid_restart_between_access_checks(self):
        from dataclasses import replace
        baseline = self.access_observation(self.machine)
        p.verify_config_access.side_effect = [baseline,replace(baseline,
            generation=replace(self.generation,started="restarted"))]
        self.refused("CONFIG_ACCESS_DRIFT")

    def test_sql_restart_before_consumption(self):
        p.sql_postmaster_generation.side_effect = [("12345","1800000000.000001"),
                                                   ("12345","1800000001.000001")]
        self.refused("DB_SQL_GENERATION_DRIFT")

    def test_same_cid_restart_before_guard_and_reload(self):
        from dataclasses import replace
        with self.helper.maintenance(PLAN,False):
            p.database_generation.return_value = replace(self.generation,process_start="222")
            with self.assertRaisesRegex(t.Hold,"DB_GENERATION_DRIFT"):
                self.helper.guard_acl(BASE,db=self.db)
            self.helper._target = BASE
            with self.assertRaisesRegex(t.Hold,"DB_GENERATION_DRIFT"):
                self.helper.reload_pg()
            self.assertFalse(any("pg_reload_conf" in c.args[0] for c in self.db.execute.call_args_list))
        self.assertIsNone(self.helper._observation)
        self.assertIsNone(self.helper._sql_generation)

    def test_sql_generation_drift_on_acl_mutating_connection(self):
        with self.helper.maintenance(PLAN,False):
            self.db.reset_mock()
            p.sql_postmaster_generation.return_value = ("12345","1800000001.000001")
            with self.assertRaisesRegex(t.Hold,"DB_SQL_GENERATION_DRIFT"):
                self.helper.guard_acl(BASE,db=self.db)
            self.assertFalse(any(c.args[0] in t.INSTALL for c in self.db.execute.call_args_list))

    def test_certificate_before_consumption(self):
        self.helper.verify_certificate_and_source.return_value = False
        self.refused("PRE_SPEND_TLS")

    def test_db_drift_before_consumption(self):
        p.mapped_bytes.side_effect = t.Hold("PG_MAPPING_DRIFT")
        self.refused("PG_MAPPING_DRIFT")

    def test_pending_appears_before_consumption(self):
        site.os.path.lexists.side_effect = [False,True]
        self.refused("PRIORITY")

    def test_foreign_path_never_spent(self):
        self.helper.fragment = Path("/tmp/other")
        self.refused("MANAGED_PATHS")

    def test_rollback_does_not_require_candidate_certificate(self):
        self.helper.review["action"] = "rollback"
        self.helper._read.side_effect = lambda path:(PLAN.candidate().hba if path==p.HBA else PLAN.candidate().tls,None)
        self.helper.catalog_digest = Mock(return_value=PLAN.acl_digest)
        with self.helper.maintenance(PLAN,True):
            self.assertEqual(self.helper._target,BASE)
        self.assertFalse(self.helper._active)
        self.helper.verify_certificate_and_source.assert_not_called()
        ops.once.assert_called_once()

    def test_mapping_loss_before_swap(self):
        with self.helper.maintenance(PLAN,False):
            p.inspect_database.side_effect = t.Hold("DIRECTORY_BIND")
            with self.assertRaisesRegex(t.Hold,"DIRECTORY_BIND"):
                self.helper._guard_change(BASE)

    def test_install_acl_failure_before_spend(self):
        self.db.execute.side_effect = lambda query,*args: (
            (_ for _ in ()).throw(t.Hold("ACL")) if query==t.PREFLIGHT else self.db.execute.return_value)
        self.refused("ACL")

    def test_full_rollback_partial_pair_refused_before_spend(self):
        self.helper.review["action"] = "rollback"
        with self.assertRaisesRegex(t.Hold,"ROLLBACK_PAIR"),self.helper.maintenance(PLAN,True):
            self.fail()
        ops.once.assert_not_called()

    def test_full_rollback_requires_catalog_and_revoke(self):
        self.helper.review["action"] = "rollback"
        self.helper._read.side_effect = lambda path:(PLAN.candidate().hba if path==p.HBA else PLAN.candidate().tls,None)
        self.helper.catalog_digest = Mock(return_value="other")
        with self.assertRaisesRegex(t.Hold,"ACL_DRIFT"),self.helper.maintenance(PLAN,True):
            self.fail()
        self.db.execute.assert_any_call(t.REVOKE_GUARD)
        ops.once.assert_not_called()

    def test_config_only_rollback_uses_distinct_action_and_preflight(self):
        self.helper.review["action"] = "rollback_config_only"
        self.helper._read.side_effect = lambda path:(PLAN.candidate().hba if path==p.HBA else BASE.tls,None)
        with self.helper.maintenance(PLAN,True,config_only=True):
            self.assertEqual(self.helper._target,BASE)
        ops.once.assert_called_once_with(self.machine.root/("transition-"+CID),b"rollback_config_only")
        self.db.execute.assert_any_call(t.PREFLIGHT)

    def test_config_only_cannot_consume_full_rollback(self):
        self.helper.review["action"] = "rollback"
        with self.assertRaisesRegex(t.Hold,"TRANSITION_SCOPE"),self.helper.maintenance(PLAN,True,config_only=True):
            self.fail()
        ops.once.assert_not_called()

    def test_acl_drift_after_cert_preflight(self):
        original = p.transition_precheck
        calls = []
        def check(*args):
            calls.append(args)
            if len(calls)==2:
                raise t.Hold("ACL_LAST")
            original(*args)
        with patch.object(p,"transition_precheck",side_effect=check):
            self.refused("ACL_LAST")


class AdditionalMapTests(unittest.TestCase):
    def test_origin_alias_at_different_target(self):
        base = Prepare()
        base.setUp()
        for source in (str(p.CONFIG),str(p.CONFIG.parent),str(p.HBA)):
            for rw in (True,False):
                obj = dict(base.obj,Mounts=[*base.obj["Mounts"],dict(p.layout()[1],Source=source,Destination="/extra",RW=rw)])
                with self.assertRaisesRegex(t.Hold,"DIRECTORY_BIND"):
                    p.docker_map(obj,CID,DB)

    def test_symbolic_origin_alias(self):
        base = Prepare()
        base.setUp()
        obj = dict(base.obj,Mounts=[*base.obj["Mounts"],dict(p.layout()[1],Source="/alias",Destination="/extra",RW=True)])
        original = Path.resolve
        with patch.object(Path,"resolve",lambda path,*a,**kw:p.CONFIG if str(path)=="/alias" else original(path,*a,**kw)):
            with self.assertRaises(t.Hold):
                p.docker_map(obj,CID,DB)

    def test_no_duplicate_target(self):
        base = Prepare()
        base.setUp()
        extra = dict(Type="bind",Source="/other",Destination="/other",RW=False,Propagation="rprivate")
        obj = dict(base.obj,Mounts=[*base.obj["Mounts"],extra,extra])
        with self.assertRaisesRegex(t.Hold,"DUPLICATE_TARGET"):
            p.docker_map(obj,CID,DB)


class GenerationTests(unittest.TestCase):
    def test_tls_file_and_reload_both_in_generation(self):
        row = ("1","2",True,"3","a"*64,"b"*64,"4")
        db = Mock()
        db.execute.return_value.fetchone.return_value = row
        before = site.config_generation(db)
        for idx,new in ((1,"22"),(3,"33"),(4,"c"*64),(5,"d"*64),(6,"44")):
            db.execute.return_value.fetchone.return_value = row[:idx]+(new,)+row[idx+1:]
            self.assertNotEqual(site.config_generation(db),before)
        db.execute.return_value.fetchone.return_value = row[:2]+(False,)+row[3:]
        with self.assertRaises(t.Hold):
            site.config_generation(db)

    def test_service_receipt_without_writer_login(self):
        tester = Probe()
        tester.setUp()
        proof = tester.observe()
        p.connection_receipt(proof,tester.review,"a","b"*64,True,98,100)
        for change in (dict(challenge="x"),dict(db_cid="x"),dict(reload=97),
                       dict(started=97),dict(observed=101),dict(generation="old"),
                       dict(checks=dict(proof["checks"],writer_tls=True))):
            with self.subTest(change=change),self.assertRaises(t.Hold):
                p.connection_receipt(dict(proof,**change),tester.review,"a","b"*64,True,98,100)
        with self.assertRaises(t.Hold):
            p.connection_receipt(proof,tester.review,"a","b"*64,True,98,100,transition_start=99.1)
        with self.assertRaises(t.Hold):
            p.connection_receipt(proof,tester.review,"a","b"*64,True,98,106,transition_start=98)


class HostBindAliasTests(unittest.TestCase):
    def test_bind_alias_of_managed_parent_or_child(self):
        import tempfile
        import os
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            protected = base/"managed"
            protected.mkdir()
            alias = base/"other"
            alias.mkdir()
            desc = alias/"child"
            desc.mkdir()
            regular = Path.stat
            def fake_stat(path,*args,**kw):
                if path==alias:
                    st=regular(protected)
                    return SimpleNamespace(st_dev=st.st_dev,st_ino=st.st_ino)
                return regular(path,*args,**kw)
            with patch.object(p,"MOUNTS",((protected,"/managed"),)),patch.object(Path,"stat",fake_stat):
                for src in (alias,desc):
                    with self.assertRaisesRegex(t.Hold,"HOST_BIND_ALIAS"):
                        p.verify_host_bind_identity([dict(Type="bind",Source=str(src))])
