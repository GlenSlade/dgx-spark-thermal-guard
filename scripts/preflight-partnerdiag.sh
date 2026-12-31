#!/usr/bin/env bash
# Check that the box is ready for NVIDIA's field diagnostic (`partnerdiag
# --field`, from the dgx-spark-fieldiag package). Read-only: it never starts
# the diagnostic and changes nothing.
#
# ⚠️ The field diagnostic is DESIGNED TO HARD-POWER-OFF the machine. Back up
# first. See docs/field-diagnostic.md for the full procedure.
#
#   scripts/preflight-partnerdiag.sh [--backups-confirmed] [--stage gui|console] [--tsv]
#
#   --backups-confirmed  you have a current backup (the backup check fails without it)
#   --stage console      default: the final check, run at the text console after
#                        `sudo init 3` and after starting the logger
#   --stage gui          for use from the desktop/dashboard before `init 3`: checks
#                        that can only pass at the console report LATER, not FAIL
#   --tsv                machine-readable output: STATUS<TAB>id<TAB>message, with
#                        hint lines as HINT<TAB><TAB>text (used by the dashboard)
#
# Exit 0 = ready (or, with --stage gui, ready apart from the LATER items).
set -u

DIR="$(dirname "$(readlink -f "$0")")"
REPO="$(dirname "$DIR")"

stage=console; tsv=0; backups=0
while [ $# -gt 0 ]; do
  case "$1" in
    --stage) stage="$2"; shift 2 ;;
    --tsv) tsv=1; shift ;;
    --backups-confirmed) backups=1; shift ;;
    -h|--help) sed -n 2,19p "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
case "$stage" in gui|console) ;; *) echo "--stage must be gui or console" >&2; exit 2 ;; esac

fail=0
emit() {  # status id message
  if [ "$tsv" -eq 1 ]; then
    printf '%s\t%s\t%s\n' "$1" "$2" "$3"
  else
    case "$1" in
      OK)    printf '  \033[32mOK\033[0m    %s\n' "$3" ;;
      FAIL)  printf '  \033[31mFAIL\033[0m  %s\n' "$3" ;;
      LATER) printf '  LATER %s\n' "$3" ;;
      *)     printf '  %-5s %s\n' "$1" "$3" ;;
    esac
  fi
}
ok()   { emit OK "$1" "$2"; }
bad()  { emit FAIL "$1" "$2"; fail=1; }
warn() { emit WARN "$1" "$2"; }
hint() { if [ "$tsv" -eq 1 ]; then printf 'HINT\t\t%s\n' "$1"; else printf '          %s\n' "$1"; fi; }
# Console-only checks: under --stage gui, report LATER and skip the check.
later() {  # id message -> returns 0 (skip) under gui stage
  if [ "$stage" = gui ]; then emit LATER "$1" "$2"; return 0; fi
  return 1
}

[ "$tsv" -eq 1 ] || { echo "partnerdiag pre-flight ($stage stage)"; echo; }

# --- Secure Boot ------------------------------------------------------------
# partnerdiag builds and loads its own kernel module (mods.ko) on every run.
# Under Secure Boot the kernel refuses it ("Key was rejected by service") and no
# test runs. The fieldiag User Guide says to disable Secure Boot in UEFI setup.
# Re-enable it after you are done.
sb=$(mokutil --sb-state 2>/dev/null)
case "$sb" in
  *disabled*) ok secureboot "Secure Boot disabled" ;;
  *enabled*)
    bad secureboot "Secure Boot is ENABLED — mods.ko will be rejected, no test will run"
    hint "Disable it in UEFI setup: sudo systemctl reboot --firmware-setup"
    hint "Security -> Secure Boot -> Disabled, save, reboot. Re-enable it afterwards." ;;
  *)
    warn secureboot "could not read Secure Boot state (mokutil said: ${sb:-nothing})"
    hint "check by hand: mokutil --sb-state — it must say disabled" ;;
esac

# --- Clock cap ----------------------------------------------------------------
# A capped GPU runs cooler and can pass the thermal tests falsely.
if grep -q '"cap_enabled"[[:space:]]*:[[:space:]]*true' "$REPO/state.json" 2>/dev/null; then
  bad cap "GPU clock cap is ON — a capped run can pass the thermal tests falsely"
  hint "Remove it: python3 manage_gpu.py uncap   (or the dashboard's Return to stock)"
