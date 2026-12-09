# MD06-OPS-R2 — 일일 수집 장애 안전 진단

## 관측 (2026-12-08 KST)

운영 Git 202d7749413962a7a5831fcbac899f92f2fdea60. KR 12/01~08
6회 중 4회 성공, US 12/01~05 5회 중 4회 성공. KR 12/02,
US 12/05, KR 12/08 모두 STOPPED_ON_ERROR / attempts=1 /
inserted=unchanged=empty=0. Marker는 정상 보존. HTTP 전송 여부와
근본 원인은 미확정. 12/04 배포 이후에도 성공했으므로 배포 자체를
원인으로 확정하지 않는다. 백업 및 서비스 컨테이너 정상.

## 진단 계약

- 기존 runner의 5-tuple, 종료 코드, 성공 및 기존 상태 계약 유지.
- Marker 이후 실패 위치: PROVIDER_INIT, WINDOW, FETCH,
  BATCH_CONTRACT, QUALITY, STORE. FETCH에는 provider 내부 파싱 및
  요청 전 gate가 포함되며 실제 HTTP 전송을 증명하지 않는다.
- 고정 reason: TOKEN, RATE_LIMIT, KIS_ERROR, DATA_CONTRACT,
  QUALITY, PRICE_CONFLICT, STORAGE, DB_ERROR, COLLECTION_GUARD,
  UNKNOWN. 로컬 타입/명시적 코드로만 분류. 예외 원문, 동적 타입명,
  traceback, 응답, 종목, 비밀정보, SQL/연결 문자열 출력 금지.
- 호스트 wrapper가 docker exec에 FOLIOSENTRY_MD06_SAFE_DIAGNOSTICS=yes
  전달. CLI 기본 출력은 변경하지 않으며 신규 wrapper도 기존 backend의
  단일 행을 허용. 추가 진단 행은 STOPPED_ON_ERROR + exit 1일 때만
  고정 allowlist로 수용. 다른 출력은 기존 REVIEW_REQUIRED 처리.
- md06-last-*.json 구조 변경 없음. systemd journal에만 추가 정보 기록.
- 진단 callback 실패는 기존 실패 결과를 바꾸지 않는다. retry/토큰 갱신/
  marker 초기화/요청 제한/저장 규칙/스케줄/서비스 상태 변경 금지.

## 검증 및 운영 경계

모의 provider/storage 및 Docker wrapper 회귀. 실 KIS 요청, 운영 DB
변경 없음. CI 결과와 병합/배포 승인은 별도. 신규 backend와 호스트
wrapper 적용을 검토하되 MD08 미배포 변경을 무조건 함께 배포하지
않는다. 운영 기준 버전에서의 최소 패치 후보와 별도 배포 승인 필요.
기존 실패에 대한 정확한 소급 진단은 불가. 정상 스케줄에서 실패가
재현될 경우 새 진단 코드 확인, 임의 재시도 및 marker 삭제 금지.
MD08C5-F3A 조사 완료, 활성화 보류. 기존 MD06 정상화 우선.
