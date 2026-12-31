"""Field-diagnostic (partnerdiag) helpers for the dashboard.

NVIDIA's field diagnostic (`partnerdiag --field`, package dgx-spark-fieldiag) is
designed to hard-power-off the machine, and it must run from the text console
with this dashboard stopped (the dashboard polls nvidia-smi, which blocks the
driver unload). So this module only PREPARES for a run and REVIEWS results:

  * preflight()  — runs scripts/preflight-partnerdiag.sh --stage gui --tsv
  * prep()/undo() — return the box to stock for the test, and put it back
  * overview()   — console steps (with a fresh literal --log path) and past runs
  * bundle(run)  — tar a run's logs + the matching thermal-log window

Nothing here starts partnerdiag, and nothing ever should.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tarfile
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import manage_gpu as mg

HERE = mg.HERE
PREFLIGHT = HERE / "scripts" / "preflight-partnerdiag.sh"
PREP_FILE = mg.DATA / "diag-prep.json"
FIELDIAG_DIR = Path("/opt/nvidia/dgx-spark-fieldiag")
RUN_RE = re.compile(r"^fieldiag-[A-Za-z0-9-]+$")
NAME_TIME_RE = re.compile(r"^fieldiag-(\d{6}|\d{8})-(\d{4})")
GUARD_UNIT = "managegpu-guard.service"
OLLAMA_UNIT = "ollama.service"
SLICE_MARGIN = timedelta(minutes=10)  # thermal-log context kept around a run in a bundle
# Video bitstreams the GPU stress tests decode/encode: test inputs, not evidence,
# and ~80% of a run folder's size.
MEDIA_EXT = {".vp9", ".ivf", ".264", ".h264", ".265", ".h265", ".hevc", ".yuv", ".y4m",
             ".webm", ".mp4", ".bin"}


# --------------------------------------------------------------------------- #
# readiness                                                                    #
# --------------------------------------------------------------------------- #
def preflight() -> dict:
    """Run the preflight in GUI stage and return its rows (read-only)."""
    env = dict(os.environ)
    try:
        cp = subprocess.run(["bash", str(PREFLIGHT), "--stage", "gui", "--tsv"],
                            capture_output=True, text=True, timeout=60, env=env, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "detail": f"preflight could not run: {e}", "rows": []}
    rows: list[dict] = []
    for line in cp.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        status, cid, msg = parts[0], parts[1], "\t".join(parts[2:])
        if status == "HINT":
            if rows:
                rows[-1]["hints"].append(msg)
            continue
        rows.append({"status": status, "id": cid, "message": msg, "hints": []})
    fails = sum(r["status"] == "FAIL" for r in rows)
    detail = ("ready apart from the console-only items" if cp.returncode == 0
              else f"{fails} check(s) failing")
    return {"ok": True, "detail": detail, "rows": rows, "ready": cp.returncode == 0}


# --------------------------------------------------------------------------- #
# prepare / undo                                                               #
# --------------------------------------------------------------------------- #
def _unit_loaded(unit: str) -> bool:
    return mg._run(["systemctl", "show", "-p", "LoadState", "--value", unit]).stdout.strip() == "loaded"


def _unit_active(unit: str) -> bool:
    return mg._run(["systemctl", "is-active", unit]).stdout.strip() == "active"


def _systemctl(verb: str, unit: str, *extra: str) -> dict:
    return mg._systemctl(verb, unit, *extra)


def _runtime_masked(unit: str) -> bool:
    return mg._run(["systemctl", "is-enabled", unit]).stdout.strip() == "masked-runtime"


def prep() -> dict:
    """Return to stock for the test.

    Order: hold the guard off -> uncap GPU and CPU -> stop ollama -> unmask -> logger to
    no-GPU mode and running. The guard goes first so it can't re-cap the GPU
    after the uncap. It is masked --runtime as well as stopped: `sudo init 3`
    starts every enabled unit again, and a runtime mask (cleared by the next
    reboot) is what keeps it off through that.

    What was changed is recorded in diag-prep.json so undo() can put back
    exactly that. Preparing again (say, after an aborted run and a power cycle)
    keeps the ORIGINAL record and only adds what it newly stops; overwriting it
    would record the already-stock state and lose the user's real settings.
    """
    now = datetime.now().isoformat(timespec="seconds")
    record = _prep_record()
    if record is None:
        state = mg.load_state()
        record = {
            "time": now,
            "cap": {"enabled": state["cap_enabled"], "mhz": state["clock_cap_mhz"]},
            "cpu_cap": {"enabled": mg.load_cpu_state()["cap_enabled"], "mhz": mg.load_cpu_state()["cap_mhz"]},
            "masked": [u for u in mg.GUARD_UNITS if mg._unit_masked(u)],
            "stopped": [],
            "guard_held": False,
            "logger": {"active": _unit_active(mg.LOGGER_UNIT),
                       "mode": mg.load_settings()["logger_mode"]},
        }
    else:
        record["reprepared"] = now
        for u in mg.GUARD_UNITS:  # masked again since the first prepare: restore those too
            if mg._unit_masked(u) and u not in record.setdefault("masked", []):
                record["masked"].append(u)
    record.setdefault("stopped", [])
    steps = []
    if not _runtime_masked(GUARD_UNIT):
        r = _systemctl("mask", GUARD_UNIT, "--runtime")
        steps.append(("hold guard off until reboot", r))
        if r["ok"]:
            record["guard_held"] = True
    if _unit_active(GUARD_UNIT):
        r = _systemctl("stop", GUARD_UNIT)
        steps.append(("stop guard", r))
        if r["ok"] and GUARD_UNIT not in record["stopped"]:
            record["stopped"].append(GUARD_UNIT)
    if mg.load_state()["cap_enabled"]:
        steps.append(("uncap", mg.remove_clock_cap()))
    else:  # state.json says off; make sure the hardware agrees
        mg._run(mg._sudo(["nvidia-smi", "-rgc"]))
    if mg.load_cpu_state()["cap_enabled"]:
        record.setdefault("cpu_cap", {"enabled": True, "mhz": mg.load_cpu_state()["cap_mhz"]})
        steps.append(("CPU uncap", mg.remove_cpu_cap()))
    if _unit_active(OLLAMA_UNIT):
        r = _systemctl("stop", OLLAMA_UNIT)
        steps.append(("stop ollama", r))
        if r["ok"] and OLLAMA_UNIT not in record["stopped"]:
            record["stopped"].append(OLLAMA_UNIT)
    for u in mg.GUARD_UNITS:
        if mg._unit_masked(u):
            steps.append((f"unmask {u}", mg.set_mask(u, False)))
    lg = mg._logger_status()
    if not (lg["active"] and lg["mode"] == "no-gpu"):
        steps.append(("logger in no-GPU mode", mg.logger_start("no-gpu")))
    try:
        mg._write_json(PREP_FILE, record)
    except OSError as e:
        steps.append(("record saved", {"ok": False, "detail": f"could not save {PREP_FILE.name}: {e}"}))
    return mg._summarize(steps, "prepare")


def undo() -> dict:
    """Undo prep(): restart what it stopped, re-apply the cap and masks it removed."""
    record = _prep_record()
    if record is None:
        return {"ok": False, "detail": "nothing to undo (no diag-prep.json)"}
    steps = []
    for u in record.get("masked", []):
        steps.append((f"mask {u}", mg.set_mask(u, True)))
    cap = record.get("cap", {})
    if cap.get("enabled"):
        steps.append(("cap", mg.set_clock_cap(int(cap.get("mhz", mg.DEFAULT_MHZ)))))
    cc = record.get("cpu_cap", {})
    if cc.get("enabled"):
        steps.append(("CPU cap", mg.set_cpu_cap(int(cc.get("mhz", 3000)))))
    if _runtime_masked(GUARD_UNIT):  # still held (no reboot since Prepare)
        steps.append(("release guard", _systemctl("unmask", GUARD_UNIT, "--runtime")))
    for u in record.get("stopped", []):
        if not _unit_active(u):
            steps.append((f"start {u}", _systemctl("start", u)))
    lg = record.get("logger")
    if lg:
        if lg.get("active"):
            steps.append((f"logger back to {lg.get('mode', 'full')} mode",
                          mg.logger_start(lg.get("mode", "full"))))
        else:
            mg.save_settings(logger_mode=lg.get("mode", "full"))
            if _unit_active(mg.LOGGER_UNIT):
                steps.append(("logger stopped", mg.logger_stop()))
    res = mg._summarize(steps, "undo")
    if res["ok"]:
        PREP_FILE.unlink(missing_ok=True)
    return res


def _prep_record() -> dict | None:
    r = mg._read_json(PREP_FILE)  # symlink/FIFO/size-safe
    return r if isinstance(r, dict) else None


# --------------------------------------------------------------------------- #
# thermal logs                                                                 #
# --------------------------------------------------------------------------- #
def _line_time(line: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(line.split(" ", 1)[0])
    except ValueError:
        return None
    return t if t.tzinfo else None  # only dated, zoned lines are comparable


def _log_mode(path: Path) -> str | None:
    """'full' or 'no-gpu' from a thermal log's `# mode:` header line, or None."""
    try:
        with path.open("r", errors="replace") as f:
            for _ in range(10):
                line = f.readline()
                if not line.startswith("#"):
                    return None
                if line.startswith("# mode:"):
                    return "no-gpu" if "no-gpu" in line else "full"
    except OSError:
        pass
    return None


