"""Firmware and hardware capability registry for supported Bitaxe devices.

The registry answers a narrower question than tuning policy: whether this
controller understands a reported ASIC/board/firmware combination well enough
to actuate it.  User-configured frequency, voltage, thermal, and power limits
remain authoritative and are deliberately not inferred from a different
physical miner.

Unknown hardware may be observed, but Commission and Active fail closed.  This
keeps discovery useful while preventing a Gamma policy from being applied to an
unreviewed board merely because it exposes similarly named AxeOS fields.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Optional, Tuple


CONTROL_MODES = frozenset({"commission", "active"})
# Gamma 601 sensor response. Use differences only, never as a thermal limit.
CHIP_C_PER_W = 0.87
ROOM_W_PER_C, ROOM_A_PER_C = 0.5, 0.38
KNOWN_MODES = frozenset({"observe", "commission", "active"})

# Gamma 601 TPS546 defaults in ESP-Miner main/power/TPS546.c. AxeOS can
# program different NVS values. The status API does not attest the registers.
GAMMA_WARNING_A = 25.0
GAMMA_FAULT_A = 30.0
DEFAULT_CURRENT_TRIP_A = 27.0
# Explicit, per-miner software limits. These do not program the TPS546.
GAMMA_REFERENCE_W = 40.0
GAMMA_EXTENDED_W = 44.0
# The per-device warning can follow an explicitly configured trip on a
# verified 601. The fleet warning and both default limits stay unchanged.
GAMMA_EXTENDED_WARNING_A = GAMMA_FAULT_A


def supports_extended_limits(info: dict) -> bool:
    """Limit the higher settings to a verified single-chip 601 on this build."""
    version = str(info.get("version") or info.get("axeOSVersion") or "").lower().removeprefix("v")
    return (
        version == "2.15.4"
        and _normalized_asic(info.get("ASICModel") or info.get("asicModel")) == "BM1370"
        and _normalized_board(info.get("boardVersion") or info.get("board")) == "601"
        and isinstance(info.get("miningPaused"), bool)
        and info.get("maxPower") == GAMMA_REFERENCE_W
    )


def current_warning_ceiling(info: dict) -> float:
    return GAMMA_EXTENDED_WARNING_A if supports_extended_limits(info) else GAMMA_WARNING_A


def current_trip_ceiling(info: dict) -> float:
    version = str(info.get("version") or info.get("axeOSVersion")
                  or info.get("firmware_version") or "").lower().removeprefix("v")
    return GAMMA_FAULT_A if version in {"2.15.3", "2.15.4"} else DEFAULT_CURRENT_TRIP_A


@dataclass(frozen=True)
class OutputCurrentAssessment:
    valid: bool
    current_a: Optional[float]
    pressure: bool
    hard_fault: bool
    reasons: Tuple[str, ...] = ()


@dataclass(frozen=True)
class OutputCurrentPolicy:
    """Sampled current guard for the Gamma 601 TPS546.

    This is *output* current, not 5 V input current. Never infer units from the
    numeric magnitude, derive current from reported watts, or change hardware
    protection registers. The sampled guard cannot exclude sub-sample peaks.
    """

    warning_a: float = GAMMA_WARNING_A
    hard_limit_a: float = DEFAULT_CURRENT_TRIP_A
    telemetry_field: str = "current"
    scale_to_amps: float = 0.001

    def __post_init__(self):
        if not (
            not isinstance(self.warning_a, bool)
            and not isinstance(self.hard_limit_a, bool)
            and math.isfinite(self.warning_a)
            and math.isfinite(self.hard_limit_a)
            and 0 < self.warning_a <= GAMMA_EXTENDED_WARNING_A
            and self.warning_a <= self.hard_limit_a <= GAMMA_FAULT_A
        ):
            raise ValueError("current limits must be positive and warning <= hard trip <= 30 A")
        if self.telemetry_field != "current" or self.scale_to_amps != 0.001:
            raise ValueError("verified Gamma 601 telemetry is current in output milliamps")

    def assess_amps(self, value) -> OutputCurrentAssessment:
        try:
            current = float(value) if value is not None and not isinstance(value, bool) else None
        except (TypeError, ValueError, OverflowError):
            current = None
        if current is None or not math.isfinite(current) or current <= 0:
            return OutputCurrentAssessment(
                False, None, False, False, ("regulator output current unavailable or invalid",)
            )
        hard = current >= self.hard_limit_a
        pressure = current >= self.warning_a
        reasons = (
            (f"regulator output current {current:.3f} A reaches hard guard {self.hard_limit_a:.3f} A",)
            if hard else
            (f"regulator output current {current:.3f} A reaches exploration guard {self.warning_a:.3f} A",)
            if pressure else ()
        )
        return OutputCurrentAssessment(True, current, pressure, hard, reasons)


def resolve_output_current_policy(
    system_info: dict, config: Optional[dict] = None,
) -> Optional[OutputCurrentPolicy]:
    """Return policy only for the exact board/firmware with verified units.

    Other Gamma boards intentionally do not inherit the 601 current semantics.
    Invalid manually edited config cannot raise or disable these guards.
    """
    info = system_info if isinstance(system_info, dict) else {}
    firmware = parse_firmware_version(
        info.get("version") or info.get("axeOSVersion") or info.get("firmware_version")
    )
    if not (
        _normalized_asic(info.get("ASICModel") or info.get("asicModel") or info.get("asic_model")) == "BM1370"
        and _normalized_board(info.get("boardVersion") or info.get("board") or info.get("board_version")) == "601"
        and firmware is not None and firmware[0] == 2
    ):
        return None
    settings = config if isinstance(config, dict) else {}

    def limit(key, default, maximum):
        value = settings.get(key, default)
        try:
            numeric = float(value) if not isinstance(value, bool) else default
        except (TypeError, ValueError, OverflowError):
            numeric = default
        return numeric if 0 < numeric <= maximum else default

    hard = limit("regulator_current_hard_limit_a", DEFAULT_CURRENT_TRIP_A, current_trip_ceiling(info))
    warning = min(hard, limit("regulator_current_warning_a", GAMMA_WARNING_A, current_warning_ceiling(info)))
    return OutputCurrentPolicy(warning_a=warning, hard_limit_a=hard)


def verified_mining_pause(info: dict) -> bool:
    """Only builds checked for POST /api/system/pause and power-stage shutdown."""
    return bool(
        isinstance(info, dict) and resolve_output_current_policy(info)
        and str(info.get("version") or info.get("axeOSVersion") or "").lower().lstrip("v")
        in {"2.15.3", "2.15.4"}
        and isinstance(info.get("miningPaused"), bool)
    )


@lru_cache(maxsize=512)
def bm1370_pll_clock(requested):
    """Closest realizable BM1370 clock per AxeOS 2.15.x components/asic/pll.c.

    The 25 MHz reference, feedback range 160..239 and ordered post-dividers
    come from the firmware. Tie breaks prefer lower VCO then lower post-divider.
    Used only to interpret readback, never to generate a hardware request.
    """
    if not math.isfinite(requested) or not 0 < requested <= 2000:
        return None
    choices = []
    for ref in (1, 2):
        for first in range(2, 8):
            for second in range(1, first):
                post = first * second
                feedback = math.floor(requested * post * ref / 25 + 0.5)
                if 160 <= feedback <= 239:
                    vco = feedback * 25 / ref
                    clock = vco / post
                    choices.append((abs(requested - clock), vco, post, clock))
    return min(choices)[-1] if choices else None


def clock_matches(requested, actual, *, gamma601):
    if not all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in (requested, actual)):
        return False
    if abs(requested - actual) <= 1.0:
        return True
    expected = bm1370_pll_clock(requested) if gamma601 else None
    return expected is not None and abs(expected - actual) <= 0.02 and abs(requested - actual) < 2.5


def output_current_amps(info: dict, policy: Optional[OutputCurrentPolicy]):
    if policy is None or not isinstance(info, dict):
        return None
    value = info.get(policy.telemetry_field)
    try:
        amps = float(value) * policy.scale_to_amps if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError, OverflowError):
        return None
    return policy.assess_amps(amps).current_a


def assess_output_current(
    info: dict, policy: OutputCurrentPolicy,
) -> OutputCurrentAssessment:
    return policy.assess_amps(output_current_amps(info, policy))


def _text(value) -> str:
    return str(value or "").strip()


def _normalized_asic(value) -> str:
    return _text(value).upper()


def _normalized_board(value) -> str:
    return _text(value).upper()


def parse_firmware_version(value) -> Optional[Tuple[int, int, int]]:
    """Return a semantic version tuple from AxeOS strings such as ``v2.14.2``."""
    match = re.search(r"(?i)(?:^|[^0-9])v?(\d+)\.(\d+)(?:\.(\d+))?", _text(value))
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )


def _present(info: dict, field: str) -> bool:
    if field not in info or info.get(field) is None:
        return False
    value = info.get(field)
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return True


@dataclass(frozen=True)
class FirmwareCapability:
    capability_id: str
    family: str
    asic_model: str
    board_versions: Tuple[str, ...]
    asic_count: int = 1
    supported_firmware_majors: Tuple[int, ...] = (2,)
    supported_modes: Tuple[str, ...] = ("observe", "commission", "active")
    required_control_fields: Tuple[str, ...] = (
        "frequency",
        "actualFrequency",
        "coreVoltage",
        "coreVoltageActual",
        "hashRate",
        "expectedHashrate",
        "temp",
        "power",
        "voltage",
        "fanspeed",
        "fanrpm",
        "miningPaused",
    )
    requires_asic_defaults: bool = True
    supports_domain_diagnostics: bool = True
    safe_pairing_profile: Optional[str] = None

    def matches(self, asic_model: str, board_version: str) -> bool:
        return (
            _normalized_asic(asic_model) == self.asic_model
            and _normalized_board(board_version) in self.board_versions
        )

    def public_dict(self) -> dict:
        return {
            "capability_id": self.capability_id,
            "family": self.family,
            "asic_model": self.asic_model,
            "board_versions": list(self.board_versions),
            "asic_count": self.asic_count,
            "supported_firmware_majors": list(self.supported_firmware_majors),
            "supported_modes": list(self.supported_modes),
            "supports_domain_diagnostics": self.supports_domain_diagnostics,
            "safe_pairing_profile": self.safe_pairing_profile,
        }


# Official ESP-Miner factory configurations identify these single-chip families
# by ASIC model and board version.  The Gamma Turbo is intentionally Observe-only
# until the control loop aggregates and verifies every ASIC, not merely asics[0].
CAPABILITY_REGISTRY: Tuple[FirmwareCapability, ...] = (
    FirmwareCapability(
        "bitaxe-max-100",
        "Bitaxe Max",
        "BM1397",
        ("102",),
        supports_domain_diagnostics=False,
    ),
    FirmwareCapability(
        "bitaxe-ultra-200",
        "Bitaxe Ultra",
        "BM1366",
        ("201", "202", "203", "204", "205", "207"),
    ),
    FirmwareCapability(
        "bitaxe-supra-400",
        "Bitaxe Supra",
        "BM1368",
        ("400", "401", "402", "403"),
    ),
    FirmwareCapability(
        "bitaxe-gamma-600",
        "Bitaxe Gamma",
        "BM1370",
        ("601", "602", "603"),
        safe_pairing_profile="gamma-bm1370",
    ),
    FirmwareCapability(
        "bitaxe-gamma-turbo-800",
        "Bitaxe Gamma Turbo",
        "BM1370",
        ("801",),
        asic_count=2,
        supported_modes=("observe",),
        supports_domain_diagnostics=False,
    ),
)


def lookup_capability(system_info: dict) -> Optional[FirmwareCapability]:
    if not isinstance(system_info, dict):
        return None
    asic = system_info.get("ASICModel") or system_info.get("asicModel")
    board = system_info.get("boardVersion") or system_info.get("board")
    for capability in CAPABILITY_REGISTRY:
        if capability.matches(asic, board):
            return capability
    return None


def capability_context(
    system_info: dict,
    capability: Optional[FirmwareCapability] = None,
) -> dict:
    capability = capability or lookup_capability(system_info)
    firmware = system_info.get("version") or system_info.get("axeOSVersion")
    version = parse_firmware_version(firmware)
    context = {
        "capability_id": (
            capability.capability_id if capability else "unregistered"
        ),
        "asic_model": _normalized_asic(
            system_info.get("ASICModel") or system_info.get("asicModel")
        ),
        "board_version": _normalized_board(
            system_info.get("boardVersion") or system_info.get("board")
        ),
        "firmware_version": _text(firmware),
        "firmware_major": version[0] if version else None,
        "asic_count": capability.asic_count if capability else None,
        "output_current_unit": "mA" if resolve_output_current_policy(system_info) else None,
    }
    fingerprint_input = json.dumps(
        context,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    context["fingerprint"] = hashlib.sha256(fingerprint_input).hexdigest()[:20]
    return context


@dataclass(frozen=True)
class CapabilityAssessment:
    requested_mode: str
    allowed: bool
    capability: Optional[FirmwareCapability]
    context: dict
    reasons: Tuple[str, ...]
    warnings: Tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "requested_mode": self.requested_mode,
            "allowed": self.allowed,
            "registered": self.capability is not None,
            "capability": (
                self.capability.public_dict() if self.capability else None
            ),
            "context": dict(self.context),
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
        }


def assess_capability(
    system_info: dict,
    asic_info: Optional[dict],
    requested_mode: str,
    *,
    fan_telemetry_enabled: bool = True,
) -> CapabilityAssessment:
    """Assess whether a device can safely enter the requested controller mode."""
    mode = _text(requested_mode).lower()
    if mode not in KNOWN_MODES:
        mode = "observe"
    info = system_info if isinstance(system_info, dict) else {}
    asic = asic_info if isinstance(asic_info, dict) else {}
    capability = lookup_capability(info)
    context = capability_context(info, capability)
    reasons = []
    warnings = []

    identity_fields = ("macAddr", "ASICModel", "boardVersion")
    missing_identity = [field for field in identity_fields if not _present(info, field)]
    if missing_identity:
        reasons.append(
            "missing device identity telemetry: " + ", ".join(missing_identity)
        )

    firmware = parse_firmware_version(
        info.get("version") or info.get("axeOSVersion")
    )
    if firmware is None:
        if mode in CONTROL_MODES:
            reasons.append("firmware version is unavailable or unparseable")
        else:
            warnings.append("firmware version is unavailable or unparseable")

    if capability is None:
        message = (
            f"unregistered ASIC/board combination "
            f"{context.get('asic_model') or '?'}/"
            f"{context.get('board_version') or '?'}"
        )
        if mode in CONTROL_MODES:
            reasons.append(message)
        else:
            warnings.append(message + "; Observe mode remains read-only")
    else:
        if mode not in capability.supported_modes:
            reasons.append(
                f"{capability.family} capability {capability.capability_id} "
                f"does not support {mode} mode"
            )
        if (
            firmware is not None
            and firmware[0] not in capability.supported_firmware_majors
        ):
            reasons.append(
                f"firmware major {firmware[0]} is not registered for "
                f"{capability.capability_id}"
            )
        if mode in CONTROL_MODES:
            missing = [
                field
                for field in capability.required_control_fields
                if fan_telemetry_enabled or field not in ("fanspeed", "fanrpm")
                if not _present(info, field)
            ]
            if missing:
                reasons.append(
                    "missing required control telemetry: " + ", ".join(missing)
                )
            if capability.requires_asic_defaults:
                missing_defaults = [
                    field
                    for field in ("defaultFrequency", "defaultVoltage")
                    if not _present(asic, field)
                ]
                if missing_defaults:
                    reasons.append(
                        "missing firmware ASIC defaults: "
                        + ", ".join(missing_defaults)
                    )

    return CapabilityAssessment(
        requested_mode=mode,
        allowed=not reasons,
        capability=capability,
        context=context,
        reasons=tuple(dict.fromkeys(reasons)),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def registered_capabilities() -> Iterable[dict]:
    return tuple(item.public_dict() for item in CAPABILITY_REGISTRY)
