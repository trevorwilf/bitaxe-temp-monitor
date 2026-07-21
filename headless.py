import os
import sys
import threading
import time
import webbrowser
from datetime import datetime

from flask import Flask, jsonify, render_template, request

from autotune import get_system_info, monitor_and_adjust, restart_bitaxe, apply_best_settings_for_all
from autotune import stop_autotuning as stop_autotune_logic
from config import (
    add_miner,
    detect_miners,
    get_miners,
    load_config,
    remove_miner,
    save_config,
    _normalize_mac,
)


def _find_miner_by_id(miner_id: str):
    """Miner ID can be MAC (preferred) or legacy IP."""
    cfg = load_config()
    norm = _normalize_mac(miner_id)
    for m in cfg.get("miners", []):
        if norm and _normalize_mac(m.get("mac")) == norm:
            return m
        if m.get("ip") == miner_id:
            return m
    return None


def _resolve_ip_from_id(miner_id: str) -> str:
    """Return current IP for a miner ID (MAC preferred); returns miner_id if it's already an IP."""
    m = _find_miner_by_id(miner_id)
    if m and m.get("ip"):
        return m["ip"]
    return miner_id


# --- Globals ---
app = Flask(__name__)
log_messages = []
autotune_threads = []
autotune_running = False


# --- Logging ---
def log_message(message, level="info"):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted_message = f"[{timestamp}] [{level.upper()}] {message}"
    print(formatted_message)
    log_messages.append(formatted_message)
    # Trim in place: rebinding the global would drop appends racing in from
    # other threads between the slice and the rebind.
    if len(log_messages) > 200:
        del log_messages[:len(log_messages) - 200]


# --- Routes ---
@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/logs', methods=['GET'])
def get_logs():
    return jsonify(log_messages)


@app.route('/api/miners', methods=['GET'])
def get_all_miners():
    return jsonify(get_miners())


@app.route('/api/miners', methods=['POST'])
def add_new_miner():
    data = request.json or {}
    nickname = data.get('nickname')
    ip = data.get('ip')
    if not ip:
        return jsonify({"message": "IP address is required."}), 400

    add_miner("Unknown", ip, nickname)
    log_message(f"Manually added miner {nickname or ip}", "success")
    return jsonify(get_miners())


@app.route('/api/miners/<string:miner_id>', methods=['DELETE'])
def delete_miner(miner_id):
    # Miner ID can be MAC (preferred) or legacy IP
    remove_miner(miner_id)
    log_message(f"Removed miner {miner_id}", "success")
    return jsonify({"message": "Miner removed."})


@app.route('/api/miners/save', methods=['POST'])
def save_miner_settings():
    data = (request.json or {}).get('miners', [])
    config = load_config()

    # Index existing miners by BOTH MAC and IP so a row rendered before a MAC
    # was discovered (keyed by IP) still matches its now-MAC-keyed config entry
    # instead of being replaced by a bare stub.
    existing = config.get('miners', [])
    by_mac = {_normalize_mac(m.get('mac')): m for m in existing if _normalize_mac(m.get('mac'))}
    by_ip = {m.get('ip'): m for m in existing if m.get('ip')}

    updated_miners_list = []
    for miner_data in data:
        ip = (miner_data.get('ip') or '').strip()
        mac = _normalize_mac(miner_data.get('mac') or "")

        existing_miner = by_mac.get(mac) or by_ip.get(ip)
        if existing_miner is not None:
            existing_miner['nickname'] = miner_data.get('nickname', existing_miner.get('nickname'))
            existing_miner['type'] = miner_data.get('type', existing_miner.get('type'))
            if ip:
                existing_miner['ip'] = ip
            if mac:
                existing_miner['mac'] = mac
            if existing_miner not in updated_miners_list:
                updated_miners_list.append(existing_miner)
        else:
            updated_miners_list.append({
                "nickname": miner_data.get('nickname'),
                "type": miner_data.get('type'),
                "ip": ip,
                "mac": mac,
            })

    config['miners'] = updated_miners_list
    save_config(config)
    log_message("Saved miner settings to config.json", "success")
    return jsonify({"message": "Settings saved."})


@app.route('/api/miner-info/<string:miner_id>', methods=['GET'])
def get_miner_info(miner_id):
    ip = _resolve_ip_from_id(miner_id)
    info = get_system_info(ip)
    if isinstance(info, str):
        return jsonify({"message": info}), 500
    return jsonify(info)


@app.route('/api/scan', methods=['POST'])
def scan_network():
    data = request.json or {}
    start_ip = data.get('start_ip')
    end_ip = data.get('end_ip')
    log_message(f"Network scan initiated from {start_ip} to {end_ip}", "info")

    def scan_task():
        try:
            new_miners = detect_miners(start_ip, end_ip)
            log_message(f"Scan complete. Found {len(new_miners)} new miner(s).", "success")
        except Exception as e:
            log_message(f"Scan failed: {e}", "error")

    threading.Thread(target=scan_task, daemon=True).start()
    return jsonify({"message": "Scan started in background."})


