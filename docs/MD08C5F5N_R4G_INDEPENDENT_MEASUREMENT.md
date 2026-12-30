# MD08C5-F5N-R4-G — 실제 시간 수집 및 독립 실행 증적 검토 (OFF)

## 기준과 범위

- main `3fa5cccf5c35899936c6e4641e4eca729cd34723`, PR #113 R7. 운영 Git/이미지는 별도 기준선 그대로 둔다.
- F5N-R4-F-R2 실제 준비 PASS, 31개 집중 회귀, 기존 2,226 CI / 473 집중 회귀 및 과거 PASS/HOLD를 재사용한다. R2 저널 `eb1d0c72d83f1c21d9e284116265f246c51d327e356dcef0c58d52b9c473c4be`는 최초 실행 영수증에서 확정한 기대 pin이며, **이번 개발 환경에서 MiniPC 원본을 재읽었다는 뜻이 아니다.**
- 기존 24개 복구 원본 및 별도 아카이브, F5B 삭제 로그의 역사적 attestation 의미를 변경하지 않는다. 새 저널에 기록할 때도 이전 원본을 덮어쓰지 않는다.
- R2의 old snapshot은 legacy publication clock 차이가 있었으므로 R7의 정상 before/after 전체 증적이 아니다. R2에서 현재 정합성을 회복한 세대를 이후 별도 승인된 fresh refresh의 후보 before로만 사용한다.

## 구현

1. `md08_f5n_r4g_history.review_r2()`: 고정 MiniPC 경로와 pin에 대해 NOFOLLOW/NOATIME/dirfd 기반 원본 4개 JSON·6개 archive 파일, 2개 디렉터리의 정확한 전체 metadata/bytes를 재확인한다. R2 원래 digest 직렬화, 교환 6회/원복 0회, prior six inode/bytes, current six digest, PASS와 운영 HOLD 분리를 확인한다. inode 교환의 ctime만 역사적 의도와 달라질 수 있다. 새 증적을 생성하지 않는다.
2. `md08_f5n_r4g_trace.collect()`: 별도 승인된 실행의 **수동 활성화된 수집 context**. 공유 clock 선택 시 `refresh_clock()`를 호출하고 실제 refresh의 R7 원본 before/after와 proof를 `bind_refresh()`로 결합한다. reserve 시 실제 Deadline의 55초 absolute end에서 정확한 입력 clock을 역산하고, root-pinned refresh proof/세대가 다른 경우 수집을 무효화한다. 기존 precheck/attempt/authority/SQL 경계를 변경하지 않는다.
3. 실제 `execute_once`/owned Session/limited inverse/최종 checker 종료 경계에 passive hook을 둔다. query 실패 시 cleanup **이전** 시각, 소유 세션 종료 후 phase closed, 실제 inverse budget 선택 및 최종 result/observation readback을 수집한다. 완전히 전송된 COMMIT 후 응답 미확정과 일반 timeout을 구분하며 partial COMMIT send는 어느 쪽 PASS로도 승격하지 않는다. 작업 완료가 cleanup 후라면 보수적으로 그 시간까지 포함한다. 미회수 session, late record, clock skew, 불완전 결과, 다른 refresh pin은 수집 HOLD다. 수집 실패가 운영 원복을 차단하지 않는다.
4. `review_candidates()`, `audit_records()`, `review_package()`: 세 경로(forward verified, cutoff timeout+inverse verified, COMMIT uncertain+inverse verified), 동일 실행 내 양쪽 clock, 23초 work/25초 handoff 포함, inverse 23/25초, final 5초, refresh→reserve 5초, 총 55/60초, 고유 run/refresh/receipt, 독립적으로 pin한 원본 record의 digest/authority witness/phase receipt/current generation을 검증한다. 실제로 측정한 시간이 없거나 원본이 미비하면 HOLD. 이는 **일관성 검사**이며 제공자가 실제 경로를 수행했다는 독립 검토를 대신하지 않는다. 내부 R7 schema 검증에 사용한 자료를 root timing/source pin으로 출력하거나 발행하지 않는다.
5. `md08_f5n_r4g_checker.reviewed_connections()`: 향후 별도 검토된 root checker 모듈의 `connect(deadline)`에서 호출할 adapter. 기존 계정/세션 context manager만 사용하고 새 DSN·비밀번호·자격 발행·listener 설치 기능은 없다. root 및 live gate가 우선이다. admin autocommit+RO, backend·MD06·backup별 실제 서버측 PID/start/user/source/TLS·cluster 일치와 새 세션, 3개 소유 세션 종료 및 서버 잔류 여부를 동일 절대 기한에 검증한다. root checker의 기존 bounded worker가 driver blocking을 제한한다. 원복 실패와 최초 실패의 구분, 무재시도, 서버측 강제종료 금지를 유지한다.
6. `catalog_observation()`은 별도 승인된 read-only admin에서 실제 카탈로그와 loaded generation을 전후 대조한다(기존 baseline 189행 포함). `peer_observation()`은 이미 인증된 기존 folio 서비스의 실제 PostgreSQL 인지 주소를 두 독립 연결에서 비교한다. Writer는 NOLOGIN 상태이며 기존 서비스 접속 또는 SSLRequest를 Writer 인증/잘못된 source deny로 오인하지 않는다. 설치/원복 예상 digest는 실측 pin이 아니다.

## 별도 승인 후 남은 실행 준비

이번 PR은 코드/시험만 제공한다. **운영 경로의 hard OFF, root 리뷰 pin, timing/refresh anchor, 일회성 DB 승인, MD08 운영 승인 모두 유지한다.** 기존 `apply_reviewed()`는 먼저 독립 timing pin을 요구하므로 그 경로를 최초 실측의 우회 수단으로 사용할 수 없다. 최초 세 경로 실측은 별도의 승인과 production-address/PGDATA/Secret으로부터 분리된 실제 검증 runtime/connector 마련, root 독립 관찰 및 원본 보관 절차가 필요하다. 현재 PR은 그 환경을 생성·기동하거나 hard gate를 우회하는 별도 launcher를 제공하지 않는다. 실제 측정 증적이 없다는 HOLD를 제거하지 않는다.

- 동일 출처 runtime/checker를 구축하고 tree, executable, ACL SQL, candidate history pin을 독립 검토한다.
- 실제 격리 실행은 이번 승인에서 금지. 기존 리허설과 R2 준비 소요시간을 새 R7 완전 경로 시간 pin으로 사용하지 않는다.
- 다음 승인에서 기존 서비스의 read-only 인증 접속, 실제 relay/비교 source, 독립 checker 연결 및 종료 실측을 검토한다. Writer LOGIN 및 신규 자격은 별도 MD08 승인 없이는 금지.
- 재검토된 실제 installed/inverse 카탈로그, 독립 root phase proof, 3개 실제 시간 sample, 새 coherent MD06 before/after, root 준비 경로가 모두 갖추어져야 별도 DB 전환 판단 가능. 600초 타이머, MD06 우선권, 3개 락, 기존 HBA/TLS/ACL 소유권·PGDATA·Secret 보호, 원복 공통 기한 모두 유지.
- 실제 운영 변경·격리 PG17·신규 토큰·KIS·승인 소비·MD08 활성화 없음. 자동 재시도/PR 병합 없음.

