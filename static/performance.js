// Keep history requests off the tuning control path. Selection follows a MAC.
(() => {
    'use strict';
    const root = document.getElementById('perf');
    const el = name => document.getElementById('pf-' + name);
    const selector = el('miner');
    const periods = { '1h': 3600, '6h': 21600, '24h': 86400, '7d': 604800 };
    const number = (value, digits = 1, suffix = '') =>
        Number.isFinite(value) ? value.toFixed(digits) + suffix : '—';
    const limit = (value, unit) => Number.isFinite(value) ? String(value) + unit : '—';
    const rate = value => number(value == null ? null : value / 1000, 3, ' TH/s');
    const duration = seconds => seconds >= 3600
        ? Math.floor(seconds / 3600) + 'h ' + Math.floor(seconds % 3600 / 60) + 'm'
        : seconds >= 60 ? Math.floor(seconds / 60) + 'm ' + Math.round(seconds % 60) + 's'
        : number(seconds, 0, 's');
    const clock = at => new Date(at * 1000).toLocaleString([], {
        ...(period === '7d' ? { weekday: 'short' } : {}),
        hour: '2-digit', minute: '2-digit'
    });
    const point = p => p ? p.frequency_mhz + ' MHz / ' + p.voltage_mv + ' mV' : '—';
    const clean = str => String(str || '').replaceAll('_', ' ');
    let states = {}, period = '24h', report, lastRequest = 0, sequence = 0, loadError = '';
    const pending = new Set();
    const identity = m => m.device_id || 'mac:' + m.mac.replace(/[:-]/g, '').toLowerCase();

    function add(parent, tag, text, cls) {
        const node = document.createElement(tag);
        if (text != null) node.textContent = text;
        if (cls) node.className = cls;
        parent.appendChild(node);
        return node;
    }

    function row(box, key, value, alert = false) {
        const line = add(box, 'div', null, 'pf-row');
        add(line, 'span', key);
        add(line, 'span', value, alert ? 'pf-bad' : '');
        return line;
    }

    function fleet(miners, workers) {
        const list = el('fleet');
        list.hidden = miners.length < 2;
        el('stop-note').hidden = list.hidden;
        list.replaceChildren();
        if (list.hidden) return;
        for (const m of miners) {
            const id = identity(m), s = states[id], run = workers?.[id];
            const name = m.nickname || m.ip;
            const card = add(list, 'div', null, 'pf-unit');
            const view = add(card, 'button', null, 'pf-select');
            view.type = 'button';
            view.value = id;
            view.setAttribute('aria-pressed', String(selector.value === id));
            add(view, 'strong', name);
            add(view, 'span', m.ip + ' · ' + m.mac.slice(-5));
            add(view, 'span', s?.current_point ? point(s.current_point) + ' · ' + rate(s.telemetry?.ghs)
                : m.enabled ? 'Saved ceiling ' + number(m.max_freq, 0, ' MHz') : 'Awaiting setup');
            view.onclick = () => {
                selector.value = id;
                refresh(true);
            };
            const actions = add(card, 'div', null, 'pf-unit-actions');
            const status = run === 'stopping' ? 'Stopping' : s ? clean(s.phase || s.mode)
                : run ? 'Starting' : workers ? 'Stopped' : 'Status unavailable';
            add(actions, 'span', status);
            const setup = add(actions, 'button', 'Settings');
            setup.setAttribute('aria-label', 'Settings for ' + name + ' · ' + m.ip);
            setup.onclick = () => openAutotunerSettings(id);
            const action = run ? 'stop' : 'start';
            const button = add(actions, 'button', run ? 'Stop tuner' : 'Start tuner');
            button.setAttribute('aria-label', button.textContent + ' for ' + name + ' · ' + m.ip);
            button.disabled = !workers || run === 'stopping' || (!run && !m.enabled) || pending.has(id);
            button.onclick = async () => {
                if (pending.has(id)) return;
                pending.add(id);
                button.disabled = true;
                const feedback = el('action-message');
                feedback.hidden = false;
                const label = name + ' · ' + m.ip + ' · ';
                feedback.textContent = label + 'Requesting ' + action;
                try {
                    const result = await apiCall('/api/autotune/workers/' + encodeURIComponent(id) + '/' + action,
                        {method: 'POST'});
                    feedback.textContent = label + result.message;
                } catch (e) { feedback.textContent = label + e.message; }
                finally { pending.delete(id); unifiedRefresh(); }
            };
        }
    }

    function chipProfile(profile) {
        const box = el('chip'), header = el('chip-summary'), body = el('chip-table');
        header.replaceChildren();
        body.replaceChildren();
        box.hidden = !profile;
        if (!profile) return;
        const points = profile.points || [];
        el('chip-count').textContent = profile.count ? '· ' + profile.count +
            (profile.count === 1 ? ' measured combination' : ' measured combinations') : '';
        if (profile.warning) return add(header, 'p', profile.warning, 'pf-bad');
        if (!points.length) return add(header, 'p', 'Waiting for a complete window with accepted shares.');
        if (profile.best) {
            const p = profile.best;
            add(header, 'strong', 'Best confirmed · ' + rate(p.ghs) + ' at ' + point(p) +
                ' · ' + p.band_c + '–' + (p.band_c + 5) + '°C');
        } else add(header, 'p', 'No confirmed point in the last 30 days.');
        if (points.length < profile.count) add(header, 'p', 'Showing the ' + points.length + ' most recent results.');
        const table = add(body, 'table'), head = add(add(table, 'thead'), 'tr'), rows = add(table, 'tbody');
        for (const label of ['Clock', 'Voltage', 'ASIC', 'Evidence', 'Clean / issues', 'Weak domains',
                             'High errors', 'Rate', 'Change', 'Mean power', 'Peak current', 'Last seen']) {
            add(head, 'th', label).scope = 'col';
        }
        for (const p of points) {
            const tr = add(rows, 'tr');
            add(tr, 'td', p.frequency_mhz + ' MHz');
            add(tr, 'td', p.voltage_mv + ' mV' + (p.lowest_confirmed ? ' · lowest' : ''));
            add(tr, 'td', p.band_c + '–' + (p.band_c + 5) + '°C');
            add(tr, 'td', p.state, 'pf-evidence pf-' + p.state);
            add(tr, 'td', p.good + ' / ' + p.issues + ' · ' + number(p.clean_pct, 1, '%'));
            add(tr, 'td', p.weak_domains.map(d => 'D' + d).join(', ') || '—');
            add(tr, 'td', String(p.errors));
            add(tr, 'td', rate(p.ghs));
            add(tr, 'td', (p.change_pct > 0 ? '+' : '') + number(p.change_pct, 2, '%'));
            add(tr, 'td', number(p.watts, 2, ' W'));
            add(tr, 'td', number(p.peak_a, 2, ' A'));
            add(tr, 'td', new Date(p.last_at * 1000).toLocaleString());
            for (const cell of tr.cells) cell.dataset.label = head.cells[cell.cellIndex].textContent;
        }
    }

    function showStatus(state) {
        window.BitaxeLiveLimits?.show(state);
        const m = state.telemetry || {}, w = state.window || {}, l = state.limits || {};
        const p = state.performance || {}, g = state.load_guard || {}, cooling = state.cooling || {};
        const age = m.at ? Date.now() / 1000 - m.at : null;
        el('subtitle').textContent = age == null ? 'Showing recorded history' :
            [clean(state.mode), point(state.current_point), 'Sample ' + clock(m.at)].join('   ·   ');
        const warnings = [loadError, p.warning, cooling.warning, g.reason, state.recovery?.hold_reason,
            state.emergency_pause?.attempts > 0 && (state.emergency_pause.confirmed
                ? 'Emergency pause verified. Inspect power and cooling before resuming.'
                : 'Emergency pause unverified. Check the miner immediately.'),
            age > 30 && 'Live readings are stale. Check the controller and miner connection.',
            m.pool_disconnected && 'Pool disconnected',
            state.timing_margin?.pending_rollback && 'Protective rollback awaiting measured readback',
            Number.isFinite(m.amps) && m.amps >= (l.current_a ?? Infinity) && 'Regulator at or above the exploration limit',
            m.asic_c >= (l.asic_c ?? Infinity) && 'ASIC temperature limit reached',
            m.vr_c >= (l.vr_c ?? Infinity) && 'Regulator temperature limit reached',
            m.watts >= (l.hard_power_w ?? Infinity) && 'Hard power limit reached'].filter(Boolean);
        el('warnings').textContent = warnings.join('   ·   ');
        el('warnings').hidden = !warnings.length;
        const control = el('controller'), domains = el('domains'), power = el('cooling');
        [control, domains, power].forEach(n => n.replaceChildren());
        const status = state.emergency_pause?.confirmed ? 'Mining paused' :
            m.recovery ? 'Recovering' : state.pending_readback ? 'Verifying settings' :
            m.startup_soak ? 'Startup soak' : m.settling_seconds > 0 ? 'Settling for ' + duration(m.settling_seconds) :
            clean(state.phase) || 'Worker offline';
        add(control, 'strong', status);
        if (m.required_samples) {
            row(control, clean(m.window_kind) + ' samples', m.samples + ' / ' + m.required_samples);
            row(control, 'Live clock / VCORE', number(m.actual_frequency_mhz, 1, ' MHz') + ' / ' + number(m.actual_voltage_mv, 0, ' mV'));
            row(control, 'Resume checkpoint', p.checkpoint_ready ? 'Verified' : 'Collecting evidence');
        }
        if (g.reason) row(control, 'Recovery clearance', (g.clear_windows || 0) + ' / 2 windows');
        const search = state.sustained_search;
        if (search?.enabled) {
            if (search.historical_target && !search.chip_caution) {
                row(control, 'Previously confirmed on this miner', point(search.historical_target));
            }
            if (search.chip_caution) {
                const c = search.chip_caution;
                add(control, 'p', 'Approaching ' + point(c) + ' in smaller steps after ' + c.reason +
                    ' on this miner.' + (c.confirmed_below_mhz ?
                    ' The last confirmed clock below it was ' + c.confirmed_below_mhz + ' MHz.' : ''));
            }
            if (w.rejected_delta > 0) {
                row(control, 'Rejected in last window', w.rejected_delta +
                    (w.stale_delta == null ? ' · reason unverified' : ' · ' + w.stale_delta + ' stale'));
            }
            if (search.shorter_target) {
                row(control, 'Shorter comparison', point(search.shorter_target));
            }
            if (search.clock_pairs > 0) {
                row(control, 'Paired measurements for one gain', search.clock_pairs + ' / 3');
            }
            if (search.next_experiment) {
                row(control, 'Next eligible test', clean(search.next_experiment));
            }
            if (search.stale_retry) {
                row(control, 'Repeat after stale share', point(search.stale_retry));
                row(control, 'Prior confirmations', (state.pending_wins || 0) + ' / ' + state.pending_required_wins);
            } else if (search.retest_mhz != null) {
                row(control, 'Retest after baseline check', number(search.retest_mhz, 0, ' MHz'));
            } else if (search.voltage_target_mhz != null) {
                row(control, 'Checking voltage for', number(search.voltage_target_mhz, 0, ' MHz'));
                row(control, 'Voltage confirmations', (state.pending_wins || 0) + ' / ' + state.pending_required_wins);
            } else if (search.target_mhz != null) {
                row(control, search.verifying_promotion ? 'Verifying winner' : 'Comparison target',
                    number(search.target_mhz, 0, ' MHz'));
                if (!search.verifying_promotion) {
                    row(control, 'Confirmed gains', (state.pending_wins || 0) + ' / ' + state.pending_required_wins);
                    if (search.consistent_gains >= 3 && state.pending_wins === 1) {
                        add(control, 'p', 'Three small gains earned another comparison. The next gain must exceed the measured noise.');
                    }
                }
            } else if (state.phase === 'hold' && state.role === 'champion') {
                row(control, 'Stable windows for recheck', search.recheck_windows + ' / ' + search.required_windows);
            } else {
                row(control, 'Sustained search', 'Enabled');
            }
        }
        const explain = state.adjustment || state.last_reason;
        if (explain) add(control, 'p', explain.split(' -> ').pop());
        if (w.failed_gates?.length && !w.settled_vr_tick) {
            add(control, 'p', 'Blocked by ' + w.failed_gates.map(clean).join(', '), 'pf-bad');
        }
        if (w.domains?.length) {
            const high = Math.max(1, ...w.domains);
            w.domains.forEach((value, i) => {
                const bad = w.collapsed?.includes(i) || value < high * 0.8;
                const line = row(domains, 'D' + (i + 1), number(value, 0, ' GH/s'), bad);
                const bar = add(line, 'div', null, 'pf-bar');
                add(bar, 'i', null, bad ? 'pf-bad' : '').style.width = Math.max(0, value / high * 100) + '%';
                line.insertBefore(bar, line.lastChild.previousSibling);
            });
            row(domains, 'Error / limit', number(w.error_pct, 3, '%') + ' / ' + number(l.error_pct, 2, '%'));
            row(domains, 'Lower 10th percentile', rate(w.p10_ghs));
        } else add(domains, 'p', 'A complete window is needed for domain health.');
        if (m.at) {
            row(power, 'Regulator current', number(m.amps, 2, ' A'));
            row(power, 'Warning / hard limit', limit(l.current_a, ' A') + ' / ' + limit(l.hard_current_a, ' A'));
            if (w.forecast_a != null) {
                const target = w.forecast_mhz ?? ('+' + w.next_step_mhz);
                row(power, 'Estimate at ' + target + ' MHz', number(w.forecast_a, 2, ' A'), w.forecast_a >= l.current_a);
            }
            row(power, 'Power budget / trip', limit(l.power_w, ' W') + ' / ' + limit(l.hard_power_w, ' W'));
            if (Number.isFinite(w.mean_power_w) && Number.isFinite(w.trial_power_limit_w)) {
                row(power, 'Mean / trial limit', number(w.mean_power_w, 2, ' W') + ' / ' +
                    number(w.trial_power_limit_w, 2, ' W'), w.mean_power_w >= w.trial_power_limit_w);
            }
            if (w.peak_power_w != null) {
                row(power, 'Last window peak', number(w.peak_power_w, 2, ' W'), w.peak_power_w >= l.power_w);
            }
            row(power, 'ASIC / regulator limits', limit(l.asic_c, '°C') + ' / ' + limit(l.vr_c, '°C'));
            row(power, 'Input voltage', number(m.input_mv, 0, ' mV'), m.input_mv < l.input_mv);
            row(power, 'ASIC / regulator now', number(m.asic_c, 1, '°C') + ' / ' + number(m.vr_c, 1, '°C'));
            if (w.asic_slope_c_per_min != null || w.vr_slope_c_per_min != null) {
                row(power, 'Last trend · ASIC / regulator',
                    number(w.asic_slope_c_per_min, 3) + ' / ' + number(w.vr_slope_c_per_min, 3, '°C/min'));
            }
            const thermal = w.temperature_limits;
            if (thermal && thermal.asic_temperature_band !== 'fixed') {
                const rule = (sensor) => {
                    const cap = thermal['max_' + sensor + '_slope_c_per_min'];
                    if (Number.isFinite(cap)) return limit(cap, '°C/min');
                    return thermal[sensor + '_temperature_band'] === 'cool' ? 'Cool' : '—';
                };
                row(power, 'Trend limits · ASIC / regulator', rule('asic') + ' / ' + rule('vr'));
                if (rule('asic') === 'Cool' || rule('vr') === 'Cool') {
                    add(power, 'p', 'Cool means more than 5°C below the limit. Rapid heating still triggers protection.');
                }
            }
            const d = cooling.baseline_delta;
            if (d) add(power, 'p', 'Change at similar load of ' + number(d.watts, 1, ' W') +
                '   ·   ASIC ' + number(d.asic_c, 1, '°C') + '   ·   VR ' + number(d.vr_c, 1, '°C'));
        } else add(power, 'p', 'Live limits appear while the worker is running.');
        const bands = el('bands'), curve = el('curve');
        bands.replaceChildren();
        curve.replaceChildren();
        if (p.verified_best) add(bands, 'strong', rate(p.verified_best.ghs) + ' at ' + point(p.verified_best));
        for (const a of p.temperature_bands || []) row(bands, a.band_c + '–' + (a.band_c+5) + '°C', point(a) + ' · ' + rate(a.ghs));
        for (const a of p.curve || []) row(curve, point(a), number(a.peak_a, 2, ' A peak') + ' · ' + rate(a.ghs));
        for (const box of [bands, curve]) {
            if (!box.childNodes.length) add(box, 'p', 'No qualifying history in this context.');
            box.className = 'pf-scroll';
        }
    }

    function inspect(sample) {
        el('inspect').textContent = sample ? [clock(sample.at), rate(sample.wall_ghs),
            'ASIC ' + number(sample.max_asic_c, 1, '°C'), 'VR ' + number(sample.max_vr_c, 1, '°C'),
            number(sample.max_amps, 2, ' A'), number(sample.max_watts, 1, ' W'),
            number(sample.coverage_pct, 0, '% coverage')].join('   ·   ') +
            '   ·   ASIC in amber, regulator in blue. Dashed lines mark limits.' : '';
    }

    function drawChart(title, tracks, unit, ceilings, samples) {
        const box = add(el('charts'), 'figure');
        const caption = add(box, 'figcaption');
        add(caption, 'span', title);
        const values = tracks.flatMap(([key]) => samples.map(s => s[key])).filter(Number.isFinite);
        if (!values.length) {
            add(box, 'p', 'No measurements');
            return;
        }
        const limits = ceilings.filter(Number.isFinite);
        add(caption, 'strong', number(Math.max(...values), unit === ' A' ? 2 : 1, unit + ' peak'));
        const lo = Math.max(0, Math.min(...values, ...limits) * 0.93);
        const hi = Math.max(lo + 1, Math.max(...values, ...limits) * 1.035);
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        box.appendChild(svg);
        svg.setAttribute('viewBox', '0 0 320 100');
        svg.setAttribute('preserveAspectRatio', 'none');
        svg.setAttribute('role', 'img');
        svg.setAttribute('tabindex', '0');
        svg.setAttribute('aria-label', title + '. Use left and right arrows for samples.');
        const x = i => 2 + i * 316 / Math.max(1, samples.length - 1);
        const y = v => 96 - (v - lo) * 92 / (hi - lo);
        function path(d, color, width, dash) {
            const line = document.createElementNS(svg.namespaceURI, 'path');
            line.setAttribute('d', d);
            line.setAttribute('stroke', color);
            line.setAttribute('stroke-linecap', 'round');
            line.setAttribute('stroke-width', width);
            line.setAttribute('vector-effect', 'non-scaling-stroke');
            line.setAttribute('fill', 'none');
            if (dash) line.setAttribute('stroke-dasharray', dash);
            svg.appendChild(line);
            return line;
        }
        for (const yy of [5,35,65,95]) path('M0 ' + yy + ' H320', '#293a52', 1);
        for (const v of limits) path('M0 ' + y(v) + ' H320', '#fda4af', 1, '4 5');
        for (const [key, color] of tracks) {
            let d = '', gap = true;
            samples.forEach((s, i) => {
                if (s[key] == null || s.coverage_pct === 0) { gap = true; return; }
                d += (gap ? 'M' : 'L') + x(i) + ' ' + y(s[key]) + (gap ? 'h0.2 ' : ' ');
                gap = false;
            });
            path(d, color, 2.2);
        }
        const marker = path('', '#cbd5e1', 1);
        let i = samples.length - 1;
        function show(index) {
            i = Math.min(samples.length - 1, Math.max(0, index));
            marker.setAttribute('d', 'M' + x(i) + ' 0 V100');
            inspect(samples[i]);
        }
        svg.onpointermove = e => show(Math.round(e.offsetX / svg.clientWidth * (samples.length - 1)));
        svg.onfocus = () => show(i);
        svg.onblur = svg.onpointerleave = () => marker.setAttribute('d', '');
        svg.onkeydown = e => {
            if (!['ArrowRight', 'ArrowLeft'].includes(e.key)) return;
            e.preventDefault();
            show(i + (e.key === 'ArrowRight' ? 1 : -1));
        };
        const ticks = add(box, 'div', null, 'pf-ticks');
        add(ticks, 'span', clock(samples[0].at));
        add(ticks, 'span', number(lo, 1) + '–' + number(hi, 1, unit));
        add(ticks, 'span', clock(samples.at(-1).at));
    }

    function renderReport() {
        chipProfile(report?.silicon);
        const history = report?.summaries || {}, focus = history[period];
        for (const button of el('periods').children) {
            const key = button.dataset.period, sample = history[key];
            button.setAttribute('aria-pressed', String(key === period));
            button.querySelector('strong').textContent = rate(sample?.wall_ghs);
            button.querySelector('small').textContent = sample ?
                (sample.seconds < periods[key] ? duration(sample.seconds) + ' measured · ' : '') +
                number(sample.coverage_pct, 1, '% coverage') : 'No history';
        }
        const summary = el('summary');
        summary.replaceChildren();
        el('charts').replaceChildren();
        el('events').replaceChildren();
        el('events').className = 'pf-scroll';
        inspect(null);
        if (!focus) {
            add(summary, 'p', !report && !loadError ? 'Loading measurements…' :
                'History appears after the worker records two samples.');
            return;
        }
        const items = [
            ['While hashing', rate(focus.hashing_ghs)],
            ['Useful estimate', rate(focus.useful_ghs)],
            ['Pool work', rate(focus.accepted_work_ghs)],
            ['Accepted / rejected', focus.accepted + ' / ' + focus.rejected],
            ['Difficulty coverage', number(focus.difficulty_coverage_pct, 1, '%')],
            ['Zero hash', duration(focus.zero_hash_seconds)],
            ['API offline', duration(focus.offline_seconds)],
            ['Unknown', duration(focus.unknown_seconds)],
            ['Pool down', duration(focus.pool_down_seconds)],
            ['Recovery', duration(focus.recovering_seconds)],
            ['Restarting', duration(focus.restarting_seconds)],
            ['Planned / unexpected restarts', (focus.events.planned_restart || 0) + ' / ' + (focus.events.unexpected_reboot || 0)]
        ];
        for (const [name, value] of items) {
            const label = add(summary, 'span');
            add(label, 'b', name);
            label.append(value);
        }
        const limits = states[selector.value]?.limits || {};
        const s = report.series;
        if (s.length) {
            drawChart('Wall-clock rate', [['wall_ghs','#5eead4']], ' GH/s', [], s);
            drawChart('ASIC / regulator', [['max_asic_c','#fbbf24'], ['max_vr_c','#7dd3fc']], '°C', [limits.asic_c, limits.vr_c], s);
            drawChart('Output current', [['max_amps','#c4b5fd']], ' A', [limits.current_a, limits.hard_current_a], s);
            drawChart('Power', [['max_watts','#f8b08f']], ' W', [limits.power_w, limits.hard_power_w], s);
            inspect(s.at(-1));
        }
        if (!report.events.length) add(el('events'), 'p', 'No events during this period.');
        for (const event of report.events) {
            row(el('events'), clock(event.at), clean(event.kind) + (event.frequency_mhz ? ' · ' + point(event) : ''));
        }
    }

    async function refresh(force) {
        if (force) {
            loadError = '';
            for (const button of el('fleet').querySelectorAll('.pf-select')) {
                button.setAttribute('aria-pressed', String(button.value === selector.value));
            }
        }
        showStatus(states[selector.value] || {});
        if (!force && Date.now() - lastRequest < 55000) return;
        lastRequest = Date.now();
        const id = ++sequence;
        if (force) { report = null; renderReport(); }
        try {
            const response = await fetch('/api/performance/' + encodeURIComponent(selector.value) +
                '?period=' + period, {cache: 'no-store', signal: AbortSignal.timeout(8000)});
            if (!response.ok) throw new Error('History unavailable');
            const data = await response.json();
            if (id !== sequence) return;
            report = data;
            loadError = '';
        } catch {
            if (id !== sequence) return;
            loadError = 'Could not refresh history. Check the monitor and storage.';
            lastRequest = 0;
        }
        showStatus(states[selector.value] || {});
        renderReport();
    }

    selector.onchange = () => refresh(true);
    for (const button of el('periods').children) {
        button.onclick = () => {
            period = button.dataset.period;
            refresh(true);
        };
    }
    window.BitaxePerformance = {
        update(miners, workers, lifecycle) {
            const previous = selector.value;
            const previousRevision = states[previous]?.live_limits?.revision;
            states = {};
            const options = miners.filter(m => m.ip && m.mac);
            for (const m of options) {
                const worker = workers[m.ip], id = identity(m);
                if (worker?.device_id === id) states[id] = worker;
            }
            root.hidden = !options.length;
            if (!options.length) {
                selector.replaceChildren();
                window.BitaxeLiveLimits?.show({});
                delete selector.dataset.options;
                report = null;
                sequence++;
                return;
            }
            const labels = options.map(m => [identity(m), m.nickname ? m.nickname + ' · ' + m.ip : m.ip]);
            const saved = JSON.stringify(labels);
            if (selector.dataset.options !== saved) {
                selector.replaceChildren();
                for (const [id, label] of labels) add(selector, 'option', label).value = id;
                selector.dataset.options = saved;
                selector.value = labels.some(([id]) => id === previous) ? previous :
                    identity(options.find(m => states[identity(m)]) || options[0]);
            }
            fleet(options, lifecycle);
            if (previous === selector.value && report &&
                states[previous]?.live_limits?.revision !== previousRevision) renderReport();
            refresh(previous !== selector.value);
        }
    };
})();
