#!/usr/bin/env bash
set -euo pipefail
umask 077

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
host=${1:-}
mode=${2:-}
branch=test
environment=test
case "$host" in
    raspberry) target=/mnt/external_data/reminder_bot/test; shm=/dev/shm/reminder_bot/test ;;
    debian) target=/srv/reminder_bot/test; shm=/run/reminderbot-test ;;
    debian-prod)
        target=/srv/reminderbot-production/prod
        shm=/srv/reminderbot-production/state
        branch=main
        environment=prod
        ;;
    *) echo 'Использование: deploy_test.sh raspberry|debian|debian-prod check|prepare|install|confirm [SHA]' >&2; exit 2 ;;
esac
export SHM_DIR="$shm"
state="$(dirname -- "$target")/.test-deploy"
if [[ $host == debian-prod ]]; then state=/var/lib/reminderbot-prod/.prod-deploy; fi
python=/usr/bin/python3
if [[ $EUID -eq 0 ]]; then
    echo 'Запустите скрипт от пользователя бота.' >&2
    exit 2
fi
if [[ "$mode" == check ]]; then
    exec "$python" "$here/test_release.py" --branch "$branch"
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
    if [[ "$host" != raspberry ]]; then
        [[ $(systemctl show "reminderbot-$environment.service" -p ActiveState --value) == inactive &&
           $(systemctl show "reminderbot-$environment.service" -p MainPID --value) == 0 ]]
    else
        ! (cd "$target" && ./manage.sh status >/dev/null 2>&1) &&
            [[ ! -e "$shm/reminder_bot_bot.pid" ]]
    fi
}

if [[ "$mode" == prepare ]]; then
    require_clear
    sha=$("$python" "$here/test_release.py" --branch "$branch")
    [[ -n "$sha" ]] || exit 0
    if [[ $host != debian-prod && -f "$state/installed" && $(<"$state/installed") == "$sha" ]]; then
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
    if [[ $host != debian-prod ]]; then
        printf '%s\n' "$sha" > "$state/installed.tmp"
        mv -T -- "$state/installed.tmp" "$state/installed"
        rm -- "$state/pending"
    fi
    exit 0
fi
if [[ "$mode" == finish && "$host" == debian-prod ]]; then
    [[ $(head -n 1 "$state/pending") == "$sha" ]]
    [[ $(< /srv/reminderbot-production/release/installed) == "$sha" ]]
    rm -- "$state/pending"
    exit 0
fi
[[ "$mode" == install ]] || exit 2
require_clear
[[ -f "$release/prepared" ]]
"$python" "$here/test_release.py" --branch "$branch" --expected "$sha" >/dev/null
stopped || { echo 'Сначала штатно остановите test.' >&2; exit 1; }

# Match the interpreter fallbacks of the already deployed manage.sh.
bot_python=$python
for candidate in "$target/venv/bin/python3" "$target/.venv/bin/python3" \
    /home/pi/.venv/bin/python3 "$HOME/.venv/bin/python3"; do
    if [[ -x "$candidate" ]]; then
        bot_python=$candidate
        break
    fi
done

if [[ "$host" == raspberry ]]; then
    mkdir -p -- "$shm"
    [[ ! -L "$shm" && $(stat -c '%u:%a' "$shm") == "$EUID:700" ]]
    instance_lock="$shm/reminder_bot_instance.lock"
    [[ ! -L "$instance_lock" ]]
    if [[ -e "$instance_lock" ]]; then
        [[ -f "$instance_lock" && $(stat -c '%u:%a:%h' "$instance_lock") == "$EUID:600:1" ]]
    fi
    exec 8>>"$instance_lock"
    flock -n 8 || { echo 'Экземпляр test удерживает блокировку.' >&2; exit 1; }
    # manage.sh status returns failure for legacy processes without a PID file.
    (
        cd -- "$target"
        "$bot_python" - "$target" "$shm" <<'PY'
import sys
from pathlib import Path

from bot.backup import assert_bot_stopped

assert_bot_stopped(Path(sys.argv[1]), Path(sys.argv[2]))
PY
    )
fi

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
if [[ $host == debian-prod ]]; then
    filters+=(--exclude='/reminder_bot_services.json')
fi
# Pin the same database used by the running instance, even for custom paths.
database=$(
    cd -- "$target"
    "$bot_python" - <<'PYCODE'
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
exclude_runtime_path() {
    local path=$1 relative suffix
    shift
    [[ -n "$path" ]] || return 0
    if [[ "$path" == "$target/venv" || "$path" == "$target/venv/"* ]]; then
        echo 'Перенесите каталог данных за пределы заменяемого venv.' >&2
        exit 1
    fi
    if [[ "$path" == "$target" ]]; then
        echo 'Каталог данных совпадает с каталогом релиза.' >&2
        exit 1
    fi
    [[ "$path" == "$target/"* ]] || return 0
    relative=${path#"$target/"}
    if [[ "$relative" == *[\*\?\[\\]* || "$relative" == *$'\n'* ]]; then
        echo 'Путь к данным содержит управляющие символы rsync.' >&2
        exit 1
    fi
    for suffix in "$@"; do
        filters+=("--exclude=/$relative$suffix")
    done
}
exclude_runtime_path "$database" '' -wal -shm -journal

# Read the new release's backup setting against the live configuration.
# Protect both an in-tree link and its referent inside the checkout.
backup_paths=$(
    cd -- "$release/source"
    "$release/venv/bin/python" - "$target" <<'PYCODE'
import sys
from pathlib import Path

from bot import config

config.PROJECT_DIR = Path(sys.argv[1])
directory = config.backup_directory()
if directory is not None:
    snapshots = directory / config.PROJECT_DIR.name
    if snapshots.resolve() == config.PROJECT_DIR.resolve():
        raise SystemExit("Каталог снимков совпадает с каталогом test")
    for path in dict.fromkeys((directory, directory.resolve(), snapshots, snapshots.resolve())):
        if "\n" in str(path):
            raise SystemExit("Недопустимый путь к каталогу резервных копий")
        if path != config.PROJECT_DIR:
            print(path)
PYCODE
)
while IFS= read -r backup_path; do
    exclude_runtime_path "$backup_path" ''
done <<< "$backup_paths"
rollback=$(mktemp -d "$state/rollback.XXXXXX")
trap 'rm -rf -- "$rollback"' EXIT
mkdir "$rollback/source"
rsync -a "${filters[@]}" -- "$target/" "$rollback/source/"
(
    cd -- "$target"
    "$bot_python" - "$database" "$rollback/database.sqlite3" <<'PY'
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
# The branch can advance while rsync or the SQLite backup is running.
"$python" "$here/test_release.py" --branch "$branch" --expected "$sha" >/dev/null
printf '%s\n%s\n' "$sha" "$rollback" > "$state/pending.tmp"
trap - EXIT
mv -T -- "$state/pending.tmp" "$state/pending"
touch "$state/installing"
rsync -a --checksum --delete "${filters[@]}" -- "$release/source/" "$target/"
if [[ -e "$target/venv" || -L "$target/venv" ]]; then
    mv -T -- "$target/venv" "$rollback/venv"
fi
ln -s -- "$release/venv" "$target/venv"
rm -- "$state/installing"
printf 'Установлен код %s. Копия для отката: %s\n' "$sha" "$rollback"
