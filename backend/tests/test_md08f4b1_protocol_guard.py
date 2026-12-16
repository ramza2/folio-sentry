"""F4B1 hosted guard and existing watchdog default-off boundary."""
from pathlib import Path

import pytest

from app import md08_c5f4b_protocol as protocol
from app import md08_c5d1_watchdog as watchdog
from app.md08_collector_runtime import RuntimeErrorCode
from app.md08_c4b_oneshot import OneshotError


@pytest.fixture
def ci_flags(monkeypatch):
    for name in ("FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST",
                 "FOLIOSENTRY_MD08F2D3_ISOLATED_PROTOCOL_TEST",
                 "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION",
                 "FOLIOSENTRY_MD08F3B2_ISOLATED_TLS_TEST",protocol.ENV_PROTOCOL):
        monkeypatch.setenv(name,"yes")
    monkeypatch.setenv("GITHUB_ACTIONS","true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT","github-hosted")
    monkeypatch.setenv("FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED","no")
    monkeypatch.setenv("FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED","no")
    monkeypatch.setattr(protocol.os,"geteuid",lambda:1000)


@pytest.mark.parametrize("name,value",[
    (protocol.ENV_PROTOCOL,"no"),
    ("GITHUB_ACTIONS","false"),
    ("RUNNER_ENVIRONMENT","self-hosted"),
    ("FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED","yes"),
    ("FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED","yes"),
    ("FOLIOSENTRY_MD08F3B2_ISOLATED_TLS_TEST","no"),
    ("FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION","no"),
    ("PGHOST","127.0.0.1"),
])
def test_host_protocol_requires_all_isolated_guards(ci_flags,monkeypatch,name,value):
    monkeypatch.setenv(name,value)
    with pytest.raises(RuntimeErrorCode):
        protocol.require_ci_protocol()


def test_worker_network_namespace_required(ci_flags,monkeypatch):
    monkeypatch.setattr(protocol.socket,"if_nameindex",lambda:[(1,"lo"),(2,"eth0")])
    with pytest.raises(RuntimeErrorCode,match="MD08_F4B1_WORKER_ISOLATION_REQUIRED"):
        protocol.require_ci_protocol(worker=True)


def test_worker_root_denied(ci_flags,monkeypatch):
    monkeypatch.setattr(protocol.os,"geteuid",lambda:0)
    with pytest.raises(RuntimeErrorCode,match="MD08_F4B1_CI_ONLY"):
        protocol.require_ci_protocol(worker=True)


@pytest.mark.parametrize("synthetic_relays,custom_runner",[(False,False),(True,True)])
def test_watchdog_rejects_protocol_without_real_synthetic_supervision(
    ci_flags,monkeypatch,synthetic_relays,custom_runner,
):
    def untouched(*args,**kwargs):
        raise AssertionError("fixture callback or registry must not be reached")
    monkeypatch.setattr(watchdog,"_registry_root",untouched)
    hooks=protocol.HostedProtocolFixture(untouched,untouched,untouched,untouched)
    with pytest.raises(OneshotError,match="MD08_F4B1_FIXTURE_FORBIDDEN"):
        watchdog.execute_supervised_synthetic(parent=Path("/unused"),
            image_id="sha256:"+"a"*64,expected_revision="b"*40,run_id="c"*32,
            synthetic_relays=synthetic_relays,protocol_fixture=hooks,
            runner=untouched if custom_runner else watchdog._local_run)


@pytest.mark.parametrize("fault",[True,1,"yes",None])
def test_boundary_fault_requires_explicit_hosted_opt_in(ci_flags,monkeypatch,fault):
    monkeypatch.delenv(protocol.ENV_BOUNDARY_TEST,raising=False)
    def untouched(*args,**kwargs):
        raise AssertionError("registry or fixture must not be reached")
    monkeypatch.setattr(watchdog,"_registry_root",untouched)
    hooks=protocol.HostedProtocolFixture(untouched,untouched,untouched,untouched,
                                         progress_fault=fault)
    with pytest.raises(OneshotError,match="MD08_F4B1_FIXTURE_FORBIDDEN"):
        watchdog.execute_supervised_synthetic(parent=Path("/unused"),
            image_id="sha256:"+"a"*64,expected_revision="b"*40,run_id="c"*32,
            synthetic_relays=True,protocol_fixture=hooks)


@pytest.mark.parametrize("phase,flag,progress_fault",[
    ("before_commit",None,False),
    ("after_commit","no",False),
    ("unknown","yes",False),
    (True,"yes",False),
    ("after_commit","yes",True),
])
def test_crash_phase_requires_exact_separate_hosted_opt_in(
    ci_flags,monkeypatch,phase,flag,progress_fault,
):
    monkeypatch.setenv(protocol.ENV_BOUNDARY_TEST,"yes")
    if flag is None:
        monkeypatch.delenv(protocol.ENV_CRASH_TEST,raising=False)
    else:
        monkeypatch.setenv(protocol.ENV_CRASH_TEST,flag)
    def untouched(*args,**kwargs):
        raise AssertionError("registry or fixture must not be reached")
    monkeypatch.setattr(watchdog,"_registry_root",untouched)
    hooks=protocol.HostedProtocolFixture(untouched,untouched,untouched,untouched,
        progress_fault=progress_fault,crash_phase=phase)
    with pytest.raises(OneshotError,match="MD08_F4B1_FIXTURE_FORBIDDEN"):
        watchdog.execute_supervised_synthetic(parent=Path("/unused"),
            image_id="sha256:"+"a"*64,expected_revision="b"*40,run_id="c"*32,
            synthetic_relays=True,protocol_fixture=hooks)


def test_crash_boundary_ack_binds_persisted_marker(tmp_path):
    import hashlib
    import json
    payload={"phase":"before_commit","job_id":"fixture"}
    protocol.publish_crash_boundary(tmp_path,payload)
    marker=tmp_path/protocol.CRASH_MARKER
    ready=tmp_path/protocol.CRASH_READY
    assert json.loads(marker.read_text())==payload
    assert json.loads(ready.read_text())=={
        "phase":"before_commit",
        "boundary_sha256":hashlib.sha256(marker.read_bytes()).hexdigest(),
    }
    assert marker.stat().st_mode & 0o777 == 0o600
    assert ready.stat().st_mode & 0o777 == 0o600
    # Existing records cannot be overwritten by a second publication.
    with pytest.raises(FileExistsError):
        protocol.publish_crash_boundary(tmp_path,{"phase":"after_commit"})
    assert json.loads(marker.read_text())==payload


def test_crash_boundary_ack_not_published_when_marker_write_fails(tmp_path,monkeypatch):
    original=watchdog._write_once
    calls=[]
    def incomplete_write(path,payload):
        calls.append(path.name)
        if path.name==protocol.CRASH_MARKER:
            # Even if the marker is visible, a failed write/fsync return
            # cannot authorize publication of the acknowledgement.
            path.write_text("{}")
            raise OSError("synthetic fsync failure")
        return original(path,payload)
    monkeypatch.setattr(watchdog,"_write_once",incomplete_write)
    with pytest.raises(OSError,match="synthetic fsync failure"):
        protocol.publish_crash_boundary(tmp_path,{"phase":"before_commit"})
    assert calls==[protocol.CRASH_MARKER]
    assert (tmp_path/protocol.CRASH_MARKER).exists()
    assert not (tmp_path/protocol.CRASH_READY).exists()