def _gpu_field(field: str) -> bool:
    """True if this looks like the full mode's GPU field: temp,power,clock,util.

    Zone readings are whole numbers between -20 and 150. The GPU field has four
    values and always gives itself away: a decimal (or [N/A]) power reading, or
    an SM clock above 150 MHz.
    """
    vals = [v for v in field.split(",") if v]
    if len(vals) != 4:
        return False
    for v in vals:
        try:
            if not -20 <= int(v) <= 150:
                return True
        except ValueError:
            return True
    return False


def _zones(line: str, mode: str | None = None) -> list[int]:
    """acpitz readings from a logger line, in either mode.

    full:   <time> gpuC,W,MHz,util|NA <zones...>
    no-gpu: <time> <zones...> <nvme...>
    Each line is judged on its own, so a file holding both kinds (two logger
    starts in the same second once shared a file) still parses. The header
    mode is only the tie-break for a bare "NA" field. Values outside
    -20..150 °C are dropped.
    """
    parts = line.split()
    if len(parts) < 2:
        return []
    if _gpu_field(parts[1]) or (parts[1] == "NA" and mode != "no-gpu"):
        field = parts[2] if len(parts) >= 3 else ""
    else:
        field = parts[1]
    out = []
    for v in field.split(","):
        try:
            c = int(v)
        except ValueError:
            continue
        if -20 <= c <= 150:
            out.append(c)
    return out


