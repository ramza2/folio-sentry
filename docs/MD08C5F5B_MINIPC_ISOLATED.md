# MD08C5-F5B — MiniPC 합성 격리 인수검사 도구

## 기준과 판정

- 개발 기준: main `061078ac573cfcb78d35a10f15cf190d7314a090`, PR #101
  squash, main Hosted CI #577 SUCCESS (run 49760545615).
- 사용자 제출 2026-12-18 F5A-R1 읽기 전용 PASS: 운영 Git
  `b7cc604858cf3bbff35167f1a553be01a1399e83`, Backend 고정 이미지,
  Owner UI ON / 실행 flag OFF, 실제 HTTPS hard gate false, progress RO,
  기존 백업 checksum PASS(복원 미실행). 기존 F5A HOLD 및 F3/F4 이력 유지.
- F4C2 역사적 script blob `438ac07f93198b5081fc6ed5af429a5403c09448`
  및 base ancestry를 검사한다. F4C2의 never-started 판정, recovery intent
  순서, receipt-bound abandonment record를 **순수 함수**로 추출해 기존
  F4C2와 공유한다. 기존 Hosted CI-only guard 및 fault cases는 유지한다.
  운영 모듈/activation gate 변경, RUNNER_ENVIRONMENT 위조, CI guard 해제 없음.
- F5B는 MiniPC Docker/PG17/격리 경계의 **별도 좁은 합성 rehearsal**이다.
  실제 전체 F4C2 Supervisor/Collector/TLS 경로를 MiniPC에서 다시 실행하는
  도구가 아니다. Hosted CI 이력은 재사용하되 실 MiniPC 검증과 구분한다.

## 실행 경계

PR 병합 및 실제 실행은 별도 승인이다. 개발 PR만으로 실행하지 않는다.
사용자가 승인한 정확한 후보 SHA를 운영 경로와 분리한
`/home/ramza/folio-sentry-f5b-<unique>` 전용 깨끗한 checkout/worktree에서만
실행한다. 운영 checkout 변경 금지. default는 읽기 전용이다.

```bash
# 별도 승인된 후보 checkout으로 이동한 후 (SHA는 별도 확정)
python3 -I -B backend/scripts/md08f5b_minipc_isolated.py \
  --candidate-sha REVIEWED_FULL_SHA
# 실제 합성 fixture 생성은 읽기 전용 PASS 및 별도 명시 승인 이후에만:
python3 -I -B backend/scripts/md08f5b_minipc_isolated.py \
  --candidate-sha REVIEWED_FULL_SHA --approval-id APPROVAL_ID_32HEX --execute F5B_DISPOSABLE_SYNTHETIC_ONLY
```

- ramza UID, ramzaminiserver hostname, unix Docker socket, 실제 후보
  clean Git SHA 및 F4C2 과거 pin 확인. Hosted CI/Docker remote context는 DENY.
- 운영 Git, Backend/PG/Frontend unique ID/image/start/restart 및
  Backend/PG health, 다섯 플래그와 progress RO bind를 읽기 전용으로 검증.
  기존 F5A-R1 백업 PASS는 재사용하고 운영 backup 파일, DB, secret,
  KIS token/키를 열지 않는다. 운영 컨테이너 exec 없음.
- 로컬에 있는 운영 PG/Backend **이미지 ID만** 재사용(컨테이너·데이터
  미재사용). image inspect, `--pull=never`, build/pull 없음.
  PG image의 declared volume은 PGDATA만 허용, Backend volume 선언은 거부.
- Docker root/홈 2 GiB 이상 여유, MemAvailable 2 GiB 이상,
  KR/US collection 및 daily backup service inactive/dead,
  timer active/waiting, 다음 실행까지 최소 600초, 관련 pending systemd
  job 없음. 이름/상태/시각 미확인 또는 비활성 timer는 HOLD(자동 enable,
  stop, timer 변경 금지). 이는 관측 guard이지 운영 scheduler lock이 아니다.
