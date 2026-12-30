# FolioSentry 아키텍처 (초기 초안)

## 원칙
집의 개인 MiniPC에 단일 배포·모노레포·최소 인프라. 확장성을 위해 데이터 공급자와 신호 알고리즘을 분리하되, 추상화를 과도하게 늘리지 않는다.

## 구성
```text
Market Data Adapter ─┐
                     ├── FastAPI + scheduler ── PostgreSQL
News Provider Adapter┘          │                    │
                               ├── Indicator/Signal Engine
                               ├── Alert Outbox ── Email (MVP) / FCM (later)
                               └── Read API ── React UI

AI News Explainer (later): optional external ModelOps Gateway API
  └── Gateway 미연결/장애 시 단순 뉴스 원문과 규칙 신호는 정상 제공
```

- `backend/`: FastAPI, SQLAlchemy, Alembic, 수집/스케줄링, 분석, 알림
- `frontend/`: React + TypeScript, 차트, 검색/등록, 종목/뉴스/신호 표시
- `infra/`: Docker Compose 및 설정 예시 (구현 단계에서 생성)
- `docs/`: 요구사항, 설계, 작업 순서
- PostgreSQL 하나로 MVP 데이터와 alert outbox를 관리; Redis 등 별도 브로커 보류
- 스케줄러는 단일 프로세스만 활성화하며 중복 실행 방지 잠금 사용
- 운영 실행 위치는 **개인 가정용 MiniPC**. 회사 GPU 서버에 이 서비스/DB를 올리지 않는다.
- 실제 LLM 추론은 필요 시 **외부 ModelOps Gateway API**로 호출. 개인 MiniPC에는 LLM 모델/GPU 의존성을 배치하지 않는다.
- Gateway는 adapter+timeout+제한적 재시도+호출량 예산+비활성화 스위치로 격리. AI 해설 실패가 규칙 신호·뉴스 원문 표시를 막아서는 안 된다.
- ModelOps Gateway가 회사 운영 자산인 경우 개인 사용 권한·개인정보/기사 전송 가능 여부를 반드시 사전 확인한다.

## 주요 엔티티 (개념)
- `instrument`: id, market, exchange, symbol, currency, name, active
- `watchlist_entry`: instrument_id, kind(HOLDING/WATCH), quantity?, avg_cost?, enabled
- `price_bar`: instrument_id, timeframe, session_date, OHLCV, adjusted?, source, captured_at, completeness
- `indicator_snapshot`: instrument_id, as_of_session, indicator_values, calculation_version
- `signal_event`: instrument_id, as_of_session, signal_type, severity, strategy_id/version, evidence, data_status, created_at
- `news_article`: source, source_article_id?, canonical_url, published_at, title, description?, language, fetched_at, dedup_key
- `news_instrument_link`: article_id, instrument_id, relevance, match_evidence
- `alert_delivery`: signal/event_key, channel, status, attempts, last_error, sent_at
- `provider_sync_run`: provider, scheduled_at, finished_at, status, error_code, data_watermark

## 데이터 규칙
- 종목 키: `(exchange, symbol)` 유니크, 시장/통화 분리. 심볼만으로 조인 금지.
- DB 타임스탬프 UTC; 세션 일자는 거래소 로컬 달력 기준. 한국/미국 정규장 및 DST 처리.
- 공급자별 canonical mapping, rate limit, 백오프, 중복 요청 캐시.
- 시세 누락·비정상·미확정·지연은 신호 계산 불가 상태로 표기.
- 일봉은 수정주가 정책을 일관되게 적용하고 원천 데이터 및 조정 여부 저장.
- 뉴스는 출처·원문 링크·발행 시각을 유지하고, 키워드 매칭 오탐(동명이인/기업명 중복)을 필터링.
- API 키, 뉴스 전문, 개인 보유 정보 등 불필요한 민감 데이터는 로그에 남기지 않음.

## 신호 엔진
1. 완결된 캔들/시세 최신성 확인
2. 동일 입력에 동일 지표를 산출하도록 버전 관리
3. 결정론적 규칙 평가 (상충 신호/관망 처리 포함)
4. `signal_event` 근거와 전략 버전 보관
5. 중복키 `instrument + strategy_version + signal_type + session_date`로 알림 멱등성 보장
6. 알림 전송 실패 시 제한된 재시도, 전송 이력 보존
7. AI 출력은 기록된 신호·뉴스에 대한 설명으로만 사용하며 규칙을 덮어쓰지 않음

