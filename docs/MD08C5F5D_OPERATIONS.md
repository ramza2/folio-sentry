# MD08C5-F5D 운영 전용 통합 후보

## 적용 범위

운영 진입 HOLD. app의 F5D 모듈은 자동 등록되지 않는다. 실행과 전환 상수 모두
False이며 기존 C3 HTTPS·C4B 차단을 유지한다. Owner UI, 기존 CI fixture, F5B 승인으로
실행할 수 없다. Compose·systemd·이미지·운영 DB·기존 증적은 변경하지 않는다.

- 기준 main f0644010, CI #588 F3·F4 통과. F3C3 과거 복원 실패와 F4B의
  STREAM_FAILED 이력을 보존한다. 운영에서는 해당 오류를 성공으로 치환하지 않는다.
- F5A-R1 및 F5C 운영 기준 b7cc6048, PG17 20261210_conflict01, SSL OFF,
  전용 역할·스키마 없음. F5C 백업 41162 바이트의 해시 확인은 복원 시험과 구분한다.
- 최초 F5B2·R6 시작 실패 이력 보존. R7 합성 격리 PASS는 운영 접속을 입증하지 않는다.
  실패 저널 digest 0c5b87b6c2934e716ac4273ec91ddf17a59a5334d135e8742827e9e6d72d8d48,
  R7 영수증 876faf2fa0bc2963caa19e179a16123b4f631faab76ac67bb8f95bf220a25f34.
  이 값과 소진된 승인은 신규 운영 실행에 대한 권한을 제공하지 않는다.

## 운영 연결 계약

1. md08_f5d_ops.supervise는 전용 registry와 진행 경로에 기존 공용 flock을 건다.
   SupervisorHost가 신뢰된 Owner 원본, release·image·검토 증적, job·attempt·종목·기간,
   연결 snapshot과 현재 상태를 대조한다. 각 타이머의 실활성 서비스와 최소 600초,
   MD06·백업 우선권을 승인 전·생성 후·시작 직전·감시 중 확인한다.
   승인과 attempt는 각각 배타 생성 및 fsync한다. 중간 실패도 재사용하지 않는다.
2. pending 기록 후에만 SCRAM 임시 자격과 singleton scope를 설치한다. DockerSite가
   전용 tmpfs를 준비하고 DB·KIS 각각 1개 연결만 허용한다. 전용 이미지의 ENTRYPOINT는
   python -m app.md08_f5d_pid1, Cmd 없음. network none, pull never, restart no,
   local 1m/1/compress=false. 외부 주소·CA·서버 SAN(md08-db.internal)은 사전 검토 대상이다.
3. PID1이 C3 FD permit과 강제 종료 기한을 설정한다. 자식은 동일한 snapshot, C1 공용
   24시간 40건 상한·예약·차감과 MD06 잠금, C3 파싱·진행 저장을 재사용한다.
   캐시 토큰으로 RAW 한 창 GET 한 번만 허용한다. 새 토큰·재접속·자동 재시도 금지.
   DB TLS verify-full 및 채널 바인딩 필수. Writer는 직접 쓰지 않고 F3 제한 함수만 쓴다.
   빈 결과도 범위를 다시 검사한다. 처리 완료로 이력 전체 확보를 보증하지 않는다.

## 전환 및 원복

운영 승인과 별도 유지보수 잠금 아래서만 transition을 호출한다. 기존 백업과
복원 검증본, 소유자·함수 본문·ACL·trigger 원본, 실제 HBA 7개 규칙과 적용 상태,
인증서 및 기존 TLS 파일을 별도로 고정한다. ConfigFiles는 전용 include 조각과 HBA
두 파일이 준비된 경우만 지원하며 전체 postgresql.conf를 교체하지 않는다.
실제 Relay 송신 IPv4 /32 확인 후 선행 5규칙을 붙인다. 파일별 교체 후 fsync,
reload, 새 연결 확인을 거쳐 고정 SQL을 단일 transaction으로 설치한다.
승인된 catalog digest와 다르면 커밋하지 않는다. PUBLIC TEMP는 기존대로 남는다.
새 연결에서 앱·MD06·백업 및 writer 허용, 평문·오류 CA·다른 source·replication
거부를 확인해야 한다. 현재 DB 파일 파싱만으로 이를 판정하지 않는다.

