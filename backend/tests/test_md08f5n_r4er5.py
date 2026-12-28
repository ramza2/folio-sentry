"""R5 synthetic fault injection: SQL boundary, backend proof, root and link identity."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, MagicMock, patch
from datetime import timedelta
import tempfile

from app import md08_f5n_deadline as d, md08_f5n_authority as a
from app import md08_f5n_ready as r, md08_f5n_measured as m
from app import md08_f5n_transition as n, md08_f5d_ops as ops
from app import md08_f5d_transition as tx, md08_md06_ops_refresh as link
from app.md08_f5d_evidence import encode
import test_md08f5n_r4er3 as prior

class FakeDriver:
    def __init__(self, clock):
        self.clock=clock
        self.timeout=5000
        self.calls=[]
        self.rows=None
        self.delay={}
        self.wrong_readback=False

    def execute(self,sql,args=None):
        self.calls.append((sql,args,self.timeout))
        if sql==d.SET_TIMEOUT_SQL:
            self.timeout=int(args[0][:-2])
            self.rows=(args[0],)
        elif sql==d.READ_TIMEOUT_SQL:
            self.rows=(5000 if self.wrong_readback else self.timeout,"ms")
        else:
            duration=self.delay.get(sql,0)
            self.clock[0]-=min(duration,self.timeout/1000)
            if duration>self.timeout/1000:
                raise TimeoutError("synthetic server statement timeout")
            self.rows=(True,)
        return self

    def fetchone(self):
        return self.rows

class SQLBoundaryTests(TestCase):
    def setUp(self):
        self.clock=[.25]
        self.raw=FakeDriver(self.clock)
        self.raw.timeout=100
        self.guard=Mock()
        self.db=d.SQLBoundary(self.raw,lambda:self.clock[0],self.guard,initial_timeout=100)

    def domain(self):
        return [c for c in self.raw.calls if c[0] not in (d.SET_TIMEOUT_SQL,d.READ_TIMEOUT_SQL)]

    def test_short_readonly_statement_uses_actual_request_timeout(self):
        self.raw.delay["SELECT current_database()"]=.4
        with self.assertRaises(TimeoutError):self.db.execute("SELECT current_database()")
        self.assertEqual(self.domain(),[("SELECT current_database()",None,125)])
        self.assertGreater(self.clock[0],0)

    def test_readonly_timeout_readback_mismatch_no_dispatch(self):
        self.raw.wrong_readback=True
        with self.assertRaisesRegex(tx.Hold,"TIMEOUT_READBACK"):self.db.execute("SELECT 1")
        self.assertEqual(self.domain(),[])

    def test_guard_spends_request_no_dispatch(self):
        def spend():self.clock[0]=.02
        self.guard.side_effect=lambda:spend() if self.guard.call_count>=3 else None
        with self.assertRaises(tx.Hold):self.db.execute("SELECT 1")
        self.assertEqual(self.domain(),[])

    def test_initial_connect_cap(self):
        self.assertIn("statement_timeout=125",d.startup_options(lambda:.25))
        with self.assertRaises(tx.Hold):d.startup_options(lambda:.01)

    def test_internal_nested_query_shrinks_timeout(self):
        self.clock[0]=.6
        self.db.execute("BEGIN")
        self.clock[0]=2.
        def nested():
            self.clock[0]=1.2
            self.db.execute("SELECT catalog_guard")
        self.db.execute("COMMIT",before_dispatch=nested)
        self.assertEqual([c[2] for c in self.domain()],[300,600,600])
        self.assertFalse(self.db.in_tx)
        self.assertEqual(self.db.timeout,300)

    def test_nested_guard_timeout_blocks_outer_mutation(self):
        self.clock[0]=.6
        self.db.execute("BEGIN")
        self.clock[0]=2.
        self.raw.delay["SELECT catalog_guard"]=.8
        def nested():
            self.clock[0]=1.2
            self.db.execute("SELECT catalog_guard")
        with self.assertRaises(TimeoutError):self.db.execute("COMMIT",before_dispatch=nested)
        self.assertNotIn("COMMIT",[c[0] for c in self.domain()])

    def test_legacy_local_timeout_cannot_extend_cap(self):
        self.db.execute("BEGIN")
        self.db.execute(d.LEGACY_LOCAL_TIMEOUT)
        self.assertEqual([x[0] for x in self.domain()],["BEGIN"])
        self.assertEqual(self.raw.timeout,125)
        self.assertEqual(self.raw.calls[-2][1],("125ms",True))

    def test_invalid_transaction_no_raw_dispatch(self):
        with self.assertRaises(tx.Hold):self.db.execute("COMMIT")
        another=d.SQLBoundary(self.raw,lambda:self.clock[0],self.guard,initial_timeout=100)
        with self.assertRaises(tx.Hold):another.execute(d.LEGACY_LOCAL_TIMEOUT)
        self.assertEqual(self.raw.calls,[])

    def test_raw_late_reply_rejected(self):
        def expired(sql,args=None):
            result=FakeDriver.execute(self.raw,sql,args)
            if sql=="SELECT 1":self.clock[0]=-.01
            return result
        def remaining():
            if self.clock[0]<=0:raise tx.Hold("LATE")
            return self.clock[0]
        self.db.remaining=remaining
        with patch.object(self.raw,"execute",side_effect=expired),self.assertRaisesRegex(tx.Hold,"LATE"):
            self.db.execute("SELECT 1")

class BackendProofTests(TestCase):
    def setUp(self):
        self.machine=SimpleNamespace(session_unreaped=False)
        self.session=Mock(failed=True,backend_pid=132)

    def test_failed_session_requires_backend_absence_even_after_reap(self):
        with patch.object(d,"backend_absent",return_value=False) as probe:
            with self.assertRaisesRegex(tx.Hold,"ABSENCE_UNPROVEN"):
                d.finish_owned_session(self.machine,self.session)
            probe.assert_called_once_with(self.machine,132)
        self.session.close.assert_called_once()
        self.assertTrue(self.machine.session_unreaped)

    def test_failed_session_proven_absent(self):
        with patch.object(d,"backend_absent",return_value=True) as probe:
            d.finish_owned_session(self.machine,self.session)
            probe.assert_called_once()
        self.assertFalse(self.machine.session_unreaped)

    def test_failed_probe_never_retries(self):
        with patch.object(d,"backend_absent",side_effect=TimeoutError) as probe:
            with self.assertRaises(tx.Hold):d.finish_owned_session(self.machine,self.session)
            probe.assert_called_once()
        self.assertTrue(self.machine.session_unreaped)

    def test_no_ready_backend_pid_fails_closed(self):
        self.session.backend_pid=None
        with patch.object(d,"LIVE_ENABLED",True),self.assertRaisesRegex(tx.Hold,"ABSENCE_UNPROVEN"):
            d.finish_owned_session(self.machine,self.session)
        self.assertTrue(self.machine.session_unreaped)

    def test_unreaped_process_never_starts_probe(self):
        self.session.close.side_effect=TimeoutError
        with patch.object(d,"backend_absent") as probe,self.assertRaises(tx.Hold):
            d.finish_owned_session(self.machine,self.session)
        probe.assert_not_called()
        self.assertTrue(self.machine.session_unreaped)

    def test_successful_session_no_extra_query(self):
        self.session.failed=False
        with patch.object(d,"backend_absent") as probe:
            d.finish_owned_session(self.machine,self.session)
        probe.assert_not_called()

    def test_cleanup_does_not_borrow_inverse_reserve(self):
        self.machine.budget=d.Deadline.reserve(1060.,160.,1000.,wall=1000.,monotonic=100.)
        b=self.machine.budget
        wall,mono=b.phase_wall_end+.1,b.phase_mono_end+.1
        endw,endm=d.cleanup_window(self.machine,wall=wall,mono=mono)
        self.assertLessEqual(endw,b.wall_end-d.INVERSE_SECONDS-d.FINAL_SECONDS-d.REAP_SECONDS)
        self.assertLessEqual(endm,b.phase_mono_end+d.HANDOFF_SECONDS-d.REAP_SECONDS)
        with self.assertRaises(tx.Hold):
            d.cleanup_window(self.machine,wall=b.phase_wall_end+d.HANDOFF_SECONDS,
                             mono=b.phase_mono_end+d.HANDOFF_SECONDS)

    def test_cleanup_without_reservation_denied(self):
        self.machine.budget=None
        with self.assertRaises(tx.Hold):d.cleanup_window(self.machine)

    def test_live_gate_off_even_with_valid_pid(self):
        with self.assertRaises(tx.Hold):d.backend_absent(self.machine,132)

class RootWitnessTests(TestCase):
    def test_revoke_during_second_state_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"witness";path.write_bytes(b"original")
            machine=SimpleNamespace(review_sha="a"*64)
            witness={"binding":{}}
            original=n.root_record_identity(path.lstat())
            def state(*args):
                if state.calls==1:path.unlink()
                state.calls+=1
                return witness,10.
            state.calls=0
            with patch.object(a,"root_path",return_value=path),patch.object(a,"read_root",return_value=(witness,original)),patch.object(a,"state",side_effect=state):
                with self.assertRaises((FileNotFoundError,tx.Hold)):
                    a.confirm(machine,10,20,"forward")
            self.assertEqual(state.calls,2)

    def test_same_bytes_replacement_during_second_state_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/"witness";path.write_bytes(b"original")
            machine=SimpleNamespace(review_sha="a"*64);witness={"binding":{}}
            original=n.root_record_identity(path.lstat())
            def state(*args):
                if state.calls==1:
                    new=path.with_suffix(".tmp");new.write_bytes(b"original");new.replace(path)
                state.calls+=1
                return witness,10.
            state.calls=0
            with patch.object(a,"root_path",return_value=path),patch.object(a,"read_root",return_value=(witness,original)),patch.object(a,"state",side_effect=state):
                with self.assertRaisesRegex(tx.Hold,"IDENTITY_DRIFT"):a.confirm(machine,10,20,"forward")

    def test_second_stable_read_differs(self):
        with patch.object(a,"read_root",side_effect=[({"binding":{}},(1,)),({"binding":{}},(2,))]),patch.object(a,"state",return_value=({"binding":{}},10.)):
            with self.assertRaisesRegex(tx.Hold,"WITNESS_DRIFT"):
                a.confirm(SimpleNamespace(review_sha="a"*64),10,20,"forward")

    def test_actual_publication_pin_metadata_drift(self):
        with tempfile.TemporaryDirectory() as root:
            paths=[Path(root)/str(i) for i in range(4)]
            for path in paths:path.write_bytes(b"pin")
            pins=tuple((path,n.root_record_identity(path.lstat())) for path in paths)
            a.verify_publication_pins(pins)
            paths[1].write_bytes(b"other pin")
            with self.assertRaisesRegex(tx.Hold,"PUBLICATION_PIN_DRIFT"):a.verify_publication_pins(pins)

    def test_publication_witness_is_one_shot(self):
        site=object.__new__(n.TransitionSite)
        site.machine=Mock(review_sha="a"*64,deadline_ready=Mock(spec=r.Checker))
        site._phase="forward"
        site._publication_witness=({"phase":"forward","binding":{"review":"a"*64}},(1,),())
        with patch.object(a,"verify_publication_pins"),patch.object(a,"verify_witness_identity"):
            site._before_publish()
            with self.assertRaisesRegex(tx.Hold,"PUBLICATION_WITNESS"):site._before_publish()

class LinkIntegrityTests(TestCase):
    def test_future_or_late_link_timestamp_not_allowed(self):
        for when in ("2099-01-01T00:00:00+00:00","1970-01-01T00:16:41+00:00"):
            proof,source=prior.SourceTests().refresh_fixture()
            raw=json.loads(source["after"]["link_raw"]);raw["written_at"]=when
            source["after"]["link_raw"]=json.dumps(raw)
            proof["source_receipt"]=ops.digest(encode(source))
            with self.subTest(when=when),self.assertRaisesRegex(tx.Hold,"REFRESH_LINK_BYTES"):
                m.refresh_source(encode(source),proof)

    def test_exact_link_bytes_are_returned_as_separate_digest(self):
        proof,source=prior.SourceTests().refresh_fixture()
        self.assertEqual(m.refresh_source(encode(source),proof),ops.digest(source["after"]["link_raw"].encode()))

    def setUp(self):
        import time
        proof,self.source=prior.SourceTests().refresh_fixture(time.time())
        self.raw=self.source["after"]["link_raw"].encode()
        self.link=link.parse_ops_link(self.raw)
        self.snapshot=SimpleNamespace(ops_link=self.link,observation_written_at=self.link.observation_written_at)
        self.pin="a"*64

    def check(self,reads,pins=None):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory)
            projection=base/"projection";shared=base/"shared"
            snapshot,doc,digests=prior.live_sources(projection,shared,self.source)
            source=shared/link.OPS_LINK_FILENAME
            anchor=base/"pin";anchor.write_text(self.pin)
            identity=link.ops_link_identity(source.lstat())
            snapshots=[(*item,identity) for item in reads]
            with patch.object(r,"REFRESH_ANCHOR",anchor),patch.object(r,"load_refresh_evidence",return_value=(self.pin,digests)),patch.object(link,"read_ops_link_snapshot",side_effect=snapshots),patch.object(r.site,"_root_pin",side_effect=pins or [self.pin,self.pin]):
                return r.verify_live_refresh(base,doc,snapshot,shared,self.pin,projection_dir=projection)

    def test_exact_current_bytes_pass(self):
        self.assertTrue(self.check([(self.link,self.raw)]*2))

    def test_semantic_same_reserialized_bytes_rejected(self):
        other=json.dumps(json.loads(self.raw),sort_keys=True,separators=(",",":")).encode()
        self.assertNotEqual(other,self.raw)
        with self.assertRaisesRegex(tx.Hold,"LIVE_LINK_DRIFT"):self.check([(self.link,other)])

    def test_link_race_between_reads_fails(self):
        with self.assertRaisesRegex(tx.Hold,"LIVE_LINK_RACE"):
            self.check([(self.link,self.raw),(self.link,self.raw+b" ")])

    def test_root_pin_revoked_during_final_live_read_fails(self):
        with self.assertRaisesRegex(tx.Hold,"LIVE_LINK_RACE"):
            self.check([(self.link,self.raw)]*2,[self.pin,"b"*64])

class ChildConnectionTests(TestCase):
    """Exercise actual child entry through fake transport/driver, not Docker/PG."""
    def child(self, *, ready_first=True, query=True, wrong_pid=False):
        from contextlib import ExitStack
        from app import md08_f5f_prepare as prep
        from app.md08_f5d_evidence import fingerprint
        import sys
        wall,mono=1000.,100.
        clock=[.25]
        raw=FakeDriver(clock)
        raw.info=SimpleNamespace(server_version=170004,backend_pid=132 if not wrong_pid else 131)
        # The fixed generation query is real code, but the driver is synthetic.
        old_execute=raw.execute
        sqlgen=("123","1000.000000")
        def execute(sql,args=None):
            result=old_execute(sql,args)
            if "FROM pg_control_system()" in sql:raw.rows=sqlgen
            if sql=="SELECT pg_backend_pid()":raw.rows=(132,)
            return result
        raw.execute=execute
        raw.close=Mock()
        raw.delay["SELECT 1"]=.4
        driver=MagicMock()
        connection=MagicMock();connection.__enter__.return_value=raw
        def connect(**kwargs):
            raw.timeout=int(kwargs["options"].split("statement_timeout=")[1].split()[0])
            return connection
        driver.connect.side_effect=connect
        machine=Mock(review={"expires":1060.,"cluster":"123","sql_generation":fingerprint(sqlgen)},
                     deadline=160.,require_budget=Mock(return_value=60.))
        machine.load_prearm.return_value={}
        def envelope(request,end):
            return {"request":request,"phase_end":[1060.,160.],"transaction_end":None,
                    "request_end":[wall+end,mono+end]}
        ready_seconds=.2 if query and not wrong_pid else 1.
        frames=[envelope({"op":"ready"} if ready_first else {"op":"close"},ready_seconds)]
        if query:frames.append(envelope({"op":"execute","sql":"SELECT 1","args":None},.25))
        else:frames.append(envelope({"op":"close"},1.))
        with ExitStack() as st:
            def p(obj,name,**kw):return st.enter_context(patch.object(obj,name,**kw))
            st.enter_context(patch.dict(sys.modules,{"psycopg":driver}))
            p(d,"LIVE_ENABLED",new=True);p(n,"TransitionMachine",return_value=machine)
            p(n.site,"_root_pin",return_value="a"*64);p(n.prearm,"observation_epoch",return_value=1000.)
            p(d.time,"time",return_value=wall);p(d.time,"monotonic",return_value=mono)
            p(d.os,"getppid",return_value=10)
            p(d.socket,"socket",return_value=MagicMock())
            p(r,"peer",side_effect=lambda sock,uid:10 if uid==1000 else 20)
            p(a,"process_identity",return_value=("identity",));p(a,"lock_paths",return_value=[])
            p(a,"lock_snapshot",return_value=());p(prep,"admin_socket",return_value="/synthetic")
            p(d,"_recv",side_effect=frames);send=p(d,"_send");p(d,"allowed_sql",return_value=frozenset({"SELECT 1"}))
            if not ready_first:
                with self.assertRaisesRegex(tx.Hold,"READY_FIRST"):d._session_child(1,"a"*64,2)
                driver.connect.assert_not_called()
            elif wrong_pid:
                with self.assertRaisesRegex(tx.Hold,"BACKEND_IDENTITY"):d._session_child(1,"a"*64,2)
                send.assert_not_called()
            elif query:
                with self.assertRaises(TimeoutError):d._session_child(1,"a"*64,2)
                self.assertLessEqual(raw.calls[-1][2],125)
                self.assertEqual(raw.calls[-1][0],"SELECT 1")
                self.assertEqual(send.call_count,1)
            else:
                d._session_child(1,"a"*64,2)
                self.assertEqual(send.call_args_list[0].args[1],{"rows":[(132,)]})
                raw.close.assert_called_once()
            if ready_first:self.assertIn("statement_timeout="+("100" if query and not wrong_pid else "500"),
                                          driver.connect.call_args.kwargs["options"])

    def test_ready_before_connection(self):self.child(ready_first=False)
    def test_actual_readonly_child_dispatch_short_request(self):self.child()
    def test_backend_pid_not_from_parent_or_mismatched_driver(self):self.child(wrong_pid=True)
    def test_normal_close_ack_after_close(self):self.child(query=False)

class BackendObservationTests(TestCase):
    def observe(self, *, absent=True, generation=True, worker_timeout=False):
        import sys
        from contextlib import ExitStack
        from app import md08_f5f_prepare as prep, md08_f5n_independent as independent
        from app.md08_f5d_evidence import fingerprint
        raw=FakeDriver([1.])
        raw.info=SimpleNamespace(server_version=170004)
        old_execute=raw.execute
        sqlgen=("123","1000.000000")
        def execute(sql,args=None):
            result=old_execute(sql,args)
            if "FROM pg_control_system()" in sql:
                raw.rows=sqlgen if generation else ("123","1001.000000")
            if "pg_stat_activity" in sql:raw.rows=(absent,)
            return result
        raw.execute=execute
        driver=MagicMock()
        connection=MagicMock();connection.__enter__.return_value=raw
        def connect(**kwargs):
            raw.timeout=int(kwargs["options"].split("statement_timeout=")[1].split()[0])
            return connection
        driver.connect.side_effect=connect
        machine=Mock(review={"cluster":"123","sql_generation":fingerprint(sqlgen)},
                     review_sha="a"*64,prearm_document={})
        machine.load_review.return_value=machine.review
        machine.load_prearm.return_value={}
        with ExitStack() as st:
            def p(obj,name,**kw):return st.enter_context(patch.object(obj,name,**kw))
            st.enter_context(patch.dict(sys.modules,{"psycopg":driver}))
            p(d,"LIVE_ENABLED",new=True);p(d,"cleanup_window",return_value=(1001.,101.))
            p(d.time,"time",return_value=1000.);p(d.time,"monotonic",return_value=100.)
            p(d.os,"getpid",return_value=10);p(d.os,"getppid",return_value=10)
            p(a,"process_identity",return_value=("identity",));p(a,"lock_paths",return_value=[])
            p(a,"lock_snapshot",return_value=());p(prep,"admin_socket",return_value="/synthetic")
            def work(fn,wall,mono):
                if worker_timeout:raise TimeoutError
                return fn()
            worker=p(independent,"_bounded_work",side_effect=work)
            if worker_timeout:
                with self.assertRaises(TimeoutError):d.backend_absent(machine,132)
                driver.connect.assert_not_called()
            elif not generation or not absent:
                with self.assertRaises(tx.Hold):d.backend_absent(machine,132)
            else:
                self.assertTrue(d.backend_absent(machine,132))
            worker.assert_called_once()
            domain=[(q,args) for q,args,ms in raw.calls if q not in (d.SET_TIMEOUT_SQL,d.READ_TIMEOUT_SQL)]
            expected=[] if worker_timeout else [domain[0]]
            if generation and not worker_timeout:expected.append(("SELECT NOT EXISTS(SELECT FROM pg_catalog.pg_stat_activity WHERE pid=%s)",(132,)))
            self.assertEqual(domain,expected)
            self.assertTrue(all("terminate" not in q and "cancel" not in q for q,args in domain))

    def test_exact_pid_absence_on_same_cluster(self):self.observe()
    def test_pid_still_present_or_recycled_is_hold(self):self.observe(absent=False)
    def test_cluster_generation_drift_blocks_absence_claim(self):self.observe(generation=False)
    def test_worker_timeout_no_retry_no_probe_success(self):self.observe(worker_timeout=True)
