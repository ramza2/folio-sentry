# MD08C5-F3B3 — 운영 환경 읽기 전용 인벤토리 후보

## 선행 증적과 작업 경계

- PR #92 squash main: `f5570d8cc72ede612b79dd50d9575eb9406c53e6`.
- PR #92 CI #543 8/8 PASS, 격리 PG17 TLS/HBA 검사에서
  VERIFIED_TERMINAL_RESET 및 CI_ADMISSION_ONLY=YES 확인.
  원본 STREAM_FAILED/ECONNRESET와 이전 실패 이력은 그대로 보존한다.
  실제 운영 정상 종료/DB commit/실행 승인으로 해석하지 않는다.
- 2026-12-16 MD06 R5 실검 증적 기준 운영 checkout
  `b7cc604858cf3bbff35167f1a553be01a1399e83`,
  DB revision `20261210_conflict01`. 이전 F3A는 2026-12-08
  revision 20261123_quality02의 역사적 비교값이다.
- F3B3는 조사 도구 개발/검증 후보일 뿐이다. 실제 MiniPC 실행은
  대상 commit 및 blob 확인 후 별도 승인. 운영 DB/HBA/TLS/Role/
  credential/서비스/스케줄러/백업 변경, 실 KIS, Cursor, 배포,
  MD08 활성화 모두 금지한다.

## 조사 대상 및 출력

| 항목 | 수집 범위 |
| --- | --- |
| Host/checkout | ramza, ramzaminiserver, /home/ramza/folio-sentry, main 및 위 운영 SHA 고정 |
| Docker | foliosentry-prod의 db/backend 각 1개, 건강·image·container·시작 시각·restart count·working_dir 고정, DB host publish 금지 |
| Private endpoint | foliosentry-prod_private NetworkID/EndpointID/IPv4/prefix, 검사 전후 동일성 |
| SQL 연결 | 기존 백업과 동일한 로컬 Unix folio/folio, -X -w, 최소 env, 비밀번호 조회 없음, 기존 역할만 사용 |
| DB 경계 | PG17, 지정 revision, 기존 superuser 여부, read-only repeatable read, statement 5s/lock 1s |
| ACL | F3A의 PUBLIC CONNECT/TEMP/CREATE, 다른 DB CONNECT 수, schema/table/column/routine/default ACL 및 후보 role/schema 변화량 |
| 기존 객체 | allowlist의 owner/RLS/trigger 수, 후보 role이 이미 있는 경우 유효 table/column 및 DB/schema 권한 |
| Routine | MD06 conflict guard만 이름 분류, 기타 OID·언어·SECURITY DEFINER·owner·catalog dependency 수, 본문 미출력 |
| HBA | 기본 파일 경로 여부, 파일 수, 파싱 오류 수, 규칙 순번·줄번호·파일 ID, 제한된 DB/role selector 분류, 숫자 주소/netmask·auth method·option 수 |
| TLS | ssl/min/max, cert/CA 설정 여부, password_encryption, 관련 pending_restart |
| 연결 의존성 | folio DB의 기존 세션 유형·SSL·허용된 역할의 peer IP/수, backup의 기존 Unix 연결 경로 유지 |

실제 시세·보유·세션·인증 테이블 레코드는 읽지 않는다. revision
한 행과 PostgreSQL catalog/view만 조회한다. HBA 원문/인증 옵션 값,
오류 원문, 임의 Role/DB 이름, routine body, 개인키·비밀번호·환경변수
원문은 출력하지 않는다. 출력에는 내부 IP와 Docker ID가 포함되므로
개인 운영 증적으로만 취급한다.

## 실행 및 실패 처리

- `scripts/md08f3b3-db-inventory.sql`은 운영 DDL이나 migration이
  아니다. `BEGIN ... READ ONLY` 후 `ROLLBACK`, SQL complete marker.
- `scripts/md08f3b3-db-inventory.sh`는 실행 확인 인자와 승인된
  전체 commit SHA를 요구한다. SQL blob
  `c06624443b64c90fedab213dfb53fbff6a1dc946` 고정.
  Wrapper blob `4b2bb74069bcad23f786b71c356e7488afdc6e8f`.
  향후 사용자 승인 시 해당 main commit의 wrapper/SQL blob을
  확인하고 기존 운영 checkout을 fast-forward하지 않은 채
  git show로 검토된 도구만 실행하는 별도 명령을 제공한다.
  이 도구 자체는 fetch/checkout/배포하지 않는다.
- 이미지/경로/branch/스키마/접속 역할/endpoint 불일치,
  중복 컨테이너, 권한 부족, timeout, SQL 오류 등은 HOLD.
  역할/ACL drift는 조사 결과로 보고하며 자동 수정하지 않는다.
  HBA/TLS 검사 권한이 없다면 sudo/SET ROLE/관리자 재접속 금지.
- 완료 마커 `FOLIOSENTRY_MD08C5F3B3_INVENTORY_COMPLETE`는
  수집 완료에 한정하며 `ADMISSION=HOLD_PENDING_REVIEW`를 유지한다.
  이전 PASS 검사·백업·KIS 호출을 다시 수행하지 않는다.

## 검증 및 남은 제한

CI는 기존 postgres:17-alpine 이미지를 사용한 별도의 network=none,
tmpfs 데이터의 일회용 DB에서 SQL을 직접 실행한다. 합성 revision,
역할/ACL/객체와 비공개 sentinel을 사용한다. SQL 성공·ACL delta·
유효 column 권한·HBA/TLS 메타데이터, 비공개 값 미출력, read-only
write 거부, 잘못된 DB/role/revision 거부, shell 구문/무승인 실행
차단 및 소유 컨테이너 정리를 검증한다. 이 CI는 운영 호스트의
Docker pin/health와 실제 DB/HBA 상태를 증명하지 않는다.

HBA view는 디스크상의 현재 파일 해석이며, 실행 중 적용 규칙과의
동일성 또는 첫 매칭 인증 성공을 보증하지 않는다. 이름·정규식/
그룹/복합 selector는 의도적으로 축약하므로 정확한 규칙 해석,
custom 경로, include 구조 및 실제 적용 가능성은 별도 로컬 검토.
인증서 설정 여부만 수집하고 유효기간·체인·SAN은 NOT_VERIFIED.
현재 MD08 Relay가 배포되지 않았으므로 실제 미래 source IP는
NOT_DEPLOYED_NOT_VERIFIED; 기존 backend IP를 대신 사용하지 않는다.
세션 집계는 순간 관측, catalog dependency는 실제 호출 의존성의
완전한 증거가 아니다. 설치/회수/롤백 후보(F3C)는 조사 결과
검토 및 별도 승인 이후에만 진행한다.

작성 시점: 운영 검사 미수행, 신규 격리 CI 미확인.
