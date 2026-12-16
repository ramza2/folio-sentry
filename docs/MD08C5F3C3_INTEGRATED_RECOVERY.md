# MD08C5-F3C3 — ACL/TLS/HBA 통합 복구 및 서비스 회귀 검증 후보

## 기준

- PR #95 squash main: `ec4f929aef0389375e9c08abeabcd02301f3641e`.
- PR #95 CI #549 8/8 PASS, F3C2 실제 격리 PG17 전환 5개 marker PASS.
  F3C1 권한 lifecycle, F3B3 운영 조사, F3B2 R6 검증 이력은 유지한다.
- F3B3-OPS: 운영 PG17.12 / revision 20261210_conflict01,
  SSL OFF, parsed HBA 7개, 기존 TCP Backend 및 local Unix backup,
  후보 roles/schema 미설치. 운영의 HBA 원본 byte, loaded equivalence,
  인증서 유효성, 실제 미래 Relay source는 미검증이다.
- R6 raw STREAM_FAILED 및 VERIFIED_TERMINAL_RESET/CI_ADMISSION_ONLY
  분류를 변경하지 않는다. 이번 검사는 SQL session fencing과
  uncommitted transaction rollback이지 정상 TCP EOF 판정이 아니다.

## 범위 및 격리 경계

GitHub-hosted CI 전용 새 harness. F3C1의 고정 SQL 및 F3C2의 HBA
생성기/격리 helper를 import하되 기존 main test는 호출하지 않는다.
기존 CI의 필수 회귀 step과 gate는 보존한다. 운영 설치 스크립트,
애플리케이션/마이그레이션 변경, 실 KIS, Cursor, 운영 DB/HBA/TLS
변경, 운영 백업, 배포 및 MD08 활성화 금지.

고유 label의 Docker internal network, DB 및 Writer peer 각 1개,
별도 network=none 복원 DB 1개, no published port, tmpfs PGDATA.
호스트의 기존 CI 설치된 Python에서 실제 FastAPI TestClient 및
SQLAlchemy engine을 사용한다. 오직 확인한 disposable DB endpoint로
접속하며 기존 CI service DB는 변경하지 않는다. 실제 Backend
container/HTTP network server의 운영 배포 검증은 아니다.
실제 Alembic offline SQL을 revision 20261210_conflict01까지 적용,
F3C1 합성 seed만 사용. 1일 CA/cert 및 synthetic credentials.
기존 후보를 재사용하기 위해 C1 fixture DB 이름
folio_md08_f3c1_ci를 새 cluster에서 사용한다. C2의 hostssl 규칙 중
고정 fixture DB token 한 곳만 C1 이름으로 대체한다.

## 통합 시나리오

1. Baseline: 기존 schema/effective ACL 및 합성 data fingerprint,
   HBA hash/SSL setting/postmaster start/endpoint 확인. 실제 owner
   hash를 생성하여 secure cookie 로그인, ready, 비인증 차단,
   종목 조회, MD06 conflict summary/listing, resolution OFF 확인.
2. 사전 credential 장애 주입: F3C1 INSTALL transaction, C2 HBA 및
   SSL ON reload, 실제 Writer local 접속 거부 확인 후 고의 exception.
   아직 credential 없음/NOLOGIN/세션 0/승인 scope 0 확인하고 HBA
   및 SSL 원복, F3C1 REMOVE transaction 실행. 원래 ACL/data/API
   결과 일치 및 신규 plaintext Backend 연결을 확인.
3. 통합 재설치: 실제 owner API session 유지, SQLAlchemy pool을
   재생성한 신규 연결에서 TLS 협상 확인. 이는 기존 app libpq
   기본 prefer 호환성이지 기존 Backend verify-full 보증이 아니다.
   MD06 실제 load_targets/store_batch strict 경로를 합성 기존 일봉
   replay로 실행. 동일 가격은 unchanged, 상이한 가격은 거부.
   MD06 ledger/정정의 별도 activation gate는 우회하지 않는다.
