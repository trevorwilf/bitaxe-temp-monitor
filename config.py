import json
import os
import requests
import ipaddress
import re
import hashlib
import threading
import copy
import errno
import tempfile
import math

from capabilities import DEFAULT_CURRENT_TRIP_A, GAMMA_EXTENDED_WARNING_A, GAMMA_FAULT_A, GAMMA_WARNING_A

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("BITAXE_CONFIG_FILE", os.path.join(BASE_DIR, "config.json"))
MAX_SCAN_ADDRESSES = 256

# Default per-miner max average error percentage before error-recovery kicks in.
DEFAULT_MAX_ERROR_PCT = 1.25

# Serializes all reads/writes of config.json across threads (autotune loops,
# Flask request handlers, and the GUI all touch the same file).
_config_lock = threading.RLock()
_last_good_config = None

_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _normalize_label(value, field_name, default=""):
    value = str(value or "").strip()
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError(f"{field_name} must not contain control characters.")
    if len(value) > 200:
        raise ValueError(f"{field_name} must be at most 200 characters.")
    return value or default


def normalize_miner_host(host: str) -> str:
    """Validate and normalize an IPv4 address or DNS hostname.

    Miner hosts are interpolated into local HTTP URLs, so URL syntax, ports,
    credentials, whitespace, and paths are deliberately rejected here.
    """
    value = str(host or "").strip()
    if not value:
        raise ValueError("Miner IP address or hostname is required.")

    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        address = None

    if address is not None:
        if address.version != 4:
            raise ValueError("Only IPv4 miner addresses are supported.")
        return str(address)

    value = value.rstrip(".")
    if len(value) > 253 or not value:
        raise ValueError("Invalid miner hostname.")
    labels = value.split(".")
    if any(not _HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError("Invalid miner hostname.")
    return value.lower()


def validate_scan_range(start_ip: str, end_ip: str, max_addresses: int = MAX_SCAN_ADDRESSES):
    """Return a validated inclusive IPv4 scan range and its address count."""
    try:
        start = ipaddress.IPv4Address(str(start_ip or "").strip())
        end = ipaddress.IPv4Address(str(end_ip or "").strip())
    except ipaddress.AddressValueError as exc:
        raise ValueError("A valid IPv4 start and end address are required.") from exc

    if int(end) < int(start):
        raise ValueError("The scan end address must not be before the start address.")

    count = int(end) - int(start) + 1
    if count > max_addresses:
        raise ValueError(
            f"Scan range contains {count} addresses; the maximum is {max_addresses}."
        )
    return start, end, count


MAX_POOL_GROUPS = 20
MAX_WALLETS = 50
WALLET_PLACEHOLDER = "{wallet}"
BITCOIN_COIN = "BTC"
BITCOIN_SOLO_POOL_GROUP_NAMES = (
    "Braiins Bitcoin Solo",
    "Solo CKPool Bitcoin",
)
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BECH32_ALPHABET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32M_CONST = 0x2BC830A3


def _bech32_polymod(values):
    generators = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    checksum = 1
    for value in values:
        high = checksum >> 25
        checksum = ((checksum & 0x1FFFFFF) << 5) ^ value
        for bit, generator in enumerate(generators):
            if (high >> bit) & 1:
                checksum ^= generator
    return checksum


def _bech32_hrp_expand(hrp):
    return [ord(char) >> 5 for char in hrp] + [0] + [
        ord(char) & 31 for char in hrp
    ]


def _convert_bits(values, from_bits, to_bits, pad=False):
    accumulator = 0
    bit_count = 0
    result = []
    max_value = (1 << to_bits) - 1
    max_accumulator = (1 << (from_bits + to_bits - 1)) - 1
    for value in values:
        if value < 0 or value >> from_bits:
            return None
        accumulator = ((accumulator << from_bits) | value) & max_accumulator
        bit_count += from_bits
        while bit_count >= to_bits:
            bit_count -= to_bits
            result.append((accumulator >> bit_count) & max_value)
    if pad:
        if bit_count:
            result.append((accumulator << (to_bits - bit_count)) & max_value)
    elif bit_count >= from_bits or (
        bit_count and ((accumulator << (to_bits - bit_count)) & max_value)
    ):
        return None
    return result


def _valid_mainnet_segwit_address(address):
    if not 14 <= len(address) <= 74:
        return False
    if address.lower() != address and address.upper() != address:
        return False
    normalized = address.lower()
    separator = normalized.rfind("1")
    if separator != 2 or normalized[:separator] != "bc":
        return False
    data_text = normalized[separator + 1:]
    if len(data_text) < 7:
        return False
    try:
        data = [_BECH32_ALPHABET.index(char) for char in data_text]
    except ValueError:
        return False
    checksum = _bech32_polymod(_bech32_hrp_expand("bc") + data)
    if checksum == 1:
        encoding = "bech32"
    elif checksum == _BECH32M_CONST:
        encoding = "bech32m"
    else:
        return False
    payload = data[:-6]
    if not payload or payload[0] > 16:
        return False
    program = _convert_bits(payload[1:], 5, 8, pad=False)
    if program is None or not 2 <= len(program) <= 40:
        return False
    witness_version = payload[0]
    if witness_version == 0:
        return encoding == "bech32" and len(program) in (20, 32)
    return encoding == "bech32m"


def _valid_mainnet_base58_address(address):
    if not 26 <= len(address) <= 35:
        return False
    number = 0
    try:
        for char in address:
            number = number * 58 + _BASE58_ALPHABET.index(char)
    except ValueError:
        return False
    decoded = number.to_bytes((number.bit_length() + 7) // 8, "big")
    decoded = b"\x00" * (len(address) - len(address.lstrip("1"))) + decoded
    if len(decoded) != 25 or decoded[0] not in (0x00, 0x05):
        return False
    expected = hashlib.sha256(hashlib.sha256(decoded[:-4]).digest()).digest()[:4]
    return decoded[-4:] == expected


def normalize_bitcoin_mainnet_address(value):
    """Validate a checksummed Bitcoin mainnet payout address.

    Supports Base58Check P2PKH/P2SH plus Bech32 v0 and Bech32m v1+ witness
    addresses. Bech32 addresses are stored in their canonical lowercase form.
    """
    address = str(value or "").strip()
    if not address or re.search(r"[\s\x00-\x1f\x7f]", address):
        raise ValueError("A Bitcoin mainnet payout address is required.")
    if address.lower().startswith("bc1"):
        if _valid_mainnet_segwit_address(address):
            return address.lower()
    elif _valid_mainnet_base58_address(address):
        return address
    raise ValueError(
        "Invalid Bitcoin mainnet address or checksum (expected bc1..., 1..., or 3...)."
    )


def bitcoin_solo_pool_groups():
    """Return hosted-solo presets with independent, on-device pool failover."""
    return [
        {
            "name": "Braiins Bitcoin Solo",
            "coin": BITCOIN_COIN,
            "fee_pct": 0.5,
            "stratumURL": "solo.stratum.braiins.com",
            "stratumPort": 3333,
            "stratumUser": WALLET_PLACEHOLDER,
            "stratumPassword": "x",
            "fallbackStratumURL": "stratum.ckpool.org",
            "fallbackStratumPort": 3333,
            "fallbackStratumUser": WALLET_PLACEHOLDER,
            "fallbackStratumPassword": "x",
        },
        {
            "name": "Solo CKPool Bitcoin",
            "coin": BITCOIN_COIN,
            "fee_pct": 2.0,
            "stratumURL": "stratum.ckpool.org",
            "stratumPort": 3333,
            "stratumUser": WALLET_PLACEHOLDER,
            "stratumPassword": "x",
            "fallbackStratumURL": "solo.stratum.braiins.com",
            "fallbackStratumPort": 3333,
            "fallbackStratumUser": WALLET_PLACEHOLDER,
            "fallbackStratumPassword": "x",
        },
    ]


def build_bitcoin_solo_setup(config, address):
    """Build validated, idempotent BTC wallet/pool lists without other data loss."""
    if not isinstance(config, dict):
        raise ValueError("Configuration must be a dictionary.")
    normalized_address = normalize_bitcoin_mainnet_address(address)
    wallets = [
        copy.deepcopy(wallet)
        for wallet in (config.get("wallets") or [])
        if not (
            isinstance(wallet, dict)
            and str(wallet.get("coin") or "").strip().lower()
            == BITCOIN_COIN.lower()
        )
    ]
    wallets.append({"coin": BITCOIN_COIN, "address": normalized_address})

    managed_names = {name.lower() for name in BITCOIN_SOLO_POOL_GROUP_NAMES}
    pool_groups = [
        copy.deepcopy(group)
        for group in (config.get("pool_groups") or [])
        if not (
            isinstance(group, dict)
            and str(group.get("name") or "").strip().lower() in managed_names
        )
    ]
    pool_groups.extend(bitcoin_solo_pool_groups())
    return validate_wallets(wallets), validate_pool_groups(pool_groups)


def validate_wallets(wallets):
    """Validate and normalize the stored coin wallets (one address per coin)."""
    if not isinstance(wallets, list):
        raise ValueError("Wallets must be a list.")
    if len(wallets) > MAX_WALLETS:
        raise ValueError(f"At most {MAX_WALLETS} wallets are supported.")
    validated = []
    seen_coins = set()
    for index, wallet in enumerate(wallets, start=1):
        if not isinstance(wallet, dict):
            raise ValueError("Every wallet must be an object.")
        label = f"Wallet {index}"
        coin = _normalize_label(wallet.get("coin"), f"{label} coin name")
        if not coin:
            raise ValueError(f"{label} requires a coin name.")
        if len(coin) > 50:
            raise ValueError(f"{label} coin name must be at most 50 characters.")
        if coin.lower() in seen_coins:
            raise ValueError(f"Wallet coin names must be unique ({coin}).")
        seen_coins.add(coin.lower())
        address = str(wallet.get("address") or "").strip()
        if not address:
            raise ValueError(f"{label} requires a wallet address.")
        if len(address) > 200:
            raise ValueError(f"{label} address must be at most 200 characters.")
        if re.search(r"[\s\x00-\x1f\x7f]", address):
            raise ValueError(
                f"{label} address must not contain whitespace or control characters."
            )
        if coin.lower() == BITCOIN_COIN.lower():
            address = normalize_bitcoin_mainnet_address(address)
        validated.append({"coin": coin, "address": address})
    validated.sort(key=lambda w: w["coin"].lower())
    return validated


def _normalize_pool_host(value, field_name):
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field_name} is required.")
    try:
        return normalize_miner_host(text)
    except ValueError as exc:
        raise ValueError(
            f"{field_name} must be a plain IPv4 address or hostname "
            "(no scheme, port, or path)."
        ) from exc


def _normalize_pool_port(value, field_name):
    text = str(value if value is not None else "").strip()
    if not text:
        raise ValueError(f"{field_name} is required.")
    try:
        port = int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a whole number.") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{field_name} must be between 1 and 65535.")
    return port


