# MD08C5-F3C1 — 최소권한 설치·회수·롤백 격리 후보

## 기준 증적

- main `80f9d65c90621371b6d78b53001afc53b287e1e9`, 병합 후 CI #546 SUCCESS.
- 2026-12-16 F3B3-OPS 사용자 실검:
  `FOLIOSENTRY_MD08C5F3B3_OPS_INVENTORY_COMPLETE`,
  PostgreSQL 17.12 / revision 20261210_conflict01 / 기존 folio superuser,
  writer·definer·md08_restricted 미생성, 기존 보호 객체 9개 존재.
  PUBLIC CONNECT/TEMP 각 1, CREATE 0, public schema USAGE,
  PUBLIC relation/column grants 0, explicit default ACL 0.
  Routine EXECUTE 1→2, SECURITY DEFINER PUBLIC EXECUTE 0.
  OID 24676 MD06 guard 4개 trigger, OID 24644 기타 1개 trigger.
  기존 migration 소스상 후자는 MD04C4 guard와 정합하나 실제 운영
  함수 이름/정의 대조는 미검증. OID는 다른 환경에 재사용하지 않는다.
  HBA 7개/파싱 오류 0, DB SSL OFF, 기존 TCP app 및 local backup 경로.
  운영 checkout/endpoint 불변, 신규 백업·배포 없음.
- PR #92 R6의 VERIFIED_TERMINAL_RESET / CI_ADMISSION_ONLY 분류와
  과거 실패 이력 보존. F3C1은 TLS 종료나 운영 수집 성공 판정 변경이 아니다.

## 승인 범위 및 변경 후보

모든 SQL은 backend/scripts의 **CI 전용** 후보. 고유 Docker 컨테이너
(network=none, no published port, tmpfs PGDATA)만 사용한다.
실제 Alembic migration을 offline SQL로 생성해 지정 revision까지 적용.
합성 데이터만 사용한다. 운영 연결·DDL·배포·백업·KIS·Cursor 금지.

| 대상 | 후보 |
| --- | --- |
| folio | 기존 관리자·앱·백업 역할 불변 |
| PUBLIC CONNECT/TEMP/USAGE | 유지. TEMP 허용을 모든 DDL 차단으로 해석하지 않는다 |
| PUBLIC routine | 아래 두 고정 signature EXECUTE만 회수 |
| writer | NOLOGIN, NOINHERIT, non-superuser, no membership, connection limit 1 |
| definer | NOLOGIN, 최소 SELECT/INSERT 및 지정 row-lock column 권한 |
| md08_restricted | 기존 CANDIDATE_SQL 재사용, 승인 범위 빈 상태, 두 고정 SECURITY DEFINER 함수 |
| 권한 회수 | 명시적 역순 DROP/REVOKE, 두 함수 PUBLIC EXECUTE 복원, DROP ROLE. CASCADE/DROP OWNED 금지 |

두 PUBLIC 함수 후보:
- public.folio_md04c4_block_reference_mutation()
- public.folio_md06_block_conflict_mutation()

실행 전 fixture DB/role/Unix route/PG major/revision, 후보 객체 부재,
기존 PUBLIC ACL, 정확한 두 invoker trigger 함수와 owner/ACL/trigger
attachment를 확인. 예상 밖 권한이나 객체가 있으면 fail closed.
설치 및 회수는 각각 한 transaction에서 실행하고 lock/statement
timeout을 적용. 운영 설치용 script 또는 migration은 만들지 않는다.

## 격리 검증 계약

- 정확한 schema revision을 실제 migration으로 구성.
- 합성 기존 auth/portfolio/price/evidence/conflict/resolution row 보존.
- 기존 후보 role/추가 PUBLIC function/권한 drift/revision mismatch 거부.
- 설치 마지막에 강제 division-by-zero를 주입하여 role/schema/ACL
  전부 rollback되는지 확인.
- 설치 후 후보 role 속성·membership·유효권한, PUBLIC TEMP 유지,
  신규 함수 SECURITY DEFINER/owner/search_path/PUBLIC EXECUTE 금지.
- 기존 folio 접속에서 보호 Trigger UPDATE/DELETE 및 MD06 TRUNCATE
  거부를 실제 실행. 기존 가격 수정은 rollback transaction 안에서 확인.
- Writer·Definer NOLOGIN 접속 거부. Writer만 fixture local trust
  경로에서 잠시 LOGIN 후 읽기 허용/민감 데이터·영구 DDL·SET ROLE/
  scope 직접 접근 및 기존 trigger function 사용 거부 확인.
  TEMP shadow approved_window로 scope_matches를 우회하지 못해야 한다.
  비밀번호 발급/운영 credential lifecycle 또는 TLS 검증은 아니다.
- LOGIN 상태/활성 scope/잔류 세션/예상외 객체에서는 회수 금지.
  테스트에서 생성한 scope만 삭제하고 NOLOGIN/세션 0 확인.
- 회수 transaction 마지막에도 고의 오류 주입: 설치 상태 보존.
  정상 회수 후 신규 role/schema 없음, 기존 effective ACL·함수 정의·
  trigger fingerprint 및 합성 데이터 일치, 기존 보호 동작 재확인.
  NULL ACL과 동등한 explicit ACL의 내부 표현 차이는 허용.
  실제 운영의 모든 raw catalog metadata bitwise 복구를 보증하지 않는다.
- 정확한 label/CID의 일회용 컨테이너·볼륨만 정리 후 최종 marker.

## CI 마커

- FOLIOSENTRY_MD08C5F3C1_ATOMIC_INSTALL_ROLLBACK_PASS
- FOLIOSENTRY_MD08C5F3C1_INSTALL_AND_EXISTING_TRIGGER_PASS
- FOLIOSENTRY_MD08C5F3C1_TEMP_AND_REVOKE_GUARDS_PASS
- FOLIOSENTRY_MD08C5F3C1_EXPLICIT_REVOKE_ROLLBACK_PASS
- FOLIOSENTRY_MD08C5F3C1_ISOLATED_LIFECYCLE_PASS

작성 시점 실제 PG 검증 미수행. 기존 CI gate는 변경하지 않고 신규
격리 step만 추가. F3C2는 TLS/HBA 후보 및 기존 TCP/Unix 호환성,
F3C3는 통합 복구/credential/session/backup 회귀 검증 대상이다.
실제 운영의 두 함수 식별과 effective ACL/의존성 재확인, 인증서,
loaded HBA, 실제 Relay source는 별도 승인 전 HOLD.
운영 설치·회수·MD08 실행 승인으로 해석 금지.
