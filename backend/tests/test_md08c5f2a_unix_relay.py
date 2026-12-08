"""F2-A exercises real local Unix sockets only; no Docker or TCP dialing."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import time

import pytest

from app import md08_c5f2a_unix_relay as module
from app.md08_c5f2a_unix_relay import RelayError, RelayLimits, SyntheticUnixRelay


@pytest.fixture
def private_dir():
    # Linux sockaddr_un is limited to 108 bytes including the terminator.
    with tempfile.TemporaryDirectory(prefix="fsr-") as path:
        yield Path(path)


def relay(directory, *, limits=RelayLimits(), seconds=3.0, name="kis.sock"):
    return SyntheticUnixRelay(directory=directory, name=name,
                              deadline=time.monotonic() + seconds, limits=limits)


def connect(server):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2)
    client.connect(str(server.path))
    return client


def exchange(server, request=b"hello", reply=b"world"):
    # Test caller owns the synthetic peer. Relay owns the returned stream.
    upstream, peer = socket.socketpair()
    results, errors = [], []
    calls = []

    def factory(deadline):
        calls.append(deadline)
        return upstream

    def run():
        try:
            results.append(server.serve_one(factory))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    try:
        peer.settimeout(2)
        with connect(server) as client:
            worker.start()
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            data = b""
            while part := peer.recv(1024):
                data += part
            assert data == request
            peer.sendall(reply)
            peer.shutdown(socket.SHUT_WR)
            data = b""
            while part := client.recv(1024):
                data += part
            assert data == reply
        worker.join(2)
        assert not worker.is_alive()
        assert not errors, errors
        assert len(calls) == 1
        assert results[0].client_bytes == len(request)
        assert results[0].upstream_bytes == len(reply)
        return results[0]
    finally:
        peer.close()
        upstream.close()
        if worker.ident is not None:
            worker.join(2)


@pytest.mark.parametrize("name", ["kis.sock", ".s.PGSQL.5432"])
def test_real_duplex_and_half_close(private_dir, name):
    with relay(private_dir, name=name) as server:
        info = server.path.lstat()
        assert stat.S_ISSOCK(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_uid == os.geteuid()
        exchange(server)
    assert not server.path.exists()


@pytest.mark.parametrize("kwargs", [
    {"max_connections": 0}, {"max_connections": True},
    {"max_bytes": 0}, {"max_bytes": 16 * 1024 * 1024 + 1},
    {"idle_seconds": float("nan")}, {"idle_seconds": 11},
])
def test_invalid_limits(kwargs):
    with pytest.raises(RelayError, match="MD08_F2A_LIMITS_INVALID"):
        RelayLimits(**kwargs)


@pytest.mark.parametrize("seconds", [-1.0, float("nan"), 120.0])
def test_invalid_absolute_deadline(private_dir, seconds):
    with pytest.raises(RelayError, match="MD08_F2A_DEADLINE_INVALID"):
        relay(private_dir, seconds=seconds)


def test_socket_name_allowlist(private_dir):
    with pytest.raises(RelayError, match="MD08_F2A_SOCKET_NAME_INVALID"):
        relay(private_dir, name="../other.sock")


def test_unsafe_directory_mode(private_dir):
    private_dir.chmod(0o755)
    with pytest.raises(RelayError, match="MD08_F2A_DIRECTORY_INVALID"):
        relay(private_dir)


def test_ancestor_symlink_rejected(private_dir):
    real = private_dir / "real"
    real.mkdir(mode=0o700)
    (real / "nested").mkdir(mode=0o700)
    alias = private_dir / "alias"
    alias.symlink_to(real)
    with pytest.raises(RelayError, match="MD08_F2A_DIRECTORY_INVALID"):
        relay(alias / "nested")


@pytest.mark.parametrize("kind", ["file", "symlink", "socket"])
def test_existing_socket_path_is_never_unlinked(private_dir, kind):
    path = private_dir / "kis.sock"
    sentinel = private_dir / "sentinel"
    sentinel.write_text("preserve")
    old = None
    try:
        if kind == "file":
            path.write_text("preserve")
        elif kind == "symlink":
            path.symlink_to(sentinel)
        else:
            old = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old.bind(str(path))
        info = path.lstat()
        with pytest.raises(RelayError, match="MD08_F2A_BIND_FAILED"):
            with relay(private_dir):
                pytest.fail("unexpected bind")
        after = path.lstat()
        assert (info.st_dev, info.st_ino) == (after.st_dev, after.st_ino)
        assert sentinel.read_text() == "preserve"
    finally:
        if old:
            old.close()


def test_replaced_socket_path_not_removed(private_dir):
    server = relay(private_dir)
    with pytest.raises(RelayError, match="MD08_F2A_SOCKET_IDENTITY_CHANGED"):
        with server:
            server.path.unlink()
            server.path.write_text("foreign")
    assert server.path.read_text() == "foreign"


def test_peer_uid_mismatch_precedes_factory(private_dir, monkeypatch):
    monkeypatch.setattr(module, "_peer_uid", lambda conn: os.geteuid() + 1)
    with relay(private_dir) as server, connect(server):
        with pytest.raises(RelayError, match="MD08_F2A_PEER_UID_MISMATCH"):
            server.serve_one(lambda _: pytest.fail("factory must not be called"))
        with pytest.raises(RelayError, match="MD08_F2A_RELAY_UNAVAILABLE"):
            server.serve_one(lambda _: pytest.fail("faulted relay must not retry"))


def test_non_unix_upstream_is_rejected_and_closed(private_dir):
    # Merely create an unconnected socket; never dial a TCP endpoint.
    upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with relay(private_dir) as server, connect(server):
        with pytest.raises(RelayError, match="MD08_F2A_SYNTHETIC_UPSTREAM_REQUIRED"):
            server.serve_one(lambda _: upstream)
    assert upstream.fileno() == -1


def test_connection_limit(private_dir):
    with relay(private_dir, limits=RelayLimits(max_connections=1)) as server:
        exchange(server)
        with pytest.raises(RelayError, match="MD08_F2A_CONNECTION_LIMIT"):
            server.serve_one(lambda _: pytest.fail("limit reached"))


def test_aggregate_byte_limit(private_dir):
    with relay(private_dir, limits=RelayLimits(max_bytes=10)) as server:
        exchange(server)
        with pytest.raises(RelayError, match="MD08_F2A_BYTE_LIMIT"):
            server.serve_one(lambda _: pytest.fail("limit reached"))


def test_oversize_input_is_not_forwarded(private_dir):
    upstream, peer = socket.socketpair()
    try:
        peer.settimeout(1)
        with relay(private_dir, limits=RelayLimits(max_bytes=4)) as server, connect(server) as client:
            client.sendall(b"12345")
            with pytest.raises(RelayError, match="MD08_F2A_BYTE_LIMIT"):
                server.serve_one(lambda _: upstream)
        assert peer.recv(16) == b""
    finally:
        upstream.close()
        peer.close()


def test_idle_timeout_closes_both_streams(private_dir):
    upstream, peer = socket.socketpair()
    try:
        with relay(private_dir, limits=RelayLimits(idle_seconds=0.05)) as server, connect(server) as client:
            with pytest.raises(RelayError, match="MD08_F2A_IDLE_TIMEOUT"):
                server.serve_one(lambda _: upstream)
            assert client.recv(16) == b""
            assert upstream.fileno() == -1
    finally:
        upstream.close()
        peer.close()


def test_accept_is_bounded_by_absolute_deadline(private_dir):
    with relay(private_dir, seconds=0.15) as server:
        with pytest.raises(RelayError, match="MD08_F2A_DEADLINE"):
            server.serve_one(lambda _: pytest.fail("no peer"))


def test_stream_absolute_deadline_precedes_idle_budget(private_dir):
    upstream, peer = socket.socketpair()
    try:
        with relay(private_dir, seconds=0.2) as server, connect(server):
            with pytest.raises(RelayError, match="MD08_F2A_DEADLINE"):
                server.serve_one(lambda _: upstream)
        assert upstream.fileno() == -1
    finally:
        upstream.close()
        peer.close()


def test_concurrent_serve_and_close_rejected(private_dir):
    upstream, peer = socket.socketpair()
    ready, release = threading.Event(), threading.Event()
    errors = []

    def factory(_):
        ready.set()
        if not release.wait(1):
            raise RuntimeError("test release missing")
        return upstream

    def serve(server):
        try:
            server.serve_one(factory)
        except Exception as exc:
            errors.append(exc)

    try:
        with relay(private_dir) as server, connect(server) as client:
            worker = threading.Thread(target=serve, args=(server,), daemon=True)
            worker.start()
            try:
                assert ready.wait(1)
                with pytest.raises(RelayError, match="MD08_F2A_CONCURRENT_SERVE_FORBIDDEN"):
                    server.serve_one(lambda _: pytest.fail("second factory"))
                with pytest.raises(RelayError, match="MD08_F2A_CLOSE_WHILE_SERVING"):
                    server.close()
                assert server.path.exists()
            finally:
                client.shutdown(socket.SHUT_WR)
                peer.shutdown(socket.SHUT_WR)
                release.set()
                worker.join(2)
            assert not worker.is_alive()
            assert not errors
    finally:
        upstream.close()
        peer.close()
