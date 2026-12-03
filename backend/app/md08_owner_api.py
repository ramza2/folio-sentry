"""MD08D — owner-only long-history management API (default OFF).

Read (GET): capability, plan preview, progress status.
Mutate (POST): plan-create/start/pause/resume/recover/cancel — UI-ready but
server-blocked until MD08C3 live HTTPS activation. Reuses existing planner /
progress store / runtime helpers. No new KIS paths, no collect-window over HTTP,
no DB schema change, no trade signals/alerts.
"""
from __future__ import annotations

from datetime import date
import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from app.md08_collector_runtime import (
    ENV_OWNER_APPROVAL_ID,
    PILOT_SCOPE,
    PlanPreview,
    build_pilot_approval,
    preview_pilot_plan,
)
from app.md08_execution_safety import ENV_ENABLED
from app.md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
from app.md08_long_history_collector import ops_live_https_authorized
from app.md08_long_history_planner import (
    MD08C_CONTRACT,
    PLANNING_WINDOWS_ESTIMATE,
)
from app.md08_progress_store import (
    ProgressStoreError,
    StoreState,
    instrument_key,
    read_state_snapshot_readonly,
)
from app.portfolio_api import error

POLICY_VERSION = "MD08D_OWNER_MANAGEMENT_V1"
ENV_UI_ENABLED = "FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED"
ENABLED_VALUE = "yes"
PILOT_KEYS = ("KR:005930", "US:AAPL")
COMMANDS = frozenset({
    "plan-create", "start", "pause", "resume", "recover", "cancel",
})
COMMANDS_NEEDING_JOB = frozenset({
    "start", "pause", "resume", "recover", "cancel",
})
COMMANDS_NEEDING_INSTRUMENT = frozenset({"resume", "recover"})

router = APIRouter(prefix="/api/v1")


class StrictDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LongHistoryCapability(StrictDTO):
    long_history_management_enabled: bool
    collector_enabled: bool
    ops_live_https_authorized: bool
    live_https_runtime_activated: Literal[False]
    execution_allowed: Literal[False]
    pilot_scope: Literal["PILOT_1Y_005930_AAPL"]
    pilot_instruments: tuple[Literal["KR:005930"], Literal["US:AAPL"]]
    planning_window_estimate_per_instrument: Literal[4]
    block_reason: str | None
    block_reason_ko: str | None
    reference_only: Literal[True] = True
    trade_signal: None = None
    alert_allowed: Literal[False] = False
    policy_version: Literal["MD08D_OWNER_MANAGEMENT_V1"] = POLICY_VERSION


class InstrumentPlanPreview(StrictDTO):
    instrument_key: str
    window_count: int
    estimated_request_count: int


class LongHistoryPlanPreview(StrictDTO):
    approval_id: str
    scope: Literal["PILOT_1Y_005930_AAPL"]
    target_end: str
    instrument_keys: list[str]
    instruments: list[InstrumentPlanPreview]
    total_estimated_request_count: int
    planning_window_estimate_per_instrument: Literal[4]
    estimated_requests_are_planning_only: Literal[True] = True
    estimated_requests_note_ko: str
    durable_job_created: Literal[False] = False
    coverage_verified: Literal[False] = False
    history_end_proven: Literal[False] = False
    reference_only: Literal[True] = True
    trade_signal: None = None
    alert_allowed: Literal[False] = False
    policy_version: Literal["MD08D_OWNER_MANAGEMENT_V1"] = POLICY_VERSION


class InstrumentProgressDTO(StrictDTO):
    instrument_key: str
    market: str
    symbol: str
    state: str
    target_start: str
    target_end: str
    window_count: int
    windows_done: int
    next_window_index: int
    progress_ratio: str
    inserted_count: int
    unchanged_count: int
    conflict_count: int
    unverified_coverage: bool
    coverage_verified: Literal[False]
    history_end_proven: Literal[False]
    processing_complete: bool
    current_attempt_id: str
    last_pause_reason: str | None
    last_pause_reason_ko: str | None
    state_label_ko: str


