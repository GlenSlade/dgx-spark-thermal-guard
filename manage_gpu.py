#!/usr/bin/env python3
"""ManageGPU core: status and controls for a DGX Spark (GB10).

Components (each read live; see read_status()):

  * CLOCK CAP — `nvidia-smi -lgc 0,<mhz>`. The GB10 has no settable power limit,
    so the clock lock is the lever. It is wiped by every reboot and re-applied by
    managegpu-boot.service from state.json. There is no clean way to read the
    lock back (`clocks.max.sm` always reports 3003 MHz), so state.json is the
    source of truth for whether the cap is meant to be on.
  * THERMAL GUARD — managegpu-guard.service (thermal_guard.py) caps the GPU when
    the hottest acpitz zone reaches its trip temperature. Settings live in
    guard-config.json; what it is enforcing is reported in guard.json.
  * THERMAL LOGGER — managegpu-logger.service (scripts/thermal-logger.sh), a
    1 Hz log that survives a hard power cut. Mode and folder live in
    settings.json.
  * REBOOT / UPDATE BLOCK — masks reboot.target, packagekit.service and
    ctrl-alt-del.target. Mask state is read live from systemctl.
  * UNATTENDED RUN — a preset that blocks reboots and makes sure the guard and
    logger are running, recording what it changed so it can undo exactly that.

Mutating actions shell out through `sudo -n` for exact commands only (see
sudoers.d/managegpu.example); when already root (the guard), they run directly.
Readers fail open: an unreadable value becomes None rather than raising. The one
exception is the thermal guard, which treats "no valid reading" as a reason to cap.

Where things live:
  * code: this folder (the dashboard runs from here, as you). The root services
    run a root-owned copy in /usr/local/lib/dgx-spark-thermal-guard/, installed
    by install.sh, so editing this folder can't change what runs as root.
  * data (state.json, guard-config.json, guard.json, settings.json, ...): this
    folder, or $MANAGEGPU_DATA, which the root units set to point back here.
    Root writes them atomically (temp file + rename, never through a symlink) and
    hands them to the folder's owner.

CLI:  python3 manage_gpu.py status | cap <mhz> | uncap | guard on|off
                            | block | allow | logger start [full|no-gpu]
                            | logger stop | logger boot on|off
                            | unattended start|end | log-dir
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent  # where this code is
DATA = Path(os.environ.get("MANAGEGPU_DATA") or HERE).resolve()  # where the data is
INSTALL_DIR = Path("/usr/local/lib/dgx-spark-thermal-guard")  # root-owned copy for the services
ROOT_FILES = ("thermal_guard.py", "manage_gpu.py", "managegpu-boot.sh", "managegpu-cpucap.sh")
UNIT_DIR = Path("/usr/local/lib/systemd/system")
STATE_FILE = DATA / "state.json"
SETTINGS_FILE = DATA / "settings.json"
UNATTENDED_FILE = DATA / "unattended.json"

# The three systemd units whose masking blocks reboots/updates.
GUARD_UNITS = ("reboot.target", "packagekit.service", "ctrl-alt-del.target")
BOOT_UNIT = "managegpu-boot.service"
GUARD_UNIT = "managegpu-guard.service"
LOGGER_UNIT = "managegpu-logger.service"

DEFAULT_MHZ = 1800  # the guard's GPU cap
DEFAULT_CPU_MHZ = 2000  # the guard's CPU cap: the fast X925 cores run up to 3900, the A725s 2808
CARD_GPU_MHZ = 2200  # what the GPU cap card offers before any cap has been set
CARD_CPU_MHZ = 2400  # what the CPU cap card offers before any cap has been set
WEAK_CPU_MHZ = 3600  # a guard CPU cap at or above this barely slows the fast cores
MIN_MHZ, MAX_MHZ = 400, 3003  # hardware bounds for validation
IDLE_MHZ = 600  # below this the GPU is simply idle (it drops to ~200 MHz)
WARM_C = 80.0

# Thermal-guard settings, written by the dashboard, re-read by the guard (root)
# within a second. Only two validated numbers are ever taken from it.
GUARD_CONFIG = DATA / "guard-config.json"
GUARD_FILE = DATA / "guard.json"
GUARD_TEMP_MIN, GUARD_TEMP_MAX = 50.0, 95.0  # °C; 95-97 is the danger band on GB10
# Allowed, but probably not protective: flagged on the dashboard.
WEAK_TRIP_C, WEAK_CAP_MHZ = 92.0, 2400  # above 92 °C leaves little margin; ~2460 is what it sustains anyway

THERMAL_ROOT = Path("/sys/class/thermal")
HWMON_ROOT = Path("/sys/class/hwmon")
FAN_MAX_RPM = 30000
FAN_ZERO_RETRIES = 3     # re-reads of a 0 before believing it
FAN_ZERO_PAUSE_S = 0.1  # anything above is a bad read
ZONE_MIN_C, ZONE_MAX_C = -20.0, 150.0  # anything outside this is a bad read, not a temperature

LOGGER_MODES = ("full", "no-gpu")
# partnerdiag re-expands its --log path in a nested `bash -c`, and the logger and
# dashboard pass the folder around too: keep it to plain characters.
SAFE_PATH_RE = re.compile(r"/[A-Za-z0-9_./+-]*")
SUDOERS_HINT = "needs the sudo rule: see sudoers.d/managegpu.example"


# --------------------------------------------------------------------------- #
# small helpers (fail-open)                                                    #
# --------------------------------------------------------------------------- #
def _sudo(argv: list[str]) -> list[str]:
    """argv via `sudo -n`, or as-is when already root (the guard)."""
    return list(argv) if os.geteuid() == 0 else ["sudo", "-n", *argv]


def _run(argv: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess:
    """Run argv, capturing output. Never raises, and never blocks past ~timeout + 1 s.

    subprocess.run(timeout=) kills the child and then waits for it, which blocks
    forever if the child is stuck in the driver (nvidia-smi under memory
    exhaustion did exactly that, and the guard's watchdog killed it). Here a
    child that won't die after the kill is abandoned instead, so the caller
    keeps running. Returns 124 on a timeout.
    """
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))
    try:
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=1)
            why = f"timed out after {timeout:g} s"
        except subprocess.TimeoutExpired:
            for pipe in (proc.stdout, proc.stderr):  # don't leak two fds per stuck call
                with contextlib.suppress(OSError):
                    pipe.close()
            why = f"timed out after {timeout:g} s and would not die (stuck in the kernel?); abandoned"
        return subprocess.CompletedProcess(argv, 124, "", why)
    except subprocess.SubprocessError as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))


def _result(cp: subprocess.CompletedProcess, ok_msg: str) -> dict:
    if cp.returncode == 0:
        return {"ok": True, "detail": ok_msg}
    return {"ok": False, "detail": (cp.stderr or cp.stdout or "command failed").strip()}


def _summarize(steps: list[tuple[str, dict]], name: str) -> dict:
    failed = [f"{k}: {v['detail']}" for k, v in steps if not v["ok"]]
    if failed:
        return {"ok": False, "detail": f"{name} partial — " + "; ".join(failed)}
    done = [k for k, _ in steps]
    return {"ok": True, "detail": f"{name}: " + (", ".join(done) if done else "nothing to change")}


def _write_json(path: Path, obj) -> None:
    """Atomic, symlink-safe write: a fresh temp file in the same folder, then rename.

    mkstemp creates the temp file exclusively (O_EXCL), and the rename replaces
    whatever is at `path`, a symlink included, without following it. When run as
    root, the result is handed to the folder's owner so the dashboard can keep
    managing it. Raises OSError on failure.
    """
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        # Mode and owner are set on the open file, never by path: in a folder the
        # user can write to, the temp path could be swapped for a symlink between
        # mkstemp and a path-based chown, pointing root's chown at any file.
        os.fchmod(fd, 0o644)
        if os.geteuid() == 0:
            st = os.stat(path.parent)
            os.fchown(fd, st.st_uid, st.st_gid)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(obj, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


MAX_JSON_BYTES = 64 * 1024


def _read_json(path: Path):
    """Read a small JSON file, or None. Safe for root to call on user-writable paths.

    It refuses symlinks (O_NOFOLLOW), FIFOs and devices (it needs a regular
    file, opened non-blocking), and anything over 64 KiB. A FIFO would otherwise
    block the guard's loop, and a symlink to /dev/zero would make it allocate
    without limit. Deeply nested JSON (RecursionError) also gives None.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON_BYTES:
            return None
        data = os.read(fd, MAX_JSON_BYTES + 1)
        if len(data) > MAX_JSON_BYTES:
            return None
        return json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)


