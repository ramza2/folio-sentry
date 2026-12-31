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

## R2 — 승인된 Lab 전용 SCRAM delta 및 연결부 개발 (Draft / HOLD)

#114 기준에서 유일하게 변경된 엔진 파일은 `md08_f5n_r4g_lab_peer.py` 이다.
기존 blob `59a251e991d5e67d78c6783f21471c923e9b5a73`, 신규 blob
`22f301325f33c2edfc670e85e37dc6482338aee7` 을 구분하고, 나머지 app 파일은
기준 commit의 blob과 동일해야 한다. 실제 gate는 변경하지 않는다.

- TCP peer는 기존 역할/manifest/namespace/일회성 ledger claim 확인 이후에만
  별도 Lab PG의 신규 합성 SCRAM 자격을 fixed root/run 경로에서 읽는다.
  UID0, 0600, 단일 링크, 65바이트의 정확한 형식 및 안정 inode가 필수다.
  Unix socket peer는 비밀번호를 사용하지 않는다. 운영 자격/PG 환경/서비스 설정,
  HBA trust 완화, 재접속은 허용하지 않는다.
- Launcher에 고정 PG17 local socket·PGDATA, 별도 DB/두 peer /32 네트워크,
  기존 7개 HBA/TLS 바이트 pin, split UID ACL, 합성 자격 SQL stdin 발급 및
  읽기 전용 SCRAM 형식 확인, pinned venv·MD06 staged source 준비 코드를 보완했다.
  이미지 pull/build 및 운영 DB 자격 접근은 없다. host PG17 binary 경로만 대상으로
  하며 pinned Docker 이미지에서 host namespace를 연결하는 경로는 미완료다.
- 고정 엔진의 실제 cap-zero launcher PID 결합, 기존 Archive/closure auditor 재사용,
  실제 자식 exit와 local PG 남은 세션 검증 이후에만 독립 증적 발행을 시도하도록
  개발했다. 이 보조 함수들은 아직 실제 scenario pipeline에 연결되지 않았다.
  불완전한 정적 review 복사로 독립 증적을 발행하지 않는다.

집중 오프라인 검사: Launcher 33/33 PASS (기존 23개, 추가 10개;
비밀번호 없음 검사 1건은 승인된 Lab-only 계약으로 갱신). 관련 #114 peer
회귀 검사 R4G-R5 39/39, R4G-R8 20/20 PASS. 총 92개 검사 PASS.
테스트는 로컬에서만 수행했으며 실제 PG17/Docker/TCP는 실행하지 않았다.
기존 142개와 합성 세 시나리오 SUCCESS는 이전 증적으로 유지하며 이번 변경으로
실제 PG17 SUCCESS 또는 실제 시간 실측으로 승격하지 않는다.

독립 소스 검토에서 발견된 남은 완료조건:

1. 실제 PG17 host binary 여부 및 기존 이미지 전용 구성 경로, 독립적으로 승인된
   schema 원본과 정확한 189개 catalog 복원. 현재 read-only MiniPC 증적으로
   host binary 및 필요한 schema artifact를 확인할 수 없다.
2. #114의 refresh.prepared()가 publication 전에 기존 linked snapshot의
   신선도를 검증한다. 보존된 MD06 6개 파일은 시각 연결이 일치해도
   MiniPC 사전검증에서 약 179594초 경과. 별도 Lab 복사본의 fresh linked
   publication과 실제 host timer facts의 최신 결합이 아직 미완료다.
   운영 MD06을 수정하거나 stale 검사 완화하지 않는다.
3. 실제 per-scenario manifest, 초기 catalog/loaded generation, 별도 UID1000
   owner 및 distinct TCP/local peer process template 발행, 세 시나리오 순차
   초기 상태 복구와 archive 지속 보존·전체 프로세스 회수 연결이 미완료다.

따라서 R2는 연결부의 중간 Draft다. `REAL_PROVISIONING_LINKED=False` 와
`R4H_LIVE_PROVISIONING_LINK_NOT_IMPLEMENTED` 유지. 실제 실행·병합 준비 PASS
아니다. 기존 운영/증적 미변경, KIS·토큰·운영 승인 발급/소비 없음,
격리 실행 없음, production admission HOLD.

