"""Optional Playwright check. All requests are intercepted and served locally."""

import argparse
import math
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
HOST = "192.0.2.10"
NOW = int(time.time())
MINER = dict(ip=HOST, mac="02:00:00:00:00:01", nickname="Gamma test bench", type="Gamma", enabled=True)
PAIR = dict(frequency_mhz=1000, voltage_mv=1185)
DEVICE = "mac:020000000001"
OTHER = "mac:020000000002"
MINER.update(device_id=DEVICE, mode="active", max_freq=1200, recovery_freq=575, recovery_volt=1175,
             policy_overrides=dict(hypertune_sustained_search_enabled=True,
                                   hypertune_require_commission_for_active=False, regulator_current_hard_limit_a=29,
                                   hypertune_cooling_profile="bench", fan_telemetry_enabled=False))
SECOND = dict(MINER, device_id=OTHER, mac="02:00:00:00:00:02", nickname="Second Gamma", ip="192.0.2.11",
              enabled=True, mode="observe", max_freq=900, recovery_freq=525, recovery_volt=1150,
              policy_overrides={"hypertune_voltage_step_mv": 5, "regulator_current_hard_limit_a": 26})
TRIP = "regulator_current_hard_limit_a"
WARNING = "regulator_current_warning_a"
NORMAL = "hypertune_timing_max_power_fraction"
PRESSURE = "hypertune_cooling_pressure_max_power_fraction"
ACTIVE = dict(max_freq=1200, max_volt=1340, target_hashrate=2400, max_error_pct=1,
              max_watts=40, hard_max_watts=44.5, max_temp=65, max_vr_temp=89,
              regulator_current_warning_a=25, regulator_current_hard_limit_a=27,
              hypertune_timing_max_power_fraction=0.95, hypertune_cooling_pressure_max_power_fraction=0.95)
MAXIMA = dict(ACTIVE, max_freq=1225, max_volt=1345, target_hashrate=None, max_error_pct=1.25,
              max_watts=44, regulator_current_warning_a=30, regulator_current_hard_limit_a=30,
              hypertune_timing_max_power_fraction=1, hypertune_cooling_pressure_max_power_fraction=1)
LIMITS = dict(state="ready", active=ACTIVE, saved=ACTIVE, revision="v1", pending={}, message="",
              gamma_power_offset_w=5, power_defaults={NORMAL: 0.95, PRESSURE: 0.95}, power_overrides=[],
              bounds={k: {"min": 1 if k in {TRIP, WARNING} else 0.01 if k in {NORMAL, PRESSURE} else None,
                          "max": v} for k, v in MAXIMA.items()})
STATE = dict(
    device_id=DEVICE, live_limits=LIMITS, mode="active", current_point=PAIR, champion=PAIR, phase="maximum_soak", role="champion",
    adjustment="Holding the qualified point through its 24-hour soak.",
    limits=dict(current_a=25, hard_current_a=27, asic_c=65, vr_c=89, power_w=40, hard_power_w=44.5,
                input_mv=4750, error_pct=1),
    telemetry=dict(at=NOW, asic_c=44.1, vr_c=49, watts=33, amps=24.14, ghs=2015,
                   actual_frequency_mhz=1000, actual_voltage_mv=1178, input_mv=5190,
                   required_samples=36, samples=18, window_kind="qualification"),
    window=dict(domains=[500, 502, 513, 501], p10_ghs=1951, error_pct=0.09, forecast_a=24.73, next_step_mhz=5,
                mean_power_w=33.15, trial_power_limit_w=38, peak_power_w=33.52,
                forecast_mhz=1005, asic_slope_c_per_min=0.082, vr_slope_c_per_min=0.469),
    performance=dict(verified_best=dict(**PAIR, ghs=2020), checkpoint_ready=True,
                     temperature_bands=[dict(**PAIR, band_c=40, ghs=2020)],
                     curve=[dict(**PAIR, peak_a=24.51, ghs=2020)]),
)


