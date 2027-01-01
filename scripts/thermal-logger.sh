#!/usr/bin/env bash
# Log GPU + SoC thermals once a second to a file that survives a hard power cut.
#
# Appends line by line and syncs every 5 s, so whatever reached disk stays there
# even if the box loses power. That makes it the record to read after an
# unexplained power-off: the last lines show whether temperatures were climbing.
#
#   scripts/thermal-logger.sh [--no-gpu] [output-file]
#   scripts/thermal-logger.sh --from-settings     (how managegpu-logger.service runs it)
#
# Default output: $MANAGEGPU_LOG_DIR/thermal-<timestamp>.log
# (MANAGEGPU_LOG_DIR defaults to <repo>/logs).
#
# Fan speeds, where the kernel exposes them (hwmon fan*_input; on a DGX Spark
# the two ACPI fans), go in a last field tagged fan=<rpm>,<rpm>. They are read
# from sysfs only, in both modes. The firmware runs the fans; this only
# watches them, and never writes anything.
#
# A bad read never stops it: an unreadable zone is logged as NA. In full mode
# nvidia-smi runs in a separate background poller, one call at a time, so a
# hung driver can't hold up the zone readings: the line is written on time
# with the last GPU reading, or NA once that is more than 5 s old. (Under
# memory exhaustion nvidia-smi hung outright, and an inline call silenced the
# whole log for the last 85 s before a freeze.)
#
# --no-gpu  Read ONLY sysfs (acpitz zones + nvme). Never touches /dev/nvidia*.
#           REQUIRED alongside NVIDIA's field diagnostic (partnerdiag). The
#           default mode shells out to nvidia-smi every second; each call opens
#           /dev/nvidia* and auto-reloads nvidia_uvm, which re-pins the nvidia
#           module and makes partnerdiag's driver unload fail before any test
#           runs. sysfs needs no driver, and the acpitz zones are the readings
#           that matter for power-off events.
#
# --from-settings  read mode and folder from settings.json (via manage_gpu.py)
#           and re-exec with explicit arguments, so the running command line
#           always shows the real mode (the partnerdiag preflight checks it).
#
# Normally run by managegpu-logger.service (install-logger-service.sh), which
# the dashboard's Logger card starts, stops and sets to start at boot.
set -u

REPO="$(dirname "$(dirname "$(readlink -f "$0")")")"

if [ "${1:-}" = "--from-settings" ]; then
  { read -r mode; read -r dir; } < <(python3 "$REPO/manage_gpu.py" logger-args)
  export MANAGEGPU_LOG_DIR="$dir"
  if [ "$mode" = "no-gpu" ]; then exec "$0" --no-gpu; else exec "$0"; fi
fi

use_gpu=1
if [ "${1:-}" = "--no-gpu" ]; then
  use_gpu=0
  shift
fi

LOG_DIR="${MANAGEGPU_LOG_DIR:-$REPO/logs}"
OUT="${1:-$LOG_DIR/thermal-$(date +%Y%m%d-%H%M%S).log}"
mkdir -p "$(dirname "$OUT")"
# Two starts in the same second must not share a file (it happened, and the
# mixed headers confused the results parser): add the PID if the name is taken.
# The create is atomic (noclobber), so even simultaneous starts can't collide.
if [ -z "${1:-}" ] && ! ( set -C; : > "$OUT" ) 2>/dev/null; then OUT="${OUT%.log}-$$.log"; fi

# Zone types up front so the bare numbers below are interpretable later.
zone_types=""
for z in /sys/class/thermal/thermal_zone*/type; do
  [ -r "$z" ] || continue
  zone_types="${zone_types}$(cat "$z" 2>/dev/null),"
done

# Fan inputs, found once, in a stable order: by the fan's device path rather
# than the hwmon number, which can change between boots.
fan_files=""
fan_names=""
while read -r dev f; do
  [ -n "$f" ] || continue
  fan_files="${fan_files} $f"
  fan_names="${fan_names}$(basename "$dev"),"
done < <(
  for f in /sys/class/hwmon/hwmon*/fan*_input; do
    [ -r "$f" ] || continue
    printf '%s %s\n' "$(readlink -f "$(dirname "$f")/device" 2>/dev/null || dirname "$f")" "$f"
  done | sort
)

