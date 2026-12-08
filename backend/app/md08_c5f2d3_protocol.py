"""F2-D3: CI-only collector protocol integration, never a live activation.

The restricted storage candidate is selected explicitly and only inside the
dedicated PostgreSQL CI fixture. No production config or connection fallback.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import ssl
import time

from app.md08_c5f2b1_kis_boundary import KisUnixHTTPSConnection
from app.md08_https_adapter import KIS_HOSTNAME, KIS_PORT, Md08KisHttpsAdapter
from app.md08_execution_safety import bind_raw_daily_request
from app.md08_long_history_collector import CollectorError, PILOT_DB_IDENTITIES
from app.md08_long_history_planner import CalendarWindow

ENV_INTEGRATION = "FOLIOSENTRY_MD08F2D3_ISOLATED_PROTOCOL_TEST"
FIXTURE_KEY = "synthetic-appkey"
FIXTURE_SECRET = "synthetic-appsecret"
FIXTURE_TOKEN = "synthetic-token-123456"


def require_fixture():
    from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
    from app.md08_c5f2c2_restricted_db import MD08_F2C2_LIVE_DB_ROLE_ACTIVATED

    if (os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST") != "yes"
            or os.environ.get(ENV_INTEGRATION) != "yes"
            or os.environ.get("FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION") != "yes"
            or os.environ.get("FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED", "").strip().lower() == "yes"
            or MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is not False
            or MD08_F2C2_LIVE_DB_ROLE_ACTIVATED is not False):
        raise CollectorError("MD08_F2D3_ISOLATED_FIXTURE_REQUIRED")


def require_time(deadline):
    if (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or deadline <= time.monotonic()):
        raise CollectorError("MD08_F2D3_DEADLINE")
    return deadline - time.monotonic()


class IsolatedWindowTlsTransport:
    """Use the existing HTTP adapter and fixed-host Unix TLS client.

    One exact RAW GET only, using synthetic credentials and verified fixture
    CA. No POST, retries, direct network fallback or arbitrary destination.
    This is a synthetic-marked transport, not a production C3 live adapter.
    """

    md08c2_synthetic_transport = True
    md08c2_cancellable = True

    def __init__(self, *, directory: Path, key: str, window: CalendarWindow,
                 deadline: float, context: ssl.SSLContext):
        require_fixture()
        require_time(deadline)
        identity = PILOT_DB_IDENTITIES.get(key)
        if identity is None or type(window) is not CalendarWindow or not 1 <= window.inclusive_days <= 100:
            raise CollectorError("MD08_F2D3_WINDOW_INVALID")
        self._bound = bind_raw_daily_request(key=key, exchange_mic=identity.exchange_mic, window=window)
        self._deadline = deadline
        self._directory = directory
        self._attempted = False

        def factory(host, port, *, timeout):
            if host != KIS_HOSTNAME or port != KIS_PORT:
                raise CollectorError("MD08_F2D3_ENDPOINT_INVALID")
            require_time(self._deadline)
            return KisUnixHTTPSConnection(
                directory=directory, deadline=min(self._deadline, time.monotonic() + min(4.9, timeout)),
                context=context,
            )

        self._adapter = Md08KisHttpsAdapter(
            connection_factory=factory, outbound_enabled=True,
            overall_timeout=min(10.0, require_time(deadline)),
        )

    @property
    def directory(self):
        return self._directory

    @property
    def deadline(self):
        return self._deadline

    def assert_window(self, key, window):
        require_fixture()
        require_time(self._deadline)
        if self._attempted or key != self._bound.key or window != self._bound.window:
            raise CollectorError("MD08_F2D3_WINDOW_INVALID")

    def cancel_in_flight(self):
        self._adapter.cancel_in_flight()

    def __call__(self, method, path, headers, params=None, body=None):
        require_fixture()
        require_time(self._deadline)
        expected_headers = {
            "authorization": "Bearer " + FIXTURE_TOKEN,
            "appkey": FIXTURE_KEY, "appsecret": FIXTURE_SECRET,
            "content-type": "application/json", "tr_id": self._bound.tr_id,
        }
        if (self._attempted or method != "GET" or path != self._bound.path
                or params != self._bound.params or body is not None
                or dict(headers) != expected_headers):
            raise CollectorError("MD08_F2D3_REQUEST_DENIED")
        self._attempted = True
        result = self._adapter(method, path, headers, params=params)
        require_time(self._deadline)
        return result