class LongHistoryStatus(StrictDTO):
    has_job: bool
    progress_availability: Literal["READY", "NO_JOB"]
    job_id: str | None
    approval_id: str | None
    approval_scope: str | None
    target_depth: str | None
    state: str | None
    state_label_ko: str | None
    pause_reason: str | None
    pause_reason_ko: str | None
    processing_complete: bool
    coverage_verified: Literal[False]
    history_end_proven: Literal[False]
    progress_ratio: str | None
    instruments: list[InstrumentProgressDTO]
    execution_allowed: Literal[False]
    live_https_runtime_activated: Literal[False]
    ops_live_https_authorized: bool
    estimated_requests_are_planning_only: Literal[True] = True
    block_reason: str | None
    block_reason_ko: str | None
    reference_only: Literal[True] = True
    trade_signal: None = None
    alert_allowed: Literal[False] = False
    policy_version: Literal["MD08D_OWNER_MANAGEMENT_V1"] = POLICY_VERSION


class OwnerCommandRequest(StrictDTO):
    command: Literal[
        "plan-create", "start", "pause", "resume", "recover", "cancel",
    ]
    confirm_owner_command: Literal[True]
    approval_id: str = Field(min_length=1, max_length=128)
    job_id: str | None = None
    attempt_id: str | None = None
    instrument_key: str | None = None
    target_end: str | None = None
    reason: str | None = None


STATE_LABELS_KO: dict[str, str] = {
    "PENDING": "대기",
    "RUNNING": "실행 중",
    "PAUSED": "일시정지",
    "FAILED": "실패",
    "CANCELLED": "취소됨",
    "PROCESSING_COMPLETE": "처리 완료(커버리지 미확정)",
    "COVERAGE_UNVERIFIED_STOP": "커버리지 미확정 중단",
}
PAUSE_REASON_LABELS_KO: dict[str, str] = {
    "MD08_PAUSED": "소유자 일시정지",
    "MD08_BUDGET_RESERVATION_SHORTFALL": "요청 예산 부족으로 대기",
    "MD08_USED_AT_OR_ABOVE_SPEND_CAP": "일일 요청 상한 도달로 대기",
    "MD08_TOKEN_UNUSABLE_NEW_ISSUE_UNAPPROVED": "토큰 사용 불가·신규 발급 미승인",
    "MD08_TOKEN_NOT_READY_GAP": "토큰 재발급 간격 대기",
    "MD08_TOKEN_NOT_READY_DENIED": "토큰 준비 거부",
    "MD08_MD06_WINDOW_OPEN": "MD06 수집 창과 충돌로 대기",
    "MD08_MD06_LOCK_HELD": "MD06 잠금 점유로 대기",
    "MD08_MD06_TIMER_ACTIVE": "MD06 타이머 활성으로 대기",
    "MD08_MD06_SCHEDULE_UNCLEAR": "MD06 일정 불명확으로 대기",
    "MD08_MD06_HEADROOM_INSUFFICIENT": "MD06 여유 시간 부족으로 대기",
    "MD08_PEER_INSTRUMENT_STOPPED": "다른 파일럿 종목 중단으로 정지",
}
PROGRESS_ERROR_KO: dict[str, str] = {
    "MD08D_PROGRESS_PATH_UNCONFIGURED": "진행 상태 저장 경로가 구성되지 않았습니다.",
    "MD08D_PROGRESS_PATH_MISSING": "진행 상태 저장 폴더가 아직 없습니다.",
    "MD08D_PROGRESS_PERMISSION": "진행 상태 저장 경로 권한이 안전하지 않습니다.",
    "MD08D_PROGRESS_CORRUPT": "진행 상태 파일이 손상되었거나 검증에 실패했습니다.",
    "MD08D_PROGRESS_LOCK_BUSY": "다른 수집 작업이 진행 상태 잠금을 사용 중입니다.",
    "MD08D_PROGRESS_READ_FAILED": "진행 상태를 읽는 중 오류가 발생했습니다.",
}

