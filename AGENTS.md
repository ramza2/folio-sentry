# FolioSentry — Agent Instructions

## 프로젝트 정체성
- 개인 1인 사용을 위한 국내·해외 주식/ETF 포트폴리오 모니터링 도구.
- 보유/관심 종목 등록, 시세·차트 분석, 종목 뉴스, 규칙 기반 신호, 알림 제공.
- **주문 자동 실행, 수익 보장, 공개 투자자문, 유료 사용자 기능은 범위 밖**.
- 기본 UI·설명·문서는 한국어. 코드 식별자·API 필드는 영어.

## 개발 우선순위
1. 사용자 정보·API 키·보유 자산 보호와 신뢰할 수 있는 데이터.
2. 재현 가능한 지표·신호 계산, 근거 표시, 장애 시 fail closed.
3. 최소 의존성, 작은 단위 구현, 테스트, 비용 절감.
4. AI는 뉴스 요약·설명만 담당. 최종 신호는 결정론적 규칙 엔진에서 생성.

## 아키텍처 원칙
- 모노레포: `backend/` (FastAPI + Python), `frontend/` (React + TypeScript), `docs/`.
- PostgreSQL, Docker Compose. 개인용 MVP는 별도 Redis/Kafka/마이크로서비스 금지.
- 시세/뉴스 공급자 의존성을 adapter/interface로 격리하고, 제한·재시도·캐시·중복 제거 적용.
- 국내/해외 시장을 모두 `exchange + symbol + currency`로 식별. 시간은 UTC 저장, 시장 타임존에서 일정 계산.
- 시세에는 시점, 출처, 조정 여부, 누락/지연 상태를 함께 보존.
- 신호에는 전략 버전, 지표 입력, 임계값, 근거, 계산 시점, 데이터 상태를 저장.
- 최신성/무결성 미확인 시 매수·매도 신호를 억제하고 오류 상태를 표시한다.
- 뉴스는 제목, 출처, 공개 시각, 원문 URL, 종목 관련성·중복 그룹을 중심으로 저장한다. 기사 무단 전문 수집 금지.
- 지표 계산 시 미래 데이터 참조(look-ahead) 금지. 백테스트에는 거래비용과 생존편향 등 제약 명시.

## 고정된 배포 및 LLM 정책 (2026-11-18)
- **최종 배포 대상은 사용자의 집에 있는 개인 MiniPC**다. 회사 GPU 서버/ModelOps 호스트에 FolioSentry 애플리케이션·DB·스케줄러를 배포하지 않는다.
- MiniPC는 Ubuntu 26.04 LTS/8 논리코어/14GiB RAM/39GB 여유 디스크, Docker 29.6.2 및 Compose 5.3.1임을 읽기 전용 사전 점검으로 확인. 18901·18902 포트 미점유. Traefik 상세 네트워크/entrypoint/resolver는 아직 미확인. 실제 환경 확인 전 포트 개방/배포 명령 실행 금지.
- 개인 MiniPC의 다른 서비스에 간섭하지 않도록 별도 Compose 프로젝트·볼륨·네트워크를 사용하고 자원 사용량/백업을 관리한다.
- **LLM은 선택 기능**이다. 종목 뉴스 요약·설명이 필요해질 때 기존 ModelOps Gateway API를 외부 서비스로 호출할 수 있게 adapter로 분리한다.
- MiniPC에 LLM 모델·GPU 런타임 설치를 기본 요구사항으로 추가하지 않는다. Gateway 미연결·장애 시에도 핵심 차트/규칙 신호/뉴스 원문 조회가 동작해야 한다.
- Gateway URL, 인증, 호출 가능한 모델, 접근 정책은 나중에 명시적으로 확인한다. 사용자 보유 수량·평균 단가·계좌 정보를 Gateway로 전송하지 않는다.
- 회사 운영 Gateway를 개인 목적으로 사용하는 경우 **사전 이용 허용 여부**, 원문/요약 데이터 전송과 감사 정책, 네트워크 접근 안전성을 확인해야 한다.
- 상세: `docs/DEPLOYMENT_TARGET.md`.

## 비밀정보·운영 안전
- 모든 토큰, API 키, 계좌 정보, DB 비밀번호는 환경변수/비밀 저장소에서만 로드.
- `.env`, 실계좌·보유내역·실시세 덤프, 로그 내 인증정보는 절대 커밋하지 않는다.
- 외부 API 권한은 조회(read-only) 최소 권한. 주문 API는 구현하지 않는다.
- 로컬 개발 데이터는 가상 종목/가상 보유 내역으로 테스트.
- 사용자의 승인 없이 배포, DB 초기화/삭제, 데이터 마이그레이션, 비밀정보 접근, PR 병합 금지.

## 작업 방법 (Cursor 토큰 최소화)
- 현재 작업 범위의 관련 파일과 이 문서만 읽고 시작한다. 전체 저장소 무차별 탐색 금지.
- ChatGPT에서 작성한 PRD/ARCHITECTURE/ROADMAP를 요구사항의 기준으로 삼는다.
- 작은 작업 한 개씩 구현하고, 범위 외 리팩터링·패키지 도입 금지.
- 구현 결과 보고: 변경 파일, 핵심 변경, 실행한 테스트 및 결과, 남은 위험/차단 사항만 짧게.
- 새로운 설계 결정은 `docs/ARCHITECTURE.md`에 기록하고 필요하면 이 파일도 갱신.
- 기존 운영 서비스나 로컬 컨테이너에 영향을 주지 않도록 이름, 포트, 볼륨, 네트워크를 격리한다.

## 검증 게이트
- Backend: 단위 테스트, 입력 검증, 타임존/휴장/결측 데이터 케이스.
- Frontend: typecheck, build, 핵심 상태 UI 테스트.
- 데이터·전략: 결정론적 fixture, 반복 실행 일치, 중복 신호 억제.
- 실 API 연결 전 반드시 샌드박스/모의 데이터 테스트.
- 장애/레이트리밋/오래된 시세에 대해 오탐 알림이 발생하지 않는지 확인.

