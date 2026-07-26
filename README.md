# Bitaxe Temperature Monitor and Auto-Tuner

This project contains a Python-based monitoring and auto-tuning application for
Bitaxe miners, with the tuning policy developed and exercised most heavily on the
Bitaxe Gamma 601. It dynamically adjusts operating frequency and voltage to achieve
optimal hash rate while preventing overheating. A firmware capability registry
prevents that Gamma-specific control experience from being assumed safe for an
unrecognized board.

## Overview

The **Bitaxe Temp Monitor & Auto-Tuner** continuously polls the Bitaxe's
`/api/system/info` endpoint and uses independent recovery and optimization state
machines. Recovery reacts quickly to faults and always has authority over tuning.
When telemetry is healthy, the optimizer runs reversible, noise-aware trials to find
the local maximum hashrate, qualifies that result, and then reduces energy use without
giving up statistically meaningful throughput.

The live optimizer changes one experimental dimension at a time (except when an
explicitly enabled safe-pairing tier requires a coupled frequency/voltage request),
respects the configured frequency, voltage, power, ASIC-temperature, and
voltage-regulator-temperature limits, and checks the actual PLL/VCORE reported by
firmware rather than assuming every requested setting was applied.

## Features

  - **Noise-aware Hypertuning**: Uses reversible A-B-A trials, repeated confirmation,
    robust statistics, and coarse-to-fine frequency search.
  - **Maximum TH/s, Then Efficiency**: Qualifies the local throughput maximum first,
    then lowers voltage/frequency while enforcing an anchored hashrate floor.
  - **Leading Indicators**: Uses error-rate/yield changes, temperature and VR-temperature
    slopes, input voltage, fan reserve, power reserve, and ASIC-domain imbalance.
  - **Dual-Mode Operation**: Run as a desktop GUI or a headless web server.
  - **Per-Device Fleet State**: MAC-only identities, independent modes, policy
    overrides, recovery history, tuning evidence, and commission authorization.
  - **Firmware Capability Gate**: Observes unknown hardware read-only and fails
    closed before Commission/Active writes on unsupported board/firmware combinations.
  - **Docker Support**: Includes `Dockerfile` and `docker-compose.yaml` for easy deployment.
  - **Graceful Shutdown**: Listens for interrupt signals (Ctrl+C) and exits safely.
  - **Customizable Parameters**: Easily modify settings such as target temperature, sample interval, and safe operating limits.
  - **Cross-Platform Support**: Works on **Windows**, **Linux**, **macOS**, and **Raspberry Pi**.

## Requirements

  - **Python 3.10+**
  - All required Python modules are listed in `requirements.txt`. Key dependencies include:
      - `requests`
      - `Flask`
      - `gunicorn`
      - `tkinter`
          - Pre-installed on Windows
          - May require manual installation on Linux/macOS

-----

## Installation

### 🪟 Windows

1.  Open Command Prompt as Administrator.

2.  Clone the repository:

    ```bash
    git clone https://github.com/andewkuehne/bitaxe-temp-monitor.git
    cd bitaxe-temp-monitor
    ```

3.  Install dependencies:

    ```bash
    pip install -r requirements.txt
    ```

-----

### 🍎 macOS

1.  Open a terminal window.

2.  Install Homebrew (if not already installed):

    ```bash
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    ```

3.  Install Python 3 and Tkinter:

    ```bash
    brew install python
    brew install tcl-tk
    ```

4.  Add this to your shell profile (`~/.zshrc`, `~/.bash_profile`, or `~/.bashrc`):

    ```bash
    export PATH="/opt/homebrew/opt/python/libexec/bin:$PATH"
    export LDFLAGS="-L/opt/homebrew/opt/tcl-tk/lib"
    export CPPFLAGS="-I/opt/homebrew/opt/tcl-tk/include"
    export PKG_CONFIG_PATH="/opt/homebrew/opt/tcl-tk/lib/pkgconfig"
    ```

5.  Apply changes:

    ```bash
    source ~/.zshrc   # or ~/.bash_profile
    ```

6.  Clone the project:

    ```bash
    git clone https://github.com/andewkuehne/bitaxe-temp-monitor.git
    cd bitaxe-temp-monitor
    ```

7.  Install dependencies:

    ```bash
    pip3 install -r requirements.txt
    ```

-----

### 🐧 Linux

1.  Open a terminal window.

2.  Clone the repository:

    ```bash
    git clone https://github.com/andewkuehne/bitaxe-temp-monitor.git
    cd bitaxe-temp-monitor
    ```

