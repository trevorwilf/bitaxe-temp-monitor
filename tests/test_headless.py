import os
import tempfile
import unittest
from unittest import mock

import config
import headless


def configured_miner():
    miner = config._new_miner(
        "Gamma", "192.168.1.42", "Test Miner", "00:00:5E:00:53:AB"
    )
    miner.update({
        "min_freq": 500,
        "max_freq": 700,
        "start_freq": 600,
        "min_volt": 1000,
        "max_volt": 1200,
        "start_volt": 1100,
        "max_temp": 70,
        "max_watts": 50,
        "max_vr_temp": 90,
        "enabled": True,
    })
    return miner


class HeadlessApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None
        current = config.get_default_config()
        current["miners"] = [configured_miner()]
        config.save_config(current)
        self.original_startup_recovery_release_done = (
            headless._startup_recovery_release_done
        )
        headless._startup_recovery_release_done = False
        headless.app.config.update(TESTING=True)
        self.client = headless.app.test_client()

    def tearDown(self):
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        headless._startup_recovery_release_done = (
            self.original_startup_recovery_release_done
        )
        self.temp_dir.cleanup()

    @mock.patch("headless.get_system_info")
    def test_unknown_miner_id_is_not_used_as_network_target(self, get_info):
        response = self.client.get("/api/miner-info/example.com")
        self.assertEqual(response.status_code, 404)
        get_info.assert_not_called()

    @mock.patch("headless.restart_bitaxe")
    def test_cross_site_control_request_is_rejected(self, restart):
        response = self.client.post(
            "/api/restart-miner/192.168.1.42",
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(response.status_code, 403)
        restart.assert_not_called()

    def test_invalid_add_target_and_oversized_scan_return_400(self):
        response = self.client.post(
            "/api/miners", json={"ip": "http://example.com/path"}
        )
        self.assertEqual(response.status_code, 400)

        response = self.client.post(
            "/api/scan",
            json={"start_ip": "10.0.0.1", "end_ip": "10.0.8.1"},
        )
        self.assertEqual(response.status_code, 400)

    def test_partial_global_update_preserves_miners(self):
        response = self.client.post("/api/settings", json={"voltage_step": 20})
        self.assertEqual(response.status_code, 200)
        updated = config.load_config()
        self.assertEqual(updated["voltage_step"], 20)
        self.assertEqual(len(updated["miners"]), 1)

    @mock.patch("headless._start_autotuning_workers")
    def test_start_route_uses_request_independent_worker_start(self, start_workers):
        start_workers.return_value = ("Autotuning started.", 200)

        response = self.client.post("/api/autotune/start")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["message"], "Autotuning started.")
        start_workers.assert_called_once_with()

    @mock.patch("headless._start_autotuning_workers")
    @mock.patch("headless.load_config")
    def test_headless_autostart_is_explicit_and_idempotent(
        self, load_config, start_workers
    ):
        load_config.return_value = {"headless_autostart_autotune": False}
        self.assertFalse(headless.start_headless_autotune_once())
        start_workers.assert_not_called()

        load_config.return_value = {"headless_autostart_autotune": True}
        start_workers.return_value = ("Autotuning started.", 200)
        self.assertTrue(headless.start_headless_autotune_once())

        start_workers.return_value = ("Autotuner is already running.", 400)
        self.assertTrue(headless.start_headless_autotune_once())

    @mock.patch("headless.start_pool_health_watcher")
    @mock.patch("headless.start_headless_autotune_supervisor")
    @mock.patch("headless.start_daily_reset_watcher")
    def test_gunicorn_factory_starts_all_headless_maintenance(
        self, daily_watcher, autotune_supervisor, pool_watcher
    ):
        self.assertIs(headless.create_app(), headless.app)
        daily_watcher.assert_called_once_with()
        autotune_supervisor.assert_called_once_with()
        pool_watcher.assert_called_once_with()

    @mock.patch("headless.log_message")
    @mock.patch("headless.release_automatic_recovery_holds_for_enabled_miners")
    def test_startup_recovery_lockout_release_runs_once_before_workers(
        self, release_holds, log_message
    ):
        cfg = {
            "headless_autostart_autotune": True,
            "headless_clear_recovery_lockout_on_startup": True,
        }
        release_holds.return_value = [{
            "released": True,
            "miner": "Gamma",
            "reason": "restart budget exhausted",
            "effective_safe_frequency_mhz": 525,
            "effective_safe_voltage_mv": 1175,
        }]

        first = headless.release_startup_recovery_lockouts_once(cfg)
        second = headless.release_startup_recovery_lockouts_once(cfg)

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        release_holds.assert_called_once_with(cfg)
        self.assertTrue(
            any(
                "retrying from 525MHz/1175mV" in call.args[0]
                for call in log_message.call_args_list
            )
        )

    @mock.patch("headless.release_automatic_recovery_holds_for_enabled_miners")
    def test_startup_recovery_release_is_opt_in(self, release_holds):
        result = headless.release_startup_recovery_lockouts_once({
            "headless_autostart_autotune": True,
            "headless_clear_recovery_lockout_on_startup": False,
        })

        self.assertEqual(result, [])
        release_holds.assert_not_called()

    @mock.patch("headless.get_hypertune_status")
    @mock.patch("headless.is_autotuning_active", return_value=True)
    def test_autotune_status_exposes_optimizer_state(self, _active, status):
        status.return_value = {
            "192.168.1.42": {
                "phase": "maximize",
                "role": "challenger",
                "champion": {"frequency_mhz": 1000, "voltage_mv": 1200},
            }
        }

        response = self.client.get("/api/autotune/status")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["active"])
        self.assertEqual(payload["miners"]["192.168.1.42"]["phase"], "maximize")

    @mock.patch("headless.get_system_info")
    def test_canonical_device_id_resolves_to_the_configured_host(self, get_info):
        get_info.return_value = {"hashRate": 1000}
        response = self.client.get("/api/miner-info/mac:00005e0053ab")
        self.assertEqual(response.status_code, 200)
        get_info.assert_called_once_with("192.168.1.42")

    def test_firmware_capability_registry_is_exposed_read_only(self):
        response = self.client.get("/api/capabilities")
        self.assertEqual(response.status_code, 200)
        identifiers = {
            item["capability_id"]
            for item in response.get_json()["capabilities"]
        }
        self.assertIn("bitaxe-gamma-600", identifiers)
        self.assertIn("bitaxe-gamma-turbo-800", identifiers)

    @mock.patch("headless.get_hardened_profile_status")
    def test_hardened_profile_ledger_is_exposed_read_only(self, status):
        status.return_value = {
            "device_id": "mac:00005e0053ab",
            "profile_count": 1,
            "best_profile": {
                "level": "restart_qualified",
                "point": {"frequency_mhz": 1000, "voltage_mv": 1250},
            },
        }
        response = self.client.get(
            "/api/hardened-profiles/mac:00005e0053ab"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["profile_count"], 1)
        status.assert_called_once_with("mac:00005e0053ab")

    def test_read_only_or_unknown_setting_is_rejected(self):
        response = self.client.post("/api/settings", json={"logs_dir": "C:/Windows"})
        self.assertEqual(response.status_code, 400)

    def test_saving_display_fields_preserves_tuning_fields(self):
        original = config.load_config()["miners"][0]
        response = self.client.post(
            "/api/miners/save",
            json={
                "miners": [{
                    "nickname": "Renamed",
                    "type": original["type"],
                    "ip": original["ip"],
                    "mac": original["mac"],
                }]
            },
        )
        self.assertEqual(response.status_code, 200)
        updated = config.load_config()["miners"][0]
        self.assertEqual(updated["nickname"], "Renamed")
        self.assertEqual(updated["start_freq"], 600)
        self.assertEqual(updated["start_volt"], 1100)
        self.assertTrue(updated["enabled"])

    def test_partial_display_save_does_not_delete_omitted_miners(self):
        current = config.load_config()
        current["miners"].append(
            config._new_miner(
                "Supra", "192.168.1.43", "Second Miner", "1C:DB:D4:55:A8:DD"
            )
        )
        config.save_config(current)
        original = current["miners"][0]

        response = self.client.post(
            "/api/miners/save",
            json={
                "miners": [{
                    "nickname": "Renamed",
                    "type": original["type"],
                    "ip": original["ip"],
                    "mac": original["mac"],
                }]
            },
        )

        self.assertEqual(response.status_code, 200)
        updated = config.load_config()["miners"]
        self.assertEqual(len(updated), 2)
        self.assertEqual(updated[1]["nickname"], "Second Miner")

    def test_open_web_ui_returns_configured_url_without_host_browser_side_effect(self):
        response = self.client.get("/api/open-web-ui/00:00:5E:00:53:AB")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["url"], "http://192.168.1.42")

    @mock.patch("headless.clear_recovery_state")
    def test_clear_recovery_uses_only_the_configured_target(self, clear_state):
        clear_state.return_value = "cleared"
        response = self.client.post(
            "/api/recovery/clear/00:00:5E:00:53:AB"
        )
        self.assertEqual(response.status_code, 200)
        clear_state.assert_called_once_with("192.168.1.42")

        response = self.client.post("/api/recovery/clear/example.com")
        self.assertEqual(response.status_code, 404)
        clear_state.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class PoolGroupRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None
        current = config.get_default_config()
        current["miners"] = [configured_miner()]
        config.save_config(current)
        headless.app.config.update(TESTING=True)
        self.client = headless.app.test_client()
        self.group = {
            "name": "BCH2 SoloPool",
            "stratumURL": "bch2.solopool.org",
            "stratumPort": 8010,
            "stratumUser": "bitcoincashii:qq0example.worker1",
        }

    def tearDown(self):
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        self.temp_dir.cleanup()

    def test_save_and_get_pool_groups_roundtrip(self):
        response = self.client.post(
            "/api/pools/save", json={"pool_groups": [self.group]}
        )
        self.assertEqual(response.status_code, 200)
        listed = self.client.get("/api/pools").get_json()["pool_groups"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["name"], "BCH2 SoloPool")
        self.assertEqual(listed[0]["stratumPort"], 8010)
        self.assertEqual(
            config.load_config()["pool_groups"][0]["stratumURL"],
            "bch2.solopool.org",
        )

    @mock.patch("headless.restart_bitaxe")
    @mock.patch("autotune.requests.patch")
    @mock.patch("autotune.get_system_info")
    def test_managed_presets_apply_independent_fallback_and_preserve_payout(self, get_info, patch, restart):
        address = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
        response = self.client.post("/api/bitcoin-solo/setup", json={"address": address})
        self.assertEqual(response.status_code, 200)
        patch.return_value.is_redirect = False
        restart.return_value = "192.168.1.42 -> Restart initiated."
        for name, primary, fallback in (
            ("Solo CKPool Bitcoin", "stratum.ckpool.org", "solo.stratum.braiins.com"),
            ("Braiins Bitcoin Solo", "solo.stratum.braiins.com", "stratum.ckpool.org"),
        ):
            with self.subTest(name=name):
                get_info.side_effect = [
                    {"stratumURL": "old.example.org"},
                    {"stratumURL": primary, "stratumPort": 3333, "stratumUser": address,
                     "fallbackStratumURL": fallback, "fallbackStratumPort": 3333,
                     "fallbackStratumUser": address},
                ]
                response = self.client.post("/api/pools/apply", json={
                    "miner": "00:00:5E:00:53:AB", "name": name,
                })
                self.assertEqual(response.status_code, 200)
                settings = patch.call_args.kwargs["json"]
                self.assertEqual(settings["stratumURL"], primary)
                self.assertEqual(settings["fallbackStratumURL"], fallback)
                self.assertEqual(settings["stratumPort"], 3333)
                self.assertEqual(settings["fallbackStratumPort"], 3333)
                self.assertEqual(settings["stratumUser"], address)
                self.assertEqual(settings["fallbackStratumUser"], address)
                self.assertEqual(settings["stratumPassword"], "x")
                self.assertEqual(settings["fallbackStratumPassword"], "x")
                self.assertNotIn("frequency", settings)
                self.assertNotIn("coreVoltage", settings)
        self.assertEqual(restart.call_count, 2)

    def test_save_rejects_invalid_group_without_persisting(self):
        bad = dict(self.group, stratumURL="stratum+tcp://x:3333")
        response = self.client.post("/api/pools/save", json={"pool_groups": [bad]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(config.load_config()["pool_groups"], [])

    @mock.patch("headless.restart_bitaxe")
    @mock.patch("headless.apply_pool_settings")
    def test_apply_patches_configured_ip_then_restarts(self, apply_pool, restart):
        self.client.post("/api/pools/save", json={"pool_groups": [self.group]})
        apply_pool.return_value = (True, "192.168.1.42 -> Applied pool")
        restart.return_value = "192.168.1.42 -> Restart initiated."
        response = self.client.post(
            "/api/pools/apply",
            json={"miner": "00:00:5E:00:53:AB", "name": "bch2 solopool"},
        )
        self.assertEqual(response.status_code, 200)
        called_ip, called_group = apply_pool.call_args[0]
        self.assertEqual(called_ip, "192.168.1.42")
        self.assertEqual(called_group["stratumURL"], "bch2.solopool.org")
        restart.assert_called_once_with("192.168.1.42")

    @mock.patch("headless.restart_bitaxe")
    @mock.patch("headless.apply_pool_settings")
    def test_apply_unknown_miner_or_group_is_404(self, apply_pool, restart):
        self.client.post("/api/pools/save", json={"pool_groups": [self.group]})
        response = self.client.post(
            "/api/pools/apply",
            json={"miner": "AA:AA:AA:AA:AA:AA", "name": "BCH2 SoloPool"},
        )
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            "/api/pools/apply",
            json={"miner": "00:00:5E:00:53:AB", "name": "missing"},
        )
        self.assertEqual(response.status_code, 404)
        apply_pool.assert_not_called()
        restart.assert_not_called()

    @mock.patch("headless.restart_bitaxe")
    @mock.patch("headless.apply_pool_settings")
    def test_apply_failure_returns_502_and_skips_restart(self, apply_pool, restart):
        self.client.post("/api/pools/save", json={"pool_groups": [self.group]})
        apply_pool.return_value = (False, "192.168.1.42 -> Error setting pool: boom")
        response = self.client.post(
            "/api/pools/apply",
            json={"miner": "00:00:5E:00:53:AB", "name": "BCH2 SoloPool"},
        )
        self.assertEqual(response.status_code, 502)
        restart.assert_not_called()

    @mock.patch("headless.restart_bitaxe")
    @mock.patch("autotune.requests.patch")
    @mock.patch("autotune.get_system_info")
    def test_ignored_pool_write_is_not_reported_as_success_or_restarted(self, get_info, patch, restart):
        self.client.post("/api/pools/save", json={"pool_groups": [self.group]})
        get_info.return_value = {"stratumURL": "unchanged.example.org"}
        patch.return_value.is_redirect = False
        response = self.client.post("/api/pools/apply", json={
            "miner": "00:00:5E:00:53:AB", "name": self.group["name"],
        })
        self.assertEqual(response.status_code, 502)
        self.assertIn("not verified", response.get_json()["message"])
        restart.assert_not_called()


class FakeStratumServer:
    """Minimal scripted stratum server for pool health-check tests."""

    def __init__(self, authorize_result=True, authorize_error=None, send_notify=True):
        import json as _json
        import socket as _socket
        import threading as _threading
        self._json = _json
        self.authorize_result = authorize_result
        self.authorize_error = authorize_error
        self.send_notify = send_notify
        self.listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = _threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return
        try:
            conn.settimeout(5)
            reader = conn.makefile("r", encoding="utf-8")

            def reply(payload):
                conn.sendall((self._json.dumps(payload) + "\n").encode())

            for _ in range(4):
                line = reader.readline()
                if not line:
                    break
                msg = self._json.loads(line)
                if msg.get("method") == "mining.subscribe":
                    reply({"id": msg["id"], "result": [[], "08000002", 4], "error": None})
                    if self.send_notify:
                        reply({"id": None, "method": "mining.notify", "params": ["job1"]})
                elif msg.get("method") == "mining.authorize":
                    reply({
                        "id": msg["id"],
                        "result": self.authorize_result,
                        "error": self.authorize_error,
                    })
                    break
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        try:
            self.listener.close()
        except OSError:
            pass


class PoolHealthTestTests(unittest.TestCase):
    def probe(self, port, **overrides):
        import autotune
        pool = {
            "stratumURL": "127.0.0.1",
            "stratumPort": port,
            "stratumUser": "addr.worker",
            "stratumPassword": "x",
        }
        pool.update(overrides)
        return autotune.test_pool_connection(pool, timeout_seconds=3.0)

    def test_healthy_handshake_reports_ok_with_job(self):
        server = FakeStratumServer()
        try:
            result = self.probe(server.port)
        finally:
            server.close()
        self.assertTrue(result["ok"])
        self.assertTrue(result["connect_ok"])
        self.assertTrue(result["subscribe_ok"])
        self.assertTrue(result["authorize_ok"])
        self.assertTrue(result["job_received"])
        self.assertIsNotNone(result["latency_ms"])

    def test_rejected_authorization_is_reported(self):
        server = FakeStratumServer(authorize_result=False)
        try:
            result = self.probe(server.port)
        finally:
            server.close()
        self.assertFalse(result["ok"])
        self.assertTrue(result["subscribe_ok"])
        self.assertFalse(result["authorize_ok"])
        self.assertIn("authorize failed", result["message"])

    def test_connection_refused_is_reported(self):
        import socket as _socket
        probe_sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        probe_sock.bind(("127.0.0.1", 0))
        dead_port = probe_sock.getsockname()[1]
        probe_sock.close()
        result = self.probe(dead_port)
        self.assertFalse(result["ok"])
        self.assertFalse(result["connect_ok"])
        self.assertIn("failed", result["message"].lower())

    def test_missing_fields_fail_fast(self):
        result = self.probe(0)
        self.assertFalse(result["ok"])
        self.assertIn("missing", result["message"])


class PoolTestRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None
        current = config.get_default_config()
        current["pool_groups"] = config.validate_pool_groups([{
            "name": "Test Pool",
            "stratumURL": "pool.example.org",
            "stratumPort": 3333,
            "stratumUser": "addr.worker",
        }])
        config.save_config(current)
        headless.app.config.update(TESTING=True)
        self.client = headless.app.test_client()

    def tearDown(self):
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        self.temp_dir.cleanup()

    @mock.patch("headless.test_pool_connection")
    def test_saved_group_is_tested_by_name(self, probe):
        probe.return_value = {"ok": True, "host": "pool.example.org", "port": 3333, "message": "healthy"}
        response = self.client.post("/api/pools/test", json={"name": "test pool"})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["ok"])
        self.assertIsNone(body["fallback"])
        probe.assert_called_once()

    @mock.patch("headless.test_pool_connection")
    def test_unknown_group_is_404(self, probe):
        response = self.client.post("/api/pools/test", json={"name": "nope"})
        self.assertEqual(response.status_code, 404)
        probe.assert_not_called()

    @mock.patch("headless.test_pool_connection")
    def test_adhoc_pool_object_is_validated_then_tested(self, probe):
        probe.return_value = {"ok": False, "host": "x", "port": 1, "message": "down"}
        response = self.client.post(
            "/api/pools/test",
            json={"pool": {
                "name": "Adhoc",
                "stratumURL": "adhoc.example.org",
                "stratumPort": 3333,
                "stratumUser": "addr.worker",
            }},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["ok"])
        response = self.client.post(
            "/api/pools/test",
            json={"pool": {"name": "Bad", "stratumURL": "http://x/y", "stratumPort": 1, "stratumUser": "u"}},
        )
        self.assertEqual(response.status_code, 400)


class PoolHealthWatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None
        current = config.get_default_config()
        current["pool_groups"] = config.validate_pool_groups([{
            "name": "Test Pool",
            "stratumURL": "pool.example.org",
            "stratumPort": 3333,
            "stratumUser": "addr.worker",
        }])
        config.save_config(current)
        headless.app.config.update(TESTING=True)
        self.client = headless.app.test_client()
        with headless._pool_health_lock:
            headless._pool_health.clear()
        headless._pool_health_wake.clear()

    def tearDown(self):
        with headless._pool_health_lock:
            headless._pool_health.clear()
        headless._pool_health_wake.clear()
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        self.temp_dir.cleanup()

    def test_get_pools_exposes_recorded_health_with_age(self):
        headless._record_pool_health("Test Pool", {
            "ok": True,
            "primary": {"ok": True, "message": "healthy"},
            "fallback": None,
        })
        body = self.client.get("/api/pools").get_json()
        health = body["health"]["Test Pool"]
        self.assertTrue(health["ok"])
        self.assertGreaterEqual(health["age_seconds"], 0)
        self.assertEqual(health["primary"]["message"], "healthy")

    def test_saving_groups_wakes_the_watcher(self):
        self.assertFalse(headless._pool_health_wake.is_set())
        response = self.client.post("/api/pools/save", json={"pool_groups": [{
            "name": "Another",
            "stratumURL": "other.example.org",
            "stratumPort": 3333,
            "stratumUser": "addr.worker",
        }]})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(headless._pool_health_wake.is_set())

    @mock.patch("headless.test_pool_connection")
    def test_manual_named_test_records_health_for_badge(self, probe):
        probe.return_value = {
            "ok": True, "host": "pool.example.org", "port": 3333,
            "message": "healthy",
        }
        response = self.client.post("/api/pools/test", json={"name": "Test Pool"})
        self.assertEqual(response.status_code, 200)
        health = self.client.get("/api/pools").get_json()["health"]
        self.assertIn("Test Pool", health)
        self.assertTrue(health["Test Pool"]["ok"])

    @mock.patch("headless.test_pool_connection")
    def test_adhoc_test_does_not_pollute_health_store(self, probe):
        probe.return_value = {
            "ok": True, "host": "x.example.org", "port": 3333, "message": "healthy",
        }
        response = self.client.post("/api/pools/test", json={"pool": {
            "name": "Unsaved",
            "stratumURL": "x.example.org",
            "stratumPort": 3333,
            "stratumUser": "addr.worker",
        }})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get("/api/pools").get_json()["health"], {})


class WalletAndCoinRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config_file = config.CONFIG_FILE
        self.original_last_good = config._last_good_config
        config.CONFIG_FILE = os.path.join(self.temp_dir.name, "config.json")
        config._last_good_config = None
        current = config.get_default_config()
        current["miners"] = [configured_miner()]
        current["wallets"] = config.validate_wallets([
            {"coin": "BCH2", "address": "bitcoincashii:qr2example"},
        ])
        current["pool_groups"] = config.validate_pool_groups([
            {
                "name": "Cheap BCH2",
                "coin": "BCH2",
                "fee_pct": 0.5,
                "stratumURL": "cheap.example.org",
                "stratumPort": 3333,
                "stratumUser": "{wallet}.worker",
            },
            {
                "name": "Backup BCH2",
                "coin": "BCH2",
                "fee_pct": 1.5,
                "stratumURL": "backup.example.org",
                "stratumPort": 3333,
                "stratumUser": "{wallet}.worker",
            },
            {
                "name": "Other Coin",
                "coin": "XYZ",
                "fee_pct": 0.1,
                "stratumURL": "xyz.example.org",
                "stratumPort": 3333,
                "stratumUser": "literaluser.worker",
            },
        ])
        config.save_config(current)
        headless.app.config.update(TESTING=True)
        self.client = headless.app.test_client()
        with headless._pool_health_lock:
            headless._pool_health.clear()

    def tearDown(self):
        with headless._pool_health_lock:
            headless._pool_health.clear()
        config.CONFIG_FILE = self.original_config_file
        config._last_good_config = self.original_last_good
        self.temp_dir.cleanup()

    def test_wallet_save_and_get_roundtrip(self):
        response = self.client.post("/api/wallets/save", json={"wallets": [
            {"coin": "BCH2", "address": "bitcoincashii:qrnew"},
            {
                "coin": "BTC",
                "address": "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
            },
        ]})
        self.assertEqual(response.status_code, 200)
        listed = self.client.get("/api/wallets").get_json()["wallets"]
        self.assertEqual([w["coin"] for w in listed], ["BCH2", "BTC"])

    def test_invalid_wallet_is_rejected(self):
        response = self.client.post(
            "/api/wallets/save", json={"wallets": [{"coin": "X", "address": "bad addr"}]}
        )
        self.assertEqual(response.status_code, 400)

    @mock.patch("headless.test_pool_connection")
    def test_named_test_substitutes_wallet_placeholder(self, probe):
        probe.return_value = {
            "ok": True, "host": "cheap.example.org", "port": 3333, "message": "healthy",
        }
        response = self.client.post("/api/pools/test", json={"name": "Cheap BCH2"})
        self.assertEqual(response.status_code, 200)
        tested_group = probe.call_args[0][0]
        self.assertEqual(tested_group["stratumUser"], "bitcoincashii:qr2example.worker")

    @mock.patch("headless.test_pool_connection")
    def test_placeholder_without_wallet_is_rejected_and_recorded(self, probe):
        self.client.post("/api/wallets/save", json={"wallets": []})
        response = self.client.post("/api/pools/test", json={"name": "Cheap BCH2"})
        self.assertEqual(response.status_code, 400)
        probe.assert_not_called()
        health = self.client.get("/api/pools").get_json()["health"]
        self.assertFalse(health["Cheap BCH2"]["ok"])
        self.assertIn("no wallet", health["Cheap BCH2"]["primary"]["message"])

    @mock.patch("autotune.restart_bitaxe")
    @mock.patch("autotune.apply_pool_settings")
    @mock.patch("autotune.test_pool_connection")
    def test_apply_coin_picks_cheapest_healthy_group(self, probe, apply_pool, restart):
        def probe_side_effect(group, *args, **kwargs):
            host = group.get("stratumURL")
            return {
                "ok": host == "backup.example.org",
                "host": host,
                "port": group.get("stratumPort"),
                "message": "healthy" if host == "backup.example.org" else "timed out",
            }
        probe.side_effect = probe_side_effect
        apply_pool.return_value = (True, "applied")
        restart.return_value = "192.168.1.42 -> Restart initiated."
        response = self.client.post(
            "/api/pools/apply-coin",
            json={"miner": "00:00:5E:00:53:AB", "coin": "bch2"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["applied_group"], "Backup BCH2")
        self.assertEqual(len(body["skipped"]), 1)
        applied_group = apply_pool.call_args[0][1]
        self.assertEqual(applied_group["stratumUser"], "bitcoincashii:qr2example.worker")
        restart.assert_called_once_with("192.168.1.42")

    @mock.patch("autotune.restart_bitaxe")
    @mock.patch("autotune.apply_pool_settings")
    @mock.patch("autotune.test_pool_connection")
    def test_apply_coin_fails_when_no_group_is_healthy(self, probe, apply_pool, restart):
        probe.return_value = {"ok": False, "host": "x", "port": 1, "message": "down"}
        response = self.client.post(
            "/api/pools/apply-coin",
            json={"miner": "00:00:5E:00:53:AB", "coin": "BCH2"},
        )
        self.assertEqual(response.status_code, 502)
        apply_pool.assert_not_called()
        restart.assert_not_called()

    def test_apply_coin_unknown_coin_or_miner_is_404(self):
        response = self.client.post(
            "/api/pools/apply-coin",
            json={"miner": "00:00:5E:00:53:AB", "coin": "DOGE"},
        )
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            "/api/pools/apply-coin",
            json={"miner": "AA:AA:AA:AA:AA:AA", "coin": "BCH2"},
        )
        self.assertEqual(response.status_code, 404)

    def test_bitcoin_solo_setup_is_idempotent_and_preserves_other_coins(self):
        address = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"

        first = self.client.post(
            "/api/bitcoin-solo/setup", json={"address": address}
        )
        second = self.client.post(
            "/api/bitcoin-solo/setup", json={"address": address}
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        saved = config.load_config()
        self.assertEqual(
            {wallet["coin"] for wallet in saved["wallets"]},
            {"BCH2", "BTC"},
        )
        managed = [
            group for group in saved["pool_groups"]
            if group["name"] in config.BITCOIN_SOLO_POOL_GROUP_NAMES
        ]
        self.assertEqual(len(managed), 2)
        self.assertEqual(
            next(group for group in managed if group["name"] == "Braiins Bitcoin Solo")[
                "fallbackStratumPort"
            ],
            3333,
        )
        status = self.client.get("/api/bitcoin-solo").get_json()
        self.assertTrue(status["configured"])
        self.assertEqual(status["address"], address)

    def test_bitcoin_solo_setup_rejects_invalid_address_without_mutating(self):
        before = config.load_config()
        response = self.client.post(
            "/api/bitcoin-solo/setup", json={"address": "bc1qbad-checksum"}
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("checksum", response.get_json()["message"].lower())
        self.assertEqual(config.load_config(), before)

    @mock.patch("autotune.restart_bitaxe")
    @mock.patch("autotune.apply_pool_settings")
    @mock.patch("autotune.test_pool_connection")
    def test_managed_bitcoin_setup_switches_to_braiins_with_resolved_address(
        self, probe, apply_pool, restart
    ):
        address = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
        probe.return_value = {
            "ok": True,
            "host": "solo.stratum.braiins.com",
            "port": 3333,
            "message": "healthy",
            "latency_ms": 25.0,
        }
        apply_pool.return_value = (True, "applied")
        restart.return_value = "192.168.1.42 -> Restart initiated."
        self.client.post("/api/bitcoin-solo/setup", json={"address": address})

        response = self.client.post(
            "/api/pools/apply-coin",
            json={"miner": "00:00:5E:00:53:AB", "coin": "BTC"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["applied_group"], "Braiins Bitcoin Solo")
        applied = apply_pool.call_args[0][1]
        self.assertEqual(applied["stratumURL"], "solo.stratum.braiins.com")
        self.assertEqual(applied["stratumUser"], address)
        self.assertEqual(applied["fallbackStratumUser"], address)
        restart.assert_called_once_with("192.168.1.42")


class PoolSelectionLatencyTests(unittest.TestCase):
    @mock.patch("autotune.restart_bitaxe")
    @mock.patch("autotune.apply_pool_settings")
    @mock.patch("autotune.test_pool_connection")
    def test_latency_breaks_fee_ties_and_cheapest_tier_wins_first(self, probe, apply_pool, restart):
        import autotune
        cfg = {
            "wallets": [],
            "pool_groups": [
                {"name": "A-Slow", "coin": "BC2", "fee_pct": 1.0,
                 "stratumURL": "slow.example.org", "stratumPort": 1, "stratumUser": "u.w"},
                {"name": "B-Fast", "coin": "BC2", "fee_pct": 1.0,
                 "stratumURL": "fast.example.org", "stratumPort": 1, "stratumUser": "u.w"},
                {"name": "C-Cheapest-Down", "coin": "BC2", "fee_pct": 0.5,
                 "stratumURL": "down.example.org", "stratumPort": 1, "stratumUser": "u.w"},
            ],
        }

        def probe_side_effect(group):
            host = group["stratumURL"]
            if host == "down.example.org":
                return {"ok": False, "host": host, "port": 1,
                        "message": "timed out", "latency_ms": None}
            return {"ok": True, "host": host, "port": 1, "message": "healthy",
                    "latency_ms": 300.0 if host == "slow.example.org" else 80.0}

        probe.side_effect = probe_side_effect
        apply_pool.return_value = (True, "applied")
        restart.return_value = "192.168.1.42 -> Restart initiated."
        ok, name, message, tried = autotune.select_and_apply_pool_for_coin(
            "192.168.1.42", "BC2", cfg
        )
        self.assertTrue(ok)
        self.assertEqual(name, "B-Fast")
        self.assertTrue(any("C-Cheapest-Down" in item for item in tried))
        self.assertTrue(any("A-Slow" in item and "latency" in item for item in tried))
        applied = apply_pool.call_args[0][1]
        self.assertEqual(applied["stratumURL"], "fast.example.org")

    @mock.patch("autotune.test_pool_connection")
    def test_exclusion_prevents_returning_to_the_broken_pool(self, probe):
        import autotune
        cfg = {"wallets": [], "pool_groups": [
            {"name": "Only", "coin": "BC2", "fee_pct": 1.0,
             "stratumURL": "x.example.org", "stratumPort": 1, "stratumUser": "u.w"},
        ]}
        ok, name, message, tried = autotune.select_and_apply_pool_for_coin(
            "192.168.1.42", "BC2", cfg, exclude_names=["Only"]
        )
        self.assertFalse(ok)
        self.assertIsNone(name)
        probe.assert_not_called()