## R4-G-R1 — 실행 경계 및 증적 결합 보완 (Draft, 운영 OFF)

기준: PR #114의 G HEAD `db100783e7cd4eadbd3632df5af79c7672998d24`. 위 G 설명은 이전 단계의 역사적 기록이며 아래가 R1 변경 계약이다.

- D01: production `execute_once`의 고정 reservation/final-history 경계와 공통 실행 조정기를 분리한다. 별도 `md08_f5n_r4g_validation.run_validation()`은 production gate가 OFF인 상태에서만 접근 가능한 후보 검증 계약이다. 다른 mnt/net/pid/user namespace, loopback-only, capability 0/NoNewPrivs, 고정 전용 PG socket, 금지 운영 경로 부재, 읽기 전용 root-pinned runtime/provider, fresh 외부 timer receipt(남은 600초), 기존 root 전용 lock, 실행별 no-replace reservation 및 bounded worker를 요구한다. 소유 lab을 받은 뒤 precheck가 실패해도 close/residue 검증하며, 미확정 reservation은 자동 재실행하지 않는다. 전체 worker 및 parent readback에 60초 상한을 적용한다. 이 API는 생산 승인, DB timing anchor, production root review를 발행하지 않는다. **실제 PG17 provider(`validation_adapter.py`), 격리 namespace/runtime의 신뢰 가능한 설치, 독립 기존 monitor의 IPC 및 root 독립 관찰/봉인 절차는 별도 검토·구현/배치가 필요하다.** 추상 provider 계약과 모의 시험은 물리 검증 완료나 운영 DB 경로의 실측 증거가 아니다.
- D02: 독립 root 소유(0700/0600) archive의 전체 항목 및 metadata/bytes를 안정적으로 읽고 별도 기대 digest와 일치시킨다. `capture.json`, `fault.json`, 전체 inventory, phase request/attempt/root proof/witness, config ownership intent/receipt, reload dispatch, ACL intent/ready/commit/inverse, post-ACL catalog request/attempt/receipt 및 final readback을 한 실행에 결합한다. `late` 기록이 존재하거나 원본 누락·시간 변조·다른 generation/lock/COMMIT dispatch이면 HOLD. 완전한 COMMIT frame이 전송된 때만 uncertainty 후보로 분류하며 일부 전송은 증거가 아니다. 원본 보관 시 root 실제 출처를 독립 검토해야 하며, archive 자기 서명이나 선택된 subset으로 승격하지 않는다. 이 코드에서는 archive를 생성/변경하지 않는다.
- D03: 연결 context가 열리는 즉시 driver backend PID를 추적하고, 실제 PG identity·peer 확인 실패 시도 정리 대상에 남긴다. 전부 별도 close하고 실제 PG에서 해당 PID 잔류를 확인한다. admin 종료 후에는 별도 검토된 선재 read-only 동일 cluster monitor로 admin PID 부재를 확인하며 더미 boolean이나 이번 실행에서 열린 monitor는 거부한다. 최초 오류 및 정리 오류는 분리된 HOLD로 보고하고 강제 종료·재시도는 금지한다. monitor와 worker/connector 연결의 현장 준비는 아직 없다.
- D04: 실제 root phase handler가 pinned admin/service/monitor 경로로 backend·MD06·backup과 relay/비교 기존 계정 세션을 검증하며 loaded generation과 동일한 PG 인지 주소를 묶는다. 기존 계정 접속으로 Writer 인증·잘못된 source 거부 PASS를 만들지 않는다. ACL COMMIT 이후와 제한적 역전환 이후 실제 독립 카탈로그 readback을 동일 phase channel의 별도 1회 요청으로 검증한다. 원본 proof, ACL ownership, wall/monotonic deadline, root receipt를 일치시켜야 한다. 실제 설치/접속·독립 production catalog pin·세 가지 실측은 미수행으로 HOLD다.

기존 531개 회귀 및 PASS/HOLD 이력은 유지한다. 안전조건 25+25+5, refresh 5초, 60초 total 및 timer 600초, MD06 우선권과 기존 운영 경로 hard gates를 유지한다. 새 시험은 모의 파일/세션/오류 주입만 사용한다. 실제 격리·운영 변경, 승인·토큰 발급/소비, KIS, MD08 활성화, 과거 증적 변경/삭제, 병합을 수행하지 않는다.

## R4-G-R2 — 실제 검증 실행·독립 증적 연결 보완 (미완료 경계 명시)

기준 HEAD `57fc7ecb5224e3e17babd1ae91e0d226d7f6e908`. 기존 580개 집중 테스트/이전 CI 및 PASS·HOLD 이력은 유지한다.

- D01-R1: `md08_f5n_r4g_lab`에 별도 namespace/manifest guard 이후 전용 Unix socket(55432), PG17, 실제 DB cluster·postmaster·PGDATA/config/HBA 경로 및 read-only 검증을 추가했다. 운영 SQL child나 LIVE_ENABLED 우회는 없다. **전체 격리 machine/config ACL·TLS·HBA/SQL mutation/inverse 및 MD06 source refresh를 연결하는 실제 provider는 아직 구현 완료되지 않았다.** 임의 외부 provider 실행으로 실측을 가장하지 않도록 `LAB_EXECUTION_READY=False`에서 실제 검증 실행을 차단한다.
- D02-R1: validation 전용 manifest/예약/원본 capture/완료/독립 inventory를 묶는 `audit_validation_archive`를 추가했다. 원래 검증 전용 attempt 형식과 approval=None을 그대로 요구하며 운영 형식으로 대체하는 것을 금한다. 운영 archive와 검증 archive 경로/의미를 분리하고 HOLD 일관성 결과만 반환한다.
- D02-R2: IPC 완료는 후보 fault일 뿐이다. 독립 archive는 same cluster/postmaster generation, 정확한 ACL intent SHA/XID, 별도 monitor의 실제 committed 상태, 오류~inverse 사이 wall/mono 증적을 추가로 요구한다. abort/unknown/다른 XID/late receipt는 HOLD다. 독립 PG 상태 관찰 primitive는 추가했으나 실제 fault injection 및 lost-ACK 관찰·archive 봉인 실행은 아직 없다.
- D03-R1: root coordinator의 worker별 durable connect intent/PID와 parent 독립 부재 검사를 추가했다. child 단독 종료/boolean을 정리 증거로 보지 않고 미확정 open/PID/잔여/관찰 실패 시 양 phase를 중단한다. worker deadline 내부 250ms를 parent 검증에 예약하며, 외부 monitor는 고정 SQL만 허용하는 Unix IPC proxy로 I/O를 제한한다. 최초/cleanup redacted code를 별도 전송하고 원본 ledger와 absence receipt를 독립 archive에 묶을 수 있게 한다. 실제 monitor 설치, worker 강제 종료 시 실 PostgreSQL backend 회수 및 전체 기한 실측은 미검증이다. 파일시스템 I/O를 포함한 parent 경계가 실환경에서 제한 시간 내 완결되는지도 실측 전 HOLD다.
- D04-R1: 기존 계정 전용 root connector와 고정 독립 monitor protocol, server-observed 주소 digest/cluster/loaded generation/PID/시간 결합을 추가했다. 실제 접속은 독립 root pin 및 LIVE_ENABLED 등 기존 gate 뒤에만 있다. 별도 monitor 소켓과 기존 비밀파일의 설치/발급은 하지 않으며 동일 호스트에서 비교 송신 주소 확보를 가정하지 않는다. 두 실제 주소의 PG 관측이 다르면 HOLD, Writer 로그인/차단 성공으로 승격하지 않는다. 실제 접속 및 root 배치는 별도 검토 필요.