3.  Install dependencies:

    ```bash
    sudo apt-get install python3-tk
    pip3 install -r requirements.txt
    ```

-----

### 🍓 Raspberry Pi (RPi 5)

1.  Open a terminal window.

2.  Clone the repository:

    ```bash
    git clone https://github.com/andewkuehne/bitaxe-temp-monitor.git
    cd bitaxe-temp-monitor
    ```

3.  Install dependencies:

    ```bash
    sudo apt update
    sudo apt install -y python3 python3-pip python3-tk
    pip3 install --upgrade pip
    pip3 install -r requirements.txt
    ```

-----

## Usage

The application can be run in two different modes.

### 1\. Desktop GUI (Default)

To launch the desktop application, run the script without arguments:

```bash
python3 main.py
```

The desktop process also starts the web interface on port `5050`.

### 2\. Headless Web Server

To launch only the web interface:

```bash
python3 main.py headless
```

Once running, access the interface at `http://localhost:5050` or
`http://<your_server_ip>:5050` from another machine on the same trusted network.

> **Security note:** The web interface can change miner voltage/frequency and
> restart devices. It does not provide user authentication, so do not expose it
> directly to the public internet. Restrict access with a host firewall, VPN, or
> authenticated reverse proxy.

#### Unattended Windows headless deployment

Headless mode can restore its enabled tuning workers after the controller process
restarts. Set the following explicit deployment option:

```json
"headless_autostart_autotune": true
```

Then install the current-user scheduled task from PowerShell:

```powershell
.\scripts\install-windows-task.ps1
```

The task starts at user logon, runs from the repository directory, prevents
duplicate task instances, and has no execution-time limit. `run-headless.ps1`
remains alive as a watchdog and restarts the controller one minute after an
unexpected exit. It checks the local health endpoint before launch, so it waits
without duplicating an already-running manual controller and takes over only if
that controller later disappears. The headless supervisor checks every five
minutes and relaunches enabled miner workers if they unexpectedly end; normal
Bitaxe crash recovery continues inside the existing worker.

An additional one-minute scheduled trigger is the outer watchdog. Windows does
not apply `RestartOnFailure` when a task is classified as externally stopped, so
the repeating trigger relaunches a missing watchdog. While the task is healthy,
`IgnoreNew` makes those trigger ticks no-ops and no duplicate process is created.

The scheduled task only starts the controller and does not weaken any tuning
authorization. Active mode still requires its device-specific Commission receipt,
capability checks, recovery gates, and setting verification.

-----

## Deployment with Docker (Recommended for Servers)

Using Docker is the best way to run the web server for a stable, long-running deployment.

### Prerequisites

  - You are on a Linux server with **Docker** and **Docker Compose** installed.

### Steps

1.  **Navigate to the project directory:**
    ```bash
    cd bitaxe-temp-monitor
    ```
2.  **Launch the container:**
    Run the application in detached mode (`-d`) to have it run in the background.
    ```bash
    docker compose up -d
    ```
3.  **Access the Web Interface:**
    Navigate to `http://<your_server_ip>:5000` in your web browser.

### Managing the Docker Container

  - **View Logs:** `docker compose logs -f`
  - **Stop the App:** `docker compose down`
  - **Update the App:** After a `git pull`, rebuild and restart with `docker compose up -d --build`.

-----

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
   frequency, acceptable input voltage, working fan RPM, and at least 50% of the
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
| `recovery_regulator_alternate_voltage_delta_mv` | `25` | Minimum alternate voltage delta when retrying near a regulator-collapse point |
| `recovery_zero_hash_quarantine_seconds` | `3600` | Local constraint lifetime for confirmed zero-hash failures |
| `recovery_unexpected_reset_quarantine_seconds` | `21600` | Constraint lifetime for resets and API-outage resets |
| `recovery_recurrence_window_seconds` | `86400` | Window used to recognize a repeated related failure |
| `recovery_escalation_containment_seconds` | `21600` | Containment after a repeated related failure |
| `recovery_environment_cooler_margin_c` | `5.0` | Outdoor-temperature difference that doubles required probation evidence |

Adaptive recovery treats the original fixed frequency cap as containment, not a
permanent diagnosis. After cooldown, complete windows at the current boundary must
pass every ordinary optimizer preflight gate before the cap is released in small
steps. A regulator-off collapse also quarantines the failed frequency/voltage pairing:
when that frequency is eventually retried, the candidate must use the configured
alternate-voltage delta. Confirmed zero hash gets a shorter localized constraint;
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
normal operation.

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
   reserve, a healthy fan tachometer, the configured VCORE ceiling, and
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

