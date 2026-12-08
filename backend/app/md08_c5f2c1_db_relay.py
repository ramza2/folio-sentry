"""F2-C1: pinned PostgreSQL relay boundary, offline only.

The host must obtain a trusted pin during a future approved admission step.
No automatic discovery, secret reading, database login, DDL or launcher
integration. Both actual Docker inspection and dialing are hard-blocked.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import math
from pathlib import Path
import re
import socket
import subprocess
import time
from typing import Literal

from app.md08_c5f2a_unix_relay import RelayError, RelayLimits, RelayResult, SyntheticUnixRelay

MD08_F2C1_LIVE_DB_RELAY_ACTIVATED: Literal[False] = False
DB_PROJECT = "foliosentry-prod"
DB_SERVICE = "db"
DB_NETWORK = "foliosentry-prod_private"
DB_PORT = 5432
DB_SOCKET_NAME = ".s.PGSQL.5432"
MAX_CONNECT_SECONDS = 5.0
MAX_INSPECT_BYTES = 16384
_HEX = re.compile(r"[0-9a-f]{64}")
_PRIVATE = tuple(ipaddress.IPv4Network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))


def _require_live_gate() -> None:
    if MD08_F2C1_LIVE_DB_RELAY_ACTIVATED is not True:
        raise RelayError("MD08_F2C1_LIVE_DB_RELAY_BLOCKED")


def _full_id(value: object) -> bool:
    return type(value) is str and _HEX.fullmatch(value) is not None


def _private_ip(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return str(addr) == value and any(addr in net for net in _PRIVATE)


@dataclass(frozen=True, slots=True)
class DbEndpointPin:
    """Trusted pre-admission facts; never derive from client bytes."""
    container_id: str
    image_id: str
    network_id: str
    endpoint_id: str
    ipv4: str
    prefix_len: int

    def __post_init__(self):
        if (not _full_id(self.container_id)
                or type(self.image_id) is not str
                or not self.image_id.startswith("sha256:")
                or not _full_id(self.image_id[7:])
                or not _full_id(self.network_id)
                or not _full_id(self.endpoint_id)
                or not _private_ip(self.ipv4)
                or type(self.prefix_len) is not int or not 1 <= self.prefix_len <= 30):
            raise RelayError("MD08_F2C1_PIN_INVALID")
        iface = ipaddress.IPv4Interface(f"{self.ipv4}/{self.prefix_len}")
        if (iface.ip in (iface.network.network_address, iface.network.broadcast_address)
                or not any(iface.network.subnet_of(net) for net in _PRIVATE)):
            raise RelayError("MD08_F2C1_PIN_INVALID")


# Explicit projections avoid reading .Config.Env, secret values, commands,
# full inspect dumps or network members unrelated to the pinned DB.
_CONTAINER_FIELDS = (
    ".Id", ".Image",
    '(index .Config.Labels "com.docker.compose.project")',
    '(index .Config.Labels "com.docker.compose.service")',
    '(index .Config.Labels "traefik.enable")',
    ".State.Running", ".State.Paused", ".State.Restarting", ".State.Dead",
    ".State.Health.Status", ".HostConfig.Privileged",
    ".HostConfig.NetworkMode", ".HostConfig.PublishAllPorts",
    ".HostConfig.PortBindings", ".NetworkSettings.Ports",
    ".NetworkSettings.Networks",
)
_NETWORK_FIELDS = (
    ".Id", ".Name", ".Driver", ".Scope", ".Ingress", ".EnableIPv6",
    '(index .Labels "com.docker.compose.project")',
    '(index .Labels "com.docker.compose.network")',
)


def _projection(fields: tuple[str, ...]) -> str:
    return "[" + ",".join("{{json " + field + "}}" for field in fields) + "]"


def validate_db_endpoint(pin: DbEndpointPin, container: object, network: object) -> None:
    """Compare fresh projections of both Docker objects to the trusted pin."""
    if type(pin) is not DbEndpointPin:
        raise RelayError("MD08_F2C1_PIN_INVALID")
    if not isinstance(container, list) or len(container) != len(_CONTAINER_FIELDS):
        raise RelayError("MD08_F2C1_CONTAINER_INVALID")
    (cid, image, project, service, traefik, running, paused, restarting, dead,
     health, privileged, mode, publish_all, bindings, ports, networks) = container
    if (cid != pin.container_id or image != pin.image_id
            or project != DB_PROJECT or service != DB_SERVICE or traefik != "false"
            or running is not True or paused is not False or restarting is not False
            or dead is not False or health != "healthy" or privileged is not False
            or mode != DB_NETWORK or publish_all is not False
            or bindings not in (None, {}) or ports != {"5432/tcp": None}
            or not isinstance(networks, dict) or set(networks) != {DB_NETWORK}):
        raise RelayError("MD08_F2C1_CONTAINER_MISMATCH")
    endpoint = networks[DB_NETWORK]
    if (not isinstance(endpoint, dict) or endpoint.get("NetworkID") != pin.network_id
            or endpoint.get("EndpointID") != pin.endpoint_id
            or endpoint.get("IPAddress") != pin.ipv4
            or type(endpoint.get("IPPrefixLen")) is not int
            or endpoint.get("IPPrefixLen") != pin.prefix_len
            or endpoint.get("GlobalIPv6Address") != ""):
        raise RelayError("MD08_F2C1_CONTAINER_ENDPOINT_MISMATCH")
    if not isinstance(network, list) or len(network) != len(_NETWORK_FIELDS) + 1:
        raise RelayError("MD08_F2C1_NETWORK_INVALID")
    nid, name, driver, scope, ingress, ipv6, nproject, nlabel, member = network
    if (nid != pin.network_id or name != DB_NETWORK or driver != "bridge"
            or scope != "local" or ingress is not False or ipv6 is not False
            or nproject != DB_PROJECT or nlabel != "private"
            or not isinstance(member, dict)
            or member.get("EndpointID") != pin.endpoint_id
            or member.get("IPv4Address") != f"{pin.ipv4}/{pin.prefix_len}"
            or member.get("IPv6Address") != ""):
        raise RelayError("MD08_F2C1_NETWORK_MISMATCH")


def _remaining(deadline: float) -> float:
    if type(deadline) not in (float, int):
        raise RelayError("MD08_F2C1_DEADLINE")
    left = deadline - time.monotonic()
    if not math.isfinite(left) or left <= 0:
        raise RelayError("MD08_F2C1_DEADLINE")
    return left


def _inspect(kind: str, object_id: str, *, pin: DbEndpointPin, deadline: float) -> list:
    """Read-only Docker CLI projections; no arbitrary commands or daemon."""
    _require_live_gate()
    if type(pin) is not DbEndpointPin:
        raise RelayError("MD08_F2C1_PIN_INVALID")
    if kind == "container" and object_id == pin.container_id:
        fields = _CONTAINER_FIELDS
    elif kind == "network" and object_id == pin.network_id:
        fields = _NETWORK_FIELDS + ('(index .Containers "' + pin.container_id + '")',)
    else:
        raise RelayError("MD08_F2C1_INSPECT_TARGET_INVALID")
    try:
        proc = subprocess.run(
            ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
             kind, "inspect", "--format", _projection(fields), object_id],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C"},
            cwd="/", close_fds=True, timeout=_remaining(deadline), check=False,
        )
        _remaining(deadline)
        if proc.returncode != 0 or not 0 < len(proc.stdout) <= MAX_INSPECT_BYTES:
            raise RelayError("MD08_F2C1_INSPECT_FAILED")
        result = json.loads(proc.stdout)
        if not isinstance(result, list):
            raise RelayError("MD08_F2C1_INSPECT_INVALID")
        return result
    except subprocess.TimeoutExpired:
        raise RelayError("MD08_F2C1_DEADLINE") from None
    except (OSError, ValueError, RecursionError):
        raise RelayError("MD08_F2C1_INSPECT_FAILED") from None


def _revalidate(pin: DbEndpointPin, deadline: float) -> None:
    _require_live_gate()
    container = _inspect("container", pin.container_id, pin=pin, deadline=deadline)
    network = _inspect("network", pin.network_id, pin=pin, deadline=deadline)
    validate_db_endpoint(pin, container, network)
    _remaining(deadline)


def _dial_db(pin: DbEndpointPin, deadline: float) -> socket.socket:
    """Fresh identity on both sides of one numeric TCP connect."""
    _require_live_gate()
    if type(pin) is not DbEndpointPin:
        raise RelayError("MD08_F2C1_PIN_INVALID")
    conn = None
    try:
        _revalidate(pin, deadline)
        conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        conn.settimeout(_remaining(deadline))
        conn.connect((pin.ipv4, DB_PORT))
        _remaining(deadline)
        if conn.getpeername() != (pin.ipv4, DB_PORT):
            raise RelayError("MD08_F2C1_PEER_MISMATCH")
        _revalidate(pin, deadline)
        result, conn = conn, None
        return result
    except RelayError:
        raise
    except TimeoutError:
        raise RelayError("MD08_F2C1_DEADLINE") from None
    except OSError:
        raise RelayError("MD08_F2C1_CONNECT_FAILED") from None
    finally:
        if conn is not None:
            conn.close()


class PostgresFixedRelay(SyntheticUnixRelay):
    """One pinned DB; no client-selected target or factory. Live blocked."""

    def __init__(self, *, directory: Path, deadline: float, pin: DbEndpointPin,
                 limits: RelayLimits = RelayLimits()):
        if type(pin) is not DbEndpointPin:
            raise RelayError("MD08_F2C1_PIN_INVALID")
        super().__init__(directory=directory, name=DB_SOCKET_NAME,
                         deadline=deadline, limits=limits)
        self._pin = pin

    def __enter__(self):
        _require_live_gate()
        return super().__enter__()

    def serve_one(self) -> RelayResult:
        _require_live_gate()
        return super().serve_one(self._open_upstream)

    def _open_upstream(self, deadline: float) -> socket.socket:
        _require_live_gate()
        return _dial_db(self._pin, min(deadline, time.monotonic() + MAX_CONNECT_SECONDS))

    def _validate_upstream(self, upstream: socket.socket) -> None:
        _require_live_gate()
        if (not isinstance(upstream, socket.socket) or upstream.family != socket.AF_INET
                or upstream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
                or upstream.getpeername() != (self._pin.ipv4, DB_PORT)):
            raise RelayError("MD08_F2C1_PEER_MISMATCH")