def _normalize_pool_fee(value, field_name):
    text = str(value if value is not None else "").strip().rstrip("%").strip()
    if not text:
        return ""
    try:
        fee = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a number (percent).") from exc
    if not 0.0 <= fee <= 100.0:
        raise ValueError(f"{field_name} must be between 0 and 100.")
    return fee


def validate_pool_groups(groups):
    """Validate and normalize the named stratum pool presets.

    A group stores a primary pool and an optional fallback pool matching the
    two stratum slots AxeOS exposes.  Blank fallback fields mean the fallback
    mirrors the primary when the group is applied to a miner.  The returned
    list is ordered lowest-fee-first (unknown fees last) so the stored order
    is the priority order.
    """
    if not isinstance(groups, list):
        raise ValueError("Pool groups must be a list.")
    if len(groups) > MAX_POOL_GROUPS:
        raise ValueError(f"At most {MAX_POOL_GROUPS} pool groups are supported.")
    validated = []
    seen_names = set()
    for index, group in enumerate(groups, start=1):
        if not isinstance(group, dict):
            raise ValueError("Every pool group must be an object.")
        label = f"Pool group {index}"
        name = _normalize_label(group.get("name"), f"{label} name")
        if not name:
            raise ValueError(f"{label} requires a name.")
        if name.lower() in seen_names:
            raise ValueError(f"Pool group names must be unique ({name}).")
        seen_names.add(name.lower())
        coin = _normalize_label(group.get("coin"), f"{label} coin")
        if len(coin) > 50:
            raise ValueError(f"{label} coin name must be at most 50 characters.")
        entry = {
            "name": name,
            "coin": coin,
            "fee_pct": _normalize_pool_fee(
                group.get("fee_pct"), f"{label} pool fee"
            ),
            "stratumURL": _normalize_pool_host(
                group.get("stratumURL"), f"{label} primary stratum host"
            ),
            "stratumPort": _normalize_pool_port(
                group.get("stratumPort"), f"{label} primary stratum port"
            ),
            "stratumUser": _normalize_label(
                group.get("stratumUser"), f"{label} primary stratum user"
            ),
            "stratumPassword": _normalize_label(
                group.get("stratumPassword"), f"{label} primary stratum password"
            ),
            "fallbackStratumURL": "",
            "fallbackStratumPort": "",
            "fallbackStratumUser": _normalize_label(
                group.get("fallbackStratumUser"), f"{label} fallback stratum user"
            ),
            "fallbackStratumPassword": _normalize_label(
                group.get("fallbackStratumPassword"),
                f"{label} fallback stratum password",
            ),
        }
        if not entry["stratumUser"]:
            raise ValueError(
                f"{label} requires a stratum user (typically address.worker)."
            )
        fallback_url = str(group.get("fallbackStratumURL") or "").strip()
        if fallback_url:
            entry["fallbackStratumURL"] = _normalize_pool_host(
                fallback_url, f"{label} fallback stratum host"
            )
            entry["fallbackStratumPort"] = _normalize_pool_port(
                group.get("fallbackStratumPort"), f"{label} fallback stratum port"
            )
        elif (
            str(group.get("fallbackStratumPort") or "").strip()
            or entry["fallbackStratumUser"]
            or entry["fallbackStratumPassword"]
        ):
            raise ValueError(
                f"{label}: fallback settings require a fallback stratum host."
            )
        validated.append(entry)
    validated.sort(
        key=lambda g: (
            g["fee_pct"] == "",
            g["fee_pct"] if g["fee_pct"] != "" else 0.0,
            g["name"].lower(),
        )
    )
    return validated


def resolve_pool_group_user(group, config):
    """Substitute the {wallet} placeholder in a pool group's stratum users.

    Returns (resolved_group_copy, error_message).  Groups without the
    placeholder pass through unchanged.
    """
    resolved = dict(group if isinstance(group, dict) else {})
    users = [
        str(resolved.get("stratumUser") or ""),
        str(resolved.get("fallbackStratumUser") or ""),
    ]
    if not any(WALLET_PLACEHOLDER in user for user in users):
        return resolved, ""
    coin = str(resolved.get("coin") or "").strip()
    if not coin:
        return None, (
            f"the stratum user uses {WALLET_PLACEHOLDER} but the group has no coin set"
        )
    cfg = config if isinstance(config, dict) else {}
    wallet = next(
        (
            w for w in cfg.get("wallets", [])
            if isinstance(w, dict)
            and str(w.get("coin", "")).lower() == coin.lower()
        ),
        None,
    )
    address = str((wallet or {}).get("address") or "").strip()
    if not address:
        return None, f"no wallet is saved for coin '{coin}'"
    for key in ("stratumUser", "fallbackStratumUser"):
        if resolved.get(key):
            resolved[key] = str(resolved[key]).replace(WALLET_PLACEHOLDER, address)
    return resolved, ""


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
    """Return a strict uppercase, colon-delimited MAC or an empty string."""
    if not mac:
        return ""
    mac = str(mac).strip()
    compact_match = re.fullmatch(r"[0-9A-Fa-f]{12}", mac)
    separated_match = re.fullmatch(
        r"([0-9A-Fa-f]{2})([:-])([0-9A-Fa-f]{2})(?:\2[0-9A-Fa-f]{2}){4}",
        mac,
    )
    if compact_match:
        hex_only = mac
    elif separated_match:
        hex_only = re.sub(r"[:-]", "", mac)
    else:
        return ""
    return ":".join(hex_only[i:i+2] for i in range(0, 12, 2)).upper()


def canonical_device_id(mac: str, *, required: bool = False) -> str:
    """Return the durable MAC-only identity used by state and runtime layers."""
    normalized = _normalize_mac(mac)
    if not normalized:
        if required:
            raise ValueError(
                "A valid device MAC address is required for persistent miner control."
            )
        return ""
    return "mac:" + normalized.replace(":", "").lower()


def mac_from_device_id(value: str) -> str:
    """Return a normalized MAC from a canonical ``mac:<hex>`` identity."""
    match = re.fullmatch(r"(?i)mac:([0-9a-f]{12})", str(value or "").strip())
    return _normalize_mac(match.group(1)) if match else ""


def normalize_device_mac_reference(value: str) -> str:
    """Accept either a display MAC or canonical device ID and return the MAC."""
    return _normalize_mac(value) or mac_from_device_id(value)


def device_identity_slug(mac: str, *, required: bool = False) -> str:
    """Return the filesystem-safe representation of a canonical device identity."""
    normalized = _normalize_mac(mac)
    if not normalized:
        if required:
            raise ValueError(
                "A valid device MAC address is required for persistent miner state."
            )
        return ""
    return normalized.replace(":", "-")


