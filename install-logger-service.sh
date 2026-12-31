#!/usr/bin/env bash
# Install (or refresh) managegpu-logger.service: the 1 Hz thermal logger that
# survives a hard power cut. A fresh install starts it and enables it at boot:
# after an unexplained power-off, its last lines are the only record of what the
# temperatures were doing. Full mode costs about 5 MB a day. A re-install keeps
# your choices (running or not, at boot or not).
#
#   sudo ./install-logger-service.sh
#   sudo ./install-logger-service.sh --uninstall
#
# It runs as the folder's owner, not root: reading sysfs and querying
# nvidia-smi need no privileges, and its settings file (settings.json) is
# user-editable. IgnoreOnIsolate keeps it running through `sudo init 3`, which
# the field diagnostic needs.
set -euo pipefail
DIR="$(dirname "$(readlink -f "$0")")"
. "$DIR/scripts/install-common.sh"
UNIT_NAME=managegpu-logger.service
UNIT="$UNIT_DIR/$UNIT_NAME"

if [ "${1:-}" = "--uninstall" ]; then
  need_root
  systemctl disable --now "$UNIT_NAME" 2>/dev/null || true
  rm -f "$UNIT" "$OLD_UNIT_DIR/$UNIT_NAME"; systemctl daemon-reload
  echo "$UNIT_NAME removed."
  exit 0
fi

need_root
check_dir
# Git keeps the executable bit; check it rather than chmod a user-writable path as root.
[ -x "$DIR/scripts/thermal-logger.sh" ] && [ ! -L "$DIR/scripts/thermal-logger.sh" ] ||
  { echo "scripts/thermal-logger.sh is missing, not executable or a symlink" >&2; exit 1; }
owner="$(stat -c %U "$DIR")"

fresh=1
{ [ -f "$UNIT" ] || [ -f "$OLD_UNIT_DIR/$UNIT_NAME" ]; } && fresh=0
was_on_at_boot=0
[ "$(systemctl is-enabled "$UNIT_NAME" 2>/dev/null)" = "enabled" ] && was_on_at_boot=1
was_running=0
systemctl is-active --quiet "$UNIT_NAME" && was_running=1

remove_old_unit "$UNIT_NAME"
mkdir -p "$UNIT_DIR"
cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=ManageGPU: thermal logger (1 Hz, survives power cuts)
IgnoreOnIsolate=yes

[Service]
Type=simple
User=$owner
ExecStart=$DIR/scripts/thermal-logger.sh --from-settings
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT_EOF

systemctl daemon-reload
if [ "$fresh" -eq 1 ] || [ "$was_on_at_boot" -eq 1 ]; then
  systemctl enable "$UNIT_NAME"
fi
if [ "$fresh" -eq 1 ] || [ "$was_running" -eq 1 ]; then
  systemctl restart "$UNIT_NAME"
  echo "$UNIT_NAME running (as $owner)$([ "$fresh" -eq 1 ] || [ "$was_on_at_boot" -eq 1 ] && echo ', starts at boot')."
else
  echo "$UNIT_NAME refreshed; it was stopped, so it stays stopped (runs as $owner)."
  echo "Start it from the dashboard, or: python3 $DIR/manage_gpu.py logger start"
fi
