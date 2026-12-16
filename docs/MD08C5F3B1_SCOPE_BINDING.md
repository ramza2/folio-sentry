# MD08C5-F3B1 — 승인 범위 결합 및 유효 ACL 격리 검증

기준: PR #90 squash main 01f41c1d940d33fd4e1b22330b8634e91e8eb40d.
MD06 운영 완료 증적 유지. 운영 DB/Role/Secret/HBA 변경 없음.

## 구현
- CI 전용 CANDIDATE_SQL의 write_bar signature에 approval, job, attempt,
  window start/end 추가. 기존 무결합 signature는 새 fixture에 설치하지 않는다.
  최초 scope row lock 및 최종 insert 전 검사 모두 정확한 승인/종목/window와
  expiry를 요구한다. null/불일치/만료는 fail closed.
- 제한 collector에서 기존 durable job/attempt와 현재 계획 window를 전달.
  빈 batch도 scope 검사. 기존 lock order, nested transaction, RAW/PARTIAL,
  idempotent replay, 충돌 시 batch rollback 유지.
- writer/definer 기존 최소 grant를 유지하고 새 signature에만 EXECUTE.
  격리 fixture에서 PUBLIC routine 실행 권한 회수 및 양방향 membership,
  유효 table/column/schema/database/routine 권한 확인.
  이 회수는 폐기 가능한 CI DB 전용이며 운영 ACL 적용 정책이 아니다.
- 직접 SQL에서 다른 승인/job/attempt/window, null, 이전 signature, 회전된
  attempt, 만료/누락 scope 거부; 동일 승인 replay 및 빈 batch 거부 검증.
  MD06 conflict/resolution 및 auth 테이블 권한 denial 추가.

## 검증
기존 Hosted CI의 test_md08f2c2_restricted_db_isolated_ci.py에서 실행.
새 마커: FOLIOSENTRY_MD08F3B1_EFFECTIVE_ACL_PASS 및
FOLIOSENTRY_MD08F3B1_DIRECT_SCOPE_BINDING_PASS.
기존 F2C2/D3/D4 PostgreSQL, TLS 모의 relay, controller/progress 증적 유지.
작성 시 실제 실행 결과 미확인. CI 성공 전 PASS 주장 금지.

## 남은 경계
scope 값 일치는 caller/session authentication 자체가 아니다.
실행별 credential 수명, TLS/HBA, production effective ACL, TEMP 및
공유 PUBLIC routine 정책, 실제 Docker worker/relay integration과
deadline/crash/cleanup은 별도 검증. statement expiry는 열린 transaction의
독립적 commit 종료를 보장하지 않는다. 운영 role 설치/migration 없음.
MD08 live gate 및 MD06 정정 OFF 유지. 기존 MD06 경로 변경 없음.