- 서로 다른 cryptographic run label 및 unique name. 세 disposable
  container 최대: PG17(384 MiB, tmpfs PGDATA 128 MiB), Python fixture
  두 개(각 96 MiB, tmpfs 8 MiB; 하나는 never-started).
  각 0.5 CPU/64 pids, network none, no published port, no host bind,
  no Docker socket, no privileged, no restart, capped local logs.
  Python은 nonroot/read-only/cap-drop ALL. PG role/DB는 새 synthetic 전용.
  Docker create 전 intent 기록; ID/label/image/name 및 inspect policy
  일치 전 start/exec/remove 금지. 런타임 deadline 180초는 단계 admission
  기준이며 subprocess/cleanup에는 별도 bounded timeout이 적용된다.
- PG17 최종 PID1 readiness, Unix socket current DB/user, 합성 baseline,
  committed role LOGIN 및 scope, worker never-started, role NOLOGIN /
  PASSWORD NULL, zero writer sessions, exact scope delete, baseline 및
  private pending digest 유지 검사. F4C2 공유 단계 predicates 사용.
  receipt-bound 가상 abandonment record만 작성하고 pending 해제나
  재수집은 하지 않는다. Synthetic GET은 별도 network-none Python에서
  loopback HTTP 한 번과 고정값 응답만 검증; 실제 KIS GET/토큰/HTTPS 아님.
- 정리는 현재 run label의 정확한 full-ID 및 policy가 확인된 fixture만.
  prior/unknown/mismatch는 HOLD, Docker prune 및 운영 리소스 삭제 금지.
  start 또는 create timeout 시 자동 재시도 없음. 정상 시 생성 fixture,
  tmpfs, private scratch 삭제 및 전체 F5B label census 0, 운영 baseline
  불변 확인. dedicated 0700 state root만 flock용으로 유지.
  실패/중단 시 필요한 최소 private journal 보존; 이후 실행은 미검토
  journal 또는 이전 F5B container가 있으면 차단한다. SIGKILL/daemon
  outage 등에서 cleanup을 보장하지 않으므로 잔여 확인 후 별도 승인된
  복구 절차가 필요하다. 임의 삭제/재실행 금지.

## 검증과 성공 의미

오프라인: `python3 -m unittest discover -s backend/tests -p test_md08f5b_minipc_isolated.py -v`
= 공유 predicate, dry-run/실행 승인 분리, command/identity/network/mount
negative, timer/prior resource blocking, private intent, cleanup.
기존 pytest job에서 같은 테스트를 수집하며 수정된 F4C2 기존 통합 테스트는
Hosted CI 기존 단계에서 실행된다. 별도 CI-only env를 MiniPC에서 사용하지 않는다.

실제 MiniPC에서만 가능: `FOLIOSENTRY_MD08C5F5B_READONLY_PREFLIGHT_PASS`,
별도 실행 후 `FOLIOSENTRY_MD08C5F5B_MINIPC_ISOLATED_PASS`.
두 경우 모두 `PRODUCTION_ADMISSION=HOLD`, `MD08_ACTIVATION=NO`.
전자의 PASS는 container/DB/GET 시험 성공이 아니며, 후자의 PASS는 real KIS,
운영 DB ACL/TLS/HBA 변경, actual Supervisor SIGKILL/unknown CID recovery,
full Watchdog/Collector, actual backup restore, production authorization
또는 시작된 run 정합성/해제 및 전원장애 복구 인증이 아니다.
운영 변경·실제 KIS 호출·신규 토큰 발급·운영 backup 생성·Cursor 없음.
MD08 live activation과 운영 admission은 별도 HOLD.

## F5B1-R1 — 실제 타이머 이름 및 대상 서비스 매핑 (2026-12-18)

- 기준: PR #102 squash `26f264b070970e7313fe024995a1beb17cada369`,
  main CI #579 SUCCESS. 기존 F5A-R1 및 F4C2/CI PASS는 그대로 유지.
- 사용자 MiniPC F5B1 최초 검사:
  `FOLIOSENTRY_MD08C5F5B1_MINIPC_READONLY_HOLD`,
  `F5B_HOLD=OPERATING_TIMER_UNKNOWN` (receipt
  `/home/ramza/foliosentry-f5b1.bEDd15tj.log`).
  source pin/운영 사전 snapshot/운영 identity 불변/private state 불변/
  F5B container census zero/임시 checkout 제거는 PASS.