def fixture(period, device=DEVICE):
    periods = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
    samples = []
    for i in range(120):
        t = NOW - periods[period] * (120 - i) // 120
        if 38 < i < 44:
            samples.append(dict(at=t))
        else:
            samples.append(dict(at=t, wall_ghs=1980 + math.sin(i) * 25 + (0 if i > 15 else -90),
                                max_amps=23.3 + .7 * math.sin(i / 14), max_watts=33 + math.sin(i / 8),
                                max_asic_c=44 + math.cos(i / 18) * 6, max_vr_c=53 + math.cos(i / 16) * 6,
                                coverage_pct=100))
    summaries = {}
    for index, (key, seconds) in enumerate(periods.items()):
        summaries[key] = dict(
            wall_ghs=2010 - 11 * index, hashing_ghs=2022, useful_ghs=1977, accepted_work_ghs=1970,
            coverage_pct=99.8, seconds=seconds, difficulty_coverage_pct=98.3, accepted=13241, rejected=3,
            zero_hash_seconds=25, offline_seconds=50, unknown_seconds=0, pool_down_seconds=0,
            recovering_seconds=302, restarting_seconds=30, events=dict(planned_restart=1))
    best = dict(PAIR, frequency_mhz=1000 if device == DEVICE else 880, state="confirmed", band_c=40,
                lowest_confirmed=True, good=36, issues=0, clean_pct=100, errors=0, weak_domains=[],
                ghs=2020 if device == DEVICE else 1780,
                peak_a=23.75, watts=33.2, last_at=NOW-3600, change_pct=-0.48)
    weak = dict(best, frequency_mhz=best["frequency_mhz"]+10, state="recheck", lowest_confirmed=False,
                good=1, issues=2, clean_pct=33.3, errors=1, weak_domains=[3], change_pct=None)
    return dict(period=period, summaries=summaries, series=samples, silicon=dict(best=best, points=[weak, best], count=2),
                events=[dict(at=NOW-900, kind="reattached", **PAIR)])


def render_pages():
    # Render the shipped templates in-process. No server or worker is started.
    sys.path.insert(0, str(ROOT))
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
        "BITAXE_CONFIG_FILE": str(Path(folder) / "config.json"), "BITAXE_LOGS_DIR": folder
    }):
        from headless import app
        client = app.test_client()
        pages = {}
        for url in ("/", "/help"):
            response = client.get(url)
            assert response.status_code == 200
            pages[url] = response.data
        return pages


def check_descriptions(page):
    missing = page.locator("input, select, textarea").evaluate_all("""fields => fields.filter(field => {
        const ids = (field.getAttribute('aria-describedby') || '').split(' ');
        const hints = ids.filter(id => id.startsWith('hint-'));
        return hints.length !== 1 || !document.getElementById(hints[0])?.textContent.trim() ||
            (!field.labels.length && !field.hasAttribute('aria-label'));
    }).map(field => field.id)""")
    assert not missing, missing


