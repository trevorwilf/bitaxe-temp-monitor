import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache, wraps

from flask import Flask, jsonify, render_template, request
from urllib.parse import urlsplit

from autotune import (
    apply_best_settings_for_all,
    apply_pool_settings,
    clear_recovery_state,
    get_system_info,
    get_hardened_profile_status,
    get_hypertune_status,
    get_performance_history,
    is_apply_best_active,
    is_autotuning_active,
    monitor_and_adjust,
    request_maintenance,
    submit_live_limits,
    release_automatic_recovery_holds_for_enabled_miners,
    restart_bitaxe,
    select_and_apply_pool_for_coin,
    test_pool_connection,
)
from live_limits import LimitConflict, TRIP, WARNING
from notifications import send_alert
from autotune import stop_autotuning as stop_autotune_logic
from environment import configure_weather, get_weather_status
from config import (
    BITCOIN_COIN,
    BITCOIN_SOLO_POOL_GROUP_NAMES,
    DEFAULT_MAX_ERROR_PCT,
    PER_DEVICE_POLICY_KEYS,
    add_miner,
    build_bitcoin_solo_setup,
    canonical_device_id,
    resolve_pool_group_user,
    detect_miners,
    get_default_config,
    get_miners,
    global_setting_constraints,
    load_config,
    mutate_config,
    remove_miner,
    validate_global_settings,
    validate_miners,
    validate_pool_groups,
    validate_scan_range,
    validate_wallets,
    normalize_device_mac_reference,
    _normalize_mac,
)
from capabilities import registered_capabilities


def _find_miner_by_id(miner_id: str):
    """Miner ID can be MAC (preferred) or legacy IP."""
    cfg = load_config()
    norm = normalize_device_mac_reference(miner_id)
    for m in cfg.get("miners", []):
        if norm and _normalize_mac(m.get("mac")) == norm:
            return m
        if m.get("ip") == miner_id:
            return m
    return None


def _resolve_ip_from_id(miner_id: str) -> str:
    """Return the configured IP for a miner ID, or None for an unknown ID."""
    m = _find_miner_by_id(miner_id)
    if m and m.get("ip"):
        return m["ip"]
    return None


def _json_object():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object.")
    return data


# --- Globals ---
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
log_messages = []
_autotune_lock = threading.RLock()
_log_lock = threading.Lock()
_scan_lock = threading.Lock()
_apply_best_lock = threading.Lock()
_pool_health = {}
_pool_health_lock = threading.Lock()
_pool_health_wake = threading.Event()


@dataclass(frozen=True)
class _Worker:
    host: str
    thread: threading.Thread
    stop: threading.Event


# Include startup and shutdown, when the optimizer may have no published status.
_workers: dict[str, _Worker] = {}
_manually_stopped = set()


def _live_workers():
    with _autotune_lock:
        for device, worker in list(_workers.items()):
            if not worker.thread.is_alive():
                del _workers[device]
        return dict(_workers)


def _serialize_with_start(handler):
    """Keep a settings save from racing a worker's initial config snapshot."""
    @wraps(handler)
    def wrapped(*args, **kwargs):
        with _autotune_lock:
            return handler(*args, **kwargs)
    return wrapped


@app.before_request
def reject_cross_site_writes():
    """Block browser-originated cross-site control requests while allowing CLI use."""
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None

    if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
        return jsonify({"message": "Cross-site control requests are not allowed."}), 403

    origin = request.headers.get("Origin")
    if origin:
        try:
            origin_host = urlsplit(origin).netloc.lower()
        except ValueError:
            origin_host = ""
        if not origin_host or origin_host != request.host.lower():
            return jsonify({"message": "Cross-site control requests are not allowed."}), 403
    return None


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; "
        "style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
    )
    return response


# --- Logging ---
def log_message(message, level="info"):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    formatted_message = f"[{timestamp}] [{level.upper()}] {message}"
    print(formatted_message)
    with _log_lock:
        log_messages.append(formatted_message)
        if len(log_messages) > 200:
            del log_messages[:len(log_messages) - 200]


# --- Routes ---
@lru_cache(maxsize=1)
def _settings_reference():
    # Both the short hints and the reference come from the same packaged text.
    with app.open_resource('templates/settings-help.json') as source:
        return json.load(source)


@app.route('/')
def index():
    tips = {item["key"]: item["tip"] for group in _settings_reference() for item in group["entries"]}
    return render_template('index.html', setting_tips=tips)


@app.get('/help')
def settings_help():
    return render_template(
        'help.html', sections=_settings_reference(), defaults=get_default_config(),
        constraints=global_setting_constraints(), per_device=PER_DEVICE_POLICY_KEYS,
    )


@app.route('/api/logs', methods=['GET'])
def get_logs():
    with _log_lock:
        return jsonify(list(log_messages))


