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
  --candidate-sha REVIEWED_FULL_SHA --execute F5B_DISPOSABLE_SYNTHETIC_ONLY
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