집중 검증: 기존 580 + 신규 34 = 614 PASS (offline mock/파일/worker fault injection). 기존 테스트 파일 변경 없음. 실제 PG17/Docker·운영 변경·KIS·토큰/승인 발급/소비·MD08 활성화·과거 증적 변경/삭제·PR 병합 없음. **이 단계는 일부 경계 개발이며 운영/격리 실측 완료나 병합 가능 판정이 아니다.**

## R4-G-R3 — 독립 Monitor 및 실행 경계 보완 (Draft, 실측 HOLD)

기준 R2 HEAD `9d611a1a70a5c0ae3a2d1c2527200e6faa49b81c`. 기존 614개 시험과 PASS/HOLD 이력은 보존한다.

- D01-R2 (부분 보완): 외부 임의 provider 로딩을 고정된 repository lab module과 source/tree pin으로 대체한다. 별도 namespace/manifest/실행 예약 아래 고정 PG17 socket, 실제 cluster/generation 검증, bounded write admin, ACL forward/COMMIT 직전 검사 및 소유 객체·독립 XID 확인 이후 inverse SQL primitive를 추가했다. 전체 config/HBA/TLS publication, 실제 peer context, MD06 six-source refresh와 공유 transition engine의 연결은 아직 미완료다. `LAB_EXECUTION_READY=False` 및 `build()`의 명시적 HOLD를 유지하고 partial mutation 또는 실측 receipt 승격을 금지한다.
- D02-R3 (부분 보완): 별도 isolated prearm/catalog scope, 전체 archive 원본 refresh proof/source, catalog evidence와 MD06 review receipt, 세 가지 고유 scenario와 capture digest를 결합한다. lost COMMIT ACK observation의 monitor PID는 실제 session bundle의 monitor PID와 같아야 한다. 이전 실행의 completion filename만으로 새 예약을 허용하지 않고 별도 root-pinned terminal closure를 요구한다. 실제 독립 archive 봉인/발행과 실제 PG XID witness의 end-to-end 연결은 미완료이며 발행하지 않는다.
- D03-R2 (경계 보완): 공통 요청 wall/monotonic cutoff 내 journal 준비, 별도 work, reaped worker 이후 independent absence verification/receipt fsync 및 ACK를 분리하고 reaping 여유를 예약한다. worker FD allowlist 및 parent-death guard, Monitor 고정 SQL/nonce/request digest/peer PID·start·boot/generation, per-request cutoff, terminal monitor backend 부재 receipt 경로를 추가한다. late/malformed ACK, 불명확한 EOF, 미확정 ledger/worker/monitor는 fail closed. 정상 완료한 phase 또는 forward 완료 후 사용하지 않은 inverse의 clean EOF만 허용한다. 확인된 worker 실패만 inverse 통로를 유지한다. **실제 Monitor supervisor 설치/수명/최종 관찰자의 세션 부재 및 전체 startup·filesystem I/O·실제 operation/reap/ACK 기한은 아직 실환경에서 보증되지 않았다.** code budget은 측정값이 아니다.
- D04-R2: root coordinator는 strict bounded Monitor proxy만 수용하고 별도 worker를 통한 실제 owned session PID 부재 검증을 요구한다. 최초 오류/cleanup 오류를 구분하며 원본 ledger 부재, fsync 실패나 잔류 PID는 원복 안전성 불확실 HOLD로 처리한다. 독립 Monitor 문제를 실제 접속 또는 catalog PASS로 승격하지 않는다.
- D05: JSON map insertion order와 무관하게 backend → MD06 → backup 순서로 사전 지정된 role을 처리한다.

새 코드의 운영/격리 hard gate는 OFF. 25+25+5, refresh 5초, total 60초, 타이머 600초, MD06 우선권, 승인/재실행 차단, PGDATA/Secret 및 과거 증적 보존은 변경하지 않는다. 실제 DB/Docker/접속/재실행·운영 변경·KIS·승인/토큰 발급/소비·MD08 활성화·병합은 수행하지 않았다. 현 단계는 **부분 개발**, 실제 전체 기한과 독립 증적 보장을 입증하기 전 병합/운영 전환 HOLD다.

## R4-G-R4 — 명시적 종료·독립 원본 완결성 보완 (Draft, 실행 HOLD)

기준 R3 HEAD `643886099df5035b1704cb18df25d4336b4224b0`. R3 집중
647개 및 Hosted CI 2,400개 PASS와 기존 PASS/HOLD 이력을 보존한다.

- D01-R3 (부분 보완): 격리 ACL intent/ready/commit/inverse를 실제 R7
  소유권·generation·catalog·XID와 결합하고 미실행/abort 때 DROP을
  금지한다. lost COMMIT ACK에서 inverse 전에 독립 원본 XID receipt를
  요구한다. manifest의 고정 run과 refresh 후 review digest를 구분하며
  immutable template와 원래 6개 MD06 원본의 digest를 다시 검증한다.
  **UID 1000/70 config 소유권·namespace와 실제 격리 peer/observer 및
  fault injection을 shared engine에 연결하는 부분은 미완료다.**
  `LAB_EXECUTION_READY=False`, `build()`의 명시적 HOLD를 유지한다.
- D02-R4: 별도 root-reviewed worker/observer 원본 디렉터리와 metadata
  snapshot을 엄격히 검증한 뒤 별도 immutable archive 후보를 생성하고
  전체 readback을 재검증한다. inventory 외 증적은 생성하지 않는다.
  다음 예약은 closure pin뿐 아니라 실제 archive 및 원본 재검증을 요구한다.
  독립 원본을 생성하는 실제 lab/observer 연결 및 외부 root pin 발행은
  아직 준비되지 않았고, 이 publisher 자체는 closure/timing/approval
  authority가 아니다.
