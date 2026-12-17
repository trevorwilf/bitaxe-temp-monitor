# Bitaxe Gamma 601 Hyper-Tuning Review and Future-Session Brief

> **Purpose:** This document preserves the July 21, 2026 read-only review of this
> repository's hyper-tuning approach so a future development or diagnostic session
> can resume with the same context. It contains no miner IP address, MAC address,
> nickname, pool credentials, or other private device identifiers.

## How to use this document in a future session

Ask the assistant to read this file before proposing or implementing tuning changes.
A useful instruction is:

> Read `HYPERTUNING_REVIEW.md`, then verify every code/config/firmware assumption
> against the current repository and device state. Treat the document as historical
> context, not as proof that values or firmware behavior have remained unchanged.

Before acting on this review, a future session should re-check:

- The current Git branch, commit, and working-tree changes.
- The active numeric values in `config.json` without displaying private miner data.
- The miner's installed ESP-Miner version.
- The current upstream ESP-Miner API and Gamma 601 defaults.
- Whether any local metrics history has since been collected.
- The exact meaning of a reported "crash": ESP32 reboot, zero-hash state, regulator
  fault, network/pool failure, or complete loss of power.

## Review metadata and scope

- Review date: **2026-07-21**
- Repository: `bitaxe-temp-monitor`
- Branch at review time: `optimize-for-hash`
- Commit baseline at review time: `c398ebd4ce6dda2317cb7b4700c4eca54bf27a94`
- Hardware in use: Bitaxe Gamma 601 / BM1370
- Reported experience: approximately 2.2 TH/s was stable throughout winter, but
  began crashing after a relatively small summer temperature increase.
- Review type: architecture, control strategy, hardware/firmware behavior, and
  configuration analysis.
- This review did not modify code. The repository already had unrelated or earlier
  review changes in the working tree at the time of analysis.

The phrase "2.2 GHz" was interpreted as **2.2 TH/s (2,200 GH/s)** because the
configured ASIC frequency was approximately 1.07 GHz. If the ASIC itself was
literally operated at 2,200 MHz, that is a substantially more extreme condition and
requires a separate analysis.

## Executive conclusion

The project has a useful monitoring foundation and a reasonable experimental
hill-climber, but its current control strategy should not yet be treated as a safe,
hardware-aware hyper-tuner for unattended, all-season operation.

The principal architectural problem is **failure classification**. A decline in
hashrate, domain imbalance, or elevated error percentage is frequently interpreted
as insufficient core voltage. The corresponding recovery action is generally to add
voltage until the configured maximum, unless the ASIC or voltage regulator is
already within only 2 degrees Celsius of a hard limit.

On a Gamma 601, the same symptoms can instead be caused by:

- Reduced ASIC timing margin as junction temperature rises.
- Voltage-regulator overtemperature, overcurrent, or another TPS546D24A condition.
- Input-voltage sag through the PSU, cable, barrel connector, or board path.
- Cooling saturation while the reported temperature is still below its hard limit.
- A fan, heatsink-contact, or airflow problem.
- A pool, Wi-Fi, Stratum, or hashrate-estimation issue.
- A difference between requested and actually resolved ASIC frequency.
- A latched regulator or other hardware fault.

Several of those conditions are worsened by increasing voltage. In warm weather this
can create a positive feedback loop: reduced margin causes an error/hashrate symptom,
the tuner adds voltage, power and temperature rise, and the remaining margin shrinks
further.

The desired objective should be reframed from **maximum short-window raw hashrate**
to **maximum sustained accepted work within a qualified thermal and electrical
envelope**. A lower profile that mines continuously will normally produce more useful
work than a higher profile that faults, reboots, stops hashing, or needs manual
intervention.

## Confirmed behavior while mining

The ordinary tuning path still changes ASIC frequency and core voltage through a
live `PATCH /api/system` request while the Bitaxe is mining. The tool does not
explicitly pause mining before normal adjustments. Relevant implementation points:

- Live system-setting request: [`autotune.py`](autotune.py), function
  `apply_system_settings` near line 660 at review time.
- Normal setting application: `autotune.py`, near line 1941 at review time.

Two behaviors can nevertheless interrupt or destabilize mining:

1. Starting a tuner immediately applies the configured start profile before any
   observation is collected. At review time this was 1,070 MHz / 1,300 mV. If that
   winter-aggressive point is unstable in summer, simply starting a session can
   reproduce the failure before the tuner gets enough evidence to derate.
2. Flatline recovery deliberately applies a recovery profile and reboots the miner.
   That path interrupts mining by design.

Thus, the tool remains designed to adjust a live miner, but setting transitions may
briefly disturb work and reboot-based recovery necessarily stops it temporarily.

## Active configuration at review time

Only non-private numeric and model fields were examined. These values may have
changed since the review and must be re-read before future decisions.

| Setting | Reviewed value | Interpretation |
|---|---:|---|
| Model | Gamma 601 / BM1370 | Single BM1370 Bitaxe |
| Start frequency | 1,070 MHz | Immediately applied at tuner startup |
| Minimum frequency | 1,000 MHz | Still a substantial overclock relative to upstream default |
| Maximum frequency | 1,200 MHz | Permits a significantly more aggressive point |
| Start core voltage | 1,300 mV | Aggressive initial voltage |
| Minimum core voltage | 1,175 mV | Optimization lower bound, not necessarily a recovery-safe floor |
| Maximum core voltage | 1,340 mV | Recovery and climbing may continue to this value |
| Hashrate target | 2,400 GH/s | 2.2 TH/s is treated as a waypoint, not success |
| ASIC temperature limit | 65 C | Hard limit used by tuner |
| VR temperature limit | 89 C | Hard regulator-temperature limit |
| Power limit | 44 W | High ceiling relative to stock Gamma PSU guidance |
| Maximum error | 1% | Error-recovery mode starts above this |
| Frequency step | 5 MHz | Fine-grained adjustment |
| Voltage step | 5 mV | Fine-grained adjustment |
| Post-change settle time | 30 seconds | Samples are ignored during this period |
| Observation window | 180 seconds | Roughly 36 samples at a five-second cadence |
| Hashrate-drop confirmation | 3 observation sets | Used before one undervoltage path triggers |
| Safe-pairing table | Disabled | Frequency and voltage are explored independently |
| Historical goal | Best hashrate | Favors maximum raw performance |

The relevant historical values are in [`config.json`](config.json). That file can
contain private miner information and should never be copied wholesale into a chat,
issue, or public log.

## Hardware and firmware context

The current upstream ESP-Miner master configuration for board 601 specified **525
MHz / 1,150 mV** at review time. This is a firmware reference point, not a published
BM1370 absolute-safe specification. Older firmware and community examples have used
different defaults, so the installed firmware version always matters.

Compared with the upstream 525 MHz / 1,150 mV reference:

- The configured 1,070 MHz start is just over twice the clock frequency.
- The configured 1,300 mV start is approximately 13% higher voltage.
- Using the rough CMOS dynamic-power relationship `P proportional to V squared times
  f`, the start profile represents approximately **2.6 times** the ASIC dynamic
  switching load of that reference point.
- The 1,200 MHz / 1,340 mV maximum represents approximately **3.1 times** that rough
  dynamic switching load.

Those multipliers are engineering estimates rather than board-power predictions.
They exclude leakage, regulator efficiency, fan power, workload behavior, thermal
effects, and measurement error. Their purpose is to show why a modest ambient change
can matter greatly near an extreme operating point.

The official Gamma hardware project describes the single BM1370 contribution as
roughly **1.2 TH/s**, warns that the Gamma uses more power and is easier to overheat,
especially on stock cooling, and requires active cooling. A 2.2 TH/s result is about
83% above that nominal per-chip hashrate.

The BM1370 is proprietary and not documented with a public, manufacturer-qualified
per-chip voltage/frequency curve. Any local scaling table is therefore experimental
and device/cooling/firmware dependent.

## Current control-loop outline

At a high level, the reviewed tuner behaves as follows:

1. Load per-miner min/start/max frequency and voltage plus safety limits.
2. Immediately apply the configured start frequency and voltage.
3. Poll `/api/system/info` at a fixed five-second sample cadence.
4. Before normal observation, perform immediate hard-limit/sensor checks.
5. After a setting change, wait for the configured settling period.
6. Collect an observation window and average temperature, VR temperature, power,
   current/raw hashrate, fan percentage, domain hashrate, frequency, core voltage,
   and available error/share counters.
