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
    const expandedTiers = new Set();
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
        const errors = (m.at > w.at ? m.error_recovery : w.error_recovery) ?? m.error_recovery;
        const status = state.emergency_pause?.confirmed ? 'Mining paused' :
            errors ? 'Waiting for hardware errors to settle' :
            m.recovery ? 'Recovering' : state.pending_readback ? 'Verifying settings' :
            m.startup_soak ? 'Startup soak' : m.settling_seconds > 0 ? 'Settling for ' + duration(m.settling_seconds) :
            clean(state.phase) || 'Worker offline';
        add(control, 'strong', status);
        if (state.mode === 'active' && typeof state.maintenance_requested === 'boolean') {
            const enabled = state.maintenance_requested, id = state.device_id;
            const h = state.handoff || {};
            const off = state.power_off;
            function maintenanceButton(label, prepare, powerOff = false) {
                const button = add(control, 'button', label);
                button.type = 'button';
                button.disabled = pending.has(id);
                button.onclick = async () => {
                    if (pending.has(id) || selector.value !== id) return;
                    if (powerOff && !window.confirm('Lower this miner to its recovery setting for physical maintenance? Wait for the ready message before disconnecting power.')) return;
                    pending.add(id);
                    button.disabled = true;
                    try {
                        const response = await fetch('/api/autotune/maintenance/' + encodeURIComponent(id), {
                            method: 'PATCH', headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({enabled: prepare || powerOff || !enabled, prepare_update: prepare,
                                prepare_power_off: powerOff}),
                            signal: AbortSignal.timeout(8000)
                        });
                        if (!response.ok) throw new Error();
                    } catch {
                        loadError = 'Could not verify the maintenance request. Check the worker status.';
                    } finally { pending.delete(id); }
                };
            }
            maintenanceButton(enabled ? 'Resume comparisons' : 'Hold for maintenance', false);
            if (m.power_off_supported && !h.requested && !off) {
                maintenanceButton('Prepare for power-off', false, true);
            }
            if (!off && m.checkpoint_supported && h.worker && !h.requested) {
                maintenanceButton('Prepare for update', true);
                add(control, 'p', 'Preparation may lower the clock or voltage in small steps to reach a proven setting. A hold alone stays at the baseline.');
            }
            if (off) {
                const left = off.valid_until * 1000 - Date.now();
                const ready = off.ready && left > 0;
                const label = add(control, 'p', ready ? 'Ready to disconnect power now. Reconnect within 30 minutes.' :
                    off.ready ? 'Waiting for fresh readings' : off.reason);
                if (ready) setTimeout(() => { label.textContent = 'Waiting for fresh readings'; }, left);
                if (off.point) row(control, 'Recovery setting', point(off.point));
            } else if (h.requested) {
                const left = h.valid_until * 1000 - Date.now();
                const ready = h.ready && left > 0 && p.checkpoint_ready;
                const label = add(control, 'p', ready ? 'Ready for a controller update. Recheck immediately before deployment.' :
                    h.ready ? 'Waiting for fresh live checks' : h.reason);
                if (ready) setTimeout(() => { label.textContent = 'Waiting for fresh live checks'; }, left);
                if (h.point) row(control, 'Update setting', clean(h.tier) + ' · ' + point(h.point));
            } else if (enabled) add(control, 'p', p.checkpoint_ready ? 'Checkpoint saved. Prepare for update to verify live conditions.' :
                m.checkpoint_supported === false ? 'Holding after return. This miner requires normal startup checks.' :
                'Waiting for a healthy baseline. Safety checks remain active. No restart is requested.');
        }
        if (errors) {
            row(control, 'Last window / recovery target', number(w.error_pct, 3, '%') +
                ' / ≤ ' + number(w.error_target_pct ?? m.error_target_pct, 3, '%'), true);
            row(control, 'Last evaluation', clock(w.at));
        }
        if (m.startup_soak) row(control, 'Healthy startup time remaining', duration(m.startup_remaining_seconds));
        if (state.pending_readback && Number.isFinite(m.readback_remaining_seconds))
            row(control, 'Readback time remaining', duration(m.readback_remaining_seconds));
        if (Number.isFinite(m.uptime_seconds)) row(control, 'Time since boot', duration(m.uptime_seconds));
        const timing = state.timing_margin || {};
        const floors = timing.learned_voltage_floors || [];
        const mhz = state.current_point?.frequency_mhz;
        const limiting = floors.filter(f => f.frequency_mhz <= mhz)
            .sort((a, b) => b.voltage_mv - a.voltage_mv)[0];
        const next = floors.find(f => f.frequency_mhz > mhz && f.voltage_mv > (limiting?.voltage_mv || 0));
        for (const f of [limiting, next].filter(Boolean)) {
            row(control, (f === limiting ? 'Active' : 'Next') + ' floor · ' + point(f),
                [f.verified ? 'Verified' : 'Provisional', clean(f.source),
                 f.origin?.frequency_mhz && 'from ' + point(f), f.age_seconds != null && duration(f.age_seconds) + ' old',
                 duration(f.remaining_seconds) + ' left'].filter(Boolean).join(' · '));
        }
        const detail = timing.last_decision?.details || {};
        const budget = timing.active_trial?.step_budget || detail.step_budget;
        if (budget) row(control, 'Voltage evaluation · needed / available',
            duration(budget.required_seconds) + ' / ' + duration(budget.remaining_seconds), !budget.fits);
        if (detail.comparison?.unmet?.length) {
            row(control, 'Unmet checks', detail.comparison.unmet.join(', '));
            if (detail.comparison.unmet.includes('median hashrate'))
                row(control, 'Median / minimum', rate(detail.comparison.candidate.median_hashrate_ghs) +
                    ' / ' + rate(detail.comparison.median_floor_ghs));
        }
        if (m.required_samples) {
            if (m.work_stage) row(control, 'Current task', clean(m.work_stage));
            row(control, clean(m.window_kind) + ' samples', m.samples + ' / ' + m.required_samples);
            row(control, 'Live clock / VCORE', number(m.actual_frequency_mhz, 1, ' MHz') + ' / ' + number(m.actual_voltage_mv, 0, ' mV'));
            row(control, 'Resume checkpoint', p.checkpoint_ready ? 'Saved' :
                m.checkpoint_supported === false ? 'Normal startup required' : 'Collecting evidence');
            if (m.checkpoint_supported && Number.isFinite(m.checkpoint_power_limit_w)) {
                row(control, 'Live / reconnect power', number(m.watts, 2, ' W') +
                    ' / < ' + number(m.checkpoint_power_limit_w, 2, ' W'),
                    m.watts >= m.checkpoint_power_limit_w);
            }
        }
        if (g.reason) row(control, 'Recovery clearance', (g.clear_windows || 0) + ' / 2 windows');
        const recovery = state.quick_recovery;
        const profiles = state.hardened_profiles || {};
        const best = profiles.best_profile;
        const tier = profiles.current_profile?.tier;
        const title = name => name.charAt(0).toUpperCase() + name.slice(1);
        const ramp = state.rapid_ramp;
        if (ramp?.phase && ramp.phase !== 'idle') {
            row(control, 'Rapid ramp', [title(clean(ramp.phase)), ramp.target && point(ramp.target),
                ramp.total_steps && ramp.steps + ' / ' + ramp.total_steps + ' steps', ramp.reason]
                .filter(Boolean).join(' · '));
        }
        if (profiles.milestones?.length) {
            const list = add(control, 'details');
            const id = state.device_id + '/milestones';
            list.open = expandedTiers.has(id);
            list.ontoggle = () => list.open ? expandedTiers.add(id) : expandedTiers.delete(id);
            const certified = profiles.milestones.filter(item => item.state === 'certified');
            const highest = certified.at(-1);
            add(list, 'summary', 'Hashrate milestones' + (highest
                ? ' · ' + number(highest.target_ghs / 1000, 1, ' TH/s') + ' ' + title(highest.tier) : ''));
            for (const item of profiles.milestones) {
                const reached = ramp?.minutes?.[item.target_ghs];
                const label = item.state === 'certified' ? title(item.tier) : title(clean(item.state));
                row(list, number(item.target_ghs / 1000, 1, ' TH/s'), [label,
                    item.point && point(item.point), item.floor_ghs && 'floor ' + rate(item.floor_ghs),
                    reached && 'first minute at ' + duration(reached.elapsed_seconds),
                    item.state === 'qualifying' && item.reason].filter(Boolean).join(' · '));
            }
            add(list, 'p', 'Times include startup. Each tier uses sustained work at one setting. Restart and fault recovery checks still apply.');
        }
        if (tier) {
            row(control, 'Current tier', title(tier.name) + ' · ' + tier.verified_restarts + ' verified restarts');
            row(control, 'Healthy time · current / best since failure',
                duration(tier.streak_seconds) + ' / ' + duration(tier.best_seconds));
            if (tier.reason) row(control, 'Next qualification', tier.reason);
        }
        if (profiles.tier_profiles?.length) {
            row(control, 'Qualified settings', Object.entries(profiles.tier_counts).filter(([, n]) => n)
                .map(([name, n]) => title(name) + ' ' + n).join(' · '));
            const list = add(control, 'details');
            const id = state.device_id;
            list.open = expandedTiers.has(id);
            list.ontoggle = () => list.open ? expandedTiers.add(id) : expandedTiers.delete(id);
            add(list, 'summary', 'View recovery settings');
            for (const entry of profiles.tier_profiles) {
                row(list, title(entry.tier.name) + ' · ' + point(entry.point),
                    duration(entry.tier.best_seconds) + ' · ' + rate(entry.performance?.recovery_hashrate_floor_ghs));
            }
            add(list, 'p', 'Up to 12 settings with their best continuous run and estimated hashrate floor. Live checks still apply.');
        }
        const climb = state.clean_restart;
        if (climb?.action && climb.action !== 'idle') {
            row(control, 'Clean restart', [clean(climb.action), climb.tier, climb.target && point(climb.target),
                climb.required_seconds && duration(climb.healthy_seconds) + ' / ' + duration(climb.required_seconds),
                climb.reason].filter(Boolean).join(' · '));
        }
        const prior = recovery?.reference_ghs ?? report?.hours?.current?.useful_ghs;
        if (best) {
            const floor = best.performance?.recovery_hashrate_floor_ghs;
            row(control, 'Best profile · ' + point(best.point), clean(best.level) + ' · ' +
                best.eligible_windows + ' windows · longest run ' + duration(best.longest_continuous_hours * 3600));
            if (Number.isFinite(floor)) row(control, 'Estimated floor', rate(floor) +
                (Number.isFinite(prior) ? ' · ' + number(floor - prior, 1, ' GH/s vs reference hour') : ''));
            row(control, 'Passed since last failure', best.restart_tests.passed_after_failure +
                ' restart · ' + best.recovery_tests.passed_after_failure + ' recovery');
        }
        if (recovery && recovery.action !== 'idle') {
            row(control, 'Quick recovery', clean(recovery.action) + ' · ' + recovery.reason);
            if (recovery.target) {
                row(control, 'Verified route evidence', recovery.boots + ' boots · ' + point(recovery.target));
                row(control, 'Expected ramp / verification', duration(recovery.seconds) + ' / ' + duration(recovery.soak_seconds));
                if (Number.isFinite(recovery.lost_gh))
                    row(control, 'Estimated work lost during ramp', number(recovery.lost_gh / 1000, 2, ' TH'));
                row(control, 'Qualified floor / prior hour', rate(recovery.floor_ghs) + ' / ' + rate(recovery.reference_ghs));
                row(control, 'Difference from prior rate', number(recovery.floor_ghs - recovery.reference_ghs, 1, ' GH/s'));
            }
        }
        if (state.waiting_for_fresh_reference) add(control, 'p', 'Stale share on return. Waiting for a clean baseline.');
        if (state.last_comparison?.failed_metric) row(control, 'Comparison missed',
            clean(state.last_comparison.failed_metric) + ' · lower tail ' +
            number(state.last_comparison.p10_delta_ghs, 1, ' GH/s'));
        if (state.cooling_pressure?.manual_full_fan) {
            row(control, 'Cooling', 'Verified manual 100% fan');
        }
        const search = state.sustained_search;
        const gamma602 = state.gamma602_search;
        if (gamma602?.enabled) {
            row(control, '602 clock comparison', '5 MHz steps · ' + number(gamma602.trial_watts, 2, ' W trial limit'));
            if (gamma602.retry) add(control, 'p', 'Repeating an inconclusive trial with fresh measurements.');
        }
        if (search && (search.enabled || gamma602?.enabled)) {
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
            if (search.eased_from) {
                row(control, 'Stepped down early from', point(search.eased_from));
            }
            if (search.clock_evidence > 0) {
                row(control, 'Pooled clock comparisons',
                    search.clock_evidence + ' of up to ' + search.clock_evidence_limit);
            }
            if (search.clock_pairs > 0) {
                row(control, 'Paired measurements for one gain',
                    search.clock_pairs + ' / ' + (search.clock_pairs_required || 3));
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
                row(control, 'Eligible windows for recheck', search.recheck_windows + ' / ' + search.required_windows);
                if (gamma602?.warning_windows) {
                    row(control, 'Windows with elevated errors', gamma602.warning_windows);
                } else if (gamma602?.recheck_span_mhz != null) {
                    row(control, 'Next comparison up to', number(gamma602.recheck_span_mhz, 0, ' MHz'));
                }
                if (search.hold_replacement_pending) {
                    add(control, 'p', 'One stale share skipped. Waiting for a clean replacement window.');
                }
            } else if (search.enabled) {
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
                    return ['warm', 'cool'].includes(thermal[sensor + '_temperature_band']) ? 'No fixed cap' : '—';
                };
                row(power, 'Trend limits · ASIC / regulator', rule('asic') + ' / ' + rule('vr'));
                if (rule('asic') === 'No fixed cap' || rule('vr') === 'No fixed cap') {
                    add(power, 'p', 'More than 2°C below its limit, a sensor can warm normally. Rapid heating and a forecast that reaches the limit still block increases.');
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
        if (search?.enabled && p.intake_matches?.length) {
            add(bands, 'strong', 'Similar estimated intake · past 7 days');
            for (const a of p.intake_matches.slice(0, 5)) {
                row(bands, point(a), rate(a.ghs) + ' · ' + a.windows + ' windows');
            }
            add(bands, 'p', 'Ranked by typical and lower-end hashrate. Only confirmed settings within current limits can guide a trial.');
        }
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

    function renderHours(hours) {
        const latest = hours?.latest;
        el('hours').hidden = !latest;
        if (!latest) return;
        const stamp = at => new Date(at * 1000).toLocaleString([], {
            weekday: 'short', hour: '2-digit', minute: '2-digit'
        });
        const useful = h => h?.complete ? rate(h.useful_ghs) : 'Incomplete';
        const coverage = h => number(h.coverage_pct, 2, '% data') + ' / ' +
            number(h.counter_coverage_pct, 2, '% counters');
        const clocks = h => Object.entries(h.confirmed_seconds || {});
        const latestBox = el('hour-latest'), comparison = el('hour-comparison');
        const times = el('hour-clocks'), requests = el('decisions');
        for (const box of [latestBox, comparison, times, requests]) box.replaceChildren();
        el('hour-title').textContent = 'Rolling hour · ' +
            (latest.complete ? rate(latest.useful_ghs) + ' useful' : 'Incomplete coverage or share data') +
            (hours.best ? ' · 7-day best ' + rate(hours.best.useful_ghs) : '');
        row(latestBox, 'Ending', stamp(latest.end));
        row(latestBox, 'Useful estimate', useful(latest));
        row(latestBox, 'Wall-clock rate', rate(latest.wall_ghs));
        row(latestBox, 'Coverage', coverage(latest));
        row(latestBox, 'Accepted / rejected', latest.accepted + ' / ' + latest.rejected);
        row(latestBox, 'Zero hash / recovery', duration(latest.zero_hash_seconds) +
            ' / ' + duration(latest.recovery_seconds));
        if (hours.best) row(comparison, 'Best ending ' + stamp(hours.best.end), useful(hours.best));
        if (hours.previous?.complete) row(comparison, 'Previous hour', useful(hours.previous));
        const release = hours.release || hours;
        for (const [label, h] of [['Before update', release.earlier], ['Since update', release.current]]) {
            row(comparison, label + (h ? ' · ' + stamp(h.end) : ''), h ? useful(h) : 'No complete hour');
        }
        if (release.current && release.earlier) {
            const delta = release.current.useful_ghs - release.earlier.useful_ghs;
            row(comparison, 'Change in useful rate', (delta > 0 ? '+' : '') + number(delta, 1, ' GH/s'));
        }
        if (latest.changing_seconds != null) {
            row(times, 'Readback / settling', duration(latest.changing_seconds));
        }
        for (const [phase, data] of Object.entries(latest.phases || {})) {
            row(times, clean(phase), [duration(data.seconds), number(data.error_pct, 3, '% errors'),
                number(data.gh / 1000, 2, ' TH'), number(data.wh, 2, ' Wh'),
                data.accepted + ' accepted', data.rejected + ' rejected'].join(' · '));
        }
        if (Number.isFinite(latest.axeos_ghs)) row(times, 'AxeOS at ' + clock(latest.axeos_at), rate(latest.axeos_ghs));
        if (hours.best?.axeos_at) row(times, 'AxeOS at best hour end', rate(hours.best.axeos_ghs) + ' · ' + stamp(hours.best.axeos_at));
        if (hours.first_display_227) row(times, 'First recorded 2.27 TH/s or higher', stamp(hours.first_display_227.axeos_at));
        if (hours.matched?.pairs) row(times, 'Matched hours · median change',
            hours.matched.pairs + ' pairs · ' + number(hours.matched.median_delta_ghs, 1, ' GH/s'));
        for (const [stage, seconds] of Object.entries(latest.stage_seconds || {}))
            row(times, clean(stage), duration(seconds));
        for (const [setting, seconds] of Object.entries(latest.point_seconds || {}))
            row(times, setting + ' MHz/mV', duration(seconds) + ' at measured settings');
        for (const [freq, seconds] of clocks(latest)) row(times, freq + ' MHz', duration(seconds));
        if (!clocks(latest).length) add(times, 'p', 'No confirmed clock time recorded this hour.');
        if (!hours.decisions.length) add(requests, 'p', 'No settings requests recorded yet.');
        for (const request of hours.decisions) {
            const h = request.result;
            const label = [stamp(request.at), point(request), clean(request.source), clean(request.purpose)]
                .filter(Boolean).join(' · ');
            if (!h) {
                row(requests, label, request.pending ? 'Collecting until ' + stamp(request.at + 3600) : 'Interrupted');
                continue;
            }
            row(requests, label, [useful(h), coverage(h), h.rejected + ' rejected',
                duration(h.changing_seconds) + ' changing',
                ...clocks(h).map(([freq, seconds]) => duration(seconds) + ' at ' + freq + ' MHz')
            ].join(' · '));
        }
    }

    function renderReport() {
        renderHours(report?.hours);
        const evidence = report?.observations;
        if (evidence) {
            const box = el('decisions');
            row(box, 'Outage to reconnection / gaps between online polls',
                duration(evidence.paired_outage_seconds) + ' / ' + duration(evidence.online_gap_seconds));
            for (const [gate, count] of Object.entries(evidence.failed_checks || {}))
                row(box, 'Failed check · ' + clean(gate), String(count));
            for (const [key, count] of Object.entries(evidence.deferred))
                row(box, key + ' MHz/mV', count.visits + ' deferred · ' + (count.later_wins || 0) +
                    ' later wins · ' + duration(count.deferred_window_seconds) + ' of deferred windows · ' + clean(count.reason));
            if (evidence.counts?.rollback_verified || evidence.counts?.discarded_wins)
                row(box, 'Verified rollbacks / discarded wins', (evidence.counts.rollback_verified || 0)
                    + ' / ' + (evidence.counts.discarded_wins || 0));
            for (const [scope, counts] of Object.entries(evidence.stale)) {
                row(box, clean(scope) + ' · stale shares', (counts.replacement_clean || 0) + ' replaced · ' +
                    (counts.replacement_failed || 0) + ' reset · ' + (scope === 'hold'
                        ? (counts.windows_preserved || 0) + ' windows retained'
                        : (counts.wins_preserved || 0) + ' wins retained'));
                const reasons = ['single_reject', 'repeated_reject', 'counter_gap', 'health_or_limits', 'interruption']
                    .filter(k => counts[k]).map(k => clean(k) + ' ' + counts[k]);
                if (reasons.length) row(box, 'Reset reasons', reasons.join(' · '));
            }
            for (const item of evidence.recent.slice(0, 8)) {
                row(box, clock(item.at) + ' · ' + clean(item.kind),
                    [item.frequency_mhz && point(item), clean(item.outcome), item.reason,
                    item.seconds && duration(item.seconds), clean(item.failed_metric)].filter(Boolean).join(' · ') || 'Recorded');
            }
        }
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
            report = null;
            for (const button of el('fleet').querySelectorAll('.pf-select')) {
                button.setAttribute('aria-pressed', String(button.value === selector.value));
            }
        }
        showStatus(states[selector.value] || {});
        if (!force && Date.now() - lastRequest < 55000) return;
        lastRequest = Date.now();
        const id = ++sequence;
        if (force) renderReport();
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