- D03-R3: 마지막 catalog 확인과 final-history 이후 EOF가 아닌 명시적
  terminal intent → root Monitor finish → preexisting witness receipt →
  root terminal receipt → 정확한 ACK를 요구한다. forward/inverse 및
  공통·최종 wall/monotonic 기한에 결합한다. root prep, worker, Monitor
  handshake/finish, readback을 기존 공통 기한 내 제한한다. 실제 kernel
  I/O/reap/DB 시간 전체 보증은 실측 전 HOLD다.
- D04-R3: Relay·비교 연결은 별도 root-pinned namespace context를 검증하며
  일반 host route로 대체하지 않는다. 실제 PG 관측 주소 및 별도 peer
  proof를 요구한다. Monitor 종료 후 새 DB verifier session을 만들지 않고
  선재 독립 read-only witness의 정확한 요청/응답 digest, generation,
  PID/생성 시각과 부재 증거를 요구한다. 실제 context/witness 서비스 설치,
  외부 witness 전체 수명 및 root 소유권 검증은 별도 준비 대상으로 남는다.
- D06 관련 종료 완결성: ACK 유실, late receipt, 이전 catalog/phase/공통
  budget 재사용, 잘못된 PID/generation 및 자기 증명을 HOLD로 처리한다.
  원본 raw final request·receipt를 archive에 결합한다. 실제 producer 및
  end-to-end 경로가 미완료이므로 증적 완결성 PASS로 승격하지 않는다.

집중 검증: 기존 647 + 신규 28 = 675 PASS (오프라인 파일, IPC, 경계,
장애 주입). 기존 시험 파일 변경 없음. 25+25+5, refresh 5초, total 60초,
timer 600초, MD06 우선권 및 기존 production/validation gates를 유지한다.
운영/격리/실제 DB 접속, KIS, 토큰/운영 승인 발급·소비, MD08 활성화,
과거 증적 변경·삭제, 병합 없음. **미완료 경계에 대해 병합/실측/운영
진입 승인으로 해석하지 않는다.**

## R4-G-R5 — owner/observer 원본 연결 및 종료 기한 강화 (Draft / HOLD)

기준 R4 HEAD `5437412ec3629e1bb676aa1f1170b30640a61178`.
R4 집중 675개 및 Hosted CI 2,428 PASS (run 52423301586)와 기존 PASS/HOLD
이력을 보존/재사용한다. 새 Hosted CI는 R5 commit에서 별도 확인해야 한다.

- D01-R4 (부분): 고정 격리 설정 경로의 UID1000/70 `ConfigOwner`가 실제
  R7 ConfigFiles CAS/ConfigOwnership을 사용한다. root-pin 및 23초 work
  cutoff, 55초 전체 cutoff, exact target, split ACL, pending reload 차단,
  새 inode intent/receipt, 별도 root-pinned loaded generation receipt를
  요구한다. UID1000 owner는 SQL/reload 권한을 갖지 않는다. 공통 엔진에
  lost-COMMIT 독립 handoff 연결점을 추가한다. 그러나 owner process의
  실행 IPC, 실제 six-source refresh, SQL dispatch/ACK fault injection,
  독립 phase checker와 임대된 lab 전체 수명 연결은 미완료이다.
  `build()`의 명시적 HOLD 및 `LAB_EXECUTION_READY=False`를 그대로 유지한다.
- D02-R5: lost COMMIT witness는 별도 root-pinned observer process와
  기존 PG 세션이 직접 기록하고 runner는 정확한 request/원본 SHA,
  PID/boot/start, inode readback만 검증한다. runner가 원본을 다시 쓰지
  않는다. archive는 lab 전용 원본 ledger/absence, witness review의
  root pin, COMMIT observer pin을 재읽는다. package는 caller가 제시한
  digest 단독으로 승인하지 않고 별도 closure와 원본 archive를 다시
  확인한다. 실제 독립 producer 배치, phase/fault/terminal 전체 원본 생성
  및 closure 발행은 아직 미수행.
- D03-R4: 공유 엔진의 final 시작 시 동일 wall/mono cap을 fork 부모에
  한 번 전달하고, 기존 cap보다 늘릴 수 없게 한다. parent는 cut-off를
  줄이고 마지막 capture/complete fsync/readback 및 reaping을 포함한다.
  종료 늦음/ABI 오류/미회수 worker는 HOLD. 실제 DB/monitor/owner 전체
  시간이 보장되었다는 뜻이 아니며 실측은 하지 않았다.
- D04-R4: 운영 setns/LIVE_ENABLED를 우회하지 않는 별도 격리 peer
  protocol이 고정 role, pinned PID/start/boot와 namespace, 실제
  read-only PG self/pg_stat_activity source/cluster, close ACK 이후
  독립 monitor의 PID 부재를 요구한다. 단일 연결/고정 query만 허용한다.
  사전 배치된 peer 접속 및 독립 monitor와 원본 ledger의 실제 실행
  수명 연결은 미완료. Writer 로그인 또는 source 차단 증거가 아니다.
- D06-R1: terminal monitor 및 witness의 정확한 Linux process identity
  구조, same-boot/different-PID 및 원본 witness-review binding을 요구한다.
  PID만, 다른 boot, 동일 OS PID, caller 자체 pin 및 원본 없는 복사본은 HOLD.
  이전 positive fixture의 불완전 PID-only 값을 실제 schema로 강화하고
  기존 COMMIT fixture를 runner 쓰기 금지 계약으로 변경했다 (시험 삭제 없음).

집중 검증: **675 + 39 = 714 PASS**. 합성 경계의 공통 엔진 예약 전후,
forward 이전/이후, handoff, inverse, history, 종료 cap/reaping,
원본·프로세스·namespace 결합 및 실제 파일 CAS/원복을 검증했다. 현재
클라우드 user namespace에는 UID1000만 매핑되어 UID70 POSIX ACL
setxattr는 EINVAL이므로 새 파일 시험은 xattr을 모의하고 실제
파일·inode·fsync를 사용한다. 실 UID70 ACL 재측정은 하지 않았다.

운영/격리/실제 DB 접속, KIS, 토큰/승인 발급·소비, MD08 활성화,
기존 증적 변경·삭제, 자동 재시도, PR 병합 없음. 25+25+5,
refresh 5초, total 60초, timer 600초 및 MD06 우선권 유지.
**이 변경은 실제 전체 경로 종결이 아니다.** 남은 물리 연결을
실행 가능한 고정 lab runtime으로 통합하고 독립 검토하기 전
실측/병합/운영 전환 HOLD이며, 원본 증적이나 timing pin을 발행하지 않는다.

