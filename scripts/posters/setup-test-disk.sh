#!/bin/bash
# Run interactively as root on Beelink TEST only.
set -euo pipefail
set +x
umask 077
unit=reminderbot-mirror@test.service
state=/var/lib/reminderbot-posters-test/release.json
if [[ $EUID != 0 || $(hostname -s) != BeelinkT6 || $(systemctl show "$unit" -p User --value) != reminderbot-test ]]; then
    echo "Требуется sudo на BeelinkT6 для службы TEST." >&2
    exit 1
fi
python3 - "$state" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
if p.exists() and json.loads(p.read_bytes())["config"]["paused"] is not True:
    sys.exit("Приостановите выпуск в Афише TEST и сохраните настройки перед подключением Диска.")
PY
dir=/etc/reminderbot-posters-test
drop=/etc/systemd/system/$unit.d
file=$dir/yandex.cred
conf=$drop/80-yandex-test.conf
exec 9>/run/lock/reminderbot-test-yandex.lock
flock -n 9 || exit 1
if [[ -e $file || -e $conf || -L $file || -L $conf ]]; then
    echo "Настройка TEST уже существует. Замена отключена." >&2
    exit 1
fi
install -d -m 0700 "$dir"
mkdir -p "$drop"
tmp=$(mktemp -d "$dir/setup.XXXXXX")
rollback=0
cleanup() {
    # The SSH terminal can disappear while systemd restarts the unit.
    set +e
    if (( rollback )); then
        echo "Не удалось подключить Диск. Возвращаю прежнюю конфигурацию TEST." >&2
        rm -f "$conf" "$file"
        systemctl daemon-reload && systemctl restart "$unit" || echo "Проверьте службу TEST вручную." >&2
    fi
    rm -f "$tmp/token" "$tmp/dropin"
    rmdir "$tmp"
}
trap cleanup EXIT
read -r -s -p "OAuth-токен отдельного тестового Диска без префикса OAuth: " secret </dev/tty
echo
[[ -n $secret && $secret != *[[:space:]]* ]] || { echo "Пустой токен или пробелы" >&2; exit 1; }
printf '%s' "$secret" | systemd-creds encrypt --name=yandex --with-key=host - "$tmp/token"
unset secret
printf '[Service]\nLoadCredentialEncrypted=yandex:%s\n' "$file" > "$tmp/dropin"
rollback=1
install -m 0600 "$tmp/token" "$file"
install -m 0644 "$tmp/dropin" "$conf"
systemctl daemon-reload
systemctl restart "$unit"
systemctl is-active "$unit"
test -s "/run/credentials/$unit/yandex"
rollback=0
echo "Служба TEST получила данные Диска. Проверьте выгрузку в /TEST/ через Афишу."
