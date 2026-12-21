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

ACL 적용 및 신규 실행 승인 소비 전에는 backend·md06·backup 세 연결의 독립 영수증만
요구한다. Writer는 이 시점에 NOLOGIN이어야 한다. 기존 평문 2개 세션의 영향과
새 연결 전환은 별도 확인한다.

## F5F-R1 최종 안전조건

F5F 기존 집중 검사 102개 및 이전 185 PASS·HOLD 증적을 보존한다. R1에서 확장된
입력은 이전 미설치 환경의 검토 파일을 자동 생성하거나 승인 소비 이력을 재사용하지 않는다.

- D01: 기존 공용 잠금, 승인/attempt 소비 및 Pending 생성, DB 자격 트랜잭션 commit
  이후 Writer TLS 접속을 한 번 검사한다. 실제 PostgreSQL 세션의 계정·주소·TLS·PID를
  동일 클러스터 관리자 조회와 대조하며 읽기 전용으로 닫는다. 동일 자격의 새 발급은 없다.
  이어 평문·다른 송신 주소·복제 요청은 PostgreSQL의 명시적 HBA 거절만 인정한다.
  EOF, 시간 초과, SCRAM 등 인증 요청은 거절 증적으로 인정하지 않는다. 잘못된 CA는
  실제 체인 검증 거부를 요구한다. 부정 검사에는 비밀번호를 전송하지 않는다.
  모든 검사와 회수는 기존 90초 실행 기한과 승인 만료·600초 타이머 및 MD06 우선권을
  유지한다. Worker·Relay 생성 전에 실패하면 기존 _contain이 정확한 scope 자격 회수와
  임시 파일 정리를 수행하고 Pending·소비 기록을 보존한다. 성공하면 run UID·검토 SHA·
  DB CID·세대와 검사 부울만 영속 .writer-probe로 기록하며 Worker 생성·시작 직전 재검증한다.
  추가 검토 입력은 review.wrong_source(다른 실제 로컬 RFC1918 주소),
  review.wrong_ca_sha256(별도 공개 wrong-ca.crt 해시)다. 실제 다른 송신 주소 확보와
  HBA 오류 메시지/SSL 검증의 호환성은 현장에서 확인해야 한다. 자동 주소 추가 또는
  인증서 생성은 하지 않는다.
- D02: 동일·상하위 원본 또는 대상, 중복 대상, 실경로 alias, 호스트 bind inode와 상하위
  alias 및 잘못된 RW 설정을 차단한다. 소켓 디렉터리만 명시 RW, 관리 설정·인증서는 RO다.
  접근할 수 없는 bind 원본은 HOLD이며 호스트 권한을 확대하지 않는다.
- D03: 설치는 원본 쌍과 PREFLIGHT, 전체 원복은 후보 쌍과 REVOKE_GUARD 및 ACL 해시,
  설정 전용 원복은 네 가지 검토된 쌍과 PREFLIGHT를 각각 소비 전에 확인한다. 설정 전용
  원복의 review.transition.action은 rollback_config_only로 별도 고정한다. DB advisory
  lock 내 사전검사를 반복하고 실제 ACL 적용 직전에도 파일·안전조건을 재확인한다.
- D04: PostgreSQL 시작·reload 시각, HBA와 TLS 조각 각각의 수정 시각·내용 SHA-256으로
  세대를 계산한다. pg_conf_load_time과 두 파일의 수정 시각, 실제 SSL 설정을 비교한다.
  독립 서비스 영수증은 review.probe_challenge(별도 검토에서 고정한 64 hex),
  db_cid, cluster, generation, hba, tls, reload, started, observed 및 세 서비스 검사에
  결합한다. 전환 후 receipt는 실제 reload 이후 시작·5초 이내, 실행 사전 receipt는
  600초 이내만 인정하고 현재 세대와 일치해야 한다. 검사자와 소비자의 DB reload 관측
  값이 일치하지 않으면 중단한다. 새 연결의 PID 및 시작 시각 대조는 기존 검사를 유지한다.
  운영 독립 검사기 설치·실제 계정 연결과 receipt 게시, 호스트 소켓/파일/UID 및 다른
  송신 주소/CA 검증이 남아 있다. 운영 설정과 활성화 상수는 변경하지 않는다.