{
  echo "# $(hostname) thermal log, 1 Hz, started $(date -Is)"
  if [ "$use_gpu" -eq 1 ]; then
    echo "# mode: full (nvidia-smi + sysfs) — NOT SAFE alongside partnerdiag"
    echo "# columns: iso_time gpu_temp_C,power_W,sm_clock_MHz,util_pct thermal_zones_C..."
  else
    echo "# mode: no-gpu (sysfs only, /dev/nvidia* untouched) — safe alongside partnerdiag"
    echo "# columns: iso_time thermal_zones_C... nvme_C..."
  fi
  echo "# thermal_zone types: ${zone_types:-none}"
  if [ -n "$fan_files" ]; then
    echo "# fans: ${fan_names} (rpm), last field fan=..."
  fi
} >> "$OUT"

# millideg <file>: whole °C, or NA if the read fails or isn't a number.
millideg() {
  local v
  v=$(cat "$1" 2>/dev/null) || v=""
  if [[ "$v" =~ ^-?[0-9]+$ ]]; then printf '%s' "$(( v / 1000 ))"; else printf 'NA'; fi
}

# Full mode: poll the GPU in the background into a small cache file, one call
# at a time. timeout -k gives a stuck nvidia-smi 1 s after the TERM before KILL.
if [ "$use_gpu" -eq 1 ]; then
  CACHE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/managegpu-logger.XXXXXX")
  GPU_CACHE="$CACHE_DIR/gpu"
  (
    while true; do
      g=$(timeout -k 1 3 nvidia-smi --query-gpu=temperature.gpu,power.draw,clocks.sm,utilization.gpu \
          --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d ' ')
      printf '%s %s\n' "$(date +%s)" "${g:-NA}" > "$GPU_CACHE.tmp" && mv -f "$GPU_CACHE.tmp" "$GPU_CACHE"
      sleep 1
    done
  ) &
  POLLER=$!
  trap 'kill "$POLLER" 2>/dev/null; rm -rf "$CACHE_DIR"' EXIT
  trap 'exit 0' TERM INT
fi

# " fan=<rpm>,<rpm>" (NA for an unreadable fan), or nothing if there are no fans.
fans_now() {
  [ -n "$fan_files" ] || return 0
  local f v out=""
  for f in $fan_files; do
    v=$(cat "$f" 2>/dev/null) || v=""
    # A 0 can be a collision with another reader; a stopped fan reads 0 twice.
    [ "$v" = 0 ] && { v=$(cat "$f" 2>/dev/null) || v=""; }
    [[ "$v" =~ ^[0-9]+$ ]] || v=NA
    out="${out:+$out,}$v"
  done
  printf ' fan=%s' "$out"
}

# The last GPU reading if it is at most 5 s old, else NA.
gpu_now() {
  local t g
  [ -r "$GPU_CACHE" ] && read -r t g 2>/dev/null < "$GPU_CACHE" || { printf 'NA'; return; }
  if [[ "$t" =~ ^[0-9]+$ ]] && [ $(( $(date +%s) - t )) -le 5 ]; then printf '%s' "${g:-NA}"; else printf 'NA'; fi
}

i=0
while true; do
  ts=$(date -Is)

  zones=""
  for z in /sys/class/thermal/thermal_zone*/temp; do
    [ -r "$z" ] || continue
    zones="${zones}$(millideg "$z"),"
  done

  if [ "$use_gpu" -eq 1 ]; then
    echo "$ts $(gpu_now) ${zones:-NA}$(fans_now)" >> "$OUT"
  else
    # nvme sits on the same board and tracks the enclosure, so it is a useful
    # second opinion when the GPU's own sensors are unavailable.
    nvme=""
    for t in /sys/class/hwmon/hwmon*/temp*_input; do
      [ -r "$t" ] || continue
      [ "$(cat "$(dirname "$t")/name" 2>/dev/null)" = "nvme" ] || continue
      nvme="${nvme}$(millideg "$t"),"
    done
    echo "$ts ${zones:-NA} ${nvme:-NA}$(fans_now)" >> "$OUT"
  fi

  # Push to disk regularly; the whole point is surviving an abrupt power loss.
  i=$((i + 1))
  if [ $((i % 5)) -eq 0 ]; then sync -d "$OUT" 2>/dev/null || sync; fi

  sleep 1
done
