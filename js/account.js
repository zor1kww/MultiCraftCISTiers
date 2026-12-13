// Кабинет игрока: вход через игровой чат, регион, Retired по китам, скин, ссылки.
// Подключать ПОСЛЕ config.js (нужен API_BASE_URL) и main.js. Снаружи доступен только Account.open().
//
// Вход без пароля:
//   1. игрок вводит ник -> POST /api/link/start -> {code, secret}
//   2. игрок пишет в игровой чат "\link КОД"
//   3. сайт опрашивает POST /api/link/status раз в 2 секунды, секрет знает только этот браузер
//   4. при подтверждении приходит токен сессии (30 дней), хранится в localStorage
// Все правила (регион, Retired, скин, ссылки) проверяет сервер (bot/accounts.py); этот файл только
// показывает кнопки и тексты. Весь чужой текст выводится через textContent, не через innerHTML.

(() => {
    'use strict';

    const TOKEN_KEY = 'mccis_account_token';
    const POLL_MS = 2000;
    const NORMAL_TIMEOUT_MS = 20000;
    const COLD_START_TIMEOUT_MS = 60000;        // бесплатный Render "просыпается" почти минуту
    const SLOW_HINT_MS = 8000;
    const TIER_ORDER = ['HT1', 'MT1', 'LT1', 'HT2', 'MT2', 'LT2', 'HT3', 'MT3', 'LT3', 'HT4', 'MT4', 'LT4', 'HT5', 'MT5', 'LT5'];
    const LINK_HOSTS = {
        youtube: ['youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'],
        telegram: ['t.me']
    };

    const state = {
        view: 'login',          // login | loading | waiting | cabinet | error
        token: readToken(),
        profile: null,
        pending: null,          // { code, secret, expiresAtMs, nick }
        message: '',            // подсказка/ошибка в нижней строке
        messageKind: '',        // '' | 'ok' | 'error'
        busy: false,
        slow: false
    };
    let overlay = null;
    let pollTimer = null;
    let tickTimer = null;
    let slowTimer = null;

    // ---------- хранилище токена ----------

    function readToken() {
        try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
    }
    function saveToken(value) {
        state.token = value || '';
        try {
            if (value) localStorage.setItem(TOKEN_KEY, value);
            else localStorage.removeItem(TOKEN_KEY);
        } catch (e) { /* приватный режим: работаем без сохранения */ }
    }

    // ---------- сеть ----------

    function apiBase() {
        return (typeof API_BASE_URL !== 'undefined') ? String(API_BASE_URL).replace(/\/+$/, '') : '';
    }

    async function api(method, path, body, options) {
        const opts = options || {};
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), opts.timeout || NORMAL_TIMEOUT_MS);
        try {
            const headers = {};
            if (body !== undefined) headers['Content-Type'] = 'text/plain';   // простой запрос: без предзапроса OPTIONS на вход (сервер читает JSON из текста)
            if (opts.auth && state.token) headers['Authorization'] = 'Bearer ' + state.token;
            const response = await fetch(apiBase() + path, {
                method,
                headers,
                body: body !== undefined ? JSON.stringify(body) : undefined,
                cache: 'no-store',
                signal: controller.signal
            });
            let data = null;
            try { data = await response.json(); } catch (e) { /* пустое тело */ }
            return { status: response.status, data: data || {} };
        } catch (e) {
            return { status: 0, data: { error: e && e.name === 'AbortError' ? 'timeout' : 'network' } };
        } finally {
            clearTimeout(timer);
        }
    }

    // ---------- тексты ошибок ----------

    function fmtDate(iso) {
        const d = new Date(iso);
        return isNaN(d.getTime()) ? '' : d.toLocaleDateString('ru-RU');
    }

    function errorText(r) {
        const code = r.data && r.data.error;
        if (r.status === 0) return code === 'timeout' ? 'Сервер долго не отвечает. Попробуйте ещё раз.' : 'Нет связи с сервером.';
        if (r.status === 429) return 'Слишком много запросов. Подождите минуту.';
        if (r.status >= 500) return 'Сервер занят. Попробуйте ещё раз через несколько секунд.';
        switch (code) {
            case 'invalid_nick': return 'Ник указан неверно: допустимы латинские буквы, цифры, _ и -.';
            case 'player_not_found': return 'Такого игрока нет в рейтинге. Нужен хотя бы один ранг.';
            case 'retire_already': return 'Этот кит уже в Retired.';
            case 'unretire_not_retired': return 'Этот кит уже не в Retired.';
            case 'retire_tier_too_high': return 'Retired доступен только с ранга HT3 и выше.';
            case 'retire_cooldown': return r.data.availableAt ? `Уйти в Retired снова можно с ${fmtDate(r.data.availableAt)}.` : 'Повторный уход в Retired пока недоступен.';
            case 'retire_no_rating': return 'По этому киту у вас нет ранга.';
            case 'retire_kit_invalid': return 'Неизвестный кит.';
            case 'invalid': {
                const fields = r.data.fields || {};
                const parts = Object.keys(fields).map(k => {
                    if (fields[k] === 'invalid_link') return k === 'youtube' ? 'ссылка на YouTube' : 'ссылка на Telegram';
                    if (fields[k] === 'invalid_skin') return 'скин';
                    if (fields[k] === 'invalid_region') return 'регион';
                    return k;
                });
                return parts.length ? `Не принято: ${parts.join(', ')}.` : 'Данные не приняты.';
            }
            default: return 'Не удалось выполнить действие.';
        }
    }

    // ---------- DOM-помощники ----------

    function el(tag, props, ...kids) {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(props || {})) {
            if (value === null || value === undefined || value === false) continue;
            if (key === 'class') node.className = value;
            else if (key === 'text') node.textContent = value;
            else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
            else node.setAttribute(key, value === true ? '' : String(value));
        }
        for (const kid of kids.flat()) {
            if (kid === null || kid === undefined || kid === false) continue;
            node.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
        }
        return node;
    }

    function setMessage(text, kind) {
        state.message = text || '';
        state.messageKind = kind || '';
        const box = overlay && overlay.querySelector('#accMsg');
        if (box) {
            box.textContent = state.message;
            box.className = 'acc-msg' + (state.messageKind ? ' acc-msg-' + state.messageKind : '');
        }
    }

    function messageBox() {
        return el('p', { id: 'accMsg', class: 'acc-msg' + (state.messageKind ? ' acc-msg-' + state.messageKind : ''), role: 'status', 'aria-live': 'polite', text: state.message });
    }

    // ---------- каркас окна ----------

    function ensureOverlay() {
        if (overlay) return overlay;
        overlay = el('div', { class: 'modal-overlay acc-overlay', id: 'accountModal', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'accTitle' },
            el('div', { class: 'modal-card acc-card' },
                el('div', { class: 'modal-header' },
                    el('div', { class: 'modal-title-box' },
                        el('h2', { id: 'accTitle', text: 'Аккаунт' })
                    ),
                    el('button', { class: 'close-modal-btn', type: 'button', 'aria-label': 'Закрыть', text: '✕', onclick: close })
                ),
                el('div', { class: 'modal-body acc-body', id: 'accBody' })
            )
        );
        overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
        document.body.appendChild(overlay);
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape' && overlay.classList.contains('active')) close();
        });
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden && state.view === 'waiting' && overlay.classList.contains('active')) schedulePoll(200);
        });
        return overlay;
    }

    function render() {
        if (!overlay) return;
        const body = overlay.querySelector('#accBody');
        body.replaceChildren();
        const builders = { login: viewLogin, loading: viewLoading, waiting: viewWaiting, cabinet: viewCabinet, error: viewError };
        body.append((builders[state.view] || viewLogin)());
        const focusTarget = body.querySelector('[data-autofocus]');
        if (focusTarget) focusTarget.focus();
    }

    // ---------- экраны ----------

    function viewLogin() {
        const input = el('input', {
            id: 'accNick', class: 'acc-input acc-input-big', type: 'text', maxlength: '40', autocomplete: 'off', autocapitalize: 'none',
            spellcheck: 'false', placeholder: 'Ник в игре', 'aria-label': 'Ник в игре', 'data-autofocus': true,
            value: state.pending ? state.pending.nick : ''
        });
        const go = () => startLogin(input.value);
        input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); go(); } });
        return el('div', { class: 'acc-login' },
            el('p', { class: 'acc-lead', text: 'Войдите через игровой чат, пароль не нужен.' }),
            input,
            el('button', { class: 'acc-btn acc-btn-primary acc-btn-block', type: 'button', disabled: state.busy, text: state.busy ? 'Подождите…' : 'Получить код', onclick: go }),
            messageBox()
        );
    }

    function viewLoading() {
        return el('div', { class: 'acc-login' },
            el('p', { class: 'acc-lead', text: state.slow ? 'Сервер просыпается, это может занять до минуты…' : 'Загрузка…' }),
            messageBox()
        );
    }

    function viewError() {
        return el('div', { class: 'acc-login' },
            el('p', { class: 'acc-lead', text: 'Не удалось загрузить аккаунт.' }),
            messageBox(),
            el('button', { class: 'acc-btn acc-btn-primary acc-btn-block', type: 'button', text: 'Повторить', onclick: loadProfile }),
            el('button', { class: 'acc-btn acc-btn-ghost acc-btn-block', type: 'button', text: 'Выйти', onclick: logout })
        );
    }

    function viewWaiting() {
        const p = state.pending;
        const command = '\\link ' + p.code;
        return el('div', { class: 'acc-login' },
            el('p', { class: 'acc-lead' }, 'Отправьте в игровой чат от ника ', el('b', { text: p.nick }), ':'),
            el('div', { class: 'acc-code-row' },
                el('code', { class: 'acc-code', id: 'accCode', text: command }),
                el('button', { class: 'acc-btn acc-btn-icon', type: 'button', 'aria-label': 'Копировать команду', title: 'Копировать', onclick: () => copyText(command) }, copyIcon())
            ),
            el('div', { class: 'acc-status' },
                el('span', { class: 'acc-dot', 'aria-hidden': 'true' }),
                el('span', { class: 'acc-status-text', text: 'Ждём подтверждения' }),
                el('span', { class: 'acc-timer', id: 'accTimer', text: remainingText() })
            ),
            messageBox(),
            el('button', { class: 'acc-btn acc-btn-ghost acc-btn-block', type: 'button', text: 'Отмена', onclick: cancelLogin })
        );
    }

    function copyIcon() {
        const ns = 'http://www.w3.org/2000/svg';
        const svg = document.createElementNS(ns, 'svg');
        svg.setAttribute('width', '18'); svg.setAttribute('height', '18'); svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('fill', 'none'); svg.setAttribute('aria-hidden', 'true');
        const rect = document.createElementNS(ns, 'rect');
        for (const [k, v] of Object.entries({ x: '9', y: '9', width: '11', height: '11', rx: '2', stroke: 'currentColor', 'stroke-width': '2' })) rect.setAttribute(k, v);
        const path = document.createElementNS(ns, 'path');
        path.setAttribute('d', 'M5 15V6a2 2 0 0 1 2-2h9'); path.setAttribute('stroke', 'currentColor');
        path.setAttribute('stroke-width', '2'); path.setAttribute('stroke-linecap', 'round');
        svg.append(rect, path);
        return svg;
    }

    function sortedKits(profile) {
        const index = tier => { const i = TIER_ORDER.indexOf(tier); return i < 0 ? 99 : i; };
        return profile.kits.slice().sort((a, b) => index(a.tier) - index(b.tier) || a.kit.localeCompare(b.kit));
    }

    function section(title, ...content) {
        return el('section', { class: 'acc-block' }, el('h3', { class: 'acc-h', text: title }), ...content);
    }

    function viewCabinet() {
        const p = state.profile;
        const view = el('div', { class: 'acc-cabinet' });

        // Профиль: аватар (скин или первая буква), ник, регион, выход
        const skinOk = typeof p.skin === 'string' && /^skin[1-9][0-9]{0,2}$/.test(p.skin);
        const avatar = skinOk
            ? el('img', { class: 'acc-avatar', src: 'assets/skins/' + p.skin + '.png', alt: '' })
            : el('div', { class: 'acc-avatar acc-avatar-letter', 'aria-hidden': 'true', text: (p.name || '?').charAt(0).toUpperCase() });
        view.append(el('div', { class: 'acc-profile' },
            avatar,
            el('div', { class: 'acc-profile-main' },
                el('div', { class: 'acc-name', text: p.name }),
                p.region && el('span', { class: 'player-meta-tag', text: p.region })
            ),
            el('button', { class: 'acc-btn acc-btn-small acc-btn-ghost', type: 'button', text: 'Выйти', onclick: logout })
        ));

        // Регион
        const chips = el('div', { class: 'acc-chips', role: 'group', 'aria-label': 'Регион' });
        for (const code of p.regions) {
            chips.append(el('button', {
                class: 'acc-chip', type: 'button', 'data-region': code, 'aria-pressed': String(code === p.region), disabled: state.busy,
                text: code, onclick: () => { if (code !== p.region) saveFields({ region: code }, 'Регион сохранён'); }
            }));
        }
        view.append(section('Регион', chips,
            !p.region && el('p', { class: 'acc-hint acc-hint-warn', text: 'Выберите регион, иначе вас не будет в рейтинге.' })));

        // Киты и Retired
        const list = el('div', { class: 'acc-kits' });
        const kits = sortedKits(p);
        if (!kits.length) list.append(el('p', { class: 'acc-hint', text: 'Рангов пока нет.' }));
        for (const k of kits) list.append(kitRow(k));
        view.append(section('Киты', list));

        // Скин и ссылки
        view.append(skinSection(p));
        view.append(linksSection(p));
        view.append(messageBox());
        return view;
    }

    function kitRow(k) {
        const icon = (typeof kitImages !== 'undefined' && kitImages && kitImages[k.kit])
            ? el('img', { class: 'acc-kit-icon', src: kitImages[k.kit], alt: '', onerror: e => { e.target.style.visibility = 'hidden'; } })
            : el('span', { class: 'acc-kit-icon' });
        let action = null;
        let note = null;
        if (k.canUnretire) {
            action = el('button', { class: 'acc-btn acc-btn-small', type: 'button', disabled: state.busy, text: 'Вернуться', 'aria-label': 'Выйти из Retired по киту ' + k.kit, onclick: () => toggleRetire(k, false) });
        } else if (k.canRetire) {
            action = el('button', { class: 'acc-btn acc-btn-small', type: 'button', disabled: state.busy, text: 'В Retired', 'aria-label': 'Уйти в Retired по киту ' + k.kit, onclick: () => toggleRetire(k, true) });
            if (k.autoRetireAt) note = 'Без теста уйдёт в Retired ' + fmtDate(k.autoRetireAt);
        } else if (k.retireAvailableAt) {
            note = 'В Retired можно с ' + fmtDate(k.retireAvailableAt);
        }
        return el('div', { class: 'acc-kit' + (k.retired ? ' acc-kit-retired' : '') },
            icon,
            el('div', { class: 'acc-kit-main' },
                el('div', { class: 'acc-kit-title' },
                    el('span', { class: 'acc-kit-name', text: k.kit }),
                    el('span', { class: 'player-meta-tag', text: k.tier }),
                    k.retired && el('span', { class: 'player-meta-tag acc-badge-retired', text: 'Retired' })
                ),
                note && el('div', { class: 'acc-kit-note', text: note })
            ),
            action
        );
    }

    function skinSection(p) {
        const grid = el('div', { class: 'acc-skins', role: 'group', 'aria-label': 'Скин' });
        grid.append(el('button', {
            class: 'acc-skin acc-skin-default', type: 'button', 'aria-pressed': String(!p.skin), disabled: state.busy,
            text: 'Стандарт', onclick: () => { if (p.skin) saveFields({ skin: '' }, 'Скин сброшен'); }
        }));
        for (let n = 1; n <= p.skinMax; n++) {
            const id = 'skin' + n;
            grid.append(el('button', {
                class: 'acc-skin', type: 'button', 'aria-label': 'Скин ' + n, 'aria-pressed': String(p.skin === id), disabled: state.busy,
                onclick: () => { if (p.skin !== id) saveFields({ skin: id }, 'Скин сохранён'); }
            }, el('img', { src: 'assets/skins/' + id + '.png', alt: '', loading: 'lazy', decoding: 'async', onerror: e => { e.target.replaceWith(document.createTextNode(String(n))); } })));
        }
        return section('Скин', grid);
    }

    function validLink(kind, value) {
        if (!value) return true;
        let url;
        try { url = new URL(value); } catch (e) { return false; }
        return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
            LINK_HOSTS[kind].includes(url.hostname.toLowerCase()) && url.pathname.length > 1;
    }

    function linkField(id, label, placeholder, value) {
        const input = el('input', { class: 'acc-field-input', id, type: 'url', maxlength: '200', placeholder, value: value || '', autocomplete: 'off', spellcheck: 'false', 'aria-label': label });
        return { input, row: el('label', { class: 'acc-field', for: id }, el('span', { class: 'acc-field-label', text: label }), input) };
    }

    function linksSection(p) {
        const yt = linkField('accYoutube', 'YouTube', 'https://youtube.com/@канал', p.youtube);
        const tg = linkField('accTelegram', 'Telegram', 'https://t.me/ник', p.telegram);
        const save = () => {
            const y = yt.input.value.trim();
            const t = tg.input.value.trim();
            if (!validLink('youtube', y)) return setMessage('YouTube: нужна ссылка https:// на youtube.com или youtu.be.', 'error');
            if (!validLink('telegram', t)) return setMessage('Telegram: нужна ссылка вида https://t.me/ник.', 'error');
            saveFields({ youtube: y, telegram: t }, 'Ссылки сохранены');
        };
        return section('Ссылки', yt.row, tg.row,
            el('button', { class: 'acc-btn acc-btn-primary acc-btn-block', type: 'button', disabled: state.busy, text: 'Сохранить ссылки', onclick: save }));
    }

    // ---------- действия ----------

    async function startLogin(rawNick) {
        const nick = String(rawNick || '').replace(/[\ufe0f\u269c]/g, '').trim();
        if (!nick) return setMessage('Введите ник.', 'error');
        if (state.busy) return;
        state.busy = true;
        state.pending = { nick, code: '', secret: '', expiresAtMs: 0 };
        setMessage('', '');
        render();
        startSlowHint();
        const r = await api('POST', '/api/link/start', { nick }, { timeout: COLD_START_TIMEOUT_MS });
        stopSlowHint();
        state.busy = false;
        if (r.status !== 200 || !r.data.code) {
            setMessage(errorText(r), 'error');
            render();
            return;
        }
        state.pending = { nick: r.data.player || nick, code: r.data.code, secret: r.data.secret, expiresAtMs: Date.parse(r.data.expiresAt) || (Date.now() + 600000) };
        setMessage('', '');
        state.view = 'waiting';
        render();
        startTick();
        schedulePoll(POLL_MS);
    }

    function schedulePoll(delay) {
        clearTimeout(pollTimer);
        pollTimer = setTimeout(pollOnce, delay);
    }

    async function pollOnce() {
        if (state.view !== 'waiting' || !state.pending || !overlay || !overlay.classList.contains('active')) return;
        const pending = state.pending;
        const r = await api('POST', '/api/link/status', { code: pending.code, secret: pending.secret });
        if (state.view !== 'waiting' || state.pending !== pending) return;      // пока ждали ответ, окно закрыли или отменили вход
        if (r.status === 429) return schedulePoll(8000);
        if (r.status === 0 || r.status >= 500) { setMessage(errorText(r) + ' Пробую снова…', 'error'); return schedulePoll(4000); }
        const status = r.data.status;
        if (status === 'pending') { setMessage('', ''); return schedulePoll(POLL_MS); }
        if (status === 'ok' && r.data.token) {
            saveToken(r.data.token);
            state.pending = null;
            stopTick();
            setMessage('', '');
            return loadProfile();
        }
        state.pending = null;
        stopTick();
        state.view = 'login';
        setMessage(status === 'expired' ? 'Код истёк. Получите новый.' : 'Код больше не действует. Получите новый.', 'error');
        render();
    }

    function cancelLogin() {
        clearTimeout(pollTimer);
        stopTick();
        state.pending = null;
        state.view = 'login';
        setMessage('', '');
        render();
    }

    async function loadProfile() {
        state.view = 'loading';
        setMessage('', '');
        render();
        startSlowHint();
        const r = await api('GET', '/api/me', undefined, { auth: true, timeout: COLD_START_TIMEOUT_MS });
        stopSlowHint();
        if (r.status === 200 && r.data && Array.isArray(r.data.kits)) {
            state.profile = r.data;
            state.view = 'cabinet';
            render();
            return;
        }
        if (r.status === 401) {
            saveToken('');
            state.profile = null;
            state.view = 'login';
            setMessage('Сессия закончилась. Войдите заново.', 'error');
            render();
            return;
        }
        state.view = 'error';
        setMessage(errorText(r), 'error');
        render();
    }

    // Общий путь для изменений: блокируем кнопки, показываем результат, при 401 возвращаем на вход.
    async function mutate(method, path, body, okText) {
        if (state.busy) return;
        state.busy = true;
        setMessage('', '');
        render();
        const r = await api(method, path, body, { auth: true });
        state.busy = false;
        if (r.status === 200 && r.data && Array.isArray(r.data.kits)) {
            state.profile = r.data;
            setMessage(okText, 'ok');
        } else if (r.status === 401) {
            saveToken('');
            state.profile = null;
            state.view = 'login';
            setMessage('Сессия закончилась. Войдите заново.', 'error');
        } else {
            setMessage(errorText(r), 'error');
        }
        render();
    }

    function saveFields(fields, okText) {
        return mutate('PATCH', '/api/me', fields, okText);
    }

    function toggleRetire(k, retire) {
        const ask = retire
            ? `Уйти в Retired по киту ${k.kit}? Вернуться в Retired по желанию после выхода можно будет только через 30 дней.`
            : `Выйти из Retired по киту ${k.kit}? Снова уйти по желанию можно будет через 30 дней.`;
        if (!window.confirm(ask)) return;
        mutate('POST', '/api/me/retire', { kit: k.kit, retire }, retire ? `${k.kit}: вы в Retired` : `${k.kit}: вы вышли из Retired`);
    }

    async function logout() {
        const hadToken = !!state.token;
        const token = state.token;
        saveToken('');
        state.profile = null;
        state.view = 'login';
        setMessage('', '');
        render();
        if (hadToken) {
            try {
                await fetch(apiBase() + '/api/me/logout', { method: 'POST', headers: { Authorization: 'Bearer ' + token }, cache: 'no-store' });
            } catch (e) { /* токен всё равно удалён на этом устройстве */ }
        }
    }

    // ---------- вспомогательное ----------

    function remainingText() {
        const left = Math.max(0, Math.round(((state.pending ? state.pending.expiresAtMs : 0) - Date.now()) / 1000));
        return Math.floor(left / 60) + ':' + String(left % 60).padStart(2, '0');
    }

    function startTick() {
        stopTick();
        tickTimer = setInterval(() => {
            const node = overlay && overlay.querySelector('#accTimer');
            if (node) node.textContent = remainingText();
        }, 1000);
    }
    function stopTick() { clearInterval(tickTimer); tickTimer = null; }

    function startSlowHint() {
        stopSlowHint();
        state.slow = false;
        slowTimer = setTimeout(() => { state.slow = true; if (state.view === 'loading') render(); else setMessage('Сервер просыпается, это может занять до минуты…', ''); }, SLOW_HINT_MS);
    }
    function stopSlowHint() { clearTimeout(slowTimer); slowTimer = null; state.slow = false; }

    async function copyText(text) {
        try {
            await navigator.clipboard.writeText(text);
            setMessage('Скопировано.', 'ok');
        } catch (e) {
            const code = overlay && overlay.querySelector('#accCode');
            if (code && window.getSelection) {
                const range = document.createRange();
                range.selectNodeContents(code);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
            }
            setMessage('Выделено, нажмите «Копировать» в меню телефона или Ctrl+C.', '');
        }
    }

    // ---------- открытие и закрытие ----------

    function open() {
        ensureOverlay();
        const sidebar = document.getElementById('sidebar');      // выезжающее меню не должно оставаться поверх окна
        if (sidebar) sidebar.classList.remove('active');
        overlay.classList.add('active');
        if (state.view === 'waiting') {
            if (state.pending && state.pending.expiresAtMs > Date.now()) {
                render();
                startTick();
                return schedulePoll(200);
            }
            state.pending = null;
            state.view = 'login';
            setMessage('Код истёк. Получите новый.', 'error');
        }
        if (state.token && (!state.profile || state.view === 'login' || state.view === 'error')) {
            if (state.view !== 'cabinet') return loadProfile();
        }
        if (!state.token && state.view !== 'login') state.view = 'login';
        render();
    }

    function close() {
        clearTimeout(pollTimer);
        stopTick();
        stopSlowHint();
        if (overlay) overlay.classList.remove('active');
    }

    window.Account = { open, close };
})();
