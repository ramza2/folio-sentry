"""MD08C4-A: path contracts, RO generation, observation writer, linked refresh."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import os
from pathlib import Path
import textwrap

import pytest

from app.md08_md06_observation import (
    Md06RealtimeScheduleProvider,
    read_md06_host_observation_file,
    read_md06_schedule_config,
    synthetic_quiet_facts,
)
from app.md08_md06_observation_writer import (
    BACKUP_IMMINENT_HORIZON,
    BACKUP_SERVICE,
    BACKUP_TIMER,
    HOST_OBSERVATION_FILENAME,
    SERVICE_UNITS,
    TIMER_UNITS,
    ObservationWriterError,
    backup_blocks_md08,
    invalidate_observation_file,
    observe_backup_guard,
    observe_unit_pair,
    parse_next_elapse_value,
    parse_systemctl_show,
    write_observation_from_systemctl,
)
from app.md08_md06_ops_refresh import (
    OPS_LINK_FILENAME,
    OpsRefreshError,
    read_ops_link,
    refresh_projection_and_observation,
)
from app.md08_md06_ro_projection import (
    ALLOWED_NAMES,
    GENERATION_NAME,
    Md06RoProjectionError,
    invalidate_projection_generation,
    list_projection_filenames,
    publish_md06_ro_projection,
    read_projection_generation,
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
MON = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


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


def _seed_source(source: Path, *, recorded_at: datetime = QUIET) -> None:
    _write_json(source / "md06-schedule.json", _schedule_payload())
    _write_json(source / "md06-last-KR.json", _status_payload("KR", recorded_at=recorded_at))
    _write_json(source / "md06-last-US.json", _status_payload("US", recorded_at=recorded_at))


def test_path_contracts_host_and_container_layout(tmp_path: Path):
    home = _private_dir(tmp_path / "home")
    layout = host_layout(home)
    assert layout.kis_shared == home / ".local/state/folio-sentry/kis-shared"
    assert layout.md06_ro == home / ".local/state/folio-sentry/md06-ro-projection"
    assert layout.md08_progress == home / ".local/state/folio-sentry/md08-progress"
    assert layout.kis_appkey == home / ".config/folio-sentry/kis_appkey"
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


def test_ro_projection_full_generation(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    state_parent = _private_dir(tmp_path / "state")
    projection = state_parent / "md06-ro-projection"
    _seed_source(source)
    _write_json(source / "kis_appkey", {"no": "secret"})
    result = publish_md06_ro_projection(
        source_config_dir=source,
        projection_dir=projection,
        lock_root=lock,
        now=QUIET,
    )
    assert set(result.published) == ALLOWED_NAMES
    assert result.skipped_missing == ()
    assert list_projection_filenames(projection) == tuple(sorted(ALLOWED_NAMES))
    assert "kis_appkey" not in {p.name for p in projection.iterdir()}
    gen = read_projection_generation(projection, now=QUIET)
    assert gen.generation_id == result.generation_id
    assert gen.fresh is True
    assert read_md06_schedule_config(projection)["enabled"] is True


def test_ro_projection_missing_file_fail_closed(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "md06-ro"
    _write_json(source / "md06-schedule.json", _schedule_payload())
    _write_json(source / "md06-last-KR.json", _status_payload("KR", recorded_at=QUIET))
    # US missing → fail before/without usable generation.
    with pytest.raises(Md06RoProjectionError, match="MD08_C4A_SOURCE_FILE_MISSING"):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            lock_root=lock,
            now=QUIET,
        )
    assert not (projection / GENERATION_NAME).exists()


def test_ro_projection_rejects_symlink(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    projection_parent = _private_dir(tmp_path / "state")
    projection = projection_parent / "md06-ro-projection"
    _seed_source(source)
    (source / "md06-last-KR.json").unlink()
    (source / "md06-last-KR.json").symlink_to("/tmp/nope")
    with pytest.raises(Md06RoProjectionError, match="SYMLINK"):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            now=QUIET,
        )


def test_ro_projection_same_as_lock_rejected(tmp_path: Path):
    shared = _private_dir(tmp_path / "shared")
    _seed_source(shared)
    # Path-before-mutate: alias/nest check runs before split-roots code.
    with pytest.raises(
        Md06RoProjectionError,
        match="MD08_C4A_PATH_ALIAS_OR_NESTED|MD08_C4A_SPLIT_ROOTS_REQUIRED",
    ):
        publish_md06_ro_projection(
            source_config_dir=shared,
            projection_dir=shared,
            lock_root=shared,
            now=QUIET,
        )


def test_ro_projection_source_equals_dest_rejected(tmp_path: Path):
    shared = _private_dir(tmp_path / "shared")
    lock = _private_dir(tmp_path / "lock")
    _seed_source(shared)
    with pytest.raises(Md06RoProjectionError, match="MD08_C4A_PATH_ALIAS_OR_NESTED"):
        publish_md06_ro_projection(
            source_config_dir=shared,
            projection_dir=shared,
            lock_root=lock,
            now=QUIET,
        )


def test_ro_projection_nested_paths_rejected(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    _seed_source(source)
    nested = source / "nested-ro"
    with pytest.raises(Md06RoProjectionError, match="MD08_C4A_PATH_ALIAS_OR_NESTED"):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=nested,
            lock_root=lock,
            now=QUIET,
        )


def test_ro_projection_symlink_alias_rejected(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    state = _private_dir(tmp_path / "state")
    _seed_source(source)
    alias = state / "ro-alias"
    alias.symlink_to(source)
    with pytest.raises(Md06RoProjectionError, match="PATH_SYMLINK|PATH_ALIAS"):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=alias,
            lock_root=lock,
            now=QUIET,
        )


def test_ro_projection_foreign_file_fail_closed_no_delete(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    _seed_source(source)
    publish_md06_ro_projection(
        source_config_dir=source,
        projection_dir=projection,
        lock_root=lock,
        now=QUIET,
    )
    foreign = projection / "unexpected.txt"
    foreign.write_text("foreign", encoding="utf-8")
    os.chmod(foreign, 0o600)
    source_schedule = (source / "md06-schedule.json").read_bytes()
    source_mtime = (source / "md06-schedule.json").stat().st_mtime_ns
    with pytest.raises(Md06RoProjectionError, match="MD08_C4A_FOREIGN_FILE"):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            lock_root=lock,
            now=QUIET + timedelta(seconds=1),
        )
    assert foreign.exists()
    assert foreign.read_text(encoding="utf-8") == "foreign"
    assert (source / "md06-schedule.json").read_bytes() == source_schedule
    assert (source / "md06-schedule.json").stat().st_mtime_ns == source_mtime
    assert not (projection / GENERATION_NAME).exists()
    with pytest.raises(Md06RoProjectionError, match="FOREIGN_FILE"):
        read_projection_generation(projection, now=QUIET + timedelta(seconds=1))


def test_ro_projection_source_change_during_read(tmp_path: Path, monkeypatch):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    _seed_source(source)
    calls = {"n": 0}
    import app.md08_md06_ro_projection as mod

    real = mod._read_validated

    def flaky(path: Path, *, name: str):
        calls["n"] += 1
        raw = real(path, name=name)
        # After first full pass (3 reads), mutate source before confirm pass.
        if calls["n"] == 3:
            _write_json(
                source / "md06-schedule.json",
                _schedule_payload(enabled=False),
            )
        return raw

    monkeypatch.setattr(mod, "_read_validated", flaky)
    with pytest.raises(Md06RoProjectionError, match="SOURCE_CHANGED"):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            lock_root=lock,
            now=QUIET,
        )
    assert not (projection / GENERATION_NAME).exists()


def test_ro_projection_stale_generation_removed_on_failure(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    _seed_source(source)
    first = publish_md06_ro_projection(
        source_config_dir=source,
        projection_dir=projection,
        lock_root=lock,
        now=QUIET,
    )
    assert (projection / GENERATION_NAME).exists()
    # Break source and republish → generation invalidated.
    (source / "md06-last-US.json").unlink()
    with pytest.raises(Md06RoProjectionError):
        publish_md06_ro_projection(
            source_config_dir=source,
            projection_dir=projection,
            lock_root=lock,
            now=QUIET + timedelta(seconds=1),
        )
    assert not (projection / GENERATION_NAME).exists()
    # Old payload files may remain but cannot pass generation validation.
    with pytest.raises(Md06RoProjectionError, match="GENERATION_MISSING"):
        read_projection_generation(projection, now=QUIET)
    assert first.generation_id


def test_provider_split_roots_requires_generation(tmp_path: Path):
    lock = _private_dir(tmp_path / "kis-shared")
    schedule = _private_dir(tmp_path / "md06-ro")
    source = _private_dir(tmp_path / "config")
    _seed_source(source, recorded_at=QUIET)
    publish_md06_ro_projection(
        source_config_dir=source,
        projection_dir=schedule,
        lock_root=lock,
        now=QUIET,
    )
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


def test_provider_uses_same_generation_payloads(tmp_path: Path, monkeypatch):
    """Validated generation payloads must be used; disk schedule re-read forbidden."""
    lock = _private_dir(tmp_path / "kis-shared")
    schedule = _private_dir(tmp_path / "md06-ro")
    source = _private_dir(tmp_path / "config")
    _seed_source(source, recorded_at=QUIET)
    result = publish_md06_ro_projection(
        source_config_dir=source,
        projection_dir=schedule,
        lock_root=lock,
        now=QUIET,
    )
    gen = read_projection_generation(schedule, now=QUIET)
    assert gen.payloads["md06-schedule.json"]
    assert set(gen.payloads) == ALLOWED_NAMES
    assert gen.generation_id == result.generation_id

    import app.md08_md06_observation as obs_mod

    def boom(*_a, **_k):
        raise AssertionError("post-validation disk re-read is forbidden")

    monkeypatch.setattr(obs_mod, "read_md06_schedule_config", boom)
    monkeypatch.setattr(obs_mod, "read_md06_last_status", boom)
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


def test_provider_split_roots_without_generation_unclear(tmp_path: Path):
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
    assert kr.schedule_clarity == "UNCLEAR"
    assert us.schedule_clarity == "UNCLEAR"


def test_provider_does_not_invent_next_fire(tmp_path: Path):
    from app.md08_md06_observation import SystemdTimerFacts

    md06 = _private_dir(tmp_path / "one")
    _write_json(md06 / "md06-schedule.json", _schedule_payload())
    _write_json(md06 / "md06-last-KR.json", _status_payload("KR", recorded_at=QUIET))
    _write_json(md06 / "md06-last-US.json", _status_payload("US", recorded_at=QUIET))

    def facts():
        return (
            SystemdTimerFacts(
                market="KR",
                timer_active=True,
                service_active=False,
                next_fire_at=None,  # missing real next-fire
                unit_file_state="enabled",
                observed_at=QUIET,
                clarity="KNOWN",
            ),
            SystemdTimerFacts(
                market="US",
                timer_active=False,
                service_active=False,
                next_fire_at=None,
                unit_file_state="disabled",
                observed_at=QUIET,
                clarity="KNOWN",
            ),
        )

    provider = Md06RealtimeScheduleProvider(
        md06,
        timer_facts=facts,
        active_target_counts=lambda: (0, 0),
        now=lambda: QUIET,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "UNCLEAR"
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


def _usec(dt: datetime | None) -> str:
    if dt is None:
        return "0"
    return str(int(dt.timestamp() * 1_000_000))


def _human(dt: datetime, zone: str) -> str:
    local = dt.astimezone(ZoneInfo(zone))
    # Match systemctl-style weekday prefix.
    return local.strftime("%a %Y-%m-%d %H:%M:%S ") + (
        "KST" if zone == "Asia/Seoul" else "EST"
    )


def _fake_show_factory(
    *,
    now: datetime,
    kr_next: datetime | None,
    us_next: datetime | None,
    backup_service_active: bool = False,
    backup_next: datetime | None = None,
    kr_timer_state: str = "active",
    kr_unit_file: str = "enabled",
    kr_use_human: bool = False,
    omit_kr_id: bool = False,
    kr_next_raw: str | None = None,
) -> dict[str, dict[str, str]]:
    def timer_props(name: str, active: str, unit_file: str, nxt: datetime | None, *, human: bool, omit_id: bool, raw: str | None):
        props = {
            "Id": name,
            "ActiveState": active,
            "SubState": "waiting",
            "UnitFileState": unit_file,
            "NextElapseUSecRealtime": "" if human else (_usec(nxt) if raw is None else raw),
            "NextElapseRealtime": (
                (raw if raw is not None else (_human(nxt, "Asia/Seoul" if "kr" in name else "America/New_York") if nxt else "n/a"))
                if human or raw is not None and not raw.isdigit()
                else ("n/a" if nxt is None else _human(nxt, "Asia/Seoul" if "kr" in name else "America/New_York"))
            ),
        }
        if omit_id:
            del props["Id"]
        return props

    table = {
        TIMER_UNITS["KR"]: timer_props(
            TIMER_UNITS["KR"], kr_timer_state, kr_unit_file, kr_next,
            human=kr_use_human, omit_id=omit_kr_id, raw=kr_next_raw,
        ),
        TIMER_UNITS["US"]: {
            "Id": TIMER_UNITS["US"],
            "ActiveState": "active",
            "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": _usec(us_next),
            "NextElapseRealtime": _human(us_next, "America/New_York") if us_next else "n/a",
        },
        SERVICE_UNITS["KR"]: {
            "Id": SERVICE_UNITS["KR"],
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
            "NextElapseRealtime": "n/a",
        },
        SERVICE_UNITS["US"]: {
            "Id": SERVICE_UNITS["US"],
            "ActiveState": "inactive",
            "SubState": "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
            "NextElapseRealtime": "n/a",
        },
        BACKUP_TIMER: {
            "Id": BACKUP_TIMER,
            "ActiveState": "active",
            "SubState": "waiting",
            "UnitFileState": "enabled",
            "NextElapseUSecRealtime": _usec(backup_next) if backup_next else _usec(
                now + timedelta(hours=12)
            ),
            "NextElapseRealtime": "n/a",
        },
        BACKUP_SERVICE: {
            "Id": BACKUP_SERVICE,
            "ActiveState": "active" if backup_service_active else "inactive",
            "SubState": "running" if backup_service_active else "dead",
            "UnitFileState": "static",
            "NextElapseUSecRealtime": "0",
            "NextElapseRealtime": "n/a",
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
        NextElapseRealtime=Tue 2026-12-01 07:00:00 KST
        """
    )
    props = parse_systemctl_show(text)
    assert props["NextElapseRealtime"].endswith("KST")