def _find_miner_index(config: dict, miner_id: str):
    """Find miner index by MAC (preferred) or IP (fallback for legacy configs)."""
    if not config:
        return None
    miner_id = (miner_id or "").strip()
    if not miner_id:
        return None
    norm = normalize_device_mac_reference(miner_id)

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

    start_ip, end_ip, _ = validate_scan_range(start_ip, end_ip)
    discovered = []

    for ip in range(int(start_ip), int(end_ip) + 1):
        ip_str = str(ipaddress.IPv4Address(ip))
        try:
            response = requests.get(
                f"http://{ip_str}/api/system/info",
                timeout=1,
                allow_redirects=False,
            )
            if response.status_code == 200:
                miner_info = response.json()
                if not isinstance(miner_info, dict):
                    continue
                mac = _normalize_mac(miner_info.get("macAddr") or miner_info.get("mac") or "")
                try:
                    model = _normalize_label(
                        _derive_type_from_info(miner_info), "device type", "Unknown"
                    )
                except ValueError:
                    model = "Unknown"
                try:
                    default_nickname = _normalize_label(
                        miner_info.get("hostname"),
                        "device hostname",
                        f"Miner-{ip_str}",
                    )
                except ValueError:
                    default_nickname = f"Miner-{ip_str}"
                discovered.append({
                    "ip": ip_str,
                    "mac": mac,
                    "type": model,
                    "default_nickname": default_nickname,
                })

        except (requests.exceptions.RequestException, ValueError):
            continue

    detected_miners = []

    def merge_discovered(config):
        for found in discovered:
            mac = found["mac"]
            ip_str = found["ip"]
            owner = _find_miner_index(config, ip_str)
            existing_idx = (
                _find_miner_index(config, mac)
                if mac
                else owner
            )
            if owner is not None and owner != existing_idx:
                if config["miners"][owner].get("mac") or existing_idx is not None:
                    # Never merge the configuration of a different board at a reused IP.
                    continue
                existing_idx = owner
            if existing_idx is not None:
                existing = config["miners"][existing_idx]
                existing["ip"] = ip_str
                if mac and not existing.get("mac"):
                    existing["mac"] = mac
                    existing["device_id"] = canonical_device_id(mac)
                if str(existing.get("type", "Unknown")).strip().lower() == "unknown":
                    existing["type"] = found["type"]
                if not existing.get("nickname"):
                    existing["nickname"] = found["default_nickname"]
                print(
                    f"Detected known miner {existing.get('nickname') or ip_str} "
                    f"({mac or ip_str}) at {ip_str}"
                )
                continue

            new_miner = _new_miner(
                found["type"], ip_str, found["default_nickname"], mac
            )
            config["miners"].append(new_miner)
            detected_miners.append(copy.deepcopy(new_miner))
            print(
                f"Detected miner: {found['type']} at {ip_str} (MAC {mac or 'unknown'}), "
                f"added as {found['default_nickname']}"
            )

    if discovered:
        mutate_config(merge_discovered)

    return detected_miners

def load_config(strict=False):
    """Load configuration settings from config.json."""
    global _last_good_config
    with _config_lock:
        if not os.path.exists(CONFIG_FILE):
            save_config(get_default_config())

        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as file:
                cfg = json.load(file)
            if not isinstance(cfg, dict):
                raise ValueError("The configuration root must be a JSON object.")

            # Ensure new keys exist (non-destructive defaults)
            defaults = get_default_config()
            changed = False
            for k, v in defaults.items():
                if k not in cfg:
                    cfg[k] = copy.deepcopy(v)
                    changed = True

            if not isinstance(cfg.get("miners"), list):
                raise ValueError("The 'miners' configuration value must be a list.")

            if not isinstance(cfg.get("pool_groups"), list):
                raise ValueError("The 'pool_groups' configuration value must be a list.")

            if not isinstance(cfg.get("wallets"), list):
                raise ValueError("The 'wallets' configuration value must be a list.")

            # Normalize miner MACs if present
            for m in cfg.get("miners", []):
                if not isinstance(m, dict):
                    raise ValueError("Every miner configuration entry must be an object.")
                if "mac" in m and m.get("mac"):
                    normalized_mac = _normalize_mac(m.get("mac"))
                    if normalized_mac != m.get("mac"):
                        m["mac"] = normalized_mac
                        changed = True
                    expected_device_id = canonical_device_id(normalized_mac)
                    if m.get("device_id") != expected_device_id:
                        m["device_id"] = expected_device_id
                        changed = True
                elif "device_id" not in m:
                    m["device_id"] = ""
                    changed = True
                if "mode" not in m:
                    m["mode"] = str(
                        cfg.get("hypertune_mode", "observe") or "observe"
                    ).strip().lower()
                    changed = True
                if not isinstance(m.get("policy_overrides"), dict):
                    m["policy_overrides"] = {}
                    changed = True
                # Per-miner defaults (non-destructive)
                if m.get("max_error_pct") in (None, ""):
                    m["max_error_pct"] = DEFAULT_MAX_ERROR_PCT
                    changed = True
                for recovery_key in ("recovery_freq", "recovery_volt"):
                    if recovery_key not in m:
                        m[recovery_key] = ""
                        changed = True
            if changed:
                save_config(cfg)
            _last_good_config = copy.deepcopy(cfg)
            return copy.deepcopy(cfg)
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"Unable to load {CONFIG_FILE}: {exc}") from exc
            # Never overwrite the config file here: a torn/concurrent read would
            # otherwise wipe every configured miner. Fall back to the last good
            # copy from this process, or defaults, without writing to disk.
            if _last_good_config is not None:
                print(f"Warning: config.json unreadable ({exc}); using last known good config.")
                return copy.deepcopy(_last_good_config)
            print(f"Warning: config.json unreadable ({exc}); using defaults (not persisted).")
            return get_default_config()


