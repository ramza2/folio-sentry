"""F3B2 end-to-end libpq TLS candidate, isolated CI only.

The worker-side loopback bridge forwards raw bytes to the private Unix relay.
Neither bridge terminates TLS. A future network=none worker integration,
trusted CA provisioning and supervisor admission are separate gates.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import socket
import stat
import threading
import time

import psycopg

from app.md08_c5f2a_unix_relay import (
    RelayError, RelayLimits, _peer_uid, _pump,
)
from app.md08_c5f2d3_protocol import require_fixture, require_time
from app.md08_c5f2d4_worker_db import (
    DB_NAME, SOCKET_NAME, _socket_identity, read_private_worker_secret,
)
from app.md08_c5f2c2_restricted_db import WORKER_ROLE
from app.price_repository import PriceBarStorageError

ENV_TLS_FIXTURE = "FOLIOSENTRY_MD08F3B2_ISOLATED_TLS_TEST"
TLS_HOST = "md08-db-ci.invalid"
CA_NAME = "server-ca.crt"
LIVE_DB_TLS_ACTIVATED = False


def require_tls_fixture():
    require_fixture()
    if (LIVE_DB_TLS_ACTIVATED is not False
            or os.environ.get(ENV_TLS_FIXTURE) != "yes"):
        raise PriceBarStorageError("MD08_F3B2_TLS_FIXTURE_REQUIRED")
    if any(name.startswith("PG") for name in os.environ):
        raise PriceBarStorageError("MD08_F2D4_LIBPQ_ENV_FORBIDDEN")


def _ca_identity(path: Path):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or not 1 <= info.st_size <= 32768):
            raise PriceBarStorageError("MD08_F3B2_CA_INVALID")
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except OSError:
        raise PriceBarStorageError("MD08_F3B2_CA_INVALID") from None


@contextmanager
def _one_loopback_bridge(directory: Path, deadline: float):
    """One ephemeral IPv4 loopback listener, one private Unix upstream.

    No destination or protocol chosen by client bytes. All TLS and SCRAM
    messages remain opaque. A same-namespace peer could consume the one
    attempt, so the future real worker must have an exclusive network namespace.
    """
    require_tls_fixture()
    pin = _socket_identity(directory)
    limit = RelayLimits(max_connections=1, idle_seconds=5)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    errors, results = [], []
    active = []
    stop = threading.Event()

    def forward():
        try:
            listener.settimeout(min(5, require_time(deadline)))
            client, peer = listener.accept()
            active.append(client)
            listener.close()
            if peer[0] != "127.0.0.1" or stop.is_set():
                raise RelayError("MD08_F3B2_BRIDGE_PEER")
            if _socket_identity(directory) != pin:
                raise RelayError("MD08_F3B2_BRIDGE_SOCKET_CHANGED")
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            active.append(upstream)
            upstream.settimeout(min(2, require_time(deadline)))
            upstream.connect(str(directory / SOCKET_NAME))
            if (_peer_uid(upstream) != os.geteuid()
                    or _socket_identity(directory) != pin or stop.is_set()):
                raise RelayError("MD08_F3B2_BRIDGE_SOCKET_CHANGED")
            results.append(_pump(client, upstream, deadline=deadline, limits=limit,
                                 remaining_bytes=limit.max_bytes))
        except RelayError as exc:
            # RelayError strings are fixed codes from the bounded relay.
            errors.append(str(exc))
        except OSError as exc:
            # Diagnostic contains only a numeric errno, never socket data.
            errors.append("OSERROR_" + str(exc.errno))
        except Exception:
            errors.append("UNEXPECTED")
        finally:
            for conn in active:
                conn.close()

    worker = None
    normal = False
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        worker = threading.Thread(target=forward, daemon=True)
        worker.start()
        yield port
        normal = True
    finally:
        # Successful libpq close should drain both streams. On failure, close
        # the exact owned sockets; never retry or leave a second listener.
        if not normal:
            stop.set()
            for conn in active:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()
        listener.close()
        if worker is not None:
            worker.join(max(0, min(6, deadline - time.monotonic())))
            if worker.is_alive():
                stop.set()
                for conn in active:
                    try:
                        conn.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    conn.close()
                worker.join(1)
                if worker.is_alive():
                    raise PriceBarStorageError("MD08_F3B2_BRIDGE_CLEANUP_FAILED")
        if normal and (errors or len(results) != 1):
            detail = errors[0] if errors else "NO_RESULT"
            # Only known relay codes or numeric errno, not exception contents.
            if not (detail.startswith("MD08_F2A_") or detail.startswith("MD08_F2D4_")
                    or detail.startswith("MD08_F3B2_")
                    or detail in ("UNEXPECTED", "NO_RESULT")
                    or (detail.startswith("OSERROR_") and detail[8:].isdigit())):
                detail = "UNKNOWN"
            raise PriceBarStorageError("MD08_F3B2_BRIDGE_FAILED:" + detail)


def _close_verified_connection(conn, deadline: float):
    """Finish a successful libpq session without prematurely closing TCP.

    PQfinish may send TLS close_notify/Terminate then close its descriptor
    before the server's final TLS records arrive. A duplicate keeps the same
    TCP connection alive (no second dial). After PQfinish, half-close writes
    and drain only the bounded terminal stream until EOF. No application data
    is interpreted or accepted from this drain. Errors remain fail closed.
    """
    peer = None
    try:
        require_time(deadline)
        peer = socket.fromfd(conn.pgconn.socket, socket.AF_INET, socket.SOCK_STREAM)
        conn.close()
        peer.settimeout(min(2, require_time(deadline)))
        try:
            peer.shutdown(socket.SHUT_WR)
        except OSError as exc:
            # A peer may have already completed its FIN handshake.
            # Only an observed clean EOF can establish that terminal state.
            if exc.errno != errno.ENOTCONN or peer.recv(1, socket.MSG_PEEK) != b"":
                raise
        remaining = 64 * 1024
        while True:
            peer.settimeout(min(2, require_time(deadline)))
            data = peer.recv(min(4096, remaining + 1))
            if not data:
                break
            remaining -= len(data)
            if remaining < 0:
                raise PriceBarStorageError("MD08_F3B2_CLOSE_DRAIN_LIMIT")
        require_time(deadline)
    except OSError as exc:
        raise PriceBarStorageError("MD08_F3B2_CLOSE_FAILED:OSERROR_" + str(exc.errno)) from None
    finally:
        if peer is not None:
            peer.close()
        if not conn.closed:
            conn.close()


@contextmanager
def open_ci_tls_worker_connection(*, directory: Path, secret_directory: Path, deadline: float):
    """One physical libpq connection; verify-full + SCRAM channel binding.

    No Unix sslmode illusion: libpq sees TCP but the only address is a local
    bridge. hostaddr suppresses DNS; host is the fixed certificate identity.
    No SQLAlchemy pool or retry path. Returns raw connection for CI acceptance.
    """
    require_tls_fixture()
    require_time(deadline)
    password = read_private_worker_secret(secret_directory)
    ca = secret_directory / CA_NAME
    ca_pin = _ca_identity(ca)
    with _one_loopback_bridge(directory, deadline) as port:
        conn = None
        try:
            if require_time(deadline) < 2 or _ca_identity(ca) != ca_pin:
                raise PriceBarStorageError("MD08_F3B2_CA_OR_BUDGET_INVALID")
            conn = psycopg.connect(
                host=TLS_HOST, hostaddr="127.0.0.1", port=port,
                dbname=DB_NAME, user=WORKER_ROLE, password=password,
                sslmode="verify-full", sslrootcert=str(ca), channel_binding="require",
                gssencmode="disable", sslnegotiation="postgres",
                passfile="/dev/null", connect_timeout=2,
                options="-c statement_timeout=5000 -c lock_timeout=1000",
            )
            require_time(deadline)
            if _ca_identity(ca) != ca_pin:
                raise PriceBarStorageError("MD08_F3B2_CA_INVALID")
            row = conn.execute("""
                SELECT current_database(), current_user, session_user, ssl, version
                FROM pg_catalog.pg_stat_ssl WHERE pid=pg_backend_pid()
            """).fetchone()
            if (row is None or tuple(row[:4]) != (DB_NAME, WORKER_ROLE, WORKER_ROLE, True)
                    or row[4] not in ("TLSv1.2", "TLSv1.3")):
                raise PriceBarStorageError("MD08_F3B2_TLS_IDENTITY_INVALID")
            conn.rollback()
            require_time(deadline)
        except (psycopg.Error, OSError, RelayError):
            if conn is not None:
                conn.close()
            raise PriceBarStorageError("MD08_F3B2_TLS_CONNECT_FAILED") from None
        except BaseException:
            if conn is not None:
                conn.close()
            raise
        try:
            yield conn
        except BaseException:
            conn.close()
            raise
        else:
            _close_verified_connection(conn, deadline)
