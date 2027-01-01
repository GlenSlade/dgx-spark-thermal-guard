# dgx-spark-thermal-guard

**ManageGPU**: a small localhost dashboard and a set of systemd helpers for
keeping an NVIDIA DGX Spark (GB10) out of thermal trouble under sustained load.
Python 3 standard library only.

> **Provided as is, with no warranty of any kind.** It runs commands as root,
> changes clock speeds and can block reboots. Read what it does before you
> install it, and use it at your own risk. It is not affiliated with, reviewed
> or endorsed by NVIDIA. "DGX" and "DGX Spark" are NVIDIA trademarks, used here
> only to say what hardware this is for. The default settings worked on my
> unit; they are a starting point, not a recommendation for yours.

## Why I built this

My DGX Spark kept cutting out under sustained load: a hard power-off, with
nothing in the journal to say why. Once I started logging temperatures, I could
see heavy loads pushing the hottest thermal zone into the mid-90s °C. The main
cause initially was a partly blocked intake vent. After I cleaned it, NVIDIA's
field diagnostic passed all its tests, and an hour of sustained load at stock
clocks ran without trouble.

Even with clean vents, though, some workloads run very hot. A large MoE model
at stock clocks took the hottest zone to 97 °C within about 30 seconds of
starting work. These tools are what I built along the way, and still use, to
keep loads like that clear of that band, and to have a record if the box ever
shuts down again. [`docs/lessons.md`](docs/lessons.md) is the short version of
what I learned.

### Keep the vents clear

Before anything else, **check the air vents regularly and keep them free of
dust**, not just when something goes wrong. Go over the vents with a vacuum
cleaner. A partly blocked vent was the main cause of my first power-off
problems, and no software setting makes up for one.

### How I use it

I keep the dashboard open in a browser tab whenever the box is working hard.
From there I can rein in a runaway temperature in a click or two: cap the GPU
or the CPU, or, as a last resort, power off cleanly. The logger is always
recording, so if the box does shut down, I have the last seconds of
temperatures, power and clocks to work out why.

### The field diagnostic