## 데이터 공급자 — 후보, 미확정
- 시세: 한국투자증권 Open API를 국내·미국 통합 1순위 후보로 검증.
- 국내 뉴스: NAVER API HUB 검색 API 후보.
- 미국 뉴스: Alpha Vantage 또는 Finnhub 후보.
- 무료/조회 가능 범위, 과거 데이터, 라이선스, 레이트리밋을 실증하기 전 공급자 확정 금지.
- 공급자 장애를 다른 공급자로 전환하려면 동일 데이터 정의/품질을 검증한 뒤 허용.

## 보안과 접근
- 개인용이라도 인증을 생략해 인터넷에 노출하지 않는다. 로컬/LAN 또는 인증된 프록시 뒤에 제공.
- 비밀정보는 환경변수/비밀 저장소, 예시 파일에 실제 값 금지.
- 주식 주문 API 호출·주문 권한 저장 금지.
- 배포/마이그레이션 전 DB 백업·복구 확인.
- 뉴스/시세 이용약관 위반이 없도록 사용량과 출처를 기록.

## 가정 MiniPC 운영 설계
- Docker Compose 별도 프로젝트/볼륨/네트워크; 다른 홈 서비스와 리소스와 포트가 충돌하지 않도록 확인.
- API/웹 포트는 개발 단계와 마찬가지로 loopback에만 바인딩. 원격 접속은 VPN(예: Tailscale) 또는 인증된 프록시를 별도 검토한 뒤 개방.
- DB는 외부 포트로 노출하지 않음. API 비밀정보, 개인 보유 내역 및 Gateway 키를 로그/이미지/저장소에 저장하지 않음.
- PostgreSQL 백업·복원 점검, 컨테이너 재시작/헬스체크, 디스크 보존 정책, 간단한 자원 제한과 모니터링 도입.
- 가정용 MiniPC 사양·OS·기존 서비스·스토리지·접속 방식·사용 포트는 미확정이므로 **실제 배포 및 운영 파라미터 결정 전 확인**.
- 상세: `docs/DEPLOYMENT_TARGET.md`.

## 검증 및 결정 필요
- API 공급자 조사 이후 adapter 계약과 수집 주기 결정
- MiniPC 사양/OS/공존 서비스·실제 포트/접속 방식/알림 수신 채널 결정
- ModelOps Gateway의 개인 사용 허용 여부, endpoint/API 인증/데이터 전송 범위 및 장애시 fallback 검증
- 신호 평가 기준(단일 전략 vs 복수 전략) 및 가상 데이터 fixture 정의
- 사용자 로그인/접근 제어 방식 확정

## MD08 장기 시세 수집 실행 경계 (C5-F1 제안)
- E1/E2 격리 실환경 인수 완료. 실제 운영 실행은 계속 차단.
- `network=none` 유지와 실행별 고정 목적지 Unix 소켓 relay를 후보로 검토한다. DB 최소 권한, host deadline, cleanup 및 격리 검증은 활성화 전 필수.
- 상세 및 미검증 사항: [MD08C5F1_LIVE_BOUNDARY.md](MD08C5F1_LIVE_BOUNDARY.md).

## MD06 충돌 데이터 분석 경계 (R4C3-C)
- 충돌 이력 스키마에서는 저장 일봉과 미해결 충돌 상태를 PostgreSQL REPEATABLE READ / READ ONLY 동일 스냅샷에서 조회한다.
- 차트는 기존 저장값과 검토 필요 거래일을 함께 표시한다. SIG01/SIG02의 90일 입력 및 SIG03 최신 120행 입력에 미해결 충돌이 있으면 계산 전에 거부한다. 기존 스키마는 충돌 이력 미지원으로 표시하며 확정성·신호·알림 허용 조건은 완화하지 않는다.
- 신규 차트 응답과 엄격한 프런트엔드 파서의 호환성 때문에 통합 배포가 필요하다. 운영 수집/정정 활성화는 별도 승인 및 검증 전 차단한다.
- 상세: [MD06_OPS_R4C3C_ANALYSIS_CONFLICT_GUARD.md](MD06_OPS_R4C3C_ANALYSIS_CONFLICT_GUARD.md).

### MD08C5-F5D 운영 전용 경로 (기본 OFF)

[운영 전환 및 장애 대조](MD08C5F5D_OPERATIONS.md). 기존 합성 실행기와 별도 PID1을 사용한다.
운영 진입은 HOLD 상태다. 배포·인증서·Owner 승인 원장·운영 DB 연결 정보는 저장소에 넣지 않는다.

