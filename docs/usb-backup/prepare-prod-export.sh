#!/bin/bash
# Debian. Invoked by the restricted preparation key as reminderbot-prod.
set -euo pipefail
umask 077
app=/srv/reminderbot-production/prod
release=/srv/reminderbot-production/release
sets=/srv/reminderbot-export/sets
exec 9>/srv/reminderbot-production/state/export.lock
flock -w 120 9
cd "$app"
sha=$(cat "$release/installed")
[[ $sha =~ ^[0-9a-f]{40}$ ]]
archive="$release/project-$sha.tar.gz"
test -s "$archive"
# stdout is the snapshot path. Application logs use stderr.
snapshot=$(SHM_DIR=/srv/reminderbot-production/state bash manage.sh backup-data)
snapshot=$(realpath -e -- "$snapshot")
[[ $(dirname -- "$snapshot") == /srv/reminderbot-production/backup/snapshots/prod ]]
test -s "$snapshot/manifest.json"
stage=$(mktemp -d "$sets/.building.XXXXXXXX")
trap 'if [[ -n ${stage:-} ]]; then rm -rf -- "$stage"; fi' EXIT
id="$(date -u +%Y%m%dT%H%M%SZ)-$sha-${stage##*.}"
cp -- "$archive" "$stage/project.tar.gz"
tar -C "$(dirname -- "$snapshot")" -czf "$stage/snapshot.tar.gz" -- "$(basename -- "$snapshot")"
printf '%s\n' "$sha" > "$stage/commit"
# The private decryption key belongs off Debian. Refresh recipient on rotation.
configs=()
for f in reminder_bot_credentials.env credentials.env reminder_bot_services.json reminder_bot_templates.json templates.json reminder_bot_schedule_config.json schedule_config.json reminder_bot_webapp_config.json webapp_config.json; do
    if [[ -L $f || ( -e $f && ! -f $f ) ]]; then
        printf 'Ожидается обычный файл конфигурации: %s\n' "$f" >&2
        exit 1
    fi
    if [[ -f $f ]]; then configs+=("$f"); fi
done
[[ -f reminder_bot_credentials.env || -f credentials.env ]]
tar -czf - -- "${configs[@]}" | age -R /etc/reminderbot-backup-recipients -o "$stage/config.tar.gz.age"
(cd "$stage" && sha256sum project.tar.gz snapshot.tar.gz config.tar.gz.age commit > SHA256SUMS)
chmod 640 "$stage"/*
chmod 2750 "$stage"
mv -T -- "$stage" "$sets/$id"
stage=
# Retain the newest three finished transfers on Debian. Raspberry has its own policy.
mapfile -t old < <(find "$sets" -regextype posix-extended -mindepth 1 -maxdepth 1 -type d -regex '.*/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{40}-[[:alnum:]]{8}' -printf '%f\n' | LC_ALL=C sort -r | tail -n +4)
for name in "${old[@]}"; do rm -rf -- "$sets/$name"; done
printf '%s\n' "$id"
