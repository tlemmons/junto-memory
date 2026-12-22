#!/usr/bin/env bash
# Install junto-job + its manifest outside the repo checkout, so switching
# branches can never make a wrapped cron line point at a missing file.
#   ./install.sh            copy junto-job -> ~/.local/bin, jobs.yaml -> ~/.config/junto-job/
# Re-run after editing jobs.yaml or junto-job. Config (~/.config/junto-job/config,
# mode 600) is created once and never overwritten:
#   HA_WEBHOOK=<Home Assistant webhook URL>   # alerts; same bus as sage-backupwatch
#   MANIFEST=~/.config/junto-job/jobs.yaml
#   REMIND_SECONDS=43200                      # re-alert an unchanged problem after 12h
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
cfg="$HOME/.config/junto-job"
mkdir -p "$HOME/.local/bin" "$cfg" "$HOME/junto-logs/ledger"
install -m 755 "$here/junto-job" "$HOME/.local/bin/junto-job"
install -m 644 "$here/jobs.yaml" "$cfg/jobs.yaml"
if [ ! -f "$cfg/config" ]; then
    umask 077
    printf 'MANIFEST=%s\nREMIND_SECONDS=43200\n# HA_WEBHOOK=\n' "$cfg/jobs.yaml" > "$cfg/config"
    echo "Created $cfg/config: set HA_WEBHOOK there to get alerts."
fi
echo "Installed: $HOME/.local/bin/junto-job, $cfg/jobs.yaml"
"$HOME/.local/bin/junto-job" check --dry-run || true