def save_config(config):
    """Save configuration settings to config.json (atomic write)."""
    global _last_good_config
    if not isinstance(config, dict):
        raise ValueError("Configuration must be a dictionary.")

    with _config_lock:
        config_dir = os.path.dirname(os.path.abspath(CONFIG_FILE))
        os.makedirs(config_dir, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=config_dir,
                prefix=f".{os.path.basename(CONFIG_FILE)}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                json.dump(config, tmp_file, indent=4, allow_nan=False)
                tmp_file.write("\n")
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            try:
                os.replace(tmp_path, CONFIG_FILE)
                tmp_path = None
            except OSError as exc:
                # A single-file Docker bind mount cannot be replaced on Linux.
                # Retain compatibility with a locked direct rewrite in that case.
                if exc.errno not in {
                    errno.EACCES,
                    errno.EBUSY,
                    errno.EPERM,
                    errno.EXDEV,
                }:
                    raise
                with open(CONFIG_FILE, "w", encoding="utf-8") as config_file:
                    json.dump(config, config_file, indent=4, allow_nan=False)
                    config_file.write("\n")
                    config_file.flush()
                    os.fsync(config_file.fileno())

            _last_good_config = copy.deepcopy(config)
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except FileNotFoundError:
                    pass


def mutate_config(mutator):
    """Atomically load, mutate, and save config within this process."""
    if not callable(mutator):
        raise TypeError("mutator must be callable")
    with _config_lock:
        config = load_config(strict=True)
        result = mutator(config)
        save_config(config)
        return result


def get_default_config():
    return {
        "voltage_step": 10,
        "frequency_step": 5,
        "monitor_interval": 5,
        "default_target_temp": 50,
        "temp_tolerance": 2,
        # Long observation windows reduce pool/share luck and thermal-transient
        # noise. Existing user configs retain their configured value.
        "refresh_interval": 180,
        "autotune_settle_time": 30,
        # Noise-aware, reversible frontier optimizer. The ordinary frequency_step
        # remains the smallest physical clock step; the optimizer shrinks from the
        # coarse step to that value after a marginal-gain reversal.
        "hypertune_enabled": True,
        # Disable when cooling is powered externally and AxeOS fan readings
        # do not describe the physical fan. Thermal/electrical limits still apply.
        "fan_telemetry_enabled": True,
        # A headless deployment can opt into starting all enabled miners whenever
        # its controller process starts. Keep the library default off so opening
        # the web UI alone never begins writing settings unexpectedly.
        "headless_autostart_autotune": False,
        # A fresh headless controller may release recovery holds created by
        # exhausted automatic retry/crash budgets before starting workers. The
        # failed-profile constraints and cooldown remain authoritative; explicit
        # hardware/manual holds still require operator review.
        "headless_clear_recovery_lockout_on_startup": False,
        # New installations begin with passive evidence collection. Commission
        # performs bounded lower-frequency reversibility checks; active enables
        # full maximum-TH and efficiency exploration.
        "hypertune_mode": "observe",
        "hypertune_efficiency_enabled": True,
        # Opt-in, per-board staged frequency comparisons for verified Gamma 601s.
        "hypertune_sustained_search_enabled": False,
        "hypertune_recovery_resume_tuning": True,
        "hypertune_supply_revision": 1,
        "hypertune_cooling_profile": "default",
        "hypertune_coarse_frequency_step_mhz": 25,
        "hypertune_voltage_step_mv": 5,
        # 0 = a voltage climb is bounded only by max_volt and the safety gates.
        "hypertune_max_voltage_climb_mv": 0,
        "hypertune_challenger_confirmations": 2,
        "hypertune_qualification_windows": 3,
        "hypertune_noise_floor_pct": 0.5,
        "hypertune_efficiency_hashrate_tolerance_pct": 0.0,
        # A zero business tolerance still needs a statistical non-inferiority
        # margin so ordinary pool/share noise cannot make efficiency comparison
        # mathematically impossible.
        "hypertune_efficiency_noninferiority_margin_pct": 0.5,
        # Park the maximum until the per-device hardening registry has completed
        # its soak and planned restart qualification.
        "hypertune_maximum_soak_enabled": True,
        "hypertune_maximum_soak_require_restart_qualification": True,
        "hypertune_error_warning_pct": 0.05,
        "hypertune_temperature_guardband_c": 2.0,
        "hypertune_vr_temperature_guardband_c": 2.0,
        "hypertune_max_temperature_slope_c_per_min": 0.25,
        "hypertune_max_vr_temperature_slope_c_per_min": 0.25,
        "hypertune_structured_logging_enabled": True,
        "hypertune_capture_active_samples": False,
        "hypertune_event_queue_size": 5000,
        "hypertune_log_rotate_mb": 25.0,
        "hypertune_log_retention_days": 30,
        "hypertune_incident_buffer_seconds": 1200,
        "hypertune_incident_coalescing_enabled": True,
        "hypertune_incident_coalesce_seconds": 3600,
        "hypertune_incident_repeat_snapshot_every": 12,
        "hypertune_daily_summary_enabled": True,
        "hypertune_daily_summary_interval_seconds": 300,
        "hypertune_setting_verify_timeout_seconds": 30,
        "hypertune_commission_baseline_windows": 2,
        "hypertune_commission_frequency_step_mhz": 5,
        "hypertune_commission_confirmations": 2,
        "hypertune_commission_max_duration_seconds": 7200,
        # Active mode is gated by a recent, durable commissioning receipt.  A
        # passed at-floor commission establishes a small anchor above the
        # firmware recovery point; Active bridges from there in evidence-backed
        # steps instead of jumping to the configured tuning start.
        "hypertune_require_commission_for_active": True,
        # A real crash still revokes the old receipt, but Active may perform the
        # same bounded reversible Commission check itself after verified recovery
        # and cooldown. Other missing/expired/invalid receipts remain manual gates.
        "hypertune_auto_recommission_after_crash": True,
        "hypertune_auto_recommission_retry_seconds": 1800,
        "hypertune_auto_recommission_max_retry_seconds": 21600,
        "hypertune_commission_receipt_max_age_hours": 168,
        "hypertune_bridge_frequency_step_mhz": 5,
        # AxeOS fan duty is the temperature PID's cooling demand, not a direct
        # ASIC safety limit.  At high demand, continue exploring only in small
        # steps with stricter direct telemetry gates and more evidence.
        "hypertune_cooling_pressure_enabled": True,
        "hypertune_cooling_pressure_fan_pct": 90.0,
        "hypertune_cooling_pressure_frequency_step_mhz": 5,
        "hypertune_cooling_pressure_voltage_step_mv": 5,
        "hypertune_cooling_pressure_extra_confirmations": 1,
        "hypertune_cooling_pressure_temperature_guardband_c": 6.0,
        "hypertune_cooling_pressure_vr_temperature_guardband_c": 10.0,
        "hypertune_cooling_pressure_max_temperature_slope_c_per_min": 0.05,
        "hypertune_cooling_pressure_max_vr_temperature_slope_c_per_min": 0.05,
        "hypertune_cooling_pressure_max_power_fraction": 0.95,
        "hypertune_cooling_pressure_min_fan_rpm": 500.0,
        # Domain-aware timing-margin diagnosis. Instability evidence (ASIC
        # errors, domain collapse, or poor yield) is evaluated separately from
        # the hard thermal/electrical gates which authorize a bounded VCORE
        # experiment.
        "hypertune_timing_margin_enabled": True,
        "hypertune_timing_voltage_step_mv": 5,
        "hypertune_timing_max_voltage_boost_mv": 25,
        "hypertune_timing_max_no_improvement_steps": 2,
        "hypertune_timing_confirmation_windows": 2,
        "hypertune_timing_error_trigger_windows": 1,
        "hypertune_timing_domain_trigger_windows": 1,
        "hypertune_timing_yield_trigger_windows": 2,
        "hypertune_timing_retry_cooldown_seconds": 3600,
        "hypertune_timing_retry_max_cooldown_seconds": 86400,
        "hypertune_timing_retry_backoff_multiplier": 4.0,
        "hypertune_bridge_frontier_handoff_failures": 2,
        "hypertune_timing_evidence_ttl_seconds": 86400,
        "hypertune_timing_learned_floor_ttl_seconds": 2592000,
        "hypertune_timing_max_records": 500,
        "hypertune_timing_min_domain_ratio": 0.50,
        "hypertune_timing_collapse_domain_ratio": 0.20,
        "hypertune_timing_collapse_window_fraction": 0.50,
        "hypertune_timing_min_expected_yield_ratio": 0.80,
        "hypertune_timing_material_error_improvement_pct": 25.0,
        "hypertune_timing_material_domain_improvement": 0.10,
        "hypertune_timing_material_hashrate_improvement_pct": 0.50,
        "hypertune_timing_temperature_guardband_c": 4.0,
        "hypertune_timing_vr_temperature_guardband_c": 4.0,
        "hypertune_timing_max_power_fraction": 0.95,
        "hypertune_timing_max_fan_pct": 90.0,
        "hypertune_timing_min_actual_voltage_delta_mv": 2.0,
        "hypertune_timing_environment_retry_delta_c": 5.0,
        # VCORE changes receive a thermal-settling interval. Hard safety and
        # runaway-slope gates remain active; strict steady-state slope
        # qualification begins only after settling.
        "hypertune_timing_settling_windows": 2,
        "hypertune_timing_settling_max_temperature_slope_c_per_min": 0.75,
        "hypertune_timing_settling_max_vr_temperature_slope_c_per_min": 1.0,
        "hypertune_timing_thermal_regression_windows": 4,
        "hypertune_timing_aba_verification_enabled": True,
        "hypertune_timing_domain_max_boost_mv": 0,
        "hypertune_timing_max_episode_seconds": 1200,
        "hypertune_timing_max_episode_voltage_steps": 5,
        "hypertune_timing_diagnostic_window_seconds": 60,
        "hypertune_timing_qualification_window_seconds": 180,
        "hypertune_timing_min_recovery_domain_ratio": 0.80,
        "hypertune_timing_min_recovery_yield_ratio": 0.90,
        "hypertune_timing_domain_reapproach_enabled": True,
        # Long-horizon, per-device accreditation. A frontier winner is only a
        # candidate until it has survived a continuous soak, independent days,
        # planned restart verification, and (for automatic restoration) a
        # guarded modeled-weather match.
        "hardened_profiles_enabled": True,
        "hardened_profile_min_eligible_windows": 120,
        "hardened_profile_min_recent_eligible_windows": 3,
        "hardened_profile_soak_hours": 24.0,
        "hardened_profile_required_distinct_days": 2,
        "hardened_profile_required_restart_tests": 2,
        "hardened_profile_post_restart_soak_seconds": 900,
        "hardened_profile_restart_reconnect_timeout_seconds": 600,
        # Automatic restart tests are deliberately opt-in for new installs.
        # They are enabled in this deployment's config after explicit approval.
        "hardened_profile_auto_restart_tests_enabled": False,
        "hardened_profile_restart_test_interval_seconds": 21600,
        "hardened_profile_max_network_gap_seconds": 900,
        "hardened_profile_failure_probation_seconds": 86400,
        "hardened_profile_recovery_soak_seconds": 1800,
        "hardened_profile_weather_guardband_c": 2.0,
        "hardened_profile_min_weather_span_c": 10.0,
        "hardened_profile_require_weather_match": True,
        "hardened_profile_max_age_days": 90.0,
        "hardened_profile_restore_enabled": True,
        "hardened_profile_restore_step_mhz": 25,
        "hardened_profile_restore_voltage_step_mv": 10,
        "hardened_profile_restore_min_level": "restart_qualified",
        "hardened_profile_min_expected_yield_ratio": 0.85,
        "hardened_profile_min_domain_ratio": 0.50,
        # Hashrate-drop based undervoltage detection (configurable)
        "hashrate_drop_threshold_pct": 1.0,
        "hashrate_drop_consecutive_sample_sets": 5,
        # Historical CSV selector used by the manual Apply Best action. Live
        # hypertuning always qualifies maximum throughput first, then efficiency.
        "autotune_goal": "best_hashrate",
        "enforce_safe_pairing": True,
        "daily_reset_enabled": False,
        "daily_reset_time": "03:00",
        "flatline_detection_enabled": True,
        "flatline_hashrate_repeat_count": 5,
        # Fault-aware crash recovery. Per-miner recovery_freq/recovery_volt may
        # override the device-reported ASIC defaults; blanks use those defaults.
        "crash_recovery_enabled": True,
        "recovery_safe_start_enabled": True,
        "recovery_startup_soak_seconds": 120,
        "recovery_zero_hash_seconds": 30,
        "recovery_api_failure_threshold": 3,
        "recovery_verify_seconds": 120,
        "recovery_boot_timeout_seconds": 300,
        "recovery_cooldown_seconds": 1800,
        "recovery_max_restarts": 2,
        "recovery_restart_window_seconds": 3600,
        "recovery_max_crashes": 3,
        "recovery_derate_step_mhz": 50,
        "recovery_quarantine_seconds": 86400,
        "recovery_poll_seconds": 5,
        "recovery_min_input_voltage_mv": 4750.0,
        "recovery_min_hashrate_ratio": 0.50,
        # Verified Gamma 601 output-current guards; these never alter the TPS546
        # hardware warning/trip registers and may only be lowered by operators.
        "regulator_current_warning_a": GAMMA_WARNING_A,
        "regulator_current_hard_limit_a": DEFAULT_CURRENT_TRIP_A,
        # Pool share-flow watch: restart a healthy-looking miner whose shares
        # the pool has stopped accepting (stratum-session desync).
        "recovery_share_stall_enabled": True,
        "recovery_share_stall_seconds": 1800,
        "recovery_share_reject_storm_count": 12,
        # After this many consecutive share stalls with no accepted share in
        # between, stop rebooting into the same broken pool and fail over to
        # the best healthy pool group for the miner's current coin.
        "recovery_share_stall_failover_enabled": True,
        "recovery_share_stall_failover_after": 2,
        # Outbound webhook alerts (share stalls, pool health transitions,
        # miner offline, block-level shares). Blank URL disables sending.
        "alerts_enabled": True,
        "alert_webhook_url": "",
        "alert_webhook_format": "json",
        # Outdoor conditions are an advisory environmental proxy. Exact
        # coordinates override postal-code geocoding when both are supplied.
        "weather_tracking_enabled": True,
        "weather_provider": "open_meteo",
        "weather_postal_code": "",
        "weather_country_code": "US",
        "weather_latitude": "",
        "weather_longitude": "",
        "weather_poll_seconds": 900,
        "weather_max_age_seconds": 3600,
        # Fault-specific adaptive constraints retain the legacy runtime cap as
        # a compatibility boundary while allowing evidence-gated relaxation.
        "recovery_policy_mode": "adaptive",
        "recovery_probation_healthy_windows": 3,
        "recovery_probation_release_step_mhz": 5,
        "recovery_regulator_alternate_voltage_delta_mv": 25,
        "recovery_zero_hash_quarantine_seconds": 3600,
        "recovery_unexpected_reset_quarantine_seconds": 21600,
        "recovery_recurrence_window_seconds": 86400,
        "recovery_escalation_containment_seconds": 21600,
        "recovery_environment_cooler_margin_c": 5.0,
        # Named stratum pool presets that can be applied to a miner from the
        # Pools tab.  Applying one rewrites the miner's primary/fallback
        # stratum settings and reboots it.
        "pool_groups": [],
        "pool_health_check_enabled": True,
        "pool_health_check_interval_seconds": 3600,
        # Coin wallets referenced by pool groups: a group's stratum user may
        # contain the {wallet} placeholder, replaced at test/apply time with
        # the address of the wallet matching the group's coin.
        "wallets": [],
        "miners": []
    }


def _new_miner(miner_type, ip, nickname="", mac=""):
    normalized_mac = _normalize_mac(mac)
    return {
        "nickname": nickname,
        "type": miner_type,
        "ip": ip,
        "mac": normalized_mac,
        "device_id": canonical_device_id(normalized_mac),
        "mode": "observe",
        "policy_overrides": {},
        "min_freq": "",
        "max_freq": "",
        "start_freq": "",
        "min_volt": "",
        "max_volt": "",
        "start_volt": "",
        "max_temp": "",
        "max_watts": "",
        "hard_max_watts": "",
        "max_vr_temp": "",
        "max_error_pct": DEFAULT_MAX_ERROR_PCT,
        "target_hashrate": "",
        "recovery_freq": "",
        "recovery_volt": "",
        "enabled": False,
    }


_INTEGER_SETTINGS = {
    "hypertune_supply_revision": (1, 1000000),
    "voltage_step": (1, 1000),
    "frequency_step": (1, 1000),
    "monitor_interval": (1, 3600),
    "refresh_interval": (5, 86400),
    "autotune_settle_time": (0, 3600),
    "hypertune_coarse_frequency_step_mhz": (1, 1000),
    "hypertune_voltage_step_mv": (1, 1000),
    "hypertune_max_voltage_climb_mv": (0, 1000),
    "hypertune_challenger_confirmations": (1, 20),
    "hypertune_qualification_windows": (1, 1000),
    "hypertune_event_queue_size": (10, 1000000),
    "hypertune_log_retention_days": (1, 3650),
    "hypertune_incident_buffer_seconds": (60, 86400),
    "hypertune_incident_coalesce_seconds": (0, 604800),
    "hypertune_incident_repeat_snapshot_every": (1, 100000),
    "hypertune_daily_summary_interval_seconds": (30, 86400),
    "hypertune_setting_verify_timeout_seconds": (5, 600),
    "hypertune_commission_baseline_windows": (1, 100),
    "hypertune_commission_frequency_step_mhz": (1, 1000),
    "hypertune_commission_confirmations": (1, 20),
    "hypertune_commission_max_duration_seconds": (60, 86400),
    "hypertune_auto_recommission_retry_seconds": (60, 604800),
    "hypertune_auto_recommission_max_retry_seconds": (60, 2592000),
    "hypertune_commission_receipt_max_age_hours": (1, 8760),
    "hypertune_bridge_frequency_step_mhz": (1, 100),
    "hypertune_cooling_pressure_frequency_step_mhz": (1, 100),
    "hypertune_cooling_pressure_voltage_step_mv": (1, 250),
    "hypertune_cooling_pressure_extra_confirmations": (0, 20),
    "hypertune_timing_voltage_step_mv": (1, 250),
    "hypertune_timing_max_voltage_boost_mv": (1, 500),
    "hypertune_timing_max_no_improvement_steps": (0, 20),
    "hypertune_timing_confirmation_windows": (1, 20),
    "hypertune_timing_error_trigger_windows": (1, 20),
    "hypertune_timing_domain_trigger_windows": (1, 20),
    "hypertune_timing_yield_trigger_windows": (1, 20),
    "hypertune_timing_retry_cooldown_seconds": (0, 2592000),
    "hypertune_timing_retry_max_cooldown_seconds": (0, 2592000),
    "hypertune_bridge_frontier_handoff_failures": (1, 100),
    "hypertune_timing_settling_windows": (0, 100),
    "hypertune_timing_thermal_regression_windows": (2, 100),
    "hypertune_timing_evidence_ttl_seconds": (60, 2592000),
    "hypertune_timing_learned_floor_ttl_seconds": (60, 31536000),
    "hypertune_timing_max_records": (10, 100000),
    "hypertune_timing_domain_max_boost_mv": (0, 50),
    "hypertune_timing_max_episode_seconds": (60, 1800),
    "hypertune_timing_max_episode_voltage_steps": (1, 10),
    "hypertune_timing_diagnostic_window_seconds": (60, 90),
    "hypertune_timing_qualification_window_seconds": (180, 3600),
    "hardened_profile_min_eligible_windows": (1, 1000000),
    "hardened_profile_min_recent_eligible_windows": (1, 1000),
    "hardened_profile_required_distinct_days": (1, 3660),
    "hardened_profile_required_restart_tests": (0, 100),
    "hardened_profile_post_restart_soak_seconds": (0, 86400),
    "hardened_profile_restart_reconnect_timeout_seconds": (30, 7200),
    "hardened_profile_restart_test_interval_seconds": (0, 2592000),
    "hardened_profile_max_network_gap_seconds": (0, 86400),
    "hardened_profile_failure_probation_seconds": (0, 31536000),
    "hardened_profile_recovery_soak_seconds": (0, 86400),
    "hardened_profile_restore_step_mhz": (1, 1000),
    "hardened_profile_restore_voltage_step_mv": (1, 1000),
    "hashrate_drop_consecutive_sample_sets": (1, 1000),
    "flatline_hashrate_repeat_count": (2, 1000),
    "recovery_zero_hash_seconds": (5, 3600),
    "recovery_startup_soak_seconds": (0, 3600),
    "recovery_api_failure_threshold": (1, 1000),
    "recovery_verify_seconds": (10, 3600),
    "recovery_boot_timeout_seconds": (30, 7200),
    "recovery_cooldown_seconds": (0, 604800),
    "recovery_max_restarts": (1, 100),
    "recovery_restart_window_seconds": (60, 604800),
    "recovery_max_crashes": (1, 100),
    "recovery_derate_step_mhz": (5, 1000),
    "recovery_quarantine_seconds": (60, 2592000),
    "recovery_poll_seconds": (1, 60),
    "recovery_share_stall_seconds": (120, 86400),
    "recovery_share_reject_storm_count": (3, 100000),
    "recovery_share_stall_failover_after": (1, 20),
    "pool_health_check_interval_seconds": (300, 86400),
    "weather_poll_seconds": (300, 86400),
    "weather_max_age_seconds": (900, 86400),
    "recovery_probation_healthy_windows": (1, 100),
    "recovery_probation_release_step_mhz": (1, 100),
    "recovery_regulator_alternate_voltage_delta_mv": (0, 250),
    "recovery_zero_hash_quarantine_seconds": (60, 604800),
    "recovery_unexpected_reset_quarantine_seconds": (60, 604800),
    "recovery_recurrence_window_seconds": (60, 2592000),
    "recovery_escalation_containment_seconds": (60, 2592000),
}
_FLOAT_SETTINGS = {
    "default_target_temp": (1.0, 150.0),
    "temp_tolerance": (0.0, 100.0),
    "hashrate_drop_threshold_pct": (0.0, 100.0),
    "recovery_min_input_voltage_mv": (3000.0, 6000.0),
    "recovery_min_hashrate_ratio": (0.05, 1.0),
    "regulator_current_warning_a": (1.0, GAMMA_WARNING_A),
    "regulator_current_hard_limit_a": (1.0, GAMMA_FAULT_A),
    "hypertune_noise_floor_pct": (0.0, 25.0),
    "hypertune_efficiency_hashrate_tolerance_pct": (0.0, 25.0),
    "hypertune_efficiency_noninferiority_margin_pct": (0.0, 25.0),
    "hypertune_error_warning_pct": (0.0, 100.0),
    "hypertune_temperature_guardband_c": (0.0, 50.0),
    "hypertune_vr_temperature_guardband_c": (0.0, 50.0),
    "hypertune_max_temperature_slope_c_per_min": (0.0, 100.0),
    "hypertune_max_vr_temperature_slope_c_per_min": (0.0, 100.0),
    "hypertune_cooling_pressure_fan_pct": (0.0, 100.0),
    "hypertune_cooling_pressure_temperature_guardband_c": (0.0, 50.0),
    "hypertune_cooling_pressure_vr_temperature_guardband_c": (0.0, 50.0),
    "hypertune_cooling_pressure_max_temperature_slope_c_per_min": (0.0, 100.0),
    "hypertune_cooling_pressure_max_vr_temperature_slope_c_per_min": (0.0, 100.0),
    "hypertune_cooling_pressure_max_power_fraction": (0.01, 1.0),
    "hypertune_cooling_pressure_min_fan_rpm": (0.0, 100000.0),
    "hypertune_timing_min_domain_ratio": (0.0, 1.0),
    "hypertune_timing_collapse_domain_ratio": (0.0, 1.0),
    "hypertune_timing_collapse_window_fraction": (0.0, 1.0),
    "hypertune_timing_min_expected_yield_ratio": (0.0, 1.0),
    "hypertune_timing_material_error_improvement_pct": (0.0, 100.0),
    "hypertune_timing_material_domain_improvement": (0.0, 1.0),
    "hypertune_timing_material_hashrate_improvement_pct": (0.0, 100.0),
    "hypertune_timing_temperature_guardband_c": (0.0, 50.0),
    "hypertune_timing_vr_temperature_guardband_c": (0.0, 50.0),
    "hypertune_timing_max_power_fraction": (0.01, 1.0),
    "hypertune_timing_max_fan_pct": (0.0, 100.0),
    "hypertune_timing_min_actual_voltage_delta_mv": (0.0, 100.0),
    "hypertune_timing_environment_retry_delta_c": (0.0, 50.0),
    "hypertune_timing_retry_backoff_multiplier": (1.0, 100.0),
    "hypertune_timing_settling_max_temperature_slope_c_per_min": (0.0, 100.0),
    "hypertune_timing_settling_max_vr_temperature_slope_c_per_min": (0.0, 100.0),
    "hypertune_timing_min_recovery_domain_ratio": (0.80, 1.0),
    "hypertune_timing_min_recovery_yield_ratio": (0.90, 1.0),
    "hardened_profile_soak_hours": (0.0, 8760.0),
    "hardened_profile_weather_guardband_c": (0.0, 50.0),
    "hardened_profile_min_weather_span_c": (0.0, 100.0),
    "hardened_profile_max_age_days": (0.0, 3650.0),
    "hardened_profile_min_expected_yield_ratio": (0.0, 1.0),
    "hardened_profile_min_domain_ratio": (0.0, 1.0),
    "hypertune_log_rotate_mb": (0.001, 10240.0),
    "weather_latitude": (-90.0, 90.0),
    "weather_longitude": (-180.0, 180.0),
    "recovery_environment_cooler_margin_c": (0.0, 30.0),
}
_BOOLEAN_SETTINGS = {
    "hypertune_recovery_resume_tuning",
    "fan_telemetry_enabled",
    "enforce_safe_pairing",
    "daily_reset_enabled",
    "flatline_detection_enabled",
    "crash_recovery_enabled",
    "recovery_safe_start_enabled",
    "recovery_share_stall_enabled",
    "recovery_share_stall_failover_enabled",
    "pool_health_check_enabled",
    "alerts_enabled",
    "hypertune_enabled",
    "headless_autostart_autotune",
    "headless_clear_recovery_lockout_on_startup",
    "hypertune_efficiency_enabled",
    "hypertune_sustained_search_enabled",
    "hypertune_maximum_soak_enabled",
    "hypertune_maximum_soak_require_restart_qualification",
    "hypertune_structured_logging_enabled",
    "hypertune_capture_active_samples",
    "hypertune_incident_coalescing_enabled",
    "hypertune_daily_summary_enabled",
    "hypertune_require_commission_for_active",
    "hypertune_auto_recommission_after_crash",
    "hypertune_cooling_pressure_enabled",
    "hypertune_timing_margin_enabled",
    "hypertune_timing_aba_verification_enabled",
    "hypertune_timing_domain_reapproach_enabled",
    "hardened_profiles_enabled",
    "hardened_profile_auto_restart_tests_enabled",
    "hardened_profile_require_weather_match",
    "hardened_profile_restore_enabled",
    "weather_tracking_enabled",
}


PER_DEVICE_POLICY_KEYS = frozenset(
    {
        "fan_telemetry_enabled",
        "voltage_step",
        "frequency_step",
        "temp_tolerance",
        "refresh_interval",
        "autotune_settle_time",
        "hashrate_drop_threshold_pct",
        "hashrate_drop_consecutive_sample_sets",
        "flatline_detection_enabled",
        "flatline_hashrate_repeat_count",
        "enforce_safe_pairing",
        "crash_recovery_enabled",
        "recovery_safe_start_enabled",
        "recovery_startup_soak_seconds",
        "recovery_zero_hash_seconds",
        "recovery_api_failure_threshold",
        "recovery_verify_seconds",
        "recovery_boot_timeout_seconds",
        "recovery_cooldown_seconds",
        "recovery_max_restarts",
        "recovery_restart_window_seconds",
        "recovery_max_crashes",
        "recovery_derate_step_mhz",
        "recovery_quarantine_seconds",
        "recovery_poll_seconds",
        "recovery_min_input_voltage_mv",
        "recovery_min_hashrate_ratio",
        "regulator_current_warning_a",
        "regulator_current_hard_limit_a",
        "recovery_share_stall_enabled",
        "recovery_share_stall_seconds",
        "recovery_share_reject_storm_count",
        "recovery_policy_mode",
        "recovery_probation_healthy_windows",
        "recovery_probation_release_step_mhz",
        "recovery_regulator_alternate_voltage_delta_mv",
        "recovery_zero_hash_quarantine_seconds",
        "recovery_unexpected_reset_quarantine_seconds",
        "recovery_recurrence_window_seconds",
        "recovery_escalation_containment_seconds",
        "recovery_environment_cooler_margin_c",
    }
    | {
        key
        for key in (
            set(_INTEGER_SETTINGS)
            | set(_FLOAT_SETTINGS)
            | _BOOLEAN_SETTINGS
            | {
                "hypertune_cooling_profile",
                "recovery_policy_mode",
                "hardened_profile_restore_min_level",
            }
        )
        if key.startswith(("hypertune_", "hardened_"))
    }
)


def global_setting_constraints():
    """Expose the same bounds as the validator without reading any user's configuration."""
    numeric = {
        key: {"minimum": low, "maximum": high, "kind": kind}
        for kind, settings in (("integer", _INTEGER_SETTINGS), ("number", _FLOAT_SETTINGS))
        for key, (low, high) in settings.items()
    }
    return {**numeric, **{key: {"kind": "boolean"} for key in _BOOLEAN_SETTINGS}}


def validate_global_settings(settings, *, per_device=False):
    """Validate a partial set of writable global settings."""
    if not isinstance(settings, dict):
        raise ValueError("Settings payload must be a JSON object.")

    validated = {}
    allowed = (
        set(_INTEGER_SETTINGS)
        | set(_FLOAT_SETTINGS)
        | _BOOLEAN_SETTINGS
        | {
            "daily_reset_time",
            "autotune_goal",
            "hypertune_cooling_profile",
            "hypertune_mode",
            "weather_provider",
            "weather_postal_code",
            "weather_country_code",
            "recovery_policy_mode",
            "hardened_profile_restore_min_level",
            "alert_webhook_url",
            "alert_webhook_format",
        }
    )
    unknown = set(settings) - allowed
    if unknown:
        names = ", ".join(sorted(unknown))
        raise ValueError(f"Unknown or read-only setting(s): {names}.")

    for key, (minimum, maximum) in _INTEGER_SETTINGS.items():
        if key not in settings:
            continue
        value = settings[key]
        if isinstance(value, bool):
            raise ValueError(f"{key} must be an integer.")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{key} must be an integer.")
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer.") from exc
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}.")
        validated[key] = value

    for key, (minimum, maximum) in _FLOAT_SETTINGS.items():
        if key not in settings:
            continue
        if per_device and key == "regulator_current_warning_a":
            maximum = GAMMA_EXTENDED_WARNING_A
        value = settings[key]
        if key in {"weather_latitude", "weather_longitude"} and value in (None, ""):
            continue
        if isinstance(value, bool):
            raise ValueError(f"{key} must be numeric.")
        try:
            value = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be numeric.") from exc
        if not math.isfinite(value):
            raise ValueError(f"{key} must be finite.")
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}.")
        validated[key] = value

    for key in _BOOLEAN_SETTINGS:
        if key in settings:
            if not isinstance(settings[key], bool):
                raise ValueError(f"{key} must be true or false.")
            validated[key] = settings[key]

    warning = validated.get("regulator_current_warning_a")
    hard = validated.get("regulator_current_hard_limit_a")
    if warning is not None and hard is not None and warning > hard:
        raise ValueError("regulator_current_warning_a must not exceed regulator_current_hard_limit_a.")

    retry_base = validated.get("hypertune_timing_retry_cooldown_seconds")
    retry_maximum = validated.get(
        "hypertune_timing_retry_max_cooldown_seconds"
    )
    if (
        retry_base is not None
        and retry_maximum is not None
        and retry_maximum < retry_base
    ):
        raise ValueError(
            "hypertune_timing_retry_max_cooldown_seconds must be greater "
            "than or equal to hypertune_timing_retry_cooldown_seconds."
        )

    if "daily_reset_time" in settings:
        value = str(settings["daily_reset_time"] or "").strip()
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("daily_reset_time must use 24-hour HH:MM format.")
        validated["daily_reset_time"] = value

    if "autotune_goal" in settings:
        value = str(settings["autotune_goal"] or "").strip().lower()
        if value not in {"best_hashrate", "efficiency", "sound"}:
            raise ValueError("autotune_goal must be best_hashrate, efficiency, or sound.")
        validated["autotune_goal"] = value

    if "hypertune_mode" in settings:
        value = str(settings["hypertune_mode"] or "").strip().lower()
        if value not in {"observe", "commission", "active"}:
            raise ValueError("hypertune_mode must be observe, commission, or active.")
        validated["hypertune_mode"] = value

    if "hypertune_cooling_profile" in settings:
        value = str(settings["hypertune_cooling_profile"] or "").strip()
        if not value or len(value) > 80 or not re.fullmatch(r"[A-Za-z0-9_. -]+", value):
            raise ValueError(
                "hypertune_cooling_profile must be 1-80 plain letters, numbers, spaces, '.', '_' or '-'."
            )
        validated["hypertune_cooling_profile"] = value

    if "weather_provider" in settings:
        value = str(settings["weather_provider"] or "").strip().lower()
        if value != "open_meteo":
            raise ValueError("weather_provider must be open_meteo.")
        validated["weather_provider"] = value

    if "weather_postal_code" in settings:
        value = str(settings["weather_postal_code"] or "").strip()
        if value and (
            len(value) > 20
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]*", value)
        ):
            raise ValueError(
                "weather_postal_code must be at most 20 letters, numbers, spaces, or hyphens."
            )
        validated["weather_postal_code"] = value

    if "weather_country_code" in settings:
        value = str(settings["weather_country_code"] or "").strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", value):
            raise ValueError("weather_country_code must be a two-letter country code.")
        validated["weather_country_code"] = value

    coordinate_keys = {"weather_latitude", "weather_longitude"}
    if coordinate_keys & set(settings):
        latitude = settings.get("weather_latitude", None)
        longitude = settings.get("weather_longitude", None)
        for key, value in (("weather_latitude", latitude), ("weather_longitude", longitude)):
            if value in (None, ""):
                validated[key] = ""
                continue
            if isinstance(value, bool):
                raise ValueError(f"{key} must be numeric or blank.")
            try:
                numeric = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be numeric or blank.") from exc
            minimum, maximum = _FLOAT_SETTINGS[key]
            if not math.isfinite(numeric) or not minimum <= numeric <= maximum:
                raise ValueError(f"{key} must be between {minimum} and {maximum}.")
            validated[key] = numeric
        final_latitude = validated.get("weather_latitude", settings.get("weather_latitude"))
        final_longitude = validated.get("weather_longitude", settings.get("weather_longitude"))
        if (final_latitude in (None, "")) != (final_longitude in (None, "")):
            raise ValueError("weather latitude and longitude must both be set or both be blank.")

    if "alert_webhook_url" in settings:
        value = str(settings["alert_webhook_url"] or "").strip()
        if value:
            if len(value) > 500 or re.search(r"[\s\x00-\x1f\x7f]", value):
                raise ValueError(
                    "alert_webhook_url must be at most 500 characters with no whitespace."
                )
            if not value.lower().startswith(("http://", "https://")):
                raise ValueError("alert_webhook_url must start with http:// or https://.")
        validated["alert_webhook_url"] = value

    if "alert_webhook_format" in settings:
        value = str(settings["alert_webhook_format"] or "").strip().lower()
        if value not in {"json", "discord", "slack", "ntfy"}:
            raise ValueError(
                "alert_webhook_format must be json, discord, slack, or ntfy."
            )
        validated["alert_webhook_format"] = value

    if "recovery_policy_mode" in settings:
        value = str(settings["recovery_policy_mode"] or "").strip().lower()
        if value not in {"legacy", "shadow", "adaptive"}:
            raise ValueError(
                "recovery_policy_mode must be legacy, shadow, or adaptive."
            )
        validated["recovery_policy_mode"] = value

    if "hardened_profile_restore_min_level" in settings:
        value = str(
            settings["hardened_profile_restore_min_level"] or ""
        ).strip().lower()
        if value not in {
            "restart_qualified",
            "recovery_certified",
            "environment_hardened",
        }:
            raise ValueError(
                "hardened_profile_restore_min_level must be "
                "restart_qualified, recovery_certified, or environment_hardened."
            )
        validated["hardened_profile_restore_min_level"] = value

    return validated