7. Track the maximum window-average hashrate seen during the run.
8. If a hard safety limit is exceeded, lower frequency and voltage by one step when
   safe-pair tiers are disabled.
9. If error rate is high, raise voltage unless ASIC or VR temperature is within 2 C
   of the limit; at maximum voltage, lower frequency.
10. If post-frequency-increase hashrate drops or domains are imbalanced, enter
    "undervoltage" recovery, raise voltage to maximum, then lower frequency toward
    the original start frequency if recovery fails.
11. If ordinary headroom exists and hashrate remains below target, increase frequency
    or voltage according to relative progress through the configured ranges.
12. If a flatline is detected at a configured maximum, try historical recovery
    profiles and reboot-based staged recovery.

## Strengths worth preserving

- ASIC temperature, VR temperature, power, hashrate, errors, and domain behavior are
  all considered somewhere in the system.
- Missing or invalid critical safety telemetry is no longer treated as an artificially
  cold or zero-power state.
- There is an immediate safety path in addition to averaged decisions.
- Changes are bounded by explicit per-miner limits.
- A settling period is separated from the observation period.
- The reviewed 180-second window is substantially better than the built-in
  five-second default.
- Adjustment steps are small.
- Miner histories and profiles are associated with individual devices.
- Observation summaries and share/error counters are available for future analysis.
- Recovery does not consist solely of continuing to climb forever.
- Normal adjustments use ESP-Miner's live API and remain compatible with mining in
  progress.

## Prioritized findings

### 1. The configured start profile is not a conservative recovery baseline

Every tuning run begins at 1,070 MHz / 1,300 mV. This is close to the reported
winter-stable 2.2 TH/s region and is already aggressive relative to upstream stock
configuration. Summer operation can therefore fail at startup before meaningful
classification or thermal observation occurs.

The start profile should conceptually be a reliably recoverable state. The tuner can
then approach a performance envelope after verifying hardware health and thermal
conditions.

### 2. The configured minimum frequency is not an emergency-safe floor

The 1,000 MHz minimum is still approximately 90% above the upstream 525 MHz reference.
The controller cannot retreat to a stock-like profile if cooling, input power, the
regulator, or an especially hot ambient condition demands a large derating.

An optimization floor and an emergency recovery floor should be separate concepts.

### 3. The target actively pushes beyond the demonstrated winter point

The configured target is 2,400 GH/s. While averaged hashrate remains below that target
and selected limits appear to have headroom, the controller continues climbing.

Consequently, the winter-stable 2,200 GH/s result is not a ceiling or successful
terminal state. It is an intermediate point on the route toward another 200 GH/s.

### 4. Hashrate loss and domain imbalance are not unique undervoltage diagnoses

The tuner labels a confirmed post-frequency-increase hashrate drop or large domain
imbalance as suspected undervoltage and tries voltage increases first. These symptoms
can also arise from heat, regulator/input-power problems, firmware telemetry,
frequency resolution, mining variance, or external pool/network conditions.

Voltage should be increased only when the miner is cool, power delivery is stable,
fault flags are clear, actual voltage and frequency are understood, and the evidence
specifically supports insufficient timing voltage.

### 5. Error recovery can add heat at the wrong time

Above the configured error threshold, the current policy normally raises voltage
unless ASIC or VR temperature is already within 2 C of a hard limit. A system may be
thermally or electrically constrained well before reaching that narrow boundary.

Fan saturation, temperature slope, input voltage, current, power fault, and actual
core voltage should influence the decision before another voltage increase.

### 6. Normal climbing lacks VR-temperature guardband

The ordinary climb condition uses ASIC temperature, power, hashrate target, and
recovery state. It does not impose a comparable VR-temperature margin before raising
frequency or voltage. The instantaneous safety path responds only after VR
temperature exceeds its hard limit.

The regulator needs its own preemptive guardband and rate-of-rise treatment.

### 7. Peak hashrate is a poor recovery target

The highest observation-window average seen during a run becomes the recovery target.
It can represent a cool startup interval, a lucky estimation window, a transient
spike, or a state that was never thermally qualified. A warm system should not be
forced to reproduce a cold-session peak as proof of health.

### 8. Three minutes screens candidates but does not qualify stability

The reviewed 180-second window is sufficient to reject many obvious failures. It is
not sufficient to demonstrate full heatsink/PCB/VRM thermal equilibrium, PSU behavior
under prolonged load, long-window accepted hashrate, or resistance to intermittent
faults.

Suggested conceptual stages are:

- **Screening:** a few minutes to reject obviously bad points.
- **Candidate qualification:** tens of minutes to hours, using at least 10-minute and
  one-hour metrics.
- **Profile promotion:** sustained operation over many hours and meaningful hot
  ambient periods.

These durations are engineering suggestions, not official Bitaxe limits.

### 9. Raw/current hashrate dominates the objective

The tuner averages the firmware's `hashRate` field over its own observation window.
It does collect several share/error counters, but the climb target and historical
goal remain centered on raw hashrate.

Current firmware exposes one-minute, ten-minute, and one-hour hashrates. Long-window
accepted work, faults, rejects, errors, efficiency, and stability should outrank a
short raw GH/s peak.

### 10. Requested frequency is used instead of actual resolved frequency

ESP-Miner now exposes `actualFrequency`. PLL resolution can make the physical ASIC
frequency differ from the requested value. Candidate profiles should be compared and
stored using the actual operating frequency.

### 11. Available regulator and system fault telemetry is not part of diagnosis

Current ESP-Miner telemetry includes `power_fault`, `hardware_fault`, `resetReason`,
`miningPaused`, input `voltage`, `current`, fan RPM, actual frequency, and actual core
voltage. These fields can distinguish a voltage-margin issue from regulator shutdown,
input sag, a reboot, mining pause, or cooling failure. The current tuner does not use
them as primary decision inputs.

### 12. Thermal response lowers voltage and frequency together

With safe-pairing disabled, a safety step lowers both frequency and voltage by their
fixed steps. Lowering voltage at the same time as frequency can preserve or even
reduce timing margin in an uncontrolled way.

A safer ambiguous-case response is often to lower frequency while initially holding
voltage, verify recovery, and only then reduce voltage carefully for efficiency.

### 13. Historical best profiles are not conditioned on season or environment

A winter profile can appear safe in its recorded winter temperatures and later be
selected as "best" during summer. Profile history should include or infer ambient
conditions, cooling configuration, firmware version, fan behavior, and qualification
duration.

### 14. Flatline detection is too generic

A nearly constant averaged hashrate at a configured maximum can be healthy, while a
dead/noisy state may avoid an equality-style detector. Flatline handling should use a
combination of accepted-share progress, expected versus actual hashrate, mining state,
actual core voltage, low-power signatures, and explicit faults.

### 15. The optional safe-pairing table lacks visible qualification provenance

The table in [`cpu_voltage_scaling_safeguards.csv`](cpu_voltage_scaling_safeguards.csv)
maps 525 MHz to 1,089 mV and 1,075 MHz to 1,312 mV / approximately 2,193 GH/s. The
525 MHz voltage is below the reviewed upstream 601 default of 1,150 mV.

Because the BM1370 lacks a public manufacturer V/f characterization, this table
should be treated as an experimental curve, not an official safe curve. Its sample
population, cooling, ambient temperature, firmware, PSU, soak time, and stability
criteria should be documented before it is used as a safety authority.

## Interpretation of the winter-to-summer failure

The leading engineering interpretation is:

1. The ASIC was operating far above its nominal point at approximately 2.2 TH/s.
2. Winter ambient temperature provided additional ASIC, VRM, and PSU margin.
3. Summer reduced the temperature difference available to move heat from the
   heatsink, PCB, regulator, cable, and power supply.
4. ASIC timing margin, regulator thermal/current margin, or input-power margin was
   consumed.
5. The miner crossed one of those margins intermittently and crashed or stopped
   hashing.

This is not a confirmed root cause because no synchronized pre-failure fault,
reset-reason, actual-voltage, input-voltage, or thermal-trend snapshot was available.