4. Credential lifecycle: 정확한 승인 window, 무작위 합성 SCRAM
   secret 및 90초 VALID UNTIL, CONNECTION LIMIT 1, TLS verify-full
   및 channel binding으로 Writer 접속. 잘못된 비밀번호 거부,
   두 번째 물리 연결 거부. 승인된 새로운 합성 일봉을 제한 함수로
   INSERT하고 transaction은 열린 채 유지. 다른 세션에서는
   미커밋 row가 보이지 않는지 확인.
5. Expiry/장애 주입: fixture VALID UNTIL을 과거로 변경, 신규
   로그인 거부 및 기존 session이 계속 살아 있음 입증. owner
   API도 이 상태에서 정상 동작해야 한다. commit 전 supervisor loss
   exception을 주입하고 Writer NOLOGIN PASSWORD NULL, 제거 guard
   거부 확인. 정확한 PID + backend_start + role + database +
   source + backend_type으로 제한한 단일 pg_terminate_backend.
   기존 client SQL 실패, 세션 0, revoked secret 거부, 미커밋
   일봉 rollback 및 synthetic scope 제거 확인. 실제 crash,
   host power loss, hard deadline supervisor는 F4 대상.
6. 원복: credential 없음/세션 0/scope 0 확인 후 legacy HBA bytes,
   SSL OFF 및 setting source/auto.conf override 복구, ACL REMOVE.
   baseline effective ACL/data, 기존 trigger denial, 동일 owner
   API snapshot, 신규 plaintext connection, DB 기동/endpoint 불변.
   기존 auth session은 logout으로 회수한다.
7. 합성 backup/restore: 운영과 동일한 pg_dump custom/no-owner/
   no-acl 및 local Unix folio 접속 옵션, 4MiB 이하의 메모리
   archive를 별도 network=none 빈 PG17로 pg_restore single
   transaction/exit-on-error. SHA256 일치, revision, OID와 무관한
   schema fingerprint (columns/defaults/indexes/constraints/routines/
   triggers), F3C1 baseline preflight, seed data digest, auth session 0,
   audit resolution row 및 immutable trigger 재검증.
   실제 운영 archive/credential/시세 및 파일 백업은 사용하지 않는다.
8. 성공/실패 시 정확한 fixture ID/label로만 container/network/
   volume 및 임시 cert를 정리. 실패 시 disposable 환경 제거이며,
   운영 자동 rollback은 수행하지 않는다.

## 성공 마커

- FOLIOSENTRY_MD08C5F3C3_PRE_CREDENTIAL_FAULT_RECOVERY_PASS
- FOLIOSENTRY_MD08C5F3C3_CREDENTIAL_FENCE_UNCOMMITTED_ROLLBACK_PASS
- FOLIOSENTRY_MD08C5F3C3_BACKEND_MD06_AND_INVERSE_PASS
- FOLIOSENTRY_MD08C5F3C3_SYNTHETIC_BACKUP_RESTORE_PASS
- FOLIOSENTRY_MD08C5F3C3_ISOLATED_INTEGRATED_RECOVERY_PASS

## 한계

신규 통합 CI는 아직 실행 결과 미확인. 실제 운영 credential 발급/
보관/폐기, TLS CA/cert lifecycle, 운영 HBA exact preflight,
기존 full MD06 ledger admission/write, 운영 backup restore 및
실제 Worker+Relay supervisor/deadline/crash는 이번 범위 밖이다.
F3C3는 합성 장애 주입 및 서버에서 제한된 session 종료를 검사하며
실제 운영에서의 강제 종료 승인이나 애플리케이션 commit 증거가
아니다. 기존 운영 활성화 HOLD 유지.


## R1 — CI #550/#551 실패 보존 및 보완