## R2 후속 — 기존 R4-A 리허설과 Launcher 연결 (Draft / HOLD)

이 기록은 위의 이전 HOLD를 지우지 않는다. 기준 PR #115 HEAD
`0632e8a95f443884353d93c3ec9de422ace3ff84`에서 Launcher·집중 테스트·이 문서만 수정했다.
승인된 Lab 전용 SCRAM Peer를 포함한 #114 엔진 파일은 이번 변경에서 그대로 유지했다.

- D01: R4-A의 schema-only TOC 분리, 빈 public schema의 제한적 처리, 정확한
  189행 baseline 일치 및 허용 ACL 차이만 복원하는 기존 절차를 연결했다.
  별도 승인된 실행 시에만 운영 카탈로그/스키마 메타데이터를 local socket
  read-only로 읽고, 전용 Lab에만 복원한다. 운영 테이블 데이터는 복제하지 않는다.
- D02: R4-A 저널 pin, 기존 6개 MD06 복사본 및 R7 linked refresh, host lock/timer
  재검증, 실제 역할 PID/namespace 기반 owner·peer 연결과 #114 독립 archive
  검증/발행 함수를 Launcher에 연결했다. 운영 MD06 파일은 쓰지 않는다.
- D03: 세 시나리오별 별도 초기화 → 복원 → 엔진 1회 → 원본/독립 archive 확인
  → 호스트 신규 전용 증적 폴더 보존 → 소유 프로세스 정상 회수 및 신규 Lab
  경로 정리를 연결했다. 앞선 시나리오 증적은 다음 시나리오와 분리하며 실패
  시 후속 시나리오/자동 재시도는 중단한다.

검증: Launcher 43/43 PASS (기존 33 + 신규 10, 오프라인). 기존 변경 영향이
없는 Peer R5 39 및 R8 20 검사는 재실행하지 않고 이전 PASS를 재사용한다.
합계 102개의 PASS 증적(43 실측 + 59 재사용). 142개 및 합성 세 시나리오
SUCCESS는 역사적 증적이며 이 Launcher의 실제 PG17 실행 성공이 아니다.
신규 테스트는 fixture/IPC 및 모의 순차 실행 경로를 검증하며 실제 PostgreSQL,
Docker 및 네임스페이스는 생성하지 않는다.

**남아 있는 실행 차단:** native PG17 binary/namespace/UID 호환성은 MiniPC에서
확인되지 않았다. 기존 R4-A의 로컬 고정 Docker 이미지가 존재하더라도 native
PG17이 없으면 Docker-image-to-isolated-namespace 연결은 여전히 미완료다.
새 연결의 실제 PG17 전환·원복·Archive 및 소요시간은 미검증이다.
`REAL_PROVISIONING_LINKED=False` 및 기존 merged gate OFF를 유지한다.
물리 실행 및 병합 준비 완료가 아니다. 운영 DB 변경, 실제 KIS/토큰/운영 승인,
MD08 활성화, 이미지 pull/build, 이전 증적 변경·삭제는 수행하지 않았다.

## R2 PG17 runtime connection — 2026-12-31 (Draft / HOLD)

Previous Head `4c08951ff3618af23182e2b67bb4295441bcc55d` CI run
`52880677257` SUCCESS; previous 102 PASS evidence and all prior HOLD records
remain unchanged. This update changes only the Launcher, its focused tests, and
this record. #114 engine (including the already approved Peer SCRAM delta) is
unchanged.

The R4-A rehearsal used the fixed image
`sha256:526f86d93c6ea08fd3f1fe5605650cacc781b2c6013169a0ad8f42c7d3d84f32`
with UID/GID 70, read-only root, private tmpfs, no network, no host mounts,
no capabilities, and an exactly owned container. Its archived PASS is reused;
the prior container was cleaned up, not a reusable live PG instance.

- Preflight remains read-only. Select native PG17 only if postgres, initdb,
  psql and pg_restore are all executable and report the same 17.x release.
  Otherwise select the pinned local image only if exact ID, Linux architecture,
  volume scope and bounded image size match. No image tag, pull, build or
  automatic retry. A selected source does not mean actual execution verified.
