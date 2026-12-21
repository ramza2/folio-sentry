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

## 남은 현장 통합

이 Draft에는 MiniPC 실인증 어댑터나 운영 실행 명령이 없다. DockerSite와 ConfigFiles를
사용할 현장 구현은 신뢰된 Owner 원장·증적과 승인 대상, digest 산출, 로컬 관리자
연결, 독립 DB/intent/진행/종료 readback, 인증서·송신 주소, 우선권 관측,
reload 및 신규 접속 probe를 제공해야 한다. readback은 worker 자가보고를 신뢰하지 않는다.
현장 바인딩 없이 운영 활성화 금지. 실제 DB·KIS·인증서·Docker·복원·장애 인수는 미검증이다.

오프라인 회귀는 저장소 루트에서 다음 명령으로 실행한다.

    python3 -B -m unittest discover -s backend/tests -p 'test_md08f5*.py'
