import json
import os
import requests
import ipaddress
import re
import threading

CONFIG_FILE = "config.json"

# Default per-miner max average error percentage before error-recovery kicks in.
DEFAULT_MAX_ERROR_PCT = 1.25

# Serializes all reads/writes of config.json across threads (autotune loops,
# Flask request handlers, and the GUI all touch the same file).
_config_lock = threading.RLock()
_last_good_config = None


def _derive_type_from_info(miner_info: dict) -> str:
    """Derive a stable, human-friendly miner type string from /api/system/info.

    Bitaxe firmware versions vary in what they expose. We prefer a real model field if
    present; otherwise we synthesize a useful identifier:
        {hostname}-{ASICModel}-{boardVersion}
    """
    if not isinstance(miner_info, dict):
        return "Unknown"

    # Some firmwares expose a direct model.
    model = miner_info.get("model") or miner_info.get("Model")
    if model and str(model).strip() and str(model).strip().lower() != "unknown":
        return str(model).strip()

    hostname = (miner_info.get("hostname") or miner_info.get("host") or "bitaxe")
    asic_model = (miner_info.get("ASICModel") or miner_info.get("asicModel") or "UnknownASIC")
    board_version = (miner_info.get("boardVersion") or miner_info.get("board") or "UnknownBoard")

    return f"{hostname}-{asic_model}-{board_version}"


def _normalize_mac(mac: str) -> str:
    """Return normalized MAC for matching (uppercase, colon-delimited if possible)."""
    if not mac:
        return ""
    mac = str(mac).strip()
    # Accept formats like 1C:DB:D4:..., 1C-DB-D4-..., or 1CDBD4...
    hex_only = re.sub(r"[^0-9A-Fa-f]", "", mac)
    if len(hex_only) == 12:
        mac = ":".join(hex_only[i:i+2] for i in range(0, 12, 2))
    return mac.upper()


def _find_miner_index(config: dict, miner_id: str):
    """Find miner index by MAC (preferred) or IP (fallback for legacy configs)."""
    if not config:
        return None
    miner_id = (miner_id or "").strip()
    if not miner_id:
        return None
    norm = _normalize_mac(miner_id)

    miners = config.get("miners", [])
    for i, m in enumerate(miners):
        if _normalize_mac(m.get("mac")) == norm and norm:
            return i
    # Legacy fallback: match by IP
    for i, m in enumerate(miners):
        if str(m.get("ip", "")) == miner_id:
            return i
    return None

def detect_miners(start_ip, end_ip):
    """Scan a user-defined IP range and detect Bitaxe miners.

    Miners are de-duplicated and tracked by MAC address (stable) rather than IP (which
    may change).
    """

    # Convert IPs to IPv4 objects
    try:
        start_ip = ipaddress.IPv4Address(start_ip)
        end_ip = ipaddress.IPv4Address(end_ip)
    except ipaddress.AddressValueError:
        print("Error: Invalid IP range provided.")
        return []

    detected_miners = []
    config = load_config()

    for ip in range(int(start_ip), int(end_ip) + 1):
        ip_str = str(ipaddress.IPv4Address(ip))
        try:
            response = requests.get(f"http://{ip_str}/api/system/info", timeout=1)
            if response.status_code == 200:
                miner_info = response.json()
                mac = _normalize_mac(miner_info.get("macAddr") or miner_info.get("mac") or "")
                model = _derive_type_from_info(miner_info)

                # Prefer nickname from config; otherwise create one from hostname or IP.
                default_nickname = miner_info.get("hostname") or f"Miner-{ip_str}"

                # Prevent duplicates by MAC; update IP if we already know this miner.
                existing_idx = _find_miner_index(config, mac) if mac else _find_miner_index(config, ip_str)
                if existing_idx is not None:
                    existing = config["miners"][existing_idx]
                    # Update IP if it changed
                    existing["ip"] = ip_str
                    # Populate MAC if missing
                    if mac and not existing.get("mac"):
                        existing["mac"] = mac
                    # Upgrade type if legacy "Unknown"
                    if str(existing.get("type", "Unknown")).strip().lower() == "unknown":
                        existing["type"] = model
                    # Fill nickname if missing
                    if not existing.get("nickname"):
                        existing["nickname"] = default_nickname
                    print(f"Detected known miner {existing.get('nickname') or ip_str} ({mac or ip_str}) at {ip_str}")
                else:
                    detected_miners.append({
                        "nickname": default_nickname,
                        "type": model,
                        "ip": ip_str,
                        "mac": mac,
                        "min_freq": "",
                        "max_freq": "",
                        "start_freq": "",
                        "min_volt": "",
                        "max_volt": "",
                        "start_volt": "",
                        "max_temp": "",
                        "max_watts": "",
                        "max_vr_temp": "",
                        "max_error_pct": DEFAULT_MAX_ERROR_PCT,
                        "target_hashrate": "",
                        "enabled": False,
                    })
                    print(f"Detected miner: {model} at {ip_str} (MAC {mac}), added as {default_nickname}")

        except requests.exceptions.RequestException:
            continue

    if detected_miners:
        config["miners"].extend(detected_miners)
        save_config(config)

    return detected_miners