def check_help(page, args):
    page.set_viewport_size(dict(width=390, height=840))
    page.evaluate("openGlobalSettings()")
    form = page.locator("#global-settings-form")
    assert form.locator("button.setting-help").count() == 154
    check_descriptions(page)
    for width in (390, 1440):
        page.set_viewport_size(dict(width=width, height=840))
        assert form.evaluate("n => n.scrollWidth <= n.clientWidth + 1")
        if args.screenshots:
            page.screenshot(path=args.screenshots / f"global-{args.browser}-{width}.png")
    field = form.locator("#gs-daily_reset_enabled")
    assert not field.is_checked()
    form.locator('[data-setting="daily_reset_enabled"]').click()
    popup = page.locator("#setting-popup")
    popup.wait_for()
    assert "reboot" in popup.inner_text() and not field.is_checked()
    page.keyboard.press("Escape")
    form.locator("label:has(#gs-daily_reset_enabled)").click()
    assert field.is_checked()
    page.evaluate("openGlobalSettings()")
    assert form.locator("button.setting-help").count() == 154
    check_descriptions(page)
    page.evaluate("closeModal('global-settings-modal')")
    assert page.locator(".help-link").get_attribute("href") == "/help"
    page.goto("http://monitor.test/help#" + TRIP)
    assert page.locator("article:target").get_attribute("id") == TRIP
    assert "30 A" in page.locator("article:target").inner_text()
    assert page.locator("article").count() == 222
    assert page.locator("article dd:first-of-type").evaluate_all("nodes => nodes.every(n => n.textContent.trim())")
    page.locator("#query").fill("amperage")
    assert page.locator("article:visible").count() == 2
    page.locator("#query").fill("cooling")
    assert page.locator("article:visible").count() > 1
    page.locator("#query").fill("hypertune_timing_domain_max_boost_mv")
    assert page.locator("article:visible").count() == 1
    assert "50 mV" in page.locator("article:visible").inner_text()
    page.locator("#query").fill("no such setting")
    assert page.locator("#empty").is_visible()
    page.locator("#clear").click()
    page.locator("#read").click()
    page.locator("#comparison").wait_for()
    assert page.locator("tbody tr").count() == len(ACTIVE) == 12
    assert page.locator('tbody tr:has(a[href="#' + NORMAL + '"]) td').all_inner_texts() == ["95", "95", "1–100"]
    for key, name in ((NORMAL, "Trial power limit"), (PRESSURE, "High fan power limit")):
        assert page.locator(f'tbody a[href="#{key}"]').inner_text() == name + " · % of budget"
    assert "1–30" in page.locator("tbody").inner_text()
    for width in (1440, 390):
        page.set_viewport_size(dict(width=width, height=1000))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if args.screenshots:
            page.screenshot(path=args.screenshots / f"guide-{args.browser}-{width}.png")
    page.locator('tbody a[href="#max_watts"]').click()
    assert page.locator("article:target").get_attribute("id") == "max_watts"
    page.locator('#max_watts a[href="#electrical"]').click()
    page.locator("#electrical[open]:target").wait_for()
    page.locator('#max_temp a[href="#temperatures"]').click()
    page.locator("#temperatures[open]:target").wait_for()
    page.locator("#jump").select_option("fan-pressure")
    assert page.locator("section:target").get_attribute("id") == "fan-pressure"
    # Avoid showing a neighbor's limits implicitly, including across refreshes.
    other = dict(STATE, device_id=OTHER, live_limits=dict(LIMITS, active=dict(ACTIVE, max_freq=900)))
    status = dict(workers={DEVICE: "running", OTHER: "running"}, miners={HOST: STATE, SECOND["ip"]: other})
    page.route("**/api/autotune/status", lambda route: route.fulfill(json=status))
    page.locator("#read").click()
    page.locator("#device option").nth(2).wait_for(state="attached")
    assert page.locator("#comparison").is_hidden()
    page.locator("#device").select_option(OTHER)
    assert page.locator("tbody td").first.inner_text() == "900"
    assert page.locator("td.different").inner_text() == "1200"
    status["miners"][SECOND["ip"]]["live_limits"]["active"]["max_freq"] = 950
    page.locator("#read").click()
    page.locator("tbody").get_by_text("950", exact=True).wait_for()
    assert page.locator("#device").input_value() == OTHER
    status["workers"][OTHER] = "stopping"
    page.locator("#read").click()
    page.locator("#device option").nth(2).wait_for(state="detached")
    assert page.locator("#comparison").is_hidden()
    page.locator("#device").select_option(DEVICE)
    assert page.locator("tbody td").first.inner_text() == "1200"
    status["workers"].clear()
    page.locator("#read").click()
    page.get_by_text("No running tuner", exact=False).wait_for()
    assert page.locator("#comparison").is_hidden()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--browser", choices=("chromium", "firefox", "webkit"), default="chromium")
    parser.add_argument("--executable-path", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    errors = []
    requests = []
    edits = []
    fleet = [MINER]
    running = {DEVICE: "running"}
    saves, actions = [], []
    pages = render_pages()

    def respond(route):
        url = urlparse(route.request.url)
        if url.hostname != "monitor.test":
            route.fulfill(status=200, content_type="application/javascript", body="")
        elif url.path in pages:
            route.fulfill(content_type="text/html; charset=utf-8", body=pages[url.path])
        elif url.path in {"/static/performance.js", "/static/performance.css", "/static/live-limits.js",
                           "/static/miner-settings.js", "/static/setting-help.js", "/static/setting-help.css",
                           "/static/help.js", "/static/help.css"}:
            route.fulfill(path=ROOT / url.path[1:])
        elif unquote(url.path) == "/api/autotune/limits/" + DEVICE and route.request.method == "PATCH":
            edits.append(route.request.post_data_json)
            route.fulfill(status=202, json=dict(LIMITS, state="pending", pending=edits[-1]["changes"],
                                                message="Waiting for fresh readings."))
        elif unquote(url.path) in ("/api/performance/" + DEVICE, "/api/performance/" + OTHER):
            period = parse_qs(url.query)["period"][0]
            requests.append(period)
            route.fulfill(json=fixture(period, unquote(url.path).split("/")[-1]))
        elif unquote(url.path) == "/api/autotune/settings/" + OTHER and route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
            fleet[1] = dict(fleet[1], **saves[-1]["changes"])
            if not fleet[1]["max_error_pct"]:
                fleet[1]["max_error_pct"] = 1.25
            route.fulfill(json=dict(miner=fleet[1]))
        elif unquote(url.path).startswith("/api/autotune/workers/") and route.request.method == "POST":
            device, action = unquote(url.path).split("/")[-2:]
            actions.append((device, action))
            if action == "start":
                running[device] = "running"
            else:
                running.pop(device)
            route.fulfill(json={"message": "OK"})
        else:
            data = {"/api/miners": fleet, "/api/settings": {"miners": fleet},
                    "/api/autotune/status": {"miners": {HOST: STATE}, "active": True, "workers": running},
                    "/api/logs": [], "/api/wallets": {"wallets": []}, "/api/pools": {"pool_groups": []}}
            route.fulfill(json=data.get(url.path, {}))

    with sync_playwright() as api:
        browser = getattr(api, args.browser).launch(headless=True, executable_path=args.executable_path)
        page = browser.new_page(viewport=dict(width=1440, height=1100), has_touch=True)
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.context.route("**/*", respond)
        page.goto("http://monitor.test/")
        panel = page.locator("#perf")
        panel.locator("svg").first.wait_for()
        assert panel.locator("svg").count() == 4
        assert panel.locator(".pf-bar").count() == 4
        assert "1.988 TH/s" in panel.inner_text()
        assert "0.082 / 0.469°C/min" in panel.inner_text()
        assert "Estimate at 1005 MHz" in panel.inner_text()
        assert "33.52 W" in panel.inner_text()
        assert "33.15 W / 38.00 W" in panel.inner_text()
        for target, verifying, label in ((1025, False, "Comparison target"), (1025, True, "Verifying winner"),
                                         (None, False, "Stable windows for recheck")):
            search = dict(enabled=True, target_mhz=target, verifying_promotion=verifying,
                          recheck_windows=4, required_windows=6)
            staged = dict(STATE, sustained_search=search, pending_wins=1, pending_required_wins=2,
                          phase="maximize" if target else "hold", role="challenger" if target else "champion")
            page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, staged])
            assert label in panel.inner_text()
            assert ("Confirmed gains" in panel.inner_text()) == (bool(target) and not verifying)
            if not target:
                assert "4 / 6" in panel.inner_text()
        for search, expected in (
            (dict(target_mhz=1030, clock_pairs=2), "Paired measurements for one gain"),
            (dict(target_mhz=1030, shorter_target=dict(frequency_mhz=1030, voltage_mv=1280)),
             "1030 MHz / 1280 mV"),
            (dict(target_mhz=1030, historical_target=dict(frequency_mhz=1050, voltage_mv=1295)),
             "1050 MHz / 1295 mV"),
            (dict(target_mhz=1030, consistent_gains=3), "Three small gains"),
            (dict(voltage_target_mhz=1045), "Checking voltage for"),
        ):
            staged = dict(STATE, sustained_search=dict(enabled=True, **search),
                          pending_wins=1, pending_required_wins=2, phase="maximize", role="challenger")
            page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, staged])
            assert expected in panel.inner_text() and "1 / 2" in panel.inner_text()
        assert "Voltage confirmations" in panel.inner_text() and "1045 MHz" in panel.inner_text()
        assert "Confirmed gains" not in panel.inner_text() and "Three small gains" not in panel.inner_text()
        retrying = dict(STATE, phase="hold", role="champion",
                        sustained_search=dict(enabled=True, recheck_windows=2, required_windows=3,
                                              next_experiment="shorter clock"))
        page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, retrying])
        assert "Next eligible test" in panel.inner_text() and "shorter clock" in panel.inner_text().lower()
        assert "2 / 3" in panel.inner_text() and "Previously confirmed" not in panel.inner_text()
        retry = dict(frequency_mhz=1020, voltage_mv=1275)
        stale = dict(staged, window=dict(STATE["window"], rejected_delta=1, stale_delta=1),
                     sustained_search=dict(enabled=True, stale_retry=retry))
        page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, stale])
        assert "Repeat after stale share" in panel.inner_text() and "1020 MHz / 1275 mV" in panel.inner_text()
        assert "1 stale" in panel.inner_text() and "Prior confirmations" in panel.inner_text()
        assert "1 / 2" in panel.inner_text() and "Checking voltage for" not in panel.inner_text()
        page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, STATE])
        assert "Repeat after stale share" not in panel.inner_text()
        timing = dict(domain_limits=dict(max_boost_mv=50, max_steps=10), phase="idle")
        for stage, expected in (("", "domain recovery up to +50 mV in 10 steps"),
                                ("candidate", "step 9 of 10"),
                                ("qualifying", "1 of 2 healthy windows")):
            if stage:
                timing.update(phase="voltage_probe", active_trial=dict(
                    kind="domain_recovery", stage=stage, confirmations=1,
                    target=dict(frequency_mhz=830, voltage_mv=1225),
                    domain_limits=timing["domain_limits"], attempted_voltages_mv=list(range(1185, 1226, 5)),
                ))
            page.evaluate("(data) => renderHypertuneStatus(data)", {"miners": {HOST: dict(STATE, timing_margin=timing)}})
            assert expected in page.locator("#hypertune-table").text_content()
        for period in ("1h", "6h", "7d", "24h"):
            panel.locator('[data-period="' + period + '"]').click()
            panel.locator("svg").first.wait_for()
            assert requests[-1] == period
        panel.locator("svg").first.focus()
        panel.locator("svg").first.press("ArrowLeft")
        assert "coverage" in panel.locator("#pf-inspect").text_content()
        panel.get_by_text("Verified points and recent events").click()
        panel.locator("#pf-limits summary").click()
        assert panel.locator("#pf-limits input").count() == len(ACTIVE)
        normal = panel.locator("#pf-field-" + NORMAL)
        pressure = panel.locator("#pf-field-" + PRESSURE)
        assert normal.input_value() == pressure.input_value() == "95"
        assert "38.00 W" in panel.locator("#pf-probe-watts").inner_text()
        assert "34.45 W" in panel.locator("#pf-warning-watts").inner_text()
        trip = panel.locator("#pf-field-" + TRIP)
        warning = panel.locator("#pf-field-" + WARNING)
        apply = panel.locator("#pf-apply")
        assert trip.input_value() == "27" and apply.is_disabled()
        check_descriptions(page)
        assert panel.locator("#pf-limits .setting-help").count() == len(ACTIVE)
        assert trip.get_attribute("aria-describedby") == "pf-hint-" + TRIP + " hint-" + TRIP
        help_button = panel.locator('[data-setting="' + TRIP + '"]')
        popup = page.locator("#setting-popup")
        help_button.hover()
        popup.wait_for()
        assert "output current" in popup.inner_text()
        assert popup.locator("a").get_attribute("href") == "/help#" + TRIP
        page.keyboard.press("Escape")
        assert not popup.is_visible()
        trip.focus()
        page.keyboard.press("Shift+Tab")
        popup.wait_for()
        page.keyboard.press("Tab")
        assert popup.locator("a").evaluate("n => n === document.activeElement")
        page.keyboard.press("Escape")
        assert not popup.is_visible() and help_button.evaluate("n => n === document.activeElement")
        for width in (1440, 390):
            page.set_viewport_size(dict(width=width, height=910))
            help_button.tap()
            popup.wait_for()
            assert popup.evaluate("""n => {
                const r = n.getBoundingClientRect();
                return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight;
            }""")
            if args.screenshots:
                page.screenshot(path=args.screenshots / f"tooltip-{args.browser}-{width}.png")
            help_button.tap()
            assert not popup.is_visible()
        page.set_viewport_size(dict(width=1440, height=1100))
        assert not edits and apply.is_disabled() and trip.input_value() == "27"
        trip.fill("28")
        help_button.click()
        with page.context.expect_page() as opened:
            popup.locator("a").click()
        guide = opened.value
        guide.locator("article:target").wait_for(timeout=6000)
        assert guide.url.endswith("/help#" + TRIP)
        guide.close()
        page.bring_to_front()
        assert not edits and trip.input_value() == "28"
        trip.fill("27")
        assert not popup.is_visible()
        assert "1–30 A" in panel.inner_text() and "89 °C" in panel.inner_text()
        assert "GH/s · Blank for auto" in panel.inner_text()
        trip.fill("30.1")
        apply.click()
        assert not edits and not trip.evaluate("(el) => el.validity.valid")
        trip.fill("30")
        warning.fill("24.75")
        page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, STATE])
        assert warning.input_value() == "24.75" and trip.input_value() == "30"
        assert panel.locator("#pf-trip-warning").is_visible()
        assert "Apply 2 changes" in apply.text_content()
        render = "([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})"
        for wait in (dict(role="challenger"), dict(voltage_climb=dict(active=True)),
                     dict(load_guard={"reason": "Pressure"}),
                     dict(telemetry={"at": NOW - 60})):
            page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, dict(STATE, **wait)])
            assert apply.is_disabled()
        page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, STATE])
        assert apply.is_enabled() and trip.input_value() == "30"
        assert "2.020 TH/s" in panel.inner_text()
        page.evaluate(render, [MINER, dict(STATE, policy_overrides=dict(fan_telemetry_enabled=False),
                                           sustained_search=dict(enabled=True, retest_mhz=1040))])
        assert "fan telemetry off" in panel.locator("#pf-pressure-label").inner_text()
        assert "Retest after baseline check" in panel.inner_text()
        page.evaluate(render, [MINER, STATE])
        for width in (1440, 800, 390):
            page.set_viewport_size(dict(width=width, height=1000))
            assert panel.evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
            if args.screenshots:
                panel.screenshot(path=args.screenshots / f"{args.browser}-{width}.png")
                panel.locator("#pf-limits").screenshot(path=args.screenshots / f"limits-{args.browser}-{width}.png")
        apply.click()
        panel.get_by_text("Waiting for fresh readings.").wait_for()
        assert edits == [dict(revision="v1", changes={TRIP: 30, WARNING: 24.75})]
        assert apply.is_disabled() and trip.is_disabled()
        values = {**ACTIVE, **edits[0]["changes"]}
        confirmed = dict(LIMITS, state="applied", revision="v2", active=values, saved=values,
                         message="Applied at the current clock and voltage.")
        page.evaluate(render, [MINER, dict(STATE, live_limits=confirmed)])
        assert trip.input_value() == "30" and trip.is_enabled() and apply.is_disabled()
        assert "Applied" in panel.locator("#pf-limit-result").inner_text()
        trip.fill("28")
        panel.locator("#pf-undo").click()
        assert trip.input_value() == "30" and apply.is_disabled()
        trip.fill("28")
        rejected = dict(LIMITS, revision="v3", state="rejected", message="Reading too high.")
        page.evaluate(render, [MINER, dict(STATE, live_limits=rejected)])
        assert trip.input_value() == "27" and "Reading too high." in panel.inner_text()
        budget = panel.locator("#pf-field-max_watts")
        caution = panel.locator("#pf-reference-warning")
        assert caution.is_hidden()
        budget.fill("44.1")
        apply.click()
        assert len(edits) == 1 and not budget.evaluate("el => el.validity.valid")
        budget.fill("44")
        warning.fill("27.1")
        apply.click()
        assert len(edits) == 1 and not warning.evaluate("el => el.validity.valid")
        trip.fill("30")
        warning.fill("30.1")
        apply.click()
        assert len(edits) == 1 and not warning.evaluate("el => el.validity.valid")
        warning.fill("30")
        assert panel.locator("#pf-equal-warning").is_visible()
        warning.fill("28.5")
        assert panel.locator("#pf-equal-warning").is_hidden()
        assert "41.80 W" in panel.locator("#pf-probe-watts").inner_text()
        normal.fill("100.01")
        apply.click()
        assert len(edits) == 1 and not normal.evaluate("el => el.validity.valid")
        normal.fill("98.5")
        pressure.fill("91")
        assert "43.34 W" in panel.locator("#pf-probe-watts").inner_text()
        assert "0.66 W reserved" in panel.locator("#pf-probe-watts").inner_text()
        assert "40.04 W" in panel.locator("#pf-pressure-watts").inner_text()
        assert "40 W" in caution.inner_text() and "25 A" in caution.inner_text()
        assert "Apply 5 changes" in apply.text_content()
        if args.screenshots:
            panel.locator("#pf-limits").screenshot(path=args.screenshots / f"extended-{args.browser}.png")
        apply.click()
        panel.get_by_text("Waiting for fresh readings.").wait_for()
        assert edits[1] == dict(revision="v3", changes={"max_watts": 44, WARNING: 28.5, TRIP: 30,
                                                    NORMAL: 0.985, PRESSURE: 0.91})
        values = {**ACTIVE, **edits[1]["changes"]}
        local = dict(LIMITS, active=values, saved=values, revision="v4", power_overrides=[NORMAL, PRESSURE])
        page.evaluate(render, [MINER, dict(STATE, live_limits=local)])
        assert normal.input_value() == "98.5" and pressure.input_value() == "91"
        assert apply.is_disabled()
        normal.fill("")
        assert "41.80 W" in panel.locator("#pf-probe-watts").inner_text()
        panel.locator("#pf-undo").click()
        assert normal.input_value() == "98.5" and apply.is_disabled()
        normal.fill("")
        apply.click()
        panel.get_by_text("Waiting for fresh readings.").wait_for()
        assert edits[2] == dict(revision="v4", changes={NORMAL: None})
        page.evaluate(render, [MINER, dict(STATE, live_limits=dict(LIMITS, revision="v5"),
                                           pending_readback=True)])
        assert panel.locator("#pf-current-equivalent").is_hidden()
        assert caution.is_hidden()
        trip.fill("26")
        page.evaluate(render, [MINER, dict(STATE, device_id="mac:020000000002")])
        assert panel.locator("#pf-limits").is_hidden() and trip.count() == 0
        page.evaluate(render, [MINER, dict(STATE, live_limits=None)])
        assert panel.locator("#pf-limits").is_hidden()
        degraded = dict(STATE, load_guard=dict(reason="Regulator warning"), pending_readback=True,
                        window=dict(domains=[520, 505, 515, 0], collapsed=[3]),
                        adjustment="<img src=x onerror=alert(1)>")
        page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, degraded])
        assert panel.locator("#pf-warnings").is_visible()
        assert panel.locator(".pf-bar .pf-bad").count() == 1
        for verified in (False, True):
            state = dict(degraded, emergency_pause=dict(attempts=1, confirmed=verified))
            page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, state])
            status = "Emergency pause verified" if verified else "Emergency pause unverified"
            assert status in panel.locator("#pf-warnings").inner_text()
        assert panel.locator("img").count() == 0
        for band, cap, text in (("cool", None, "Cool"), ("warm", 1, "1°C/min"), ("near", 0.25, "0.25°C/min")):
            thermal = dict(asic_temperature_band="cool", max_asic_slope_c_per_min=None,
                           vr_temperature_band=band, max_vr_slope_c_per_min=cap)
            trial = dict(STATE, window=dict(STATE["window"], temperature_limits=thermal))
            page.evaluate(render, [MINER, trial])
            assert "Cool / " + text in panel.inner_text()
            assert "Rapid heating still triggers protection" in panel.inner_text()
        for settled in (False, True):
            trial = dict(STATE, window=dict(STATE["window"], settled_vr_tick=settled,
                                            failed_gates=["vr_temperature_trend"]))
            page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, trial])
            assert ("Blocked by vr temperature trend" in panel.inner_text()) != settled
        fleet.append(SECOND)
        page.evaluate("() => unifiedRefresh()")
        panel.locator("#pf-chip summary").click()
        assert "1000 MHz" in panel.locator("#pf-chip-table").inner_text()
        assert "1185 mV · lowest" in panel.locator("#pf-chip-table").inner_text()
        assert "D3" in panel.locator("#pf-chip-table").inner_text()
        for width in (1440, 800, 390):
            page.set_viewport_size(dict(width=width, height=1050))
            assert panel.evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
            if args.screenshots:
                panel.locator("#pf-fleet").screenshot(path=args.screenshots / f"fleet-{args.browser}-{width}.png")
                panel.locator("#pf-chip").screenshot(path=args.screenshots / f"profile-{args.browser}-{width}.png")
        panel.locator("#pf-limits summary").click()
        trip.fill("28")
        panel.locator("#pf-fleet .pf-select").last.click()
        assert panel.locator("#pf-miner").input_value() == OTHER
        assert panel.locator("#pf-limits").is_hidden()
        panel.locator("#pf-chip-summary").get_by_text("1.780 TH/s", exact=False).wait_for()
        assert "1000 MHz" not in panel.locator("#pf-chip-table").inner_text()
        panel.locator("#pf-miner").select_option(DEVICE)
        assert trip.input_value() == "27" and len(edits) == 3
        panel.get_by_role("button", name="Settings for Second Gamma").click()
        modal = page.locator("#autotuner-settings-modal")
        modal.wait_for()
        assert modal.locator("#at-save-all").is_disabled()
        assert modal.locator("#at-max_freq-0").is_disabled()
        assert modal.locator("button.setting-help").count() == 41
        check_descriptions(page)
        modal.locator("#at-max_freq-1").fill("975")
        modal.locator("#at-search-1").select_option("true")
        modal.locator("#at-fan-1").select_option("true")
        modal.locator("#at-cooling-1").fill("stock")
        modal.locator("#at-cooling-1").press("Tab")
        for width in (390, 1440):
            page.set_viewport_size(dict(width=width, height=1050))
            assert modal.locator("#autotuner-settings-form").evaluate("(n) => n.scrollWidth <= n.clientWidth + 1")
            if args.screenshots:
                modal.locator(".modal-content").screenshot(path=args.screenshots / f"settings-{args.browser}-{width}.png")
        modal.locator("#at-save-1").click()
        modal.get_by_text("Saved Second Gamma", exact=False).wait_for()
        assert modal.locator("#at-max_error_pct-1").input_value() == "1.25"
        assert len(saves) == 1 and saves[0]["original"] == SECOND and saves[0]["changes"]["max_freq"] == 975
        assert saves[0]["changes"]["policy_overrides"] == dict(SECOND["policy_overrides"],
                                                               hypertune_sustained_search_enabled=True,
                                                               fan_telemetry_enabled=True, hypertune_cooling_profile="stock")
        modal.locator(".at-unit summary").first.click()
        modal.locator('[data-setting="max_freq"]').first.click()
        popup.wait_for()
        assert "highest clock" in popup.inner_text() and modal.locator("#at-max_freq-0").is_disabled()
        page.keyboard.press("Escape")
        modal.get_by_text("Copy settings").first.click()
        modal.get_by_text("Paste as Observe").click()
        assert modal.locator("#at-mode-1").input_value() == "observe"
        assert modal.locator("#at-max_freq-1").input_value() == "1200"
        assert modal.locator("#at-fan-1").input_value() == "true"
        assert modal.locator("#at-cooling-1").input_value() == "stock"
        assert modal.locator("#at-recovery_freq-1").input_value() == "525"
        assert modal.locator("#at-recovery_volt-1").input_value() == "1150"
        assert modal.locator("#at-policy_overrides-1").evaluate("(n) => JSON.parse(n.value)") == saves[0]["changes"]["policy_overrides"]
        modal.locator(".close").click()
        panel.get_by_role("button", name="Start tuner for Second Gamma").click()
        panel.get_by_role("button", name="Stop tuner for Second Gamma").click()
        panel.get_by_role("button", name="Start tuner for Second Gamma").wait_for()
        assert actions == [(OTHER, "start"), (OTHER, "stop")]
        assert list(running) == [DEVICE]
        page.evaluate("() => BitaxePerformance.update([], {})")
        assert panel.is_hidden()
        check_help(page, args)
        browser.close()
    if errors:
        raise AssertionError(errors)
    print(f"{args.browser} passed at 1440, 800 and 390 px across all four periods.")


if __name__ == "__main__":
    main()
