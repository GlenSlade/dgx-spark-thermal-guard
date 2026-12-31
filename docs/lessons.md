# Lessons from running a DGX Spark hard

What months of chasing unexplained hard power-offs on one GB10 unit taught us.
One unit, so treat the numbers as indicative, not as specifications.

## 1. Check the intake vent first

The unit behind this toolkit had **repeated hard power-offs under sustained
load**: 11 unclean shutdowns in 24 boots at the worst point, with nothing in the
journal. Once it was being logged, heavy load took the hottest zone to
**95–97 °C**. That is what prompted these tools. The power-offs and months of
workarounds came down mainly to a **partly blocked intake vent**. After cleaning
it:

- idle temperature fell ~16 °C before any load was applied;
- the GPU sustained ~2460 MHz at 70–80 °C for an hour of real inference.

It comes back. Months later a fresh clean dropped the SoC 4–5 °C at the same
load within minutes. Treat the vent as routine maintenance, and check it before
concluding the hardware is faulty.

## 2. Watch the hottest acpitz zone, not the GPU temperature

The GB10 is one SoC, and `nvidia-smi`'s GPU temperature reads well below the
hottest thermal zone: about 81 °C GPU while the hottest acpitz zone read 96 °C.
The trouble happened in the zones, so read
`/sys/class/thermal/thermal_zone*/temp` and take the maximum. That's what the
guard and logger both use.

On this unit, **95–97 °C hottest-zone** was the danger band: it is where the
box was running when it got into trouble. The guard trips at 90 °C to stay
clear of it.

## 3. MoE models load the GPU harder than dense ones

This was the surprise. At stock clocks, during an evaluation run:

| model | type | GPU power | hottest zone |
|---|---|---|---|
| deepseek-r1:70b | dense | ~47 W | 82 °C mean, 87 °C peak |
| deepseek-r1:32b | dense | ~53 W | ~79 °C plateau over 60 min |
| gpt-oss:120b | MoE | **~86 W** | **94–95 °C mean, 97 °C peak**, within ~30 s |

The likely reason: dense-model decode is limited by memory bandwidth, so the GPU
partly idles while it waits for tens of GB of weights per token. An MoE model
touches only a few billion parameters per token, so it stops waiting on memory
and saturates compute instead. Reading a long prompt, such as one model's full
answer handed to another, is compute-bound as well.

So a soak test with a dense model does **not** cover your worst workload. If you
run MoE models, test with them.

## 4. A clock cap works, and you can't set a power limit

The GB10 exposes no settable power limit. `nvidia-smi -lgc 0,1800` is the lever.
On the gpt-oss turn above it took power from ~86 W to ~20–37 W and the hottest
zone from the mid-90s to the low/mid-70s, at a cost of ~27 % of peak clock.

That was a single turn. Under a **sustained** gpt-oss load at 1800 MHz the zone
kept climbing: about 69 °C on average in the first minute after the cap, 77 °C
three minutes in, with a peak of 80.6 °C and still rising. GPU power stayed flat at
~23 W and the CPU was nearly idle. A cap slows a long MoE run down; it does not
hold it on its own. If you run one for long, watch for the guard's "still hot"
alert, and consider a lower cap.

`-lgc` can't be read back: `clocks.max.sm` always shows the 3003 MHz ceiling.
Keep your own record of whether the cap is meant to be on (`state.json` here).
It is also wiped at every reboot, hence the boot service.

## 5. CPU load heats the same chip

The CPU and GPU share one SoC thermal budget. A CPU-only job on ~9 of 20 cores
kept the zones in the high 60s to low 70s for days. When a restart let it
spread onto all ten fast cores, the zones jumped from ~71 to **87–90 °C, peaking
at 95 °C**, within two minutes, with the GPU idle.

The 20 cores are two types:

| CPUs | core | max clock |
|---|---|---|
| 0–4, 10–14 | Cortex-A725 | 2.8 GHz, cooler |
| 5–9, 15–19 | Cortex-X925 | 3.9 GHz, hotter |

Pin long CPU jobs with `taskset`. `taskset -c 0-4,10-14` keeps them on the cool
cores. A GPU clock cap does nothing for CPU heat, so the thermal guard caps the
CPU cores too when it trips (cpufreq `scaling_max_freq`). Capped at 3000 MHz, a
fully loaded fast core ran at about 2990 MHz instead of 3890.

