# MD08C5-F3C2 — TLS/HBA 전환 및 기존 접속 호환성 격리 후보

## 기준과 경계

- PR #94 squash main `4a17c12b99a7e7977ea6fb27c51dc6a89d58344e`.
  CI #547 8/8 PASS, F3C1 설치/회수/rollback 5개 marker PASS.
- F3B3-OPS 운영 관측: PostgreSQL 17.12 / 20261210_conflict01,
  SSL OFF, HBA 7개/오류 0, folio TCP4 plaintext 2개 세션,
  기존 관리/백업 local Unix 경로. Writer/Definer/Relay 미배포.
- 실제 운영 HBA 파일의 원본 byte나 loaded-rule equivalence는 미검증.
  관측된 parsed 7개 규칙의 의미와 순서만 재현한다.
- PR #92의 이전 실패 이력, raw STREAM_FAILED 및
  VERIFIED_TERMINAL_RESET/CI_ADMISSION_ONLY 계약 유지. 이 작업은
  직접 libpq 연결의 인증과 reload 호환성 검사이며 Relay 종료나
  운영 transaction 성공의 재판정이 아니다.
- 운영 DB/ACL/HBA/TLS 변경, 새 백업, Cursor, 실제 KIS, 배포,
  MD08 activation 금지. 실제 운영 명령이나 자동 설치 경로 없음.

## 격리 환경

고유 label의 Docker internal bridge 하나, DB/Backend 역할 peer/
Writer 역할 peer 3개 container, no host port, tmpfs PGDATA, 별도
fixture DB folio_md08_f3c2_ci. 기존 CI DB 및 네트워크는 변경하지
않는다. CA와 서버 인증서는 1일짜리 임시 합성 인증서, CA 개인키는
컨테이너에 mount하지 않는다. Writer source는 해당 네트워크에서
실제 관측한 canonical RFC1918 IPv4 하나로 생성한다. 운영 IP나
Backend IP를 미래 Relay IP로 간주하지 않는다.

기존 7개 규칙 (parsed 의미 재현):

```text
local all all trust
host all all 127.0.0.1/32 trust
host all all ::1/128 trust
local replication all trust
host replication all 127.0.0.1/32 trust
host replication all ::1/128 trust
host all all all scram-sha-256
```

앞에 추가하는 5개 규칙은 아래 순서다. DB와 source는 오직 격리
fixture를 위한 값이다. 실제 운영 설정 파일로 복사하지 않는다.

```text
local replication folio_md08_writer,folio_md08_definer reject
local all folio_md08_writer,folio_md08_definer reject
host replication folio_md08_writer,folio_md08_definer all reject
hostssl folio_md08_f3c2_ci folio_md08_writer FIXTURE_SOURCE/32 scram-sha-256
host all folio_md08_writer,folio_md08_definer all reject
```

기존 7개 suffix는 변경하지 않는다. Physical replication은
별도의 selector로 먼저 차단한다. host all reject는 plaintext 및
TLS 모두 대상으로 한다. Definer는 항상 NOLOGIN, Writer는 초기
NOLOGIN. SSL ON/HBA reload를 확인한 뒤 fixture에서만 합성
credential과 LOGIN을 잠시 사용한다. 실제 실행 승인/credential
수명 관리 계약이 아니다.

## 전환 검사

1. SSL OFF baseline 및 HBA 7개 parse, plaintext app 신규 연결/
   잘못된 암호 거부, backup과 같은 local Unix 경로, SSL 필수
   연결 거부, Writer NOLOGIN 확인.
2. 기존 app plaintext 세션 하나 유지. 별도 파일에 candidate
   HBA 작성 후 원자적 교체, fixture ALTER SYSTEM SET ssl=on,
   pg_reload_conf, 실제 설정 및 12개 규칙 파싱 확인. 기존 app
   PID와 plaintext 상태가 그대로인지 검사. 재시작하지 않는다.
3. Writer verify-full + channel_binding=require, 고정 CA/호스트/
   주소, 실제 pg_stat_ssl 및 peer IP 확인. plaintext, 다른 source,
   다른 DB, 잘못된 암호, Unix, IPv4/IPv6 loopback trust,
   physical replication, Definer 접속 거부.
4. Writer NOLOGIN PASSWORD NULL 및 zero session 확인.
   LOGIN 또는 세션 잔류 시 복구 허용 조건 불충족. 기존 신규
   app/backup 접속과 같은 PID의 장기 app 세션 확인.
5. 재현 baseline HBA 정확한 bytes 복원, fixture ALTER SYSTEM RESET
   ssl 및 reload. SSL OFF, 동일 setting/source, auto.conf에 추가한
   ssl override 없음, HBA hash/7 rules, 신규 plaintext/Unix 접속,
   SSL 필수 연결 거부, NOLOGIN, 기존 PID/endpoint/postmaster start
   불변 및 pending_restart 0 검증.
6. 성공/실패 시 고유 label과 ID를 검사하여 해당 일회용 container/
   network/volume 및 임시 인증서만 정리. 실패 시 이 disposable
   환경을 폐기하며 운영 설정 rollback을 실행하지 않는다.

Backend/backup 호환성은 실제 PostgreSQL libpq 접속 및 합성
probe 읽기에 한정한다. 실제 FastAPI/SQLAlchemy container 실행,
운영 backup archive 생성/복원 또는 전체 schema/data 회귀 검증은
F3C1/F3C3와 구분한다. F3C2는 기존 PASS를 반복하기 위해 별도의
full application schema migration을 수행하지 않는다. 기존 CI
필수 gate 및 이전 step은 그대로 유지한다. 실제 cert provisioning,
신뢰 체인/갱신, loaded HBA와 운영 파일의 일치, future Relay source,
통합 권한·credential 수명과 복구는 후속 별도 승인 게이트.

## 성공 마커

- FOLIOSENTRY_MD08C5F3C2_LEGACY_7_RULES_PASS
- FOLIOSENTRY_MD08C5F3C2_WRITER_TLS_AND_LEGACY_TRUST_DENIAL_PASS
- FOLIOSENTRY_MD08C5F3C2_EXISTING_TCP_UNIX_COMPAT_PASS
- FOLIOSENTRY_MD08C5F3C2_HBA_SSL_RESTORE_PASS
- FOLIOSENTRY_MD08C5F3C2_ISOLATED_TLS_HBA_TRANSITION_PASS

Offline HBA generator tests: exact repo blob verification, 25/25 PASS.
Actual PG/Docker integration not executed locally; hosted CI pending.
No production change or activation authorized by these results.
