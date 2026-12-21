"""Fixed-destination, one-connection host relays and network-none worker clients."""
from contextlib import contextmanager
from http.client import HTTPSConnection
from ipaddress import IPv4Address
import os
from pathlib import Path
import socket
import ssl
import stat
import threading
import time

from . import md08_f5d_ops as ops
from .md08_f5d_transition import require, private_address, Hold
from .md08_c5f2a_unix_relay import (
    SyntheticUnixRelay, RelayLimits, RelayError, _peer_uid, _pump, _remaining,
)

DB = ".s.PGSQL.5432"
HTTPS = "kis.sock"


class FixedRelay(SyntheticUnixRelay):
    """Reuse only bounded pump, peer credentials, inode checks and teardown."""
    def __init__(self, directory, name, address, deadline, *, source=None):
        self.source = None
        if name == DB:
            self.target = (private_address(address), 5432)
            require(isinstance(source, str) and source != address, "SOURCE")
            self.source = private_address(source)
        else:
            ip = IPv4Address(address)
            require(name == HTTPS and ip.is_global and not ip.is_multicast, "KIS_TARGET")
            self.target = (str(ip), 9443)
        super().__init__(directory=directory, name=name, deadline=deadline,
                         limits=RelayLimits(max_connections=1))

    def cancel(self):
        if self._listener is not None:
            try:
                self._listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _validate_upstream(self, upstream):
        require(upstream.family == socket.AF_INET and upstream.getpeername() == self.target, "PEER")

        if self.source is not None:
            require(upstream.getsockname()[0] == self.source, "RELAY_SOURCE")

    def serve_one(self):
        require(ops.ENABLED, "F5D_OFF")

        def dial(deadline):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.settimeout(min(3, _remaining(deadline)))
                if self.source is not None:
                    sock.bind((self.source, 0))
                sock.connect(self.target)
                self._validate_upstream(sock)
                return sock
            except BaseException:
                sock.close()
                raise
        return super().serve_one(dial)


def _identity(path):
    info = path.lstat()
    require(info.st_mode == stat.S_IFSOCK | 0o600 and info.st_uid == os.geteuid()
            and info.st_nlink == 1, "SOCKET")
    return info.st_dev, info.st_ino


def unix_peer(path, timeout):
    require(ops.ENABLED, "F5D_OFF")
    before = _identity(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(str(path))
        require(_peer_uid(sock) == os.geteuid() and before == _identity(path), "SOCKET_CHANGED")
        return sock
    except BaseException:
        sock.close()
        raise


class KisConnection(HTTPSConnection):
    def connect(self):
        require(ops.ENABLED and self.host == "openapi.koreainvestment.com"
                and self.port == 9443 and self.sock is None, "HTTPS_TARGET")
        with unix_peer(Path("/run/md08-relays/kis.sock"), self.timeout) as stream:
            self.sock = ssl.create_default_context().wrap_socket(stream, server_hostname=self.host)


def writer_options(port):
    require(type(port) is int and 1024 <= port <= 65535, "PORT")
    return dict(dbname="folio", user="folio_md08_writer", host="md08-db.internal",
                hostaddr="127.0.0.1", port=port, sslmode="verify-full",
                sslrootcert="/run/md08-relays/server-ca.crt", channel_binding="require",
                ssl_min_protocol_version="TLSv1.2", gssencmode="disable",
                connect_timeout=4, options="-c search_path=pg_catalog,pg_temp -c statement_timeout=5000")


@contextmanager
def writer(password, deadline):
    require(ops.ENABLED, "F5D_OFF")
    import psycopg
    limits = RelayLimits(max_connections=1, idle_seconds=10)
    complete = threading.Event()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(min(5, _remaining(deadline)))
        options = writer_options(listener.getsockname()[1])

        def forward():
            try:
                with listener.accept()[0] as client:
                    listener.close()
                    with unix_peer(Path("/run/md08-relays") / DB, min(3, _remaining(deadline))) as upstream:
                        _pump(client, upstream, deadline=deadline, limits=limits,
                              remaining_bytes=limits.max_bytes)
                complete.set()
            except (RelayError, OSError, Hold):
                return

        thread = threading.Thread(target=forward, daemon=True)
        thread.start()
        try:
            with psycopg.connect(**options, password=password, autocommit=True) as db:
                actual = db.execute("""SELECT current_database(),current_user,session_user,ssl
                    FROM pg_stat_ssl WHERE pid=pg_backend_pid()""").fetchone()
                require(actual == ("folio", "folio_md08_writer", "folio_md08_writer", True), "TLS")
                yield db
        finally:
            thread.join(max(0, min(6, deadline-time.monotonic())))
        require(complete.is_set() and not thread.is_alive(), "DB_STREAM")
