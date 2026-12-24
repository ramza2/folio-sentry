# MD08C5-F5N-R1 — 운영 DB 전용 전환 승인 분리

## 증적과 범위

기준 main: `c384d75e739caa7bfd7ed8a21b740ffe03de254d`.
과거 209 PASS (F5L-R4 163, F5M 21, F5N 25)는 재사용 증적이며 신규 CI 결과로
표기하지 않는다. F5M 읽기 전용 PASS/잔여 gate와 F5N HOLD를 모두 보존한다.

| 기록 | 관측값 |
| --- | --- |
| F5L-R4 독립 저널 SHA-256 | `af94b855ba74b5d18d486b3a4f235e06d8d575fd7d5fae0ca33247535a902353` |
| F5M/F5N postmaster 증적 SHA-256 | `b3fe545e7f48c80ecce3643080c9985b24007edcc63822e7bb8f0a246d50d1aa` |
| F5M/F5N load 증적 SHA-256 | `4ccad8e170b3b4d08b63df73bd8f6c8980dca09cdb47c6d6b915c9b587b132ef` |
| F5N HOLD | `CERTIFICATE_AND_CATALOG / LOCAL_DB_READONLY_QUERY`; forward/inverse 0, observation refresh not completed, admission HOLD |

위 값은 운영 출력의 과거 핀이지 신규 계약의 SQL/마운트/카탈로그 핀을
대체하지 않는다. 기존 운영 소스·저널·증거를 다시 쓰지 않는다.

F5N 이전 카탈로그 SQL은 미설치 `md08_restricted`를 직접 regnamespace로
변환했다. PREFLIGHT가 이 스키마의 부재를 요구하므로 정상적인 미설치 상태에서
SQLSTATE 3F000을 일으킬 수 있다. 실제 F5N stderr/SQLSTATE가 수집되지 않았으므로
이 결함이 유일한 현장 원인이었는지는 미확정. 이름 기반 namespace JOIN으로
부재를 정상 처리하고 설치 후 행 형식, 정렬 및 fingerprint 계약은 유지한다.
`baseline_catalog_readonly(db)`는 별도 읽기 전용 transaction 및 고정 SQL을 사용하고
카탈로그 원본·SQL 오류 원문 대신 digest 또는 제한된 오류 코드만 반환한다.

## 독립 계약

DB 전용 entrypoint: `md08_f5n_transition.apply_reviewed(review_sha)`.
자동 실행/서버 endpoint/설치 hook 없음. **이 PR은 실제 적용 허가가 아니다.**
기존 `ops.ENABLED=False`, `tx.TRANSITION_ENABLED=False`, collector/HTTPS 및
runtime approval 계약은 변경하지 않는다. DB 전용 경로는 두 legacy gate가
OFF일 때만 허용한다. `lease`, `revoke`, KIS, token, worker 등 호출 경로가 없다.
고정 read-only Docker metadata scope만 기존 PGDATA/UID 검사에 재사용한다.

별도 root anchor: `/etc/folio-sentry/f5n-db-transition.sha256`.
review는 `~/.config/folio-sentry/f5n-db-transition/review.json`의 canonical
JSON SHA-256과 일치해야 한다. 기존 owner/runtime review 또는 runtime approval
ID는 사용할 수 없다. root anchor가 없으면 실행하지 않는다. 이 경로는 anchor나
review 발급 기능을 제공하지 않는다. 향후 사용자 별도 승인/독립 검토가 필요하다.

- purpose = MD08_F5N_DB_TRANSITION_ONLY, ID = F5N-DB- + 32 hex;
  production_admission = HOLD, allow_inverse = true, 만료는 현재부터 최대 600초.
- root review는 별도 evidence SHA, 과거 R4 저널 SHA, 현재 DB CID/cluster,
  mount fingerprint, UID 1000/70, current SQL postmaster 및 loaded config
  generation fingerprint, 최신 MD06 projection snapshot, 양방향 HBA/TLS
  byte digest, CA/leaf 및 source, 독립 접속 대상 3종과 분리 challenge를 포함한다.
- baseline, installed, rollback catalog digest는 각각 **실제 독립 검토** 값이
  필요하다. 원복 SQL이 effective ACL을 복원하더라도 NULL ACL 표현과 명시
  ACL 표현이 다를 수 있으므로 rollback digest를 baseline 값으로 추정하지 않는다.
- review와 evidence 및 공개 CA/leaf는 별도 전용 private 경로에 둔다.
  root가 아닌 사용자의 임의 문서 작성만으로는 승인할 수 없다.

## 전환/원복

