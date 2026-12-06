#!/usr/bin/env bash
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
target=/mnt/external_data/reminder_bot/test
export SHM_DIR=/dev/shm/reminder_bot/test
state=/mnt/external_data/reminder_bot/.test-deploy

umask 077
mkdir -p "$state"
exec 9>"$state/refresh.lock"
flock -n 9 || exit 0
sha=$(bash "$here/deploy_test.sh" raspberry prepare)
[[ -n "$sha" ]] || exit 0
cd -- "$target"
# Бот переживает завершение скрипта. Дескриптор блокировки ему не нужен.
./manage.sh stop 9>&-
if ! bash "$here/deploy_test.sh" raspberry install "$sha"; then
    if [[ ! -e "$state/pending" ]]; then
        ./manage.sh start 9>&-
    fi
    exit 1
fi
trap './manage.sh stop 9>&- || true' EXIT
./manage.sh start 9>&-
sleep 15
bash "$here/deploy_test.sh" raspberry confirm "$sha"
trap - EXIT
