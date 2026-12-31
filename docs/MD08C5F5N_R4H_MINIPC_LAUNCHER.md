# MD08C5-F5N-R4-H-R1 — MiniPC 격리 PG17 Launcher 연결부 (Draft / HOLD)

기준 main `1281d1484024dd8b324ebe2c478b29e3a0d594cf` (PR #114). 운영 Git `b7cc604858cf3bbff35167f1a553be01a1399e83` 및 `/home/ramza/folio-sentry` 는 변경하지 않는다. #114 엔진의 소스, 검증 조건, 4개 merged gate는 변경하지 않는다.

**실제 격리 실행 준비 완료가 아니다.** R1은 잘못된 기존 증적/경로 연결과 fail-open 결함을 수정한 Draft 중간 결과다. `REAL_PROVISIONING_LINKED=False` 는 실제 역할/독립 증적 발행 경로가 완성되지 않았음을 나타낸다. 이 값은 실행 인자나 환경 변수로 변경할 수 없으며, 임의로 변경해서 실행하지 않는다. `--confirm` 및 내부 child 진입점도 HOLD이다. 아래의 root 준비 코드 및 엔진 호출 보완은 미실행 개발 코드이며 실환경 검증이 아니다.

## 변경 사항

- 실제 R4F 후보 venv 위치 및 1,732개 파일·779개 pyc를 포함한 기존 manifest 방식 사용. 설치·재컴파일 없음. root immutable runtime pin과 역사적 후보 manifest pin을 구분.
- MD06 source, projection, shared의 정확한 6개 경로 및 3개 원본 바이트 대조.
- 기존 PostgreSQL 이미지의 고정 ID를 읽기 전용으로 확인할 수 있게 보완. 이미지 존재는 PG17 Lab 실행 가능 판정이 아님.
- 실제 PG17 189개 baseline catalog의 원본 digest `9f64b93daff604ce9499298bbb6d97a61f35b7858c27ee62e3994d44aa013330` 완전 일치 조건. 행 수만 같으면 HOLD.
- 수집 KR/US 및 백업 timer의 대상 서비스, queued jobs, active/waiting, 600초 margin 재검사. 기존 3개 운영 lock을 생성·수정 없이 독점 획득하도록 연결. 현재 실제 진입은 차단.
- 최초 HOLD에 예약/준비 생성 금지, 기존 stage 덮어쓰기·삭제 금지, 고정 신규 실행 슬롯, 실제 시도 기록을 보존, cleanup 결과를 최초 오류와 구분.
- `-I` Python에 무효인 PYTHONPATH 의존 제거, RO bind remount 실패 차단, 다음 시나리오에서 #114 `_prior_complete` 검증 재사용. 미검증 사전 발행 closure/다음 review 단순 복사로 진행하지 않음.

## 기존 증적

- 142개 집중 PASS, 3개 합성 시나리오 SUCCESS: 기존 증적으로 재사용. 실제 PG17 전환 시간으로 승격하지 않음.
- 신규 Launcher 기존 9개 및 추가 12개 오프라인 검사: 21/21 PASS (ChatGPT 개발 환경, 실제 MiniPC 미실행).
- 기존 후보 venv tree `38c386f68923f01e5361595fa2b91cee76ea6aa5d0eaec99cb9003e901134009`.
- R4F-R2 journal `eb1d0c72d83f1c21d9e284116265f246c51d327e356dcef0c58d52b9c473c4be`.
- 600초 안전조건, R7 forward/inverse/final/total 25/25/5/60초 계약 유지.

## 잔여 필수 연결부 (실행 및 병합 전)

1. **D01:** 기존 Docker PG17 이미지와 host Python/UID70·1000, 공유 PID/마운트 및 분리 네트워크를 연결하는 실제 Lab provisioning 미완료. host PG17 binaries가 없으면 이미지가 있어도 HOLD.
2. **D02:** 실제 cluster/initial-state/launch authority/UID1000 owner 및 distinct peer, timer/MD06/catalog의 독립 관측에서 실행 시점 root 검토 원본을 발행하는 고정 경로 미완료. 실행 후 independent archive review/closure 발행과 다음 시나리오 초기 상태 복구·신규 세대 결합 미완료. R7 runner가 자체 발행한 증적을 독립 pin으로 대체하지 않는다.
3. **D03:** 현재 오프라인 연결부 보완만 확인됨. 실제 namespace/PID 생성·격리 종료·잔여 리소스 회수·호스트 재검증 및 실행별 전체 시간 실측 미검증.

## R1 후속 독립 검토 — 고정 엔진 인증 계약 충돌 (HOLD)

기준 `1281d1484024dd8b324ebe2c478b29e3a0d594cf` 의 관련 엔진 6개 파일을 GitHub 원본 blob과 바이트 일치 확인했다. 기존 21개 오프라인 검사 및 신규 2개 소스 계약 재현 검사(23/23 PASS). 실제 PostgreSQL·Docker·TCP는 실행하지 않았다.

- `md08_f5f_prepare.bootstrap` 은 정확한 7개 baseline HBA 행을 요구한다. `folio` 일반 TCP에서 RFC1918 주소가 일치하는 최초 행은 `host all all all scram-sha-256` 이다. `md08_f5d_transition.Plan.candidate` 의 prefix는 MD08 Writer·Definer 전용이므로 `folio`의 인증 방법은 forward/inverse 모두 동일하다.
- `md08_f5n_r4g_checker._comparison` 및 `md08_f5n_r4g_lab_peer.validate_topology` 는 relay와 비교용 주소가 사설 IPv4이며 서로 구분되는 실제 PG 관측을 요구한다. loopback 또는 Unix socket으로 두 주소를 대체하면 계약 불일치다.
- `md08_f5n_r4g_lab_peer.serve_phase_peer` 는 `user="folio"`, `passfile="/dev/null"`, `sslmode="disable"` 로 접속하고 비밀번호 또는 서비스 설정을 전달하지 않는다. `_peer_runtime` 은 모든 `PG*` 환경변수도 차단한다. 따라서 이 고정 소스의 인증 경로만으로 SCRAM을 충족할 수 없다.

이것은 Launcher 사전 준비 누락만으로 설명되지 않는 **#114 고정 Peer 인증 계약 문제**다. 사전검증의 기존 `merged_conflicts` 항목에 `R4H_FIXED_PEER_SCRAM_CREDENTIAL_UNAVAILABLE` 를 기록한다. 실행 차단은 유지하며 실제 Lab 구성, 독립 증적 발행, 세 시나리오 연결 및 전체 프로세스 회수 완료를 주장하지 않는다. 기존 오프라인 테스트 성공은 실 DB 접속 성공이 아니다.

권장 최소 변경(별도 승인 필요): Lab 전용 합성 PostgreSQL 자격의 발급·사용·회수 경로를 고정 Peer 접속부에만 연결. 운영 HBA 7개 규칙, 원본 카탈로그 digest, 실제 주소 독립 검증, PG 환경변수 차단, 600초 및 R7 실행 기한, 기존 생산 Gate와 나머지 엔진은 유지. 허용된 별도 Lab 자격만 사용하며 운영 DB/KIS 자격을 재사용하지 않는다. HBA trust 완화, /dev/null 대체, 위조 영수증, 엔진의 독립 검증 우회는 금지. 이 범위 변경 승인 전에는 더 이상의 실 Lab 실행 경로를 개발·활성화하지 않는다.

## 실행 제한

이 Draft는 실제 인수검사에 사용하지 않는다. 운영 전환, KIS, 신규 토큰, 운영 승인 발급·소비, MD08 활성화, 이미지 pull/build, 자동 재시도, 기존 증적 삭제/덮어쓰기는 금지한다. 실제 격리 PG17 실행 없이 테스트한다. `PRODUCTION_ADMISSION=HOLD` 유지.
