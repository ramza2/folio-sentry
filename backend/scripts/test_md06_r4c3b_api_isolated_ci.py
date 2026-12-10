"""R4C3-B actual authenticated HTTP + PostgreSQL, final disposable CI step.

Only synthetic data; immutable committed records stay until CI teardown.
No real KIS, external evidence retrieval, operating server or price changes.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import os
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, func, update
from sqlalchemy.orm import Session

from app import auth, md06_conflict_api as api
from app.main import app
from app.database import get_engine
from app.market_data import InstrumentIdentity, normalize_kis_daily_response
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.price_conflict_repository import FLAG, require, store_conflict_batch
from app.price_repository import insert_reference_daily_batch

if not (os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv(api.CI_FLAG) == "yes" and os.getenv(FLAG) == "yes"
        and os.getenv("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
        and os.getenv("FOLIOSENTRY_DB_NAME") == "folio_ci"
        and os.getenv("FOLIOSENTRY_DB_USER") == "folio_ci"):
    raise SystemExit("MD06_R4C3B_ISOLATED_API_GUARD_REQUIRED")

engine = get_engine()
identity = InstrumentIdentity("KR", "XKRX", "880029", "KRW")
first = datetime(2026, 11, 24, 0, tzinfo=timezone.utc)
now = first + timedelta(minutes=1)
sample = dict(stck_oprc="100", stck_hgpr="110", stck_lwpr="90",
              stck_clpr="105", acml_vol="123")
batch = normalize_kis_daily_response(
    {"rt_cd": "0", "output2": [
        dict(sample, stck_bsop_date=d) for d in ("20261119", "20261120", "20261123")
    ]}, identity=identity, price_basis="RAW", fetched_at=first,
)
incoming = replace(batch, bars=tuple(replace(b, close=Decimal("106"), fetched_at=now)
                                     for b in batch.bars))
ROOT = "/api/v1/market-data"
EVIDENCE = "CI synthetic owner review only"
digest = sha256(EVIDENCE.encode()).hexdigest()
settings = SimpleNamespace(auth_cookie_secure=False,
                           auth_allowed_origins="http://testserver", allow_http_dev=True)

def login(client):
    response = client.post("/api/v1/auth/login",
                           headers={"Origin": "http://testserver"},
                           json={"username": "ci-owner",
                                 "password": "ci-only-synthetic-password-123!"})
    assert response.status_code == 200
    return {"Origin": "http://testserver", "X-CSRF-Token": response.json()["csrf_token"]}

def code(response, status, expected=None):
    assert response.status_code == status, (response.status_code, response.json().get("error", {}).get("code"))
    if expected:
        assert response.json()["error"]["code"] == expected
    assert response.headers["cache-control"] == "no-store"
    return response.json()

def detail(client, cid):
    return code(client.get(ROOT + f"/conflicts/{cid}"), 200)

def preview(client, headers, cid, decision="CORRECTED", snapshot=None):
    snap = snapshot or detail(client, cid)["snapshot_sha256"]
    return client.post(ROOT + f"/conflicts/{cid}/approval", headers=headers,
                       json={"decision": decision, "snapshot_sha256": snap,
                             "evidence_text": EVIDENCE, "confirm_review": True})

def execute(client, headers, cid, aid, confirm=True):
    return client.post(ROOT + f"/conflicts/{cid}/resolve", headers=headers,
                       json={"approval_id": aid, "confirm_resolution": confirm})

try:
    with Session(engine) as db, db.begin():
        require(db, True)
        assert db.scalar(select(func.count()).select_from(Instrument).where(
            Instrument.normalized_symbol == identity.symbol)) == 0
        prior = tuple(db.scalar(select(func.count()).select_from(table)) for table in (C, R))
        inst = Instrument(market="KR", exchange_mic="XKRX", symbol=identity.symbol,
                          normalized_symbol=identity.symbol, name="CI synthetic only",
                          currency="KRW", asset_type="STOCK", timezone="Asia/Seoul")
        db.add(inst)
        db.flush()
        iid = inst.id
        db.add(TrackedInstrument(instrument_id=iid, kind="WATCH"))
        db.flush()
        insert_reference_daily_batch(db, iid, batch, now=first, allow_write=True)
        receipt = store_conflict_batch(db, iid, incoming, now=now, allow_write=True)
        assert receipt.created_conflicts == 3
        corrected, kept, stale = receipt.conflict_ids

    with patch.object(auth, "get_settings", lambda: settings), patch.object(
            api, "_now", lambda: now + timedelta(minutes=5)), patch.dict(
                os.environ, {api.READ_FLAG: "yes"}):
        with TestClient(app) as a, TestClient(app) as b, TestClient(app) as anon:
            code(anon.get(ROOT + "/conflicts"), 401, "AUTH_REQUIRED")
            ha, hb = login(a), login(b)
            q = {"instrument_id": str(iid)}
            summary = code(a.get(ROOT + "/conflicts/summary", params=q), 200)
            assert summary["counts"] == {"PENDING": 3, "KEEP_EXISTING": 0, "CORRECTED": 0}
            page = code(a.get(ROOT + "/conflicts", params={**q, "state": "PENDING", "limit": 2}), 200)
            assert len(page["items"]) == 2 and page["has_more"]
            second = code(a.get(ROOT + "/conflicts", params={**q, "offset": 2, "limit": 2}), 200)
            assert len(second["items"]) == 1 and not second["has_more"]
            assert len({x["conflict_id"] for x in page["items"] + second["items"]}) == 3
            snap = detail(a, corrected)
            assert snap["different_fields"] == ["CLOSE"]
            assert Decimal(snap["old"]["close"]) == 105 and Decimal(snap["incoming"]["close"]) == 106
            assert snap["review_candidate"] and snap["reference_only"] and not snap["is_final"]
            assert snap["resolution"] is None and snap["trade_signal"] is None
            code(a.get(ROOT + f"/conflicts/{uuid4()}"), 404, "MD06_REVIEW_NOT_FOUND")
            bydate = code(a.get(ROOT + "/conflicts", params={**q, "session_date": snap["session_date"]}), 200)
            assert len(bydate["items"]) == 1 and bydate["items"][0]["conflict_id"] == str(corrected)
            code(preview(a, {"Origin": "http://testserver"}, corrected), 403, "CSRF_REJECTED")
            code(preview(a, {**ha, "Origin": "http://evil.example"}, corrected), 403, "ORIGIN_REJECTED")
            code(preview(a, ha, corrected, snapshot="b"*64), 409, "MD06_REVIEW_SNAPSHOT_STALE")
            with patch.dict(os.environ, {api.CI_FLAG: "no"}):
                code(preview(a, ha, corrected), 503, "MD06_REVIEW_LIVE_ACTIVATION_REQUIRED")
            result = code(preview(a, ha, corrected), 200)
            aid = result["approval_id"]
            assert result["evidence_sha256"] == digest
            assert EVIDENCE not in str(result)
            code(execute(b, hb, corrected, aid), 409, "MD06_REVIEW_APPROVAL_INVALID")
            code(execute(a, ha, kept, aid), 409, "MD06_REVIEW_APPROVAL_INVALID")
            code(execute(a, ha, corrected, aid, False), 409, "MD06_REVIEW_CONFIRM_REQUIRED")
            good = code(execute(a, ha, corrected, aid), 200)
            assert good["state"] == "CORRECTED" and good["evidence_sha256"] == digest
            code(execute(a, ha, corrected, aid), 409, "MD06_REVIEW_APPROVAL_INVALID")
            post = detail(a, corrected)
            assert post["state"] == "CORRECTED" and Decimal(post["current"]["close"]) == 106
            assert Decimal(post["old"]["close"]) == 105 and post["resolution"]["approval_id"] == aid
            assert post["resolution"]["evidence_sha256"] == digest and not post["review_candidate"]
            # Valid approval expires, then a fresh approval can KEEP_EXISTING.
            with patch.object(api, "monotonic", return_value=1000.):
                expired = code(preview(a, ha, kept, "KEEP_EXISTING"), 200)["approval_id"]
            with patch.object(api, "monotonic", return_value=1300.):
                code(execute(a, ha, kept, expired), 409, "MD06_REVIEW_APPROVAL_INVALID")
            keep_id = code(preview(a, ha, kept, "KEEP_EXISTING"), 200)["approval_id"]
            assert code(execute(a, ha, kept, keep_id), 200)["state"] == "KEEP_EXISTING"
            assert Decimal(detail(a, kept)["current"]["close"]) == 105
            stale_id = code(preview(a, ha, stale), 200)["approval_id"]
            # Test-only change to this exact synthetic row after preview.
            with Session(engine) as db, db.begin():
                bar_id = db.scalar(select(C.c.price_bar_id).where(C.c.id == stale))
                db.execute(update(PriceBar).where(PriceBar.id == bar_id).values(close=108))
            code(execute(a, ha, stale, stale_id), 409, "MD06_REVIEW_SNAPSHOT_STALE")
            assert detail(a, stale)["state"] == "PENDING"
            code(preview(a, ha, stale), 409, "MD06_REVIEW_SNAPSHOT_STALE")
            assert code(a.get(ROOT + "/conflicts/summary", params=q), 200)["counts"] == {
                "PENDING": 1, "KEEP_EXISTING": 1, "CORRECTED": 1}
            code(a.post("/api/v1/auth/logout", headers=ha), 200)
            code(a.get(ROOT + "/conflicts"), 401, "AUTH_REQUIRED")
            code(b.post("/api/v1/auth/logout", headers=hb), 200)
    with Session(engine) as db:
        assert tuple(db.scalar(select(func.count()).select_from(table)) for table in (C, R)) == (
            prior[0]+3, prior[1]+2)
        rows = db.execute(select(PriceBar.close, PriceBar.is_final, PriceBar.quality_status)
                          .where(PriceBar.instrument_id == iid).order_by(PriceBar.session_date)).all()
        assert [x[0] for x in rows] == [106, 105, 108]
        assert all(not x[1] and x[2] == "PARTIAL" for x in rows)
    print("FOLIOSENTRY_MD06_R4C3B_OWNER_API_POSTGRES_PASS")
    print("FOLIOSENTRY_MD06_R4C3B_AUTH_APPROVAL_REPLAY_STALE_PASS")
    print("R4C3B_SYNTHETIC_COMMITTED_ROWS_RETAINED_ONLY_UNTIL_CI_SERVICE_TEARDOWN")
finally:
    with api._lock:
        api._approvals.clear()
    engine.dispose()
