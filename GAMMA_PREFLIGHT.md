# Gamma 601 pre-deployment review

17 December 2026 · BM1370 · external fan supply

## What the miner actually did

The previous controller requested 605 MHz at 1,175 mV. AxeOS reported 606.25 MHz.
The controller reported invalid timing telemetry with no other failed preflight
gates or recovery hold. The previous timing check rejected clock differences
over 1 MHz, so this healthy setting could block the next step indefinitely.

The [BM1370 driver](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/components/asic/bm1370.c)
and [PLL calculation](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/components/asic/pll.c)
explain that result. The board selects a realizable clock using a
[25 MHz reference](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/components/asic/include/pll.h).
The controller now recognizes the corresponding divider choice for this board.
Of 18,823 local historical windows with both clock fields, 55 legitimate offsets
were recovered. All seven large mismatches (530 MHz requested, 895 MHz reported)
were still rejected.

One older startup event marked a reduction to 525 MHz / 1,150 mV as verified
while the board still reported 920 MHz / 1,212 mV. The new check requires
agreement on both axes. The regression test also covers the intermediate
states where just one axis has settled.

A read-only three-minute sample on v2.15.3 covered 37 polls at 605 MHz.

| Measured quantity | Result |
|---|---:|
| Median live hashrate | 1.244 TH/s |
| Median absolute deviation | 41.69 GH/s |
| Weakest / strongest domain mean | 97.64% |
| Accepted / rejected share change | 20 / 0 |
| Peak ASIC / regulator temperature | 30.125 / 25 °C |
| Peak output current / reported power | 12.094 A / 19.13 W |
| Input range reported by AxeOS | 5.320–5.328 V |
| Maximum reported error rate | 0.3525% |

