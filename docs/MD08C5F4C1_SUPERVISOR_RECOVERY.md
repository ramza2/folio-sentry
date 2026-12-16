# MD08C5-F4C1 — 실제 Supervisor SIGKILL 및 독립 복구 후보

## 기준 및 검증 범위
- main `9ecd8bde3bd5d59fca408e6f3a2d036682ec418e` (PR #99 squash).
- PR #99 CI #568 (49745314348) 8/8 PASS. F4B2 실패 경계 5/5,
  재실행 차단 2/2, Credential/리소스 회수 PASS. F4B1/R6
  VERIFIED_TERMINAL_RESET 및 기존 실패 이력은 그대로 유지.
- F4C1은 disposable hosted-CI recovery authority 후보이다.
  운영 recovery CLI, daemon 재시작, 실제 systemd/전원 장애 및
  운영 Pending 승인/해제 절차로 사용하지 않는다.

## 실행 구조
- 기존 F4B1 disposable DB, 이미지, ACL, 실제 watchdog/PID1/sealed FD,
  합성 KIS HTTPS 및 기존 DB TLS relay를 재사용. 기존 정상 시나리오와
  F4A/F4B2 fault를 신규 harness에서 반복하지 않는다.
- 기존 hosted CI guard 외 별도 F4C1 flag 및 정확한 crash phase
  before_commit/after_commit만 허용, F4B2 progress fault 동시 사용 금지.
  Worker에 별도 mount, 운영 DB 권한, 실제 KIS 연결을 추가하지 않는다.
- Supervisor는 실제 독립 Python process. 기존 registry flock 및
  pending, create intent, container ID fsync를 유지.
  추가 private resource journal은 exact scope/job/attempt/day,
  baseline synthetic data hash, DB endpoint pin, relay dir 및
  5개 socket/secret/CA 파일 inode를 기록한다. secret 값은 기록하지 않는다.
- before_commit: 기존 restricted persistence 함수가 실제 INSERT와
  nested transaction을 마쳤으나 외부 transaction commit 전 정지.
  독립 admin readback에 신규 row 미노출, 해당 backend의 실제 price_bar
  RowExclusiveLock 확인 후 SIGKILL한다.
- after_commit: 기존 persistence의 실제 commit 반환 이후 progress
  advance 전 정지. admin readback에서 정확한 신규 row를 확인한다.
- 두 지점은 동일 job/attempt, REQUEST_ATTEMPTED, debit 1회 및
  progress 0. Worker는 crash boundary file/dir fsync 이후 fixed marker를
  출력하고 bounded sleep, 절대 해당 지점 이후 commit/advance하지 않는다.
  실제 Watchdog PID만 SIGKILL하고 wait RC -9 및 남아 있는 실행 중
  Docker Worker, 기존 Pending SHA256을 확인한다. Worker 자체를 먼저
  종료시키거나 supervisor exception으로 대체하지 않는다.

## 독립 복구
새 Python process는 private fixture config와 실제 durable Pending,
intent, container ID, resource journal, Worker marker를 읽는다.
Supervisor의 in-memory fixture 객체나 새 Worker 실행에 의존하지 않는다.
1. 기존 registry flock 획득. exact run/revision/image/scratch/name,
   successful full-ID census, 기존 Docker identity/policy/mount 검사,
   pinned disposable DB endpoint/label/identity 검사. unknown/mismatch
   상태에서는 mutation 금지.
2. exact scope row와 job/attempt/window/target/role, observed
   backend PID + backend_start + client address, 실제 row/data 증거와
   socket/secret directory/file identities 대조.
3. 모든 preflight를 통과한 후 NOLOGIN/PASSWORD NULL, exact worker
   CID 재검증 및 제거, 성공한 residual list 검사, exact residual
   backend termination(필요 시), 세션/Scope 0, revoked old secret
   인증 거부. 원래 attach client가 더 이상 live 상태가 아닌지 확인.
4. 검증된 inode의 socket/secret/CA 파일만 제거. 새로운 데이터,
   기존 progress/debit 및 pending hash는 불변. Commit 전은 실제
   미커밋 row rollback, Commit 후는 row 1개 보존/Progress 0을 검증.
5. private fsync recovery receipt에 물리적 정리 완료와 데이터 상태,
   automatic_retry_allowed=false, NOT_CLASSIFIED_CRASH 기록.
   기존 pending은 지우지 않는다. 복구 전후 새 run ID/새 scratch
   parent의 재호출은 실제 실행 진입 전 UNRESOLVED_RUN으로 거부.
   receipt를 운영 재개 승인으로 해석하지 않는다.

## 부정 검사
before_commit scenario의 실제 Supervisor SIGKILL 이후에만 수행.
- private nonexistent Unix socket으로 실제 Docker daemon 연결 실패
  유도. 실제 Docker daemon은 중지/변경하지 않는다.
- 정확한 disposable worker의 이름만 변경하여 실제 inspect identity
  mismatch 유도. probe-only recovery는 예상과 달리 preflight를
  통과하더라도 mutation을 수행하지 않는다. 검사 이후 해당 worker의
  원래 이름만 복원.
- 양쪽 모두 worker/role/scope/resource identities 및 pending/progress/
  debit hash 불변, 성공 receipt 없음. 이후 별도 정상 recovery 호출.
- actual daemon outage, unknown create-before-ID journal, partial
  credential provisioning, recovery 도중의 두 번째 crash 및 운영
  reconciliation authority는 F4C1 범위를 넘는 후속 검증 사항이다.
  recovery deadline은 bounded CLI/SQL 호출 및 외부 process timeout
  기반이며 daemon 장애 상태의 hard cleanup 보증이 아니다.

## 성공 마커
- F4C1_REAL_SUPERVISOR_SIGKILL=before_commit/after_commit
- F4C1_HOLD=F4C1_DOCKER_ACCESS_HOLD
- F4C1_HOLD=F4C1_WORKER_IDENTITY_HOLD
- FOLIOSENTRY_MD08C5F4C1_NEGATIVE_RECOVERY_GUARDS_PASS
- F4C1_INDEPENDENT_RECOVERY_COMPLETE=before_commit/after_commit
- F4C1_FRESH_RUN_BLOCKED=YES (각 phase 복구 전/후)
- FOLIOSENTRY_MD08C5F4C1_BEFORE_COMMIT_PASS
- FOLIOSENTRY_MD08C5F4C1_AFTER_COMMIT_PASS
- FOLIOSENTRY_MD08C5F4C1_ISOLATED_SUPERVISOR_RECOVERY_PASS

## 제한 및 정리
작성 시점 신규 CI/통합검사 및 신규 guard tests 실행 미확인.
기존 ACL inverse, disposable DB/network/tag cleanup은 F4B1 helper
재사용. Pending은 검증 후 전체 disposable fixture 폐기 시에만
제거되며 실제 운영 pending 해제 방법이 아니다. Crash는 R6의
정상 종료 evidence로 재분류하지 않는다. 운영 DB/HBA/TLS 변경,
신규 운영 backup, 실제 KIS, Cursor, 배포 및 MD08 활성화 없음.
MiniPC 실제 환경 검증 및 별도 운영 승인 전 Pilot OFF 유지.


## R1 — CI #570 장애 경계 확인 방식 보완

- CI #570 (49750544734), auth-db-migration job 153260694887
  step 24 FAIL: F4C1_DURABLE_BOUNDARY_UNPROVEN (line 413).
  다른 6개 검사 job 성공, auth-db-migration 및 CI gate 실패.
  기존 실패 증적 보존. 의도한 supervisor SIGKILL 및 독립
  recovery 검증에는 도달하지 못했다(실패 cleanup과 구별).
- 원인: 기존 run_isolated_worker는 stdout을 수집하고,
  PID1 entrypoint는 worker 종료 후 result.stdout을 출력한다.
  실행 중 docker logs에 child의 post-fsync marker가 즉시
  나타날 것을 가정한 신규 F4C1 검증기의 오류다.
  기존 PID1 출력 계약을 수정하거나 timeout을 완화하지 않는다.
- 기존 crash boundary record의 _write_once가 file fsync 및
  directory fsync를 마친 뒤에만 별도 private
  f4c1-crash-boundary-ready.json을 write-once 방식으로 생성.
  phase 및 실제 boundary file의 SHA256을 포함한다. 첫 write
  실패 시 ACK 생성 금지. 단순 file existence를 증거로 사용하지
  않는다. ACK가 아직 없거나 불완전하면 기존 bounded wait 내
  조회만 반복하며 worker 재실행/재접속은 하지 않는다.
- 관측 프로세스와 독립 recovery 모두 exact ACK + boundary
  phase/digest/identity를 대조한다. 실제 transaction lock,
  DB row visibility, running container, pending, exact CID,
  role/scope/session/credential 및 cleanup 검사는 그대로 유지.
  ACK는 기존 file/directory fsync 완료 증거이며 전원 손실
  내구성을 별도로 증명하는 검사는 아니다.
- 신규 단위 테스트 2개: marker digest 및 0600/write-once,
  marker write/fsync 실패 시 ACK 미생성. 작성 시점 실행 미확인.
- 신규 CI에서 F4C1_DURABLE_BOUNDARY_ACK=before_commit /
  after_commit 및 기존 실제 SIGKILL/recovery marker가 모두
  확인되어야 PASS. 기존 R6 분류, 운영 HOLD 및 Pilot OFF 유지.