- 2026-12-18 10:48:24 KST 읽기 전용 진단: 기존 도구가 조회한
  `foliosentry-collect@KR.timer` 및 `foliosentry-collect@US.timer`는
  `LoadState=not-found`. 템플릿 인스턴스 service는 loaded/inactive/dead.
  실제 등록된 KR/US collection timer는 각각 `foliosentry-collect-kr.timer`,
  `foliosentry-collect-us.timer` (enabled); backup timer는
  loaded/active/waiting. 실제 대상 서비스와 KR/US 상태의 최종 실측은 R1에서
  확인하며 최초 HOLD를 PASS로 재분류하지 않는다.
- 저장소 `ops/systemd/` 내 timer 파일의 `Unit=` 설정과 정확히 일치하는
  고정 매핑:

  | 서비스 | 타이머 |
  |---|---|
  | `foliosentry-collect@KR.service` | `foliosentry-collect-kr.timer` |
  | `foliosentry-collect@US.service` | `foliosentry-collect-us.timer` |
  | `foliosentry-backup.service` | `foliosentry-backup.timer` |

- systemctl show 한 번에 각 unit의 명시된 속성만 읽어 Id, LoadState,
  ActiveState, SubState 및 timer Unit, NextElapseUSecRealtime을 확인.
  live Unit이 해당 service와 정확히 일치해야 한다. 누락/중복/비정상
  응답, 비활성 timer, ID 또는 대상 불일치, 조회 실패, 시간 불명,
  관련 pending job은 HOLD. 기존 오류 코드에 안전한 unit/property/
  expected/observed/고정 reason을 덧붙이며 임의 출력/비밀정보를 노출하지
  않는다.
- 실제 service 및 timer의 full 이름과 이전 legacy timer 이름의 pending
  job을 차단한다. 시작 및 최종 job 관측, 12초 전체 관측 한도, 개별
  systemctl 3초 timeout 유지. 다음 실행까지 여유 **600초 이상**을
  각 관측 및 최종 시각 기준으로 검사한다. 관측 중 600초 미만으로
  감소하면 HOLD. 시스템 스케줄러 lock이라는 의미는 아니다.
- 오프라인 집중 테스트 46/46 PASS: 기존 27개(기존 busy-service 검사
  의도 유지) + 신규 19개(타이머 정의 일치, 실제 명칭, 정확히 600초,
  599초, 최종 여유시간, pending/legacy job, target/Id/누락/중복/오류,
  안전한 HOLD 출력, 12초 관측 한도). 실제 MiniPC 재검증 미실행,
  신규 Hosted CI는 별도 확인. 운영 unit 파일/DB/이미지/설정/기존 증적
  변경 없음. 실제 fixture, KIS, token, MD08 활성화, Cursor 없음.
  R1 읽기 전용 검증 및 F5B2 실제 실행에는 각각 별도 승인 필요.

## F5B2-R2 — 실패 구간 증적 및 읽기 전용 Docker 호환성 (2026-12-18)

- 기준: PR #103 squash `4e752565fe8135f2d39acc30fab7b0a6437b09ab`,
  main CI #581 SUCCESS. 사용자 F5B2의 실제 격리 결과는 HOLD
  (`F5B_HOLD=COMMAND_FAILED`), 격리 컨테이너 잔여 0, Docker 볼륨/네트워크/
  이미지 동일, 운영 identity·타이머 안전조건·기존 증적 보존 PASS.
  F5B2-R1 읽기 전용 진단 PASS에서 `postgres-planned.json`만 존재하고
  `pending.json` 이후 기록은 없었다. 따라서 PostgreSQL 생성/시작/준비/
  socket identity/초기 schema·baseline SQL 범위로 좁혀졌지만 원본 stderr
  미보존, 해당 run Docker events 0(부재는 실패 증명 아님), daemon journal
  미확인으로 **직접 원인은 미확정**이다. R2는 미확정 원인 자체를 수정했다고
  주장하지 않는다. 과거 저널·receipt·PASS/HOLD는 다시 쓰거나 삭제하지 않는다.
