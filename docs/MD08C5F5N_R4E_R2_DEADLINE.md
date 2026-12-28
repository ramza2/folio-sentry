# MD08C5-F5N-R4-E-R2 — 전체 기한 기반 DB-only 전환·원복 후보 엔진

## 범위와 상태

기준 PR #113 R1 HEAD `b41c5ac94f8f884862cac068c1ed6d9f87fcf522`,
main `382efaf829ced5ae21571181e1586d62c1ab5d67`. 이전 Hosted CI 1,942 PASS
및 R4-D/E/R1과 그 이전 PASS·HOLD는 재사용하며 서버에서 반복하지 않는다.
기존 R4-E-R1 문서와 증적은 보존한다.

**Draft, PRODUCTION_ADMISSION=HOLD, 후보 LIVE_ENABLED=False.**
DB-only 실제 진입점은 여전히 기존 `DB_AGGREGATE_TIME_RESERVE`로 예약 전 HOLD한다.
후보 경로는 같은 기존 one-shot 상태기계 및 원복 소유권 검증에 연결했으나
별도 실환경 검토 및 명시적 코드 변경 승인 전 이를 켤 수 없다. 환경 변수,
CLI 옵션, 다른 owner approval 또는 MD08 runtime 플래그로 우회하지 않는다.
실제 운영 DB/ACL/TLS/HBA, 인증서, Docker, KIS, 토큰, MD06 갱신, 승인 발행/소비,
격리 PG17 재실행은 수행하지 않았다.

## D01 — 시간 엔진과 SQL 세션

| 구간 | 후보 상한 | 조건 |
|---|---:|---|
| 새 linked Observation → 최종 예약 | 5초 | 실제 독립 refresh receipt 및 같은 generation |
| Forward 전체 | 25초 | 원복 25초 + 최종 5초를 차용할 수 없음 |
| 조건부 inverse 전체 | 25초 | 조기에 시작해도 미사용 forward 예산 차용 금지 |
| 최종 증적 대사·발행 | 5초 | 추가 DB 변경 금지 |
| Observation 최대 나이 | 60초 | 종전과 동일 |
| 운영 timer/MD06 pressure 여유 | 600초 | 종전과 동일, 최종 시각에서 차감 |

공통 wall/monotonic deadline은 승인 만료, Observation+60, 각 timer−600,
MD06 pressure−600 중 가장 이른 값과 결합하며 재검사에서는 단축만 한다.
실측된 전체 경로 상한이 아니라 **후보 예산**이다. 시간 부족·시계 변화·기한
초과·원복 예약 미충족은 HOLD하고 더 이상 변경하지 않는다.

전용 로컬 socket PostgreSQL 17 세션은 기존 statement 5초, lock 1초에 전용
transaction 8초 상한을 추가한다. 부모의 framed IPC도 절대 monotonic 기한을
검사한다. 세션은 전용 child 하나에 한정하고 FD/환경/출력은 분리한다.
검토된 exact SQL과 고정된 path/xid 인자만 허용하며 27/15문 프로그램의
순서, 부분 COMMIT 차단, 동일 phase 및 durable reservation을 재검증한다.
타임아웃/EOF/COMMIT 응답 유실은 성공 또는 rollback 증거가 아니다.
해당 child만 종료/회수하며 미회수 시 inverse도 차단한다. 기존 XID,
object identity, ACL catalog, HBA/TLS 소유권 및 reload generation 확인을
그대로 유지한다. 서버 측 종료 여부는 실제 독립 검토가 필요하다.
재연결/자동 forward 재시도 없음. 조건부 inverse는 한 번만 허용한다.

최종 증적의 standalone RESULT는 후보 성공이어도 HOLD/provisional이다.
별도 final-observation에 result digest·공통 시각을 결합하며 발행 후
deadline을 다시 검사하고 초과 시 late HOLD 기록을 남긴다. 커널 I/O/fsync
자체의 중단 가능성 및 프로세스 중단 직후의 durable 상태는 보장한다고
가정하지 않는다. 최종 실측/독립 판정 없이 provisional 결과를 PASS로 승격하지
않는다. 기존 예약 및 증적을 덮어쓰거나 제거하지 않는다.

## D02 — 반복 검사 비용 감소

- systemd 6개 실제 unit을 1회 show, timer 3개 시각을 1회 date 변환,
  before/after job fence 유지: 총 11 → 4개 subprocess 호출.
