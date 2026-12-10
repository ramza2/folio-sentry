"""R4C3-A offline runner and host protocol tests. No real Docker/DB/KIS."""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import md06_daily_collector as md
from app.market_data import DailyBarBatch, DailyBarCandidate, InstrumentIdentity
from app.price_repository import Md06ConflictWriteResult, Md06PriceConflict
from app.price_conflict_repository import LedgerResult
from app.md08_md06_fs_contract import parse_last_status_bytes

NOW = datetime(2026, 11, 24, 0, tzinfo=timezone.utc)
DAY = date(2026, 11, 23)
IDENTITY = InstrumentIdentity("KR", "XKRX", "000001", "KRW")
BATCH = DailyBarBatch(IDENTITY, (DailyBarCandidate(
    session_date=DAY, open=Decimal("100"), high=Decimal("110"),
    low=Decimal("90"), close=Decimal("105"), volume=123,
    price_basis="RAW", source="KIS", fetched_at=NOW,
),))
CONFLICT = Md06PriceConflict(DAY, ("CLOSE",))
CID = uuid4()
WITH_CONFLICT = LedgerResult(Md06ConflictWriteResult(0, 0, (CONFLICT,)), 1, 0, (CID,))
REPEATED_CONFLICT = LedgerResult(Md06ConflictWriteResult(0, 0, (CONFLICT,)), 0, 1, (CID,))
INSERTED = LedgerResult(Md06ConflictWriteResult(1, 0, ()), 0, 0, ())


@pytest.mark.parametrize("result", [WITH_CONFLICT, REPEATED_CONFLICT])
def test_continue_after_conflict(tmp_path, result):
    calls = []
    receipts = iter((result, INSERTED))
    targets = tuple(md.Target(uuid4(), IDENTITY) for _ in range(2))
    state = tmp_path / "state"
    state.mkdir(mode=0o700)

    def fetch(*args):
        calls.append("GET")
        return BATCH

    kwargs = dict(clock=lambda: NOW, list_targets=lambda _: targets,
                  provider_factory=lambda: SimpleNamespace(fetch_daily=fetch),
                  store=lambda *a: next(receipts), state_dir=state,
                  sleep=lambda _: None, conflict_mode=True)
    assert md.run_collection("KR", **kwargs) == ("COMPLETE_WITH_CONFLICTS", 2, 1, 0, 0, 1)
    assert md.run_collection("KR", **kwargs) == ("ALREADY_ATTEMPTED_OR_BUSY", 0, 0, 0, 0, 0)
    assert calls == ["GET", "GET"]


