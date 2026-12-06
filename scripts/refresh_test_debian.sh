#!/usr/bin/env bash
set -euo pipefail
umask 077

# Этот файл и deploy_test.sh устанавливаются root в /usr/local/lib/reminderbot.
here=/usr/local/lib/reminderbot
unit=reminderbot-test.service
run_as_bot() {
    /usr/sbin/runuser -u reminderbot -- /bin/bash "$here/deploy_test.sh" debian "$@"
}

exec 9>/run/lock/reminderbot-test-deploy.lock
flock -n 9 || exit 0
sha=$(run_as_bot prepare)
[[ -n "$sha" ]] || exit 0
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
systemctl stop "$unit"
if ! run_as_bot install "$sha"; then
    if /usr/sbin/runuser -u reminderbot -- /usr/bin/test ! -e /srv/reminder_bot/.test-deploy/pending; then
        systemctl start "$unit"
    fi
    exit 1
fi
trap 'systemctl stop "$unit" || true' EXIT
systemctl start "$unit"
pid=$(systemctl show "$unit" -p MainPID --value)
sleep 15
systemctl is-active --quiet "$unit"
[[ "$pid" != 0 && "$pid" == "$(systemctl show "$unit" -p MainPID --value)" ]]
run_as_bot confirm "$sha"
trap - EXIT