## R4-G-R6 — SQL dispatch, independent absence and parent phase windows (Draft / HOLD)

기준 R5 HEAD `ac706fbaad9ca105f30f9cdd433ac2ff68b850c2`.
기존 714개 집중 PASS, 2,467개 Hosted CI PASS (run 52426859583)
및 이전 PASS/HOLD 이력을 보존한다. 실제 서버 증적은 재발행하지 않는다.

- D01-R5 (부분): 고정 lab ACL SQL allowlist, 실제 `Session` IPC와
  소유한 fork/driver, advisory lock 및 ordered ACL program, child의
  COMMIT 직전 원본 intent/ready/inverse 및 catalog/XID/loaded seal 재검증,
  실제 COMMIT 뒤 ACK 유실과 첫 reviewed statement 후 timeout 분리,
  정확한 PID의 close/kill/reap, 새 세션 생성 금지로 ACL 전환/원복을
  연결한다. `ACLExecution`은 forward/inverse/COMMIT handoff를 묶되
  독립 monitor의 PID 부재와 기존 원본 기록이 없으면 진행하지 않는다.
  공유 엔진 inverse 진입 전에 unresolved session을 재차 차단한다.
  **실제 six-source refresh/UID1000 owner IPC/config reload/independent
  phase checker/terminal coordinator를 하나의 고정 provider로 구성하는
  경계는 여전히 미완료다.** `build()` 명시적 HOLD와
  `LAB_EXECUTION_READY=False` 유지.
- D02-R6 (부분): phase-scoped peer request, nonce 및 실제 backend birth,
  durable connect intent/PID, 기존 독립 monitor의 generation/PID/absence
  결합, early failure에도 peer/COMMIT observer driver close 및 primary/
  cleanup 분리. 고정 isolated catalog SQL 경계 추가. SQL runner의
  absence record는 `RUNNER_TRANSCRIPT_NOT_INDEPENDENT_ARCHIVE`로
  표시하며 독립 원본 archive/closure/root pin으로 승격하지 않는다.
  실제 별도 root-checker phase/catalog/terminal producer 및 원본
  archive/closure 연결은 미완료다.
- D03-R5 (부분): opt-in fork 부모와 자식이 refresh/forward/handoff/
  inverse/final wall+mono cap를 함께 검증한다. 5초 refresh, 25초 forward,
  2초 handoff 포함 및 25초 inverse, 5초 final을 넘기거나 inverse reserve
  차용, expired phase 연장, phase replay, late final/worker reap을 차단한다.
  기존 독립 monitor가 동일 cluster/generation이며 SQL session보다
  선재하고 실제 PID 부재를 관측한 경우에만 handoff 가능. 실패 시
  monitor 재연결 없이 무효화한다. 기존 peer/observer 초기 오류에도
  close 시도. 실제 monitor supervisor부터 witness 종료까지의 전체
  현장 시간 실측 및 물리 수명 검증은 수행하지 않았다.

집중 검증: **714 + 신규 36 = 750 PASS** (Python 3.12, ACL 지원
workspace TMPDIR). 기존 시험 파일 변경 없음. 최초 기본 TMPDIR(tmpfs)
에서 기존 ACL 시험 43개 실패/오류가 발생했으며, ACL이 지원되는 기존
시험 방식으로 재실행해 기존 714 및 통합 750 PASS를 확인했다. 신규
시험은 실제 로컬 Unix IPC/fork/reap, 합성 SQL driver 및 monitor 결과,
공유 예약/forward/inverse/final 저널과 precommit 장애 주입을 사용한다.
실제 PG17, MiniPC 커널 UID70 ACL 재검증 및 production timing 측정 아님.
새 Hosted CI는 별도 확인 대상.

운영/격리 실행/실제 DB 접속·KIS·토큰/승인 발급/소비·MD08 활성화·기존
증적 변경/삭제·자동 재시도·병합 없음. 기존 600초, 25+25+5, 5초 refresh,
60초 전체 및 MD06 우선권, hard OFF 유지. **실제 실행기와 독립 producer의
물리 통합이 종결되지 않았으므로 실제 실측/병합/운영 전환은 HOLD.**

## R4-G-R7 — 공통 종료 경계 및 독립 원본 결합 (Draft / HOLD)

재사용 기준: R6 750 집중 PASS 및 기존 PASS/HOLD 이력. R7은 실제
격리 인수검사 또는 운영 승인/시간 pin 발행을 수행하지 않는다.

- D01-R6 (부분): 고정 진입점의 부모 wall/monotonic cap를 예약 이후
  worker에 전달하고 attempt 기록 직전 내부 budget의 연장을 차단한다.
  전체 engine의 최종 history 이후, provisional result 이전에 lab
  finalize·단 한 번의 close·잔여 세션 확인·독립 terminal 원본 검증을
  실행한다. 실제 worker에서는 독립 SQL 경로가 필수이며 legacy
  primitive fixture는 실제 entrypoint를 통과하지 못한다. **six-source
  MD06 갱신, UID1000 owner IPC/config reload, phase/catalog producer와
  terminal coordinator를 실제 고정 provider로 조립하는 경계는
  미완료다.** `build()` 명시적 HOLD, `LAB_EXECUTION_READY=False` 유지.
- D02-R7 (부분): 별도의 lab Monitor wire operation이 immutable intent/PID
  원본, 기존 monitor identity·birth·cluster/generation, 실제 PG
  absence query와 independent observer original SHA를 결합한다.
  runner transcript를 독립 기록으로 승격하지 않는다. 신규 candidate
  completion 전에 기존 strict archive audit를 현재 runner/observer
  원본 및 예정 completion bytes에 대해 실행하고 양쪽 원본을 재읽는다.
  신규 archive 출판 및 이전 실행 슬롯 종결에는 R7 SQL과 lifecycle
  원본이 필수다. 역사적 자료의 내용 및 기존 검증 형식은 보존하되
  새 측정이나 재실행 근거로 승격하지 않는다. 실제 root-reviewed
  Monitor/phase/terminal producer 전체 배치 및 별도 closure pin 발행은
  하지 않았다.
- D03-R6 (부분): final 5초 cap 내 실제 waitpid 소유 child의 정상 exit와
  같은 PID namespace에 대해 별도로 pin된 PostgreSQL backend의 커널
  부재를 요구한다. Monitor 및 Witness 각각 프로세스 PID/start/boot,
  backend identity, terminal receipt·review digest 및 wall/mono 시각을
  결합하고 alias/late/unknown/visible PID 시 HOLD. 마지막 검사용 새
  PG connection, 재연결, kill/retry를 하지 않는다. 실제 lab Monitor
  supervisor/Witness start·close·reap 및 backend identity를 독립
  pin에 묶는 전체 physical coordinator는 미완료이며 실측하지 않았다.

