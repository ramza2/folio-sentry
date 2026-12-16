# MD08C5-F3B — 운영 DB 최소권한·접속 제한 설계

기준 main: `b7cc604858cf3bbff35167f1a553be01a1399e83`.
상태: 설계 후보 / 운영 적용 HOLD. 이 문서는 실행 가능한 운영 DDL이나
HBA 변경 스크립트가 아니다. 기존 F2-D4 후보와 CI 경계를 유지한다.

## 1. 선행 증적 및 재개 기준

- PR #78 (MD08C5-F2-D4) 병합 완료: 제한 저장 함수, 승인 Window,
  CI 전용 Unix socket 연결, 공통 deadline 후보.
- 2026-12-08 `FOLIOSENTRY_MD08C5F3A_INVENTORY_COMPLETE`:
  당시 revision 20261123_quality02, PG 17.12; 후보 Role 2개 및
  md08_restricted 스키마 없음. PUBLIC CONNECT/TEMP 각 1,
  CREATE 0, 다른 접속 가능 DB PUBLIC CONNECT 2, public USAGE,
  PUBLIC table SELECT/write 및 column grants 0, PUBLIC routine
  EXECUTE 1 (SECURITY DEFINER 0), 명시적 default ACL 0.
  이는 과거 요약이며 현재 유효 ACL이나 HBA 증명이 아니다.
- 2026-12-16 12:24 KST 운영 증적
  `FOLIOSENTRY_MD06_OPS_R5_FINAL_PASS`: revision
  20261210_conflict01, US/KR 자동 수집 각 신규 1, 충돌 0,
  운영 143 bars, 미해결 0/정정 1, 정기 백업 142 bars 및
  정정 감사 레코드 보존, MD06 정정 OFF 및 MD08 실행 OFF,
  운영 Git/컨테이너/스케줄러 검사 전후 동일.
  백업 복원 시험이 아니라 기존 아카이브 checksum 및 데이터 추출 검사다.
- MD06 11/11 완료; 새 MD08 작업은 권한/접속 설계부터 재개.
  실제 KIS, token, 운영 DB DDL/credential, 서비스 변경, 배포 금지.

## 2. 후보 권한의 정확한 경계

기존 backend/app/md08_c5f2c2_restricted_db.py CANDIDATE_SQL 기준.
문서의 '직접 읽기 없음'은 price_bar 및 민감 데이터에 대한 설명이지
모든 테이블의 SELECT 금지를 뜻하지 않는다.

| 주체 | 허용 후보 | 금지 및 확인 |
| --- | --- | --- |
| 기존 관리자 | schema/approved_window 소유, 별도 승인된 scope 발급 및 회수 | worker에게 관리자 자격 전달 금지 |
| folio_md08_writer | 지정 DB CONNECT, public/md08_restricted USAGE, instrument(id,market,exchange_mic,normalized_symbol,currency,active)와 tracked_instrument(instrument_id) SELECT; write_bar/scope_matches 고정 signature EXECUTE | price_bar 직접 SELECT/INSERT/UPDATE/DELETE/TRUNCATE, 다른 열/테이블, scope 읽기/변경, DDL, 임의 함수, 감사 원장 접근 금지 |
| folio_md08_definer | NOLOGIN; 위 식별 SELECT, instrument(id) UPDATE(행 잠금용), price_bar SELECT/INSERT, approved_window SELECT 및 singleton UPDATE(행 잠금용); 두 함수 소유 | 상위 role/membership, login, schema CREATE 지속, price_bar UPDATE/DELETE/TRUNCATE, 기존 감사 원장 권한 금지 |

두 Role NOSUPERUSER/NOCREATEDB/NOCREATEROLE/NOREPLICATION/NOBYPASSRLS,
NOINHERIT 및 양방향 membership 없음; 기존 Role 발견 시 자동 변경 금지.
Definer는 schema/table 소유자가 아니고 함수 설치 후 CREATE 회수.
SECURITY DEFINER 함수는 고정 signature, qualified relation,
search_path=pg_catalog,pg_temp, dynamic SQL 없음. PUBLIC EXECUTE
회수는 동일 설치 transaction 안에서 하고 실패 시 rollback.
scope는 관리자 소유 단일 행, 정확한 365일 canonical window, 종목,
approval/job/attempt, 만료 및 잠금. 기존 RAW/PARTIAL/nonfinal 정책
및 batch atomicity 유지. 기존 데이터 변경 대신 충돌 시 전체 batch
rollback. MD06 충돌 원장을 기록/정정할 권한을 추가하지 않는다.

