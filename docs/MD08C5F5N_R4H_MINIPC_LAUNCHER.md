# MD08C5-F5N-R4-H — MiniPC 격리 PG17 3시나리오 준비 launcher (Draft / HOLD)

기준 main `1281d1484024dd8b324ebe2c478b29e3a0d594cf` (PR #114). 운영 Git `b7cc604858cf3bbff35167f1a553be01a1399e83` 및 `/home/ramza/folio-sentry` 는 읽기 전용으로만 관측한다.

이 문서는 **준비 코드**다. Cloud/CI는 실제 PG17, Docker, KIS, 토큰, 운영 승인을 실행하지 않는다. 실제 MiniPC 실행 PASS를 주장하지 않는다.

## 범위

- 단일 PuTTY launcher: `backend/scripts/md08f5n_r4h_minipc_launcher.py`
- 기본 동작은 읽기 전용 preflight
- `--confirm F5N_R4H_MINIPC_ISOLATED_PREPARE_AND_EXECUTE` 일 때만 준비+실행을 시도
- MiniPC root에서 provision blocker가 없으면 격리 namespace에서 tmpfs overlay, loopback runner, private peer netns, UID 70 PG17 전용 소켓을 실제로 준비한다
- 기존 고정 엔진 `run_validation` / `parent_run` / MD06 refresh / ACL·TLS·HBA / Monitor·Witness / independent archive 를 그대로 사용
- 독립 입력함 `evidence/f5n-r4h-independent-inputs` 가 없으면 엔진을 호출하지 않고 HOLD
- merged 4 gate (`LAB_EXECUTION_READY`, `LIVE_ENABLED`, `ENABLED`, `TRANSITION_ENABLED`) 는 OFF 유지
- 신규 host 쓰기는 `/home/ramza/.foliosentry-archive/tools` 및 `/home/ramza/.foliosentry-archive/evidence` 만 허용

재사용 pin (재실행·재측정 아님):

- 후보 venv tree `38c386f68923f01e5361595fa2b91cee76ea6aa5d0eaec99cb9003e901134009`
- R4F-R2 journal `eb1d0c72d83f1c21d9e284116265f246c51d327e356dcef0c58d52b9c473c4be`
- 600초 timer margin, R7 25/25/5/전체 60초

## MiniPC 실행 (ChatGPT 검토 후 사용자만)

읽기 전용:

운영 Git `/home/ramza/folio-sentry` 는 `--repo` 로 쓰지 않는다. 검토된 소스 복사본을 archive 아래에 둔다.

```bash
python3 -I -B /home/ramza/.foliosentry-archive/tools/md08f5n_r4h_minipc_launcher.py \
  --preflight-only --repo /home/ramza/.foliosentry-archive/tools/reviewed-src
```

검토 후 준비+실행 시도 (root, host `ramzaminiserver`):

```bash
sudo python3 -I -B /home/ramza/.foliosentry-archive/tools/md08f5n_r4h_minipc_launcher.py \
  --repo /home/ramza/.foliosentry-archive/tools/reviewed-src \
  --confirm F5N_R4H_MINIPC_ISOLATED_PREPARE_AND_EXECUTE
```

실패/불확정 시 정지하고 소유 lab 자원만 정리한다. 자동 재시도 없음. 독립 archive/closure pin 없이 다음 시나리오로 넘어가지 않는다.

## 남은 HOLD / merged 충돌

launcher는 아래를 관측하지 못하면 실행을 시작하지 않는다. 신뢰 원본을 임의 생성하지 않는다.

| 코드 | 파일/제약 |
|---|---|
| `R4H_NOT_MINIPC_HOST` | host `ramzaminiserver` 아님 |
| `R4H_ENGINE_PATH_ALREADY_PRESENT` | merged 경로 `/var/lib/folio-sentry/f5n-r4g-validation`, `/opt/folio-sentry/f5n-r4g-validation`, `/etc/folio-sentry/f5n-r4g-validation.sha256`, `/run/f5n-r4g-validation` 가 이미 있으면 변경하지 않음 |
| archive prefix vs merged paths | `md08_f5n_r4g_validation.py` ROOT/RUNTIME/ANCHOR/SOCKET 는 archive 밖. host 쓰기는 archive만, 격리 mount bind만 허용 |
| `/home/ramza` FORBIDDEN | `md08_f5n_r4g_validation.py` `FORBIDDEN` 에 `/home/ramza` 포함. 격리 mnt ns에서 숨겨야 함 |
| `R4H_PG17_BINARIES_MISSING` | Docker pull/build 금지. host PG17 `postgres`/`initdb`/`psql` 필요 |
| `R4H_CATALOG_BASELINE_ROWS` | `md08_f5n_r4g_checker.py` baseline `len(rows)==189`. fresh initdb는 HOLD |
| `R4H_INSTALLED_CATALOG_PIN_MISSING` | installed catalog pin 독립 원본 없음 |
| `R4H_CANDIDATE_VENV_PIN_UNVERIFIED` | 기존 후보 venv tree pin 재확인 전 HOLD |
| `R4H_INDEPENDENT_INPUTS_MISSING` | `evidence/f5n-r4h-independent-inputs` 독립 원본 없음. launcher가 review/launch/owner/peer/HBA/TLS/catalog schema를 만들지 않음 |
| `R4H_INDEPENDENT_PROVISION_INCOMPLETE` | 격리 관측 후에도 189행 catalog·pin·review가 부족하면 엔진 호출 전 HOLD |
| `R4H_INDEPENDENT_CLOSURE_NOT_PREISSUED` | 다음 시나리오 전에 `reviewed-closure-*` 가 독립 발행되어야 함 (`md08_f5n_r4g_archive.py`, `md08_f5n_r4g_validation.py` `_prior_complete`) |
| `R4H_TIMER_MARGIN` | 실제 `systemctl --user` 관측 후 600초 미만이면 HOLD |
| `R4H_R2_JOURNAL_*` | R2 journal pin 재읽기 실패 시 HOLD |
| `R4H_MD06_*` | live MD06 6원본 독립 재읽기 실패 시 HOLD |

`LAB_EXECUTION_READY=False` 인 merged 코드에서는 `run_validation` 이 `R4G_VALIDATION_CONCRETE_PATH_NOT_READY` 로 닫힌다. lab 전용 immutable 복사본에서만, 독립 관측이 모두 끝난 뒤 gate를 켤 수 있다. 이 Draft는 그 복사본을 운영 경로에 설치하지 않는다.