def _log_span(path: Path) -> tuple[datetime, datetime] | None:
    """(first data timestamp, last write time) of a thermal log, or None if undatable."""
    try:
        with path.open("r", errors="replace") as f:
            for _ in range(10):
                line = f.readline()
                if not line:
                    return None
                if line.startswith("#"):
                    continue
                t = _line_time(line)
                if t is None:
                    return None
                end = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
                return t, end
    except OSError:
        return None
    return None


def _thermal_logs() -> list[Path]:
    return sorted(mg.log_dir().glob("thermal*.log")) if mg.log_dir().is_dir() else []


def _seek_to(f, start: datetime) -> None:
    """Binary-search a time-ordered log for the first line at/after start."""
    size = f.seek(0, 2)
    lo, hi = 0, size
    while hi - lo > 4096:
        mid = (lo + hi) // 2
        f.seek(mid)
        f.readline()
        t = _line_time(f.readline().decode(errors="replace"))
        if t is None or t < start:
            lo = mid
        else:
            hi = mid
    f.seek(lo)
    if lo:
        f.readline()


def _window_lines(path: Path, start: datetime, end: datetime):
    with path.open("rb") as f:
        _seek_to(f, start)
        for raw in f:
            line = raw.decode(errors="replace")
            if line.startswith("#"):
                continue
            t = _line_time(line)
            if t is None or t < start:
                continue
            if t > end:
                break
            yield line