- 새 실행만 사용하는 `F5B2_R2_STAGE_V1` 진단 저널은 기존 recovery intent /
  pending / receipt 파일명·JSON·순서·digest 계약을 바꾸지 않는다.
  각 단계에 `diagnostic-NNNN.json` BEGIN/PASS/HOLD(최대 128개, 고정
  stage/sequence/run id)를 private 0600, exclusive create, 파일 및 디렉터리
  fsync로 기록한다. PostgreSQL create/start/readiness/PID1 관측, 별도
  socket identity/version, baseline schema/readback, scope/role fence,
  never-started remove, synthetic HTTP create/start/wait/verify, exact-ID
  cleanup 및 최종 운영 guard를 구분한다. BEGIN은 계획/진입 증거이지 실제
  command 성공 증거가 아니다.
- 실패한 checked command는 고정 operation, 제한된 정수 returncode(없으면
  null), 고정 heuristic error category만 기록한다. Raw argv, SQL, stdin,
  stdout/stderr, env, 비밀값, traceback은 진단 로그·저널에 쓰지 않는다.
  기존 `COMMAND_FAILED` 및 timer HOLD 코드 자체는 유지한다. 단계 HOLD는
  원래 오류를 기록하고 cleanup 오류도 별도로 기록한다. 저널 I/O 실패는
  일반 단계의 추가 mutation을 차단한다. 다만 이미 만든 정확히 소유권
  확인된 fixture의 회수는 diagnostic write 오류만으로 막지 않는다.
  진단 저널 불완전 시 성공/정리 마커 금지, 최소 실패 저널 보존 및 별도
  검토. SIGKILL/전원 장애·daemon 장애 시 기록/회수를 보장하지 않는다.
- 기존 PG readiness bounded poll에서 정상 startup rejection/no response
  (pg_isready 1/2)만 기다린다. 3(잘못된 인자 등 no attempt), 기타 exec
  실패는 즉시 HOLD, checked create/start/SQL 재시도 없음.
  공식 문서: https://www.postgresql.org/docs/17/app-pg-isready.html
- 읽기 전용 Docker 호환성 gate를 full preflight 내 이미지/자원 검증 후,
  최종 timer guard 전에 추가한다. Linux에서 보수적으로 API 1.41 이상과
  client/server/minimum 협상 범위, 실제 create 옵션 20개(`create --help`만),
  advertised memory/swap/CFS period/quota/pids 제한, local log driver,
  기존 none/null/local network를 검사한다. 5개 조회 각 5초 timeout.
  이 API 하한은 프로젝트의 보수적 정책이지 Docker 공식 최소 API 주장
  또는 실제 create/start/커널 기능 검증이 아니다. 불명 또는 부족하면
  fail closed하며 값을 수정하거나 완화하지 않는다.
  참고: https://docs.docker.com/reference/cli/docker/version/ ,
  https://docs.docker.com/reference/cli/docker/container/create/ ,
  https://github.com/moby/moby/blob/master/api/types/system/info.go .
- 과거 실패 상태가 남아 있는 현재 MiniPC에서는 full preflight/execute를
  계속 차단해야 한다. 별도 `--docker-compatibility-only`는 정확한 host/
  후보 SHA/운영 identity, F5B container 잔여 0, 기존 로컬 image/volume
  policy 및 위 Docker capability만 읽기 전용 조회한다. 과거 state 파일을
  읽거나 변경·이동·회수하지 않고 flock·journal·fixture를 생성하지 않는다.
  `--execute`와 상호 배타이며 최종 운영 identity/census 재검사.
  호환성 전용 PASS는 full preflight/격리 검증/운영 admission 승인 아님.
  실제 실행 승인은 별도이고 과거 실패 상태를 우회할 수 없다.

  ```bash
  # 병합 후 별도 승인된 임시 후보 checkout에서만, 읽기 전용:
  python3 -I -B backend/scripts/md08f5b_minipc_isolated.py \
    --candidate-sha REVIEWED_FULL_SHA --docker-compatibility-only
  # 성공: FOLIOSENTRY_MD08C5F5B2_R2_DOCKER_COMPATIBILITY_READONLY_PASS
  ```