- main CI #550 (49733119325) F3B2: 최초 fixture identity SQL의
  docker/psql 실패. TCP accept만으로 최종 서버 readiness를 판단하던
  부분을 보완한다. 원본 stderr가 출력되지 않았으므로 startup race는
  유력한 가설이며 확정 원인이 아니다. PID 1 postgres 및 고정 Unix
  pg_isready와 TCP readiness를 기존 45초 이내 확인한 후 identity SQL
  1회 실행. 실패 시 고정 분류 코드만 출력. SQL/인증/relay 재시도,
  인증 조건 완화, fallback 및 R6 종료 분류 변경 없음.
- PR #96 CI #551 (49733756720): F3B2/F3C1/F3C2 PASS, F3C3의
  PRE_CREDENTIAL_FAULT_RECOVERY, CREDENTIAL_FENCE_UNCOMMITTED_ROLLBACK,
  BACKEND_MD06_AND_INVERSE PASS. pg_restore 명령과 revision 비교 성공,
  기존 단일 logical schema fingerprint assertion에서 FAIL.
  원본 실패를 PASS로 변경하지 않는다.
- R1: source/restore에서 동일한 catalog read-only snapshot 및
  search_path/timezone/datestyle/문자열 설정을 사용. 기존 relation,
  column/default, index, constraint, routine, trigger 범위 전부
  보존하고 명시적 object key 및 SHA256 manifest로 비교한다.
  누락/추가/변경 객체 모두 FAIL; 최대 30개 차이의 종류/객체 키/
  양쪽 hash만 기록. 실제 schema 차이 원인은 후속 CI 증거 필요.
  데이터 비교 및 기존 ACL preflight/보호 trigger 검사 유지.
- 기존 실패 CI와 실제 통합 성공 마커를 구분한다. R1 신규 CI가
  성공하기 전 F3C3 완료 또는 운영 적용 승인으로 해석하지 않는다.


## R2 — CI #555 manifest key 충돌 및 다중집합 비교

- CI #555 (49734288063), auth-db-migration job 153207622932:
  F3B2 FINAL_POSTMASTER_READY=YES, VERIFIED_TERMINAL_RESET 유지.
  F3C3의 앞선 세 통합 마커 PASS. pg_restore 및 revision 비교 후
  source manifest 생성 중 F3C3_DUPLICATE_SCHEMA_OBJECT FAIL.
  원본 실패 이력 보존. pip editable/Starlette 경고는 원인 아님.
- R1의 (kind, object_key) 유일성 가정이 실제 조회 결과와 불일치.
  충돌 객체의 구체적 종류/이름 및 최초 #551 스키마 차이 원인은
  아직 확정하지 않는다.
- R2는 SQL 범위 및 canonical 설정을 변경하지 않고
  (kind, key, definition SHA256) 전체 레코드의 Counter를 사용한다.
  같은 이름의 다른 정의, 동일 정의의 반복도 각각의 multiplicity로
  보존한다. set/dict overwrite, DISTINCT, 필터 제외는 금지.
  source/restore 양쪽의 전체 digest별 개수가 정확히 같아야 한다.
  차이가 있으면 최대 30개 key/digest/양쪽 count를 출력하고 FAIL.
  양쪽 duplicate key의 종류/이름/개수도 기록한다. 원본 객체 정의,
  row value 및 credential은 출력하지 않는다.
- 신규 helper 및 테스트의 Git blob SHA
  e0d779f5e3ec77a62a75c6b19c4fb56637a37670 /
  4ba980e8e976766696b86ac2cb33497272ada93e 일치 확인 후
  isolated offline pytest 20/20 PASS (0.15s).
  FOLIOSENTRY_MD08C5F3C3_R2_MANIFEST_OFFLINE_PASS.
  순서 차이만 허용, 중복 누락/추가, 동일 key의 정의 변경,
  다른 key, 잘못된/빈 manifest는 모두 거부 또는 불일치 검출.
  임시 검사 디렉터리 정리. 실제 PostgreSQL 통합 CI는 미확인.
