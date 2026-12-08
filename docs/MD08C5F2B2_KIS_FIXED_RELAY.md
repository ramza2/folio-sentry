# MD08C5-F2-B2 — KIS fixed destination relay (offline)

기준 main af8a021 / CI #471 SUCCESS. F2-B1에서 구현한 KIS 고정
TLS 연결 및 DNS 응답 정책을 전용 host relay와 연결할 수 있는
primitive를 추가한다. 기존 운영 launcher/adapter/compose와 실제
활성화 정책은 변경하지 않는다.

## 연결 준비 및 DNS

- 고정 Python 자식 프로세스: 격리 모드(-I), 제한된 환경, stdin 및
  stderr 차단, shell 미사용, client 입력/credential 전달 없음.
- 고정 openapi.koreainvestment.com:9443에 대한 IPv4/TCP getaddrinfo
  한 번. 최대 32개 응답, JSON 최대 8KiB. 자식 코드에서 출력 제한,
  부모도 길이와 schema 및 F2-B1의 전체 주소 정책을 재검사한다.
- 하나의 monotonic connect deadline(최대 5초, 전체 relay deadline
  이하)을 DNS와 TCP에 공통 적용. subprocess.run timeout에 의한
  직접 자식 kill/wait, 명령 실패/늦은 반환/비정상 결과 거부.
- 일반 subprocess 생성, OS/NSS 및 kernel stall 자체에 대해
  독립적인 강제 종료를 증명한 것은 아니다. 신뢰된 고정 자식 코드는
  다른 자식 프로세스를 생성하지 않는다. 프로세스 그룹 및 전체
  relay lifecycle은 F2-D에서 감독한다.

## 고정 연결 및 relay

- 검증된 전체 결과의 첫 canonical IPv4만 선택. 주소를 다시 검증하고
  숫자 IP와 고정 포트로 단 한 번 TCP 연결; DNS 재조회, 대체 IP
  연결 및 자동 재시도 금지. 실제 peer IP/port 일치 확인.
- KIS 전용 KisFixedRelay는 kis.sock만 사용하며 공개 serve_one()
  에 임의 upstream factory 또는 destination을 받지 않는다.
  공통 Relay의 peer UID, path/inode, connection/byte/idle/deadline,
  half-close, 오류 시 자원 해제를 재사용한다. 공통 synthetic
  Relay의 AF_UNIX 전용 검사 자체는 유지한다.
- TLS는 Collector의 KisUnixHTTPSConnection에서 수행하며 relay는
  암호문만 중계. TLS 인증과 SNI/hostname 고정은 B1의 계약 유지.
  TCP relay 자체는 TLS 내부 HTTP 경로나 주문 API를 검사하지 않는다.
  기존 MD08 method/path/pilot controller와의 운영 통합 필수.
- MD08_F2B2_LIVE_RELAY_ACTIVATED=False 및 기존 C3 live HTTPS
  상수가 모두 활성화된 별도 승인 버전이 아니면 bind/accept/
  resolve/dial/forward 모두 거부. 이번 PR은 두 상수를 유지한다.
  이 검사는 신뢰된 코드의 실행 경계이지 arbitrary Python code
  또는 host root/Docker 권한에 대한 보안 경계가 아니다.

## 검증

신규 pytest 23개: 기본 gate, DNS 결과 형식/정책, 실제 로컬 fixture
자식 실행 및 timeout 후 PID 소멸, 오류/크기/만료, 고정 child code,
mock numeric dial 및 실패 정리, 금지 주소 차단, 대체 IP 재시도 금지,
실제 로컬 Unix socket -> 공통 pump -> loopback TCP -> TLS 서버.
마지막 테스트는 test-only gate/resolve/dial/port 대체를 사용한다.
실제 public DNS/TCP/KIS 및 credential 접근은 실행하지 않는다.
기존 932개 회귀 테스트도 유지. 테스트 성공은 CI에서 확인한다.

## 잔여 항목

F2-C PostgreSQL relay 및 최소 권한 역할, F2-D 운영 Launcher와
단일 absolute deadline/registry/relay child lifecycle 통합,
late daemon start/cleanup 경합과 stale socket reconciliation,
F3 MiniPC의 실제 network=none/RO socket mount/peer UID와
KIS/DB 경계 검증 필요. 실제 운영 네트워크 접근, DB 변경,
토큰 발행, 실제 수집, 배포 및 활성화는 승인 전 금지.
