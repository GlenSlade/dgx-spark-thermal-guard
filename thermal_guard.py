#!/usr/bin/env python3
"""Thermal guard: cap the GPU and CPU clocks the moment the SoC gets too hot.

Lets the box run uncapped (or at higher caps) while it stays cool, and caps
both the GPU and every CPU core automatically if the hottest acpitz zone
reaches the trip threshold (default 90 °C). Both, because both heat the same
chip: a GPU cap does nothing for CPU load, which on one GB10 took the zones to
95 °C with the GPU idle. Why 90: on that unit gpt-oss:120b at stock clocks
took the zones from ~75 to 94 °C in ~15 s and peaked at 97 °C, the band in
which it had been powering off. Capped at 1800 MHz the same work ran in the
low/mid-70s. Polling at 0.5 s with zones rising ~1.5 °C/s, the caps land about
a second after the trip, leaving several degrees of margin.

Behaviour:
  * Reads only sysfs while cool (no nvidia-smi polling, so it doesn't hold the
    driver open).
  * Trips on 2 of the last 3 readings at or over the line (one stray sample
    doesn't cap anything for good).
  * On a trip it records the trip, caps the CPU (a sysfs write, via
    managegpu-cpucap.sh) and then the GPU (nvidia-smi, which can hang), and
    marks both caps "set by the guard" in cpu-state.json and state.json. The
    dashboard shows them and managegpu-boot.service keeps them after a reboot.
    A cap already at or below the guard's setting is left alone.
  * It never uncaps. Once tripped, each cap stays until you remove or change
    it (its dashboard card, or `manage_gpu.py uncap` / `cpuuncap`). This is
    deliberate: an automatic release would just cycle hot -> capped -> hot.
  * While hot and "capped", it checks at most every 10 s that the caps are
    really in force (the GPU's SM clock, the CPU cores' limits) and re-applies
    them if not, which catches a cap wiped behind the state files' back.
  * Fails safe: if there is no valid temperature reading for 5 s, it caps both
    and reports a sensor error.
  * Second stage: if the zone stays over the line for 60 s after the caps, or
    climbs 5 °C past it, it lowers them once (GPU and CPU both 1200 MHz) and
    raises a critical "still hot" alert. It never powers the box off.

Runs as root under managegpu-guard.service, from the root-owned copy that
install.sh puts in /usr/local/lib/dgx-spark-thermal-guard/. Its data folder
(MANAGEGPU_DATA) is your clone. Records trips to the journal, to guard.json
(read by the dashboard), and with a best-effort desktop notification to the user
who owns the data folder. Pings the systemd watchdog every pass.

    python3 thermal_guard.py [--threshold 90] [--mhz 1800] [--cpu-mhz 2000] [--interval 0.5]

Settings: guard-config.json (written by the dashboard's guard Apply button, or
by install-guard-service.sh) overrides the options and is re-read within
a second of changing, with no restart needed. An invalid file is ignored and
the last good settings stay in force.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import socket
import subprocess
import sys
import time
from datetime import datetime

import manage_gpu as mg

GUARD_FILE = mg.GUARD_FILE
RECHECK_S = 10.0  # min seconds between real-clock checks while hot and "capped"
CLOCK_LAG_S = mg.CLOCK_LAG_S  # after -lgc, nvidia-smi's clocks.sm kept showing the old clock
                              # for ~17 s (power fell within 1 s): don't trust it before this
REASSERT_S = 30.0  # how often the service re-checks that guard.json still describes it
CONSECUTIVE = 2  # readings at/over the line, out of the last WINDOW, before a trip
WINDOW = 3  # "2 of the last 3": a single stray reading can't trip it, a zone swinging
            # across the line every other reading still does
SENSOR_GRACE_S = 5.0  # no valid reading for this long -> cap (fail safe)
STILL_HOT_S = 60.0  # over the line this long after the cap -> "still hot" alert
STILL_HOT_DELTA_C = 5.0  # or this far over the line after the cap settled
SETTLE_S = 5.0  # time the cap gets to bite before the delta rule applies
COOL_C = 3.0  # "still hot" only clears (and its timer only resets) this far under the line
ALERT_EVERY_S = 300.0  # at most one critical notification of each kind per 5 min
STEP_DOWN_MHZ = 1200  # on "still hot", lower the GPU cap once to this (if below the guard's cap)
STEP_DOWN_CPU_MHZ = 1200  # ... and the CPU cap to this (the X925 cores bottom out at 1378)


def log(msg: str) -> None:
    print(msg, flush=True)  # journald captures stdout


TEST_MODE = False  # set by --once / --ignore-config: never touch guard.json


def write_guard(info: dict) -> None:
    if TEST_MODE:
        return
    try:
        mg._write_json(GUARD_FILE, info)
    except OSError as e:
        log(f"could not write {GUARD_FILE}: {e}")


def sd_notify(msg: str) -> None:
    """Tell systemd we're alive (Type=notify + WatchdogSec). No-op outside systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