def test_parse_next_elapse_human_and_na():
    now = MON
    human = "Tue 2026-12-01 07:00:00 KST"
    fire = parse_next_elapse_value(human, now=now)
    assert fire == datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    assert parse_next_elapse_value("n/a", now=now) is None
    assert parse_next_elapse_value("", now=now) is None
    with pytest.raises(ObservationWriterError):
        parse_next_elapse_value("not-a-time", now=now)


def test_observation_writer_human_timestamp(tmp_path: Path):
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(
        now=now, kr_next=kr_next, us_next=us_next, kr_use_human=True,
    )
    # Force usec empty so human path is used.
    table[TIMER_UNITS["KR"]]["NextElapseUSecRealtime"] = ""
    table[TIMER_UNITS["KR"]]["NextElapseRealtime"] = "Tue 2026-12-01 07:00:00 KST"
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    result = write_observation_from_systemctl(
        kis, show=show, now=now, validate_fire=True,
    )
    assert result.kr.clarity == "KNOWN"
    assert result.us.clarity == "KNOWN"
    kr, us = read_md06_host_observation_file(result.path, now=now)
    assert kr.next_fire_at == kr_next
    assert us.next_fire_at == us_next


def test_observation_writer_enabled_missing_next_unclear(tmp_path: Path):
    now = MON
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=None, us_next=us_next)
    table[TIMER_UNITS["KR"]]["NextElapseUSecRealtime"] = "0"
    table[TIMER_UNITS["KR"]]["NextElapseRealtime"] = "n/a"
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    result = write_observation_from_systemctl(
        kis, show=show, now=now, validate_fire=True,
    )
    assert result.kr.clarity == "UNCLEAR"
    assert result.kr.next_fire_at is None


