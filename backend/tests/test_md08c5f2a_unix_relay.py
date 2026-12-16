"""F2-A exercises real local Unix sockets only; no Docker or TCP dialing."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import socket
import stat
import struct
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


@pytest.mark.parametrize("empty", [True, False])
def test_already_closed_tcp_fin_requires_no_pending_bytes(empty):
    # Real Linux TCP terminal state: a duplicate SHUT_WR after both FINs
    # can report ENOTCONN. Only clean EOF with no pending relay data qualifies.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2) as target:
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(2)
                target.shutdown(socket.SHUT_WR)
                assert peer.recv(1) == b""
                peer.sendall(b"last-record")
                peer.shutdown(socket.SHUT_WR)
                assert target.recv(11, socket.MSG_WAITALL) == b"last-record"
                assert target.recv(1) == b""
            # Kernel must reproduce ENOTCONN; do not fake this on the CI host.
            with pytest.raises(OSError) as err:
                target.shutdown(socket.SHUT_WR)
            assert err.value.errno == errno.ENOTCONN
            if empty:
                module._shutdown_write(target, buffers_empty=True)
            else:
                with pytest.raises(RelayError, match="MD08_F2A_STREAM_FAILED") as refused:
                    module._shutdown_write(target, buffers_empty=False)
                assert refused.value.phase == "shutdown"
                assert refused.value.socket_errno == errno.ENOTCONN


def test_tcp_reset_is_not_clean_eof():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2) as target:
            peer, _ = listener.accept()
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            peer.close()
            # Wait for RST without consuming the pending socket error.
            import select
            assert select.select([target], [], [], 2)[0]
            with pytest.raises(RelayError, match="MD08_F2A_STREAM_FAILED"):
                module._shutdown_write(target, buffers_empty=True)


def test_two_pumps_preserve_duplex_and_terminal_records():
    # Actual TCP -> Unix -> TCP, the shape of F3B2. The middle link is a
    # socketpair: no external destination or PostgreSQL/KIS credentials.
    limits = RelayLimits(max_connections=1, idle_seconds=2)
    deadline = time.monotonic()+8
    request, response, terminal = b"request", b"response", b"late-terminal-record"
    results, errors = [], []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as entry, \
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as exit_listener:
        for listener in (entry, exit_listener):
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
        with socket.create_connection(entry.getsockname(), timeout=2) as worker, \
                socket.create_connection(exit_listener.getsockname(), timeout=2) as upstream:
            client, _ = entry.accept()
            remote, _ = exit_listener.accept()
            left, right = socket.socketpair()
            def pump(a, b):
                try:
                    with a, b:
                        results.append(module._pump(a, b, deadline=deadline, limits=limits,
                                                    remaining_bytes=limits.max_bytes))
                except Exception as exc:
                    errors.append(exc)
            def remote_exchange():
                try:
                    with remote:
                        remote.settimeout(2)
                        assert remote.recv(len(request), socket.MSG_WAITALL) == request
                        remote.sendall(response)
                        assert remote.recv(1) == b""
                        remote.sendall(terminal)
                        remote.shutdown(socket.SHUT_WR)
                except Exception as exc:
                    errors.append(exc)
            threads = [threading.Thread(target=pump, args=(client, left), daemon=True),
                       threading.Thread(target=pump, args=(right, upstream), daemon=True),
                       threading.Thread(target=remote_exchange, daemon=True)]
            for thread in threads:
                thread.start()
            try:
                worker.sendall(request)
                assert worker.recv(len(response), socket.MSG_WAITALL) == response
                worker.shutdown(socket.SHUT_WR)
                assert worker.recv(len(terminal), socket.MSG_WAITALL) == terminal
                assert worker.recv(1) == b""
            finally:
                for thread in threads:
                    thread.join(8)
            assert not any(thread.is_alive() for thread in threads)
            assert not errors, errors
            assert len(results) == 2
            assert all(r.client_bytes == len(request) and
                       r.upstream_bytes == len(response)+len(terminal) for r in results)


def test_pump_reset_records_direction_and_stays_failed():
    """Actual upstream TCP abort while the client side is still connected."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2) as upstream:
            peer, _ = listener.accept()
            left, right = socket.socketpair()
            with left, right:
                peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                struct.pack("ii", 1, 0))
                peer.close()
                import select
                assert select.select([upstream], [], [], 2)[0]
                with pytest.raises(RelayError, match="MD08_F2A_STREAM_FAILED") as stopped:
                    module._pump(left, upstream, deadline=time.monotonic()+2,
                                 limits=RelayLimits(), remaining_bytes=1024)
                err = stopped.value
                assert err.phase == "recv"
                assert err.socket_errno == errno.ECONNRESET
                assert err.stream_side == "upstream"
                assert err.stream_eof == (False, False)
                assert err.stream_fin == (False, False)
                assert err.stream_pending == (0, 0)
                assert err.stream_bytes == (0, 0)
