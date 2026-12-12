#!/usr/bin/env bash
# Install an already reviewed release-controller bundle on the production Debian host.
set -euo pipefail
umask 077
[[ $EUID == 0 && $# == 1 ]] || { echo 'Требуются root и путь к публичному ключу GitHub Actions.' >&2; exit 2; }
src=$(cd -- "$(dirname -- "$0")" && pwd -P)
key=$(cat -- "$1")
[[ $key =~ ^ssh-ed25519[[:space:]][A-Za-z0-9+/=]+([[:space:]][[:alnum:]_-]+)?$ ]]
dir=/usr/local/libexec/reminderbot/deploy-prod
account=reminderbot-release
account_home=/var/lib/reminderbot-release
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
printf 'restrict,command="/usr/bin/sudo -n %s/request_prod_deploy.sh" %s\n' "$dir" "$key" > "$tmp/key"
if [[ -f $account_home/.ssh/authorized_keys ]] && ! cmp -s "$tmp/key" "$account_home/.ssh/authorized_keys"; then
    echo 'Установлен другой SSH-ключ. Сверьте ключ релиза и отдельно согласуйте его ротацию.' >&2
    exit 1
fi
release=/srv/reminderbot-production/release
if [[ ! -f $release/installed || ! $(< "$release/installed") =~ ^[0-9a-f]{40}$ ]]; then
    echo 'Укажите фактически работающий SHA в release/installed согласно PROD_DEPLOY_DEBIAN.md.' >&2
    exit 1
fi
install -d -o root -g root -m 0755 "$dir"
for file in request_prod_deploy.sh refresh_prod_debian.py deploy_test.sh test_release.py; do
    install -o root -g root -m 0755 "$src/$file" "$dir/$file"
done
install -o root -g root -m 0644 "$src/systemd/reminderbot-prod-deploy@.service" \
    "$src/systemd/reminderbot-prod-recover@.service" /etc/systemd/system/
install -d -o root -g root -m 0755 /etc/systemd/system/reminderbot-prod.service.d
install -o root -g root -m 0644 "$src/systemd/reminderbot-prod-deploy-guard.conf" \
    /etc/systemd/system/reminderbot-prod.service.d/40-release-guard.conf
if ! id "$account" >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir "$account_home" --shell /bin/sh "$account"
fi
[[ $(getent passwd "$account" | cut -d: -f6) == "$account_home" ]]
install -d -o root -g root -m 0755 "$account_home" "$account_home/.ssh"
install -o root -g root -m 0644 "$tmp/key" "$account_home/.ssh/authorized_keys"
printf '%s ALL=(root) NOPASSWD: %s/request_prod_deploy.sh ""\n' "$account" "$dir" > "$tmp/sudoers"
visudo -cf "$tmp/sudoers"
install -o root -g root -m 0440 "$tmp/sudoers" /etc/sudoers.d/reminderbot-release
install -d -o reminderbot-prod -g reminderbot-prod -m 0700 /var/lib/reminderbot-prod/.prod-deploy
systemd-analyze verify /etc/systemd/system/reminderbot-prod-{deploy,recover}@.service
systemctl daemon-reload
systemctl is-active --quiet reminderbot-prod.service
echo 'Контроллер выпуска установлен. Служба бота работает.'
