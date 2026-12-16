# MD08C5-F4C2 — 부분 실행 및 복구 재장애 경계

## 기준 / 범위

- main `6453a764830db6f921ce8329794a5e2b58a50efe` (PR #100 squash).
- PR #100 CI #574 (49752220553): 8/8 jobs PASS, 실제 Supervisor
  SIGKILL 및 독립 복구 각 2/2, 부정 검사 2/2, 복구 전후 신규
  실행 차단 4/4. CI #570 실패와 R1 ACK 개선 이력은 보존.
- 기존 F4C1/F4B2/F4B1 및 F3B2-R6 판정/운영 코드 변경 없음.
  신규 disposable hosted-CI script와 workflow step만 추가한다.
  운영 recovery CLI 또는 운영 Pending 해제 권한으로 사용하지 않는다.
- F4C1의 정확한 config/pin/identity/registry/fixture 인프라 재사용.
  F4C1 config의 before_commit 값은 기존 validator를 재사용하기
  위한 고정값이며, 신규 사례에서 worker가 실제 실행되는 것은 아니다.
  별도 F4C2 CI flag 및 정확한 mode record 필수.

## 실제 Supervisor 초기 장애

1. partial_credential: 기존 Watchdog이 Pending을 fsync한 뒤,
   정확한 scope 발급 의도를 별도 기록한다. 기존 fixture의 실제
   PostgreSQL scope INSERT 및 Writer LOGIN/PASSWORD 발급이
   완료됐음을 독립 조회한다. Worker secret 파일 생성, relay 시작,
   Docker Create 이전에 정지. actual Supervisor process SIGKILL.
   발급된 login/password 및 scope가 존재하나 전달된 secret과
   session/worker는 없는 부분 provisioning 상태다. SQL statement
   도중의 전원 장애 또는 최초 scope INSERT만 성공한 상태는 아님.
2. create_without_id: 기존 actual Watchdog/relay/provisioning을
   사용해 Docker Create가 성공한 뒤, 기존 CID journal의
   _write_once 호출 직전에 정지. CID 응답을 별도 파일에 저장하지
   않는다. 실제 Supervisor SIGKILL, 실제 Docker created 상태 및
   StartedAt=zero 확인. Docker start/GET/DB commit은 없음.
3. 두 사례 모두 발급 전 intent, 실제 발급 scope(만료 포함), baseline
   data, DB pin, progress/debit hash 및 resource journal을
   별도 stage digest와 ACK로 결합한다. Pending/intent 및 private
   inode guard 유지. 추가 데이터 row 0, window 0, HTTP intent NONE,
   기존 합성 debit 1개 그대로. 원래 승인되지 않은 HTTP 없음.

## 독립 복구 및 멱등성

- 별도 Python process와 실제 global registry flock 사용. 기존
  pending, intent, stage ACK, issuance journal, exact DB endpoint,
  role flags/connlimit, scope/expiry, zero sessions, baseline data,
  resource identity 및 progress/debit 상태 일치가 전제다.
- CID 미확정은 성공한 full-ID census의 정확히 한 run label 및
  전체 oneshot 목록 일치, 기존 image/name/labels/mount/security
  policy, created/StartedAt=zero로만 식별한다. 다른 container나
  running/exited worker가 있으면 HOLD. partial_credential에서는
  성공한 양쪽 census 0건이어야 한다.
- exact recovery plan을 fsync한 뒤 credential을 NOLOGIN/PASSWORD
  NULL로 fence한다. 제거 의도를 plan digest에 결합해 먼저 기록한
  뒤 created CID만 rm(강제 종료 아님). 성공한 census로 부재 확인.
  recovery 자체 SIGKILL은 실제 remove 성공 후, scope 삭제와
  receipt 기록 전에 주입한다. 다음 독립 process는 기록된 제거
  의도 및 성공한 census를 통해 이미 제거된 CID를 재삭제하지 않는다.
- 이후 exact job/attempt scope 삭제 의도, resource 제거 의도와
  순서/identity 검사. 기존 file identity 외 삭제 금지, scope/파일
  누락은 해당 단계가 이미 명시적으로 허용된 경우에만 수용.
  socket/secret/CA 및 directory 제거, fsync, zero session/credential,
  data/progress/debit/pending 불변 확인 후 receipt 작성.
- 완성된 receipt가 있는 상태에서 다시 복구 실행: 전체 plan,
  step intent, census, DB 및 파일 부재를 재검증하고 기존 receipt를
  덮어쓰지 않는다. 복구 전/중단 후/완료 후 새 run ID 실행은
  기존 UNRESOLVED_RUN 차단 확인. 복구 단계 자체는 launch authority
  아님. partial credential은 전달되지 않은 비밀번호를 보존하거나
  출력하지 않고 NOLOGIN/PASSWORD NULL로 회수한다.
- 부정 검사: 실제 issuance record의 bytes 변경 → stage hash
  불일치로 HOLD. 원래 bytes 복원 전 worker/credential/scope/pending
  불변 및 recovery plan 미생성 확인.

## 명시적 승인 및 Pending 해제 경계

- 이 두 테스트는 worker 미실행과 데이터/진행 불변이 입증된
  disposable 사례에만 해당한다. started marker 존재, 미해결
  commit/progress 상태, mismatch 또는 잔류 리소스에서는 해제 금지.
- 별도의 fixture approver process(테스트 parent)가
  decision=ABANDON_UNSTARTED_NO_RECOLLECT, exact run_id,
  pending SHA256, recovery receipt SHA256를 가진 write-once
  0600 approval record를 생성한다. 실제 사용자 승인 인증 또는
  운영 권한 체계를 의미하지 않는다.
- approval 없음 / receipt hash 불일치 / started marker 존재 시
  HOLD. matching approval로 재호출 시에도 flock, receipt, step
  intent, pending identity/hash, stage, actual DB/census/credential/
  scope/file 검증을 반복한다. 별도 abandonment intent fsync 이후
  기존 _clear_verified_pending 사용, release result 기록.
  release는 Collector를 호출하거나 수집을 승인하지 않는다.
- 이 CI fixture 이외의 운영 Pending 해제, started-run 데이터
  정정/재개 권한, release 도중 crash(특히 unlink 이후 result
  fsync 이전) 복구, 실제 daemon 정지/재시작 및 전원 장애는
  미검증/HOLD다. 기존 운영 activation gate는 변경되지 않는다.
  synthetic registry의 pending 해제 후 임의의 신규 승인 판단을
  production authorization으로 확장하지 않는다.

## 신규 성공 마커

- F4C2_REAL_SUPERVISOR_SIGKILL=partial_credential / create_without_id
- F4C2_HOLD=F4C2_JOURNAL_MISMATCH
- F4C2_REAL_RECOVERY_SIGKILL=after_remove
- F4C2_RECOVERY_COMPLETE=partial_credential / create_without_id
- F4C2_IDEMPOTENT_RECOVERY=YES
- F4C1_FRESH_RUN_BLOCKED=YES
- F4C2_HOLD=F4C2_APPROVAL_REQUIRED
- F4C2_HOLD=F4C2_APPROVAL_MISMATCH
- F4C2_HOLD=F4C2_UNEXPECTED_EXECUTION_RECORD
- F4C2_EXPLICIT_ABANDON_RELEASE=YES
- FOLIOSENTRY_MD08C5F4C2_PARTIAL_CREDENTIAL_PASS
- FOLIOSENTRY_MD08C5F4C2_CREATE_WITHOUT_ID_PASS
- FOLIOSENTRY_MD08C5F4C2_ISOLATED_PARTIAL_RECOVERY_PASS

## 현재 판정

신규 실제 Docker/PG17/프로세스 통합 CI 미확인. 기존 F4C1 정상
복구 시나리오를 신규 script에서 반복하지 않고, 필수 회귀 CI는
유지한다. 각 disposable DB/ACL inverse, network/image tag/
container/scratch cleanup은 기존 F4B1 helper를 재사용한다.
Crash를 VERIFIED_TERMINAL_RESET으로 재분류하지 않는다.
Cursor, 운영 DB/HBA/TLS, 운영 backup, 실제 KIS, 배포 및
MD08 activation 없음. MiniPC 실제 검증 및 별도 운영 승인 전
Pilot OFF 유지.
