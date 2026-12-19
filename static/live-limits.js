// One form per selected worker revision. Keep in-progress edits through telemetry refreshes.
(() => {
    'use strict';
    const el = name => document.getElementById('pf-' + name);
    const panel = el('limits'), form = el('limit-form'), box = el('limit-groups');
    const apply = el('apply'), undo = el('undo'), result = el('limit-result'), badge = el('limit-badge');
    const warning = 'regulator_current_warning_a', trip = 'regulator_current_hard_limit_a';
    const groups = [
        ['Tuning', [
            ['max_freq', 'Frequency ceiling', 'MHz'],
            ['max_volt', 'Voltage ceiling', 'mV'],
            ['target_hashrate', 'Hashrate target', 'GH/s'],
            ['max_error_pct', 'Max error rate', '%'],
            ['max_watts', 'Power budget', 'W']
        ]],
        ['Protection', [
            ['hard_max_watts', 'Power trip', 'W'],
            ['max_temp', 'ASIC temperature', '°C'],
            ['max_vr_temp', 'Regulator temperature', '°C'],
            [warning, 'Current warning', 'A'],
            [trip, 'Current trip', 'A']
        ]]
    ];
    const pending = live => ['pending', 'applying'].includes(live.state);
    let view;
    function add(parent, tag, text, cls) {
        const node = document.createElement(tag);
        if (text != null) node.textContent = text;
        if (cls) node.className = cls;
        parent.appendChild(node);
        return node;
    }

    function draw(state) {
        const {live_limits: live, device_id: device} = state;
        view = {live, device, fields: {}, sending: false, error: ''};
        box.replaceChildren();
        for (const [heading, fields] of groups) {
            const group = add(box, 'div', null, 'pf-limit-group');
            const head = add(group, 'div', null, 'pf-limit-row pf-limit-head');
            for (const text of [heading, 'Active', 'Saved', 'New value']) add(head, 'span', text);
            for (const [key, label, unit] of fields) {
                const spec = live.bounds[key];
                const row = add(group, 'div', null, 'pf-limit-row');
                const cell = add(row, 'div');
                const name = add(add(cell, 'div', null, 'help-caption'), 'label', label);
                const range = spec.min ? spec.min + '–' + spec.max : 'Up to ' + spec.max;
                const hint = key === 'target_hashrate' ? 'GH/s · Blank for auto' : range + ' ' + unit;
                add(cell, 'small', spec.locked || hint).id = 'pf-hint-' + key;
                const empty = key === 'target_hashrate' ? 'Auto' : '—';
                add(row, 'span', live.active[key] ?? empty);
                add(row, 'span', live.saved[key] ?? empty, live.saved[key] !== live.active[key] ? 'pf-different' : '');
                const input = add(row, 'input');
                input.id = name.htmlFor = 'pf-field-' + key;
                input.name = key;
                input.type = 'number';
                input.step = ['max_freq', 'max_volt'].includes(key) ? '1' : 'any';
                input.min = spec.min ?? 0;
                if (spec.max != null) input.max = spec.max;
                input.required = key !== 'target_hashrate';
                input.placeholder = empty;
                input.value = (key in live.pending ? live.pending[key] : live.active[key]) ?? '';
                input.setAttribute('aria-label', label + ' in ' + unit);
                input.setAttribute('aria-describedby', 'pf-hint-' + key);
                view.fields[key] = input;
            }
        }
        window.BitaxeHelp?.attach(box);
    }

    function update() {
        const {live, fields, sending, blocked, error} = view;
        const frozen = sending || pending(live);
        const changes = {};
        const values = {};
        for (const [key, input] of Object.entries(fields)) {
            input.disabled = frozen || Boolean(live.bounds[key].locked);
            const value = input.value === '' ? null : input.valueAsNumber;
            values[key] = value;
            const edited = value !== live.active[key];
            input.classList.toggle('pf-different', edited);
            if (edited) changes[key] = value;
            input.setCustomValidity(value != null && !(value > 0) ? 'Enter a positive value.' : '');
        }
        if (values[warning] > values[trip]) fields[warning].setCustomValidity('Warning must be at or below the trip.');
        if (values.max_watts > values.hard_max_watts) {
            fields.max_watts.setCustomValidity('Budget must be at or below the power trip.');
        }
        const over = [];
        if (values.max_watts > 40) over.push('the 40 W Gamma power reference');
        if (values[warning] > 25) over.push('the 25 A default firmware warning');
        const caution = el('reference-warning');
        caution.hidden = !over.length;
        caution.textContent = over.length ?
            'These limits exceed ' + over.join(' and ') + '. The tuner can increase load beyond those values. Firmware protections stay unchanged.' : '';
        el('trip-warning').hidden = !(values[trip] > 27);
        const count = Object.keys(changes).length;
        apply.disabled = frozen || !count || Boolean(blocked);
        apply.textContent = frozen ? 'Waiting for tuner' : count ? 'Apply ' + count + (count === 1 ? ' change' : ' changes') : 'Apply limits';
        undo.disabled = frozen || !count;
        const failed = ['rejected', 'stale'].includes(live.state);
        const different = Object.keys(fields).some(key => live.active[key] !== live.saved[key]);
        badge.textContent = frozen ? 'Pending' : count ? 'Edited' : different ? 'Saved values differ' :
            failed ? 'Review' : live.state === 'applied' ? 'Applied' : 'Active';
        badge.className = frozen || count || different || failed ? 'pf-different' : '';
        result.textContent = sending ? 'Sending limits…' : error || (pending(live) && live.message) ||
            blocked || (count ? 'Only edited values will change.' : live.message);
        result.classList.toggle('pf-bad', Boolean(error || (!count && failed)));
        return changes;
    }

    function show(state) {
        const live = state.live_limits;
        panel.hidden = !live || !state.device_id;
        if (panel.hidden) {
            window.BitaxeHelp?.dismiss(panel);
            view = null;
            box.replaceChildren();
            panel.open = false;
            return;
        }
        if (view && view.device !== state.device_id) panel.open = false;
        if (!view || view.device !== state.device_id || view.live.revision !== live.revision ||
            (!pending(view.live) && pending(live))) draw(state);
        if (live.state === 'applying') view.live = live;
        const at = state.telemetry?.at;
        view.blocked = !at || Math.abs(Date.now() / 1000 - at) > 30 ? 'Waiting for fresh telemetry.' :
            state.load_guard?.reason || state.recovery?.hold || state.emergency_pause?.attempts ||
            state.telemetry.recovery || state.telemetry.pool_disconnected ? 'Waiting for recovery and live mining.' :
            state.timing_margin?.active_trial || state.timing_margin?.derating || state.timing_margin?.pending_rollback ||
            (state.role && state.role !== 'champion') ? 'Waiting for the current trial to finish.' : '';
        update();
    }

    form.oninput = () => {
        if (!view) return;
        view.error = '';
        update();
    };
    undo.onclick = () => {
        if (!view || view.sending || pending(view.live)) return;
        for (const [key, input] of Object.entries(view.fields)) input.value = view.live.active[key] ?? '';
        view.error = '';
        update();
    };
    form.onsubmit = async event => {
        event.preventDefault();
        if (!view || apply.disabled) return;
        const request = view;
        const changes = update();
        if (!form.reportValidity() || !Object.keys(changes).length) return;
        request.sending = true;
        request.error = '';
        update();
        try {
            const response = await fetch('/api/autotune/limits/' + encodeURIComponent(request.device), {
                method: 'PATCH', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({revision: request.live.revision, changes}),
                signal: AbortSignal.timeout(8000)
            });
            const data = await response.json();
            if (view !== request) return;
            if (response.status === 202) request.live = data;
            else request.error = data.message || 'The tuner declined this edit. Review active limits.';
        } catch {
            request.error = 'Delivery uncertain. Check the active limits before retrying.';
        } finally {
            request.sending = false;
            if (view === request) update();
        }
    };
    window.BitaxeLiveLimits = {show};
})();