@app.route('/api/autotune/status', methods=['GET'])
def autotune_status():
    workers = _live_workers()
    return jsonify({
        "active": bool(workers) or is_autotuning_active(),
        "workers": {device: "stopping" if worker.stop.is_set() else "running"
                    for device, worker in workers.items()},
        "miners": get_hypertune_status(),
        "weather": get_weather_status(),
    })


@app.route('/api/autotune/maintenance/<string:device_id>', methods=['PATCH'])
def change_maintenance(device_id):
    try:
        data = _json_object()
        return jsonify(request_maintenance(device_id, data.get("enabled"),
                                           prepare_update=data.get("prepare_update", False),
                                           prepare_power_off=data.get("prepare_power_off", False))), 202
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400


@app.route('/api/autotune/limits/<string:device_id>', methods=['PATCH'])
def change_live_limits(device_id):
    try:
        return jsonify(submit_live_limits(device_id, _json_object())), 202
    except LimitConflict as exc:
        return jsonify({"message": str(exc)}), 409
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400


@app.route('/api/performance/<path:miner_id>', methods=['GET'])
def performance_history_api(miner_id):
    try:
        return jsonify(get_performance_history(miner_id, request.args.get("period", "24h")))
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"message": str(exc)}), 503


@app.route('/api/miners', methods=['GET'])
def get_all_miners():
    return jsonify(get_miners())


@app.route('/api/capabilities', methods=['GET'])
def get_capabilities():
    return jsonify({"capabilities": list(registered_capabilities())})


@app.route('/api/hardened-profiles/<path:miner_id>', methods=['GET'])
def hardened_profile_status_api(miner_id):
    try:
        return jsonify(get_hardened_profile_status(miner_id))
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 404


@app.route('/api/miners', methods=['POST'])
def add_new_miner():
    try:
        data = _json_object()
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    nickname = data.get('nickname')
    ip = data.get('ip')
    try:
        result = add_miner("Unknown", ip, nickname)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    log_message(f"Manually added miner {nickname or ip}", "success")
    return jsonify({"miners": get_miners(), "created": result["created"]})


@app.route('/api/miners/<string:miner_id>', methods=['DELETE'])
@_serialize_with_start
def delete_miner(miner_id):
    # Miner ID can be MAC (preferred) or legacy IP
    if _live_workers() or is_autotuning_active():
        return jsonify({"message": "Stop autotuning before removing miners."}), 409
    if not remove_miner(miner_id):
        return jsonify({"message": "Miner not found."}), 404
    log_message(f"Removed miner {miner_id}", "success")
    return jsonify({"message": "Miner removed."})


@app.route('/api/miners/save', methods=['POST'])
@_serialize_with_start
def save_miner_settings():
    if _live_workers() or is_autotuning_active():
        return jsonify({"message": "Stop autotuning before changing miner identities."}), 409
    try:
        payload = _json_object()
        submitted = validate_miners(payload.get('miners'))
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    def update_rows(config):
        # Index by MAC and IP so rows rendered before MAC discovery still match.
        existing = config.get('miners', [])
        by_mac = {
            _normalize_mac(m.get('mac')): m
            for m in existing
            if _normalize_mac(m.get('mac'))
        }
        by_ip = {m.get('ip'): m for m in existing if m.get('ip')}

        matched_miner_objects = set()
        for miner_data in submitted:
            ip = miner_data['ip']
            mac = miner_data['mac']

            existing_miner = by_mac.get(mac) or by_ip.get(ip)
            if existing_miner is None:
                raise ValueError(
                    f"Miner {mac or ip} is not configured; add it before saving."
                )
            if mac and existing_miner.get("mac") and existing_miner["mac"] != mac:
                raise ValueError("A different MAC cannot inherit another miner's settings.")
            object_id = id(existing_miner)
            if object_id in matched_miner_objects:
                raise ValueError(
                    f"Miner {mac or ip} was submitted more than once under different identities."
                )
            matched_miner_objects.add(object_id)
            existing_miner['nickname'] = miner_data.get('nickname', existing_miner.get('nickname'))
            existing_miner['type'] = miner_data.get('type', existing_miner.get('type'))
            existing_miner['ip'] = ip
            if mac:
                existing_miner['mac'] = mac

        # This endpoint edits display/identity fields. Miner deletion has a
        # dedicated endpoint, so a stale or partial client must not delete rows
        # merely by omitting them from its request.
        config['miners'] = validate_miners(existing)

    try:
        mutate_config(update_rows)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    log_message("Saved miner settings to config.json", "success")
    return jsonify({"message": "Settings saved."})


