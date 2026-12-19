// Only the edited row goes to the per-device endpoint. A running neighbor can
// change its live limits while this form is open without losing the edit.
(() => {
    'use strict';
    const root = document.getElementById('autotuner-settings-form');
    const saveAll = document.getElementById('at-save-all');
    const result = document.getElementById('at-result');
    const groups = [
        ['Clock · MHz', [['min_freq', 'Minimum'], ['max_freq', 'Ceiling'],
            ['start_freq', 'Start'], ['recovery_freq', 'Recovery']]],
        ['Core voltage · mV', [['min_volt', 'Minimum'], ['max_volt', 'Ceiling'],
            ['start_volt', 'Start'], ['recovery_volt', 'Recovery']]],
        ['Temperature and power', [['max_temp', 'ASIC limit · °C'], ['max_vr_temp', 'Regulator limit · °C'],
            ['max_watts', 'Budget · W'], ['hard_max_watts', 'Hard trip · W']]],
        ['Performance', [['max_error_pct', 'Max errors · %'], ['target_hashrate', 'Hash cap · GH/s']]]
    ];
    const searchKey = 'hypertune_sustained_search_enabled';
    const fanKey = 'fan_telemetry_enabled', coolingKey = 'hypertune_cooling_profile';
    let clipboard, serial = 0;

    function add(parent, tag, text, cls) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (cls) node.className = cls;
        parent.append(node);
        return node;
    }

    function select(parent, title, choices, value) {
        const node = add(add(parent, 'label', title), 'select');
        for (const [key, text] of choices) add(node, 'option', text).value = key;
        node.value = value;
        return node;
    }

    function message(text, error = false) {
        result.textContent = text;
        result.className = error ? 'pf-error' : '';
    }

    function panel(miner, index, worker, defaults, save) {
        const box = add(root, 'details', '', 'at-unit');
        const head = add(box, 'summary');
        const name = miner.nickname || miner.ip;
        add(head, 'strong', name);
        add(head, 'span', [miner.ip, miner.mac || 'MAC unavailable', worker || 'Stopped'].join(' · '));
        const body = add(box, 'fieldset');
        const options = add(body, 'div', '', 'at-fields');
        const enable = add(add(options, 'label', 'Enabled'), 'input');
        enable.type = 'checkbox';
        enable.checked = !!miner.enabled;
        enable.id = 'at-enabled-' + index;
        const mode = select(options, 'Mode', [['observe','Observe'], ['commission','Commission'],
            ['active','Active']], miner.mode || 'observe');
        mode.id = 'at-mode-' + index;
        const search = select(options, '601 sustained search',
            [['', 'Inherit (' + (defaults[searchKey] ? 'on' : 'off') + ')'], ['true','On'], ['false','Off']], '');
        search.id = 'at-search-' + index;
        const fan = select(options, 'Fan monitoring',
            [['', 'Inherit (' + (defaults[fanKey] === false ? 'off' : 'on') + ')'],
                ['true', 'AxeOS fan · on'], ['false', 'External fan · off']], '');
        fan.id = 'at-fan-' + index;
        const cooling = add(add(options, 'label', 'Cooling profile'), 'input');
        cooling.id = 'at-cooling-' + index;
        cooling.type = 'text';
        cooling.maxLength = 80;
        cooling.placeholder = 'Inherit ' + (defaults[coolingKey] || 'default');
        const note = add(body, 'p');
        const fields = {};
        for (const [title, entries] of groups) {
            add(body, 'h3', title);
            const grid = add(body, 'div', '', 'at-fields');
            for (const [key, label] of entries) {
                const input = add(add(grid, 'label', label), 'input');
                input.type = 'number';
                input.step = key.endsWith('_freq') || key.endsWith('_volt') ? '1' : 'any';
                input.value = miner[key] ?? '';
                input.id = 'at-' + key + '-' + index;
                if (key.startsWith('recovery_')) input.placeholder = 'Firmware default';
                if (key === 'target_hashrate') input.placeholder = 'Automatic';
                if (key === 'hard_max_watts') input.placeholder = 'Same as budget';
                fields[key] = input;
            }
        }
        const advanced = add(body, 'details');
        add(advanced, 'summary', 'Policy overrides · JSON');
        const policy = add(advanced, 'textarea');
        policy.id = 'at-policy_overrides-' + index;
        policy.setAttribute('aria-label', 'Policy overrides for ' + name);
        policy.rows = 6;
        function parsePolicy() {
            const obj = JSON.parse(policy.value.trim() || '{}');
            if (!obj || Array.isArray(obj) || typeof obj !== 'object') throw Error('Use a JSON object for policy overrides.');
            return obj;
        }
        function sync(obj) {
            search.value = String(obj[searchKey] ?? '');
            fan.value = String(obj[fanKey] ?? '');
            cooling.value = obj[coolingKey] || '';
            const effective = {...defaults, ...obj};
            const hints = [];
            if (effective[fanKey] === false) hints.push('Fan stall detection is off. Verify external cooling.');
            if (effective[searchKey] && ((effective.frequency_step ?? 5) !== 5 ||
                (effective.hypertune_voltage_step_mv ?? 5) > 5)) {
                hints.push('Sustained search needs 5 MHz clock steps and voltage steps of 5 mV or less.');
            }
            if ((effective.refresh_interval ?? 180) < 175) hints.push('Use 180-second windows for the chip profile.');
            note.textContent = hints.join(' ');
            note.hidden = !hints.length;
        }
        function setPolicy(obj) {
            policy.value = JSON.stringify(obj, null, 2);
            sync(obj);
        }
        setPolicy(miner.policy_overrides || {});
        policy.oninput = () => {
            try { sync(parsePolicy()); }
            catch { note.textContent = 'Finish the JSON edit to refresh cooling and search controls.'; note.hidden = false; }
        };
        for (const [field, key] of [[search, searchKey], [fan, fanKey], [cooling, coolingKey]]) {
            field.onchange = () => {
                try {
                    const obj = parsePolicy(), value = field.value.trim();
                    if (value) obj[key] = field === cooling ? value : value === 'true';
                    else delete obj[key];
                    setPolicy(obj);
                } catch (e) { message(e.message, true); }
            };
        }
        function changes() {
            const data = {enabled: enable.checked, mode: mode.value, policy_overrides: parsePolicy()};
            for (const [key, field] of Object.entries(fields)) {
                if (!field.checkValidity()) throw Error('Check the highlighted number for ' + name + '.');
                data[key] = field.value === '' ? '' : field.valueAsNumber;
            }
            return data;
        }
        // Keep help buttons available even when the worker owns these controls.
        if (worker) {
            for (const field of body.querySelectorAll('input, select, textarea')) field.disabled = true;
        }
        if (worker) add(box, 'p', 'Use Live tuning limits while this tuner runs. Stop just this tuner to edit its startup settings.');
        const buttons = add(box, 'div', '', 'at-footer');
        const copy = add(buttons, 'button', 'Copy settings', 'btn btn-small');
        copy.onclick = () => {
            try { clipboard = changes(); message('Copied settings from ' + name + '.'); }
            catch (e) { message(e.message, true); }
        };
        if (!worker) {
            const paste = add(buttons, 'button', 'Paste as Observe', 'btn btn-small');
            paste.onclick = () => {
                if (!clipboard) return message('Copy settings from another miner first.', true);
                let local;
                try { local = parsePolicy(); }
                catch (e) { return message(e.message, true); }
                // Never clone hidden policies (commissioning, protection, etc.)
                // or a recovery pair from a board with different silicon.
                if (searchKey in clipboard.policy_overrides) local[searchKey] = clipboard.policy_overrides[searchKey];
                else delete local[searchKey];
                for (const [key, field] of Object.entries(fields)) {
                    if (!key.startsWith('recovery_')) field.value = clipboard[key];
                }
                setPolicy(local);
                mode.value = 'observe';
                message('Review the proposed settings. This board keeps its recovery pair, cooling, current guards and other advanced policies.');
            };
            const button = add(buttons, 'button', 'Save this miner', 'btn btn-small');
            button.id = 'at-save-' + index;
            button.disabled = !miner.device_id;
            button.onclick = () => save(index);
        }
        function saved(row) {
            for (const [key, field] of Object.entries(fields)) field.value = row[key] ?? '';
            setPolicy(row.policy_overrides || {});
        }
        return {box, changes, saved};
    }

    window.openAutotunerSettings = async selected => {
        const id = ++serial;
        let config, status;
        try {
            [config, status] = await Promise.all([apiCall('/api/settings'), apiCall('/api/autotune/status')]);
        } catch { return; }
        if (id !== serial) return;
        const miners = config.miners || [];
        let saving = false;
        root.inert = false;
        root.replaceChildren();
        message('');
        add(root, 'p', 'Save a stopped miner independently. A new 601 starts in Observe mode. Check its cooling and power limits before allowing automatic tuning.');
        const editors = miners.map((m, i) => panel(m, i, status.workers?.[m.device_id], config, save));
        if (!editors.length) add(root, 'p', 'Add a miner first to configure tuning limits.');
        const first = Math.max(0, miners.findIndex(m => m.device_id === selected));
        if (editors.length) editors[first].box.open = true;
        const goal = select(root, 'Manual Apply Best goal', [['best_hashrate','Best hashrate'],
            ['sound','Sound'], ['efficiency','Efficiency']], config.autotune_goal || 'best_hashrate');
        goal.id = 'at-autotune_goal';
        goal.disabled = saveAll.disabled = !!status.active;
        window.BitaxeHelp?.attach(root);
        saveAll.onclick = () => save();
        async function save(index) {
            if (saving || id !== serial) return;
            saving = true;
            const all = index == null;
            try {
                const original = miners[index];
                const data = all ? {original_miners: miners, autotune_goal: goal.value,
                    miners: miners.map((m, i) => ({...m, ...editors[i].changes()}))}
                    : {original, changes: editors[index].changes()};
                const url = all ? '/api/settings' : '/api/autotune/settings/' + encodeURIComponent(original.device_id);
                root.inert = true;
                const reply = await apiCall(url, {method: all ? 'POST' : 'PATCH',
                    headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
                if (id !== serial) return;
                if (all) closeModal('autotuner-settings-modal');
                else {
                    miners[index] = reply.miner;
                    editors[index].saved(reply.miner);
                    message('Saved ' + (original.nickname || original.ip) + ' · ' + original.ip + '. Tuner remains stopped.');
                }
                unifiedRefresh();
            } catch (e) { if (id === serial) message(e.message, true); }
            finally {
                if (id === serial) root.inert = false;
                saving = false;
            }
        }
        openModal('autotuner-settings-modal');
        root.scrollTop = editors[first] && first ? editors[first].box.offsetTop - root.offsetTop : 0;
    };
})();
