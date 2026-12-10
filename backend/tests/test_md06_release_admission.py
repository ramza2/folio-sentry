"""Production admission candidate tests. Never contact a live database."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import md06_release_admission as adm
from app import md06_daily_collector as collector
from app import md06_conflict_api as api

BASE = dict(contract=adm.CONTRACT, revision=adm.REVISION,
            collection=True, resolution=False)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ("GITHUB_ACTIONS", "FOLIOSENTRY_MD06_R4C2_ISOLATED_DB_TEST",
                "FOLIOSENTRY_MD06_R4C3B_ISOLATED_API_TEST", adm.COLLECT_FLAG,
                adm.RESOLVE_FLAG, adm.READ_FLAG, "FOLIOSENTRY_DB_HOST",
                "FOLIOSENTRY_DB_NAME", "FOLIOSENTRY_DB_USER",
                "FOLIOSENTRY_AUTH_COOKIE_SECURE", "FOLIOSENTRY_ALLOW_HTTP_DEV"):
        monkeypatch.delenv(key, raising=False)


def encode(**overrides):
    return json.dumps({**BASE, **overrides}).encode()


def production_env(monkeypatch):
    for key, value in {
        "FOLIOSENTRY_DB_HOST": "db", "FOLIOSENTRY_DB_NAME": "folio",
        "FOLIOSENTRY_DB_USER": "folio", adm.COLLECT_FLAG: "yes",
        adm.RESOLVE_FLAG: "yes", adm.READ_FLAG: "yes",
        "FOLIOSENTRY_AUTH_COOKIE_SECURE": "true",
        "FOLIOSENTRY_ALLOW_HTTP_DEV": "false",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize("raw", [
    b"", b"x"*1025, b"{}", b"[]", b"\xff",
    b'{"contract":"MD06_R4C3E1","contract":"MD06_R4C3E1"}',
    encode(collection="true"), encode(resolution=1), encode(extra=True),
    encode(revision="old"), encode(contract="different"),
])
def test_invalid_manifest(raw):
    with pytest.raises(ValueError):
        adm.parse_manifest(raw)


def test_exact_manifest():
    assert adm.parse_manifest(encode()) == BASE


def test_file_mode_owner_and_read_only_mount(tmp_path, monkeypatch):
    path = tmp_path / "admission.json"
    path.write_bytes(encode())
    path.chmod(0o400)
    real_uid = path.stat().st_uid
    monkeypatch.setattr(adm, "PATH", path)
    monkeypatch.setattr(adm.os, "geteuid", lambda: real_uid)
    # The CI runner normally has non-root UID. Root must never be admitted.
    if real_uid == 0:
        with pytest.raises(ValueError):
            adm.read_manifest()
        return
    monkeypatch.setattr(adm.os, "fstatvfs", lambda fd: SimpleNamespace(f_flag=0))
    with pytest.raises(ValueError):
        adm.read_manifest()
    monkeypatch.setattr(adm.os, "fstatvfs", lambda fd: SimpleNamespace(f_flag=adm.os.ST_RDONLY))
    assert adm.read_manifest() == BASE
    path.chmod(0o600)
    with pytest.raises(ValueError):
        adm.read_manifest()
    path.chmod(0o400)
    monkeypatch.setattr(adm.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(ValueError):
        adm.read_manifest()
    monkeypatch.setattr(adm.os, "geteuid", lambda: real_uid)
    link = tmp_path / "link"
    link.symlink_to(path)
    monkeypatch.setattr(adm, "PATH", link)
    with pytest.raises(OSError):
        adm.read_manifest()


def test_scope_independence_and_single_process(monkeypatch):
    production_env(monkeypatch)
    monkeypatch.setattr(adm.os, "getpid", lambda: 1)
    monkeypatch.setattr(adm, "read_manifest", lambda: BASE)
    assert adm.configured("collection") and not adm.configured("resolution")
    monkeypatch.setattr(adm, "read_manifest", lambda: {**BASE, "collection": False, "resolution": True})
    assert not adm.configured("collection") and adm.configured("resolution")
    monkeypatch.setattr(adm.os, "getpid", lambda: 2)
    assert not adm.configured("resolution")
    monkeypatch.setattr(adm.os, "getpid", lambda: 1)
    monkeypatch.setenv("FOLIOSENTRY_ALLOW_HTTP_DEV", "true")
    assert not adm.configured("resolution")
    monkeypatch.setenv("FOLIOSENTRY_ALLOW_HTTP_DEV", "false")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert not adm.configured("collection") and not adm.configured("resolution")


def test_environment_alone_and_missing_manifest_never_connect(monkeypatch, capsys):
    production_env(monkeypatch)
    monkeypatch.setattr(adm, "PATH", Path("/nonexistent/md06-release-admission.json"))
    monkeypatch.setenv("FOLIOSENTRY_MD06_AUTO_COLLECT_ENABLED", "yes")
    monkeypatch.setenv("FOLIOSENTRY_MD06_STORAGE_ENABLED", "yes")
    monkeypatch.setattr(collector, "get_engine", lambda: pytest.fail("DB access denied"))
    monkeypatch.setattr(api, "get_engine", lambda: pytest.fail("DB access denied"))
    assert collector.main(["--market", "KR", "--confirm-reference-collection"]) == 2
    assert capsys.readouterr().out == "MD06_CONFLICT_LEDGER_ACTIVATION_REQUIRED\n"
    assert api.capabilities()["resolution_allowed"] is False
    assert not api._resolution_requested()


def test_nonproduction_db_url_rejected_before_query(monkeypatch):
    from sqlalchemy.engine import URL
    production_env(monkeypatch)
    monkeypatch.setattr(adm, "read_manifest", lambda: BASE)
    bind = SimpleNamespace(url=URL.create("postgresql", username="folio",
                            host="127.0.0.1", port=5432, database="folio"))
    session = SimpleNamespace(get_bind=lambda: bind,
                              execute=lambda *a, **k: pytest.fail("must not query DB"))
    with pytest.raises(ValueError, match="MD06_RELEASE_DB_IDENTITY"):
        adm.require_database(session, "collection")