def _overlapping(start: datetime, end: datetime) -> list[Path]:
    out = []
    for p in _thermal_logs():
        span = _log_span(p)
        if span and span[0] <= end and span[1] >= start:
            out.append(p)
    return out


_peak_cache: dict[tuple, dict | None] = {}


def _peak(start: datetime, end: datetime) -> dict | None:
    key = (start, end)
    if key in _peak_cache:
        return _peak_cache[key]
    best = None
    for p in _overlapping(start, end):
        mode = _log_mode(p)
        for line in _window_lines(p, start, end):
            z = _zones(line, mode)
            if z and (best is None or max(z) > best["zone_c"]):
                best = {"zone_c": max(z), "time": line.split(" ", 1)[0], "log": p.name}
    _peak_cache[key] = best
    return best


# --------------------------------------------------------------------------- #
# runs                                                                         #
# --------------------------------------------------------------------------- #
def _run_window(d: Path) -> tuple[datetime | None, datetime]:
    m = NAME_TIME_RE.match(d.name)
    start = None
    if m:
        date, hm = m.groups()
        fmt = "%y%m%d%H%M" if len(date) == 6 else "%Y%m%d%H%M"
        try:
            start = datetime.strptime(date + hm, fmt).astimezone()
        except ValueError:
            start = None
    mtimes = [d.stat().st_mtime]
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    mtimes.append(e.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    pass
    except OSError:
        pass
    end = datetime.fromtimestamp(max(mtimes)).astimezone()
    return start, end


def _summary(d: Path) -> list[dict] | None:
    p = d / "summary.csv"
    try:
        text = p.read_text(errors="replace")
    except OSError:
        return None
    tests = []
    for line in text.splitlines():
        cols = line.split(",")
        if len(cols) >= 7 and cols[1]:
            tests.append({"test": cols[1], "result": cols[6], "ok": cols[6] == "OK"})
    return tests


def _run_dirs() -> list[Path]:
    if not mg.log_dir().is_dir():
        return []
    return [d for d in mg.log_dir().iterdir()
            if RUN_RE.match(d.name) and d.is_dir() and not d.is_symlink()]


def runs() -> list[dict]:
    out = []
    for d in _run_dirs():
        start, end = _run_window(d)
        tests = _summary(d)
        if tests is None:
            verdict = "aborted before any test ran"
        elif tests and all(t["ok"] for t in tests):
            verdict = f"PASS ({len(tests)}/{len(tests)})"
        else:
            failed = [t["test"] for t in tests if not t["ok"]]
            verdict = "FAIL: " + ", ".join(failed) if failed else "no results"
        bundle = mg.log_dir() / f"{d.name}-bundle.tar.gz"
        out.append({
            "name": d.name,
            "start": start.isoformat(timespec="minutes") if start else None,
            "end": end.isoformat(timespec="minutes"),
            "verdict": verdict,
            "tests": tests or [],
            "peak": _peak(start, end + timedelta(minutes=1)) if start else None,
            "bundle": str(bundle) if bundle.exists() else None,
        })
    out.sort(key=lambda r: r["end"], reverse=True)
    return out


def next_log_path() -> Path:
    base = mg.log_dir() / f"fieldiag-{datetime.now():%y%m%d-%H%M}"
    p, n = base, 2
    while p.exists():
        p = base.with_name(f"{base.name}-{n}")
        n += 1
    return p


def console_steps() -> list[dict]:
    log = next_log_path()
    return [
        {"label": "Make sure the thermal logger is running in no-GPU mode (Prepare does this; "
                  "it keeps running through init 3)",
         "cmd": f"python3 {HERE / 'manage_gpu.py'} logger start no-gpu"},
        {"label": "Close this dashboard (it polls the GPU and blocks the test): press Ctrl-C "
                  "in the terminal running ./run.sh, or stop however you started it",
         "cmd": "fuser -k -n tcp 8765   # whatever serves the dashboard's port, if you can't find the terminal"},
        {"label": "Drop to the text console; the desktop goes away. Log in there.",
         "cmd": "sudo init 3"},
        {"label": "Stop nvidia-persistenced (it holds the driver open)",
         "cmd": "sudo systemctl stop nvidia-persistenced"},
        {"label": "Final preflight: it must print READY (sudo lets it see every process "
                  "holding the GPU)",
         "cmd": f"sudo {PREFLIGHT} --backups-confirmed"},
        {"label": "Run the diagnostic (~30 min; designed to hard-power-off the box). "
                  "The --log path is literal and new: don't edit it to use $(date).",
         "cmd": (f"cd {FIELDIAG_DIR} && sudo ./partnerdiag --field "
                 f"--partner_extra_logging=power,thermal,voltage,clock "
                 f"--partner_extra_logging_ms=200 --log {log}")},
        {"label": "Afterwards: power it back on by hand if it cut out; otherwise reboot to "
                  "restore the desktop. The guard comes back on its own; then use Undo prepare "
                  "to restore the rest (cap, masks, ollama, logger mode).",
         "cmd": "sudo reboot"},
    ]


def log_path_ok() -> bool:
    """partnerdiag re-expands --log inside a nested `bash -c`: no $, quotes or spaces."""
    return re.fullmatch(r"[A-Za-z0-9_./+-]+", str(mg.log_dir())) is not None


def overview() -> dict:
    return {
        "log_dir": str(mg.log_dir()),
        "log_path_ok": log_path_ok(),
        "installed": (FIELDIAG_DIR / "partnerdiag").exists(),
        "prepared": _prep_record(),
        "steps": console_steps(),
        "runs": runs(),
    }


# --------------------------------------------------------------------------- #
# evidence bundle                                                              #
# --------------------------------------------------------------------------- #
def bundle(run: str) -> dict:
    """tar.gz a run's logs plus the thermal-log window around it, as this user.

    Excluded: GLCache (GPU shader cache, root-only mode 700, would make tar
    fail without root) and the stress tests' video input files (MEDIA_EXT).
    Logs, CSV/JSON results and .mle files are all kept.
    """
    if not RUN_RE.match(run):
        return {"ok": False, "detail": "bad run name"}
    d = mg.log_dir() / run
    if not d.is_dir() or d.is_symlink() or d.resolve().parent != mg.log_dir().resolve():
        return {"ok": False, "detail": f"no such run under {mg.log_dir()}"}
    start, end = _run_window(d)
    out = mg.log_dir() / f"{run}-bundle.tar.gz"
    tmp = out.with_suffix(".tmp")
    try:
        with tempfile.TemporaryDirectory() as td, tarfile.open(tmp, "w:gz") as tar:
            def keep(ti: tarfile.TarInfo):
                if "/GLCache" in "/" + ti.name:
                    return None
                if ti.isfile() and Path(ti.name).suffix.lower() in MEDIA_EXT:
                    return None
                return ti
            tar.add(d, arcname=run, filter=keep)
            if start:
                lo, hi = start - SLICE_MARGIN, end + SLICE_MARGIN
                for p in _overlapping(lo, hi):
                    sl = Path(td) / f"{p.stem}-window.log"
                    with sl.open("w") as f:
                        with p.open("r", errors="replace") as src:
                            for line in src:
                                if not line.startswith("#"):
                                    break
                                f.write(line)
                        f.writelines(_window_lines(p, lo, hi))
                    tar.add(sl, arcname=f"{run}-thermal/{sl.name}")
        tmp.replace(out)
    except (OSError, tarfile.TarError) as e:
        tmp.unlink(missing_ok=True)
        return {"ok": False, "detail": f"bundle failed: {e}"}
    size_kb = out.stat().st_size // 1024
    return {"ok": True, "detail": f"bundle written: {out} ({size_kb} KB)", "path": str(out)}
