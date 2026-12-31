#!/usr/bin/env bash
# Run as root at boot by managegpu-boot.service. The GPU clock lock (nvidia-smi
# -lgc) does NOT survive a reboot, so re-apply it here from ManageGPU's state.json.
# If the cap is disabled we actively reset clocks to stock (-rgc).
#
# Exits non-zero (and logs why) if the cap can't be applied, so the unit shows
# as failed and the dashboard's setup check flags it.
#
# Masking needs no boot step: systemd masks are persistent symlinks already.
set -u
DATA="${MANAGEGPU_DATA:-$(dirname "$(readlink -f "$0")")}"
STATE="$DATA/state.json"

enabled=false
mhz=1800
if [ -f "$STATE" ]; then
  # Minimal JSON scrape (no jq dependency). Fields are written by manage_gpu.py.
  grep -q '"cap_enabled"[[:space:]]*:[[:space:]]*true' "$STATE" && enabled=true
  v=$(grep -oE '"clock_cap_mhz"[[:space:]]*:[[:space:]]*[0-9]+' "$STATE" | grep -oE '[0-9]+$')
  [ -n "$v" ] && mhz="$v"
fi
if [ "$mhz" -lt 400 ] || [ "$mhz" -gt 3003 ]; then
  logger -t managegpu-boot -p user.warning "clock_cap_mhz $mhz out of range in $STATE; using 1800"
  mhz=1800
fi

# The driver can take a few seconds to come up at boot.
# CPU cap first: it doesn't need the GPU driver, and a GPU failure below exits.
# Off means leave the cores alone (the kernel boots them at full speed).
CPU_STATE="$DATA/cpu-state.json"
if [ -f "$CPU_STATE" ] && grep -q '"cap_enabled"[[:space:]]*:[[:space:]]*true' "$CPU_STATE"; then
  cmhz=$(grep -oE '"cap_mhz"[[:space:]]*:[[:space:]]*[0-9]+' "$CPU_STATE" | grep -oE '[0-9]+$')
  helper="$(dirname "$(readlink -f "$0")")/managegpu-cpucap.sh"
  if [ -n "$cmhz" ] && out=$("$helper" "$cmhz" 2>&1); then
    logger -t managegpu-boot "applied CPU clock cap $cmhz MHz"
  else
    logger -t managegpu-boot -p user.err "FAILED to apply CPU clock cap ${cmhz:-?} MHz: $out"
  fi
fi

for _ in $(seq 1 30); do
  nvidia-smi -L >/dev/null 2>&1 && break
  sleep 2
done

if [ "$enabled" = true ]; then
  if out=$(nvidia-smi -lgc "0,$mhz" 2>&1); then
    logger -t managegpu-boot "applied GPU clock cap 0,$mhz"
  else
    logger -t managegpu-boot -p user.err "FAILED to apply GPU clock cap 0,$mhz: $out"
    echo "FAILED to apply GPU clock cap 0,$mhz: $out" >&2
    exit 1
  fi
else
  if out=$(nvidia-smi -rgc 2>&1); then
    logger -t managegpu-boot "cap disabled: clocks reset to stock"
  else
    logger -t managegpu-boot -p user.err "FAILED to reset GPU clocks: $out"
    echo "FAILED to reset GPU clocks: $out" >&2
    exit 1
  fi
fi
