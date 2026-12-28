# Bitaxe Monitor, Recovery Controller, and Hypertuner

This repository is a safety-gated monitoring, recovery, commissioning, and
hypertuning controller for Bitaxe miners. It was developed and live-tested most
extensively with a Bitaxe Gamma 601 using a BM1370 ASIC and ESP-Miner firmware.

The controller is designed to operate while a miner continues hashing. It first
protects the hardware and recovers confirmed failures, then searches for maximum
real throughput with reversible experiments, hardens the winning configuration,
and finally looks for efficiency improvements without giving up statistically
meaningful TH/s.

> **Hardware warning:** This software can change ASIC frequency and core voltage
> and can intentionally restart a miner during qualification. Overclocking and
> undervolting can cause instability, excess heat, power-supply stress, or hardware
> damage. Start conservatively, use limits appropriate for your exact unit and
> power/cooling system, and accept responsibility for every configured limit.

> **Network warning:** The web interface has no built-in authentication and can
> change miner settings. Run it only on a trusted LAN, behind a host firewall, over
> a VPN, or behind an authenticated reverse proxy. Never expose it directly to the
> public internet.

## What this fork adds

The original monitoring and auto-tuning foundation has been expanded into several
cooperating state machines. Recovery always has authority over optimization.

| Enhancement | What it provides |
|---|---|
| **Observe, Commission, and Active modes** | Separates read-only evidence collection, bounded device qualification, and real maximum-throughput optimization. |
| **Commission-gated Active authorization** | Active writes fail closed until that exact MAC-addressed miner has passed reversible commissioning and has a current persisted receipt. |
| **Noise-aware maximum-TH/s search** | Uses robust median/p10/MAD statistics, challenger confirmations, coarse-to-fine steps, actual setting readback, and reversible A-B-A comparisons. |
| **Maximum first, efficiency second** | Finds and qualifies the local throughput maximum, hardens it, then lowers voltage/frequency only within a statistical non-inferiority floor. |
| **Domain-aware timing-margin diagnosis** | Treats high ASIC errors, weak/collapsed domains, and poor expected yield as possible low-VCORE indicators when thermal and electrical headroom support a bounded voltage test. |
| **Settling-aware A-B-A-B VCORE trials** | Separates post-voltage thermal settling from steady-state regression, preserves immediate hard-safety gates, returns to the original VCORE to reproduce the symptom, and restores the candidate before learning a voltage floor. |
| **Adaptive cooling-pressure policy** | High fan duty keeps smaller steps and stronger guardbands. A verified manual 100% fan with thermal headroom keeps normal confirmation counts across supported miners. |
| **Reachable-frontier handoff** | Stops endless below-floor bridge loops by allowing a healthy point below the desired range to qualify as today's reachable maximum after repeated fresh failures immediately above it. |
| **Fault-aware crash recovery** | Handles regulator-off signatures, confirmed zero hash, fan faults, input undervoltage, firmware faults, API loss, and unexpected uptime resets with bounded restart budgets and verified recovery soaks. |
| **Router-outage discrimination** | A daily router/API interruption is not called a Bitaxe crash unless reconnect telemetry proves that miner uptime actually reset. |
| **Adaptive post-crash constraints** | Quarantines the failed requested pair, applies fault-specific containment, gradually releases frequency headroom after qualified probation, and automatically recommissions Active after a verified crash. |
| **Environment-aware hardened profiles** | Tracks exact known-good points per physical miner, firmware capability, and cooling profile; records soak duration, outdoor range, errors, power, domain health, planned restarts, and post-crash recovery certification. |
| **Guarded hardened-profile restoration** | After recovery, can select a previously accredited point whose current weather, firmware, limits, and recent health evidence match, then approach it in small voltage/frequency steps. |
| **Outdoor weather context** | Uses Open-Meteo with a postal code or exact coordinates to record modeled temperature, humidity, dew point, wind, solar radiation, and miner-to-outdoor thermal rise. No API key is required. |
| **Stable fleet identity** | Keys durable evidence by verified MAC address, not nickname, IP address, or list position; supports independent modes and JSON policy overrides for each device. |
| **Firmware capability registry** | Allows Commission/Active writes only for registered board/ASIC/firmware combinations; unknown devices remain observable but fail closed for tuning writes. |
| **Verified setting requests** | Correlates each request, firmware acknowledgement, and telemetry readback; a request is not treated as applied merely because the HTTP call returned successfully. |
| **Structured evidence and replay** | Writes session manifests, event journals, observation CSVs, bounded incident snapshots, compact restart-safe daily summaries, and deterministic offline policy replay. |
| **Incident coalescing** | Suppresses redundant diagnostic bundles while always retaining crash, regulator, identity, recovery, and hard-safety incidents. |
| **Unattended controller recovery** | Includes a Windows scheduled-task installer, controller watchdog, enabled-miner autostart, worker supervision, persisted recovery state, and process-restart resumption. |

