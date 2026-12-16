# MD08C5-F4A — Docker Worker / DB Relay 장애 Lifecycle 격리 후보

## 기준과 범위

- main `ef1c8f3c8e9489ab740b0682462349037a901739` (PR #96 squash).
- PR #96 CI #562: 8/8 jobs PASS; F3C3 통합 마커 5개, CHECK 8개
  migration proof 및 416개 합성 입력 조합, schema 199개 일치.
  #550/#551/#555/#559의 실패 이력을 유지한다.
- F3B2 raw stream result와 VERIFIED_TERMINAL_RESET/CI_ADMISSION_ONLY
  분류는 수정하지 않는다. SIGKILL 이후 relay EOF/reset은 정상
  libpq 종료나 transaction commit의 증거로 해석하지 않는다.
- F4를 작은 게이트로 나눈다. F4A는 독립적인 CI Supervisor의
  실제 Docker PID1 worker/DB relay/TLS/credential/cleanup fault
  proof다. 기존 production watchdog/collector/PID1 entrypoint의
  실제 통합과 정상 commit evidence, KIS synthetic relay 및
  supervisor 자체 crash 후 독립 recovery는 F4B 이후의 HOLD다.
- 운영 DB/HBA/TLS/credential/backup 변경, Cursor, 실제 KIS,
  운영 배포 및 MD08 활성화 금지. 운영 Runtime 및 migration
  파일은 수정하지 않는다.

## 격리 topology

GitHub-hosted Linux runner의 고유 internal Docker bridge와
postgres:17-alpine DB 1개, worker는 network=none. host port
publish 없음, PGDATA tmpfs. 기존 backend/Dockerfile로 테스트
이미지 1개를 생성하고 두 시나리오에서 재사용한다.
운영 이미지나 저장소의 서비스 실행 경로를 변경하지 않는다.

Host Supervisor -> 기존 PostgresFixedRelay (AF_UNIX -> numeric TCP)
-> 실제 fixture PostgreSQL TLS. Worker의 기존
open_ci_tls_worker_connection은 독립 namespace 안의 loopback
bridge를 통해 Unix socket에 접속한다. TLS 및 SCRAM channel
binding은 worker부터 PostgreSQL까지 유지된다.

기존 Relay의 CI process-local _require_live_gate와 프로젝트/
네트워크 이름만 fixture에 맞게 대체한다. live flag는 False
그대로다. 실제 Docker inspect, DbEndpointPin, health/network/
image/container/endpoint 검증, connect 전후 revalidate 및
고정 TCP peer 확인을 기존 구현으로 수행한다. 임의 upstream
factory나 fake dial은 사용하지 않는다. 실제 relay source는
fixture bridge gateway에서 확인하며 HBA hostssl /32에만 허용한다.
운영 source pin으로 재사용하지 않는다.

Worker:
- 기존 Backend 이미지의 app 코드, PID1 python fault fixture.
- non-root host UID:GID, network=none, readonly rootfs,
  cap-drop ALL, no-new-privileges, init=false, restart=no,
  1 CPU/256MiB/64 PIDs. Docker socket/host devices 없음.
- 3개 RO bind만 허용: private Unix socket directory, private
  CA/worker-secret directory, 고정 fixture entry script.
  tmpfs /tmp. 실제 Docker inspect 정책 확인.
- 실제 F3B2 TLS CA/secret/peer guard를 그대로 사용.
  실제 C1 migration revision과 제한 SQL을 재사용하되 C1 fixture
  DB identity 한 곳만 F3B2의 고정 CI DB 이름으로 변환한다.
  합성 row만 사용. 실제 SQL write_bar 호출 후 commit하지 않는다.

## 신규 fault 검사

1. Canonical private directory에서 OS flock 획득. pending intent
   파일 생성/0600/fsync 및 directory fsync. 다른 독립 OS process의
   동일 lock 획득은 RC125. 실제 worker container 1개만 존재.
2. NOLOGIN/password NULL/session 0/scope 0에서 시작.
   실행별 무작위 secret, 새 job/attempt, canonical 365일 scope의
   100일 window 및 90초 expiry. credential은 0600 파일로만
   worker에 제공하며 DB 관리자 credential은 전달하지 않는다.
3. 실행 deadline은 Docker create 이전 monotonic clock 기준
   18초, relay cleanup reserve 5초. 실제 Docker create/inspect/
   start, TLS session 및 pending write PID/monotonic 증적 확인.
   source/role/DB/backend_start 정확히 식별. 외부 관리자 세션에
   합성 신규 일봉 미노출. 자동 재접속/재실행 없음.
4. Crash: 실제 container PID1에 SIGKILL 주입, exit 137 및
   OOMKilled=false 확인. Deadline: heartbeat를 지속하는 고의
   TERM 무시 worker를 실행 제한까지 유지하고 TERM 후 0.5초
   grace, SIGKILL/exit 137 확인. 정상 생산 worker의 TERM 무시
   정책을 새로 도입하는 것이 아니다.
5. 정확한 CID/label로 worker 제거, bounded relay thread join,
   실제 single connection attempt 및 raw result 기록, socket 제거.
   Writer NOLOGIN/PASSWORD NULL, 필요 시 정확히 캡처한 PID/
   backend_start/role/DB/source/backend_type 세션만 종료.
   zero sessions 및 scope 삭제, revoked secret 인증 거부,
   uncommitted row rollback 및 기존 synthetic data 일치 확인.
6. Secret/CA 복사본과 socket directory 제거, 검증 완료 시에만
   pending clear, flock release. 실패 경로에서도 fixture fencing/
   exact resource cleanup 수행. pending은 CI fixture 안에서만
   보존되는 의도이며 production recovery journal 보증 아님.
7. 두 시나리오 완료 뒤 F3C1 명시적 REMOVE 및 baseline ACL/data
   일치, DB/worker container 및 unique network/image tag 제거.
   임시 CA/파일은 TemporaryDirectory 정리. Hosted runner build
   cache는 runner 폐기 범위이며 global prune 금지.

## 성공 마커

- F4A_CONCURRENT_PROCESS_BLOCKED=crash/deadline
- F4A_WORKER_EXIT=crash:137 / deadline:137
- F4A_RAW_RELAY_RESULT=... (raw 결과 보존, 정상 종료 판정 아님)
- FOLIOSENTRY_MD08C5F4A_CRASH_FENCE_CLEANUP_PASS
- FOLIOSENTRY_MD08C5F4A_DEADLINE_FENCE_CLEANUP_PASS
- FOLIOSENTRY_MD08C5F4A_ACL_AND_DATA_RESTORED_PASS
- FOLIOSENTRY_MD08C5F4A_ISOLATED_DOCKER_FAULT_LIFECYCLE_PASS

## 판정 및 남은 게이트

개발 후보 작성 완료; 실제 Docker/PG17 통합 CI 미수행.
F4A는 실제 Worker 강제 종료/독립 Supervisor deadline 검증
후보이지 host/daemon hard crash의 복구 증거가 아니다.
실제 production watchdog의 durable pending registry 및 기존
MD06/backup 우선권, PID1 collector job/progress/debit commit,
synthetic KIS HTTPS relay, normal terminal evidence의 결합은
F4B 이후 별도로 검증해야 한다. 기존 synthetic watchdog 검증을
다시 구현하거나 PASS로 간주하지 않는다. 실제 MiniPC의
Docker mount/UID/time namespace 및 운영 인증서/credential/relay
source 검증과 별도 활성화 승인이 필요하다. Pilot OFF 유지.
