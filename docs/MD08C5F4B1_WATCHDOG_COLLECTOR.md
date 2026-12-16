# MD08C5-F4B1 — 실제 Watchdog·PID1·Collector 통합 후보

## 기준 및 승인 범위

- main `a76b095c50fa67e0a75ad0981f72e62493ab0fe6` (PR #97 squash).
- F4A CI #564 (49739113054): 8/8 jobs PASS, 실제 Docker SIGKILL 및
  deadline TERM/KILL, 양쪽 exit 137, credential/session/scope/미커밋
  row 및 socket/container 정리 PASS. raw STREAM_FAILED 보존.
- F3C3-R3 CI #562 및 이전 실패 #550/#551/#555/#559 이력 유지.
  F3B2 R6 classifier/VERIFIED_TERMINAL_RESET 의미 불변.
- F4B1은 실제 기존 Watchdog/PID1/controller와 두 protocol relay
  연결, 합성 1-window commit/progress/intent 및 종료 증거 게이트.
  운영 DB/HBA/TLS/backup, 실제 KIS, Cursor, 배포, 활성화 금지.
  기존 live constants 및 운영 launcher 차단은 수정하지 않는다.

## 명시적인 CI-only 연결 경계

기존 execute_supervised_synthetic의 새 opt-in HostedProtocolFixture
인자는 정확한 타입, 실제 local Docker runner/monotonic clock,
synthetic_relays=True 및 모든 기존 TLS/합성/hosted CI flag를
요구한다. 기본 synthetic byte-probe 및 기존 CLI 경로는 유지.
Host가 기존 scratch lock/global registry flock/pending fsync,
image ID/revision/run labels 및 linked snapshot admission을
통과한 뒤에만 fixture scope/credential을 준비한다. 기존
watchdog의 create/inspect/prestart readmission/start -a/exit/group
검증과 exact CID cleanup을 사용한다. 새 bind mount는 없다:
기존 RO rprivate relay directory에 두 Unix socket과 0600 합성
secret/CA를 둔다. 기존 synthetic byte probe는 protocol 모드에서
실행하지 않는다. 실제 worker의 PID1/비root/network-none,
sealed FD 및 같은 snapshot digest, deadline/cleanup reserve를
유지한다. PID1은 이미 scope가 연결된 seeded job을 새로 만들지
않고 검증하고, 기존 run_isolated_worker로 고정 CI protocol module
을 실행한다. 이 module은 운영 CLI 또는 production activation
entrypoint가 아니다.

Worker는 기존 open_ci_tls_worker_connection으로 verify-full/
SCRAM channel binding을 수행하고, 이미 인증된 단 한 physical
connection을 StaticPool creator로 빌려 기존 Session/Collector
에 전달한다. creator 재호출은 거부. SQLAlchemy dispose(close=False)
및 기존 TLS context가 raw close를 소유. KIS는 기존
IsolatedWindowTlsTransport와 verify-full 인증서로 loopback fixture
HTTPS에만 연결. Host test process-local KIS resolve/dial만 고정
loopback fixture로 대체하며 실제 DNS/KIS 없음. DB relay는 실제
Docker inspect/pin 및 numeric dial을 유지하고 fixture project/
network 이름과 CI gate만 대체한다. 새 token issue flag는 no,
합성 cached token 한 개만 사용한다.

## 신규 검증

- 기존 actual Watchdog과 PID1의 run/exit, group exited, 동일 snapshot,
  deadline bound 및 durable intent/result/pending cleanup.
- 동일 host snapshot을 기준으로 KR service 또는 backup service가
  active로 변경된 synthetic show 응답을 실제 validate_host_admission
  에 주입하여 거부 확인. 이는 targeted admission negative probe이며
  별도 Docker create→start 중 동적 timer 변경 시험은 아니다.
  실제 정상 watchdog 경로의 반복 admission은 그대로 실행.
- 실제 TLS HTTPS GET 1회: 정확한 path/query/tr_id/SNI/인증 헤더,
  요청 차감 1회 및 pending + INTENT_RECORDED 상태 확인.
  worker의 실제 persistence 호출 직전 REQUEST_ATTEMPTED 관측.
  원래 persist 함수는 그대로 실행한다.
- 실제 제한 DB 함수 commit 후 별도 관리자 세션에서 신규 합성
  RAW/PARTIAL/nonfinal 일봉 1개 확인, 기존 합성 데이터 digest
  보존, KR 진행 1 window/inserted 1, US 0, intent NONE 및 coverage/
  history_end false. 기존 DbCommitProof는 assertion이며 별도의
  서버 readback으로만 DB commit을 검증한다.
- 정상 종료와 commit은 다른 판정. worker의 close 완료 및 libpq
  Terminate trace, 일치 backend PID/disconnect log, relay raw
  result/one attempt/no reconnect, natural zero sessions 검증.
  raw reset인 경우 두 same-fixture direct read-only close control을
  실행한다. 기존 R6 CI-only classifier를 인증/종료 증거에만
  사용하며 commit 자체는 위의 독립 server readback으로 판정.
  R6의 strict reset 조건을 하나라도 충족하지 않으면 HOLD.
  reset은 절대로 CLEAN_EOF로 변경하거나 운영 정상 종료 승인
  근거로 사용하지 않는다.
- 정확한 credential revoke 및 revoked secret denial, socket/secret
  directory 제거, 기존 watchdog exact CID cleanup/pending clear,
  기존 ACL inverse 및 신규 row 보존, disposable DB/network/
  unique image tag 및 scratch 정리. 기존 PASS의 불필요한
  crash/deadline fault scenario를 신규 harness 안에서 반복하지
  않는다. 기존 필수 CI steps는 유지.

## 성공 마커

- F4B1_PRIORITY_CHANGE_DENIED=foliosentry-collect@KR.service
- F4B1_PRIORITY_CHANGE_DENIED=foliosentry-backup.service
- MD08C4B_STATUS=F4B1_SEEDED_JOB_BOUND
- MD08C3_F4B1_REQUEST_ATTEMPTED=YES
- MD08C3_F4B1_COMMIT_ASSERTION=YES
- FOLIOSENTRY_MD08C5F4B1_COMMIT_PROGRESS_INTENT_PASS
- F4B1_RAW_DB_RELAY_RESULT=...
- F4B1_CI_TERMINAL_CLASS=...
- F4B1_CI_ADMISSION_ONLY=YES
- FOLIOSENTRY_MD08C5F4B1_TERMINAL_EVIDENCE_PASS
- FOLIOSENTRY_MD08C5F4B1_WATCHDOG_PENDING_CLEANUP_PASS
- FOLIOSENTRY_MD08C5F4B1_ISOLATED_WATCHDOG_COLLECTOR_PASS

## 현재 한계와 후속 게이트

작성 시점 신규 통합 CI 미실행. 로컬 환경 Docker/psql 없음 및
GitHub DNS 접근 불가로 로컬 checkout 및 신규 pytest 미수행.
CI에는 hosted guard 단위 테스트 및 실제 Docker 통합 step 추가.
신규 callback은 disposable fixture driver이며 운영 protocol
provisioning, 감독자 자체 crash에서 durable pending 복구, daemon
장애 중 hard deadline enforcement 보증이 아니다. Host thread
relay 및 fixture-only callback을 운영 child supervisor로 간주하지
않는다. F4B1 통합 증거 확인 후 F4B2(필요 시 정상 종료/우선권
전환 보완) 및 F4C 독립 supervisor crash/reconciliation, 실제
MiniPC 환경 인수, 운영 인증서/role/credential 별도 승인 필요.
실제 1Y Pilot OFF 유지.
