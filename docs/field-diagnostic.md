# Running NVIDIA's field diagnostic (partnerdiag) on a DGX Spark

`partnerdiag --field`, from the `dgx-spark-fieldiag` package, is NVIDIA's
hardware test suite for the DGX Spark. This page covers getting a run to start
and finish cleanly. It doesn't describe what the tests do or what their results
mean: for that, read NVIDIA's User Guide, which ships in the package, and the
package's licence terms.

> ⚠️ **It is designed to hard-power-off the machine.** Back up first, save
> everything, and expect the box to cut out mid-test.

> ⚠️ These instructions are provided in good faith having been used in
> practice. They are high risk steps on a machine and you should not take these
> steps if you do not understand them. No responsibility is accepted for
> unintended consequences.

Everything below comes from real attempts on one unit. Most failed attempts
died before a single test ran, for reasons the preflight checker now catches.
The dashboard's **Field diagnostic** tab helps with steps 3 to 7: it checks
readiness, does the Prepare in step 3 (and its Undo), shows the exact console
commands for steps 4 and 5 (you type them at the console, with the dashboard
closed), and lists past runs with a bundle builder for steps 6 and 7.

## Before you start: is it the vent?

On the unit this was written on, a partly blocked intake vent caused hard
power-offs and heat under load that looked very much like a hardware fault.
Cleaning it fixed them. If you are testing because of power-offs or heat, clean
the intake, re-check with the thermal logger under your real workload, and
only then test.

## 1. Firmware and OS first

Update before testing, so you're testing current firmware. Spark firmware ships
through the DGX OTA channel:

```bash
sudo apt update && sudo apt full-upgrade
sudo fwupdmgr refresh && sudo fwupdmgr upgrade
```

## 2. Install the diagnostic

```bash
sudo apt install dgx-spark-fieldiag
ls /opt/nvidia/dgx-spark-fieldiag/      # includes the User Guide PDF
```

Read the User Guide and the release notes before upgrading to a new version, so
you know what it tests on your hardware.

## 3. Return to stock and back up

The test is only valid at stock clocks. A capped GPU or CPU runs cooler and can
pass the thermal tests falsely. In the dashboard, use **Return to stock for the
test**. It:

- stops the thermal guard and holds it off until the next reboot (a runtime
  mask, so `sudo init 3` can't start it again);
- removes the GPU and CPU clock caps and stops ollama;
- unmasks reboots;
- starts the thermal logger in no-GPU mode.

It records what it changed so **Undo** can put exactly that back. Pressing it
again (say, after an aborted run and a power cycle) keeps the original record.
By hand:

```bash
sudo systemctl mask --runtime managegpu-guard && sudo systemctl stop managegpu-guard
python3 manage_gpu.py uncap             # state.json now says uncapped
python3 manage_gpu.py cpuuncap          # cpu-state.json too; every core at full speed
python3 manage_gpu.py allow             # unmask reboots/updates
sudo systemctl stop ollama
python3 manage_gpu.py logger start no-gpu
```

Then back up. Note the room temperature and that the vents are clear.

**Secure Boot must be disabled.** partnerdiag builds and loads its own kernel
module (`mods.ko`) on every run, and under Secure Boot that fails with "Key was
rejected by service". Use `sudo systemctl reboot --firmware-setup`, then
Security → Secure Boot → Disabled. **Re-enable it when you're done.**

## 4. At the console

The thermal logger must be running in **no-GPU** mode (Prepare does this). Full
mode calls nvidia-smi every second, which reloads `nvidia_uvm` and makes
partnerdiag's driver unload fail. `managegpu-logger.service` is set to keep
running through `init 3`. A logger started by hand with `systemd-run` is not:
`init 3` isolates `multi-user.target`, which silently stops transient units.

Close the dashboard first: press Ctrl-C in the terminal running `./run.sh` (it
polls the GPU). Then:

```bash
sudo init 3                             # desktop off; log in at the text console
sudo systemctl stop nvidia-persistenced # holds the driver open; restarts every boot

sudo scripts/preflight-partnerdiag.sh --backups-confirmed
```

Run the preflight with `sudo`: only root can see every process holding the GPU.
It must print **READY**. Each check exists because its failure killed a real
attempt:

| check | what goes wrong without it |
|---|---|
| Secure Boot off | `mods.ko` rejected; no test runs |
| display down | the display holds the GPU; the driver can't unload |
| nvidia-persistenced stopped | pins the driver; `rmmod nvidia` fails |
| nothing holds `/dev/nvidia*` | any nvidia-smi caller reloads `nvidia_uvm` |
| logger in `--no-gpu` mode | as above, once a second |
| dashboard stopped | as above, on every page refresh |
| GPU and CPU caps off, guard stopped | false thermal pass; the guard would also call nvidia-smi |
| udevd running | an aborted run leaves it stopped; power cycle first |

## 5. Run it

```bash
cd /opt/nvidia/dgx-spark-fieldiag
sudo ./partnerdiag --field \
  --partner_extra_logging=power,thermal,voltage,clock \
  --partner_extra_logging_ms=200 \
  --log /path/to/logs/fieldiag-YYMMDD-HHMM
```

- **Type the `--log` path as a literal, in a new folder.** partnerdiag embeds it
  in a nested `bash -c`, so any `$` (e.g. from `$(date …)`) or space gets
  re-expanded and the run dies with a generic `exit code "1"`. The dashboard
  pre-fills a fresh literal path.
- `--partner_extra_logging` records NVIDIA's own power/thermal curve at 200 ms.
  The external logger is the backup in case the power cut truncates it.
- If you interrupt it, or it aborts, **power cycle before running again**
  (`sudo poweroff`, then power on by hand). On this unit, a warm re-run after an
  abort failed to start.
- If the box hard-powers-off, power it on by hand and note how far in it was.

## 6. Results

The dashboard's **Results** list shows each run in your log folder with the
status the tool recorded per test, and the peak temperature from your thermal
logs over the same window. NVIDIA's User Guide explains what each test covers;
read it before drawing conclusions about the hardware. A field diagnostic is a
set of short tests, so for problems under *sustained* load, also run your real
workload for an hour with the logger on.

**Build bundle** packs a run's logs plus the matching thermal-log window into a
`.tar.gz` for a support case. It contains the unit's serial number: send it to
support, don't post it.

## 7. Afterwards

- `sudo reboot` (or power on) to get the desktop back. The reboot clears the
  runtime mask, so the thermal guard comes back on its own. Then use **Undo
  prepare** to restore the rest: the caps, the masks, ollama and the logger's
  mode.
- Re-enable Secure Boot.