"Winter stable" should be interpreted as **stable under the observed winter
conditions**, not as a fully qualified all-season voltage/frequency pair.

## Recommended conceptual architecture

The tuning system should be divided into two related but distinct functions.

### A. Profile discovery and qualification

The discovery tuner characterizes this individual miner. It should:

1. Begin from a conservative, known-recoverable profile.
2. Verify board model, firmware, telemetry validity, input power, fan operation,
   actual core voltage, actual frequency, mining state, and fault flags.
3. Establish a thermally soaked baseline.
4. Change only one actuator at a time.
5. For each useful frequency, find a candidate minimum stable voltage under known
   thermal conditions.
6. Add deliberate voltage, temperature, and ambient guardbands.
7. Evaluate accepted work and errors over long windows.
8. Promote only profiles that survive meaningful qualification.
9. Associate results with miner identity, firmware version, cooling configuration,
   ambient/intake-temperature bucket, PSU setup, and qualification duration.

Its result should be a **stable operating envelope**, not a single best row.

### B. Runtime thermal and fault governor

The runtime governor should stay inside the qualified envelope while mining. It
should have:

- A fast safety loop, operating on the order of seconds, for sensor loss, fan failure,
  zero hash, regulator/hardware fault, input sag, excessive temperature, excessive
  power, or rapid temperature rise.
- A slower optimization loop, operating over minutes or longer, using ten-minute and
  one-hour accepted-work and efficiency evidence.
- Hysteresis so a thermal derating is not immediately followed by another climb.
- Cooldown/lockout after regulator or hardware faults.
- Fan saturation and temperature-slope awareness.
- Seasonal or ambient-conditioned derating.
- Fault-specific recovery actions.

The hashrate target should act as a **cap**, not a demand. When environmental
headroom disappears, the correct runtime outcome may be a lower hashrate.

## Recommended objective hierarchy

Candidate selection should prioritize:

1. No regulator/hardware faults, resets, zero-hash states, or unsafe telemetry.
2. Sustained accepted shares or accepted work.
3. Adequate ASIC, VR, fan, input-voltage, current, and power headroom.
4. Low hardware-error and rejected-share rates.
5. Efficiency in J/TH.
6. Raw hashrate as the final optimization dimension.

A 2.05-2.1 TH/s profile that mines through an entire hot season is normally superior
to a 2.2-2.4 TH/s profile that periodically stops.

## Failure-classification guide

| Evidence | Likely class | Conceptual response |
|---|---|---|
| ASIC/VR temperature rising and fan near maximum | Cooling saturation | Reduce frequency promptly; do not add voltage |
| High errors, cool ASIC/VR, stable input, no faults | Possible timing-voltage margin | A small voltage test may be justified if thermal/current headroom is real |
| Input voltage falls as load rises | PSU/cable/connector limitation | Reduce load and investigate power delivery |
| `power_fault` or `hardware_fault` populated | Hardware/regulator fault | Stop optimization, preserve the fault, use firmware-aware recovery |
| 0 GH/s, low power, actual core voltage near zero | Regulator/ASIC power-off state | Treat as regulator shutdown, not ordinary flatline |
| Hashrate falls without matching local thermal/error/power behavior | Pool/network/measurement | Do not change V/f until the external cause is excluded |
| Requested and actual frequency differ | PLL resolution | Evaluate and index the profile by actual frequency |
| Reset reason indicates watchdog or brownout | System/input-power instability | Diagnose the reset before resuming overclock |
| Fan command is high but RPM is unexpectedly low | Fan/airflow problem | Derate and inspect cooling |

When the cause is ambiguous, the preferred initial response is generally to **reduce
frequency while holding voltage**, then observe whether timing and hashing recover.
Once stable and cool, voltage can be reduced cautiously for efficiency. Increasing
voltage should require affirmative evidence of a cool, electrically healthy timing
margin problem.

## Cooling and power-delivery considerations

The official Gamma project states that:

- Active cooling is mandatory.
- The Gamma is easier to overheat than earlier models, particularly with stock
  heatsink/fan hardware.
- Thermal-interface quality matters.
- Input must be 5 V.
- The supply must deliver more than 4 A without falling below 5 V.
- Even stock operation may need a 25-30 W rated supply to deliver power reliably.

The configured 44 W software ceiling does not prove that the miner consumes 44 W,
but it allows operation well above stock power-supply guidance. At 5 V, 44 W would
correspond to 8.8 A before measurement and conversion differences.

Future diagnosis should therefore verify:

- Input voltage measured at the board under load.
- PSU continuous rating and PSU temperature.
- Cable length and conductor gauge.
- Barrel-connector fit and connector temperature.
- Visible or olfactory evidence of connector heating.
- Fan RPM as well as PWM percentage.
- Airflow over both the ASIC cooler and regulator/PCB area.
- Heatsink pressure, alignment, thermal compound, and contact quality.
- Dust accumulation and intake-air recirculation.

Do not compensate for input droop by arbitrarily raising the PSU output beyond the
device and vendor ratings.

## Telemetry to capture at the next failure

Capture a synchronized snapshot immediately before and after failure, including:

- ESP-Miner firmware version.
- Requested frequency.
- `actualFrequency`.
- Configured core voltage.
- `coreVoltageActual`.
- ASIC temperature and recent slope.
- VR temperature and recent slope.
- Input voltage.
- Current.
- Power.
- Fan percentage.
- Fan RPM.
- Error percentage.
- `hashRate`, `hashRate_1m`, `hashRate_10m`, and `hashRate_1h`.
- Accepted and rejected share-counter deltas.
- Per-domain hashrate.
- `power_fault`.
- `hardware_fault`.
- `miningPaused`.
- `resetReason` after a reboot.
- Whether AxeOS remains reachable.
- Whether the display remains responsive.
- Approximate intake/room temperature.
- PSU, cable, connector, fan, and cooling configuration.

High-value signatures include:

- **Zero hash + approximately 5 W + actual core voltage near zero + power fault:**
  likely regulator shutdown or a related power fault.
- **Rising error rate/hash decline + normal actual core voltage + no regulator fault:**
  more consistent with ASIC timing/thermal instability.
- **ESP32 brownout/reset reason:** more consistent with input-power or system
  stability.
- **Normal local telemetry but poor accepted work:** more consistent with pool,
  network, or hashrate-estimation behavior.

## Recommended policy for this miner

Based on the reported seasonal behavior:

- Treat approximately 2.2 TH/s as the observed **cold-condition edge**, not the
  normal all-season target.
- Establish a conservative recovery profile well below the current 1,000 MHz floor.
- Begin warm-weather tuning below 2.2 TH/s.
- Qualify profiles at the hottest expected intake temperature.
- Preserve meaningful ASIC and regulator guardband.
- Require remaining fan control authority rather than relying on continuous fan
  saturation.
- Derate frequency first when warm-weather instability appears.
- Add voltage only when telemetry specifically supports insufficient timing voltage.
- Treat 2.4 TH/s as an experimental upper bound, if used at all, rather than a target
  the runtime governor must continually pursue.
- Keep winter and summer qualification data separate or associate it with
  temperature/cooling buckets.
- Promote a best profile only after long-duration accepted-work stability through a
  meaningful hot period.

The recommended objective statement is:

> Find the highest sustained accepted hashrate that remains fault-free with adequate
> ASIC, regulator, fan, and input-power margin under the worst expected ambient
> conditions.

## Firmware-version considerations

At the implementation follow-up, the official ESP-Miner release page listed v2.14.2
as the latest stable release. The reviewed live Gamma 601 also reported ESP-Miner
and AxeOS v2.14.2. The v2.14 series included changes directly relevant to this tuner:

- Reporting of actual resolved ASIC frequency.
- Fan-controller tuning.
- Power-reading race-condition and error-handling fixes.
- Hashrate-spike fixes.
- Mining pause/resume support.

Do not blindly recommend an upgrade without first recording the installed version,
reviewing release notes, confirming board compatibility, and preserving current
configuration. However, small hashrate/power comparisons from older firmware may be
less reliable because of these known measurement changes.

## Implementation follow-up: fault-aware recovery