def test_observation_writer_missing_id_unclear(tmp_path: Path):
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(
        now=now, kr_next=kr_next, us_next=us_next, omit_kr_id=True,
    )
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    facts = observe_unit_pair("KR", show=show, now=now, validate_fire=True)
    assert facts.clarity == "UNCLEAR"


def test_observation_writer_weekend_invalid_next_unclear(tmp_path: Path):
    now = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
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


def test_observation_writer_backup_running_blocks(tmp_path: Path):
    now = MON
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


def test_observation_writer_backup_imminent_blocks(tmp_path: Path):
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    imminent = now + BACKUP_IMMINENT_HORIZON - timedelta(seconds=30)
    table = _fake_show_factory(
        now=now, kr_next=kr_next, us_next=us_next, backup_next=imminent,
    )
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    backup = observe_backup_guard(show=show, now=now)
    assert backup.imminent is True
    assert backup_blocks_md08(backup) is True
    result = write_observation_from_systemctl(
        kis, show=show, now=now, validate_fire=True,
    )
    assert result.backup_priority_blocked is True
    assert result.kr.clarity == "UNCLEAR"


def test_observation_writer_backup_unknown_blocks(tmp_path: Path):
    now = MON

    def show(unit: str):
        raise ObservationWriterError("MD08_C4A_SYSTEMCTL_FAILED")

    backup = observe_backup_guard(show=show, now=now)
    assert backup.clarity == "UNCLEAR"
    assert backup_blocks_md08(backup) is True


