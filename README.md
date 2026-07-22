# Bitaxe Temperature Monitor and Auto-Tuner

This project contains a Python-based monitoring and auto-tuning application for the Bitaxe Gamma 601 Bitcoin solo miner. This tool dynamically adjusts operating frequency and voltage to achieve optimal hash rate while preventing overheating.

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

1. Start a new tuning session at the firmware-default recovery pair, require a
   two-minute healthy soak, and then ramp toward the configured tuning range under
   the normal safety gates. This avoids immediately reapplying a winter-aggressive
   start profile on a warmer day. It can be disabled with
   `recovery_safe_start_enabled`.
2. Classify a fault and append a privacy-limited telemetry snapshot to a per-miner
   JSONL event log under `logs/`.
3. Quarantine the failed frequency/voltage pair and lower the run's maximum frequency
   by 50 MHz.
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

Manual and scheduled restarts are marked as planned and do not consume the crash
budget. A scheduled daily restart is skipped when autotuning or saved-profile
application is active, so it cannot interrupt an in-progress tuning transition.
Fan-stall and manually paused-mining states do not trigger a restart loop.

Recovery state is stored as `logs/recovery-state-<miner>.json`; an append-only audit
trail is stored as `logs/recovery-events-<miner>.jsonl`. Recovery event payloads omit
MAC/IP, Wi-Fi, and pool credential fields, although the per-miner filename may be
derived from a MAC address. The existing metrics CSV also contains the miner identity
fields needed by the application's profile history, so protect the entire `logs/`
directory accordingly.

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

The legacy repeated-flatline/history recovery remains available only when
`crash_recovery_enabled` is disabled. It is superseded by the fault-aware path during
normal operation.

### Noise-aware hypertuning

The hypertuner is deliberately a local, reversible optimizer rather than a march
toward a requested number. A configured per-miner `target_hashrate` is an optional
**hashrate cap**: reaching it can stop the climb, but failing to reach it does not make
the optimizer keep adding clock or voltage after adjacent trials stop improving
throughput. Firmware tier targets and computed expected hashrate are diagnostics only.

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
input-voltage reserve, and a fan below 100%. A saturated fan does **not** prevent
frequency-only exploration, but it blocks voltage increases because there is no
remaining cooling actuator.

After the maximum profile passes its qualification windows, the optimizer anchors a
hashrate floor to that measured maximum. It then tests lower voltage first and lower
frequency second. It promotes an efficiency challenger only when it remains above the
hashrate floor, avoids a material error regression, and improves measured J/TH. This
means efficiency is optimized without silently redefining success around a much slower
profile. Set `hypertune_efficiency_hashrate_tolerance_pct` above zero only when a small,
explicit throughput trade is acceptable.

Qualified profiles are stored by baseline-temperature environment bucket in
`logs/hypertune-state-<miner>.json`, alongside a user-defined cooling-profile label,
firmware, board, and ASIC context. These files are advisory: missing, corrupt, or
unwritable tuning history cannot interrupt live mining, safety, or recovery. A warmer
baseline naturally creates a different bucket instead of blindly reusing a winter
champion. The full design and research notes are in
[HYPERTUNING_REVIEW.md](HYPERTUNING_REVIEW.md).

Live phase, A-B-A role, champion statistics, challenger, environmental bucket, and the
latest decision are visible in the web dashboard and from the read-only endpoint
`GET /api/autotune/status`.

Important optimizer settings are available in **Global Settings**:

| Setting | Default | Purpose |
|---|---:|---|
| `refresh_interval` | `180` | Seconds of telemetry per evidence window; existing configs retain their value |
| `autotune_settle_time` | `30` | Samples excluded after each setting change |
| `hypertune_enabled` | `true` | Enables the reversible optimizer beneath the recovery governor |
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
