# MD08C5-F2-C1 — PostgreSQL 고정 연결 경계 (offline)

기준 main eda65b7, CI #473 SUCCESS. C 단계 중 DB 연결 대상
검증/Relay 구현만 포함한다. C2에서 실제 PostgreSQL fixture 및
최소 권한 계약을 검증할 때까지 운영 연결과 DDL은 금지한다.

## 대상 고정 및 재검사

- compose.production.yml 기준 project=foliosentry-prod, service=db,
  network=foliosentry-prod_private(bridge), port=5432, traefik=false.
  실제 MiniPC의 값은 아직 재확인하지 않았다. 변경/불일치 시 차단.
- 승인된 host admission에서 획득한 정확한 full container ID,
  image digest ID, network ID, endpoint ID, IPv4 및 prefix로 pin을
  구성하는 계약. short ID, hostname, 임의 destination 금지.
  사설 IPv4는 RFC1918 범위만, subnet도 해당 범위 내에 포함되어야
  하며 network/broadcast 주소는 거부. IPv6/host network 미지원.
- 정확한 local Docker socket과 고정 inspect argv, full ID만 사용.
  container 및 network의 필수 메타데이터만 format projection으로
  조회; Config.Env, command, mount/secret 파일, 전체 network member
  목록을 읽거나 출력하지 않는다. timeout/실패/비정상 JSON 차단.
  출력 크기 16KiB 상한 검사는 subprocess 반환 후 적용하므로,
  악의적 daemon 출력에 대한 streaming 메모리 상한은 아니다.
- running/healthy, nonprivileged, no host port publish, 하나의
  지정 private network만 연결, project/service/network labels,
  bridge/local 및 두 inspect 결과의 endpoint/prefix 일치 확인.
- TCP connect 전후에 container와 network를 각각 재검사한다.
  한 numeric IPv4:5432 연결만 허용, 실제 peer 검사, timeout 및
  post-connect 재검사 실패 시 socket close, 자동 재시도 없음.
  두 번의 검사가 inspect와 connect 사이의 원자적 identity
  binding을 보장하지는 않는다. 이후 운영 admission 및 생명주기
  정책과 함께 실제 MiniPC에서 검증해야 한다.

## Relay

- PostgreSQL 표준 Unix socket 이름 .s.PGSQL.5432 고정.
  F2-A 공통 0700/0600, peer UID, inode, 제한된 buffer/byte/
  connection/idle/deadline, 양방향 half-close 및 정리 재사용.
- DNS 조회 없음, caller destination/factory 인자 없음. 연결
  준비에 최대 5초(공통 run deadline 이하), D에서 외부 hard
  watchdog과 통합해야 함. 실제 DB 접근은 F2C1 live constant
  False로 bind/inspect/dial/forward 모두 차단.
- PostgreSQL protocol 중계는 읽기 전용이 아니다. SQL 종류 제한,
  데이터 접근 정책 및 인증은 DB 권한과 client에서 별도 보장해야
  한다. 이 Relay 자체는 SQL filter 또는 인증 서버가 아니다.

## C2 권한 설계 선행 이슈 (현재 코드 근거)

현재 compose의 POSTGRES_USER=folio는 초기 bootstrap 계정일 수
있으며 실제 role 권한을 아직 조사하지 않았다. 기존 비밀번호를
Collector에 재사용하지 않는다.

1. md08_instrument_resolve.resolve_bound_pilot_from_session은
   Instrument와 TrackedInstrument 전체 ORM 객체를 SELECT한다.
   tracked_instrument에는 quantity, average_cost, memo 등이 있다.
   최소 권한을 위해 tracking 존재/ID만 조회하도록 변경하고,
   전체 active tracked count(KR/US)는 instrument.market/active와
   tracked_instrument.instrument_id만 필요하도록 유지한다.
2. md08_long_history_collector.revalidate_instrument_row의
   SELECT FOR UPDATE는 PostgreSQL에서 SELECT 외 UPDATE 권한을
   요구한다. 단순 SELECT grant만으로는 기존 저장 계약을 만족하지
   못한다. 기존 lock 제거 또는 broad UPDATE 부여를 금지한다.
   좁은 SECURITY DEFINER row-lock 함수(고정 search_path,
   pilot/identity 제한, PUBLIC EXECUTE 금지, 별도 최소 권한
   함수 소유자)를 후보로 하고 실제 PostgreSQL에서 검증한다.
3. price_repository._insert_validated는 Instrument 조회,
   price_bar INSERT ON CONFLICT DO NOTHING RETURNING id,
   기존 price_bar SELECT와 savepoint를 사용한다. 기존 데이터
   UPDATE/DELETE, finality 변경은 필요하지 않다. pilot/RAW/KIS/
   PARTIAL/nonfinal/source_observed_at NULL 범위의 INSERT와
   중복 비교 조회만 허용하는 정책을 실제 DB에서 검증한다.
   RLS 또는 제한 함수 도입이 기존 MD05/MD06/API 및 DB owner에
   미치는 영향을 확인해야 한다. 지금은 정책 후보이며 DDL 없음.
4. 별도 LOGIN role, NOINHERIT/NOSUPERUSER/NOCREATEDB/NOCREATEROLE/
   NOREPLICATION/NOBYPASSRLS, DB CONNECT/schema USAGE 및 필수
   column/operation만 후보. PUBLIC/role membership/inherited grant,
   schema CREATE, TEMP, functions EXECUTE 등 유효 권한까지 점검.
   파일 기반 별도 credential은 최소 권한/승인 전 미생성.
5. C2는 synthetic PostgreSQL에서 정상 resolver/count/row-lock/
   insert/replay, private holding columns/auth tables read 차단,
   UPDATE/DELETE/DDL/타 종목/비RAW 범위 차단, 기존 권한 불변
   및 실제 libpq Unix socket 통신을 확인해야 한다. 운영 DB
   역할 생성/변경, 기존 계정 변경, secret 읽기/쓰기 금지.

## 검증 및 잔여

66개 신규 pytest: pin 및 projection 계약, 잘못된 identity/network/
port/health, inspect argv/timeout/JSON, pre/post connect identity
변화, 단일 dial 및 실패 정리, 기본 gate, 실제 Unix socket에서
loopback TCP fixture까지 양방향 합성 bytes 통신. 실제 PostgreSQL
인증/권한/SQL은 이번 테스트에 포함하지 않는다. Docker inspect,
외부 TCP, 운영 DB 연결은 실행하지 않는다. CI 결과 별도 확인.

F2-C2 실제 격리 PostgreSQL 및 최소 권한, F2-D Launcher/Watchdog/
deadline/registry/cleanup, F3 MiniPC 검증 후 별도 운영 활성화
승인 필요. 기존 운영 코드, DB, timer, container, compose 불변.
