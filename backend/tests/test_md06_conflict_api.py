"""Offline auth/CSRF and approval registry tests; no external DB or KIS."""
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import md06_conflict_api as api
from app.main import app

client = TestClient(app)
ROOT = "/api/v1/market-data"
CID = uuid4()
DIGEST = "a" * 64


@pytest.fixture(autouse=True)
def reset_review(monkeypatch):
    monkeypatch.delenv(api.READ_FLAG, raising=False)
    monkeypatch.delenv(api.CI_FLAG, raising=False)
    with api._lock:
        api._approvals.clear()
    yield
    with api._lock:
        api._approvals.clear()


def csrf_headers():
    response = client.get("/api/v1/auth/me")
    assert response.status_code == 200
    return {"Origin": "http://testserver", "X-CSRF-Token": response.json()["csrf_token"]}


def no_db():
    pytest.fail("review DB must not open")


def test_default_off_and_no_mutation(monkeypatch):
    monkeypatch.setattr(api, "get_engine", no_db)
    assert client.get(ROOT + "/conflict-capabilities").json() == {
        "conflict_review_enabled": False, "resolution_allowed": False,
        "live_resolution_activated": False, "approval_ttl_seconds": 300,
        "reference_only": True}
    for path in ("/conflicts", "/conflicts/summary", f"/conflicts/{CID}"):
        assert client.get(ROOT + path).status_code == 503
    headers = csrf_headers()
    monkeypatch.setenv(api.READ_FLAG, "yes")
    for path, body in (
        ("approval", dict(decision="CORRECTED", snapshot_sha256=DIGEST,
                          evidence_text="synthetic", confirm_review=True)),
        ("resolve", dict(approval_id=str(uuid4()), confirm_resolution=True)),
    ):
        response = client.post(ROOT + f"/conflicts/{CID}/{path}", headers=headers, json=body)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "MD06_REVIEW_LIVE_ACTIVATION_REQUIRED"


@pytest.mark.no_auto_login
def test_unauthenticated(monkeypatch):
    monkeypatch.setenv(api.READ_FLAG, "yes")
    monkeypatch.setattr(api, "get_engine", no_db)
    for path in ("/conflict-capabilities", "/conflicts", "/conflicts/summary", f"/conflicts/{CID}"):
        assert client.get(ROOT + path).status_code == 401
    assert client.post(ROOT + f"/conflicts/{CID}/resolve", headers={"Origin": "http://testserver"},
                       json={"approval_id": str(uuid4()), "confirm_resolution": True}).status_code == 401


def test_csrf_origin_and_nonreflecting_validation(monkeypatch):
    monkeypatch.setenv(api.READ_FLAG, "yes")
    monkeypatch.setattr(api, "get_engine", no_db)
    path = ROOT + f"/conflicts/{CID}/approval"
    body = dict(decision="CORRECTED", snapshot_sha256=DIGEST,
                evidence_text="synthetic", confirm_review=True)
    assert client.post(path, json=body).status_code == 403
    assert client.post(path, json=body, headers={"Origin": "http://testserver"}).status_code == 403
    headers = csrf_headers()
    assert client.post(path, json=body, headers={**headers, "Origin": "http://evil.example"}).status_code == 403
    response = client.post(path, json={**body, "open": "PRIVATE_TEST_SENTINEL"}, headers=headers)
    assert response.status_code == 422
    assert "PRIVATE_TEST_SENTINEL" not in response.text
    assert response.headers["cache-control"] == "no-store"


def payload(**overrides):
    return api.PreviewInput(**dict(dict(decision="CORRECTED", snapshot_sha256=DIGEST,
                                     evidence_text="synthetic owner evidence",
                                     confirm_review=True), **overrides))


def snapshot():
    return {"review_candidate": True, "snapshot_sha256": DIGEST}


def test_registry_binding_expiry_and_replay(monkeypatch):
    ticks = [100.]
    monkeypatch.setattr(api, "monotonic", lambda: ticks[0])
    data = api._issue(CID, "session-A", payload(), snapshot())
    aid = api.UUID(data["approval_id"])
    assert data["evidence_sha256"] == sha256(b"synthetic owner evidence").hexdigest()
    assert "evidence_text" not in data and "session_hash" not in data
    for conflict, session in ((uuid4(), "session-A"), (CID, "session-B")):
        with pytest.raises(api.ReviewError, match="APPROVAL_INVALID"):
            api._consume(aid, conflict, session)
    approval = api._consume(aid, CID, "session-A")
    assert approval.decision == "CORRECTED" and approval.snapshot_sha256 == DIGEST
    with pytest.raises(api.ReviewError, match="APPROVAL_INVALID"):
        api._consume(aid, CID, "session-A")
    aid = api.UUID(api._issue(CID, "session-A", payload(), snapshot())["approval_id"])
    ticks[0] += api.TTL_SECONDS
    with pytest.raises(api.ReviewError, match="APPROVAL_INVALID"):
        api._consume(aid, CID, "session-A")


def test_preview_stale_confirm_capacity(monkeypatch):
    for p, snap, code in (
        (payload(confirm_review=False), snapshot(), "CONFIRM_REQUIRED"),
        (payload(evidence_text=" "), snapshot(), "CONFIRM_REQUIRED"),
        (payload(snapshot_sha256="b"*64), snapshot(), "SNAPSHOT_STALE"),
        (payload(), {"review_candidate": False, "snapshot_sha256": DIGEST}, "SNAPSHOT_STALE"),
    ):
        with pytest.raises(api.ReviewError, match=code):
            api._issue(CID, "session-A", p, snap)
    monkeypatch.setattr(api, "MAX_APPROVALS", 1)
    api._issue(CID, "session-A", payload(), snapshot())
    with pytest.raises(api.ReviewError, match="APPROVAL_CAPACITY"):
        api._issue(CID, "session-A", payload(), snapshot())
