# MD08C5-F5N-R4-E-R1 — 운영 DB 전환 pre-arm 통합 보완 (Draft / HOLD)

기준 main: `382efaf829ced5ae21571181e1586d62c1ab5d67` (PR #112).
R4-D 집중 50개 및 R4-E 집중 53개 PASS는 기존 오프라인 증적으로 재사용한다.
R4-D의 독립 baseline 189행과 운영 불변 PASS, root anchor/실제 phase receipt
미발행 HOLD, R4-E의 전환·원복 시간 부족 HOLD를 변경하거나 PASS로 승격하지 않는다.
새 운영 전환, root 승인 발행/소비, MD06 갱신, 실제 접속, KIS, 토큰, 이미지 및
격리 PG17 재실행은 이 PR의 범위가 아니다.

## 1. 공통 기한과 DB-only 진입점

기존 최대 Observation age 60초, 600초 timer/MD06 pressure 여유, forward 최소
20초·inverse reserve 25초, SQL step timeout 5초를 그대로 유지한다.
`work_envelope()`은 현재 INSTALL 27문 및 REMOVE 15문의 exact SQL 프로그램을
fingerprint로 묶고 각각 135초·75초의 최대 step 예산 합을 검증한다.
이는 보장된 전체 WCET가 아니다. COMMIT, reload, ownership, config/ACL readback,
독립 검사, 호스트 I/O도 추가되므로 이 합보다 더 많은 시간이 필요할 수 있다.
60초 총 신선도와 25초 원복 예산으로는 현재 경로가 충족되지 않는다.

- `apply_reviewed()`의 DB-only 경로에서 static infeasibility를 확인하고
  `DB_AGGREGATE_TIME_RESERVE`로 중단한다. 실 검사기 실행, refresh, durable
  reservation, phase 기록 및 mutation 이전이다. 기존 trust pin은 먼저 확인한다.
- 실제 machine의 `arm_budget()`에서도 남은 wall/monotonic 시간과 전체 SQL
  workload를 재확인하고, 실패 시 budget 객체도 활성화하지 않는다.
- 예약 성공 경로는 단일 common wall/monotonic end와 원복 reserve를 O_EXCL
  budget record로 저장한다. 후속 phase는 이 기한을 늘리지 못한다.
  ACL INSTALL/REMOVE 첫 SQL 이전 전체 단계 예산을 다시 확인한다.
- 현재 코드는 전체 시간조건을 **해소하지 못한 상태에서 차단하도록 보완**한 것이다.
  현재 경로를 실제로 실행 가능하게 하려면 전체 transaction 및 호스트/검사기
  I/O의 종료 상한을 구조적으로 재설계하고 검증해야 한다. 단순히 step timeout을
  줄이거나 평균/최소 측정값으로 예약하지 않는다. 기한, 신선도, 원복 예산을
  완화하지 않는다. 기존 config/ACL ownership 및 제한적 원복 조건은 그대로다.

## 2. 독립 root pre-arm 및 ACL pin

기존 transition anchor와 별개인 `/etc/folio-sentry/f5n-db-prearm.sha256`를
추가 검토 입력으로 이용한다. 이 PR은 어떠한 anchor도 발행하지 않는다.
기존 private review 디렉터리의 canonical `prearm.json`은 review SHA, DB CID,
SQL 및 reload generation, HBA/TLS 후보·원복, 정확한 ACL SQL 프로그램,
기존/설치/원복 카탈로그 SHA 및 독립 catalog evidence, 후보 런타임,
checker, watchdog 디렉터리 identity, MD06 before/after projection 및 갱신 receipt를
같은 검토본에 묶는다. 모든 root pin이 존재하고 일치해야 한다.

`catalog-evidence.json`은 root가 독립 검토한 별도 입력으로서
`ACTUAL_PRODUCTION_INDEPENDENT_REVIEW` 범위, DB 및 SQL/reload generation,
ACL 프로그램, 세 카탈로그 pin, source receipt SHA가 일치해야 한다.
이 문서만으로 실제 installed/rollback 결과를 의미하지 않는다. 이후 live catalog
검사 및 COMMIT 직전 소유권 확인은 그대로 유지한다. R4-A 격리 설치/원복
digest를 운영용으로 자동 복사하거나 baseline과 rollback raw digest가 같다고
가정하지 않는다. 실제 독립 pin은 아직 발행되지 않았다.

## 3. 독립 검사기 / 단계별 영수증

전환과 원복에서 로드된 설정의 증적을 얻고 live phase request를 한 번 기록한다.
요청은 root review 해시, direction, challenge, HBA/load generation, reload epoch,
common deadline 및 phase deadline을 포함한다. forward는 inverse reserve를
사용할 수 없다. root receipt는 request SHA를 포함하고, 요청 후에 생성된
서로 다른 backend·MD06·backup 읽기 전용 실제 세션을 기존 독립 checker로
검증해야 한다. requester는 root 소유 receipt를 읽고 request/phase/generation
재검증 후에만 다음 단계로 간다.

`md08_f5n_independent.publish_live_phase()`는 root-only adapter다.
고정 root-owned checker 경로에서 별도 검토된 connection factory를 받아
deadline을 전달하고 실제 held session을 검증한다. phase별 root attempt를
atomic no-replace로 예약한 뒤에만 접속하며, 예외 후 재접속·재발행은 하지 않는다.
실패 단계 기록은 남기고 receipt는 발행하지 않는다. root 승인 발행 API가 아니다.
실제 factory 구현/검증·실행 배치는 아직 필요하다. 접속 권한이나 비밀을 이 PR에서
발급/조회하지 않는다. 기존 TLS peer 검사 및 소유권 재검사를 생략하지 않는다.
watchdog의 root-pinned inode를 dirfd로 고정하므로 기존 공유 .local의 권한을
변경할 필요가 없다.

## 4. 후보 런타임과 MD06

R4-B-R5 후보 source tree digest
`38c386f68923f01e5361595fa2b91cee76ea6aa5d0eaec99cb9003e901134009`는
기존 증적을 참조하는 pin이다. retained user venv는 수정하지 않는다.
실제 실행은 별도 독립 검토된 root-controlled
`/opt/folio-sentry/f5n-db-runtime` 아래의 staged venv 및 checker로 한정한다.
실행 prefix, executable, module 경로, isolated/no-bytecode 모드, 전체 tree
파일 bytes/mode/경로 및 checker subtree digest를 확인하며 symlink, hardlink,
mutable entry, 파일 교체, 초과 크기/수/용량은 거부한다. 이 staging은 아직
준비되지 않았으며 기존 candidate digest를 새 staged-tree pin으로 재사용하지 않는다.

MD06은 기존 `refresh_projection_and_observation`의 정식 publication을
별도 승인 경로에서 수행하고 새 generation 및 linked Observation을 독립 검토한
후 최종 review를 만든다. `md06-refresh.json`은 이전/이후 projection digest,
generation, observation timestamp를 root pre-arm과 결합한다. stale/future,
동일 digest 재사용, link 불일치, review 후 갱신 또는 60초 초과는 차단한다.
기존 writer를 우회하는 새 publication 경로나 전환 중 자동 refresh는 추가하지
않는다. 현 시간조건이 불충족이므로 기존 MD06 link를 이번 작업에서 invalidate
하거나 갱신하지 않는다. 실제 refresh 및 별도 연결부 실행은 미수행 상태다.

## 5. 테스트와 남은 gate

- 신규 오프라인 테스트는 합성 객체/임시 디렉터리만 사용. Python 3.12/3.13
  각각 53건 PASS. 기존 50/53 PASS 재사용, 새 테스트 수에 합산하지 않는다.
- 기존 F5N 136건 회귀 실행에서 기존과 동일한 107건 PASS, 29건은 local
  `getfacl/setfacl` 부재의 CONFIG_ACL_UNAVAILABLE. 수정 전후 동일 실패 목록.
  ACL 실제 kernel 검사/Hosted CI는 별도 결과로 판단한다.
- 남은 필수 gate: 전체 forward/inverse 상한 재설계·검증, root-controlled 후보
  및 독립 접속 factory의 실환경 검토, 실제 독립 ACL pin, MD06 refresh와
  최종 review 연결, 별도 DB-only root 승인 및 향후 실제 전환 승인.
- **PRODUCTION_ADMISSION=HOLD / MD08_ACTIVATION=NO**. Draft이며 병합·배포
  승인이 아니다. 기존 PASS·HOLD 저널과 파일을 수정하지 않는다.