원복은 신규 진입 차단, 해당 실행 격리, NOLOGIN·비밀번호 제거, 잔여 세션 확인,
scope 회수, catalog 대조, RESTRICT 역순 제거, 설정 복귀, 새 연결 검증 순이다.
NOLOGIN은 기존 세션을 끊지 않는다. 잔여 PID는 backend_start·주소·실행 귀속을
독립 대조하고 확정 전에는 종료하지 않는다. ACL 미설치 또는 제거 완료 후에는
rollback_config_only가 이전·후보 파일 조합만 허용한다. 정상 데이터를 일괄 복원하지 않는다.

## 장애 및 Pending

별도 프로세스에서 동일 Run으로 supervise(..., recover=True)를 사용한다.
신규 승인·HTTP·수집 재개 없이 등록된 전체 CID, 이름, 레이블, 이미지가 일치할 때만
회수한다. CID 미기록·소유권 불명·타 파일·데몬 오류는 추측 삭제하지 않는다.
확정된 미시작은 차감·intent·commit 없음과 진행·DB 불변을 확인한다.
시작된 경우 원장 1건, 요청 intent, 예상 행과 실제 행 digest, commit 확인,
진행 1회 및 정상 종료가 모두 필요하다. commit 후 진행 누락은 수동 검토 대상으로
남기며 차감 환원·재호출·자동 보정하지 않는다. 결과 파일을 먼저 영속화하고
pending의 내용과 inode를 재확인한 뒤 삭제한다. 부분 기록·전원 손실은 HOLD다.

## F5D-R1 안전조건 검토

기존 29d9d72에서 CI #589 및 140개 테스트가 통과했다. 다음 차이를 보완했다.

| 검토 항목 | 보완 후 판단 |
|---|---|
| 승인과 실제 대상 | 운영 진입 함수는 고정된 MiniPC 구현만 받는다. 별도 신뢰 기준과 Owner 문서, release·이미지·증적, DB 클러스터·ACL, 진행 상태·창 전체 DB 행의 digest가 일치해야 한다. 기존 attempt와 승인 중 하나라도 있으면 둘 다 새로 기록하지 않는다. |
| 환경과 우선권 | 기존 작업·잔여 컨테이너와 임시 경로, 중복 환경변수, PG 및 인증정보 주입을 차단한다. MD06 락 경합은 장치·inode·실제 Docker PID가 일치할 때만 자기 실행으로 인정한다. 600초와 기존 C1 40건 한도를 유지한다. |
| 진행 상태 전진 | 정상 전진은 HTTP intent를 초기화한다. 따라서 기존 진행 잠금을 유지하면서 전진 전에 attempt와 창을 대조하고 날짜별 OHLCV 해시를 별도 저장한다. DB 커밋이 반환된 뒤에만 commit 영수증을 쓴다. |
| 종료 증명 | 전체 CID·이름·이미지·레이블 재대조, 정상 종료와 두 relay 완료를 확인한 뒤 호스트에 terminal 기록을 남긴다. 삭제 후 재진입에서도 이 기록이 없으면 시작된 실행은 HOLD다. |
| 독립 대조 | 실행 직전과 회수 후 각각 PG 읽기 전용 거래로 전체 창을 조회한다. 요청 시각 기준 24시간 만료분을 제외하고 신규 차감 정확히 1건, 토큰 시도 불변, DB 행 집합, 삽입·기존·충돌 수, 창 1회 전진, 다른 종목 불변을 확인한다. 실패·모호한 commit은 자동 보정하지 않는다. |

### 현장 연결 계약과 미검증 범위

- md08_f5d_site.supervise_reviewed는 운영 상수가 꺼져 있으면 파일을 열기 전에 중단한다.
  운영 계정과 분리된 root 소유 /etc/folio-sentry/f5d-review.sha256으로
  ~/.config/folio-sentry/f5d/review.json을 고정한다. JSON은 키 정렬, 공백과 끝 개행 없는
  UTF-8 형식이다. 해당 디렉터리는 0700, 검토 파일들은 0600이다.
- purpose는 MD08_F5D_ONE_WINDOW다. approval·owner_sha256은 owner.json의 정규화된 Run과,
  release·image·evidence는 운영 Git·로컬 이미지 ID·evidence.json과 각각 대조한다.
  state_digest·rows_digest·acl_digest·cluster와 db_ip·source·kis_ip·ca_sha256·leaf_sha256,
  hba_digest·connections_sha256은 독립 검토 자료에 고정한다. ca는 server-ca.crt,
  개별 접속 증적은 connections.json이다. 복구 시 동일 승인 범위의 pending 원문이 필요하다.