def validate_device_mode(value) -> str:
    mode = str(value or "").strip().lower()
    if mode not in {"observe", "commission", "active"}:
        raise ValueError("mode must be observe, commission, or active.")
    return mode


def validate_device_policy_overrides(overrides) -> dict:
    """Validate the explicitly permitted global-policy subset for one miner."""
    if overrides in (None, ""):
        return {}
    if not isinstance(overrides, dict):
        raise ValueError("policy_overrides must be a JSON object.")
    unknown = set(overrides) - PER_DEVICE_POLICY_KEYS
    if unknown:
        raise ValueError(
            "Unsupported per-device policy override(s): "
            + ", ".join(sorted(unknown))
        )
    return validate_global_settings(overrides, per_device=True)


def effective_config_for_miner(global_config: dict, miner: dict) -> dict:
    """Overlay one miner's validated policy and mode on global defaults."""
    effective = copy.deepcopy(global_config or {})
    overrides = validate_device_policy_overrides(
        (miner or {}).get("policy_overrides", {})
    )
    # A manually edited global setting must not opt the entire fleet into
    # operation above the regulator's default warning.
    warning_key = "regulator_current_warning_a"
    if warning_key not in overrides and warning_key in effective:
        try:
            validate_global_settings({warning_key: effective[warning_key]})
        except (ValueError, OverflowError):
            effective[warning_key] = GAMMA_WARNING_A
    effective.update(overrides)
    effective["hypertune_mode"] = validate_device_mode(
        (miner or {}).get(
            "mode",
            effective.get("hypertune_mode", "observe"),
        )
    )
    effective["device_policy_overrides"] = copy.deepcopy(overrides)
    effective["device_id"] = canonical_device_id((miner or {}).get("mac"))
    return effective


