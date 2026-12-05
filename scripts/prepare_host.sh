#!/usr/bin/env bash
set -euo pipefail
umask 077

test_dir=${BOT_TEST_DIR:-/mnt/external_data/reminder_bot/test}
prod_dir=${BOT_PROD_DIR:-/home/pi/app/reminder_bot/prod}
shm_base=${BOT_SHM_BASE:-/dev/shm/reminder_bot}
python=${BOT_HOST_PYTHON:-python3}
backup_mount=/mnt/external_data
backup_dir=${REMINDER_BOT_BACKUP_DIR:-$backup_mount/reminder_bot/backups}

die() { printf '%s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'HELP'
Использование:
  scripts/prepare_host.sh audit
  scripts/prepare_host.sh packages
  scripts/prepare_host.sh clone test|prod COMMIT CONFIG_DIR SNAPSHOT

Настройки: BOT_TEST_DIR, BOT_PROD_DIR, BOT_SHM_BASE, BOT_HOST_PYTHON.
clone запускается от пользователя бота и создаёт новый каталог.
SNAPSHOT должен лежать в подкаталоге своего окружения в REMINDER_BOT_BACKUP_DIR.
По умолчанию используется /mnt/external_data/reminder_bot/backups.
HELP
}

audit() {
    uname -smr
    printf 'Bash %s\n' "$BASH_VERSION"
    if [[ -r /etc/os-release ]]; then
        sed -n '/^PRETTY_NAME=/p' /etc/os-release
    fi
    printf '\nПользователь: %s\n' "$(id -un)"
    printf 'test: %s\nprod: %s\nRAM: %s\n' "$test_dir" "$prod_dir" "$shm_base"
    for cmd in bash git tar rsync sha256sum curl flock mountpoint findmnt crontab "$python"; do
        command -v "$cmd" || printf 'Отсутствует: %s\n' "$cmd"
    done
    if command -v "$python" >/dev/null; then
        "$python" --version
        "$python" -c 'import ensurepip, sqlite3, ssl, venv; print("SQLite", sqlite3.sqlite_version)' ||
            printf 'Проверьте модули Python и пакет python3-venv.\n'
    fi
    printf '\nХранилища и доступ на запись:\n'
    for path in "$test_dir" "$prod_dir" "$shm_base" "$backup_dir"; do
        existing=$path
        while [[ ! -d "$existing" && "$existing" != / && "$existing" != . ]]; do
            existing=$(dirname -- "$existing")
        done
        df -h "$existing"
        [[ -w "$existing" ]] || printf 'Нет записи в %s\n' "$existing"
    done
    if [[ -n ${REMINDER_BOT_BACKUP_DIR:-} ]]; then
        printf 'Каталог снимков: %s\n' "$backup_dir"
    elif command -v mountpoint >/dev/null && mountpoint -q "$backup_mount"; then
        findmnt -n -o TARGET,FSTYPE --mountpoint "$backup_mount"
    else
        printf '%s: отдельное монтирование не обнаружено\n' "$backup_mount"
    fi
    if command -v curl >/dev/null; then
        for host in github.com pypi.org api.telegram.org; do
            printf '%s: ' "$host"
            curl -q --silent --show-error --max-time 8 -o /dev/null -w 'HTTP %{http_code}\n' "https://$host/" || true
        done
    fi
}

