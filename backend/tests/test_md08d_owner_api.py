"""MD08D owner long-history management API — synthetic only, no KIS/ops."""
from __future__ import annotations

import fcntl
import os
import stat
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import md08_owner_api as owner_api
from app.main import app
from app.md08_collector_runtime import create_pilot_job, build_pilot_approval
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_long_history_planner import MD08C_CONTRACT, PLANNING_WINDOWS_ESTIMATE
from app.md08_progress_store import (
    STATE_FILE,
    STATE_LOCK_FILE,
    Md08ProgressStore,
    ProgressStoreError,
    read_state_snapshot_readonly,
)

client = TestClient(app)
APPROVAL = "md08d-test-approval-001"
TARGET_END = "2026-11-28"


@pytest.fixture
def ui_enabled(monkeypatch, tmp_path):
    progress = tmp_path / "md08-progress"
    progress.mkdir(mode=0o700)
    monkeypatch.setenv("FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED", "yes")
    monkeypatch.setenv("FOLIOSENTRY_MD08_PROGRESS_DIR", str(progress))
    monkeypatch.delenv("FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED", raising=False)
    monkeypatch.delenv("FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED", raising=False)
    monkeypatch.delenv("FOLIOSENTRY_MD08_OWNER_APPROVAL_ID", raising=False)
    return progress


def _csrf_headers():
    token = client.get("/api/v1/auth/me").json()["csrf_token"]
    return {"Origin": "http://testserver", "X-CSRF-Token": token}


def test_capability_default_off_no_progress_touch(monkeypatch, tmp_path):
    monkeypatch.delenv("FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED", raising=False)
    monkeypatch.setenv("FOLIOSENTRY_MD08_PROGRESS_DIR", str(tmp_path / "unused"))

    def ban_snapshot(*_a, **_k):
        raise AssertionError("default-off must not open progress store")

    monkeypatch.setattr(owner_api, "read_state_snapshot_readonly", ban_snapshot)
    result = client.get("/api/v1/market-data/long-history-capabilities")
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    body = result.json()
    assert body["long_history_management_enabled"] is False
    assert body["execution_allowed"] is False
    assert body["live_https_runtime_activated"] is False
    assert body["pilot_scope"] == "PILOT_1Y_005930_AAPL"
    assert body["pilot_instruments"] == ["KR:005930", "US:AAPL"]
    assert body["planning_window_estimate_per_instrument"] == PLANNING_WINDOWS_ESTIMATE["1Y"]
    assert body["block_reason"] == "MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"
    assert "서버에서 차단" in body["block_reason_ko"]
    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
    assert MD08C_CONTRACT.c3_live_https_runtime_activated is False


@pytest.mark.no_auto_login
def test_anonymous_denied(ui_enabled):
    assert client.get("/api/v1/market-data/long-history-capabilities").status_code == 401
    assert client.get(
        f"/api/v1/market-data/long-history-plan?approval_id={APPROVAL}&target_end={TARGET_END}"
    ).status_code == 401
    assert client.get("/api/v1/market-data/long-history-status").status_code == 401
    assert client.post(
        "/api/v1/market-data/long-history/commands",
        json={
            "command": "start",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
        },
    ).status_code in (401, 403)


def test_plan_preview_no_mutation(ui_enabled, monkeypatch):
    progress = ui_enabled
    before = {path.name for path in progress.iterdir()}

    def ban_create(*_a, **_k):
        raise AssertionError("plan preview must not create durable job")

    monkeypatch.setattr(Md08ProgressStore, "create_job", ban_create)

    result = client.get(
        f"/api/v1/market-data/long-history-plan?approval_id={APPROVAL}&target_end={TARGET_END}"
    )
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    body = result.json()
    assert body["durable_job_created"] is False
    assert body["estimated_requests_are_planning_only"] is True
    assert "coverage" in body["estimated_requests_note_ko"]
    assert body["coverage_verified"] is False
    assert body["history_end_proven"] is False
    assert body["scope"] == "PILOT_1Y_005930_AAPL"
    assert set(body["instrument_keys"]) == {"KR:005930", "US:AAPL"}
    assert body["total_estimated_request_count"] == sum(
        row["estimated_request_count"] for row in body["instruments"]
    )
    assert body["total_estimated_request_count"] > 0
    assert {path.name for path in progress.iterdir()} == before
    assert STATE_LOCK_FILE not in before
    assert STATE_LOCK_FILE not in {path.name for path in progress.iterdir()}