def notify(summary: str, body: str) -> None:
    """Best-effort desktop popup in the data-folder owner's session; silent on failure."""
    try:
        st = mg.DATA.stat()
        uid, gid = st.st_uid, st.st_gid
        bus = f"/run/user/{uid}/bus"
        if uid == 0 or not os.path.exists(bus):
            return
        home = pwd.getpwuid(uid).pw_dir
        subprocess.run(
            ["notify-send", "-u", "critical", "-a", "ManageGPU", summary, body],
            env={"DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}", "HOME": home,
                 "PATH": "/usr/bin:/bin"},
            user=uid, group=gid, extra_groups=[],
            capture_output=True, timeout=5, check=False)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        pass


def needs_cap(state: dict, guard_mhz: int) -> bool:
    return not state["cap_enabled"] or int(state["clock_cap_mhz"]) > guard_mhz


def needs_cpu_cap(cpu_state: dict, guard_cpu_mhz: int) -> bool:
    return not cpu_state["cap_enabled"] or int(cpu_state["cap_mhz"]) > guard_cpu_mhz


def new_tracker(now: float) -> dict:
    return {"hot_n": 0, "recent": [], "hot_since": None, "last_valid": now, "sensor_error": False,
            "capped_at": None, "last_still_hot": float("-inf"), "still_hot": False}