else
  ok cap "GPU clock cap is off (state.json)"
fi

# A CPU cap lowers the SoC's heat too, so it can flatter the thermal tests.
if grep -q '"cap_enabled"[[:space:]]*:[[:space:]]*true' "$REPO/cpu-state.json" 2>/dev/null; then
  bad cpucap "CPU clock cap is ON — a capped run can pass the thermal tests falsely"
  hint "Remove it: python3 manage_gpu.py cpuuncap   (or the dashboard's Prepare)"
else
  ok cpucap "CPU clock cap is off (cpu-state.json)"
fi

# --- Thermal guard ------------------------------------------------------------
# It would cap the GPU mid-test, and once hot it calls nvidia-smi, which reloads
# nvidia_uvm and blocks partnerdiag's driver unload.
if [ "$(systemctl is-active managegpu-guard.service 2>/dev/null)" = "active" ]; then
  bad guard "thermal guard is RUNNING — it would cap the GPU mid-test"
  hint "Use the dashboard's Prepare, or: sudo systemctl mask --runtime managegpu-guard && sudo systemctl stop managegpu-guard"
  hint "(the runtime mask keeps sudo init 3 from restarting it, and clears at the next reboot)"
else
  ok guard "thermal guard (managegpu-guard) is stopped"
fi

# --- GPU compute consumers ------------------------------------------------------
if systemctl is-active ollama >/dev/null 2>&1; then
  bad ollama "ollama is running — it holds the GPU"
  hint "sudo systemctl stop ollama"
else
  ok ollama "ollama not running"
fi

# --- Backups ------------------------------------------------------------------
if [ "$backups" -eq 1 ]; then
  ok backups "backups confirmed (--backups-confirmed)"
elif [ "$stage" = gui ]; then
  warn backups "make sure you have a current backup; confirm at the console with --backups-confirmed"
else
  bad backups "backups not confirmed — this test is designed to hard-power-off the box"
  hint "Back up, then re-run with --backups-confirmed"
fi

# --- Warm re-run detection -------------------------------------------------------
# partnerdiag stops systemd-udevd and the nvidia services on its way in, and an
# aborted run leaves them stopped. The User Guide says to power cycle before
# re-running after an interruption; a stopped udevd is the tell.
if [ "$(systemctl is-active systemd-udevd 2>/dev/null)" = "active" ]; then
  ok udevd "systemd-udevd running (box has been cycled since any previous attempt)"
else
  bad udevd "systemd-udevd is DOWN — leftover teardown from an aborted partnerdiag"
  hint "Power cycle first: sudo poweroff, then power on by hand."
fi

# --- Display stack ----------------------------------------------------------------
# The display holds the GPU, so partnerdiag cannot unload the driver.
if ! later display "display manager must be down (sudo init 3)"; then
  if [ "$(systemctl is-active gdm 2>/dev/null)" = "active" ] || \
     [ "$(systemctl is-active gdm3 2>/dev/null)" = "active" ]; then
    bad display "gdm is ACTIVE — the display holds the GPU"
    hint "sudo init 3"
  else
    ok display "display manager is down"
  fi
fi

# --- nvidia-persistenced ------------------------------------------------------------
# Its job is to hold the driver open, which blocks partnerdiag's rmmod. It is
# enabled at boot, so it must be re-checked on every attempt.
if ! later persistenced "nvidia-persistenced must be stopped"; then
  if [ "$(systemctl is-active nvidia-persistenced 2>/dev/null)" = "active" ]; then
    bad persistenced "nvidia-persistenced is running — it pins the nvidia module open"
    hint "sudo systemctl stop nvidia-persistenced"
  else
    ok persistenced "nvidia-persistenced stopped"
  fi
fi