주의: 현재 write_bar는 활성 window를 직접 검사하지만 호출 인자로
approval/job/attempt를 받지 않는다. scope_matches 별도 호출만으로
직접 SQL 호출자의 job/attempt 인증을 보장할 수 없다. 후속 격리 구현에서
write_bar 자체의 정확한 scope binding 및 negative direct-call 검증,
단일 실행 credential lifecycle을 결정하기 전에는 활성화 금지.
만료 검사는 DB commit 독립 강제 종료가 아님을 유지한다.

## 3. 접속 격리 및 PUBLIC 처리

선택 후보: 기존 network=none worker + 전용 Unix socket + 고정 DB relay
경로 유지. 실제 relay의 DB-side source IP와 DB endpoint를 다시 관측한다.
DB 호스트 포트 개방, 임의 TCP/DNS, 넓은 CIDR, 환경변수/일반 DB URL
fallback 금지. Docker IP 변경 시 pin 불일치로 중단한다.

PostgreSQL PUBLIC grant는 개별 Role REVOKE로 상쇄되지 않는다.
다른 DB의 CONNECT와 TEMP 및 routine EXECUTE는 별도 유효권한 검사 대상이다.
기존 서비스에 대한 전역 PUBLIC revoke는 기본 경로에서 제외한다.
후속 검증에서 필요성이 확인된 개별 ACL 변경만 의존성 조사와 별도 승인.
공유 public schema의 일반 routine EXECUTE는 이름/소유/정의/의존성을
민감정보 없는 범위에서 분류하고 안전한 제거 또는 접근 경계 입증 전 HOLD.
PUBLIC TEMP는 해당 DB 내에서 SQL로 개별 writer만 deny할 수 없다.
TEMP가 허용된 채라면 '모든 DDL 차단'을 주장하지 않는다. 영구 DDL과
보호 객체 접근 차단을 구분하고, TEMP 금지가 필수라면 기존 의존성
검증 후 DB별 PUBLIC TEMP 회수 및 필요한 기존 role 명시 grant를
별도 승인하는 방안 또는 격리 대안을 검토한다. pg_temp spoofing
negative test는 필수. 기존 app/backup 역할에 광범위 grant 금지.

HBA 후보는 첫 매칭 규칙 특성을 이용한다. 구체 IP/인증/인증서 경로는
현행 조사 후 확정한다. 승인된 relay source 단일 주소에서 folio DB +
writer role에만 hostssl/SCRAM 허용, 해당 role의 나머지 host 및 local
연결은 reject; 일반 규칙보다 앞에 두며 IPv4/IPv6, replication,
다른 DB, 비암호화 및 다른 source를 함께 검증한다. 기존 역할/DB용
규칙의 상대 순서와 동작은 유지한다. 실제 HBA 파일, mount 및 reload
방식과 회귀 증거 없이는 변경하지 않는다.

기존 CI worker libpq는 Unix socket 및 sslmode=disable이고 PG17 relay
후단은 별도 TCP 구간이다. 이것은 운영 TLS 증거가 아니다. 운영 TLS는
별도 protocol 설계/격리 시험 필요: relay 측 PostgreSQL SSL negotiation
및 서버 인증서 CA/이름 검증, 또는 worker에서 end-to-end TLS를 수행하는
명시적 구조를 비교한다. Unix socket libpq에 sslmode만 변경해 TCP
후단 TLS가 생긴다고 가정하지 않는다. SCRAM/channel binding 협상,
SSLRequest/StartupMessage 경계 및 downgrade 차단을 실제 PG fixture로
입증해야 한다. TLS 없는 fallback 금지. 채택 방식 확정 전 HOLD.

## 4. Credential 및 승인 수명