- 같은 시점의 Docker mount 및 postmaster identity 초기 inspect를 합쳐
  config observation당 2개 중복 inspect를 줄인다. 후단 PID/namespace,
  volume/source/RO/PGDATA, inode 및 파일 재검사는 유지한다.
- 로딩 generation/HBA 행/epoch를 한 SQL statement로 읽되 기존 digest 입력과
  순서는 그대로 유지한다. 독립 probe와 변경 직전·직후 검사는 생략하지 않는다.
- R4 과거 저널은 전체 digest와 파일/디렉터리 inode·ctime의 독립 pin을
  확인한 뒤 중간 검사에서 동일 signature와 정확한 파일 집합을 두 번 비교.
  최종 구간에서 다시 전체 digest를 검증한다. 새로운 데이터/증적을 만들거나
  원본을 이동·삭제하지 않는다.

## D03 — 독립 checker

실제 root checker는 root-controlled 후보 tree 및 connector 출처를 검증한
별도 launcher가 준비해야 한다. 고정 root 소유 UNIX socket(0660, gid 1000)과
SO_PEERCRED로 peer UID/PID를 확인하며, 최종 예약 전 동일 연결에서 두 번째
ready handshake를 수행한다. review/prearm/runtime/checker/ACL program 및
독립 timing·refresh pin이 정확히 일치해야 한다. 새로운 DB-only phase 기한
record는 checker PID와 주어진 공통 기한에 결합되어 root와 DB child 양쪽에서
검증한다. root side는 기존 one-shot attempt를 만든 후 해당 요청에 대해서만
별도 child에서 actual connector를 실행하고, 최대 5초 request 및 공통 기한
안에서 fresh backend·MD06·backup 세션/cluster/reload/probe를 확인하여
원래 root-owned receipt를 발행하는 경로를 사용한다. timeout child만 회수하며
credential/비밀은 IPC에 넣지 않는다. 독립 checker가 없는 상태에서는 예약 불가.

실제 connector/launcher 설치, root readiness 또는 승인/영수증 발행,
실제 인증 TCP 및 부정 검사/원복 시간 실측은 이번 개발 범위 밖이다.
Synthetic receipt/단순 예상시간은 production readiness를 의미하지 않는다.

## D04 — MD06 최종 handoff

기존의 별도 승인된 MD06 refresh writer를 재사용하는 절차를 전제로, 이전 및
새 linked snapshot으로부터 검토 자료만 메모리에서 구성한다. 신규
`r2-refresh.json` 및 독립 root pin은 이전/이후 projection digest,
generation **모두 변경**, 관측 시각 **엄격히 증가**, 기존 refresh receipt
digest 및 독립 source receipt를 결합한다. root와 사용자 양쪽에서 검증한다.
최종 예약 직전 실제 linked snapshot을 다시 읽고 5초 이내, 정확한 digest,
generation, observation 및 공통 55초 잔여가 모두 충족되어야 한다.
기존 MD06 lock·우선권 보존, 자동 refresh/invalidation/publication 금지.
이 코드는 MD06 writer나 별도 root review 발행 기능을 새로 제공하지 않는다.

## 집중 회귀 및 다음 필수 검증

- 신규 87/87 Python 3.12 및 3.13 PASS. 가상 clock, 합성 DB rows 및
  실제 로컬 socketpair/owned dummy subprocess로 deadline, EOF, COMMIT 모호성,
  one-shot, root protocol, pin 및 journal drift를 검사했다.
- 기존 189개 포함 총 276건: 247 PASS, 29개는 기존 로컬 ACL 도구·파일시스템
  환경 부재로 동일한 CONFIG_ACL_UNAVAILABLE 오류 목록. 수정 전후 비교 완료.
  기존 1,942 Hosted CI PASS는 이전 HEAD 증적이며 신규 CI 결과와 구분한다.
- 실제 전체 경로의 신선도와 25/25/5초 상한은 미검증이다. 특히 실제 root
  checker launch, 독립 production catalog pin, 후보 Python 배치, PG17
  transaction_timeout 동작/종료 확인, 이전/이후 MD06 실제 refresh 및 최종
  root review 배치의 end-to-end timing을 별도 승인·독립 실측해야 한다.
  5초에 전체 최종 준비가 불가능하면 안전조건 유지 상태로 HOLD한다.
- 기존 운영 DB/PGDATA/Secret, 기존 Backend/Frontend, 과거 HOLD/FAIL/백업은
  수정/삭제하지 않는다. GAP 해소를 이유로 시간조건 완화 또는 activation
  기본 OFF 변경 금지.
