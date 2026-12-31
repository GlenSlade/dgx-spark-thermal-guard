#!/usr/bin/env bash
# Remove everything ManageGPU installs and put the box back to stock.
#
#   sudo ./uninstall.sh [--dry-run]
#
# --dry-run  show what would be done, change nothing (no sudo needed)
#
# What ManageGPU can install, and what this does about each:
#   managegpu-guard.service  (/usr/local/lib/systemd/system)  stopped, disabled, removed
#   managegpu-boot.service   (/usr/local/lib/systemd/system)  disabled, removed
#   managegpu-logger.service (/usr/local/lib/systemd/system)  stopped, disabled, removed (logs kept)
#     (older versions put these in /etc/systemd/system: removed from there too)
#   root-owned copy of the code (/usr/local/lib/dgx-spark-thermal-guard)  removed
#   GPU clock cap            (nvidia-smi -lgc)      reset to stock (-rgc)
#   CPU clock cap            (cpufreq scaling_max_freq)  every core back to its maximum
#   reboot/update masks      (reboot.target, packagekit.service, ctrl-alt-del.target)
#                                                   unmasked
#   /etc/sudoers.d/managegpu (only if you installed the example)   removed
#
# Nothing else is installed: no kernel modules, cron jobs, packages, or network
# listeners (the dashboard only listens on 127.0.0.1 while you run it). This
# folder, its logs/ and state files are left for you to delete.
# Safe to re-run.
set -u
DIR="$(dirname "$(readlink -f "$0")")"
DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
[ "$DRY" -eq 1 ] || [ "$(id -u)" -eq 0 ] || { echo "run with sudo: sudo $0  (or $0 --dry-run)" >&2; exit 1; }

step() { printf '  %-44s %s\n' "$1" "$2"; }
# do_ <past participle> <command...>: run it, or under --dry-run just say so
do_() { local done="$1"; shift
  if [ "$DRY" -eq 1 ]; then echo "would be ${done}"; return 0; fi
  "$@" >/dev/null 2>&1 && echo "$done" || echo "${done} FAILED"; }
if [ "$DRY" -eq 1 ]; then echo "DRY RUN: nothing will be changed"; fi
echo "Removing ManageGPU from $(hostname)"
echo

LIB=/usr/local/lib/dgx-spark-thermal-guard
for unit in managegpu-guard.service managegpu-boot.service managegpu-logger.service; do
  files=""
  for d in /usr/local/lib/systemd/system /etc/systemd/system; do
    [ -f "$d/$unit" ] && files="$files $d/$unit"
  done
  if [ -n "$files" ]; then
    step "$unit" "$(do_ "removed" sh -c "systemctl unmask --runtime $unit; systemctl disable --now $unit; rm -f $files")"
  else
    step "$unit" "not installed"
  fi
done
[ "$DRY" -eq 1 ] || systemctl daemon-reload

if [ -d "$LIB" ]; then
  step "$LIB" "$(do_ "removed" rm -rf "$LIB")"
else
  step "$LIB" "not installed"
fi

step "GPU clock cap" "$(do_ "reset to stock" nvidia-smi -rgc)"
# Inline rather than through the helper: that copy has just been removed, and
# root shouldn't run the clone's version.
step "CPU clock cap" "$(do_ "reset to full speed" sh -c '
  for p in /sys/devices/system/cpu/cpufreq/policy*; do
    cat "$p/cpuinfo_max_freq" > "$p/scaling_max_freq" || exit 1
  done')"

for unit in reboot.target packagekit.service ctrl-alt-del.target; do
  if [ "$(systemctl is-enabled "$unit" 2>/dev/null)" = "masked" ]; then
    step "$unit" "$(do_ "unmasked" systemctl unmask "$unit")"
  else
    step "$unit" "not masked"
  fi
done

if [ -f /etc/sudoers.d/managegpu ]; then
  step "/etc/sudoers.d/managegpu" "$(do_ "removed" rm -f /etc/sudoers.d/managegpu)"
else
  step "/etc/sudoers.d/managegpu" "not installed"
fi

# Leave state.json saying "uncapped", so it matches the hardware if anyone
# reinstalls later.
if [ "$DRY" -eq 0 ] && [ -f "$DIR/state.json" ]; then
  sed -i 's/"cap_enabled"[[:space:]]*:[[:space:]]*true/"cap_enabled": false/' "$DIR/state.json"
fi

# Older versions ran as root from this folder and could leave root-owned files
# here (__pycache__, guard.json). Hand them back so a plain rm -rf works.
owner="$(stat -c %u:%g "$DIR")"
leftovers=$(find "$DIR" -not -user "${owner%%:*}" 2>/dev/null | head -50)
if [ -n "$leftovers" ]; then
  step "files here not owned by you" "$(do_ "handed back to you" chown -h "$owner" -- $leftovers)"
else
  step "files here not owned by you" "none"
fi

echo
[ "$DRY" -eq 1 ] && { echo "Dry run only. Run with sudo and without --dry-run to do it."; exit 0; }
echo "Done. The box is at stock clocks with reboots and updates unblocked. Logs are kept."
echo "If the dashboard is open, close it (Ctrl-C in the terminal running ./run.sh)."
echo "To delete the files too:  rm -rf \"$DIR\""
