"""Offline DNS and actual TLS over a local Unix socket. Never dial KIS."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time

import pytest

from app import md08_c5f2b1_kis_boundary as boundary
from app.md08_c5f2b1_kis_boundary import (
    KisBoundaryError, KisUnixHTTPSConnection, validate_kis_dns_answers,
)
from app.md08_https_adapter import KIS_HOSTNAME, KIS_PORT


def answer(ip="8.8.8.8", port=KIS_PORT):
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))


def test_canonical_order_and_deduplication():
    assert validate_kis_dns_answers([answer(), answer("1.1.1.1"), answer()]) == (
        "8.8.8.8", "1.1.1.1",
    )


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.1",
    "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.1.2.3",
    "240.0.0.1", "255.255.255.255", "192.0.2.1", "198.18.0.1",
    "192.0.0.9",
])
def test_forbidden_address_rejects_whole_answer_set(ip):
    with pytest.raises(KisBoundaryError, match="MD08_F2B_DNS_ADDRESS_FORBIDDEN"):
        validate_kis_dns_answers([answer(), answer(ip)])


@pytest.mark.parametrize("records", [
    [], [answer()] * 33, [answer(port=443)], [answer("08.8.8.8")],
    [answer("example.invalid")], [("bad",)], [answer(port=True)],
    [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
      ("::ffff:8.8.8.8", KIS_PORT, 0, 0))],
    [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", ("8.8.8.8", KIS_PORT))],
])
def test_invalid_records_fail_closed(records):
    with pytest.raises(KisBoundaryError, match="MD08_F2B_DNS_ANSWERS_INVALID"):
        validate_kis_dns_answers(records)


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    # CI Linux includes OpenSSL. Missing executable fails the test rather than skipping.
    assert shutil.which("openssl"), "OpenSSL required for offline TLS fixture"
    root = tmp_path_factory.mktemp("md08-tls")
    result = {}
    for hostname in (KIS_HOSTNAME, "wrong.invalid"):
        key = root / (hostname + ".key")
        cert = root / (hostname + ".pem")
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "2",
            "-subj", "/CN=" + hostname, "-addext", "subjectAltName=DNS:" + hostname,
        ], check=True, capture_output=True, timeout=15)
        result[hostname] = (cert, key)
    return result


@pytest.fixture
def endpoint():
    with tempfile.TemporaryDirectory(prefix="fsk-") as dirname:
        directory = Path(dirname)
        path = directory / "kis.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.settimeout(3)
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(1)
        try:
            yield directory, listener
        finally:
            listener.close()


def make_tls_connection(endpoint, context=None, seconds=2.5):
    return KisUnixHTTPSConnection(
        directory=endpoint[0], context=context, deadline=time.monotonic() + seconds,
    )


def serve_tls(listener, pair, errors, names, *, respond=False):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*map(str, pair))
    ctx.set_servername_callback(lambda sock, name, context: names.append(name))
    try:
        raw, _ = listener.accept()
        with raw:
            raw.settimeout(3)
            with ctx.wrap_socket(raw, server_side=True) as tls:
                if respond:
                    data = bytearray()
                    while b"\r\n\r\n" not in data:
                        chunk = tls.recv(1024)
                        if not chunk:
                            raise RuntimeError("missing synthetic request")
                        data.extend(chunk)
                        if len(data) > 4096:
                            raise RuntimeError("oversized synthetic request")
                    assert b"Host: " + KIS_HOSTNAME.encode() + b":9443\r\n" in data
                    tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
    except Exception as exc:
        errors.append(exc)


def test_actual_tls_http_exchange_and_fixed_sni(endpoint, tls_files):
    pair = tls_files[KIS_HOSTNAME]
    ctx = ssl.create_default_context(cafile=str(pair[0]))
    errors, names = [], []
    worker = threading.Thread(target=serve_tls, args=(endpoint[1], pair, errors, names),
                              kwargs={"respond": True}, daemon=True)
    worker.start()
    conn = make_tls_connection(endpoint, ctx)
    try:
        conn.request("GET", "/synthetic")
        assert conn.getresponse().read() == b"OK"
        assert names == [KIS_HOSTNAME]
    finally:
        conn.close()
        worker.join(4)
    assert not worker.is_alive()
    assert not errors
    with pytest.raises(KisBoundaryError, match="MD08_F2B_RECONNECT_FORBIDDEN"):
        conn.connect()


@pytest.mark.parametrize("mode", ["wrong_hostname", "untrusted_certificate"])
def test_actual_tls_rejects_invalid_identity(endpoint, tls_files, mode):
    if mode == "wrong_hostname":
        pair = tls_files["wrong.invalid"]
        ctx = ssl.create_default_context(cafile=str(pair[0]))
    else:
        pair = tls_files[KIS_HOSTNAME]
        ctx = ssl.create_default_context(cafile=str(tls_files["wrong.invalid"][0]))
    errors, names = [], []
    worker = threading.Thread(target=serve_tls, args=(endpoint[1], pair, errors, names), daemon=True)
    worker.start()
    conn = make_tls_connection(endpoint, ctx)
    try:
        with pytest.raises(KisBoundaryError, match="MD08_F2B_TLS_CERTIFICATE_REJECTED"):
            conn.connect()
        assert conn.sock is None
    finally:
        conn.close()
        worker.join(4)
    assert not worker.is_alive()
    assert names == [KIS_HOSTNAME]


def test_verification_cannot_be_disabled(endpoint):
    ctx = ssl._create_unverified_context()
    with pytest.raises(KisBoundaryError, match="MD08_F2B_TLS_VERIFICATION_REQUIRED"):
        make_tls_connection(endpoint, ctx)


def test_tunnel_and_mutated_endpoint_rejected(endpoint):
    conn = make_tls_connection(endpoint)
    with pytest.raises(KisBoundaryError, match="MD08_F2B_TUNNEL_FORBIDDEN"):
        conn.set_tunnel("example.invalid")
    conn.host = "example.invalid"
    with pytest.raises(KisBoundaryError, match="MD08_F2B_ENDPOINT_INVALID"):
        conn.connect()


def test_non_socket_and_symlink_rejected(endpoint):
    path = endpoint[0] / "kis.sock"
    path.unlink()
    sentinel = endpoint[0] / "sentinel"
    sentinel.write_text("preserve")
    path.symlink_to(sentinel)
    with pytest.raises(KisBoundaryError, match="MD08_F2B_SOCKET_INVALID"):
        make_tls_connection(endpoint)
    assert sentinel.read_text() == "preserve"


def test_permission_change_rejected(endpoint):
    conn = make_tls_connection(endpoint)
    (endpoint[0] / "kis.sock").chmod(0o666)
    with pytest.raises(KisBoundaryError, match="MD08_F2B_SOCKET_INVALID"):
        conn.connect()


def test_peer_uid_mismatch_before_tls(endpoint, monkeypatch):
    conn = make_tls_connection(endpoint)
    monkeypatch.setattr(boundary, "_peer_uid", lambda sock: os.geteuid() + 1)
    with pytest.raises(KisBoundaryError, match="MD08_F2B_PEER_OR_SOCKET_CHANGED"):
        conn.connect()
    assert conn.sock is None


def test_handshake_stall_is_bounded(endpoint):
    conn = make_tls_connection(endpoint, seconds=0.3)
    start = time.monotonic()
    # The listening socket exists but no TLS server answers.
    with pytest.raises(KisBoundaryError, match="MD08_F2B_CONNECT_DEADLINE"):
        conn.connect()
    assert time.monotonic() - start < 2
    assert conn.sock is None
