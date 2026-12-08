# MD08C5-F1 — 운영 수집 연결 경계 설계 (활성화 금지)

## 기준 및 E1/E2 인수 결과

- 기준 main: 9de2d38f661d8e8876e77abd19d436f7fb264b15, CI #464 SUCCESS.
- E1: 정상 모의 수집, 실제 systemd admission, ID 기반 cleanup, PID1,
  network=none, host/container monotonic clock 비교 PASS.
- E2: 실제 컨테이너 force removal 및 PID/cgroup 잔류 검사,
  scratch snapshot invalidation 후 start 차단, 정리 조회 실패 주입 및
  다른 Run ID 실행 차단 PASS. 실제 registry pending 없음.
- Docker Daemon 중단/호스트 크래시 자체는 시험하지 않았고,
  운영 DB 내용 비교 및 실제 KIS 네트워크는 검증하지 않았다.
- E1/E2는 synthetic supervisor 검증이지 운영 launcher 연동 증거가 아니다.

## 현재 코드의 활성화 차단 사항

`scripts/run-md08-oneshot-collector.py`는 argv 검증만 하며 실제 실행은
`assert_ops_launcher_allowed`가 차단한다. `md08_c5d1_watchdog`는
synthetic 전용이고 실제 DB secret/연결을 제공하지 않는다.
`md08_c4b_entrypoint`와 `md08_https_adapter`도 live 활성화 차단을 유지한다.
`compose.production.yml`의 PostgreSQL은 private bridge 내부에 있으며
host publish가 없다. `app.database.get_engine`은 DB_HOST/PORT 및
파일 기반 password 설정을 사용한다. 일반 bridge를 Collector에
허용하면 KIS 외 목적지 접근 및 다른 서비스 접근 제한을 증명할 수 없다.

## 제안 결정: network=none 유지 + 실행별 전용 Unix 소켓

기존 Docker/Traefik/방화벽을 수정하지 않는 최소 권한 설계 후보.
호스트 사용자 권한으로 Collector 전용 relay를 감독하고,
Collector 컨테이너에는 해당 실행의 private 소켓 디렉터리만 RO bind.
소켓 파일에 대한 RO bind는 통신 자체를 읽기 전용으로 만들지 않으므로
서버의 프로토콜 제한/DB 권한으로 안전성을 확보한다.

- KIS relay: 임의 목적지를 입력받는 CONNECT/SOCKS 프록시 금지.
  목적지는 고정된 openapi.koreainvestment.com:9443 하나.
  호스트에서 DNS 결과를 검증하고 전역 라우팅 가능 유니캐스트만 허용
  (private/loopback/link-local/metadata/multicast 등 거부).
  검증한 주소로 한 번 연결하고 실패하면 해당 요청 실패; 자동 재시도 금지.
  TLS는 Collector에서 서버까지 종단간 인증, 고정 SNI/hostname,
  기본 trust store, 인증서 검증 필수; relay는 암호문만 중계한다.
  HTTP method/path 및 pilot RAW 범위는 기존 adapter/controller에서
  유지한다. 이 방식은 목적지 제한이지 TLS 내부 HTTP 경로의 커널 차단은 아니다.
  relay와 Collector가 모두 신뢰된 고정 코드/이미지여야 한다.
- DB relay: Unix 소켓의 PostgreSQL 표준 파일명 .s.PGSQL.5432 사용 후보.
  기존 DB 컨테이너의 정확한 full ID, project/service labels, image ID,
  사설 network ID와 endpoint 및 5432 포트를 읽기 전용 확인하여
  그 DB만 허용한다. 연결 직전 identity/endpoint 불일치 시 차단.
  PostgreSQL 설정은 host=전용 소켓 디렉터리, DB user/name/secret file
  명시. 현재 compose의 folio 계정에 광범위 권한이 있을 가능성이 있어
  새 최소 권한 역할의 DDL/권한 설계 및 승인 필요.
  기존 API/MD06/백업의 계정, DB 설정, 컨테이너 네트워크는 변경 금지.
  host에서 해당 DB endpoint로 접속 가능하다는 전제는 아직 미검증이다.
- socket 경계: 실행별 0700 디렉터리, 0600 소켓, 소유자/peer UID 검증,
  inode/경로/label 검증, 고정 destination, no caller-supplied targets,
  host/bridge network, port publish, docker.sock mount, DB 데이터 디렉터리
  mount, broad credential mounts 금지. 호스트 root 또는 Docker 권한을 가진
  별도 프로세스를 상대로 하는 완전 격리라는 의미는 아니다.
- relay는 실행별 한정된 연결 수/버퍼/시간을 사용하고 종료 후 삭제.
  오류/시간 초과 시 양쪽 socket 닫기. 운영 시스템 daemon 추가 설치나
  상시 프로세스, sudo firewall 변경은 필요하지 않은 방식으로 검증한다.

## 실행 흐름 (구현 및 검증 전)

1. 동일 사용자 registry flock + 실제 progress common flock을
   일관된 순서로 획득. 기존 pending/oneshot residue 확인.
2. 실호스트 admission 및 bound snapshot 확보.
   한 monotonic deadline으로 relay 준비, create/inspect/start/cleanup 제한.
3. 실제 운영 job, scope, 승인 ID, 유효 기간, 기존 토큰 사용 가능 여부,
   MD06/backup headroom 확인. 자동 토큰 신규 발행과 재시도는 기본 OFF.
4. 검증된 relay 및 전용 mount plan에 대해서만 local pinned image create.
   full ID 기록, env/command/mount/network/namespace/resource/labels 검증.
5. start 직전 host facts/snapshot/relay identity 재검사.
   sealed permit + 동일 snapshot digest/host deadline 전달.
6. 기존 MD06 -> progress -> KIS lock, rate limit, durable intent 및
   최종 transport 우선권 검사 유지. 동일 1Y pilot window 1회만 허용.
7. 종료 후 Collector ID/PID/cgroup, relay child PID/socket, pending 및
   잔류 조회 검증. 예산 소진 또는 불명확한 경우 pending 유지,
   자동 재실행 금지. 다음 작업은 명시적 승인 범위에서만 수행.

## 수용 기준 및 분리 승인

- F2: 격리 테스트로 고정 목적지 소켓 중계, TLS 검증/hostname 오류,
  금지 주소·임의 destination·symlink/peer mismatch, byte/connection/
  timeout/cleanup 한계 검증. PostgreSQL은 synthetic DB/가짜 secret만.
  실제 launcher/watchdog/relay deadline 및 durable journal 통합 검증.
- F3: MiniPC synthetic 통합 수용. 소켓 RO mount와 network=none, DNS/
  외부 IP/다른 컨테이너 접근 차단, TLS 및 합성 DB 경로만 허용,
  snapshot/priority/cleanup 경합 검사, 운영 identity 불변. 기존 E1/E2
  PASS 항목 중 변경되지 않은 것은 반복하지 않는다.
- Live 전 별도 승인: DB 최소 권한 및 실제 endpoint 접근 증명,
  host relay 보안/운영 적합성, owner approval ID/기간, KIS 허용 범위,
  fail-closed rollback, 실제 운영 전용 image 및 배포 승인.
  MD08E 첫 pilot은 한 번의 제한된 window만 시작하며 결과 검토 후 확대.
- 이 문서는 제안 설계이며 relay/DB 역할/실제 launcher 구현,
  방화벽 설정, token 발행, live HTTPS 활성화, 배포를 하지 않는다.
  실제 운영 환경의 제약으로 이 방식이 불가할 경우 변경안을 먼저 검토한다.