- 오프라인 집중 테스트: 기존 46개 의도/기존 검증 유지(격리 cleanup mock에
  context manager만 추가), R2 신규 37개(총 83개 PASS). 명령 오류/timeout/
  raw 비밀정보 비노출, stage 구분, journal mode·exclusive·root identity·
  상한·I/O 실패, cleanup 실패와 최초 실패 동시 보존, 정상 readiness와
  exec failure 분리, 실제 create argv/호환성 flag 집합 일치, 보존된 상태의
  full preflight 차단 및 read-only mode 분리, API/flag/리소스/driver/network
  negative를 모의 실행으로 검증했다. 실제 MiniPC/Docker/PG 격리 재실행,
  운영 변경, KIS, token, MD08 activation, Cursor 없음. 600초 조건, 기존
  일정 매핑 및 F4C2 역사 pin, 운영 admission HOLD 유지.

## F5B2-R4 — 검토 증적 승인 체계 (실행 없음)

- 목적: 기존 실패 저널·PASS/HOLD 증적을 **변경·삭제하지 않고** 보존한 채,
  명시적으로 승인된 신규 격리 인수검사를 정확히 1회만 허용하는 계약.
  이 단계의 코드/테스트만 추가하며 **실제 격리 재실행은 하지 않는다**.
- 보조 모듈 `backend/scripts/md08f5b_approval_contract.py`:
  실패 증적 트리 SHA-256 digest, write-once issued/consumed 기록,
  flock 하 원자적 소비, 종료 시 검토 항목 재검증. Docker/KIS/운영 DB 접근 없음.
- 상태 분리: 과거 실패 저널은 STATE 하위 기존 경로 유지.
  `approval-registry/` 아래의 `issued/`, `spent/`, `consumed/`는 승인 전용.
  신규 실행 디렉터리(`f5b-*`)는 기존과 같이 STATE 아래 mkdtemp이며
  검토 digest에는 소비 시점 스냅샷만 포함(신규 run은 재검증 대상에서 제외).
- 승인 레코드(`F5B2_R4_APPROVAL_V1`) 필수 필드: 고유 `approval_id`(32 hex),
  `candidate_sha`, `reviewed_evidence_digest`, `expires_at_utc`(UTC `Z`),
  `scope=SYNTHETIC_ISOLATED_ONLY`, `automatic_retry_allowed=false`.
- 소비(`F5B2_R4_CONSUMED_V1`)는 기존 STATE flock 아래에서 **mkdtemp/Docker
  변경 전에** O_EXCL+fsync로 기록. 실패·중단·프로세스 종료 후에도 재사용
  금지. 쓰기 실패 시 Docker 진입 금지.
- 미검토 증적, digest 불일치/변조/추가/누락, 심볼릭 링크, 레지스트리
  알 수 없는 항목, 잔여 F5B 컨테이너는 HOLD. 전체 디렉터리 비우기나
  증적 무시 우회 없음. `--execute` 경로에도 동일 게이트 적용.
- 읽기 전용 preflight·`--docker-compatibility-only`·
  `--print-evidence-digest`는 승인 소비/상태 생성/Docker 변경 없음.
  readonly에 `--approval-id`를 붙이면 `APPROVAL_BYPASS_FORBIDDEN`.
- 신규 실행 종료 시 검토했던 증적 항목을 재해시해 무결성 확인.
  자동 재시도 없음. 600초 타이머·Docker 호환성·운영 identity·리소스/
  network none·단계 진단·소유권 기반 정리 계약을 유지·완화하지 않음.