@app.route('/api/miner-info/<string:miner_id>', methods=['GET'])
def get_miner_info(miner_id):
    ip = _resolve_ip_from_id(miner_id)
    if ip is None:
        return jsonify({"message": "Miner not found."}), 404
    info = get_system_info(ip)
    if isinstance(info, str):
        return jsonify({"message": info}), 500
    return jsonify(info)


@app.route('/api/scan', methods=['POST'])
def scan_network():
    try:
        data = _json_object()
        start_ip, end_ip, count = validate_scan_range(
            data.get('start_ip'), data.get('end_ip')
        )
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    if not _scan_lock.acquire(blocking=False):
        return jsonify({"message": "A network scan is already running."}), 409
    log_message(
        f"Network scan initiated from {start_ip} to {end_ip} ({count} addresses)",
        "info",
    )

    def scan_task():
        try:
            new_miners = detect_miners(start_ip, end_ip)
            log_message(f"Scan complete. Found {len(new_miners)} new miner(s).", "success")
        except Exception as e:
            log_message(f"Scan failed: {e}", "error")
        finally:
            _scan_lock.release()

    threading.Thread(target=scan_task, daemon=True).start()
    return jsonify({"message": "Scan started in background."})


@app.route('/api/settings', methods=['GET'])
def get_settings():
    return jsonify(load_config())


@app.route('/api/settings', methods=['POST'])
@_serialize_with_start
def update_settings():
    try:
        payload = _json_object()
        busy = bool(_live_workers()) or is_autotuning_active()
        if {WARNING, TRIP}.intersection(payload) and busy:
            return jsonify({"message": "Use the running miner's live limits to change current guards."}), 409
        if "miners" in payload and busy:
            return jsonify({"message": "Stop autotuning before changing miner settings."}), 409
        original = payload.pop("original_miners", None) if "miners" in payload else None
        miners = validate_miners(payload.pop("miners")) if "miners" in payload else None
        new_settings = validate_global_settings(payload)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    def update(config):
        if original is not None and original != config["miners"]:
            raise LimitConflict("Miner settings changed. Reopen the form before saving.")
        config.update(new_settings)
        if miners is not None:
            config["miners"] = miners

    try:
        mutate_config(update)
    except LimitConflict as exc:
        return jsonify(message=str(exc)), 409
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    configure_weather(load_config())
    log_message("Global and Autotuner settings updated.", "success")
    return jsonify({"message": "Settings updated."})


_MINER_FIELDS = {
    "enabled", "mode", "policy_overrides", "min_freq", "max_freq", "start_freq",
    "min_volt", "max_volt", "start_volt", "max_temp", "max_vr_temp", "max_watts",
    "hard_max_watts", "max_error_pct", "target_hashrate", "recovery_freq", "recovery_volt",
}


@app.patch('/api/autotune/settings/<string:device_id>')
@_serialize_with_start
def save_stopped_miner(device_id):
    """Compare and replace one stopped miner's tuning fields under the config lock."""
    running = _live_workers()
    if device_id in running or (is_autotuning_active() and not running):
        return jsonify(message="This tuner is running or stopping. Use its live limits."), 409
    if is_apply_best_active() or _apply_best_lock.locked():
        return jsonify(message="Wait for the saved profile operation to finish."), 409

    def update(cfg):
        rows = cfg["miners"]
        matches = [i for i, m in enumerate(rows) if canonical_device_id(m.get("mac")) == device_id]
        if len(matches) != 1 or rows[matches[0]] != original:
            raise LimitConflict("Miner settings changed. Reopen the form before saving.")
        i = matches[0]
        candidate = dict(rows[i], **changes)
        if any(w.host == candidate["ip"] for w in running.values()):
            raise LimitConflict("Another tuner is still using this address.")
        rows[i] = candidate
        rows[i] = validate_miners(rows)[i]
        if rows[i].get("max_error_pct") in (None, ""):
            rows[i]["max_error_pct"] = DEFAULT_MAX_ERROR_PCT
        return rows[i]

    try:
        body = _json_object()
        original, changes = body.get("original"), body.get("changes")
        if (not isinstance(original, dict) or not isinstance(changes, dict) or not changes
                or changes.keys() - _MINER_FIELDS):
            raise ValueError("Submit the original row and only editable tuning fields.")
        miner = mutate_config(update)
    except LimitConflict as exc:
        return jsonify(message=str(exc)), 409
    except ValueError as exc:
        return jsonify(message=str(exc)), 400
    # A settings save alone should never activate a newly configured miner.
    _manually_stopped.add(device_id)
    log_message(f"Saved tuning settings for {device_id}.", "success")
    return jsonify(message="Miner settings saved.", miner=miner)




def _resolve_pool_group(group, config=None):
    """Substitute the {wallet} placeholder in a group's stratum users."""
    cfg = config if isinstance(config, dict) else load_config()
    return resolve_pool_group_user(group, cfg)