The diagnosis is bounded. It stops at the miner's configured voltage ceiling or after
the configured maximum boost/no-improvement allowance. An unsafe or ineffective probe
rolls VCORE back, reduces frequency, and places the failed exact frequency/voltage
pair on cooldown. A material outdoor or ASIC-temperature change can permit a later
retry because thermal environment changes silicon timing margin. Ordinary frequency
candidates are checked against both learned floors and exact-pair cooldowns before
any device write.

This prevents the former 895/1,175 → 900/1,175 loop in which 895 MHz could be called
“recovered” solely because errors were near zero even though one ASIC domain had
collapsed. Domain productivity, error rate, hashrate yield, actual VCORE response, and
the independent safety envelope now have to agree.

Timing-margin evidence is stored atomically in
`logs/timing-margin-state-<miner>.json`. Complete domain averages, p10 values,
near-zero fractions, min/max and min/median ratios, collapsed-domain indexes, phase,
decisions, voltage-safety gates, and learned floors are also exposed through the
structured journal, legacy metrics CSV, and `GET /api/autotune/status`.

Important settings are available in both Global Settings UIs:

| Setting | Default | Purpose |
|---|---:|---|
| `hypertune_timing_margin_enabled` | `true` | Enables the Active-mode timing-margin controller |
| `hypertune_timing_voltage_step_mv` | `5` | VCORE change for one same-frequency diagnostic step |
| `hypertune_timing_max_voltage_boost_mv` | `25` | Maximum bounded boost above the failed baseline |
| `hypertune_timing_max_no_improvement_steps` | `2` | Non-improving steps allowed before rollback/derate |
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
| `hypertune_timing_max_power_fraction` | `0.95` | Power-limit fraction allowed before adding VCORE |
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

Failed exact pairs use environment-conditioned hysteresis. Repeated failures extend
their cooldown up to the configured maximum; a material ASIC or modeled-outdoor
temperature change releases stale frontier evidence so a genuinely different
thermal condition can be explored. The persisted timing-margin state includes the
blocked pair, reachable champion, failure count, environment, and firmware
fingerprint, so a controller restart does not lose the handoff.

On upgrade to the settling-aware rejection policy, cooldown/frontier counts created
by the former immediate-slope rule are marked superseded and released. Their reason
remains in the state file for audit, and conservative learned voltage floors remain
available, but a historical false transient cannot harden a lower maximum under the
new policy.

VCORE tests now distinguish thermal settling from steady-state qualification.
During the settling windows, hard gates remain immediate: ASIC/VR temperature
limits and guardbands, power, input voltage, firmware fault/pause state, fan
tachometer, VCORE ceiling, and readback integrity can all abort a trial. Only the
ordinary near-zero steady-state slope gate is relaxed, and separate runaway-slope
limits still apply. Once settled, a multi-window temperature regression and the
domain/error/hash-yield comparison must pass. A successful candidate then follows
an A-B-A sequence:

1. **A:** record the original frequency/VCORE behavior;
2. **B:** apply the bounded VCORE increase and require settled improvement;
3. **A:** return to the original VCORE and require at least one original
   timing-margin symptom to reappear; otherwise classify the result as
   inconclusive drift;
4. **B:** restore the candidate and reproduce the healthy response before learning
   a durable voltage floor.

After the maximum TH/s frontier is confirmed, the controller parks the exact point
in `maximum_soak`. It continues recording normal evidence and, when enabled, runs
the hardened-profile restart tests. Efficiency descent does not begin until the
point is soak-qualified and (by default) restart-qualified. A controller process
restart resumes this parked state from the MAC-bound hardening registry rather than
rediscovering the same maximum. With the supplied 24-hour/two-day and two-restart
policy, efficiency optimization is intentionally delayed; hard safety and crash
recovery remain active throughout.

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
| `hypertune_timing_settling_max_vr_temperature_slope_c_per_min` | `1.0` | Immediate VR runaway limit during settling |
| `hypertune_timing_thermal_regression_windows` | `4` | Settled samples retained for the thermal trend gate |
| `hypertune_timing_aba_verification_enabled` | `true` | Requires the complete A-B-A-B voltage response before learning a floor |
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
| `hypertune_cooling_pressure_max_temperature_slope_c_per_min` | `0.05` | Maximum ASIC temperature trend under pressure |
| `hypertune_cooling_pressure_max_vr_temperature_slope_c_per_min` | `0.05` | Maximum regulator temperature trend under pressure |
| `hypertune_cooling_pressure_max_power_fraction` | `0.95` | Upward-exploration ceiling under pressure; 41.8 W with a 44 W hard limit |
| `hypertune_cooling_pressure_min_fan_rpm` | `500` | Tachometer floor proving the high fan command produces rotation |

