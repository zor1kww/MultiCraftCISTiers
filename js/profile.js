// Окно профиля игрока: скин, ник, звания, место и очки, ранги по китам и мини-играм, ссылки,
// копирование ссылки на профиль, история тиров. Подключать после classic.js и main.js.
//
// Окно только рисует готовое: всё, что считает рейтинг, приходит в объекте view
// (classic.js: buildProfileView, main.js: getGameProfileGroups):
//   { name, region, skin, skinCustom, avgTier, avgColor, avgRetired,
//     stats: [{label, value}], links: {youtube, telegram}, historyHTML,
//     groups: [{ id, title, total, rows: [{ kit, tier, retired, icon, color, note }] }] }
// Снаружи доступны Profile.show(view), Profile.close() и Profile.linkFor(name).

(() => {
    'use strict';

    // ---------- звания ----------
    // Ключ - ник в нижнем регистре. Чтобы выдать звание, добавьте ник в нужный список.
    const OWNERS = ['zor1kkqwix', '-999-', 'amore'];

    function titlesFor(name) {
        const key = String(name || '').toLowerCase();
        if (OWNERS.includes(key)) return ['owner'];
        if (typeof isTester === 'function' && isTester(name)) return ['tester'];
        return [];
    }

    // ---------- безопасные ссылки (повторная проверка на стороне сайта) ----------
    const LINK_HOSTS = {
        youtube: ['youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'],
        telegram: ['t.me']
    };
    function safeLink(kind, value) {
        if (typeof value !== 'string' || value.length > 200 || !LINK_HOSTS[kind]) return null;
        let url;
        try { url = new URL(value); } catch (e) { return null; }
        if (url.protocol !== 'https:' || url.username || url.password || url.port) return null;
        return LINK_HOSTS[kind].includes(url.hostname.toLowerCase()) ? url.href : null;
    }

    // ---------- иконки (константы, не пользовательский ввод) ----------
    const ICONS = {
        crown: '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 8l4.5 4L12 5l4.5 7L21 8l-2 11H5L3 8z"/></svg>',
        tester: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6l7-3z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>',
        youtube: '<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M21.6 7.2a2.5 2.5 0 0 0-1.8-1.8C18.2 5 12 5 12 5s-6.2 0-7.8.4A2.5 2.5 0 0 0 2.4 7.2C2 8.8 2 12 2 12s0 3.2.4 4.8a2.5 2.5 0 0 0 1.8 1.8C5.8 19 12 19 12 19s6.2 0 7.8-.4a2.5 2.5 0 0 0 1.8-1.8c.4-1.6.4-4.8.4-4.8s0-3.2-.4-4.8zM10 15V9l5.2 3L10 15z"/></svg>',
        telegram: '<svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M21.6 3.4 2.8 10.6c-1.3.5-1.3 1.3-.2 1.6l4.8 1.5 1.8 5.6c.2.6.1.8.7.8.5 0 .7-.2 1-.5l2.3-2.3 4.8 3.5c.9.5 1.5.2 1.7-.9l3.1-14.6c.3-1.3-.5-1.9-1.2-1.5zM9 13.2l8.4-5.3c.4-.2.8-.1.5.2l-7 6.3-.3 3-1.6-4.2z"/></svg>',
        link: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>',
        history: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7M3 4v5h5M12 7v5l3 2" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    };

    const TITLE_LABELS = { owner: 'Владелец', tester: 'Тестер' };

    let overlay = null;
    let lastFocus = null;
    let copyTimer = null;

    // ---------- DOM ----------
    function el(tag, props, ...kids) {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(props || {})) {
            if (value === null || value === undefined || value === false) continue;
            if (key === 'class') node.className = value;
            else if (key === 'text') node.textContent = value;
            else if (key === 'html') node.innerHTML = value;          // только константы из ICONS
            else if (key === 'style') node.setAttribute('style', value);
            else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
            else node.setAttribute(key, value === true ? '' : String(value));
        }
        for (const kid of kids.flat()) {
            if (kid === null || kid === undefined || kid === false) continue;
            node.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
        }
        return node;
    }

    function tint(color, alphaHex) {
        return /^#[0-9a-f]{6}$/i.test(color || '') ? color + alphaHex : '';
    }

    function linkFor(name) {
        return location.origin + location.pathname + '#player/' + encodeURIComponent(name);
    }

    function ensureOverlay() {
        if (overlay) return overlay;
        overlay = el('div', { class: 'modal-overlay prf-overlay', id: 'profileView', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'prfName' },
            el('div', { class: 'modal-card prf-card', id: 'prfCard' }));
        overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
        document.body.appendChild(overlay);
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape' && overlay.classList.contains('active')) close();
        });
        return overlay;
    }

    // ---------- блоки ----------
    function titleChip(kind) {
        return el('span', { class: 'prf-title prf-title-' + kind },
            el('span', { class: 'prf-title-icon', html: kind === 'owner' ? ICONS.crown : ICONS.tester }),
            TITLE_LABELS[kind]);
    }

    function hero(view) {
        const skin = el('div', { class: 'prf-skin' },
            el('img', { src: view.skin || '', alt: '', decoding: 'async', 'data-skin': view.skinCustom ? 'custom' : 'default' }));
        const titles = titlesFor(view.name).map(titleChip);
        const tags = [];
        if (view.avgTier && view.avgTier !== 'Unranked') {
            const style = view.avgColor ? `color:${view.avgColor};border-color:${view.avgColor}55;background:${view.avgColor}14;` : '';
            const tag = el('span', { class: 'player-meta-tag prf-avg', style });
            // Красная R только у общего среднего ранга; у отдельных китов R того же цвета, что и ранг
            if (view.avgRetired) tag.append(el('span', { class: 'prf-r', text: 'R' }));
            tag.append(view.avgTier);
            tags.push(tag);
        }
        if (view.region) tags.push(el('span', { class: 'player-meta-tag', text: view.region }));
        return el('header', { class: 'prf-hero' },
            skin,
            el('div', { class: 'prf-id' },
                el('h2', { class: 'prf-name', id: 'prfName', text: view.name }),
                titles.length ? el('div', { class: 'prf-titles' }, titles) : null,
                tags.length ? el('div', { class: 'prf-tags' }, tags) : null));
    }

    function stats(view) {
        if (!view.stats || !view.stats.length) return null;
        return el('div', { class: 'prf-stats' }, view.stats.map(s =>
            el('div', { class: 'prf-stat' },
                el('div', { class: 'prf-stat-value', text: s.value }),
                el('div', { class: 'prf-stat-label', text: s.label }))));
    }

    function tile(row) {
        const ranked = row.tier && row.tier !== 'Unranked';
        const style = ranked && row.color ? `--tc:${row.color};--tb:${tint(row.color, '1f')};--tl:${tint(row.color, '55')};` : '';
        const label = row.kit + ': ' + (ranked ? row.tier + (row.retired ? ' (Retired)' : '') + (row.note ? ', ' + row.note : '') : 'нет ранга');
        const tierText = ranked ? (row.retired ? 'R' + row.tier : row.tier) : '—';
        return el('div', { class: 'prf-tile' + (ranked ? '' : ' prf-tile-empty') + (row.retired ? ' prf-tile-retired' : ''), style, title: label, 'aria-label': label, role: 'img' },
            row.icon ? el('img', { class: 'prf-tile-icon', src: row.icon, alt: '', loading: 'lazy', onerror: e => { e.target.style.visibility = 'hidden'; } }) : el('span', { class: 'prf-tile-icon' }),
            el('span', { class: 'prf-tile-tier', text: tierText }),
            el('span', { class: 'prf-tile-kit', text: row.kit }));
    }

    function groupTitle(g) {
        // "MAIN" и "SUB" - цветом акцента, "TIERS" - белым; мини-игры - обычным заголовком
        if (g.id === 'main' || g.id === 'sub') {
            const head = g.id === 'main' ? 'MAIN' : 'SUB';
            return el('h3', { class: 'prf-group-title' },
                el('span', { class: 'prf-group-accent', text: head }),
                el('span', { class: 'prf-group-white', text: 'TIERS' }));
        }
        return el('h3', { class: 'prf-group-title', text: g.title });
    }

    function group(g) {
        return el('section', { class: 'prf-group', 'data-group': g.id },
            el('div', { class: 'prf-group-head' },
                groupTitle(g),
                el('span', { class: 'prf-group-total', text: g.total || '' })),
            el('div', { class: 'prf-grid' }, g.rows.map(tile)));
    }

    function actions(view) {
        const bar = el('div', { class: 'prf-actions' });
        const youtube = safeLink('youtube', view.links && view.links.youtube);
        const telegram = safeLink('telegram', view.links && view.links.telegram);
        if (youtube) bar.append(el('a', { class: 'prf-btn prf-btn-icon prf-btn-youtube', href: youtube, target: '_blank', rel: 'noopener nofollow', 'aria-label': 'YouTube игрока', title: 'YouTube', html: ICONS.youtube }));
        if (telegram) bar.append(el('a', { class: 'prf-btn prf-btn-icon prf-btn-telegram', href: telegram, target: '_blank', rel: 'noopener nofollow', 'aria-label': 'Telegram игрока', title: 'Telegram', html: ICONS.telegram }));

        const copy = el('button', { class: 'prf-btn', type: 'button', id: 'prfCopy' },
            el('span', { class: 'prf-btn-ico', html: ICONS.link }), el('span', { class: 'prf-btn-text', text: 'Ссылка' }));
        copy.addEventListener('click', () => copyLink(view.name, copy));
        bar.append(copy);

        if (view.historyHTML) {
            const panel = el('div', { class: 'prf-history', id: 'prfHistory', hidden: true });
            panel.innerHTML = view.historyHTML;            // строки дуэлей получают отступы из prf-history (CSS)            // собран classic.js (renderDuelsList), значения там экранируются
            const toggle = el('button', { class: 'prf-btn prf-btn-wide', type: 'button', 'aria-expanded': 'false', 'aria-controls': 'prfHistory' },
                el('span', { class: 'prf-btn-ico', html: ICONS.history }), el('span', { class: 'prf-btn-text', text: 'История тиров' }));
            toggle.addEventListener('click', () => {
                const open = panel.hidden;
                panel.hidden = !open;
                toggle.setAttribute('aria-expanded', String(open));
                toggle.classList.toggle('active', open);
                if (open) panel.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
            });
            bar.append(toggle);
            return [bar, panel];
        }
        return [bar];
    }

    async function copyLink(name, button) {
        const url = linkFor(name);
        let ok = false;
        try { await navigator.clipboard.writeText(url); ok = true; } catch (e) {
            try {
                const area = el('textarea', { 'aria-hidden': 'true', style: 'position:fixed;opacity:0;top:0;left:0;' });
                area.value = url;
                document.body.appendChild(area);
                area.select();
                ok = document.execCommand('copy');
                area.remove();
            } catch (e2) { ok = false; }
        }
        const text = button.querySelector('.prf-btn-text');
        text.textContent = ok ? 'Скопировано' : 'Не получилось';
        button.classList.toggle('prf-btn-ok', ok);
        clearTimeout(copyTimer);
        copyTimer = setTimeout(() => { text.textContent = 'Ссылка'; button.classList.remove('prf-btn-ok'); }, 1800);
    }

    // ---------- показ ----------
    function show(view) {
        if (!view || !view.name) return;
        ensureOverlay();
        const card = overlay.querySelector('#prfCard');
        card.replaceChildren(
            el('button', { class: 'close-modal-btn prf-close', type: 'button', 'aria-label': 'Закрыть', text: '✕', onclick: close }),
            hero(view),
            stats(view),
            ...(view.groups || []).filter(g => g.rows && g.rows.length).map(group),
            ...actions(view));
        lastFocus = document.activeElement;
        overlay.classList.add('active');
        card.scrollTop = 0;
        card.setAttribute('tabindex', '-1');          // фокус на окне (читалки экрана), а не на крестике: без лишней рамки
        card.focus({ preventScroll: true });
    }

    function close() {
        if (!overlay) return;
        overlay.classList.remove('active');
        if (lastFocus && typeof lastFocus.focus === 'function') { try { lastFocus.focus({ preventScroll: true }); } catch (e) { /* элемент мог исчезнуть */ } }
        lastFocus = null;
    }

    window.Profile = { show, close, linkFor, titlesFor };
})();