BLOCK_REASON = "MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED"
BLOCK_REASON_KO = (
    "실제 장기 일봉 수집은 MD08C3 실시간 HTTPS 런타임 활성화 전이라 "
    "서버에서 차단됩니다. UI 버튼만으로는 실행되지 않습니다."
)
PLANNING_ESTIMATE_NOTE_KO = (
    "예상 요청 수는 계획상 GET 횟수 추정이며 실제 수집 coverage를 보장하지 않습니다."
)


def ui_enabled() -> bool:
    return os.environ.get(ENV_UI_ENABLED, "no").strip().lower() == ENABLED_VALUE


def collector_enabled() -> bool:
    return os.environ.get(ENV_ENABLED, "no").strip().lower() == ENABLED_VALUE


def _block_fields() -> tuple[str, str]:
    return BLOCK_REASON, BLOCK_REASON_KO


def _configured_progress_dir() -> Path | None:
    raw = os.environ.get("FOLIOSENTRY_MD08_PROGRESS_DIR", "").strip()
    if raw:
        return Path(raw)
    # Default private path used by CLI; absence is PATH_MISSING not unconfigured.
    return Path.home() / ".config" / "folio-sentry" / "md08-progress"


def _ratio(done: int, total: int) -> str:
    if total <= 0:
        return "0.000000"
    value = min(done, total) / total
    return f"{value:.6f}"


def _state_ko(state: str | None) -> str | None:
    if state is None:
        return None
    return STATE_LABELS_KO.get(state, state)


def _pause_ko(reason: str | None) -> str | None:
    if reason is None:
        return None
    return PAUSE_REASON_LABELS_KO.get(reason, reason)


def _map_progress_error(code: str) -> tuple[str, str]:
    if code in {"MD08_PROGRESS_PATH_MISSING", "MD08_C3_PROGRESS_PATH_MISSING"}:
        mapped = "MD08D_PROGRESS_PATH_MISSING"
    elif code in {
        "MD08_PROGRESS_DIR_UNSAFE",
        "MD08_PROGRESS_FILE_UNSAFE",
        "MD08_C3_PROGRESS_PERMS_INVALID",
    }:
        mapped = "MD08D_PROGRESS_PERMISSION"
    elif code == "MD08_PROGRESS_LOCK_BUSY":
        mapped = "MD08D_PROGRESS_LOCK_BUSY"
    elif code in {
        "MD08_PROGRESS_CORRUPT",
        "MD08_PROGRESS_POLICY_MISMATCH",
        "MD08_PROGRESS_APPROVAL_SCOPE_FIXED",
        "MD08_PROGRESS_PAYLOAD_TOO_LARGE",
    }:
        mapped = "MD08D_PROGRESS_CORRUPT"
    elif code == "MD08_PROGRESS_PATH_NOT_ABSOLUTE":
        mapped = "MD08D_PROGRESS_PATH_UNCONFIGURED"
    else:
        mapped = "MD08D_PROGRESS_READ_FAILED"
    return mapped, PROGRESS_ERROR_KO[mapped]


def _progress_error_response(code: str) -> JSONResponse:
    mapped, message = _map_progress_error(code)
    return error(503, mapped, message)


def _preview_payload(preview: PlanPreview) -> dict:
    instruments = []
    total = 0
    for key in sorted(preview.window_counts):
        count = int(preview.window_counts[key])
        total += count
        instruments.append({
            "instrument_key": key,
            "window_count": count,
            "estimated_request_count": count,
        })
    return {
        "approval_id": preview.approval_id,
        "scope": preview.scope,
        "target_end": preview.target_end.isoformat(),
        "instrument_keys": list(preview.instrument_keys),
        "instruments": instruments,
        "total_estimated_request_count": total,
        "planning_window_estimate_per_instrument": PLANNING_WINDOWS_ESTIMATE["1Y"],
        "estimated_requests_are_planning_only": True,
        "estimated_requests_note_ko": PLANNING_ESTIMATE_NOTE_KO,
        "durable_job_created": False,
        "coverage_verified": False,
        "history_end_proven": False,
        "reference_only": True,
        "trade_signal": None,
        "alert_allowed": False,
        "policy_version": POLICY_VERSION,
    }


