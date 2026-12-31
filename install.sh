#!/usr/bin/env bash
# Install everything: the boot service (keeps the cap setting across reboots),
# the thermal guard (auto-cap at 90 °C by default) and the thermal logger
# (running and on at boot on a fresh install). Idempotent: safe to re-run, and
# re-run it after a `git pull` or after moving this folder: the root services run
# a root-owned copy of the code in /usr/local/lib/dgx-spark-thermal-guard, which
# only this refreshes. Existing settings and on/off choices are kept.
#
#   sudo ./install.sh
#
# Remove everything again with: sudo ./uninstall.sh   (preview: ./uninstall.sh --dry-run)
set -euo pipefail
DIR="$(dirname "$(readlink -f "$0")")"
[ "$(id -u)" -eq 0 ] || { echo "run with sudo: sudo $0" >&2; exit 1; }

echo "== boot service";  "$DIR/install-boot-service.sh"
echo; echo "== thermal guard"; "$DIR/install-guard-service.sh"
echo; echo "== thermal logger"; "$DIR/install-logger-service.sh"

echo
echo "Done. Next:"
echo "  - narrow sudo rule for the dashboard: see sudoers.d/managegpu.example"
echo "  - start the dashboard: ./run.sh   (http://127.0.0.1:8765)"