관련 문서: `docs/PRD.md`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md`, `docs/DATA_MODEL.md`, `docs/API_CONTRACT.md`, `docs/FIGMA_MAKE_BRIEF.md`.

## Phase 1A 디자인/계약 보호
- `docs/API_CONTRACT.md`에 **계획**된 엔드포인트는 별도 구현 PR 전까지 미구현으로 취급한다.
- `GET /api/v1/demo/overview`는 디자인 미리보기용 고정 허구 데이터다. 반드시 DEMO 표기, 실거래/실시세로 해석 금지.
- Figma Make 산출물의 화면 구조가 확정되기 전까지 Frontend를 임의로 재디자인하지 않는다.
- 금융 소수는 문자열 Decimal로 직렬화하고, 0과 NULL, STALE과 UNAVAILABLE을 구분한다.
- 설계·코드·마이그레이션을 분리하여 변경하며 기존 운영 DB를 자동 초기화/수정하지 않는다.

## AUTH-01 절대 준수사항 (2026-11-19)
- 실제 개인 보유 종목/수량/매수가 등록과 외부 네트워크 공개는 **로그인/세션/Backend API 차단 검증 이후**에만 허용.
- `/api/v1/*`는 로그인 API 하나를 제외하고 기본 거부. 새 API는 인증 미들웨어를 우회하지 않는다.
- 소유자 계정은 CLI로 단 한 번만 생성. **비밀번호 허용 길이 8~128자(사용자 요청 2026-11-19)**. Argon2id 해시, 5회 로그인 실패/15분 잠금, CSRF·Origin 검사, Secure 쿠키 규칙 유지. 초기 비밀번호/비밀번호 재설정 링크/무인 가입 엔드포인트 작성 금지.
- Argon2id 해시, DB에는 세션 ID hash만 저장. HttpOnly + SameSite=Strict 쿠키 유지. 운영 Secure=true/HTTPS 필수.
- 모든 상태 변경은 정확한 Origin 허용목록 및 CSRF 헤더 검사. CORS 와일드카드, auth 우회 플래그, JWT localStorage 금지.
- HTTP 개발 쿠키는 loopback 전용이며 `ALLOW_HTTP_DEV=true`가 명시된 경우에만 예외 허용.
- `docs/AUTH_DESIGN.md`와 인증 관련 테스트를 변경 시 함께 갱신. 계정/세션/로그인 DB 마이그레이션을 무승인으로 실행 금지.
- 소유자 인증 DB 준비/세션 검증 실패 시 개인 데이터 응답 금지.

## UI-02 API 화면 계약 (2026-11-18)
- 유일한 시연용 데이터 원천은 `GET /api/v1/demo/overview`. `frontend/src/demoApi.ts`를 통하지 않는 프론트엔드 가짜 주가/뉴스/신호 배열을 새로 만들지 않는다.
- DEMO 모드 검증 실패, HTTP 오류/네트워크 오류 시 **실제 데이터인 듯한 대체 수치**로 fallback 하지 않는다.
- `UNAVAILABLE` 시세는 가격·평가손익을 빈 값으로 표시한다. 종목마다 서로 다른 `instrument.id`로 상세 연결한다.
- 금액, 수량, 퍼센트는 decimal string 계약을 보존한다. JS float로 잔고/손익 계산 금지.
- 미구현 OHLCV/지표·뉴스 기사·AI 요약·알림 발송은 **미지원/DEMO**로 표시. 실제 결과처럼 꾸미지 않는다.
- Phase 1 CRUD·외부 시세/뉴스·ModelOps Gateway·운영 배포는 UI-02 범위 밖. 실제 UI 적용 전 데스크톱/모바일 브라우저 확인.
- 상세 테스트와 수용 기준: `docs/UI02_DEMO_INTEGRATION.md`.

## AUTH-01 실제 브라우저 검증 게이트
- `AUTH-01 Browser Acceptance` GitHub Actions와 `frontend/e2e/auth-browser-smoke.mjs`를 유지한다.
- 테스트 환경은 일회용 PostgreSQL, 가상 소유자, DEMO 자산, 루프백 HTTP 예외만 사용. 가정 MiniPC/회사 서버/실 API에 테스트 접속 금지.
- 브라우저에서 미인증 요청, 로그인/로그아웃, 세션 복원, CSRF/Origin, API 장애 차단, 390px 모바일까지 확인.
- 한글 스크린샷 검사 시 CI에 한글 폰트를 제공한다. 테스트 러너의 글꼴 누락을 제품 데이터 문제로 오판하지 않는다.
- CI 통과는 운영 배포 승인이나 실제 HTTPS 접근성 검증을 대체하지 않는다.
- 관련 기록: `docs/AUTH_BROWSER_ACCEPTANCE.md`.

## AUTH-02 MiniPC 읽기 전용 사전 점검 (2026-11-19)
- 개인 MiniPC의 컨테이너/포트/자원 상태를 추정하지 않는다. `scripts/minipc-auth-preflight.sh` 결과를 먼저 확인한다.
- 사전 점검 스크립트는 Docker 생성·시작·재시작·중지·삭제, DB 연결/마이그레이션, `.env`나 토큰 열람을 수행하지 않는다.
- 기존 `folio-sentry`·homevoice 등 다른 Compose 프로젝트를 수정하지 않는다. 미리보기 설치를 승인받을 때도 독립 프로젝트/볼륨/네트워크와 loopback 바인딩을 먼저 검증한다.
- 실제 배포 전 사용자가 LAN/외부 접속 선호를 명시하지 않았다면 임의로 공개하지 않는다. HTTP 개발 쿠키는 루프백 전용, 외부 원격접속은 별도 HTTPS/VPN 설계 후.
- 안전 점검 완료 마커는 배포 승인이나 DB 마이그레이션 승인으로 취급하지 않는다.
- 계획/수행 경계: `docs/MINIPC_AUTH_PREVIEW_PLAN.md`. 

## DEPLOY-01 — 집 MiniPC 기존 Traefik/DuckDNS (2026-11-19)
- 실제 MiniPC에는 기존 Traefik, DuckDNS, ipTIME 포트포워딩이 있으며 `https://picknext.ramza.duckdns.org` 사용 중. 2026-11-19 확인한 라우팅 값은 **외부 Docker 네트워크 `proxy`, HTTPS entrypoint `websecure`, TLS resolver `myresolver`**. 이 라우터와 공유기 규칙을 **수정하지 않는다**.
- 배포 설계는 `compose.production.yml` + `compose.traefik.yml`, 정적 Nginx/Vite 빌드(`frontend/Dockerfile.prod`)로 분리. Backend·DB는 호스트 포트 노출 금지. frontend만 기존 Traefik 네트워크에 연결.
- `bash scripts/deploy.sh inspect`로 기존 Traefik 네트워크·entrypoint·resolver 단서를 민감정보 없이 확인, `configure`는 최초에만 개인 설정·암호를 생성, `check`는 배포 없이 검증.
- `db-init`은 **새 FolioSentry DB 생성/마이그레이션/개인 계정 초기화**, `publish`는 **공개 HTTPS 경로 활성화**라는 운영 변경이므로 각각 사용자 명시적 승인 전 실행하지 않는다. PR Draft 상태에서는 금지.
- `scripts/deploy.sh`는 검토된 `main`·깨끗한 워크트리·GitHub 동기화 상태를 실제 명령 실행의 필수조건으로 검증해야 한다.
- 운영 DB 비밀번호를 `.env.deploy`에 담지 않고 사용자의 `~/.config/folio-sentry/pg_password`(권한 600) Docker Secret 파일로 보관. 로그인 비밀번호는 별도 대화형 생성. 모든 값과 토큰은 Git에 기록하지 않는다.
- DuckDNS 하위 호스트 레코드가 기존 IP를 가리키더라도 새 HTTPS 인증서 존재/유효성은 별도 검증해야 한다. 장기 개인 정보 저장 전 외부 VPN/추가 2차인증과 백업·복구 검증.
- 전용 배포 절차: `docs/TRAEFIK_MINIPC_DEPLOYMENT.md`.

- 후보 URL `foliosentry.ramza.duckdns.org`는 DNS 조회/인증서 발급이 실제 확인되기 전까지 **확정 주소가 아니다**. 공개 HTTPS 배포를 승인했다고 해석하지 않는다.
- `scripts/check-duckdns-route.sh`는 기존 `picknext.ramza.duckdns.org`와 새 후보 주소의 DNS IPv4 응답만 비교하고 실제 공인 IP는 출력하지 않는다. MiniPC에서 2026-11-19 IPv4 매핑 **일치 확인 완료**. DNS 일치는 TLS·접근 제어·운영 승인과 동일하지 않다.
- `scripts/check-existing-tls.py`는 기존 PickNext 도메인에 대한 인증서 신뢰와 SAN 커버리지 확인만 수행한다. **새 FolioSentry TLS 인증서 검증 완료로 오인하지 않는다.** 운영 변경·비밀 정보 접근 금지.
- `scripts/deploy.sh configure`는 MiniPC에서 확인된 세 Traefik 이름을 Enter 기본값으로 제안하되, 실제 사용자는 도메인·네트워크 구성 변경 시 값을 검증한다.

## DEPLOY-01 기존 TLS 인증서 검사 결과 (2026-11-19)
- PickNext TLS 인증서 신뢰·호스트 확인 PASS, 잔여 기간 31일, FolioSentry 후보 주소 SAN 포함 **NO**.
- `myresolver` 신규 인증서 발급은 아직 확인되지 않았다. 도메인 DNS 일치나 기존 PickNext 인증서 정상만으로 새 호스트 운영 HTTPS 준비 완료를 선언하지 않는다.
- `scripts/inspect-traefik-acme.py`는 기존 Traefik Docker 메타데이터에서 ACME challenge 방식·호스트 포트 매핑 힌트만 읽고 환경/인증서/설정파일/비밀키를 읽거나 출력하지 않는다.
- HTTP-01은 외부 80, TLS-ALPN-01은 외부 443 도달 및 발급 검증이 필요하다. Docker 포트 공개와 공유기·공인인터넷 도달성은 별개다.
- 실제 Router 공개와 인증서 발급은 별도 명시적 승인 및 운영 전 보안 점검 이후 수행.

## DEPLOY-01 TLS-ALPN 실측 및 사전 게이트 (2026-11-19)
- MiniPC의 기존 Traefik `myresolver`는 `TLS_ALPN_01`, Docker 443 publish, 인증서 저장소 bind/volume mount 확인. 이 사실은 외부 인터넷의 포트 도달, 인증서 발급 성공, 저장소 백업을 **의미하지 않는다**.
- `scripts/deploy.sh check`는 실행 전에 관측된 ACME 설정/443 바인딩/영속 마운트 및 새 DuckDNS 매핑을 검증하여 조건이 바뀌면 fail closed 한다.
- 공개 라우터가 실제 생성되기 전 신규 도메인 인증서 발급 PASS 주장 금지. 공개 전 사용자의 명시적 승인 및 기존 다른 서비스 영향 방지.

## DEPLOY-02 승인 후 공개 가드 (2026-11-19)
- FolioSentry 전용 DB는 초기화되었고 `auth_owner=1`, 운영 비밀번호 최소 길이 8자 정책. 공개 전에 다른 앱이나 DB를 변경/마이그레이션하면 안 된다.
- `scripts/deploy.sh publish`는 사전 점검, 준비된 소유자 계정, `scripts/backup-db.sh`의 검증된 전용 PG dump, Backend 건강 상태를 확인한 후에만 Frontend를 공개한다.
- `scripts/verify-public-https.py`는 신규 호스트의 TLS trust/hostname, 200/Ready, 비로그인 401, Origin 없는 login 403, 기존 PickNext TLS를 **익명·읽기 전용**으로 검증한다. 검증 실패 시 FolioSentry Frontend만 정지한다.
- 백업은 `~/.local/share/folio-sentry/backups`의 사용자 전용 파일(권한 600)이다. 인증 해시 포함 가능: Git/채팅/외부 전송 금지. 아카이브 가독성은 복원 검증이 아니다.
- `unpublish --confirm-stop-frontend-only`는 복구용으로 frontend만 stop한다. 기존 PickNext·Traefik 설정·공유기 포트·DB/볼륨 삭제 금지.
- 신규 TLS 검증과 CI는 브라우저 실인수/외부 도달성/장기 인증서 갱신의 증빙이 아니다.

## DEPLOY-02 운영 인수 완료 (2026-11-19)
- 사용자가 FolioSentry HTTPS 배포 및 브라우저 로그인/DEMO/로그아웃, 기존 PickNext 정상 동작 확인. 실행 Git 커밋 `808aaf9eb1a3a9913574bc7f1495d484379fdae1`.
- 운영 주소 `https://foliosentry.ramza.duckdns.org`. Backend Health, 신규 TLS 신뢰·호스트명, 익명 API 401, Origin 누락 로그인 403 확인 PASS. 최초 SSL 오류 6회 후 7차 재시도에서 PASS; 원인 임의 추정 금지.
- 사용자 전용 pg_dump 사전 백업·SHA256·아카이브 가독성 PASS. **백업 복원·정기화/원격 보관은 검증되지 않음.** 백업 파일과 인증 관련 정보는 절대 Git/채팅에 공유하지 않는다.
- 기존 PickNext TLS와 수동 기능 동작 유지. 기존 Traefik/공유기 변경 금지.
- 다음 개발은 먼저 격리 복원·정기 백업 준비, 이후 Phase 1 Watchlist/보유종목 CRUD. **운영 중 DB를 삭제·재생성하거나 인증 초기화 반복 금지.** 실 포트폴리오 데이터를 DEMO에 섞지 않는다.

## OPS-01 백업 복원 시험/정기화 경계 (2026-11-19)
- 운영 `foliosentry-prod` DB·Backend·Frontend·Traefik은 **현재 공개 운영 중**. 백업 복원 검증을 위해 운영 DB 복원, 컨테이너 재시작·중지, 볼륨 교체/삭제는 절대 하지 않는다.
- `scripts/verify-backup-restore.sh`는 *사용자가 선택한 비공개 archive*를 체크섬 확인 후 **새 postgres:17-alpine 컨테이너(네트워크 none/host port 없음/tmpfs 데이터)**에만 복원, schema/owner만 확인하고 임시 컨테이너를 정리한다. 실제 비밀번호 해시·세션 내용은 출력하지 않는다.
- `scripts/backup-db.sh --confirm-daily-backup`은 운영 DB에 읽기 전용 pg_dump만 수행하며 기존 `--confirm-prepublish-backup` 호환성을 유지한다. `scripts/run-daily-backup.sh`은 새 백업 검증 후에만 14일 이상 된 `daily-` 파일의 SHA256 검증된 쌍만 삭제. `prepublish-` 파일과 불명 파일은 절대 삭제하지 않는다.
- `ops/systemd/foliosentry-backup.timer`은 준비용 파일이며 MiniPC에 실제 등록/활성화되지 않았다. 사용자의 별도 승인 전 `systemctl --user enable/start`, `loginctl enable-linger` 금지.
- CI 격리 synthetic PostgreSQL 테스트 성공과 MiniPC 실 백업의 복원 성공을 혼동하지 않는다. 로그·GitHub·채팅에 DB/해시/백업 원본 전송 금지.
- 상세 운영 절차: `docs/BACKUP_RESTORE_OPERATIONS.md`.

## OPS-01 MiniPC 격리 복원 인수 결과 (2026-11-19)
- GitHub `main@1a836304328f67c2603453f1d24a7965d626f759`을 사용자 MiniPC에 fast-forward 후, 최초 prepublish 백업을 네트워크 없는 임시 PostgreSQL로 복원·인증 스키마·소유자 1명 검사 PASS.
- 사용자 출력: `FOLIOSENTRY_ISOLATED_RESTORE_TEST_PASS`, `FOLIOSENTRY_OPS01_RESTORE_PROBE_PASS`. 운영 DB/컨테이너 변경 없음. 정리 결과는 `ON_EXIT` 메커니즘이며 실제 임시 컨테이너 잔존 여부는 별도 확인 필요.
- 다음 단계는 **일일 백업 1건만 신규 생성하는 수동 검증**. 기존 백업을 삭제하는 `run-daily-backup.sh` 대신 `scripts/backup-db.sh --confirm-daily-backup`를 사용하여 보존 정책 적용과 분리한다.
- systemd 사용자 타이머는 아직 MiniPC에 등록/활성화되지 않았으며, 해당 설정 변경에는 별도 승인 필요.

## OPS-01 수동 Daily 백업 인수 결과 (2026-11-19)
- MiniPC `main@d65ff72b98b775096a560293386c49813ed7074c`에서 임시 복원 컨테이너 잔존 없음 PASS.
- 사용자 수동 `scripts/backup-db.sh --confirm-daily-backup` 실행: `FOLIOSENTRY_DAILY_BACKUP_VERIFY_PASS`, `BACKUP_SHA256_CHECK=PASS`, `FOLIOSENTRY_DAILY_BACKUP_MANUAL_PASS`. 운영 DB 데이터·기존 백업 불변.
- **이번 daily 백업에 대한 실 복원 시험은 미실행**(이전 prepublish 백업 복원 PASS와 구분).
- 사용자 systemd 타이머 03:30 및 14일 보존 코드는 GitHub에만 존재, 운영에 설치/활성화되지 않음. `Persistent=true`로 타이머 enable시 놓친 실행분이 즉시 실행될 가능성 있으니 명시 승인/사전검사 필요.

## OPS-01 자동 백업 타이머 활성화 (2026-11-19)
- 사용자가 MiniPC `main@394c60ab07361fa0af1fda7ec81f4495ec984595`에서 사용자 systemd 타이머 설치·enable --now를 실행하고 `FOLIOSENTRY_DAILY_TIMER_ACTIVATION_PASS` 확인.
- 서버 `Asia/Seoul`, user systemd active, `Linger=yes`, 기존 유닛 충돌 없음. 첫 예정 실행 2026-11-20 03:30 KST.
- 이 사실은 **타이머 활성화 PASS**이지 **첫 예약 백업 실행 PASS가 아님**. 첫 실행 후 서비스 상태, journal 성공 마커, 신규 daily 파일 SHA256 및 가독성 검증 확인 필요.
- 재설치, 재활성화, `systemctl --user start foliosentry-backup.service` 수동 중복 실행은 검증 필요 없이 하지 않는다. 기존 FolioSentry/PickNext/Traefik 변경 금지.

## 사용자 선택: 자동 백업 중지 및 기능 개발 우선 (2026-11-19)
- 사용자가 `systemctl --user disable --now foliosentry-backup.timer` 실행했고 `ActiveState=inactive`, `UnitFileState=disabled`를 최종 확인했다. 기존 백업 보존.
- 사전 승인 없이 백업 타이머 재활성화/백업 기능 확장/매 작업마다 백업 강제 권고 금지. 운영 데이터 손실 위험에 비례한 검증만 제안. 다음 개발 우선순위는 사용자가 체감하는 포트폴리오·시세 기능.

## Phase 1 P1 수동 종목/보유 관리 API — 개발 규칙
- 새 `portfolio_models.py`, `portfolio_api.py`, `20261119_portfolio01`은 **GitHub 코드 및 격리 CI에만 존재**, 운영 DB 스키마·서비스는 기존 AUTH revision 상태. 사용자 명시적 승인 없이 alembic upgrade, DB DDL, Backend/Frontend 재배포 금지.
- 종목을 수동으로 등록해도 공급자 검증을 거친 실제 상장 목록이 아님: `source=MANUAL_UNVERIFIED`. 외부 시세 없이 가격/평가액/손익은 항상 null·UNAVAILABLE. DEMO 수치를 실제 등록 내역에 섞지 않는다.
- 인증은 글로벌 Origin·CSRF·쿠키 미들웨어를 우회하지 않고, 금액/수량을 **문자열 Decimal·DB NUMERIC**으로 유지. Watch에는 수량/평균단가 저장 금지.
- 테스트는 격리 SQLite와 GitHub Actions 별도 PostgreSQL만 사용. 실 자산정보·인증정보·증권 API 토큰을 테스트/로그에 사용하지 않는다.
- API 및 배포 계약: `docs/PHASE1_PORTFOLIO_CRUD.md`. 다음 작업은 UI-03 연결, 이후 공급자 선정/시세. 기존 PickNext/Traefik/HTTPS/Auto-backup 설정 유지.

## UI-03 실제 종목 관리 Frontend — 운영 배포 금지 게이트 (2026-11-19)
- `RealPortfolioPage.tsx`, `realPortfolioApi.ts`는 GitHub 소스에만 작성된 **실제 수동 등록 종목 API 클라이언트**. 사이드바에 `실제 종목 관리` 메뉴를 추가하고 기존 `내 종목 (DEMO)`와 완전히 분리한다.
- 사용자 수동 종목 심볼은 `MANUAL_UNVERIFIED`. 외부 시세 연결 전 실제 등록 목록의 모든 quote/손익은 `UNAVAILABLE`/null이며 가짜 숫자 fallback 금지. DEMO와 실 수치를 같은 목록·통계로 혼합 금지.
- 프론트 Mutation은 AuthGate 내부 세션 CSRF로만 처리하고 `credentials=same-origin` 유지. 실 데이터·토큰을 브라우저 로컬 저장소 및 로그에 기록하지 않는다.
- **운영 DB의 기존 AUTH-only 스키마에 신규 Backend/Frontend를 그대로 배포하면 실패할 수 있으므로 배포 금지.** 운영 DB revision 확인, additive 마이그레이션, Backend/Frontend 차례 배포는 반드시 개별 사용자 승인 및 운영 안전 점검 후.
- 사용자가 자동 백업 timer를 `inactive/disabled`로 유지하길 선택함. 이 작업에서 백업 활성화·설정 변경 금지.
- 브라우저 인수는 합성 종목/금액으로 시행. 실제 계좌/매수가 정보를 인수검사용으로 사용하지 않음. 상세 `docs/UI03_REAL_PORTFOLIO.md`.

## Phase 1 운영 전환 사전검사 및 안전 게이트 (2026-11-19)
- 사용자가 MiniPC에서 `main@1f81e35416a9f29dc51a643c9dd16830fc61829b`을 ff-only 동기화한 뒤 읽기 전용 SQL로 `DB_STATE=PHASE1_SCHEMA_PENDING_EXPECTED`, `FOLIOSENTRY_PHASE1_PREFLIGHT_PASS`, `DATABASE_MODIFIED=NO`, `SERVICE_DEPLOYED=NO`를 확인.
- 기존 `scripts/deploy.sh publish`는 새 공개용/백업 강제 실행이며 **이미 공개한 서비스의 업데이트 용도로 절대 사용하지 않는다**. `db-init` 역시 신규 초기화 전용. 업데이트 시 마이그레이션 → Backend → Frontend만 별도 승인 단계로 진행.
- `scripts/phase1-live-preflight.sh`는 현재 운영 FolioSentry DB/Backend/Frontend 1개씩 running/healthy, 인증 revision·owner·신규 테이블 없음, 이미지 ID, 자동 백업 타이머 inactive/disabled를 **읽기 전용**으로 검증한다. 실제 배포 명령이 아님.
- 새 migration `20261119_portfolio01` 및 Backend/Frontend 이미지 교체는 사용자 명시 승인 없이는 금지. 다운그레이드·볼륨 삭제·기존 PickNext/Traefik 변경 금지.
- Frontend Nginx가 `backend`를 시작 시 정적 해석하므로 Backend 교체 후 Frontend 교체 전 일시적 502 가능. 무중단을 장담하지 말고 전환/복구 순서를 문서로 확인.
- 사용자가 자동 백업을 선택적으로 끄기로 확정함. `foliosentry-backup.timer`를 임의로 enable/start하지 않는다. 상세: `docs/PHASE1_LIVE_CUTOVER.md`.

## FastAPI 0.137+ 중첩 라우터 진단 및 Phase 1 배포 (2026-11-20)
- MiniPC 생산 이미지의 `app.main`/`app.portfolio_api` SHA256이 호스트 소스와 일치. `portfolio.router.routes=7`, `app.routes=8` 중 마지막 객체는 경로 속성이 없는 `_IncludedRouter`. 이는 FastAPI 0.137부터의 정상 중첩 라우팅 방식이며 라우트 누락이 아님.
- 릴리스 검사에서 `for route in app.routes: route.path`처럼 최상위 평면 라우트라고 가정하지 않는다. FastAPI 자체 `get_openapi(..., routes=app.routes)` 또는 실제 HTTP TestClient로 검사한다. 운영 외부 OpenAPI/docs는 계속 비활성.
- 사용자 MiniPC에서 2026-11-20 `20261119_portfolio01` 운영 DB 마이그레이션 PASS. 기존 계정 1명, 인증 세션 테이블 보존, 신규 종목/추적 테이블 0건. 운영 Backend/Frontend는 아직 기존 이미지로 정상 실행.
- 기존 롤백 이미지 SHA256은 보존돼 있고 새 Backend 이미지 SHA256은 `e2be1807608a1a9c5692df7fe20b506e43c7d338a6a2824fddc9a63a82cf4797`. 새 Backend/Frontend 빌드 완료; **이미지를 다시 빌드할 이유 없음.**
- 사용자가 이미 Backend·Frontend 운영 배포를 승인했으나 2026-11-20 평면 라우트 검사 AssertionError로 배포 전 중단됨. 수정된 `scripts/phase1-app-deploy.sh`는 운영 DB를 재마이그레이션하지 않고 기존 롤백 이미지를 보존하며 Backend→Frontend 순차 전환한다. MiniPC에서 사용자 명시 실행 전 컨테이너 변경 금지.
- 비인가 `/api/v1/instruments`, `/api/v1/tracked`는 401이어야 하며 로그인/세션/기존 DEMO/HTTPS·PickNext 검증 필요. 자동 백업 타이머 inactive/disabled 유지. `docs/PHASE1_LIVE_CUTOVER.md` 참조.

## 운영 브라우저 인수검사 방식 — 프로젝트별 독립 Work 가상 데스크탑 우선 (2026-11-20)
- 사용자의 선택: FolioSentry 운영 인수검사는 개인 PC에서 기존 실행 중인 로컬 Chrome/원격 디버깅 세션을 재사용하지 않는다. 다른 프로젝트(DQA·ALZI·MCPFlow 등) 테스트 및 로그인 상태와 충돌하지 않도록 **ChatGPT Work의 독립 클라우드 컴퓨터/브라우저**를 우선 이용한다.
- 운영 대상: `https://foliosentry.ramza.duckdns.org` (인터넷 공개 HTTPS). Work 가상 브라우저에서 실제 URL 접근·로그인 가능 여부부터 확인한다. 클라우드 측 접속이 불가능하거나 사용자 인증/MFA가 필요하면 가능한 범위만 확인하고 N/A를 명시한다.
- 인수검사 기본 범위는 **읽기 전용**: 로그인 후 최신 페이지, 기존 DEMO/메뉴, `실제 종목 관리` 메뉴, 빈 상태·수동 등록 폼·KR/US 선택, 실 시세 없음/손익 미계산, DEMO 데이터 분리, Network/JS 오류, 모바일 레이아웃. 운영 종목 등록/수정/삭제는 별도 사용자 승인 및 합성 테스트 데이터 범위가 확정될 때까지 금지.
- 브라우저 검증 PASS/FAIL/N/A는 서버 배포·CI의 PASS와 별도 결과로 보고. Work에서 DevTools나 모바일 에뮬레이션을 제공하지 않는 경우 검증했다고 주장하지 말고 N/A로 처리한다.
- 운영 계정 인증정보·쿠키·CSRF 토큰·개인 종목·수량/평균단가는 보고서·로그·스크린샷에 노출하지 않는다. Work의 사용자 제어 로그인 절차를 우선한다. 기존 로컬 Chrome 탭은 건드리지 않는다.
- 2026-11-20 MiniPC 실 배포: `main 84e94cf`, `FOLIOSENTRY_PHASE1_APP_DEPLOY_PASS`, `FOLIOSENTRY_PUBLIC_HTTPS_ACCEPTANCE_PASS`, `FOLIOSENTRY_PHASE1_ANONYMOUS_API_DENY_PASS`. DB 재마이그레이션 없음, PostgreSQL/Traefik/PickNext 변경 없음, backup timer inactive/disabled. **서버 배포 완료와 브라우저 인수검사 완료는 구분**한다.

## Phase 1 읽기 전용 Chrome 인수검사 완료 (2026-11-20)
- 사용자가 운영 공개 HTTPS에 로그인된 세션으로 읽기 전용 UI 검사를 완료: **PASS 7, FAIL 0, N/A 2**. 신규 실제 종목 관리 메뉴/빈 목록/KR·US 폼, DEMO 분리·시세 미연동 안내, 콘솔 오류 0건·390×844 모바일 가로 넘침 없음 확인.
- N/A: 실제 종목 행이 없어 시세·손익 개별 표시 미확인, Network 요청별 HTTP 상태 미확인. N/A를 자동 PASS로 바꾸지 않는다.
- 사용자는 종목 등록·수정·삭제나 DB/서버 변경을 하지 않음. 이후 운영 CRUD E2E 테스트는 합성 데이터와 별도 명시적 승인 필요.
- Phase 1 **운영 DB 마이그레이션·Backend/Frontend 배포·읽기 전용 Chrome 인수 완료**. 과거 문서의 '운영 미배포' 표현은 과거 시점 이력으로만 간주한다. 자동 백업 타이머 비활성 유지.
- 다음 기능 개발 우선순위는 KR/US 종목 식별자 검증과 시세 공급자 연동 설계. 인증정보·개인 보유 데이터 사용 금지. Work 독립 클라우드 브라우저 우선.

## MD-01 국내·미국 일봉 시세 공급자 조사 및 정규화 경계 (2026-11-20)
- 공식 문서 기반 공급자 비교: KIS 개인 계좌 + APP Key/Secret 기반 KR/US 조회, Twelve Data 미국 Basic 무료(일 800 요청)·KR Pro 유료, Alpha Vantage 국내 커버리지 확정 불가. 자세한 출처/조건: `docs/PHASE1_MARKET_DATA_ADAPTER.md`.
- MD-01 신규 파일 `backend/app/market_data.py`: 순수 비통신 KIS 국내/해외 일봉 OHLCV 파서와 공급자 Protocol. `backend/tests/test_market_data.py`: 합성 자료 전용. 실 KIS 계정·토큰·요청·DB 변경·시세 UI 연결은 **전혀 구현하지 않음**.
- `market+exchange_mic+symbol+currency` 검증, 국내 6자리 선행 0, 해외 시세 거래소 EXCD mapping, Decimal 문자열/8자리 소수, OHLC 일관성/중복/미래 거래일/미국 타임존 검증. 실패 시 전체 배치 거부.
- 수집시각 `fetched_at`을 공급자 갱신시각으로 위장하지 않고, 정규화 결과 `source_observed_at=None`, `is_final=False`, `availability=UNFINALIZED` 고정. 기존 운영 `quote.status=UNAVAILABLE` 유지, DEMO 수치 및 미확인 바를 실제 시세로 노출하지 않는다.
- 후속 KIS 실제 호출은 사용자 계정·사용 조건이 충족된 후 별도 PR, 자격증명은 MiniPC 비공개 파일/Docker secret으로만 처리, 로그/커밋에 저장 금지. 주문·잔고 API 금지. DB 마이그레이션·시세 활성화·운영 배포 모두 별도 명시 승인. 자동 백업 timer 비활성화 유지.

## MD-02 KIS 조회 전용 전송 코드 (2026-11-20)
- 사용자는 한국투자증권 **계좌를 보유**함. **2026-11-20 Open API 신청·App Key/Secret 발급 완료 사용자 확인(실전용 키 확인)**. 값·계좌번호·토큰 원문 절대 요청하거나 GitHub/로그/채팅에 저장하지 않는다. 사용자가 확인할 것은 신청 완료 여부만.
- `backend/app/kis_readonly.py`는 순수 opt-in 전송 모듈: 기본 `live_enabled=False`; KIS 고정 실전 HTTPS 호스트와 허용된 OAuth 토큰 POST/국내·해외 일봉 GET **3개 경로만** 사용. 주문·계좌·잔고 조회 차단.
- 비밀키는 사용자가 별도 비공개 0600 파일에 저장 후, 승인된 실행시에만 읽는다. HTTP 응답 원문·인증 오류 상세·키/토큰·계좌값 로그 출력 금지.
- 임시 단일 프로세스 토큰 캐시, 토큰 재발급 최소 6시간/일봉 요청 간 최소 1초/60회 상한. 재시작/병렬 세션 간 제어는 없으므로 **스케줄러/운영 UI/API에 연결하지 않는다**. 실제 호출은 개별 승인.
- 해외 `MODP=1` 수정주가/`0` 원주가, 국내 `FID_ORG_ADJ_PRC=0` 수정주가/`1` 원주가. 기존 정규화 `is_final=False` 유지. 출처·시각·원주가/수정주가·장마감 검증 전 가격/차트/평가손익 노출 불가.
- 기존 Phase 1 운영 배포·Chrome 인수 PASS(7/FAIL 0/N/A 2)와 별개로 GitHub 코드/CI만 개발. MiniPC 서비스·DB·Traefik/PinckNext·백업 타이머 불변. 참고 `docs/PHASE1_MARKET_DATA_ADAPTER.md`.


## CI 월간 사용량·공개 전 보안 게이트 (2026-11-20)
- ramza2/folio-sentry는 **Private**이며 사용자 Billing의 2026-11 Actions 무료 포함 $12/$12 소진으로 신규 CI 실행 차단. 코드 CI 실패와 호스티드 Runner 시작 전 예산 차단을 혼동하지 않는다. **중단된 CI를 무한 재실행하지 않는다**.
- 독립 브랜치 `ci/usage-control-20261120`: PR main 및 push main만 CI 실행, `feat/**` push 중복 실행 제거, concurrency 이전 작업 취소, `scripts/ci/impact.py` fail-closed 선택 검증, `CI gate` 필수 안정 결과. 문서 변경은 라우팅+gate만, 인증·DB 변경은 격리 DB 검사. 워크플로/라우터/미분류 파일은 전체 6종. 별도 AUTH browser E2E는 수동 실행.
- **이 CI 최적화는 아직 Runner 실제 실행 PASS 아님**. 정상 GitHub Actions로 CI 6개 작업/게이트가 확인되기 전 운영/보호규칙을 변경하지 않는다. PR #26의 MD-03 격리 가격 DB 테스트는 이후 워크플로 병합 때 반드시 유지.
- Public 전환 시 표준 GitHub-hosted Ubuntu Runner는 요금 무료지만 Git 커밋 전체 이력과 Actions 로그도 공개될 수 있다. 개인 MiniPC 운영 도메인/포트/인증·백업 설정 노출 검토 및 전체 히스토리 비밀 스캔 전에 저장소 visibility 변경 금지. 실전 KIS App Key/Secret은 MiniPC 로컬 비밀파일에만 유지.
- 모든 FolioSentry PR에서 불필요한 작은 커밋·문서만 커밋에 전체 CI를 돌리지 말고 합성 로컬 검사 우선. 자세한 사용량/검증/보안 정책은 `docs/CI_USAGE_CONTROL.md` 참조.


## Public 전환 전 READ-ONLY 이력 검사
- `scripts/public-visibility-preflight.py`는 Git 이력의 비밀 패턴 및 홈 운영 주소 등을 분류하여 **건수만** 표시한다. 어떠한 원문 자격증명도 화면/CI/ChatGPT로 내보내지 않는다. MiniPC에서만 실행하며 해당 경로가 main 미병합 상태라면 임시 Git blob 추출로 실행한다.
- 로컬 역사 검사는 GitHub 과거 Actions 로그·아티팩트·원격 전용 PR ref를 다 검사하지 못한다. 그래서 **출력 0건도 공개 승인 아님**. 운영 중 개인 MiniPC 정보가 포함된 문서/로그를 사람 눈으로 검토한 뒤에만 Visibility 변경.


## CI01 오프라인 인수 기록 (2026-11-20)
- 사용자 MiniPC에서 CI 경로선택·최종게이트·공개 전 진단 단위 테스트 21/21 PASS(`239f5c2`). 검사기 self-test PASS. GitHub CI는 월간 Actions 포함량 소진으로 실행/검증되지 않았으므로 PASS로 표시하지 말 것.
- 결제·Public 전환·main 병합·운영 MiniPC 배포 및 실제 시세 요청 없이 진행. 별도 PR #26 Alembic 격리 CI 변경과 충돌 시 가격 DB 검증을 반드시 보존.


## 2026-11-20 최종 저장소 공개 범위 결정
- **사용자 확정: FolioSentry는 Private 유지.** 이후 Public으로 변경하거나 별도 Public 미러 저장소를 생성하지 않는다. 이전 Public 검토는 보안 감사 기록일 뿐 미결 액션이 아니다.
- 무료 Actions 포함량 소진 중에는 실 GitHub Actions 결과를 PASS라 주장하거나 무한 재실행하지 않는다. 문서/가벼운 보안 감사 코드는 최소 `changes` + `ci-gate`만 사용. CI YAML/라우터 변경은 전체 테스트로 fail-closed.
- PR #26 MD-03 코드 병합 시 `20261120_pricebar01` Alembic, `price_bar` 불확정 저장 제한, `backend/scripts/test_price_bar_isolated_ci.py` 통합 검증을 유지해야 한다. 현재 최적화 워크플로에는 MD03 파일 감지 및 누락 시 fail-closed 게이트를 사전 구현했다.
- 변경된 워크플로 정적 계약 테스트 `scripts/ci/test_workflow_contract.py`는 오프라인 테스트이고 실제 GitHub Actions/YAML 파서 검증의 대체물이 아니다.


## OPS-CI02 오프라인 최종 인수 — 2026-11-20
- 사용자 MiniPC의 임시 추출 경로에서 `11f6c508e712fd6f83fa73d25d2e69a86425b7ee` 대상 **unittest 28개 전부 PASS** (`Ran 28 tests ... OK`).
- 사전 공개 감사기 합성 self-test PASS: `FOLIOSENTRY_PREPUBLIC_SCANNER_SYNTHETIC_SELFTEST_PASS`.
- PyYAML YAML 파싱 PASS(`FOLIOSENTRY_YAML_PARSE_PASS`) 및 최종 `FOLIOSENTRY_CI_OFFLINE_GATE_PASS` 확인. 운영 Git 작업트리 변경/실 KIS 조회/DB 작업 없음.
- 이번 PASS는 오프라인 계약·형식·경로 분기 검사에 한정. **GitHub-hosted CI 8개 job의 실제 실행 PASS는 아직 미확인**. Actions 무료 포함량 갱신/호스팅 Runner 정상화 후 검증, `main` 반영은 별도 승인.
- FolioSentry 저장소 **Private 유지** 결정 지속. Public visibility 변경 금지.


## 2026-11-23 Public 전환 및 CI 정책 확정 (최신 사용자 결정)
- 사용자 GitHub에서 `ramza2/folio-sentry`를 **Public으로 직접 변경**, GitHub API에서 `private=false`/`visibility=public` 검증. 과거 'Private 유지' 기록은 과거 결정이며 이 섹션에서 대체한다. **새 공개 미러를 만들지 않는다.**
- Windows WSL2 FolioSentry Local CI 전용 저장소·보고서는 사용자가 정리 PASS. 로컬 CI 재구축 금지. 개발 검증은 표준 GitHub-hosted `ubuntu-latest` Actions CI를 사용한다. 비용절약용 push/PR 중복실행 제한과 안정적인 `CI gate`를 보존한다.
- **절대 공개·커밋 금지**: 실제 KIS App Key/Secret, token cache, 계좌번호/계좌 보유내역, DB credential, 백업 데이터·TLS 키·쿠키, Windows/운영 MiniPC의 개인 `.env`/비밀 파일. `.gitignore`는 실수 방지일 뿐 과거 이력·강제 `git add -f`·로그 노출을 막지 못한다. CI PR에는 실제 secrets 제공하지 않고 synthetic 데이터만 사용한다. KIS 파일은 홈 `.config/foliosentry` 등 저장소 외부 0700/0600로 유지.
- Public이라도 운영 IP/도메인·포트/내부 도커 네트워크 구조가 공개되므로 배포 설정은 최소 권한·비밀 분리·인증 보호 유지. 기존 이력·Actions 로그를 전수 감사한 결과는 아직 없음. 실제 비밀이 이력에 노출됐다면 즉시 해당 키 교체 후 대응.
- 이 브랜치의 GitHub CI 확인을 위한 **Draft PR 생성 허용 범위는 검증까지만**. `main` 병합, Draft PR #24/#25/#26 변경·병합, 운영 DB migration/실 KIS 조회/배포는 사용자의 별도 명시적 승인 필요.


## MD-02B KIS 첫 시세 조회 도구 게이트
- `backend/app/kis_first_probe.py`는 metadata-only 점검을 기본 권장한다. 네트워크는 `live` + 정확한 승인 문자열 + 개인 0600 비밀파일 + 단일 실행 마커를 만족한 경우에만 실행한다.
- 합성 테스트는 실제 KIS API를 호출하지 않는다. 키/토큰/가격/계좌 정보는 출력·저장·커밋하지 않는다. `live`는 사용자의 **별도 명시 승인** 없이 MiniPC에서 실행하지 않는다.
- 실패 및 빈 일봉 응답을 성공으로 간주하지 않고, 1회 시도 마커를 지우거나 자동 재시도하지 않는다. 다른 프로세스와 공유하는 토큰/전역 레이트리밋은 아직 미구현이며 운영 스케줄러·DB·UI에 연결하지 않는다.
- `docs/KIS_FIRST_READONLY_PROBE.md` 참고. 개인 MiniPC/Traefik/기존 운영/백업 정책 불변.


## MD-02C MiniPC 로컬 KIS 키 저장 준비
- `scripts/kis-secret-setup.py`는 GitHub Draft PR #24의 오프라인 도구다. 사용자가 PR을 검토·병합한 뒤 MiniPC 비루트 사용자 SSH에서 키를 **숨김 입력**한다. 0700 개인 폴더·0600 개인 파일을 생성하고 기존 키를 덮어쓰지 않는다.
- `check`는 메타데이터만 검사하며 키 원문을 읽지 않고 KIS 호출도 하지 않는다. 로그·Git·환경변수·명령행·화면공유·ChatGPT에 키/토큰을 노출하지 않는다.
- KIS 실전/모의 키는 구별해야 한다. 현 MD-02는 실전 API 도메인만 허용하므로 키 종류 확인 전 실제 호출 금지. 첫 실 API GET은 **별도 사용자 승인** 필수.
- 운영 서비스·Compose/DB/Frontend/Traefik/백업 타이머 및 MiniPC 파일은 승인 없이 건드리지 않는다. 상세 `docs/KIS_FIRST_READONLY_PROBE.md`.


## MD-02 실전 KIS 최초 호출 검증 결과 (2026-11-20)
- 사용자는 실전투자용 키임을 확인하고 토큰 POST 1회, KR/US 일봉 GET 각 1회를 승인. MiniPC 일회성 조회 로그: KR 비확정 bar 1건, US 비확정 bar 1건, `FOLIOSENTRY_KIS_FIRST_READONLY_PASS`. KIS 토큰 발급 카카오톡 안내 수신.
- KIS 안내에 따르면 접근 토큰 24시간 유효, 1일 1회 발급 원칙. **추가 API 호출·토큰 재발급 금지(별도 승인 전), 최초 일회성 마커 삭제 금지.**
- 실제 응답 경로/정규화만 PASS. `is_final=False`/관측시각 없음 유지, 실제 시세 표시·손익 계산·DB 저장 금지. 스케줄러 전에 프로세스 간 토큰 재사용 및 글로벌 레이트리밋 구현 필요.
- PR #24 Draft 유지, 운영 서비스·MiniPC 배포/DB 변경 없음. 상세 기록: `docs/KIS_FIRST_READONLY_PROBE.md`.

## MD-02B/C: CI 최적화 병합 이후 PR #24 갱신 (2026-11-23)
- 이 PR의 KIS 일회성 진단 코드는 GitHub CI 합성 테스트 전용이며 `main`에 실제 KIS 인증서·토큰·장중 시세·계좌 데이터를 포함하지 않는다.
- 2026-11-23 `main@afd9cb3`의 Public/비밀파일 보호/표준 GitHub Actions 정책을 보존하면서 PR #24 기능 코드를 가져온 검토용 PR 브랜치 동기화. CI 실제 Runner 상태는 별도 확인.
- 새 키·토큰 발급, 최초 1회 프로브 마커 삭제 또는 실전 조회 재실행, MiniPC 운영 DB/서비스/배포는 별도 승인 없이 절대 실행하지 않는다.


## MD-02D KIS 토큰 공유 상태 안전 게이트 (2026-11-20)
- GitHub 신규 파일 backend/app/kis_shared_state.py는 Linux 한 호스트/한 사용자/한 안전한 로컬 파일시스템에서만 flock 기반 토큰 및 API 호출 이력 제어를 제공한다. 상태파일에는 민감한 Bearer 토큰이 0600 권한으로 저장되므로 홈 백업 암호화/접근통제 필수.
- **기본 새 토큰 발급 거부**. 프로세스 재시작 후 토큰 공유는 새 상태 파일로 발급한 이후에만 가능하며 2026-11-20 최초 실호출 토큰은 이전 프로세스 종료로 재사용 불가. 그날 토큰을 재발급하지 않는다. 허용 플래그 활성화는 별도 사용자 승인 전 금지.
- 24h 토큰 발급 억제, 1.25초 일봉 간격, 최근 24h 요청 60회는 보수적 앱 내부 제한이며 KIS 전체 계정/다른 호스트 한도 보장 아님. 발급/요청 시도는 네트워크 이전에 영속화, 실패해도 자동 재시도 금지.
- MD-02D 코드는 live API/스케줄러/DB/Frontend/MiniPC에 연결하지 않고 합성 테스트만 허용. 운영 KIS 실제 요청·Compose 파일/볼륨 변경·DB migration/배포는 별도 승인. 상세 docs/KIS_SHARED_TOKEN_GATE.md.


## MD-02D 리뷰 보완: 공유 캐시 소실 방지
- 캐시 JSON 유실 후 자동 발급을 금지하려고 독립 0600 `kis-ever-attempted-token.marker` 생성, 기존 시도 시 상태 파일 소실을 감지해 `KIS_SHARED_STATE_LOST_AFTER_ISSUE`로 차단. 마커나 1회 probe 마커 삭제·초기화 금지(운영자 별도 승인 후 복구 검토).
- 합성 pytest에 성공 발급 후 캐시 삭제·실패 토큰 요청 후 캐시 삭제의 재발급 거절 사례 추가. 운영/실 KIS 호출 없음.

## MD-02D — Public Actions 기준 검토 (2026-11-23)
- `main@9e5cd61`의 Public Actions 운영·실 KIS 1회 마커 보존·비밀키 금지 지침을 그대로 유지하면서 PR #25의 optional 공유 캐시 코드를 통합 검토한다.
- 공유 상태 JSON에는 실제 bearer token 평문이 0600으로 기록될 수 있으므로, **공개 저장소 Git 추적·로그·CI 아티팩트로 저장하지 않는다**. 이 PR은 합성 데이터 CI만 실행하며 운영에 상태 폴더를 생성하거나 연결하지 않는다.
- PR #25 병합 전 최신 GitHub Actions `CI gate` PASS 필요. 병합은 별도 사용자 승인 필수.


## MD-03 — 비확정 KIS 일봉 저장 경계 (2026-11-20)
- MD-03 코드는 별도 Draft PR #26에서 검토 중. PR #24/#25는 2026-11-23에 `main` 병합 및 GitHub-hosted CI 검증을 완료했으며 MD-03에서 운영 배포하지 않는다. 실제 KIS 재조회·MiniPC 운영 DB 변경/마이그레이션은 **별도 명시 승인 없이는 금지**.
- `app.price_quality`: KRX 15:30 KST / 미국 16:00 ET + 보수적 2시간 대기, TZ/DST 검증, 주말·미래·오래된 데이터 거부. **공식 휴장·조기종료/공급자 관측시간 확인 전 finality 증명 아님**.
- `app.price_models.PriceBar`: 새 migration `20261120_pricebar01` 생성 코드. DB CHECK로 `quality_status='PARTIAL'`, `is_final=false`, `source_observed_at IS NULL` 강제. 운영 DB에는 설치하지 않는다.
- `app.price_repository`: 기본 쓰기 거부(`allow_write=False`), SQLAlchemy Session 외부 주입, 명시적 isolated-only 테스트, 멱등 INSERT 충돌은 같은 값만 NOOP, 다른 OHLCV는 보류·검토. 내부 commit·실 API 호출 없음.
- `analysis_eligible`은 항상 False. 부분 데이터로 포트폴리오 손익·실 시세·매매 신호·알림 노출 금지. 프론트 DEMO와 실 종목 가격 없음 표시 그대로 유지.
- CI 합성 DB에는 `folio_ci` loopback 전용 가드, migration 전후 isolated transaction/rollback 검증. 운영 MiniPC에서 `alembic upgrade head` 금지. 참조: `docs/MD03_PRICE_BAR_STORAGE.md`.

## MD-03B 공식 거래소 예외 일정 안전 기준
- 2026-11-19 KRX KOSPI/KOSDAQ은 수능으로 10:00~16:30 KST(일반 15:30이 아님). 한국거래소 KIND 공식 자료를 `app.exchange_calendar`에 기록했다.
- 미국 NYSE/Nasdaq 공식 자료: 2026-11-26 휴장, 2026-11-27 및 2026-12-24 13:00 ET 조기마감. 증빙 없는 날짜는 절대 개장/최종시세로 추정하지 않고 `PRICE_SESSION_CALENDAR_UNVERIFIED` 거부.
- 현재 명시된 날짜는 소수의 확인된 세션만 포함한 목록으로 전체 시장 달력으로 오인하면 안 된다. `PARTIAL`/is_final=false 유지. 실제 KIS/DB/운영 재검증 없이 새 날짜를 자동 허용하지 않는다.


## MD-03 리뷰 보완: 배치 atomicity
- `price_repository.insert_unverified_daily_batch`은 외부 Session을 유지하되 내부 `begin_nested()` savepoint로 여러 일봉의 단일 배치 저장 전체를 원자화한다. 중간 값 충돌이 있으면 그 배치의 앞서 들어간 행도 자동 롤백해야 한다.
- 합성 PostgreSQL 테스트에 RAW 기존 값 충돌과 ADJUSTED 신규 행 결합을 추가. 호출자가 예외를 잡아도 부분 적재가 남지 않는지 격리 CI에서 검증. main/운영 DB에는 적용하지 않는다.

## MD-03 Public CI 충돌 해결 정책 (2026-11-23)
- 사용자가 승인한 것은 **PR #25 main 병합**까지이며 PR #26은 Review/CI 준비만. GitHub-hosted isolated PostgreSQL에서만 `20261120_pricebar01` 마이그레이션·멱등성·PARTIAL 제한을 검사한다.
- `main` CI (`.github/workflows/ci.yml`)의 변경 라우팅/`ci-gate`/MD03 migration/test 파일 동시 존재 fail-closed와 `auth-db-migration` isolated test는 절대 제거하지 않는다. PR #26의 구식 워크플로로 되돌리지 않는다.
- 실제 MiniPC에는 별도 승인 전 `alembic upgrade head`, 시세 적재/백업 변경/실 KIS API 요청·토큰 발급, 자동 스케줄러·Portfolio 가격 표시 절대 실행하지 않는다.
- 사용자 제공 과거 최초 실 KIS 조회는 합성 MD-03 테스트와 별개이며, 최종 종가·수정주가·거래소 공식 일정의 완전 검증은 미완료다.


## MD-04A 현재 개발 경계 (2026-11-23 최신)
- PR #28, #24, #25, #26 모두 사용자 승인으로 main 병합, 각 main Hosted CI PASS. 위의 미병합/Draft 문구는 과거 기록이다.
- MD-04A는 가짜 KIS → 정규화 → 품질검사 → CI 격리 PostgreSQL PARTIAL 저장 → 롤백을 검증하는 **별도 Draft PR**. 비가격 진단 모듈 backend/app/md04_intake.py, pytest backend/tests/test_md04_intake.py, 격리 DB 테스트 backend/scripts/test_price_bar_isolated_ci.py.
- 공개 시세는 여전히 금지. 현행 portfolio_api 의 quote UNAVAILABLE, 손익 NULL, Frontend 검증 계약을 보존. PARTIAL로 손익/신호/알림을 생산하면 안 된다.
- Public 경량 CI 라우터와 CI gate는 유지. 실제 KIS 키/토큰·계좌·DB 백업을 GitHub/로그에 입력하지 않는다. 합성 transport만 테스트에서 허용.
- MiniPC 운영 DB에 20261120_pricebar01 적용 여부 미확인. 별도 승인 없이 alembic upgrade head, KIS 재조회/토큰 발급, 운영 배포, 백업타이머 변경, 실 가격 UI 노출 금지.
- KRX 특수일정과 KIS 최종 종가/원천 관측시각/RAW·ADJUSTED 근거가 준비되기 전 VALID 전이 구현 금지. 상세 docs/MD04A_OFFLINE_INTAKE.md.


## MD-04A 병합 확인 및 MD-04B 최종성 증빙 결손 게이트 (2026-11-23)
- MD-04A PR #29은 사용자 승인으로 main@23399f6 병합, GitHub-hosted 후속 CI PASS. 위의 Draft 상태는 과거 기록이다.
- MD-04B는 합성 KIS 일봉에 대해 **거래소 세션 검증과 공급자 최종 종가 증명은 서로 다른 조건**임을 코드와 테스트로 고정한다. backend/app/md04_finality.py, backend/tests/test_md04_finality.py 및 docs/MD04B_FINALITY_EVIDENCE.md 참조.
- 종목/시장·거래일·가격 품질 검증을 통과해도 원천 관측시각, 공급자 종가 확정, RAW/ADJUSTED 매핑·정정·기업행동 이력 증빙이 없으면 FINAL/VALID 판정 금지.
- 호출자가 요청한 RAW/ADJUSTED와 배치 가격 기준 불일치는 MD04B_REQUESTED_BASIS_MISMATCH로 거부한다. 비가격 진단 결과는 PARTIAL/UNFINALIZED, 허용 플래그 전부 false, BLOCKER 코드만 기록. OHLCV·개인 보유/인증정보 로깅 금지.
- KIS 국내 inquire-daily-itemchartprice 공식 예제는 FID_ORG_ADJ_PRC 0=수정주가, 1=원주가. 해외 dailyprice의 MODP 선택값 의미는 공급자 원문 상세 증빙 및 결과 기준 추가 확인 전 확정하지 않는다.
- Public main CI 라우팅, MD03 isolated PostgreSQL test, 기존 schema 체크와 portfolio_api UNAVAILABLE/NULL 계약 유지. 별도 승인 없이는 main 병합, MiniPC DB migration/배포, 실 KIS 호출·새 토큰, 스케줄러, UI/신호/알림/손익 표시 금지.


## MD-04B 병합 결과 / MD-04C1 안전한 실 종목 상태 UI (2026-11-23)
- MD-04B PR #30은 사용자 승인 후 main@020e065 병합 및 hosted CI PASS. 위의 Draft 문구는 당시 기록일 뿐이다.
- MD-04C1은 운영 API를 변경하지 않고, 프론트 실제 종목 행의 **비가격 상태만** 준비하는 별도 Draft 개발이다. backend/app/quote_visibility.py 순수 함수 및 frontend/src/realQuoteStatus.ts, docs/MD04C1_QUALITY_UI_CONTRACT.md 참조.
- 현재 운영 응답은 quote.status=UNAVAILABLE만 존재. 향후 UNFINALIZED/STALE/ERROR 품질 메타데이터를 받아도 **close/change_pct/as_of/source 및 모든 PnL null**; 추가 필드나 CURRENT/DEMO/VALID 등의 비계약 상태는 오류로 거부.
- Frontend 실제 행은 서버에서 받은 status에 따른 한국어 문구만 표시하며, mock 상태/숫자를 실제 사용자 목록에 주입하지 않는다. 백엔드 quote_visibility는 DB, network, FastAPI route에 연결하지 않는다.
- 기존 인증·CSRF·DEMO 분리, KIS 최초 실호출 1회 마커, MD03 PARTIAL CHECK, Public CI 변경 라우팅·final gate, MiniPC 운영 서비스/백업 타이머 모두 보존.
- PR 별도 병합 승인 및 실제 MiniPC DB migration/새 KIS 호출·토큰/배포/가격·손익 공개 승인 없이 어떠한 운영 변경도 실행하지 않는다.


## MD-04C1 병합 확인 / MD-04C2 인증 상태 전용 GET (2026-11-23)
- MD-04C1 PR #31은 승인 후 main@9422bea 병합, Hosted CI #45139488106 PASS. 위의 Draft 기록은 과거 상태.
- MD-04C2는 기존 /api/v1/tracked/{tracked_id}/quote-status 인증 GET + 실제 종목 행의 수동 '상태 확인' 버튼만 추가하는 별도 Draft. 이미 있는 tracked_instrument/instrument의 존재만 SELECT; KIS·price_bar 테이블·운영 데이터·토큰·외부 네트워크 접근 없음.
- 서버 성공 응답은 등록 ID, quote.status=UNAVAILABLE 및 null close/change_pct/as_of/source로만 한정. Pydantic response_model extra forbid/UNAVAILABLE 고정으로 미승인 공급자 품질 및 가격 노출 차단.
- 프론트는 사용자가 버튼을 누를 때만 same-origin 쿠키 + no-store GET, 정확한 tracked ID와 quote 구조를 검증. 실패 시 오류 표시 및 기존 상태 유지. DEMO fallback, 자동 API polling, 신호/평가손익 공개 절대 금지.
- Backend/Frontend 합성 테스트와 GitHub CI 통과까지만 작업. 실제 MiniPC 운영 Frontend/Backend 배포, DB price_bar migration, live KIS/토큰/스케줄러, finality 승격 또는 main 병합은 각각 사용자 승인 필수.
- 세부 docs/MD04C2_AUTH_QUOTE_STATUS.md.


## MD-04C2 병합 확인 / MD-04C3 품질 증빙 이력 격리 저장 (2026-11-23)
- PR #32 MD-04C2는 사용자 승인으로 main@77ade4e 병합 및 Hosted CI #45141141642 PASS. 위의 Draft 기록은 과거 시점 문구임.
- MD-04C3 신규 price_quality_evidence 모델/20261123_quality01 추가형 마이그레이션은 MD-03 price_bar와 **별도 테이블**이며 기존 price_bar PARTIAL/is_final=false/source_observed_at=NULL 제약을 변경하지 않는다. **운영 MiniPC DB에는 승인 없이 적용 금지**.
- policy_version MD04C3_V1, evidence_status=UNVERIFIED, provider_finality=UNATTESTED, source_observed_at=NULL, basis/correction/corporate-action 증빙 false, publication/analysis 허용 false. reviewed_at은 우리 검사 시각이지 공급자 관측시각이 아니다.
- 저장소는 기본 쓰기 차단, caller-owned transaction/explicit allow_write=True/savepoint, price_bar FK·동일 버전 멱등·불일치 충돌 거부. 금액/OHLCV·계좌·종목·자격증명·원본 공급자 응답은 증빙 이력에 저장하지 않는다.
- GitHub-hosted 127.0.0.1/folio_ci/folio_ci 전용 격리 PostgreSQL에서만 migration/head/합성 KR·US 미확정 이력/DB CHECK/rollback 테스트를 실행한다. 기존 Public CI 라우터·CI gate 유지.
- MD-04C2 상태 GET은 기존대로 UNAVAILABLE만, Frontend 가격·손익/신호/알림 미연결. 사용자 별도 병합 승인·운영 DB/실 KIS/배포/최종가 공개 승인 없이는 변경·실행 금지. 상세 docs/MD04C3_EVIDENCE_STORAGE.md.


## MD-04C3 병합 확인 / MD-04C4 참고자료 출처와 정정 메타데이터 이력 (2026-11-23)
- MD-04C3 PR #33 사용자 승인 main@d281b3b 병합, Hosted CI #45142866026 8/8 PASS. 위의 Draft 기록은 과거 상태.
- MD-04C4는 price_quality_evidence에 연결한 **별도 비가격** evidence_reference_revision 테이블/20261123_quality02 migration/명시적 allow_write 참조 이력 저장소다. price_bar/quality_evidence의 PARTIAL/UNVERIFIED/UNATTESTED DB CHECK 변경 금지.
- 외부 문서 링크, 문서 버전, SHA-256 지문, RECORDED/CORRECTED/RETRACTED revision·이전 이벤트 해시만 관리. 링크/지문은 **공급자 인증·종가 확정·권리·정정이력의 사실 여부를 검증하는 증빙이 아님**. 외부 URL network fetch 금지.
- reference_url은 제한된 HTTPS 공식 출처 host와 공개 경로만 허용하고 query/fragment/credential/포트·불안전 경로 거부. 민감 문서 본문/OHLCV/계좌/토큰을 이력에 저장·로그 출력 금지.
- DB 체크로 UNVERIFIED_REFERENCE/publication_allowed=false 고정, PostgreSQL UPDATE/DELETE trigger 추가; caller-owned session+transaction/explicit allow_write만 쓰기. 부모 SELECT FOR UPDATE/중복 멱등/모순 거부, 체인 read-only 검사. 관리자가 트리거를 변경할 수 있어 외부 불변 원장은 아님.
- 신규 품질 이력 migration + 격리 테스트는 GitHub-hosted folio_ci/127.0.0.1 synthetic DB에서만 실행. main 병합/운영 MiniPC 백업·DB migration/실 KIS API·토큰/프론트·백엔드 운영 배포/가격·손익·신호·알림/스케줄러는 별도 승인.
- 기존 MD-04C2 인증 GET은 UNAVAILABLE 및 가격·손익 null 유지. 상세 docs/MD04C4_REFERENCE_HISTORY.md.


## MD-04C4 병합 완료 / MD-04C5 KIS 공식 예제 근거 수동 진단 (2026-11-23)
- MD-04C4 PR #34 사용자 승인 main@1a9f95c 병합 및 Hosted CI #45146478310 전체 8 PASS. 위의 Draft 기록은 과거 상태.
- MD-04C5는 **기존 운영 API/DB/시세 저장소/KIS 호출을 일절 변경하지 않는** 순수 backend/app/md04c5_source_review.py 검토 도구와 합성 테스트, 문서만 추가한다. 공식 upstream koreainvestment/open-trading-api commit 74b0a082fa67a0be5bf53f561719c853890ed2df 및 Blob SHA를 카탈로그에 고정.
- KR itemchart FID_ORG_ADJ_PRC=0 수정주가/1 원주가라는 해당 엔드포인트 공식 예제·MCP 설정의 설명을 구분한다. **별도의 KR inquire-daily-price MCP 설정에서 같은 명칭의 옵션 0/1이 반대로 설명됨**: 다른 엔드포인트의 설명을 가져오지 않는다.
- US dailyprice MODP의 설명과 백테스터 1=수정주가 주석은 있으나, 공급자 최종성/기업행동·정정/원천 관측시각이나 실제 응답 원주가·수정주가 의미 보증은 없음. 자동 승격 금지.
- 문서 URL/해시/검토시각은 공급자 최종 시세·진위 증명 아님. 오프라인 카탈로그 외 사용자 임의 URL 불허, 문서 원문/가격/계좌·토큰 입력·출력·네트워크/DB access 금지.
- MD04B UNVERIFIED_REASONS 6개 전부 유지, source_observed_at NULL, final/publication/promotion/analysis/automatic_storage false 고정. 기존 MD04C2 quote-status UNAVAILABLE/가격·손익 null, MD03 price_bar PARTIAL 제약 불변.
- 별도 승인 전 main 병합, MiniPC 운영 배포/DB migration/새 KIS 실호출·토큰, 자동 스케줄러, 가격·손익·신호·알림 공개 금지. 상세 docs/MD04C5_OFFLINE_SOURCE_REVIEW.md.


## MD-04C5 병합 확인 / MD-04C6 공급자 최종성 증빙 수집 체크리스트 (2026-11-23)
- MD-04C5 PR #35 사용자 승인으로 main@cae0695 병합, Hosted CI #45150651288 Backend 289 PASS/CI gate PASS. 위의 Draft 기록은 과거 상태.
- MD-04C6 신규 `backend/app/md04c6_evidence_handoff.py`는 **공급자/거래소 7개 증빙 요구항목의 수집 후보 메타데이터만 검증하는 순수 오프라인 도구**다. 문서 원문/URL 수집·다운로드, KIS API·토큰, 금융 값·계좌 정보, DB/API/Frontend/스케줄러 접근 금지.
- MD04C5 문서 검토 결과는 반드시 EVIDENCE_INSUFFICIENT + MD04B UNVERIFIED_REASONS 6개 + final/승격/공개 불가 상태만 허용. 위조 승인 플래그는 거부.
- 각 증빙 항목은 정확한 endpoint(KR_ITEMCHART/US_DAILYPRICE), 공급자 정책 vs 거래소 일정 분리, reference_code/version/SHA256/UTC-aware collected time, CANDIDATE/RETRACTED 규칙 적용. 시장 달력은 공급자 종가·관측시각·세션범위 증명이 아니다.
- 모든 참조 후보가 모여도 METADATA_COMPLETE_HUMAN_REVIEW_REQUIRED/HOLD_UNVERIFIED만 가능. source_observed_at NULL, authenticity/human/policy verified false, is_final/publication/promotion/analysis/automatic_storage false. **문서 지문/메타데이터는 실제 서명·진위 검증이나 2인 승인 아님**.
- 수동 공식 문서 수령→기술 검토→독립 데이터 정책 검토→근거·승인 확인→별도 v2 finality/DB 설계 PR→운영 변경 승인 순서. docs/MD04C6_PROVIDER_EVIDENCE_HANDOFF.md에 상세. 이 PR에서는 누구에게도 공급자 연락·이메일 발송하지 않는다.
- 기존 MD03 price_bar PARTIAL-only, MD04C3 UNVERIFIED, MD04C4 UNVERIFIED_REFERENCE, MD04C2 UNAVAILABLE/손익 null 유지. 별도 승인 전 main 병합/운영 MiniPC DB migration·배포/실 KIS API·토큰/가격·손익·신호·알림 공개 금지.


## 사용자 방향 전환 / MD-05A 실제 KIS 수동 일봉 참고값 (2026-11-23)
- 사용자 결정: **MD-04C7 공식 공급자 증빙 요청서 생략, MD-05 실제 가격/보유 종목 기능 우선**. MD-04B~C6 코드는 폐기하지 않되 새 문서 검증 절차만 반복하지 않는다. MD04C6 PR #36 사용자 승인 main@cc9a4ec 병합, Hosted CI #45152250929 Backend 344 PASS/CI gate PASS.
- MD05A는 **실제 KIS 과거 일봉 수동 조회**를 위한 첫 수직 기능. `backend/app/md05_manual_reference.py` 인증/CSRF POST와 기능 capability GET, `frontend/src/RealPortfolioPage.tsx` 각 실제 종목 수동 참고 종가 버튼, `frontend/src/realPortfolioApi.ts` 엄격 응답 스키마. 기본 두 운영 플래그가 없으면 버튼 비활성/POST 503, **비밀 파일·DB·KIS 접근 없음**.
- 실 KIS 실제 호출은 **별도 승인 전 금지**. 운영 설정 `FOLIOSENTRY_MD05_MANUAL_READ_ENABLED=yes` 및 `FOLIOSENTRY_MD05_REFERENCE_DISPLAY_ENABLED=yes` (둘 다 설정 시 활성), 신규 토큰 발급 `FOLIOSENTRY_MD05_NEW_TOKEN_ISSUE_ALLOWED=yes` 는 **독립 승인** 대상. 이 PR에서 운영 변수 설정·비밀 파일/볼륨 mount·실조회/토큰 발급·MiniPC 배포 금지.
- 기존 공유된 `KisSharedState`로 교차 프로세스 호출 24시간 60회, 최소 간격 1.25초 및 24시간 토큰 발급 간격·내구성 마커 유지. 브라우저 버튼은 명시적 POST+CSRF 1회만, 자동 fetch/poll/retry/스케줄러 금지. KIS 일봉을 `현재가`/확정 종가로 표현하거나 기업행동·정정 보증을 추정하지 않는다.
- 요청시장 로컬 기준 어제 이하 일봉 14일 조회, 최신 5일을 넘은 stale은 금액 null, no data도 null. `REFERENCE`에 표시되는 실수신 가격은 수동 조회 **과거 일봉 참고값**이고 `is_final=false`; 별도 브라우저 임시 상태에만 저장, 실제 종목 `quote=UNAVAILABLE` 및 PnL null 유지. JS float 계산 금지.
- MD03 price_bar PARTIAL-only, MD04C3/4 UNVERIFIED, 기존 quote-status no price 유지; DB schema/migration 변경 없음. 리포/CI의 테스트는 synthetic KIS 제공자와 격리 SQLite만 사용.
- 최종 목표는 실제 보유/관심 현재가·평가손익·알림. MD05B는 현재가 API 계약/수동 조회, MD05C는 소수점 안전한 통화별 평가손익 등. 배포/실호출/가격·손익 공개/자동 알림은 각각 사용자 명시 승인.
- 상세 docs/MD05A_MANUAL_KIS_DAILY_REFERENCE.md.


## MD-05B — KIS 제공 현재가 수동 조회 (2026-11-24)
- MD-05A PR #37 사용자 승인 main@a1a4d58 병합, 사후 CI #45303574289 Backend 365 / Frontend 29 PASS. MiniPC 실제 환경 변경 없음.
- MD05B 실제 KIS REST 현재가 조회: KR `inquire-price` TR `FHKST01010100` (`output.stck_prpr`), US `price` TR `HHDFS00000300` (`output.last`). 공식 upstream commit b0a0d33b7e5f863a8f3c6790f50adb840829c806와 소스 Blob SHA는 docs/MD05B_MANUAL_CURRENT_QUOTE.md 참조.
- `kis_current.py`는 공유 `KisSharedState` **필수**. 기존 KIS 토큰/시세 60 requests/24h·토큰 간격/1.25초 최소 조회 간격을 MD05A와 공유한다. 정확한 현재가 2개 GET path만 추가, 거래 주문/잔고 API·자동 재시도 금지.
- 현재가 `provider_observed_at=None`, `realtime_verified=false`, `is_final=false`, `provider_time_status/delay_status/market_session=UNKNOWN`. **앱 fetched_at은 체결시각이 아니고, 미국 시세는 지연될 수 있음.** 현재가라는 표기 이외에 진짜 실시간/확정 종가/시장 개장 보장하지 않는다.
- 새 소유자 POST `/api/v1/tracked/{id}/current-quote`는 CSRF+Origin·기능 2중 게이트 `FOLIOSENTRY_MD05_CURRENT_READ_ENABLED=yes` / `FOLIOSENTRY_MD05_CURRENT_DISPLAY_ENABLED=yes` **기본 OFF**. 신규 토큰 발급 `FOLIOSENTRY_MD05_NEW_TOKEN_ISSUE_ALLOWED=yes`는 독립 승인, 기본 금지. 기본 OFF일 때 미리 DB/비밀/KIS 접근하지 않는다.
- 프론트 수동 현재가 조회 버튼은 기존 MD05A 참고 일봉과 분리되고 응답은 일회성 메모리 상태에만 둔다. `RealTracked.quote=UNAVAILABLE`, 가격/손익 null·DEMO 격리, `price_bar` PARTIAL-only, MD04 품질/이력 제약, 알림/신호 차단 유지.
- PR 병합·MiniPC 서비스 배포·비밀정보 마운트·KIS 실조회·실 가격 노출/평가손익/자동 알림은 별도 승인. 이 PR에서는 GitHub 합성 테스트 외 운영 작업 금지.


## MD-05C — KIS 현재가 기반 참고 평가손익 (2026-11-24)
- MD05B PR #38 승인 병합 main@2840fa5, postmerge CI #45308087479 Backend 432 / Frontend 35 PASS. 운영 배포·KIS 실호출 없음.
- MD05C는 기존 MD05B 소유자 수동 현재가 응답과 등록 수량/평균 매입단가로 브라우저의 참고 평가금액/매입금액/평가손익/수익률을 계산. 새 KIS API, 토큰, DB migration, 저장, 배경수집 없음.
- `GET /api/v1/market-data/valuation-capabilities`는 owner-auth no-store boolean만 반환. 기존 두 current 플래그와 `FOLIOSENTRY_MD05_VALUATION_DISPLAY_ENABLED=yes`가 모두 있어야 UI 계산 활성. 기본 OFF, 실 KIS 호출/운영 배포/실시세 및 손익 표시 승인은 별도.
- `frontend/src/referenceValuation.ts`: 입력 8자리 decimal string→BigInt 고정소수점, 곱셈 16자리 정밀도, 합산 후 표시 2자리 half-away-from-zero. JS Number 금융연산 금지, 금액 누락 null, 0원가 수익률 미계산. USD/KRW 합산·환율환산 없음.
- 최근 앱 수신 5분만 계산, 수신시각 미래 5초 초과·비정상 값·시세 출처/통화/최종성 불일치 차단. 이는 공급자 체결시각/실시간 시세 보증 아님. 수량/원가 미입력, 관심종목 및 미조회/만료 제외, 원가 없는 종목은 평가금액만 표시. 현재가 재조회 실패/목록 갱신 시 임시 값 제거. 로컬 시간 타이머만, 자동 KIS 폴링 금지.
- 통화별 집계는 로드된 보유 목록의 참고 부분 집계(평가금액·손익 포함 건수/시각 범위, pagination 안내)이며 실제 계좌 잔고 아님. 세금/수수료/환율/실현손익/기업행동 보정 제외. 기존 GET 목록 quote=UNAVAILABLE/PnL null 및 MD03/MD04 저장 제약 불변; DEMO·신호·알림 독립.
- 다음은 코드 병합 후 **MiniPC 배포 및 실제 KIS 연동 점검**에 집중. 운영 플래그·토큰·배포·가격/손익 활성화는 별도 명시 승인. Cursor 불필요.

## MD-05 운영 준비 — 2026-11-24
- MD05C PR #39 main@ed04fdd 병합, postmerge CI #45309448621 SUCCESS (437 backend / 46 frontend).
- 사용자 MiniPC 읽기 전용 확인: main@84e94cf clean, 3 서비스 healthy, DB 20261119_portfolio01/owner 1, 백업 2개/최신 115.9h/checksum+TOC PASS/portfolio 포함 미확인, timer inactive/disabled, KIS 파일 metadata PASS/first probe marker present/shared-state 미발견, backend uid 0, disk 37GB free.
- backup-db.sh 및 verify-backup-restore.sh에 알려진 5개 revision과 필요한 테이블 존재 검사. unknown revision 또는 누락 테이블은 fail closed. 합성 backup CI auth01/portfolio01/quality02; actual restore 별도 승인.
- compose.md05.yml은 명시적으로 선택하는 overlay, backend UID:GID를 호스트 private 파일 소유자와 일치시키고 기존 DB secret 읽기 가능성도 반드시 preflight. KIS 키 2개 RO bind, 기존 또는 별도 승인 생성한 0700 영속 state RW bind, create_host_path=false, cap_drop ALL/no-new-privileges. DB/frontend/Traefik 변경 금지. 모든 MD05 flag 기본 no. UID mapping/rootless 및 DB secret/기존 토큰 상태는 실측 후 승인.
- 다음 순서: PR CI/병합 승인 → 기존 portfolio01 신규 private backup + 격리 restore(별도 승인) → pinned image build 및 network-none non-root preflight → backend/frontend 교체(별도 승인), DB 컨테이너 유지. MD05 수동 조회는 portfolio01만으로 가능하며 price history schema migration은 별도. KIS 호출/신규 token/시세·손익 활성화는 배포와 분리하여 승인. 기존 최초 probe marker 절대 삭제/재실행 금지. 타이머 현행 inactive/disabled 유지, 복구/재활성 별도.

## MD06A reference daily collector (2026-11-24)
- MD05 operational acceptance: PR #40 merged main@303a59e, postmerge CI #45314236374 SUCCESS. MiniPC new portfolio01 backup and no-network restore PASS; image IDs backend 6ff45ffb20e5/front 1625871108f1; APP_DEPLOY_PASS and LIVE_ACTIVATION_PASS. Backend nonroot, DB unchanged. Browser login/demo/real UI PASS; KR/US watchlist registered, 4/4 real KIS current/daily lookups PASS; holding valuation live test N/A (no holding). Shared state private/token present/usable at inspection, 5 requests/24h (1 token + 4 quotes expected), budget 55. No secrets recorded.
- Backup timer reactivated (enabled/active, unit definitions matched, Asia/Seoul/Linger yes); immediate catch-up service was activating at observation; completion not yet proven.
- MD06 one-shot CLI `python -m app.md06_daily_collector --market KR|US --confirm-reference-collection`, separately gated by FOLIOSENTRY_MD06_AUTO_COLLECT_ENABLED=yes and FOLIOSENTRY_MD06_STORAGE_ENABLED=yes. Independent new-token gate defaults no. No startup/API hooks, production timer or Compose modification. Use same shared private state mount and exact migrated DB. Schema must be pricebar01/quality01/quality02; current production portfolio01 remains unchanged, migration separate approval.
- Tue-Sat 06:00–12:00 market-local window, previous local date as latest allowed date, up to 90 calendar days of RAW history (coverage not guaranteed). This scheduling heuristic is not verified exchange calendar. 15 active tracked targets max per market/run; >15 fails before calls, no silent truncation. One durable attempt marker per market/local date; global collector flock; stop on error, no retry. Existing shared gate atomically caps all prior 24h requests at 40 for automatic caller; manual cap stays 60, preserving headroom when collector runs. New token plus quote require two slots. Same state/keys as MD05.
- New explicit reference-only write boundary validates prior-day weekday RAW OHLCV, fresh receipt, no provider timestamp/finality; existing strict attested policy unchanged. Existing atomic insert/no-op/conflict semantics, PARTIAL only, no signal eligibility. Unknown exchange session is not evidence; holidays/coverage/corrections remain unverified. No DB migration, timer install, real provider call or new token authorized by PR. Next: CI/review, approved migration + deployment and scheduler wiring; chart reads label reference-only.

## MD06 production acceptance and MD07 reference history (2026-11-24)
- PR #41 merged main@1375b20; CI #45335747792 SUCCESS. Backup timer catch-up completed with FOLIOSENTRY_DAILY_BACKUP_AND_RETENTION_PASS; next 03:30 KST.
- MiniPC MD06 predeploy backup/restore portfolio01 PASS; backend image 650e924aa771. Approved additive migration to quality02, backend rollout, MD05 regression/HTTPS/DB and frontend unchanged PASS. Post-migration backup and isolated restore quality02 PASS; auto collection remains disabled and no KIS calls made.
- MD07 adds owner-authenticated DB-only GET /api/v1/market-data/history-capabilities and /api/v1/tracked/{tracked_id}/reference-history?days=30|90. Optional compose.md07.yml defaults FOLIOSENTRY_MD07_REFERENCE_HISTORY_DISPLAY_ENABLED=no. Separate approval required for real reference history display; no collection side effects. RAW/PARTIAL/nonfinal only; no DEMO fallback or signal eligibility. Status reports stored rows/latest trading date/latest receipt in selected window, NOT scheduler success or complete provider coverage.
- Real portfolio reference candle/volume chart is capability gated, shows 30/90 calendar-day ranges, selected OHLCV and currency, explicit nonfinal/nonrealtime/unknown coverage labels. Existing manual quote and valuation remain independent. No new runtime dependencies. Scheduler run outcome persistence/installation and real first collection remain separate, pending.

## MD06C scheduled reference collector (2026-11-30)
- MD07 PR #42 main@ce5ac22 and postmerge CI #45347634965 all jobs PASS. MiniPC MD07 backend 741b87868e60 / frontend 9ad79283af64 candidate validation PASS; MD06 remains live, quality02 unchanged. No live daily collection yet: resume preflight reports expired cache, issuance interval satisfied, zero requests/attempt markers and zero stored bars for 005930 and AAPL.
- New host script scripts/run-reference-collection.py and systemd user units under ops/systemd are not installed/activated by merge. Explicit private ~/.config/folio-sentry/md06-schedule.json (0700 parent, 0600 file; enabled boolean, allow_new_token boolean, backend_image exact sha256) and operator activation are required. No secrets in config. Separate approval for auto token issuance. Pin must be updated only after an approved backend rollout.
- KR/US timers Tue-Sat 07:00 market-local with timezone/DST, Persistent=false, no retry. Wrapper only docker execs one healthy pinned non-root FolioSentry backend, using existing MD06 shared-state limits and independent per-invocation flags. No Compose changes or container restarts. All registered active instruments in a market are eligible (15 max; exceeds limit fails). Existing per-date marker remains authoritative; no deletion/reset.
- Latest wrapper result is written atomically to private md06-last-KR.json / md06-last-US.json and journaled with counts only. Not a full run history, not proof of finality, coverage, or actual HTTP request count. Interrupted invocation/status-write failure can leave an older status; compare timestamps, systemd result and attempt markers. Token expiry/24-hour issuance boundary can skip a run; no forced refresh/retry. Schedule activation and actual collection acceptance remain unperformed.

## SIG01A reference indicators and MD07/MD06C live activation (2026-11-30)
- PR #43 merged main@d4b8fb4; postmerge CI #46346331927 all 8 jobs PASS. User-approved MD07 rollout + scheduler activation report FOLIOSENTRY_MD07_MD06C_DEPLOY_ACTIVATE_PASS: backend 741b87868e60 / frontend 9ad79283af64, quality02/DB unchanged, MD05 quote/valuation flags preserved, MD07 display enabled, HTTPS and new anonymous history deny PASS, scheduler offline tests 7 PASS. Both collection timers active/enabled; token renewal enabled; pin matches live MD07 backend. Backup timer retained, linger yes. First scheduled KR 2026-12-01 07:00 KST / US 2026-12-01 21:00 KST. Actual first collection and live populated chart remain unverified.
- Production uses compose.production.yml + compose.traefik.yml + compose.md05.yml + compose.md07.yml in that order; include .env.deploy and private md05.deploy.env / md07.deploy.env. On future backend rollout, disable collection timers and private scheduler gate, preserve shared KIS state and attempt markers, validate new image/flags, update md06-schedule.json backend_image pin to exact deployed image, and reactivate only with approved operating scope. Do not call legacy deploy script or reset KIS token/markers.
- SIG01A adds pure deterministic reference_indicators.py, single-instrument validated chronological KIS RAW/PARTIAL nonfinal daily observations, explicit prior-date cutoff, max 90 rows, Decimal precision 50. SMA5/20/60, EMA12/26, Wilder RSI14, MACD12/26/9, Bollinger20/2 population, inclusive volume SMA20/ratio, SMA5/20 crossing event. Warm-up null; no gap filling; calculation window-dependent. No finality/coverage/corporate-action attestation; reference_only true, analysis_eligible and signal_eligible false. Existing strict policy unchanged.
- No DB/API/UI integration, KIS calls, schema changes, signals/notifications, scheduler changes, or operational deployment in SIG01A. CI/review/merge approval pending; SIG01B scoped history API/UI and display approval next. Details docs/SIG01A_REFERENCE_INDICATORS.md.

## SIG01B stored reference indicators
- SIG01A PR #44 merged fdeb645, postmerge CI #46359291310 PASS (3 success, 5 expected skipped). MiniPC remains MD07+MD06C live at d4b8fb4; no real first collection evidence yet.
- SIG01B extends owner-only history router with independent default-off FOLIOSENTRY_SIG01_REFERENCE_INDICATORS_ENABLED (compose.sig01.yml); MD07 display must also be enabled. GET capability and reference-indicators return no-store. Both display periods calculate from the same bounded 90-calendar-day stored snapshot, then slice; point dates must match returned candles. RAW/PARTIAL nonfinal only, not signal eligible; no KIS/DB writes, no interpolation, no future bars. Invalid data fails closed. No new migrations/dependencies.
- UI opt-in button in existing history chart, MA/EMA/Bollinger/volume average overlays, RSI/MACD panels, selected-row values and descriptive cross. Preserve old chart when capability unavailable; null values indicate insufficient data or undefined ratio. Chart plotting truncates to 8 decimal units; displayed indicators truncate to 6 decimals. Warmup and missing sessions/coverage limitations remain.
- SIG01 rollout requires rebuilding backend/frontend in isolated tree, separate approval, retaining MD05/MD07 overlays and adding SIG01 overlay. Before app recreation pause/verify idle collection timers; after successful rollout atomically update private scheduler backend image pin and resume prior enabled timers. Do not change KIS limits, trigger manual collection, or migrate DB. Rollback restores old image pin and previous config; no signal/alerts yet.

## SIG01 live and SIG02A reference strategy (2026-11-30)
- PR #45 merged main@165f8e8; postmerge CI #46362695476 all 8 jobs PASS. Initial candidate failed non-root source read due to restrictive archive extraction permissions; corrected isolated archive extraction with --same-permissions and chmod a+rX only inside private temp root. Corrected candidate PASS (backend cb6f9009afd4 / frontend 0f40bebd774f). Never relax live secret permissions; future isolated builds must normalize tracked source readability and test non-root imports/static assets.
- Owner-approved SIG01 production rollout FOLIOSENTRY_SIG01_DEPLOY_ACTIVATE_PASS: main 165f8e8, exact corrected images, quality02 and DB unchanged, MD05/MD07 flags preserved, SIG01 display enabled, HTTPS/auth guards PASS. Compose chain adds compose.sig01.yml and private sig01.deploy.env to prior MD05/MD07 overlays. Scheduler pin matches new backend, collection/token renewal remain enabled, original next run times and backup timer unchanged. First KR/US run 2026-12-01 07:00/21:00 KST completed with storage PASS; populated chart/indicator browser acceptance PASS on 12/02 evidence. No manual KIS calls beyond scheduled collection.
- SIG02A pure reference_strategy.py assesses latest observation from recomputed SIG01 series (60 minimum, full required indicators, <=5 calendar-day lag heuristic). Separate upward/downward rule counts, reasons, cautions; no trading instructions or probability. Initial research weights/thresholds documented in docs/SIG02A_REFERENCE_STRATEGY.md. Always reference_only, analysis/signal eligibility false, trade_signal null, alerts forbidden. Existing strict finality/quality gate unchanged. No integration, migration, provider access, persistence or deployment. Future alert policy and quality gates require explicit separate decision.

## SIG02A merged / SIG02B reference assessment API/UI (2026-12-01)
- SIG02A PR #46 merged main@55dbec4; Hosted CI follow-up PASS. Engine remains offline and non-integrating until SIG02B.
- SIG02B wires SIG02A into the owner-only history router with independent default-off `FOLIOSENTRY_SIG02_REFERENCE_ASSESSMENT_ENABLED` (`compose.sig02.yml`); MD07 display must also be enabled. Capability GET and `/tracked/{id}/reference-assessment` return no-store. Uses the same validated 90-calendar-day stored RAW/PARTIAL/nonfinal snapshot as SIG01; no KIS I/O, DB writes, migrations, scheduler changes, or alert activation.
- Response keeps `reference_only=true`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`. `INSUFFICIENT_DATA` / `STALE_REFERENCE` omit scores. Frontend opt-in panel on the real-instrument chart shows Korean status, optional scores, reasons, cautions, as-of date; instrument switch aborts stale requests. Existing SIG01 chart overlays stay intact.
- Merge, MiniPC rollout, display activation, and any future notification policy remain separate approvals. Details: `docs/SIG02B_REFERENCE_ASSESSMENT.md`.

## MD06 first collection / SIG01 browser / MD06D token readiness (2026-12-02)
- 2026-12-01 KR/US first automatic reference collection PASS (`INSERTED=60` / `62`); existing bars preserved.
- SIG01 populated chart/indicator browser acceptance PASS after first collection evidence.
- 2026-12-02 KR 07:00 `STOPPED_ON_ERROR` with attempt marker reserved and zero inserts: cached token past app skew while rolling 24h `MIN_TOKEN_ISSUE_GAP` still blocked reissue by ~0.1s (`TOKEN_EXPIRED_BLOCKED_BY_24H_ISSUE_GAP` diagnosis). Do **not** delete that marker or force a token issue without separate human approval.
- MD06D Option A: read-only shared-state readiness before marker; usable token still needs ≥1 quote slot (new issue ≥2); one unlocked in-window defer up to `MAX_DEFER_SECONDS=600`; under-lock window (incl. noon) + readiness re-check before marker; host statuses `TOKEN_NOT_READY_GAP` / `TOKEN_NOT_READY_DENIED`; systemd `TimeoutStartSec=20min` with wrapper in-container `timeout` 19min (+30s kill-after) to avoid orphan `docker exec` work. `call_quote` remains fail-closed; residual MD05/KIS-lock TOCTOU after readiness can still burn a marked day. Keeps 24h issue gap, caps 40/60, durable markers, post-provider no-retry. No live KIS/token issue, DB migration, timer enablement, deploy, or main merge by this PR alone. Details: `docs/MD06D_TOKEN_READINESS.md`.

## SIG02B / MD06D merged + MiniPC activate / SIG03A readiness (2026-12-02)
- SIG02B PR #47 merged `main@8edb88f`; MD06D PR #48 merged `main@c84e230`; hosted CI PASS for both.
- Owner-approved MiniPC deploy/activate on `c84e230`: `FOLIOSENTRY_SIG02B_MD06D_DEPLOY_ACTIVATE_PASS` (backend/frontend image swap, `compose.sig02.yml` overlay, SIG02 display enabled, scheduler pin + `TimeoutStartSec=20min`, quality02/DB unchanged, 12-02 KR failed marker preserved).
- SIG02B browser acceptance PASS (prior session FAIL then relogin PASS; per-request GET HTTP status N/A). Display activation evidence only — not trade/alert authorization.
- MD06D live repeat collection ops verification: `FOLIOSENTRY_MD06D_LIVE_REPEAT_COLLECTION_PASS` on ops `c84e230`. US 2026-12-02 COMPLETE `I=1/U=61`; KR 2026-12-03 COMPLETE `I=2/U=58`; backup/retention PASS; stored RAW/PARTIAL/nonfinal bars `005930=62` / `AAPL=63`; 2026-12-02 KR failed marker preserved; live token-gap defer N/A (not observed on these runs). Do not delete markers or force token issue without separate approval.
- SIG03A adds pure offline `reference_data_readiness.py`: total stored vs valid in-window observations; out-of-window exclusions vs structural errors (`INVALID_SERIES` forces actual backtest samples to 0); requested window bounds vs observation span; SIG02A `MIN_ROWS`/`MAX_CALENDAR_LAG` + required indicator contract (zero-volume noncomputable); RAW-only; instrument scope caller-owned (`UnverifiedPriceBar` has no identity metadata; never mark verified); weekday-gap → calendar completeness unverified; theoretical observation upper bounds for 1/5/10/20 steps only. Always `reference_only`, `trade_signal=null`, `alert_allowed=false`. Fixed-clock Samsung 60/59 (window exclusion) and Apple 62/62 cases. Details: `docs/SIG03A_REFERENCE_DATA_READINESS.md`.

## SIG03A merged / SIG03B historical reference replay (2026-12-02)
- SIG03A PR #49 merged `main@79315de`; hosted CI PASS. SIG03A actual backtest sample counts remain 0; safety contracts unchanged.
- SIG03B adds pure offline `reference_historical_replay.py`: each past observation date is an evaluation cutoff; inputs are RAW bars in the trailing max-90-calendar-day window; reuses SIG03A structural diagnosis + SIG02A assessment (no separate scoring). Distinguishes SIG03A theoretical evaluation-point upper bound from actual `successful_replay_count`. Retrospective replay of currently stored past prices — **not** contemporaneous availability proof. Fail closed on dup/reverse/abnormal inputs; hide scores when insufficient; bound input/compute; deterministic; always `reference_only`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`. Forward returns deferred to SIG03C. No API/UI wiring, DB migration, KIS, deploy, or main merge in SIG03B. Details: `docs/SIG03B_HISTORICAL_REFERENCE_REPLAY.md`.

## SIG03B merged / SIG03C reference backtest research stats (2026-12-02)
- SIG03B PR #50 merged `main@5d3d7c2`; hosted CI PASS. Retrospective replay remains non-authorizing; SIG03A actual samples stay 0.
- SIG03C adds pure offline `reference_backtest_stats.py`: always recomputes SIG03B replay from the original RAW series (no forged assessments); Decimal close-change rates at 1/5/10/20 **observation** steps ahead of each scored cutoff; per UPWARD/DOWNWARD/MIXED (+ ALL_SCORED comparison) sample counts, mean/median, up/down/flat; directional hit rate for UP/DOWN only (flat in denominator; MIXED null); incomplete futures counted separately and excluded; explicit `sample_status` `NO_SAMPLES` / `LOW_SAMPLE` / `THRESHOLD_MET` with `MIN_SAMPLE_THRESHOLD=20` (`low_sample` iff `LOW_SAMPLE`); completed OK results strip contradictory inherited `FORWARD_RETURNS_NOT_COMPUTED` / `FORWARD_RETURNS_DEFERRED_TO_SIG03C` while keeping quality/safety blockers; never claims statistical significance or strategy validation success. Evaluation inputs separated from future outcomes. Nonfinal RAW close-change research only — not fills/PnL/strategy return; no dividends/fees/slippage; trading-day completeness unverified; overlapping samples non-independent. Same SIG03B `MAX_INPUT_BARS`; fail closed on structural errors; always `reference_only`, `analysis_eligible=false`, `signal_eligible=false`, `trade_signal=null`, `alert_allowed=false`. No API/UI, DB migration, KIS, deploy, or main merge in SIG03C. Details: `docs/SIG03C_REFERENCE_BACKTEST_STATS.md`.

## SIG03C merged / SIG03D owner-only research API/UI (2026-12-03)
- SIG03C PR #51 merged `main@3fd3bc5`; hosted CI PASS (follow-up HEAD previously `91e86be`). Offline research stats remain non-authorizing.
- SIG03D adds owner-only default-off `FOLIOSENTRY_SIG03_REFERENCE_BACKTEST_ENABLED` (`compose.sig03.yml`). **Prerequisite: MD07 history display required.** SIG01/SIG02 display flags remain independent panels. Capability GET and `/tracked/{id}/reference-backtest` return no-store. Loads that instrument's stored RAW/PARTIAL/nonfinal bars only (exact total vs analysis input ≤120 with truncation); computes SIG03A readiness + SIG03C stats from one snapshot with a single internal SIG03B replay; optional scored evaluation details; distinguishes 90d evaluation window from full replay input span/counts; on completed OK strips pre-completion contradiction codes from **both** readiness and backtest while keeping quality/safety blockers and INVALID_SERIES forward-defer markers; Decimal FRACTION rates (UI % 2dp); SIG03A actual samples stay 0. Frontend opt-in chart panel with observation-day/group selectors, Korean sample-status copy, null→—, instrument-switch abort/identity guard; SIG01/SIG02 and 30/90d chart preserved. Always `reference_only`, trade/alert blocked. No DB migration, KIS, deploy, or main merge in SIG03D. Details: `docs/SIG03D_REFERENCE_BACKTEST_UI.md`.

## SIG03D live activate / browser acceptance / MD08A long-history design (2026-12-03)
- Owner-approved MiniPC SIG03 deploy/activate on ops `6564225` (`main@65642252bf36cdd5a160b024e3b4044d46f61c9d`): `FOLIOSENTRY_SIG03_DEPLOY_ACTIVATE_PASS` (compose.sig03 overlay, display enabled, quality02/DB unchanged, scheduler pin coordinated, MD05/MD07/SIG01/SIG02 preserved).
- Browser acceptance: `FOLIOSENTRY_SIG03_BROWSER_ACCEPTANCE_PASS`. Samsung stored62/valid60/eval3; Apple stored63/valid62/eval4; 1-day complete samples 2/3; login session FAIL→relogin PASS; per-request GET HTTP N/A. Display/research evidence only — not trade/alert authorization.
- Login session FAIL→relogin observed during SIG03 browser acceptance; **root cause UNCONFIRMED** (30m idle is hypothesis only). Future AUTH improvement; do not weaken CSRF/lockout while investigating.
- MD08A is **design/docs only**: longer-than-90d KIS RAW reference acquisition plan (`docs/MD08A_LONG_HISTORY_ACQUISITION.md`). App `fetch_daily` ≤100 **calendar days** is distinct from official KR example **≤100 rows/call**; US max rows/depth/continuation stay **UNCONFIRMED**. 1/3/5y GET 4/11/19 are **planning estimates** (1 GET/window), not guaranteed volume/completeness. MD06 always wins via mutual exclusion + dynamic 24h-ledger reservation (keep caps 40/60; market-local windows vs KST timer fire times). Progress: atomic write/fsync after DB commit; crash → same-window idempotent reprocess. Empty/short replies → `UNVERIFIED_COVERAGE`, never COMPLETE. SIG03 keeps rolling 90d eval + max-120; `COUNT(*) OVER()` snapshot consistency is a **required MD08B prerequisite**. First live pilot (separate approval): 005930/AAPL **1Y only**. No live KIS, tokens, ops changes, feature code, DB migration, deploy, or main merge from MD08A alone.

## MD08A merged / MD08B1 offline planner (2026-12-03)
- MD08A PR #53 merged `main@35af8a389e007555a7a476129f884afec2ff433b` (design/docs only). Hosted CI on that merge is recorded with the merge commit; treat prior Draft-PR CI notes as historical.
- **MD08B2** PR #54 merged `main@f9bb1ed84dbe757007f6fcc2ae732c3a574fc914`: SIG03 `_load_backtest_snapshot` uses single-statement `COUNT(*) OVER()` + latest ≤120; SQLite + isolated PostgreSQL concurrent-insert proof; docs `docs/MD08B2_SIG03_READ_SNAPSHOT.md`. MD08B1 Draft PR #55 restacks onto this main; do not alter MD08B2 semantics from the MD08B1 branch.
- **MD08B split:** **MD08B1** = pure offline long-history planner + durable progress store (`backend/app/md08_long_history_planner.py`, `backend/app/md08_progress_store.py`, `docs/MD08B1_LONG_HISTORY_PLANNER.md`). **MD08B2** = SIG03 snapshot consistency (now on main via #54).
- MD08B1 contracts: inclusive ≤100 calendar-day windows with gap/dup/boundary checks; KR wording that ≤100 calendar days does **not** mean >100 valid trading bars; pilot approval `PILOT_1Y_005930_AAPL` only (no auto 3Y/5Y); `create_job` **and every state load** revalidate exact KR:005930/US:AAPL + approval id + fixed 365d span + canonical windows; dynamic budget `effective_cap=min(shared,40)`, `spendable=max(effective−used−reserved,0)` (shared 60 never allows rolling >40; `used≥40` pause); dual-market MD06 window/service/lock/unclear ⇒ planner `allow=false` (real MD08C mutual exclusion still separate); wait/budget `resume()` does **not** burn HTTP replay limit; real HTTP replay via `resume_http_window_replay`/`recover_interrupted_running` max 3; terminal job stops peer RUNNING instruments while preserving COMPLETE; per-window `inserted+unchanged` ≤ inclusive days + cumulative/index invariants; `DbCommitProof` caller assertion ≠ verified DB commit; **`ConflictFailureRef`** separate conflict-rollback failure (not commit assertion); processing-complete ≠ coverage/history-end; exported `MD08C_CONTRACT`.
- MD08B1 forbids live KIS/tokens/ops DB connect/writes/migrations/collector enablement/deploy/trade signals/alerts/new deps. Merge of MD08B1 is not live-collect approval.

## MD08B1 merged / MD08C1 execution safety (2026-12-03)
- MD08B1 PR **#55** merged `main@388480fac3dea28d3a2af92766f4f809b1479a59` (offline planner + progress store). Reported hosted CI success on that merge lineage is recorded separately from MD08C1 Draft work.
- **MD08C1** PR **#56** merged `main@485739e31822e078b31dcb3779f06abc7e6cbd44` — default-OFF long-history **execution safety controller** (`backend/app/md08_execution_safety.py`, `docs/MD08C1_EXECUTION_SAFETY.md`). Reported hosted CI success on that merge lineage. **No** collector CLI/API wiring (deferred to C2/C3).
- Safety boundaries: advisory preflight vs in-flock `HttpCriticalGate` (token+quote); active durable intent blocks external `authorized_http_get` re-entry (must recover/replay for new attempt id; same `call_quote` token→quote may reuse invocation intent); `abort_intent_before_http` only for process-local pre-debit intents created under current `hold_lock` (crash leftovers forbidden); resume/recover burn only intent-bearing instruments; **RUNNING+intent NONE recovers without replay burn**; slice charged at HTTP attempt start; monotonic deadline re-checked in critical gate; progress `hold_lock` thread ownership; schema `MD08C1_PROGRESS_V1`.
- **`_TimeoutTransport` = pre-call deadline only** (not mid-request).

## MD08C2 merged / MD08C3 collector CLI + process safety (2026-12-03)
- **MD08C2** PR **#57** merged `main@e87d8b7d2c0713ff6bf0c03e3a2eace0fb9ee08e` — default-OFF collector adapter + persistence (`backend/app/md08_long_history_collector.py`, `docs/MD08C2_COLLECTOR_PERSISTENCE.md`). Reported hosted CI success on that merge lineage.
- Finite **in-flight** overall-deadline timeout with **cancel + wait-until-worker-exit**. Phase budgets declared only on synthetic C2 path. Pilot DB identity `005930/XKRX/KRW` + `AAPL/XNAS/USD` fixed **365d**. PriceBar RAW/PARTIAL/`is_final=false`/`source_observed_at=null`. FakeStore ≠ PG proof.
- **MD08C3** PR **#58** merged `main@8fdcc2c460588d9b4efd08b56d3e21697b896889` — offline collector runtime (CLI + HTTPS adapter + process hard timeout + FD supervisor channel). Post-merge Hosted CI run **#434** SUCCESS. `MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` — real MD08→KIS HTTPS cannot be unlocked by env/permit/`outbound_enabled` alone; flip only in a **separate activation PR** after MiniPC preflight. MD05/MD06 KIS callers untouched. Docs: `docs/MD08C3_COLLECTOR_RUNTIME.md`.
- Supervisor sealed pipe FD required; env token alone rejected. **`fd_adopted` is not full OS authentication** — real supervisor execution relationship + cgroup containment are activation-required checks (`C3_CGROUP_CONTAINMENT_VERIFIED_IN_CLOUD=False`).
- Process/HTTPS offline tests: TERM→KILL, PDEATHSIG setup fail-closed, loopback delayed/trickle, synthetic subprocess collect (KIS outbound 0). Phase kernel hard-cut not claimed. Hard timeout ≤90s.
- MD06 observation **file contract** wired; live systemd observation generation, mount/credential paths, parent-death containment, runtime activation gate = MiniPC preflight → activation PR. No ops install/timer registration from this PR.
- Preserve MD05/MD06D/SIG01–03/MD08B/C1/C2 policies. No live KIS/token, ops/DB migration, deploy, trade signals/alerts from MD08C3 alone.

## MD08C3 test clock determinism (2026-12-04)
- Hosted CI **#438** (`main@16cf718` MD08D merge) backend 2 failures: synthetic collect tests hit `MD08_MD06_WINDOW_OPEN` because `Md08ExecutionSafetyController` recomputes MD06 windows from wall clock (Tue–Sat 06–12 market-local), independent of quiet schedule-provider flags.
- Fix PR **#60** merged `main@e66644c`: `FOLIOSENTRY_MD08_C3_SYNTHETIC_WALL_CLOCK` honored **only** with `FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION=yes`; production/default ignores the env. Parent observation timestamps and child controller/provider share one frozen clock. Allowed (quiet) and blocked (window-open) synthetic cases both covered; no skip/xfail; collection-window policy unchanged; `MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` retained.
- Post-merge Hosted CI **#440** API-verified `status=completed` / `conclusion=success` (run `47236902271`, attempt 2).

## MD08C4-A MiniPC offline ops wiring (2026-12-04)
- PR **#61** merged `main@9a3b112791b6c904a857235ffc004ce250a39b63`; post-merge Hosted CI **#445** 8/8 PASS. Path contracts (`/run/kis-state`, `/run/kis/appkey|appsecret`, `/run/md08-progress`, `/run/md06-ro`); **complete RO generation** + digests; host observation writer **stdlib-only**; backup missing/unknown/running/imminent → block; linked projection↔observation refresh + `md06-ops-link.json`; `compose.md08.yml` backend progress **RO only**; docker-exec **`collect-window` blocked** (still blocked through C4-B).
- Closeout: foreign projection files **fail closed (never auto-delete)**; source=dest / nested / symlink alias blocked; provider uses **same validated generation payloads**; linked refresh OSError/partial failure fail-closed; pure `md08_md06_fs_contract.py`; systemd template runs `--with-observation`. Docs: `docs/MD08C4A_RUNTIME_WIRING.md`.

## MD08C4-B dedicated oneshot collector (2026-12-04)
- Draft PR **#62** (`cursor/md08c4b-oneshot-collector-f1ca`): oneshot collector + PID1; host launcher with `observe_backup_guard(show=default_systemctl_show,…)` or fixture; mount validate **before** flock; linked snapshot digest bound host→PID1 (no second-mix); docker argv without ENTRYPOINT duplication; in-process harness (no monkeypatch) + `build_synthetic_docker_procedure` (Cloud Docker unexecuted = N/A). CI **#446**/`d62a8df`, **#447**/`2f486b2`, **#448**/`efec21e` PASS.
- **C4-B2**: PID1 honors `resolve_ops_wall_clock` only with `SYNTHETIC_INTEGRATION=yes`; scratch SQLite mount/`ENV_SYNTHETIC_SQLITE` (no production DB fallback); worker re-validates bound snapshot digest; synthetic plan/start before collect-window; `execute_synthetic_docker_collect` (network=none, unique labels); `cleanup_synthetic_docker_assets` deletes only identity-verified full IDs/labels (container `.Id`=64-hex vs image `sha256:`+64-hex; `.Image` match; no name-only/`prefix` rm). Ops launcher still blocked. Docs: `docs/MD08C4B_ONESHOT_COLLECTOR.md`.
- T1/T2/T3/T6 = **N/A Docker C4-C**; unit PASS ≠ containment PASS. `MD08C4B_OPS_LAUNCHER_EXECUTION_BLOCKED=True`; **ops launcher unlock = C5** (`MD08C4B_OPS_LAUNCHER_ACTIVATION_REQUIRES_C5`); LIVE_HTTPS=False; docker-exec collect-window blocked.
- MiniPC / live KIS / main merge / deploy forbidden by this Draft alone.