def _empty_status() -> dict:
    reason, reason_ko = _block_fields()
    return {
        "has_job": False,
        "progress_availability": "NO_JOB",
        "job_id": None,
        "approval_id": None,
        "approval_scope": None,
        "target_depth": None,
        "state": None,
        "state_label_ko": None,
        "pause_reason": None,
        "pause_reason_ko": None,
        "processing_complete": False,
        "coverage_verified": False,
        "history_end_proven": False,
        "progress_ratio": None,
        "instruments": [],
        "execution_allowed": False,
        "live_https_runtime_activated": False,
        "ops_live_https_authorized": ops_live_https_authorized(),
        "estimated_requests_are_planning_only": True,
        "block_reason": reason,
        "block_reason_ko": reason_ko,
        "reference_only": True,
        "trade_signal": None,
        "alert_allowed": False,
        "policy_version": POLICY_VERSION,
    }


def _status_from_snapshot(state: StoreState) -> dict:
    job = state.job
    instruments: list[dict] = []
    total_windows = 0
    done_windows = 0
    for key in sorted(state.instruments):
        row = state.instruments[key]
        window_count = len(row.windows)
        total_windows += window_count
        done_windows += int(row.windows_done)
        instruments.append({
            "instrument_key": row.instrument_key,
            "market": row.market,
            "symbol": row.symbol,
            "state": row.state,
            "target_start": row.target_start,
            "target_end": row.target_end,
            "window_count": window_count,
            "windows_done": int(row.windows_done),
            "next_window_index": int(row.next_window_index),
            "progress_ratio": _ratio(int(row.windows_done), window_count),
            "inserted_count": int(row.inserted_count),
            "unchanged_count": int(row.unchanged_count),
            "conflict_count": int(row.conflict_count),
            "unverified_coverage": bool(row.unverified_coverage),
            "coverage_verified": False,
            "history_end_proven": False,
            "processing_complete": bool(row.processing_complete),
            "current_attempt_id": row.current_attempt_id,
            "last_pause_reason": row.last_pause_reason,
            "last_pause_reason_ko": _pause_ko(row.last_pause_reason),
            "state_label_ko": _state_ko(row.state) or row.state,
        })
    reason, reason_ko = _block_fields()
    return {
        "has_job": True,
        "progress_availability": "READY",
        "job_id": job.job_id,
        "approval_id": job.approval_id,
        "approval_scope": job.approval_scope,
        "target_depth": job.target_depth,
        "state": job.state,
        "state_label_ko": _state_ko(job.state),
        "pause_reason": job.pause_reason,
        "pause_reason_ko": _pause_ko(job.pause_reason),
        "processing_complete": bool(job.processing_complete),
        "coverage_verified": False,
        "history_end_proven": False,
        "progress_ratio": _ratio(done_windows, total_windows),
        "instruments": instruments,
        "execution_allowed": False,
        "live_https_runtime_activated": False,
        "ops_live_https_authorized": ops_live_https_authorized(),
        "estimated_requests_are_planning_only": True,
        "block_reason": reason,
        "block_reason_ko": reason_ko,
        "reference_only": True,
        "trade_signal": None,
        "alert_allowed": False,
        "policy_version": POLICY_VERSION,
    }