## 6. Log continuously, and to disk

A hard power-off leaves nothing in the journal: the log simply stops, with no
kernel or thermal message. Without a temperature record from before the event
you cannot tell heat from anything else. `scripts/thermal-logger.sh` syncs to
disk every few seconds; leave it running whenever you're worried.

## 7. Don't let updates reboot a long job

GNOME Software / Update Manager can restart the box mid-run. Masking
`reboot.target` and `packagekit.service` stops that. Remember that a masked
`reboot.target` blocks *every* reboot, including yours; use `sudo poweroff`.

## 8. If you run NVIDIA's field diagnostic

See [field-diagnostic.md](field-diagnostic.md). In short: back up, because it is
designed to power the box off. Fix the vent first, because a dust-limited box
can look convincingly faulty. And a short test suite is no substitute for a
sustained-load soak with your real workload.

## 9. What a real trip looks like

A deliberate trip test: guard set to trip at 70 °C (cap 1800 MHz), gpt-oss:120b
at stock clocks under a sustained ollama load, with the load script's own
abort at 80 °C as an independent backstop. Zones sampled at 10 Hz, `nvidia-smi` at 1 Hz.

- **Fast.** The first reading at 70 °C came 30 s into the load. The guard
  tripped about a second later (it then needed two readings in a row, 0.5 s apart),
  and GPU power fell from 47.6 W to 22.8 W within another second.
- **No overshoot at the trip.** The peak before the cap was 71.5 °C, and the
  zone dropped to 63–68 °C within seconds.
- **The reported clock lies for a while.** `nvidia-smi` kept showing the old
  2502 MHz for about 17 s after the cap, although power had already halved.
  Judge a cap by power, not by `clocks.sm`. The guard now waits 30 s after
  capping before it trusts the clock reading. Before that change, it re-capped
  straight away and logged a second, spurious trip.
- **Zones are noisy.** Under load the hottest zone swings 3–8 °C from one
  reading to the next, so single readings dip under the line all the time.
  That is why a trip needs two of the last three readings (a single stray one
  can't trip it, a zone swinging across the line still does), and why the
  "still hot" alert only clears once the zone is 3 °C under the line.
- **The second stage earned its place.** The capped load kept warming the chip
  (see §4). The "still hot" alert fired 87 s after the cap, at 76.3 °C, and the
  load script's abort stopped the load at 80 °C, 2 min 40 s after the cap. The
  guard itself never stopped the rise. That test capped only the GPU; the
  guard now caps the CPU as well, and "still hot" steps both down (GPU
  and CPU both to 1200 MHz).
- The desktop notification arrived from the hardened service.

## 10. A freeze is not always heat: watch unified memory

The GB10's GPU and CPU share one ~120 GB pool of memory. With one local model
server already holding an ~88 GB model, asking ollama to load gpt-oss:120b
(~70 GB with its context) on top produced GPU-driver out-of-memory errors, heavy
swapping, `nvidia-smi` calls that never returned, and then a frozen desktop that
needed a hard reset. ollama logged that it was using stale free-memory figures
and loaded anyway.

It looked like the old overheating crashes, but probably wasn't. The hottest
zone read 68 °C at the last logged sample, far from the 95-97 °C band where this
unit used to cut out. That sample came about 85 s before the freeze, though:
the logger was stuck on `nvidia-smi` for the rest, and the zones were still
climbing (the guard was set to trip at 70 °C for a test and did, after that
last sample). So the heat can't be ruled out completely. The giveaways were
journal lines about memory pressure in the last minute, and the box hanging
rather than powering off.

Two consequences:

- Before a big load, check that nothing else is holding a model:
  `free -g` and `nvidia-smi --query-compute-apps=pid,used_memory --format=csv`.
- Under memory exhaustion every tool that calls `nvidia-smi` stalls: the logger
  stopped writing, and the guard hung until its watchdog killed it. A frozen
  temperature log means the logger stalled; it does not mean the box was cool or hot.
- What changed afterwards: the logger polls `nvidia-smi` in the background, so
  the zone readings keep coming (GPU fields show `NA`) when it hangs. The guard
  records a trip before it calls `nvidia-smi`, and abandons a call that won't
  return instead of waiting on it. Any load test should refuse to start
  unless MemAvailable covers the model plus a good margin (16 GiB is
  reasonable), and stop if it falls under about 8 GiB.