The recovery recommendations were implemented after the read-only review. The
implementation intentionally leaves the ordinary live `PATCH /api/system` tuning
behavior intact while replacing ambiguous, voltage-first crash handling with a
fault-aware state machine.

Implemented behavior:

- Fast classification of explicit `power_fault` / `hardware_fault`, regulator-off
  telemetry, persistent zero hash, low 5 V input, fan stall, mining pause, API outage,
  and uptime reset.
- A separate conservative recovery pair. Blank overrides use the device's
  `/api/system/asic` default frequency and voltage (525 MHz / 1,150 mV on the probed
  Gamma 601); per-miner overrides are supported.
- New sessions start at that recovery pair, soak for two healthy minutes by default,
  and ramp under safety gates instead of immediately applying the aggressive saved
  start profile. This behavior is configurable.
- Safe settings are applied before an automatic restart.
- Restart attempts use a rolling budget rather than an unlimited loop.
- Recovery is verified with a continuous healthy soak, not one good poll and not an
  increase in rejected shares.
- A failed profile lowers the run's maximum allowed frequency and is persisted with
  a quarantine expiry.
- A verified recovery enters a cooldown during which the tuner holds the safe pair.
- Repeated crashes or failed recovery enter a persistent safe hold. Both UIs expose
  an explicitly confirmed **Clear Recovery Lockout** action.
- Recovery audit-event payloads exclude device/network/pool identity and credential
  fields. The per-miner filename may still be derived from the device MAC address.
- Planned UI/scheduled resets do not count as crashes; scheduled resets are skipped
  while tuning or profile application is active.
- Hashrate/domain and error recovery now roll frequency back first. VCORE can rise
  for a continuing high-error condition only after frequency rollback and only with
  strong thermal, VR, input-voltage, power, and fan headroom.
- Zero hash is evaluated by the fast crash detector before the slow optimization
  path, so it cannot be interpreted as spare headroom and cause an upward climb.

The live follow-up probe was read-only. It used `GET /api/system/info` and
`GET /api/system/asic`; it did not apply settings or restart the miner. At that time
the miner was healthy at its normal 625 MHz / 1,150 mV configured profile, with
approximately 1.22-1.28 TH/s, 53 C ASIC temperature, 58 C VR temperature, about
21.4 W, 5.289 V input telemetry, and a working fan. Absence of `power_fault` and
`hardware_fault` in that healthy response is treated as a clear condition rather
than as missing/failed telemetry.

### Recovery-state files

- `logs/recovery-state-<miner>.json`: atomic persistent lockout, cap, cooldown,
  crash count, restart window, and failed-profile metadata.
- `logs/recovery-events-<miner>.jsonl`: append-only crash/restart/verification/reset
  audit events with a restricted telemetry snapshot.

Default policy values are documented in `README.md` and `config.example.json`.
Future sessions should inspect those files and current `config.json`, because policy
values can be changed without altering this historical report.

## Implementation follow-up: reversible hypertuning

The noise-aware hypertuning recommendations were implemented later on July 21, 2026,
on top of recovery baseline commit `e68851b`. The implementation was developed and
tested without applying settings to the live miner.

The new optimizer is isolated in `hypertune.py`; it consumes completed telemetry
windows and emits optional operating-point requests, but performs no device/network
I/O itself. `autotune.py` remains the integration layer, and the fast recovery and
safety paths remain authoritative.

Implemented behavior:

- Reversible A-B-A champion/challenger/return trials to control for drift.
- Repeated independent challenger wins before promotion.
- Robust median, p10, median-absolute-deviation, and noise-floor comparisons.
- Coarse-to-fine upward frequency search, followed by a deliberate lower-frequency
  neighbor test when marginal throughput is exhausted.
- Verification that firmware-reported frequency/VCORE changed; missing critical
  operating, thermal, power, input-voltage, or fan telemetry pauses exploration.
- The per-miner hashrate setting now acts as an optional cap, not a demand. Tier and
  expected hashrates remain diagnostic values.
- Small voltage probes only after the frequency frontier is bracketed and only when
  error/yield evidence, input power, thermal/VR slopes, power headroom, and cooling
  reserve support a timing-margin hypothesis. A 100% fan blocks voltage increases,
  but not frequency-only characterization.
- Safe-tier voltage floors are honored only when safe pairing is enabled and can
  never exceed the configured voltage ceiling.
- Multi-window maximum-TH qualification followed by voltage-first, then
  frequency-based efficiency descent under an anchored maximum-hashrate floor.
- Environment buckets derived from the recovery-profile ASIC temperature, with a
  user cooling-profile label and firmware/board/ASIC context in the persisted record.
- Atomic, advisory qualified-profile persistence. Missing, corrupt, full, or
  unwritable history storage cannot stop mining, recovery, or in-memory optimization.
- Recovery, API outages/reconnects, safety changes, and failed setting writes discard
  stale A-B-A evidence and restart local characterization safely.
- Extended CSV evidence and robust historical Apply Best aggregation that favors
  repeatedly visited profiles over one lucky observation.
- Live optimizer status in the web dashboard and `GET /api/autotune/status`.
- Validated settings in both UIs; the desktop global-settings dialog is scrollable.
- A conservative 180-second evidence-window default for new installs. Existing
  configuration values are retained during migration.

Important remaining evidence limits:

- Temperature buckets use the recovery-point ASIC temperature as an environment
  proxy because no intake/ambient sensor is available. They are not literal room
  temperature.
- Qualified records are retained for inspection and future learning but are not
  blindly re-applied or used to skip safe startup. This is intentional until a
  persisted profile has stronger hot-ambient, firmware-compatible validation.
- The default three final qualification windows are a screening/short qualification,
  not proof of all-season or multi-hour stability. Operators should require longer
  real-world fault-free mining before treating an extreme profile as durable.
- Accepted/rejected deltas, actual frequency/VCORE, thermal slopes, and domain spread
  are recorded and used as quality/safety evidence, but pool/network randomness can
  never be eliminated by a local controller.

## Uncertainties and evidence limits

- No synchronized telemetry from an actual summer crash was available.
- No in-workspace seasonal metrics log was found during this review; logs may exist
  elsewhere or may be generated later.
- No firmware behavior during the user's actual summer failure was captured. The
  healthy follow-up probe established v2.14.2 only for the later normal run.
- The PSU, cable, barrel connector, cooler, fan, heatsink interface, and room
  temperature were not inspected.
- The exact failure mode described as "crashing" was not established.
- Upstream default frequency/voltage values are version-dependent and are not a
  substitute for a BM1370 manufacturer operating specification.
- Rough dynamic-power multipliers are explanatory estimates, not measured power.
- The TPS546D24A supports configurable fault responses, so observed behavior depends
  on the firmware's regulator configuration and version.

These uncertainties should prevent overconfident claims that the summer issue is
solely ASIC temperature or solely undervoltage.

## Primary external references