- F3C3 데이터 비교, baseline ACL preflight, trigger 검사 및
  fixture cleanup은 그대로 유지한다. F3B2 R6 계약 및 운영 HOLD 불변.


## R3 — CI #559 CHECK 표현식 차이 집중 보완

- CI #559 (49735046155), auth-db-migration job 153212156578:
  FAIL. F3B2 final postmaster/VERIFIED_TERMINAL_RESET 및 앞선 F3C3
  세 마커 PASS. source/restore 양쪽 동일한 Trigger display key
  충돌 1건(각 2개), constraint digest multiset 차이 16개(실제 8개
  constraint의 source/restore 각 1개). 이력 보존.
- 차이 객체: evidence_reference_revision의 event_type/source_kind/
  revision_link, instrument의 market/asset_type, price_bar의 basis,
  price_bar_conflict_resolution의 decision, tracked_instrument의 kind.
  실제 migration DDL 대조 결과 모두 varchar IN (...) 포함.
  재파싱 과정의 배열/cast 표현 차이가 유력한 가설이며,
  원본/복원 의미 동일성은 신규 PG 검사 전까지 확정하지 않는다.
- Trigger display key는 정확히 63자에서 잘렸으며 UNION의 name
  타입 coercion과 정합. 각 object key branch에서 name을 text로
  명시 변환, 원본/복원 full key 충돌이 없음을 강제한다.
  기존 multiset 비교 및 multiplicity는 유지.
- 8개 CHECK만 실제 migration의 독립 기대 표현식과 비교하는
  별도 엄격 proof를 도입한다. raw manifest entry는 정확히 1개,
  catalog digest 일치, CHECK type/validation/inheritance/deferral
  flags 및 참조 column 집합 일치 필수. 원본/복원 각각 실제
  PostgreSQL EXPLAIN VERBOSE JSON projection이 기대 표현식과
  정확히 일치해야 한다. EXPLAIN은 ANALYZE가 아니며 동일
  canonical session setting으로 수행한다.
- PostgreSQL에서 실제 deparsed expression과 독립 DDL expression
  을 동일 타입의 합성 VALUES에서 비교. 허용/비허용/빈 문자열/
  대소문자/공백/NULL 및 revision link 경계 조합을 사용,
  IS DISTINCT FROM으로 TRUE/FALSE/NULL 차이 0을 강제한다.
  기대 truth coverage도 확인. 시장 허용값 변경 negative control
  이 plan과 truth 비교에서 반드시 거부되는지 실검한다.
- 증거가 모두 충족된 8개만 canonical proof digest로 대체;
  raw difference count와 양쪽 개별 proof를 기록. 다른 모든
  relation/column/default/index/constraint/routine/trigger digest
  및 개수는 기존 raw strict comparison 유지. 광범위 cast 제거,
  regex로 표현식 일부 삭제, CHECK 생략, 단순 allowlist PASS 금지.
- F3C3_SCHEMA_DUPLICATE_KEY_COUNT 양쪽 0,
  F3C3_CHECK_NEGATIVE_CONTROL_PASS,
  F3C3_CHECK_MIGRATION_EQUIVALENCE_PASS=8,
  F3C3_SCHEMA_OBJECTS_MATCH 및 기존 복원/통합 마커를 확인해야
  완료 판정 가능. 실제 PG/Docker 실행은 신규 hosted CI에서 확인.
  planner projection + 유한 truth case proof의 범위는 이 8개
  고정 migration CHECK의 회귀 검사이며 범용 SQL 의미 동치
  판정기로 사용하지 않는다.
- 운영 데이터/DDL/HBA/TLS/backup/KIS/Cursor/배포/활성화 없음.
  기존 실패 기록 및 R6 분류 불변, 운영 HOLD 유지.