def _sys_load() -> dict:
    """Driver-independent load figures for trip records: never touches nvidia-smi.

    load1: 1-minute load average (CPU work queued); mem_psi_avg10: share of the
    last 10 s that tasks stalled on memory; memavail_gib: MemAvailable. Nones if
    unreadable.
    """
    out: dict = {"load1": None, "mem_psi_avg10": None, "memavail_gib": None}
    with contextlib.suppress(OSError, ValueError, IndexError):
        out["load1"] = float(Path("/proc/loadavg").read_text().split()[0])
    with contextlib.suppress(OSError, ValueError, IndexError):
        some = Path("/proc/pressure/memory").read_text().splitlines()[0]
        out["mem_psi_avg10"] = float(some.split("avg10=")[1].split()[0])
    with contextlib.suppress(OSError, ValueError, IndexError):
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                out["memavail_gib"] = round(int(line.split()[1]) / 1048576, 1)
                break
    return out


def _query_gpu() -> dict:
    """Live GPU readout via nvidia-smi; fail-open (Nones on any error)."""
    fields = "temperature.gpu,power.draw,utilization.gpu,clocks.sm"
    out = _run(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
               timeout=5).stdout.strip().split("\n")[0]
    parts = [p.strip() for p in out.split(",")]
    if len(parts) != 4:
        parts = ["", "", "", ""]

    def num(v: str, conv):  # one "[N/A]" nulls only its own field
        try:
            return conv(float(v))
        except (ValueError, OverflowError):  # "[N/A]", or "inf"
            return None
    return {"gpu_temp_c": num(parts[0], int), "power_w": num(parts[1], float),
            "util_pct": num(parts[2], int), "clock_sm_mhz": num(parts[3], int)}


_gpu_name: str | None = None


def gpu_name() -> str | None:
    global _gpu_name
    if _gpu_name is None:
        out = _run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], timeout=5)
        _gpu_name = out.stdout.strip().split("\n")[0] if out.returncode == 0 else ""
    return _gpu_name or None


def zone_readings(root: Path = THERMAL_ROOT) -> list[float]:
    """Valid readings (°C) of the acpitz thermal zones, or of all zones if none is acpitz.

    Each zone is read on its own, so one unreadable or nonsensical zone is
    skipped instead of spoiling the rest.
    """
    zones = sorted(root.glob("thermal_zone*"))

    def ztype(z: Path) -> str:
        try:
            return (z / "type").read_text().strip()
        except OSError:
            return ""
    acpi = [z for z in zones if ztype(z) == "acpitz"]
    out = []
    for z in acpi or zones:
        try:
            c = int((z / "temp").read_text().strip()) / 1000.0
        except (OSError, ValueError):
            continue
        if ZONE_MIN_C <= c <= ZONE_MAX_C:
            out.append(c)
    return out


def fan_speeds(root: Path = HWMON_ROOT) -> list[int | None]:
    """Fan speeds in RPM from every hwmon fan*_input, in a stable order.

    Sorted by the fan's device path, not the hwmon number, which can change
    between boots. An unreadable or nonsensical fan gives None in its place.
    A 0 is read again, up to FAN_ZERO_RETRIES times with a short pause: with
    several readers at once (logger, dashboard), the firmware now and then
    answers 0 for a spinning fan, sometimes twice back to back. A fan that has
    really stopped reads 0 every time, and shows 0.
    An empty list means the kernel exposes no fans. Read-only: the firmware
    controls the fans, and nothing here writes to them.
    """
    found = []
    for f in root.glob("hwmon*/fan*_input"):
        try:
            dev = str((f.parent / "device").resolve())
        except OSError:
            dev = str(f.parent)
        found.append((dev, f.name, f))
    out: list[int | None] = []
    def read(f: Path) -> int | None:
        try:
            return int(f.read_text().strip())
        except (OSError, ValueError):
            return None
    for _, _, f in sorted(found):
        v = read(f)
        for _ in range(FAN_ZERO_RETRIES):
            if v != 0:
                break
            time.sleep(FAN_ZERO_PAUSE_S)
            v = read(f)
        out.append(v if v is not None and 0 <= v <= FAN_MAX_RPM else None)
    return out


def _hottest_zone_c(root: Path = THERMAL_ROOT) -> float | None:
    """Hottest valid acpitz reading in °C, or None if there is none."""
    v = zone_readings(root)
    return max(v) if v else None


def _unit_masked(unit: str) -> bool | None:
    """True if systemd unit is masked, False if not, None if unknowable."""
    r = _run(["systemctl", "is-enabled", unit])
    text = (r.stdout + r.stderr).strip().split("\n")[0].strip()
    return None if not text else text == "masked"


def _unit_enabled(unit: str) -> bool:
    return _run(["systemctl", "is-enabled", unit]).stdout.strip() == "enabled"


def _unit_active(unit: str) -> bool:
    return _run(["systemctl", "is-active", unit]).stdout.strip() == "active"


def _unit_prop(unit: str, prop: str) -> str:
    return _run(["systemctl", "show", "-p", prop, "--value", unit]).stdout.strip()