- MiniPC는 고정된 /var/run/postgresql 로컬 소켓과 DB folio, PG17의 system_identifier를
  확인한다. F5C의 컨테이너 내부 소켓만으로 호스트에서 접속 가능하다고 가정하지 않는다.
  TCP 관리자 연결이나 컨테이너 제어 권한으로 우회하지 않는다.
- MaintenanceSite는 사전 준비된 HBA와 TLS include만 다룬다. 별도 검토 범위 transition에
  action·expires·hba_path·tls_include·before·acl·source·certificate를 고정한다.
  파일 경로와 DB가 보고하는 설정 경로, 클러스터, 유지보수 잠금, 미해결 pending을 검사한다.
  독립 검사기가 reload 뒤 /run/folio-sentry 아래 검토 SHA에 해당하는 root 소유 .probe에
  신규 접속 결과를 제공해야 한다. 발급·검사기 설치는 이 PR 범위에 포함하지 않는다.
  운영 진입 시 별도 writer TLS 성공, 평문·다른 주소·replication·잘못된 CA 거부까지 필요하다.
- F5C의 SSL OFF·전용 역할 부재 상태는 운영 실행 요건을 충족하지 않는다. 실제 인증서,
  소켓·파일 매핑, 독립 검사기, Docker·KIS, 실제 전환·복원과 장애 인수는 미검증이다.
  신뢰 파일·운영 승인·배포 구성을 생성하지 않는다.

오프라인 회귀는 저장소 루트에서 다음 명령으로 실행한다.

    python3 -B -m unittest discover -s backend/tests -p 'test_md08f5*.py'

## F5D-R2 비상정지와 부분 실패 처리

기준 19d358d, 기존 165개 및 CI #590 PASS. R1의 PASS·HOLD 이력은 보존한다.
운영 실행·전환 상수는 모두 OFF다. 다음 처리는 별도 승인된 현장 작업의 코드 계약이다.

| 항목 | 중단 및 회수 조건 |
|---|---|
| D01 비상정지 | supervise_reviewed의 recover=True는 실행 스위치를 켜지 않는다. 고정된 검토 SHA, Pending, 승인·attempt 소진 기록과 두 공용 잠금을 검사한다. 해당 실행의 전체 CID 조회·소유권 확인 후 제거, 일치하는 DB scope 회수, 임시 파일 정리와 독립 대조만 수행한다. CID가 손상되면 삭제를 막고 정확한 DB 자격 회수는 시도한다. |
| D02 부분 자격 발급 | 전용 tmpfs에서 익명 파일을 작성하고 fsync한다. registry에 실행·장치·inode·해시를 먼저 기록한 뒤 이름을 연결한다. Linux O_TMPFILE과 /proc/self/fd가 필요하다. 두 Relay 소켓도 별도 기록한다. 일부 파일만 존재해도 남은 항목 전체의 귀속을 먼저 검증한다. 회수 중단 후 같은 기록으로 남은 항목만 검사한다. |
| D03 기준 증적 | 신규 실행에서는 .before 저장·재독과 안전조건 확인이 승인 소진과 Pending 생성보다 앞선다. 실패 시 자격·컨테이너·신규 Pending 없이 중단한다. 기록 일부를 자동 덮어쓰지 않는다. |
| D04 공통 기한 | 최초 Supervisor의 단조 시계 기준 90초에서 사전검사와 자격 준비 시간도 차감한다. DB·HTTPS Relay와 worker에 같은 종료 시각을 전달한다. 만료 후 신규 작업과 정상 종결을 막고 회수 절차를 수행한다. |
| D05 설정 변경 | 설치·원복 모두 HBA 교체, TLS 조각 교체, reload 호출과 pg_reload_conf 실행 직전에 검토값·기한·Pending·MD06 우선권·실제 타이머 600초와 두 파일 상태를 재대조한다. 중간 중단 시 실제 조합을 보존하고 별도 원복 승인으로 복귀한다. 원본 두 파일 복귀 후 reload 전 중단도 포함한다. |

기존 R1 디렉터리는 원래 manifest가 완전한 경우에만 회수한다. 신뢰 기준 누락, 이전 .before 부재,
디렉터리·소켓 생성과 소유권 기록 사이의 중단, 외부 파일·바뀐 inode는 추측으로 복구하지 않는다.
이 경우 HOLD를 유지하고 별도 현장 대조가 필요하다. 자격 원문은 영속 원장에 쓰지 않는다.
추가 검사는 임시 디렉터리 및 모의 연결 기반이며 서버 변경 또는 실제 운영 인수 증적이 아니다.
