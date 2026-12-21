"""No real connections: exercise the post-lease probe contract and wire refusal parser."""
import socket
import ssl
import struct
import time
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import md08_f5f_writer as w, md08_f5d_ops as ops
from app import md08_f5d_transition as t

SRC = "172.23.0.1"
def denial(source=SRC,replication=False):
    msg = f'pg_hba.conf rejects {"replication connection" if replication else "connection"} for host "{source}", user "folio_md08_writer"'
    if not replication:
        msg += ', database "folio", no encryption'
    return b"S FATAL".replace(b" ",b"")+b"\0C28000\0M"+msg.encode()+b"\0\0"


class Wire(unittest.TestCase):
    def test_off_no_network(self):
        with patch("socket.socket") as sock,self.assertRaises(t.Hold):
            w.negative("172.23.0.4",SRC,b"ca","a"*64,"plaintext",1,1)
        sock.assert_not_called()

    def test_hba_denials_only(self):
        for repl in (True,False):
            w.rejected(denial(replication=repl),SRC,repl)
        for invalid in (b"",denial().replace(b"28000",b"28P01"),
                        denial().replace(b"rejects",b"no entry"),denial("172.23.0.9"),
                        denial()[:-1],denial().replace(b"folio_md08_writer",b"folio")):
            with self.assertRaises(t.Hold):
                w.rejected(invalid,SRC,False)
        with self.assertRaises(t.Hold):
            w.rejected(denial(),SRC,True)

    def test_no_password_sent(self):
        sock = Mock()
        msg = denial()
        sock.recv.side_effect = [b"E",struct.pack("!I",len(msg)+4),msg]
        w.startup_rejected(sock,SRC,False,time.monotonic()+10,time.time()+10)
        sock.sendall.assert_called_once()
        self.assertIn(b"folio_md08_writer",sock.sendall.call_args.args[0])
        self.assertNotIn(b"password",sock.sendall.call_args.args[0])

    def test_authentication_challenge_or_eof_not_hba_reject(self):
        for response in (b"R",b""):
            sock = Mock()
            sock.recv.return_value = response
            with self.assertRaises(t.Hold):
                w.startup_rejected(sock,SRC,False,time.monotonic()+10,time.time()+10)
            sock.sendall.assert_called_once()

    def test_bounded_timeout(self):
        for deadline,expiry in ((time.monotonic()-1,time.time()+10),
                                (time.monotonic()+10,time.time()-1)):
            with self.assertRaises(t.Hold):
                w.bounded(deadline,expiry)

    def test_wrong_ca_requires_chain_verification_failure(self):
        for code,pass_expected in ((20,True),(62,False)):
            err = ssl.SSLCertVerificationError()
            err.verify_code = code
            with patch.object(ops,"ENABLED",True),patch.object(t,"TRANSITION_ENABLED",True), \
                    patch.object(w.socket,"socket") as factory,patch.object(w.ssl,"SSLContext") as context:
                sock = factory.return_value.__enter__.return_value
                sock.getsockname.return_value = (SRC,54321)
                sock.getpeername.return_value = ("172.23.0.4",5432)
                sock.recv.return_value = b"S"
                context.return_value.wrap_socket.side_effect = err
                args = ("172.23.0.4",SRC,b"ca","a"*64,"wrong_ca",time.monotonic()+10,time.time()+10)
                if pass_expected:
                    w.negative(*args)
                else:
                    with self.assertRaises(t.Hold):
                        w.negative(*args)
                sock.sendall.assert_called_once_with(struct.pack("!II",8,80877103))

    def test_wrong_ca_accepted_is_failure(self):
        with patch.object(ops,"ENABLED",True),patch.object(t,"TRANSITION_ENABLED",True), \
                patch.object(w.socket,"socket") as factory,patch.object(w.ssl,"SSLContext"):
            sock = factory.return_value.__enter__.return_value
            sock.getsockname.return_value = (SRC,54321)
            sock.getpeername.return_value = ("172.23.0.4",5432)
            sock.recv.return_value = b"S"
            with self.assertRaisesRegex(t.Hold,"WRONG_CA_ACCEPTED"):
                w.negative("172.23.0.4",SRC,b"ca","a"*64,"wrong_ca",time.monotonic()+10,time.time()+10)

    def test_writer_receipt_cannot_be_reused_after_reload(self):
        from app import md08_f5d_site as site
        from app.md08_f5d_evidence import encode
        run = Mock(uid="a"*64,expiry=time.time()+60)
        machine = Mock(root=Path("/synthetic"),review_sha="b"*64,review={"db_cid":"c"*64})
        data = encode(dict(run=run.uid,review=machine.review_sha,db_cid="c"*64,generation="d"*64,
                           observed=time.time(),checks=dict.fromkeys(("writer_tls","plaintext_denied",
                            "wrong_source_denied","replication_denied","wrong_ca_denied"),True)))
        machine.writer_probe_digest = ops.digest(data)
        from contextlib import nullcontext
        machine.local_admin.return_value = nullcontext(Mock())
        with patch.object(ops,"ENABLED",True),patch.object(t,"TRANSITION_ENABLED",True), \
                patch.object(ops,"read",return_value=data),patch.object(site,"config_generation",return_value="e"*64), \
                self.assertRaisesRegex(t.Hold,"WRITER_GENERATION"):
            w.check_record(machine,run,time.monotonic()+50)

    def test_tampered_writer_receipt_never_queries_database(self):
        run = Mock(uid="a"*64,expiry=time.time()+60)
        machine = Mock(root=Path("/synthetic"),writer_probe_digest="b"*64)
        with patch.object(ops,"ENABLED",True),patch.object(t,"TRANSITION_ENABLED",True), \
                patch.object(ops,"read",return_value=b"changed"),self.assertRaisesRegex(t.Hold,"WRITER_PROBE_READBACK"):
            w.check_record(machine,run,time.monotonic()+50)
        machine.local_admin.assert_not_called()