clone_instance() {
    [[ $# == 4 ]] || die 'Укажите окружение, коммит, каталог настроек и снимок.'
    [[ $(uname -s) == Linux && $EUID != 0 ]] || die 'Запустите clone на Linux от пользователя бота.'
    local environment=$1 revision=$2 config_dir=$3 snapshot=$4 target commit file repo
    case "$environment" in
        test) target=$test_dir ;;
        prod) target=$prod_dir ;;
        *) die 'Окружение должно быть test или prod.' ;;
    esac
    (( BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4) )) ||
        die 'Для manage.sh требуется Bash 4.4+.'
    [[ "$target" == /* && "${target##*/}" == "$environment" && "$shm_base" == /* ]] ||
        die 'Укажите абсолютные пути; имя каталога экземпляра должно совпадать с окружением.'
    [[ ! -e "$target" && ! -L "$target" ]] || die "Каталог уже существует: $target"
    if [[ -z ${REMINDER_BOT_BACKUP_DIR:-} ]]; then
        mountpoint -q "$backup_mount" || die "Сначала смонтируйте $backup_mount."
    fi
    local snapshot_base
    snapshot_base=$(realpath -e -- "$backup_dir/$environment")
    snapshot=$(realpath -e -- "$snapshot")
    [[ "$snapshot" == "$snapshot_base/"* && -f "$snapshot/manifest.json" ]] ||
        die 'Укажите снимок нужного окружения в каталоге резервных копий.'
    [[ -d "$config_dir" ]] || die 'Каталог конфигурации отсутствует.'
    for file in "$config_dir"/{reminder_bot_credentials.env,credentials.env}; do
        [[ ! -L "$file" ]] || die 'Передайте credentials обычным файлом.'
    done
    [[ -f "$config_dir/reminder_bot_credentials.env" || -f "$config_dir/credentials.env" ]] ||
        die 'В каталоге конфигурации отсутствует файл credentials.'
    repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
    commit=$(git -C "$repo" rev-parse --verify --end-of-options "$revision^{commit}")
    "$python" -c 'import ensurepip, sqlite3, ssl, sys, venv; sys.exit(sys.version_info < (3, 10))' ||
        die 'Требуется Python 3.10+ с поддержкой venv, SQLite и SSL.'
    mkdir -p -- "$(dirname -- "$target")"
    mkdir -- "$target"
    git -C "$repo" archive "$commit" | tar -xf - -C "$target"
    for file in reminder_bot_credentials.env credentials.env reminder_bot_templates.json templates.json \
        reminder_bot_schedule_config.json schedule_config.json reminder_bot_webapp_config.json webapp_config.json; do
        [[ ! -L "$config_dir/$file" ]] || die "Вместо ссылки передайте обычный файл: $file"
        if [[ -f "$config_dir/$file" ]]; then
            install -m 600 -- "$config_dir/$file" "$target/$file"
        fi
    done
    "$python" -m venv "$target/venv"
    "$target/venv/bin/python" -m pip install -r "$target/requirements.txt"
    "$target/venv/bin/python" -m pip check
    sha256sum < "$target/requirements.txt" | awk '{print $1}' > "$target/venv/.requirements.sha256"
    (
        cd -- "$target"
        if ! ./venv/bin/python - 2>/dev/null <<'PY'
from pathlib import Path
from bot.config import _parse_env_file, load_credentials, service_registry_path

load_credentials()
project = Path.cwd().resolve()
database = service_registry_path().resolve()
if not database.is_relative_to(project) or "\n" in str(database):
    raise SystemExit(1)
credentials = next(path for path in (
    project / "reminder_bot_credentials.env", project / "credentials.env"
) if path.is_file())
if not _parse_env_file(credentials).get("REMINDER_BOT_DB_PATH"):
    with credentials.open("a", encoding="utf-8") as settings:
        settings.write(f'\nREMINDER_BOT_DB_PATH="{database.relative_to(project)}"\n')
PY
        then
            die 'Проверьте credentials и REMINDER_BOT_DB_PATH. База должна находиться внутри каталога экземпляра.'
        fi
        SHM_DIR="$shm_base/$environment" bash ./manage.sh restore-data "$snapshot"
    )
    printf '%s готов в %s, коммит %s. Polling не запущен.\n' "$environment" "$target" "$commit"
}

case "${1:-}" in
    audit) [[ $# == 1 ]] || die 'audit не принимает аргументы.'; audit ;;
    packages)
        [[ $# == 1 ]] || die 'packages не принимает аргументы.'
        command -v apt-get >/dev/null || die 'Для этой ОС установите пакеты из сценария вручную.'
        packages=(git rsync curl ca-certificates python3 python3-venv cron util-linux tar coreutils fonts-dejavu-core)
        if [[ $EUID == 0 ]]; then
            apt-get update
            apt-get install "${packages[@]}"
        else
            sudo apt-get update
            sudo apt-get install "${packages[@]}"
        fi
        ;;
    clone) shift; clone_instance "$@" ;;
    -h|--help) usage ;;
    *) usage >&2; exit 2 ;;
esac
