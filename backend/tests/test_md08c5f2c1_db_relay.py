"""F2-C1: only synthetic Docker projections and local socket fixtures."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from app import md08_c5f2c1_db_relay as relay
from app.md08_c5f2a_unix_relay import RelayError


@pytest.fixture
def pin():
    return relay.DbEndpointPin(
        container_id="a"*64, image_id="sha256:"+"b"*64,
        network_id="c"*64, endpoint_id="d"*64,
        ipv4="172.24.0.5", prefix_len=16,
    )


def projections(pin):
    container = [
        pin.container_id, pin.image_id, relay.DB_PROJECT, "db", "false",
        True, False, False, False, "healthy", False, relay.DB_NETWORK,
        False, {}, {"5432/tcp": None},
        {relay.DB_NETWORK: {"NetworkID": pin.network_id, "EndpointID": pin.endpoint_id,
                            "IPAddress": pin.ipv4, "IPPrefixLen": pin.prefix_len,
                            "GlobalIPv6Address": ""}},
    ]
    network = [pin.network_id, relay.DB_NETWORK, "bridge", "local", False, False,
               relay.DB_PROJECT, "private",
               {"EndpointID": pin.endpoint_id, "IPv4Address": f"{pin.ipv4}/{pin.prefix_len}",
                "IPv6Address": ""}]
    return container, network


def deadline(seconds=3):
    return time.monotonic() + seconds


def test_valid_pin_and_projections(pin):
    relay.validate_db_endpoint(pin, *projections(pin))


@pytest.mark.parametrize("changes", [
    {"container_id": "abc"}, {"container_id": "A"*64},
    {"image_id": "b"*64}, {"network_id": "c"*63},
    {"endpoint_id": "d"*63}, {"ipv4": "8.8.8.8"},
    {"ipv4": "127.0.0.1"}, {"ipv4": "169.254.169.254"},
    {"ipv4": "::1"}, {"ipv4": "100.64.0.1"},
    {"ipv4": "172.24.0.0"}, {"ipv4": "172.24.255.255"},
    {"prefix_len": True}, {"prefix_len": 32}, {"prefix_len": 8},
])
def test_invalid_pin(pin, changes):
    with pytest.raises(RelayError, match="MD08_F2C1_PIN_INVALID"):
        replace(pin, **changes)


@pytest.mark.parametrize("index,value", [
    (0, "e"*64), (1, "sha256:"+"e"*64), (2, "other"),
    (3, "backend"), (4, "true"), (5, 1), (6, True), (7, True),
    (8, True), (9, "starting"), (10, True), (11, "host"), (12, True),
    (13, {"5432/tcp": [{"HostPort": "5432"}]}),
    (14, {"5432/tcp": [{"HostPort": "5432"}]}), (15, {}),
    (15, None),
])
def test_container_mismatch(pin, index, value):
    container, network = projections(pin)
    container[index] = value
    with pytest.raises(RelayError, match="MD08_F2C1_CONTAINER_MISMATCH"):
        relay.validate_db_endpoint(pin, container, network)


@pytest.mark.parametrize("field,value", [
    ("NetworkID", "e"*64), ("EndpointID", "e"*64),
    ("IPAddress", "172.24.0.6"), ("IPPrefixLen", 24),
    ("IPPrefixLen", True), ("GlobalIPv6Address", "::1"),
])
def test_container_endpoint_mismatch(pin, field, value):
    container, network = projections(pin)
    container[-1][relay.DB_NETWORK][field] = value
    with pytest.raises(RelayError, match="MD08_F2C1_CONTAINER_ENDPOINT_MISMATCH"):
        relay.validate_db_endpoint(pin, container, network)


def test_extra_network_rejected(pin):
    container, network = projections(pin)
    container[-1]["unrelated"] = {}
    with pytest.raises(RelayError, match="MD08_F2C1_CONTAINER_MISMATCH"):
        relay.validate_db_endpoint(pin, container, network)


@pytest.mark.parametrize("index,value", [
    (0, "e"*64), (1, "other"), (2, "overlay"), (3, "swarm"), (4, True),
    (5, True), (6, "other"), (7, "public"), (8, None),
    (8, {"EndpointID": "d"*64, "IPv4Address": "172.24.0.6/16", "IPv6Address": ""}),
])
def test_network_mismatch(pin, index, value):
    container, network = projections(pin)
    network[index] = value
    with pytest.raises(RelayError, match="MD08_F2C1_NETWORK_MISMATCH"):
        relay.validate_db_endpoint(pin, container, network)


@pytest.mark.parametrize("which", ["container", "network"])
def test_invalid_projection(pin, which):
    container, network = projections(pin)
    if which == "container":
        container = {}
    else:
        network = []
    with pytest.raises(RelayError, match="MD08_F2C1_.*_INVALID"):
        relay.validate_db_endpoint(pin, container, network)


def test_default_gate_before_bind_inspect_and_dial(pin, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("live operation reached")
    monkeypatch.setattr(relay.subprocess, "run", forbidden)
    with tempfile.TemporaryDirectory(prefix="fsdb-") as root:
        obj = relay.PostgresFixedRelay(directory=Path(root), pin=pin, deadline=deadline())
        for action in (obj.__enter__, obj.serve_one,
                       lambda: relay._inspect("container", pin.container_id, pin=pin, deadline=deadline()),
                       lambda: relay._dial_db(pin, deadline())):
            with pytest.raises(RelayError, match="MD08_F2C1_LIVE_DB_RELAY_BLOCKED"):
                action()
        assert not obj.path.exists()


def test_inspect_only_fixed_fields_and_full_ids(pin, monkeypatch):
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    container, network = projections(pin)
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[:3] == ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
        assert argv[4:6] == ["inspect", "--format"]
        assert ".Config.Env" not in argv[6]
        assert ".Mounts" not in argv[6]
        assert ".Config.Cmd" not in argv[6]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert 0 < kwargs["timeout"] <= 3
        assert "DOCKER_HOST" not in kwargs["env"]
        obj = container if argv[3] == "container" else network
        return SimpleNamespace(returncode=0, stdout=json.dumps(obj).encode())
    monkeypatch.setattr(relay.subprocess, "run", run)
    relay._revalidate(pin, deadline())
    assert [a[-1] for a in calls] == [pin.container_id, pin.network_id]
    assert '(index .Containers "' + pin.container_id + '")' in calls[1][6]


@pytest.mark.parametrize("mode", ["timeout", "failed", "bad_json", "oversize", "not_list"])
def test_inspect_errors(pin, monkeypatch, mode):
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    def run(*a, **kw):
        if mode == "timeout":
            raise subprocess.TimeoutExpired("synthetic", 1)
        return SimpleNamespace(returncode=1 if mode == "failed" else 0,
                               stdout={"bad_json": b"{", "oversize": b"x"*16385,
                                       "not_list": b"{}"}.get(mode, b"[]"))
    monkeypatch.setattr(relay.subprocess, "run", run)
    with pytest.raises(RelayError, match="MD08_F2C1_(DEADLINE|INSPECT_FAILED|INSPECT_INVALID)"):
        relay._inspect("container", pin.container_id, pin=pin, deadline=deadline())


def test_other_inspect_target_rejected(pin, monkeypatch):
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k: pytest.fail("inspect called"))
    with pytest.raises(RelayError, match="MD08_F2C1_INSPECT_TARGET_INVALID"):
        relay._inspect("container", "e"*64, pin=pin, deadline=deadline())


@pytest.mark.parametrize("mode", ["success", "pre_changed", "post_changed", "peer_changed", "connect_failed"])
def test_single_dial_and_revalidation(pin, monkeypatch, mode):
    monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
    checks, connects = [], []
    def revalidate(value, until):
        assert value == pin
        assert until > time.monotonic()
        checks.append(value)
        if mode == "pre_changed" or (mode == "post_changed" and len(checks) == 2):
            raise RelayError("MD08_F2C1_CONTAINER_MISMATCH")
    monkeypatch.setattr(relay, "_revalidate", revalidate)
    class FakeSocket:
        closed = False
        def settimeout(self, timeout):
            assert 0 < timeout <= 3
        def connect(self, addr):
            connects.append(addr)
            if mode == "connect_failed":
                raise OSError("synthetic")
        def getpeername(self):
            return ("172.24.0.6" if mode == "peer_changed" else pin.ipv4, 5432)
        def close(self):
            self.closed = True
    fake = FakeSocket()
    created = []
    def create(*args):
        assert args == (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        created.append(args)
        return fake
    monkeypatch.setattr(relay.socket, "socket", create)
    if mode == "success":
        assert relay._dial_db(pin, deadline()) is fake
        assert not fake.closed
    else:
        with pytest.raises(RelayError):
            relay._dial_db(pin, deadline())
        assert fake.closed == (mode != "pre_changed")
    assert len(created) == (0 if mode == "pre_changed" else 1)
    assert connects == ([] if mode == "pre_changed" else [(pin.ipv4, 5432)])
    assert len(checks) == (2 if mode in {"success", "post_changed"} else 1)


def test_actual_pg_named_unix_relay_to_local_tcp_fixture(pin, monkeypatch):
    # Test-only substitutions: loopback is forbidden by the actual pin policy.
    # Protocol bytes are synthetic; no real PostgreSQL login or DDL here.
    errors, results = [], []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)
        port = listener.getsockname()[1]
        monkeypatch.setattr(relay, "_require_live_gate", lambda: None)
        monkeypatch.setattr(relay, "DB_PORT", port)
        def local_dial(value, until):
            assert value is pin
            conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                conn.settimeout(until - time.monotonic())
                conn.connect(("127.0.0.1", port))
                return conn
            except BaseException:
                conn.close()
                raise
        monkeypatch.setattr(relay, "_dial_db", local_dial)
        def fixture_peer():
            try:
                raw, _ = listener.accept()
                with raw:
                    raw.settimeout(3)
                    with raw.makefile("rb") as stream:
                        assert stream.read() == b"synthetic-query"
                    raw.sendall(b"synthetic-response")
                    raw.shutdown(socket.SHUT_WR)
            except BaseException as exc:
                errors.append(exc)
        def serve(obj):
            try:
                results.append(obj.serve_one())
            except BaseException as exc:
                errors.append(exc)
        with tempfile.TemporaryDirectory(prefix="fsdb-") as root:
            obj = relay.PostgresFixedRelay(directory=Path(root), pin=pin, deadline=deadline(6))
            # Replace only peer expectation in this test, not the actual
            # common socket pump, UID check or filesystem handling.
            monkeypatch.setattr(obj, "_pin", SimpleNamespace(ipv4="127.0.0.1"))
            monkeypatch.setattr(relay, "_dial_db", lambda _pin, until: local_dial(pin, until))
            with obj:
                threads = [threading.Thread(target=fixture_peer, daemon=True),
                           threading.Thread(target=serve, args=(obj,), daemon=True)]
                for thread in threads:
                    thread.start()
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                        peer.settimeout(4)
                        peer.connect(str(obj.path))
                        peer.sendall(b"synthetic-query")
                        peer.shutdown(socket.SHUT_WR)
                        with peer.makefile("rb") as stream:
                            assert stream.read() == b"synthetic-response"
                finally:
                    for thread in threads:
                        thread.join(7)
                assert all(not thread.is_alive() for thread in threads)
                assert not errors, errors
                assert len(results) == 1
                assert results[0].client_bytes == len(b"synthetic-query")
                assert results[0].upstream_bytes == len(b"synthetic-response")
            assert not obj.path.exists()