집중 검증: 기존 750 + 신규 33 = **783 PASS** (offline; ACL 지원
workspace TMPDIR). 기존 시험 파일 변경 없음. 실제 로컬 Unix IPC,
fork/waitpid/정상 및 실패 exit, 고정 entrypoint의 부모/child와 실제
예약 및 HOLD 저널, 공유 최종 engine, 합성 PG driver 경계와 monitor
original, source drift 및 archive 차단을 검증. 실제 진입점 전체 성공
경로는 미검증이며, 모든 root pin·PG·운영 변경을 실제 실행한 결과가
아니다. 새 Hosted CI는 별도 관측 대상.

25+25+5, refresh 5, total 60, 600초 timer/MD06 우선권 및 운영/격리
hard OFF를 유지한다. 기존 증적의 변경/삭제·운영 변경·DB/격리 접속·
KIS·토큰/승인 발급/소비·MD08 활성화·자동 재시도·병합 없음.
**실제 경로 종결, 병합, 실측 및 운영 전환은 HOLD.**

## R4-G-R8 — Fixed path primitives and original closure checks (Draft / HOLD)

Baseline: R7 HEAD `01d113eb4dbac612e83a9c5ac69ffcae88faa388`,
783 focused PASS. No historical receipt is regenerated or promoted.

- D01-R7 (partial): fixed validation-only six-source refresh primitive;
  independently pinned immutable staged source and timer facts, one shared
  clock, source/output inotify and exact source readback. These staged timer
  facts are not actual production timer measurements. No live systemd
  query or host MD06 publication from the lab primitive. Fixed provider
  `build()` still deliberately stops: config/UID owner IPC, independent
  phase/catalog coordinator, dynamic post-refresh review and full Machine/
  Boundary composition must be completed before execution is allowed.
- D02-R8 (partial): phase-specific short Unix paths and distinct peer
  process pins, reject preconnected peer path. Durable original ledger
  intent and exclusive claim precede potential peer connect; independently
  owned peer publishes actual PID, checker reads the original before
  corroborating and verifies subsequent absence. Independent COMMIT
  observer now binds the durable ACL intent (bytes and identity), not only
  caller IPC XID. Candidate publication repeats archive validation after
  exclusive completion publication and detects same-byte inode replacement.
  Actual independent phase/catalog/fault/ledger-bundle producer wiring and
  physical peer network confinement review are still required.
- D03-R7 (partial): fixed isolated short AF_UNIX endpoints, reservation
  identity distinct from refreshed review digest, independently pinned
  supervisor/worker/PG backend and witness identity. Monitor worker's
  original result on an owned private socketpair must be received and child
  must exit zero before witness observation and durable terminal receipt.
  Witness uses an already-open independently pinned readonly session (no
  new connection at shutdown); driver close precedes ACK. Actual parent
  lifecycle reaping, backend absence and terminal digest remain mandatory;
  runner ACK confirms readback before supervisor exit. Reap checks honor
  both outer and terminal deadline. Separate provisioning/handoff of live
  dynamic role identities and actual end-to-end provider connection are
  still missing. Do not promote these primitives to a full-path PASS.

Focused regression: previous 783 + 20 new = 803 PASS on ACL-capable
workspace TMPDIR (offline local IPC/fork, original files, mocked DB/network
and fault boundaries). Default tmpfs lacks kernel POSIX ACL support, causing
18 failures/25 errors in pre-existing tests; no assertion was relaxed, and
all 783 previously passing tests succeeded on the ACL-capable workspace.
Existing test sources unchanged. No actual PG17/production connection or
measurements, no complete real-entrypoint integration test. Hosted CI for
the updated commit is a separate check.

No change to 600s MD06 priority, single execution reservation, 25+25+5,
5s refresh, 60s total, ownership/rollback constraints or hard OFF gates.
No operating change, live isolation, KIS, credentials/approval issuance/
consumption, activation, historical evidence change/deletion, retry, merge.
**Not ready for actual validation, merge or production transition.**

## R9 – bounded integration progress (HOLD; not a completed Provider)

- D01-R8 (partial): worker now establishes run-wide cleanup ownership before
  provider construction, so registered resources are unwound even on build
  failure. Actor resources and continuous MD06 fences have different
  lifetimes; the latter remain through candidate acceptance. The existing
  one-shot production fence is unchanged. The UID1000 owner wire accepts
  exact bounded bytes/phase/sequence and authenticates the root peer; no
  arbitrary path/SQL, approval, or reload is available over this wire.
  The worker rejects a complete-looking provider without an actual
  registered fence and independently sealed role handoff before the engine.
- D02-R9 (partial): child dispatch, runner fault and independently observed
  XID/absence originals are linked and rechecked in the archive. A separate
  parent tail is required after Monitor/Witness closure to assemble
  fault and actual session ledgers; prospective strict audit precedes
  exclusive publication and the archive is audited again after publication.
  No missing fault receipt is inferred from a scenario label.
- D03-R8 (partial): independent launch-parent handoff binds actual live
  children, monitor worker parentage, independent PG backend identities,
  refreshed review and six live source files. Dynamic controls and their
  pins retain inode identities; partial publication remains unarmed.
  Lifecycle parent supports the final archive exchange within the same
  final deadline.

Offline focused regression: all 803 existing tests + 26 new = 829 PASS
(ACL-capable workspace temporary directory). New coverage includes
pre-build ownership, sticky source drift, actual local fork parent/exit,
same-byte control replacement, hard-OFF and incomplete-provider rejection,
fault/absence archive identity and bounded owner protocol rejection.
The initial attempt against default tmpfs lacked POSIX ACL support; the
subsequent ACL-capable run passes without relaxing existing assertions.
The local fixture correction retains legacy synthetic primitive tests but
requires the new handoff on the actual worker path.

Remaining BLOCKERS: fixed lab `build()` still deliberately holds; no actual
complete Machine/Boundary assembly, root reload/phase/catalog coordinator,
or concrete independent role launcher yet. New handoff/owner/tail
primitives do not establish an end-to-end Provider PASS. No genuine PG17
run or real forward/inverse timing measurement has occurred. The three
D-items cannot be closed from these offline regressions alone. Do not
enable readiness, arm root controls, run the lab, or merge on this result.

Existing 25+25+5 and 60s limits, 5s refresh, 600s MD06 priority, one-shot
reservation, original evidence, ownership conditions, production gate
and prohibition on automatic retry remain. No actual isolation, operating
changes, KIS/token/approval issuance or consumption, activation, or
historic evidence write/deletion.

## R10 – owner/reload boundary, Monitor originals and bounded process recovery

**HOLD; this is not a completed fixed Provider.** The existing hard OFF gates
remain unchanged. The source entry still deliberately refuses full execution.