def _test_pool_group(group):
    """Probe one group's primary (and distinct fallback) stratum endpoints."""
    primary = test_pool_connection(group)
    fallback = None
    fallback_host = str(group.get('fallbackStratumURL') or '').strip()
    if fallback_host:
        try:
            fallback_port = int(group.get('fallbackStratumPort') or 0)
        except (TypeError, ValueError):
            fallback_port = 0
        if (fallback_host.lower(), fallback_port) != (
            str(group.get('stratumURL') or '').lower(),
            primary["port"],
        ):
            fallback = test_pool_connection({
                "stratumURL": fallback_host,
                "stratumPort": fallback_port,
                "stratumUser": group.get('fallbackStratumUser') or group.get('stratumUser'),
                "stratumPassword": group.get('fallbackStratumPassword') or group.get('stratumPassword'),
            })
    return {
        "ok": primary["ok"] and (fallback is None or fallback["ok"]),
        "primary": primary,
        "fallback": fallback,
    }


def _record_pool_health(name, result):
    with _pool_health_lock:
        _pool_health[str(name)] = {**result, "checked_at": time.time()}


def get_pool_health_snapshot():
    now = time.time()
    with _pool_health_lock:
        return {
            name: {**entry, "age_seconds": round(now - entry.get("checked_at", now), 1)}
            for name, entry in _pool_health.items()
        }


@app.route('/api/pools', methods=['GET'])
def get_pool_groups():
    return jsonify({
        "pool_groups": load_config().get("pool_groups", []),
        "health": get_pool_health_snapshot(),
    })


@app.route('/api/pools/save', methods=['POST'])
def save_pool_groups():
    try:
        payload = _json_object()
        groups = validate_pool_groups(payload.get('pool_groups'))
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    def update(config):
        config['pool_groups'] = groups

    try:
        mutate_config(update)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    _pool_health_wake.set()
    log_message(f"Saved {len(groups)} pool group(s) to config.json", "success")
    return jsonify({"message": "Pool groups saved.", "pool_groups": groups})


@app.route('/api/wallets', methods=['GET'])
def get_wallets():
    return jsonify({"wallets": load_config().get("wallets", [])})


@app.route('/api/wallets/save', methods=['POST'])
def save_wallets():
    try:
        payload = _json_object()
        wallets = validate_wallets(payload.get('wallets'))
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    def update(config):
        config['wallets'] = wallets

    try:
        mutate_config(update)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400
    # Wallet edits change resolved stratum users; re-test the pool groups.
    _pool_health_wake.set()
    log_message(f"Saved {len(wallets)} wallet(s) to config.json", "success")
    return jsonify({"message": "Wallets saved.", "wallets": wallets})


@app.route('/api/bitcoin-solo', methods=['GET'])
def get_bitcoin_solo_setup():
    """Return the first-class hosted Bitcoin solo-mining setup status."""
    cfg = load_config()
    wallet = next(
        (
            entry for entry in cfg.get('wallets', [])
            if isinstance(entry, dict)
            and str(entry.get('coin') or '').lower() == BITCOIN_COIN.lower()
        ),
        None,
    )
    managed_names = {name.lower() for name in BITCOIN_SOLO_POOL_GROUP_NAMES}
    groups = [
        group for group in cfg.get('pool_groups', [])
        if isinstance(group, dict)
        and str(group.get('name') or '').lower() in managed_names
    ]
    return jsonify({
        "coin": BITCOIN_COIN,
        "address": str((wallet or {}).get('address') or ''),
        "configured": bool(wallet and len(groups) == len(managed_names)),
        "pool_groups": groups,
        "selection": (
            "Automatic coin selection prefers healthy groups by fee: Braiins "
            "Solo (0.5%), then Solo CKPool (2%). Each preset installs the other "
            "provider as the miner's independent fallback. Apply a named preset "
            "to choose its primary explicitly."
        ),
    })


@app.route('/api/bitcoin-solo/setup', methods=['POST'])
def setup_bitcoin_solo():
    """Validate the payout address and idempotently install managed BTC presets."""
    try:
        payload = _json_object()
        address = str(payload.get('address') or '').strip()
        result = {}

        def update(config):
            wallets, pool_groups = build_bitcoin_solo_setup(config, address)
            config['wallets'] = wallets
            config['pool_groups'] = pool_groups
            result['wallets'] = wallets
            result['pool_groups'] = pool_groups

        mutate_config(update)
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    _pool_health_wake.set()
    managed_names = {name.lower() for name in BITCOIN_SOLO_POOL_GROUP_NAMES}
    managed_groups = [
        group for group in result['pool_groups']
        if str(group.get('name') or '').lower() in managed_names
    ]
    log_message(
        "Bitcoin solo setup saved with a checksum-validated BTC address and "
        f"{len(managed_groups)} managed pool group(s).",
        "success",
    )
    return jsonify({
        "message": (
            "Bitcoin solo setup saved. Both Braiins Solo and Solo CKPool "
            "presets include the other provider as an on-device fallback. No miner was "
            "reconfigured or rebooted."
        ),
        "coin": BITCOIN_COIN,
        "address": next(
            wallet['address'] for wallet in result['wallets']
            if wallet['coin'].lower() == BITCOIN_COIN.lower()
        ),
        "pool_groups": managed_groups,
    })