NVIDIA's field diagnostic, `partnerdiag`, is the test to run if you suspect the
hardware. I've run it several times, and it's fiddly to get right. It has to run
from the text console with the GPU driver free. It deliberately hard-powers-off
the box. Several of my early attempts aborted before a single test ran. So a
readiness checker, a runbook and a dashboard tab are included to help, **if you
know what you're doing**. Nothing here starts the test for you; see
[Field diagnostic](#field-diagnostic-partnerdiag) below.

## How to use it

Everything here is on the dashboard (`http://127.0.0.1:8765` after the
[quick start](#quick-start)), one card per piece. Values marked *default* can be
changed, and each section says how. The details of each piece are further down,
under [How each piece works](#how-each-piece-works).

### Thermal guard: the safety net

The guard runs all the time as a system service, from boot. It watches the
hottest thermal zone twice a second. When the zone reaches the trip temperature
(*default 90 °C*), it caps both the GPU clock (*default 1800 MHz*) and every
CPU core (*default 2000 MHz*). The GPU and the CPU heat the same chip, so
capping only one isn't safe. If the box is still over the trip a minute later,
or climbs 5 °C past it, the guard lowers both caps once, to 1200 MHz, and
raises a "still hot" alert. (The fast CPU cores can't go below 1378 MHz, so
they hold there and the efficiency cores go to 1200.)

It never removes a cap itself, and it never powers the box off. What happens
next is your call.

- **Change** the trip temperature (50–95 °C) and the two cap speeds on the
  guard card, then press **Apply**. They take effect within a second.
- **Fixed in `thermal_guard.py`:** the 1200 MHz step-down, the one-minute and
  +5 °C "still hot" rules, and capping when the temperature reading is lost
  for 5 s.
- **After a trip,** remove or change either cap on its card, or with the
  alert's **Remove GPU cap** / **Remove CPU cap** buttons.

### GPU and CPU clock caps: avoid the trip in the first place

The two cap cards let you set the caps yourself, before a heavy job, so the
guard never needs to step in. Before you set anything, they offer 2200 MHz for
the GPU and 2400 MHz for the CPU (*defaults*). Type any value in range: GPU
400–3003 MHz, CPU 1000–3900 MHz. The CPU cap applies to every core, within each
core type's own hardware range. The ten fast cores run between 1378 and
3900 MHz, so a CPU cap below 1378 MHz holds them at 1378. The ten efficiency
cores top out at 2808 MHz, so a cap above that slows only the fast cores. A
cap stays in force across reboots until you
remove it. With a large MoE model at stock clocks, a GPU cap is what kept my box
out of the 90s.

### Thermal logger: data for analysis

The logger writes one line a second, with GPU temperature, power, clock and
load, every thermal zone, and the fan speeds. It syncs to disk every 5 s, so the record
survives a sudden power cut. A fresh install starts it and sets it to start at
boot (*default*; untick **Start at boot** to change). The logs go to `./logs`
(*default*; change the folder under **Setup & health**). After an unexplained
power-off, the last lines of the newest log show whether temperatures were
climbing.

The fan speeds show how hard the cooling is already working. The firmware
controls the fans; nothing here changes them. NVIDIA offers no documented way
to do that.

### Reboot / update block: no surprise restarts

**Block reboots** stops OS updates from restarting the box, so a long training
run isn't interrupted. While it's on, the box won't reboot at all, not even
from the desktop. Use `sudo poweroff` and power it back on by hand. The
dashboard shows an alert while reboots are blocked.

### Unattended run: one click before you walk away

**Start unattended run** does the setup for a long job in one go. It blocks
reboots, makes sure the guard and the logger are running, and sets both to start
at boot. **End unattended run** undoes exactly what it changed, and leaves on
anything that was already on. It doesn't set the caps itself. For a heavy
model, set them on the cap cards before you go.

### Emergency clean power off

The red button in the header is a last resort, for when the box is overheating
and you can't stop the load any other way. Nothing presses it for you: you type
`POWER OFF` to confirm. It then shuts down cleanly but without waiting for
running apps, and the box stays off until you press its power button.

## Requirements

- DGX Spark / GB10 running DGX OS (Ubuntu), with `nvidia-smi`, systemd and
  cpufreq (`/sys/devices/system/cpu/cpufreq`, for the CPU cap).
- Python 3.10+ (standard library only), plus common system tools: `curl`, `ss`,
  `fuser`, `mokutil` and `notify-send`.
- Passwordless `sudo` for the specific commands the dashboard runs. Use the
  narrow rule in [`sudoers.d/managegpu.example`](sudoers.d/managegpu.example)
  rather than blanket passwordless sudo.
- A clone path of plain characters (letters, digits, `_ . / + -`): it goes into
  systemd unit files.

## Quick start

```bash
git clone https://github.com/GlenSlade/dgx-spark-thermal-guard.git
cd dgx-spark-thermal-guard

# 1. narrow sudo rule for the dashboard. It's staged with a dot in its name
#    (sudo ignores those) and only moved into place once it parses.
sed "s/YOURUSER/$USER/" sudoers.d/managegpu.example | sudo tee /etc/sudoers.d/managegpu.new >/dev/null
sudo chmod 0440 /etc/sudoers.d/managegpu.new
sudo visudo -cf /etc/sudoers.d/managegpu.new && sudo mv /etc/sudoers.d/managegpu.new /etc/sudoers.d/managegpu

# 2. install the services: boot (keeps the cap setting across reboots),
#    thermal guard (armed; defaults 90 °C -> GPU 1800 / CPU 2000 MHz) and logger
#    (running, on at boot)
sudo ./install.sh

# 3. the dashboard
./run.sh                                   # http://127.0.0.1:8765
```

`install.sh` is safe to re-run: it keeps your guard settings and on/off
choices. **Re-run it after every `git pull`** (and after moving the folder): the
root services run a root-owned copy of the code, and only `install.sh` refreshes
it. Setup & health flags a stale copy.

### Security model

- **The running services can't be changed by your account.** The guard and
  boot services run a copy of `thermal_guard.py`, `manage_gpu.py`,
  `managegpu-boot.sh` and `managegpu-cpucap.sh` in
  `/usr/local/lib/dgx-spark-thermal-guard/`, owned by
  root. Editing the clone changes nothing until you re-run `sudo ./install.sh`.
  The installers themselves (`install.sh`, `uninstall.sh`) and the preflight
  checker run *this folder's* code as root, so review `git diff` before you
  re-run them.
- Root reads its settings from the clone, validates them, and writes its state
  files there atomically. Writes go to a fresh temp file, then a rename, and
  the mode and owner are set on the open file, never by path, so a symlink
  swapped in mid-write can't redirect them. Reads refuse symlinks, FIFOs,
  devices and anything over 64 KiB. The guard unit is hardened to write nowhere
  else, and is limited to 256 MB of memory.
- **The dashboard only takes orders from its own page and its own user.** It
  listens on 127.0.0.1, refuses any other `Host` header (DNS rebinding), and
  every action needs a random token that is generated at each launch and
  written only into the page it serves. A web page you happen to visit can't
  read that token, so it can't turn your guard off. It also refuses any
  connection whose socket belongs to another account on the box (checked in
  the kernel's socket table), so another local user can't fetch the page and
  its token. Each action is logged to the terminal.
- With the narrow sudo rule, the dashboard can run exactly the commands listed
  in `sudoers.d/managegpu.example` and nothing else.

## The dashboard

It's a status panel on top and a control panel below.

- **Header:** the host, the GPU, and one badge: **OK**, **Warm** (hottest zone
  ≥ 80 °C), **Hot** (at the guard's trip temperature) or **Needs attention** (a
  setup problem). Also the red **Emergency clean power off** button (see
  below).
- **Alerts** appear only when something needs you:
  - reboots are blocked;
  - the guard has capped the GPU and CPU, with a button to remove each cap;
  - the box is still hot after the caps, or the guard has lost its temperature
    reading;
  - the guard is off, or its settings probably wouldn't protect the box;
  - an unattended run is active but the guard or logger isn't running;
  - the GPU clock is running above the cap that `state.json` records, or the
    CPU cores' limits don't match the CPU cap in `cpu-state.json` (say, after
    a reboot whose boot service failed, or a limit changed by hand);
  - a setup check fails.
- **Live readings** and **30-minute charts** of the hottest zone (with the trip
  line), GPU power and fan speed. A GPU clock speed of ~200 MHz just means the
  GPU is idle. Fan speeds appear where the kernel reports them. They are
  read-only: the firmware sets them.
- **One card per component:** GPU clock cap, CPU clock cap, thermal guard, thermal logger,
  reboot/update block, unattended run. Each shows its state, its controls and a
  line on what it does. A control that can't work is greyed out, with the reason
  on hover: usually a missing sudo permission.
  - **Pills:** blue = normal resting state (no cap, reboots allowed, logger
    stopped); amber = something deliberately switched on that changes how the
    box behaves (capped, reboots blocked, unattended run active); green =
    protection running (guard armed, logger running); red = a problem.
  - **Buttons:** blue marks the action that turns protection on (Turn guard
    on, Start, Block reboots, Start unattended run), and the readiness check
    on the Field diagnostic tab. **Apply** buttons stay
    greyed out until you change a value, so the inputs always show what's in
    force.
- **Setup & health** opens on its own when something is wrong. It checks:
  - `nvidia-smi` is present and the GPU is a GB10;
  - each service is installed and points at *this* folder;
  - the root-owned copy the services run matches this folder;
  - the boot service succeeded at the last boot;
  - each sudo permission is in place.

  It also holds the log-folder setting, the inventory of everything installed,
  and the uninstall commands.
- A separate **Field diagnostic** tab (see below).

The server binds to **127.0.0.1 only**. It runs root commands through `sudo`,
so never expose it on a network interface. To reach it from another machine,
use an SSH tunnel (`ssh -L 8765:127.0.0.1:8765 spark`).

### Without the browser

```bash
python3 manage_gpu.py status      # full state as JSON
python3 manage_gpu.py cap 1800    # cap the GPU clock
python3 manage_gpu.py uncap       # back to stock
python3 manage_gpu.py cpucap 3000 # cap every CPU core at 3000 MHz (cpuuncap: full speed)
python3 manage_gpu.py guard on|off
python3 manage_gpu.py block       # block reboots/updates (allow: undo)
python3 manage_gpu.py logger start [full|no-gpu]   # logger stop, logger boot on|off
python3 manage_gpu.py unattended start             # ... unattended end
```

## How each piece works

### GPU clock cap

`nvidia-smi -lgc 0,<MHz>`. At stock the GB10 boosts up to 3003 MHz; on one unit
it sustained about 2460 MHz under an hour of heavy load. It exposes no settable
power limit, so locking the clock is the lever you have. The cap is wiped by every reboot;
`managegpu-boot.service` re-applies it at boot from `state.json`, or resets to
stock if the cap is off.

There is no reliable way to read the lock back:
`nvidia-smi --query-gpu=clocks.max.sm` always reports the 3003 MHz hardware
ceiling. So `state.json` is the source of truth for whether the cap is on.

### CPU clock cap

CPU load heats the same chip as the GPU, and a GPU cap does nothing for it: on
one unit, a CPU-only job on the fast cores took the hottest zone to 95 °C with
the GPU idle. The GB10 has ten fast Cortex-X925 cores (CPUs 5–9 and 15–19, up
to 3900 MHz) and ten efficiency A725 cores (CPUs 0–4 and 10–14, up to
2808 MHz).

The CPU card sets one cap for every core, clamped to each core's own range, so
a cap above 2808 MHz slows only the fast cores. The fast cores can't go below
1378 MHz, so a lower cap holds them there (the guard's 1200 MHz step-down
leaves them at 1378 and the efficiency cores at 1200). It shows each core type's
limit and actual speed, and the load average. It writes cpufreq's
`scaling_max_freq` through `managegpu-cpucap.sh`, a root-owned copy of which
the narrow sudo rule allows with a four-digit MHz or `off`. The kernel forgets
the setting at every reboot; `managegpu-boot.service` re-applies it from
`cpu-state.json`, and the dashboard raises an alert if the cores' limits don't
match it. On one unit, capped at 3000 MHz, a fully loaded fast core ran at
about 2990 MHz instead of 3890.

The thermal guard sets this cap when it trips (see below); you can also set it
yourself, and change or remove it afterwards. For a single heavy job, pinning it
to the efficiency cores with `taskset -c 0-4,10-14` also helps.

### Thermal guard (auto-cap)

`managegpu-guard.service` runs `thermal_guard.py` as root (the root-owned copy).
It reads the hottest acpitz `/sys/class/thermal/thermal_zone*` every 0.5 s. When
two of the last three readings reach the trip threshold, 90 °C by default, it
caps **both the GPU and the CPU**, by default to 1800 MHz and 2000 MHz. (Two of
three, not two in a row: a zone swinging across the line every other reading
still trips it, and one stray reading doesn't.)

**Why both.** The GPU and the CPU cores heat the same chip. A GPU cap does
nothing for CPU load, which on one unit took the hottest zone to 95 °C with the
GPU idle; a CPU cap does nothing for a GPU-heavy model. Capping only one is
not safe, so the guard caps both and leaves it to you to relax either one
afterwards.

- A cap is applied if it's off **or** set above the guard's value. A cap that's
  already at or below the guard's setting is left alone.
- The CPU is capped first (a sysfs write, which can't hang), then the GPU
  (`nvidia-smi`, which can). Both caps are marked "set by the guard".
- **It fails safe.** Each zone is read on its own and nonsense values are
  dropped; if there's no valid reading at all for 5 s, it caps both and the
  dashboard shows a sensor alert.
- **Second stage: step down and alert.** If the box stays over the trip for a
  minute after the caps, or climbs 5 °C past it, the guard lowers them once
  (both to 1200 MHz) and raises a critical "still hot" alert
  (desktop notification and dashboard). The load is heavy enough to keep
  heating the chip even when capped (a long MoE run can: in one test, with
  only the GPU capped to 1800 MHz, the zone still climbed from 68 to 79 °C in
  under three minutes). The alert clears once the zone is 3 °C under the trip.
  **It never powers the box off**; that is left to you (the emergency button
  below).
- A systemd watchdog restarts it if its loop ever hangs.
- It **never uncaps.** After a trip both caps stay, including across reboots
  (via `state.json` and `cpu-state.json`), until you remove or change them:
  on each cap's card, from the alert's **Remove GPU cap** / **Remove CPU cap**
  buttons, or with `manage_gpu.py uncap` / `cpuuncap`. An automatic release
  would just cycle hot → capped → hot under a steady load. If you remove one
  while the chip is still over the trip, the guard puts it back.
- While hot and "capped", it checks at most every 10 s that the caps are really
  in force (the GPU's clock speed, the CPU cores' limits) and re-applies them if
  not. That catches a cap removed by hand, such as `nvidia-smi -rgc`.
- While cool it reads only sysfs and never opens the GPU driver.
- Trips go to `journalctl -u managegpu-guard`, to `guard.json` (shown on the
  dashboard), and to a desktop notification for the user who owns this folder.
  The trip is recorded **before** the guard calls `nvidia-smi`, so a driver
  hang can't lose it, and a call that won't return is abandoned instead of
  hanging the guard. Trip and "still hot" records include the CPU load
  average, memory pressure and free memory, which don't depend on the GPU
  driver.

Change the trip temperature (50–95 °C) and both cap speeds on the guard card
and press **Apply**. Settings that probably wouldn't protect the box (a trip
above 92 °C, a GPU cap of 2400 MHz or more, which barely slows a GPU that
sustains about 2460 MHz, or a CPU cap of 3600 MHz or more) are allowed but
flagged. The 2000 MHz CPU default is a starting point, not a measured optimum:
tune it for your workload. Settings are saved to `guard-config.json`, which the
guard re-reads within a second, with no restart. You can change them while the
guard is off; they take effect when you turn it on. From a shell, use
`sudo ./install-guard-service.sh --threshold 88 --mhz 1800 --cpu-mhz 2000`.
Remove the guard with `--uninstall`.

### Reboot / update block

Masks `reboot.target`, `packagekit.service` and `ctrl-alt-del.target`, so GNOME
Software or Update Manager can't restart the box during a long job. A
PackageKit task that's already running is left to finish. It doesn't stop
apt's own `unattended-upgrades` (check `systemctl status apt-daily-upgrade.timer`
if you use it), but any reboot an update asks for is blocked. While
`reboot.target` is masked, **the box will not reboot at all**, not even from the
GUI. Use `sudo poweroff` and power it on by hand. Masks persist across reboots
on their own. The dashboard shows an alert while reboots are blocked.

### Thermal logger

`scripts/thermal-logger.sh` appends one line per second (GPU temp, power, clock
and utilisation, every thermal zone, and the fan speeds in a last field tagged
`fan=<rpm>,<rpm>`) and syncs to disk every 5 s, so the
record survives a sudden power cut. It runs as `managegpu-logger.service`, as
you rather than root. **Start**, **Stop** and a **Start at boot** checkbox are
on the dashboard's Logger card. A fresh install starts it and turns **Start at
boot** on: after an unexplained power-off its last lines are the only record,
and full mode costs about 5 MB a day. A bad sensor read is logged as `NA`
rather than stopping it. In full mode `nvidia-smi` runs in a separate
background poller, so a hung driver can't hold up the zone readings: the GPU
fields just read `NA` after 5 s. Each start opens a new
`thermal-<time>.log` (with the PID added if two starts land in the same
second) in the log folder (default `./logs`, set under Setup &
health; `MANAGEGPU_LOG_DIR` overrides it). After a crash, the last lines of the
newest log show whether temperatures were climbing.

Use **no-GPU** mode (sysfs only) **when running alongside partnerdiag**: full
mode calls `nvidia-smi`, which holds the driver open. To change mode while it
runs, pick the other mode and press **Switch to … mode**. The service keeps
running through `sudo init 3`.

### Unattended run

A one-click macro across the other components, for leaving a long job running,
say an overnight LLM fine-tuning run with the GPU near full load for hours.
**Start unattended run** blocks reboots (so an update can't restart the box
mid-run), makes sure the thermal guard is running (so heat triggers the GPU and
CPU caps, then the step-down) and that the logger is running (so there's a
record if something goes wrong), and sets both to start at boot, so a power cut
mid-run doesn't leave the box unguarded or unlogged. It records each change in
`unattended.json`; **End unattended run** undoes exactly those and leaves
anything that was already on, on. It never
sets the caps itself; the guard does that only if it gets hot. The caps don't
hold every load down on their own (see "still hot" above), so for a heavy MoE
model left running, set them yourself before you go.

### Emergency clean power off

The red button in the dashboard's header. It's for when the box is overheating
or failing and you can't stop the load any other way. It opens a warning, and
does nothing until you type `POWER OFF` and confirm. Then it runs
`systemctl poweroff --check-inhibitors=no`:

- **clean:** systemd stops every service in order, syncs and unmounts the file
  systems, then powers off;
- **forced:** it doesn't wait for permission. Inhibitor locks, open apps and
  logged-in sessions are overridden, and a program that won't stop is killed
  after systemd's 90 s limit. Unsaved work is lost;
- the box stays off until someone presses its power button. The reboot block
  doesn't get in the way (it masks `reboot.target`, not `poweroff.target`).

**Nothing triggers it automatically:** not the guard, not an alert, not a
timer. It runs even while another dashboard action is stuck. With the narrow
sudo rule, it needs the `MANAGEGPU_POWER` line; leave that out if you don't
want the dashboard able to power the box off.

### Field diagnostic (partnerdiag)

NVIDIA's field diagnostic (`dgx-spark-fieldiag`) is **designed to
hard-power-off the machine**. It runs from the text console, with the desktop
and this dashboard shut down.

- [`docs/field-diagnostic.md`](docs/field-diagnostic.md) is the runbook.
- `scripts/preflight-partnerdiag.sh` checks that the box is actually ready,
  covering each thing that has made a run abort before any test executed. It's
  read-only.
- The dashboard's **Field diagnostic** tab does the parts that happen before
  and after the run:
  - a readiness check, with a short explanation of what it covers: Secure
    Boot off, both clock caps off, the guard stopped, nothing using the GPU, a
    backup confirmed and the logger in no-GPU mode. Checks that can only pass
    at the text console show as LATER rather than failing;
  - one-click "return to stock" (which removes the GPU and CPU caps, holds the
    guard off until the next reboot and puts the logger in no-GPU mode), with
    undo;
  - console commands with a fresh log path;
  - past results with per-test status and peak temperature;
  - an evidence-bundle builder.

  It has no button that starts the test.

Set the log folder (Setup & health) to wherever you keep diagnostic logs.

## Turning the tool off

Switch off one piece at a time, or remove the whole tool.

**One piece at a time.** Each stays off across reboots until you turn it back
on.

- **Thermal guard:** **Turn guard off** on its card, or
  `python3 manage_gpu.py guard off`.
- **Logger:** **Stop** on its card, and untick **Start at boot**.
- **Clock caps:** **Remove cap** on the GPU and CPU cards. From then on, the
  boot service leaves both at stock.
- **Reboot block:** **Allow reboots** on its card.

**Remove everything:**

```bash
./uninstall.sh --dry-run   # preview: lists every change; needs no sudo, changes nothing
sudo ./uninstall.sh        # the full uninstall
```

The uninstall:
- stops and removes the three services and the root-owned copy of the code;
- resets the GPU and CPU clocks to stock;
- lifts the reboot block;
- removes the sudo rule.

If a job is running, check the preview first: afterwards the GPU runs at stock
clocks with no guard, and reboots are allowed again. The uninstall leaves this
folder and your logs for you to delete. Both commands are also on the dashboard,
with copy buttons, under **Setup & health → Removing this tool**.

**What the tool puts on a system**, for reference. **Setup & health → Installed
on this system** shows the live state of each item.
- three systemd units in `/usr/local/lib/systemd/system`:
  `managegpu-guard.service`, `managegpu-boot.service` and
  `managegpu-logger.service`;
- the root-owned copy of the code they run, in
  `/usr/local/lib/dgx-spark-thermal-guard/`;
- the GPU and CPU clock caps;
- the reboot/update masks;
- the optional sudo rule, `/etc/sudoers.d/managegpu`.

Nothing else: no kernel modules, cron jobs or packages. The dashboard listens
only on 127.0.0.1, and only while you run it.

## Files

| file | purpose |
|------|---------|
| `manage_gpu.py` | core: read status, apply actions (also a CLI) |
| `thermal_guard.py` | the auto-cap guard (GPU and CPU) |
| `fieldiag.py` | field-diagnostic prepare/review helpers for the dashboard |
| `app.py`, `index.html`, `run.sh` | localhost dashboard |
| `managegpu-boot.sh`, `install-boot-service.sh` | re-apply the GPU and CPU caps at boot |
| `managegpu-cpucap.sh` | set or clear the CPU cap (runs as root, from the root-owned copy) |
| `install.sh` | install or refresh all three services (re-run after `git pull`) |
| `scripts/install-common.sh` | shared by the installers: the root-owned copy, path checks |
| `install-guard-service.sh` | install, retune or remove the guard |
| `install-logger-service.sh` | install or remove the logger service |
| `uninstall.sh` | remove everything and return to stock (`--dry-run` to preview) |
| `scripts/thermal-logger.sh` | 1 Hz thermal log that survives a power cut |
| `scripts/preflight-partnerdiag.sh` | readiness check for partnerdiag |
| `sudoers.d/managegpu.example` | narrow passwordless-sudo rule |
| `tests/` | unit tests: `python3 -m unittest discover tests` |
| `state.json`, `cpu-state.json`, `guard.json`, `guard-config.json`, `settings.json`, `unattended.json`, `diag-prep.json`, `logs/` | runtime state (git-ignored) |

## Licence

MIT. See [LICENSE](LICENSE).
