"""Per-miner lifecycle and configuration. No network or real worker writes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import copy
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import autotune
import config
import headless
from tests.test_capabilities import gamma_info
from tests.test_headless import configured_miner


class FleetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(config, CONFIG_FILE=os.path.join(tmp.name, "cfg.json"),
                                                _last_good_config=None))
        self.stack.enter_context(patch.multiple(headless, _workers={}, _manually_stopped=set(),
                                                log_message=Mock(), monitor_and_adjust=self.run_worker))
        self.create_fleet()
        self.client = headless.app.test_client()
        self.exit = threading.Event()
        self.addCleanup(self.shutdown)

    def create_fleet(self):
        a, b = configured_miner(), configured_miner()
        b.update(mac="00:00:5E:00:53:AC", ip="192.0.2.2", max_freq=750)
        b["device_id"] = config.canonical_device_id(b["mac"])
        self.a, self.b = a["device_id"], b["device_id"]
        config.save_config(dict(config.get_default_config(), miners=[a, b]))

    def run_worker(self, *args, **kwargs):
        args[-1].wait(10)
        self.exit.wait(10)  # Simulate a final flush after a stop request.

    def shutdown(self):
        self.exit.set()
        for worker in list(headless._workers.values()):
            worker.stop.set()
            worker.thread.join(3)
            self.assertFalse(worker.thread.is_alive())

    def post(self, device, action="start"):
        return self.client.post(f"/api/autotune/workers/{device}/{action}")

    def save(self, device, original, **changes):
        return self.client.patch(f"/api/autotune/settings/{device}",
                                 json=dict(original=original, changes=changes))

    def test_independent_stop_save_start_and_shutdown_barrier(self):
        self.assertEqual(self.client.post("/api/autotune/start").status_code, 200)
        a, b = (headless._workers[k] for k in (self.a, self.b))
        self.assertIsNot(a.stop, b.stop)
        self.assertEqual(self.post(self.b, "stop").status_code, 202)
        self.assertFalse(a.stop.is_set())
        self.assertTrue(b.stop.is_set())
        rows = config.get_miners()
        self.assertEqual(self.client.get("/api/autotune/status").json["workers"],
                         {self.a: "running", self.b: "stopping"})
        self.assertEqual(self.post(self.b).status_code, 409)
        self.assertEqual(self.save(self.b, rows[1], max_freq=800).status_code, 409)
        self.exit.set()
        b.thread.join(2)
        self.assertEqual(self.save(self.a, rows[0], max_freq=800).status_code, 409)
        self.assertEqual(self.save(self.b, rows[1], max_freq=800).status_code, 200)
        self.assertEqual(config.get_miners()[1]["max_freq"], 800)
        self.assertEqual(config.get_miners()[0], rows[0])
        self.assertEqual(headless._start_autotuning_workers(automatic=True)[1], 400)
        self.assertEqual(self.post(self.b).status_code, 200)
        self.assertIs(a, headless._workers[self.a])
        self.assertFalse(a.stop.is_set())
        self.assertIsNot(b, headless._workers[self.b])
        self.client.post("/api/autotune/stop")
        self.assertTrue(a.stop.is_set())
        self.assertTrue(headless._workers[self.b].stop.is_set())

    def test_concurrent_start_owns_one_worker_and_bulk_start_fills_gap(self):
        def start(_):
            with headless.app.test_client() as client:
                return client.post(f"/api/autotune/workers/{self.a}/start").status_code
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sorted(pool.map(start, range(6))), [200] + [409]*5)
        first = headless._workers[self.a]
        self.assertEqual(self.client.post("/api/autotune/start").status_code, 200)
        self.assertIs(headless._workers[self.a], first)
        self.assertEqual(set(headless._live_workers()), {self.a, self.b})

    def test_stale_settings_wrong_mac_and_invalid_changes_are_rejected(self):
        a, b = config.get_miners()
        self.assertEqual(self.post(a["ip"]).status_code, 404)
        self.assertEqual(self.post(a["ip"], "stop").status_code, 409)
        self.assertEqual(self.save(self.b, a, max_freq=800).status_code, 409)
        self.assertEqual(self.save(self.b, b, ip="192.0.2.4").status_code, 400)
        self.assertEqual(self.save(self.b, b, max_freq=400).status_code, 400)
        self.assertEqual(self.save(self.b, b, policy_overrides={"unsafe": 1}).status_code, 400)
        self.assertEqual(self.save(self.b, b, enabled=False).status_code, 200)
        self.assertEqual(self.post(self.b).status_code, 409)
        self.assertEqual(self.save(self.b, b, enabled=True).status_code, 409)
        self.assertFalse(config.get_miners()[1]["enabled"])

    def test_supervision_detects_one_lost_worker_and_respects_intentional_stops(self):
        cfg = config.load_config()
        self.assertFalse(headless._needs_autostart(cfg))
        cfg["headless_autostart_autotune"] = True
        self.assertEqual(self.client.post("/api/autotune/start").status_code, 200)
        self.assertFalse(headless._needs_autostart(cfg))
        self.exit.set()
        a, b = headless._workers[self.a], headless._workers[self.b]
        b.stop.set()  # Unexpected termination without a user stop request.
        b.thread.join(2)
        self.assertTrue(headless._needs_autostart(cfg))
        self.assertEqual(headless._start_autotuning_workers(automatic=True)[1], 200)
        self.assertIs(headless._workers[self.a], a)
        self.assertIsNot(headless._workers[self.b], b)
        self.assertEqual(self.post(self.b, "stop").status_code, 202)
        headless._workers[self.b].thread.join(2)
        self.assertFalse(headless._needs_autostart(cfg))
        self.client.post("/api/autotune/stop")
        a.thread.join(2)
        self.assertFalse(headless._needs_autostart(cfg))
        self.assertEqual(self.post(self.a).status_code, 200)
        self.assertNotIn(self.a, headless._manually_stopped)

    def test_stale_bulk_submission_cannot_revert_individual_changes(self):
        rows = config.get_miners()
        self.assertEqual(self.save(self.b, rows[1], max_freq=800).status_code, 200)
        response = self.client.post("/api/settings", json=dict(original_miners=rows, miners=rows))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(config.get_miners()[1]["max_freq"], 800)

    def test_group_stop_suppresses_autostart_even_if_one_worker_already_exited(self):
        self.assertEqual(self.post(self.a).status_code, 200)
        cfg = dict(config.load_config(), headless_autostart_autotune=True)
        self.assertTrue(headless._needs_autostart(cfg))
        self.assertEqual(self.client.post("/api/autotune/stop").status_code, 200)
        self.assertFalse(headless._needs_autostart(cfg))
        self.assertEqual(self.post(self.b).status_code, 200)
        self.assertIn(self.a, headless._manually_stopped)

    def test_add_and_enable_second_board_while_first_keeps_its_worker(self):
        a, b = config.get_miners()
        config.save_config(dict(config.load_config(), miners=[a]))
        self.assertEqual(self.post(self.a).status_code, 200)
        first = headless._workers[self.a]
        response = Mock(status_code=200)
        response.json.return_value = dict(mac=b["mac"], hostname=b["nickname"], boardVersion="601")
        with patch("config.requests.get", return_value=response):
            reply = self.client.post("/api/miners", json={"ip": b["ip"]})
        self.assertEqual(reply.status_code, 200)
        new = reply.json["miners"][1]
        self.assertEqual(new["device_id"], self.b)
        self.assertEqual(new["mode"], "observe")
        self.assertFalse(new["enabled"])
        self.assertEqual(self.post(self.b).status_code, 409)
        settings = {k: b[k] for k in headless._MINER_FIELDS}
        settings.update(mode="observe", policy_overrides={"fan_telemetry_enabled": True})
        self.assertEqual(self.save(self.b, new, **settings).status_code, 200)
        self.assertEqual(self.post(self.b).status_code, 200)
        self.assertIs(headless._workers[self.a], first)
        self.assertFalse(first.stop.is_set())
        self.assertEqual(config.get_miners()[0], a)

    def test_save_echoes_reloadable_defaults_for_another_edit(self):
        b = config.get_miners()[1]
        saved = self.save(self.b, b, max_error_pct="").json["miner"]
        self.assertEqual(saved, config.get_miners()[1])
        self.assertEqual(self.save(self.b, saved, max_freq=800).status_code, 200)

    def test_stop_while_readback_is_in_progress_cancels_write(self):
        stop = threading.Event()
        info = gamma_info()

        def read(_):
            stop.set()
            return info

        with patch.object(autotune, "get_system_info", read), patch("autotune.requests.patch") as send:
            ok, message = autotune.apply_system_settings("192.0.2.2", 1150, 525,
                                                         expected_mac=info["macAddr"], stop_event=stop)
        self.assertFalse(ok)
        self.assertIn("cancelled", message)
        send.assert_not_called()

    def test_duplicate_host_and_reused_address_cannot_transfer_settings(self):
        a, b = config.get_miners()
        with self.assertRaisesRegex(ValueError, "already uses"):
            config.validate_miners([a, dict(b, ip=a["ip"])])
        response = Mock(status_code=200)
        response.json.return_value = dict(macAddr="02:00:00:00:00:03", hostname="new unit")
        with patch("config.requests.get", return_value=response):
            self.assertEqual(self.client.post("/api/miners", json=dict(ip=a["ip"])).status_code, 400)
            self.assertEqual(config.detect_miners(a["ip"], a["ip"]), [])
        row = copy.deepcopy(a)
        row.update(mac="02:00:00:00:00:03", device_id="mac:020000000003")
        self.assertEqual(self.client.post("/api/miners/save", json=dict(miners=[row])).status_code, 400)
        self.assertEqual(config.get_miners(), [a, b])

    def test_real_601_workers_isolate_learning_live_edits_and_stops(self):
        cfg = config.get_default_config()
        cfg.update(logs_dir=os.path.dirname(config.CONFIG_FILE), frequency_step=5, voltage_step=5,
                   refresh_interval=180, autotune_settle_time=0, enforce_safe_pairing=False,
                   hypertune_require_commission_for_active=False, recovery_startup_soak_seconds=0,
                   hypertune_structured_logging_enabled=False, flatline_detection_enabled=False,
                   weather_tracking_enabled=False, miners=config.get_miners())
        info, writes, logs, errors = {}, {}, [], []
        for i, m in enumerate(cfg["miners"]):
            # Identical nicknames and models. Only the hardware identities differ.
            m.update(mode="active", min_freq=1000, max_freq=1100 + i*25, start_freq=1000,
                     min_volt=1175, max_volt=1300, start_volt=1200, max_watts=40, hard_max_watts=42,
                     policy_overrides=dict(hypertune_sustained_search_enabled=True, fan_telemetry_enabled=False,
                                           hypertune_bridge_frequency_step_mhz=25))
            info[m["ip"]] = gamma_info(version="v2.15.4", macAddr=m["mac"], frequency=800,
                                       actualFrequency=800, coreVoltage=1175, coreVoltageActual=1168,
                                       temp=45, vrTemp=51, current=18500, power=26, errorPercentage=0.05)
            writes[m["ip"]] = []
        config.save_config(cfg)
        a, b = info
        epoch = 1800000000
        clock = threading.local()
        ready = threading.Barrier(3, timeout=10)
        release = threading.Event()
        done = threading.Event()

        def now():
            return epoch + getattr(clock, "elapsed", 400)

        def read(host):
            row = info[host]
            rate = row["frequency"] * 2.04
            domains = [rate/4] * 4
            if host == a and row["frequency"] >= 825:
                domains[2] = 0
            return dict(row, uptimeSeconds=now()-epoch+3600, sharesAccepted=(now()-epoch)//5 + 100,
                        sharesRejected=0, expectedHashrate=rate, hashRate=sum(domains),
                        hashrateMonitor={"asics": [{"domains": domains}]})

        def write(host, voltage, frequency, **kw):
            writes[host].append((frequency, voltage))
            info[host].update(coreVoltage=voltage, actualFrequency=frequency, frequency=frequency,
                              coreVoltageActual=voltage-7)
            return True, "synthetic firmware ACK"

        def worker(*args, **kwargs):
            clock.elapsed = 0
            host, stop = args[0], args[-1]

            def wait(seconds):
                clock.elapsed += seconds
                if clock.elapsed >= 400 and not release.is_set():
                    ready.wait()
                    release.wait(10)
                elif host == b and clock.elapsed >= 420:
                    done.set()
                    self.exit.wait(10)
                    stop.set()
                return stop.is_set()
            stop.wait = wait
            try:
                autotune.monitor_and_adjust(*args, **kwargs)
            except Exception as exc:
                errors.append(str(exc))
                ready.abort()

        self.stack.enter_context(patch.multiple(autotune, get_system_info=read, apply_system_settings=write,
                                         get_asic_info=lambda *_: dict(defaultFrequency=800, defaultVoltage=1175),
                                         configure_weather=lambda *_: None, get_weather_snapshot=lambda *_: {},
                                         send_alert=lambda *_: None))
        self.stack.enter_context(patch.multiple(headless, monitor_and_adjust=worker,
                                         log_message=lambda message, *_: logs.append(message)))
        self.stack.enter_context(patch.multiple(autotune.time, time=now, monotonic=now))
        network = self.stack.enter_context(patch("requests.sessions.Session.request", side_effect=AssertionError("network")))
        self.addCleanup(self.shutdown)
        self.addCleanup(release.set)
        self.assertEqual(self.client.post("/api/autotune/start").status_code, 200)
        ready.wait()
        states = self.client.get("/api/autotune/status").json["miners"]
        self.assertEqual(set(states), {a, b})
        self.assertEqual([states[h]["limits"]["frequency_mhz"] for h in (a, b)], [1100, 1125])
        self.assertIn((850, 1175), writes[b], logs[-6:])
        self.assertNotIn((850, 1175), writes[a])
        left, right = [self.client.get("/api/performance/" + key).json["silicon"] for key in (self.a, self.b)]
        self.assertTrue(any(p["weak_domains"] == [3] for p in left["points"]), (left, logs[-6:]))
        self.assertFalse(any(p["issues"] for p in right["points"]))
        revision = states[b]["live_limits"]["revision"]
        edit = dict(revision=revision, changes={"regulator_current_warning_a": 24.5})
        self.assertEqual(self.client.patch("/api/autotune/limits/" + self.a, json=edit).status_code, 409)
        self.assertEqual(self.client.patch("/api/autotune/limits/" + self.b, json=edit).status_code, 202)
        self.assertEqual(self.post(self.a, "stop").status_code, 202)
        release.set()
        headless._workers[self.a].thread.join(3)
        self.assertTrue(done.wait(5), (logs[-8:], errors))
        status = self.client.get("/api/autotune/status").json
        self.assertEqual(status["workers"], {self.b: "running"})
        self.assertEqual(status["miners"][b]["limits"]["current_a"], 24.5)
        self.assertEqual(config.get_miners()[0], cfg["miners"][0])
        self.shutdown()
        self.assertFalse(errors, errors)
        self.assertFalse([m for m in logs if "UNCAUGHT" in m])
        network.assert_not_called()