@app.route('/api/pools/apply-coin', methods=['POST'])
def apply_pool_for_coin():
    """Switch a miner to the lowest-fee currently-healthy pool for a coin."""
    try:
        payload = _json_object()
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    miner_id = str(payload.get('miner') or '').strip()
    coin = str(payload.get('coin') or '').strip()
    if not miner_id or not coin:
        return jsonify({"message": "Both 'miner' and 'coin' are required."}), 400

    ip = _resolve_ip_from_id(miner_id)
    if ip is None:
        return jsonify({"message": "Miner not found."}), 404

    cfg = load_config()
    candidates = [
        g for g in cfg.get('pool_groups', [])
        if isinstance(g, dict) and str(g.get('coin', '')).lower() == coin.lower()
    ]
    if not candidates:
        return jsonify({"message": f"No pool groups are linked to coin '{coin}'."}), 404

    log_message(
        f"Coin switch requested: {coin} on {ip}; live-testing "
        f"{len(candidates)} linked pool group(s) (lowest fee first, latency "
        "tiebreak)...",
        "info",
    )
    if is_autotuning_active():
        log_message(
            f"Switching pools on {ip} while the autotuner is running; the "
            "reboot is registered as planned and tuning will re-settle.",
            "warning",
        )
    success, applied_group, message, tried = select_and_apply_pool_for_coin(
        ip,
        coin,
        cfg,
        probe_hook=_record_pool_health,
        log_callback=log_message,
    )
    if success:
        return jsonify({
            "message": message,
            "applied_group": applied_group,
            "skipped": tried,
        })
    log_message(f"Coin switch to {coin} failed: {message}", "error")
    return jsonify({
        "message": message,
        "applied_group": applied_group,
        "skipped": tried,
    }), 502


@app.route('/api/pools/test', methods=['POST'])
def test_pool_group():
    """Stratum health check for a pool group without touching any miner."""
    try:
        payload = _json_object()
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    name = str(payload.get('name') or '').strip()
    if name:
        group = next(
            (
                g for g in load_config().get('pool_groups', [])
                if isinstance(g, dict)
                and str(g.get('name', '')).lower() == name.lower()
            ),
            None,
        )
        if group is None:
            return jsonify({"message": f"Pool group '{name}' not found."}), 404
    elif isinstance(payload.get('pool'), dict):
        # Ad-hoc test of unsaved fields from the editor modal.
        try:
            group = validate_pool_groups([payload['pool']])[0]
        except ValueError as exc:
            return jsonify({"message": str(exc)}), 400
    else:
        return jsonify({"message": "Provide a saved group 'name' or a 'pool' object."}), 400

    resolved, resolve_error = _resolve_pool_group(group)
    if resolve_error:
        if name:
            _record_pool_health(group.get('name'), {
                "ok": False,
                "primary": {
                    "ok": False,
                    "host": group.get('stratumURL'),
                    "port": group.get('stratumPort'),
                    "message": f"cannot test: {resolve_error}",
                },
                "fallback": None,
            })
        return jsonify({"message": f"Cannot test this group: {resolve_error}"}), 400
    result = _test_pool_group(resolved)
    if name:
        # Manual checks of saved groups refresh the health badge immediately.
        _record_pool_health(group.get('name'), result)
    primary = result["primary"]
    fallback = result["fallback"]
    log_message(
        f"Pool test [{group.get('name') or primary['host']}]: {primary['message']}",
        "success" if primary["ok"] else "error",
    )
    if fallback is not None:
        log_message(
            f"Pool test fallback: {fallback['message']}",
            "success" if fallback["ok"] else "error",
        )
    return jsonify(result)


