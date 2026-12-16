"""No actual DB or sockets in offline F3B2 guard tests."""
from pathlib import Path
import time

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