# --- Anything holding the nvidia devices ------------------------------------------
# fuser only sees other users' processes as root. Without root an empty answer
# proves nothing, so that case FAILs instead of passing.
if ! later holders "nothing may hold /dev/nvidia* (the dashboard itself does, until closed)"; then
  if [ "$(id -u)" -eq 0 ]; then asroot=""; elif sudo -n true 2>/dev/null; then asroot="sudo -n"; else asroot="none"; fi
  if [ "$asroot" = none ]; then
    bad holders "can't check other processes holding /dev/nvidia* without root"
    hint "Run this preflight with sudo, or run: sudo fuser -v /dev/nvidia*   and confirm it lists nothing"
  else
  pids=""
  for _ in 1 2 3 4 5 6; do
    pids="${pids} $($asroot fuser /dev/nvidia* 2>/dev/null)"
    sleep 0.5
  done
  pids=$(printf '%s' "$pids" | tr -s ' ' '\n' | grep '^[0-9]\+$' | sort -u)
  names=$([ -n "$pids" ] && ps -o comm= -p "$(printf '%s' "$pids" | tr '\n' ',' | sed 's/,$//')" 2>/dev/null | sort -u)
  if [ -z "$names" ]; then
    ok holders "no processes held /dev/nvidia* across a 3 s sample"
  else
    bad holders "process(es) hold /dev/nvidia*: $(printf '%s' "$names" | tr '\n' ' ')"
    case "$names" in
      *nvidia-smi*) hint "nvidia-smi reloads nvidia_uvm on every call and blocks the driver unload."
                    hint "If it's the thermal logger, restart it with --no-gpu (see the logger check)." ;;
      *nvidia-persiste*) hint "That's nvidia-persistenced: sudo systemctl stop nvidia-persistenced" ;;
    esac
  fi
  fi
fi

# --- Module refcounts ------------------------------------------------------------
if ! later drm "nvidia_drm refcount must be 0 (display detached)"; then
  drm=$(lsmod 2>/dev/null | awk '$1=="nvidia_drm"{print $3}')
  mod=$(lsmod 2>/dev/null | awk '$1=="nvidia_modeset"{print $3}')
  if [ "${drm:-0}" = "0" ]; then
    ok drm "nvidia_drm refcount 0"
  else
    bad drm "nvidia_drm refcount ${drm:-?} (nvidia_modeset ${mod:-?}) — display still attached"
  fi
fi

# --- The dashboard server ----------------------------------------------------------
# It renders status with nvidia-smi, so an open browser tab polls the GPU.
if ! later dashboard "the dashboard server must be stopped (it polls nvidia-smi)"; then
  if ss -ltn 2>/dev/null | grep -q '127\.0\.0\.1:8765'; then
    bad dashboard "the dashboard server is running on 127.0.0.1:8765 — it polls nvidia-smi"
    hint "Ctrl-C the terminal running ./run.sh (or: fuser -k -n tcp 8765)"
  else
    ok dashboard "dashboard server not listening on 8765"
  fi
fi

# --- External thermal logger ---------------------------------------------------------
# It survives the power cut that partnerdiag's own log may not, but only in
# --no-gpu mode: the default mode polls nvidia-smi every second, which reloads
# nvidia_uvm and aborts the run before any test executes. managegpu-logger has
# IgnoreOnIsolate, so starting it before `sudo init 3` is fine.
relaunch="python3 $REPO/manage_gpu.py logger start no-gpu   (or the dashboard's Logger card)"
# Checked in both stages: the service survives init 3, so set it before leaving the desktop.
if true; then
  # Read the unit's own main PID rather than pgrep-matching the name: any shell
  # that merely mentions thermal-logger.sh would match and mask the real mode.
  logger_pid=$(systemctl show managegpu-logger -p MainPID --value 2>/dev/null)
  logger_cmd=""
  if [ -n "$logger_pid" ] && [ "$logger_pid" != "0" ]; then
    logger_cmd=$(tr '\0' ' ' < "/proc/$logger_pid/cmdline" 2>/dev/null)
  fi
  if [ "$(systemctl is-active managegpu-logger 2>/dev/null)" != "active" ]; then
    bad logger "thermal logger NOT running — the thermal curve is the point of the run"
    hint "$relaunch"
  elif printf '%s' "$logger_cmd" | grep -q -- '--no-gpu'; then
    ok logger "thermal logger running in --no-gpu mode"
  else
    bad logger "thermal logger is running WITHOUT --no-gpu — it will abort partnerdiag"
    hint "$relaunch"
  fi
fi

if [ "$tsv" -eq 0 ]; then
  echo
  if [ "$fail" -eq 0 ] && [ "$stage" = gui ]; then
    echo "Ready so far. Finish the LATER items at the console, then run this again there."
  elif [ "$fail" -eq 0 ]; then
    echo "READY — safe to run partnerdiag."
  else
    echo "NOT READY — fix the FAIL lines above first." >&2
  fi
fi
exit "$fail"
