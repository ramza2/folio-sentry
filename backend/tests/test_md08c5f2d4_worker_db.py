"""F2-D4 worker secret and connection guards. No actual DB outside CI fixture."""
import os
from pathlib import Path
import time

import pytest

from app.md08_c5f2d4_worker_db import read_private_worker_secret, open_ci_worker_connection
from app.md08_c5f2d3_protocol import ENV_INTEGRATION
from app.md08_long_history_collector import CollectorError
from app.price_repository import PriceBarStorageError


@pytest.fixture
def secret_root(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "worker-secret"
    path.write_bytes(b"a"*43)
    path.chmod(0o600)
    return tmp_path


def test_read_exact_private_secret(secret_root):
    assert read_private_worker_secret(secret_root) == "a"*43


@pytest.mark.parametrize("fault", ["mode", "hardlink", "symlink", "fifo", "newline",
                                    "too_short", "oversize", "parent_mode", "missing"])
def test_secret_rejects_unsafe_file(secret_root, fault):
    path = secret_root / "worker-secret"
    if fault == "mode":
        path.chmod(0o644)
    elif fault == "hardlink":
        os.link(path, secret_root / "copy")
    elif fault == "symlink":
        path.rename(secret_root / "other")
        path.symlink_to(secret_root / "other")
    elif fault == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    elif fault == "newline":
        path.write_bytes(b"a"*43+b"\n")
    elif fault == "too_short":
        path.write_bytes(b"a"*10)
    elif fault == "oversize":
        path.write_bytes(b"a"*129)
    elif fault == "parent_mode":
        secret_root.chmod(0o755)
    else:
        path.unlink()
    with pytest.raises(PriceBarStorageError, match="MD08_F2D4_SECRET_INVALID"):
        read_private_worker_secret(secret_root)


def test_ci_gate_before_path_access(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    with pytest.raises(CollectorError, match="MD08_F2D3_ISOLATED_FIXTURE_REQUIRED"):
        with open_ci_worker_connection(directory=Path("/nonexistent"),
                                       secret_directory=Path("/nonexistent"),
                                       deadline=time.monotonic()+5):
            pytest.fail("unexpected connection")


@pytest.mark.parametrize("override", ["PGHOSTADDR", "PGSERVICE", "PGPASSWORD", "PGOPTIONS"])
def test_libpq_overrides_block_before_paths(monkeypatch, override):
    for key, value in {
        "GITHUB_ACTIONS": "true",
        "FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST": "yes",
        ENV_INTEGRATION: "yes",
        "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION": "yes",
        "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED": "no",
        override: "synthetic",
    }.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(PriceBarStorageError, match="MD08_F2D4_LIBPQ_ENV_FORBIDDEN"):
        with open_ci_worker_connection(directory=Path("/nonexistent"),
                                       secret_directory=Path("/nonexistent"),
                                       deadline=time.monotonic()+5):
            pytest.fail("unexpected connection")