def exploration_power_limit(miner):
    """The hard trip always bounds exploration, including saved-profile selection."""
    limits = [float(miner[k]) for k in ("max_watts", "hard_max_watts")
              if miner.get(k) not in ("", None)]
    return min(limits) if limits else None


def validate_tuning_settings(miner):
    """Return normalized tuning bounds, raising ValueError when unsafe/invalid."""
    if not isinstance(miner, dict):
        raise ValueError("Miner settings must be an object.")

    normalized = copy.deepcopy(miner)
    if "ip" in normalized:
        normalized["ip"] = normalize_miner_host(normalized["ip"])

    integer_fields = (
        "min_freq",
        "max_freq",
        "start_freq",
        "min_volt",
        "max_volt",
        "start_volt",
        "recovery_freq",
        "recovery_volt",
    )
    float_fields = (
        "max_temp",
        "max_watts",
        "hard_max_watts",
        "max_vr_temp",
        "max_error_pct",
        "target_hashrate",
    )
    required = {"min_freq", "max_freq", "min_volt", "max_volt", "max_temp", "max_watts"}

    for key in integer_fields:
        value = normalized.get(key)
        if value in (None, ""):
            if key in required:
                raise ValueError(f"{key} is required.")
            normalized[key] = ""
            continue
        if isinstance(value, bool):
            raise ValueError(f"{key} must be an integer.")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{key} must be an integer.")
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer.") from exc
        if value <= 0:
            raise ValueError(f"{key} must be greater than zero.")
        normalized[key] = value

    for key in float_fields:
        value = normalized.get(key)
        if value in (None, ""):
            if key in required:
                raise ValueError(f"{key} is required.")
            normalized[key] = ""
            continue
        if isinstance(value, bool):
            raise ValueError(f"{key} must be numeric.")
        try:
            value = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be numeric.") from exc
        if not math.isfinite(value):
            raise ValueError(f"{key} must be finite.")
        if value <= 0:
            raise ValueError(f"{key} must be greater than zero.")
        normalized[key] = value

    normalized["max_watts"] = exploration_power_limit(normalized)
    if normalized["min_freq"] > normalized["max_freq"]:
        raise ValueError("min_freq must not exceed max_freq.")
    if normalized["min_volt"] > normalized["max_volt"]:
        raise ValueError("min_volt must not exceed max_volt.")
    if (
        normalized.get("recovery_freq") not in (None, "")
        and normalized["recovery_freq"] > normalized["max_freq"]
    ):
        raise ValueError("recovery_freq must not exceed max_freq.")
    if (
        normalized.get("recovery_volt") not in (None, "")
        and normalized["recovery_volt"] > normalized["max_volt"]
    ):
        raise ValueError("recovery_volt must not exceed max_volt.")

    start_freq = normalized.get("start_freq") or normalized["min_freq"]
    start_volt = normalized.get("start_volt") or normalized["min_volt"]
    if not normalized["min_freq"] <= start_freq <= normalized["max_freq"]:
        raise ValueError("start_freq must be within the configured frequency bounds.")
    if not normalized["min_volt"] <= start_volt <= normalized["max_volt"]:
        raise ValueError("start_volt must be within the configured voltage bounds.")
    normalized["start_freq"] = start_freq
    normalized["start_volt"] = start_volt

    max_error = normalized.get("max_error_pct")
    if max_error not in (None, "") and max_error > 100:
        raise ValueError("max_error_pct must not exceed 100.")
    return normalized