def load_config():
    """Load configuration settings from config.json."""
    global _last_good_config
    with _config_lock:
        if not os.path.exists(CONFIG_FILE):
            save_config(get_default_config())

        try:
            with open(CONFIG_FILE, "r") as file:
                cfg = json.load(file)

            # Ensure new keys exist (non-destructive defaults)
            defaults = get_default_config()
            changed = False
            for k, v in defaults.items():
                if k not in cfg:
                    cfg[k] = v
                    changed = True

            # Normalize miner MACs if present
            for m in cfg.get("miners", []):
                if "mac" in m and m.get("mac"):
                    m["mac"] = _normalize_mac(m.get("mac"))
                # Per-miner defaults (non-destructive)
                if m.get("max_error_pct") in (None, ""):
                    m["max_error_pct"] = DEFAULT_MAX_ERROR_PCT
                    changed = True
            if changed:
                save_config(cfg)
            _last_good_config = json.loads(json.dumps(cfg))
            return cfg
        except (json.JSONDecodeError, FileNotFoundError):
            # Never overwrite the config file here: a torn/concurrent read would
            # otherwise wipe every configured miner. Fall back to the last good
            # copy from this process, or defaults, without writing to disk.
            if _last_good_config is not None:
                print("Warning: config.json unreadable; using last known good config.")
                return json.loads(json.dumps(_last_good_config))
            print("Warning: config.json unreadable; using defaults (not persisted).")
            return get_default_config()

def save_config(config):
    """Save configuration settings to config.json (atomic write)."""
    global _last_good_config
    with _config_lock:
        tmp_path = f"{CONFIG_FILE}.tmp"
        with open(tmp_path, "w") as file:
            json.dump(config, file, indent=4)
        os.replace(tmp_path, CONFIG_FILE)
        _last_good_config = json.loads(json.dumps(config))

def get_default_config():
    return {
        "voltage_step": 10,
        "frequency_step": 5,
        "monitor_interval": 5,
        "default_target_temp": 50,
        "temp_tolerance": 2,
        "refresh_interval": 5,
        "autotune_settle_time": 30,
        # Hashrate-drop based undervoltage detection (configurable)
        "hashrate_drop_threshold_pct": 1.0,
        "hashrate_drop_consecutive_sample_sets": 5,
        # Future-proofing: the overall tuning goal (GUI/Web dropdown)
        "autotune_goal": "best_hashrate",
        "enforce_safe_pairing": True,
        "daily_reset_enabled": False,
        "daily_reset_time": "03:00",
        "miners": []
    }

def get_miner_defaults(miner_id):
    """Returns the AutoTuner settings for a given miner (by MAC preferred; IP fallback)."""
    config = load_config()
    idx = _find_miner_index(config, miner_id)
    if idx is None:
        return {}
    return config["miners"][idx]

def add_miner(miner_type, ip, nickname=""):
    """Adds a new miner (dedup by MAC)."""
    config = load_config()

    miner_info = None
    try:
        resp = requests.get(f"http://{ip}/api/system/info", timeout=3)
        if resp.status_code == 200:
            miner_info = resp.json()
    except requests.exceptions.RequestException:
        miner_info = None

    mac = _normalize_mac((miner_info or {}).get("macAddr") or "")

    # Prevent duplicates by MAC if known; otherwise fallback to IP
    existing_idx = _find_miner_index(config, mac) if mac else _find_miner_index(config, ip)
    if existing_idx is not None:
        existing = config["miners"][existing_idx]
        existing["ip"] = ip
        if mac:
            existing["mac"] = mac
        if nickname:
            existing["nickname"] = nickname
        if str(existing.get("type", "Unknown")).strip().lower() == "unknown":
            existing["type"] = _derive_type_from_info(miner_info or {})
        save_config(config)
        print(f"Miner already exists; updated IP/MAC for {existing.get('nickname') or ip}.")
        return

    derived_type = miner_type
    if str(miner_type).strip().lower() == "unknown":
        derived_type = _derive_type_from_info(miner_info or {})

    if not nickname:
        nickname = (miner_info or {}).get("hostname") or f"Miner-{ip}"

    new_miner = {
        "nickname": nickname,
        "type": derived_type,
        "ip": ip,
        "mac": mac,
        "min_freq": "",
        "max_freq": "",
        "start_freq": "",
        "min_volt": "",
        "max_volt": "",
        "start_volt": "",
        "max_temp": "",
        "max_watts": "",
        "max_vr_temp": "",
        "max_error_pct": DEFAULT_MAX_ERROR_PCT,
        "target_hashrate": "",
        "enabled": False,
    }

    config["miners"].append(new_miner)
    save_config(config)
    print(f"Added new miner: ({derived_type}) at {ip} with nickname '{nickname}' (MAC {mac or 'unknown'})")

def remove_miner(miner_id):
    """Removes a miner from the config by MAC (preferred) or IP."""
    config = load_config()
    idx = _find_miner_index(config, miner_id)
    if idx is None:
        print(f"Error: Miner '{miner_id}' not found.")
        return
    removed = config["miners"].pop(idx)
    save_config(config)
    print(f"Removed miner: {removed.get('nickname') or removed.get('ip')} ({removed.get('mac') or removed.get('ip')})")

def update_miner(miner_id, new_settings):
    """Updates an existing miner's settings in config.json by MAC (preferred) or IP."""
    config = load_config()
    idx = _find_miner_index(config, miner_id)
    if idx is None:
        print(f"Error: Miner '{miner_id}' not found.")
        return
    if "mac" in new_settings and new_settings.get("mac"):
        new_settings["mac"] = _normalize_mac(new_settings.get("mac"))
    config["miners"][idx].update(new_settings)
    save_config(config)
    print(f"Updated miner {miner_id} settings successfully.")

def get_miners():
    """Returns the list of configured miners."""
    return load_config().get("miners", [])

def reset_config():
    """Resets configuration to default settings."""
    save_config(get_default_config())
    print("Configuration reset to default.")

if __name__ == "__main__":
    print("Scanning for Bitaxe miners...")
    miners = detect_miners("192.168.0.1", "192.168.0.255")  # Example default scan range
    if miners:
        print(f"Found {len(miners)} miners: {miners}")
    else:
        print("No miners found.")