def _systemctl(verb: str, unit: str, *extra: str) -> dict:
    past = {"stop": "stopped", "start": "started", "restart": "restarted",
            "enable": "enabled", "disable": "disabled", "mask": "masked", "unmask": "unmasked"}
    return _result(_run(_sudo(["systemctl", verb, *extra, unit])),
                   f"{unit} {past.get(verb, verb)}")


# --------------------------------------------------------------------------- #
# settings (log folder, logger mode)                                           #
# --------------------------------------------------------------------------- #
def load_settings() -> dict:
    raw = _read_json(SETTINGS_FILE)
    s = raw if isinstance(raw, dict) else {}
    mode = s.get("logger_mode") if s.get("logger_mode") in LOGGER_MODES else "full"
    folder = s.get("log_dir")
    if not (isinstance(folder, str) and SAFE_PATH_RE.fullmatch(folder)):
        folder = str(DATA / "logs")
    return {"log_dir": folder, "logger_mode": mode}


def log_dir() -> Path:
    """MANAGEGPU_LOG_DIR overrides settings.json; default <folder>/logs."""
    return Path(os.environ.get("MANAGEGPU_LOG_DIR") or load_settings()["log_dir"]).expanduser()


def save_settings(log_dir_value: str | None = None, logger_mode: str | None = None) -> dict:
    s = load_settings()
    if log_dir_value is not None:
        p = str(Path(str(log_dir_value).strip()).expanduser())
        if not SAFE_PATH_RE.fullmatch(p):
            return {"ok": False, "detail": "log folder must be an absolute path of plain characters "
                                           "(letters, digits, _ . / + -): no spaces, $ or quotes"}
        try:
            Path(p).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return {"ok": False, "detail": f"cannot create {p}: {e}"}
        if not os.access(p, os.W_OK):
            return {"ok": False, "detail": f"{p} is not writable by {os.environ.get('USER', 'you')}"}
        s["log_dir"] = p
    if logger_mode is not None:
        if logger_mode not in LOGGER_MODES:
            return {"ok": False, "detail": f"logger mode must be one of {LOGGER_MODES}"}
        s["logger_mode"] = logger_mode
    try:
        _write_json(SETTINGS_FILE, s)
    except OSError as e:
        return {"ok": False, "detail": f"could not save settings: {e}"}
    return {"ok": True, "detail": f"settings saved (log folder {s['log_dir']}, logger {s['logger_mode']})"}


# --------------------------------------------------------------------------- #
# sudo capabilities (read-only probes)                                         #
# --------------------------------------------------------------------------- #
# Emergency power-off (see emergency_poweroff): the exact command, and the
# words the page must send with it.
POWEROFF_CONFIRM = "POWER OFF"
POWEROFF_ARGV = ["systemctl", "poweroff", "--no-block", "--check-inhibitors=no"]

CAPABILITIES = {
    "cap": [["nvidia-smi", "-lgc", "0,1800"], ["nvidia-smi", "-rgc"]],
    "block": [["systemctl", "mask", "reboot.target"], ["systemctl", "unmask", "reboot.target"]],
    "guard": [["systemctl", "enable", "--now", GUARD_UNIT], ["systemctl", "disable", "--now", GUARD_UNIT],
              ["systemctl", "enable", GUARD_UNIT], ["systemctl", "start", GUARD_UNIT]],
    "logger": [["systemctl", "restart", LOGGER_UNIT], ["systemctl", "stop", LOGGER_UNIT],
               ["systemctl", "enable", LOGGER_UNIT], ["systemctl", "disable", LOGGER_UNIT]],
    "diag": [["systemctl", "stop", "ollama.service"], ["systemctl", "stop", GUARD_UNIT],
             ["systemctl", "mask", "--runtime", GUARD_UNIT]],
    # start/end an unattended run: everything unattended_start/_end may call
    "unattended": [["systemctl", "mask", "reboot.target"], ["systemctl", "unmask", "reboot.target"],
                   ["systemctl", "enable", GUARD_UNIT], ["systemctl", "start", GUARD_UNIT],
                   ["systemctl", "stop", GUARD_UNIT], ["systemctl", "disable", GUARD_UNIT],
                   ["systemctl", "enable", LOGGER_UNIT], ["systemctl", "restart", LOGGER_UNIT],
                   ["systemctl", "stop", LOGGER_UNIT], ["systemctl", "disable", LOGGER_UNIT]],
    "cpucap": [[str(INSTALL_DIR / "managegpu-cpucap.sh"), "2400"],
               [str(INSTALL_DIR / "managegpu-cpucap.sh"), "off"]],
    "power": [POWEROFF_ARGV],  # checked with sudo -l only: never run here
}
CAP_LABEL = {"cap": "set/remove the GPU clock cap", "cpucap": "set/remove the CPU clock cap", "block": "block/allow reboots",
             "guard": "turn the guard on/off", "logger": "start/stop the logger",
             "diag": "field-diagnostic prepare/undo", "unattended": "start/end an unattended run",
             "power": "emergency power-off"}
_cap_cache: tuple[float, dict] | None = None


def capabilities() -> dict:
    """{group: {ok, why}} for each group of sudo commands the dashboard runs. Cached 60 s."""
    global _cap_cache
    if _cap_cache and time.monotonic() - _cap_cache[0] < 60:
        return _cap_cache[1]
    out = {}
    for group, cmds in CAPABILITIES.items():
        ok = True
        for argv in cmds:
            exe = shutil.which(argv[0]) or argv[0]
            if _run(["sudo", "-n", "-l", exe, *argv[1:]], timeout=5).returncode != 0:
                ok = False
                break
        out[group] = {"ok": ok, "why": "" if ok else SUDOERS_HINT}
    _cap_cache = (time.monotonic(), out)
    return out


# --------------------------------------------------------------------------- #
# state file (source of truth for the cap)                                     #
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    """The cap record, type-checked: a hand-edited or damaged file falls back to defaults."""
    raw = _read_json(STATE_FILE)
    s = raw if isinstance(raw, dict) else {}
    mhz = s.get("clock_cap_mhz")
    if isinstance(mhz, bool) or not isinstance(mhz, int) or not (MIN_MHZ <= mhz <= MAX_MHZ):
        mhz = CARD_GPU_MHZ
    by = s.get("set_by") if s.get("set_by") in ("guard", "user") else "user"
    at = s.get("set_at") if isinstance(s.get("set_at"), str) else None
    return {"clock_cap_mhz": mhz, "cap_enabled": s.get("cap_enabled") is True,
            "set_by": by, "set_at": at}


def save_state(state: dict) -> None:
    """Write state.json atomically. Raises OSError."""
    _write_json(STATE_FILE, state)


