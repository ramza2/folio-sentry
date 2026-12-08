# MD08C5-F2-D4 — 운영 연결 준비 / 승인 Window / Secret / 공통 Deadline

기준 main 8122c2c, CI #485 SUCCESS. 운영 활성화 없이 실행 경계의
후보를 구현하고 실제 격리 PostgreSQL 및 모의 Docker Runner에서 검증한다.
운영 데이터, 권한, 서비스, 비밀번호, KIS 호출은 변경·조회하지 않았다.

## DB 자체 승인 범위

- C2 후보 DDL에 관리자 소유 단일 approved_window를 추가한다.
  approval/job/attempt, 종목 UUID, 정확한 365일 범위, 현재 Window,
  만료 시각을 기록한다. 기존 Planner는 종료일 기준 역방향으로
  최대 100일씩 분할하고 가장 오래된 Window부터 실행한다.
  DB CHECK가 이 정렬과 경계를 강제한다.
- Worker는 테이블 직접 읽기/쓰기/삭제 권한 없음.
  Definer만 읽기 및 행 잠금용 최소 UPDATE(singleton) 권한.
  scope_matches는 정확한 승인/Job/Attempt/Window를 확인하고 행 잠금.
  write_bar는 단일 승인 범위 행을 잠근 뒤 기존 종목/품질/충돌 검증,
  날짜·종목·만료 재확인 후 저장한다. 운영 DDL/migration이 아니다.
- 기존 Collector의 명시적 CI 제한 저장 모드에서 HTTP 전,
  실제 저장 또는 빈 Window Commit 직전에 scope_matches를 호출.
  기존 MD06 -> Progress -> KIS Lock, 요청 제한, Intent 및
  Commit 이후 Progress 전이를 유지한다. 일반 경로는 변경 없음.
- 직접 SQL 호출은 현재 관리자 발급 Window의 종목/날짜/만료를
  벗어날 수 없으나 호출자별 job/attempt 인증 자체는 아니다.
  운영에서는 매 실행의 단일 전용 접속, Secret 수명 및 Role
  관리와 만료/회수·재처리 승인 정책을 별도로 확정해야 한다.
  만료 검사는 statement 시점이며 DB commit의 독립 강제 종료가 아니다.

## 전용 DB 연결 후보

- CI 전용 open_ci_worker_connection. 고정 DB/Role/Port/Unix directory.
  0700 canonical dir, worker-secret 0600 regular same-owner nlink=1,
  O_NOFOLLOW/O_NONBLOCK, read size/content/identity revalidation.
  환경의 PG* override는 차단. 고정 libpq parameter, 2초 connect,
  statement/lock timeout, NullPool, 한 번만 물리 접속을 허용.
  실제 socket peer UID/identity, DB current_user/session_user/name 검사.
- D3 실제 Collector 격리 시험의 세 번째 PostgreSQL 접속을 이
  연결 후보로 교체. 기존 C2 접속/권한/롤백 시험은 유지.
  Secret 실제 값이나 원시 연결 예외는 출력하지 않는다.
- 운영 Secret mount 후보 /run/md08-db/worker-secret. 이번 변경은
  운영 mount/Role/Secret 파일 생성이나 실제 DB 연결을 수행하지 않음.
  PostgreSQL relay의 host-to-private-DB TCP 구간 암호화/HBA 및
  역할 유효 권한은 실제 운영 사전조사 필요.

## Launcher deadline

- 기존 D2 synthetic_relays 모드에서 준비된 모의 systemd fact만 사용.
  canonical registry 및 공통 launcher flock 안에서 HostAdmission을
  최초, relay 준비 후 create 전, 마지막 start 직전 재검증한다.
  기존 외부 monotonic deadline을 그대로 사용하고 snapshot digest
  변경 시 차단. 동일 host deadline을 PID1에 전달하고 probe 전용
  synthetic 모드에서만 받아들인다. 이전 non-relay synthetic 및
  운영 활성화 차단 유지.
- 3개 신규 회귀: 최초/relay 준비 후/컨테이너 생성 후 admission
  실패. 기존 D2 실제 local child 및 모의 Docker runner 회귀 유지.
- 이 경로는 여전히 합성 byte probe + SQLite 컨테이너 계약이다.
  D3 actual TLS/DB Collector test는 별도의 in-process CI 증거.
  두 경로가 동일 실제 Docker Worker에서 연결됐다고 주장하지 않는다.

## 운영 읽기 전용 ACL 사전점검

scripts/md08f2d4-db-acl-preflight.sql: BEGIN READ ONLY, 고정 folio
DB/user 검사, timeout, schema revision, 두 후보 Role 및 membership,
PUBLIC database CONNECT/TEMP/CREATE 및 다른 DB CONNECT 개수,
schema/table/column/routine/default ACL 요약, ROLLBACK.
개인 row, auth, 보유정보, 실제 Secret 또는 다른 DB 이름 출력 금지.
운영에서 실행하지 않았음. 실제 MiniPC 대상과 DB 컨테이너 ID,
이미지, network pin, 현재 운영 버전 및 타이머 상태를 확인하고
읽기 전용 실행 범위 승인 후 수행한다.

조사 후 결정: 현재 DB에서 PUBLIC 및 유효 grants의 영향 검토,
기존 서비스 권한을 훼손하지 않는 HBA/전용 DB 접속 제한 및
최소 권한 설치/회수 계획, 기존 역할이 존재하면 자동 수정 금지.
새 역할/스키마 생성, scope 발급, credential 생성, DDL 적용,
기존 PUBLIC revoke, HBA 변경 등은 각각 검토와 운영 승인 필요.
사전점검은 전체 ACL 증명이 아니라 추가 판단용 메타데이터이다.

## CI

기존 1088개 + 18개 단위/감독 테스트 기대. 실제 PostgreSQL CI에서
기존 C2, D3 마커 및 다음 마커 필수:
- FOLIOSENTRY_MD08F2D4_DB_WINDOW_SCOPE_PASS
- FOLIOSENTRY_MD08F2D4_WORKER_SECRET_UNIX_DB_PASS
직접 SQL 범위 위반, 잘못된 approval/job/attempt/종목/window,
만료/누락 scope, 직접 scope mutation 차단, 동시 scope 변경 잠금,
기존 replay/rollback, D3 end-to-end 실제 저장 확인.
CI 실행 전 성공 주장 금지.

## 남은 활성화 경계

D4 후보는 live gate를 열지 않는다. 실제 운영 전 필요한 일은
MiniPC 읽기 전용 사전조사와 다음 실행 계약의 완성/검증이다.
1. 고정 DB endpoint pin, 실제 Docker mount/UID/cgroup, host/daemon
   장애·TERM/KILL/reap 및 absolute deadline 증거.
2. 운영 전용 DB Role/HBA/ACL/Secret 설치·롤백 승인 및 검증.
3. 실제 고정 Relay 자식 프로세스와 sealed Worker를 하나의
   registry/common flock 감독 경로로 연결; DB 단일 물리 연결 및
   현재 승인 scope를 이용, KIS cached token only, no retry.
4. 격리 acceptance 이후 실제 1Y pilot 실행 별도 명시 승인.
D4 PR은 production launcher 실행 코드/운영 TLS/DB live gates를
활성화하지 않으며 실제 시세 수집이나 배포 승인이 아니다.