- In a future separately approved and gated run only, the image connector
  creates one uniquely labelled, never-started, network-none/read-only
  export helper; its entrypoint is /bin/false. Export is capped at 512 MiB in
  the new private stage, and the exact helper is rechecked/removed before
  PostgreSQL starts. Intent/failure/cleanup receipts use the existing once
  reservation; no prior journal is rewritten. No production PGDATA binds.
- Extract the fixed exported rootfs in one bounded private tmpfs using the
  standard tar data filter, disallow escaping paths/special files and clear
  privileged file metadata. Only new Lab work/cert directories and four
  specific standard devices plus private shm are mapped. Read-only image
  root, exact PG program names, chroot, no-new-privileges and dropped
  capabilities; PostgreSQL remains a directly owned UID70/GID70 process in
  the existing #114 Lab PID/mount/network arrangement. Root local clients
  retain UID0/GID70 only for the root-owned TOC and Lab socket. R4-A's
  shared_buffer/max_connection settings are reused.
- Reuse the same image rootfs across three fresh clusters. Native/ image
  execution both use the existing schema restore, independent archive,
  ownership/reap and timer contracts. Check current 600s margin before
  each start and preserve the existing 25/25/5/60s execution deadlines.

Focused Launcher **52/52 PASS** (previous 43 + 9 added, fixtures/mocks only).
Previous unchanged peer 59 PASS reused; total 111 PASS evidence. No PG17,
Docker container creation/export, chroot, namespace creation, or actual
database scenario was run in this development environment. Current native
PG17 availability and local image metadata require the operator's read-only
MiniPC output; historical image evidence is not a current observation.
The export/chroot filesystem compatibility, actual UID/network/mount
behavior and end-to-end timing are not yet physically verified. The
export helper's Docker memory/CPU/PID bounds are not a claim that the
subsequent directly supervised PostgreSQL processes have the same cgroup.
They must remain within the reviewed Lab resource boundary at actual
acceptance. **REAL_PROVISIONING_LINKED=False; all four merged gates OFF.
No actual execution or merge readiness claimed.** No operating change,
KIS, token/operational approval, activation or old evidence mutation.

## R2-R1 — 승인된 기한 계산부 source pin 정합성 (Draft / HOLD)

기준 PR #115 HEAD `8558206537420a25b32ddf2847ac6449ddb6a9eb`.
기존 111개·35개 집중 PASS, Hosted CI 2,808개 PASS 및 424 subtests PASS
(run 52888190326)와 기존 PASS/HOLD 이력은 그대로 보존한다.

D01만 수정: `observe_repo()`는 PR #114 기준 Git blob
`adedb5fd71f2de4963dc1971b433eb16bb604a29`과 승인된 기한 계산부
`backend/app/md08_f5n_deadline.py` 신규 blob
`807910d2f5d12c27219f3899f97007877cf3f50e`을 정확한 경로에서 모두
대조한다. 기존 Lab Peer 예외는 그대로 유지하며 나머지 app 파일은
기준 blob과 정확히 일치해야 한다. 미승인 source 변경은 HOLD이다.

신규 회귀 테스트 3건: 승인된 실제 파일 바이트 및 원본/후보 pin 결합,
기한 계산부의 기준 pin 대체 차단, 기한 계산부·Peer·다른 app 파일의
미승인 바이트 변경 차단. 수정 전 정상 승인 후보와 기준 pin 대체 검사가
실패한 것을 재현했고, 수정 후 Launcher 집중 55/55 PASS (기존 52 + 신규 3).
Git 출력만 모의하며 파일 바이트는 실제 후보 복사본으로 비교한다.
실제 PG17/Docker/운영 환경은 실행하지 않았다.

기한 계산부·Peer 및 다른 엔진 파일 변경 없음.
`REAL_PROVISIONING_LINKED=False`, merged Gate 4개 OFF, 600초 조건,
기존 기한·일회성·소유권·증적 보호 유지. 실제 격리 실행, 운영 변경,
KIS/토큰/운영 승인 발급·소비, MD08 활성화, 이미지 작업, 기존 증적
변경·삭제 및 병합 없음. MiniPC PG17/격리 환경의 실제 호환성은 별도
읽기 전용 확인 대상이며 이 개발 결과를 실제 수행 증적으로 승격하지 않는다.
