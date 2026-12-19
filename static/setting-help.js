// Field descriptions are rendered from the same catalog as /help. Never read
// the value of a control to build a description (some are credentials).
(() => {
    'use strict';
    const popup = document.createElement('span');
    popup.id = 'setting-popup';
    const explanation = document.createElement('span');
    explanation.setAttribute('role', 'tooltip');
    const link = document.createElement('a');
    link.tabIndex = 0;
    link.target = '_blank';
    link.rel = 'noopener';
    link.textContent = 'Full setting guide ↗';
    popup.append(explanation, link);
    let anchor, pinned, timer, origin;

    function dismiss(root) {
        if (!anchor || (root && anchor.isConnected && !root.contains(anchor))) return;
        clearTimeout(timer);
        anchor.setAttribute('aria-expanded', 'false');
        popup.remove();
        anchor = null;
        pinned = false;
    }

    function show(button, note, pin = false) {
        clearTimeout(timer);
        if (pinned && !pin) return;
        if (button !== anchor) dismiss();
        anchor = button;
        pinned = pin;
        button.setAttribute('aria-expanded', 'true');
        explanation.textContent = note.textContent;
        link.href = '/help#' + button.dataset.setting;
        button.after(popup); // Keeps Tab order inside dialogs and long scrolling forms.
        const pos = button.getBoundingClientRect();
        origin = pos;
        const width = document.documentElement.clientWidth;
        const height = document.documentElement.clientHeight;
        const left = Math.min(pos.left + pos.width / 2 - popup.offsetWidth / 2, width - popup.offsetWidth - 10);
        const below = pos.bottom + 5;
        const top = below + popup.offsetHeight <= height - 10 ? below : pos.top - popup.offsetHeight - 5;
        popup.style.left = Math.max(10, left) + 'px';
        popup.style.top = Math.max(10, top) + 'px';
    }

    function leave() {
        clearTimeout(timer);
        timer = setTimeout(() => {
            if (!pinned && !popup.matches(':hover') && !popup.contains(document.activeElement)
                && !anchor?.matches(':focus-visible, :hover')) dismiss();
        }, 180);
    }

    function explain(caption, key, field) {
        const note = document.getElementById('hint-' + key);
        if (!note || !caption) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'setting-help';
        button.dataset.setting = key;
        button.setAttribute('aria-expanded', 'false');
        const title = field?.getAttribute('aria-label') || field?.labels?.[0]?.textContent || caption.textContent;
        button.setAttribute('aria-label', 'About ' + title.trim().replace(/:$/, ''));
        button.setAttribute('aria-describedby', note.id);
        if (field) {
            const prior = field.getAttribute('aria-describedby');
            field.setAttribute('aria-describedby', [prior, note.id].filter(Boolean).join(' '));
        }
        button.addEventListener('mouseenter', () => show(button, note));
        button.addEventListener('mouseleave', leave);
        button.addEventListener('focus', () => {
            if (button.matches(':focus-visible')) show(button, note, true);
        });
        button.addEventListener('click', e => {
            // A keyboard focus already shows help. First activation keeps it open.
            if (anchor === button && pinned && e.detail) dismiss();
            else show(button, note, true);
        });
        caption.append(button);
    }

    // Put the button alongside the label, never inside it. This keeps a tap on
    // help from checking a box or activating an associated form control.
    function captionFor(field) {
        if (field.id === 'pf-miner') return field.parentElement;
        let label = field.labels[0];
        if (label && !label.contains(field)) return label.parentElement;
        const caption = document.createElement('span');
        caption.className = 'help-caption';
        if (label) {
            const box = document.createElement('div');
            label.replaceWith(box);
            box.append(caption);
            if (field.type !== 'checkbox' || field.id.startsWith('at-')) {
                box.append(field);
                label.htmlFor = field.id;
            }
        } else {
            label = document.createElement('label');
            label.htmlFor = field.id;
            if (field.tagName === 'TEXTAREA') {
                field.before(caption);
                label.textContent = 'Policy overrides';
            } else {
                const text = field.parentElement.firstChild;
                label.textContent = text.textContent.trim().replace(/:$/, '');
                text.replaceWith(caption);
            }
        }
        caption.append(label);
        return caption;
    }

    function attach(root) {
        dismiss(root);
        for (const field of root.querySelectorAll('input, select, textarea')) {
            const id = field.id.replace(/^(gs-|pf-field-)/, '').replace(/^at-(.+?)(?:-\d+)?$/, '$1');
            const key = id === 'search' ? 'hypertune_sustained_search_enabled' : id;
            if (!document.getElementById('hint-' + key) ||
                field.getAttribute('aria-describedby')?.split(' ').includes('hint-' + key)) continue;
            explain(captionFor(field), key, field);
        }
    }

    popup.addEventListener('mouseenter', () => clearTimeout(timer));
    popup.addEventListener('mouseleave', leave);
    document.addEventListener('pointerdown', e => {
        if (anchor && !anchor.contains(e.target) && !popup.contains(e.target)) dismiss();
    }, true);
    document.addEventListener('focusin', e => {
        if (anchor && e.target !== anchor && !popup.contains(e.target)) dismiss();
    });
    document.addEventListener('keydown', e => {
        if (e.key === 'Tab' && !e.shiftKey && anchor && e.target === anchor) {
            e.preventDefault();
            link.focus({preventScroll: true});
        }
        if (e.key === 'Escape' && anchor) {
            if (popup.contains(document.activeElement)) anchor.focus({preventScroll: true});
            dismiss();
        }
    });
    window.addEventListener('scroll', e => {
        if (!anchor || popup.contains(e.target)) return;
        const pos = anchor.getBoundingClientRect();
        if (pos.top !== origin.top || pos.left !== origin.left) dismiss();
    }, true);
    window.addEventListener('resize', () => dismiss());
    document.querySelectorAll('th[data-help]').forEach(th => explain(th, th.dataset.help));
    attach(document);
    window.BitaxeHelp = {attach, dismiss};
})();