@app.route('/api/settings', methods=['GET'])
def get_settings():
    return jsonify(load_config())


@app.route('/api/settings', methods=['POST'])
def update_settings():
    new_settings = request.json or {}
    # Merge onto the current config so a partial payload can't silently drop
    # top-level keys (e.g. the whole miners list).
    config = load_config()
    config.update(new_settings)
    save_config(config)
    log_message("Global and Autotuner settings updated.", "success")
    return jsonify({"message": "Settings updated."})




@app.route('/api/autotune/apply-best', methods=['POST'])
def apply_best_settings_api():
    """Apply best settings to all configured miners based on the current autotune goal and log files."""
    if autotune_running:
        log_message('Autotuner is currently running. Applied best settings may be overridden unless you stop autotuning.', 'warning')

    # Run in the background: this loops all miners with CSV parsing and blocking
    # HTTP writes, which would otherwise stall every other request.
    def _task():
        try:
            result = apply_best_settings_for_all(log_message)
            applied = result.get('applied', [])
            skipped = result.get('skipped', [])
            log_message(f'Apply-best complete: applied to {len(applied)} miner(s), skipped {len(skipped)}.', 'success')
        except Exception as e:
            log_message(f'Apply-best failed: {e}', 'error')

    threading.Thread(target=_task, daemon=True).start()
    return jsonify({"message": "Apply-best started in background."})


@app.route('/api/autotune/start', methods=['POST'])
def start_autotuning():
    global autotune_threads, autotune_running
    # Check actual thread liveness, not just the flag: a tuner that stopped on
    # its own (e.g. failed recovery) must not block a restart.
    if autotune_running and any(t.is_alive() for t in autotune_threads):
        return jsonify({"message": "Autotuner is already running."}), 400
    autotune_running = False

    config = load_config()
    active_miners = [m for m in config.get("miners", []) if m.get("enabled")]
    if not active_miners:
        log_message("Start command received, but no miners are enabled for autotuning.", "warning")
        return jsonify({"message": "No miners enabled for autotuning."}), 404

    log_message("Starting autotuning for enabled miners...", "success")
    autotune_running = True
    autotune_threads.clear()

    for miner in active_miners:
        thread = threading.Thread(
            target=monitor_and_adjust,
            args=(
                miner.get('ip'),
                miner.get('type', 'Unknown'),
                config.get('monitor_interval', 5),
                log_message,
                miner.get("min_freq"),
                miner.get("max_freq"),
                miner.get("min_volt"),
                miner.get("max_volt"),
                miner.get("max_temp"),
                miner.get("max_watts"),
                miner.get("start_freq"),
                miner.get("start_volt"),
                miner.get("max_vr_temp"),
                miner.get("mac"),
                miner.get("nickname"),
            )
        )
        thread.daemon = True
        thread.start()
        autotune_threads.append(thread)

    return jsonify({"message": "Autotuning started."})


@app.route('/api/autotune/stop', methods=['POST'])
def stop_autotuning():
    global autotune_running
    log_message("Stopping autotuning...", "warning")
    stop_autotune_logic()
    autotune_running = False
    autotune_threads.clear()
    return jsonify({"message": "Autotuning stopped."})


@app.route('/api/restart-miner/<string:miner_id>', methods=['POST'])
def restart_miner_api(miner_id):
    ip = _resolve_ip_from_id(miner_id)
    log_message(f"Restarting miner at {ip} (id={miner_id})...", "warning")
    msg = restart_bitaxe(ip)
    log_message(msg, "info")
    return jsonify({"message": msg})


@app.route('/api/open-web-ui/<string:miner_id>', methods=['GET'])
def open_web_ui(miner_id):
    ip = _resolve_ip_from_id(miner_id)
    url = f"http://{ip}"
    log_message(f"Opening web UI for miner at {url} (id={miner_id})", "info")
    webbrowser.open(url)
    return jsonify({"message": f"Attempted to open {url} in browser."})


_daily_reset_thread_started = False


def start_daily_reset_watcher():
    """Restart all miners daily at the configured time (headless mode).

    The GUI has its own watcher; call this only when running without the GUI.
    """
    global _daily_reset_thread_started
    if _daily_reset_thread_started:
        return
    _daily_reset_thread_started = True

    def _watcher():
        while True:
            cfg = load_config()
            if cfg.get("daily_reset_enabled", False):
                now = datetime.now().strftime("%H:%M")
                if now == cfg.get("daily_reset_time", "03:00"):
                    log_message("Daily reset triggered. Restarting all miners...", "warning")
                    for miner in get_miners():
                        ip = miner.get("ip")
                        if ip:
                            log_message(restart_bitaxe(ip), "warning")
                    time.sleep(60)  # Prevent multiple resets in one minute
            time.sleep(10)

    threading.Thread(target=_watcher, daemon=True).start()


def run_web_server(host='0.0.0.0', port=5050):
    app.run(host=host, port=port, debug=False, use_reloader=False)


if __name__ == '__main__':
    start_daily_reset_watcher()
    run_web_server()