class ProbeSequence(unittest.TestCase):
    def setUp(self):
        from contextlib import nullcontext
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.run = Mock(uid="a"*64,expiry=time.time()+60,approval="approval",attempt="attempt")
        self.run.encode.return_value = b"synthetic"
        self.run.scope.return_value = ("synthetic",)
        for name in ("approval","attempt","pending.json"):
            ops.once(root/name,b"synthetic")
        self.directory = root/"credential"
        self.directory.mkdir(mode=0o700)
        ops.once(self.directory/"server-ca.crt",b"ca")
        self.machine = Mock(root=root,review_sha="b"*64,db_ip="172.23.0.4",
                            review={"leaf_sha256":"c"*64,"db_cid":"d"*64})
        self.db = Mock()
        self.machine.local_admin.side_effect = lambda:nullcontext(self.db)
        self.db.execute.return_value.fetchall.return_value = [self.run.scope()]
        self.db.execute.return_value.fetchone.side_effect = [(True,),(True,),(0,)]
        self.guard = Mock()
        self.calls = []
        self.enterContext(patch.object(ops,"ENABLED",True))
        self.enterContext(patch.object(t,"TRANSITION_ENABLED",True))
        self.enterContext(patch("app.md08_f5f_prepare.inspect_database"))
        self.enterContext(patch("app.md08_f5d_site.config_generation",return_value="e"*64))
        self.enterContext(patch.object(w,"config",return_value=(SRC,"172.23.0.2",b"ca",b"other")))
        self.enterContext(patch.object(w,"positive",side_effect=lambda *args:self.calls.append("positive")))
        self.negative = self.enterContext(patch.object(w,"negative",side_effect=self.observe_negative))
        self.record = root/(self.run.uid+".writer-probe")

    def observe_negative(self,address,source,ca,leaf,mode,*args):
        self.assertEqual(self.calls[0],"positive")
        self.calls.append(mode)

    def verify(self):
        return w.verify(self.machine,self.run,self.directory,b"synthetic",time.monotonic()+50,self.guard)

    def test_exact_matrix_and_no_replay(self):
        self.assertTrue(self.verify())
        self.assertEqual(self.calls,["positive","plaintext","wrong_source","replication","wrong_ca"])
        self.assertEqual(ops.digest(ops.read(self.record)),self.machine.writer_probe_digest)
        with self.assertRaisesRegex(t.Hold,"WRITER_PROBE_REPLAY"):
            self.verify()
        self.assertEqual(len(self.calls),5)

    def test_negative_failure_never_seals_result(self):
        self.negative.side_effect = t.Hold("NEGATIVE_ACCEPTED")
        with self.assertRaisesRegex(t.Hold,"NEGATIVE_ACCEPTED"):
            self.verify()
        self.assertEqual(self.calls,["positive"])
        self.assertFalse(self.record.exists())
        self.negative.assert_called_once()

    def test_scope_drift_prevents_any_writer_probe(self):
        self.db.execute.return_value.fetchall.return_value = []
        with self.assertRaisesRegex(t.Hold,"WRITER_SCOPE"):
            self.verify()
        self.assertEqual(self.calls,[])
        self.assertFalse(self.record.exists())