def _record_cap(enabled: bool, mhz: int | None, by: str, hw_detail: str) -> dict:
    """Save the cap record after the hardware change already succeeded."""
    s = load_state()
    s["cap_enabled"] = enabled
    if mhz is not None:
        s["clock_cap_mhz"] = mhz
    s["set_by"], s["set_at"] = by, datetime.now().isoformat(timespec="seconds")
    try:
        save_state(s)
    except OSError as e:
        return {"ok": False, "hw_ok": True,
                "detail": f"{hw_detail}, but {STATE_FILE.name} was not updated ({e}), "
                          "so the dashboard and the next boot won't know"}
    return {"ok": True, "hw_ok": True, "detail": hw_detail}


# --------------------------------------------------------------------------- #
# clock cap                                                                    #
# --------------------------------------------------------------------------- #
def set_clock_cap(mhz: int, by: str = "user") -> dict:
    """Cap the GPU clock and record it. `hw_ok` says whether the GPU itself changed."""
    mhz = int(mhz)
    if not (MIN_MHZ <= mhz <= MAX_MHZ):
        return {"ok": False, "hw_ok": False, "detail": f"cap must be {MIN_MHZ}-{MAX_MHZ} MHz"}
    res = _result(_run(_sudo(["nvidia-smi", "-lgc", f"0,{mhz}"])), f"GPU clock capped at {mhz} MHz")
    if not res["ok"]:
        return {**res, "hw_ok": False}
    return _record_cap(True, mhz, by, res["detail"])


def remove_clock_cap(by: str = "user") -> dict:
    res = _result(_run(_sudo(["nvidia-smi", "-rgc"])), "GPU clock back to stock")
    if not res["ok"]:
        return {**res, "hw_ok": False}
    return _record_cap(False, None, by, res["detail"])


# --------------------------------------------------------------------------- #
# CPU clock cap                                                                #
# --------------------------------------------------------------------------- #
# CPU load heats the same SoC as the GPU, and a GPU cap does nothing for it.
# cpufreq's scaling_max_freq is the lever. The GB10 has two core types: ten
# Cortex-X925 (1378-3900 MHz) and ten A725 (338-2808 MHz). One cap is applied
# to every core, clamped to each core's range, so a cap above 2808 MHz slows
# only the X925s. The root-owned helper writes the values; cpu-state.json
# records the setting, and the boot service re-applies it after a reboot.
CPUFREQ = Path("/sys/devices/system/cpu/cpufreq")
CPU_STATE_FILE = DATA / "cpu-state.json"
CPUCAP_HELPER = INSTALL_DIR / "managegpu-cpucap.sh"
CPU_FALLBACK_RANGE = (1000, 3900)
CPU_CAP_FLOOR = 1000  # the helper and the sudo rule take four digits


def _cpu_list(cpus: list[int]) -> str:
    """[5,6,7,8,9,15,16] -> "5-9,15-16"."""
    out, run = [], []
    for c in sorted(cpus):
        if run and c == run[-1] + 1:
            run.append(c)
        else:
            if run:
                out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
            run = [c]
    if run:
        out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
    return ",".join(out)


def cpu_clusters() -> list[dict]:
    """One entry per core type (grouped by hardware maximum), fastest first.

    max_mhz/min_mhz: the hardware range; limit_mhz: the current cap (highest
    among those cores); avg_mhz: their average actual speed just now.
    """
    groups: dict[int, dict] = {}
    for p in sorted(CPUFREQ.glob("policy*")):
        try:
            hi = int((p / "cpuinfo_max_freq").read_text()) // 1000
            lo = int((p / "cpuinfo_min_freq").read_text()) // 1000
            lim = int((p / "scaling_max_freq").read_text()) // 1000
            cpus = [int(c) for c in (p / "related_cpus").read_text().split()]
        except (OSError, ValueError):
            continue
        # Actual average speed. An idle core answers "try again" (EAGAIN, which
        # Python surfaces as a TypeError) and is left out. scaling_cur_freq is
        # no substitute: it shows the requested speed, not the real one.
        avg = None
        with contextlib.suppress(OSError, ValueError, TypeError):
            avg = int((p / "cpuinfo_avg_freq").read_text()) // 1000
        g = groups.setdefault(hi, {"max_mhz": hi, "min_mhz": lo, "cpus": [], "limits": [], "avgs": []})
        g["cpus"] += cpus
        g["limits"].append(lim)
        if avg is not None:
            g["avgs"].append(avg)
    out = []
    for hi in sorted(groups, reverse=True):
        g = groups[hi]
        out.append({"cpus": _cpu_list(g["cpus"]), "count": len(g["cpus"]),
                    "max_mhz": g["max_mhz"], "min_mhz": g["min_mhz"],
                    "limit_mhz": max(g["limits"]),
                    "avg_mhz": round(sum(g["avgs"]) / len(g["avgs"])) if g["avgs"] else None})
    return out


