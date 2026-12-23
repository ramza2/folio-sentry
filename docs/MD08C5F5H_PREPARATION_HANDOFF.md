# MD08C5-F5H 운영 전환 준비 후보 및 적용 순서

## 검토 범위와 고정 증적

- 검토 main: `a0b56a7ea849a2c55dae7f70e4fd894a0d1ffd92` (PR #109).
- 실제 운영 Git: `b7cc604858cf3bbff35167f1a553be01a1399e83`. 운영 checkout, 이미지, DB 변경 없음.
- 기존 F3·F4·F5A-R1·F5B2-R7·F5C·F5E, F5D-R2 185 PASS 및 F5G-R2 159 PASS와
  F5G/F5G-R1 HOLD(`VOLUME_PATH`, nsfs 15행)를 그대로 유지한다.
- F5G-R3(2026-12-21 15:20 KST): 원본 5 영수증/2 장애 저널/2 소진 승인 연결 불변,
  PGDATA default-local 및 mountinfo/opaque nsfs PASS, 운영 불변 PASS.
  F5B 검토 digest `0c5b87b6c2934e716ac4273ec91ddf17a59a5334d135e8742827e9e6d72d8d48`.
- F5G-R3 출력만의 LF 바이트 SHA-256
  `13898a7363cd3ce6d2d3e96f72686c984b01bd1303a5c33b79586b3256ecd2eb`.
  최초 `F5G_R3_READONLY_UTC=` 행부터 최종 `FOLIOSENTRY_MD08C5F5G_R3_READONLY_BASELINE_MATCH`
  행과 마지막 LF까지다. 단말 prompt, 실행 명령, 추가 개행은 제외한다. 원본은 변경하지 않는다.
  이 핀은 제공된 과거 출력의 동일성 검증이지 서명·현재 권한·승인 digest가 아니다.
- 당시 타이머 여유 43,785초와 백업 checksum PASS는 현재 실행의 허가가 아니다.
  24 GAP, 9 UNTESTED는 그대로 유지한다. 평문 TCP 2개 세션, 신규 접속·복원 및
  실제 키/UID는 미검증이다. 별도 승인前 운영 진입 HOLD.

## 이번 도구 실행 (개발 checkout 전용, MiniPC 운영 경로 금지)

`scripts/md08f5h-plan.sh`은 Bash로 실행하며 격리 Python(-I -B)에서 표준 입력만 읽는다.
Docker, systemd, DB, 네트워크, 소켓 접속, 인증서 발급, 기존 증적/설정 파일 쓰기 및
승인·자격 발급/소비 기능을 포함하지 않는다. 적용 모드 자체가 없고 모든 출력은
`production_admission=HOLD`이다. MiniPC hostname과 운영 checkout 경로는 거부한다.
종료 0은 선택 모드의 **오프라인 구조 검사 성공**일 뿐이다.

    bash scripts/md08f5h-plan.sh plan < /private/review/f5g-r3-output-only.txt
    bash scripts/md08f5h-plan.sh mount-review < /private/review/mounts.json
    bash scripts/md08f5h-plan.sh config-review < /private/review/config.json
    bash scripts/md08f5h-plan.sh compose-review < /private/review/compose.json
    bash scripts/md08f5h-plan.sh probe-review < /private/review/probe.json
    bash scripts/md08f5h-plan.sh recovery-review < /private/review/recovery.json

현재 준비 완료된 입력은 F5G-R3 출력뿐이다. 나머지는 향후 승인된 현장 자료가 필요하다.
가짜 해시·경로·자격·영수증으로 채우지 않는다. 입력 하나라도 다르거나 불명확하면 HOLD.
JSON 입력은 UTF-8, 최대 1MiB, 중복 키 및 NaN/Infinity 금지. 전체 환경변수, 비밀번호,
인증서 개인 키, KIS 자격을 전달하지 않는다.

### 후보 번들

추가로 제공되는 실제 검토 입력을 이용해 **새 후보 바이트**를 메모리에서 조립할 수 있다.
다음 명령도 개발 checkout 전용이고 운영 파일을 수정하지 않는다. 출력은 민감할 수 있는
HBA 설명까지 보존한 정확한 base64 바이트이므로 제3자 공유/CI 로그에 출력하지 않는다.
필요하면 신규 전용 0600 파일로만 저장하고 기존 파일을 덮어쓰지 않는다.

    umask 077
    set -o noclobber
    bash scripts/md08f5h-plan.sh candidate-bundle < /private/review/bundle-input.json > /private/review/new-f5h-candidate.json

입력 계약:

| 모드 | 최상위 키와 필수 자료 |
| --- | --- |
| mount-review | `before, after`: 기존 및 후보 Docker Mounts 배열; `volume`: Name, Driver, Scope, HasOptions, Project, Volume, Mountpoint만; `docker_root`: 실제 root. 후보는 기존 PGDATA와 비밀번호 secret bind 유지 + 정확한 3개 준비 bind만 허용. 실제 driver 옵션은 출력하지 않는다. 기존/후보 daemon namespace, explicit Mounts 옵션, mountinfo 및 inode 검증 별도. |
| config-review | `before_hba, before_tls`: 변경 전 정확한 UTF-8 바이트(문자열), `before_hba_sha256`, `certificate_sha256`: 검토 leaf PEM 파일 digest, `leaf_der_sha256`: leaf DER digest, `ca_sha256, wrong_ca_sha256`: 서로 다른 공개 CA 파일 digest, `acl_sha256`: 검토 설치 catalog digest, `source, wrong_source, db_ip`: 각각 다른 실제 사설 주소, `host_uid, db_host_uid`: 호스트에서 보이는 실제 매핑 UID. HBA는 기존 7규칙, TLS는 ssl off 한 줄만 허용. F5I-R1: UID가 다르면 정확한 `config_access` 프로필이 추가로 필요하다(아래 참조). |
| compose-review | `before, after`: 정규화된 전체 effective Compose JSON(고정 프로젝트/DB/backend/frontend; 기존 secret 및 named volume 유지); `startup`: 아래 동일. 타 서비스, 이미지, 볼륨 옵션, secret, 네트워크 및 다른 DB 설정 변경은 HOLD. 이 구조 검사는 실제 Compose 버전/정규화·mount 옵션과 Docker identity 검사를 대체하지 않는다. |
| startup | `argv`는 기존 기본 ["postgres"], `image_id`는 기존 postgres 이미지 ID, `data_directory, config_file, hba_file`은 기존 PGDATA 내부 정확한 경로, `config_sha256, auto_conf_sha256`은 검토된 원본 두 파일의 해시. 비기본 시작 명령/경로는 도구를 확장 검토하기 전 HOLD. |
| candidate-bundle | `receipt`: F5G-R3 출력 문자열, `mounts`: mount-review 객체, `config`: config-review 객체, `startup`: 위 시작 계약. 이력 해시 + 전체 입력 해시 + 각 후보 artifact SHA-256을 결합한다. 승인/신뢰파일/검사 영수증은 만들지 않는다. |
| probe-review | `proof`: 실제 독립 검사 영수증, `review`: cluster/db_cid/probe_challenge, `generation,hba,tls,loaded,now,transition_start`(전환 검사 아니면 null). 공급된 시간과 세대의 구조 검증만 수행한다. 실제 root 소유 provenance, 새 접속과 현재 시간·세대는 현장 필요. |
| recovery-review | `candidate`: config-review 객체, `observed_hba, observed_tls, acl, pending`: 실측 자료. Pending이면 후보/관측값이 없어도 기존 Pending 대조만 지시한다. 나머지는 검토한 조합만 분류한다. |

후보 번들의 `bootstrap/` 파일은 SSL OFF와 정확한 기존 HBA를 유지한다. 외부
postgresql.conf 래퍼가 원본 PGDATA의 postgresql.conf를 **읽어 포함**하고 data_directory를
기존 PGDATA로 고정하며 hba_file 및 전용 TLS fragment를 참조한다. PGDATA 자체에는
어떤 쓰기도 하지 않는다. postgresql.auto.conf, 실제 include·파일 우선순위·설정 세대·UID
호환성은 복원 대상 리허설과 실제 로딩 검증을 통과해야 한다. 그렇지 않으면 HOLD.
`transition/`은 F5F bootstrap/기존 tx.Plan을 사용한 정확한 HBA 5규칙 추가 및 TLS 1.2+
후보, `rollback/`은 원본 HBA/TLS와 바이트 대조되는 원복 후보이다.
Compose 후보의 socket bind만 RW이고 설정/인증서 bind는 RO, rprivate, create_host_path=false.
기존 서비스를 그대로 유지하고 DB에만 command 및 pull_policy: never, 3 bind를 추가하는
**검토 재료**이다. 분리된 실제 복원 리허설과 전체 effective Compose 검사 전에는 사용 금지.
후보 번들 자체는 설치/적용 권한이 아니며 단독 Compose 파일이 아니다.

## 후속 최소 적용 계획 (각 작업은 별도 승인 범위)

다음 3개 승인 단위로 통합하고, 내부 안전 의존관계는 plan 출력 7단계로 관리한다.
이 개발로는 어느 실행도 수행하지 않는다.

| 승인 단위 | 내부 단계 | 항목 및 적용 직전 통과 조건 |
| --- | --- | --- |
| 준비·복원 검증 | HOST_STAGE → RESTORE_GATE → CONFIG_STAGE | 전용 venv 1 + MD06 Projection 1 + 소켓 부모/관리 설정/인증서 9 GAP, 환경/Projection/복원 3 UNTESTED. 기존 정기 백업 checksum과 최신성 및 별도 대상 restore/failover를 검증하고 원본 launch/config hash를 확보한다. |
| DB 준비 매핑·독립 검사 | DB_MAPPING → INDEPENDENT_REVIEW | 3 bind, socket, HBA/TLS 경로 6 GAP + 신뢰·증적·독립 검사 6 GAP. 동일 PGDATA·클러스터, 실제 UID/키/설정 세대와 실제 backend/MD06/backup의 신규 연결 및 독립 영수증 3 UNTESTED. |
| ACL·TLS 전환 | ACL_TLS_TRANSITION | 1 GAP + ACL 설치·원복·reload 1 UNTESTED. 별도 전환 승인과 원복 조건 검증 후에만 기존 tx.transition 사용. Writer NOLOGIN 유지. |

이후 실제 MD08 운영 1회는 준비 작업과 분리된 ONE_WINDOW_ADMISSION 단계다.
승인 결합, Writer/오류 원본 접속 2 UNTESTED는 기존 F5D 제약대로 확인하며
이번 승인 또는 위 3개 준비 승인으로 실행되지 않는다.

### 현장 실행 경계 및 적용/원복 순서

1. **준비·복원:** 현재 운영 Git, 이미지/CID와 volume origin, backup 및 Pending 보존,
   MD06 서비스/수집 및 backup timer 여유 600초를 새로 확인한다. 전용
   `~/.local/share/folio-sentry/f5d-venv`에 검토된 hash-locked wheelhouse와 최소 의존성
   (Python ≥3.12, psycopg 3.2+, SQLAlchemy 2.0+)를 설치할 계획을 검토한다. 기존
   `publish_md06_ro_projection` 경로로 실제 연결된 관측 generation/ops-link를 게시한다.
   빈 projection, 시스템 Python 의존성, PG 환경변수, 별도 자격 복제는 금지.
   공용 안전 lock(`md08c4b-launcher.lock`), MD06 lock, private tmpfs/O_TMPFILE은
   실제 준비 승인 하에서 검증한다. 자동 실행 타이머 변경은 금지.
2. 전용 `/run/folio-sentry/pg-admin`(ramza 소유 0700) 하위 socket만 공유한다.
   관리 `~/.config/folio-sentry/pg-managed`는 동일 UID에서 기존 0700/0600 정책을 유지한다.
   F5I 실측 UID 분리(1000/70)는 아래 F5I-R1의 명시적 named-user POSIX ACL 계약으로만
   허용 후보가 된다. 미검토 UID 불일치, 0644/0777, 일반 그룹 권한 부여, PGDATA chown,
   PostgreSQL UID 변경은 모두 금지한다. Host UID 실제 매핑, 부모 traverse, 소켓 login 및 root 전용
   `/run/folio-sentry` 신뢰 경로는 현장 검증한다.
3. `/run/folio-sentry/pg-certs`는 DB RO. `md08-db.internal` SAN의 공개 CA/leaf, 실제
   DB key/leaf 일치, 인증서 체인·유효기간, DB 키 소유권/0600 및 실제 읽기 권한,
   별도 public wrong-CA를 검증한다. 실제 인증서 신규 발급은 별도 승인 사항이다.
   키 bytes를 출력·호스트 임시 경로 복사하지 않는다.
4. 별도 복원 대상에서 원래 시작 명령/설정과 후보 래퍼가 동일한 데이터·클러스터를
   사용하는지 확인한다. 실제 DB-only 매핑은 **별도 승인**, 기존 이미지와 named volume
   고정, 풀/빌드 금지, 다른 서비스와 네트워크/secret 불변, PGDATA/원본 설정 보존,
   compose down -v 및 prune 금지. 독립 연결 재확인 전 정상으로 판정하지 않는다.
   다음 600초 안전 여유, DB health 및 예정 실행의 시간 예산이 불확실하면 중단.
   재생성 후 새로운 DB CID를 별도 검토에 결합한다. 실제 관리자 소켓 cluster id 및
   로딩된 HBA/TLS 파일·세대, key/UID와 기존 평문 세션 2개의 영향을 재확인한다.
   원복은 검토된 원래 DB command/설정·매핑(동일 image/volume)에 한정하고
   원본 reload 및 세 서비스 새 연결 확인 후에만 종결한다.
5. `/etc/folio-sentry/f5d-review.sha256` root 신뢰 anchor, ramza 0700
   `~/.config/folio-sentry/f5d`의 검토 review/evidence, CA/leaf/wrong-CA 자료,
   root 소유 `/run/folio-sentry/<review SHA>.probe`를 구분한다. 실제 독립 검사기는
   자신의 서비스 접속 경로에서 backend, MD06, backup 새 read-only 세션을 만들고
   관리자와 같은 cluster/PID/시각/주소/세대 대조 후 `independent_checks`로 연결한다.
   새 연결 receipt는 reload/전환 시작 이후 및 5초 이내, 실행 사전은 600초 이내다.
   실제 receipt 발행 및 운영 계정 연결은 현장 승인 후이며 이 도구는 검사 결과를 생성하지
   않는다. owner.json·승인 매핑은 실제 1회 실행 단계 이전에 발행하지 않는다.
6. ACL·TLS·HBA의 기존 `transition_precheck`와 `transition` 및
   `rollback_config_only`를 사용한다. 소비 이전 exact pair 및 PREFLIGHT/REVOKE_GUARD,
   동일 cluster/ACL catalog, 안전창과 잠금·MD06 우선권, 파일 CAS 조건을 재검사한다.
   ACL 설치 후 Writer는 NOLOGIN; 실제 송신 IP와 DB가 본 주소 일치, 다른 사설 주소 및
   wrong-CA는 별도 Writer 검사에서 확인한다. 기존
   `ops.ENABLED`, `tx.TRANSITION_ENABLED`, live HTTPS hard gate를 변경하지 않는다.
7. 복구는 Pending/기존 승인 기록부터. 기존 exact scope와 자격 회수·relay 정리 및
   DB 대조 외 임의 수정 금지. ACL 설치 확인 + 후보 설정 쌍만 전체 원복 검토,
   PREFLIGHT 및 알려진 부분 쌍만 config-only 원복 검토, 원본 쌍도 reload/new connection
   확인 전 종결 금지. 미상 조합 HOLD, 재승인 전 재시도 없음. 새 승인/토큰·요청 한도,
   MD06 우선권, 600초 guard 및 90초 공통 worker/relay deadline 기존 계약 유지.

## 회귀 범위

    python3 -B -m unittest discover -s backend/tests -p 'test_md08f5*.py'
    bash -n scripts/md08f5h-plan.sh

F5H 신규 집중 회귀는 기존 159개와 함께 실행한다. 기존 185개는 역사 PASS로 유지한다.
합성 메타데이터/설정/영수증만 사용하고 DB/Docker/인증서 발급 또는 실제 격리 재실행
없음. 전체 Hosted CI와 현장 기능은 이 로컬 결과와 별도다.

## F5H-R1 최종 입력 안전조건 보완

기준 PR #110 HEAD `da2fcf000fb07b0501caec84ab67cb5fbe44f345`의 Hosted CI 8/8
PASS 및 기존 185개 역사 PASS, 218개 집중 PASS, F5G-R3 원본 SHA-256과 모든 HOLD를
보존한다. D01~D03 모두 오프라인 합성 재현 및 회귀 범위다.

- D01: 공통 `tx.hba_rows`에서 PostgreSQL의 실제 행 연속 문법과 Python 행/공백
  처리 차이를 차단한다. 주석 포함 행 끝의 backslash(뒤 공백 포함), 단독 CR,
  비표준 제어문자/구분자는 HOLD. LF/CRLF, SP/TAB 및 정상 주석은 검토된
  원본 바이트를 그대로 보존한다. `Plan.candidate`와 `prep.bootstrap`은 동일한
  구문 경계를 공유하며 bootstrap의 정확한 기존 7규칙 검사를 유지한다.
  임의 정규화, 원본 수정 또는 실제 loaded HBA 검사를 대체하지 않는다.
- D02: JSON NaN/Infinity 리터럴뿐 아니라 정상 JSON 숫자 문법이더라도
  `1e309`처럼 float 변환 시 비유한 값이 되는 입력을 중첩 필드까지 거부한다.
  canonical hash 및 CLI 결과 직렬화도 allow_nan=False로 제한한다.
  정상 유한 지수 숫자는 유지한다.
- D03: 변경 전 DB password secret bind는 RW=false, Mode 생략/빈 문자열/ro만
  허용한다. RW=false인데 Mode=rw이거나 복합·미정의 Mode이면
  동일한 before/after라도 HOLD. 기존과 후보의 정확한 delta 검사, PGDATA,
  local volume driver/옵션, 관리 bind의 RO/RW 제약은 유지한다.

기존 218개 + 신규 24개 = **242개 집중 회귀 PASS**. 실제 F5G-R3 제공 출력
SHA-256 및 24 GAP/9 UNTESTED/HOLD 분류 재검증 PASS. 신규 검사는 운영 DB 및
Docker, KIS, 인증서 발급, 자격·승인 발급/소비, 격리 재실행을 하지 않는다.
운영 진입 HOLD, 적용 모드 없음, 기존 600초·MD06 우선권 및 승인/활성화 차단 유지.

### F5I-R1 — 실측 UID 분리(1000/70) 계약

F5I 읽기 전용 인수(2026-12-23 09:39 KST): 운영/증적 불변, 기존 PGDATA/mountinfo,
타이머 600초 및 최종 7개 guard PASS. PostgreSQL container UID/host-mapped UID 70,
ramza UID 1000; 기존 `CONFIG_UID_MAPPING=HOLD_UID_MISMATCH`. 기존 185/242
PASS 및 24 GAP/9 UNTESTED와 F5I 18 metadata GAP는 *이력*으로 유지한다.

- 관리 디렉터리와 정확히 세 파일(`pg_hba.conf`, `md08-tls.conf`, 외부
  `postgresql.conf` 래퍼)에만 검토된 POSIX access ACL을 사용한다.
  사용자 1000 소유, 디렉터리 user::rwx/user:70:r-x/group::---/mask::r-x/other::---,
  파일 user::rw-/user:70:r--/group::---/mask::r--/other::---.
  표면 mode 0750/0640은 ACL mask의 표현이며 **owning group에 권한을 주지 않는다**.
  기본 ACL, 다른 named user/group, write/execute 권한 확대, symlink/hardlink,
  모호한 UID namespace 또는 ACL 미지원은 HOLD. DB에는 기존 RO bind만 허용.
- config-review 입력에 기존 host_uid/db_host_uid와 함께
  `"config_access":{"schema":"MD08_F5I_CONFIG_ACCESS_V1","host_uid":1000,"db_host_uid":70}`
  를 명시한다. 기존 같은-UID 입력은 그대로 지원하고, 프로필 없는 UID 불일치는 계속 HOLD.
  실제 root 신뢰 anchor가 pin하는 전체 review의 최상위 `config_access`에는 위 3개
  필드만 사용한다(오프라인 설명 객체 전체를 복사하지 않는다).
- 별도 승인된 최초 비운영 준비에서만 빈 신규 0700 디렉터리 및 새 0600 파일 inode를
  생성한 후 `ConfigAccess.publish_new_directory` / `publish_new_file`로 정확한 ACL을
  설치·재확인한다. 기존 파일/디렉터리에 일괄 ACL 설정, chown, chmod, sudo 실행하지
  않는다. 이 PR은 초기 준비 실행 CLI를 제공하지 않는다. 실제 filesystem의 ACL 지원,
  PostgreSQL 프로세스의 읽기 및 부모 경로 traverse, 소켓 연결은 별도 인수한다.
- 기존 transition/rollback 경로는 root-pinned 프로필, 실제 postmaster PID/시작 세대,
  host/container UID/GID map, DB 이미지/CID, mountinfo/PGDATA와 RO bind, 세 파일의
  정확한 ACL 및 래퍼 bytes를 승인 소비 전과 개별 교체/원복/reload 직전에 확인한다.
  기존 600초/MD06 priority/lock/ACL preflight/독립 세대 영수증를 유지한다.
  새 inode만 0600으로 생성, bytes를 작성한 뒤 exact ACL + fsync, 원본/후보 inode와
  내용 CAS, dirfd 상대 rename + directory fsync + readback을 수행한다.
  외부 PGDATA 설정은 쓰지 않는다. 두 파일 사이 실패는 자동 복구·재시도하지 않고
  기존 검토된 config-only rollback 경로로만 처리한다.
- 개인키/비밀번호/운영 승인·실패 저널·증적에는 위 ACL을 절대 사용하지 않는다.
  정방향/실행 준비 시 PostgreSQL 계정으로 key metadata(동일 DB UID, 정규 파일,
  0600, 링크 1)만 확인하고 키를 열거나 발급하지 않는다. 독립 복구는 키 장애 때문에
  막히지 않도록 원복에서는 키 검증을 요구하지 않는다.
- 별도 실제 준비·복원·DB mapping/인증서 검증 전까지 준비/운영 진입 HOLD.
  로컬 single-UID sandbox에서는 ACL system call을 합성해 실패/경합/왕복을 검사하며,
  Hosted Linux의 별도 kernel ACL 시험에서 실제 xattr round-trip을 요구한다.
  kernel ACL PASS도 MiniPC의 actual PostgreSQL read access 증명은 아니다.

### F5I-R1-R1 — 승인 소비 직전 설정 및 DB 시작 세대 결합

- PR #111의 F5D-R2 185건, F5I-R1 집중 280건 및 Hosted CI 1,725건 PASS와
  기존 PASS/HOLD 기록은 이전 HEAD `2eded572c1a7b64350086f89a62e34b1dd5f3eb4`의
  증적으로 유지한다. 신규 회귀 결과는 별도 기록이며 기존 HOLD를 해제하지 않는다.
- D01: exact ACL에서 끝나지 않고 관리 디렉터리/파일 inode 관측, HBA·TLS 원본 bytes,
  고정 래퍼와 임시 파일 집합을 두 차례 대조한다. 승인 소비 직전 최종 관측을
  초기 관측과 비교하고, 같은 DB advisory transaction 안에서 호스트 설정 쌍,
  PostgreSQL 매핑 bytes 및 install/rollback/config-only ACL 전제조건을 재검사한다.
  불일치하면 승인 기록을 생성하지 않는다.
- D02: CID/이미지, Docker PID/StartedAt, 호스트 process start, 실제 host/container
  UID/GID 및 namespace map을 불변 관측으로 결합한다. 느린 ACL·key metadata·mount
  검사 뒤에도 시작 세대를 재확인하며, maintenance 전 구간에서 같은 DB 세대와
  mount/access 결합을 유지한다. 관리 소켓 SQL의 cluster와
  `pg_postmaster_start_time()`도 동일하게 pin한다. ACL SQL 및 reload는 실제 변경
  connection에서 다시 확인하며 파일 교체, reload 완료, 독립 접속 영수증 전후의
  세대 변경은 HOLD다. 같은 CID의 재시작도 새로운 검토가 필요하다.
- 기존 lock/CAS/600초 guard 및 PGDATA 보호를 그대로 사용하며, 독립 복구 시
  키 metadata 검사 예외도 그대로 유지한다. 검사는 신뢰된 호스트와 협조적 lock
  계약의 순차적 fail-closed 경계이며 임의 root/daemon 변경에 대한 원자성을
  보장하지 않는다. MiniPC 실측·DB 적용·인증서 발급·운영 승인·MD08 활성화는
  별도 승인 전까지 금지/미검증이다.