def test_observation_writer_unknown_active_state_unclear(tmp_path: Path):
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)
    table[TIMER_UNITS["KR"]]["ActiveState"] = "weird-state"
    table[TIMER_UNITS["KR"]]["SubState"] = "waiting"
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    facts = observe_unit_pair("KR", show=show, now=now, validate_fire=True)
    assert facts.clarity == "UNCLEAR"


def test_observation_writer_unknown_substate_unclear(tmp_path: Path):
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)
    table[SERVICE_UNITS["US"]]["SubState"] = "mystery-substate"
    kis = _private_dir(tmp_path / "kis-shared")

    def show(unit: str):
        return table[unit]

    result = write_observation_from_systemctl(
        kis, show=show, now=now, validate_fire=True,
    )
    assert result.us.clarity == "UNCLEAR"


def test_linked_refresh_invalidates_obs_on_projection_failure(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    _seed_source(source)
    # Seed a prior KNOWN observation.
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)

    def show(unit: str):
        return table[unit]

    first = write_observation_from_systemctl(lock, show=show, now=now)
    assert first.kr.clarity == "KNOWN"
    assert (lock / HOST_OBSERVATION_FILENAME).exists()
    # Break source → linked refresh must remove observation.
    (source / "md06-last-US.json").unlink()
    with pytest.raises(OpsRefreshError):
        refresh_projection_and_observation(
            source_config_dir=source,
            projection_dir=projection,
            kis_shared_dir=lock,
            lock_root=lock,
            show=show,
            now=now,
        )
    assert not (lock / HOST_OBSERVATION_FILENAME).exists()
    assert not (projection / GENERATION_NAME).exists()