def decide(zone: float | None, now: float, threshold: float, st: dict) -> list[str]:
    """Pure decision step: update tracker `st` for this reading and return actions.

    Actions:
      "sensor_fail"  no valid reading for SENSOR_GRACE_S: cap as a precaution
      "sensor_ok"    readings are back after a sensor failure
      "hot"          CONSECUTIVE of the last WINDOW readings at/over the line: cap
      "still_hot"    over the line STILL_HOT_S after the cap, or STILL_HOT_DELTA_C past it
      "cooled"       COOL_C under the line after a "still hot" alert
    `st["capped_at"]` is set by the caller once the cap is known to be in place.
    """
    acts: list[str] = []
    if zone is None:
        st["hot_n"], st["recent"] = 0, []
        if not st["sensor_error"] and now - st["last_valid"] >= SENSOR_GRACE_S:
            st["sensor_error"] = True
            acts.append("sensor_fail")
        return acts
    st["last_valid"] = now
    if st["sensor_error"]:
        st["sensor_error"] = False
        acts.append("sensor_ok")
    st["recent"] = (st["recent"] + [zone >= threshold])[-WINDOW:]
    if zone < threshold:
        st["hot_n"] = 0
        # Zones swing several degrees a second under load. A single dip under
        # the line must not clear "still hot" or restart its timer, or the
        # alert flickers and the 60 s rule never fires: use a hysteresis band.
        if zone < threshold - COOL_C:
            st["hot_since"] = None
            if st["still_hot"]:
                st["still_hot"] = False
                acts.append("cooled")
        return acts
    st["hot_n"] += 1
    if st["hot_since"] is None:
        st["hot_since"] = now
    if sum(st["recent"]) >= CONSECUTIVE:
        acts.append("hot")
    if st["capped_at"] is not None:
        since = max(st["capped_at"], st["hot_since"])
        long_hot = now - since >= STILL_HOT_S
        climbing = zone >= threshold + STILL_HOT_DELTA_C and now - st["capped_at"] >= SETTLE_S
        if (long_hot or climbing) and now - st["last_still_hot"] >= ALERT_EVERY_S:
            st["last_still_hot"], st["still_hot"] = now, True
            acts.append("still_hot")
    return acts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--threshold", type=float, default=90.0, help="trip at this hottest-zone °C")
    ap.add_argument("--mhz", type=int, default=mg.DEFAULT_MHZ, help="GPU cap to apply on trip")
    ap.add_argument("--cpu-mhz", type=int, default=mg.DEFAULT_CPU_MHZ, help="CPU cap to apply on trip")
    ap.add_argument("--interval", type=float, default=0.5, help="poll period, seconds (0.1-5)")
    ap.add_argument("--once", action="store_true",
                    help="exit after the first trip, restoring the previous caps (testing)")
    ap.add_argument("--ignore-config", action="store_true",
                    help="use only the command-line settings, not guard-config.json (testing)")
    a = ap.parse_args()
    v = mg.validate_guard_config(a.threshold, a.mhz, a.cpu_mhz)
    if isinstance(v, str) or not (0.1 <= a.interval <= 5):
        print(f"thermal_guard: {v if isinstance(v, str) else '--interval must be 0.1-5 s'}",
              file=sys.stderr)
        return 2
    global TEST_MODE
    TEST_MODE = a.once or a.ignore_config  # a test run must not overwrite the service's status
    before, before_cpu = mg.load_state(), mg.load_cpu_state()  # --once puts these back afterwards

    info = {
        "armed_since": datetime.now().isoformat(timespec="seconds"),
        "threshold_c": a.threshold,
        "cap_mhz": a.mhz,
        "cpu_cap_mhz": a.cpu_mhz,
        "pid": os.getpid(),
        "last_trip": None,
        "sensor_error": None,
        "still_hot": None,
    }
    prev = mg._read_json(GUARD_FILE)  # keep the previous trip visible across restarts
    if isinstance(prev, dict) and isinstance(prev.get("last_trip"), dict):
        info["last_trip"] = prev["last_trip"]
    cfg_mtime: int | None = -1  # -1 forces a read on the first pass

    def settings() -> str:
        return f"cap the GPU to {a.mhz} MHz and the CPU to {a.cpu_mhz} MHz when hottest zone >= {a.threshold} °C"

    def reload_config() -> None:
        """Pick up guard-config.json if it changed since the last look."""
        nonlocal cfg_mtime
        if a.ignore_config:
            return
        try:
            m = mg.GUARD_CONFIG.stat().st_mtime_ns
        except OSError:
            m = None
        if m == cfg_mtime:
            return
        cfg = mg.load_guard_config() if m is not None else None
        if m is not None and cfg is None:
            if cfg_mtime != m:
                log(f"ignoring invalid {mg.GUARD_CONFIG.name}; keeping: {settings()}")
            cfg_mtime = m
            return
        cfg_mtime = m
        if cfg and (cfg["threshold_c"], cfg["cap_mhz"], cfg["cpu_cap_mhz"]) != (a.threshold, a.mhz, a.cpu_mhz):
            a.threshold, a.mhz, a.cpu_mhz = cfg["threshold_c"], cfg["cap_mhz"], cfg["cpu_cap_mhz"]
            info["threshold_c"], info["cap_mhz"], info["cpu_cap_mhz"] = a.threshold, a.mhz, a.cpu_mhz
            log(f"settings changed: {settings()}")
        write_guard(info)

    reload_config()
    write_guard(info)
    log(f"armed: {settings()} (poll {a.interval}s, data in {mg.DATA})")
    sd_notify("READY=1")

    st = new_tracker(time.monotonic())
    last_check = 0.0  # last real-GPU-clock check
    last_cpu_check = 0.0  # last check that the CPU limits match cpu-state.json
    clock_trusted_at = time.monotonic() + CLOCK_LAG_S  # the boot service may have just capped
    last_fail_alert = float("-inf")
    unsaved_cap = False  # capped the GPU but couldn't save state.json
    unsaved_cpu = False  # capped the CPU but couldn't save cpu-state.json
    stepped_down = False  # the still-hot step-down has been applied for this trip
    last_reassert = time.monotonic()

    def apply_cap(zone: float | None, reason: str, gpu: bool, cpu: bool) -> bool:
        """Cap what's needed, CPU first, then report. True if anything got capped.

        The CPU cap is a sysfs write and can't hang; the GPU cap goes through
        nvidia-smi, which can, so it goes second.
        """
        nonlocal last_fail_alert, unsaved_cap, unsaved_cpu
        # Record the trip before touching anything: if nvidia-smi hangs (it did
        # under memory exhaustion), the journal and guard.json still say why.
        trip = {"time": datetime.now().isoformat(timespec="seconds"), "zone_c": zone,
                "reason": reason, **mg._sys_load(), "ok": None, "detail": "capping…",
                "cpu_ok": None, "cpu_detail": None}
        info["last_trip"] = trip
        write_guard(info)
        log(f"TRIPPING {json.dumps(trip)}")
        done, failed = [], []
        if cpu:
            rc = mg.set_cpu_cap(a.cpu_mhz, by="guard")
            trip.update(cpu_ok=rc["hw_ok"], cpu_detail=rc["detail"])
            if rc["hw_ok"] and not rc["ok"]:
                unsaved_cpu = True
                log(f"ERROR: {rc['detail']}")
            (done if rc["hw_ok"] else failed).append(
                f"CPU {a.cpu_mhz} MHz" if rc["hw_ok"] else f"CPU: {rc['detail']}")
        else:
            trip["cpu_detail"] = "CPU already capped at or below the guard's setting"
        gpu_info: dict = {}
        if gpu:
            res = mg.set_clock_cap(a.mhz, by="guard")
            gpu_info = mg._query_gpu()
            trip.update(gpu_temp_c=gpu_info.get("gpu_temp_c"), gpu_power_w=gpu_info.get("power_w"),
                        sm_clock_mhz=gpu_info.get("clock_sm_mhz"), ok=res["hw_ok"], detail=res["detail"])
            if res["hw_ok"] and not res["ok"]:
                unsaved_cap = True
                log(f"ERROR: {res['detail']}")
            (done if res["hw_ok"] else failed).append(
                f"GPU {a.mhz} MHz" if res["hw_ok"] else f"GPU: {res['detail']}")
        else:
            trip["detail"] = "GPU already capped at or below the guard's setting"
        write_guard(info)
        log(f"TRIP {json.dumps(trip)}")
        zone_txt = f"Hottest zone {zone:.0f} °C" if zone is not None else "No temperature reading"
        if done:
            notify("Capped: " + ", ".join(done),
                   f"{zone_txt}. Remove or change either cap from the dashboard when ready.")
        if failed and time.monotonic() - last_fail_alert >= ALERT_EVERY_S:
            last_fail_alert = time.monotonic()
            notify("Thermal guard FAILED to cap", f"{zone_txt}. " + "; ".join(failed) + ". Reduce the load now.")
        return bool(done)

    def what_needs_capping(now: float) -> tuple[bool, bool, list[str]]:
        """(cap GPU?, cap CPU?, reasons) given the saved state and, at most every
        RECHECK_S, the real GPU clock and CPU limits."""
        nonlocal last_check, last_cpu_check
        state, cst = mg.load_state(), mg.load_cpu_state()
        why = []
        gpu = needs_cap(state, a.mhz) and not unsaved_cap
        if gpu:
            why.append("GPU uncapped" if not state["cap_enabled"]
                       else f"GPU cap {state['clock_cap_mhz']} MHz above guard")
        elif now - last_check >= RECHECK_S and now >= clock_trusted_at:
            last_check = now
            clk = mg._query_gpu().get("clock_sm_mhz")
            if clk is not None and clk > a.mhz + 50:
                gpu = True
                why.append(f"state says GPU capped but GPU clock speed is {clk} MHz")
        cpu = needs_cpu_cap(cst, a.cpu_mhz) and not unsaved_cpu
        if cpu:
            why.append("CPU uncapped" if not cst["cap_enabled"]
                       else f"CPU cap {cst['cap_mhz']} MHz above guard")
        elif now - last_cpu_check >= RECHECK_S:
            last_cpu_check = now
            mismatch = mg.cpu_status()["mismatch"]
            if mismatch:
                cpu = True
                why.append("CPU cap not in force: " + "; ".join(mismatch))
        return gpu, cpu, why

    while True:
        sd_notify("WATCHDOG=1")
        reload_config()
        if time.monotonic() - last_reassert >= REASSERT_S:
            last_reassert = time.monotonic()
            on_disk = mg._read_json(GUARD_FILE)  # symlink/FIFO/size-safe for root
            if on_disk != info:
                write_guard(info)
        zone = mg._hottest_zone_c()
        now = time.monotonic()
        capped_ok = None
        for act in decide(zone, now, a.threshold, st):
            if act == "sensor_fail":
                log(f"ERROR: no valid thermal-zone reading for {SENSOR_GRACE_S:.0f} s; capping to be safe")
                info["sensor_error"] = {"time": datetime.now().isoformat(timespec="seconds")}
                write_guard(info)
                gpu, cpu, _ = what_needs_capping(now)
                if gpu or cpu:
                    capped_ok = apply_cap(None, "no valid thermal reading", gpu, cpu)
                    if capped_ok:
                        st["capped_at"] = now
                    if gpu:
                        clock_trusted_at = now + CLOCK_LAG_S
            elif act == "sensor_ok":
                log("thermal readings are back")
                info["sensor_error"] = None
                write_guard(info)
            elif act == "hot":
                gpu, cpu, why = what_needs_capping(now)
                if gpu or cpu:
                    capped_ok = apply_cap(zone, "; ".join(why), gpu, cpu)
                    if capped_ok:
                        st["capped_at"] = now
                    if gpu:
                        # The reported SM clock lags the real one by many seconds
                        # after -lgc; checking it straight away re-capped and
                        # logged a second TRIP. Don't read it again until CLOCK_LAG_S.
                        clock_trusted_at = now + CLOCK_LAG_S
                elif st["capped_at"] is None:
                    st["capped_at"] = now  # caps were already in place
            elif act == "still_hot":
                why = ("over the trip for a minute after the cap"
                       if zone < a.threshold + STILL_HOT_DELTA_C
                       else f"{zone - a.threshold:.0f} °C past the trip after the cap")
                info["still_hot"] = {"time": datetime.now().isoformat(timespec="seconds"),
                                     "zone_c": zone, **mg._sys_load(), "why": f"It has been {why}.",
                                     "stepped_down_to": None, "cpu_stepped_down_to": None}
                write_guard(info)
                log(f"STILL HOT {json.dumps(info['still_hot'])}")
                # Second stage: step both caps down once. It never powers anything off.
                steps = []
                if not stepped_down:
                    if STEP_DOWN_CPU_MHZ < a.cpu_mhz and not unsaved_cpu:
                        rc = mg.set_cpu_cap(STEP_DOWN_CPU_MHZ, by="guard")
                        log(f"STEP DOWN CPU to {STEP_DOWN_CPU_MHZ} MHz: {rc['detail']}")
                        if rc["hw_ok"]:
                            info["still_hot"]["cpu_stepped_down_to"] = STEP_DOWN_CPU_MHZ
                            steps.append(f"CPU {STEP_DOWN_CPU_MHZ} MHz")
                    if STEP_DOWN_MHZ < a.mhz and not unsaved_cap:
                        r = mg.set_clock_cap(STEP_DOWN_MHZ, by="guard")
                        log(f"STEP DOWN GPU to {STEP_DOWN_MHZ} MHz: {r['detail']}")
                        if r["hw_ok"]:
                            info["still_hot"]["stepped_down_to"] = STEP_DOWN_MHZ
                            steps.append(f"GPU {STEP_DOWN_MHZ} MHz")
                    stepped_down = bool(steps)
                    write_guard(info)
                step = f" Caps lowered: {', '.join(steps)}." if steps else ""
                notify("Still hot after the caps",
                       f"Hottest zone {zone:.0f} °C: {why}.{step} Reduce the load now: "
                       "a heavy enough load can keep heating the chip even capped.")
            elif act == "cooled":
                log(f"cooled below {a.threshold - COOL_C:g} °C")
                info["still_hot"] = None
                write_guard(info)
        if (not mg.load_state()["cap_enabled"] and not mg.load_cpu_state()["cap_enabled"]
                and not unsaved_cap and not unsaved_cpu):
            st["capped_at"] = None  # both caps removed: a new trip starts the clock again
            stepped_down = False
        if capped_ok is not None and a.once:
            if before["cap_enabled"]:
                r = mg.set_clock_cap(before["clock_cap_mhz"], by=before["set_by"])
            else:
                r = mg.remove_clock_cap(by=before["set_by"])
            if before_cpu["cap_enabled"]:
                rc = mg.set_cpu_cap(before_cpu["cap_mhz"], by=before_cpu["set_by"])
            else:
                rc = mg.remove_cpu_cap(by=before_cpu["set_by"])
            # The calls above put the hardware back; also put back the records
            # exactly (a removal keeps the guard's MHz as the saved value).
            try:
                mg.save_state(before)
                mg._write_json(mg.CPU_STATE_FILE, before_cpu)
            except OSError as e:
                log(f"test: could not restore the state files: {e}")
            log(f"test: restored the previous caps ({r['detail']}; {rc['detail']})")
            return 0 if capped_ok else 1
        if capped_ok is False:
            time.sleep(5)  # don't hammer a failing command
        time.sleep(a.interval)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