- D01-R9 (partial): establish an exact traverse-only split UID ACL contract
  for the new lab root (root owns it, UID70 and UID1000 may traverse, no
  other or group access, no default ACL). The reservation, refresh and owner
  checks use the same contract when lab execution is enabled. Existing
  private directories and journals remain private. The owner control wire
  uses a run-bound abstract Unix socket with independently pinned kernel
  peer identity, rather than requiring unprivileged traversal of the
  owner's private evidence directory. No runtime installation, privilege
  elevation, ACL change to an existing directory or external executable.
  A fixed reload coordinator implements publication, original phase record
  corroboration, durable dispatch, one actual lab-only reload request,
  independent SQL connection absence, and readback of new load epoch,
  exact HBA/TLS file hashes, parse status and SSL state. The owner ACK
  alone cannot certify actual load. Unknown ownership, generation,
  dispatch or closure blocks further execution. Primary and cleanup
  failure classifications are kept separate.
- D02-R10 (partial): independently published original COMMIT status is
  bound to the same preexisting Monitor and its backend PID, immutable
  original XID intent, phase and root SQL absence. Dynamic handoff seals
  include the observer review and pin. No second observer connection is
  opened on the actual fault-handoff path. Original review, intent and
  absence remain subject to identity checks through final comparison.
- D03-R9 (partial): own the actual waitpid child handles and recover all
  affected roles within one absolute cleanup cap. A missing or unowned
  child cannot cause signalling of a guessed PID. Monitor worker, Monitor
  and Witness closure checks do not convert attempted finish or unknown
  cleanup into a normal exit receipt. The final tail requires normal
  lifecycle completion and verifies the Monitor worker is absent.

Existing R9 829-test baseline was rerun on an ACL-capable workspace; the
original assertions remain unchanged. The R7 non-root supervised-entry
fixture now explicitly substitutes the newly added root ACL preflight
alongside its existing substituted root/namespace checks; the new ACL
contract has dedicated positive and adversarial metadata tests. R10
fault coverage uses actual local fork/socketpair/waitpid, immutable
original files, and mocked DB/OS boundaries. The real abstract socket
test is explicitly skipped if the sandbox refuses AF_UNIX creation;
no real lab owner IPC or PostgreSQL load is claimed on this basis.

The remaining work is one joint fixed launch/coordinator implementation,
not another collection of isolated helpers: independently provision and
bind real root parent/runner, UID1000 owner, Monitor, Witness and phase
checker; orchestrate all roles within the same absolute deadline;
instantiate the actual Machine/Boundary in the fixed lab build with
the refresh, reload and ACL operations; connect independently obtained
phase/catalog/session originals to final archive acceptance; and prove
the complete entrypoint including failure/cleanup and archive outcome
in a single offline harness before considering readiness. The newly
added reload coordinator is not yet called by the fixed build; the
independent phase checker and full parent launch lifecycle are not
connected. Therefore none of the three D-items is fully closed, and no
complete entrypoint PASS or real timing measurement is asserted.

No change to 25+25+5, 5s refresh, 60s common outer cap, 600s MD06
priority, one-shot reservation, exact owned rollback, production or
lab OFF gates, historical PASS/HOLD evidence, or prohibition on
automatic retry. No actual isolated PG17 execution, operational DB
changes, images, KIS, token/approval issuance/consumption, activation,
evidence overwrite/deletion, or merge.

## R11 – earliest ownership, parent handoff and bootstrap failure containment

**HOLD; partial integration, not closure of the fixed Provider.** R10's
858 focused PASS and 2,612 hosted backend PASS are retained historical
evidence. No actual PG17, operational transition or real timing measurement
was performed in R11.

- A validation-only launch parent scope now registers each successful fork
  immediately, owns its exact channel and waitpid child, refuses duplicate
  role launch, and recovers every acquired child within one absolute dual
  clock cap. A child handle cannot accept a nonpositive PID or be used from
  a fork-inherited non-owner instance. Invalid ownership sets cannot enter
  the protected operation. Normal return requires actual normal child exit
  and a nonexpired common cap.
- Monitor acquisition is protected before reading Scope, lifecycle, control,
  or peer identity. The post-handoff lifecycle entry protects both owned
  children before constructing Scope. Constructor, trace-registration and
  role-pin failures are covered, not only errors after normal setup.
- The independent static launch authority check is factored and used by the
  fixed build before its deliberate remaining-provider HOLD. The new parent
  post-refresh handoff path requires an active parent with exactly the
  runner, monitor and witness child handles; it owns its independent local
  read-only DB observation, publishes the existing sealed handoff, closes
  that observation, and joins lifecycle and strict tail processing. It does
  not self-issue a launch authority, equate an ACK with an archive receipt,
  or independently deem the runner complete.
- ACL transport construction/trace bootstrap failure after fork now closes
  the channel and attempts exact child recovery within the existing
  phase/handoff and final/inverse reserves. Even if waitpid succeeds, an
  unknown DB backend absence is marked unresolved, prohibits inverse, and
  retains distinct primary/cleanup classifications.

Offline tests use local fork/socketpair/waitpid and injected failures at the
unavailable DB/control boundary. Neither the standalone parent/hand-off
path nor a mocked DB operation is evidence of a complete real Provider.
The existing R10 test assertions are unchanged. R11 focused regression:
874 tests, 873 PASS, one preexisting sandbox AF_UNIX skip (15 new PASS).

Remaining D01/D02/D03 are **not closed**: fixed run_validation does not yet
launch all role processes under the new parent, fixed build still refuses
to construct the concrete Machine/Boundary, phase checker/catalog/session
originals are not connected end-to-end, and the complete real entrypoint
with dynamic role startup, work and normal/failed process closure has not
been demonstrated. In particular, UID1000 owner and separately networked
peers need externally reviewed creation before the capability-zero
loopback-only launcher; the launcher must not weaken these constraints.
No claim of successful transition, inverse, complete archive, or production
R7 timing is made. The gate remains OFF, all historical PASS/HOLD evidence
is preserved, and no production approval or lab readiness is promoted.

## R12 continuous entry wiring (candidate, gate OFF)

R12 wires the three previously disconnected points without enabling
`LAB_EXECUTION_READY` or `LIVE_ENABLED`:

1. Fixed `_worker` dispatches the real lab module to an independent parent
   (`md08_f5n_r4g_coordinator.parent_run`). Mock `_load_provider` fixtures
   keep the historical `_worker_owned` path.
2. `lab.build()` still refuses while the gate is OFF. With a patched gate
   it requires an independently pinned launch parent, runner IPC, and
   `refresh.prepared`, then constructs `LabMachine`/`LabBoundary` rather
   than production `TransitionMachine`/`TransitionSite`.
3. The parent independently re-reads the six MD06 originals, publishes
   handoff from live child/backend identities, and the lab checker writes
   observer originals from `inspect_peer` and actual lock snapshots.
   Dummy peer clients and invented lock tuples are forbidden. The checker
   keeps one observer backend for every ledger receipt, closes each work
   admin before absence verification, and records catalog ledgers only for
   the session-bundle expected set.