The detailed policy and configuration reference begins at
[How It Works](#how-it-works). The design history and evidence behind these changes
are preserved in [HYPERTUNING_REVIEW.md](HYPERTUNING_REVIEW.md).

## Requirements and supported operation

- A Bitaxe reachable from the controller machine over its trusted local network.
- Python **3.10 or newer**.
- Git, for the installation workflow below.
- The Python packages in `requirements.txt`: Flask, Requests, and Gunicorn.
- Tk support only if the desktop GUI is used. Headless mode does not require Tk.
- Permission for the controller to create and update `config.json` and `logs/`.
- A valid MAC address for every enabled miner.

The firmware capability registry currently has the strongest write-policy coverage
for the Bitaxe Gamma 600 family, including board versions 601, 602, and 603 using
BM1370. Unregistered hardware can still be monitored in Observe mode, but Commission
and Active writes are deliberately blocked until a capability definition exists.
Do not assume that safe limits from one Bitaxe, even from the same factory lot, are
safe for another.

## Installation

### Windows — native installation

PowerShell is the best-supported deployment for the unattended controller.
Administrator privileges are not required for the normal application or its
current-user scheduled task.

1. Install a current 64-bit Python 3 release and Git.
2. Open PowerShell and clone the enhanced branch:

   ```powershell
   git clone --branch optimize-for-hash https://github.com/trevorwilf/bitaxe-temp-monitor.git
   Set-Location bitaxe-temp-monitor
   ```

3. Create an isolated virtual environment and install the pinned dependencies:

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install --upgrade pip
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

4. Create a fresh runtime configuration. This deliberately replaces any example or
   repository-local `config.json`; do not copy another operator's miner limits:

   ```powershell
   Copy-Item -Force config.example.json config.json
   ```

5. Start the headless web controller:

   ```powershell
   .\.venv\Scripts\python.exe main.py headless
   ```

6. Allow Python through the Windows firewall only for **Private networks** if
   prompted. Open `http://localhost:5050`, or
   `http://<controller-lan-ip>:5050` from another trusted-LAN machine.

To run the desktop GUI and the web interface together, install a Python build with
Tk support and omit `headless`:

```powershell
.\.venv\Scripts\python.exe main.py
```

### Linux and Raspberry Pi — native headless installation

The same procedure works on Debian, Ubuntu, Raspberry Pi OS, and similar
distributions:

```bash
sudo apt update
sudo apt install -y git python3 python3-venv
git clone --branch optimize-for-hash https://github.com/trevorwilf/bitaxe-temp-monitor.git
cd bitaxe-temp-monitor
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements.txt
cp -f config.example.json config.json
./.venv/bin/python main.py headless
```

Open `http://localhost:5050` on the controller or
`http://<controller-lan-ip>:5050` from the trusted LAN. If the desktop GUI is
needed, install your distribution's Python Tk package (for example `python3-tk`)
and start `./.venv/bin/python main.py`.

For an unattended Linux installation, run the same
`<repository>/.venv/bin/python main.py headless` command from a service manager
such as systemd, set its working directory to the repository, and persist both
`config.json` and `logs/`. Do not start more than one controller against the same
configuration and miners.

### macOS — native installation

Install Git and a current Python 3 distribution, then run:

```bash
git clone --branch optimize-for-hash https://github.com/trevorwilf/bitaxe-temp-monitor.git
cd bitaxe-temp-monitor
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements.txt
cp -f config.example.json config.json
./.venv/bin/python main.py headless
```

Use a Python distribution with Tk support if the desktop GUI is required.

### Docker deployment

The Docker image packages the complete headless controller, including recovery,
timing-margin analysis, capability checks, structured logging, hardened profiles,
and unattended worker supervision. Runtime state is kept outside the image in the
Compose `data/` directory: place `config.json` at `data/config.json`, and the
controller writes durable logs and recovery state below `data/logs/`.

Start it with `docker compose up -d --build`, then open
`http://<docker-host>:5050` from the trusted LAN. The Compose service includes an
HTTP health check and uses a single Gunicorn worker so exactly one set of controller
background threads owns the configured miners.

### Updating an existing installation

Stop the controller before updating. `config.json` and `logs/` are ignored by Git
and should remain in place:

```powershell
git pull --ff-only
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

On Linux/macOS, use `./.venv/bin/python` instead. Restart the controller after the
dependency command completes. Configuration loading adds new defaults without
discarding existing miners, and durable device state has conservative schema
migrations.

## Dashboard help

Open **Help** in the web dashboard or visit `/help` on the controller. Hover,
focus or tap the **?** beside a setting for a short explanation. The full guide
link opens the matching entry in a new tab, keeping any edits in place. Press
Escape or tap outside to close a hint. Help stays available on locked fields.

Search the guide by label, unit or configuration key. Each entry covers the
effect of the setting, accepted values and relevant constraints. Numeric global
ranges come from the configuration validator. Defaults describe a new install.
Use **Read current limits** to compare a running miner's active and saved
values with its current edit bounds. Select a miner when several are running.
This is a read-only snapshot. Refresh it after a change.

## First-time configuration

Start the controller and open the web interface before enabling automatic tuning.

1. Select **Scan Network**, enter a narrow local IPv4 range, and start the scan.
   Alternatively, select **Add Miner** and enter its IP address or hostname.
2. Confirm that the row shows the expected live MAC address, ASIC type, board
   version, frequency, voltage, temperatures, hashrate, and power.
3. Open **AutoTuner Settings** and configure that specific miner:
   - Confirm its verified MAC address and detected type.
   - Set a conservative minimum, maximum, and starting frequency.
   - Set conservative minimum, maximum, and starting VCORE.
   - Set hard ASIC temperature, VR temperature, power, and error limits.
   - Leave `recovery_freq` and `recovery_volt` blank to use firmware defaults, or
     provide a deliberately tested complete pair.
   - Select `observe`.
   - Check **Enabled**.
   - Leave per-device policy overrides as `{}` unless a documented override is
     required.
4. Open **Global Settings**:
   - Set the cooling-profile label so materially different cooling hardware does
     not share accreditation.
   - Enter a postal/ZIP code and country, or exact latitude and longitude, for
     outdoor weather context.
   - Review every recovery and tuning limit before permitting writes.
   - Keep automatic hardened-profile restart tests disabled until the full staged
     workflow has been validated.
5. Save both dialogs, then select **Start enabled tuners**.

The default example miner is disabled and uses placeholder identity and settings.
Replace it with data from the actual device; never enable the placeholder.

### Bitcoin solo mining

The **Pools** tab has a first-class **Bitcoin Solo Setup** card. Paste a Bitcoin
mainnet payout address and choose one of two actions:

- **Save BTC Solo Setup** validates the address checksum and saves the wallet and
  managed pool presets without touching a miner.
- **Save & Switch Miner To BTC** performs the same validation and save, live-tests
  eligible BTC Stratum endpoints, applies the lowest-fee healthy group, and reboots
  the selected miner after an address-and-endpoint confirmation.

BTC wallet entries accept checksummed mainnet Base58 (`1...`/`3...`), Bech32 v0
(`bc1q...`), and Bech32m v1+ (`bc1p...`) addresses. Testnet addresses, mixed-case
Bech32 strings, and invalid checksums are rejected before configuration is saved.
The managed hosted-solo groups are:

| Priority | Service | Primary | AxeOS fallback | Found-block fee |
|---:|---|---|---|---:|
| 1 | Braiins Bitcoin Solo | `solo.stratum.braiins.com:3333` | `stratum.ckpool.org:3333` | 0.5% |
| 2 | Solo CKPool Bitcoin | `stratum.ckpool.org:3333` | `solo.stratum.braiins.com:3333` | 2% |

The Stratum username is the resolved BTC wallet address. No pool account is
required. Braiins is selected first when healthy because pool groups are evaluated
lowest-fee-first. Both presets install the other provider in AxeOS's fallback slot,
so provider failover does not depend on the tuner running. Both endpoints use
plain TCP Stratum V1; the fallback provider's own found-block fee applies there.
To explicitly use CKPool as primary and Braiins as fallback, apply the named
**Solo CKPool Bitcoin** preset rather than the automatic coin selector. Automatic
coin selection remains lowest-fee-first and can choose Braiins again when healthy.
Existing saved groups are not silently overwritten by a software update: save the
BTC Solo Setup again to refresh the managed presets, then apply the desired preset
to update and restart the miner. Test both endpoints before switching.
Pool application supports both legacy flat settings and the indexed `pools` API
used by ESP-Miner v2.15.1. It preserves the selected slots' protocol, TLS, and
difficulty options and verifies saved endpoint/user readback before restarting.
An HTTP success response alone is not treated as a successful pool change.
Saving the setup is idempotent and preserves every non-BTC wallet and non-managed
pool group. Personal addresses remain in ignored `config.json`, not in source or
`config.example.json`.

Solo mining is lottery mining: ordinary accepted shares provide feedback but no
payout. Only a share meeting Bitcoin's current network difficulty finds a block.
Always verify the full resolved payout address before approving a switch. When a
local Bitcoin node and Stratum server are available, add them as another BTC pool
group using the node's LAN hostname/IP and Stratum port; no code change is required.

## How to use it

### Understand the three modes

| Mode | Miner writes | Purpose | Normal duration |
|---|---|---|---|
| **Observe** | No optimizer exploration writes. Independent fault recovery remains authoritative if enabled. | Collect a thermal-cycle baseline, telemetry distributions, weather context, and logging-health evidence. | Preferably 16–24 hours for a garage or other uncontrolled environment. |
| **Commission** | Yes, but only bounded and reversible tests. | Prove that this exact MAC/firmware/cooling context can accept verified writes and return safely; create the receipt required by Active. | Usually several evidence windows; bounded by the configured two-hour maximum. |
| **Active** | Yes, within every configured safety, recovery, authorization, capability, and readback gate. | Bridge safely from the commissioned anchor, find maximum TH/s, harden it, and then optimize efficiency. | Continuous. |

Changing mode requires a fresh worker for that miner. With more than one miner,
use **Stop tuner** on its card, wait for **Stopped**, select **Settings**, change
the mode, then select **Save this miner** and **Start tuner**. With one miner,
use **Stop all tuners**, **AutoTuner Settings** and **Start enabled tuners**.

### Add another Gamma 601 while the first keeps tuning

1. In the web dashboard, choose **Add Miner** and supply the new host. Check the
   MAC address on the new card. A new miner is disabled and starts in Observe
   mode. Each miner needs its own address even when the names and models match.
2. Open **Settings** on the new card. Enable it, choose its own frequency,
   VCORE, temperature, power and error limits, and verify **Fan monitoring** and
   **Cooling profile**. Leave recovery fields blank for the firmware defaults.
   **Paste as Observe** copies proposed tuning values and the sustained search
   selection. The receiving miner keeps its own enabled flag, recovery pair,
   cooling, current guards, other advanced policies and all learned history.
   Review the proposed limits before saving.
3. Choose **601 sustained search** if desired. The search requires verified
   Gamma 601 current readings, 5 MHz fine steps and VCORE steps of at most
   5 mV. Use 180-second windows with five-second samples. The per-miner
   setting overrides the global default. Observe can collect evidence before
   Active search begins.
4. Select **Save this miner** and then **Start tuner** on that card. Follow the
   normal commissioning workflow for the new MAC. A neighboring 601's receipt,
   successful settings, failures and learned voltage floors cannot authorize it.

**Start enabled tuners** fills in missing workers without resetting an existing
search. **Stop tuner** stops the controller for that board and leaves the miner
hashing at its current settings. The controller stops applying protection once
the worker exits. **Stop all tuners** addresses the whole group. When headless
autostart is enabled, the supervisor checks each worker independently. A manual
stop or individual settings save is respected until an explicit start or a
controller restart. Disable a miner to keep it out of future group starts.

### Reading a Gamma 601 chip profile

Select the miner in **Sustained performance** and expand **Chip profile**.
The selection follows the MAC across address changes. Each profile covers one
firmware and cooling configuration. It starts collecting on the first run of
this version. Its daily summaries span up to 365 UTC calendar days, separately
from the seven-day chart. The table shows the 96 most recent combinations of
clock, requested voltage and 5°C ASIC temperature band.

| Indicator | Meaning |
|---|---|
| Observed | Evidence is available but no three consecutive clean windows have confirmed this combination. |
| Confirmed | Three consecutive full, healthy windows in the same band, most recently within 30 days, with no later qualifying problem. |
| Lowest | Lowest recently confirmed voltage observed for this clock and band. Lower voltages may be untested. |
| Recheck | An observed weak domain or excessive errors need fresh confirmation. |
| Historical | The last confirmation is older than 30 days. |
| Clean / issues | Counts and the clean percentage among classified windows. Excludes missing telemetry, unsettled trials, recovery, short windows and windows without accepted work or with rejected shares. This fraction describes recorded samples and cannot predict the next trial. |
| Change | Mean clean hashrate during the last seven UTC days compared with older results at the same clock, voltage and temperature band. Both periods need three clean samples. Power, cooling and workload can also affect the difference. |

With sustained search enabled, a recent weak domain or excessive errors at the
same voltage can shorten a proposed clock increase or comparison. The controller
prefers a recently confirmed intermediate clock in the same temperature band,
then approaches the problem area in fine steps. A nearby issue within 10 MHz
requires at least 12 stable windows for an ordinary steady-state recheck.
Reconfirmation in the affected band, both ASIC and regulator cooling by 5°C,
or seven days of age retire that extra caution for the applicable conditions.
The normal electrical, thermal, readback, recovery and timing protections still
apply. A live limit change starts a fresh decision context while keeping
the historical display.

The controller can also suggest a previously confirmed clock for a fresh
comparison. It looks back seven days on the same miner with matching firmware,
cooling, fan and measurement criteria. It needs three clean windows and a
confirmation in the current or adjacent 5 °C ASIC band. A newer issue at
that clock and voltage in any band rules it out. The suggested point must
fit the current frequency, voltage, current and power limits. It supplies
no wins, voltage floor, restart checkpoint or exemption from a cooldown.
When the search algorithm changes, a valid warm checkpoint may still resume
the current setting. The tuner has to establish a new maximum.

If the timing controller is already reducing frequency and a domain is still
down, sustained search can return directly to the highest clean clock up to
25 MHz below the current one. It needs a full clean window from that miner in
the past hour at the same VCORE, within 5°C ASIC and 7°C regulator temperature,
with no later recorded failure at that point. This shortcut is disabled during
voltage trials, pending rollbacks and tiered tuning. A fresh device check
prevents a downward move from raising either setting if the miner has changed.

### Recommended staged workflow

#### 1. Observe a complete thermal cycle

Run the miner in Observe mode for 16–24 hours when practical, especially in a garage
or other space without climate control. Observe mode is not just a stability wait:
it records the full telemetry stream, thermal slopes, modeled weather, error/yield
behavior, domain balance, and logger health without allowing optimizer exploration.

Confirm in **Live Hypertuning State** that:

- Mode is `observe`.
- Logging is healthy with zero failures and drops.
- Device identity and firmware capability are correct.
- ASIC, VR, power, input-voltage, error, and domain telemetry are available;
  fan telemetry is also required when `fan_telemetry_enabled` is `true`.
- Outdoor weather is valid if configured.
- No unexplained crash or recovery hold is active.

#### 2. Commission the miner

Stop the worker, change the miner to Commission, save, and start again.
Commission:

1. Collects qualified baseline windows.
2. Performs a small reversible frequency test.
3. Returns to the baseline for A-B-A confirmation.
4. Verifies requested settings against actual firmware telemetry.
5. Persists a MAC- and capability-bound passed receipt.

Watch the phase and latest-decision columns. Do not switch to Active until the
commission outcome is `passed` and Active authorization shows `authorized: true`.
If Commission fails, inspect its reason rather than widening limits merely to make
it pass.

#### 3. Start Active hypertuning

Stop the worker, change the miner to Active, save, and start again. Active will:

1. Start at the commissioned/recovery-safe point and complete a healthy startup
   soak.
2. Bridge toward the configured tuning range in small guarded steps.
3. Use error, yield, domain, temperature, VR, fan-tach, input-voltage, and power
   leading indicators.
4. Test bounded VCORE increases when evidence indicates low timing margin and
   independent headroom exists.
5. Search the local maximum with reversible challenger comparisons.
6. Treat repeatedly blocked below-range points as a reachable frontier rather than
   loop forever.
7. Hold the final maximum for hardened soak and planned-restart qualification.
8. Begin efficiency descent only after maximum hardening, preserving the configured
   statistical TH/s floor.

This is intentionally slow. With 180-second evidence windows, settling,
confirmations, reversibility checks, and a 24-hour hardened soak, important
qualifications take minutes to days rather than seconds. Crash detection and hard
safety remain fast and independent of the slower optimizer.

### What high errors with safe temperatures mean

High error percentage, poor expected-hashrate yield, or a weak/collapsed ASIC domain
can indicate insufficient core-voltage timing margin even when temperatures are
fine. Active mode does not blindly raise VCORE. It first requires power, temperature,
VR, input-voltage, fan, fault, and configured-VCORE headroom. It then holds frequency
constant, tries a small VCORE step, waits through thermal settling, and requires an
A-B-A-B causal response before learning a voltage floor.

### Recovery behavior

The recovery governor runs above all tuning modes. A single zero-hash poll or API
failure pauses partial evidence but is not automatically a Bitaxe crash. Recovery
requires persistence, share-progress evidence, fault context, and—after an API
outage—a firmware-uptime decrease before classifying an unexpected miner reset.

After a confirmed failure, recovery may:

- Apply the firmware/default recovery point.
- Restart within the configured budget.
- Verify sustained healthy telemetry.
- Hold a cooldown and constrained runtime frontier.
- Automatically run bounded post-crash Commission.
- Restore an environment-matched hardened profile when one is sufficiently
  accredited.

Use **Clear Recovery Lockout** only after examining the incident and correcting its
cooling, power, firmware, or configuration cause. It is not a normal way to make
optimization resume sooner.

### Running unattended on Windows

First complete Observe and Commission manually and verify that Active behaves
correctly. Then enable:

```json
"headless_autostart_autotune": true,
"headless_clear_recovery_lockout_on_startup": true
```

The second option gives each newly launched headless controller one guarded retry
after an automatic recovery/restart budget entered safe hold. It clears the
automatic lockout and retry counters before workers start, but deliberately keeps
the failed-profile quarantine, cooldown, crash timestamp, and learned alternate
voltage requirements. The worker therefore retries from the constrained effective
safe point and must still pass the startup soak and recovery gates before climbing.
Explicit firmware, hardware, power-fault, and other manual holds are never released
by a process restart.

Install the current-user scheduled task with the same virtual-environment Python
used during testing:

```powershell
.\scripts\install-windows-task.ps1 `
  -PythonExe "$PWD\.venv\Scripts\python.exe"
```

That mode starts at logon. For an always-on controller that must recover after
Windows boots without waiting for an interactive sign-in, run an elevated
PowerShell and install the task under the local SYSTEM service account:

```powershell
.\scripts\install-windows-task.ps1 `
  -PythonExe "$PWD\.venv\Scripts\python.exe" `
  -RunAtStartupAsSystem
```

SYSTEM mode is appropriate only when the repository, Python interpreter, and log
directory are on local, unencrypted paths that SYSTEM can access. It does not make
a powered-off computer turn itself on: configure the controller machine's BIOS/UEFI
to restore power after an AC outage, and ensure Windows can boot normally.

Both modes use the repository as the working directory, prevent duplicate
instances, and keep `run-headless.ps1` alive as a watchdog. A repeating one-minute
trigger recreates a missing watchdog; the watchdog checks controller health before
starting anything and waits if another healthy controller already owns the
endpoint. The headless supervisor also relaunches enabled miner workers if they
unexpectedly stop. Windows supports distinct startup and logon task triggers, and
service-account principals can run without an interactive user session; see the
[Microsoft task-trigger documentation](https://learn.microsoft.com/powershell/module/scheduledtasks/new-scheduledtasktrigger)
and [task-principal documentation](https://learn.microsoft.com/powershell/module/scheduledtasks/new-scheduledtaskprincipal).

The task does not bypass Commission, firmware capability, recovery, hard-safety, or
setting-verification gates.

Useful task commands:

```powershell
Get-ScheduledTask -TaskName "Bitaxe Temp Monitor Headless"
Get-ScheduledTaskInfo -TaskName "Bitaxe Temp Monitor Headless"
Stop-ScheduledTask -TaskName "Bitaxe Temp Monitor Headless"
Start-ScheduledTask -TaskName "Bitaxe Temp Monitor Headless"
```

### Monitoring and logs

The web dashboard's **Live Hypertuning State** table is the primary status view. It
shows mode, capability, optimizer phase, champion, active search, timing-margin
state, environment, hardened-profile level, recovery constraints, weather, and the
latest decision.

The performance panel compares the last hour, six hours, day and week. Its wall
average divides observed work by elapsed time, including known idle time and
gaps. The hashing average uses only time spent hashing. Missing data earns no
credit, so check coverage, offline and unknown time before comparing runs.
The pool-adjusted estimate discounts disconnected time and rejected shares.
Accepted work uses the reported share difficulty and accepted counter changes
only while difficulty and pool selection are comparable. Both are estimates.
Use pool records for credited work. A reboot, switch or counter reset can
reduce coverage. Minute summaries are retained for seven days.

**Rolling hour** reports the latest 60 minutes ending on a closed minute,
the preceding hour and the best useful rate in the retained week. Each record
needs 3,600 seconds of hashrate and share counter coverage and at least one
share. A measured zero counts. A missing sample interval cannot set a record.
The comparison uses the latest complete hours recorded before and since
this update and excludes hours spanning both versions. The earlier records
have no breakdown by clock. The shorter verified-point measurements remain
separate from these hourly results.

The same panel shows the latest 40 settings requests. Each starts an independent
60-minute measurement at request time. It includes subsequent trials, failed
requests, settling, recovery and rollbacks. These hours can overlap. Changing
time covers observed readback and settling. A clock gets credit only while
hashing at a qualified profile with matching registers and sensors, outside
settling, recovery and temporary voltage climbs. Interrupted hours cannot
set records. The worker continues its usual observation windows throughout.

Important local evidence includes:

| Path | Contents |
|---|---|
| `logs/autotune_metrics-<MAC>.csv` | One row per completed observation window. |
| `logs/performance-<MAC>.sqlite3` | Minute summaries, events, recent verified points, Gamma 601 chip history and a single-use controller restart checkpoint. |
| `logs/recovery-state-<MAC>.json` | Current persistent recovery state. |
| `logs/recovery-events-<MAC>.jsonl` | Append-only recovery audit trail. |
| `logs/commission-receipt-<MAC>.json` | Active authorization receipt. |
| `logs/timing-margin-state-<MAC>.json` | Timing evidence, voltage floors, rejected pairs, and reachable frontier. |
| `logs/hardened-profiles-<MAC>.json` | Long-horizon exact-point accreditation. |
| `logs/structured/events/` | Correlated session and decision journals. |
| `logs/structured/incidents/` | Bounded pre-incident telemetry bundles. |
| `logs/structured/summaries/` | Compact restart-safe UTC daily summaries. |

The following read-only endpoints are useful for automation and troubleshooting:

- `GET /api/autotune/status`
- `GET /api/performance/<MAC-or-device-id>?period=24h` accepts `1h`, `6h`, `24h` or `7d`.
- `GET /api/miners`
- `GET /api/capabilities`
- `GET /api/hardened-profiles/<MAC-or-device-id>`

For individual control, use the canonical `device_id` returned by
`GET /api/miners`. The `workers` map in `GET /api/autotune/status` identifies
running and stopping threads, including startup before telemetry is available.
Use `POST /api/autotune/workers/<device_id>/start` or
`POST /api/autotune/workers/<device_id>/stop`. Wait for the worker to disappear
before editing a stopped miner with `PATCH /api/autotune/settings/<device_id>`.
Send the unchanged miner row as `original` and the tuning fields to edit as
`changes`. A stale row, active worker or concurrent stop returns HTTP 409.
For a running worker, use the live limits endpoint below.

Replay one structured session without making any miner request:

```powershell
python replay_logs.py "logs\structured\events\hypertune-events-<miner>-<session>-part*.jsonl" `
  --policy-replay `
  --desired-min-frequency 1000 `
  --handoff-failures 2 `
  --settling-windows 2
```

### Adjust limits while tuning

On a verified Gamma 601 in Active mode, select the miner under **Sustained
performance** and expand **Live tuning limits**. Edit only the values you
want to change and choose **Apply**. **Active** shows the worker's limits.
**Saved** shows the configuration for the next start, including inherited
settings. A family power cap can make these columns differ.

| Setting | How live changes work |
|---|---|
| Frequency and voltage ceilings | Whole MHz and mV. Each edit can extend the active ceiling by up to 25 MHz and 5 mV, or restore the session's initial ceiling. The new bounds must cover the configured start, recovery and current operating points. A commissioning receipt locks these two fields. |
| Hashrate target | Positive GH/s. Clear the field to remove the user cap. A target never guarantees a rate. |
| Power budget and hard trip | The budget normally stays within 40 W and the board's reported maximum. The eligible 601 below allows up to 44 W. The budget cannot exceed the hard trip, which can be lowered and restored up to the session's initial trip. |
| ASIC and regulator temperatures | Lower or restore either trip up to its initial value in °C. Configure the regulator trip before starting. |
| Maximum error rate | Positive percentage up to the larger of the initial limit and the 1.25% application default. |
| Trial power limit and high fan power limit | Enter 1–100% of this miner's power budget. Both default to 95%. Clear an overridden field and apply to follow the fleet setting again. |
| Regulator output warning and hard trip | The warning defaults to 25 A. On the eligible 601 below it can be raised up to the selected trip, subject to the 30 A software maximum. See [current protection](#regulator-output-current-protection) for firmware limits. |

**Extended limits for a Gamma 601** require the BM1370, AxeOS v2.15.4,
a 40 W `maxPower` reading and a boolean `miningPaused` status. Edit
**Power budget**, **Current warning** and **Current trip** in any order
and apply them together. For example, a 44 W budget, 27 A warning and
28 A trip leave an existing 44.5 W power trip unchanged. The form
flags values above the board reference and firmware warning. These
overclocking settings increase the risk of shutdown and may exceed the
capacity of the supply, connector or cooling system.

The preview shows the resulting power limit and reserve before you apply an
edit. With a 44 W budget, a **Trial power limit** of 95 requires average trial
power below 41.8 W and leaves 2.2 W in reserve. **High fan power limit** is
the separate rule for cooling pressure when fan telemetry is enabled. A
value of 100 leaves zero percentage reserve. Peak power forecasts, measured
current, hard trips and temperature checks still apply. **Mean / trial limit**
on the dashboard compares the last window's average with the limit used in
that window. The editor previews proposed values separately.

On the eligible 601, the preview also shows the approximate watts at the
current warning using the [AxeOS power calculation](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/power/power.c#L7-L17)
and [5 W Gamma offset](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/device_config.h#L129).
At 1.30 V measured, a 27 A warning corresponds to about 40.1 W. The current
forecast can therefore stop an increase before the power limit. This preview
is for display only. The worker uses measured regulator output current.

For budgets above 40 W, the live editor saves the approved value in
`gamma601_live_budget_w` on the selected miner. A restart honors it only
when it matches that miner's configured budget and the board still
qualifies. Older high power targets remain capped. Set the budget back
to 40 W or less to clear the approval. The global warning stays capped
at 25 A.

An edit changes the selected miner's search limits. It does not command a
frequency, voltage or restart. The worker first applies its existing guards
to a fresh sample. It requires verified settings, productive domains, and
headroom under the proposed limits. Recovery, trial comparisons and timing
diagnosis take precedence. Unsafe edits fail together. A request waiting
for readback or settling expires after 90 seconds.

After saving an accepted edit, the worker starts a fresh observation window
at the existing operating point. A tuner in Hold can explore again once the
new window qualifies. Prior faults, cooldowns, voltage floors and crash
budgets still apply. Rate history stays available. Current thresholds and
power fractions are stored in that miner's `policy_overrides`.

A fleet change only interrupts miners whose effective power fraction changes.
On those miners the worker clears partial results, wins and any pending retest.
It returns from an unfinished climb to a tested point before starting another
comparison. A local override shields that field from changes to the fleet
default. A stored maximum from a different power policy cannot end the new
search. Hardware fault history stays in effect.

For API clients, read `device_id` and `live_limits.revision` for the selected
miner from `GET /api/autotune/status`. Send a JSON object with that `revision`
and a sparse `changes` object to `PATCH /api/autotune/limits/<device_id>`.
Use the keys from `live_limits.active`. The two power limits use fractions
in the API and Global Settings. For 95% in the live form, send `0.95` for
`hypertune_timing_max_power_fraction` (ordinary trials) or
`hypertune_cooling_pressure_max_power_fraction` (high fan duty).
`live_limits.power_overrides` lists the local keys and `power_defaults`
shows their fleet defaults. Send JSON `null` for an overridden fraction to
restore inheritance or for `target_hashrate` to remove the target.
The response `202` means queued.
Read status again for `applied` or `rejected` and the new revision.
Stale revisions and competing edits return `409`. Invalid input returns
`400`. A worker restart discards uncommitted edits. The structured journal
records accepted limits so replay can follow the settings for each window.

### Stopping safely

Select **Stop all tuners** before updating the application or intentionally
stopping all miner control. Stop the headless server with `Ctrl+C` after
its workers have stopped. Configuration and durable evidence remain on disk and are
loaded on the next start.

Do not delete `logs/` merely to escape a cooldown or failed profile. Those records
contain the evidence that prevents the controller from repeating a known-bad
transition.

## How It Works

1.  **Initialization**: Resolves the firmware-default recovery pair, starts safely, and
    requires healthy telemetry before permitting optimization.
2.  **Autotuning Loop**:
      - Continuously polls the Bitaxe API.
      - Decreases frequency first when temperature, regulator temperature, power,
        error rate, domain balance, or hashrate stability deteriorates.
      - Compares a challenger with the champion using A-B-A observations to reduce
        the effect of thermal drift and pool/share luck.
      - Increases voltage only after the frequency frontier is bracketed and telemetry
        indicates a voltage-limited response with cooling and power reserve.
3.  **Qualification**: Requires repeated independent challenger wins and multiple
    stable final windows before recording either a maximum-TH or efficiency profile.
4.  **Crash Recovery**: Detects explicit firmware faults, regulator-off signatures,
    persistent zero hash, input undervoltage, fan stalls, API outages, and unexpected
    uptime resets. It applies a conservative profile before a bounded restart and
    requires sustained healthy telemetry before recovery is accepted.
5.  **Graceful Exit**: On shutdown, the current state is logged and the app exits cleanly.

### Externally powered fans

Set `fan_telemetry_enabled` to `false` when the fan is hardwired to a separate
power supply and the Bitaxe no longer controls or measures it. The default is
`true` for miners using the onboard fan connection.

For one miner, open **AutoTuner Settings** and add these entries to its
**Policy Overrides (JSON)**, preserving any existing overrides:

```json
{
  "fan_telemetry_enabled": false,
  "hypertune_cooling_profile": "external-fan"
}
```

Alternatively, clear **Use AxeOS Fan Telemetry** in Global Settings to change the
fleet default. Per-miner overrides take precedence. Stop autotuning before
changing settings and restart the worker afterward. Use a new cooling-profile
label after a physical cooling change so hardened profiles from the previous
cooling setup are not restored as qualified for the new setup.

With fan telemetry disabled, missing/zero RPM and reported fan duty do not block
startup, commissioning, frequency/voltage tuning, or recovery verification.
Fan-stall detection and fan-duty cooling-pressure adjustments are disabled.
Temperature limits and trends, regulator temperature, power, input voltage,
firmware faults, and mining-health checks continue to apply. Fan values may
still appear in diagnostic logs, but do not influence tuning. **Apply Best**
with the `sound` goal skips these miners with an explanation; select
`best_hashrate` or `efficiency` instead.

### Fault-aware recovery

Recovery is enabled by default and runs independently of the slower observation
window. Its default sequence is:

1. Start safely instead of immediately applying a winter-aggressive configured start
   profile. Active mode requires a current passed commissioning receipt, starts at
   that receipt's qualified anchor, soaks at that exact point, and then uses a bounded
   bridge toward the configured tuning range. Recovery still returns to the
   firmware-default recovery pair. Safe startup can be disabled with
   `recovery_safe_start_enabled`, but the commissioning authorization remains an
   independent gate by default.
2. Treat one instantaneous zero-hash poll as an unconfirmed liveness event, pause and
   invalidate the partial tuning window, and log a privacy-limited telemetry snapshot.
   Recovery is triggered only if the zero persists for the configured interval with
   no accepted-share progress. An advancing accepted-share counter is definitive
   evidence that mining continued. Regulator-off, power, hardware, pause, and fan
   faults retain their independent immediate/bounded classifications.
3. Quarantine the failed *requested* frequency/voltage pair and lower the run's
   maximum frequency by 50 MHz. A collapsed actual PLL/VCORE reading is retained as
   incident evidence but is not mistaken for the setting that caused the collapse.
4. Apply the miner's recovery profile **before** requesting a restart. Blank
   `recovery_freq` / `recovery_volt` values use the firmware-reported ASIC defaults;
   explicit values may be set per miner in either UI. With recovery enabled, tuner
   startup fails closed if neither a complete override nor firmware defaults are
   available.
5. Allow at most two automatic restarts per rolling hour by default.
6. Require 120 continuous seconds of fault-free telemetry, adequate actual VCORE and
   frequency, acceptable input voltage, working fan RPM (when fan telemetry is enabled), and at least 50% of the
   recovery profile's expected hashrate.
7. Hold the verified safe profile for a 30-minute cooldown. The tuner cannot climb
   during this soak period and cannot exceed the derated failed-profile cap afterward.
8. Enter persistent safe hold after repeated crashes or failed verification. Safe
   hold survives an application restart. Stop autotuning, then use **Clear Recovery
   Lockout** only after reviewing the event log and correcting cooling/power causes.
9. Persist the time of the most recent crash independently of the rolling quarantine.
   A crash revokes the current Active session and invalidates every older
   commissioning receipt. By default, Active then performs its own bounded
   post-crash Commission sequence after recovery verification, cooldown, and healthy
   startup soak. A passed result is persisted and the guarded bridge resumes without
   an operator mode change. Failed or interrupted checks retry with bounded
   exponential backoff. Missing, expired, manually invalidated, or unrelated receipts
   remain manual gates.

Manual and scheduled restarts are marked as planned and do not consume the crash
budget. A scheduled daily restart is skipped when autotuning or saved-profile
application is active, so it cannot interrupt an in-progress tuning transition.
Fan-stall and manually paused-mining states do not trigger a restart loop.

Recovery state is stored as `logs/recovery-state-<MAC>.json`; an append-only audit
trail is stored as `logs/recovery-events-<MAC>.jsonl`. Recovery event payloads omit
MAC/IP, Wi-Fi, and pool credential fields. Metrics, optimizer state, timing-margin
evidence, and commission receipts likewise use MAC-only filenames, so nickname and
IP changes cannot split or exchange a physical miner's history. The metrics CSV
still contains the identity fields needed by profile history, so protect the entire
`logs/` directory accordingly.

Important recovery settings are available in **Global Settings**:

| Setting | Default | Purpose |
|---|---:|---|
| `crash_recovery_enabled` | `true` | Enables the fault-aware state machine |
| `recovery_safe_start_enabled` | `true` | Starts sessions at the safe pair instead of the aggressive start pair |
| `recovery_startup_soak_seconds` | `120` | Healthy hold before a guarded startup ramp |
| `recovery_zero_hash_seconds` | `30` | Persistence required before zero hash is a crash |
| `recovery_api_failure_threshold` | `3` | Consecutive failed polls before history is invalidated |
| `recovery_verify_seconds` | `120` | Continuous healthy soak required after restart |
| `recovery_boot_timeout_seconds` | `300` | Maximum time for one restart verification attempt |
| `recovery_cooldown_seconds` | `1800` | Safe-profile hold after verified recovery |
| `recovery_max_restarts` | `2` | Automatic restarts allowed in the rolling window |
| `recovery_restart_window_seconds` | `3600` | Restart-budget rolling window |
| `recovery_max_crashes` | `3` | Crash count that forces persistent safe hold |
| `recovery_derate_step_mhz` | `50` | Frequency removed from a failed profile's runtime cap |
| `recovery_quarantine_seconds` | `86400` | Duration for persisted failed-profile state |
| `recovery_min_input_voltage_mv` | `4750` | Minimum acceptable 5 V input telemetry |
| `recovery_min_hashrate_ratio` | `0.50` | Minimum verified hash fraction at the safe profile |
| `recovery_policy_mode` | `adaptive` | `legacy`, decision-only `shadow`, or enforced adaptive constraints |
| `recovery_probation_healthy_windows` | `3` | Complete preflight-qualified boundary windows required per release step |
| `recovery_probation_release_step_mhz` | `5` | Frequency headroom released after each probation qualification |
| `recovery_regulator_alternate_voltage_delta_mv` | `25` | Legacy compatibility setting; no automatic voltage boost after electrical failure |
| `recovery_zero_hash_quarantine_seconds` | `3600` | Local constraint lifetime for confirmed zero-hash failures |
| `recovery_unexpected_reset_quarantine_seconds` | `21600` | Constraint lifetime for resets and API-outage resets |
| `recovery_recurrence_window_seconds` | `86400` | Window used to recognize a repeated related failure |
| `recovery_escalation_containment_seconds` | `21600` | Containment after a repeated related failure |
| `recovery_environment_cooler_margin_c` | `5.0` | Outdoor-temperature difference that doubles required probation evidence |

Adaptive recovery treats the original fixed frequency cap as containment, not a
permanent diagnosis. After cooldown, complete windows at the current boundary must
pass every ordinary optimizer preflight gate before the cap is released in small
steps. A regulator-off or output-overcurrent event quarantines the failed load
region, including higher frequency/higher voltage combinations. It does **not**
prescribe an automatic voltage increase. Recovery retains the fixed safe pair,
and electrical containment cannot combine a frequency decrease with a voltage
increase. Confirmed zero hash gets a shorter localized constraint;
unplanned resets get a system-level constraint; explicit firmware power or hardware
faults enter manual safe hold. A related second failure inside the recurrence window
uses the longer escalation containment. Every live tuner write, plus the manual
**Apply Best Settings** action, is checked against these constraints.

`shadow` mode keeps enforcing the legacy cap while recording how the adaptive policy
would decide. `legacy` retains fixed-cap behavior. Recovery state version 1 is migrated
conservatively: an already-active cap remains a legacy constraint until its original
expiry, so upgrading the controller cannot release a live safety boundary.

The legacy repeated-flatline/history recovery remains available only when
`crash_recovery_enabled` is disabled. It is superseded by the fault-aware path during
normal operation. Disabling that optional recovery path does not disable the
instantaneous current or thermal guards.

### Regulator output-current protection

For the registered Gamma 601 / BM1370 / AxeOS 2.x combination, the API's `current`
field is interpreted as regulator **output milliamperes**, not 5 V input current.
Unknown hardware does not inherit these units. The controller records normalized
mean, p95, maximum, and slope in amperes; one invalid current sample invalidates
current evidence for the window.

| Setting | Default | Behavior |
|---|---:|---|
| `regulator_current_warning_a` | `25.0` | At or above this value, stop upward frequency/VCORE exploration and qualification |
| `regulator_current_hard_limit_a` | `27.0` | At or above this value, abort the timing episode and contain the load immediately |

For [AxeOS v2.15.4](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/power/TPS546.c#L30-L45)
and [v2.15.3](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.3/main/power/TPS546.c#L30-L45),
the Gamma 601 firmware defaults are 25 A warning and 30 A fault. Live edits
allow a 1–30 A hard trip on those two versions. Warning settings range
from 1–25 A normally. The qualifying v2.15.4 board above accepts a per-miner
warning up to its configured trip. Setting both to the same value leaves
no advance warning. The 30 A fault default is not a continuous-current rating.
Other recognized 2.x versions retain the 27 A software trip ceiling. The firmware can
[load stored overrides](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/power/vcore.c#L46-L85).
The status API reports measured current without confirming the active
hardware thresholds. This controller never writes those registers.
At 30 A, the sampled trip leaves no margin below the default hardware fault.
Raising only the trip leaves the warning and forecast gates in force.

Every upward
settings write rechecks fresh identity, firmware context, current, live mining,
fault flags, and the caller's hard safety limits—including startup, commissioning,
and **Apply Best Settings**. Lowering the load remains possible during a fault.
Missing current pauses learning. In Active mode, three consecutive invalid
current readings at load trigger a reduction to the recovery settings. AxeOS
can turn off the ASIC while waiting for pools to return. An identified pool
outage suspends liveness detection while explicit electrical faults and hard
limits remain active. Five-second polls cannot catch every fast transient.
Keep firmware and regulator protections enabled.

Recovery qualification requires current live hashrate and measured VCORE; a high
one-minute average with zero live hash cannot qualify. Before an electrical-fault
recovery restart, after reducing the load, a bounded best-effort log read records
only recognized TPS status register values and fault labels. Retained firmware
logs may describe an older event and are never used alone to authorize a write.

### Sustained hashrate with external cooling

See the [Gamma preflight and validation report](GAMMA_PREFLIGHT.md) for the
read-only firmware check, the staged policy, and reproducible simulation runs.

In Active mode, use the existing per-miner **Policy Overrides** to set
`hypertune_bridge_frequency_step_mhz` to `25` for an adaptive approach to
`min_freq`. Keep `frequency_step` at `5` for fine adjustments. Preserve the
miner’s cooling-profile label unless the physical cooling setup changed. The
default bridge cap remains 5 MHz. The controller never uses the season or
outside temperature as permission to raise electrical limits.

With 5 MHz fine steps and 25 MHz coarse and bridge caps, a registered Gamma 601
can advance at fixed voltage by up to 25 MHz below 90% of the current warning,
10 MHz from 90% to below 96%, and 5 MHz approaching the warning. The controller
adds one minute of positive current trend to the window peak when choosing a
step, then checks fresh current again before writing. A larger bridge step
requires a full, stable window (at least 35 samples and 175 seconds), at least
6 °C ASIC and 10 °C regulator headroom, less than 85% of the power budget,
balanced domains, at least 95% of expected yield, measured clock and voltage
agreement, and errors no higher than half the configured maximum. Tier pairing,
cooling pressure and recent failed probes keep the bridge on smaller steps.
Learned voltage floors are approached one voltage step at a time.

Without sustained search, the usual fast-step temperature limit is 0.15 °C/min.
During the fixed-voltage
climb below `min_freq`, the controller can accept an ASIC trend up to 0.25 °C/min
when the regulator stays flat. It can also recognize a single whole-degree
regulator rise followed by at least 60 seconds of flat readings if the ASIC
trend stays at or below 0.15 °C/min. These additional checks govern only the
larger step. A cool rig can still take its normal step when preflight passes.
A failed forecast blocks both step sizes.

Both cases require the full window to stay below 45 °C ASIC, 55 °C regulator
and 30 W, with more than 20 °C and 30 °C of respective thermal headroom
and power below 75% of the configured exploration budget. Measured and
projected current must stay below both 20 A and 80% of the warning.
Late warming, missing readings, active cooling warnings and stricter configured
limits can prevent acceleration. The dashboard shows each sensor's last
window trend and the frequency used for the current estimate.

Three consecutive polls at the current warning or within 1 °C of either
temperature ceiling trigger a protective reduction. Hard limits still act
immediately. After a reduction, upward exploration waits at least five minutes
and two consecutive eligible windows with peak current below 98% of the warning
where current telemetry is supported. The dashboard shows the last window peak,
the limits, and pending reductions. A completed optimizer hold can reopen fine
search when both ASIC and regulator stay at least 5 °C cooler at the same
settings for at least three eligible windows. Maximum soak, recovery limits,
operator caps and normal challenger confirmation still apply.

On a Gamma 601, exploration normally respects the configured power ceiling,
firmware `maxPower` and the 40 W board reference. An explicit per-miner
live edit can extend the budget as described above. A measured current model
uses positive trends, recent qualified windows and at least 0.25 A of reserve
to reduce or reject a probe.
It cannot increase a limit. The independent hard watts setting still governs
immediate protection. The firmware clock is a PLL calculation. For example,
605 MHz can produce 606.25 MHz. The timing controller accepts that specific
divider result and still checks that a requested change moved in the right
direction. Neither the PLL field nor an HTTP acknowledgement proves productive
hashing. Qualifying windows check delivered work and individual domains.

#### Manual full-speed cooling on all supported miners

The frequency and timing controllers check every poll for a manual 100%
command and healthy RPM. They require an uninterrupted window and temperature
peaks inside the high-duty guardbands. Verified manual cooling keeps the
ordinary confirmation count and allows staged comparisons on eligible boards.
An automatic fan, mixed readings or missing proof at high duty retain the
extra confirmation requirement. The high-duty power, temperature, tachometer
and individual step limits still apply. This policy never changes a fan setting.

#### Gamma 602 clock search

Active mode selects this search automatically for a registered single-chip
BM1370 board 602 with AxeOS 2.x and a 5 MHz fine step. Use 180-second windows
with five-second samples. The controller compares the original baseline with
a target up to 25 MHz higher, then returns to the baseline. Every upward write
is a separate 5 MHz step at fixed voltage. Each step requires fresh readback,
continuous accepted work, no rejects, balanced domains and thermal and
electrical headroom. A voltage trial runs separately and is limited to 5 mV.

The 602 uses measured board watts and input voltage. It never assumes 601
regulator current units. The lower of the two configured trial fractions
limits peak and projected power. A 28 W budget at 95% gives a 26.6 W trial
ceiling. The projection reserves another 0.5 W and positive power drift.

At least two wins and a verified final climb are required for promotion.
If a 5 or 10 MHz gain is smaller than the measured noise, five consecutive
baseline–trial–baseline comparisons can earn one win. Each must improve
both mean and median hashrate by at least half the expected gain and preserve
the lower tail. The combined score must clear the noise and variation checks.
Rejected work, gaps or a change of target discard partial evidence.

An inconclusive result gets one fresh retry. Repeated uncertainty or an
interrupted step returns the miner to its tested baseline. If the return
window supports only a shorter distance, the tuner remembers that distance
and starts a fresh comparison after the hold. A clean intermediate clock
is only a possible future target. Earlier 602 maximum qualifications retain
their history and are re-evaluated under the new rules before a long hold.

Successive deferrals require 6, 12 or 24 eligible windows, subject to the
configured minimum. Clock trials require errors at or below half the error
limit. If at least half the windows and the latest reading exceed that
threshold while remaining within the limit, the tuner can test voltage
alone at the same clock. The test requires voltage and power headroom.
The tuner returns to baseline if the warning persists. Higher errors
remain subject to the existing recovery controls.

#### Optional sustained search for the Gamma 601

Set `hypertune_sustained_search_enabled` to `true` in this miner's policy
overrides and restart the worker. Use Active mode, verified regulator current,
a 5 MHz fine step, voltage steps of at most 5 mV, and 180-second qualification
windows with five-second samples. The search method and its step sizes are
bound to a session. A policy change requires fresh qualification.

If a return window no longer supports the original clock target but a
shorter comparison still fits, the 601 can retest that distance after
a fresh baseline. The shorter trial starts with zero wins.

On every supported miner the startup ramp, frequency comparisons, recheck
countdown and voltage qualification use the same temperature bands. This
applies with automatic cooling, manual full fan and external cooling. The
controller subtracts each sensor's **peak** in the window from that miner's
live ceiling. It evaluates
the ASIC and regulator separately. The rates below are rising trends in °C
per minute over the measurement window.

| Room below the sensor's limit | Normal trend limit | Action |
|---|---|---|
| More than 5 °C | No fixed rate | Ordinary warming and settled jumps can count toward a climb. |
| More than 2 °C through 5 °C | No fixed rate | Use the full trend to check for a projected crossing. |
| 2 °C or less | 0.25 °C/min, or 0.05 °C/min at high fan duty | Check for settling while holding further increases. |

The controller projects continued warming across the window and post-write
settling delay. In the cool band it uses the smaller positive rise from the
full window and the last minute, so a plateau after a regulator step does not
look like continued heating. With insufficient recent evidence it uses the
full trend. The dashboard shows the last trend limits beside the measured
rates. **No fixed cap** means the forecast still applies to that sensor.

Configured rates below 0.25 °C/min remain stricter in every band. Rapid
heating at comparable power, hard trips, cooling pressure and the separate
runaway checks while a voltage change settles still apply. Voltage trials
keep their additional temperature reserves. A cool window cannot excuse a
rejected share or override an electrical limit.

- At or above `min_freq`, the optimizer can compare clocks up to 25 MHz apart.
  It walks up in 5 MHz steps at fixed voltage. A full window at each step must
  show accepted work, zero rejected shares, four balanced domains, at least
  95% of expected yield, measured movement and electrical and thermal headroom.
  A stricter configured limit can still require a one-window retry after a
  small regulator tick. A failed window cannot authorize an increase.
- A comparison returns to the lower baseline to measure drift, so each
  candidate is judged against the readings before and after it. One comparison
  scatters by about 1.1% of the hashrate, more than a 5 or 10 MHz step can add.
  With continuous share counters and maximum soak off, the tuner therefore
  **adds up to five comparisons** at the same clock. After each one it weighs
  "the step gains what its clock promises" against "it gains nothing". Mean
  work counts twice as much as the median. The set starts from the odds that
  59 recorded Gamma 601 tests support, about 70% for a real gain. A mean above
  half the promised gain therefore settles it at once. Turning a step down
  takes clear evidence, or five comparisons that lean against it. The average
  10th percentile may not fall by more than the measured noise. The history
  names what kept a comparison out of the set.
- A settled set counts as two confirmations, and the final step-by-step ascent
  must still pass. Each step may fall at most 2% below the baseline on average and
  4% at the 10th percentile. On the Gamma 601 one window scatters by 1% against the
  next, so a tighter limit would discard real gains. A gap, reset or reject in the share counters, an
  interruption or a change of target empties the set. Without continuous
  counters, under chip caution or with a comparison that is not fully healthy,
  individual comparisons and the configured number of wins still apply. The
  Gamma 602 keeps its own sets of five. Intermediate steps cannot become saved
  profiles.
- The tuner can replace **one measurement containing a single stale share**
  during a sustained clock or voltage comparison. AxeOS must report exactly
  one new `Stale` rejection. The reason counts must match the reject total
  throughout the window, and the electrical, thermal, readback, domain, error
  and throughput checks must pass. The tuner leaves the settings unchanged,
  discards that measurement and keeps the earlier clean confirmations. The
  dashboard shows **Repeat after stale share** while it collects a fresh
  window. The replacement must have accepted shares and zero rejects.
  A second rejection, a counter reset or a gap in those counters ends the
  attempt. The retry is shared across the comparison, confirmations and
  final verification. It never counts as a win.
- A busy disk or host can **stall the controller** for a few seconds while the
  miner works on. After a missed poll of up to 30 seconds during a sustained
  comparison, the tuner checks the miner's own counters. Uptime must have moved
  by the length of the stall, shares must continue with no new reject, and the
  settings must be unchanged. The tuner then discards only the measurement in
  progress and starts it again. Any other gap, a second stall in the same
  measurement or a stall during a setting change still ends the comparison and
  returns to the last verified profile. A stall always stops the fast return.
- During the ordinary wait at a qualified profile, one confirmed stale share
  can also be discarded without losing the earlier eligible windows. The
  replacement must pass the usual hold checks with accepted work and zero
  rejections. A second rejection during the same wait, a gap or reset in
  the counters, a fault or an interruption clears progress. A timing warning
  still blocks a direct frequency increase. The shorter retry wait and chip
  caution retain their stricter rules.
- An unclassified or invalid share cannot earn a retry at the same setting.
  On a clock climb, a single rejection can still allow a shorter comparison.
  If all other checks pass, including the configured maximum hardware error
  rate, the worker can return to the baseline and retest the last clean intermediate clock
  from the same ascent at the same voltage. For example, after a failed
  1,045 MHz verification it can compare 1,040 MHz against 1,020 MHz. The
  shorter route needs a fresh baseline, new comparisons and final verification.
  Previous wins do not count. A failed safety check, a domain loss or missing
  telemetry cannot request this retest. Every sample needs a hardware error
  reading and all four domain readings. A reject percentage estimated from
  share counters cannot replace missing hardware error data.
- **A climb that ends early keeps what it proved.** If only errors stop a Gamma
  601 climb and the last clean step was at least 10 MHz up without losing
  hashrate, the worker returns to the baseline and compares that step next. If
  the next step no longer fits the power or current budget, the comparison ends
  at the step it has reached. That step must itself fit with its present trend,
  0.25 W and 0.15 A below the limits. The same applies at a step whose errors
  already exceed 35% of their limit. Another 5 MHz raises errors 1.7 to 2.1 times
  and a test allows half the limit, so it could only fail. No case adopts a clock
  without the usual comparison and final ascent.
- If the miner refuses a return or loses the connection during an ascent,
  the worker discards the comparison. It checks the lower clock and measured
  voltage before another increase. A failed command cannot make the
  intermediate clock the new baseline.
- A reachable learned voltage floor or a rise in errors above half the
  configured maximum (35% on the 601) can trigger a separate voltage trial at the lower
  clock. Voltage gains remain provisional until a clock gain is confirmed.
  On the 601 one clean comparison is enough for this provisional step. It
  rolls back unless a faster clock then wins its own repeated comparisons.
  Cooling pressure or chip caution still requires the full number. A dip in
  the lower tail that comes without extra errors is measured once more.
  Timing recovery, failed-pair cooldowns and hard protections retain priority.
- A timing-only stop during an active voltage climb can trigger one shorter
  comparison at the previous clean step. It must be at least 15 MHz above
  the baseline and preserve mean, median and lower-tail work within measured
  noise. The tuner returns to the baseline and requires new comparisons and
  a verified ascent before promotion.
- The worker remembers up to 32 recent misses for this miner. Two timing
  stops at the same step from the same baseline, or two error regressions
  during the same voltage reduction, can defer a single repeat. Both must
  be within six hours and within 3 °C ASIC and 5 °C regulator temperature
  of the present baseline. A clock retry can use a separate voltage trial
  only with fresh evidence and normal headroom checks. Otherwise it can try
  a shorter route or stay at baseline. Skipping a voltage reduction still
  requires profile confirmation. A clean pass, a controller reset or a policy
  change clears the relevant history. These temporary hints never change
  voltage floors or contribute a win.
- The tuner favors comparisons **15–25 MHz apart** when a 5 or 10 MHz
  gain could be lost in normal variation. It can test one voltage step to
  a previously verified minimum on a retry, or on the first attempt if
  the endpoint was recently confirmed. It must qualify voltage at the
  lower clock first. A small performance dip can earn one voltage retest
  when errors did not increase and all guards still pass.
- For example, the tuner may test 1,285 mV at 1,020 MHz to reach a former
  1,040 MHz setting. If that voltage misses on performance alone, it can
  return to the qualified 1,280 mV setting and try 1,025 then 1,030 MHz.
  A wide clock comparison that misses can also earn a shorter test.
  The shorter route needs its own wins. Unproductive extra voltage rolls
  back. A failed safety check, missing measurements or a serious regression
  cannot earn this alternative.
- Efficiency trials can reduce voltage at the winning frequency while
  preserving at least 99.5% of the qualified hashrate. During hold, six
  eligible windows with headroom can reopen the search at steady temperatures.
  Ordinary misses extend the wait to 12 and then 24 windows. With maximum
  soak off, a performance-only miss can instead count fresh, clean windows
  at the unchanged baseline toward a new test after three windows, or six
  after repeated misses. A shorter clock comparison comes first. If that
  misses too, the tuner evaluates a separate voltage test under the usual
  guards. An eligibility gap cancels the shorter wait. A configured longer
  qualification period takes precedence.
- In sustained search, a baseline within 0.25 W of the power budget or 0.15 A of
  the current warning takes one small step down early, for example when the room
  warms. Without this, the load guard would cut 25 MHz moments later. While
  recent errors stay within 16% of their limit it gives up 5 mV, which frees more
  than twice the power of 5 MHz. Otherwise it gives up 5 MHz, and returns to the
  tested setting, voltage first and one step at a time, after two clean windows
  in which it fits the usual headroom check. The load guard and all hard limits
  are unchanged.
- The same trade applies when load alone has blocked the next clock for three
  windows. The baseline gives up 5 mV if errors stay within 6% of their limit,
  and an ordinary comparison then decides whether the next clock pays.
  Configured and learned voltage floors still apply.
- The reverse applies when the room cools. Load falls but errors rise, so a baseline
  that gave up voltage can hold a setting that no clock test passes. If errors average
  more than a quarter of their limit over three windows and every check for a voltage
  step passes, the baseline takes back 5 mV without waiting for the next test.
- The efficiency stage tests 5 mV less only while the present setting would also
  pass the check for upward writes, because that check decides the way back. Recent
  errors must also average at most an eighth of their limit, because 5 mV less at
  least doubles them. If
  the load rises during the test and blocks the return, the tuner keeps the lower
  voltage when its errors are within half their limit. Otherwise it gives up
  5 MHz and returns to the tested setting once the load fits again.
- Upward writes also check the peak power scaled by positive clock change
  and the square of positive voltage change, plus 0.5 W and one minute of
  positive power trend. Three consecutive readings at the exploration budget
  trigger a reduction. A hard breach still triggers immediate recovery.
  These are software checks. The prediction cannot bound actual transients.

The [simulation settings](scripts/gamma-601-sustained.json) reproduce an
externally cooled test configuration. They include machine-specific overrides.
For the board that crashed repeatedly at 45 W, the separate miner settings
in the original simulation were `max_watts=40` and `hard_max_watts=42`.
Use `--trip-w 44.5` to model the later hard trip. This leaves only 0.5 W
below the reported crash reading. The current governor applies independently.
The test fixture retains this board's 89 °C VR ceiling and 65 °C ASIC ceiling.
These settings are specific to that board and are not temperature targets.

Reproduce a synthetic comparison with network access blocked by the simulator.
The `measured` scenario approximates two historical current readings and
extrapolates beyond them. The `headroom` scenario assumes lower current.
Use `power` and `power_stuck` for single and sustained hard power readings.
The `power_limited` scenario follows readings from one Gamma 601 between 1085
and 1145 MHz. Pair it with `--budget-w 44` and that board's current limits.

```sh
python scripts/simulate_tuning.py --scenario measured --hours 36 --seed 601 --firmware v2.15.4 --policy-file scripts/gamma-601-sustained.json --trip-w 42 --assert-guards
```

#### Cooling faults and recovery

Fast temperature rises at comparable power trigger an early reduction.
An airflow warning has two triggers, each in two windows in a row. Either the
chip has warmed at least 2.75 °C more than its load explains within two hours,
which a room does not do. Or it is at least 9 °C warmer than the past week at
the same clock and voltage, for slow causes such as dust. The first stays until
the chip cools to within 1.5 °C of where it started, or for six hours. A room
that is only warmer than last week raises neither. A local ambient sensor is
optional. With an external fan
supply the controller cannot directly detect motor failure or restore airflow.
On verified Gamma 601 firmware v2.15.3 and v2.15.4 in Active or Commission, two
consecutive measured hard temperature, power or current breaches trigger a
fresh safety check and a firmware pause request. A breach after a verified
retreat to recovery load can trigger that check on the first poll. The worker
requires the pause flag, low VCORE and low regulator current to confirm power
down. Check the device immediately if confirmation is missing. The controller
keeps a manual hold and never sends a resume command. A board reboot can
clear the firmware pause. Check cooling and power before restarting.

When a controller restarts, a checkpoint can avoid an unnecessary downclock
only after three consecutive full qualifying windows at the same champion.
The evidence expires in ten minutes and is consumed once. Device identity,
firmware, policy, uptime, readback, current, domains, yield, errors and thermal
headroom must all still agree. Reattaching to an uninterrupted miner boot
requires measured power strictly below the applicable trial limit, the
hard limit and 95% of the budget. A verified Gamma 601 with an explicitly
enabled extended budget above 40 W can use 97% for this no-write reconnect
when free of cooling pressure. On a 44 W budget with a 99% trial limit,
that means below 42.68 W. The tighter trial and hard limits always apply.
The worker reports the ceiling in `telemetry.checkpoint_power_limit_w`.
A physical miner restart invalidates the checkpoint. The healthy startup
soak, recovery holds, failed points and pending reductions still apply.

Active mode saves a pending protective reduction in the per-device timing state.
If an acknowledgement is lost or the settings do not change, the worker keeps
polling and retries reductions with backoff. A lower point already reached is
accepted after readback. No retry may increase either clock or voltage. An
unresolved reduction blocks Apply Best. Check the live device if the dashboard
continues to show a pending reduction, especially during a network outage.

### Domain-aware timing-margin recovery

Active mode now has a dedicated timing-margin controller between crash recovery and
ordinary frontier optimization. It addresses a failure pattern that a frequency-only
rollback cannot resolve cleanly: a requested frequency may be cool and electrically
safe, yet one BM1370 domain produces almost no work or the ASIC error percentage rises
sharply because actual VCORE margin is insufficient.

The controller deliberately separates two questions:

1. **Is there evidence of insufficient timing margin?** Persistent per-domain
   imbalance/collapse, excessive ASIC errors, and poor expected-hashrate yield are
   diagnostic evidence. They no longer disqualify the very same small voltage test
   that could confirm or reject the diagnosis.
2. **Is a voltage experiment independently safe?** Valid telemetry, no pause/fault,
   ASIC and VR temperature guardbands and slopes, input-voltage reserve, power
   reserve, a healthy fan tachometer when fan telemetry and cooling-pressure checks apply, the configured VCORE ceiling, and
   actual-VCORE telemetry are mandatory gates. Diagnostic evidence never overrides a
   failed safety gate. High fan duty activates stricter cooling-pressure policy
   instead of failing this test by itself.

When both answers support a test, the controller holds frequency constant and requests
only a 5 mV VCORE increase by default. It then verifies that firmware-reported actual
VCORE really changed and compares complete observation windows. Domain recovery and
acceptable errors must repeat for the configured confirmation count before the point
is qualified. A qualified result creates a persisted, expiring voltage floor for that
frequency and higher frequencies, preventing the optimizer from immediately returning
to the known-low-margin pairing.

Domain recovery defaults to five steps, a total increase of at most 25 mV and
a 20-minute deadline. Each step is at most 5 mV. The controller checks measured
VCORE movement, temperatures, power, input reserve, output current when supported
and pair cooldowns before continuing. A flat response can precede recovery at a
higher voltage. A failed check can end the trial early.

On a Gamma with verified regulator current sensing, the following per-device
`policy_overrides` allow a wider search when a domain loses productivity.

```json
{
  "hypertune_timing_domain_max_boost_mv": 50,
  "hypertune_timing_max_episode_voltage_steps": 10,
  "hypertune_timing_max_episode_seconds": 1800
}
```

With 5 mV steps, a trial starting at 1180 mV can reach 1225 mV on step nine
and 1230 mV on step ten. Recovery at an earlier step moves straight to
confirmation. The miner's configured maximum voltage remains binding.
Error or yield probes with balanced domains keep their existing voltage limit
and 20-minute maximum. The dashboard shows the effective domain budget and
progress for the active trial.

Unhealthy diagnostic windows default to 60 seconds. They never count as optimizer,
commissioning, hardened-profile, or saved-best evidence. A recovered candidate must
then pass at least two independent 180-second windows: all four Gamma domains
productive, weakest/strongest domain ratio at least 0.80, expected-hashrate yield
at least 0.90, acceptable errors, and complete measured readback/current evidence.
This is provisional recovery—not a long-term stability claim. Normal healthy
optimization windows retain their configured duration.

After an unsuccessful climb the controller may retry the clock once. It
requires an earlier lower clock with at least 360 seconds of consecutive
healthy evidence and enough remaining time to verify the result. If returning
to the earlier voltage and repeating the steps would consume the remaining
time, a board with verified current sensing can lower just the clock and keep
the last measured voltage. The controller requires a fresh full healthy window
there before increasing frequency. Any retry still needs both full confirmation
windows. The controller never deliberately returns to a collapsed baseline.
Hard faults always hand control to containment without another voltage increase.
Episode deadlines are checked at sample cadence and produce a lower-load fallback.
The first expiry defers a retry for five minutes. Repeated expiries back off
up to six hours without counting them as electrical faults. The voltage
climb ends within 20 minutes. An explicitly extended deadline can allow
up to 10 more minutes for the lower-clock retry and verification. Deferrals
and restarts use the original budget. A tighter limit on restart forces a
reduction if the trial has already exceeded it. An interrupted trial saves a
pending reduction for reconciliation when communications return.

Real failed diagnostics use context-specific cooldowns; hard electrical faults use
quarantine that cannot be released merely by a weather change. Firmware, cooling,
or current-limit changes retire current qualification while keeping old evidence
as history. External operator setting changes relinquish active control.

This prevents the former 895/1,175 → 900/1,175 loop in which 895 MHz could be called
“recovered” solely because errors were near zero even though one ASIC domain had
collapsed. Domain productivity, error rate, hashrate yield, actual VCORE response, and
the independent safety envelope now have to agree.

Timing-margin evidence is stored atomically in
`logs/timing-margin-state-<miner>.json`. Complete domain averages, p10 values,
near-zero fractions, min/max and min/median ratios, collapsed-domain indexes, phase,
decisions, voltage-safety gates, and learned floors are also exposed through the
structured journal, legacy metrics CSV, and `GET /api/autotune/status`.

Timing settings below are validated configuration keys. Newly added episode/current
keys can also be supplied through per-device policy overrides; they do not require
a dedicated control in the Global Settings dialog.

| Setting | Default | Purpose |
|---|---:|---|
| `hypertune_timing_margin_enabled` | `true` | Enables the Active-mode timing-margin controller |
| `hypertune_timing_voltage_step_mv` | `5` | VCORE change for one same-frequency diagnostic step |
| `hypertune_timing_max_voltage_boost_mv` | `25` | Ordinary probe budget and default domain budget in mV |
| `hypertune_timing_domain_max_boost_mv` | `0` | Domain-only boost override up to 50 mV. Zero inherits the ordinary limit up to 25 mV |
| `hypertune_timing_max_no_improvement_steps` | `2` | Legacy healthy-domain error/yield probes only; does not truncate a collapsed-domain ladder |
| `hypertune_timing_max_episode_seconds` | `1200` | Total seconds including deferrals and retry. Up to 1800 for opt-in monitored domain recovery, otherwise at most 1200 |
| `hypertune_timing_max_episode_voltage_steps` | `5` | Domain voltage steps, up to 10 for opt-in monitored recovery and 5 otherwise |
| `hypertune_timing_diagnostic_window_seconds` | `60` | Failed-rung diagnostic duration (60–90 seconds) |
| `hypertune_timing_qualification_window_seconds` | `180` | Minimum full recovered-candidate window duration |
| `hypertune_timing_min_recovery_domain_ratio` | `0.80` | Recovery-specific weakest/strongest domain ratio |
| `hypertune_timing_min_recovery_yield_ratio` | `0.90` | Recovery-specific measured/expected hashrate fraction |
| `hypertune_timing_domain_reapproach_enabled` | `true` | Allows at most one verified lower-frequency, voltage-first reapproach |
| `hypertune_timing_confirmation_windows` | `2` | Repeated healthy windows required to learn a voltage floor |
| `hypertune_timing_error_trigger_windows` | `1` | Consecutive excessive-error windows required to act |
| `hypertune_timing_domain_trigger_windows` | `1` | Consecutive domain-degradation windows required to act |
| `hypertune_timing_yield_trigger_windows` | `2` | Consecutive poor-yield windows required to act |
| `hypertune_timing_retry_cooldown_seconds` | `3600` | Failed exact-pair cooldown |
| `hypertune_timing_min_domain_ratio` | `0.50` | Minimum healthy weakest/strongest-domain ratio |
| `hypertune_timing_collapse_domain_ratio` | `0.20` | Ratio that classifies a domain collapse |
| `hypertune_timing_collapse_window_fraction` | `0.50` | Window fraction a domain must be near zero to be collapsed |
| `hypertune_timing_min_expected_yield_ratio` | `0.80` | Minimum measured/expected hashrate ratio |
| `hypertune_timing_temperature_guardband_c` | `4.0` | Required ASIC headroom before adding VCORE |
| `hypertune_timing_vr_temperature_guardband_c` | `4.0` | Required regulator headroom before adding VCORE |
| `hypertune_timing_max_power_fraction` | `0.95` | Fraction of the power budget for ordinary clock and voltage trials. The live form displays 95%. |
| `hypertune_timing_max_fan_pct` | `90.0` | Compatibility fallback for the cooling-pressure threshold |
| `hypertune_timing_min_actual_voltage_delta_mv` | `2.0` | Readback change required to prove the VCORE request took effect |
| `hypertune_timing_environment_retry_delta_c` | `5.0` | Temperature change that can release an environmental retry |

### Reachable-frontier handoff, maximum hardening, and efficient descent

The Active controller now treats the configured minimum frequency as a search
objective, not a prerequisite for making progress. This matters after recovery:
the safe bridge may establish a healthy point below the requested 1,000 MHz floor,
while the immediately higher pair repeatedly fails its bounded timing-margin test.
After the configured number of failures, that lower point becomes the
**reachable frontier**. It is passed to normal maximum confirmation instead of
resetting the optimizer and repeating the same hourly loop.

Repeated failures extend the cooldown for that exact pair up to the configured
maximum. An environmental retry requires **both** the ASIC and regulator to
cool by the configured threshold. Outdoor temperature alone cannot clear the
failure. The persisted timing-margin state includes the
blocked pair, reachable champion, failure count, environment, and firmware
fingerprint, so a controller restart does not lose the handoff.

With sustained search on, the handoff ends when that pair's cooldown ends. The
climb then tries the blocked step again with all its usual checks. Another
failure hands the point back for longer, 4 hours after the second failure and
16 after the third by default, up to the configured maximum.

On upgrade to the settling-aware rejection policy, cooldown/frontier counts created
by the former immediate-slope rule are marked superseded and released. Their reason
remains in the state file for audit. The episode-policy schema upgrade retains old
weaker-qualified floors as historical evidence, not current authority; a historical
false transient cannot harden a lower maximum under the new policy.

VCORE tests now distinguish thermal settling from steady-state qualification.
During the settling windows, hard gates remain immediate: ASIC/VR temperature
limits and guardbands, power, input voltage, firmware fault/pause state, fan
tachometer (when enabled and under cooling pressure), VCORE ceiling, and readback integrity can all abort a trial. Only the
ordinary near-zero steady-state slope gate is relaxed, and separate runaway-slope
limits still apply. Once settled, a multi-window temperature regression and the
domain/error/hash-yield comparison must pass. Healthy-domain error/yield candidates
then follow an A-B-A sequence (collapsed-domain recovery uses the stronger
non-retriggering qualification described above):

1. **A:** record the original frequency/VCORE behavior;
2. **B:** apply the bounded VCORE increase and require settled improvement;
3. **A:** return to the original VCORE and require at least one original
   timing-margin symptom to reappear; otherwise classify the result as
   inconclusive drift;
4. **B:** restore the candidate and reproduce the healthy response before learning
   a durable voltage floor.

By default, after the maximum TH/s frontier is confirmed, the controller parks the exact point
in `maximum_soak`. It continues recording normal evidence and, when enabled, runs
the hardened-profile restart tests. Efficiency descent does not begin until the
point is soak-qualified and (by default) restart-qualified. A controller process
restart resumes this parked state from the MAC-bound hardening registry rather than
rediscovering the same maximum. With the supplied 24-hour/two-day and two-restart
policy, efficiency optimization is intentionally delayed; hard safety and crash
recovery remain active throughout.

To proceed directly to efficiency trials after maximum confirmation, merge
these fields into the miner's **Policy Overrides**. This also disables automatic
qualification reboots. The startup health check, observation windows,
emergency reductions and crash recovery stay enabled. The controller does
not award soak or restart credit for skipped tests.

```json
{
  "hypertune_maximum_soak_enabled": false,
  "hardened_profile_auto_restart_tests_enabled": false
}
```

Efficiency trials use a statistical non-inferiority floor. The accepted hashrate
loss is the larger of measured observation noise, the configured ordinary
tolerance, and the explicit non-inferiority margin. A lower-voltage point is only
promoted when it improves efficiency without crossing that measured TH/s floor.

| Setting | Default | Purpose |
|---|---:|---|
| `hypertune_bridge_frontier_handoff_failures` | `2` | Repeated failures immediately above a healthy below-floor bridge point before it is treated as the reachable maximum frontier |
| `hypertune_timing_retry_cooldown_seconds` | `3600` | First failed-pair cooldown |
| `hypertune_timing_retry_backoff_multiplier` | `4.0` | Per-failure cooldown multiplier |
| `hypertune_timing_retry_max_cooldown_seconds` | `86400` | Maximum failed-pair cooldown |
| `hypertune_timing_settling_windows` | `2` | Post-VCORE windows classified as thermal settling |
| `hypertune_timing_settling_max_temperature_slope_c_per_min` | `0.75` | Immediate ASIC runaway limit during settling |
| `hypertune_timing_settling_max_vr_temperature_slope_c_per_min` | `1.0` | Immediate VR runaway limit during settling. The regulator reports whole degrees, so a total rise of one degree does not count while it is at least 10 °C below its ceiling |
| `hypertune_timing_thermal_regression_windows` | `4` | Settled samples retained for the thermal trend gate |
| `hypertune_timing_aba_verification_enabled` | `true` | Requires A-B-A-B for healthy-domain error/yield probes, never a return to a dead-domain baseline |
| `hypertune_maximum_soak_enabled` | `true` | Parks a confirmed maximum for long-horizon hardening |
| `hypertune_maximum_soak_require_restart_qualification` | `true` | Delays efficiency descent until restart qualification |
| `hypertune_efficiency_noninferiority_margin_pct` | `0.5` | Minimum statistical TH/s margin protected during efficiency descent |

### Compact evidence, incident coalescing, and offline policy replay

Structured event journals remain the lossless audit source. Repeated diagnostic
incidents with the same normalized operating-point transition and reason are
coalesced for the configured window, with periodic snapshots retained so recurring
behavior remains visible. Crash, regulator-off, identity, recovery, and hard-safety
incidents always bypass coalescing.

The logger also writes one compact, restart-safe daily aggregate per MAC-derived
miner key under `logs/structured/summaries/`. It contains session IDs, event and
setting-change counts, incident counts, and per-frequency/VCORE window counts,
hashrate range/mean, error, power, maximum ASIC/VR temperature, and modeled outdoor
temperature range. A controller restart merges into the existing UTC-day file.

| Setting | Default | Purpose |
|---|---:|---|
| `hypertune_incident_coalescing_enabled` | `true` | Suppresses redundant diagnostic incident bundles |
| `hypertune_incident_coalesce_seconds` | `3600` | Signature suppression window |
| `hypertune_incident_repeat_snapshot_every` | `12` | Writes a fresh bundle on every Nth repeat |
| `hypertune_daily_summary_enabled` | `true` | Writes compact daily evidence |
| `hypertune_daily_summary_interval_seconds` | `300` | Maximum aggregate flush interval while events arrive |

`replay_logs.py` performs deterministic, read-only policy analysis against a
structured session. It reports repeated bridge rollbacks, the sequence at which the
new reachable-frontier policy would hand off, avoidable later retries, post-VCORE
settling windows, and detected hard-safety violations. It performs no Bitaxe I/O:

```powershell
python replay_logs.py "logs\structured\events\hypertune-events-<miner>-<session>.part*.jsonl" `
  --policy-replay --desired-min-frequency 1000 --handoff-failures 2 `
  --settling-windows 2
```

Cooling-pressure policy applies to both the frontier optimizer and timing-margin
controller:

| Setting | Default | Purpose |
|---|---:|---|
| `hypertune_cooling_pressure_enabled` | `true` | Enables evidence-gated exploration at high fan duty |
| `hypertune_cooling_pressure_fan_pct` | `90.0` | Fan duty that activates cooling-pressure policy |
| `hypertune_cooling_pressure_frequency_step_mhz` | `5` | Largest upward frequency step while pressure is active |
| `hypertune_cooling_pressure_voltage_step_mv` | `5` | Largest VCORE step while pressure is active |
| `hypertune_cooling_pressure_extra_confirmations` | `1` | Additional A-B-A/probe and final qualification evidence |
| `hypertune_cooling_pressure_temperature_guardband_c` | `6.0` | Required ASIC limit headroom under pressure |
| `hypertune_cooling_pressure_vr_temperature_guardband_c` | `10.0` | Required regulator limit headroom under pressure |
| `hypertune_cooling_pressure_max_temperature_slope_c_per_min` | `0.05` | High-duty ASIC trend limit within 2 °C of its ceiling |
| `hypertune_cooling_pressure_max_vr_temperature_slope_c_per_min` | `0.05` | High-duty regulator trend limit within 2 °C of its ceiling |
| `hypertune_cooling_pressure_max_power_fraction` | `0.95` | Trial ceiling under cooling pressure. A 44 W power budget gives 41.8 W at the default fraction. |
| `hypertune_cooling_pressure_min_fan_rpm` | `500` | Tachometer floor proving the high fan command produces rotation |

### Fleet identity, per-device policy, and firmware capabilities

Every enabled miner must have a valid MAC address. The application derives an
immutable `device_id` in the form `mac:00005e0053ab`; it is never generated from a
nickname, IP address, user-entered type, or list position. Runtime controllers and
all durable evidence are keyed by that identity. The live MAC is verified at startup
and on every telemetry poll. If DHCP changes an address, the worker stops and must be
started against the newly verified address; if an address begins serving a different
MAC, no further setting or restart request is sent.

At first startup after upgrading, the newest legacy nickname-plus-MAC metrics,
optimizer state, timing-margin state, and commission receipt are copied atomically to
their MAC-only filenames. The old files are retained, canonical files are never
overwritten by later migrations, and future nickname changes resolve to the same
paths.

Each miner row has two independent controls:

- `mode`: `observe`, `commission`, or `active`. This always wins over the legacy
  global `hypertune_mode`.
- `policy_overrides`: a JSON object containing only allowlisted tuning and recovery
  policy keys. Hardware bounds such as `min_freq`, `max_freq`, `max_temp`, and
  `max_watts` remain ordinary per-miner fields. Weather location, daily resets,
  log destinations, and other process-wide settings cannot be overridden per miner.
- `hard_max_watts` (optional): the absolute power trip used by the instantaneous
  and averaged safety derates. `max_watts` is the tuner's power *budget*: the
  optimizer also enforces forecast and cooling margins. If the hard trip is
  blank, it defaults to the configured budget. Editing only the budget while
  tuning preserves the existing hard trip. The Gamma 601 exploration cap
  continues to apply even when the hard trip is higher.

For example:

```json
{
  "device_id": "mac:00005e0053ab",
  "mac": "00:00:5E:00:53:AB",
  "mode": "active",
  "policy_overrides": {
    "hypertune_cooling_profile": "garage-summer",
    "hypertune_voltage_step_mv": 5,
    "recovery_policy_mode": "adaptive"
  }
}
```

Both UIs expose Mode and Policy Overrides in **AutoTuner Settings**. Overrides are
validated through the same ranges and types as global settings. Invalid, unknown, or
process-wide keys reject the entire save instead of being ignored.

The firmware capability registry is grounded in the official
[Bitaxe hardware-family descriptions](https://www.bitaxe.org/hardware) and the
[ESP-Miner factory configurations](https://github.com/bitaxeorg/ESP-Miner), including
the official [Max 102](https://github.com/bitaxeorg/ESP-Miner/blob/master/config-102.cvs),
[Ultra 204](https://github.com/bitaxeorg/ESP-Miner/blob/master/config-204.cvs),
[Supra 400](https://github.com/bitaxeorg/ESP-Miner/blob/master/config-400.cvs),
[Gamma 601](https://github.com/bitaxeorg/ESP-Miner/blob/master/config-601.cvs), and
[Gamma Turbo 801](https://github.com/bitaxeorg/ESP-Miner/blob/master/config-801.cvs)
records. It currently registers AxeOS firmware major 2 for these single-chip
families:

| Capability | ASIC | Board versions | Control modes |
|---|---|---|---|
| Bitaxe Max | BM1397 | 102 | Observe, Commission, Active |
| Bitaxe Ultra | BM1366 | 201, 202, 203, 204, 205, 207 | Observe, Commission, Active |
| Bitaxe Supra | BM1368 | 400, 401, 402, 403 | Observe, Commission, Active |
| Bitaxe Gamma | BM1370 | 601, 602, 603 | Observe, Commission, Active |
| Bitaxe Gamma Turbo | BM1370 | 801 | Observe only |

Gamma Turbo remains Observe-only because it is a dual-ASIC miner and the current
actuation loop has not yet been proven to aggregate and validate both ASICs. Unknown
ASIC/board combinations remain observable, but Commission and Active fail closed.
Control also fails closed when the firmware version, required live readback fields,
or firmware-provided ASIC defaults are unavailable. The read-only registry is
available at `GET /api/capabilities`; each active miner's assessment is included in
`GET /api/autotune/status`.

Firmware, ASIC, board, and ASIC-count data form a capability fingerprint. Timing
evidence and version-2 commission receipts are bound to it. A firmware or board
change isolates old timing evidence and invalidates Active authorization until a new
Commission run passes. Version-1 receipts remain field-checked during migration so
an existing correctly commissioned Gamma is not needlessly stranded on upgrade.

### Noise-aware hypertuning

The hypertuner is deliberately a local, reversible optimizer rather than a march
toward a requested number. A configured per-miner `target_hashrate` is an optional
**hashrate cap**: reaching it can stop the climb, but failing to reach it does not make
the optimizer keep adding clock or voltage after adjacent trials stop improving
throughput. Firmware tier targets and computed expected hashrate are diagnostics only.

Each miner's `mode` defaults to **`observe`**. The legacy global
`hypertune_mode` is used only when migrating an older miner row that has no explicit
mode. In the ordinary healthy case Observe attaches
to the miner's current requested frequency and voltage without an initial settings
write, evaluates every preflight gate, and records evidence while leaving the
operating point alone. Thermal, electrical, fault, and crash-recovery governors remain
authoritative and may still derate an unsafe miner. In particular, a persisted crash
hold/cooldown is enforced at startup even in observe or commission mode; that write is
a recovery action, not an optimizer action.

Use the modes as a staged commissioning workflow:

1. **`observe`** — no optimizer setting writes. Confirm telemetry completeness,
   logger health, temperatures, input voltage, fan behavior, errors, and slopes.
2. **`commission`** — after qualified baseline windows, run a fixed number of bounded
   A-B-A reversibility checks at the original voltage. Commission prefers one lower
   frequency step when one exists. If attached at the recovery floor, it instead uses
   one upward step and finishes with a separately qualified B window (A-B-A-B),
   establishing the first live point above the floor. If no distinct point exists
   beneath the runtime ceiling, the result is **inconclusive**, never a false pass. A
   safety/recovery action ends commissioning at the safer point instead of fighting
   the governor.
3. **`active`** — requires an unexpired passed commissioning receipt tied to the same
   MAC, firmware-capability fingerprint, and exact tuning bounds. It starts at the receipt's qualified
   anchor, holds a healthy startup soak there, and moves toward the configured minimum
   in small bridge steps under the recovery cap and all normal gates before enabling
   the full maximum-throughput frontier search and later efficiency descent. A crash
   revokes that authorization. Changing mode requires restarting that miner's tuner
   session. If the controller itself restarts while the miner is healthy at a
   below-floor bridge point, Active may reattach to that live point without rewriting
   the older anchor; it cannot use this path to bypass commissioning or attach inside
   the optimization range.

While a failed-profile constraint caps the bridge below `min_freq`, Active
intentionally holds the miner at that runtime cap. The decision log names the cap and
optimization floor explicitly; a no-op hold is never reported as a frequency increase.
An adaptive constraint releases small increments after qualified boundary windows;
legacy constraints lift at expiry. Bridge progress then continues automatically.

Commission saves its receipt atomically only after the configured confirmation count,
final anchor qualification, and settings readback are complete. Starting a new
Commission run first invalidates the previous receipt, so an interrupted, failed, or
inconclusive run cannot accidentally authorize Active mode.

Each candidate is evaluated as an A-B-A sequence:

1. Measure the current champion profile (A).
2. Apply and measure one challenger profile (B).
3. Return to and remeasure the champion (A). Recheck its eligibility before
   repeating a trial or promoting a challenger. A failed return check
   discards the comparison and its pending wins.
4. Compare B with the drift-adjusted A reference using the larger of the configured
   noise floor and the observed median-absolute-deviation noise.
5. Repeat a winning challenger in independent trials before promotion.

Frequency search begins with a coarse step and halves the step after a failed upward
probe until it reaches `frequency_step`, which remains the minimum physical step. It
also tests the lower-frequency neighbor: on real hardware, a slightly lower requested
clock can produce more accepted work when a higher point causes clock throttling,
errors, or domain imbalance. Frequency trials retain the champion voltage unless a
configured safe tier requires a higher voltage; a tier floor above `max_volt` makes the
candidate ineligible rather than overriding the voltage ceiling.

A voltage increase is not a routine companion to every frequency increase. The
optimizer permits one small voltage bridge only after it has bracketed the frequency
frontier and sees evidence such as deteriorating accepted-work yield or error rate.
It also requires ASIC/VR temperature guardbands, non-rising temperatures, power and
input-voltage reserve, and a healthy fan tachometer. AxeOS fan duty is the output of
its ASIC-temperature PID, so duty is cooling demand rather than an independent
hardware temperature limit. At 90% or higher duty, the optimizer enters adaptive
cooling pressure: it limits upward moves to 5 MHz/5 mV, requires another confirmation,
and tightens temperature reserves, power and fan-tach checks. The high-duty
trend limit applies only within 2 °C of the relevant sensor's ceiling. For
example, a regulator peaking at 23 °C against an 80 °C limit can warm at
0.125 °C/min without failing the trend check even with a 100% fan command.

After the maximum profile passes its qualification windows, the optimizer anchors a
hashrate floor to that measured maximum. It then tests lower voltage first and lower
frequency second. It promotes an efficiency challenger only when it remains above the
hashrate floor, avoids a material error regression, and improves measured J/TH. This
means efficiency is optimized without silently redefining success around a much slower
profile. Set `hypertune_efficiency_hashrate_tolerance_pct` above zero only when a small,
explicit throughput trade is acceptable.

Qualified profiles are stored by outdoor-temperature bucket when valid weather is
available, or by recovery-point ASIC-temperature bucket as a fallback, in
`logs/hypertune-state-<miner>.json`, alongside a user-defined cooling-profile label,
firmware, board, and ASIC context. These files are advisory: missing, corrupt, or
unwritable tuning history cannot interrupt live mining, safety, or recovery. A warmer
baseline naturally creates a different bucket instead of blindly reusing a winter
champion. The full design and research notes are in
[HYPERTUNING_REVIEW.md](HYPERTUNING_REVIEW.md).

### Hardened known-good profiles

Optimizer qualification and recovery accreditation are intentionally separate.
Reaching a local maximum does **not** make that point a trusted recovery target.
Every exact requested frequency/VCORE pair now receives a durable, append-style
evidence ledger in:

`logs/hardened-profiles-<MAC>.json`

The file is keyed by the stable physical-device MAC and retains independent contexts
for the firmware-capability fingerprint and `hypertune_cooling_profile`. Updating
firmware, changing board/ASIC family, or changing the cooling label therefore keeps
the old evidence for audit without allowing it to authorize the new context.

The accreditation ladder is:

1. `candidate` — at least one window passed hard telemetry limits.
2. `optimizer_qualified` — the reversible optimizer qualified this exact point as
   maximum-TH or efficient after any attributed failure.
3. `soak_qualified` — it also passed the configured number of windows, distinct
   UTC days, failure probation, and continuous healthy soak.
4. `restart_qualified` — it returned at the exact same requested settings after
   the configured number of planned Bitaxe restarts, then passed the full
   post-restart soak each time.
5. `recovery_certified` — the post-crash hardened restoration path selected it,
   ramped to it, and completed a sustained recovery soak.
6. `environment_hardened` — it also accumulated the configured modeled-outdoor
   temperature span with enough weather-valid evidence.

Accreditation uses hard limits rather than exploration headroom. Each window must
have valid telemetry, active mining, clear firmware faults, positive median and p10
hashrate, matching actual frequency/VCORE, acceptable error and expected yield,
healthy ASIC domains, adequate input voltage, and ASIC/VR/power below their configured
hard ceilings. High fan duty by itself does not invalidate a profile, but a collapsed
domain, bad readback, excessive error, electrical fault, or hard safety violation does.

An attributed crash preserves the lifetime audit record but resets that profile's
selection-facing performance samples, modeled-weather envelope, clean-window count,
continuous soak, and restart/recovery credit. Old healthy windows can therefore never
outvote a newer regulator-off or unexpected-reset failure. A short router/API outage
pauses evidence without adding unobserved runtime and preserves the continuous streak
only when firmware uptime did not reset, the exact profile persisted, and the gap
remains within the configured bound. It is never credited as a Bitaxe reboot.

Automatic planned restart testing is off by default because it intentionally
interrupts mining. When explicitly enabled, it only runs in Active mode after the
optimizer is holding an already soak-qualified exact point, recovery/commission gates
are clear, and no setting write is awaiting verification. A restart API
acknowledgement is not success: firmware uptime must reset, the same requested
frequency/VCORE must return, and every post-restart window must remain eligible for the
configured soak. The ordinary **Restart Miner** action is also recognized as a planned
test when the tuning controller is running at an accreditable profile.

After a real crash, the conservative factory/configured recovery profile remains the
only boot target. Once safe recovery, cooldown, and automatic recommissioning have
passed, the controller can choose among hardened profiles. An eligible profile

- belongs to the same MAC, firmware-capability fingerprint, and cooling profile
- differs from the exact point attributed to the crash
- is below the current adaptive recovery cap and configured voltage limit
- has fresh evidence and enough recent consecutive healthy windows
- contains the current modeled outdoor temperature inside its recorded range **after**
  the configured guardband is removed from both edges.

The [recovery planner](./QUICK_RECOVERY.md) compares routes measured on the same
miner on two or more prior boots. **Resume tuning** prefers the fastest eligible
route reaching 95% of the previous complete hour. **Restore output** prefers the
highest qualified floor. The worker checks one step at a time against the current
timing, thermal, power, voltage and recovery limits. It verifies the readback and
collects fresh evidence before proceeding. Without a matching route the normal
guarded restore remains available. Neither goal changes restart testing.

The active ledger is summarized in the dashboard and `GET /api/autotune/status`. A
single miner's durable ledger is also available, including when its worker is stopped,
from:

`GET /api/hardened-profiles/<MAC-or-device-id>`

| Setting | Default | Purpose |
|---|---:|---|
| `hardened_profiles_enabled` | `true` | Records and accredits exact per-device profiles |
| `hypertune_recovery_resume_tuning` | `true` | Resume comparisons after recovery verification. Disable to hold a restored profile. |
| `hypertune_supply_revision` | `1` | Increase the per-device override after a supply or wiring change to separate measurements. |
| `hardened_profile_min_eligible_windows` | `120` | Clean settled windows required after the latest failure |
| `hardened_profile_min_recent_eligible_windows` | `3` | Consecutive clean windows required immediately before trust/test/restore |
| `hardened_profile_soak_hours` | `24` | Required longest continuous clean run |
| `hardened_profile_required_distinct_days` | `2` | Independent UTC dates required for soak qualification |
| `hardened_profile_required_restart_tests` | `2` | Planned Bitaxe reboot-and-soak passes required |
| `hardened_profile_post_restart_soak_seconds` | `900` | Healthy time required after each planned reboot |
| `hardened_profile_restart_reconnect_timeout_seconds` | `600` | Fails a restart test when no verified firmware reboot/reconnect arrives |
| `hardened_profile_auto_restart_tests_enabled` | `false` | Allows Active to schedule tests after soak qualification |
| `hardened_profile_restart_test_interval_seconds` | `21600` | Minimum spacing between deliberate restart tests |
| `hardened_profile_max_network_gap_seconds` | `900` | Maximum non-reboot router/API outage that may preserve the soak streak |
| `hardened_profile_failure_probation_seconds` | `86400` | Clean time required after an attributed failure |
| `hardened_profile_recovery_soak_seconds` | `1800` | Sustained health required after hardened restoration |
| `hardened_profile_weather_guardband_c` | `2` | Range removed from each weather-envelope edge during selection |
| `hardened_profile_min_weather_span_c` | `10` | Modeled-temperature coverage required for `environment_hardened` |
| `hardened_profile_require_weather_match` | `true` | Fails closed when live/recorded modeled weather cannot be matched |
| `hardened_profile_max_age_days` | `90` | Maximum age of the last eligible window during selection |
| `hardened_profile_restore_enabled` | `true` | Enables post-crash selection and guarded restoration |
| `hardened_profile_restore_step_mhz` | `25` | Maximum clock step toward a selected hardened target |
| `hardened_profile_restore_voltage_step_mv` | `10` | Maximum VCORE preparation/descent step |
| `hardened_profile_restore_min_level` | `restart_qualified` | Minimum accreditation allowed as an initial recovery target |
| `hardened_profile_min_expected_yield_ratio` | `0.85` | Minimum expected work yield for hardening evidence |
| `hardened_profile_min_domain_ratio` | `0.50` | Minimum weakest-domain/median-domain ratio |

### Outdoor weather context

The garage does not need a dedicated sensor. In **Global Settings**, enter a postal or
ZIP code and two-letter country code. For a closer approximation, enter both latitude
and longitude; exact coordinates take precedence over the postal code. Leave both
coordinate fields blank to use postal geocoding. The default Open-Meteo integration
requires no API key for ordinary non-commercial use and uses its geocoding and current
forecast endpoints: [Open-Meteo geocoding documentation](https://open-meteo.com/en/docs/geocoding-api)
and [forecast/current-weather documentation](https://open-meteo.com/en/docs).

Weather is fetched by one background thread every 15 minutes by default. Network,
geocoding, or stale-data failures never block miner polling and never make an unsafe
window eligible. The Bitaxe's own ASIC, VR, input-voltage, power, fan, and fault
telemetry remains authoritative; modeled outdoor weather is contextual evidence only.
Logs contain an opaque location ID and weather values, not the configured postal code
or coordinates. Each evidence window records outdoor temperature, relative humidity,
dew point, apparent temperature, solar radiation, cloud cover, wind, weather validity,
and ASIC/VR temperature rise above outdoors. Crash records retain the weather context
needed to avoid treating cool-night probation as proof of hot-afternoon stability.

| Setting | Default | Purpose |
|---|---:|---|
| `weather_tracking_enabled` | `true` | Enables asynchronous outdoor context collection when a location is configured |
| `weather_provider` | `open_meteo` | Weather/geocoding provider |
| `weather_postal_code` | blank | Postal or ZIP code used for approximate location |
| `weather_country_code` | `US` | Two-letter country code used to disambiguate the postal code |
| `weather_latitude` | blank | Optional exact latitude; must be paired with longitude |
| `weather_longitude` | blank | Optional exact longitude; must be paired with latitude |
| `weather_poll_seconds` | `900` | Background refresh interval; minimum 300 seconds |
| `weather_max_age_seconds` | `3600` | Age after which cached weather is marked invalid |

Live phase, A-B-A role, champion statistics, challenger, environmental bucket, and the
latest decision are visible in the web dashboard and from the read-only endpoint
`GET /api/autotune/status`. The same view reports structured-logger queue depth,
dropped records, write failures, and the latest successful write time.

### Structured evidence and incident logs

Every tuner run gets a pseudonymous session ID and four related evidence streams
under `logs/structured/`:

- `sessions/session-<id>.json` — atomic run manifest with mode, sanitized policy,
  start/end times, Git revision when available, final operating point, stop reason,
  controller state, and logger health.
- `events/hypertune-events-<miner-key>-<session>-partNNN.jsonl` — ordered,
  replay-oriented events for preflight, windows, decisions, trials, phase changes,
  setting requests/acknowledgements/readbacks, recovery, incidents, and shutdown.
- `samples/telemetry-samples-...jsonl` — safe per-poll telemetry in observe and
  commission modes, and optionally in active mode.
- `incidents/incident-<id>.json` — the rolling pre-incident telemetry buffer plus
  sanitized context, written when a crash, API outage, safety derate, or control-loop
  exception occurs.

The writer uses a bounded queue and background thread. Rotation and retention are
bounded to the structured-log subdirectories. Disk-full, permission, serialization,
and queue-overflow failures are counted and shown in status; they cannot throw into
the miner control/recovery loop. Sensitive-looking fields (pool, stratum, wallet,
username, Wi-Fi, password, token, and secret keys) are redacted. The older metrics
CSV remains available and is migrated in place with UTC/session/window/trial/mode
columns, but its write path is now advisory too.
Its window rows use the same background queue, including one-time legacy-header
migration, so a slow disk is not part of the normal control-loop latency.

Every settings PATCH is journaled as three distinct facts: request, HTTP
acknowledgement/failure, and later `/api/system/info` readback verification. This
avoids treating a successful HTTP response as proof that the firmware actually
adopted the requested point.

Audit a completed session (quote the wildcard in PowerShell so the script receives
it) with:

```powershell
python replay_logs.py "logs/structured/events/hypertune-events-<miner-key>-<session>-part*.jsonl"
```

The report verifies schema fields, unique event IDs, contiguous ordering, session
consistency, resolved setting requests, completed trials, and phase transitions. It
performs no network or miner operations.

Important optimizer settings are available in **Global Settings**:

| Setting | Default | Purpose |
|---|---:|---|
| `refresh_interval` | `180` | Seconds of telemetry per evidence window; existing configs retain their value |
| `autotune_settle_time` | `30` | Samples excluded after each setting change |
| `hypertune_enabled` | `true` | Enables the reversible optimizer beneath the recovery governor |
| `hypertune_mode` | `observe` | Legacy migration default; each miner's explicit `mode` controls new sessions |
| `hypertune_efficiency_enabled` | `true` | Runs efficiency descent after maximum-TH qualification |
| `hypertune_sustained_search_enabled` | `false` | Enables staged Gamma clock comparisons and periodic rechecks at steady temperature |
| `hypertune_cooling_profile` | `default` | Labels the installed cooling/environment context |
| `hypertune_coarse_frequency_step_mhz` | `25` | Initial frequency search step |
| `frequency_step` | `5` | Minimum fine-search and safety adjustment step |
| `hypertune_voltage_step_mv` | `5` | Small diagnosed voltage-probe/descent step |
| `hypertune_max_voltage_climb_mv` | `0` | Cap on how far a voltage climb may rise above its bridge origin before rolling back without a frequency gain (`0` = bounded only by `max_volt` and the safety gates) |
| `hypertune_challenger_confirmations` | `2` | Independent A-B-A wins required to promote a challenger |
| `hypertune_qualification_windows` | `3` | Stable windows required to persist a final profile |
| `hypertune_noise_floor_pct` | `0.5` | Minimum material hashrate difference before a trial can win |
| `hypertune_efficiency_hashrate_tolerance_pct` | `0.0` | Explicit maximum-TH trade allowed during efficiency descent |
| `hypertune_error_warning_pct` | `0.05` | Leading error-rate increase used in trial diagnosis |
| `hypertune_temperature_guardband_c` | `2.0` | ASIC headroom reserved before exploration |
| `hypertune_vr_temperature_guardband_c` | `2.0` | Regulator headroom reserved before exploration |
| `hypertune_max_temperature_slope_c_per_min` | `0.25` | ASIC trend limit within 2 °C of its ceiling. Values below 0.25 tighten all bands. |
| `hypertune_max_vr_temperature_slope_c_per_min` | `0.25` | VR trend limit within 2 °C of its ceiling. Values below 0.25 tighten all bands. |
| `hypertune_structured_logging_enabled` | `true` | Enables session/event/sample/incident evidence |
| `headless_autostart_autotune` | `false` | Starts enabled miner workers when the headless controller launches; intended for explicitly configured unattended deployments |
| `hypertune_capture_active_samples` | `false` | Persist every 5-second poll in active mode; the incident ring is always maintained |
| `hypertune_event_queue_size` | `5000` | Bounded asynchronous logging queue |
| `hypertune_log_rotate_mb` | `25.0` | Approximate JSONL part size before rotation |
| `hypertune_log_retention_days` | `30` | Retention for structured log files |
| `hypertune_incident_buffer_seconds` | `1200` | Pre-incident rolling sample history |
| `hypertune_setting_verify_timeout_seconds` | `30` | Time allowed for settings readback confirmation |
| `hypertune_commission_baseline_windows` | `2` | Qualified origin windows before the first commission step |
| `hypertune_commission_frequency_step_mhz` | `5` | Fixed reversible commission probe; upward only when attached at the floor |
| `hypertune_commission_confirmations` | `2` | Reversible A-B-A trials required before an anchor can pass |
| `hypertune_commission_max_duration_seconds` | `7200` | Hard commissioning time bound |
| `hypertune_require_commission_for_active` | `true` | Blocks all Active writes without a valid passed receipt |
| `hypertune_auto_recommission_after_crash` | `true` | Lets Active automatically restore authorization with a bounded safe Commission check after a matching verified crash |
| `hypertune_auto_recommission_retry_seconds` | `1800` | Initial delay before retrying an unsuccessful automatic requalification |
| `hypertune_auto_recommission_max_retry_seconds` | `21600` | Maximum exponential backoff between automatic requalification retries |
| `hypertune_commission_receipt_max_age_hours` | `168` | Maximum age of a receipt before recommissioning is required |
| `hypertune_bridge_frequency_step_mhz` | `5` | Maximum step while bridging from the commissioned anchor toward `min_freq` |

The manual **Apply Best Settings** action remains available for historical CSV data.
It aggregates repeated visits to a requested operating point, uses robust hash/error
and efficiency statistics, and ignores one-off lucky profiles when repeatedly measured
profiles are available. Its goal selector does not change the live maximum-then-
efficiency state machine.

Where regulator current is supported, Apply Best requires at least two separate,
non-overlapping qualifying windows in the last 24 hours. A higher configured
confirmation count wins. The MAC, firmware, cooling profile, fan policy, current
limits and qualification criteria must match. Older CSV rows lacking this
evidence remain available for analysis. Pending recovery, an active timing
trial, cooldowns and learned floors can block a saved point. An increase is
limited to one axis and no more than the current-dependent clock step or 5 mV.
Use Active for a larger ramp. Two healthy readbacks must confirm the requested
settings and sensor response before saving startup settings. A failed increase
can be reversed only if it is still the current request. Readback verifies
that reversal too.

### Maintenance and tuning history

On the performance dashboard, **Hold for maintenance** requests a pause in new
comparisons on one Active worker. Let the current trial return to its baseline.
Check the measured settings, pending readback, safety status and resume checkpoint
before planned maintenance. A hold is local to the worker. It does not restart a
device, change its saved mode or suppress protection. Use **Resume comparisons**
to release it. The API accepts a Boolean `enabled` in a JSON object at
`PATCH /api/autotune/maintenance/<device_id>`.

**Prepare for update** also allows the selected worker to park at a proven
setting. It can reduce clock or voltage by up to 5 MHz or 5 mV per verified
step. If the present current, power or error rate is too high for a replacement
worker to reconnect, it first steps the clock down until they are low enough. It then
waits for a saved checkpoint and two fresh reconnect checks. Readiness
expires after 12 seconds without renewal. Use **Resume comparisons** to cancel.
The controller can still reduce load or stop mining for protection.

After the update, or after a cancelled one, a Gamma 601 worker returns to the
faster setting it left. It moves one verified step at a time, after two full
windows with room for that load, and needs no new comparison. A miner restart,
a protective event, changed limits or six hours end this. The ordinary search
then decides. A cooling warning alone only delays it, until three full windows
at most 10 MHz and 10 mV lower stay at least 6 C below the ASIC limit and 10 C
below the regulator limit.

The dashboard shows Bronze, Silver, Gold and Platinum for each miner's exact
settings. Bronze starts at 30 continuous eligible minutes. Silver and Gold add
verified restarts for a guarded climb after an operator restart. Platinum
reserves the measured shortcut after faults for fully qualified settings.
See [qualification and controller updates](QUICK_RECOVERY.md#qualification-tiers)
for all thresholds, release checks and the limitations on shared controllers.

The dashboard separates settling from stable work and distinguishes API outages
from gaps between online polls. Matched comparisons use complete disjoint UTC
hours with mean ASIC temperatures within 5 °C and mean regulator temperatures
within 7 °C. An individual decision's following hour can overlap other decisions.
The matching AxeOS sample, when available, includes the sample time.

For offline analysis, [replay_tuning.py](./replay_tuning.py) reads a chronological
single-miner JSONL trace of controller windows. Use `--hours` for matching saved
dashboard reports and `--history` for a closed SQLite snapshot from the same
miner. It separates later voltage qualifications from confirmed clock promotions.
A missing window leaves the outcome unknown. Estimates of another attempt use
the measured duration and rate, and carry no qualification credit.

-----

## Disclaimer

**WARNING:** This tool modifies hardware settings and may stress-test your Bitaxe. Although safeguards are in place, running the miner outside its standard operating parameters can pose risks. Use this script at your own risk. The authors are not responsible for any damage to your hardware.

-----

## Project lineage and credits

This is a substantially extended fork of the original
[Hurllz/bitaxe-temp-monitor](https://github.com/Hurllz/bitaxe-temp-monitor)
project, created by **Hurllz** in 2025 and released under the MIT License. The
original project established the temperature-monitoring and Bitaxe auto-tuning
foundation on which this work is built.

The repository history also contains important foundational contributions from:

- **Kent (`Hurllz`)** — early tuning behavior, packaging, documentation, and project
  maintenance.
- **Dean Collier** — the refactored GUI, multi-miner provisioning, configuration
  structure, and substantial early tuning work.
- **Andrew Kuehne** — the web interface and original Docker deployment work.
- **0x00-debug** and **mrv777** — upstream code and configuration contributions.
- **Birdman332** — credited by the upstream project for GUI management features.
- **Trevor** — the recovery, staged commissioning, reversible hypertuning,
  environmental evidence, fleet identity, hardened-profile, and unattended-control
  enhancements in this fork.

The project also depends on the work of the
[Bitaxe community](https://github.com/bitaxeorg), especially ESP-Miner firmware and
its public device API. Copyright and license notices from the original project are
preserved in [LICENSE](LICENSE).

-----

## Contributors

- **Hurllz / Kent** — original project creator and maintainer.
- **Dean Collier** — early GUI, multi-miner, configuration, and tuning architecture.
- **Birdman332** — GUI management features credited by the upstream project.
- **Andrew Kuehne** — web interface and original Docker environment.
- **0x00-debug** and **mrv777** — upstream code and configuration contributions.
- **Trevor** — current enhanced recovery, hypertuning, environmental,
  hardening, fleet-safety, logging, and unattended-control work.

See the Git history for the complete commit-level record. Thank you to every tester,
reviewer, miner operator, ESP-Miner contributor, and Bitaxe community member whose
field evidence made the controller safer.

-----

## Contributing

Contributions, bug reports, and feature requests are welcome. Please include the
Bitaxe model, board version, ASIC, ESP-Miner firmware version, exact requested and
actual operating point, relevant safety limits, and a privacy-reviewed structured
event excerpt when reporting control-policy behavior. New hardware write support
must include a firmware capability definition and tests; unknown devices should
remain Observe-only.

-----

## Inspirational Shoutouts

The benchmark tool below is highly recommended for baselining and optimizing your miner's tuning:

1.  **WhiteyCookie**: [Bitaxe-Hashrate-Benchmark](https://github.com/WhiteyCookie/Bitaxe-Hashrate-Benchmark)
2.  **mrv777**: [Forked Bitaxe Benchmark](https://github.com/mrv777/bitaxe-hashrate-benchmark)

-----

## License

This project and its original upstream foundation are licensed under the
[MIT License](LICENSE). The original 2025 Hurllz copyright notice is preserved.
