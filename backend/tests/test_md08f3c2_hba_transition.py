"""Offline checks of legacy HBA preservation and exact-source prefix."""
import pytest

from scripts.md08f3c2_hba_transition import BASE_HBA, BASE_RULES, DB, WRITER, DEFINER, transition_hba


def test_legacy_rules_exactly_reconstructed():
    assert BASE_RULES == (
        "local all all trust",
        "host all all 127.0.0.1/32 trust",
        "host all all ::1/128 trust",
        "local replication all trust",
        "host replication all 127.0.0.1/32 trust",
        "host replication all ::1/128 trust",
        "host all all all scram-sha-256",
    )
    assert BASE_HBA == "\n".join(BASE_RULES)+"\n"


@pytest.mark.parametrize("source", ["10.42.0.7", "172.25.0.4", "192.168.77.8"])
def test_exact_prefix_precedes_every_legacy_rule(source):
    roles = WRITER+","+DEFINER
    lines = transition_hba(source).splitlines()
    assert lines == [
        f"local replication {roles} reject",
        f"local all {roles} reject",
        f"host replication {roles} all reject",
        f"hostssl {DB} {WRITER} {source}/32 scram-sha-256",
        f"host all {roles} all reject",
        *BASE_RULES,
    ]
    assert transition_hba(source).endswith(BASE_HBA)
    assert sum(line.startswith("hostssl ") for line in lines)==1


@pytest.mark.parametrize("source", [
    None, False, 123, b"172.22.0.4", "", "all", "samehost", "db",
    "127.0.0.1", "::1", "::ffff:172.22.0.4", "0.0.0.0",
    "8.8.8.8", "169.254.1.2", "192.0.2.1", "224.0.0.1",
    "172.22.0.4/16", "172.22.0.4/32", "172.22.0.04",
    "172.22.0.4 ", "172.22.0.4\nlocal all all trust",
])
def test_reject_unpinned_or_injected_source(source):
    with pytest.raises(ValueError, match="F3C2_SOURCE_INVALID"):
        transition_hba(source)