def test_status_empty_when_no_job(ui_enabled):
    result = client.get("/api/v1/market-data/long-history-status")
    assert result.status_code == 200
    body = result.json()
    assert body["has_job"] is False
    assert body["progress_availability"] == "NO_JOB"
    assert body["instruments"] == []
    assert body["execution_allowed"] is False
    assert body["live_https_runtime_activated"] is False
    assert body["processing_complete"] is False
    assert body["coverage_verified"] is False
    # Read-only: empty dir must not gain lock/state files.
    assert list(ui_enabled.iterdir()) == []


def test_status_path_missing_not_hidden_as_no_job(ui_enabled, monkeypatch, tmp_path):
    missing = tmp_path / "missing-progress"
    monkeypatch.setenv("FOLIOSENTRY_MD08_PROGRESS_DIR", str(missing))
    result = client.get("/api/v1/market-data/long-history-status")
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "MD08D_PROGRESS_PATH_MISSING"
    assert missing.exists() is False


def test_status_permission_error_not_hidden(ui_enabled, monkeypatch, tmp_path):
    bad = tmp_path / "bad-progress"
    bad.mkdir(mode=0o755)
    monkeypatch.setenv("FOLIOSENTRY_MD08_PROGRESS_DIR", str(bad))
    result = client.get("/api/v1/market-data/long-history-status")
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "MD08D_PROGRESS_PERMISSION"


def test_status_corrupt_not_hidden(ui_enabled):
    (ui_enabled / STATE_FILE).write_text("{not-json", encoding="utf-8")
    (ui_enabled / STATE_FILE).chmod(0o600)
    result = client.get("/api/v1/market-data/long-history-status")
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "MD08D_PROGRESS_CORRUPT"


def test_status_lock_busy_not_hidden(ui_enabled, monkeypatch):
    def busy(_path):
        raise ProgressStoreError("MD08_PROGRESS_LOCK_BUSY")

    monkeypatch.setattr(owner_api, "read_state_snapshot_readonly", busy)
    result = client.get("/api/v1/market-data/long-history-status")
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "MD08D_PROGRESS_LOCK_BUSY"


def test_status_with_synthetic_job_readonly(ui_enabled):
    store = Md08ProgressStore(ui_enabled)
    job = create_pilot_job(
        store,
        approval=build_pilot_approval(APPROVAL),
        target_end=date.fromisoformat(TARGET_END),
    )
    before = {path.name: path.stat().st_mtime_ns for path in ui_enabled.iterdir()}
    result = client.get("/api/v1/market-data/long-history-status")
    assert result.status_code == 200
    body = result.json()
    assert body["has_job"] is True
    assert body["progress_availability"] == "READY"
    assert body["job_id"] == job.job_id
    assert body["approval_id"] == APPROVAL
    assert body["state"] == "PENDING"
    assert body["state_label_ko"] == "대기"
    assert body["coverage_verified"] is False
    assert len(body["instruments"]) == 2
    for row in body["instruments"]:
        assert row["coverage_verified"] is False
        assert row["inserted_count"] == 0
        assert row["unchanged_count"] == 0
        assert row["state_label_ko"] == "대기"
        assert row["window_count"] >= 1
        assert row["progress_ratio"] == "0.000000"
        assert "last_pause_reason_ko" in row
    after = {path.name: path.stat().st_mtime_ns for path in ui_enabled.iterdir()}
    assert after == before


def test_readonly_snapshot_rejects_mkdir_and_lock_create(tmp_path):
    missing = tmp_path / "no-dir"
    with pytest.raises(ProgressStoreError) as exc:
        read_state_snapshot_readonly(missing)
    assert str(exc.value) == "MD08_PROGRESS_PATH_MISSING"
    assert missing.exists() is False

    ready = tmp_path / "ready"
    ready.mkdir(mode=0o700)
    assert read_state_snapshot_readonly(ready) is None
    assert STATE_LOCK_FILE not in {path.name for path in ready.iterdir()}