F5D-R2에서 신규 실행과 기존 Pending의 회수 권한을 분리했다. 회수 권한은 공용 잠금 내부에서
동일 실행의 검토값·소진 기록·Pending이 일치할 때만 유효하다. 임시 자격은 호스트 원장에
소유권을 먼저 기록한 뒤 공개한다. Supervisor, PID1과 두 Relay는 같은 단조 시계 종료 시각을 쓴다.

### MD08C5-F5F MiniPC 전환 준비

[F5E 증적과 준비 계약](MD08C5F5F_PREPARATION.md). 관리자 소켓은 DB 전용 디렉터리로
분리하고 원본 데이터 볼륨과 분리된 설정 디렉터리를 사용한다. DB가 읽은 설정 두 개의
해시를 교체 직전마다 대조한다. 신규 연결의 PID와 시작 시각은 동일 클러스터에서 독립
검사한다. 기존 운영 경로와 활성화 상수는 OFF로 유지한다.

F5F-R1은 서비스 연결 영수증과 실행별 Writer 검사를 분리한다. 승인 소비 후 자격이
커밋되어야 Writer 검사에 진입하며 실패는 기존 Pending 회수 경로로 전달한다.
검토된 HBA/TLS 파일 쌍·ACL의 종류별 원복 조건을 승인 소비 전에 대조하고
독립 검사 결과를 HBA/TLS 내용과 실제 reload 세대·검토 challenge에 결합한다.

F5F-R2는 DB의 기존 Compose 데이터 볼륨 foliosentry-prod_pgdata를 기본 local driver,
옵션 없음 및 정확한 Docker root/원본/대상으로 제한한다. 그 밖의 named volume이나
관리 경로의 RW 별칭을 차단하고 root 전용 데이터 볼륨은 읽지 않는다.

F5G-R2는 Linux nsfs의 namespace 객체 root를 일반 경로와 분리하되 해당 mount target을
opaque 경계로 보존한다. 원본 선택이나 PGDATA·관리 bind의 상하위 경계에 겹치면
fail closed이며, 다른 filesystem 및 기존 named volume/alias 검증을 완화하지 않는다.

### MD08C5-F5H 전환 준비 handoff

[F5H 준비 후보 및 적용·원복 순서](MD08C5F5H_PREPARATION_HANDOFF.md).
F5G-R3 과거 출력의 정확한 SHA-256을 고정해 24 GAP와 9 UNTESTED를 별도 분류한다.
오프라인 실행 도구는 기존 계약의 HBA/TLS/원복 바이트, 세 개의 관리 bind, 기존
PGDATA·원본 startup을 보존한 검토 후보를 조립하고 effective Compose 변경과
독립 연결 영수증 세대의 구조를 점검한다. 과거 테스트·타이머 값은 현재 승인 증거가
아니다. 실제 UID/namespace, restore, 실제 독립 세션 및 ACL/TLS 전환은 현장 검증
대상이며 운영 활성화·승인 발급/소비 경로는 추가하지 않는다.

F5H-R1은 공유 HBA 구문 검증(주석 연속/비표준 구분자 차단), 유한 JSON 숫자와
엄격한 canonical 직렬화, 기존 secret bind의 RW/Mode 일치 검증을 보완한다.
기존 원본 바이트 및 실제 현장 검증 의무, 운영 진입 HOLD와 적용 금지는 유지한다.

F5I-R1은 MiniPC F5I에서 확인된 UID 1000/70 불일치에 대해 비밀이 아닌 관리 설정
3개만 exact named-user POSIX ACL로 분리한다. mode 0640/0750은 mask이며 owning
group/other 권한은 0; DB UID에 읽기/디렉터리 traverse만 허용하고 bind RO 유지.
root-pinned review + 실 postmaster namespace/PID + ACL/원본 bytes/PGDATA guard를
적용·원복 전마다 확인하고 새 inode에 ACL/fsync/CAS/rename/readback을 적용한다.
개인키·증적은 0600 유지, 실제 준비/활성화와 초기 ACL 설치는 별도 승인 전 HOLD.

F5I-R1-R1은 승인 소비 직전 ACL/파일 내용/DB 매핑 및 ACL 원복 전제조건을 재대조한다.
CID가 유지된 재시작도 구별하는 Docker PID/StartedAt, 호스트 process start/namespace
관측과 SQL cluster/postmaster start를 maintenance 전 구간에 결합한다. 실제 파일
교체·ACL SQL·reload·독립 접속 영수증 경계의 드리프트는 HOLD로 처리한다.
기존 운영 OFF, 600초/MD06 guard, RO/PGDATA 및 기존 증적 보존 정책은 유지한다.

### MD08C5-F5N-R1 DB 전환 전용 경로