def validate_miners(miners):
    """Validate a complete miner list received from a UI/API boundary."""
    if not isinstance(miners, list):
        raise ValueError("miners must be a list.")

    validated = []
    identities = set()
    hosts = set()
    for index, original in enumerate(miners, start=1):
        if not isinstance(original, dict):
            raise ValueError(f"Miner {index} must be an object.")
        miner = copy.deepcopy(original)
        try:
            miner["ip"] = normalize_miner_host(miner.get("ip"))
        except ValueError as exc:
            raise ValueError(f"Miner {index}: {exc}") from exc

        mac_value = miner.get("mac") or ""
        mac = _normalize_mac(mac_value)
        if mac_value and not mac:
            raise ValueError(f"Miner {index}: invalid MAC address.")
        miner["mac"] = mac
        supplied_device_id = str(miner.get("device_id") or "").strip()
        expected_device_id = canonical_device_id(mac)
        if supplied_device_id and supplied_device_id != expected_device_id:
            raise ValueError(
                f"Miner {index}: device_id does not match its MAC address."
            )
        miner["device_id"] = expected_device_id

        for key in ("nickname", "type"):
            try:
                miner[key] = _normalize_label(miner.get(key), key)
            except ValueError as exc:
                raise ValueError(f"Miner {index}: {exc}") from exc

        enabled = miner.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError(f"Miner {index}: enabled must be true or false.")
        miner["enabled"] = enabled
        try:
            miner["mode"] = validate_device_mode(
                miner.get("mode", "observe")
            )
            miner["policy_overrides"] = validate_device_policy_overrides(
                miner.get("policy_overrides", {})
            )
        except ValueError as exc:
            raise ValueError(f"Miner {index}: {exc}") from exc

        if enabled and not mac:
            raise ValueError(
                f"Miner {index}: enabled miners require a valid MAC address."
            )

        identity = expected_device_id or f"unidentified:{miner['ip']}"
        if identity in identities:
            raise ValueError(f"Miner {index}: duplicate miner identity {identity}.")
        identities.add(identity)
        if miner["ip"] in hosts:
            raise ValueError(f"Miner {index}: another miner already uses this address.")
        hosts.add(miner["ip"])

        if enabled:
            try:
                miner = validate_tuning_settings(miner)
            except ValueError as exc:
                raise ValueError(f"Miner {index}: {exc}") from exc
        validated.append(miner)
    return validated

