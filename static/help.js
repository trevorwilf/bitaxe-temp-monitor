(() => {
    'use strict';
    const el = id => document.getElementById(id);
    const query = el('query'), clear = el('clear'), jump = el('jump');
    const sections = Array.from(document.querySelectorAll('section.settings'));
    const cards = Array.from(document.querySelectorAll('article'));
    const normalize = s => s.toLowerCase().replace(/[_-]/g, ' ');
    const index = cards.map(card => normalize([card.id, card.dataset.keywords, card.textContent,
        card.closest('section').querySelector('h2').textContent].join(' ')));
    const links = Array.from(document.querySelectorAll('nav a'));

    function filter() {
        const text = query.value.trim().toLowerCase();
        // An exact configuration key wins. Plain words such as "fan" should
        // also find the related controls, even when one card has that ID.
        const exact = /[_-]/.test(text) && cards.find(card => card.id === text);
        const terms = normalize(text).split(/\s+/);
        let count = 0;
        cards.forEach((card, i) => {
            card.hidden = exact ? card !== exact : !terms.every(term => index[i].includes(term));
            if (!card.hidden) count++;
        });
        for (const section of sections) section.hidden = !section.querySelector('article:not([hidden])');
        clear.hidden = !query.value.trim();
        el('overview').hidden = !clear.hidden;
        el('empty').hidden = !!count;
        el('matches').value = count + ' / ' + cards.length;
    }

    function markSection(id) {
        jump.value = id;
        for (const a of links) {
            if (a.hash === '#' + id) a.setAttribute('aria-current', 'location');
            else a.removeAttribute('aria-current');
        }
    }

    function goToTarget() {
        query.value = '';
        filter();
        const target = el(location.hash.slice(1));
        markSection(target?.closest('section')?.id || 'overview');
        if (target?.matches('details')) target.open = true;
        target?.scrollIntoView();
    }

    query.addEventListener('input', () => {
        if (location.hash) history.replaceState(null, '', location.href.split('#')[0]);
        filter();
        markSection(clear.hidden ? 'overview' : '');
        if (window.scrollY > 0) document.querySelector('.toolbar').scrollIntoView();
    });
    clear.addEventListener('click', () => {
        query.value = '';
        filter();
        markSection('overview');
        query.focus();
        window.scrollTo(0, 0);
    });
    jump.addEventListener('change', () => {
        location.hash = jump.value;
        goToTarget();
    });
    for (const a of links) a.addEventListener('click', () => {
        query.value = '';
        filter();
        if (location.hash === a.hash) goToTarget();
    });
    window.addEventListener('hashchange', goToTarget);
    goToTarget();

    // A deliberate read gives a point-in-time comparison, with no settings
    // payload, writes, ongoing polling, or mixing of different workers.
    const read = el('read'), device = el('device'), asOf = el('as-of');
    const comparison = el('comparison'), body = comparison.querySelector('tbody');
    const units = {max_freq: 'MHz', max_volt: 'mV', target_hashrate: 'GH/s', max_error_pct: '%',
        max_watts: 'W', hard_max_watts: 'W', max_temp: '°C', max_vr_temp: '°C',
        regulator_current_warning_a: 'A', regulator_current_hard_limit_a: 'A',
        hypertune_timing_max_power_fraction: '% of budget',
        hypertune_cooling_pressure_max_power_fraction: '% of budget'};
    let snapshots = [], selected = '';
    function compare() {
        const live = snapshots.find(([, state]) => state.device_id === device.value)?.[1].live_limits;
        body.replaceChildren();
        comparison.hidden = !live;
        if (!live) return;
        for (const [key, unit] of Object.entries(units)) {
            const bound = live.bounds[key];
            if (!bound) continue;
            const row = body.insertRow();
            const heading = document.createElement('th');
            heading.scope = 'row';
            const a = document.createElement('a');
            a.href = '#' + key;
            a.textContent = el(key).querySelector('h3').textContent + ' · ' + unit;
            heading.append(a);
            row.append(heading);
            const blank = key === 'target_hashrate' ? 'Auto' : '—';
            const display = value => unit === '% of budget' && value != null ?
                Number((100 * value).toPrecision(12)) : value;
            row.insertCell().textContent = display(live.active[key]) ?? blank;
            const saved = row.insertCell();
            saved.textContent = display(live.saved[key]) ?? blank;
            saved.classList.toggle('different', live.saved[key] !== live.active[key]);
            const range = bound.max == null ? 'Positive or Auto' :
                (bound.min == null ? 'Up to ' : display(bound.min) + '–') + display(bound.max);
            row.insertCell().textContent = bound.locked || range;
        }
    }
    device.addEventListener('change', () => {
        selected = device.value;
        compare();
    });
    read.addEventListener('click', async () => {
        const previous = selected || device.value;
        device.hidden = comparison.hidden = true;
        body.replaceChildren();
        read.disabled = true;
        asOf.textContent = 'Reading current limits…';
        try {
            const response = await fetch('/api/autotune/status', {cache: 'no-store'});
            if (!response.ok) throw Error();
            const data = await response.json();
            snapshots = Object.entries(data.miners || {}).filter(([, state]) =>
                state?.live_limits && data.workers?.[state.device_id] === 'running');
            device.replaceChildren();
            if (!snapshots.length) {
                asOf.textContent = 'No running tuner has live limits available. The reference below still applies.';
                return;
            }
            // Never replace a stopped board's readings with a neighbor's on refresh.
            const changed = previous && !snapshots.some(([, state]) => state.device_id === previous);
            if (snapshots.length > 1 || changed) device.add(new Option('Choose a miner', ''));
            for (const [host, state] of snapshots) device.add(new Option(host, state.device_id));
            if (snapshots.some(([, state]) => state.device_id === selected)) device.value = selected;
            device.hidden = false;
            compare();
            asOf.textContent = 'Read at ' + new Date().toLocaleTimeString() + ' · Refresh to check for changes';
            read.textContent = 'Refresh limits';
        } catch {
            device.hidden = comparison.hidden = true;
            asOf.textContent = 'Could not read the tuner. The reference below is still available.';
        } finally {
            read.disabled = false;
        }
    });
})();
