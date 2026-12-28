# MD08C5-F5N-R4-E-R7 — MD06 전체 원본 변경 경계 (OFF)

기준 PR #113 R6 HEAD: `9406aa70ac14a7843bbc5bdfaff2d79a36151b9d`.
기존 Hosted CI 2,192 PASS/330 subtest PASS, 집중 439 PASS 및 PASS/HOLD 이력을
보존한다. R6 사후 검토의 D03-R2-R4와 D04-R5를 같은 변경 경계에서 보완한다.

## 여섯 원본과 독립 증적

- Projection manifest `md06-ro-generation.json`, schedule, KR/US 상태 파일,
  `md06-host-observation.json`, `md06-ops-link.json`의 원문 SHA-256을 결합한다.
- R7 독립 refresh source는 기존 before/after capture에 `manifest_raw`를
  추가한다. Manifest schema, policy, generation, 기록 시각과 세 payload
  digest를 검증한다. 기존 projection digest 공식은 그대로 유지하며
  R7 root pin이 원문 전체의 source receipt digest를 추가 결합한다.
- R7 독립 실제 시간/refresh 원본은 새 목적 식별자와
  `/etc/folio-sentry/f5n-db-r7-{timing,refresh}.sha256`,
  `r7-{timing,refresh}[-source].json` 경로만 사용한다.
  기존 R6 증적은 보존하되 R7 승인 또는 실측 증적으로 승격하지 않는다.
  실제 증적 발행은 이 변경에 포함하지 않는다.

## 동일 변경 감시 범위

- 기존에 검증한 worker snapshot을 새 세대로 교체하지 않는다. 감시 등록
  후 projection 디렉터리 전체, observation/link, root pin과 review 원본을
  두 차례 읽고 정확한 원문, private metadata, inode, 세대 및 신선도를
  재검증한다. Projection 파일 세트는 정확히 네 개여야 한다. 누락,
  예상 밖 entry(임시 파일 포함), symlink, hardlink, 권한 및 크기 오류는 HOLD.
- Quiet의 느린 host 관측부터 최종 검사까지, arm의 절대 기한 산정부터
  승인 없는 in-memory budget 채택까지 같은 감시를 연장한다.
- 설정 교체는 위 원본과 managed config, intent, root witness, lock을
  하나의 감시 경계에 등록한다. 최종 여섯 원본 identity 검사 후 실제
  kernel lock/owner 확인, 마지막 이벤트 큐 drain, 기존 CAS rename 순서를
  유지한다. 변경 또는 미확정 감시 상태에서는 설정 교체·성공 영수증을
  기록하지 않는다. 원복도 동일 경계를 사용하며 소유권 조건은 그대로다.

## 검증과 제한

Python 3.12 및 3.13 각각 473/473 PASS: 기존 439 + 신규 장애 주입 34.
원본 삭제·변경·동일 바이트 교체·변경 후 복원, archive manifest 불일치,
실제 임시 파일/감시/CAS, source guard 내 owner 상실, Quiet 및 arm의
관측 도중 원본 변경, 기존 worker parser 연결, 제한적 inverse 경계를 검사했다.
실제 PG17, Docker, MiniPC, 운영 승인 발행/소비는 사용하지 않았다.

R7의 추가 원문 확인 I/O를 포함하는 실제 PG17/host 전체 시간 및 독립 root
증적은 미검증이다. Linux inotify 및 metadata 검사는 협력적 소유권 내
변경 감시이며 비협력적인 privileged writer에 대한 다중 자원 원자적 CAS가
아니다. 기존 600초 MD06 우선권, 25+25+5초 기한, DB 전용 일회성 승인,
재실행 차단 및 정확한 소유권 원복을 유지한다. Legacy/runtime/candidate
gate OFF 및 production admission HOLD. 실제 운영 변경, KIS 호출, 신규
토큰 발급, MD08 활성화, 기존 증적 변경/삭제 또는 PR 병합 없음.
