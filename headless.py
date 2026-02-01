import os
import sys
import threading
import webbrowser
from datetime import datetime
import re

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
)


def _normalize_mac(mac: str) -> str:
    """Normalize a MAC string for consistent matching."""
    if not mac:
        return ""
    mac = str(mac).strip()
    hex_only = re.sub(r"[^0-9A-Fa-f]", "", mac)
    if len(hex_only) == 12:
        mac = ":".join(hex_only[i:i+2] for i in range(0, 12, 2))
    return mac.upper()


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
    global log_messages
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted_message = f"[{timestamp}] [{level.upper()}] {message}"
    print(formatted_message)
    log_messages.append(formatted_message)
    if len(log_messages) > 200:
        log_messages = log_messages[-200:]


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

    # Key existing miners by MAC (preferred) or IP for legacy configs
    existing_miners_map = {(_normalize_mac(m.get('mac')) or m.get('ip')): m for m in config.get('miners', [])}

    updated_miners_list = []
    for miner_data in data:
        ip = (miner_data.get('ip') or '').strip()
        mac = _normalize_mac(miner_data.get('mac') or "")
        key = mac or ip

        if key in existing_miners_map:
            existing_miner = existing_miners_map[key]
            existing_miner['nickname'] = miner_data.get('nickname', existing_miner.get('nickname'))
            existing_miner['type'] = miner_data.get('type', existing_miner.get('type'))
            if ip:
                existing_miner['ip'] = ip
            if mac:
                existing_miner['mac'] = mac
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
    save_config(new_settings)
    log_message("Global and Autotuner settings updated.", "success")
    return jsonify({"message": "Settings updated."})




@app.route('/api/autotune/apply-best', methods=['POST'])
def apply_best_settings_api():
    """Apply best settings to all configured miners based on the current autotune goal and log files."""
    global autotune_running
    if autotune_running:
        log_message('Autotuner is currently running. Applied best settings may be overridden unless you stop autotuning.', 'warning')

    try:
        result = apply_best_settings_for_all(log_message)
        applied = result.get('applied', [])
        skipped = result.get('skipped', [])
        log_message(f'Apply-best complete: applied to {len(applied)} miner(s), skipped {len(skipped)}.', 'success')
        return jsonify(result)
    except Exception as e:
        log_message(f'Apply-best failed: {e}', 'error')
        return jsonify({'message': str(e)}), 500


@app.route('/api/autotune/start', methods=['POST'])
def start_autotuning():
    global autotune_threads, autotune_running
    if autotune_running:
        return jsonify({"message": "Autotuner is already running."}), 400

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


def run_web_server(host='0.0.0.0', port=5000):
    app.run(host=host, port=port, debug=False, use_reloader=False)


if __name__ == '__main__':
    run_web_server()