기본 writer NOLOGIN/활성 scope 없음 후보. 실제 실행 전 별도 승인 하에
한 실행 전용 credential, 제한 연결 수, 짧은 expiry, 단일 물리 연결,
supervisor deadline 및 기존 MD06 우선권 적용. VALID UNTIL은 이미 열린
세션을 종료시키지 않으며 connection limit은 인증·감독 대체가 아니다.
scope revoke와 NOLOGIN/credential 회수 이후 식별된 해당 writer session
잔류 여부 확인 및 필요한 경우 정확히 그 세션만 종료하는 승인 절차.
정상/실패/timeout/crash 모두 다음 실행 전 잔류 session/scope/secret
없음 또는 fail closed HOLD. 실제 값은 git/log/env 출력 금지.
기존 고정 0700/0600 canonical dir/file, FD identity, PG* override
차단, NullPool, single connection 원칙 유지. Worker는 관리자 비밀번호,
일반 app DB secret 또는 Docker socket을 받지 않는다.

## 5. 후속 개발 및 검증 게이트

F3B 문서 이후 작은 별도 PR로 분리한다.
1. F3B1: 운영 변경 없는 격리 PG fixture에서 role/ACL + 승인 identity
   binding 강화. 기존 C2/D3/D4 fixture와 strict rollback 보존.
   effective privilege와 직접 SQL denial 검증. 실제 운영 권한 조사
   보완 SQL은 read-only, 출력 최소화, 운영 실행은 별도 승인.
2. F3B2: TLS/HBA 후보를 폐기 가능한 PostgreSQL/relay 환경에서 검증.
   wrong DB/role/source, plaintext, local, IPv6 및 cert mismatch,
   no fallback/reconnect; 실제 worker/relay 인증과 deadline 검증.
3. F3B3: 현재 운영 revision 기준 ACL/HBA/role/default ACL/ownership
   재조사 및 기존 서비스 의존성 검토. 기존 F3A 조사와 다른 점만 확인.
   실제 HBA 설정 위치/룰 순서, peer 주소, cert 상태, 관리 가능 역할,
   backup role 및 DB 연결 경로를 비밀정보 없이 확인.
4. F3C: 승인된 설치/회수/롤백 후보와 기존 MD06·백업 회귀 검사.
   실제 DDL/HBA/credential 적용은 별도 사용자 승인. 기존 역할/스키마
   발견 또는 예상 ACL drift 시 자동 수정하지 않는다.
5. 이후 실제 Docker worker + TLS/DB relay + PID1/watchdog 통합,
   host crash/deadline 및 cleanup 검증. 실 KIS 1Y pilot은 별도 승인.

필수 negative matrix:
- writer: 기존 시세 및 감사 원장 직접 조회/수정, 소유자/세션/보유
  민감열 조회, 임의 scope 조회/변경, SET ROLE/상속/영구 DDL,
  승인 없는/만료/잘못된 scope 및 다른 종목/날짜 직접 함수 호출 거부.
- PUBLIC/definer: 함수 PUBLIC EXECUTE 없음, CREATE 회수, 보호 객체
  유효권한 확인, pg_temp/search_path 오염에도 고정 대상 유지.
- 데이터: 동일 replay idempotent, 다른 OHLCV 충돌 및 mixed batch
  rollback, RAW/PARTIAL/nonfinal 강제, MD06 정정 원장 불변.
- 접속: 허용 경로 1개만 실제 접속, 다른 DB/Role/source 및 plaintext
  거부, 인증서 오류/secret 불일치/재연결 실패, timeout 후 잔류 없음.
- 운영 기존 기능: MD06 KR/US, 정기 백업, 일반 조회·인증 경계에
  영향 없음. 합성 결과와 운영 증거를 분리한다.

## 6. 현재 판정

설계 후보 작성만 완료. 테스트 실행·현행 HBA 확인·운영 유효권한 확인·
배포·운영 실행은 미수행. MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False,
MD08_F2C2_LIVE_DB_ROLE_ACTIVATED=False, MD08 launcher 차단 및
기존 MD06 정정 OFF 유지. CI 성공이 운영 권한 설치나 실행 승인은 아니다.
