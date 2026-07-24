import time
import unittest

from environment import (
    FORECAST_URL,
    GEOCODING_URL,
    ResolvedLocation,
    WeatherTracker,
    fetch_open_meteo_current,
    resolve_open_meteo_location,
)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class WeatherResolutionTests(unittest.TestCase):
    def test_postal_code_prefers_exact_country_result(self):
        calls = []

        def request_get(url, **kwargs):
            calls.append((url, kwargs))
            return FakeResponse(
                {
                    "results": [
                        {
                            "name": "80202",
                            "country_code": "CA",
                            "latitude": 50.0,
                            "longitude": -100.0,
                        },
                        {
                            "name": "Denver",
                            "postcodes": ["80202"],
                            "country_code": "US",
                            "admin1": "Colorado",
                            "latitude": 39.75,
                            "longitude": -104.99,
                            "elevation": 1609,
                            "timezone": "America/Denver",
                        },
                    ]
                }
            )

        location = resolve_open_meteo_location(
            {"weather_postal_code": "80202", "weather_country_code": "us"},
            request_get,
        )

        self.assertEqual(location.source, "postal_code")
        self.assertAlmostEqual(location.latitude, 39.75)
        self.assertAlmostEqual(location.longitude, -104.99)
        self.assertIn("Denver", location.label)
        self.assertEqual(calls[0][0], GEOCODING_URL)
        self.assertEqual(calls[0][1]["params"]["countryCode"], "US")

    def test_exact_coordinates_override_postal_code_without_geocoding(self):
        def should_not_call(*_args, **_kwargs):
            raise AssertionError("coordinate configuration must not be geocoded")

        location = resolve_open_meteo_location(
            {
                "weather_postal_code": "ignored",
                "weather_country_code": "US",
                "weather_latitude": 39.7,
                "weather_longitude": -105.0,
            },
            should_not_call,
        )

        self.assertEqual(location.source, "coordinates")
        self.assertEqual(location.label, "configured coordinates")


class WeatherCurrentTests(unittest.TestCase):
    def test_fetch_normalizes_current_weather(self):
        def request_get(url, **kwargs):
            self.assertEqual(url, FORECAST_URL)
            self.assertNotIn("apikey", kwargs["params"])
            return FakeResponse(
                {
                    "current": {
                        "time": 1_800_000_000,
                        "interval": 900,
                        "temperature_2m": 31.2,
                        "relative_humidity_2m": 22,
                        "dew_point_2m": 7.1,
                        "apparent_temperature": 29.8,
                        "cloud_cover": 10,
                        "shortwave_radiation": 705,
                        "wind_speed_10m": 14.4,
                        "weather_code": 1,
                    }
                }
            )

        result = fetch_open_meteo_current(
            ResolvedLocation(39.7, -105.0, 1600, "UTC", "test", "abc", "coordinates"),
            request_get,
        )

        self.assertEqual(result["provider"], "open_meteo")
        self.assertEqual(result["temperature_c"], 31.2)
        self.assertEqual(result["relative_humidity_pct"], 22)
        self.assertEqual(result["shortwave_radiation_w_m2"], 705)

    def test_snapshot_marks_stale_weather_invalid_and_hides_location_input(self):
        tracker = WeatherTracker()
        tracker._settings = {
            "weather_tracking_enabled": True,
            "weather_postal_code": "80202",
            "weather_country_code": "US",
            "weather_latitude": "",
            "weather_longitude": "",
            "weather_max_age_seconds": 900,
        }
        tracker._snapshot = {
            "provider": "open_meteo",
            "location_id": "opaque",
            "observed_at_epoch": time.time() - 901,
            "temperature_c": 25.0,
            "relative_humidity_pct": 40.0,
        }

        snapshot = tracker.safe_snapshot()

        self.assertFalse(snapshot["valid"])
        self.assertNotIn("weather_postal_code", snapshot)
        self.assertNotIn("latitude", snapshot)
        self.assertNotIn("longitude", snapshot)


if __name__ == "__main__":
    unittest.main()