기존 watchdog/progress/MD06 flock 3개를 열어 유지하며 경로·inode, pending,
잔여 worker, systemd 실명/600초 조건 및 MD06 linked observation을 확인한다.
누락된 lock을 생성하지 않는다. 최종 SQL advisory xact lock 안에서 기존
preflight, 원본 bytes·catalog·generation·mount·ACL·certificate·route를
재검증한 후에만 watchdog 내 별도의 `f5n-db-transition.attempt.json`을
O_EXCL + fsync로 기록한다. 기존 파일/심볼릭 링크/다른 review로의 재실행 모두
차단. forward 및 inverse phase 기록과 result는 덮어쓰거나 삭제하지 않는다.
중단/SIGKILL/결과 기록 오류도 예약이 남아 자동 재실행되지 않는다.

전환 순서는 HBA/TLS CAS → reload → 실제 SSL 상태 및 독립 backend/MD06/backup
신규 접속 영수증 → SQL 설치 transaction → COMMIT 후 catalog 및 NOLOGIN 확인.
새 영수증은 root 소유 별도 forward/inverse 파일이며 review SHA, phase, challenge,
CID, cluster, HBA/TLS, reload와 config generation, fresh session에 연결된다.
`independent_receipt`는 root 독립 검사기에 제공되는 순수 검사 인터페이스로
이미 열려 있는 읽기 전용 접속을 받으며 자격/파일/승인을 생성하지 않는다.
실 Writer 로그인은 운영 승인 후에만 별도 수행한다.

오류 시 forward 자동 재시도 없음. 이미 mutation을 시도한 경우에만 root review가
허용한 제한적인 inverse 1회. 현재 pair = 원본, 후보 또는 HBA만 교체된 조합이어야
하며 exact installed digest + REVOKE_GUARD이면 ACL 역순 SQL; baseline digest면
configuration-only, 알 수 없는 catalog/pair/generation/lock/priority/expiry면
HOLD. 원복 후 실제 reload/독립 receipt 및 지정 catalog 확인 전 PASS 금지.
원본 bytes와 baseline load/cat이 그대로라면 불필요한 reload 없이 no mutation으로
분류한다. crash 후 새 실행으로 원복을 재시도하지 않는다. PGDATA, secret,
Backend/Frontend, 기존 승인 및 기록 변경 없음. 운영 admission은 계속 HOLD.

## 남은 실환경 gate

현 PR은 개발 및 synthetic 회귀 테스트 전용이다. 현장 SQLSTATE 확인, 새 digest의
실측, 현재 인증서/venv 전체 파일·독립 검사기 검토, MD06 Observation 갱신,
root 독립 검토 문서 및 receipt 발급/배치, wrong-source/Writer 및 기존 서비스
신규 연결의 실제 증명, 실제 전환과 제한적 원복은 별도 승인 범위이다.
특히 forward/inverse probe producer는 실제 서비스 연결 방식을 사전 검토해야 한다.
기존 F5M의 미검증 gate를 이 코드만으로 PASS 승격하지 않는다.

## R1-R1 최종 안전조건 보완 (D01–D03)

- **D01 — 공통 종료 기한 및 역방향 예비시간:** 기존 review 만료, 동일 linked
  observation의 작성 시각 + 60초, 실측 timer/MD06 pressure - 600초 중 가장
  이른 시각을 사용한다. 최초 관측의 monotonic bound도 유지하여 시계 되돌림,
  재검사, phase 변경으로 기한을 늘리지 않는다. 예약 전에 forward 최소 20초,
  inverse 25초가 모두 남아 있어야 하며 forward는 inverse 예비분을 사용하지
  못한다. SQL 5초 step/commit 전 예산 확인, 기존 metadata/schedule/TLS
  timeout의 남은 시간 제한, config rename 직전 기한 확인을 적용한다. inverse
  phase 해제는 같은 시도에서 1회뿐이다. 만료·부족·unknown은 HOLD이다.
  이는 실행 허가의 보수적 하한이지 실제 MiniPC에서 충분한 시간이 보장된다는
  뜻이 아니다. 파일시스템 fsync, DB/커널 정지 또는 외부 장애의 실시간 종료
  보장도 아니다. 실제 소요시간 검증은 별도 승인 전에 필요하며 부족하면
  기존 안전조건을 연장하지 않는다.
- **D02 — ACL 변경 소유권 증명:** HBA/TLS 변경 의도만으로 ACL 제거를 허용하지
  않는다. advisory xact lock 안의 ACL 설치 직전 full xid8, review/CID,
  postmaster, loaded config, reload epoch, HBA 및 catalog pin을
  `f5n-db-transition.acl-intent.json`에 O_EXCL/fsync로 기록한다. COMMIT 전
  고정 role/schema/table/function의 oid/xmin 및 intent digest를
  `acl-ready.json`에 결합하고, COMMIT 후 fresh transaction에서 같은
  객체/세대와 committed 상태를 확인한 뒤 `acl-commit.json`을 남긴다
  (모든 파일명은 동일 `f5n-db-transition.` prefix).
  Commit 응답이 불명확해도 exact ready + committed XID + 객체와 세대 동일성이
  있어야 ACL 제한적 역순 삭제를 1회 기록/실행한다. baseline catalog는
  무설치 intent 또는 exact aborted XID에서만 config-only 허용한다.
  외부의 동일 catalog, unknown/in-progress XID, marker drift, 부분 증적은 HOLD.
  PostgreSQL의 xid 상태 및 catalog tuple xmin 검사는 PG17 실환경에서 별도
  확인해야 한다. 모든 기록은 신규 attempt 전용이며 기존 기록은 보존한다.