[F5N-R1 독립 전환 계약](MD08C5F5N_DB_TRANSITION.md)은 runtime 승인·Owner·lease
경로와 분리된 root-pinned DB-only review, 기존 3개 lock, 600초 guard 및
append-only 1회 시도/제한 원복을 결합한다. 기존 F5D/MD08 gate OFF 유지.
미설치 restricted namespace에 안전한 catalog 조회를 제공하고 실제 독립
baseline/installed/rollback pin 및 양방향 신규 접속 receipt를 요구한다.
MiniPC 적용·승인 발급/소비·MD08 운영 진입은 별도이며 admission HOLD를 유지한다.


F5N-R1-R1은 기존 60초 observation 및 600초 timer/MD06 guard를 유지하며
forward 최소 시간과 inverse 예비시간을 예약 이전 분리한다. ACL 원복은
동일 시도의 durable intent/ready, PostgreSQL XID 및 객체 oid/xmin,
loaded HBA/TLS/reload 세대로 결합된 소유권이 확인될 때만 허용한다.
F5M에서 확정한 R4 저널 실체와 SQL baseline generation을 재검증하며
기존 PASS/HOLD 기록과 root review 분리를 유지한다.

F5N-R1-R2는 관리 HBA/TLS의 staged 및 게시 inode·내용을 파일별 exclusive
intent/receipt에 연결하고, 같은 실행의 reload intent/확정 generation을
ACL install/inverse transaction seal로 결합한다. 원복은 검증된 변경 파일만
대상으로 하며 동일 bytes의 외부 교체, 세대 변경, 미확정 reload/receipt는
HOLD한다. ACL COMMIT 직전 실제 파일 및 durable intent/ready/inverse 기록을
재확인하고 미확정 상태에서는 transaction abort한다. 기존 승인 분리,
600초/60초, 보호 경계와 과거 증적은 변경하지 않는다.

### MD08C5-F5N-R4-E-R1 — 전체 기한 및 독립 pre-arm 결합

[독립 pre-arm 계약](MD08C5F5N_R4E_R1_PREARM.md)은 기존 DB-only 전환에 전체
forward/원복 SQL workload, 공통 wall/monotonic budget, root-pinned ACL·후보
런타임·MD06 갱신 증적 및 실제 phase checker의 일회성 요청/영수증을 결합한다.
기존 60초 freshness/600초 priority/25초 inverse reserve를 유지하면 현재
27+15개의 5초 SQL 경로는 전체 예산을 충족하지 못한다. 실제 진입점은
예약 또는 변경 전에 HOLD하며 기존 안전조건을 완화하지 않는다.
지속 가능한 전체 기한 설계 및 독립 운영 증적 검토 이전까지 활성화는 OFF다.

### MD08C5-F5N-R4-E-R2 — 전체 기한 실행 엔진 후보 (OFF)

[전체 기한 후보 엔진](MD08C5F5N_R4E_R2_DEADLINE.md)은 기존 DB-only 전환
상태기계의 모든 소유권·원복 조건을 유지하고, 전용 PG17 transaction/IPC
제한과 공통 forward 25초·inverse 25초·최종 5초 예산, systemd/metadata
일괄 조회, 실제 root checker rendezvous와 phase 기한 binding 및 MD06
세대/관측 시각 갱신의 독립 pin을 추가한다. 현재는 합성 회귀 검증만 완료했으며
실측 없이 활성화하지 않는다. 후보 gate와 기존 운영/runtime gate는 OFF,
production admission은 HOLD를 유지한다.

### MD08C5-F5N-R4-E-R3 — 장애 복구 및 독립 권한 후보 (OFF)

[최종 장애 복구 후보](MD08C5F5N_R4E_R3_RECOVERY.md)는 기존 25+25+5초
공통 예산 내에서 각 25초에 23초 작업·2초 종료 인계를 예약하고,
forward/inverse 독립 IPC, root 소유 자식 회수, 실제 kernel flock 및
root phase witness를 SQL 변경과 결합한다. 독립 시간 원본 및 MD06 갱신
전후 원본까지 재해시하므로 요약 영수증만으로 진입하지 않는다.
기존 600초 우선권, DB-only 승인 분리, 일회성 실행과 소유권 원복은 유지한다.
실측·독립 root 검토 미완료 및 비확정 서버 상태는 HOLD이며 gate는 OFF다.

### MD08C5-F5N-R4-E-R4 — 최종 안전조건 후보 (OFF)

