"""R4C3-E1 end-to-end synthetic collector -> owner HTTP -> reference guard.

Uses the existing disposable folio_ci service. No production admission,
KIS credentials, HTTP provider calls, or operating server changes.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app import auth, md06_conflict_api as api, md06_daily_collector as md
from app import md06_release_admission as admission, md07_reference_history as history
from app.database import get_engine
from app.main import app
from app.market_data import InstrumentIdentity, normalize_kis_daily_response
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.price_conflict_repository import FLAG, require
from app.price_models import PriceBar
from app.price_repository import insert_reference_daily_batch

if not (os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv("FOLIOSENTRY_MD06_R4C3E1_ISOLATED_TEST") == "yes"
        and os.getenv(FLAG) == "yes" and os.getenv(api.CI_FLAG) == "yes"
        and (os.getenv("FOLIOSENTRY_DB_HOST"), os.getenv("FOLIOSENTRY_DB_NAME"),
             os.getenv("FOLIOSENTRY_DB_USER")) == ("127.0.0.1", "folio_ci", "folio_ci")):
    raise SystemExit("MD06_R4C3E1_ISOLATED_GUARD_REQUIRED")

engine = get_engine()
identity = InstrumentIdentity("KR", "XKRX", "880038", "KRW")
other = InstrumentIdentity("KR", "XKRX", "880039", "KRW")
first = datetime(2026, 11, 23, 0, tzinfo=timezone.utc)
now = datetime(2026, 11, 24, 0, tzinfo=timezone.utc)
clock = [now]
sample = dict(stck_oprc="100", stck_hgpr="110", stck_lwpr="90",
              stck_clpr="105", acml_vol="123")


def batch_for(ident, dates, at):
    return normalize_kis_daily_response(
        {"rt_cd": "0", "output2": [
            dict(sample, stck_bsop_date=d) for d in dates
        ]}, identity=ident, price_basis="RAW", fetched_at=at)


baseline = batch_for(identity, ("20261119", "20261120"), first)
incoming_base = batch_for(identity, ("20261119", "20261120", "20261123"), now)
incoming = replace(incoming_base, bars=(
    replace(incoming_base.bars[0], close=Decimal("106")),
    *incoming_base.bars[1:]))
clean = batch_for(other, ("20261123",), now)
settings = SimpleNamespace(auth_cookie_secure=False,
                           auth_allowed_origins="http://testserver", allow_http_dev=True)
flags = {
    api.READ_FLAG: "yes",
    "FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED": "yes",
    "FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED": "yes",
    "FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED": "yes",
    "FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED": "yes",
}


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return clock[0] if tz is None else clock[0].astimezone(tz)


def response(r, expected):
    assert r.status_code == expected, (r.status_code, r.json().get("error", {}).get("code"))
    assert r.headers["cache-control"] == "no-store"
    return r.json()


try:
    with Session(engine) as db, db.begin():
        require(db, True)
        admission.require_schema(db)
        assert not admission.configured("collection") and not admission.configured("resolution")
        ids, tracked_ids = {}, {}
        for ident in (identity, other):
            assert db.scalar(select(func.count()).select_from(Instrument).where(
                Instrument.normalized_symbol == ident.symbol)) == 0
            inst = Instrument(market="KR", exchange_mic="XKRX", symbol=ident.symbol,
                              normalized_symbol=ident.symbol, name="CI synthetic only",
                              currency="KRW", asset_type="STOCK", timezone="Asia/Seoul")
            db.add(inst)
            db.flush()
            ids[ident.symbol] = inst.id
            tracked = TrackedInstrument(instrument_id=inst.id, kind="WATCH")
            db.add(tracked)
            db.flush()
            tracked_ids[ident.symbol] = tracked.id
        insert_reference_daily_batch(db, ids[identity.symbol], baseline,
                                     now=first, allow_write=True)
    print("FOLIOSENTRY_MD06_R4C3E1_AUDIT_SCHEMA_GUARD_PASS")

    calls = []
    def fetch(ident, start, end, basis):
        assert basis == "RAW" and ident in (identity, other)
        calls.append(ident.symbol)
        data = incoming if ident == identity else clean
        assert all(start <= b.session_date <= end for b in data.bars)
        return replace(data, bars=tuple(replace(b, fetched_at=clock[0]) for b in data.bars))

    def targets(market):
        # Real DB target selection, scoped to two fresh synthetic fixtures.
        found = {x.instrument_id: x for x in md.load_targets(engine, market, conflict_mode=True)}
        return tuple(found[ids[x.symbol]] for x in (identity, other))

    with TemporaryDirectory(prefix="md06-e1-ci-") as tmp:
        state = Path(tmp)
        state.chmod(0o700)
        kwargs = dict(clock=lambda: clock[0], list_targets=targets,
                      provider_factory=lambda: SimpleNamespace(fetch_daily=fetch),
                      store=lambda t,b,n: md.store_batch(engine,t,b,n,conflict_mode=True),
                      state_dir=state, sleep=lambda _: None, conflict_mode=True)
        assert md.run_collection("KR", **kwargs) == ("COMPLETE_WITH_CONFLICTS", 2, 2, 1, 0, 1)
        assert md.run_collection("KR", **kwargs) == ("ALREADY_ATTEMPTED_OR_BUSY", 0, 0, 0, 0, 0)
        assert calls == [identity.symbol, other.symbol]
        print("FOLIOSENTRY_MD06_R4C3E1_COLLECTOR_CONTINUITY_PASS")

        root = "/api/v1/market-data"
        tracked = tracked_ids[identity.symbol]
        other_tracked = tracked_ids[other.symbol]
        iid = ids[identity.symbol]
        def get_ref(client, tid, suffix):
            return client.get(f"/api/v1/tracked/{tid}/reference-{suffix}")
        with patch.dict(os.environ, flags), patch.object(auth, "get_settings", lambda: settings), patch.object(
                history, "datetime", FrozenDateTime), patch.object(api, "_now", lambda: clock[0]+timedelta(minutes=1)):
            with TestClient(app) as client:
                login = response(client.post("/api/v1/auth/login", headers={"Origin":"http://testserver"},
                            json={"username":"ci-owner","password":"ci-only-synthetic-password-123!"}), 200)
                headers = {"Origin":"http://testserver","X-CSRF-Token":login["csrf_token"]}
                cap = response(client.get(root+"/conflict-capabilities"), 200)
                assert cap["conflict_review_enabled"] and not cap["resolution_allowed"]
                rows = response(client.get(root+"/conflicts", params={"instrument_id":str(iid),"state":"PENDING"}), 200)["items"]
                assert len(rows) == 1 and rows[0]["different_fields"] == ["CLOSE"]
                cid = rows[0]["conflict_id"]
                pending = response(get_ref(client, tracked, "history"), 200)
                assert pending["conflict_review_status"] == "REVIEW_REQUIRED"
                assert pending["conflict_dates"] == ["2026-11-19"] and pending["stored_rows"] == 3
                for suffix in ("indicators", "assessment", "backtest?include_evaluations=true"):
                    assert response(get_ref(client, tracked, suffix), 409)["error"]["code"] == "REFERENCE_PRICE_CONFLICT_REVIEW_REQUIRED"
                    response(get_ref(client, other_tracked, suffix), 200)
                payload = {"decision":"CORRECTED","snapshot_sha256":rows[0]["snapshot_sha256"],
                           "evidence_text":"CI synthetic owner acknowledgement","confirm_review":True}
                # API hold remains even with all release environment flags on in CI.
                with patch.dict(os.environ, {api.CI_FLAG:"no",admission.COLLECT_FLAG:"yes",admission.RESOLVE_FLAG:"yes"}):
                    assert response(client.post(root+f"/conflicts/{cid}/approval", headers=headers, json=payload),503)["error"]["code"] == "MD06_REVIEW_LIVE_ACTIVATION_REQUIRED"
                a = response(client.post(root+f"/conflicts/{cid}/approval", headers=headers, json=payload),200)
                receipt = response(client.post(root+f"/conflicts/{cid}/resolve",headers=headers,
                    json={"approval_id":a["approval_id"],"confirm_resolution":True}),200)
                assert receipt["state"] == "CORRECTED" and receipt["trade_signal"] is None and not receipt["alert_allowed"]
                corrected = response(get_ref(client, tracked, "history"),200)
                assert corrected["conflict_review_status"] == "NO_PENDING_CONFLICTS"
                assert Decimal(corrected["bars"][0]["close"]) == 106
                for suffix in ("indicators", "assessment", "backtest?include_evaluations=true"):
                    response(get_ref(client, tracked, suffix),200)
                response(client.post("/api/v1/auth/logout",headers=headers),200)
        print("FOLIOSENTRY_MD06_R4C3E1_COLLECTION_OWNER_ANALYSIS_CHAIN_PASS")
        clock[0] += timedelta(days=1)
        assert md.run_collection("KR", **kwargs) == ("COMPLETE",2,0,4,0,0)
        assert len(calls) == 4
    assert not state.exists()
    with Session(engine) as db:
        bars = db.scalars(select(PriceBar).where(PriceBar.instrument_id==iid).order_by(PriceBar.session_date)).all()
        assert [b.close for b in bars] == [106,105,105]
        assert all(b.quality_status=="PARTIAL" and not b.is_final for b in bars)
        ids_for_bar = [b.id for b in bars]
        assert db.scalar(select(func.count()).select_from(C).where(C.c.price_bar_id.in_(ids_for_bar))) == 1
        assert db.scalar(select(func.count()).select_from(R).join(C,R.c.conflict_id==C.c.id).where(C.c.price_bar_id.in_(ids_for_bar))) == 1
    print("FOLIOSENTRY_MD06_R4C3E1_NEXT_SCHEDULE_REPLAY_PASS")
    print("R4C3E1_SYNTHETIC_COMMITTED_ROWS_RETAINED_ONLY_UNTIL_CI_SERVICE_TEARDOWN")
finally:
    with api._lock:
        api._approvals.clear()
    engine.dispose()