def test_later_fatal_preserves_earlier_counts(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    targets = tuple(md.Target(uuid4(), IDENTITY) for _ in range(3))
    calls, failures = [], []

    def fetch(*args):
        calls.append("GET")
        return BATCH

    def store(*args):
        if len(calls) == 1:
            return WITH_CONFLICT
        raise RuntimeError("synthetic private upstream detail")

    assert md.run_collection("KR", clock=lambda: NOW, list_targets=lambda _: targets,
                             provider_factory=lambda: SimpleNamespace(fetch_daily=fetch),
                             store=store, state_dir=state, sleep=lambda _: None,
                             conflict_mode=True, on_failure=lambda *x: failures.append(x)
                             ) == ("STOPPED_ON_ERROR", 2, 0, 0, 0, 1)
    assert calls == ["GET", "GET"]
    assert failures == [("STORE", "UNKNOWN")]


@pytest.mark.parametrize("bad", [
    SimpleNamespace(inserted=1, unchanged=0),
    LedgerResult(Md06ConflictWriteResult(1, 0, (CONFLICT,)), 1, 0, (CID,)),
    LedgerResult(Md06ConflictWriteResult(0, 0, (CONFLICT,)), 0, 0, (CID,)),
])
def test_invalid_ledger_receipt_stops(tmp_path, bad):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    assert md.run_collection("KR", clock=lambda: NOW,
                             list_targets=lambda _: (md.Target(uuid4(), IDENTITY),),
                             provider_factory=lambda: SimpleNamespace(fetch_daily=lambda *a: BATCH),
                             store=lambda *a: bad, state_dir=state, conflict_mode=True
                             ) == ("STOPPED_ON_ERROR", 1, 0, 0, 0, 0)


def test_legacy_and_new_zero_counts(tmp_path):
    kwargs = dict(clock=lambda: NOW, list_targets=lambda _: (),
                  provider_factory=lambda: pytest.fail("no provider"),
                  store=lambda *a: pytest.fail("no store"), state_dir=tmp_path)
    assert md.run_collection("KR", **kwargs) == ("NO_TARGETS", 0, 0, 0, 0)
    assert md.run_collection("KR", **kwargs, conflict_mode=True) == ("NO_TARGETS", 0, 0, 0, 0, 0)


def test_environment_cannot_enable_live_mode(monkeypatch, capsys):
    for flag in ("FOLIOSENTRY_MD06_AUTO_COLLECT_ENABLED",
                 "FOLIOSENTRY_MD06_STORAGE_ENABLED", md.CONFLICT_LEDGER_ENABLED_FLAG,
                 "FOLIOSENTRY_MD06_R4C2_ISOLATED_DB_TEST"):
        monkeypatch.setenv(flag, "yes")
    monkeypatch.setattr(md, "get_engine", lambda: pytest.fail("must not open DB"))
    monkeypatch.setattr(md, "KisCredentials", None)
    assert md.main(["--market", "KR", "--confirm-reference-collection"]) == 2
    assert capsys.readouterr().out == "MD06_CONFLICT_LEDGER_ACTIVATION_REQUIRED\n"


@pytest.fixture
def wrapper(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "scripts/run-reference-collection.py"
    spec = importlib.util.spec_from_file_location("md06_r4c3a_wrapper", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(module.os, "getegid", lambda: 1000)
    return module


def host_result(wrapper, line, code):
    image = "sha256:" + "a" * 64
    failures = []
    calls = []

    def run(args, timeout=None):
        calls.append(args[0])
        if args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, "b" * 64 + "\n")
        if args[0] == "inspect":
            return subprocess.CompletedProcess(
                args, 0, image + "|healthy|1000:1000|foliosentry-prod|backend\n")
        assert args[0] == "exec"
        assert not any("CONFLICT_LEDGER_ENABLED" in x for x in args)
        return subprocess.CompletedProcess(args, code, line)

    result = wrapper.collect("KR", dict(enabled=True, allow_new_token=False, backend_image=image),
                             run=run, on_failure=lambda *x: failures.append(x))
    assert calls == ["ps", "inspect", "exec"]
    return result, failures


@pytest.mark.parametrize("status,suffix,code,expected,fail", [
    ("COMPLETE", "", 0, "COMPLETE", False),
    ("COMPLETE", " CONFLICTS=0", 0, "COMPLETE", False),
    ("COMPLETE_WITH_CONFLICTS", " CONFLICTS=1", 0, "COMPLETE_WITH_CONFLICTS", False),
    ("COMPLETE_WITH_CONFLICTS", "", 0, "REVIEW_REQUIRED", False),
    ("COMPLETE_WITH_CONFLICTS", " CONFLICTS=0", 0, "REVIEW_REQUIRED", False),
    ("COMPLETE", " CONFLICTS=1", 0, "REVIEW_REQUIRED", False),
    ("COMPLETE_WITH_CONFLICTS", " CONFLICTS=91", 0, "REVIEW_REQUIRED", False),
    ("COMPLETE_WITH_CONFLICTS", " CONFLICTS=1", 1, "REVIEW_REQUIRED", False),
    ("STOPPED_ON_ERROR", " CONFLICTS=1", 1, "STOPPED_ON_ERROR", True),
    ("STOPPED_ON_ERROR", "", 1, "STOPPED_ON_ERROR", True),
    ("COMPLETE_WITH_CONFLICTS", " CONFLICTS=1", 0, "REVIEW_REQUIRED", True),
])
def test_host_protocol(wrapper, tmp_path, status, suffix, code, expected, fail):
    line = f"MD06_STATUS={status} ATTEMPTS=1 INSERTED=0 UNCHANGED=0 EMPTY=0{suffix}"
    if fail:
        line += "\nMD06_FAILURE_STAGE=STORE MD06_FAILURE_REASON=DB_ERROR"
    (actual, counts, exitcode), diagnostics = host_result(wrapper, line, code)
    assert actual == expected
    if expected == "REVIEW_REQUIRED":
        assert counts is None and exitcode == 1 and not diagnostics
        return
    assert exitcode == code
    assert counts == dict(attempts=1, inserted=0, unchanged=0, empty=0,
                          **({"conflicts": int(suffix.split("=")[1])} if suffix else {}))
    assert diagnostics == ([("STORE", "DB_ERROR")] if fail else [])
    wrapper.write_status(tmp_path, "KR", actual, counts)
    raw = (tmp_path / "md06-last-KR.json").read_bytes()
    obj = parse_last_status_bytes(raw, market="KR")
    assert set(obj) == {"market", "recorded_at", "status", "counts"}
    assert obj["status"] == actual and obj["counts"] == counts
    assert json.loads(raw)["market"] == "KR"
