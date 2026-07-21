# Bitaxe Temperature Monitor and Auto-Tuner

This project contains a Python-based monitoring and auto-tuning application for the Bitaxe Gamma 601 Bitcoin solo miner. This tool dynamically adjusts operating frequency and voltage to achieve optimal hash rate while preventing overheating.

## Overview

The **Bitaxe Temp Monitor & Auto-Tuner** continuously polls the Bitaxe's `/api/system/info` endpoint to monitor current temperature, hash rate, and voltage. Based on configurable parameters (target temperature, interval, voltage step, etc.), the script automatically adjusts:

  - **Frequency**: Decreases frequency if the temperature exceeds the target or increases it if the temperature is well below the target.
  - **Voltage**: If frequency adjustments alone are insufficient or at their limits, voltage is also adjusted within safe operating ranges.

The app aims to maximize the miner's hash rate while maintaining stable and safe operation.

## Features

  - **Automatic Auto-Tuning**: Continuously monitors the Bitaxe's performance and temperature.
  - **Dynamic Adjustment**: Automatically adjusts frequency and voltage in real-time based on temperature and hash rate.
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

1.  **Initialization**: Applies the initial voltage and frequency settings to the Bitaxe.
2.  **Autotuning Loop**:
      - Continuously polls the Bitaxe API.
      - Decreases frequency first when temperature, regulator temperature, power,
        error rate, domain balance, or hashrate stability deteriorates.
      - Increases frequency/voltage only while the miner has thermal, regulator,
        power, fan, and failed-profile headroom.
3.  **Dynamic Adjustment**: Applies updated settings in real-time.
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