def _load_readonly_snapshot() -> StoreState | None | JSONResponse:
    """Return snapshot, None (no job), or JSONResponse error — never mkdir/write."""
    if "FOLIOSENTRY_MD08_PROGRESS_DIR" in os.environ and not os.environ.get(
        "FOLIOSENTRY_MD08_PROGRESS_DIR", ""
    ).strip():
        return error(
            503,
            "MD08D_PROGRESS_PATH_UNCONFIGURED",
            PROGRESS_ERROR_KO["MD08D_PROGRESS_PATH_UNCONFIGURED"],
        )
    progress_dir = _configured_progress_dir()
    if progress_dir is None:
        return error(
            503,
            "MD08D_PROGRESS_PATH_UNCONFIGURED",
            PROGRESS_ERROR_KO["MD08D_PROGRESS_PATH_UNCONFIGURED"],
        )
    try:
        return read_state_snapshot_readonly(progress_dir)
    except ProgressStoreError as exc:
        return _progress_error_response(str(exc))
    except Exception:
        return _progress_error_response("MD08_PROGRESS_READ_FAILED")


def _require_ui() -> JSONResponse | None:
    if not ui_enabled():
        return error(
            503,
            "MD08D_UI_DISABLED",
            "장기 일봉 수집 관리 화면이 아직 활성화되지 않았습니다.",
        )
    return None


def _reject_execution() -> JSONResponse:
    # Hard gate: UI disable alone is insufficient; server always refuses
    # mutating commands while live HTTPS runtime stays inactive.
    assert MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED is not True
    assert MD08C_CONTRACT.c3_live_https_runtime_activated is False
    return error(503, BLOCK_REASON, BLOCK_REASON_KO)


@router.get(
    "/market-data/long-history-capabilities",
    response_model=LongHistoryCapability,
)
def long_history_capabilities():
    reason, reason_ko = _block_fields()
    return {
        "long_history_management_enabled": ui_enabled(),
        "collector_enabled": collector_enabled(),
        "ops_live_https_authorized": ops_live_https_authorized(),
        "live_https_runtime_activated": False,
        "execution_allowed": False,
        "pilot_scope": PILOT_SCOPE,
        "pilot_instruments": PILOT_KEYS,
        "planning_window_estimate_per_instrument": PLANNING_WINDOWS_ESTIMATE["1Y"],
        "block_reason": reason,
        "block_reason_ko": reason_ko,
        "reference_only": True,
        "trade_signal": None,
        "alert_allowed": False,
        "policy_version": POLICY_VERSION,
    }


@router.get(
    "/market-data/long-history-plan",
    response_model=LongHistoryPlanPreview,
)
def long_history_plan(approval_id: str, target_end: str):
    blocked = _require_ui()
    if blocked is not None:
        return blocked
    try:
        approval = build_pilot_approval(approval_id)
        end = date.fromisoformat(target_end)
    except Exception:
        return error(
            400,
            "MD08D_PLAN_INPUT_INVALID",
            "승인 ID 또는 목표 종료일이 올바르지 않습니다.",
        )
    # Env approval (if set) must match explicit query approval — stale/mismatch fail closed.
    env_id = os.environ.get(ENV_OWNER_APPROVAL_ID, "").strip()
    if env_id and env_id != approval.approval_id:
        return error(
            409,
            "MD08D_APPROVAL_MISMATCH",
            "요청한 승인 ID가 운영 승인 ID와 일치하지 않습니다.",
        )
    try:
        preview = preview_pilot_plan(approval=approval, target_end=end)
    except Exception:
        return error(
            400,
            "MD08D_PLAN_PREVIEW_FAILED",
            "파일럿 계획 미리보기를 만들 수 없습니다.",
        )
    assert preview.durable_job_created is False
    return _preview_payload(preview)


@router.get(
    "/market-data/long-history-status",
    response_model=LongHistoryStatus,
)
def long_history_status():
    blocked = _require_ui()
    if blocked is not None:
        return blocked
    snapshot = _load_readonly_snapshot()
    if isinstance(snapshot, JSONResponse):
        return snapshot
    if snapshot is None:
        return _empty_status()
    return _status_from_snapshot(snapshot)


