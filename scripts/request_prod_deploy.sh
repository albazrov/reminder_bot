#!/usr/bin/env bash
# Forced SSH command. Sudoers permits this root-owned entry point without arguments.
set -euo pipefail
IFS= read -r sha
[[ $sha =~ ^[0-9a-f]{40}$ ]]
exec /usr/bin/systemctl start "reminderbot-prod-deploy@$sha.service"