def get_miner_defaults(miner_id):
    """Returns the AutoTuner settings for a given miner (by MAC preferred; IP fallback)."""
    config = load_config()
    idx = _find_miner_index(config, miner_id)
    if idx is None:
        return {}
    return config["miners"][idx]

def add_miner(miner_type, ip, nickname=""):
    """Adds a new miner (dedup by MAC)."""
    ip = normalize_miner_host(ip)
    nickname = _normalize_label(nickname, "nickname")
    miner_type = _normalize_label(miner_type, "type", "Unknown")

    miner_info = None
    try:
        resp = requests.get(
            f"http://{ip}/api/system/info",
            timeout=3,
            allow_redirects=False,
        )
        if resp.status_code == 200:
            miner_info = resp.json()
            if not isinstance(miner_info, dict):
                miner_info = None
    except (requests.exceptions.RequestException, ValueError):
        miner_info = None

    mac = _normalize_mac((miner_info or {}).get("macAddr") or (miner_info or {}).get("mac") or "")

    derived_type = miner_type
    if str(miner_type).strip().lower() == "unknown":
        derived_type = _derive_type_from_info(miner_info or {})

    if not nickname:
        try:
            nickname = _normalize_label(
                (miner_info or {}).get("hostname"),
                "device hostname",
                f"Miner-{ip}",
            )
        except ValueError:
            nickname = f"Miner-{ip}"
    derived_type = _normalize_label(derived_type, "type", "Unknown")

    result = {"created": False, "miner": None}

    def add_or_update(config):
        owner = _find_miner_index(config, ip)
        existing_idx = (
            _find_miner_index(config, mac)
            if mac
            else owner
        )
        if owner is not None and owner != existing_idx:
            if config["miners"][owner].get("mac") or existing_idx is not None:
                raise ValueError("Another miner already uses this address. Verify both MAC addresses.")
            existing_idx = owner
        if existing_idx is not None:
            existing = config["miners"][existing_idx]
            existing["ip"] = ip
            if mac:
                existing["mac"] = mac
                existing["device_id"] = canonical_device_id(mac)
            if nickname:
                existing["nickname"] = nickname
            if str(existing.get("type", "Unknown")).strip().lower() == "unknown":
                existing["type"] = derived_type
            result["miner"] = copy.deepcopy(existing)
            return

        new_miner = _new_miner(derived_type, ip, nickname, mac)
        config["miners"].append(new_miner)
        result["created"] = True
        result["miner"] = copy.deepcopy(new_miner)

    mutate_config(add_or_update)

    if result["created"]:
        print(
            f"Added new miner: ({derived_type}) at {ip} with nickname "
            f"'{nickname}' (MAC {mac or 'unknown'})"
        )
    else:
        existing = result["miner"] or {}
        print(f"Miner already exists; updated IP/MAC for {existing.get('nickname') or ip}.")
    return result

def remove_miner(miner_id):
    """Removes a miner from the config by MAC (preferred) or IP."""
    result = {"removed": None}

    def remove(config):
        idx = _find_miner_index(config, miner_id)
        if idx is not None:
            result["removed"] = config["miners"].pop(idx)

    mutate_config(remove)
    removed = result["removed"]
    if removed is None:
        print(f"Error: Miner '{miner_id}' not found.")
        return False
    print(f"Removed miner: {removed.get('nickname') or removed.get('ip')} ({removed.get('mac') or removed.get('ip')})")
    return True

def update_miner(miner_id, new_settings):
    """Updates an existing miner's settings in config.json by MAC (preferred) or IP."""
    updates = dict(new_settings or {})
    for key in ("nickname", "type"):
        if key in updates:
            updates[key] = _normalize_label(updates[key], key)
    if "mac" in updates and updates.get("mac"):
        normalized_mac = _normalize_mac(updates.get("mac"))
        if not normalized_mac:
            raise ValueError("Invalid MAC address.")
        updates["mac"] = normalized_mac
        updates["device_id"] = canonical_device_id(normalized_mac)
    if "device_id" in updates and "mac" not in updates:
        raise ValueError("device_id is derived from MAC and cannot be changed directly.")
    if "mode" in updates:
        updates["mode"] = validate_device_mode(updates["mode"])
    if "policy_overrides" in updates:
        updates["policy_overrides"] = validate_device_policy_overrides(
            updates["policy_overrides"]
        )
    if "ip" in updates:
        updates["ip"] = normalize_miner_host(updates["ip"])

    result = {"updated": False}

    def update(config):
        idx = _find_miner_index(config, miner_id)
        if idx is not None:
            config["miners"][idx].update(updates)
            result["updated"] = True

    mutate_config(update)
    if not result["updated"]:
        print(f"Error: Miner '{miner_id}' not found.")
        return False
    print(f"Updated miner {miner_id} settings successfully.")
    return True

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