- **D03 — 과거 저널 실체 결합:** 과거 R4 저널 SHA를 형식만 확인하지 않고,
  원래 F5M 규약의 21개 파일 + observation-prior 2개 파일, directory와 파일
  inode metadata, canonical JSON 및 SHA-256을 read-only (NOFOLLOW/NOATIME)
  재계산한다. 고정 R4 pin과 DB CID, cluster 및 실제 baseline postmaster/load
  epoch hash를 함께 확인한다. evidence.json은
  `md08_f5n_safety.evidence_document(review, history)`의 encode 결과와
  정확히 같아야 한다 (evidence 자체 hash 필드만 제외).
  root anchor는 별도로 검토해야 하며 pin/evidence 신규 발급 기능은 없다.
  과거 저널/권한/파일을 수정하지 않는다.

기존 209개 PASS는 재사용, 기존 273개 집중 테스트는 유지/재실행하였다.
R1-R1 장애주입 신규 58개를 포함한 331개 offline 집중 테스트 PASS.
실제 DB SQL/전환/독립 TCP 접속이나 운영 승인·토큰 발급·소비는 수행하지 않았다.

## R1-R2 D02-R1 변경 소유권 보완

- 동일한 후보 bytes만으로 원복을 허용하지 않는다. 예약 전 관측한 관리
  directory inode 및 원본 HBA/TLS/wrapper의 정확한 inode/metadata·SHA-256,
  DB CID·SQL postmaster 세대·baseline loaded generation을 묶는다.
  forward/inverse마다 HBA/TLS별 신규 staged inode, 원본 identity와 이전
  reload 세대를 exclusive/fsync intent로 기록하고 최종 CAS를 거친다.
  rename 및 directory fsync/readback 후 실제 게시 inode의 receipt를 기록한다.
  각 파일 교체 전/후, SQL 경계와 reload 직전에 live 동일성 및 기록을 재검증한다.
- 원복은 같은 실행의 forward 게시 receipt와 현재 inode/metadata/bytes가
  모두 일치하는 파일에 한한다. HBA-only partial은 HBA만 되돌리고 TLS inode는
  변경하지 않는다. 원본 identity와 loaded generation이 그대로면 no mutation;
  동일 bytes의 외부 inode, 외부 reload, 기록 변조/누락, 게시 receipt 없는
  불명확 상태는 HOLD. 불확실한 조작을 추정하거나 자동 재실행하지 않는다.
- reload에는 별도 intent/receipt를 사용한다. 이전 reload epoch와 정확한 파일
  세트에 결합하고 기존 1회 reload만 요청한다. 새 세션 두 개에서 동일한
  진전된 epoch와 loaded config generation을 확인해야 receipt를 남긴다.
  pending reload intent는 성공/실패를 추측하지 않으며 원복을 포함한 추가
  reload를 허용하지 않는다. 외부 reload 이후 epoch 변화는 HOLD이다.
  이 계약은 기존 host/advisory maintenance lock을 준수하는 작업 간 격리를
  전제로 하며, PostgreSQL signal의 발신자를 독립 증명하거나 비협조적
  superuser의 동시 signal 자체를 차단하지는 않는다.
- ACL install intent에 forward 구성/파일/영수증의 seal을 결합한다. COMMIT
  직전 동일 xid, 객체, catalog, config seal, loaded generation 및
  intent/ready 파일의 원래 inode·bytes를 다시 확인한다. ACL inverse도
  REMOVE transaction COMMIT 직전 원래 install/ready 및 inverse marker,
  rollback catalog, config seal/세대를 재검증한다. 실패하면 transaction
  abort/HOLD, 신규 승인이나 재시도는 없다.
- R1-R1의 D01 시간 조건(60초 신선도, 600초 headroom, 20초/25초 하한)
  및 D03 R4 저널 고정 digest/SQL 세대 계약은 수정하지 않았다.
  과거 209 PASS 및 Hosted CI #608의 1,845 PASS + 242 subtest PASS는
  기존 증적 재사용, 집중 기존 331 + 신규 장애주입 44 = 375/375 PASS.
  실 PostgreSQL/운영 파일/승인/토큰/KIS/MD08 작업 없음. 실제 시간 충분성,
  검증된 independent receipt producer 및 전환 가능성은 향후 별도 인수 gate.
