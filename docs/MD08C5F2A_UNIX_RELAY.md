# MD08C5-F2-A — 공통 Unix stream relay (offline)

기준 main eea837c, CI #466 SUCCESS. F1 운영 연결 경계 설계에 따른
공통 중계 primitive 구현이다. 실제 외부 TCP 연결은 이번 단계에서
지원하지 않는다. 기존 launcher, adapter, compose, DB, timers는 불변.

## 계약

- 실행 전 소유자가 마련한 canonical 절대 경로, owner 0700 directory.
  상위 symlink, 별칭, 부적합 모드 및 Unix socket 경로 길이 위반 거부.
- 소켓 이름은 kis.sock 또는 .s.PGSQL.5432만 허용. 기존 경로를
  선제 unlink하지 않는다. bind 후 owner 0600 및 inode 확인.
  cleanup 시 directory/leaf identity를 재검사하고 교체된 경로는
  삭제하지 않는다. 동일 UID의 악의적인 경로 교체 경쟁을 완전히
  제거한 것은 아니다.
- Linux SO_PEERCRED로 동일 effective UID 확인 후에만 신뢰된
  upstream factory 호출. 클라이언트 바이트를 destination으로
  해석하지 않는다. factory에는 절대 monotonic deadline만 전달.
  F2-A의 upstream은 이미 연결된 AF_UNIX SOCK_STREAM만 허용.
- 단일 relay 인스턴스에서 순차 연결. concurrent serve 및 serving 중
  close를 거부. 기본 최대 4연결, 총 양방향 수신 8MiB, idle 5초.
  허용 상한 16연결, 16MiB, idle 10초, 전체 deadline 119초.
  16KiB 이하의 방향별 buffer, nonblocking I/O, partial send,
  양방향 EOF 및 half-close, idle/absolute budget 적용.
- byte/peer/I/O/deadline 실패 시 양쪽 연결 close, relay 재사용 차단.
  정상 종료에서는 byte count만 반환; payload/비밀/원문 로그 없음.
  context exit에서 listener close 및 검증된 소켓 경로만 unlink.
- 연결 및 byte budget은 인스턴스 단위이며 자동 재시도 없음.
  listener는 소유자가 context를 종료할 때까지 존재할 수 있다.

## 검증

신규 pytest 27개: 실제 local AF_UNIX 양방향 교환 및 half-close,
모드/경로/기존 파일·symlink·socket 보호, peer UID 오류 주입,
non-UNIX upstream 거부, 연결/byte/idle/absolute deadline,
동시 호출 차단. 외부 DNS/HTTP/DB 접속 없음.

## 남은 경계

이 코드는 운영 서비스나 독립 daemon이 아니다. 신뢰된 factory가
호출 중 장시간 block하지 않는다는 계약이 있으며 공통 pump의
deadline은 이를 강제 종료하지 않는다. filesystem/OS call stall,
SIGKILL 이후 stale socket reconciliation, 실제 container mount의
peer identity, KIS 전용 DNS/TCP/TLS, DB identity/least privilege,
relay process와 watchdog/host admission의 전체 생명주기 및
운영 activation gate는 F2-B/C/D 및 F3 대상이다.
실제 KIS 호출, token 발행, 운영 DB 접근/DDL, 배포, 네트워크·방화벽
변경 금지. CI 통과는 MiniPC 실환경 인수와 동일하지 않다.
