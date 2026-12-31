#!/usr/bin/env bash
# Install (or refresh) managegpu-guard.service: caps the GPU automatically when
# the hottest acpitz zone reaches the trip threshold (default 90 °C), so the GPU
# can run uncapped the rest of the time. See thermal_guard.py for behaviour.
#
#   sudo ./install-guard-service.sh [--threshold C] [--mhz N]
#   sudo ./install-guard-service.sh --uninstall
#
# Idempotent. The trip temperature and cap can also be changed live from the
# dashboard (guard-config.json); no reinstall needed. Starts at boot, after
# managegpu-boot.service. The unit runs a root-owned copy of the guard (see
# scripts/install-common.sh), hardened so it can write only to this folder.
# ⛔ Stop it before any partnerdiag run (the dashboard's Prepare does that);
# the preflight checks for it.
set -euo pipefail
DIR="$(dirname "$(readlink -f "$0")")"
. "$DIR/scripts/install-common.sh"
UNIT_NAME=managegpu-guard.service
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

threshold=90; mhz=1800; cpu_mhz=2000; given=0
while [ $# -gt 0 ]; do
  case "$1" in
    --threshold) threshold="${2:-}"; given=1; shift 2 ;;
    --mhz)       mhz="${2:-}"; given=1; shift 2 ;;
    --cpu-mhz)   cpu_mhz="${2:-}"; given=1; shift 2 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
# No leading zeros: "090" would pass a looser check and then be written as invalid JSON.
[[ "$threshold" =~ ^[1-9][0-9]*(\.[0-9]+)?$ ]] || { echo "--threshold must be a number, e.g. 90" >&2; exit 2; }
[[ "$mhz" =~ ^[1-9][0-9]*$ ]] || { echo "--mhz must be a whole number, e.g. 1800" >&2; exit 2; }
[[ "$cpu_mhz" =~ ^[1-9][0-9]*$ ]] || { echo "--cpu-mhz must be a whole number, e.g. 2400" >&2; exit 2; }
awk -v t="$threshold" 'BEGIN { exit !(t >= 50 && t <= 95) }' ||
  { echo "--threshold must be 50-95 °C" >&2; exit 2; }
[ "$mhz" -ge 400 ] && [ "$mhz" -le 3003 ] || { echo "--mhz must be 400-3003" >&2; exit 2; }
[ "$cpu_mhz" -ge 1000 ] && [ "$cpu_mhz" -le 9999 ] || { echo "--cpu-mhz must be 1000-9999" >&2; exit 2; }

# Settings live in guard-config.json (the dashboard edits it; the guard re-reads
# it live). Write it when options were given or it doesn't exist yet, owned by
# the folder's owner so the dashboard can keep editing it.
CFG="$DIR/guard-config.json"
if [ "$given" -eq 1 ] || [ ! -f "$CFG" ]; then
  # As root in a folder the user can write to, never write, chmod or chown by
  # path: a swapped-in symlink would redirect it. Work on the open file instead.
  /usr/bin/python3 -I - "$DIR" "$threshold" "$mhz" "$cpu_mhz" <<'PY_EOF'
import json, os, sys, tempfile
d, t, m, c = sys.argv[1], float(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
fd, tmp = tempfile.mkstemp(prefix=".guard-config.json.", suffix=".tmp", dir=d)
try:
    st = os.stat(d)
    os.fchmod(fd, 0o644)
    os.fchown(fd, st.st_uid, st.st_gid)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps({"threshold_c": t, "cap_mhz": m, "cpu_cap_mhz": c}, indent=2) + "\n")
    os.replace(tmp, os.path.join(d, "guard-config.json"))
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PY_EOF
else
  echo "keeping existing $CFG (pass --threshold/--mhz/--cpu-mhz to change it)"
fi

# A re-install keeps an explicit "off" (installed but disabled) as it was.
keep_off=0
was_disabled "$UNIT_NAME" && keep_off=1

install_root_copy
remove_old_unit "$UNIT_NAME"
mkdir -p "$UNIT_DIR"

cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=ManageGPU thermal guard: cap the GPU and CPU clocks when the SoC gets too hot
After=managegpu-boot.service nvidia-persistenced.service

[Service]
Type=notify
NotifyAccess=main
Environment=MANAGEGPU_DATA=$DIR
ExecStart=/usr/bin/python3 -E -s -B $LIB/thermal_guard.py --threshold $threshold --mhz $mhz --cpu-mhz $cpu_mhz
Restart=always
RestartSec=2
WatchdogSec=30
# It needs root only for nvidia-smi -lgc and the CPU limits in /sys; it writes
# no other files outside this folder.
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$DIR
PrivateTmp=yes
NoNewPrivileges=yes
# A runaway (say, a huge file swapped in for its config) can't take the box's
# memory, and a crash under memory pressure doesn't try to write a core dump.
MemoryMax=256M
LimitCORE=0

[Install]
WantedBy=multi-user.target
UNIT_EOF

systemctl daemon-reload
if [ "$(systemctl is-enabled "$UNIT_NAME" 2>/dev/null)" = "masked-runtime" ]; then
  echo "$UNIT_NAME refreshed; it is held off for the field diagnostic (Prepare), so it starts again after the reboot or Undo."
elif [ "$keep_off" -eq 1 ]; then
  echo "$UNIT_NAME refreshed; it was turned off, so it stays off (turn it on from the dashboard)."
else
  systemctl enable "$UNIT_NAME"
  systemctl restart "$UNIT_NAME"
  sleep 2
  if systemctl is-active --quiet "$UNIT_NAME"; then
    echo "$UNIT_NAME installed and running."
  else
    echo "$UNIT_NAME installed but NOT running. See: journalctl -u managegpu-guard -n 30" >&2
    exit 1
  fi
fi
echo "Settings in $CFG:"
cat "$CFG"
echo "Trips: journalctl -u managegpu-guard   (last one also in $DIR/guard.json)"
