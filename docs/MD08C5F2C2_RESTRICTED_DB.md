# MD08C5-F2-C2 — 제한된 DB 쓰기 권한 후보 및 실제 격리 검증

기준 main 8c0de74 / CI #475 SUCCESS. C1의 Relay에 이어 DB 권한
후보와 실제 PostgreSQL CI 검증을 추가한다. 운영 DB DDL, role 생성,
credential 변경, runtime 연결 및 활성화는 이 PR에 포함하지 않는다.

## 최소 권한 후보

- 기존 resolver는 Instrument.id/market/exchange_mic/normalized_symbol/
  currency/active만 SELECT하고 TrackedInstrument는 join 조건의
  instrument_id만 사용한다. 수량/매입가/메모/알림 설정 조회를 제거.
  MD06 대상 수 계산은 기존 aggregate 쿼리 유지.
- folio_md08_writer LOGIN: NOINHERIT/NOSUPERUSER/NOCREATEDB/
  NOCREATEROLE/NOREPLICATION/NOBYPASSRLS. 제한된 column SELECT와
  전용 함수 EXECUTE만 부여. 기존 folio role 미변경.
- folio_md08_definer NOLOGIN: 동일한 제한된 속성. instrument.id
  UPDATE 권한은 FOR UPDATE 행 잠금에 필요한 최소 column 권한으로
  definer에만 부여. price_bar SELECT/INSERT, 제한된 종목 SELECT.
  worker에 직접 price_bar SELECT/INSERT/UPDATE/DELETE 금지.
- 고정 SECURITY DEFINER 함수: qualified relation/function schema,
  고정 search_path=pg_catalog,pg_temp, PUBLIC EXECUTE 회수, 동적 SQL
  없음, schema CREATE 임시 부여 후 회수. 활성/추적 종목 두 개
  (005930/XKRX/KRW, AAPL/XNAS/USD)의 일치하는 ID만 허용.
- 기존 행 잠금 유지, 함수 반환 후에도 outer transaction 끝까지
  유지. 입력 날짜/수치/fetched_at 기본 범위와 nonfinal RAW/KIS/
  PARTIAL/source_observed_at NULL 고정. 기존 INSERT DO NOTHING
  및 동일 OHLCV 중복 확인, 충돌은 fail closed. Python에서도 기존
  validate_reference_batch 및 200개 상한/365일 pilot identity 확인.
  nested transaction으로 batch 전체 rollback, caller가 commit 소유.
- exact approved job/window/date range, request budget, MD06 lock,
  progress and commit proof는 기존 controller에서 유지해야 한다.
  이 함수 단독으로는 승인된 정확한 window나 365일 날짜 범위를
  DB에서 강제하지 않는다. DB role 자체로는 제한된 instrument
  identity와 tracked IDs를 다른 종목까지 조회할 수 있으며 보유
  수량/매입가/메모는 조회할 수 없다.
- 기존 공유 price_bar에 RLS를 일괄 적용하지 않고 제한 함수를
  후보로 선택했다. 기존 MD05/MD06/API/DB owner 동작 변경 없음.
  기존 collector persistence 경로를 전환하지 않았다.
  candidate wrapper는 CI 전용 env/database/user 및 false activation
  상수를 검사하고 운영 실행을 차단한다. DDL은 명시적 fixture
  script만 실행한다. 별도 승인 없이 운영 Alembic에 추가하지 않는다.

## 실제 CI PostgreSQL 검증

기존 GitHub Actions auth-db-migration 서비스에 단계를 추가.
기존 synthetic folio_ci service 내 **새 DB folio_md08_c2_ci**
및 두 role이 없음을 확인한 경우에만 생성. 기존 CI DB에는
테스트 데이터/DDL을 쓰지 않는다. 동일 Alembic schema를 별도 DB에
설치하고 fixture에 한해 PUBLIC DB/schema grants를 회수한다.
임의 호스트/DB/계정/실비밀번호 접근은 허용하지 않는다.
CI 종료 시 생성한 DB와 role만 삭제. 실패 시 CI gate 실패.
- 실제 임시 비밀번호(파일 0600) 및 libpq 인증.
- 표준 Unix socket → 실제 공통 pump → loopback TCP → PostgreSQL.
  CI fixture에서만 live gate/DB pin/dial 대체. production Docker
  inspect 및 bridge endpoint는 아직 미검증.
- 실제 worker 로그인, column grant, KR/US count, 양쪽 pilot resolve,
  nonpilot 차단, private holdings/auth/price read 및 DDL/DML 거부,
  definer SET ROLE 거부, role 속성/membership 검증.
- 실제 SQL 함수의 행 잠금 타 세션 lock_timeout, insert/replay,
  잘못된 종목/날짜/수치/시간 차단 및 conflict batch rollback.
  실제 stored values/최초 fetched_at/보유 데이터 유지 검사.
- 일반 pytest 9개 추가, 기존 regression 유지. workflow 변경으로
  impact router는 전체 job을 실행하도록 유지한다.

## 운영 전 남은 검증

CI의 PUBLIC 회수는 격리 fixture 전용이다. 운영 cluster 내 다른
database CONNECT, PUBLIC 및 상속된 권한, schema CREATE/TEMP,
함수 EXECUTE, 기존 role membership/ownership 등을 별도 읽기
전용 조사 후 안전한 provisioning/rollback을 승인해야 한다.
기존 계정/권한 일괄 회수 금지. 실제 MiniPC의 DB endpoint,
PostgreSQL auth/HBA, 신뢰된 socket/secret mount, 동시성 및
relay lifecycle은 F2-D/F3에서 검증한다. 실제 secret 생성과
운영 DDL은 독립 승인 대상이다. CI 성공 전 PASS 주장 금지.
