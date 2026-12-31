#!/usr/bin/env bash
# Install (or refresh) managegpu-boot.service so the GPU clock cap is re-applied
# from state.json after every reboot. Run once: sudo ./install-boot-service.sh
# Idempotent, safe to re-run. Uninstall: sudo ./install-boot-service.sh --uninstall
#
# The unit runs a root-owned copy of managegpu-boot.sh (see scripts/install-common.sh).
set -euo pipefail
DIR="$(dirname "$(readlink -f "$0")")"
. "$DIR/scripts/install-common.sh"
UNIT_NAME=managegpu-boot.service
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
install_root_copy
remove_old_unit "$UNIT_NAME"
mkdir -p "$UNIT_DIR"

cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=ManageGPU: re-apply the GPU and CPU clock caps after boot
After=nvidia-persistenced.service
Wants=nvidia-persistenced.service

[Service]
Type=oneshot
Environment=MANAGEGPU_DATA=$DIR
ExecStart=$LIB/managegpu-boot.sh
RemainAfterExit=yes
TimeoutStartSec=120

[Install]
WantedBy=multi-user.target
UNIT_EOF

systemctl daemon-reload
systemctl enable "$UNIT_NAME"
echo "Installed and enabled $UNIT_NAME (runs $LIB/managegpu-boot.sh, data in $DIR)."
echo "At boot it re-applies (or clears) the GPU cap per state.json."