recovery는 기존 Pending 대조를 우선한다. 정확한 설치 ACL과 후보 파일 쌍이면 전체 원복,
PREFLIGHT 통과 후 부분 교체이면 설정 전용 원복을 검토한다. 두 파일이 이미 원본이어도
reload 및 새 연결이 확인되기 전에는 종결하지 않는다. 미상 조합은 HOLD다. 원복마다 별도
검토와 승인이 필요하다. ACL 변경과 원복은 기존 F5D 함수를 사용한다. 새 승인이나 자동
재실행은 없다. 전환 원복과 최초 디렉터리·Compose 구성의 원복은 별도 범위다.

## F5F-R2 (D02-R1) 기존 데이터 볼륨 검증

compose.production.yml 및 scripts/deploy.sh의 운영 프로젝트 계약에 따라 named volume은
기존 foliosentry-prod_pgdata 하나만 인정한다. 대상은 /var/lib/postgresql/data, RW true,
Driver local이다. 나머지 named volume은 RO·RW와 무관하게 거부한다. 데이터 볼륨에
중첩된 대상, 원본과 상하위 원본을 다시 마운트하는 경우, 명시적 volume subpath 및
별도 driver 옵션도 거부한다.

inspect_database에서 같은 로컬 Docker 소켓으로 고정 이름에 대한 volume inspect와
DockerRootDir 조회를 수행한다. 실제 daemon Mountpoint, container Source, root 아래
volumes/foliosentry-prod_pgdata/_data가 일치해야 한다. driver local, scope local,
Compose 프로젝트 foliosentry-prod/볼륨 pgdata 라벨, 옵션 없음이 전부 필요하다.
local driver의 bind·NFS 등의 옵션을 허용하지 않으며 옵션 내용(비밀 포함 가능)은
출력하거나 수집하지 않고 존재 여부만 검사한다.

호스트의 읽기 전용 /proc/self/mountinfo에서 장치·마운트 root와 경로를 대조해
bind 별칭 및 PGDATA 하위의 추가 마운트를 검사한다. 접근 가능한 경우 inode·상하위
경로도 교차 검증한다. 기본 local 볼륨의 Docker root 전용 디렉터리에는 ramza의
접근 권한이 없을 수 있으므로, 위 검증을 통과한 경우에만 데이터 디렉터리 내부를
읽지 않고 인정한다. 비표준 root/driver/옵션, 해석 불가능하거나 중복된 실제 경로 및
구성 불일치는 HOLD다. Docker daemon의 내부 namespace에 대한 이 검사 범위는
daemon 메타데이터에 의존하며, 호스트 mountinfo는 현재 검사자 namespace를 관측한다.
실제 MiniPC의 기본 볼륨 메타데이터와 경로는 기존 준비 단계에서 확인해야 한다.

F5F-R1 127개 PASS 및 기존 HOLD 이력을 유지한다. 합성 metadata/inode/mountinfo
회귀 테스트는 Docker daemon 및 PGDATA를 실제 접근하거나 생성·삭제하지 않는다.
Docker 볼륨·Compose·운영 상태·활성화 및 승인 변경은 없다.

## F5G-R2 (F5G-R1 nsfs 진단 후 보완)

기준 main `294659eb`, PR #108의 144개 PASS를 유지한다. 2026-12-21 MiniPC F5G의
영수증 5개·실패 저널 2개·소비된 승인 연결 2세트 및 운영 불변은 PASS였지만
`VOLUME_PATH`에서 중단되어 준비 항목은 미검사(HOLD)다. F5G-R1에서 비절대 root
15건 모두 `nsfs`임을 확인했고 mountinfo 형식 오류는 0건이었다. Linux nsfs의
namespace 객체 표기(예: `net:[4026532000]`)를 일반 절대 원본 경로로 해석한 오류다.
실제 raw namespace ID는 수집·저장하지 않았다.

nsfs의 알려진 namespace 종류 및 숫자 inode 표기만 비절대 root로 분류한다.
nsfs 마운트는 절대 대상 경로를 그대로 보존하며 opaque(파일시스템 원본 증명 불가)로
표시한다. 일반 경로·다른 filesystem의 root·모든 대상 경로 검사는 기존 그대로다.
PGDATA 또는 보호된 디렉터리/실제 bind 원본의 동일·상하위 nsfs 마운트, opaque 원본 선택,
중복 대상·기존 alias는 반드시 HOLD다. namespace 행을 제거하거나 해당 원본을 일반 경로로
변환하지 않는다. 무관한 nsfs 행만 허용한다. Synthetic 테스트는 실제 namespace·Docker·DB
접속을 하지 않는다. 과거 F5G HOLD는 보존한다. 실제 MiniPC volume/준비 검사는 별도이며
F5H와 TLS·ACL·KIS·토큰·승인·MD08 활성화는 이 개발로 허용되지 않는다.