def test_linked_refresh_success_then_provider_known(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    _seed_source(source, recorded_at=MON)
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)

    def show(unit: str):
        return table[unit]

    linked = refresh_projection_and_observation(
        source_config_dir=source,
        projection_dir=projection,
        kis_shared_dir=lock,
        lock_root=lock,
        show=show,
        now=now,
    )
    assert linked.observation.kr.clarity == "KNOWN"
    link = read_ops_link(lock)
    assert link.projection_generation_id == linked.projection.generation_id
    assert link.observation_written_at == linked.observation.written_at
    provider = Md06RealtimeScheduleProvider(
        lock,
        schedule_directory=projection,
        require_split_roots=True,
        active_target_counts=lambda: (0, 0),
        now=lambda: now,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "KNOWN"
    assert us.schedule_clarity == "KNOWN"


def test_linked_refresh_oserror_fail_closed(tmp_path: Path, monkeypatch):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    _seed_source(source, recorded_at=MON)
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)

    def show(unit: str):
        return table[unit]

    # Seed prior KNOWN observation that must be cleared on partial failure.
    write_observation_from_systemctl(lock, show=show, now=now)
    assert (lock / HOST_OBSERVATION_FILENAME).exists()

    import app.md08_md06_ops_refresh as refresh_mod

    def boom(*_a, **_k):
        raise OSError("simulated observation write failure")

    monkeypatch.setattr(refresh_mod, "write_observation_from_systemctl", boom)
    with pytest.raises(OpsRefreshError):
        refresh_projection_and_observation(
            source_config_dir=source,
            projection_dir=projection,
            kis_shared_dir=lock,
            lock_root=lock,
            show=show,
            now=now,
        )
    assert not (lock / HOST_OBSERVATION_FILENAME).exists()
    assert not (lock / OPS_LINK_FILENAME).exists()
    assert not (projection / GENERATION_NAME).exists()