## MD08C3 merged / MD08D Owner 관리 UI (2026-12-03)
- MD08D PR **#59** merged `main@16cf718d7995758b5d48edcae38b8860a684df3f`. Post-merge Hosted CI **#438** backend FAIL (synthetic wall-clock / MD06 window) — see clock-determinism note above. Owner-only default-off `FOLIOSENTRY_MD08_OWNER_MANAGEMENT_ENABLED` (`compose.md08d.yml`). Capability / plan-preview / status GETs + command POST UI on 실제 종목 관리. Reuses planner/progress validators/C1–C3 gates — **no** duplicate KIS path, **no** HTTP `collect-window`, **no** DB migration.
- Pilot fixed `PILOT_1Y_005930_AAPL` (삼성전자·Apple 1Y). Plan preview shows window 수·계획상 GET 추정(~8, coverage 보장 아님); status shows progress ratio, inserted/unchanged, Korean state, coverage 미확정. 완료율 ≠ coverage 확정.
- Status GET is **read-only snapshot** (`read_state_snapshot_readonly`): no mkdir / lock create / state rewrite; `O_NOFOLLOW|O_NONBLOCK` + open-FD `fstat`/size limits. Path missing·permission·corrupt·lock busy·dangling symlink/FIFO are distinct 503s — never disguised as `has_job=false`; writer contracts unchanged. Lock busy is retry-recoverable.
- FE: capability/status 실패 분리·재조회; capability 정상 시 status 실패와 무관하게 계획 미리보기 가능; 입력 변경 시 이전 plan 요청 abort/clear; parser는 `next_window_index===windows_done`, 유효 state enum, `processing_complete` 정합성 강제.
- 조회/변경 분리. `execution_allowed=false`이면 FE 6개 변경 버튼 disabled + 핸들러 POST 차단; POST는 명시적 승인·job/attempt 검증 후 activation 전 **항상** 서버 503 `MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED` (`MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED=False` 유지).
- Docs: `docs/MD08D_OWNER_HISTORY_MANAGEMENT.md`. Merge/deploy/live collect/MiniPC enablement remain separate approvals.
