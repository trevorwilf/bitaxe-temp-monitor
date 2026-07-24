"""Privacy-limited outdoor weather proxy for thermal tuning context.

The Bitaxe's own telemetry remains authoritative for safety.  This module only
supplies asynchronous, cached environmental context; weather network failures can
never block the miner control loop.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from dataclasses import dataclass

import requests


GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CURRENT_FIELDS = (
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "apparent_temperature",
    "cloud_cover",
    "shortwave_radiation",
    "wind_speed_10m",
    "weather_code",
)


def _finite(value):
    try:
        if value in (None, "") or isinstance(value, bool):
            return None
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _location_id(settings: dict) -> str:
    identity = "|".join(
        str(settings.get(key, "")).strip().lower()
        for key in (
            "weather_postal_code",
            "weather_country_code",
            "weather_latitude",
            "weather_longitude",
        )
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class ResolvedLocation:
    latitude: float
    longitude: float
    elevation: float | None
    timezone: str
    label: str
    location_id: str
    source: str


def resolve_open_meteo_location(settings: dict, request_get=requests.get) -> ResolvedLocation:
    """Resolve exact coordinates or a postal code without persisting coordinates."""
    settings = settings if isinstance(settings, dict) else {}
    latitude = _finite(settings.get("weather_latitude"))
    longitude = _finite(settings.get("weather_longitude"))
    identity = _location_id(settings)
    if latitude is not None or longitude is not None:
        if latitude is None or longitude is None:
            raise ValueError("both weather latitude and longitude are required")
        if not -90.0 <= latitude <= 90.0 or not -180.0 <= longitude <= 180.0:
            raise ValueError("weather coordinates are outside valid ranges")
        return ResolvedLocation(
            latitude,
            longitude,
            None,
            "UTC",
            "configured coordinates",
            identity,
            "coordinates",
        )

    postal_code = str(settings.get("weather_postal_code") or "").strip()
    country_code = str(settings.get("weather_country_code") or "US").strip().upper()
    if not postal_code:
        raise ValueError("weather postal code or exact coordinates are required")

    response = request_get(
        GEOCODING_URL,
        params={
            "name": postal_code,
            "count": 10,
            "language": "en",
            "format": "json",
            "countryCode": country_code,
        },
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results:
        raise ValueError("postal code could not be resolved by Open-Meteo")

    def score(item):
        postcodes = [str(value).strip() for value in item.get("postcodes", [])]
        exact_postal = postal_code in postcodes or str(item.get("name", "")).strip() == postal_code
        exact_country = str(item.get("country_code", "")).upper() == country_code
        return (int(exact_postal), int(exact_country), int(bool(item.get("population"))))

    result = max((item for item in results if isinstance(item, dict)), key=score)
    latitude = _finite(result.get("latitude"))
    longitude = _finite(result.get("longitude"))
    if latitude is None or longitude is None:
        raise ValueError("postal-code result has no usable coordinates")
    label_parts = [
        result.get("name"),
        result.get("admin1"),
        result.get("country_code"),
    ]
    label = ", ".join(str(value) for value in label_parts if value not in (None, ""))
    return ResolvedLocation(
        latitude=latitude,
        longitude=longitude,
        elevation=_finite(result.get("elevation")),
        timezone=str(result.get("timezone") or "UTC"),
        label=label or "postal-code location",
        location_id=identity,
        source="postal_code",
    )


def fetch_open_meteo_current(location: ResolvedLocation, request_get=requests.get) -> dict:
    """Fetch one current modeled-weather record at a resolved location."""
    params = {
        "latitude": location.latitude,
        "longitude": location.longitude,
        "current": ",".join(CURRENT_FIELDS),
        "timeformat": "unixtime",
        "timezone": "UTC",
        "forecast_days": 1,
    }
    if location.elevation is not None:
        params["elevation"] = location.elevation
    response = request_get(FORECAST_URL, params=params, timeout=10)
    response.raise_for_status()
    payload = response.json()
    current = payload.get("current") if isinstance(payload, dict) else None
    if not isinstance(current, dict):
        raise ValueError("Open-Meteo response has no current-weather object")
    observed_at = _finite(current.get("time"))
    temperature = _finite(current.get("temperature_2m"))
    humidity = _finite(current.get("relative_humidity_2m"))
    if observed_at is None or temperature is None or humidity is None:
        raise ValueError("Open-Meteo response is missing time, temperature, or humidity")
    return {
        "provider": "open_meteo",
        "source_type": "weather_model",
        "location_id": location.location_id,
        "observed_at_epoch": observed_at,
        "received_at_epoch": time.time(),
        "interval_seconds": int(_finite(current.get("interval")) or 900),
        "temperature_c": temperature,
        "relative_humidity_pct": humidity,
        "dew_point_c": _finite(current.get("dew_point_2m")),
        "apparent_temperature_c": _finite(current.get("apparent_temperature")),
        "cloud_cover_pct": _finite(current.get("cloud_cover")),
        "shortwave_radiation_w_m2": _finite(current.get("shortwave_radiation")),
        "wind_speed_kmh": _finite(current.get("wind_speed_10m")),
        "weather_code": _finite(current.get("weather_code")),
    }


class WeatherTracker:
    """One process-wide background poller with non-blocking snapshot reads."""

    def __init__(self, request_get=requests.get):
        self._request_get = request_get
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread = None
        self._settings = {}
        self._fingerprint = None
        self._resolved = None
        self._snapshot = None
        self._last_error = None
        self._consecutive_failures = 0

    def configure(self, config: dict) -> None:
        config = config if isinstance(config, dict) else {}
        settings = {
            "weather_tracking_enabled": bool(config.get("weather_tracking_enabled", True)),
            "weather_provider": str(config.get("weather_provider") or "open_meteo").strip().lower(),
            "weather_postal_code": str(config.get("weather_postal_code") or "").strip(),
            "weather_country_code": str(config.get("weather_country_code") or "US").strip().upper(),
            "weather_latitude": config.get("weather_latitude", ""),
            "weather_longitude": config.get("weather_longitude", ""),
            "weather_poll_seconds": max(300, int(config.get("weather_poll_seconds", 900) or 900)),
            "weather_max_age_seconds": max(900, int(config.get("weather_max_age_seconds", 3600) or 3600)),
        }
        fingerprint = tuple(sorted((key, str(value)) for key, value in settings.items()))
        with self._lock:
            changed = fingerprint != self._fingerprint
            self._settings = settings
            if changed:
                self._fingerprint = fingerprint
                self._resolved = None
                self._snapshot = None
                self._last_error = None
                self._consecutive_failures = 0
            should_start = self._thread is None or not self._thread.is_alive()
            configured = self._is_configured_locked()
        if changed:
            self._wake.set()
        if configured and should_start:
            thread = threading.Thread(
                target=self._run,
                name="bitaxe-weather",
                daemon=True,
            )
            with self._lock:
                self._thread = thread
            thread.start()

    def _is_configured_locked(self) -> bool:
        if not self._settings.get("weather_tracking_enabled"):
            return False
        has_postal = bool(self._settings.get("weather_postal_code"))
        has_coordinates = (
            self._settings.get("weather_latitude") not in (None, "")
            and self._settings.get("weather_longitude") not in (None, "")
        )
        return has_postal or has_coordinates

    def _run(self) -> None:
        while True:
            with self._lock:
                settings = dict(self._settings)
                configured = self._is_configured_locked()
                resolved = self._resolved
            if not configured:
                self._wake.wait(300)
                self._wake.clear()
                continue
            try:
                if settings.get("weather_provider") != "open_meteo":
                    raise ValueError("unsupported weather provider")
                if resolved is None:
                    resolved = resolve_open_meteo_location(settings, self._request_get)
                snapshot = fetch_open_meteo_current(resolved, self._request_get)
                with self._lock:
                    # Discard an in-flight result when configuration changed.
                    current_fingerprint = tuple(
                        sorted((key, str(value)) for key, value in self._settings.items())
                    )
                    settings_fingerprint = tuple(
                        sorted((key, str(value)) for key, value in settings.items())
                    )
                    if current_fingerprint == settings_fingerprint:
                        self._resolved = resolved
                        self._snapshot = snapshot
                        self._last_error = None
                        self._consecutive_failures = 0
            except (requests.RequestException, ValueError, TypeError) as error:
                with self._lock:
                    # Request exception strings can contain a fully expanded URL
                    # (and therefore a configured postal code or coordinates).
                    # Status reports only the failure class/category.
                    self._last_error = (
                        f"{type(error).__name__}: weather provider request failed"
                        if isinstance(error, requests.RequestException)
                        else f"{type(error).__name__}: weather data unavailable"
                    )
                    self._consecutive_failures += 1
            interval = int(settings.get("weather_poll_seconds", 900))
            self._wake.wait(interval)
            self._wake.clear()

    def snapshot(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        with self._lock:
            settings = dict(self._settings)
            snapshot = dict(self._snapshot or {})
            resolved = self._resolved
            error = self._last_error
            failures = self._consecutive_failures
            configured = self._is_configured_locked()
        observed_at = _finite(snapshot.get("observed_at_epoch"))
        age = max(0.0, now - observed_at) if observed_at is not None else None
        max_age = int(settings.get("weather_max_age_seconds", 3600) or 3600)
        valid = bool(configured and snapshot and age is not None and age <= max_age)
        result = {
            **snapshot,
            "configured": configured,
            "valid": valid,
            "age_seconds": age,
            "max_age_seconds": max_age,
            "consecutive_failures": failures,
            "error": error,
        }
        if resolved is not None:
            result["location_label"] = resolved.label
            result["location_source"] = resolved.source
            result.setdefault("location_id", resolved.location_id)
        return result

    def safe_snapshot(self, now: float | None = None) -> dict:
        """Return log-safe weather values without postal code or coordinates."""
        snapshot = self.snapshot(now)
        keys = (
            "provider",
            "source_type",
            "location_id",
            "observed_at_epoch",
            "received_at_epoch",
            "interval_seconds",
            "temperature_c",
            "relative_humidity_pct",
            "dew_point_c",
            "apparent_temperature_c",
            "cloud_cover_pct",
            "shortwave_radiation_w_m2",
            "wind_speed_kmh",
            "weather_code",
            "configured",
            "valid",
            "age_seconds",
            "max_age_seconds",
            "consecutive_failures",
        )
        return {key: snapshot.get(key) for key in keys if key in snapshot}

    def status(self, now: float | None = None) -> dict:
        return self.snapshot(now)


weather_tracker = WeatherTracker()


def configure_weather(config: dict) -> None:
    weather_tracker.configure(config)


def get_weather_snapshot(now: float | None = None) -> dict:
    return weather_tracker.safe_snapshot(now)


def get_weather_status(now: float | None = None) -> dict:
    return weather_tracker.status(now)
