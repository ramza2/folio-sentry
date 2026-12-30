# MD08C5 F5N R4G R12-R4 세션 원본 계약

고정 실행·독립 Archive·완료·prior 재사용은 `F5N_R4G_R12_SESSION_REGISTRY_V1` 계약을 요구한다.
완료 JSON 스키마는 기존 `{purpose, run, capture_sha, production_admission}`을 유지한다.

## 강제 조건

- `session-registry.json`과 `session-manifest.json`이 없으면 신규 실행과 prior completion은 HOLD다.
- registry marker가 있는데 `session-final.json`과 독립 복사본이 모두 없으면 `verify_session_originals`는 `None`을 반환하지 않고 HOLD다.
- marker 삭제·부재와 양쪽 원본 동시 누락은 legacy fallback이 아니다.
- 활성 등록부에서 부모 예약 파일 `connect-reserve-*` 없이 직접 만든 intent로는 acquisition을 승인하지 않는다.
- 고정 경로의 publish/readback과 Archive 재감사는 handoff·ACL/peer·dynamic PID 전부에 대해 parent-reserve/intent/acquisition이 정확한 집합이어야 한다. inventory PID만 등록하고 acquisition이 일부만 있으면 HOLD다.
- socketpair `SO_PEERCRED`는 fork 전 부모 PID를 반환할 수 있다. 예약 소유자는 관리 채널의 실제 자식 PID와 `/proc` 신원으로 확인한다.

게이트 `LAB_EXECUTION_READY` / `LIVE_ENABLED` / `ENABLED` / `TRANSITION_ENABLED`는 False를 유지한다.

## D03

연속 3시나리오 성공은 아직 입증되지 않았다. 합성 fixture에서 `parent_run`은 refresh·peer review까지 진행했고, `handoff.publish`는 실제 `psycopg.Connection`이 아닌 driver double을 `R4G_R9_HANDOFF_ADMIN` 이전 `AttributeError`로 거부했다. 이 도달은 D03 PASS가 아니다.