def test_readonly_snapshot_rejects_dangling_symlink_not_as_no_job(tmp_path):
    ready = tmp_path / "ready"
    ready.mkdir(mode=0o700)
    dangling = ready / STATE_FILE
    dangling.symlink_to(ready / "missing-target.json")
    with pytest.raises(ProgressStoreError) as exc:
        read_state_snapshot_readonly(ready)
    assert str(exc.value) == "MD08_PROGRESS_FILE_UNSAFE"
    assert dangling.is_symlink()


def test_readonly_snapshot_rejects_fifo_state_file(tmp_path):
    ready = tmp_path / "ready"
    ready.mkdir(mode=0o700)
    fifo = ready / STATE_FILE
    os.mkfifo(fifo, 0o600)
    with pytest.raises(ProgressStoreError) as exc:
        read_state_snapshot_readonly(ready)
    assert str(exc.value) == "MD08_PROGRESS_FILE_UNSAFE"
    assert stat.S_ISFIFO(fifo.lstat().st_mode)


def test_readonly_snapshot_rejects_symlink_lock_file(tmp_path):
    ready = tmp_path / "ready"
    ready.mkdir(mode=0o700)
    target = ready / "foreign.lock"
    target.write_bytes(b"")
    target.chmod(0o600)
    lock = ready / STATE_LOCK_FILE
    lock.symlink_to(target)
    with pytest.raises(ProgressStoreError) as exc:
        read_state_snapshot_readonly(ready)
    assert str(exc.value) == "MD08_PROGRESS_FILE_UNSAFE"


def test_readonly_lock_busy_then_recovers(tmp_path):
    ready = tmp_path / "ready"
    ready.mkdir(mode=0o700)
    lock = ready / STATE_LOCK_FILE
    lock.write_bytes(b"")
    lock.chmod(0o600)
    holder = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ProgressStoreError) as exc:
            read_state_snapshot_readonly(ready)
        assert str(exc.value) == "MD08_PROGRESS_LOCK_BUSY"
        fcntl.flock(holder, fcntl.LOCK_UN)
    finally:
        os.close(holder)
    assert read_state_snapshot_readonly(ready) is None


def test_status_symlink_state_not_hidden_as_no_job(ui_enabled):
    dangling = ui_enabled / STATE_FILE
    dangling.symlink_to(ui_enabled / "gone.json")
    result = client.get("/api/v1/market-data/long-history-status")
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "MD08D_PROGRESS_PERMISSION"
    assert dangling.is_symlink()