def cpu_cap_range(clusters: list[dict] | None = None) -> tuple[int, int]:
    """(lowest, highest) cap that can be set.

    The low end is 1000 MHz (or the slowest core's floor, if higher). A cap
    under a core type's own floor holds those cores at their floor: on the
    GB10, a 1200 MHz cap leaves the X925s at 1378 MHz and the A725s at 1200.
    """
    cl = cpu_clusters() if clusters is None else clusters
    if not cl:
        return CPU_FALLBACK_RANGE
    lo = max(CPU_CAP_FLOOR, min(c["min_mhz"] for c in cl))
    return (-(-lo // 100) * 100, max(c["max_mhz"] for c in cl))


def load_cpu_state() -> dict:
    raw = _read_json(CPU_STATE_FILE)
    s = raw if isinstance(raw, dict) else {}
    mhz = s.get("cap_mhz")
    if isinstance(mhz, bool) or not isinstance(mhz, int) or not (1000 <= mhz <= 9999):
        mhz = CARD_CPU_MHZ
    return {"cap_enabled": s.get("cap_enabled") is True, "cap_mhz": mhz,
            "set_by": s.get("set_by") if s.get("set_by") in ("guard", "user") else "user",
            "set_at": s.get("set_at") if isinstance(s.get("set_at"), str) else None}


def _cpucap_run(arg: str, ok_msg: str) -> dict:
    if not CPUCAP_HELPER.exists():
        return {"ok": False, "detail": f"{CPUCAP_HELPER} isn't installed: run sudo {HERE / 'install.sh'}"}
    return _result(_run(_sudo([str(CPUCAP_HELPER), arg])), ok_msg)


def _record_cpu_cap(enabled: bool, mhz: int | None, detail: str, by: str = "user") -> dict:
    s = load_cpu_state()
    s["cap_enabled"] = enabled
    if mhz is not None:
        s["cap_mhz"] = mhz
    s["set_by"], s["set_at"] = by, datetime.now().isoformat(timespec="seconds")
    try:
        _write_json(CPU_STATE_FILE, s)
    except OSError as e:
        return {"ok": False, "hw_ok": True,
                "detail": f"{detail}, but {CPU_STATE_FILE.name} was not updated ({e}), "
                          "so the dashboard and the next boot won't know"}
    return {"ok": True, "hw_ok": True, "detail": detail}


def set_cpu_cap(mhz, by: str = "user") -> dict:
    """Cap every core. `hw_ok` says whether the cores themselves changed."""
    mhz = int(mhz)
    lo, hi = cpu_cap_range()
    if not (lo <= mhz <= hi):
        return {"ok": False, "hw_ok": False, "detail": f"CPU cap must be {lo}-{hi} MHz"}
    res = _cpucap_run(str(mhz), f"CPU cores capped at {mhz} MHz")
    return _record_cpu_cap(True, mhz, res["detail"], by) if res["ok"] else {**res, "hw_ok": False}


def remove_cpu_cap(by: str = "user") -> dict:
    res = _cpucap_run("off", "CPU cores back to full speed")
    return _record_cpu_cap(False, None, res["detail"], by) if res["ok"] else {**res, "hw_ok": False}


def cpu_status() -> dict:
    cl = cpu_clusters()
    st = load_cpu_state()
    lo, hi = cpu_cap_range(cl)
    load1 = _sys_load()["load1"]
    # What the kernel limits should be, given cpu-state.json.
    mismatch = []
    for c in cl:
        want = min(max(st["cap_mhz"], c["min_mhz"]), c["max_mhz"]) if st["cap_enabled"] else c["max_mhz"]
        if abs(c["limit_mhz"] - want) > 1:
            mismatch.append(f"cores {c['cpus']} limited to {c['limit_mhz']} MHz, expected {want}")
    return {"enabled": st["cap_enabled"], "mhz": st["cap_mhz"], "range": [lo, hi],
            "clusters": cl, "load1": load1, "ncpu": os.cpu_count(), "mismatch": mismatch}


# --------------------------------------------------------------------------- #
# emergency power-off (by hand only)                                           #
# --------------------------------------------------------------------------- #


def emergency_poweroff(confirm) -> dict:
    """Clean but forced power-off, started only by a person pressing the button.

    NOTHING calls this automatically: not the guard, not an alert, not a
    timer. Clean: systemd stops every service in order, syncs and unmounts the
    file systems, then powers off. Forced: inhibitor locks (an app or session
    asking to delay) are ignored, and a program that won't stop is killed after
    systemd's per-service limit (90 s by default). It does not depend on
    reboot.target, so the reboot block doesn't get in the way. The box stays
    off until its power button is pressed.
    """
    if confirm != POWEROFF_CONFIRM:
        return {"ok": False, "detail": f'not confirmed: type "{POWEROFF_CONFIRM}" to power off'}
    _run(["sync"], timeout=20)
    return _result(_run(_sudo(POWEROFF_ARGV), timeout=15),
                   "powering off now (clean shutdown, inhibitors ignored)")


# --------------------------------------------------------------------------- #
# reboot / update block                                                        #
# --------------------------------------------------------------------------- #
def set_mask(unit: str, on: bool) -> dict:
    if unit not in GUARD_UNITS:
        return {"ok": False, "detail": f"unknown unit {unit!r}"}
    # A running PackageKit is deliberately not stopped: that could interrupt an
    # install mid-transaction. Masked, it finishes its current task and then
    # can't be started again; reboots are blocked by reboot.target's mask anyway.
    return _systemctl("mask" if on else "unmask", unit)


def block_all() -> dict:
    steps = [(f"masked {u}", set_mask(u, True)) for u in GUARD_UNITS if not _unit_masked(u)]
    return _summarize(steps, "reboots/updates blocked")


def allow_all() -> dict:
    steps = [(f"unmasked {u}", set_mask(u, False)) for u in GUARD_UNITS if _unit_masked(u)]
    return _summarize(steps, "reboots/updates allowed")


# --------------------------------------------------------------------------- #
# thermal guard                                                                #
# --------------------------------------------------------------------------- #
def set_guard_enabled(on: bool) -> dict:
    """Turn the thermal guard on or off, persistently (survives reboots)."""
    res = _systemctl("enable" if on else "disable", GUARD_UNIT, "--now")
    if res["ok"]:
        res["detail"] = ("thermal guard on (also at boot)" if on
                         else "thermal guard off (stays off after reboots)")
    return res


def validate_guard_config(threshold_c, mhz, cpu_mhz=DEFAULT_CPU_MHZ) -> tuple[float, int, int] | str:
    """(threshold, GPU MHz, CPU MHz) if valid, else an error message."""
    try:
        t, m, c = float(threshold_c), int(mhz), int(cpu_mhz)
    except (TypeError, ValueError, OverflowError):
        return "threshold and MHz must be numbers"
    if not (GUARD_TEMP_MIN <= t <= GUARD_TEMP_MAX):
        return f"trip temperature must be {GUARD_TEMP_MIN:.0f}-{GUARD_TEMP_MAX:.0f} °C"
    if not (MIN_MHZ <= m <= MAX_MHZ):
        return f"GPU cap must be {MIN_MHZ}-{MAX_MHZ} MHz"
    lo, hi = cpu_cap_range()
    if not (lo <= c <= hi):
        return f"CPU cap must be {lo}-{hi} MHz"
    return t, m, c


def guard_settings_warning(threshold_c, mhz, cpu_mhz=DEFAULT_CPU_MHZ) -> str | None:
    """A warning when valid guard settings probably wouldn't protect the box."""
    try:
        t, m, c = float(threshold_c), int(mhz), int(cpu_mhz)
    except (TypeError, ValueError, OverflowError):
        return None
    why = []
    if t > WEAK_TRIP_C:
        why.append(f"a {t:g} °C trip leaves little margin below the 95-97 °C danger band")
    if m >= WEAK_CAP_MHZ:
        why.append(f"a {m} MHz cap barely slows the GPU (it sustains about 2460 MHz uncapped)")
    if c >= WEAK_CPU_MHZ:
        why.append(f"a {c} MHz CPU cap barely slows the fast cores (they run at up to 3900 MHz)")
    return ("These guard settings may not protect the box: " + "; and ".join(why) + ".") if why else None


def load_guard_config() -> dict | None:
    """The saved guard settings, or None if absent/invalid."""
    raw = _read_json(GUARD_CONFIG)
    if not isinstance(raw, dict):
        return None
    # cpu_cap_mhz arrived later: a file without it gets the default
    v = validate_guard_config(raw.get("threshold_c"), raw.get("cap_mhz"),
                              raw.get("cpu_cap_mhz", DEFAULT_CPU_MHZ))
    return None if isinstance(v, str) else {"threshold_c": v[0], "cap_mhz": v[1], "cpu_cap_mhz": v[2]}


def set_guard_config(threshold_c, mhz, cpu_mhz=DEFAULT_CPU_MHZ) -> dict:
    """Save new guard settings and wait (up to 3 s) for the guard to confirm them."""
    v = validate_guard_config(threshold_c, mhz, cpu_mhz)
    if isinstance(v, str):
        return {"ok": False, "detail": v}
    t, m, c = v
    try:
        _write_json(GUARD_CONFIG, {"threshold_c": t, "cap_mhz": m, "cpu_cap_mhz": c})
    except OSError as e:
        return {"ok": False, "detail": f"could not save {GUARD_CONFIG.name}: {e}"}
    want = f"trip at {t:g} °C, cap the GPU to {m} MHz and the CPU to {c} MHz"
    if not _unit_active(GUARD_UNIT):
        return {"ok": True, "detail": f"saved ({want}); the guard is off, so it applies when it starts"}
    for _ in range(30):
        info = _read_json(GUARD_FILE) or {}
        try:
            if (float(info.get("threshold_c")) == t and int(info.get("cap_mhz")) == m
                    and int(info.get("cpu_cap_mhz")) == c):
                return {"ok": True, "detail": f"guard now set to {want}"}
        except (TypeError, ValueError):
            pass
        time.sleep(0.1)
    return {"ok": False, "detail": f"saved ({want}) but the guard hasn't confirmed it; "
                                   "check journalctl -u managegpu-guard"}


# --------------------------------------------------------------------------- #
# thermal logger                                                               #
# --------------------------------------------------------------------------- #
def _logger_current_file() -> Path | None:
    d = log_dir()
    try:
        logs = sorted(d.glob("thermal-*.log"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    return logs[-1] if logs else None


def logger_start(mode: str | None = None) -> dict:
    """(Re)start the logger, optionally switching mode. Each start opens a new file."""
    if mode is not None:
        r = save_settings(logger_mode=mode)
        if not r["ok"]:
            return r
    res = _systemctl("restart", LOGGER_UNIT)
    if res["ok"]:
        res["detail"] = f"logger running ({load_settings()['logger_mode']} mode) into {log_dir()}"
    return res


def logger_stop() -> dict:
    return _systemctl("stop", LOGGER_UNIT)


def logger_boot(on: bool) -> dict:
    res = _systemctl("enable" if on else "disable", LOGGER_UNIT)
    if res["ok"]:
        res["detail"] = "logger will start at boot" if on else "logger won't start at boot"
    return res


def _logger_status() -> dict:
    installed = bool(_unit_prop(LOGGER_UNIT, "FragmentPath"))
    active = _unit_active(LOGGER_UNIT)
    pid = _unit_prop(LOGGER_UNIT, "MainPID")
    mode = None
    if active and pid and pid != "0":
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
            mode = "no-gpu" if "--no-gpu" in cmd else ("full" if "thermal-logger" in cmd else None)
        except OSError:
            pass
    f = _logger_current_file() if active else None
    since = _unit_prop(LOGGER_UNIT, "ActiveEnterTimestamp") if active else ""
    return {
        "installed": installed, "active": active, "enabled": _unit_enabled(LOGGER_UNIT),
        "mode": mode, "configured_mode": load_settings()["logger_mode"],
        "log_dir": str(log_dir()), "file": str(f) if f else None,
        "size_kb": (f.stat().st_size // 1024) if f and f.exists() else None,
        "since": since or None,
    }


# --------------------------------------------------------------------------- #
# unattended-run preset                                                        #
# --------------------------------------------------------------------------- #
def unattended_start() -> dict:
    """Block reboots; make sure guard and logger run now AND start at boot (a power
    cut mid-run must not leave the box unguarded or unlogged). Each change is
    recorded separately so unattended_end() reverses exactly that."""
    if UNATTENDED_FILE.exists():
        return {"ok": False, "detail": "an unattended run is already active; end it first"}
    rec = {"time": datetime.now().isoformat(timespec="seconds"), "masked": [],
           "guard_enabled": False, "guard_started": False,
           "logger_enabled": False, "logger_started": False}
    steps = []
    for u in GUARD_UNITS:
        if not _unit_masked(u):
            r = set_mask(u, True)
            steps.append((f"masked {u}", r))
            if r["ok"]:
                rec["masked"].append(u)
    for unit, key in ((GUARD_UNIT, "guard"), (LOGGER_UNIT, "logger")):
        if not _unit_enabled(unit):
            r = _systemctl("enable", unit)
            steps.append((f"{key} on at boot", r))
            rec[f"{key}_enabled"] = r["ok"]
        if not _unit_active(unit):
            r = logger_start() if key == "logger" else _systemctl("start", unit)
            steps.append((f"{key} started", r))
            rec[f"{key}_started"] = r["ok"]
    try:
        _write_json(UNATTENDED_FILE, rec)
    except OSError as e:
        steps.append(("record saved", {"ok": False, "detail": f"could not save {UNATTENDED_FILE.name}: {e}"}))
    return _summarize(steps, "unattended run started")


def unattended_end() -> dict:
    rec = _read_json(UNATTENDED_FILE)
    if not isinstance(rec, dict):
        return {"ok": False, "detail": "no unattended run is active"}
    steps = [(f"unmasked {u}", set_mask(u, False)) for u in rec.get("masked", [])]
    for unit, key in ((GUARD_UNIT, "guard"), (LOGGER_UNIT, "logger")):
        if rec.get(f"{key}_started"):
            steps.append((f"{key} stopped again", _systemctl("stop", unit)))
        if rec.get(f"{key}_enabled"):
            steps.append((f"{key} off at boot again", _systemctl("disable", unit)))
    res = _summarize(steps, "unattended run ended")
    if res["ok"]:
        UNATTENDED_FILE.unlink(missing_ok=True)
    return res


# --------------------------------------------------------------------------- #
# setup checks and inventory                                                   #
# --------------------------------------------------------------------------- #
def _unit_env(unit: str) -> dict:
    out = {}
    for kv in _unit_prop(unit, "Environment").split():
        k, _, v = kv.partition("=")
        out[k] = v
    return out


def _service_check(unit: str, installer: str, need_enabled: bool, root: bool = False) -> dict:
    frag = _unit_prop(unit, "FragmentPath")
    if not frag:
        return {"ok": False, "label": unit, "detail": "not installed",
                "fix": f"sudo {HERE / installer}"}
    execstart = _unit_prop(unit, "ExecStart")
    if root:  # runs the root-owned copy; its data folder must be this one
        if str(INSTALL_DIR) + "/" not in execstart:
            return {"ok": False, "label": unit,
                    "detail": "installed the old way (root runs files from your folder)",
                    "fix": f"sudo {HERE / 'install.sh'}"}
        data = _unit_env(unit).get("MANAGEGPU_DATA", "")
        if data != str(DATA):
            return {"ok": False, "label": unit,
                    "detail": f"uses data in {data or 'another folder'}, not this folder (was the folder moved?)",
                    "fix": f"sudo {HERE / 'install.sh'}"}
    elif str(HERE) + "/" not in execstart:
        m = re.search(r"argv\[\]=([^;]*)", execstart)
        scripts = [a for a in (m.group(1).split() if m else []) if a.endswith((".py", ".sh"))]
        d = Path(scripts[0]).parent if scripts else None
        where = str(d.parent if d and d.name == "scripts" else d) if d else "another location"
        return {"ok": False, "label": unit,
                "detail": f"points at {where}, not this folder (was the folder moved?)",
                "fix": f"sudo {HERE / installer}"}
    if need_enabled and not _unit_enabled(unit):
        return {"ok": False, "label": unit, "detail": "installed but not enabled at boot",
                "fix": f"sudo systemctl enable --now {unit}"}
    if unit == BOOT_UNIT and _unit_prop(unit, "Result") not in ("success", ""):
        return {"ok": False, "label": unit,
                "detail": "failed at the last boot: the cap setting may not have been applied",
                "fix": f"journalctl -b -u {unit}"}
    return {"ok": True, "label": unit, "detail": "installed" + (", enabled" if need_enabled else ""),
            "fix": ""}


def _sha256(p: Path) -> str | None:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return None


def root_copy_check() -> dict | None:
    """Is the root-owned copy the services run the same as this folder's files?"""
    if not INSTALL_DIR.is_dir():
        return None
    stale = [f for f in ROOT_FILES if _sha256(HERE / f) != _sha256(INSTALL_DIR / f)]
    if stale:
        return {"ok": False, "label": "installed copy",
                "detail": f"{', '.join(stale)} in {INSTALL_DIR} differ from this folder "
                          "(updated with git pull?): the services still run the old code",
                "fix": f"sudo {HERE / 'install.sh'}"}
    return {"ok": True, "label": "installed copy", "detail": f"{INSTALL_DIR} matches this folder", "fix": ""}


def setup_checks() -> list[dict]:
    checks = []
    smi = shutil.which("nvidia-smi")
    checks.append({"ok": bool(smi), "label": "nvidia-smi",
                   "detail": smi or "not found", "fix": "" if smi else "install the NVIDIA driver"})
    name = gpu_name()
    gb10 = bool(name and "GB10" in name)
    checks.append({"ok": gb10, "label": "GPU", "detail": name or "unknown",
                   "fix": "" if gb10 else "built and tested for the DGX Spark (GB10); defaults may not suit this GPU"})
    checks.append(_service_check(BOOT_UNIT, "install-boot-service.sh", need_enabled=True, root=True))
    # The guard's on/off is a user choice (its card shows it), so only installation
    # and folder are checked here.
    checks.append(_service_check(GUARD_UNIT, "install-guard-service.sh", need_enabled=False, root=True))
    checks.append(_service_check(LOGGER_UNIT, "install-logger-service.sh", need_enabled=False))
    rc = root_copy_check()
    if rc:
        checks.append(rc)
    caps = capabilities()
    for group, c in caps.items():
        checks.append({"ok": c["ok"], "label": f"sudo: {CAP_LABEL[group]}",
                       "detail": "allowed" if c["ok"] else "not allowed",
                       "fix": "" if c["ok"] else SUDOERS_HINT})
    return checks


def installed_inventory() -> list[dict]:
    """Everything ManageGPU can put on the system, with its current state."""
    masked = [u for u in GUARD_UNITS if _unit_masked(u)]
    yn = lambda b, yes, no: yes if b else no  # noqa: E731
    out = []
    for unit in (GUARD_UNIT, BOOT_UNIT, LOGGER_UNIT):
        frag = _unit_prop(unit, "FragmentPath")
        out.append({"item": unit, "where": frag or str(UNIT_DIR),
                    "state": yn(bool(frag), "installed", "not installed")})
    out += [
        {"item": "root-owned copy of the guard", "where": str(INSTALL_DIR),
         "state": yn(INSTALL_DIR.is_dir(), "installed", "not installed")},
        {"item": "GPU clock cap", "where": "nvidia-smi -lgc",
         "state": yn(load_state()["cap_enabled"], "on", "off")},
        {"item": "CPU clock cap", "where": "cpufreq scaling_max_freq",
         "state": yn(load_cpu_state()["cap_enabled"], "on", "off")},
        {"item": "reboot/update masks", "where": ", ".join(masked) or "reboot.target etc.",
         "state": yn(bool(masked), "masked", "none masked")},
        {"item": "sudoers rule", "where": "/etc/sudoers.d/managegpu",
         "state": yn(Path("/etc/sudoers.d/managegpu").exists(), "installed", "not installed")},
    ]
    return out


# --------------------------------------------------------------------------- #
# status                                                                       #
# --------------------------------------------------------------------------- #
# After `nvidia-smi -lgc`, the reported SM clock keeps showing the old clock for
# a while (6-17 s seen) although power falls within a second: the cap is in
# force, the reading lags. Neither the guard nor the dashboard trusts the clock
# reading until this long after a cap is set (or after boot, when
# managegpu-boot.service re-applies it).
CLOCK_LAG_S = 30.0


def _uptime_s() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def clock_over_cap_alert(state: dict, clk, now: datetime | None = None,
                         uptime_s: float | None = None) -> dict | None:
    """The "GPU running above the cap" alert, or None (also None while the reading may lag)."""
    if not (state["cap_enabled"] and clk and clk > int(state["clock_cap_mhz"]) + 50):
        return None
    now = now or datetime.now()
    try:
        age = (now - datetime.fromisoformat(state["set_at"])).total_seconds() if state.get("set_at") else None
    except ValueError:
        age = None
    if (age is not None and 0 <= age < CLOCK_LAG_S) or (uptime_s is not None and uptime_s < CLOCK_LAG_S + 90):
        return None
    return {"level": "bad", "text": f"state.json says capped at {state['clock_cap_mhz']} MHz, "
            f"but the GPU is running at {clk} MHz. Apply the cap again."}


def read_status() -> dict:
    state = load_state()
    gpu = _query_gpu()
    zone = _hottest_zone_c()
    masks = {u: _unit_masked(u) for u in GUARD_UNITS}
    guard_info = _read_json(GUARD_FILE) or {}
    guard = {
        "active": _unit_active(GUARD_UNIT), "enabled": _unit_enabled(GUARD_UNIT),
        "threshold_c": guard_info.get("threshold_c"), "cap_mhz": guard_info.get("cap_mhz"),
        "cpu_cap_mhz": guard_info.get("cpu_cap_mhz"),
        "config": load_guard_config(), "last_trip": guard_info.get("last_trip"),
    }
    logger = _logger_status()
    unattended = _read_json(UNATTENDED_FILE)
    setup = setup_checks()
    cpu = cpu_status()
    trip_c = guard["threshold_c"] or (guard["config"] or {}).get("threshold_c") or 90.0

    alerts = []
    if masks.get("reboot.target"):
        alerts.append({"level": "warn", "text": "Reboots are blocked: the restart button and "
                       "`sudo reboot` do nothing. Use `sudo poweroff`, or Allow reboots below."})
    t = guard["last_trip"]
    if zone is None:
        alerts.append({"level": "bad", "text": "No valid thermal-zone reading. The guard can't see "
                       "the temperature, so it caps the GPU and CPU as a precaution."})
    se = guard_info.get("sensor_error")
    if se and guard["active"]:
        alerts.append({"level": "bad", "text": f"The guard lost its temperature reading at "
                       f"{str(se.get('time', '?')).replace('T', ' ')} and capped the GPU and CPU to be safe."})
    sh = guard_info.get("still_hot")
    if sh and guard["active"]:
        alerts.append({"level": "bad", "text": f"Still hot after the cap: hottest zone "
                       f"{sh.get('zone_c', 0):.0f} °C at {str(sh.get('time', '?')).replace('T', ' ')}. "
                       f"{sh.get('why', '')}"
                       + (f" The guard lowered the caps (GPU {sh['stepped_down_to']} MHz, "
                          f"CPU {sh.get('cpu_stepped_down_to') or 'unchanged'})."
                          if sh.get("stepped_down_to") or sh.get("cpu_stepped_down_to") else "")
                       + f" CPU load {sh.get('load1', '?')}, memory pressure {sh.get('mem_psi_avg10', '?')} %."
                       " Reduce the load now: the caps slow it down, but a heavy enough load can "
                       "keep heating the chip even capped."})
    cpu_st = load_cpu_state()
    by_guard = [what for what, on in (("GPU", state["cap_enabled"] and state["set_by"] == "guard"),
                                      ("CPU", cpu_st["cap_enabled"] and cpu_st["set_by"] == "guard")) if on]
    if t and by_guard:
        alerts.append({"level": "warn",
                       "actions": (["uncap"] if "GPU" in by_guard else []) + (["cpuuncap"] if "CPU" in by_guard else []),
                       "text": f"The guard capped the {' and '.join(by_guard)} at {t.get('time', '?').replace('T', ' ')} "
                               f"(hottest zone {t.get('zone_c') or 0:.0f} °C). Each cap stays until you "
                               "remove or change it, here or on its card."})
    eff = guard["config"] or {}
    weak = guard_settings_warning(eff.get("threshold_c"), eff.get("cap_mhz"),
                                  eff.get("cpu_cap_mhz", DEFAULT_CPU_MHZ))
    guard["warning"] = weak
    if weak and guard["active"]:
        alerts.append({"level": "warn", "text": weak})
    if guard["active"] is False and bool(_unit_prop(GUARD_UNIT, "FragmentPath")):
        alerts.append({"level": "warn", "text": "The thermal guard is off: nothing will cap the GPU "
                       "or CPU automatically if the chip overheats."})
    un = unattended if isinstance(unattended, dict) else None
    if un and not logger["active"]:
        alerts.append({"level": "bad", "text": "An unattended run is active but the thermal logger "
                       "isn't running: start it on the Logger card, or nothing records the run."})
    if un and not guard["active"]:
        alerts.append({"level": "bad", "text": "An unattended run is active but the thermal guard "
                       "isn't running: turn it on."})
    clk = gpu.get("clock_sm_mhz")
    over = clock_over_cap_alert(state, clk, uptime_s=_uptime_s())
    if over:
        alerts.append(over)
    if cpu["mismatch"]:
        alerts.append({"level": "bad" if cpu["enabled"] else "warn",
                       "text": ("The CPU cap isn't in force: " if cpu["enabled"]
                                else "Something other than this dashboard has limited the CPU: ")
                               + "; ".join(cpu["mismatch"]) + "."
                               + (" Apply the CPU cap again." if cpu["enabled"]
                                  else " Remove CPU cap resets every core to full speed.")})
    for c in setup:
        if not c["ok"]:
            alerts.append({"level": "bad", "text": f"Setup: {c['label']}: {c['detail']}."
                           + (f" Fix: {c['fix']}" if c["fix"] else "")})

    if zone is not None and zone >= trip_c:
        badge = "hot"
    elif any(a["level"] == "bad" for a in alerts):
        badge = "attention"
    elif zone is not None and zone >= WARM_C:
        badge = "warm"
    else:
        badge = "ok"

    return {
        "host": socket.gethostname(),
        "gpu_name": gpu_name(),
        "badge": badge,
        "alerts": alerts,
        "metrics": {"hottest_zone_c": zone, **gpu, "fans_rpm": fan_speeds(), "idle": bool(clk is not None and clk < IDLE_MHZ),
                    "warm_c": WARM_C, "trip_c": trip_c},
        "cap": {"enabled": state["cap_enabled"], "mhz": state["clock_cap_mhz"]},
        "cpu": cpu,
        "guard": guard,
        "logger": logger,
        "masks": masks,
        "unattended": unattended if isinstance(unattended, dict) else None,
        "can": capabilities(),
        "setup": setup,
        "installed": installed_inventory(),
        "settings": load_settings(),
        "uninstall_cmds": [f"{HERE / 'uninstall.sh'} --dry-run", f"sudo {HERE / 'uninstall.sh'}"],
    }


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #
USAGE = ("usage: manage_gpu.py status | cap <mhz> | uncap | cpucap <mhz> | cpuuncap\n"
         "                     | guard on|off | block | allow\n"
         "                     | logger start [full|no-gpu] | logger stop | logger boot on|off\n"
         "                     | unattended start|end | log-dir")


def _cli(argv: list[str]) -> int:
    cmd, rest = (argv[0], argv[1:]) if argv else ("status", [])
    if cmd == "status":
        print(json.dumps(read_status(), indent=2))
        return 0
    if cmd == "log-dir":
        print(log_dir())
        return 0
    if cmd == "logger-args":  # used by thermal-logger.sh --from-settings
        print(load_settings()["logger_mode"])
        print(log_dir())
        return 0
    r = None
    if cmd == "cap" and rest:
        r = set_clock_cap(int(rest[0]))
    elif cmd == "cpucap" and rest:
        r = set_cpu_cap(int(rest[0]))
    elif cmd == "cpuuncap":
        r = remove_cpu_cap()
    elif cmd == "uncap":
        r = remove_clock_cap()
    elif cmd == "guard" and rest[:1] in (["on"], ["off"]):
        r = set_guard_enabled(rest[0] == "on")
    elif cmd == "block":
        r = block_all()
    elif cmd == "allow":
        r = allow_all()
    elif cmd == "logger" and rest[:1] == ["start"]:
        r = logger_start(rest[1] if len(rest) > 1 else None)
    elif cmd == "logger" and rest[:1] == ["stop"]:
        r = logger_stop()
    elif cmd == "logger" and rest[:1] == ["boot"] and rest[1:2] in (["on"], ["off"]):
        r = logger_boot(rest[1] == "on")
    elif cmd == "unattended" and rest[:1] == ["start"]:
        r = unattended_start()
    elif cmd == "unattended" and rest[:1] == ["end"]:
        r = unattended_end()
    if r is None:
        print(USAGE, file=sys.stderr)
        return 2
    print(r["detail"])
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