def _validate_mutate_against_job(
    payload: OwnerCommandRequest,
    state: StoreState | None,
) -> JSONResponse | None:
    if payload.command not in COMMANDS_NEEDING_JOB:
        return None
    if state is None:
        return error(
            409,
            "MD08D_NO_ACTIVE_JOB",
            "진행 중인 장기 수집 작업이 없습니다.",
        )
    job = state.job
    if not payload.job_id or payload.job_id != job.job_id:
        return error(
            409,
            "MD08D_STALE_JOB",
            "요청한 작업 ID가 현재 작업과 일치하지 않습니다.",
        )
    if payload.approval_id != job.approval_id:
        return error(
            409,
            "MD08D_STALE_APPROVAL",
            "요청한 승인 ID가 현재 작업과 일치하지 않습니다.",
        )
    if payload.command in COMMANDS_NEEDING_INSTRUMENT:
        key = payload.instrument_key
        if key not in state.instruments:
            return error(
                400,
                "MD08D_INSTRUMENT_INVALID",
                "파일럿 종목 키가 올바르지 않습니다.",
            )
        row = state.instruments[key]
        if not payload.attempt_id or payload.attempt_id != row.current_attempt_id:
            return error(
                409,
                "MD08D_STALE_ATTEMPT",
                "요청한 시도 ID가 현재 진행 상태와 일치하지 않습니다.",
            )
    return None


@router.post("/market-data/long-history/commands")
def long_history_command(payload: OwnerCommandRequest, request: Request):
    """Mutating owner commands — validated then always blocked pre-activation."""
    _ = request  # CSRF/Origin enforced by global middleware
    blocked = _require_ui()
    if blocked is not None:
        return blocked
    if payload.confirm_owner_command is not True:
        return error(
            400,
            "MD08D_OWNER_CONFIRM_REQUIRED",
            "소유자 명시 확인 없이는 명령을 수락하지 않습니다.",
        )
    if payload.command not in COMMANDS:
        return error(400, "MD08D_COMMAND_INVALID", "지원하지 않는 명령입니다.")

    try:
        approval = build_pilot_approval(payload.approval_id)
    except Exception:
        return error(400, "MD08D_APPROVAL_INVALID", "승인 ID가 올바르지 않습니다.")

    env_id = os.environ.get(ENV_OWNER_APPROVAL_ID, "").strip()
    if env_id and env_id != approval.approval_id:
        return error(
            409,
            "MD08D_APPROVAL_MISMATCH",
            "요청한 승인 ID가 운영 승인 ID와 일치하지 않습니다.",
        )

    if payload.command == "plan-create":
        if not payload.target_end:
            return error(
                400,
                "MD08D_TARGET_END_REQUIRED",
                "계획 생성에는 목표 종료일이 필요합니다.",
            )
        try:
            end = date.fromisoformat(payload.target_end)
            preview_pilot_plan(approval=approval, target_end=end)
        except Exception:
            return error(
                400,
                "MD08D_PLAN_INPUT_INVALID",
                "계획 생성 입력이 올바르지 않습니다.",
            )
        # Validated — still refuse durable write / execution before activation.
        return _reject_execution()

    if payload.instrument_key is not None:
        try:
            market, symbol = payload.instrument_key.split(":", 1)
            if instrument_key(market, symbol) != payload.instrument_key:
                raise ValueError("bad key")
            if payload.instrument_key not in PILOT_KEYS:
                raise ValueError("not pilot")
        except Exception:
            return error(
                400,
                "MD08D_INSTRUMENT_INVALID",
                "파일럿 종목 키가 올바르지 않습니다.",
            )

    snapshot = _load_readonly_snapshot()
    if isinstance(snapshot, JSONResponse):
        # Path/permission/corrupt/lock errors must not look like "no job".
        return snapshot
    stale = _validate_mutate_against_job(payload, snapshot)
    if stale is not None:
        return stale

    # Duplicate start while RUNNING is treated as stale/conflict before block.
    if snapshot is not None and payload.command == "start":
        if snapshot.job.state == "RUNNING":
            return error(
                409,
                "MD08D_DUPLICATE_RUN",
                "이미 실행 중인 작업이 있어 중복 시작을 거부합니다.",
            )

    return _reject_execution()