def test_status_lock_busy_then_recovers_via_api(ui_enabled):
    store = Md08ProgressStore(ui_enabled)
    job = create_pilot_job(
        store,
        approval=build_pilot_approval(APPROVAL),
        target_end=date.fromisoformat(TARGET_END),
    )
    lock = ui_enabled / STATE_LOCK_FILE
    holder = os.open(lock, os.O_RDONLY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = client.get("/api/v1/market-data/long-history-status")
        assert busy.status_code == 503
        assert busy.json()["error"]["code"] == "MD08D_PROGRESS_LOCK_BUSY"
        fcntl.flock(holder, fcntl.LOCK_UN)
    finally:
        os.close(holder)
    recovered = client.get("/api/v1/market-data/long-history-status")
    assert recovered.status_code == 200
    body = recovered.json()
    assert body["progress_availability"] == "READY"
    assert body["job_id"] == job.job_id


def test_plan_preview_independent_of_status_failure(ui_enabled):
    """Capability/plan stay usable even when status file is corrupt."""
    (ui_enabled / STATE_FILE).write_text("{broken", encoding="utf-8")
    (ui_enabled / STATE_FILE).chmod(0o600)
    status = client.get("/api/v1/market-data/long-history-status")
    assert status.status_code == 503
    assert status.json()["error"]["code"] == "MD08D_PROGRESS_CORRUPT"
    plan = client.get(
        f"/api/v1/market-data/long-history-plan?approval_id={APPROVAL}&target_end={TARGET_END}"
    )
    assert plan.status_code == 200
    assert plan.json()["durable_job_created"] is False
    caps = client.get("/api/v1/market-data/long-history-capabilities")
    assert caps.status_code == 200
    assert caps.json()["long_history_management_enabled"] is True


def test_ui_disabled_blocks_plan_and_status_and_commands(monkeypatch, tmp_path):
    monkeypatch.delenv("FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED", raising=False)
    monkeypatch.setenv("FOLIOSENTRY_MD08_PROGRESS_DIR", str(tmp_path))
    assert client.get(
        f"/api/v1/market-data/long-history-plan?approval_id={APPROVAL}&target_end={TARGET_END}"
    ).status_code == 503
    assert client.get("/api/v1/market-data/long-history-status").status_code == 503
    response = client.post(
        "/api/v1/market-data/long-history/commands",
        headers=_csrf_headers(),
        json={
            "command": "plan-create",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "target_end": TARGET_END,
        },
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "MD08D_UI_DISABLED"


def test_all_commands_blocked_pre_activation(ui_enabled):
    store = Md08ProgressStore(ui_enabled)
    job = create_pilot_job(
        store,
        approval=build_pilot_approval(APPROVAL),
        target_end=date.fromisoformat(TARGET_END),
    )
    state = store.load_state()
    attempt = state.instruments["KR:005930"].current_attempt_id
    headers = _csrf_headers()
    cases = [
        {
            "command": "plan-create",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "target_end": TARGET_END,
        },
        {
            "command": "start",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": job.job_id,
        },
        {
            "command": "pause",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": job.job_id,
            "reason": "MD08_PAUSED",
        },
        {
            "command": "resume",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": job.job_id,
            "instrument_key": "KR:005930",
            "attempt_id": attempt,
        },
        {
            "command": "recover",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": job.job_id,
            "instrument_key": "US:AAPL",
            "attempt_id": state.instruments["US:AAPL"].current_attempt_id,
        },
        {
            "command": "cancel",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": job.job_id,
        },
    ]
    for payload in cases:
        response = client.post(
            "/api/v1/market-data/long-history/commands",
            headers=headers,
            json=payload,
        )
        assert response.status_code == 503, payload["command"]
        assert response.json()["error"]["code"] == "MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"
        assert "서버에서 차단" in response.json()["error"]["message"]
    assert store.load_job().state == "PENDING"
    assert store.load_job().job_id == job.job_id


def test_stale_job_and_attempt_rejected(ui_enabled):
    store = Md08ProgressStore(ui_enabled)
    job = create_pilot_job(
        store,
        approval=build_pilot_approval(APPROVAL),
        target_end=date.fromisoformat(TARGET_END),
    )
    headers = _csrf_headers()
    stale_job = client.post(
        "/api/v1/market-data/long-history/commands",
        headers=headers,
        json={
            "command": "start",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": str(uuid4()),
        },
    )
    assert stale_job.status_code == 409
    assert stale_job.json()["error"]["code"] == "MD08D_STALE_JOB"

    stale_attempt = client.post(
        "/api/v1/market-data/long-history/commands",
        headers=headers,
        json={
            "command": "resume",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": job.job_id,
            "instrument_key": "KR:005930",
            "attempt_id": "not-the-current-attempt",
        },
    )
    assert stale_attempt.status_code == 409
    assert stale_attempt.json()["error"]["code"] == "MD08D_STALE_ATTEMPT"


def test_commands_require_csrf_origin(ui_enabled):
    response = client.post(
        "/api/v1/market-data/long-history/commands",
        json={
            "command": "start",
            "confirm_owner_command": True,
            "approval_id": APPROVAL,
            "job_id": str(uuid4()),
        },
    )
    assert response.status_code in (403, 401)


def test_plan_disabled_does_not_touch_kis(ui_enabled, monkeypatch):
    class BanKis:
        def __getattr__(self, item):
            raise AssertionError("MD08D must not touch KIS")

    import sys
    monkeypatch.setitem(sys.modules, "app.kis_readonly", BanKis())
    monkeypatch.setitem(sys.modules, "app.kis_shared_state", BanKis())
    monkeypatch.setitem(sys.modules, "app.kis_current", BanKis())
    assert client.get(
        f"/api/v1/market-data/long-history-plan?approval_id={APPROVAL}&target_end={TARGET_END}"
    ).status_code == 200
    assert client.get("/api/v1/market-data/long-history-status").status_code == 200
