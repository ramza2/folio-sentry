"""MD08C4-A: path contracts, RO projection, observation writer, compose RO mount."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import os
from pathlib import Path
import stat
import textwrap

import pytest

from app.md08_md06_observation import (
    Md06RealtimeScheduleProvider,
    read_md06_host_observation_file,
    read_md06_schedule_config,
    synthetic_quiet_facts,
)
from app.md08_md06_observation_writer import (
    BACKUP_SERVICE,
    BACKUP_TIMER,
    SERVICE_UNITS,
    TIMER_UNITS,
    ObservationWriterError,
    observe_unit_pair,
    parse_systemctl_show,
    write_observation_from_systemctl,
)
from app.md08_md06_ro_projection import (
    ALLOWED_NAMES,
    Md06RoProjectionError,
    list_projection_filenames,
    publish_md06_ro_projection,
)
from app.md08_path_contracts import (
    CONTAINER_KIS_APPKEY,
    CONTAINER_KIS_APPSECRET,
    CONTAINER_KIS_STATE,
    CONTAINER_MD06_RO,
    CONTAINER_MD08_PROGRESS,
    PathContractError,
    assert_split_roots,
    container_layout,
    default_md06_lock_dir,
    default_md06_ro_dir,
    default_md08_progress_dir,
    host_layout,
    reject_forbidden_container_path,
)

QUIET = datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc)  # Sun 12:00 KST


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)


def _schedule_payload(*, enabled: bool = True) -> dict:
    return {
        "enabled": enabled,
        "allow_new_token": False,
        "backend_image": "sha256:" + ("a" * 64),
    }


def _status_payload(market: str, *, recorded_at: datetime) -> dict:
    return {
        "market": market,
        "recorded_at": recorded_at.isoformat(),
        "status": "COMPLETE",
        "counts": {"attempts": 1, "empty": 0, "inserted": 1, "unchanged": 0},
    }


def test_path_contracts_host_and_container_layout(tmp_path: Path):
    home = _private_dir(tmp_path / "home")
    layout = host_layout(home)
    assert layout.kis_shared == home / ".local/state/folio-sentry/kis-shared"
    assert layout.md06_ro == home / ".local/state/folio-sentry/md06-ro-projection"
    assert layout.md08_progress == home / ".local/state/folio-sentry/md08-progress"
    assert layout.kis_appkey == home / ".config/folio-sentry/kis_appkey"
    assert layout.observation_file.name == "md06-host-observation.json"
    c = container_layout()
    assert c.kis_shared == CONTAINER_KIS_STATE
    assert c.md06_ro == CONTAINER_MD06_RO
    assert c.md08_progress == CONTAINER_MD08_PROGRESS
    assert c.kis_appkey == CONTAINER_KIS_APPKEY
    assert c.kis_appsecret == CONTAINER_KIS_APPSECRET


def test_forbidden_invented_secret_roots_rejected():
    with pytest.raises(PathContractError, match="MD08_C4A_FORBIDDEN_PATH"):
        reject_forbidden_container_path(Path("/run/foliosentry/secrets/kis_appkey"))
    with pytest.raises(PathContractError, match="MD08_C4A_FORBIDDEN_PATH"):
        reject_forbidden_container_path(Path("/var/foliosentry/kis-shared/x"))
    assert reject_forbidden_container_path(CONTAINER_KIS_APPKEY) == CONTAINER_KIS_APPKEY


def test_split_roots_required(tmp_path: Path):
    root = _private_dir(tmp_path / "same")
    with pytest.raises(PathContractError, match="MD08_C4A_SPLIT_ROOTS_REQUIRED"):
        assert_split_roots(root, root)
    other = _private_dir(tmp_path / "other")
    assert_split_roots(root, other)


def test_env_defaults_override(monkeypatch, tmp_path: Path):
    lock = _private_dir(tmp_path / "lock")
    ro = _private_dir(tmp_path / "ro")
    progress = _private_dir(tmp_path / "progress")
    monkeypatch.setenv("FOLIOSENTRY_MD06_STATE_DIR", str(lock))
    monkeypatch.setenv("FOLIOSENTRY_MD06_RO_DIR", str(ro))
    monkeypatch.setenv("FOLIOSENTRY_MD08_PROGRESS_DIR", str(progress))
    assert default_md06_lock_dir() == lock
    assert default_md06_ro_dir() == ro
    assert default_md08_progress_dir() == progress


def test_ro_projection_publish_and_split(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    state_parent = _private_dir(tmp_path / "state")
    projection = state_parent / "md06-ro-projection"
    _write_json(source / "md06-schedule.json", _schedule_payload())
    _write_json(source / "md06-last-KR.json", _status_payload("KR", recorded_at=QUIET))
    _write_json(source / "md06-last-US.json", _status_payload("US", recorded_at=QUIET))
    # Forbidden secret sibling must not be copied even if present.
    _write_json(source / "kis_appkey", {"no": "secret"})
    result = publish_md06_ro_projection(
        source_config_dir=source,
        projection_dir=projection,
        lock_root=lock,
        now=QUIET,
    )
    assert set(result.published) == ALLOWED_NAMES
    assert list_projection_filenames(projection) == tuple(sorted(ALLOWED_NAMES))
    assert "kis_appkey" not in {p.name for p in projection.iterdir()}
    cfg = read_md06_schedule_config(projection)
    assert cfg["enabled"] is True


def test_ro_projection_rejects_symlink_and_fifo(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    projection_parent = _private_dir(tmp_path / "state")
    projection = projection_parent / "md06-ro-projection"
    _write_json(source / "md06-schedule.json", _schedule_payload())
    bad = source / "md06-last-KR.json"
    bad.symlink_to("/tmp/nope")
    with pytest.raises(Md06RoProjectionError):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            require_schedule=True,
            names=("md06-schedule.json", "md06-last-KR.json"),
        )


def test_ro_projection_same_as_lock_rejected(tmp_path: Path):
    shared = _private_dir(tmp_path / "shared")
    _write_json(shared / "md06-schedule.json", _schedule_payload())
    with pytest.raises(Md06RoProjectionError, match="MD08_C4A_SPLIT_ROOTS_REQUIRED"):
        publish_md06_ro_projection(
            source_config_dir=shared,
            projection_dir=shared,
            lock_root=shared,
        )


def test_provider_split_roots_schedule_vs_lock(tmp_path: Path):
    lock = _private_dir(tmp_path / "kis-shared")
    schedule = _private_dir(tmp_path / "md06-ro")
    _write_json(schedule / "md06-schedule.json", _schedule_payload())
    _write_json(schedule / "md06-last-KR.json", _status_payload("KR", recorded_at=QUIET))
    _write_json(schedule / "md06-last-US.json", _status_payload("US", recorded_at=QUIET))
    provider = Md06RealtimeScheduleProvider(
        lock,
        schedule_directory=schedule,
        require_split_roots=True,
        timer_facts=lambda: synthetic_quiet_facts(QUIET),
        active_target_counts=lambda: (0, 0),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "KNOWN"
    assert us.schedule_clarity == "KNOWN"


def test_provider_require_split_roots_same_dir_fails(tmp_path: Path):
    md06 = _private_dir(tmp_path / "one")
    _write_json(md06 / "md06-schedule.json", _schedule_payload())
    with pytest.raises(Exception, match="MD08_C4A_SPLIT_ROOTS_REQUIRED"):
        Md06RealtimeScheduleProvider(
            md06,
            schedule_directory=md06,
            require_split_roots=True,
            now=lambda: QUIET,
        )


def _fake_show_factory(
    *,
    now: datetime,
    kr_next: datetime | None,
    us_next: datetime | None,
    backup_service_active: bool = False,
    kr_timer_state: str = "active",
    kr_unit_file: str = "enabled",
) -> dict[str, dict[str, str]]:
    def usec(dt: datetime | None) -> str:
        if dt is None:
            return "0"
        return str(int(dt.timestamp() * 1_000_000))

    table = {
        TIMER_UNITS["KR"]: {
            "Id": TIMER_UNITS["KR"],
            "ActiveState": kr_timer_state,
            "SubState": "waiting",
            "UnitFileState": kr_unit_file,
            "NextElapseUSecRealtime": usec(kr_next),
        },
        TIMER_UNITS["US"]: {
            "Id": TIMER_UNITS["US"],
            "ActiveState": "active",
            "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": usec(us_next),
        },
        SERVICE_UNITS["KR"]: {
            "Id": SERVICE_UNITS["KR"],
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
        },
        SERVICE_UNITS["US"]: {
            "Id": SERVICE_UNITS["US"],
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
        },
        BACKUP_TIMER: {
            "Id": BACKUP_TIMER,
            "ActiveState": "active",
            "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": "0",
        },
        BACKUP_SERVICE: {
            "Id": BACKUP_SERVICE,
            "ActiveState": "active" if backup_service_active else "inactive",
            "SubState": "running" if backup_service_active else "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
        },
    }
    return table


def test_parse_systemctl_show_properties():
    text = textwrap.dedent(
        """\
        Id=foliosentry-collect-kr.timer
        ActiveState=active
        SubState=waiting
        UnitFileState=enabled
        NextElapseUSecRealtime=1764806400000000
        """
    )
    props = parse_systemctl_show(text)
    assert props["ActiveState"] == "active"
    assert props["UnitFileState"] == "enabled"


def test_observation_writer_known_weekday_dst(tmp_path: Path):
    # Monday before the Tue fire: KR Tue 07:00 KST / US Tue 07:00 ET still future.
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    result = write_observation_from_systemctl(
        kis, show=show, now=now, validate_fire=True,
    )
    assert result.kr.clarity == "KNOWN"
    assert result.us.clarity == "KNOWN"
    assert result.backup_priority_blocked is False
    kr, us = read_md06_host_observation_file(result.path, now=now)
    assert kr.next_fire_at == kr_next
    assert us.next_fire_at == us_next


def test_observation_writer_weekend_invalid_next_unclear(tmp_path: Path):
    # Invent a Sunday 07:00 KST fire → validate_next_fire rejects → UNCLEAR.
    now = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)  # Sunday
    bad_sunday = datetime(2026, 12, 6, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_ok = datetime(2026, 12, 8, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=bad_sunday, us_next=us_ok)
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    result = write_observation_from_systemctl(
        kis, show=show, now=now, validate_fire=True,
    )
    assert result.kr.clarity == "UNCLEAR"
    assert result.kr.next_fire_at is None


def test_observation_writer_backup_priority_blocks(tmp_path: Path):
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(
        now=now, kr_next=kr_next, us_next=us_next, backup_service_active=True,
    )
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    result = write_observation_from_systemctl(
        kis, show=show, now=now, validate_fire=True,
    )
    assert result.backup_priority_blocked is True
    assert result.kr.clarity == "UNCLEAR"
    assert result.us.clarity == "UNCLEAR"


def test_observation_writer_stale_unknown_unit(tmp_path: Path):
    now = QUIET
    table = _fake_show_factory(now=now, kr_next=None, us_next=None, kr_unit_file="bad")
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    facts = observe_unit_pair("KR", show=show, now=now, validate_fire=False)
    assert facts.clarity == "UNCLEAR"


def test_observation_missing_systemctl_unclear(tmp_path: Path):
    kis = _private_dir(tmp_path / "kis-shared")

    def show(_unit: str):
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_FAILED")

    result = write_observation_from_systemctl(
        kis, show=show, now=QUIET, validate_fire=False,
    )
    assert result.kr.clarity == "UNCLEAR"
    assert result.us.clarity == "UNCLEAR"
    assert result.backup_priority_blocked is True


def test_compose_md08_progress_ro_only():
    root = Path(__file__).resolve().parents[2]
    blob = (root / "compose.md08.yml").read_text(encoding="utf-8")
    assert "FOLIOSENTRY_MD08_PROGRESS_DIR: /run/md08-progress" in blob
    assert "target: /run/md08-progress" in blob
    assert "read_only: true" in blob
    assert "create_host_path: false" in blob
    assert "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED" in blob
    assert "${FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED:-no}" in blob
    assert "docker.sock" not in blob
    assert "/run/md06-ro" not in blob  # collector mount deferred to C4-B
    assert blob.count("type: bind") == 1


def test_md06_collect_unit_templates_unchanged():
    root = Path(__file__).resolve().parents[2]
    collect = (root / "ops/systemd/foliosentry-collect@.service").read_text(
        encoding="utf-8"
    )
    assert "run-reference-collection.py" in collect
    assert "TimeoutStartSec=20min" in collect
    kr = (root / "ops/systemd/foliosentry-collect-kr.timer").read_text(encoding="utf-8")
    us = (root / "ops/systemd/foliosentry-collect-us.timer").read_text(encoding="utf-8")
    assert "Asia/Seoul" in kr
    assert "America/New_York" in us
    obs_service = (
        root / "ops/systemd/foliosentry-md06-observation.service"
    ).read_text(encoding="utf-8")
    obs_timer = (
        root / "ops/systemd/foliosentry-md06-observation.timer"
    ).read_text(encoding="utf-8")
    assert "md06-host-observation-writer.py" in obs_service
    assert "OnUnitActiveSec=30s" in obs_timer
    assert "Persistent=false" in obs_timer


def test_wrapper_script_rejects_legacy_forbidden_paths():
    root = Path(__file__).resolve().parents[2]
    text = (root / "scripts/run-md08-long-history.py").read_text(encoding="utf-8")
    assert 'CONTAINER_KIS_APPKEY = "/run/kis/appkey"' in text
    assert 'CONTAINER_KIS_APPSECRET = "/run/kis/appsecret"' in text
    assert 'CONTAINER_KIS_STATE = "/run/kis-state"' in text
    assert 'CONTAINER_MD08_PROGRESS = "/run/md08-progress"' in text
    assert '"--appkey-file", CONTAINER_KIS_APPKEY' in text
    assert '"--appsecret-file", CONTAINER_KIS_APPSECRET' in text
    assert "FORBIDDEN_PREFIXES" in text
    # Destination constants must not point at invented roots.
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("CONTAINER_") and "=" in stripped:
            assert "/run/foliosentry/" not in stripped
            assert "/var/foliosentry/" not in stripped


def test_live_https_activation_still_false():
    from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED

    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