This checks low-load operation only. Confirm the supply's loaded voltage at
the board, connector condition and airflow over the regulator before increasing
load. The [Gamma board guide](https://github.com/bitaxeorg/bitaxeGamma/blob/main/readme.md)
specifies 5 V DC and warns against droop below 5 V. The
[firmware definition](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/device_config.h)
lists 5 V nominal and a 40 W family reference. The 5.32 V reading merits an
independent check. Do not raise the supply voltage. The external fan has its
own supply and gives no information about the miner supply's rating.
This miner previously recorded a regulator
overcurrent shutdown at 1,100 MHz and 1,280 mV. Do not use an old fast profile
as a starting point or raise that fault threshold to pursue 2.4 TH/s.

## Recommended update sequence

1. Keep the controller image, its configuration and the live data directory
   backed up separately. Save the current AxeOS settings. Stop the tuner and
   disable `headless_autostart_autotune` during maintenance. Keep external fan
   power on and confirm airflow. Return the miner to its reported defaults of
   525 MHz and 1,150 mV. Confirm stable mining before updating.
2. Install [ESP-Miner v2.15.4](https://github.com/bitaxeorg/ESP-Miner/releases/tag/v2.15.4)
   separately. Its published change replaces the embedded CA trust store after
   the eMudhra compromise. No throughput increase is claimed. Avoid the
   [v2.16.0rc0 test release](https://github.com/bitaxeorg/ESP-Miner/releases/tag/v2.16.0rc0)
   for this installation. It introduces HTTP Basic Authentication and IPv6
   preference. The current controller uses the existing local API.
3. Use the official `esp-miner.bin` in AxeOS firmware update and refresh the
   dashboard after reboot. The [unified firmware instructions](https://github.com/bitaxeorg/ESP-Miner/releases/tag/v2.15.0)
   cover the embedded interface. No separate `www.bin` is needed. The locally
   staged image is 2,700,800 bytes. Its SHA-256 matched the
   [published release asset](https://api.github.com/repos/bitaxeorg/ESP-Miner/releases/tags/v2.15.4).

   ```text
   b28cd642025217a333f569fd66d433e65d5caa02c5be1a31fde960f7f32631bd  esp-miner.bin
   ```

   A disconnect near 27% can mean the wrong file was selected. The 601
   factory image is 15,802,368 bytes. The [4 MiB OTA slot](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.3/partitions.csv)
   holds 26.54% of it. Renaming a factory image cannot convert it to an
   application image. This offline check verifies the v2.15.4 application
   by size and SHA-256 before an upload. It never contacts the board.

   ```powershell
   $image = Read-Host 'Path to the downloaded esp-miner.bin'
   .\scripts\verify_axeos_2154.ps1 -Path $image
   ```

4. With tuning still stopped, use the read-only check at stock. Substitute the
   miner host and MAC from the inventory. The script makes GET requests to
   `/api/system/info` and `/api/system/asic` and prints only summary measurements.

   ```powershell
   $minerHost = Read-Host 'Miner host'
   $expectedMac = Read-Host 'Expected MAC address'
   .\.venv\Scripts\python.exe scripts/check_gamma.py $minerHost --mac $expectedMac --minutes 5
   ```

   A successful run needs stable uptime, correct identity and firmware, valid
   ASIC and regulator readings, healthy domains, accepted-share progress and
   no new rejects. The checker flags any single ASIC error reading above 1%.
   The tuner evaluates the mean over a window. Pool rejects are a separate
   counter. If pool difficulty makes shares infrequent, extend the
   window. Use `--firmware v2.15.3 --live` for a comparison at a fixed existing
   operating point. Exit 1 lists conditions to investigate. Exit 2 indicates a
   telemetry request or parsing failure. This command cannot clear holds.
5. Deploy the controller separately, preserving the mounted data directory.
   Start with Observe, then Commission for the new firmware context. Verify
   the stock recovery point and fresh receipt before Active. Do not carry over
   settings selected by a different firmware or cooling context. Only enable
   unattended startup once the supervised run is healthy.
6. Compare 24-hour and seven-day wall averages, share progress, rejects, peak
   current, thermal headroom, restarts and telemetry coverage. For a
   regression, stop Active, preserve
   diagnostics, return to the known recovery point and revert the controller
   image with its matching pre-update data backup. Check any active manual
   hold before re-enabling control.

## Staged policy

After verifying the supply and cooling, merge the following
[example fields](scripts/gamma-601-policy-overrides.json) into this miner's
existing `policy_overrides`. Use the label that describes the actual cooling
setup. The default bridge cap is 5 MHz. The optional 25 MHz cap is the only
performance setting change in the example. It affects the climb to the
search floor. Keep 5 MHz fine steps and 5 mV voltage steps. The stricter
recovery input floor changes 4,750 mV to 5,000 mV. It only addresses
undervoltage and cannot verify the upper end of the input range.

```json
{
  "fan_telemetry_enabled": false,
  "hypertune_cooling_profile": "shroud-120mm",
  "hypertune_bridge_frequency_step_mhz": 25,
  "hypertune_setting_verify_timeout_seconds": 15,
  "recovery_min_input_voltage_mv": 5000
}
```

The 15-second readback timeout gives an ignored request an earlier retry.
Across 655 local non-crash setting confirmations from the prior controller,
the median reported delay was 5.61 s and the maximum was 9.36 s. The old
checks could accept registers before hardware settled. Two separate crash
recovery confirmations took about 148 s each. Leave boot, recovery verification
and commissioning timers unchanged. Watch for false readback failures on the
new firmware and use the original 30-second setting timeout if necessary.

For initial qualification, leave the 65 °C ASIC and 89 °C VR ceilings and 25 A warning / 27 A software
trip in place. The observed configuration had a 47 W exploration setting
and a 45 W hard limit. Set exploration to at most 40 W when editing the
configuration. Use lower power limits as required by the actual supply,
connector and cooling. The controller uses the lower available power
reference unless the operator explicitly selects an extended budget for
an eligible 601 in [Live tuning limits](README.md). AxeOS
[reports TPS546 output current in milliamps](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/power/power.c)
and estimates board power. Keep the regulator's
[own protections](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/power/TPS546.c)
enabled. The external fan's speed and power state are invisible to this controller.

If measured hard limits persist after reducing load, the verified builds
support a [mining pause request](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/http_server/http_server.c).
The [power management task](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/tasks/power_management_task.c)
cuts ASIC power on pause. The controller checks pause status, low VCORE and
low output current, and leaves a manual hold. A
[firmware reboot resets the pause flag](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/system.c).
Inspect external fan power, heatsink contact, regulator airflow and the supply
before restarting. Loss of network connectivity can prevent any command from
reaching the miner, and five-second software sampling can miss transients.

## Offline validation

All 432 tests passed on Windows and in the staged Linux image with networking
disabled. SHA-256 checks confirmed that all 18 application files in the
running container matched the tested build.

The isolated Linux controller ran the actual tuning loop and state files
against simulated telemetry, HTTP responses and time. The voltage, cooling,
noise, delivered work and failures are assumptions. The firmware version
selects a controller context. The simulator does not execute the firmware
binary or predict this chip's maximum. No live stress test was performed.

### Effect of the clock fix and ramp

All three runs used identical seed 601, 24 virtual hours, the noisy fixture,
firmware identity v2.15.3 and a stock start. The time to 1.95 TH/s measures
first crossing, not qualification. Wall averages include time spent ramping.

| Controller and ramp cap | Wall mean | Time to 1.95 TH/s | Peak output | Writes |
|---|---:|---:|---:|---:|
| Prior source `ee45dc5`, 5 MHz | 1.219 TH/s | Stalled at 605 MHz | 13.447 A | 22 |
| Candidate, 5 MHz | 1.886 TH/s | 5 h 50 m 50 s | 24.740 A | 118 |
| Candidate, 25 MHz | 1.977 TH/s | 1 h 46 m 05 s | 24.658 A | 40 |

On the candidate, the larger cap raised first-day average work by 4.78%
and reduced setting writes by 66%. Both candidate runs converged to the
same modeled operating point. Most of the benefit was earlier useful work.

### Stability and containment

The main matrix used a 4,750 mV floor and 30-second readback timeout. Five
additional runs used the exact staged overrides above. The noisy first day
was identical under both policies. Selected v2.15.4 results follow.

| Scenario | Hours | Wall mean | Peak output | Peak ASIC / VR | Observed behavior |
|---|---:|---:|---:|---:|---|
| Noisy winter | 168 | 2.017 TH/s | 24.658 A | 43.8 / 46.5 °C | Two qualification restarts, 50 s total zero hash |
| Daytime warming | 168 | 2.011 TH/s | 24.901 A | 58.5 / 61.3 °C | Stayed below the 25 A warning |
| Marginal voltage response | 72 | 1.906 TH/s | 24.831 A | 44.8 / 47.6 °C | Four verified rollbacks, lower final clock |
| Controller restart at hour 20 | 72 | 2.008 TH/s | 24.658 A | 43.8 / 46.5 °C | Consumed one verified checkpoint |
| Mixed faults, staged policy | 24 | 1.632 TH/s | 27.300 A injected | 56.9 / 64.7 °C | Ended at stock on hold |
| Extended loss of cooling, staged policy | 12 | 1.428 TH/s | 24.658 A | 64.9 / 74.9 °C | Reduced to stock, paused once, stayed off |
| Supply sag, staged policy | 8 | 1.743 TH/s | 24.658 A | 43.8 / 46.5 °C | Third reduction applied after two ignored writes |

Mixed faults included loss of telemetry, a current warning, domain collapse,
temporary cooling loss, pool outage, missing output current and one injected
27.3 A sample. The extended cooling failure included a blocked heatsink at
stock. The ASIC sensor rounded the simulated temperature to 65 °C, triggering
the hard-limit check. The sag fixture held input at 4,900 mV for two minutes.
The third reduction took effect 30 s after sag began, compared with 60 s
using the original timeout. No upward command was logged under the injected
electrical, pool or thermal pressure checks in any candidate run.

The pre-deployment comparison covered 20 runs spanning 808 simulated hours,
including comparison runs
and multiple seeds. Rows at 24 and 72 hours are cumulative interim readings
for longer runs. The `last_24h_ghs` field covers at most the trailing day.
The model's pool-available work is an estimate. Use the dashboard's accepted
work and actual pool reports to judge the live result.

### Repeat the checks

Run from the repository root with the project dependencies installed. The
simulation blocks network connections and uses a temporary configuration.

```powershell
$python = '.\.venv\Scripts\python.exe'
$policy = 'scripts/gamma-601-policy-overrides.json'
& $python -m unittest discover -s tests -q
& $python scripts/simulate_tuning.py --scenario noisy --firmware v2.15.3 --bridge 5 --hours 24 --assert-guards
& $python scripts/simulate_tuning.py --scenario noisy --firmware v2.15.3 --bridge 25 --hours 24 --assert-guards
& $python scripts/simulate_tuning.py --scenario warming --firmware v2.15.4 --hours 168 --assert-guards
& $python scripts/simulate_tuning.py --scenario sag --firmware v2.15.4 --policy-file $policy --hours 8 --assert-guards
& $python scripts/simulate_tuning.py --scenario uncooled --firmware v2.15.4 --policy-file $policy --hours 12 --assert-guards
```

The baseline comparison additionally uses `--controller-dir` pointing at an
extracted copy of `ee45dc5`. Use `--trace` for timestamped simulated writes.
The dashboard fixture in `scripts/check_dashboard.py` requires Playwright
and its browser binaries. It passed at 390, 800 and 1,440 pixels in Chromium,
Firefox and WebKit. The image was also started in isolation with Gunicorn
and its status endpoint and local web assets checked.
