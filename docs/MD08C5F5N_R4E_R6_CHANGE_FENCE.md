# MD08C5-F5N-R4-E-R6 — 최종 변경 경계 (OFF)

기준 PR #113 R5 HEAD: `ccbd06f59431648585ca5e7fc078358a1bab9722`.
기존 hosted CI 2,156 PASS, 집중 403 PASS 및 PASS/HOLD 이력을 보존한다.

## D01-R4 — SQL 제어문 자체의 시간 경계

- 접속 시작 옵션에서 확인한 statement timeout을 SQL 경계의 초기 cap으로 전달한다.
- 새 timeout을 설정하는 제어 SQL 역시 **기존** cap과 남은 request/transaction/phase
  기한을 검사한다. 설정 응답과 별도 readback이 일치하지 않으면 변경 SQL을 전송하지 않는다.
- COMMIT 후 transaction-local 설정이 사라지는 것을 반영하여 session cap으로 돌아간다.
  실패한 제어 경계는 잠그고 중첩 호출이 오류를 삼켜도 외부 변경을 차단한다.
- 기존 독립 forward/inverse IPC 종료와 backend 부재 확인을 유지한다.

## D03-R2-R3 — 설정 교체 직전의 변경 경계

- Linux inotify를 canonical directory FD에 등록해 managed config, root review/pin,
  watchdog, lock 경로 및 MD06 링크의 관측 중 변경을 감지한다.
- root 권한/세대·config snapshot·MD06 갱신 증적을 다시 검증하고 최종 current/staged
  identity CAS 뒤 실제 kernel lock 및 owner를 검사한다. 마지막 감시 큐 확인 후에만
  소유권 기반 교체를 허용한다. 파일 내용이 복원되거나 같은 바이트로 교체되어도 HOLD한다.
- 등록 불가, 디렉터리 변경, overflow, 미분류 이벤트 및 기한 초과는 fail closed.
  FD는 이 실행에서 소유한 것만 회수한다. 기존 durable intent 및 제한적 원복 조건은 유지한다.

## D04-R4 — 독립 MD06 링크/증적 결합

- 링크의 파싱 결과, 원문, inode 및 metadata를 함께 읽고 독립 root pin과 대조한다.
  마지막 pin 읽기 이후 실제 링크 identity를 재검사하고 전체 감시 경계를 확인한다.
- R6 전용 timing/refresh 목적과 경로를 사용한다. R5 영수증은 과거 이력일 뿐
  R6 실측 및 root 독립 승인으로 승격하지 않는다.

## 검증 및 제한

Python 3.12, 3.13에서 각각 기존 403개와 신규 장애 주입 36개, **439/439 PASS**.
임시 파일과 실제 Linux inotify/flock을 사용한 독립 경계 검증이 포함되며
실제 PostgreSQL, Docker, MiniPC 운영 자원은 사용하지 않았다.

inotify와 마지막 identity/lock 검사는 협력적 소유권 하의 변경 감지 경계이며,
마지막 검사와 rename 사이 비협력적 privileged writer에 대한 커널 원자적
다중 리소스 CAS는 아니다. MiniPC의 파일시스템/감시 지원, 실제 libpq/PG17의
제어문 응답과 forward/inverse 전체 시간 및 독립 root 증적은 별도 확인이 필요하다.
600초 MD06 우선권, 25+25+5초 전체 예산, 일회성 DB 전용 승인과 원복 소유권을
유지한다. 후보 및 legacy runtime gate OFF, production admission HOLD.
운영 변경, 승인 발급·소비, KIS 호출, 토큰 발급, MD08 활성화 또는 PR 병합을 수행하지 않았다.
