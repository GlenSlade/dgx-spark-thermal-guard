#!/usr/bin/env bash
# Cap every CPU core's top frequency, or put each back to its own maximum.
#
#   managegpu-cpucap.sh <MHz>    e.g. 2400
#   managegpu-cpucap.sh off
#
# Writes cpufreq's scaling_max_freq for each policy, clamped to that core's own
# range: the GB10's Cortex-X925 cores run 1378-3900 MHz and its A725 cores
# 338-2808 MHz, so a cap of 3000 MHz slows only the X925s. "off" restores each
# core's cpuinfo_max_freq. The kernel forgets the setting at every reboot;
# managegpu-boot.service re-applies it from cpu-state.json.
#
# Runs as root: the dashboard calls the root-owned copy in
# /usr/local/lib/dgx-spark-thermal-guard through one narrow sudo rule, and the
# boot service calls it directly. It takes exactly one argument, checked here.
set -u

arg="${1:-}"
if [ "$#" -ne 1 ]; then
  echo "usage: $0 <MHz>|off" >&2; exit 2
fi
if [ "$arg" = "off" ]; then
  want=""
elif [[ "$arg" =~ ^[1-9][0-9]{2,3}$ ]]; then
  want=$(( arg * 1000 ))   # kHz, as cpufreq takes it
else
  echo "cap must be a whole number of MHz (100-9999), or off" >&2; exit 2
fi

shopt -s nullglob
policies=(/sys/devices/system/cpu/cpufreq/policy*)
[ "${#policies[@]}" -gt 0 ] || { echo "no cpufreq policies found" >&2; exit 1; }

fail=0
for p in "${policies[@]}"; do
  lo=$(cat "$p/cpuinfo_min_freq" 2>/dev/null) || { fail=1; continue; }
  hi=$(cat "$p/cpuinfo_max_freq" 2>/dev/null) || { fail=1; continue; }
  if [ -z "$want" ]; then
    v=$hi
  else
    v=$want
    [ "$v" -gt "$hi" ] && v=$hi
    [ "$v" -lt "$lo" ] && v=$lo
  fi
  if ! printf '%s\n' "$v" > "$p/scaling_max_freq" 2>/dev/null; then
    echo "could not write $p/scaling_max_freq" >&2
    fail=1
  fi
done
exit "$fail"