- [Official bitaxeGamma hardware repository and README](https://github.com/bitaxeorg/bitaxegamma)
- [Official ESP-Miner repository and overclocking warning](https://github.com/bitaxeorg/ESP-Miner)
- [Current upstream Gamma 601 configuration](https://raw.githubusercontent.com/bitaxeorg/ESP-Miner/master/config-601.cvs)
- [Current upstream ESP-Miner OpenAPI specification](https://raw.githubusercontent.com/bitaxeorg/ESP-Miner/master/main/http_server/openapi.yaml)
- [Official ESP-Miner releases](https://github.com/bitaxeorg/ESP-Miner/releases)
- [Official TPS546D24A fault-handling PR #780](https://github.com/bitaxeorg/ESP-Miner/pull/780)
- [Historical Gamma/TPS546 zero-hash issue #588](https://github.com/bitaxeorg/ESP-Miner/issues/588)
- [Texas Instruments TPS546D24A datasheet](https://www.ti.com/lit/ds/symlink/tps546d24a.pdf)
- [OSMU BM1370 technical overview](https://osmu.wiki/osmu-lab/bm1370/)
- [OSMU Bitaxe API overview](https://osmu.wiki/bitaxe/api/)

## Implementation update — staged control and replayable evidence

The follow-on implementation now supplies the commissioning foundation this review
recommended:

- `observe`, `commission`, and `active` modes are explicit. In a healthy run, observe
  and commission attach to the current live requested point without a startup PATCH;
  a persisted recovery hold/cooldown still enforces its safe profile. Observe cannot
  make optimizer writes. Commission prefers a one-step lower fixed-voltage A-B-A
  trial, but when attached at the recovery floor it performs bounded upward A-B-A
  confirmations followed by a separately qualified final B window. A floor with no
  runtime headroom is reported as inconclusive rather than complete. Recovery and
  safety can supersede both modes.
- Preflight reports every gate in one result: telemetry validity, hashrate, actual
  frequency/VCORE, ASIC and optional VR temperature, power, input voltage, fan,
  errors, thermal slopes, domain balance, guardbands, and cooling saturation.
- Each run has an atomic session manifest plus correlated JSONL events, per-poll
  samples, and rolling incident snapshots. Window and legacy CSV records carry
  session/window/trial IDs and UTC timestamps.
- Optimizer events persist the complete `TuningObservation`, controller state before
  and after each decision, decision output, A-B-A references, exact comparison
  thresholds/outcomes, promotions, and phase transitions. This is enough to explain
  decisions and replay the deterministic controller offline.
- Setting actuation distinguishes requested, HTTP-acknowledged, telemetry-verified,
  and mismatched states with request IDs and latency.
- Structured writes are asynchronous, bounded, rotating, retained, redacted, and
  advisory. Queue drops and filesystem failures are surfaced through the live status
  API/UI but cannot interrupt miner control. Legacy CSV failures are advisory too.

The recommended deployment sequence is now: run `observe` through representative
warm conditions; inspect preflight and logger health; run `commission` to validate
actuation/return behavior; then deliberately select `active`. A winter-qualified
champion should still not be treated as summer-qualified evidence merely because the
software can replay it.

## Implementation update — commissioned Active authorization and floor bridge

The July 22, 2026 follow-up closes the unsafe gap between a 525 MHz recovery floor
and the configured 1,000–1,200 MHz Active range:

- A passed Commission run writes an atomic per-device receipt containing its exact
  tuning bounds, device/firmware context, confirmation counts, attached point, and
  qualified anchor. Starting a new Commission run invalidates the prior receipt
  before any trial begins.
- Active mode performs no settings write unless the receipt is passed, current,
  bound to the unchanged device/context and tuning envelope, above the recovery
  floor, and at or below the recovery runtime cap.
- Active starts at the commissioned anchor instead of the configured 1,070 MHz start,
  qualifies its startup soak at that same anchor, and then uses a configurable 5 MHz
  bridge toward the 1,000 MHz optimization floor. The crash-recovery runtime cap and
  every telemetry/preflight gate remain authoritative at each step.
- Crash attribution now uses the requested frequency/voltage that was operating when
  the fault developed. Collapsed actual PLL/VCORE values remain in the incident
  record as symptoms and no longer create an incorrect cap at the recovery floor.
- The recovery state now retains a durable most-recent-crash timestamp after rolling
  quarantine expiry. Any crash newer than a receipt invalidates it, and a crash
  observed during Active revokes the current session immediately. Recovery and
  monitoring continue. Active now automatically runs the same bounded reversible
  Commission check after verified recovery, cooldown, and a healthy startup soak;
  a passed receipt restores authorization and resumes the guarded bridge without an
  operator mode change. Failed attempts remain at the safe point and retry with
  bounded exponential backoff.
- Commission terminal states are truthful: `passed`, `failed`, and `inconclusive`
  are distinct. Only `passed` can create an Active authorization receipt.

### Live floor-bridge validation on July 22, 2026

The bounded Commission run completed successfully on the current Gamma 601 without
starting Active mode:

- Attached at the firmware recovery point, 525 MHz / 1,150 mV, without an optimizer
  startup write. A persisted recovery action reasserted that same point.
- Qualified two independent 525→530→525 MHz A-B-A trials at fixed 1,150 mV. Both
  requested and actual PLL telemetry reported the complete transitions and returns.
- Performed a separate final 530 MHz qualification window and left the miner at that
  anchor when the commissioning worker was stopped.
- Final-anchor observation: median 1,093.2 GH/s, p10 1,037.2 GH/s, mean 1,089.5 GH/s,
  0.397% error, 19.31 W, 52.53 C ASIC, 56.06 C VR, minimum 5,312.5 mV input, actual
  VCORE approximately 1,142 mV, and non-rising ASIC/VR/power slopes.
- One isolated zero-hash poll occurred during the second challenger. Hashing resumed
  on the next poll with normal PLL/VCORE/power. The 30-second crash persistence rule
  prevented a false restart, while Commission discarded the partial window and
  collected a new full window before proceeding.
- The completed structured journal contained 57 events, seven evidence windows, six
  setting requests, six acknowledgements/readback verifications, two started and two
  completed trials, no unresolved request/trial IDs, and no replay warnings/errors.
  Logger health reported 391 records written with zero drops, failures, or incidents.
- The durable receipt records a passed outcome, 2/2 confirmations, the 530/1,150
  anchor, unchanged 1,000–1,200 MHz and 1,175–1,340 mV tuning bounds, BM1370, board
  601, and ESP-Miner v2.14.2.
- The earlier regulator-off incident was corrected from a misattributed 50 MHz failed
  profile to the requested 625 MHz / 1,150 mV point. Its collapsed actual telemetry
  (50 MHz and 25 mV VCORE) remains preserved as evidence. The resulting temporary
  runtime ceiling is 575 MHz, so even a valid Active session cannot bridge above that
  cap until the quarantine expires or an operator deliberately clears it.

This validates 530 MHz / 1,150 mV as a controllable, presently healthy **handoff
anchor**, not as a demonstrated maximum-throughput profile or an all-season stability
guarantee. Active was deliberately left stopped after Commission. Future sessions
must re-read the live receipt, recovery state, firmware, and ambient conditions rather
than treating this historical result as permanent proof.

## Implementation update — transient liveness and resumable Active bridge

The later July 22 Active run advanced normally from the 530 MHz / 1,150 mV
commissioned anchor to 575 MHz / 1,175 mV. It then stopped moving because the earlier
625 MHz regulator-off failure imposed a temporary 575 MHz recovery ceiling. This was
an intentional recovery quarantine, but the old decision text incorrectly described
the 575→575 MHz no-op as an increase. The controller now reports an explicit recovery-
cap hold and states that progress toward the 1,000 MHz optimization floor will resume
when the quarantine expires.

The same run exposed a second observability issue: one axeOS poll reported an
instantaneous zero while the miner's PLL, VCORE, power, rolling hashrate, and subsequent
accepted work showed that mining never stopped. The controller correctly avoided a
restart, but its warning sounded like a confirmed outage and the raw poll was not
durably retained. The revised recovery path now:

- records structured `transient_zero_hash_started`, `pending`, and `cleared` events,
  each with privacy-limited telemetry;
- describes the first poll as an unconfirmed liveness check rather than a crash;
- treats accepted-share counter progress as definitive evidence that mining continued;
- counts repeated starts over the last hour as a leading indicator and raises the log
  severity only when they recur;
- continues to discard the partial evidence window so a volatile zero can never be
  interpreted as tuning headroom; and
- preserves immediate regulator-off and explicit hardware/power fault response, plus
  the configured persistent-zero recovery threshold when no liveness evidence returns.

Active startup was also made restart-safe for the below-floor bridge. With a valid
Commission receipt, healthy live telemetry, and a point between the commissioned
anchor and both the optimization floor and recovery cap, a restarted controller may
reattach without writing the older anchor back to the miner. The path rejects points
inside the optimization range, above the runtime cap, outside voltage bounds, or with
failed thermal, power, input-voltage, fan, PLL, VCORE, hashrate, pause, or fault gates.
This preserves bridge progress across application deployment without broadening the
Commission authorization into an unchecked resume mechanism.

The intended optimization sequence remains unchanged: bridge safely to the configured
1,000 MHz floor; run the reversible maximum-throughput frontier search up to the local
maximum or the configured 2.4 TH/s cap; qualify that maximum over repeated windows;
then lower voltage first and frequency second only while remaining above the maximum-
TH hashrate floor. With the configured 0% efficiency tolerance, the efficiency phase
is not authorized to trade away measured maximum throughput.

## Implementation update — fault-specific adaptive recovery and weather context

The next July 22, 2026 change replaces the one-dimensional “failed frequency means a
fixed cap for a day” model with persisted, candidate-level constraints while retaining
the old cap as a safe migration boundary.

### Recovery policy now implemented

- `regulator_off` creates a local electrical-profile constraint. It initially derates
  by the configured recovery step. After containment, each complete window at the
  current boundary must pass every optimizer preflight gate. Three qualified windows
  release 5 MHz by default. When the search returns near the failed frequency, the
  failed voltage pairing remains quarantined; the candidate must use at least the
  configured alternate-voltage delta (25 mV by default). The live controller can
  redirect an otherwise eligible optimizer proposal to that alternate pairing and
  resets trial evidence around the actual point used.
- A confirmed `zero_hash` failure creates a shorter local liveness constraint and a
  smaller initial frequency derate. The existing 30-second persistence/share-progress
  classifier remains upstream, so a one-poll axeOS zero is still not a crash.
- An unplanned reset or reset-associated API outage creates a system-reset constraint.
  Input undervoltage is classified as external-power evidence. Explicit firmware
  `power_fault` and `hardware_fault` values enter manual safe hold and are not
  automatically restarted.
- Related failures at nearby frequencies inside a persisted recurrence window are
  counted together. A second failure escalates to the longer containment duration.
- Candidate authorization occurs immediately before every live tuner settings PATCH.
  Frequency-reducing safety actions and recovery actions remain possible, while
  upward candidates above the active cap or inside a quarantined failed pairing are
  rejected with structured reasons. The manual historical **Apply Best Settings**
  path reconstructs the same persisted recovery envelope and cannot bypass it.
- `adaptive` enforces the new policy. `shadow` continues to enforce the conservative
  legacy cap while recording adaptive decisions. `legacy` retains the fixed behavior.
  Recovery-state version 1 migrates to version 2 as an explicit legacy constraint;
  its current 575 MHz ceiling and original expiry are preserved. The upgrade itself
  therefore cannot release the live constraint produced by the earlier 625 MHz /
  1,150 mV regulator collapse.

Constraint creation, stage changes, accepted evidence windows, release steps,
candidate authorizations/denials, alternate-pair redirects, shadow disagreements, and
expiry refreshes are written to the recovery audit JSONL and correlated structured
session journal. Live status now exposes the policy mode, runtime/configured ceiling,
cooldown, hold, latest crash, and privacy-limited active constraints.

### Outdoor context now implemented

Global Settings now accepts a postal/ZIP code plus two-letter country code. Optional
latitude and longitude take precedence when both are supplied. Open-Meteo provides
postal geocoding and current modeled conditions without adding a garage sensor:

- [Open-Meteo geocoding API](https://open-meteo.com/en/docs/geocoding-api)
- [Open-Meteo forecast and current-weather API](https://open-meteo.com/en/docs)

One process-wide daemon fetches weather asynchronously (15-minute default) and serves
cached snapshots to every miner. The miner loop never performs the weather request,
so DNS/provider latency and outages cannot delay crash detection or actuation. Cached
data older than the configured maximum age is marked invalid. Weather validity never
replaces Bitaxe safety telemetry and an outage does not stop tuning; it simply removes
weather-based qualification.

Each telemetry sample/window can now carry modeled outdoor temperature, relative
humidity, dew point, apparent temperature, cloud cover, solar radiation, and wind.
Window summaries add outdoor-temperature slope, valid-sample ratio, and ASIC/VR rise
above outdoors. The legacy CSV, structured observations, incident snapshots, crash
constraints, environment baselines, status endpoint, and human observation line all
carry the applicable context. Logs store an opaque location ID, not the configured
postal code or coordinates.

For recovery release, outdoor weather is deliberately asymmetric: evidence collected
at comparable or warmer outdoor temperature counts normally. If current outdoor
temperature is more than 5 C cooler than the failure conditions, the required healthy
window count doubles. Missing or stale weather falls back to internal telemetry-only
qualification. This does not mathematically reconstruct garage temperature—the garage
may lag outdoor changes—but it prevents the clearest version of the winter-night / hot-
afternoon evidence mistake while keeping the system usable without another sensor.

## Implementation update — domain-aware timing-margin diagnosis

The July 23, 2026 Active run supplied the evidence that the earlier generic
undervoltage handling lacked. At 895 MHz / 1,175 mV, repeated windows showed roughly
1.35 TH/s with near-zero aggregate errors, but the domain spread was 1.0 because one
BM1370 domain contributed almost no hashrate. At 900 MHz / 1,175 mV, all four domains
returned and aggregate throughput rose to roughly 1.7 TH/s, but errors rose to about
4–6%. The old policy treated the low aggregate error at 895 MHz as recovery, advanced
to 900 MHz, treated the high error at 900 MHz as a reason to roll back, and could
repeat that loop without testing the user's plausible low-VCORE hypothesis.

The new controller in `timing_margin.py` makes error/domain/yield evidence diagnostic
rather than using it as a voltage-safety veto:

- Every completed window retains per-domain mean and p10 hashrates, per-domain
  near-zero fractions, weakest/strongest and weakest/median ratios, and explicit
  collapsed-domain indexes. Raw recovery snapshots preserve the sanitized firmware
  domain arrays as well.
- A persistent near-zero domain, unhealthy domain ratio, excessive error percentage,
  or repeatedly poor expected-hashrate yield can trigger diagnosis. One volatile
  zero-hash poll remains owned by the faster liveness detector and cannot enter this
  path.
- Voltage authorization is separate and fail-closed: telemetry validity, no
  pause/fault, configured VCORE ceiling, ASIC/VR guardbands and non-rising trends,
  power reserve, input-voltage reserve, fan reserve, and actual-VCORE telemetry must
  all pass.
- An authorized diagnosis changes one variable: frequency stays fixed while VCORE
  rises in 5 mV steps. The default experiment is bounded to +25 mV and limits
  non-improving steps. It never widens the miner's configured voltage or hardware
  safety envelope.
- Requested settings are insufficient evidence. Firmware-reported actual VCORE must
  rise by the configured minimum, and all-domain productivity plus acceptable error
  and yield must repeat across confirmation windows.
- A qualified result becomes an expiring learned voltage floor. The floor applies
  monotonically to higher-frequency candidates, and candidate review prepares that
  VCORE at the current frequency before advancing frequency so the experiment still
  changes one independent variable at a time.
- An unsafe or ineffective probe rolls back to the origin VCORE, derates frequency,
  and cools down the failed exact pairing. A sufficiently different ASIC or modeled
  outdoor temperature permits a later environmental retry; otherwise ordinary
  optimizer, bridge, and Apply-Best candidates cannot immediately recreate it.
- Timing-margin evidence, active phase, safety-gate results, probe comparisons,
  qualification, derating, cooldowns, and learned floors persist atomically and are
  visible in the status API/UI and correlated run journal. Persistence remains
  advisory: a logging failure cannot stop mining or bypass a safety gate.

This policy does not assume every error or domain problem is undervoltage. It performs
a small, controlled same-frequency experiment to test that hypothesis. If measured
VCORE does not change, the domain does not recover, errors do not improve, or
temperature/power/cooling reserve is absent, the result is rollback and frequency
derating—not additional voltage. Crash recovery remains upstream and authoritative,
and maximum-throughput qualification plus throughput-preserving efficiency descent
remain downstream.

### Live acceptance on July 23, 2026

The deployed controller safely reattached to the live 895 MHz / 1,175 mV point without
a startup settings write. Its first 180-second window measured 1,372 GH/s mean
hashrate, 74.6% expected yield, 0.004% errors, 53.42 C ASIC, 66 C VR, 29.27 W, and a
persistent zero in domain 1. The independent voltage gates passed, so the controller
held 895 MHz and requested only 1,180 mV. Firmware readback moved from about 1,167 mV
to 1,173 mV, proving that the diagnostic VCORE step reached the hardware.

The next complete window still showed the collapsed domain and only 1,376 GH/s mean
hashrate. ASIC temperature rose to 55.14 C, VR to 66.94 C, power to 29.91 W, and the
fan saturated. Because cooling reserve had disappeared, the controller did not request
another voltage step. It rolled back to 1,175 mV and derated first to 890 MHz and then
to 885 MHz while the domain remained unhealthy.

The service was reloaded once more to install the final cooldown hardening. It
reattached at 885 MHz / 1,175 mV without changing the miner, restored the derating
phase, and retained cooldowns for both the unsafe 895/1,180 probe and its low-margin
895/1,175 origin. The final process served the dashboard normally, Active mode
remained running, structured logging reported zero drops/failures, and a 10-second
process sample used approximately 50 MB working memory and negligible aggregate CPU.
No miner crash or restart was caused by this acceptance sequence.

## Implementation update — adaptive cooling pressure

The original policy treated fan duty as if it were an independent hardware safety
measurement: a 90% fan command stopped the legacy bridge and a nearly 100% command
blocked timing-margin VCORE work. That is too coarse for AxeOS. Its fan controller
uses ASIC temperature as a PID input and fan duty as the PID output, with the
configured target temperature as the setpoint. High duty therefore says the
temperature controller is asking for substantial cooling; it does not say that the
ASIC, voltage regulator, or power limit has already been reached.

The replacement policy classifies fan duty at or above 90% as **cooling pressure**:

- Upward frequency and VCORE requests are capped at 5 MHz and 5 mV respectively.
- A winning A-B-A challenger, repaired timing-margin point, and final qualification
  need one additional independent confirmation window.
- Direct gates become stricter: at least 6 C ASIC and 10 C regulator headroom,
  no more than +0.05 C/min ASIC or regulator temperature trend, no more than 95% of
  the configured power limit, and a valid fan tachometer above 500 RPM.
- Learned VCORE floors are prepared incrementally at the current frequency rather
  than applied in one jump. A high-pressure timing-margin trial retains the smaller
  step and extra confirmation requirement for its full sequence.
- Fan duty alone no longer authorizes or prohibits a write. A rising temperature,
  inadequate direct guardband, power pressure, missing slope, or stalled fan still
  blocks exploration and preserves normal rollback/recovery authority.

This allows the garage miner to continue searching when it is stable around the
53 C AxeOS target with a high fan command, while making each experiment smaller and
more expensive in evidence. The controls are global defaults and remain eligible for
per-device policy overrides, so another Bitaxe can use a different threshold, steps,
guardbands, or confirmation burden without sharing this unit's learned state.

The policy is grounded in the official AxeOS fan-controller implementation and the
Bitaxe Gamma hardware guidance:

- [AxeOS fan controller task](https://github.com/bitaxeorg/ESP-Miner/blob/master/main/tasks/fan_controller_task.c)
- [Bitaxe Gamma hardware repository](https://github.com/bitaxeorg/bitaxeGamma)

The 95% power gate is an upward-exploration ceiling, not the hard safety limit. With
this miner's configured 44 W maximum, new frequency and VCORE candidates are allowed
only below 41.8 W. Operation above that soft gate may continue, but no upward
experiment is authorized; exceeding 44 W still invokes frequency-first safety
derating. This retains 2.2 W for step and measurement uncertainty without imposing
the earlier 35.2 W ceiling that could have bracketed the search before the desired
2.2–2.4 TH/s region.

## Implementation update — fleet-safe device and firmware isolation

The controller now treats one physical miner, rather than one nickname or IP address,
as the unit of policy and learned state.

- Every enabled miner requires a MAC and receives a derived immutable ID such as
  `mac:00005e0053ab`. Nicknames remain display labels and IP addresses remain
  replaceable network locations.
- Recovery, metrics, qualified optimizer state, timing-margin evidence, commission
  receipts, runtime-controller maps, and structured sessions are selected by this
  MAC identity. On upgrade, the newest nickname-keyed file is copied atomically to a
  MAC-only path; old files remain available and a canonical file is never overwritten
  by migration.
- Startup verifies the configured MAC against live firmware before any settings
  write. Every later telemetry poll repeats that binding check and verifies the
  firmware capability fingerprint. A MAC, board, ASIC, or firmware-context change
  stops the worker without another actuation.
- Each miner now owns its `observe`, `commission`, or `active` mode. It can also
  overlay an allowlisted subset of tuning/recovery policy values through
  `policy_overrides`. This permits different confirmation counts, voltage steps,
  cooling labels, recovery modes, and related behavior for unequal chips without
  duplicating process-wide weather/log configuration.
- Both interfaces validate and save those fields. The status API exposes the
  effective mode, active override set, stable device ID, and capability assessment.
- The capability registry distinguishes official Max/BM1397, Ultra/BM1366,
  Supra/BM1368, Gamma/BM1370, and dual-chip Gamma Turbo/BM1370 board families.
  Unknown boards and unsupported firmware cannot Commission or run Active. They can
  remain in Observe for read-only telemetry. Gamma Turbo 801 is intentionally
  Observe-only until the control and diagnostic loops aggregate both ASICs.
- Commission receipt schema 2 binds authorization to the MAC and a fingerprint of
  capability, ASIC, board, firmware, and ASIC count. Timing-margin persistence uses
  the same fingerprint. A firmware or hardware-context change isolates timing
  evidence and requires a fresh Commission before Active can resume. Existing schema
  1 receipts receive strict field-by-field compatibility checks during migration.

The important fleet property is isolation: two miners from the same factory and lot
may use different modes, bounds, and policies, but neither one can inherit the other
one's crash budget, failed-pair quarantine, voltage floors, qualified profiles, or
commission authorization.

## Implementation update — unattended post-crash Active recovery

The July 24 regulator-off incident exposed a policy gap rather than a cooldown
failure. Recovery verified the safe 525 MHz / 1,150 mV profile and completed its
30-minute cooldown, but Active had invalidated its Commission receipt and could not
restore authorization without an operator changing modes. The log rendered that
non-timed gate as “another 0s,” which made a permanent manual stop look like a short
timer.

Active now owns a narrow automatic requalification sub-state:

1. A confirmed miner crash still invalidates the current receipt immediately and
   persists the failed requested profile.
2. Recovery still applies the firmware safe pair, restarts within budget, verifies
   continuous health, and enforces cooldown and the adaptive runtime cap.
3. After cooldown and healthy startup soak, Active automatically runs the same
   bounded floor Commission sequence: qualified baseline, reversible 525↔530 MHz
   A-B-A confirmations, and a final qualified 530 MHz anchor.
4. Only a passed result that is atomically persisted restores Active authorization.
   The next qualified window begins the 5 MHz guarded bridge under the recovery cap.
5. Failed, inconclusive, interrupted, or unpersistable attempts stay at the safe
   profile and retry with bounded exponential backoff. Persistent recovery holds,
   failed safety gates, and capability denials remain authoritative.

Automatic entry is deliberately limited to a receipt invalidated by Active crash
recovery whose timestamp matches the latest persisted crash. Missing receipts,
ordinary expiration, a manually started pending Commission, unrelated invalidation,
and unsupported device capability remain manual fail-closed conditions. A router-only
API outage cannot create this state: reconnect must show a decreased Bitaxe uptime
before it is considered a miner reset.

The feature is enabled by default through
`hypertune_auto_recommission_after_crash`. Retry delay begins at 1,800 seconds and
backs off to a maximum of 21,600 seconds. The live status API exposes authorization,
pending automatic requalification, attempt number, retry time, and reason.

Automated coverage includes the complete process-restart path from a matching
crash-invalidated receipt through a newly persisted 530 MHz receipt, bounded retry
timing, strict invalidation matching, and the router-outage/no-miner-reboot case.

## Implementation update — unattended controller and worker startup

Post-crash automation is only useful while the controller is alive. The Windows
deployment previously depended on a manually launched `python main.py headless`
process, and a controller restart brought back the web UI without automatically
starting the enabled miner workers.

Headless deployments can now explicitly enable
`headless_autostart_autotune`. At process launch, a single supervisor starts all
enabled miners through the same validated, lock-protected path used by the web API.
It checks every five minutes and restarts a worker set only when no tuning worker is
alive. It does not interrupt an active worker, duplicate a session, bypass
Commission authorization, or replace the worker's own Bitaxe crash recovery.

The Windows deployment includes `scripts/run-headless.ps1` and
`scripts/install-windows-task.ps1`. The current-user scheduled task starts at logon,
uses the selected Python interpreter and repository working directory, prevents
duplicate task instances, and keeps a launcher watchdog alive to retry the
controller one minute after unexpected exit. The launcher continuously verifies
the local controller health endpoint, so an already-running manual controller is
never duplicated and the scheduled watchdog can take over if it later disappears.

Live validation later showed that Windows reports an externally terminated task as
an operator stop (`0xC000013A`) and does not apply `RestartOnFailure`. The installed
task therefore also has an indefinite one-minute trigger. `IgnoreNew` makes it
inert while the watchdog is running, but it recreates a missing watchdog after an
operator-classified termination.

## Implementation update — environment-aware hardened recovery profiles

The optimizer's original `maximum` and `efficient` records answered a short-horizon
search question, but they were not strong enough to authorize crash recovery. A
single 3°C environmental anchor and several A-B-A windows did not establish a full
operating-temperature range, uninterrupted runtime, reboot survival, or the absence
of a later attributed failure. In particular, the real 900 MHz / 1,180 mV history
contained both many healthy windows and a regulator-off crash. Any design that only
counted successful samples would have learned the wrong lesson.

A second, slower accreditation layer now records exact operating points in
`logs/hardened-profiles-<MAC>.json`. The top-level file is bound to stable physical
MAC identity. Within it, firmware-capability fingerprint and cooling-profile label
create isolated contexts, so evidence is retained across upgrades without being
silently transferred to changed firmware, hardware, or cooling.

Each point advances independently through candidate, optimizer-qualified,
soak-qualified, restart-qualified, recovery-certified, and environment-hardened
levels. The ledger retains:

- lifetime and since-failure window/runtime counters;
- longest continuous eligible soak and distinct UTC days;
- capped recent distributions for median/p10 hashrate, error, power, efficiency,
  ASIC/VR temperature, fan demand, input voltage, yield, and domain health;
- modeled-outdoor temperature, humidity, dew-point, ASIC/VR rise, and bucket
  coverage;
- optimizer maximum/efficient qualifications;
- attributed failures with telemetry and environmental context;
- planned restart attempts, exact settings persistence, and post-restart soak;
- post-crash restoration attempts and sustained recovery soak.

Hardening eligibility deliberately uses hard operating limits rather than the
optimizer's exploration guardbands. This allows a thermally flat high-fan point to
accumulate reliability evidence while still rejecting bad readback, paused mining,
firmware faults, nonpositive lower-tail hashrate, unacceptable error/yield,
collapsed or weak domains, low input voltage, and ASIC/VR/power limit violations.
Several immediately recent clean windows are required before any already-accredited
profile can be tested or selected.

An attributed crash preserves lifetime audit and failure history but clears the
selection-facing recent performance distribution, modeled-weather envelope,
since-failure soak, and clean-window sequence. The old optimizer qualification then
predates the failure and cannot authorize restoration. A short router-only outage
whose reconnect proves unchanged firmware uptime and the exact same requested point
pauses evidence but preserves the streak; the outage duration itself is not counted.
Longer gaps or changed settings break the streak. This permits a full thermal-cycle
soak despite the known daily router reboot without confusing it with Bitaxe reboot
survival. Only a real firmware uptime reset can enter reboot evidence.

Automatic planned restart tests are opt-in globally and may be overridden per
device. They only run after Active is holding a soak-qualified exact point with all
ordinary control gates clear. A successful restart HTTP response earns nothing by
itself: the worker must observe reduced firmware uptime, reconcile to the exact same
frequency/VCORE, and then collect the configured healthy post-restart soak. The
current garage deployment explicitly enables these tests; the distribution default
remains off to avoid surprising other operators with intentional mining
interruptions.

A real crash creates a durable restoration request after recording the failed
point. Safe recovery remains unchanged: firmware defaults/configured safe pair,
restart, sustained verification, cooldown, adaptive constraint, and bounded
recommissioning all remain authoritative. Only afterward may the new selector choose
the highest conservative lower-tail hashrate among profiles that:

- are not the exact failed point;
- meet the configured accreditation level;
- match MAC, capability fingerprint, firmware, and cooling context;
- remain within current recovery frequency and voltage caps;
- have fresh evidence and recent clean windows; and
- contain live modeled weather inside the observed range after removing the
  guardband from both ends.

The restoration planner prepares VCORE in small steps before increasing clock,
reduces clock before lowering VCORE when descending, and routes every proposed point
through the existing timing-margin and adaptive recovery authorization gates. Once
the target is reached, it is held through a separate recovery soak. Passing that soak
creates recovery certification; failing it leaves the conservative recovery and
ordinary optimizer path in control.

Live and offline inspection are available through the dashboard,
`GET /api/autotune/status`, and
`GET /api/hardened-profiles/<MAC-or-device-id>`. Persistence remains advisory:
registry write or schema errors appear in status but cannot throw into mining,
thermal protection, or crash recovery.

## Implementation update — closed-loop reachable frontier and hardened maximum

The remaining live-control failure was not a lack of telemetry. It was a policy
deadlock between the post-recovery bridge and the optimizer's configured
1,000 MHz lower search bound. The controller could prove that 935 MHz / 1,200 mV
was healthy, fail a bounded 940 MHz timing-margin experiment, derate to 935 MHz,
and then forget the significance of that failure. After the one-hour exact-pair
cooldown it repeated the same experiment. Because 935 MHz was below the configured
optimizer range, none of this evidence could become a maximum candidate.

The bridge and optimizer now share an explicit persisted frontier contract:

- timing-margin rejection history uses adaptive cooldown up to 24 hours;
- two repeated bounded failures immediately above the same healthy bridge point
  lock that point as the reachable frontier;
- firmware fingerprint and ASIC/outdoor temperature context travel with the lock;
- a material environment change releases it for a meaningful retest;
- otherwise the optimizer accepts the below-floor point and runs its ordinary
  maximum confirmation there.

This is intentionally not a permanent reduction of the configured target range.
The 1,000–1,200 MHz range remains the desired exploration range. The handoff merely
lets today's physically reachable local maximum graduate instead of keeping the
machine in an unproductive recovery loop.

Voltage timing-margin trials also gained explicit transient and causal controls.
The first two post-change evidence windows are thermal settling windows. Hard
temperature, VR, power, input-voltage, fault, pause, tachometer, VCORE, and readback
gates remain immediate. Only the tight steady-state slope threshold is replaced
temporarily by separate runaway thresholds. Qualification then requires settled
multi-window regression plus productive domains, acceptable errors, verified
actual VCORE movement, and hashrate yield. Finally, the controller returns to the
original VCORE and restores the candidate once. Only a reproduced B response after
that A return becomes a learned floor. This prevents a weather/workload drift from
being misclassified as a voltage repair.

Migration deliberately does not count old immediate-slope rejections toward the
new frontier threshold. Those records are retained as superseded audit evidence
with their cooldown disabled; conservative voltage floors remain. Otherwise the
very false transient this policy fixes could immediately lock and harden the lower
935 MHz point before the corrected 940 MHz trial ever ran.

A confirmed maximum now enters a separate `maximum_soak` phase. The point is held
while the MAC-bound hardening registry accumulates the configured soak, day
coverage, and planned restart evidence. Normal telemetry, safety, fault detection,
and crash recovery continue. Efficiency descent is released only after the
required accreditation, using the larger of observed noise and the configured
0.5% non-inferiority margin as its TH/s floor. Durable maximum qualification is
used to resume this phase after a controller process restart.

Operational evidence was made cheaper and easier to audit:

- identical noncritical diagnostic incidents are signature-coalesced for one hour,
  with every twelfth repeat still receiving a full snapshot;
- critical crash, regulator, identity, recovery, and hard-safety incidents always
  receive a full bundle;
- restart-safe UTC daily summaries aggregate exact operating points, performance,
  error, power, ASIC/VR maxima, outdoor range, settings changes, and incidents;
- `replay_logs.py --policy-replay` deterministically identifies where historical
  bridge loops would have handed off and which voltage windows are settling
  evidence, without writing to the miner.

All new policy values are validated configuration fields and are exposed in the
Global Settings UI. Live status now identifies a parked maximum, a reachable
frontier, timing-margin stage, learned floors, and active cooldown count.