This Cloud VM is not the isolated root lab: there is no PG17, capability
split, peer namespace, or pre-provisioned UID1000 owner. Full D01–D03
end-to-end success is therefore not claimed. Missing external trust remains
an explicit HOLD (`R4G_R12_LAUNCH_AUTHORITY_MISSING` and related codes).
The candidate does not issue approval, consume tokens, or promote production
admission. Historical R11 HOLD text above is unchanged.

## R12-R2 parent execution engine (candidate, gate OFF)

The parent now owns session observation, a single IPC pump, and exclusive
completion publication. `LAB_EXECUTION_READY` and `LIVE_ENABLED` stay false.

1. Each acquired backend is observed through `PEER_SQL` and registered with
   PID, backend_start, cluster, generation, role and owning process. The
   parent writes `role-inventory.json` plus an inode/content seal. Missing,
   forged, replaced, aliased or stale inventory is HOLD. The last observer
   closes only after a separate observer confirms the previous backend is
   absent; it does not claim its own live PID absent.
2. Nested IPC is drained by one parent pump. Raw remaining guards no longer
   re-enter `service_parent_ipc`. Partial frames are bounded. Duplicate,
   late and forged frames HOLD. Scope accept, runner wait and monitor/witness
   supervision keep the same pump.
3. The runner writes provisional capture and requests the independent tail.
   Only the parent publishes `validation-complete.json`, after process/session
   closure, inventory seal, lock, source and precompletion readback. A parent
   final or cleanup failure leaves the completion file absent.

Live PG17/uid-0 measurement remains a separate HOLD. This change does not
enable gates, issue approval, or claim isolated runtime success.

## R12-R2 follow-up (same candidate, gate OFF)

Independent review of `4649ace` reproduced session-observer closure, ACL
slot overwrite, partial application-frame pump gaps, and completion
publication before cleanup. This follow-up keeps the same candidate branch.

1. Handoff seal now sends digest and nonce. The child binds that digest
   before loading inventory. A paired inventory/seal replacement without
   the parent digest is HOLD. The parent keeps an independent RO observer
   open through lifecycle/ACL. ACL and peer registration require connect
   intent, live `PEER_SQL` observation, durable per-PID record+pin files,
   and ACK before work. Close lifecycle requires parent absence ACK.
   Each slot keeps inode/content pins. The final record-set seal rejects
   missing or extra files. Seal FDs close and registry ContextVars reset.
2. Supervised recv/send and runner wait assemble one application frame
   while pumping nested IPC on every partial read/write. Raw deadlines
   apply. One decoder state is used; nested and application frames do not
   share a buffer.
3. `validation-complete.json` is published only after cleanup, registry
   close, lock/source/inventory re-read and archive proof. Final guards use
   the manager's tightened deadlines. Cleanup failure leaves no complete
   file. `_worker_owned` fallback publication remains only for non-live
   historical primitive tests.

Focused tests live in `test_md08f5n_r4gr12_r2b.py`. Live `parent_run`
success/inverse/uncertain still HOLD without isolated PG17, uid-0 ROOT,
and independent launch/owner/peer/MD06 originals.

## R12-R3 D01/D02 final session authority and pidfd closure (candidate, gate OFF)

Independent review of `dd86cc6` reproduced post-close inventory deletion
acceptance and last-observer absence gaps. This intermediate candidate
keeps `LAB_EXECUTION_READY` and `LIVE_ENABLED` false.

1. After `seal_session_records`, the parent freezes `SESSION_FINAL` memory
   authority: handoff digest/nonce/signature/inode, records digest/signature/
   inode, expected ACL/peer slot set with inodes, and observed closure
   receipts. FD close does not drop this authority. Load after close
   requires the records seal and rejects missing, extra, replaced, or
   same-content inode-replaced slots. Simultaneous deletion of every slot
   and the records seal is HOLD. `_close_fd` no longer ignores `OSError`.
2. Each acquired backend is cross-bound in the same PID namespace:
   `pg_stat_activity`/`backend_start`/cluster/generation plus `/proc` pid
   start/parent/namespace, then `pidfd_open`. Exit is observed with
   `poll(POLLIN)` only. Signals are forbidden. Namespace mismatch or
   uncertain pidfd ownership/exit is HOLD. The last independent observer
   proves its own exit with the already-held pidfd and does not reconnect.
3. Admin, monitor, checker, witness, ACL, peer, parent admin, session
   observer, final observer and confirm connections write a connect intent
   before acquire and wait the owned pidfd after close.

Focused tests live in `test_md08f5n_r4gr12_r3.py`. Continuous three-scenario
`run_validation` success remains a separate D03 HOLD on this Cloud VM.

## R12-R3 review follow-up for `9d01df6` (candidate, gate OFF)

Independent review of intermediate `9d01df6` found child-only session kernel
registration, unbound connect intents, incomplete final set comparison, pidfd
rebind leak, unbound postmaster parent, unknown `/proc` treated as absence,
and swallowed monitor close errors. This candidate keeps every gate OFF.

1. Every dynamic acquisition writes a durable connect intent with run, role,
   owner PID and sequence. Checker work/catalog ACK on checker IPC; residual
   observer/confirm ACK on nested runner IPC; monitor/witness/checker observer
   and admin are confirmed by later parent observation. Parent self-acquired
   roles bind locally. Missing IPC or unmatched intent is HOLD. Repeated
   checker work/catalog acquires bind the next unused sequence.
2. `parent_final_sessions` waits the handoff inventory, ACL/peer slots and
   every parent-confirmed acquisition. `publish_session_final` requires the
   complete intent/acquisition/kernel/closure set and identities. The returned
   digest and inode are read back before and after `validation-complete.json`.
   Complete JSON schema stays `{purpose, run, capture_sha, production_admission}`.
3. `bind_kernel_backend` requires the backend PPid to equal the verified
   `postmaster.pid` identity. Rebind closes a newly opened pidfd before
   returning the existing binding. Unknown `/proc` after pidfd is HOLD, not
   absence. `_monitor_worker_boot` close failures become `CleanupHold`.

D03 on this Cloud VM uses only a `/tmp` synthetic DB/OS fixture as uid 1000.
`run_validation` reaches `R4G_VALIDATION_OFF_OR_RUNTIME`. In-process
`parent_run` on production paths reaches `R4G_R12_LAUNCH_AUTHORITY_MISSING`.
The synthetic fixture reaches `R4G_VALIDATION_FILE` because launch originals
are not root-owned. No complete publication. Live three-scenario success
remains HOLD without isolated PG17/uid-0 runtime. Root operational paths,
Docker, real PG17, isolation transition and approval actions were not used.
