"""F2-D3 isolated protocol guards; no socket creation in these unit cases."""
from datetime import date, timedelta
from pathlib import Path
import ssl
import time
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.md08_c5f2d3_protocol import (
    ENV_INTEGRATION, FIXTURE_KEY, FIXTURE_SECRET, FIXTURE_TOKEN,
    IsolatedWindowTlsTransport,
)
from app.md08_c5f2c2_restricted_db import require_ci_restricted_session
from app.md08_execution_safety import bind_raw_daily_request
from app.md08_long_history_collector import CollectorError
from app.md08_long_history_planner import CalendarWindow
from app.price_repository import PriceBarStorageError

WINDOW = CalendarWindow(date(2026, 1, 1), date(2026, 3, 1))
BOUND = bind_raw_daily_request(key="KR:005930", exchange_mic="XKRX", window=WINDOW)
HEADERS = {"authorization": "Bearer " + FIXTURE_TOKEN, "appkey": FIXTURE_KEY,
           "appsecret": FIXTURE_SECRET, "content-type": "application/json",
           "tr_id": BOUND.tr_id}


@pytest.fixture
def isolated_env(monkeypatch):
    for key, value in {
        "GITHUB_ACTIONS": "true",
        "FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST": "yes",
        ENV_INTEGRATION: "yes",
        "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION": "yes",
        "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED": "no",
    }.items():
        monkeypatch.setenv(key, value)


def make_transport(tmp_path, **overrides):
    kwargs = dict(directory=tmp_path, key="KR:005930", window=WINDOW,
                  deadline=time.monotonic()+20, context=ssl.create_default_context())
    kwargs.update(overrides)
    return IsolatedWindowTlsTransport(**kwargs)


@pytest.mark.parametrize("env,value", [
    ("GITHUB_ACTIONS", "false"),
    ("FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST", "no"),
    (ENV_INTEGRATION, "no"),
    ("FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION", "no"),
    ("FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED", "yes"),
])
def test_gate_before_transport(tmp_path, isolated_env, monkeypatch, env, value):
    monkeypatch.setenv(env, value)
    with pytest.raises(CollectorError, match="MD08_F2D3_ISOLATED_FIXTURE_REQUIRED"):
        make_transport(tmp_path)


@pytest.mark.parametrize("overrides", [
    {"key": "KR:000000"},
    {"window": CalendarWindow(WINDOW.start, WINDOW.start+timedelta(days=100))},
    {"window": CalendarWindow(WINDOW.end, WINDOW.start)},
])
def test_window_guard(tmp_path, isolated_env, overrides):
    with pytest.raises(CollectorError, match="MD08_F2D3_WINDOW_INVALID"):
        make_transport(tmp_path, **overrides)


@pytest.mark.parametrize("change", [
    {"method": "POST"},
    {"path": "/other"},
    {"params": {**BOUND.params, "FID_ORG_ADJ_PRC": "0"}},
    {"headers": {**HEADERS, "authorization": "Bearer real-token"}},
    {"body": {}},
])
def test_request_denied_before_adapter(tmp_path, isolated_env, change):
    transport = make_transport(tmp_path)
    transport._adapter = Mock()
    kwargs = dict(method="GET", path=BOUND.path, headers=HEADERS, params=BOUND.params)
    kwargs.update(change)
    with pytest.raises(CollectorError, match="MD08_F2D3_REQUEST_DENIED"):
        transport(**kwargs)
    transport._adapter.assert_not_called()


def test_exact_request_only_once(tmp_path, isolated_env):
    transport = make_transport(tmp_path)
    transport._adapter = Mock(return_value={"rt_cd": "0"})
    transport.assert_window("KR:005930", WINDOW)
    assert transport("GET", BOUND.path, HEADERS, params=BOUND.params) == {"rt_cd": "0"}
    with pytest.raises(CollectorError, match="MD08_F2D3_REQUEST_DENIED"):
        transport("GET", BOUND.path, HEADERS, params=BOUND.params)
    assert transport._adapter.call_count == 1


def test_expired_deadline(tmp_path, isolated_env):
    with pytest.raises(CollectorError, match="MD08_F2D3_DEADLINE"):
        make_transport(tmp_path, deadline=time.monotonic()-1)


def test_wrong_current_window(tmp_path, isolated_env):
    transport = make_transport(tmp_path)
    with pytest.raises(CollectorError, match="MD08_F2D3_WINDOW_INVALID"):
        transport.assert_window("US:AAPL", WINDOW)


@pytest.mark.parametrize("host,query", [("127.0.0.1", {}), ("/other", {}), ("/fixture", {"host": "/other"})])
def test_wrong_db_socket_denied_without_connect(isolated_env, host, query):
    from sqlalchemy.engine import URL
    engine = create_engine(URL.create("postgresql+psycopg", username="folio_md08_writer",
                                      host=host, port=5432, database="folio_md08_c2_ci", query=query))
    try:
        with Session(engine) as session:
            with pytest.raises(PriceBarStorageError, match="MD08_F2D3_DB_SOCKET_REQUIRED"):
                require_ci_restricted_session(session, socket_directory=Path("/fixture"))
    finally:
        engine.dispose()
