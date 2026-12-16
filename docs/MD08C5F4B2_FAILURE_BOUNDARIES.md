# MD08C5-F4B2 — 동적 우선권 및 Commit/Progress 실패 경계

## 기준
- main `ea35a412abf37caaa3b456dce773fa12d3dee73b` (PR #98 squash).
- CI #566 (49743088190) 8/8 PASS, 기존 Watchdog/PID1/Collector/DB
  commit/progress/intent/cleanup PASS. Raw DB STREAM_FAILED errno 104,
  VERIFIED_TERMINAL_RESET, CI_ADMISSION_ONLY=YES 유지.
- 기존 F3/F4A 실패·성공 증적 및 R6 classifier는 변경하지 않는다.
  운영 DB/HBA/TLS/backup, KIS, Cursor, 배포, 활성화 금지.

## 안전성 개선
- 실제 hosted synthetic protocol 경로에서 시작 전/후를 구분한다.
  Docker start 호출 직전에 start_attempted를 기록한다. 호출 실패도
  daemon에서 아무 작업이 없었다고 추정하지 않는다.
- 시작을 시도한 protocol run이 성공 판정을 받지 못하면 물리적
  cleanup이 성공해도 global pending을 해제하지 않는다.
  watchdog-result.json 외에 durable watchdog-reconciliation.json
  (run_id/start_attempted/cleanup_verified/reason/automatic_retry_allowed=false)
  를 남긴다. 기존 정상 결과와 verified prestart cleanup은 기존대로
  pending을 해제한다. 기존 non-protocol synthetic 경로는 변경 없다.
- Worker는 실제 제한 저장 함수 호출 직전에 동일한 bound snapshot을
  다시 읽어 freshness/priority/digest gate를 확인한다. 일치하지
  않으면 commit하지 않는다. 직접 systemd 상태를 atomic하게 확인하는
  것은 아니며, recheck와 DB commit 사이의 원자성 보증은 아니다.
- Progress 실패 주입은 정확한 bool 옵션, 별도 boundary flag,
  기존 hosted CI/TLS/FD/worker isolation 조건을 모두 요구한다.
  실제 restricted persistence의 commit 반환 이후 기존 _save 및
  _atomic_write를 사용하며, 정확한 md08-state.json os.replace에서만
  합성 EIO를 발생시킨다. 다른 파일/운영 경로 및 정상 호출에 적용하지
  않는다. 실제 장치 장애나 power loss는 아니다.

## 신규 통합 사례
F4B1 fixture의 setup, 실제 DB/relay/KIS synthetic cached-token,
Dockerfile, registry, PID1/Collector 및 exact owned cleanup 재사용.
각 시나리오는 별도 disposable cluster/registry/run-label image로
격리하며 빌드 레이어 cache를 재사용한다. 기존 F4B1 단독 우선권
probe 및 정상 commit 시나리오를 이 신규 harness에서 반복하지 않는다.
기존 필수 CI steps 유지.

1. md06_after_create: 실제 Docker create 결과의 full CID, 기존
   identity validation, Status=created, StartedAt=zero를 확인한
   이후 fixture KR service active/running으로 변경. 실제 prestart
   admission mismatch에서 차단, Worker start/HTTPS/DB relay dial/
   debit/commit 0. 자원 회수, pending 해제.
2. backup_after_create: 동일 경계에서 backup service 상태 변경.
   동일한 무실행 및 회수 증거.
3. snapshot_after_create: 실제 create 이후 scratch observation의
   유효 JSON 의미는 보존하고 bytes만 변경. 원래 bound digest
   mismatch에서 차단. 무실행 및 회수 증거.
4. snapshot_before_commit: 실제 synthetic HTTPS GET 수신 시
   debit과 INTENT_RECORDED를 확인한 뒤 scratch observation bytes
   변경. 기존 요청 완료/REQUEST_ATTEMPTED, 저장 직전 snapshot
   mismatch, 실제 DB 추가 row 0, progress advance 0. exit 1.
5. progress_replace_after_commit: 실제 HTTPS GET 1회, 기존 restricted
   persist commit 이후 atomic progress replace에 EIO 주입.
   실제 PostgreSQL 별도 관리자 session readback에서 RAW/PARTIAL/
   nonfinal row 1개 추가, 기존 seed digest 동일, progress 0,
   동일 job/attempt/window 및 REQUEST_ATTEMPTED/debit 1 유지.
   temp state file 제거, exit 1 및 기존 progress save error.

사례 4/5 모두 credential NOLOGIN/password NULL, writer/definer
sessions 0, scope 0, revoked secret login denial, socket/thread/
container cleanup을 기존 fixture에서 검증한다. Global pending 및
reconciliation record 보존, 새 run ID + 새 scratch parent로 같은
registry에 재호출 시 실제 execution 진입 전 UNRESOLVED_RUN 차단.
pending/state/ledger fingerprint 불변. 실패 run의 raw relay 결과는
정상 EOF/VERIFIED_TERMINAL_RESET으로 재분류하지 않는다.

각 사례 종료 후 해당 disposable DB에서 ACL inverse, baseline ACL,
예상 row count 및 exact owned container/network/image tag 제거를
확인한다. 테스트 임시 root의 pending은 검증 완료 뒤 fixture 폐기
범위에서만 제거된다. 운영 pending reconciliation/자동 재개를
구현하거나 허용하지 않는다.

## 성공 마커
- FOLIOSENTRY_MD08C5F4B2_MD06_AFTER_CREATE_PASS
- FOLIOSENTRY_MD08C5F4B2_BACKUP_AFTER_CREATE_PASS
- FOLIOSENTRY_MD08C5F4B2_SNAPSHOT_AFTER_CREATE_PASS
- FOLIOSENTRY_MD08C5F4B2_SNAPSHOT_BEFORE_COMMIT_PASS
- FOLIOSENTRY_MD08C5F4B2_PROGRESS_REPLACE_AFTER_COMMIT_PASS
- FOLIOSENTRY_MD08C5F4B2_ISOLATED_FAILURE_BOUNDARIES_PASS

## 현재 한계
작성 시점 신규 hosted CI 및 실제 Docker/PG 검사 미확인. 추가 guard
단위 테스트 4개 작성, 실행 결과 미확인. 실제 systemd 상태 변경/
실제 I/O 장애/전원 장애를 수행하지 않는다. CI의 고정 합성 상태/
정확한 syscall fault injection이다. F4C는 supervisor 자체 crash,
durable reconciliation authority 및 daemon 장애 복구를 별도 검증.
MiniPC 실제 환경 인수 및 운영 승인 전 Pilot OFF 유지.