[최종 안전조건 보완](MD08C5F5N_R4E_R4_FINAL_SAFETY.md)은 부모·자식 SQL
phase/transaction/request 절대 기한, root witness 이후 실제 lock·pin 재확인,
독립 시간 원본의 동일 실행 양쪽 시계 검증 및 MD06 링크 파서 일치를
추가한다. 기존 기한, 원복 소유권, 일회성 승인과 600초 우선권을 유지한다.
합성 회귀 테스트는 실운영 시간 보장을 의미하지 않으며 gate는 OFF다.

### MD08C5-F5N-R4-E-R6 — 최종 변경 경계 후보 (OFF)

[최종 변경 경계](MD08C5F5N_R4E_R6_CHANGE_FENCE.md)는 SQL 제어문 이전 cap,
config 교체 전 읽기 전용 변경 감시와 실제 lock/owner 재검증, MD06 링크의
원문·identity·독립 root pin 결합을 추가한다. 기존 600초 우선권과 25+25+5초
예산, DB 전용 일회 승인 및 원복 소유권을 유지한다. 감시 경계는 비협력적
privileged writer에 대한 원자적 다중 리소스 CAS가 아니며 실제 MiniPC 실측과
독립 검토 이전까지 gate OFF 및 admission HOLD를 유지한다.

### MD08C5-F5N-R4-E-R7 — MD06 전체 원본 변경 경계 후보 (OFF)

[전체 원본 변경 경계](MD08C5F5N_R4E_R7_MD06_SOURCE_FENCE.md)는 독립
R7 source pin에 manifest를 추가하고 Projection 네 원본과 Observation·
Ops Link를 동일한 감시 범위로 결합한다. Quiet/arm 및 설정 교체 전
마지막 원본 identity 검사, kernel lock 소유권 검사 및 큐 확인을 유지한다.
기존 기한과 원복 소유권을 변경하지 않으며 실측 및 독립 검토 전까지
gate OFF / admission HOLD를 유지한다.

### MD08C5-F5N-R4-G 독립 실행 증적 (OFF)
- R4-F-R2 준비 저널의 원본 pin/6개 교환·보존과 실제 R7 timing/refresh 증적을 엄격히 분리한다.
- 실제 실행 경계 passive timing capture, 별도 검토용 record/proof 검증, 독립 RO 서비스 세션의 소유 PID 및 종료 확인을 추가한다. 출력은 unreviewed/consistency-only HOLD 후보이며 root pin, Writer LOGIN, approval 또는 운영 실행 경로를 발행하지 않는다.
- 상세: [R4-G 독립 시간·접속 검증](MD08C5F5N_R4G_INDEPENDENT_MEASUREMENT.md).

- R4-G-R1: 최초 시간 관찰을 위해 운영 승인/기한 pin과 분리된 후보 검증 계약을 추가한다. 별도 root-pinned 물리 검증 provider/runtime과 선재 독립 monitor가 없으면 실행 불가이며, production timing/approval의 우회 경로가 아니다. 전체 원본 archive 및 COMMIT dispatch 결합, 실제 연결 PID 정리·후속 ACL 카탈로그 1회 독립 readback을 운영 전환 경로에 적용한다. 기존 OFF 및 600초·MD06 우선권 유지. 실제 provider 배치·PG17 실측·운영 접속 및 root pin 발행은 HOLD. 상세: [R4-G-R1](MD08C5F5N_R4G_INDEPENDENT_MEASUREMENT.md#r4-g-r1--실행-경계-및-증적-결합-보완-draft-운영-off).

### MD08C5 F5N R4-G-R4 독립 실행 종료 계약 (Draft; HOLD)

R3 기반 R4는 마지막 catalog proof와 명시적 Monitor 종료·선재 witness
부재 기록을 공통 final deadline의 원본 receipt에 결합한다. 별도 source
namespace의 주소 검증, root 독립 archive 후보와 원본 재검증을 요구한다.
격리 lab의 UID 분리 config/peer/observer 연결 및 실제 시간 실측은 미완료로
남아 검증 실행과 운영 전환 gate는 OFF를 유지한다.
상세: `docs/MD08C5F5N_R4G_INDEPENDENT_MEASUREMENT.md`.

### MD08C5-F5N R4-G-R5 isolated review boundary (OFF)

R5 isolates config publication (UID1000/70), fixed pre-staged peer identity
and COMMIT observer originals from the root runner. The final worker's
wall/monotonic window can only shrink the supervisor's hard deadline; an
archive candidate requires separately pinned original ledgers and terminal
witness review. The isolated provider's full owner/refresh/SQL/peer and
observer lifecycle is not yet connected. Both validation and production gates
remain OFF; no measured timing, operational approval or actual transition is
issued. See `MD08C5F5N_R4G_INDEPENDENT_MEASUREMENT.md` for precise gaps.
