"""Synthetic-only Docker rehearsal fixture; never run against an operating DB.

All DML is behind a random per-run database comment set on an empty, disposable
Postgres instance by the guarded GitHub-hosted runner. No provider/network use
except loopback HTTP to the isolated API for the evidence-lock race.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, time, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Event
import urllib.request
import urllib.error
from zoneinfo import ZoneInfo

from sqlalchemy import select, func, text
from sqlalchemy.orm import Session

from app import md06_release_admission as admission, md06_daily_collector as md
from app.auth import bootstrap_owner
from app.database import get_engine
from app.market_data import DailyBarBatch, DailyBarCandidate, InstrumentIdentity
from app.portfolio_models import Instrument, TrackedInstrument
from app.price_models import PriceBar
from app.price_repository import insert_reference_daily_batch
from app.price_conflict_models import PRICE_CONFLICT as C, PRICE_RESOLUTION as R
from app.quality_evidence_models import PriceQualityEvidence
from app.quality_evidence_repository import insert_unverified_evidence
from app.md04_finality import FinalityGapReport, UNVERIFIED_REASONS

SYMBOLS = ("880041", "880042", "880043", "880044")
OWNER = "ci-rehearsal-owner"
PASSWORD = "ci-only-e2-synthetic-owner-password!"
ORIGIN = "https://127.0.0.1:18443"
TOKEN = os.getenv("FOLIO_E2_TOKEN", "")
ZONE = ZoneInfo("Asia/Seoul")
if not re.fullmatch(r"[0-9a-f]{32}", TOKEN):
    raise SystemExit("E2_DISPOSABLE_TOKEN_REQUIRED")
engine = get_engine()


def guard(db, revision):
    url = engine.url
    assert (url.get_backend_name(), url.host, url.port, url.database, url.username) == (
        "postgresql", "db", 5432, "folio", "folio")
    assert tuple(db.execute(text("SELECT current_database(), current_user, session_user")).one()) == (
        "folio", "folio", "folio")
    assert db.execute(text("SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=current_database()")).scalar_one() == "MD06_E2_" + TOKEN
    assert db.execute(text("SELECT version_num FROM alembic_version")).scalars().all() == [revision]


def clock():
    at = datetime.fromisoformat(os.environ['FOLIO_E2_AT'].replace('Z','+00:00'))
    day = at.astimezone(ZONE).date()
    # Prior local 09:00 in the collector's Tue-Sat window.
    day -= timedelta(days=1)
    while day.weekday() not in (1,2,3,4,5):
        day -= timedelta(days=1)
    return datetime.combine(day,time(9),tzinfo=ZONE).astimezone(timezone.utc)


def days(now):
    day=now.astimezone(ZONE).date()-timedelta(days=1)
    found=[]
    while len(found)<3:
        if day.weekday()<5:
            found.append(day)
        day-=timedelta(days=1)
    return tuple(reversed(found))


def batch(symbol, dates, at, close):
    identity=InstrumentIdentity("KR","XKRX",symbol,"KRW")
    return DailyBarBatch(identity,tuple(DailyBarCandidate(
        session_date=day,open=Decimal(100),high=Decimal(110),low=Decimal(90),
        close=Decimal(close),volume=123,price_basis="RAW",source="KIS",fetched_at=at
    ) for day in dates))


def seed():
    now=clock()
    first=now-timedelta(days=1)
    # Baseline dates strictly before both receipt dates.
    old=days(first)[-1]
    with Session(engine) as db, db.begin():
        guard(db,"20261123_quality02")
        assert db.scalar(select(func.count()).select_from(Instrument))==0
        for symbol in SYMBOLS:
            row=Instrument(market="KR",exchange_mic="XKRX",symbol=symbol,normalized_symbol=symbol,
                           name="CI synthetic "+symbol,currency="KRW",asset_type="STOCK",timezone="Asia/Seoul")
            db.add(row);db.flush()
            db.add(TrackedInstrument(instrument_id=row.id,kind="WATCH",alerts_enabled=False))
            db.flush()
            insert_reference_daily_batch(db,row.id,batch(symbol,(old,),first,105),now=first,allow_write=True)
    bootstrap_owner(OWNER,PASSWORD)
    print("FOLIOSENTRY_MD06_R4C3E2_LEGACY_SEED_PASS")


def collect():
    now=clock()
    old=days(now-timedelta(days=1))[-1]
    new=days(now)[-1]
    with Session(engine) as db:
        guard(db,admission.REVISION)
        admission.require_database(db,"collection")
        assert db.scalar(select(func.count()).select_from(Instrument))==4
        assert db.scalar(select(func.count()).select_from(PriceBar))==4
        assert db.scalar(select(func.count()).select_from(C))==0
    calls=[]
    def fetch(identity,start,end,basis):
        assert identity.symbol in SYMBOLS and basis=="RAW"
        calls.append(identity.symbol)
        candidate=batch(identity.symbol,(old,),now,106)
        if identity.symbol==SYMBOLS[0] and new!=old:
            candidate=replace(candidate,bars=(*candidate.bars,*batch(identity.symbol,(new,),now,107).bars))
        assert all(start<=bar.session_date<=end for bar in candidate.bars)
        return candidate
    with TemporaryDirectory(prefix="md06-e2-state-") as tmp:
        path=Path(tmp);path.chmod(0o700)
        opts=dict(clock=lambda:now,list_targets=lambda market:md.load_targets(engine,market,conflict_mode=True),
                  provider_factory=lambda:type("Provider",(),{"fetch_daily":staticmethod(fetch)})(),
                  store=lambda t,b,n:md.store_batch(engine,t,b,n,conflict_mode=True),
                  state_dir=path,sleep=lambda _:None,conflict_mode=True)
        expected_new=int(new!=old)
        assert md.run_collection("KR",**opts)==("COMPLETE_WITH_CONFLICTS",4,expected_new,0,0,4)
        assert md.run_collection("KR",**opts)==("ALREADY_ATTEMPTED_OR_BUSY",0,0,0,0,0)
        assert sorted(calls)==list(SYMBOLS)
    assert not path.exists()
    print("FOLIOSENTRY_MD06_R4C3E2_REAL_ADMITTED_COLLECTION_PASS")


def row(db,symbol):
    return db.execute(select(C.c.id, C.c.price_bar_id).join(PriceBar,PriceBar.id==C.c.price_bar_id)
        .join(Instrument,Instrument.id==PriceBar.instrument_id)
        .where(Instrument.normalized_symbol==symbol)).one()


def race():
    # One actual owner HTTP correction competes with an evidence transaction.
    # The price row must remain unchanged if evidence commits first.
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base="http://backend:8000/api/v1/"
    def request(path, data=None, headers=None):
        h={"Origin":ORIGIN,**(headers or {})}
        if data is not None: h["Content-Type"]="application/json"
        req=urllib.request.Request(base+path,data=None if data is None else json.dumps(data).encode(),headers=h)
        try:
            with opener.open(req,timeout=20) as r:
                return r.status,json.loads(r.read()),r.headers
        except urllib.error.HTTPError as e:
            return e.code,json.loads(e.read()),e.headers
    with Session(engine) as db:
        guard(db,admission.REVISION)
        cid,bid=row(db,SYMBOLS[2])
    status,auth,headers=request("auth/login",{"username":OWNER,"password":PASSWORD})
    assert status==200
    hdr={"Cookie":headers["Set-Cookie"].split(";")[0],"X-CSRF-Token":auth["csrf_token"]}
    root=f"market-data/conflicts/{cid}"
    status,detail,_=request(root,headers=hdr);assert status==200
    status,approval,_=request(root+"/approval",{"decision":"CORRECTED","snapshot_sha256":detail["snapshot_sha256"],
        "evidence_text":"CI-only race review","confirm_review":True},hdr);assert status==200
    report=FinalityGapReport(availability="UNFINALIZED",reviewed_rows=1,blockers=UNVERIFIED_REASONS,quality_status="PARTIAL")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(engine) as db, db.begin():
            guard(db,admission.REVISION)
            insert_unverified_evidence(db,bid,report,reviewed_at=datetime.now(timezone.utc),allow_write=True)
            future=pool.submit(request,root+"/resolve",{"approval_id":approval["approval_id"],"confirm_resolution":True},hdr)
            # Observe the competing PostgreSQL transaction actually waiting on
            # a lock; do not infer concurrency from a sleep alone.
            import time as wait
            deadline=wait.monotonic()+3
            blocked=False
            while wait.monotonic()<deadline:
                with Session(engine) as observer:
                    blocked=bool(observer.scalar(text("""
                        SELECT EXISTS (SELECT 1 FROM pg_stat_activity
                        WHERE datname=current_database() AND pid<>pg_backend_pid()
                        AND wait_event_type='Lock' AND query ILIKE '%price_bar%FOR UPDATE%')
                    """)))
                if blocked:break
                wait.sleep(.05)
            assert blocked and not future.done(), "E2_EXPECTED_LOCK_WAIT"
        status,result,_=future.result(timeout=15)
    assert status==409 and result["error"]["code"]=="MD06_REVIEW_RESOLUTION_REJECTED"
    with Session(engine) as db:
        guard(db,admission.REVISION)
        assert db.get(PriceBar,bid).close==105
        assert db.scalar(select(func.count()).select_from(PriceQualityEvidence).where(PriceQualityEvidence.price_bar_id==bid))==1
        assert db.scalar(select(func.count()).select_from(R).where(R.c.conflict_id==cid))==0
    assert request("auth/logout",{},hdr)[0]==200
    print("FOLIOSENTRY_MD06_R4C3E2_EVIDENCE_CORRECTION_LOCK_PASS")


def verify():
    with Session(engine) as db:
        guard(db,admission.REVISION)
        admission.require_schema(db)
        assert db.scalar(select(func.count()).select_from(C))==4
        assert db.scalar(select(func.count()).select_from(R))==3
        for symbol,decision,value in ((SYMBOLS[0],"CORRECTED",106),(SYMBOLS[1],"KEEP_EXISTING",105),
                                      (SYMBOLS[2],None,105),(SYMBOLS[3],"KEEP_EXISTING",105)):
            cid,bid=row(db,symbol)
            bar=db.get(PriceBar,bid)
            assert bar.close==value and not bar.is_final and bar.quality_status=="PARTIAL"
            assert db.scalar(select(R.c.decision).where(R.c.conflict_id==cid))==decision
    print("FOLIOSENTRY_MD06_R4C3E2_FINAL_DB_PASS")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=("seed","collect","race","verify"))
    args=parser.parse_args()
    try:
        {"seed":seed,"collect":collect,"race":race,"verify":verify}[args.stage]()
    finally:
        engine.dispose()