```bash
# 읽기 전용: 보존 증적 digest만 출력 (소비/Docker 없음)
python3 -I -B backend/scripts/md08f5b_minipc_isolated.py \
  --candidate-sha REVIEWED_FULL_SHA --print-evidence-digest

# 별도 승인·issued 기록 배치 후에만 (이 PR에서는 실행하지 않음):
python3 -I -B backend/scripts/md08f5b_minipc_isolated.py \
  --candidate-sha REVIEWED_FULL_SHA \
  --approval-id APPROVAL_ID_32HEX \
  --execute F5B_DISPOSABLE_SYNTHETIC_ONLY
```

- 오프라인 집중 테스트: 기존 83개 유지 + R4 부정 11개(총 94).
  승인 누락/만료/커밋 불일치, 증적 변조·추가·누락, 재사용·동시 소비,
  소비 후 중단, 소비 기록 쓰기 실패, 미검토 저널·잔여 fixture,
  execute 우회 차단, readonly 무변경, 600초 회귀, 신규 실패 시 기존
  증적 보존. mock/임시 파일만 사용. MiniPC 실격리·운영 변경·KIS·token·
  MD08 activation·기존 실패 저널 접근/변경 없음.

## F5B2-R4-R1 — 승인 우회 및 증적 유실 차단

- D01. 모든 실행에 승인 ID가 필요하다. R3에서 검증한 원본
  `f5b-d_il51tm/postgres-planned.json`의 경로, 모드, SHA-256을 고정한다.
  원본이 누락되거나 바뀌면 새 digest로 승인해도 HOLD한다.
- D02. 소비 후 두 번째 사전검사 직후와 실행 진입 전, 각 Docker create
  직전에 원본과 전체 승인 증적을 재검증한다. 이번에 만든 실행 폴더만
  제외한다. 정리 실패 시에도 잠금 해제 전 다시 확인한다.
- D03·D04. 발급 시에만 새 레지스트리를 초기화한다. 소비 시 먼저
  spent에 발급·소비 레코드의 SHA-256을 배타적으로 기록하고 파일과
  디렉터리를 동기화한 뒤 consumed를 기록한다. 부분 기록, 하위 폴더 유실,
  다른 승인 ID의 손상, 두 기록의 불일치도 HOLD한다. 기존 2폴더 형식은
  자동 변환하거나 복구하지 않는다. 기록을 삭제하거나 재발급하지 말고
  별도 검토한다. 두 기록을 모두 과거 상태로 복원하는 경우의 탐지는
  로컬 레지스트리만으로 보장할 수 없다.
- D05. digest 조회도 호스트와 후보 Git 검증을 통과해야 한다.
  조회는 승인 발급·소비 또는 실행 허가를 의미하지 않는다.
- 기존 94건과 추가 회귀 검사는 합성 파일·mock 기반이다. 600초 조건,
  운영 차단, 최초 COMMAND_FAILED 원인 미확정 및 모든 기존 판정은 유지한다.

### F5B2-R6-R3 격리 컨테이너 로그 설정

- PostgreSQL, 시작 금지 worker, 합성 HTTP 모두 `local` 드라이버에
  `max-size=1m`, `max-file=1`, `compress=false`를 명시한다.
  Docker 29.6.2의 local 기본 압축은 단일 파일 설정과 충돌한다.
  R6-R2의 두 시작 오류는 같은 분류였지만 시간대만 일치했다.
- 호환성 검사와 각 생성 직전에 설정 조합을 검증한다. 생성 후와 시작 직전
  `HostConfig.LogConfig`가 정확히 일치해야 한다. 누락, 추가 옵션, 값 변경은
  HOLD다. 로그 불일치로 중단해도 정리 시 기존 소유권과 격리 조건을 두 번
  확인하고 이번 실행의 전체 컨테이너 ID만 사용한다.
- 정적 설정 오류는 `DOCKER_LOG_POLICY_INVALID`, 실제 설정 불일치는
  `FIXTURE_LOG_CONFIG_MISMATCH`로 기록한다. 명령 실패 시 stderr에 해당
  문구가 있으면 `LOG_COMPRESSION_CONFLICT` 또는 `LOG_DRIVER_INIT_FAILED`로
  분류한다. 원문은 저장하지 않는다. 운영 데몬 설정은 변경하지 않는다.
