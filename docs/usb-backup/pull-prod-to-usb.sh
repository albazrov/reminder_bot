#!/bin/bash
# Raspberry Pi. Run from pi's cron. Put the actual filesystem UUID in the config.
set -euo pipefail
umask 077
PATH=/usr/bin:/bin
. "${PULL_CONFIG:-/etc/reminderbot-pull.conf}"
ssh_options=(-o BatchMode=yes)
if [[ -n ${BACKUP_SSH_CONFIG:-} ]]; then ssh_options+=(-F "$BACKUP_SSH_CONFIG"); fi
exec 9>"$HOME/.ssh/reminderbot-backup.lock"
flock -n -E 75 9 || exit $?
mountpoint -q "$USB_MOUNT"
[[ -n $USB_UUID && $(findmnt -rn -M "$USB_MOUNT" -o UUID) == "$USB_UUID" ]]
# Pin cwd to the mounted filesystem. All destination operations use relative paths.
cd "$USB_MOUNT"
[[ $(stat -c %d .) == "$(stat -c %d "$USB_MOUNT")" ]]
[[ $(findmnt -rn -M "$USB_MOUNT" -o UUID) == "$USB_UUID" ]]
dest=${USB_SUBDIR:-reminderbot-prod}
[[ $dest != /* && /$dest/ != */../* ]]
mkdir -p -- "$dest"
cd -- "$dest"
available=$(df -B1 --output=avail . | tail -1)
(( available >= MIN_FREE_BYTES ))
id=$(ssh -T "${ssh_options[@]}" prod-backup-prepare)
[[ $id =~ ^[0-9]{8}T[0-9]{6}Z-([0-9a-f]{40})-[[:alnum:]]{8}$ ]]
sha=${BASH_REMATCH[1]}
test ! -e "$id"
stage=$(mktemp -d .incoming.XXXXXXXX)
trap 'rm -rf -- "$stage"' EXIT
(
  cd "$stage"
  for name in project.tar.gz snapshot.tar.gz config.tar.gz.age commit SHA256SUMS; do
    printf 'get /sets/%s/%s %s\n' "$id" "$name" "$name"
  done | sftp -q "${ssh_options[@]}" -b - prod-backup-read
  # Only accept a manifest for exactly the expected local files.
  sha256sum project.tar.gz snapshot.tar.gz config.tar.gz.age commit > calculated
  cmp -- calculated SHA256SUMS
  rm -- calculated
  [[ $(cat commit) == "$sha" ]]
  tar -tzf project.tar.gz >/dev/null
  tar -tzf snapshot.tar.gz >/dev/null
)
mv -T -- "$stage" "$id"
sync -f .
logger -t reminderbot-pull -- "Проверенный комплект на USB: $id"
