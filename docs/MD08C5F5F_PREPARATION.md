# MD08C5-F5F MiniPC 전환 준비

기준 main 3b16b268, 운영 b7cc6048. 기존 F3·F4·F5A-R1·F5B2-R7·F5C·F5D-R2
185 PASS 및 이전 HOLD를 이력으로 유지한다. F5E의 기준선 일치와 18개 미준비 항목을
분리한다. F5E에서 관측한 50,267초는 새 실행에 사용할 수 없다.

## 오프라인 사용

저장소 루트에서 기존 F5E 출력 중 F5E_READONLY_UTC부터 마지막 BASELINE_MATCH까지를
표준 입력으로 전달한다. 과거 결과를 재분류하는 용도다. history는 선택 필드의 식별값이며
원문 서명이나 승인용 digest로 사용할 수 없다. 출력은 항상 운영 HOLD다.

    PYTHONPATH=backend python3 -B -m app.md08_f5f_prepare < f5e-output.txt
    python3 -B -m unittest discover -s backend/tests -p 'test_md08f5*.py'

## 별도 현장 준비 조건

| F5E 분류 | F5F 확인 방법 | 현장에 남은 작업 |
|---|---|---|
| 전용 실행 환경 2 | dedicated_environment | Python 3.12 이상 격리 venv에 검토한 backend 패키지와 의존성을 설치하고 -I로 구동한다. 시스템 패키지나 PG 환경변수에 의존하지 않는다. |
| MD06 Projection 1 | prerequisites와 기존 SupervisorHost.snapshot | 기존 publish_md06_ro_projection 경로에서 게시한다. 관측 파일과 ops-link, generation을 함께 준비한다. 임의 파일 복사나 빈 디렉터리로 대체하지 않는다. |
| 신뢰·증적·검사기 6 | staged_review, independent_checks, writer_receipt | root 검토 SHA, 운영자 전용 review.json과 evidence.json, 독립 검사기 디렉터리 및 실제 연결 영수증을 별도로 준비한다. |
| 인증서 4 | certificate | 기존 공개 CA·leaf PEM, 정확한 DNS SAN md08-db.internal, DB가 읽는 동일한 인증서와 별도 보호된 키가 필요하다. 키의 소유권과 모드 및 실제 쌍 일치는 현장 검증한다. |
| 소켓·설정 매핑 4 | layout, docker_map, mapped_bytes | 아래 전용 디렉터리와 별도 include 구성을 사전 준비한다. |
| ACL·TLS 전환 1 | 기존 transition 및 rollback_config_only | 별도 검토와 승인 후에만 적용한다. |

## Docker 경계

bootstrap(plan)은 F5E의 7개 규칙과 원문 해시를 확인하고 변경 전후 바이트와 include,
디렉터리 매핑 후보를 메모리에 반환한다. 자동 설치·재시작·Compose 변경은 없다.
기존 PGDATA를 직접 편집하지 않는다. 검토한 DB 전체 CID를 review.db_cid에 고정한다.
DB 재생성 시 새 CID와 경로를 재검토한다. 기존 운영 이미지가 달라져도 중단한다.

- /run/folio-sentry/pg-admin은 ramza 전용 0700이다. 하위 socket 디렉터리만
  DB의 /var/run/postgresql로 RW 공유한다. DB의 소켓 생성 권한과 ramza 접속 권한을
  확인한다. local trust 소켓이 다른 사용자나 컨테이너에 노출되면 중단한다.
- /home/ramza/.config/folio-sentry/pg-managed 전체를 컨테이너의 동일 경로에 읽기 전용으로
  매핑한다. hba_file은 pg_hba.conf를 가리키며 md08-tls.conf를 필수 include로 단 한 번
  로딩한다. 최초 내용은 ssl = off와 줄바꿈이다. 원본 설정과 재기동 원복 절차를 먼저 확보한다.
  F5D의 ramza 소유 0600 파일을 PG도 읽을 수 있는 UID 매핑이 필요하다. 일반 bind에서
  PostgreSQL UID가 다르면 HOLD다. 호스트와 DB의 접근 권한을 넓히지 않는다.
- /run/folio-sentry/pg-certs를 /run/md08-tls로 읽기 전용 공유한다. 서버 키는 DB 전용으로
  보호한다. 루트 신뢰 파일과 /run 하위 경로는 재부팅 후에도 별도로 검증해야 한다.
- 관리자는 로컬 Unix 소켓과 PG17 system_identifier를 대조한다. Docker inspect는 메타데이터
  확인에만 사용한다. 예전 db_cid 없는 Pending의 회수에만 기존 고정 소켓을 유지한다.

## 독립 검사 및 복구

별도 신뢰 검사기가 reload 이후 시작 시각을 기록하고 실제 backend, md06, backup의 새
읽기 전용 연결을 유지한 채 independent_checks에 전달한다. review.clients는 각 이름별
user, address(로컬은 null), ssl 부울을 고정한다. 관리 연결은 같은 클러스터여야 한다.
5초 이내에 PID·시각·주소·TLS와 설정 세대를 대조한 결과만 root 소유의
/run/folio-sentry/<review SHA>.probe로 게시한다. 여기서는 연결 생성이나 파일 게시를
수행하지 않는다. 검사기 설치와 운영 인증정보 연동은 별도 작업이다.

ACL 적용 전에는 세 연결만 확인한다. 실행 전에는 별도 connections.json에 기존 8개 검사 외
observed(Unix 초), pg_client_addr, leaf_sha256, db_cid가 필요하다. 설치 후 PG에서 관측한
송신 주소와 실제 DB Relay의 bind 주소가 일치해야 한다. 영수증은 600초 이내만 인정한다.
인증서 불일치, 평문·다른 주소·복제 접속 거절은 실제 독립 검사로 입증해야 한다.
기존 평문 2개 세션에 대한 영향과 새 연결 전환은 별도 확인한다.

recovery는 기존 Pending 대조를 우선한다. 정확한 설치 ACL과 후보 파일 쌍이면 전체 원복,
PREFLIGHT 통과 후 부분 교체이면 설정 전용 원복을 검토한다. 두 파일이 이미 원본이어도
reload 및 새 연결이 확인되기 전에는 종결하지 않는다. 미상 조합은 HOLD다. 원복마다 별도
검토와 승인이 필요하다. ACL 변경과 원복은 기존 F5D 함수를 사용한다. 새 승인이나 자동
재실행은 없다. 전환 원복과 최초 디렉터리·Compose 구성의 원복은 별도 범위다.
