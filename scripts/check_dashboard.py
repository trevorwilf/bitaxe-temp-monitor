"""Optional Playwright check. All requests are intercepted and served locally."""

import argparse
import math
from pathlib import Path
import time
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
HOST = "192.0.2.10"
NOW = int(time.time())
MINER = dict(ip=HOST, mac="02:00:00:00:00:01", nickname="Gamma test bench", type="Gamma", enabled=True)
PAIR = dict(frequency_mhz=1000, voltage_mv=1185)
STATE = dict(
    mode="active", current_point=PAIR, champion=PAIR, phase="maximum_soak", role="champion",
    adjustment="Holding the qualified point through its 24-hour soak.",
    limits=dict(current_a=25, hard_current_a=27, asic_c=65, vr_c=89, power_w=40, hard_power_w=42,
                input_mv=4750, error_pct=1),
    telemetry=dict(at=NOW, asic_c=44.1, vr_c=49, watts=33, amps=24.14, ghs=2015,
                   actual_frequency_mhz=1000, actual_voltage_mv=1178, input_mv=5190,
                   required_samples=36, samples=18, window_kind="qualification"),
    window=dict(domains=[500, 502, 513, 501], p10_ghs=1951, error_pct=0.09, forecast_a=24.73, next_step_mhz=5,
                peak_power_w=33.52, forecast_mhz=1005, asic_slope_c_per_min=0.082, vr_slope_c_per_min=0.469),
    performance=dict(verified_best=dict(**PAIR, ghs=2020), checkpoint_ready=True,
                     temperature_bands=[dict(**PAIR, band_c=40, ghs=2020)],
                     curve=[dict(**PAIR, peak_a=24.51, ghs=2020)]),
)


def fixture(period):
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
    return dict(period=period, summaries=summaries, series=samples,
                events=[dict(at=NOW-900, kind="reattached", **PAIR)])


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

    def respond(route):
        url = urlparse(route.request.url)
        if url.hostname != "monitor.test":
            route.fulfill(status=200, content_type="application/javascript", body="")
        elif url.path == "/":
            route.fulfill(path=ROOT / "templates/index.html")
        elif url.path in {"/static/performance.js", "/static/performance.css"}:
            route.fulfill(path=ROOT / url.path[1:])
        elif url.path == "/api/performance/" + HOST:
            period = parse_qs(url.query)["period"][0]
            requests.append(period)
            route.fulfill(json=fixture(period))
        else:
            data = {"/api/miners": [MINER], "/api/autotune/status": {"miners": {HOST: STATE}, "active": True},
                    "/api/logs": [], "/api/wallets": {"wallets": []}, "/api/pools": {"pool_groups": []}}
            route.fulfill(json=data.get(url.path, {}))

    with sync_playwright() as api:
        browser = getattr(api, args.browser).launch(headless=True, executable_path=args.executable_path)
        page = browser.new_page(viewport=dict(width=1440, height=1100))
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", respond)
        page.goto("http://monitor.test/")
        panel = page.locator("#perf")
        panel.locator("svg").first.wait_for()
        assert panel.locator("svg").count() == 4
        assert panel.locator(".pf-bar").count() == 4
        assert "1.988 TH/s" in panel.inner_text()
        assert "0.082 / 0.469°C/min" in panel.inner_text()
        assert "Estimate at 1005 MHz" in panel.inner_text()
        assert "33.52 W" in panel.inner_text()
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
        panel.locator("summary").click()
        assert "2.020 TH/s" in panel.inner_text()
        for width in (1440, 800, 390):
            page.set_viewport_size(dict(width=width, height=1000))
            assert panel.evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
            if args.screenshots:
                panel.screenshot(path=args.screenshots / f"{args.browser}-{width}.png")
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
        for settled in (False, True):
            trial = dict(STATE, window=dict(STATE["window"], settled_vr_tick=settled,
                                            failed_gates=["vr_temperature_trend"]))
            page.evaluate("([m,s]) => BitaxePerformance.update([m], {[m.ip]:s})", [MINER, trial])
            assert ("Blocked by vr temperature trend" in panel.inner_text()) != settled
        page.evaluate("() => BitaxePerformance.update([], {})")
        assert panel.is_hidden()
        browser.close()
    if errors:
        raise AssertionError(errors)
    print(f"{args.browser} passed at 1440, 800 and 390 px across all four periods.")


if __name__ == "__main__":
    main()