### Fleet identity, per-device policy, and firmware capabilities

Every enabled miner must have a valid MAC address. The application derives an
immutable `device_id` in the form `mac:1cdbd455a8dc`; it is never generated from a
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

For example:

```json
{
  "device_id": "mac:1cdbd455a8dc",
  "mac": "1C:DB:D4:55:A8:DC",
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
3. Return to and remeasure the champion (A).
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
and tightens ASIC, VR, slope, power, and fan-tach gates. High duty alone therefore
does not strand a healthy, thermally flat miner, while direct evidence of inadequate
cooling still blocks the experiment.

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
passed, the controller may choose the highest-throughput hardened profile that:

- belongs to the same MAC, firmware-capability fingerprint, and cooling profile;
- is not the exact point attributed to the crash;
- is below the current adaptive recovery cap and configured voltage limit;
- has fresh evidence and enough recent consecutive healthy windows; and
- contains the current modeled outdoor temperature inside its recorded range **after**
  the configured guardband is removed from both edges.

Restoration never jumps directly from the recovery floor. It prepares VCORE in bounded
steps before increasing clock, approaches the target in configured clock steps, and
still passes every timing-margin, thermal, power, input-voltage, capability, and
adaptive recovery authorization gate. Failure at any stage leaves the ordinary safe
recovery/optimizer path authoritative.

The active ledger is summarized in the dashboard and `GET /api/autotune/status`. A
single miner's durable ledger is also available, including when its worker is stopped,
from:

`GET /api/hardened-profiles/<MAC-or-device-id>`

| Setting | Default | Purpose |
|---|---:|---|
| `hardened_profiles_enabled` | `true` | Records and accredits exact per-device profiles |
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
| `hypertune_cooling_profile` | `default` | Labels the installed cooling/environment context |
| `hypertune_coarse_frequency_step_mhz` | `25` | Initial frequency search step |
| `frequency_step` | `5` | Minimum fine-search and safety adjustment step |
| `hypertune_voltage_step_mv` | `5` | Small diagnosed voltage-probe/descent step |
| `hypertune_challenger_confirmations` | `2` | Independent A-B-A wins required to promote a challenger |
| `hypertune_qualification_windows` | `3` | Stable windows required to persist a final profile |
| `hypertune_noise_floor_pct` | `0.5` | Minimum material hashrate difference before a trial can win |
| `hypertune_efficiency_hashrate_tolerance_pct` | `0.0` | Explicit maximum-TH trade allowed during efficiency descent |
| `hypertune_error_warning_pct` | `0.05` | Leading error-rate increase used in trial diagnosis |
| `hypertune_temperature_guardband_c` | `2.0` | ASIC headroom reserved before exploration |
| `hypertune_vr_temperature_guardband_c` | `2.0` | Regulator headroom reserved before exploration |
| `hypertune_max_temperature_slope_c_per_min` | `0.25` | Maximum rising ASIC-temperature trend allowed |
| `hypertune_max_vr_temperature_slope_c_per_min` | `0.25` | Maximum rising VR-temperature trend allowed |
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

-----

## Disclaimer

**WARNING:** This tool modifies hardware settings and may stress-test your Bitaxe. Although safeguards are in place, running the miner outside its standard operating parameters can pose risks. Use this script at your own risk. The authors are not responsible for any damage to your hardware.

-----

## Contributors

  - **Birdman332** (Reddit): Created GUI management features.
  - **AndrewKuehne** (GitHub): Create the web interface and docker environment.

-----

## Contributing

Contributions, bug reports, and feature requests are welcome\! Feel free to open an issue or submit a pull request.

-----

## Inspirational Shoutouts

The benchmark tool below is highly recommended for baselining and optimizing your miner's tuning:

1.  **WhiteyCookie**: [Bitaxe-Hashrate-Benchmark](https://github.com/WhiteyCookie/Bitaxe-Hashrate-Benchmark)
2.  **mrv777**: [Forked Bitaxe Benchmark](https://github.com/mrv777/bitaxe-hashrate-benchmark)

-----

## License

This project is licensed under the [MIT License](LICENSE).
