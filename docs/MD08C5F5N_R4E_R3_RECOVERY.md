# MD08C5-F5N-R4-E-R3 — 장애 복구 및 전체 기한 후보 (OFF)

기준 PR #113 R2 HEAD `3fe14db5633f5e868ef1fec994f9264fa7e2aa15`.
R2 hosted CI 2,029 PASS 및 기존 PASS/HOLD 저널은 역사적 증적으로 재사용한다.
본 개발은 서버 적용, PG17 재리허설, DB 변경, KIS 호출, 토큰/운영 승인
발급·소비, MD08 활성화 또는 PR 병합을 수행하거나 승인하지 않는다.

## D01-R1: 시간 예산과 확실한 인계

- 기존 600초 MD06 우선권, 관측 60초, 신규 관측 후 예약 5초,
  전체 예약 55초(전환 25 + 원복 25 + 최종 5)를 유지한다.
- 각 25초는 23초 작업 상한 + 2초 종료/인계 여유로 분리한다.
  전환의 초과 사용으로 원복 25초를 차용하지 않는다. 원복은
  정상적인 종료 확인 후에만 진입한다. 최종 단계 자체도 5초 이내다.
- SQL 세션은 부모/자식의 절대 wall/monotonic 기한을 함께 제한하고
  5초 SQL·1초 lock·8초 transaction 제한을 유지한다. 변경 직전
  최소 SQL 여유도 확인한다. 종료 확인에 실패하면 원복을 추측하지 않고
  HOLD로 멈춘다. 외부 DB COMMIT의 결과를 프로세스 종료로 추정하지 않는다.
- 원본 RESULT는 provisional HOLD로 보존하고 최종 확인 및 늦은 확인을
  분리한다. OS 비중단 I/O, 디스크 fsync, 서버 측 미확정 트랜잭션에 대해
  절대적인 실시간 종료를 보장한다고 주장하지 않는다.

## D03-R1: 독립 검사기 장애 격리

- 동일 root peer의 forward/inverse 전용 IPC를 각각 사전 연결·검증한다.
  성공/실패 응답은 phase, operation, 요청 digest 및 공통 기한에 결합한다.
- 전환 경로에서 부분 frame, 지연 응답, EOF, 잘못된 phase 등이 발생해도
  해당 연결만 닫고, 원복에서는 별도의 기존 연결을 사용한다. 재연결이나
  재시도는 하지 않는다.
- root coordinator의 전체 phase 작업(검증, DB probe, 영수증 발행 포함)을
  단일 소유 자식으로 실행하고 기한 종료 시 정확한 자식만 종료·회수한다.
  회수 불명은 둘 다 중단한다. root 검사기 배포는 별도 검토 대상이다.

## D03-R2: SQL 변경 권한 및 독립 확인

- 실제 부모/검사기 PID, process start, boot, Unix peer credentials와
  /proc/locks의 3개 배타 flock 소유권(경로, inode, device 포함)을 확인한다.
- root가 DB-only attempt, forward/inverse 기록, watchdog identity,
  공통/phase 기한, root-pinned timing 및 MD06 원본 증적을 결합한 별도
  `.r3-witness`를 발행해야 한다. 이미 존재하는 증적의 재발행은 금지한다.
- 자식은 실제 DB 세대와 advisory lock, ACL intent/ready/역방향 기록,
  구성/원복 소유권, root witness 및 카탈로그 pin을 확인하며 COMMIT 직전에
  동일 조건을 재검증한다. reload dispatch는 발송 전에 별도 1회 기록을
  남기고 발송 직전 원본 intent를 재확인한다.
- 기존 승인 계약, 정확한 PGDATA 보호, 재실행 차단 및 역방향 소유권 경계
  그대로 유지한다. 신규 root witness는 운영 승인이나 MD08 승인이 아니다.

## D04-R1: 독립 원본 증적 및 재현성

R3는 새 root anchor에서 지정한 canonical JSON 원본과 digest를 읽기만 한다.
이전 R2 summary의 자기 주장만으로 통과할 수 없다.

| 경로 (config 하위) | 필수 자료 |
| --- | --- |
| r3-timing.json | 독립 root pin, runtime/checker tree, ACL program, candidate history, original source digest 및 최대값 |
| r3-timing-source.json | 개별 run ID, forward 성공 / cutoff timeout 후 원복 / COMMIT 불확실 후 원복, wall+monotonic event timeline |
| r3-refresh.json | 기존/신규 projection digest, generation, observation, refresh receipt, original source digest |
| r3-refresh-source.json | 갱신 전후 원본 schedule/status/observation/link JSON, 연결 세대 및 관측 시각 |

측정 원본은 reserved, forward_work_end, forward_closed, inverse_started,
inverse_work_end, inverse_closed, final의 절대 순서·최대값과 refresh 시각을
검증한다. timeout 샘플은 두 시계에서 23초 cutoff에 근접해야 하며 25초
최대 인계를 초과할 수 없다. MD06은 실제 링크 원본과 관측 원본의 시각 및
연결 세대를 확인하고 기존 snapshot_digest 규칙으로 원본 payload를
재해시한다. 실제 독립 검토·측정 원본, 승인, root anchor는 이 개발에서
생성하지 않았다. 실환경 원본/전체 경로 시간 실측 및 별도 승인 전까지
`LIVE_ENABLED=False`, 실제 전환/운영 활성화 HOLD.

## 집중 회귀

- 기존 R1 53 + R2 87 테스트 유지; R2는 보강된 계약에 맞춰 assertion을
  갱신했으며 테스트 개수를 줄이지 않았다.
- R3 51개 신규 장애 주입 및 회귀: 가상 기한, 실제 로컬 Unix socketpair,
  실제 임시 flock, 자식 회수, 원본 digest/시각 등. DB/운영 접속 없음.
- Python 3.12 / 3.13 각각 191 PASS. 범위 확대 로컬 테스트 327개 중
  298 PASS, 29 ACL 환경 실패(6 failures/23 errors): R2 동일 실패 목록.
  이를 PASS로 대체하지 않는다. GitHub Hosted CI로 확인 필요.
