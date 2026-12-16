"""No actual DB or sockets in offline F3B2 guard tests."""
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from app import md08_c5f3b2_db_tls as tls
from app.md08_c5f2d3_protocol import ENV_INTEGRATION
from app.md08_long_history_collector import CollectorError
from app.price_repository import PriceBarStorageError


def enable_fixture(monkeypatch):
    for key, value in {
        "GITHUB_ACTIONS": "true",
        "FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST": "yes",
        ENV_INTEGRATION: "yes",
        "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION": "yes",
        "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED": "no",
        tls.ENV_TLS_FIXTURE: "yes",
    }.items():
        monkeypatch.setenv(key, value)


def attempt():
    return tls.open_ci_tls_worker_connection(
        directory=Path("/nonexistent"), secret_directory=Path("/nonexistent"),
        deadline=time.monotonic()+10,
    )


def test_non_ci_blocked_before_paths(monkeypatch):
    enable_fixture(monkeypatch)
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    with pytest.raises(CollectorError, match="MD08_F2D3_ISOLATED_FIXTURE_REQUIRED"):
        with attempt():
            pytest.fail("unexpected connection")


def test_missing_tls_gate(monkeypatch):
    enable_fixture(monkeypatch)
    monkeypatch.delenv(tls.ENV_TLS_FIXTURE)
    with pytest.raises(PriceBarStorageError, match="MD08_F3B2_TLS_FIXTURE_REQUIRED"):
        with attempt():
            pytest.fail("unexpected connection")


@pytest.mark.parametrize("key", ["PGHOSTADDR", "PGSSLMODE", "PGSSLROOTCERT", "PGCHANNELBINDING", "PGSERVICE"])
def test_libpq_override_blocked(monkeypatch, key):
    enable_fixture(monkeypatch)
    monkeypatch.setenv(key, "synthetic")
    with pytest.raises(PriceBarStorageError, match="MD08_F2D4_LIBPQ_ENV_FORBIDDEN"):
        with attempt():
            pytest.fail("unexpected connection")


@pytest.mark.parametrize("fault", ["mode", "symlink", "hardlink", "empty", "oversize"])
def test_ca_rejects_unsafe_file(tmp_path, fault):
    path = tmp_path / tls.CA_NAME
    path.write_bytes(b"synthetic")
    path.chmod(0o600)
    if fault == "mode":
        path.chmod(0o644)
    elif fault == "symlink":
        other = tmp_path / "other"
        path.rename(other)
        path.symlink_to(other)
    elif fault == "hardlink":
        import os
        os.link(path, tmp_path / "other")
    elif fault == "empty":
        path.write_bytes(b"")
    elif fault == "oversize":
        path.write_bytes(b"x"*32769)
    with pytest.raises(PriceBarStorageError, match="MD08_F3B2_CA_INVALID"):
        tls._ca_identity(path)


class ClosingConnection:
    """Model PQfinish closing its own descriptor, not the duplicated one."""

    def __init__(self, sock):
        self.sock = sock
        self.pgconn = SimpleNamespace(socket=sock.fileno())
        self.closed = False

    def close(self):
        self.sock.close()
        self.closed = True


@pytest.mark.parametrize("terminal_bytes", [b"", b"late TLS terminal record", b"x"*65536])
def test_verified_close_drains_terminal_stream(terminal_bytes):
    # Actual TCP sockets: peer sends terminal bytes only after observing FIN.
    # The application descriptor is closed first, but its duplicate must
    # continue to receive until clean EOF, without reconnecting.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2) as client:
            server, _ = listener.accept()
            errors = []

            def remote():
                try:
                    with server:
                        server.settimeout(2)
                        assert server.recv(1) == b""
                        server.sendall(terminal_bytes)
                        server.shutdown(socket.SHUT_WR)
                except BaseException as exc:
                    errors.append(exc)

            thread = threading.Thread(target=remote, daemon=True)
            thread.start()
            conn = ClosingConnection(client)
            try:
                tls._close_verified_connection(conn, time.monotonic()+4)
            finally:
                thread.join(4)
            assert conn.closed and not thread.is_alive() and not errors


def test_verified_close_excess_terminal_data_fails():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2) as client:
            server, _ = listener.accept()

            def remote():
                with server:
                    server.settimeout(2)
                    assert server.recv(1) == b""
                    server.sendall(b"x"*65537)

            thread = threading.Thread(target=remote, daemon=True)
            thread.start()
            conn = ClosingConnection(client)
            try:
                with pytest.raises(PriceBarStorageError, match="MD08_F3B2_CLOSE_DRAIN_LIMIT"):
                    tls._close_verified_connection(conn, time.monotonic()+4)
            finally:
                thread.join(4)
            assert conn.closed and not thread.is_alive()
