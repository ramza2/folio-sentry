"""F3C2 HBA transition candidate for disposable CI only.

No file writes, DB connections, role activation, or production installation
entrypoint. The caller must supply an observed IPv4 of an isolated test peer.
"""
from ipaddress import IPv4Address, IPv4Network

DB = "folio_md08_f3c2_ci"
WRITER = "folio_md08_writer"
DEFINER = "folio_md08_definer"
TLS_HOST = "md08-db-ci.invalid"

# Reconstructed from F3B3-OPS parsed rule order, not copied operating bytes.
BASE_RULES = (
    "local all all trust",
    "host all all 127.0.0.1/32 trust",
    "host all all ::1/128 trust",
    "local replication all trust",
    "host replication all 127.0.0.1/32 trust",
    "host replication all ::1/128 trust",
    "host all all all scram-sha-256",
)
BASE_HBA = "\n".join(BASE_RULES) + "\n"


def transition_hba(source: str) -> str:
    # Strict literal IPv4, no subnet/hostname/selector injection. The caller
    # additionally pins the exact internal Docker network and peer endpoint.
    if type(source) is not str:
        raise ValueError("F3C2_SOURCE_INVALID")
    try:
        ip = IPv4Address(source)
    except ValueError:
        raise ValueError("F3C2_SOURCE_INVALID") from None
    if (str(ip) != source or not any(ip in IPv4Network(network) for network in
            ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))):
        raise ValueError("F3C2_SOURCE_INVALID")
    roles = WRITER + "," + DEFINER
    prefix = (
        f"local replication {roles} reject",
        f"local all {roles} reject",
        f"host replication {roles} all reject",
        f"hostssl {DB} {WRITER} {ip}/32 scram-sha-256",
        f"host all {roles} all reject",
    )
    # 'host' matches both encrypted and plaintext TCP. Physical replication
    # needs its own database selector. Neither role may reach legacy trust.
    return "\n".join(prefix + BASE_RULES) + "\n"
