"""No external network: fixed relay tests use fake DNS and local TCP/TLS."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import time

import pytest

from app import md08_c5f2b2_kis_relay as relay
from app.md08_c5f2a_unix_relay import RelayError
from app.md08_c5f2b1_kis_boundary import KisUnixHTTPSConnection
from app.md08_https_adapter import KIS_HOSTNAME, KIS_PORT


def dns_output(*ips):
    return json.dumps([[int(socket.AF_INET), int(socket.SOCK_STREAM),
                        socket.IPPROTO_TCP, "", [ip, KIS_PORT]] for ip in ips]).encode()


def deadline(seconds=3):
    return time.monotonic() + seconds


def test_default_gate_precedes_bind_dns_and_tcp(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("live operation reached")
    monkeypatch.setattr(relay, "_run_resolver_process", forbidden)
    with tempfile.TemporaryDirectory(prefix="fsb-") as root:
        obj = relay.KisFixedRelay(directory=Path(root), deadline=deadline())
        for action in (obj.__enter__, obj.serve_one,
                       lambda: relay._resolve_kis(deadline()),
                       lambda: relay._dial_kis("8.8.8.8", deadline())):
            with pytest.raises(RelayError, match="MD08_F2B2_LIVE_RELAY_BLOCKED"):
                action()
        assert not obj.path.exists()


def test_parse_valid_answers():
    assert relay._parse_resolver_output(dns_output("8.8.8.8", "1.1.1.1", "8.8.8.8")) == (
        "8.8.8.8", "1.1.1.1",
    )


@pytest.mark.parametrize("raw", [
    b"", b"{}",
    b"[" * 1000, b"x" * 8193,
    b"[[true,1,6,\"\",[\"8.8.8.8\",9443]]]",
    dns_output("8.8.8.8", "127.0.0.1"),
    dns_output("::1"),
    b"[[2,1,6,\"\",[\"8.8.8.8\",443]]]",
])
def test_parse_invalid_answers(raw):
    with pytest.raises(RelayError, match="MD08_F2B2_DNS_INVALID"):
        relay._parse_resolver_output(raw)


def test_actual_resolver_child_fixture_no_dns():
    raw = dns_output("8.8.8.8")
    source = "import sys; sys.stdout.buffer.write(" + repr(raw) + ")"
    assert relay._parse_resolver_output(
        relay._run_resolver_process(source, deadline=deadline())
    ) == ("8.8.8.8",)


def test_resolver_timeout_kills_and_reaps_direct_child(tmp_path):
    pidfile = tmp_path / "pid"
    source = (
        "import os,time; from pathlib import Path; "
        "Path(" + repr(str(pidfile)) + ").write_text(str(os.getpid())); time.sleep(30)"
    )
    start = time.monotonic()
    with pytest.raises(RelayError, match="MD08_F2B2_DNS_TIMEOUT"):
        relay._run_resolver_process(source, deadline=deadline(1.0))
    assert time.monotonic() - start < 4
    pid = int(pidfile.read_text())
    assert not Path(f"/proc/{pid}").exists()


@pytest.mark.parametrize("source", ["raise SystemExit(2)", "print('x'*9000)"])
def test_resolver_failure_or_oversize(source):
    with pytest.raises(RelayError, match="MD08_F2B2_DNS_FAILED"):
        relay._run_resolver_process(source, deadline=deadline())


def test_resolver_expired_precedes_process_creation(monkeypatch):
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k: pytest.fail("process created"))
    with pytest.raises(RelayError, match="MD08_F2B2_CONNECT_DEADLINE"):
        relay._run_resolver_process("pass", deadline=time.monotonic() - 1)


def test_resolver_uses_only_fixed_child_code(monkeypatch):
    calls = []
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    def fixture(source, *, deadline):
        calls.append(source)
        return dns_output("8.8.8.8")
    monkeypatch.setattr(relay, "_run_resolver_process", fixture)
    assert relay._resolve_kis(deadline()) == ("8.8.8.8",)
    assert calls == [relay._RESOLVER_SOURCE]
    assert 'getaddrinfo("openapi.koreainvestment.com", 9443' in calls[0]


@pytest.mark.parametrize("mode", ["success", "failed", "wrong_peer", "timeout"])
def test_numeric_dial_exactly_once_and_close_on_error(monkeypatch, mode):
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    calls = []
    class FakeSocket:
        closed = False
        def settimeout(self, value):
            assert 0 < value <= 3
        def connect(self, addr):
            calls.append(addr)
            if mode == "failed":
                raise OSError("synthetic")
            if mode == "timeout":
                raise TimeoutError("synthetic")
        def getpeername(self):
            return ("1.1.1.1" if mode == "wrong_peer" else "8.8.8.8", KIS_PORT)
        def close(self):
            self.closed = True
    fake = FakeSocket()
    def create(*args):
        assert args == (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        return fake
    monkeypatch.setattr(relay.socket, "socket", create)
    if mode == "success":
        assert relay._dial_kis("8.8.8.8", deadline()) is fake
        assert not fake.closed
    else:
        error = {"failed": "CONNECT_FAILED", "wrong_peer": "UPSTREAM_IDENTITY_MISMATCH",
                 "timeout": "CONNECT_DEADLINE"}[mode]
        with pytest.raises(RelayError, match=error):
            relay._dial_kis("8.8.8.8", deadline())
        assert fake.closed
    assert calls == [("8.8.8.8", KIS_PORT)]


def test_invalid_ip_never_creates_tcp_socket(monkeypatch):
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    monkeypatch.setattr(relay.socket, "socket", lambda *a, **k: pytest.fail("TCP created"))
    with pytest.raises(RelayError, match="MD08_F2B2_DNS_INVALID"):
        relay._dial_kis("127.0.0.1", deadline())


def test_fixed_relay_no_alternate_ip_retry(monkeypatch):
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    calls = []
    monkeypatch.setattr(relay, "_resolve_kis", lambda _: ("8.8.8.8", "1.1.1.1"))
    def fail(ip, until):
        calls.append(ip)
        assert 0 < until - time.monotonic() <= 5
        raise RelayError("MD08_F2B2_CONNECT_FAILED")
    monkeypatch.setattr(relay, "_dial_kis", fail)
    with tempfile.TemporaryDirectory(prefix="fsb-") as root:
        obj = relay.KisFixedRelay(directory=Path(root), deadline=deadline())
        with pytest.raises(RelayError, match="MD08_F2B2_CONNECT_FAILED"):
            obj._open_upstream(deadline())
    assert calls == ["8.8.8.8"]


def test_actual_tls_through_fixed_relay_and_loopback_tcp(tmp_path, monkeypatch):
    # Only this fixture substitutes local resolver/dial and gate. Production
    # remains blocked and the real common relay pumps opaque TLS bytes.
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key), "-out", str(cert), "-days", "2",
        "-subj", "/CN=" + KIS_HOSTNAME, "-addext", "subjectAltName=DNS:" + KIS_HOSTNAME,
    ], check=True, capture_output=True, timeout=15)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert), str(key))
    names, errors, results, dial_calls = [], [], [], []
    server_ctx.set_servername_callback(lambda sock, name, ctx: names.append(name))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(4)
        port = listener.getsockname()[1]
        monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
        monkeypatch.setattr(relay, "_resolve_kis", lambda _: ("127.0.0.1",))
        monkeypatch.setattr(relay, "KIS_PORT", port)
        def local_dial(ip, until):
            assert ip == "127.0.0.1"
            dial_calls.append(ip)
            conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                conn.settimeout(min(3, until - time.monotonic()))
                conn.connect((ip, port))
                return conn
            except BaseException:
                conn.close()
                raise
        monkeypatch.setattr(relay, "_dial_kis", local_dial)

        def upstream_server():
            try:
                raw, _ = listener.accept()
                with raw:
                    raw.settimeout(4)
                    with server_ctx.wrap_socket(raw, server_side=True) as tls:
                        data = bytearray()
                        while b"\r\n\r\n" not in data:
                            chunk = tls.recv(1024)
                            if not chunk:
                                raise RuntimeError("missing request")
                            data.extend(chunk)
                            if len(data) > 4096:
                                raise RuntimeError("request too large")
                        assert b"Host: " + KIS_HOSTNAME.encode() + b":9443\r\n" in data
                        tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
                        clear = tls.unwrap()
                        with clear:
                            clear.shutdown(socket.SHUT_WR)
                            assert clear.recv(1) == b""
            except BaseException as exc:
                errors.append(exc)

        def relay_worker(obj):
            try:
                results.append(obj.serve_one())
            except BaseException as exc:
                errors.append(exc)

        with tempfile.TemporaryDirectory(prefix="fsb-") as root:
            obj = relay.KisFixedRelay(directory=Path(root), deadline=deadline(8))
            with obj:
                threads = [threading.Thread(target=upstream_server, daemon=True),
                           threading.Thread(target=relay_worker, args=(obj,), daemon=True)]
                for thread in threads:
                    thread.start()
                conn = None
                try:
                    ctx = ssl.create_default_context(cafile=str(cert))
                    conn = KisUnixHTTPSConnection(directory=Path(root), deadline=deadline(4), context=ctx)
                    conn.request("GET", "/synthetic")
                    assert conn.getresponse().read() == b"OK"
                    clear = conn.sock.unwrap()
                    with clear:
                        clear.shutdown(socket.SHUT_WR)
                        assert clear.recv(1) == b""
                finally:
                    if conn is not None:
                        conn.close()
                    for thread in threads:
                        thread.join(9)
                assert all(not thread.is_alive() for thread in threads)
                assert not errors, errors
                assert len(results) == 1
                assert results[0].client_bytes > 0 and results[0].upstream_bytes > 0
                assert names == [KIS_HOSTNAME]
                assert dial_calls == ["127.0.0.1"]
            assert not obj.path.exists()
