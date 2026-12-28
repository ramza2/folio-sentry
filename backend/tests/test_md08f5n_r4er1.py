"""Offline fail-closed integration tests. No actual DB, Docker or network."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import os
import tempfile

from app import md08_f5n_prearm as p, md08_f5n_transition as n
from app import md08_f5n_independent as i, md08_f5n_safety as s
from app import md08_f5d_transition as tx, md08_f5d_ops as ops
from app.md08_f5d_evidence import encode

SHA = "a"*64
PIN = "b"*64
WALL, MONO = 1000., 50.


def review():
    return {**dict.fromkeys(p.REVIEW_KEYS, SHA), "expires": 1060,
            "approval": "F5N-DB-"+32*"a", "forward_challenge": "c"*64,
            "rollback_challenge": "d"*64}


def document(r):
    return {**{k:r[k] for k in p.REVIEW_KEYS}, "purpose":p.PURPOSE,
        "review_sha":SHA, "catalog_scope":p.CATALOG_SCOPE, "catalog_evidence":PIN,
        "acl_program":p.sql_program_pin(), "candidate_history":p.CANDIDATE_HISTORY,
        "runtime_tree":PIN, "checker_tree":PIN, "watchdog_identity":PIN,
        "md06_previous_projection":PIN,"md06_refresh_receipt":PIN,
        "md06_generation":"gen", "md06_observation":datetime.fromtimestamp(990,timezone.utc).isoformat()}


def evidence(doc):
    return {"scope":p.CATALOG_SCOPE, "source_receipt":PIN, **{k:doc[k] for k in
        ("db_cid","sql_generation","load_generation","acl_program","baseline_catalog",
         "installed_catalog","rollback_catalog")}}


def request(phase="forward"):
    r = review()
    b = s.TimeBudget(1060,110,phase)
    with patch.object(p.time,"time",return_value=WALL), patch.object(p.time,"monotonic",return_value=MONO):
        return p.phase_request(review=r,review_sha=SHA,phase=phase,generation=SHA,
            hba=PIN,loaded=999.,started=998.,budget=b)


class WorkTests(TestCase):
    def test_work_counts(self):
        self.assertEqual((len(tx.INSTALL),len(tx.REMOVE)),(27,15))
        self.assertEqual(p.work_envelope(),p.WorkEnvelope(135,75))

    def test_static_infeasible(self):
        with self.assertRaisesRegex(tx.Hold,"DB_AGGREGATE_TIME_RESERVE"):
            p.require_static_feasible()

    def test_actual_entry_stops_before_boundary(self):
        with patch.object(n,"TransitionMachine") as m, patch.object(n,"TransitionSite") as b,                 patch.object(n,"execute_once") as run:
            with self.assertRaisesRegex(tx.Hold,"DB_AGGREGATE_TIME_RESERVE"):
                n.apply_reviewed(SHA)
            m.return_value.bind_prearm.assert_not_called()
            b.assert_not_called()
            run.assert_not_called()

    def test_machine_arm_cannot_reserve(self):
        m = object.__new__(n.TransitionMachine)
        m.budget=None; m.window_end=1060; m.window_monotonic_end=110; m.deadline=110
        with patch.object(n.time,"time",return_value=WALL),patch.object(n.time,"monotonic",return_value=MONO):
            with self.assertRaisesRegex(tx.Hold,"DB_AGGREGATE_TIME_RESERVE"):
                m.arm_budget()
        self.assertIsNone(m.budget)

    def test_inverse_never_borrows_extra_wall(self):
        b=s.TimeBudget(1060,110)
        b.inverse()
        with self.assertRaises(tx.Hold):
            b.guard(p.work_envelope().inverse,wall=WALL,monotonic=MONO)
        self.assertEqual((b.wall_end,b.monotonic_end),(1060,110))

    def test_forward_early_transaction_guard(self):
        b=s.TimeBudget(1060,110)
        with self.assertRaisesRegex(tx.Hold,"DB_AGGREGATE_TIME_RESERVE"):
            p.require_full_window(b,wall=WALL,monotonic=MONO)

    def test_budget_reservation_failure_writes_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            m=Mock(root=Path(root),review_sha=SHA,review=review())
            m.locks.return_value=nullcontext(); m.quiet.return_value=True
            m.arm_budget.side_effect=tx.Hold("DB_AGGREGATE_TIME_RESERVE")
            boundary=Mock()
            boundary.precheck.side_effect=lambda reserve: reserve()
            with self.assertRaisesRegex(tx.Hold,"DB_AGGREGATE_TIME_RESERVE"):
                n.execute_once(m,boundary)
            self.assertEqual(list(Path(root).iterdir()),[])
            m.reserve_budget_record.assert_not_called()
            boundary.install.assert_not_called()
            boundary.inverse.assert_not_called()

    def test_request_and_budget_records_block_replay(self):
        for name in (*p.REQUEST_NAMES.values(),p.BUDGET_RECORD):
            with self.subTest(name=name),tempfile.TemporaryDirectory() as root:
                (Path(root)/name).write_text("old")
                m=Mock(root=Path(root));m.locks.return_value=nullcontext()
                b=Mock()
                with self.assertRaisesRegex(tx.Hold,"DB_TRANSITION_REPLAY"):
                    n.execute_once(m,b)
                b.precheck.assert_not_called()
                self.assertEqual((Path(root)/name).read_text(),"old")

    def test_sql_pin_order_and_body(self):
        pin=p.sql_program_pin()
        for replacement in (tuple(reversed(tx.INSTALL)),(*tx.INSTALL[:-1], "SELECT 1")):
            with patch.object(tx,"INSTALL",replacement):
                self.assertNotEqual(pin,p.sql_program_pin())

    def test_legacy_gates_off(self):
        self.assertFalse(ops.ENABLED)
        self.assertFalse(tx.TRANSITION_ENABLED)


class PrearmTests(TestCase):
    def setUp(self):
        self.r=review();self.doc=document(self.r)

    def test_contract_accepts_exact_document(self):
        self.assertEqual(p.validate_prearm(self.doc,self.r,SHA),self.doc)

    def test_all_review_bindings(self):
        for k in p.REVIEW_KEYS:
            with self.subTest(k=k),self.assertRaises(tx.Hold):
                p.validate_prearm({**self.doc,k:PIN},self.r,SHA)

    def test_pin_drift(self):
        for k in ("acl_program","candidate_history","review_sha"):
            with self.subTest(k=k),self.assertRaises(tx.Hold):
                p.validate_prearm({**self.doc,k:"f"*64},self.r,SHA)

    def test_isolated_pin_scope_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"DB_PREARM_SCOPE"):
            p.validate_prearm({**self.doc,"catalog_scope":"ISOLATED_REHEARSAL"},self.r,SHA)

    def test_unknown_fields(self):
        with self.assertRaisesRegex(tx.Hold,"DB_PREARM_SCHEMA"):
            p.validate_prearm({**self.doc,"approval":True},self.r,SHA)

    def test_catalog_evidence_exact(self):
        p.validate_catalog_evidence(encode(evidence(self.doc)),self.doc)

    def test_catalog_evidence_mismatches(self):
        original=evidence(self.doc)
        for k in ("scope","installed_catalog","rollback_catalog","baseline_catalog",
                  "db_cid","sql_generation","load_generation","acl_program"):
            with self.subTest(k=k),self.assertRaises(tx.Hold):
                p.validate_catalog_evidence(encode({**original,k:"f"*64}),self.doc)

    def test_catalog_source_receipt_required(self):
        with self.assertRaises(tx.Hold):
            p.validate_catalog_evidence(encode({**evidence(self.doc),"source_receipt":"PASS"}),self.doc)

    def test_catalog_canonical(self):
        with self.assertRaises(tx.Hold):
            p.validate_catalog_evidence(encode(evidence(self.doc))+b"\n",self.doc)

    def test_md06_fresh_generation_bound(self):
        snap=SimpleNamespace(generation=SimpleNamespace(generation_id="gen"),
            observation_written_at=datetime.fromtimestamp(990,timezone.utc))
        with patch("app.md08_c4b_oneshot.snapshot_digest",return_value=SHA):
            p.verify_snapshot(self.doc,snap,now=1000)
            with self.assertRaisesRegex(tx.Hold,"DB_PREARM_MD06_STALE"):
                p.verify_snapshot(self.doc,snap,now=1051)
            with self.assertRaisesRegex(tx.Hold,"DB_PREARM_MD06_STALE"):
                p.verify_snapshot(self.doc,snap,now=989)
            with self.assertRaisesRegex(tx.Hold,"DB_PREARM_MD06_BINDING"):
                p.verify_snapshot({**self.doc,"md06_generation":"old"},snap,now=1000)
            with self.assertRaisesRegex(tx.Hold,"DB_PREARM_MD06_BINDING"):
                p.verify_snapshot({**self.doc,"md06_observation":"old"},snap,now=1000)

    def test_md06_refresh_receipt(self):
        receipt={"purpose":"MD06_LINKED_REFRESH_REVIEW_V1",
            "before":self.doc["md06_previous_projection"], "after":self.doc["projection"],
            "generation":self.doc["md06_generation"], "observed":self.doc["md06_observation"]}
        p.validate_md06_refresh_receipt(encode(receipt),self.doc)
        for k in receipt:
            with self.subTest(k=k),self.assertRaises(tx.Hold):
                p.validate_md06_refresh_receipt(encode({**receipt,k:"bad"}),self.doc)

    def test_md06_reuse_without_refresh_rejected(self):
        with self.assertRaisesRegex(tx.Hold,"DB_PREARM_MD06_NOT_REFRESHED"):
            p.validate_prearm({**self.doc,"md06_previous_projection":SHA},self.r,SHA)

    def test_md06_non_utc_observation_rejected(self):
        for value in ("bad","2026-12-28T09:00:00","2026-12-28T09:00:00+09:00"):
            with self.subTest(value=value),self.assertRaises(tx.Hold):
                p.validate_prearm({**self.doc,"md06_observation":value},self.r,SHA)

    def test_md06_projection_change(self):
        snap=SimpleNamespace(generation=SimpleNamespace(generation_id="gen"),
            observation_written_at=datetime.fromtimestamp(990,timezone.utc))
        with patch("app.md08_c4b_oneshot.snapshot_digest",return_value=PIN),self.assertRaises(tx.Hold):
            p.verify_snapshot(self.doc,snap,now=1000)

    def test_user_venv_not_accepted(self):
        with patch.object(p,"immutable_tree") as tree,self.assertRaisesRegex(tx.Hold,"DB_RUNTIME_BINDING"):
            p.verify_runtime(self.doc)
        tree.assert_not_called()

    def test_runtime_hash_and_checker_hash(self):
        with (patch.object(p.sys,"flags",SimpleNamespace(isolated=1)),
            patch.object(p.sys,"dont_write_bytecode",True),
            patch.object(p.sys,"prefix",str(p.RUNTIME/"venv")),
            patch.object(p.sys,"executable",str(p.RUNTIME/"venv/bin/python")),
            patch.object(p,"__file__",str(p.RUNTIME/"app/md08_f5n_prearm.py")),
            patch.object(p,"immutable_tree",side_effect=[PIN,PIN])):
            p.verify_runtime(self.doc)

    def test_runtime_drift_blocks_checker(self):
        with (patch.object(p.sys,"flags",SimpleNamespace(isolated=1)),
            patch.object(p.sys,"dont_write_bytecode",True),
            patch.object(p.sys,"prefix",str(p.RUNTIME/"venv")),
            patch.object(p.sys,"executable",str(p.RUNTIME/"venv/bin/python")),
            patch.object(p,"__file__",str(p.RUNTIME/"app/md08_f5n_prearm.py")),
            patch.object(p,"immutable_tree",return_value=SHA) as tree,
            self.assertRaisesRegex(tx.Hold,"DB_RUNTIME_PIN")):
            p.verify_runtime(self.doc)
        tree.assert_called_once_with(p.RUNTIME)

    def test_checker_drift_blocks_runtime(self):
        with (patch.object(p.sys,"flags",SimpleNamespace(isolated=1)),
            patch.object(p.sys,"dont_write_bytecode",True),
            patch.object(p.sys,"prefix",str(p.RUNTIME/"venv")),
            patch.object(p.sys,"executable",str(p.RUNTIME/"venv/bin/python")),
            patch.object(p,"__file__",str(p.RUNTIME/"app/md08_f5n_prearm.py")),
            patch.object(p,"immutable_tree",side_effect=[PIN,SHA]),
            self.assertRaisesRegex(tx.Hold,"DB_CHECKER_PIN")):
            p.verify_runtime(self.doc)

    def test_untrusted_tree_holds(self):
        with tempfile.TemporaryDirectory() as temp,self.assertRaises(tx.Hold):
            p.immutable_tree(Path(temp))

    def test_watchdog_identity_is_inode_bound(self):
        import stat
        st=SimpleNamespace(st_dev=1,st_ino=2,st_uid=1000,st_gid=1000,
                           st_mode=stat.S_IFDIR|0o700)
        first=p.watchdog_identity(st)
        st.st_ino=3
        self.assertNotEqual(first,p.watchdog_identity(st))
        st.st_mode=stat.S_IFDIR|0o775
        with self.assertRaises(tx.Hold):
            p.watchdog_identity(st)


class RequestTests(TestCase):
    def validate(self,q,phase="forward",now=1001,mono=51):
        return p.validate_request(q,review(),SHA,phase,now=now,monotonic=mono)

    def test_forward_and_inverse(self):
        for phase in ("forward","inverse"):
            self.validate(request(phase),phase)

    def test_deadline_tightens_to_reserve(self):
        b=s.TimeBudget(1027,77)
        with patch.object(p.time,"time",return_value=WALL),patch.object(p.time,"monotonic",return_value=MONO):
            q=p.phase_request(review=review(),review_sha=SHA,phase="forward",
                generation=SHA,hba=PIN,loaded=999.,started=998.,budget=b)
        self.assertEqual(q["expires"],1002)
        self.assertEqual(q["phase_monotonic_end"],52)
        self.validate(q)

    def test_no_deadline_extension(self):
        for k,v in (("expires",1006),("wall_end",1061),("phase_monotonic_end",111)):
            with self.subTest(k=k),self.assertRaises(tx.Hold):
                self.validate({**request(),k:v})

    def test_generation_and_challenge_binding(self):
        for k,v in (("generation","bad"),("hba","bad"),("review_sha",PIN),
                    ("challenge","d"*64),("phase","inverse"),("purpose","owner")):
            with self.subTest(k=k),self.assertRaises(tx.Hold):
                self.validate({**request(),k:v})

    def test_expiry_and_backward_clock(self):
        for now,mono in ((1005,51),(1001,55),(999,51)):
            with self.subTest(now=now,mono=mono),self.assertRaises(tx.Hold):
                self.validate(request(),now=now,mono=mono)

    def test_stale_reload(self):
        with self.assertRaises(tx.Hold):
            self.validate({**request(),"reload":997})

    def test_budget_record(self):
        with patch.object(s.time,"time",return_value=WALL),patch.object(s.time,"monotonic",return_value=MONO):
            rec=p.budget_record(SHA,PIN,s.TimeBudget(1060,110))
        p.verify_budget_record(rec,request(),SHA,PIN)
        for k,v in (("wall_end",1059),("monotonic_end",109),("prearm_sha",SHA),("inverse_reserve",0)):
            with self.subTest(k=k),self.assertRaises(tx.Hold):
                p.verify_budget_record({**rec,k:v},request(),SHA,PIN)

    def test_budget_does_not_extend_md06_observation(self):
        rec={"purpose":p.PURPOSE,"review_sha":SHA,"prearm_sha":PIN,
             "wall_end":1060,"monotonic_end":110,"inverse_reserve":25}
        with self.assertRaisesRegex(tx.Hold,"DB_BUDGET_MD06_EXTENSION"):
            p.verify_budget_record(rec,request(),SHA,PIN,document(review()))

    def test_receipt_request_pin_and_freshness(self):
        q=request();proof={"request_sha":ops.digest(encode(q)),"started":1000.1}
        p.verify_request_receipt(proof,q,review(),SHA,"forward",now=1001,monotonic=51)
        for bad in ({**proof,"request_sha":PIN},{**proof,"started":999},{}):
            with self.subTest(bad=bad),self.assertRaises(tx.Hold):
                p.verify_request_receipt(bad,q,review(),SHA,"forward",now=1001,monotonic=51)

    def test_old_inverse_request_cannot_be_forward(self):
        with self.assertRaises(tx.Hold):
            self.validate(request("inverse"))

    def test_root_atomic_no_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            d=Path(temp)
            i._publish_once(d,"receipt",b"old",uid=os.geteuid())
            with self.assertRaises(tx.Hold):
                i._publish_once(d,"receipt",b"new",uid=os.geteuid())
            self.assertEqual((d/"receipt").read_bytes(),b"old")
            self.assertEqual(sorted(x.name for x in d.iterdir()),["receipt"])


class ObserverTests(TestCase):
    def test_unreviewed_connector(self):
        with self.assertRaisesRegex(tx.Hold,"DB_OBSERVER_CONNECTOR"):
            i._verify_connector(lambda _: None)

    def test_nonroot_no_connect(self):
        with patch.object(i.os,"geteuid",return_value=1000):
            connect=Mock()
            with self.assertRaises(tx.Hold):
                i.publish_live_phase(SHA,"forward",connect)
            connect.assert_not_called()

    def _run(self, *, fail=None):
        q=request()
        r=review();d=document(r)
        conn=Mock()
        conn.return_value=nullcontext((Mock(),{"backend":Mock(),"md06":Mock(),"backup":Mock()}))
        proof={"started":1000.1}
        with (tempfile.TemporaryDirectory() as temp,
            patch.object(i.os,"geteuid",return_value=0),
            patch.object(i,"_review",return_value=(r,d,PIN)),
            patch.object(i.prearm,"verify_runtime"),
            patch.object(i,"_verify_connector"),
            patch.object(i.transition,"_proof_path",return_value=Path(temp)/"receipt"),
            patch.object(i,"root_parents"),
            patch.object(i,"_phase_records",return_value=q) as records,
            patch.object(i,"_publish_once") as publish,
            patch.object(i.transition,"independent_receipt",return_value=proof) as actual,
            patch.object(i.transition,"verify_receipt"),
            patch.object(i.time,"time",return_value=1000.1),
            patch.object(i.time,"monotonic",return_value=50.1)):
            if fail=="reservation":
                publish.side_effect=tx.Hold("REPLAY")
                with self.assertRaises(tx.Hold):i.publish_live_phase(SHA,"forward",conn)
                conn.assert_not_called(); actual.assert_not_called()
            elif fail=="checker":
                actual.side_effect=tx.Hold("NEW_CLIENT")
                with self.assertRaises(tx.Hold):i.publish_live_phase(SHA,"forward",conn)
                self.assertEqual(publish.call_count,1)
            elif fail=="phase":
                records.side_effect=[q,tx.Hold("DB_OBSERVER_PHASE_CHANGED")]
                with self.assertRaises(tx.Hold):i.publish_live_phase(SHA,"forward",conn)
                self.assertEqual(publish.call_count,1)
            else:
                self.assertTrue(ops.hex64(i.publish_live_phase(SHA,"forward",conn)))
                conn.assert_called_once_with(q["phase_monotonic_end"])
                actual.assert_called_once()
                self.assertEqual(publish.call_count,2)
                self.assertEqual(publish.call_args_list[0].args[1],"receipt.attempt")
                self.assertEqual(publish.call_args_list[1].args[1],"receipt")

    def test_observer_invokes_checker_once(self): self._run()
    def test_reservation_failure_no_connect(self): self._run(fail="reservation")
    def test_checker_failure_no_receipt(self): self._run(fail="checker")
    def test_phase_change_no_receipt(self): self._run(fail="phase")


class PhaseIntegrationTests(TestCase):
    """Exercise real requester and verifier with fake SQL/observer boundary."""
    def _run(self, phase, failure=None):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            r={**review(),"cluster":"123","source":"10.0.0.2","leaf_sha256":SHA,
               "clients":dict.fromkeys(("backend","md06","backup"),{})}
            doc=document(r)
            budget=s.TimeBudget(1050,100,phase)
            record={"purpose":p.PURPOSE,"review_sha":SHA,"prearm_sha":PIN,
                "wall_end":1050,"monotonic_end":100,"inverse_reserve":25}
            ops.once(root/p.BUDGET_RECORD,encode(record))
            m=Mock(root=root,review=r,review_sha=SHA,prearm_sha=PIN,
                   prearm_document=doc,budget=budget)
            boundary=n.TransitionSite(m)
            boundary._phase=phase
            boundary.started=998
            db=Mock()
            db.execute.return_value.fetchone.return_value=(phase=="forward",True,True,True)
            boundary.local_admin=Mock(side_effect=lambda: nullcontext(db))
            boundary._guard_change=Mock()
            name=p.REQUEST_NAMES[phase]
            def receipt(*args):
                import json
                q=json.loads(ops.read(root/name))
                proof={"purpose":n.PURPOSE,"review_sha":SHA,"phase":phase,
                    "cluster":r["cluster"],"db_cid":r["db_cid"],"generation":SHA,
                    "hba":PIN,"tls":phase=="forward","challenge":q["challenge"],
                    "reload":999,"started":1000,"observed":1000,
                    "checks":dict.fromkeys(r["clients"],True),
                    "request_sha":ops.digest(encode(q))}
                if failure=="request":
                    proof["request_sha"]=PIN
                elif failure=="generation":
                    proof["generation"]=PIN
                elif failure=="legacy":
                    del proof["request_sha"]
                elif failure=="drift":
                    (root/name).write_bytes(b"{}")
                return proof
            with (
                patch.object(n.site,"config_generation",return_value=SHA),
                patch.object(n.site,"hba_digest",return_value=PIN),
                patch.object(n.site,"reload_epoch",return_value=999),
                patch.object(n.site,"_verify_peer") as verify_peer,
                patch.object(n,"_root_probe",side_effect=receipt),
                patch.object(n.time,"time",return_value=WALL),
                patch.object(n.time,"monotonic",return_value=MONO),
            ):
                if failure:
                    with self.assertRaises(tx.Hold):
                        boundary.probes(Mock())
                else:
                    self.assertEqual(boundary.probes(Mock()),(SHA,999))
                self.assertTrue((root/name).is_file())
                self.assertEqual(verify_peer.call_count,int(phase=="forward"))

    def test_real_forward_request_consumer(self): self._run("forward")
    def test_real_inverse_request_consumer(self): self._run("inverse")
    def test_foreign_request_digest_blocks_progress(self): self._run("forward","request")
    def test_foreign_generation_blocks_progress(self): self._run("inverse","generation")
    def test_legacy_receipt_without_request_binding_holds(self): self._run("forward","legacy")
    def test_request_file_drift_holds(self): self._run("inverse","drift")