def test_provider_stale_ops_link_unclear(tmp_path: Path):
    source = _private_dir(tmp_path / "config")
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    _seed_source(source, recorded_at=MON)
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)

    def show(unit: str):
        return table[unit]

    refresh_projection_and_observation(
        source_config_dir=source,
        projection_dir=projection,
        kis_shared_dir=lock,
        lock_root=lock,
        show=show,
        now=now,
    )
    # Break generation↔observation linkage.
    (lock / OPS_LINK_FILENAME).write_text(
        json.dumps(
            {
                "schema": "MD08C4A_OPS_LINK_V1",
                "policy_version": "MD08C4A_OPS_REFRESH_V2",
                "projection_generation_id": "not-the-real-generation",
                "observation_written_at": now.isoformat(),
                "written_at": now.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    os.chmod(lock / OPS_LINK_FILENAME, 0o600)
    provider = Md06RealtimeScheduleProvider(
        lock,
        schedule_directory=projection,
        require_split_roots=True,
        active_target_counts=lambda: (0, 0),
        now=lambda: now,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "UNCLEAR"
    assert us.schedule_clarity == "UNCLEAR"


def test_stale_obs_without_generation_unclear(tmp_path: Path):
    """Prior good observation alone must not authorize when RO generation missing."""
    lock = _private_dir(tmp_path / "kis-shared")
    projection = _private_dir(tmp_path / "state") / "ro"
    projection.mkdir(parents=True, exist_ok=True)
    os.chmod(projection, 0o700)
    now = MON
    kr_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        timezone.utc
    )
    us_next = datetime(2026, 12, 1, 7, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(
        timezone.utc
    )
    table = _fake_show_factory(now=now, kr_next=kr_next, us_next=us_next)

    def show(unit: str):
        return table[unit]

    write_observation_from_systemctl(lock, show=show, now=now)
    # Manual schedule files without generation marker.
    _write_json(projection / "md06-schedule.json", _schedule_payload())
    _write_json(projection / "md06-last-KR.json", _status_payload("KR", recorded_at=now))
    _write_json(projection / "md06-last-US.json", _status_payload("US", recorded_at=now))
    provider = Md06RealtimeScheduleProvider(
        lock,
        schedule_directory=projection,
        require_split_roots=True,
        active_target_counts=lambda: (0, 0),
        now=lambda: now,
    )
    kr, us = provider()
    assert kr.schedule_clarity == "UNCLEAR"
    assert us.schedule_clarity == "UNCLEAR"


def test_compose_md08_progress_ro_only():
    root = Path(__file__).resolve().parents[2]
    blob = (root / "compose.md08.yml").read_text(encoding="utf-8")
    assert "FOLIOSENTRY_MD08_PROGRESS_DIR: /run/md08-progress" in blob
    assert "target: /run/md08-progress" in blob
    assert "read_only: true" in blob
    assert "docker.sock" not in blob
    assert "/run/md06-ro" not in blob
    assert blob.count("type: bind") == 1


def test_md06_collect_unit_templates_unchanged():
    root = Path(__file__).resolve().parents[2]
    collect = (root / "ops/systemd/foliosentry-collect@.service").read_text(
        encoding="utf-8"
    )
    assert "run-reference-collection.py" in collect
    assert "TimeoutStartSec=20min" in collect
    obs_timer = (
        root / "ops/systemd/foliosentry-md06-observation.timer"
    ).read_text(encoding="utf-8")
    assert "OnActiveSec=30s" in obs_timer
    assert "OnUnitActiveSec=30s" in obs_timer
    assert "Persistent=false" in obs_timer
    obs_service = (
        root / "ops/systemd/foliosentry-md06-observation.service"
    ).read_text(encoding="utf-8")
    assert "md06-ro-projection-publish.py" in obs_service
    assert "--with-observation" in obs_service
    assert "md06-host-observation-writer.py" not in obs_service


def test_wrapper_blocks_collect_window_until_c4b():
    root = Path(__file__).resolve().parents[2]
    text = (root / "scripts/run-md08-long-history.py").read_text(encoding="utf-8")
    assert "MD08_C4A_COLLECT_WINDOW_BLOCKED_UNTIL_C4B" in text
    assert 'CONTAINER_KIS_APPKEY = "/run/kis/appkey"' in text
    assert '"--appkey-file", CONTAINER_KIS_APPKEY' in text
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("CONTAINER_") and "=" in stripped:
            assert "/run/foliosentry/" not in stripped
            assert "/var/foliosentry/" not in stripped


def test_host_path_modules_stdlib_only():
    root = Path(__file__).resolve().parents[2]
    for rel in (
        "backend/app/md08_md06_fs_contract.py",
        "backend/app/md08_md06_ro_projection.py",
        "backend/app/md08_md06_observation_writer.py",
        "backend/app/md08_md06_ops_refresh.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        imports = [
            line for line in text.splitlines()
            if line.lstrip().startswith(("import ", "from "))
        ]
        blob = "\n".join(imports).lower()
        assert "sqlalchemy" not in blob, rel
        assert "portfolio_models" not in blob, rel
        assert "md08_md06_observation import" not in blob, rel
    writer_imports = [
        line
        for line in (root / "backend/app/md08_md06_observation_writer.py")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.lstrip().startswith(("import ", "from "))
    ]
    assert any("md08_long_history_planner" in line for line in writer_imports)


def test_live_https_activation_still_false():
    from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED

    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is False