@app.route('/api/pools/apply', methods=['POST'])
def apply_pool_group():
    try:
        payload = _json_object()
    except ValueError as exc:
        return jsonify({"message": str(exc)}), 400

    miner_id = str(payload.get('miner') or '').strip()
    group_name = str(payload.get('name') or '').strip()
    restart = payload.get('restart', True)
    if not miner_id or not group_name:
        return jsonify({"message": "Both 'miner' and 'name' are required."}), 400

    ip = _resolve_ip_from_id(miner_id)
    if ip is None:
        return jsonify({"message": "Miner not found."}), 404

    group = next(
        (
            g for g in load_config().get('pool_groups', [])
            if isinstance(g, dict)
            and str(g.get('name', '')).lower() == group_name.lower()
        ),
        None,
    )
    if group is None:
        return jsonify({"message": f"Pool group '{group_name}' not found."}), 404

    resolved, resolve_error = _resolve_pool_group(group)
    if resolve_error:
        return jsonify({"message": f"Cannot apply this group: {resolve_error}"}), 400

    if is_autotuning_active():
        log_message(
            f"Switching pools on {ip} while the autotuner is running; the "
            "reboot is registered as planned and tuning will re-settle.",
            "warning",
        )
    applied_ok, applied_msg = apply_pool_settings(ip, resolved)
    log_message(applied_msg, "info" if applied_ok else "error")
    if not applied_ok:
        return jsonify({"message": applied_msg}), 502

    if restart:
        restart_msg = restart_bitaxe(ip)
        restart_failed = "Error" in restart_msg
        log_message(restart_msg, "error" if restart_failed else "warning")
        if restart_failed:
            return jsonify({
                "message": (
                    f"{applied_msg} However, the restart failed: {restart_msg} "
                    "Restart the miner manually to connect to the new pool."
                ),
            }), 502
        return jsonify({"message": f"{applied_msg} Restart initiated."})
    return jsonify({"message": applied_msg})


@app.route('/api/autotune/apply-best', methods=['POST'])
def apply_best_settings_api():
    """Apply best settings to all configured miners based on the current autotune goal and log files."""
    with _autotune_lock:
        if is_autotuning_active() or _live_workers():
            return jsonify({"message": "Stop autotuning before applying a saved profile."}), 409
        if is_apply_best_active() or not _apply_best_lock.acquire(blocking=False):
            return jsonify({"message": "A saved profile is already being applied."}), 409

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
        finally:
            _apply_best_lock.release()

    threading.Thread(target=_task, daemon=True).start()
    return jsonify({"message": "Apply-best started in background."})


@app.route('/api/autotune/start', methods=['POST'])
def start_autotuning():
    message, status = _start_autotuning_workers()
    return jsonify({"message": message}), status


@app.post('/api/autotune/workers/<string:device_id>/start')
def start_one_tuner(device_id):
    message, status = _start_autotuning_workers(device_id)
    return jsonify(message=message), status


@app.post('/api/autotune/workers/<string:device_id>/stop')
def stop_one_tuner(device_id):
    with _autotune_lock:
        worker = _live_workers().get(device_id)
        if worker is None:
            return jsonify(message="This tuner is not running."), 409
        _manually_stopped.add(device_id)
        worker.stop.set()
    log_message(f"Stopping the tuner for {device_id}.", "warning")
    return jsonify(message="Stopping this tuner."), 202


def _start_autotuning_workers(device_id=None, *, automatic=False):
    """Start only missing workers. Retain ownership until each old thread exits."""
    with _autotune_lock:
        if is_apply_best_active() or _apply_best_lock.locked():
            return "Wait for the saved profile operation to finish.", 409
        try:
            config = load_config(strict=True)
            miners = validate_miners(config.get("miners", []))
        except ValueError as exc:
            return f"Invalid miner configuration: {exc}", 400
        if device_id is not None:
            miners = [m for m in miners if m["device_id"] == device_id]
            if not miners:
                return "Unknown miner. Select a configured device ID.", 404
            if not miners[0]["enabled"]:
                return "Enable and save this miner before starting its tuner.", 409
        enabled = [m for m in miners if m["enabled"]]
        if not enabled:
            return "No miners enabled for autotuning.", 404
        running = _live_workers()
        if not running and is_autotuning_active():
            return "Another autotuner is running.", 409
        if device_id in running:
            return "This tuner is already running or stopping.", 409
        pending = [m for m in enabled if m["device_id"] not in running
                   and not (automatic and m["device_id"] in _manually_stopped)]
        if not pending:
            return "Autotuner is already running.", 400
        if any(m["ip"] == w.host for m in pending for w in running.values()):
            return "A tuner is already using this address. Verify the miner identities.", 409
        for miner in pending:
            identity = miner["device_id"]
            stop = threading.Event()
            thread = threading.Thread(
                target=monitor_and_adjust,
                name=f"tuner-{identity}",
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
                    stop,
                ),
                kwargs={"hard_max_watts": miner.get("hard_max_watts")},
                daemon=True,
            )
            thread.start()
            _workers[identity] = _Worker(miner["ip"], thread, stop)
            _manually_stopped.discard(identity)
            log_message(f"Started tuner for {identity} in {miner['mode']} mode.", "success")

    return "Autotuning started.", 200


