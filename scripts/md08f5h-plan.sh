#!/bin/bash
# Offline development/review checkout only; no writes, Docker, DB or network.
set -Eeuo pipefail
umask 077
export LC_ALL=C
HOST="$(/usr/bin/hostname -s)"
if [[ -z "$HOST" || "$HOST" == ramzaminiserver ]]; then
    echo 'F5H_OFFLINE_ONLY' >&2
    exit 1
fi
BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
case "$BASE" in
    /home/ramza/folio-sentry|/home/ramza/folio-sentry/*) echo 'F5H_OPERATING_PATH_REFUSED' >&2; exit 1 ;;
esac
exec /usr/bin/python3 -I -B -c 'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("app.md08_f5h_prepare",run_name="__main__")' "$BASE/backend" "$@"
