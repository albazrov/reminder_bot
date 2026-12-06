#!/usr/bin/env bash
set -euo pipefail
umask 077

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
host=${1:-}
mode=${2:-}
case "$host" in
    raspberry) target=/mnt/external_data/reminder_bot/test; shm=/dev/shm/reminder_bot/test ;;
    debian) target=/srv/reminder_bot/test; shm=/run/reminderbot-test ;;
    *) echo 'Использование: deploy_test.sh raspberry|debian check|prepare|install|confirm [SHA]' >&2; exit 2 ;;
esac
export SHM_DIR="$shm"
state="$(dirname -- "$target")/.test-deploy"
python=/usr/bin/python3
if [[ $EUID -eq 0 ]]; then
    echo 'Запустите скрипт от пользователя бота.' >&2
    exit 2
fi
if [[ "$mode" == check ]]; then
    exec "$python" "$here/test_release.py"
fi
mkdir -p -- "$state"
exec 9>"$state/step.lock"
flock -x 9

require_clear() {
    if [[ -e "$state/pending" ]]; then
        echo "Предыдущий деплой требует проверки. Состояние: $state/pending" >&2
        exit 1
    fi
}

stopped() {
    if [[ "$host" == debian ]]; then
        [[ $(systemctl show reminderbot-test.service -p ActiveState --value) == inactive &&
           $(systemctl show reminderbot-test.service -p MainPID --value) == 0 ]]
    else
        ! (cd "$target" && ./manage.sh status >/dev/null 2>&1) &&
            [[ ! -e "$shm/reminder_bot_bot.pid" ]]
    fi
}

if [[ "$mode" == prepare ]]; then
    require_clear
    sha=$("$python" "$here/test_release.py")
    [[ -n "$sha" ]] || exit 0
    if [[ -f "$state/installed" && $(<"$state/installed") == "$sha" ]]; then
        exit 0
    fi
    release="$state/$sha"
    if [[ ! -f "$release/prepared" ]]; then
        [[ ! -e "$release" ]] || {
            echo "Незавершённая подготовка в $release." >&2
            exit 1
        }
        mkdir -- "$release"
        trap 'rm -rf -- "$release"' EXIT
        mkdir "$release/source"
        git init -q --bare "$release/repository" >&2
        git -C "$release/repository" fetch -q --depth=1 https://github.com/albazrov/reminder_bot.git "$sha" >&2
        [[ $(git -C "$release/repository" rev-parse FETCH_HEAD) == "$sha" ]]
        git -C "$release/repository" archive "$sha" | tar -xf - -C "$release/source"
        "$python" -m venv "$release/venv"
        "$release/venv/bin/python" -m pip --disable-pip-version-check install -r "$release/source/requirements.txt" >&2
        "$release/venv/bin/python" -m pip check >&2
        touch "$release/prepared"
        trap - EXIT
    fi
    printf '%s\n' "$sha"
    exit 0
fi

sha=${3:-}
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo 'Требуется полный SHA.' >&2; exit 2; }
release="$state/$sha"
if [[ "$mode" == confirm ]]; then
    [[ -f "$state/pending" && $(head -n 1 "$state/pending") == "$sha" ]]
    (cd "$target" && ./manage.sh status)
    printf '%s\n' "$sha" > "$state/installed.tmp"
    mv -T -- "$state/installed.tmp" "$state/installed"
    rm -- "$state/pending"
    exit 0
fi
[[ "$mode" == install ]] || exit 2
require_clear
[[ -f "$release/prepared" ]]
"$python" "$here/test_release.py" --expected "$sha" >/dev/null
stopped || { echo 'Сначала штатно остановите test.' >&2; exit 1; }

# Одинаковые исключения при сохранении старого кода и установке нового.
filters=(
    --exclude='/.git' --exclude='/.env' --exclude='/.env.*'
    --exclude='/credentials.env' --exclude='/reminder_bot_credentials.env'
    --exclude='/templates.json' --exclude='/reminder_bot_templates.json'
    --exclude='/schedule_config.json' --exclude='/reminder_bot_schedule_config.json'
    --exclude='/webapp_config.json' --exclude='/reminder_bot_webapp_config.json'
    --exclude='/.runtime' --exclude='/logs_backup' --exclude='/reminder_bot_logs_backup'
    --exclude='/venv' --exclude='/.venv' --exclude='__pycache__' --exclude='*.log'
)
# Pin the same database used by the running instance, even for custom paths.
database=$(
    cd -- "$target"
    ./venv/bin/python - <<'PYCODE'
from os.path import abspath
from pathlib import Path

from bot.config import service_registry_path

configured = service_registry_path()
path = Path(abspath(configured))
if configured.resolve(strict=True) != path or not path.is_file() or "\n" in str(path):
    raise SystemExit("Путь к SQLite должен указывать на обычный файл без ссылок")
print(path)
PYCODE
)
if [[ "$database" == "$target/"* ]]; then
    relative=${database#"$target/"}
    if [[ "$relative" == *[\*\?\[\\]* ]]; then
        echo 'Путь к SQLite содержит управляющие символы rsync.' >&2
        exit 1
    fi
    for suffix in '' -wal -shm -journal; do
        filters+=("--exclude=/$relative$suffix")
    done
fi
rollback=$(mktemp -d "$state/rollback.XXXXXX")
mkdir "$rollback/source"
rsync -a "${filters[@]}" -- "$target/" "$rollback/source/"
(
    cd -- "$target"
    ./venv/bin/python - "$database" "$rollback/database.sqlite3" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

path = Path(sys.argv[1])
with (
    closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source,
    closing(sqlite3.connect(sys.argv[2])) as copy,
):
    source.backup(copy)
    if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("Резервная SQLite не прошла проверку")
PY
)
printf '%s\n%s\n' "$sha" "$rollback" > "$state/pending"
touch "$state/installing"
rsync -a --checksum --delete "${filters[@]}" -- "$release/source/" "$target/"
mv -T -- "$target/venv" "$rollback/venv"
ln -s -- "$release/venv" "$target/venv"
rm -- "$state/installing"
printf 'Установлен код %s. Копия для отката: %s\n' "$sha" "$rollback"