@app.route('/api/autotune/stop', methods=['POST'])
def stop_autotuning():
    log_message("Stopping autotuning...", "warning")
    with _autotune_lock:
        for device, worker in _live_workers().items():
            _manually_stopped.add(device)
            worker.stop.set()
        stop_autotune_logic()
        # Also cover a worker that exited just before the group stop. The
        # autostart supervisor must not restart it behind the operator's back.
        _manually_stopped.update(
            canonical_device_id(m.get("mac")) for m in load_config().get("miners", ()) if m.get("enabled")
        )
    return jsonify({"message": "Autotuning stopped."})


@app.route('/api/restart-miner/<string:miner_id>', methods=['POST'])
def restart_miner_api(miner_id):
    ip = _resolve_ip_from_id(miner_id)
    if ip is None:
        return jsonify({"message": "Miner not found."}), 404
    log_message(f"Restarting miner at {ip} (id={miner_id})...", "warning")
    msg = restart_bitaxe(ip, operator=True)
    failed = "Error" in msg
    log_message(msg, "error" if failed else "info")
    return jsonify({"message": msg}), 502 if failed else 200


@app.route('/api/recovery/clear/<string:miner_id>', methods=['POST'])
def clear_recovery_api(miner_id):
    ip = _resolve_ip_from_id(miner_id)
    if ip is None:
        return jsonify({"message": "Miner not found."}), 404
    try:
        msg = clear_recovery_state(ip)
    except (OSError, RuntimeError, ValueError) as exc:
        return jsonify({"message": str(exc)}), 400
    log_message(msg, "warning")
    return jsonify({"message": msg})


@app.route('/api/open-web-ui/<string:miner_id>', methods=['GET'])
def open_web_ui(miner_id):
    ip = _resolve_ip_from_id(miner_id)
    if ip is None:
        return jsonify({"message": "Miner not found."}), 404
    url = f"http://{ip}"
    log_message(f"Web UI requested for miner at {url} (id={miner_id})", "info")
    return jsonify({"url": url})


_daily_reset_thread_started = False
_daily_reset_lock = threading.Lock()
_pool_health_thread_started = False
_pool_health_thread_lock = threading.Lock()


def start_pool_health_watcher():
    """Periodically stratum-test every saved pool group (default hourly).

    Results feed the Pools tab health badges.  Saving the group list wakes the
    watcher so fresh groups are tested promptly instead of waiting a full
    interval.  Only health transitions are logged to keep the activity log
    quiet.
    """
    global _pool_health_thread_started
    with _pool_health_thread_lock:
        if _pool_health_thread_started:
            return
        _pool_health_thread_started = True

    def _watcher():
        _pool_health_wake.wait(10)  # let the web server finish starting first
        while True:
            _pool_health_wake.clear()
            interval = 3600
            try:
                cfg = load_config()
                interval = int(cfg.get("pool_health_check_interval_seconds", 3600) or 3600)
                if cfg.get("pool_health_check_enabled", True):
                    groups = [
                        g for g in cfg.get("pool_groups", [])
                        if isinstance(g, dict) and g.get("name")
                    ]
                    for group in groups:
                        name = str(group.get("name"))
                        previous = get_pool_health_snapshot().get(name)
                        resolved, resolve_error = _resolve_pool_group(group, cfg)
                        if resolve_error:
                            result = {
                                "ok": False,
                                "primary": {
                                    "ok": False,
                                    "host": group.get("stratumURL"),
                                    "port": group.get("stratumPort"),
                                    "message": f"cannot test: {resolve_error}",
                                },
                                "fallback": None,
                            }
                        else:
                            result = _test_pool_group(resolved)
                        _record_pool_health(name, result)
                        if previous is None or previous.get("ok") != result["ok"]:
                            log_message(
                                f"Pool health [{name}]: "
                                f"{result['primary']['message']}",
                                "success" if result["ok"] else "error",
                            )
                            if previous is not None:
                                # Alert only on transitions, not first checks,
                                # so a process restart cannot spam the webhook.
                                send_alert(
                                    cfg,
                                    "pool_health",
                                    f"Pool '{name}' is now "
                                    f"{'healthy' if result['ok'] else 'DOWN'}: "
                                    f"{result['primary']['message']}",
                                    "success" if result["ok"] else "error",
                                    log_message,
                                )
                    current_names = {str(g.get("name")) for g in groups}
                    with _pool_health_lock:
                        for stale in set(_pool_health) - current_names:
                            del _pool_health[stale]
            except Exception as exc:
                log_message(f"Pool health watcher error: {exc}", "error")
            _pool_health_wake.wait(max(60, interval))

    threading.Thread(
        target=_watcher,
        name="pool-health-watcher",
        daemon=True,
    ).start()
_autostart_supervisor_started = False
_autostart_supervisor_lock = threading.Lock()
_startup_recovery_release_done = False
_startup_recovery_release_lock = threading.Lock()


def release_startup_recovery_lockouts_once(cfg=None):
    """Release retryable recovery holds once per headless process launch."""
    global _startup_recovery_release_done
    with _startup_recovery_release_lock:
        if _startup_recovery_release_done:
            return []
        cfg = cfg or load_config()
        results = []
        if (
            cfg.get("headless_autostart_autotune", False)
            and cfg.get(
                "headless_clear_recovery_lockout_on_startup",
                False,
            )
        ):
            results = release_automatic_recovery_holds_for_enabled_miners(cfg)
        _startup_recovery_release_done = True

    for result in results:
        miner = result.get("miner") or result.get("device_id") or "miner"
        if result.get("released"):
            log_message(
                f"{miner} -> Controller startup released automatic recovery "
                f"lockout ({result.get('reason')}). Learned constraints remain; "
                f"retrying from {result.get('effective_safe_frequency_mhz')}MHz/"
                f"{result.get('effective_safe_voltage_mv')}mV.",
                "warning",
            )
        else:
            log_message(
                f"{miner} -> Controller startup did not release recovery "
                f"lockout: {result.get('reason')}",
                "error",
            )
    return results


def start_headless_autotune_once():
    """Start configured workers once when headless autostart is enabled.

    This is separate from the HTTP route so a Windows scheduled task can fully
    restore both the web controller and Active tuning after a host restart.
    """
    cfg = load_config()
    if not cfg.get("headless_autostart_autotune", False):
        return False

    message, status = _start_autotuning_workers(automatic=True)
    if status == 200:
        log_message("Headless autostart launched enabled miner workers.", "success")
        return True
    if status == 400 and message == "Autotuner is already running.":
        return True

    level = "warning" if status in {404, 409} else "error"
    log_message(f"Headless autostart could not start workers: {message}", level)
    return False


def start_headless_autotune_supervisor():
    """Keep opted-in headless workers alive without creating duplicates."""
    global _autostart_supervisor_started
    with _autostart_supervisor_lock:
        if _autostart_supervisor_started:
            return
        _autostart_supervisor_started = True

    def _supervisor():
        # Try immediately at process launch, then repair an unexpectedly ended
        # worker set with a quiet five-minute retry cadence. Normal crash
        # recovery stays inside each long-lived worker and is not interrupted.
        while True:
            try:
                cfg = load_config()
                release_startup_recovery_lockouts_once(cfg)
                # A healthy neighbor must not hide a missing worker. Explicit
                # per-device stops remain in force for this controller session.
                if _needs_autostart(cfg):
                    start_headless_autotune_once()
            except Exception as exc:
                log_message(f"Headless autostart supervisor error: {exc}", "error")
            time.sleep(300)

    threading.Thread(
        target=_supervisor,
        name="headless-autotune-supervisor",
        daemon=True,
    ).start()


def _needs_autostart(cfg):
    if not cfg.get("headless_autostart_autotune", False):
        return False
    with _autotune_lock:
        owned = _live_workers().keys() | _manually_stopped
        return any(m.get("enabled") and canonical_device_id(m.get("mac")) not in owned
                   for m in cfg.get("miners", ()))


def start_daily_reset_watcher():
    """Restart all miners daily at the configured time (headless mode).

    The GUI has its own watcher; call this only when running without the GUI.
    """
    global _daily_reset_thread_started
    with _daily_reset_lock:
        if _daily_reset_thread_started:
            return
        _daily_reset_thread_started = True

    def _watcher():
        while True:
            try:
                cfg = load_config()
                if cfg.get("daily_reset_enabled", False):
                    now = datetime.now().strftime("%H:%M")
                    if now == cfg.get("daily_reset_time", "03:00"):
                        if is_autotuning_active() or is_apply_best_active():
                            log_message(
                                "Daily reset skipped because tuning/profile application "
                                "is active. No miner was interrupted.",
                                "warning",
                            )
                        else:
                            log_message("Daily reset triggered. Restarting all miners...", "warning")
                            for miner in get_miners():
                                ip = miner.get("ip")
                                if ip:
                                    log_message(restart_bitaxe(ip), "warning")
                        time.sleep(60)  # Prevent multiple resets in one minute
            except Exception as exc:
                log_message(f"Daily reset watcher error: {exc}", "error")
            time.sleep(10)

    threading.Thread(target=_watcher, daemon=True).start()


def create_app():
    """Gunicorn application factory that also starts background maintenance."""
    configure_weather(load_config())
    start_daily_reset_watcher()
    start_headless_autotune_supervisor()
    start_pool_health_watcher()
    return app


def run_web_server(host='0.0.0.0', port=5050):  # noqa: S104 - intentional LAN UI
    configure_weather(load_config())
    app.run(host=host, port=port, debug=False, use_reloader=False)


if __name__ == '__main__':
    start_daily_reset_watcher()
    start_pool_health_watcher()
    run_web_server()
