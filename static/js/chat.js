/* Логика страницы чата: живые обновления, выбор модели, генерация, настройки.
   Данные о чате приходят из window.CHAT (задаётся в шаблоне). */

(function () {
    'use strict';

    const C = window.CHAT;
    const $ = function (id) { return document.getElementById(id); };

    let models = [];
    let modelFilter = '';
    let budgetStatus = null;
    let generating = false;
    let autoStatusVersion = 0;

    /* ==================== Прокрутка ==================== */

    function scrollToBottom(smooth) {
        const box = $('chat-scroll');
        if (!box) return;
        // 'auto' унаследовал бы scroll-behavior: smooth из CSS - при открытии страницы чат
        // должен стоять внизу сразу, без прокрутки на глазах.
        box.scrollTo({ top: box.scrollHeight, behavior: smooth ? 'smooth' : 'instant' });
    }

    function isNearBottom() {
        const box = $('chat-scroll');
        if (!box) return true;
        return box.scrollHeight - box.scrollTop - box.clientHeight < 150;
    }

    /* ==================== Медиа ==================== */

    async function loadMediaNode(node) {
        if (!node.isConnected || node.dataset.done) return;
        node.dataset.done = '1';
        try {
            const response = await fetch(C.urls.media + node.dataset.messageId);
            const data = await response.json();
            if (data.status === 'success' && data.loading) {
                // Одна задача скачивания уже работает в Telethon; проверяем кэш позже.
                setTimeout(function () {
                    delete node.dataset.done;
                    if (node.isConnected && !pagePaused && !document.hidden) loadMediaNode(node);
                }, 3000);
                return;
            }
            if (data.status !== 'success' || !data.parts) throw new Error(data.message || 'нет данных');
            renderMedia(node, data.parts);
        } catch (err) {
            node.textContent = 'Не удалось загрузить вложение';
            node.style.fontSize = '.75rem';
            node.style.color = 'var(--text-dim)';
        }
    }

    /* Несколько независимых файлов не блокируют друг друга; Telegram-очередь ограничена сервером. */
    async function loadMedia() {
        const placeholders = Array.from(document.querySelectorAll('.media-placeholder:not([data-done])'));
        let next = 0;
        const workers = Array.from({ length: Math.min(4, placeholders.length) }, async function () {
            while (next < placeholders.length) {
                await loadMediaNode(placeholders[next++]);
            }
        });
        await Promise.all(workers);
    }

    function renderMedia(node, parts) {
        node.innerHTML = '';
        node.classList.remove('media-placeholder');
        parts.forEach(function (part) {
            let el = null;
            if (part.image_base64) {
                el = document.createElement('img');
                el.src = 'data:' + part.mime_type + ';base64,' + part.image_base64;
                el.loading = 'lazy';
                el.alt = 'изображение';
            } else if (part.video_base64) {
                el = document.createElement('video');
                el.controls = true; el.loop = true; el.muted = true; el.playsInline = true;
                el.src = 'data:' + part.mime_type + ';base64,' + part.video_base64;
            } else if (part.audio_base64) {
                el = document.createElement('audio');
                el.controls = true;
                el.src = 'data:' + part.mime_type + ';base64,' + part.audio_base64;
            } else if (part.file_base64) {
                el = document.createElement('a');
                el.className = 'pdf-attachment';
                el.target = '_blank';
                el.rel = 'noopener';
                el.href = 'data:' + part.mime_type + ';base64,' + part.file_base64;
                el.textContent = '📄 Открыть PDF';
            } else if (part.text) {
                el = document.createElement('pre');
                el.textContent = part.text;
            }
            if (el) node.appendChild(el);
        });
    }

    /* ==================== История ==================== */

    let reloadTimer = null;
    let historyLoading = false, historyPending = false, pendingForce = false, lastHistoryHTML = null;
    let historyPoll = null, pagePaused = false;

    async function reloadHistory(options) {
        options = options || {};
        if (pagePaused || (document.hidden && !options.force)) return;
        if (historyLoading) {
            historyPending = true; pendingForce = pendingForce || !!options.force; return;
        }
        historyLoading = true;
        const limit = $('limit-input').value;
        const stick = options.force || isNearBottom();
        try {
            const result = await fetch(C.urls.history + '?limit=' + encodeURIComponent(limit), {
                cache: 'no-store', signal: AbortSignal.timeout(65000)
            });
            const data = await result.json();
            if (!result.ok || data.status === 'error') throw new Error(data.message || 'Ошибка обновления истории');
            if (!data || !data.html || pagePaused) return;
            if (lastHistoryHTML === data.html) {
                if (options.force) scrollToBottom(true);
                return;
            }
            lastHistoryHTML = data.html;
            const scroll = $('chat-scroll');
            const old = $('messages');
            // HTML от Jinja с автоэкранированием. Не заменяем неизменившуюся историю:
            // иначе каждые пять секунд сбрасывались бы изображения и проигрывание медиа.
            if (old) old.outerHTML = data.html;
            else scroll.insertAdjacentHTML('beforeend', data.html);
            loadMedia();
            if (stick) scrollToBottom(true);
        } catch (err) {
            if (options.force) App.toast(err.message || 'Не удалось обновить историю.', 'error');
            else console.warn('История временно недоступна:', err);
        } finally {
            historyLoading = false;
            if (historyPending) {
                const force = pendingForce; historyPending = false; pendingForce = false;
                clearTimeout(reloadTimer);
                reloadTimer = setTimeout(function () { reloadHistory({ force: force }); }, 700);
            }
        }
    }

    /* Несколько сообщений подряд не должны вызывать несколько перезагрузок. */
    function scheduleReload() {
        if (document.hidden || pagePaused) return;
        clearTimeout(reloadTimer);
        reloadTimer = setTimeout(function () { reloadHistory(); }, 700);
    }

    /* ==================== Живые обновления (SSE) ==================== */

    let source = null;
    let retryDelay = 1000;
    let reconnectTimer = null;

    function setConnection(online) {
        const badge = $('connection-badge');
        const text = $('connection-text');
        if (!badge) return;
        badge.className = 'conn ' + (online ? 'ok' : 'err');
        text.textContent = online ? 'на связи' : 'нет связи';
    }

    function connect() {
        if (pagePaused) return;
        clearTimeout(reconnectTimer);
        if (source) source.close();
        source = new EventSource(C.urls.events);
        const stream = source;

        source.onopen = function () {
            if (source !== stream || pagePaused) return;
            setConnection(true);
            retryDelay = 1000;
        };

        source.onerror = function () {
            if (source !== stream || pagePaused) return;
            setConnection(false);
            source.close();
            // Переподключаемся с нарастающей паузой, максимум раз в 15 секунд.
            reconnectTimer = setTimeout(connect, retryDelay);
            retryDelay = Math.min(retryDelay * 2, 15000);
        };

        source.onmessage = function (event) {
            if (source !== stream || pagePaused) return;
            let payload;
            try { payload = JSON.parse(event.data); } catch (e) { return; }
            handleEvent(payload.type, payload.data || {});
        };
    }

    function handleEvent(type, data) {
        if (type === 'connected') {
            setConnection(true);
            scheduleReload();
            AutoActivity.refresh();
            try { Calls.refresh(); } catch (e) {}
            Schedule.load();
            // Восстановление статуса после пропущенных событий при потере связи.
            const version = autoStatusVersion;
            App.get(C.urls.autoStatus).then(function (state) {
                if (state && version === autoStatusVersion) setAutoStatus(state.auto_mode_status);
            });
            return;
        }
        if (type === 'auto_activity') {
            AutoActivity.receive(data);
            return;
        }
        if (type === 'scheduled') {
            Schedule.receive(data);
            return;
        }
        if (type === 'whisper') {
            Schedule.receiveWhisper(data);
            return;
        }
        if (type === 'cluster_active_chat') {
            const root = Number(data.root_chat_id);
            const active = Number(data.active_chat_id);
            const followedRoot = Number(new URLSearchParams(window.location.search).get('cluster_root'));
            if ((Number(C.id) === root || followedRoot === root) && Number(C.id) !== active) {
                const target = new URL(C.urls.chatPageTemplate.replace('987654321', String(active)), window.location.origin);
                target.searchParams.set('cluster_root', String(root));
                window.location.assign(target.toString());
            }
            return;
        }
        if (type === 'new_message' || type === 'history_changed') {
            scheduleReload();
            return;
        }
        if (type === 'auto_mode') {
            setAutoStatus(data.status);
            return;
        }
        if (type === 'keys') {
            KeyManager.applyStatus(data);
            return;
        }
        if (type === 'scattered_mode') {
            Scattered.applyStatus(data);
            return;
        }
        if (type === 'character_memory') {
            receiveMemory(data);
            return;
        }
        if (type === 'stickers') {
            // Модель отказалась из-за стикеров-картинок: они ушли в карантин, история
            // теперь показывает их текстом - как и получит модель.
            const n = (data.quarantined || []).length;
            if (n) App.toast('Модель ответила отказом. В карантин ушло стикеров: ' + n + '. Повторяю без картинок.', 'warning');
            scheduleReload();
            loadQuarantine();
            return;
        }
        if (type === 'sticker_describe') {
            StickerDescriber.receiveProgress(data);
            return;
        }
        if (type === 'generation') {
            if (data.state === 'done') scheduleReload();
            const busy = data.state === 'started' || data.state === 'sending';
            $('typing-row').classList.toggle('on', busy);
            if (busy) scrollToBottom(true);
            if (data.state === 'error' && data.source === 'auto') {
                App.toast('Авто-режим: ' + (data.message || 'ошибка генерации'), 'error');
            }
        }
        if (type === 'call') {
            Calls.applyState(data);
            return;
        }
    }

    /* ==================== Авто-режим ==================== */

    const AUTO_LABELS = {
        active:   { badge: 'ok',   text: 'авто-режим включён', button: 'Остановить' },
        stopping: { badge: 'warn', text: 'останавливается…',   button: 'Останавливается' },
        inactive: { badge: '',     text: 'авто-режим выключен', button: 'Включить авто' }
    };

    function setAutoStatus(status) {
        autoStatusVersion++;
        status = AUTO_LABELS[status] ? status : 'inactive';
        C.autoStatus = status;
        const info = AUTO_LABELS[status];

        const badge = $('auto-badge');
        badge.className = 'conn ' + info.badge;
        badge.innerHTML = '<span class="dot"></span>' + info.text;
        badge.dataset.status = status;

        const button = $('auto-toggle');
        button.textContent = info.button;
        button.disabled = status === 'stopping';
        button.classList.toggle('btn-danger', status === 'active');
        AutoActivity.setStatus(status);
        if (status === 'inactive' && !generating) $('typing-row').classList.remove('on');
    }

    async function toggleAuto() {
        if (C.autoStatus === 'active') {
            const data = await App.post(C.urls.stopAuto, {});
            if (data) {
                setAutoStatus(data.auto_mode_status || 'inactive');
                if (data.scattered) Scattered.applyStatus(data.scattered);
            }
            return;
        }
        if (!C.hasCharacter) {
            App.toast('Сначала выберите персонажа.', 'warning');
            return;
        }
        const data = await App.post(C.urls.startAuto, {});
        if (data) {
            setAutoStatus(data.auto_mode_status || 'active');
            if (data.scattered) Scattered.applyStatus(data.scattered);
        }
    }

    /* ==================== Разрозненный режим ==================== */
    // Когда режим включён на этом чате в настройках, страница подменяет обычный
    // список сообщений на «панель наблюдения»: те чаты, с кем сейчас переписка.
    const Scattered = (function () {
        const view = { el: null, empty: null, grid: null };
        let statusData = (C.scattered && C.scattered.config) ? C.scattered : { state: 'inactive', config: { enabled: false }, active: [], waiting: [] };
        let pollTimer = null;
        let refreshing = false;

        function config() { return statusData.config || {}; }

        function running() { return statusData.state === 'active' || statusData.state === 'stopping'; }

        function overlayOn() { return !!config().enabled; }

        function applyView() {
            if (!view.el) { view.el = $('scattered-view'); view.empty = $('scattered-view-empty'); view.grid = $('scattered-view-grid'); }
            const scroll = $('chat-scroll');
            if (!overlayOn()) {
                view.el.hidden = true; scroll.hidden = false; view.grid.replaceChildren();
                return;
            }
            scroll.hidden = true; view.el.hidden = false;
            const active = statusData.active || [];
            if (!running() || !active.length) {
                view.empty.hidden = false; view.grid.hidden = true; view.grid.replaceChildren();
                return;
            }
            view.empty.hidden = true; view.grid.hidden = false;
            view.grid.dataset.count = String(Math.min(active.length, 4));
        }

        function renderChats(chats) {
            if (!view.grid) return;
            const existing = new Map();
            view.grid.querySelectorAll('.scattered-panel').forEach(function (panel) {
                existing.set(panel.dataset.chatId, panel);
            });
            const wanted = new Set();
            chats.forEach(function (chat) {
                const key = String(chat.id);
                wanted.add(key);
                let panel = existing.get(key);
                if (!panel) {
                    panel = document.createElement('article');
                    panel.className = 'scattered-panel';
                    panel.dataset.chatId = key;
                    const head = document.createElement('header');
                    head.className = 'scattered-panel-head';
                    const link = document.createElement('a');
                    link.className = 'scattered-panel-name';
                    link.href = C.urls.chatPageTemplate.replace('987654321', key);
                    link.textContent = chat.name;
                    head.appendChild(link);
                    const idBadge = document.createElement('span');
                    idBadge.className = 'scattered-panel-id';
                    idBadge.textContent = '#' + key;
                    head.appendChild(idBadge);
                    panel.appendChild(head);
                    const body = document.createElement('div');
                    body.className = 'scattered-panel-scroll';
                    panel.appendChild(body);
                    view.grid.appendChild(panel);
                }
                const body = panel.querySelector('.scattered-panel-scroll');
                if (chat.error) {
                    body.textContent = 'Не удалось загрузить: ' + chat.error;
                } else if (body.dataset.html !== chat.html) {
                    body.dataset.html = chat.html;
                    body.innerHTML = chat.html;
                    body.scrollTop = body.scrollHeight;
                }
            });
            existing.forEach(function (panel, key) {
                if (!wanted.has(key)) panel.remove();
            });
        }

        async function refresh() {
            if (!overlayOn() || refreshing) return;
            refreshing = true;
            try {
                const data = await App.get(C.urls.scatteredActive);
                if (data && data.chats) renderChats(data.chats);
            } finally { refreshing = false; }
        }

        function schedulePolling() {
            clearInterval(pollTimer);
            if (overlayOn() && running()) {
                pollTimer = setInterval(refresh, 5000);
            }
        }

        function applyStatus(data) {
            if (!data) return;
            statusData = Object.assign({}, statusData, data);
            applyView(); schedulePolling();
            if (overlayOn()) refresh();
            const badge = $('auto-badge');
            const button = $('auto-toggle');
            const chatState = statusData.state;
            if (overlayOn() && chatState) {
                if (chatState === 'active') {
                    setAutoStatus('active');
                    if (statusData.chats) {
                        badge.innerHTML = '';
                        const dot = document.createElement('span'); dot.className = 'dot';
                        badge.appendChild(dot);
                        badge.appendChild(document.createTextNode('разрозненный: ' + statusData.chats + ' чат.'));
                    }
                    button.textContent = 'Остановить разрозненный';
                } else if (chatState === 'stopping') {
                    setAutoStatus('stopping');
                    button.textContent = 'Останавливается';
                } else {
                    setAutoStatus('inactive');
                    button.textContent = 'Включить разрозненный';
                }
            }
        }

        function initModalSync() {
            const scattered = $('scattered_chatting_enabled');
            const cluster = $('cluster_chatting_enabled');
            if (!scattered) return;
            scattered.addEventListener('change', function () {
                if (scattered.checked && cluster && cluster.checked) cluster.checked = false;
            });
            if (cluster) cluster.addEventListener('change', function () {
                if (cluster.checked && scattered.checked) scattered.checked = false;
            });
        }

        return { applyStatus: applyStatus, refresh: refresh, initModalSync: initModalSync,
                 running: running, overlayOn: overlayOn, config: config, status: function () { return statusData; } };
    })();

    /* ==================== Выбор модели ==================== */

    let retiredModels = {};
    let savedModel = '';
    let providerDefaults = {};
    let currentProvider = 'gemini';

    /* Зеркало providers.provider_for_model: провайдер выводится из имени модели. */
    const OPENAI_PREFIXES = ['gpt-', 'o1', 'o3', 'o4', 'o5', 'chatgpt-'];
    function providerFor(id) {
        const name = (id || '').trim().toLowerCase();
        return OPENAI_PREFIXES.some(function (p) { return name.startsWith(p); }) ? 'openai' : 'gemini';
    }

    function setProvider(provider, opts) {
        opts = opts || {};
        currentProvider = provider;
        document.querySelectorAll('#provider-seg button').forEach(function (b) {
            b.classList.toggle('active', b.dataset.provider === provider);
        });
        KeyManager.setBadgeProvider(provider);
        renderBudget();
        if (!opts.silent) {
            const input = $('model-input');
            if (providerFor(input.value) !== provider) {
                input.value = providerDefaults[provider] || '';
                persistModel();
            }
            updatePriceHint();
            renderModelList('');
        }
    }

    function priceLabel(id) {
        const found = models.find(function (m) { return m.id === id; });
        return found ? found.price : 'нет в каталоге цен - цена неизвестна';
    }

    function blockedInfo(id) {
        const model = models.find(function (item) { return item.id === id; });
        if (model && model.free_tier === false) return null;
        const shared = GeminiLimits.quotaInfo(id);
        if (shared.tracked) return shared.blocked;
        return KeyManager.blockedModels()[id] || null;
    }

    function renderBudget() {
        const box = $('openai-budget');
        if (!box) return;
        box.hidden = currentProvider !== 'openai';
        if (box.hidden) return;
        if (!budgetStatus) {
            box.textContent = 'Остаток бесплатных токенов OpenAI: загружаю…';
            return;
        }
        if (!budgetStatus.available) {
            box.textContent = 'Остаток неизвестен: библиотека openai_budget не установлена.';
            return;
        }
        const groups = budgetStatus.groups || {};
        const fmt = function (value) { return Math.max(0, Number(value) || 0).toLocaleString('ru-RU'); };
        const large = groups.large;
        const small = groups.small;
        if (!large || !small) {
            box.textContent = 'Остаток бесплатных токенов пока недоступен.';
            return;
        }
        const source = budgetStatus.source === 'org+local'
            ? 'отчёт организации + новые вызовы'
            : 'только вызовы на этом устройстве';
        box.textContent = 'Примерно осталось сегодня: умные ' + fmt(large.left) + ' из ' + fmt(large.limit) +
            ' · лёгкие ' + fmt(small.left) + ' из ' + fmt(small.limit) + ' токенов, с запасом (' + source + ').';
    }

    async function refreshBudget() {
        const data = await App.get(C.urls.budget);
        if (data) budgetStatus = data;
        renderBudget();
    }

    function toneForModel(model) {
        const rank = Math.max(0, Math.min(Number(model.rank) || 0, 12));
        if (model.tier === 'strong') return 'hsl(' + (31 - rank) + ' 91% ' + (48 - rank * 1.5) + '%)';
        if (model.tier === 'light') return 'hsl(' + (48 - rank * .6) + ' 89% ' + (48 - rank * 1.4) + '%)';
        if (model.tier === 'paid') return 'hsl(3 75% ' + (47 - rank * 1.4) + '%)';
        return 'var(--text-dim)';
    }

    function groupLabel(model) {
        if (model.tier === 'strong') return model.provider === 'openai' ? 'Бесплатные · 250 тыс./день' : 'Есть Free Tier · сильные';
        if (model.tier === 'light') return model.provider === 'openai' ? 'Бесплатные · 2,5 млн/день' : 'Есть Free Tier · лёгкие';
        if (model.tier === 'paid') return model.provider === 'openai' ? 'Платные · вне предложения аккаунта' : 'Без бесплатного тарифа';
        return 'Тариф неизвестен';
    }

    function updatePriceHint() {
        const hint = $('model-price');
        const value = $('model-input').value.trim();
        hint.classList.remove('warn');
        // Пока список не пришёл, судить о цене нечем - не пугаем «нет в каталоге».
        if (!value || !models.length) { hint.textContent = ''; return; }
        if (retiredModels[value]) {
            hint.textContent = retiredModels[value];
            hint.classList.add('warn');
            return;
        }
        const blocked = blockedInfo(value);
        const found = models.find(function (m) { return m.id === value; });
        const labels = found && found.availability_labels || [];
        const remaining = GeminiLimits.remaining(value);
        const description = priceLabel(value) + (labels.length ? ' · ' + labels.join(' · ') : '')
            + (remaining ? ' · ' + remaining : '');
        if (blocked) {
            hint.textContent = description + ' · ' + blocked.reason
                + (blocked.left_s > 0 ? ' · повторная проверка через ' + App.fmtLeft(blocked.left_s) : '');
            hint.classList.add('warn');
            return;
        }
        hint.textContent = description;
    }

    /* Выбор модели сохраняется для чата сразу: одна точка правды и для ручной
       генерации, и для авто-режима. Скрытое поле в настройках едет вместе с формой. */
    function syncHiddenModel() {
        const hidden = $('model_name_advanced');
        if (hidden) hidden.value = $('model-input').value.trim();
    }

    async function persistModel() {
        const value = $('model-input').value.trim();
        syncHiddenModel();
        if (value === savedModel || !C.hasCharacter) return;
        const data = await App.post(C.urls.setModel, { model_name: value });
        if (data) savedModel = value;
    }

    function renderModelList(filter) {
        const list = $('model-list');
        const previousFilter = modelFilter;
        if (typeof filter === 'string') modelFilter = filter;
        const previousScroll = list.scrollTop;
        const query = modelFilter.trim().toLowerCase();
        const matched = models.filter(function (m) {
            if ((m.provider || 'gemini') !== currentProvider) return false;
            return !query || m.id.toLowerCase().includes(query) || m.label.toLowerCase().includes(query);
        });

        list.innerHTML = '';
        if (currentProvider === 'gemini') {
            const help = document.createElement('div');
            help.className = 'combo-provider-note';
            help.textContent = 'Бесплатные модели и квоты - из вашей таблицы AI Studio. Остатки общие для всех проектов с библиотекой gemini_budget; их можно исправить в «Лимитах Gemini». limit: 0 означает нулевую квоту. Доступ также зависит от проекта.';
            list.appendChild(help);
        }
        if (!matched.length) {
            const empty = document.createElement('div');
            empty.className = 'combo-empty';
            empty.textContent = 'Ничего не найдено. Можно вписать имя модели вручную.';
            list.appendChild(empty);
            return;
        }

        let lastGroup = null;
        matched.forEach(function (model) {
            const group = groupLabel(model);
            if (group !== lastGroup) {
                lastGroup = group;
                const label = document.createElement('div');
                label.className = 'combo-group-label';
                label.textContent = group;
                list.appendChild(label);
            }

            const option = document.createElement('div');
            option.className = 'combo-option tier-' + (model.tier || 'unknown');
            option.dataset.id = model.id;
            option.style.setProperty('--model-tone', toneForModel(model));

            const blocked = blockedInfo(model.id);
            if (blocked) option.classList.add('blocked');

            const top = document.createElement('div');
            top.className = 'opt-top';
            const name = document.createElement('span');
            name.className = 'opt-name';
            name.textContent = model.label;
            const price = document.createElement('span');
            price.className = 'opt-price';
            price.textContent = model.price;
            top.appendChild(name);
            top.appendChild(price);
            option.appendChild(top);

            if (model.availability_labels && model.availability_labels.length) {
                const labels = document.createElement('div');
                labels.className = 'opt-labels';
                model.availability_labels.forEach(function (text) {
                    const label = document.createElement('span');
                    label.className = 'opt-label';
                    label.textContent = text;
                    labels.appendChild(label);
                });
                option.appendChild(labels);
            }

            const remaining = GeminiLimits.remaining(model.id);
            if (remaining) option.appendChild(Object.assign(document.createElement('div'), {
                className: 'opt-note quota-remaining', textContent: remaining
            }));

            const noteText = model.note;
            if (noteText) {
                const note = document.createElement('div');
                note.className = 'opt-note';
                note.textContent = noteText;
                option.appendChild(note);
            }
            if (blocked) {
                const warning = document.createElement('div');
                warning.className = 'opt-note warn';
                warning.textContent = blocked.reason
                    + (blocked.left_s > 0 ? ' · повторная проверка через ' + App.fmtLeft(blocked.left_s) : '');
                option.appendChild(warning);
            }

            option.addEventListener('click', function () {
                $('model-input').value = model.id;
                list.classList.remove('open');
                updatePriceHint();
                persistModel();
            });
            list.appendChild(option);
        });
        placeModelList();
        list.scrollTop = previousFilter === modelFilter ? previousScroll : 0;
    }

    function placeModelList() {
        const rect = $('model-combo').getBoundingClientRect();
        const list = $('model-list');
        const below = window.innerHeight - rect.bottom - 12;
        const above = rect.top - 12;
        const up = below < 300 && above > below;
        list.classList.toggle('open-up', up);
        list.style.maxHeight = Math.max(120, Math.min(420, up ? above : below)) + 'px';
        list.style.left = Math.min(0, window.innerWidth - 16 - rect.left - Math.min(560, window.innerWidth - 32)) + 'px';
    }

    function refreshModelUi() {
        updatePriceHint();
        const list = $('model-list');
        if (list.classList.contains('open')) renderModelList();
        if (currentProvider === 'openai') refreshBudget();
    }

    function populateStickerModelSelect(modelList) {
        const select = $('describe-model');
        if (!select || !Array.isArray(modelList) || !modelList.length) return;
        const current = select.value !== undefined ? select.value : (select.dataset.savedModel || '');
        const existingIds = new Set();
        select.replaceChildren();

        const autoOpt = document.createElement('option');
        autoOpt.value = '';
        autoOpt.textContent = 'Авто (модель чата / Gemini по умолчанию)';
        select.appendChild(autoOpt);

        modelList.forEach(function (model) {
            if (!model || !model.id || existingIds.has(model.id)) return;
            existingIds.add(model.id);
            const opt = document.createElement('option');
            opt.value = model.id;
            const tier = model.free_tier
                ? (model.provider === 'gemini' ? 'есть Free Tier' : 'бесплатная')
                : (model.free_tier === false ? 'платная' : 'тариф неизвестен');
            let label = String(model.provider || '').toUpperCase() + ' · ' + (model.label || model.id)
                + ' · ' + (model.price || '—') + ' · ' + tier;
            if (model.access_note) label += ' · ' + model.access_note;
            opt.textContent = label;
            select.appendChild(opt);
        });

        if (current && !existingIds.has(current)) {
            const customOpt = document.createElement('option');
            customOpt.value = current;
            customOpt.textContent = current + ' (сохранена ранее)';
            select.insertBefore(customOpt, select.children[1] || null);
        }
        select.value = current;
    }

    async function initModels() {
        savedModel = $('model-input').value.trim();
        syncHiddenModel();
        setProvider(providerFor(savedModel), { silent: true });
        const data = await App.get(C.urls.models);
        if (!data) return;
        models = data.models || [];
        populateStickerModelSelect(models);
        const fallbackCatalog = $('fallback-model-catalog');
        if (fallbackCatalog) models.forEach(function (model) {
            const option = document.createElement('option'); option.value = model.id;
            option.label = model.label + ' · ' + model.price; fallbackCatalog.appendChild(option);
        });
        retiredModels = data.retired || {};
        providerDefaults = data.defaults || {};
        renderModelList('');
        updatePriceHint();
        refreshBudget();
    }

    function initModelCombo() {
        const input = $('model-input');
        const list = $('model-list');

        input.addEventListener('focus', function () { renderModelList(''); list.classList.add('open'); });
        input.addEventListener('input', function () {
            // Вписали модель другого провайдера - переключаем вкладку сами.
            const provider = providerFor(input.value);
            if (provider !== currentProvider) setProvider(provider, { silent: true });
            renderModelList(input.value);
            list.classList.add('open');
            updatePriceHint();
        });
        document.querySelectorAll('#provider-seg button').forEach(function (button) {
            button.addEventListener('click', function () { setProvider(button.dataset.provider); });
        });
        $('model-toggle').addEventListener('click', function () {
            const open = list.classList.toggle('open');
            if (open) renderModelList('');
        });
        document.addEventListener('click', function (e) {
            if (!e.target.closest('#model-combo')) list.classList.remove('open');
        });
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') list.classList.remove('open');
            if (e.key === 'Enter') { e.preventDefault(); list.classList.remove('open'); persistModel(); }
        });
        input.addEventListener('change', persistModel);
        window.addEventListener('resize', placeModelList);
        window.addEventListener('scroll', function () {
            if (list.classList.contains('open')) placeModelList();
        }, { passive: true });
        document.addEventListener('keys-status', refreshModelUi);
        document.addEventListener('gemini-usage', function () {
            updatePriceHint();
            if (list.classList.contains('open')) renderModelList();
        });
    }

    /* ==================== Генерация и отправка ==================== */

    async function generate() {
        if (generating) return;
        if (!C.hasCharacter) { App.toast('Сначала выберите персонажа.', 'warning'); return; }

        generating = true;
        const button = $('generate-btn');
        button.disabled = true;
        $('generate-label').textContent = 'Генерирую…';
        $('typing-row').classList.add('on');
        scrollToBottom(true);

        const data = await App.post(C.urls.generate, {
            model_name: $('model-input').value.trim()
        }, { successToast: false });

        generating = false;
        button.disabled = false;
        $('generate-label').textContent = 'Сгенерировать';
        $('typing-row').classList.remove('on');

        if (!data) return;
        const box = $('reply-text');
        box.value = data.reply || '';
        $('send-btn').disabled = !box.value.trim();
        // На телефоне фокус открыл бы клавиатуру поверх только что пришедшего ответа.
        if (!window.matchMedia('(pointer: coarse)').matches) box.focus();
        if (!data.reply) App.toast('Модель вернула пустой ответ.', 'warning');
    }

    async function send() {
        const box = $('reply-text');
        const text = box.value.trim();
        if (!text) return;

        const button = $('send-btn');
        button.disabled = true;
        button.textContent = 'Отправляю…';

        const data = await App.post(C.urls.send, { message_to_send: text });

        button.textContent = 'Отправить ➤';
        if (data) {
            box.value = '';
            button.disabled = true;
            reloadHistory({ force: true });
        } else {
            button.disabled = false;
        }
    }

    /* ==================== Настройки ==================== */

    function initFallbackEditor() {
        initChainEditor({
            field: 'auto_fallback_models', rows: 'fallback-rows', catalog: 'fallback-model-catalog',
            add: 'fallback-add', preset: 'fallback-preset',
            onPreset: function () { $('auto_fallback_enabled').checked = true; },
        });
    }

    function initMemoryChainEditor() {
        initChainEditor({
            field: 'memory_model_chain', rows: 'memory-chain-rows', catalog: 'memory-model-catalog',
            add: 'memory-chain-add', preset: 'memory-chain-preset',
        });
    }

    // Редактор цепочки моделей: скрытая textarea (по модели в строке) + строки со стрелками.
    // Кнопка схемы берёт цепочку по умолчанию из data-default-chain контейнера строк.
    function initChainEditor(ids) {
        const field = $(ids.field);
        const rows = $(ids.rows);
        if (!field || !rows) return;
        let chain = field.value.split(/[\s,;]+/).filter(Boolean);
        function render() {
            field.value = chain.join('\n');
            rows.replaceChildren();
            chain.forEach(function (model, index) {
                const row = document.createElement('div'); row.className = 'fallback-row';
                const number = document.createElement('span'); number.textContent = index + 1;
                const input = document.createElement('input'); input.type = 'text'; input.value = model;
                input.placeholder = 'Имя модели'; input.setAttribute('list', ids.catalog);
                input.setAttribute('aria-label', 'Модель ' + (index + 1));
                input.addEventListener('input', function () { chain[index] = this.value.trim(); field.value = chain.join('\n'); });
                row.appendChild(number); row.appendChild(input);
                [['↑', -1, 'Переместить выше'], ['↓', 1, 'Переместить ниже'], ['×', 0, 'Удалить модель']].forEach(function (action) {
                    const button = document.createElement('button'); button.type = 'button';
                    button.className = 'btn btn-icon'; button.textContent = action[0];
                    button.title = action[2]; button.setAttribute('aria-label', action[2] + ' ' + model);
                    button.disabled = action[1] && (index + action[1] < 0 || index + action[1] >= chain.length);
                    button.addEventListener('click', function () {
                        if (action[1]) {
                            const target = index + action[1]; const previous = chain[target];
                            chain[target] = chain[index]; chain[index] = previous;
                        } else chain.splice(index, 1);
                        render();
                    });
                    row.appendChild(button);
                });
                rows.appendChild(row);
            });
        }
        $(ids.add).addEventListener('click', function () { chain.push(''); render(); rows.lastChild.querySelector('input').focus(); });
        $(ids.preset).addEventListener('click', function () {
            chain = (rows.dataset.defaultChain || '').split(',').filter(Boolean);
            if (ids.onPreset) ids.onPreset();
            render();
        });
        render();
    }

    function initLexiconEditor() {
        const field = $('lexicon-rules');
        const rows = $('lexicon-rows');
        if (!field || !rows) return;
        let rules = JSON.parse(field.value || '[]');

        function sync() { field.value = JSON.stringify(rules); }

        function render() {
            rows.replaceChildren();
            sync();
            if (!rules.length) {
                const empty = document.createElement('div');
                empty.className = 'field-hint lexicon-empty';
                empty.textContent = 'Замен пока нет.';
                rows.appendChild(empty);
            }
            rules.forEach(function (rule, index) {
                const row = document.createElement('div');
                row.className = 'lexicon-row';
                const number = document.createElement('span');
                number.className = 'lexicon-number'; number.textContent = String(index + 1);
                row.appendChild(number);
                [['find', 'Найти'], ['replace', 'Заменить на']].forEach(function (pair) {
                    const label = document.createElement('label');
                    label.className = 'field lexicon-text'; label.appendChild(document.createTextNode(pair[1]));
                    const input = document.createElement('textarea');
                    input.rows = 2; input.value = rule[pair[0]] || '';
                    input.setAttribute('aria-label', pair[1] + ' · замена ' + (index + 1));
                    input.spellcheck = false;
                    input.addEventListener('input', function () { rule[pair[0]] = input.value; sync(); });
                    label.appendChild(input); row.appendChild(label);
                });
                const probability = document.createElement('label');
                probability.className = 'field lexicon-chance';
                probability.appendChild(document.createTextNode('Шанс (0–1)'));
                const chance = document.createElement('input');
                chance.type = 'number'; chance.min = '0'; chance.max = '1'; chance.step = 'any';
                chance.value = rule.chance === undefined ? 1 : rule.chance;
                chance.setAttribute('aria-label', 'Шанс · замена ' + (index + 1));
                const percent = document.createElement('span'); percent.className = 'field-hint';
                function showPercent() {
                    const value = Number(chance.value);
                    percent.textContent = chance.value !== '' && Number.isFinite(value) && value >= 0 && value <= 1
                        ? String(Math.round(value * 10000) / 100) + '%' : 'От 0 до 1';
                }
                chance.addEventListener('input', function () {
                    rule.chance = chance.value; showPercent(); sync();
                });
                showPercent(); probability.appendChild(chance); probability.appendChild(percent);
                row.appendChild(probability);
                const actions = document.createElement('div'); actions.className = 'lexicon-actions';
                [['↑', -1, 'Переместить выше'], ['↓', 1, 'Переместить ниже'], ['×', 0, 'Удалить замену']].forEach(function (action) {
                    const button = document.createElement('button');
                    button.type = 'button'; button.className = 'btn btn-icon'; button.textContent = action[0];
                    button.title = action[2]; button.setAttribute('aria-label', action[2] + ' · замена ' + (index + 1));
                    button.disabled = !!action[1] && (index + action[1] < 0 || index + action[1] >= rules.length);
                    button.addEventListener('click', function () {
                        if (action[1]) {
                            const target = index + action[1]; const previous = rules[target];
                            rules[target] = rules[index]; rules[index] = previous;
                        } else rules.splice(index, 1);
                        render();
                    });
                    actions.appendChild(button);
                });
                row.appendChild(actions); rows.appendChild(row);
            });
        }
        $('lexicon-add').addEventListener('click', function () {
            rules.push({ find: '', replace: '', chance: 1 }); render();
            rows.lastChild.querySelector('textarea').focus();
        });
        render();
    }

    function collectSettings() {
        const form = $('settings-form');
        const payload = {};
        form.querySelectorAll('input, textarea, select').forEach(function (field) {
            if (!field.name) return;
            payload[field.name] = field.type === 'checkbox' ? field.checked : field.value;
        });
        return payload;
    }

    async function saveSettings(action) {
        const payload = collectSettings();
        payload.save_action = action;

        // Разрозненный режим лежит в отдельном файле - вытаскиваем его поля и шлём отдельно.
        const scattered = {
            enabled: !!payload.scattered_chatting_enabled,
            max_threads: payload.scattered_max_threads || '1',
            default_context: payload.scattered_default_context || '',
            blacklist: payload.scattered_blacklist || '',
        };
        ['scattered_chatting_enabled', 'scattered_max_threads',
         'scattered_default_context', 'scattered_blacklist'].forEach(function (name) { delete payload[name]; });
        // Кластер и разрозненный несовместимы: чтобы избежать неоднозначного «оба
        // включены», сохраняем разрозненный только когда кластер выключен.
        if (scattered.enabled && payload.cluster_chatting_enabled) {
            App.toast('Разрозненный и кластерный режимы не могут работать одновременно.', 'warning');
            return;
        }

        const data = await App.post(C.urls.saveSettings, payload);
        if (!data) return;
        const scatteredData = await App.post(C.urls.scatteredSave, {
            enabled: scattered.enabled ? 'true' : 'false',
            max_threads: scattered.max_threads,
            default_context: scattered.default_context,
            blacklist: scattered.blacklist,
        }, { successToast: false });
        if (!scatteredData) return;
        if (scatteredData.config) C.scattered = scatteredData;
        Scattered.applyStatus(scatteredData);
        App.closeModal('settings-modal');
        // История показывает ровно то, что увидит модель, а настройки это меняют.
        reloadHistory({ force: true });
    }

    async function applyPreset(presetId) {
        const data = await App.post(C.urls.applyPreset, { preset_id: presetId });
        if (!data) return;
        // Настройки изменились на сервере - перечитываем страницу настроек.
        setTimeout(function () { window.location.reload(); }, 600);
    }

    /* ==================== Персонаж ==================== */

    async function saveCharacter() {
        if (!C.urls.saveCharacter) return;
        const form = $('character-form');
        const payload = {};
        form.querySelectorAll('input, textarea, select').forEach(function (field) {
            if (!field.name) return;
            payload[field.name] = field.type === 'checkbox' ? (field.checked ? 'on' : '') : field.value;
        });
        const data = await App.post(C.urls.saveCharacter, payload);
        if (!data) return;
        // Сервер вернул память с записями, которые бот добавил, пока форма была открыта.
        if (typeof data.memory_prompt === 'string') setMemoryText(data.memory_prompt);
        App.closeModal('character-modal');
    }

    function setMemoryText(text) {
        const memoryBox = $('memory_prompt');
        const base = $('memory_prompt_base');
        if (memoryBox) memoryBox.value = text;
        if (base) base.value = text;
    }

    // Память, которую бот дописал в фоне. Поле, которое правят руками, не трогаем:
    // при сохранении сервер сам сольёт правку с новыми записями по memory_prompt_base.
    function receiveMemory(data) {
        if (!C.characterId || data.character_id !== C.characterId) return;
        const memoryBox = $('memory_prompt');
        const base = $('memory_prompt_base');
        if (!memoryBox || !base || memoryBox.value !== base.value) return;
        setMemoryText(data.memory_prompt || '');
    }

    async function copyCharacter() {
        const name = $('copy_character_name').value.trim();
        if (!name) { App.toast('Введите имя копии.', 'warning'); return; }
        const data = await App.post(C.urls.copyCharacter, { name: name });
        if (!data) return;
        App.closeModal('copy-character-modal');
        setTimeout(function () { window.location.reload(); }, 600);
    }

    async function deleteCharacter() {
        const name = $('character_name') ? $('character_name').value : '';
        if (!confirm('Удалить персонажа «' + name + '» вместе с памятью и настройками во всех чатах? Отменить это нельзя.')) return;
        const data = await App.post(C.urls.deleteCharacter, {});
        if (!data) return;
        App.closeModal('character-modal');
        setTimeout(function () { window.location.reload(); }, 600);
    }

    async function createCharacter() {
        const name = $('new_character_name').value.trim();
        if (!name) { App.toast('Введите имя персонажа.', 'warning'); return; }
        const data = await App.post(C.urls.createCharacter, { new_character_name: name });
        if (!data) return;
        // Сразу делаем нового персонажа активным в этом чате.
        await App.post(C.urls.setCharacter, { character_id: data.character_id }, { successToast: false });
        window.location.reload();
    }

    let draftDefaultsLoaded = false;
    async function openCharacterDraft() {
        App.closeModal('new-character-modal');
        App.openModal('character-draft-modal');
        if (draftDefaultsLoaded) return;
        const data = await App.get(C.urls.draftDefaults);
        if (!data) return;
        $('draft_prompt').value = data.prompt || '';
        $('draft_context_messages').value = data.context_messages || 400;
        $('draft_include_audio').checked = !!data.include_audio;
        $('draft_include_photo').checked = !!data.include_photo;
        $('draft_include_video').checked = !!data.include_video;
        $('draft_stickers_mode').value = data.stickers_mode || 'packs';
        const select = $('draft_model');
        select.innerHTML = '';
        const models = data.models || [];
        const preferred = data.model || '';
        models.forEach(function (model) {
            const option = document.createElement('option');
            option.value = model.id;
            option.textContent = model.label + (model.free_tier ? ' · бесплатная' : '');
            select.appendChild(option);
        });
        if (preferred && models.some(function (m) { return m.id === preferred; })) {
            select.value = preferred;
        }
        draftDefaultsLoaded = true;
    }

    async function draftCharacter() {
        const button = $('draft-character');
        const payload = {
            prompt: $('draft_prompt').value,
            context_messages: parseInt($('draft_context_messages').value, 10) || 400,
            include_audio: $('draft_include_audio').checked,
            include_photo: $('draft_include_photo').checked,
            include_video: $('draft_include_video').checked,
            stickers_mode: $('draft_stickers_mode').value,
            model: $('draft_model').value,
            target_hint: $('draft_target_hint').value.trim(),
        };
        button.disabled = true;
        const original = button.textContent;
        button.textContent = 'Генерирую…';
        try {
            const data = await App.post(C.urls.draftCharacter, payload);
            if (!data) return;
            await App.post(C.urls.setCharacter, { character_id: data.character_id }, { successToast: false });
            window.location.reload();
        } finally {
            button.disabled = false;
            button.textContent = original;
        }
    }

    async function selectCharacter(characterId) {
        const data = await App.post(C.urls.setCharacter, { character_id: characterId });
        if (data) setTimeout(function () { window.location.reload(); }, 400);
    }

    /* ==================== Стикеры ==================== */

    async function loadQuarantine() {
        const grid = $('quarantine-grid');
        if (!grid) return;
        const data = await App.get(C.urls.quarantine);
        if (!data) return;
        const items = data.items || [];
        $('quarantine-count').textContent = items.length;
        if (!items.length) {
            grid.innerHTML = '<div class="empty">Карантин пуст - модель ни разу не отказывалась из-за стикеров.</div>';
            return;
        }
        grid.innerHTML = '';
        items.forEach(function (item) {
            // Карточка собирается DOM-методами: codename и описание приходят из базы,
            // а туда их пишет и модель - в innerHTML им не место.
            const sid = Number(item.sticker_id);
            const cn = String(item.codename || '');
            const suggested = cn.startsWith('raw_') ? '' : cn;

            const card = document.createElement('div');
            card.className = 'qcard';
            card.dataset.stickerId = String(sid);

            const img = document.createElement('img');
            img.className = 'qthumb';
            img.src = '/sticker/' + sid;
            img.alt = '';
            img.loading = 'lazy';
            img.addEventListener('error', function () { img.replaceWith(document.createTextNode('нет превью')); });

            const name = document.createElement('input');
            name.type = 'text';
            name.className = 'qname';
            name.placeholder = 'codename_snake_case';
            name.value = suggested;

            const desc = document.createElement('textarea');
            desc.className = 'qdesc';
            desc.rows = 2;
            desc.placeholder = 'описание (опционально)';
            desc.value = String(item.description || '');

            const btns = document.createElement('div');
            btns.className = 'qbtns';
            [['release', 'Освободить', ''], ['describe', 'Описать', 'btn-primary'], ['ignore', 'Игнор', '']]
                .forEach(function (spec) {
                    const b = document.createElement('button');
                    b.type = 'button';
                    b.className = 'btn btn-sm qact ' + spec[2];
                    b.dataset.act = spec[0];
                    b.textContent = spec[1];
                    btns.appendChild(b);
                });

            card.appendChild(img);
            card.appendChild(name);
            card.appendChild(desc);
            card.appendChild(btns);
            grid.appendChild(card);
        });
    }

    async function quarantineAction(card, act) {
        const sid = card.dataset.stickerId;
        const payload = { sticker_id: Number(sid), action: act };
        if (act === 'describe') {
            const cn = card.querySelector('.qname').value.trim();
            const desc = card.querySelector('.qdesc').value.trim();
            if (!cn) { App.toast('Введите codename.', 'warning'); return; }
            payload.codename = cn;
            payload.description = desc;
        }
        const data = await App.postJSON(C.urls.quarantineDecide, payload);
        if (data) card.remove();
        const remaining = $('quarantine-grid').querySelectorAll('.qcard').length;
        $('quarantine-count').textContent = remaining;
        if (!remaining) loadQuarantine();
    }

    const StickerDescriber = {
        receiveProgress: function () {},
    };

    function initStickers() {
        const form = $('sticker-form');
        if (!form) return;

        function syncMaster(setNode) {
            const master = setNode.querySelector('.set-master');
            const boxes = Array.from(setNode.querySelectorAll('.sticker-cb'));
            if (!master || !boxes.length) return;
            const checked = boxes.filter(function (b) { return b.checked; }).length;
            master.checked = checked === boxes.length;
            master.indeterminate = checked > 0 && checked < boxes.length;
        }

        function syncAllMasters() {
            form.querySelectorAll('.sticker-set').forEach(syncMaster);
        }

        form.addEventListener('change', function (e) {
            if (e.target.classList.contains('set-master')) {
                const setNode = e.target.closest('.sticker-set');
                setNode.querySelectorAll('.sticker-cb').forEach(function (b) { b.checked = e.target.checked; });
                syncMaster(setNode);
            } else if (e.target.classList.contains('sticker-cb')) {
                syncMaster(e.target.closest('.sticker-set'));
            }
        });

        const filter = $('sticker-filter');
        if (filter) {
            filter.addEventListener('input', function () {
                const q = this.value.trim().toLowerCase();
                form.querySelectorAll('.sticker-set').forEach(function (setNode) {
                    let visible = 0;
                    setNode.querySelectorAll('.sticker-item').forEach(function (item) {
                        const match = !q || item.dataset.search.includes(q);
                        item.style.display = match ? '' : 'none';
                        if (match) visible++;
                    });
                    const setMatch = !q || setNode.dataset.set.includes(q);
                    setNode.style.display = (visible || setMatch) ? '' : 'none';
                });
            });
        }

        $('stickers-all').addEventListener('click', function () {
            form.querySelectorAll('.sticker-cb').forEach(function (b) { b.checked = true; });
            syncAllMasters();
        });
        $('stickers-none').addEventListener('click', function () {
            form.querySelectorAll('.sticker-cb').forEach(function (b) { b.checked = false; });
            syncAllMasters();
        });
        $('save-stickers').addEventListener('click', async function () {
            const codenames = Array.from(form.querySelectorAll('.sticker-cb:checked'))
                .map(function (b) { return b.value; });
            const data = await App.post(C.urls.stickers, { sticker_enabled: codenames });
            if (data) App.closeModal('sticker-modal');
        });

        // «Скопировать промпт» - тот же текст, что уходит модели.
        const copyPromptBtn = $('stickers-copy-prompt');
        if (copyPromptBtn) {
            copyPromptBtn.addEventListener('click', async function () {
                const data = await App.get(C.urls.stickerPrompt);
                copyPromptToClipboard(data && data.text, 'Промпт стикеров скопирован.');
            });
        }

        const grid = $('quarantine-grid');
        if (grid) {
            grid.addEventListener('click', function (e) {
                const btn = e.target.closest('.qact');
                if (!btn) return;
                quarantineAction(btn.closest('.qcard'), btn.dataset.act);
            });
        }

        const describeFindBtn = $('describe-find');
        const describeBtn = $('describe-run');
        const describeStopBtn = $('describe-stop');
        const describeModelEl = $('describe-model');
        const describeBatchEl = $('describe-batch-size');
        const describerPrompt = $('describe-system-prompt');
        const saveDescriberPrompt = $('describe-prompt-save');
        const resetDescriberPrompt = $('describe-prompt-reset');
        const candidateSection = $('describe-candidates-section');
        const candidateGrid = $('describe-candidates-grid');
        const resultSection = $('describe-result-section');
        const resultGrid = $('describe-result-grid');
        const resultPacks = $('describe-result-packs');
        const liveBox = $('describe-live-box');
        const liveModelEl = $('describe-live-model');
        const liveTimerEl = $('describe-live-timer');
        const liveBatchEl = $('describe-live-batch');
        const liveDetailEl = $('describe-live-detail');
        const liveThumbsEl = $('describe-live-thumbs');
        let foundStickerIds = [];
        let foundCandidatesById = {};
        let describeRunning = false;
        let describeStopRequested = false;
        let describeTimerId = null;
        let describeStartedAt = 0;
        let describeRunTotals = { described: 0, quarantined: 0, totalStickers: 0 };

        function readBatchSize() {
            const min = Number(describeBatchEl && describeBatchEl.min) || 1;
            const max = Number(describeBatchEl && describeBatchEl.max) || 50;
            let val = Math.round(Number(describeBatchEl && describeBatchEl.value) || 12);
            if (!Number.isFinite(val)) val = 12;
            val = Math.max(min, Math.min(max, val));
            if (describeBatchEl && String(val) !== describeBatchEl.value) {
                describeBatchEl.value = String(val);
            }
            return val;
        }

        function selectedStickerModel() {
            return describeModelEl ? String(describeModelEl.value || '').trim() : '';
        }

        function updateDescribeRunLabel() {
            if (!describeBtn) return;
            const total = foundStickerIds.length;
            if (!total) {
                describeBtn.textContent = 'Отправить нейросети';
                return;
            }
            const batchSize = readBatchSize();
            const batches = Math.ceil(total / batchSize);
            describeBtn.textContent = batches > 1
                ? ('Отправить нейросети (' + total + ' шт. · ' + batches + ' пачек по ' + batchSize + ')')
                : ('Отправить нейросети (' + total + ' шт.)');
        }

        function fmtElapsed(ms) {
            const sec = Math.max(0, Math.floor(ms / 1000));
            const m = Math.floor(sec / 60);
            const s = sec % 60;
            return m + ':' + (s < 10 ? '0' : '') + s;
        }

        function startLiveTimer() {
            stopLiveTimer();
            describeStartedAt = Date.now();
            if (liveTimerEl) liveTimerEl.textContent = '0:00';
            describeTimerId = setInterval(function () {
                if (liveTimerEl) liveTimerEl.textContent = fmtElapsed(Date.now() - describeStartedAt);
            }, 1000);
        }

        function stopLiveTimer() {
            if (describeTimerId) {
                clearInterval(describeTimerId);
                describeTimerId = null;
            }
        }

        function renderLiveThumbs(items) {
            if (!liveThumbsEl) return;
            liveThumbsEl.replaceChildren();
            (items || []).forEach(function (item) {
                const chip = document.createElement('span');
                chip.className = 'sticker-live-chip';
                const id = String(item.id || item);
                const img = document.createElement('img');
                img.src = '/sticker/' + encodeURIComponent(id);
                img.alt = id;
                img.addEventListener('error', function () { img.remove(); }, { once: true });
                chip.appendChild(img);
                const label = document.createElement('span');
                const packTitle = item.set_title ? (' · ' + item.set_title) : '';
                label.textContent = (item.emoji || '◻') + ' #' + id.slice(-4);
                chip.title = 'sticker_id: ' + id + packTitle;
                chip.appendChild(label);
                liveThumbsEl.appendChild(chip);
            });
        }

        function updateLiveBox(info) {
            if (!liveBox) return;
            liveBox.hidden = false;
            if (info.model && liveModelEl) {
                liveModelEl.textContent = 'Ждём модель: ' + info.model;
            }
            if (liveBatchEl && (info.batch_index || info.batch_total || info.batch_count)) {
                const parts = [];
                if (info.batch_index && info.batch_total) {
                    parts.push('Пачка ' + info.batch_index + ' из ' + info.batch_total);
                }
                if (info.batch_count) {
                    let countStr = info.batch_count + ' стик.';
                    if (info.reference_count) countStr += ' + ' + info.reference_count + ' этал.';
                    parts.push(countStr);
                }
                if (info.packs && info.packs.length) {
                    const shown = info.packs.slice(0, 3).map(function (p) { return '«' + p + '»'; }).join(', ');
                    parts.push('паки: ' + shown + (info.packs.length > 3 ? ' +' + (info.packs.length - 3) : ''));
                }
                if (describeRunTotals.described || describeRunTotals.quarantined) {
                    parts.push('уже готово: ' + describeRunTotals.described +
                        (describeRunTotals.quarantined ? ', в карантине: ' + describeRunTotals.quarantined : ''));
                }
                liveBatchEl.textContent = parts.join(' · ');
            }
            if (liveDetailEl && info.detail !== undefined) {
                liveDetailEl.textContent = info.detail || '';
            }
            if (info.items && info.items.length) {
                renderLiveThumbs(info.items);
            }
        }

        StickerDescriber.receiveProgress = function (data) {
            if (!data || !liveBox) return;
            if (!describeRunning && data.phase === 'error') return;
            const detail = data.detail || data.message || '';
            updateLiveBox({
                model: data.model,
                batch_index: data.batch_index,
                batch_total: data.batch_total,
                batch_count: data.batch_count,
                reference_count: data.reference_count,
                packs: data.packs,
                items: data.items,
                detail: detail,
            });
        };

        function addStickerMeta(card, text, className) {
            const node = document.createElement('div');
            node.className = className || 'sticker-reference-meta';
            node.textContent = text;
            card.appendChild(node);
        }

        function telegramPackLabel(item) {
            let label = item.set_title || item.telegram_pack_title || 'название неизвестно';
            const shortName = item.set_short_name || item.telegram_pack_short_name;
            if (shortName) label += ' (@' + shortName + ')';
            return label;
        }

        async function renderFoundStickers(items) {
            candidateGrid.replaceChildren();
            candidateSection.hidden = false;
            describeBtn.hidden = true;
            foundStickerIds = [];
            foundCandidatesById = {};
            const loads = [];

            (items || []).forEach(function (item) {
                foundCandidatesById[String(item.id)] = item;
                const card = document.createElement('div');
                card.className = 'sticker-reference-card sticker-candidate-card';
                const image = document.createElement('img');
                image.alt = 'Стикер ' + item.id;
                if (item.media_available) {
                    loads.push(new Promise(function (resolve) {
                        image.addEventListener('load', function () { resolve(String(item.id)); }, { once: true });
                        image.addEventListener('error', function () {
                            image.classList.add('missing');
                            resolve(null);
                        }, { once: true });
                        image.src = '/sticker/' + encodeURIComponent(String(item.id));
                    }));
                } else {
                    image.classList.add('missing');
                    addStickerMeta(card, 'Медиа не удалось загрузить', 'sticker-reference-desc sticker-media-error');
                }
                card.prepend(image);
                addStickerMeta(card, (item.emoji || '◻') + ' Telegram: ' + telegramPackLabel(item),
                    'sticker-reference-code');
                addStickerMeta(card, 'sticker_id: ' + item.id);
                addStickerMeta(card, 'set_id: ' + (item.set_id || 'неизвестен'));
                candidateGrid.appendChild(card);
            });

            foundStickerIds = (await Promise.all(loads)).filter(Boolean);
            describeBtn.hidden = foundStickerIds.length === 0;
            updateDescribeRunLabel();
        }

        function renderDescriptionResult(data) {
            resultGrid.replaceChildren();
            resultPacks.replaceChildren();
            const stickers = data.added_stickers || [];
            const packs = data.added_packs || [];
            resultSection.hidden = !(stickers.length || packs.length);

            packs.forEach(function (pack) {
                const row = document.createElement('div');
                row.className = 'sticker-result-pack';
                const action = pack.created ? 'Создан пак программы' : 'Обновлён пак программы';
                row.textContent = action + ' «' + pack.name + '»' +
                    (pack.description ? ': ' + pack.description : '');
                resultPacks.appendChild(row);
            });

            stickers.forEach(function (item) {
                const card = document.createElement('div');
                card.className = 'sticker-reference-card sticker-result-card';
                const image = document.createElement('img');
                image.src = '/sticker/' + encodeURIComponent(String(item.sticker_id));
                image.alt = item.codename;
                image.addEventListener('error', function () { image.classList.add('missing'); }, { once: true });
                card.appendChild(image);
                addStickerMeta(card, item.codename, 'sticker-reference-code');
                addStickerMeta(card, 'пак программы: ' + item.program_pack);
                addStickerMeta(card, (item.emoji || '◻') + ' Telegram: ' + telegramPackLabel(item));
                addStickerMeta(card, 'sticker_id: ' + item.sticker_id);
                addStickerMeta(card, 'set_id: ' + (item.telegram_set_id || 'неизвестен'));
                if (item.description) addStickerMeta(card, item.description, 'sticker-reference-desc');
                resultGrid.appendChild(card);
            });
        }

        function saveDescriberPrefsQuiet() {
            App.postJSON(C.urls.stickerDescriberPrompt, {
                model_name: selectedStickerModel(),
                batch_size: readBatchSize(),
            }, { successToast: false });
        }

        if (describeBatchEl) {
            describeBatchEl.addEventListener('input', updateDescribeRunLabel);
            describeBatchEl.addEventListener('change', function () {
                updateDescribeRunLabel();
                saveDescriberPrefsQuiet();
            });
        }
        if (describeModelEl) {
            describeModelEl.addEventListener('change', saveDescriberPrefsQuiet);
        }
        if (saveDescriberPrompt) {
            saveDescriberPrompt.addEventListener('click', async function () {
                const data = await App.postJSON(C.urls.stickerDescriberPrompt, {
                    system_prompt: describerPrompt.value,
                    model_name: selectedStickerModel(),
                    batch_size: readBatchSize(),
                });
                if (data) $('describe-status').textContent = data.message;
            });
        }
        if (resetDescriberPrompt) {
            resetDescriberPrompt.addEventListener('click', async function () {
                const data = await App.postJSON(C.urls.stickerDescriberPrompt, { reset: true });
                if (data) {
                    describerPrompt.value = data.system_prompt;
                    $('describe-status').textContent = 'Системный текст восстановлен.';
                }
            });
        }
        if (describeStopBtn) {
            describeStopBtn.addEventListener('click', function () {
                describeStopRequested = true;
                describeStopBtn.disabled = true;
                describeStopBtn.textContent = 'Останавливаю после текущей пачки…';
                if (liveDetailEl) {
                    liveDetailEl.textContent = 'Запрошена остановка: дождёмся текущую пачку и остановимся.';
                }
            });
        }
        if (describeFindBtn) {
            describeFindBtn.addEventListener('click', async function () {
                describeFindBtn.disabled = true;
                describeBtn.hidden = true;
                resultSection.hidden = true;
                candidateSection.hidden = true;
                if (liveBox) liveBox.hidden = true;
                candidateGrid.replaceChildren();
                foundStickerIds = [];
                foundCandidatesById = {};
                const limit = Number($('describe-limit').value) || 100;
                $('describe-status').textContent = 'Ищу стикеры и загружаю медиа…';
                const data = await App.postJSON(C.urls.findStickers, { limit: limit });
                if (!data) {
                    $('describe-status').textContent = '';
                    describeFindBtn.disabled = false;
                    return;
                }
                $('describe-status').textContent = data.message;
                if (data.candidates && data.candidates.length) {
                    await renderFoundStickers(data.candidates);
                    if (!foundStickerIds.length) {
                        $('describe-status').textContent += ' В браузере не загрузилось ни одного превью.';
                    }
                }
                describeFindBtn.disabled = false;
            });
        }
        if (describeBtn) {
            describeBtn.addEventListener('click', async function () {
                if (describeRunning || !foundStickerIds.length) return;
                const limit = Number($('describe-limit').value) || 100;
                const batchSize = readBatchSize();
                const chosenModel = selectedStickerModel();
                const effectiveModelLabel = chosenModel || ('авто (' + (savedModel || C.defaultModel || 'Gemini') + ')');
                const referenceIds = Array.from(document.querySelectorAll(
                    '#describe-reference-grid [data-sticker-id]'))
                    .map(function (card) { return card.dataset.stickerId; });

                const allIds = foundStickerIds.slice();
                const batches = [];
                for (let i = 0; i < allIds.length; i += batchSize) {
                    batches.push(allIds.slice(i, i + batchSize));
                }

                describeRunning = true;
                describeStopRequested = false;
                describeRunTotals = { described: 0, quarantined: 0, totalStickers: allIds.length };
                describeBtn.disabled = true;
                if (describeFindBtn) describeFindBtn.disabled = true;
                if (describeModelEl) describeModelEl.disabled = true;
                if (describeBatchEl) describeBatchEl.disabled = true;
                if (describeStopBtn) {
                    describeStopBtn.hidden = batches.length <= 1;
                    describeStopBtn.disabled = false;
                    describeStopBtn.textContent = 'Остановить после текущей пачки';
                }

                const agg = {
                    found: allIds.length,
                    described: 0,
                    quarantined: 0,
                    requests: 0,
                    attempts: 0,
                    media_sent: 0,
                    reference_examples: referenceIds.length,
                    model: effectiveModelLabel,
                    errors: [],
                    added_stickers: [],
                    added_packs_map: {},
                };
                const doneIds = new Set();
                startLiveTimer();
                $('describe-status').textContent = 'Запускаю описание: ' + allIds.length + ' стик. (' + batches.length + ' пач. по ' + batchSize + ')…';

                for (let b = 0; b < batches.length; b++) {
                    if (describeStopRequested) break;
                    const chunk = batches[b];
                    const chunkItems = chunk.map(function (id) {
                        const meta = foundCandidatesById[id] || {};
                        return {
                            id: id,
                            emoji: meta.emoji || '',
                            set_title: meta.set_title || meta.set_short_name || '',
                        };
                    });
                    const chunkPacks = [];
                    chunkItems.forEach(function (it) {
                        if (it.set_title && chunkPacks.indexOf(it.set_title) === -1) chunkPacks.push(it.set_title);
                    });
                    updateLiveBox({
                        model: agg.model && b > 0 ? agg.model : effectiveModelLabel,
                        batch_index: b + 1,
                        batch_total: batches.length,
                        batch_count: chunk.length,
                        reference_count: referenceIds.length,
                        packs: chunkPacks,
                        items: chunkItems,
                        detail: 'Отправляю запрос модели и жду ответ…',
                    });
                    if (b === 0 && liveBox) {
                        liveBox.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                    }

                    const data = await App.postJSON(C.urls.describeFromChat, {
                        limit: limit,
                        system_prompt: describerPrompt.value,
                        model_name: chosenModel,
                        batch_size: batchSize,
                        batch_index: b + 1,
                        batch_total: batches.length,
                        reference_ids: referenceIds,
                        candidate_ids: chunk,
                    }, { successToast: false });

                    if (!data) {
                        agg.errors.push('Пачка ' + (b + 1) + '/' + batches.length + ': запрос не завершился (таймаут или ошибка сети).');
                        continue;
                    }
                    if (data.model) agg.model = data.model;
                    agg.described += Number(data.described || 0);
                    agg.quarantined += Number(data.quarantined || 0);
                    agg.requests += Number(data.requests || 0);
                    agg.attempts += Number(data.attempts || 0);
                    agg.media_sent += Number(data.media_sent || 0);
                    if (data.reference_examples !== undefined) agg.reference_examples = data.reference_examples;
                    if (Array.isArray(data.errors) && data.errors.length) {
                        agg.errors.push('Пачка ' + (b + 1) + ': ' + data.errors[0]);
                    }
                    (data.added_stickers || []).forEach(function (st) {
                        agg.added_stickers.push(st);
                        doneIds.add(String(st.sticker_id));
                    });
                    if (data.quarantined) {
                        chunk.forEach(function (id) { doneIds.add(String(id)); });
                    }
                    (data.added_packs || []).forEach(function (pack) {
                        const prev = agg.added_packs_map[pack.name];
                        if (prev) {
                            prev.created = prev.created || pack.created;
                            if (pack.description) prev.description = pack.description;
                        } else {
                            agg.added_packs_map[pack.name] = Object.assign({}, pack);
                        }
                    });
                    describeRunTotals.described = agg.described;
                    describeRunTotals.quarantined = agg.quarantined;

                    renderDescriptionResult({
                        added_stickers: agg.added_stickers,
                        added_packs: Object.values(agg.added_packs_map),
                    });
                    $('describe-status').textContent = 'Пачка ' + (b + 1) + '/' + batches.length +
                        ' готова · описано: ' + agg.described + ' из ' + allIds.length +
                        (agg.quarantined ? ' · в карантине: ' + agg.quarantined : '') +
                        ' (модель ' + agg.model + ').';
                }

                stopLiveTimer();
                describeRunning = false;
                describeBtn.disabled = false;
                if (describeFindBtn) describeFindBtn.disabled = false;
                if (describeModelEl) describeModelEl.disabled = false;
                if (describeBatchEl) describeBatchEl.disabled = false;
                if (describeStopBtn) describeStopBtn.hidden = true;
                if (liveBox) liveBox.hidden = true;

                foundStickerIds = foundStickerIds.filter(function (id) { return !doneIds.has(String(id)); });
                updateDescribeRunLabel();
                describeBtn.hidden = foundStickerIds.length === 0;

                let summary = (describeStopRequested ? 'Остановлено. ' : 'Готово. ') +
                    'Модель: ' + agg.model + ' · пачка: ' + batchSize +
                    ' · описано: ' + agg.described + ' из ' + allIds.length +
                    ' · запросов: ' + agg.requests + '.';
                if (agg.quarantined) summary += ' В карантине: ' + agg.quarantined + '.';
                if (agg.errors.length) summary += ' Ошибки: ' + agg.errors[0];
                if (foundStickerIds.length) {
                    summary += ' Осталось необработанных: ' + foundStickerIds.length + ' (можно запустить повторно).';
                }
                $('describe-status').textContent = summary;
                if (agg.described || agg.quarantined) {
                    App.toast('Описано стикеров: ' + agg.described, agg.errors.length ? 'warning' : 'success');
                }
                loadQuarantine();
            });
        }

        syncAllMasters();
        // Список карантина читаем при открытии модалки и при каждом заходе на вкладку.
        const openBtn = $('open-stickers');
        if (openBtn) openBtn.addEventListener('click', loadQuarantine);
        const quarantineTab = document.querySelector('.tab[data-tab="tab-stickers-quarantine"]');
        if (quarantineTab) quarantineTab.addEventListener('click', loadQuarantine);
    }

    /* ==================== Картинки ==================== */

    async function copyPromptToClipboard(text, successMsg) {
        if (!text) { App.toast('Промпт пуст - включите хотя бы один пункт.', 'warning'); return; }
        try {
            await navigator.clipboard.writeText(text);
            App.toast(successMsg || 'Скопировано.', 'success');
        } catch (e) {
            // Клипборд-API требует https/localhost и user gesture - тут второе есть, а первое обычно да.
            App.toast('Не удалось скопировать: браузер запретил доступ к буферу.', 'error');
        }
    }

    function initImages() {
        const form = document.getElementById('image-form');
        if (!form) return;

        const filter = document.getElementById('image-filter');
        if (filter) {
            filter.addEventListener('input', function () {
                const q = this.value.trim().toLowerCase();
                form.querySelectorAll('.image-card').forEach(function (card) {
                    const match = !q || card.dataset.search.includes(q);
                    card.style.display = match ? '' : 'none';
                });
            });
        }

        document.getElementById('images-all').addEventListener('click', function () {
            form.querySelectorAll('.image-cb:not(:disabled)').forEach(function (b) { b.checked = true; });
        });
        document.getElementById('images-none').addEventListener('click', function () {
            form.querySelectorAll('.image-cb').forEach(function (b) { b.checked = false; });
        });

        // Описания сохраняются точечно при потере фокуса - иначе одна кнопка «Сохранить»
        // потребовала бы посылать десятки полей текстов вместе со списком чекбоксов.
        form.addEventListener('change', function (e) {
            if (!e.target.classList.contains('image-desc')) return;
            const card = e.target.closest('.image-card');
            App.postJSON(C.urls.imageDescribe, {
                codename: card.dataset.codename,
                description: e.target.value,
            }, { successToast: false });
        });

        document.getElementById('save-images').addEventListener('click', async function () {
            const codenames = Array.from(form.querySelectorAll('.image-cb:checked'))
                .map(function (b) { return b.value; });
            const data = await App.post(C.urls.images, { image_enabled: codenames });
            if (data) App.closeModal('image-modal');
        });

        document.getElementById('images-copy-prompt').addEventListener('click', async function () {
            const data = await App.get(C.urls.imagePrompt);
            copyPromptToClipboard(data && data.text, 'Промпт картинок скопирован.');
        });
    }

    /* ==================== Экспорт ==================== */

    /* Формат datetime-local: "YYYY-MM-DDTHH:MM" в локальном времени. */
    function fmtLocal(date) {
        var pad = function (n) { return String(n).padStart(2, '0'); };
        return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate())
             + 'T' + pad(date.getHours()) + ':' + pad(date.getMinutes());
    }

    function initExport() {
        var fromInput = $('export-from');
        var toInput = $('export-to');
        if (!fromInput || !toInput) return;

        function fillDefaults() {
            var now = new Date();
            var dayAgo = new Date(now.getTime() - 24 * 60 * 60 * 1000);
            fromInput.value = fromInput.value || fmtLocal(dayAgo);
            toInput.value = toInput.value || fmtLocal(now);
        }

        $('open-export').addEventListener('click', function () {
            fillDefaults();
            App.openModal('export-modal');
        });

        // Быстрые пресеты диапазонов.
        document.querySelectorAll('#export-modal [data-range]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                var now = new Date();
                var from, to;
                switch (btn.dataset.range) {
                    case '1h':
                        from = new Date(now.getTime() - 60 * 60 * 1000);
                        to = now;
                        break;
                    case 'today':
                        from = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 0, 0);
                        to = now;
                        break;
                    case 'yesterday':
                        var yStart = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1, 0, 0);
                        var yEnd = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1, 23, 59);
                        from = yStart; to = yEnd;
                        break;
                    case '7d':
                        from = new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000);
                        to = now;
                        break;
                    case '30d':
                        from = new Date(now.getTime() - 30 * 24 * 60 * 60 * 1000);
                        to = now;
                        break;
                }
                fromInput.value = fmtLocal(from);
                toInput.value = fmtLocal(to);
            });
        });

        $('export-run').addEventListener('click', async function () {
            var from = fromInput.value;
            var to = toInput.value;
            if (!from || !to) { App.toast('Заполните обе даты.', 'warning'); return; }
            if (from > to) { App.toast('Начало позже конца - поменяйте местами.', 'warning'); return; }

            var btn = this;
            btn.disabled = true;
            btn.textContent = 'Выгружаю…';

            var url = C.urls.export + '?from=' + encodeURIComponent(from) + '&to=' + encodeURIComponent(to);
            try {
                var response = await fetch(url);
                if (!response.ok) {
                    // Ошибка от нашего API - тело JSON, тип application/json.
                    var errBody = null;
                    try { errBody = await response.json(); } catch (e) {}
                    App.toast((errBody && errBody.message) || ('Ошибка ' + response.status), 'error');
                    return;
                }

                // Скачиваем как файл, имя берём из Content-Disposition.
                var blob = await response.blob();
                var dispo = response.headers.get('Content-Disposition') || '';
                var m = dispo.match(/filename="?([^"]+)"?/);
                var filename = m ? m[1] : ('chat_' + C.id + '.json');

                var href = URL.createObjectURL(blob);
                var link = document.createElement('a');
                link.href = href;
                link.download = filename;
                document.body.appendChild(link);
                link.click();
                document.body.removeChild(link);
                URL.revokeObjectURL(href);

                App.toast('Готово: ' + filename, 'success');
                App.closeModal('export-modal');
            } catch (err) {
                console.error(err);
                App.toast('Не удалось выгрузить: связь с сервером потеряна.', 'error');
            } finally {
                btn.disabled = false;
                btn.textContent = 'Скачать JSON';
            }
        });
    }

    /* ==================== Голосовые звонки ==================== */

    const Calls = (function () {
        let state = { status: 'idle' };
        let available = null;    // { available: bool, reason: str }
        let busy = false;
        let timerHandle = null;
        let timerBase = 0;       // ts начала текущего звонка
        let voicesLoaded = false;

        function isInCall() {
            return Boolean(state && (state.status === 'active' || state.status === 'ringing'));
        }

        function fmtDur(seconds) {
            const s = Math.max(0, Math.floor(seconds || 0));
            const m = Math.floor(s / 60);
            return m + ':' + String(s % 60).padStart(2, '0');
        }

        function isGroupChat() {
            return Number(C.id) < 0;
        }

        function paintBanner() {
            const banner = $('call-banner');
            if (!banner) return;
            if (!state || state.status === 'idle' || state.status === 'ended') {
                banner.hidden = true;
                stopTimer();
                return;
            }
            banner.hidden = false;
            const label = $('call-banner-label');
            const info = $('call-banner-info');
            const group = Boolean(state.is_group || isGroupChat());
            if (state.status === 'ringing') {
                label.textContent = group ? 'Подключаюсь к войсу…'
                    : (state.direction === 'incoming' ? 'Входящий звонок' : 'Набираю…');
            } else if (state.status === 'active') {
                label.textContent = group ? 'В войс-чате' : 'На связи';
            } else {
                label.textContent = state.status;
            }
            const bits = [];
            if (state.peer_name) bits.push(state.peer_name);
            if (group && state.active_speaker) bits.push('говорит: ' + state.active_speaker);
            if (state.receiving_video) {
                bits.push(state.video_stream === 'screen' ? 'видит экран' : 'видит камеру');
            } else if (state.outgoing_video) {
                bits.push('видеозвонок');
            }
            if (state.is_duplex) bits.push('full-duplex');
            if (state.voice) bits.push('голос ' + state.voice);
            if (state.model) bits.push(state.model);
            info.textContent = bits.join(' · ');
            if (state.status === 'active') startTimer();
            else stopTimer();
        }

        function paintButton() {
            const button = $('call-btn');
            const videoBtn = $('video-call-btn');
            if (!button) return;
            if (available === null || !available.available) {
                button.hidden = true;
                if (videoBtn) videoBtn.hidden = true;
                return;
            }
            button.hidden = false;
            // Иконка - SVG внутри кнопки; меняем только текст <span>.
            const label = button.querySelector('span') || button;
            const group = isGroupChat();
            button.disabled = busy;
            if (isInCall()) {
                button.classList.add('btn-danger');
                label.textContent = group ? 'Выйти из войса' : 'Завершить звонок';
                button.title = group ? 'Выйти из голосового чата' : 'Положить трубку';
                if (videoBtn) videoBtn.hidden = true;
            } else {
                button.classList.remove('btn-danger');
                label.textContent = group ? 'Войс-чат' : 'Позвонить';
                button.title = group ? 'Войти в групповой голосовой чат через Gemini Live' : 'Голосовой звонок через Gemini Live';
                if (videoBtn) {
                    videoBtn.hidden = group;
                    videoBtn.disabled = busy;
                }
            }
        }

        function startTimer() {
            if (timerHandle) return;
            timerBase = Date.now() - (state.duration_s || 0) * 1000;
            tick();
            timerHandle = setInterval(tick, 1000);
        }

        function stopTimer() {
            if (timerHandle) { clearInterval(timerHandle); timerHandle = null; }
            const timer = $('call-banner-timer');
            if (timer && (!state || state.status !== 'active')) timer.textContent = '0:00';
        }

        function tick() {
            const timer = $('call-banner-timer');
            if (timer) timer.textContent = fmtDur((Date.now() - timerBase) / 1000);
        }

        function applyState(data) {
            const previous = state;
            state = data || { status: 'idle' };
            paintBanner();
            paintButton();
            if (previous.status === 'active' && (state.status === 'ended' || state.status === 'idle')) {
                App.toast(isGroupChat() ? 'Бот вышел из голосового чата.'
                    : state.ended_reason === 'bot_hung_up' ? 'Бот положил трубку.' : 'Звонок завершён.', 'info');
                // Telegram создаёт сервисное сообщение о звонке с задержкой -
                // перечитываем историю несколько раз, иначе первый reload
                // срабатывает раньше, чем message появляется в чате.
                scheduleReload();
                setTimeout(scheduleReload, 1500);
                setTimeout(scheduleReload, 4000);
            }
            if (state.status === 'ringing' && state.direction === 'incoming') {
                App.toast('Входящий звонок - бот берёт трубку.', 'info');
            }
        }

        async function fetchAvailability() {
            try {
                available = await App.get(C.urls.callsAvailability);
            } catch (err) {
                available = { available: false, reason: '' };
            }
            paintButton();
            const unavailableHint = $('calls-unavailable');
            if (unavailableHint) {
                if (available && !available.available) {
                    unavailableHint.hidden = false;
                    unavailableHint.textContent = available.reason || 'Звонки недоступны (нет ntgcalls).';
                } else {
                    unavailableHint.hidden = true;
                }
            }
        }

        async function fetchState() {
            try {
                const data = await App.get(C.urls.callsState);
                applyState(data);
            } catch (err) {
                /* не беспокоим */
            }
        }

        async function loadVoices() {
            if (voicesLoaded) return;
            voicesLoaded = true;
            const select = $('voice_name');
            if (!select) return;
            try {
                const data = await App.get(C.urls.callsVoices);
                const current = select.value || 'Puck';
                const list = (data && data.voices) || [];
                if (!list.length) return;
                select.innerHTML = '';
                list.forEach(function (voice) {
                    // В ai_router.voices.prebuilt() у голосов поле id (не name).
                    const name = (voice && (voice.id || voice.name)) || String(voice);
                    const descr = (voice && [voice.gender, voice.descriptor].filter(Boolean).join(', ')) || '';
                    const option = document.createElement('option');
                    option.value = name;
                    option.textContent = descr ? name + ' · ' + descr : name;
                    if (option.value === current) option.selected = true;
                    select.appendChild(option);
                });
            } catch (err) {
                /* старый option уже стоит, этого хватит */
            }
        }

        async function toggleCall() {
            if (busy) return;
            if (isInCall()) {
                await discard();
            } else {
                await startOutgoing(null);
            }
        }

        async function startOutgoing(video) {
            if (!C.hasCharacter) { App.toast('Сначала выберите персонажа.', 'warning'); return; }
            if (!available || !available.available) {
                App.toast(available && available.reason || 'Звонки недоступны.', 'error');
                return;
            }
            busy = true;
            paintButton();
            try {
                const payload = video === null || video === undefined ? {} : { video: Boolean(video) };
                const data = await App.post(C.urls.callsStart, payload);
                if (data && data.call) applyState(data.call);
            } finally {
                busy = false;
                paintButton();
            }
        }

        async function discard() {
            if (busy) return;
            busy = true;
            paintButton();
            const discardButton = $('call-discard-btn');
            if (discardButton) discardButton.disabled = true;
            try {
                await App.post(C.urls.callsDiscard, {});
                applyState({ status: 'ended' });
            } finally {
                busy = false;
                if (discardButton) discardButton.disabled = false;
                paintButton();
            }
        }

        // Один audio-элемент на весь таб: пока семпл грузится, новая кнопка отменит старую.
        let previewAbort = null;

        async function previewVoice() {
            const voice = ($('voice_name') || {}).value || 'Puck';
            const audio = $('calls-preview-audio');
            const status = $('calls-preview-status');
            const button = $('calls-preview-voice');
            if (!audio) return;
            if (previewAbort) { previewAbort.abort(); }
            previewAbort = new AbortController();
            const url = C.urls.callsVoiceSampleTpl.replace('__VOICE__', encodeURIComponent(voice));
            audio.pause();
            if (status) status.textContent = 'Генерирую семпл голоса…';
            if (button) button.disabled = true;
            try {
                // Первый запрос может идти 2–8 с (Live-сессия); следом Flask отдаёт из кэша.
                const resp = await fetch(url, { signal: previewAbort.signal, cache: 'no-store' });
                if (!resp.ok) {
                    const text = await resp.text().catch(function () { return ''; });
                    throw new Error(text || resp.statusText);
                }
                const blob = await resp.blob();
                audio.src = URL.createObjectURL(blob);
                audio.hidden = false;
                await audio.play().catch(function () { /* autoplay ok */ });
                if (status) status.textContent = 'Голос «' + voice + '»';
            } catch (err) {
                if (err.name !== 'AbortError') {
                    App.toast('Не удалось прослушать голос: ' + (err.message || err), 'error');
                    if (status) status.textContent = '';
                }
            } finally {
                if (button) button.disabled = false;
            }
        }

        // Подпись лимитов: на ключ из каталога, остаток на сегодня - сумма по доступным Gemini-ключам.
        function ttsModelLabel(m) {
            const parts = [m.label || m.id];
            if (m.status && m.status !== 'stable') parts.push(m.status);
            if (!m.free || !m.rpd) {
                parts.push('бесплатной квоты нет');
            } else {
                parts.push(m.rpm + '/мин, ' + m.rpd + '/день на ключ');
                if (m.keys) parts.push('сегодня осталось ' + m.remaining_today + ' из ' + m.limit_today + ' (ключей: ' + m.keys + ')');
            }
            if (m.note) parts.push(m.note);
            return parts.join(' · ');
        }

        async function loadTtsModels() {
            const select = $('voice_tts_model');
            if (!select || select.dataset.loaded) return;
            select.dataset.loaded = '1';
            try {
                const data = await App.get(C.urls.voiceModels);
                const list = (data && data.models) || [];
                const hint = $('voice-tts-hint');
                if (hint && data && data.chain && data.chain.length) {
                    hint.textContent = 'Если у модели кончится квота, озвучка пойдёт дальше по TTS-лестнице ai_router: '
                        + data.chain.join(' → ') + '. Квоты Google считаются на проект, а не на ключ: ключи одного проекта делят лимит.';
                }
                if (!list.length) return;
                const current = select.value || data.default;
                select.innerHTML = '';
                list.forEach(function (m) {
                    const option = document.createElement('option');
                    option.value = m.id;
                    option.textContent = ttsModelLabel(m);
                    if (m.id === current) option.selected = true;
                    select.appendChild(option);
                });
            } catch (err) { /* fallback-option уже стоит */ }
        }

        let liveModelsById = {};

        function updateLiveModelUi() {
            const select = $('calls_live_model');
            if (!select) return;
            const id = select.value || '';
            const meta = liveModelsById[id] || {};
            const isDuplex = Boolean(meta.duplex || id.toLowerCase().indexOf('duplex') !== -1);
            const duplexBox = $('calls-duplex-options');
            if (duplexBox) duplexBox.hidden = !isDuplex;
            const hint = $('calls-live-model-hint');
            if (hint) {
                const bits = [];
                if (meta.note) bits.push(meta.note);
                if (meta.limits && meta.limits.rpd) {
                    bits.push('Лимит бесплатного ключа: ' + meta.limits.rpd + ' сессий/день' + (meta.limits.rpm ? ', ' + meta.limits.rpm + '/мин' : '') + '.');
                }
                if (bits.length) {
                    hint.textContent = bits.join(' ');
                } else if (isDuplex) {
                    hint.textContent = 'Полнодуплексная аудио-видео модель (Live Interactions API): естественные перебивания, параллельная речь, камера и экран 1 FPS.';
                } else {
                    hint.textContent = 'Серии -live, native-audio и полнодуплексная gemini-live-duplex-1 (Live Interactions API с видео и естественными перебиваниями).';
                }
            }
        }

        async function loadLiveModels() {
            const select = $('calls_live_model');
            if (!select || select.dataset.loaded) return;
            select.dataset.loaded = '1';
            try {
                const data = await App.get(C.urls.callsLiveModels);
                const list = (data && data.models) || [];
                if (!list.length) return;
                const current = select.value || data.default;
                select.innerHTML = '';
                liveModelsById = {};
                list.forEach(function (m) {
                    const id = m.id || m.name;
                    liveModelsById[id] = m;
                    const parts = [m.label || id];
                    if (m.duplex) parts.push('full-duplex · видео');
                    if (m.status && m.status !== 'stable') parts.push(m.status);
                    if (m.limits && m.limits.rpd) parts.push(m.limits.rpd + '/день');
                    const option = document.createElement('option');
                    option.value = id;
                    option.textContent = parts.join(' · ');
                    if (id === current) option.selected = true;
                    select.appendChild(option);
                });
                updateLiveModelUi();
            } catch (err) { /* fallback-option уже стоит */ }
        }

        function init() {
            fetchAvailability();
            fetchState();
            // Защита от потерянного SSE: раз в 15 с проверяем серверный state.
            // Если звонок где-то повис в UI - здесь он уйдёт в idle.
            setInterval(fetchState, 15000);
            const button = $('call-btn');
            if (button) button.addEventListener('click', toggleCall);
            const videoBtn = $('video-call-btn');
            if (videoBtn) videoBtn.addEventListener('click', function () {
                if (!busy && !isInCall()) startOutgoing(true);
            });
            const liveModelSelect = $('calls_live_model');
            if (liveModelSelect) liveModelSelect.addEventListener('change', updateLiveModelUi);
            const discardButton = $('call-discard-btn');
            if (discardButton) discardButton.addEventListener('click', discard);
            const previewButton = $('calls-preview-voice');
            if (previewButton) previewButton.addEventListener('click', previewVoice);
            // Голоса и модели подтягиваем лениво - пользователь редко открывает таб.
            document.querySelectorAll('.tab[data-tab="tab-voice"]').forEach(function (tab) {
                tab.addEventListener('click', function () { loadVoices(); loadTtsModels(); loadLiveModels(); });
            });
        }

        return { init: init, applyState: applyState, refresh: fetchState };
    })();

    /* ==================== Отложенная отправка ==================== */

    const Schedule = (function () {
        const STATUS = {
            pending: ['Ждёт', ''], sending: ['Пишет', 'warn'], auto: ['Авто-режим', 'ok'],
            leaving: ['Прощается', 'warn'], done: ['Готово', 'ok'], failed: ['Ошибка', 'err'],
            cancelled: ['Отменено', ''], missed: ['Пропущено', 'err']
        };
        const ACTIVE = ['pending', 'sending', 'auto', 'leaving'];
        const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
        let tasks = [];
        let pendingWhisper = null;
        let kind = 'send';
        /* «Сейчас» - точное время нажатия «Запланировать», а не минута в поле. */
        let leaveNow = false;

        function esc(s) {
            return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return ESCAPES[c]; });
        }

        function when(epoch) {
            if (!epoch) return '';
            const d = new Date(epoch * 1000);
            const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
            if (d.toDateString() === new Date().toDateString()) return 'сегодня ' + time;
            return d.toLocaleDateString([], { day: 'numeric', month: 'short' }) + ' ' + time;
        }

        /* datetime-local без пояса браузер читает как местное время. */
        function toEpoch(value) {
            if (!value) return null;
            const t = new Date(value).getTime();
            return isNaN(t) ? null : t / 1000;
        }

        function isActive(t) { return ACTIVE.indexOf(t.status) >= 0; }

        function sortTasks() {
            const active = tasks.filter(isActive)
                .sort(function (a, b) { return (a.run_at || 0) - (b.run_at || 0); });
            const finished = tasks.filter(function (t) { return !isActive(t); })
                .sort(function (a, b) { return (b.updated_at || 0) - (a.updated_at || 0); });
            tasks = active.concat(finished);
        }

        function renderWhisper() {
            const box = $('whisper-active-box');
            const textEl = $('whisper-active-text');
            if (!box || !textEl) return;
            if (pendingWhisper && pendingWhisper.text) {
                box.hidden = false;
                textEl.textContent = pendingWhisper.text;
            } else {
                box.hidden = true;
                textEl.textContent = '';
            }
        }

        function render() {
            const count = tasks.filter(isActive).length + (pendingWhisper && pendingWhisper.text ? 1 : 0);
            const badge = $('schedule-count');
            if (badge) { badge.hidden = !count; badge.textContent = String(count); }
            renderWhisper();
            const list = $('schedule-list');
            if (!list) return;
            if (!tasks.length) {
                list.innerHTML = '<div class="field-hint">Пока нет отложенных отправок.</div>';
                return;
            }
            list.innerHTML = tasks.map(function (t) {
                const st = STATUS[t.status] || [t.status, ''];
                const leaveOnly = t.kind === 'leave';
                const parts = ['<b>' + esc(when(leaveOnly ? t.leave_at : t.run_at)) + '</b>'];
                const text = leaveOnly ? t.leave_prompt : t.prompt;
                if (leaveOnly) {
                    parts.push('только уход');
                } else if (t.start_auto) {
                    parts.push(t.leave_enabled ? 'авто-режим до ' + esc(when(t.leave_at)) : 'затем авто-режим');
                }
                const id = esc(t.id);
                const actions = [];
                if (t.status === 'pending') {
                    actions.push('<button type="button" class="btn btn-sm" data-act="cancel" data-id="' + id + '">Отменить</button>');
                } else if (t.status === 'auto') {
                    actions.push('<button type="button" class="btn btn-sm" data-act="cancel" data-id="' + id +
                                 '" title="Не прощаться и не выключать авто-режим">Не уходить</button>');
                }
                if (t.status !== 'sending' && t.status !== 'leaving') {
                    actions.push('<button type="button" class="btn btn-sm btn-danger" data-act="delete" data-id="' + id + '">Удалить</button>');
                }
                return '<div class="schedule-item">' +
                    '<div class="schedule-item-main">' +
                    '<div class="schedule-item-top"><span class="badge ' + st[1] + '">' + esc(st[0]) + '</span> ' +
                    parts.join(' · ') + '</div>' +
                    (text ? '<div class="schedule-item-prompt">' + esc(text) + '</div>' : '') +
                    (t.note ? '<div class="field-hint">' + esc(t.note) + '</div>' : '') +
                    '</div>' +
                    '<div class="schedule-item-actions">' + actions.join('') + '</div>' +
                    '</div>';
            }).join('');
        }

        function load() {
            const pTasks = App.get(C.urls.scheduled).then(function (data) {
                if (!data) return;
                tasks = data.tasks || [];
                sortTasks();
            });
            const pWhisper = C.urls.whisper ? App.get(C.urls.whisper).then(function (data) {
                if (data) pendingWhisper = data.whisper || null;
            }) : Promise.resolve();
            return Promise.all([pTasks, pWhisper]).then(function () { render(); });
        }

        function receive(data) {
            const task = data && data.task;
            if (!task || Number(task.chat_id) !== Number(C.id)) return;
            tasks = tasks.filter(function (t) { return t.id !== task.id; });
            if (!data.removed) tasks.push(task);
            sortTasks();
            render();
        }

        function receiveWhisper(data) {
            if (!data || Number(data.chat_id) !== Number(C.id)) return;
            pendingWhisper = data.whisper || null;
            render();
        }

        function syncFields() {
            const auto = $('schedule-auto').checked;
            $('schedule-leave-block').hidden = !auto;
            $('schedule-leave-fields').hidden = !(auto && $('schedule-leave').checked);
        }

        /* Время ухода по умолчанию - через два часа после отправки. */
        function suggestLeave() {
            const runAt = toEpoch($('schedule-at').value);
            const leaveAt = toEpoch($('schedule-leave-at').value);
            if (runAt !== null && (leaveAt === null || leaveAt <= runAt)) {
                $('schedule-leave-at').value = fmtLocal(new Date((runAt + 2 * 3600) * 1000));
            }
        }

        function setKind(value) {
            kind = (value === 'leave' || value === 'whisper') ? value : 'send';
            document.querySelectorAll('#schedule-kind button').forEach(function (b) {
                b.classList.toggle('active', b.dataset.kind === kind);
            });
            $('schedule-send-fields').hidden = kind !== 'send';
            $('schedule-leave-only').hidden = kind !== 'leave';
            if ($('schedule-whisper-fields')) $('schedule-whisper-fields').hidden = kind !== 'whisper';
            $('schedule-create').textContent = kind === 'leave' ? 'Запланировать уход'
                : (kind === 'whisper' ? 'Прошептать' : 'Запланировать');
        }

        function open() {
            const at = toEpoch($('schedule-at').value);
            if (at === null || at * 1000 < Date.now()) {
                $('schedule-at').value = fmtLocal(new Date(Date.now() + 30 * 60 * 1000));
            }
            const leaveAt = toEpoch($('schedule-leave-only-at').value);
            if (!leaveNow && (leaveAt === null || leaveAt * 1000 < Date.now())) {
                $('schedule-leave-only-at').value = fmtLocal(new Date(Date.now() + 60 * 60 * 1000));
            }
            suggestLeave();
            syncFields();
            App.openModal('schedule-modal');
            load();
        }

        function createLeave() {
            const leaveAt = leaveNow ? Date.now() / 1000 : toEpoch($('schedule-leave-only-at').value);
            if (leaveAt === null) { App.toast('Укажите время ухода.', 'error'); return; }
            const button = $('schedule-create');
            button.disabled = true;
            App.postJSON(C.urls.scheduled, {
                kind: 'leave',
                leave_at: leaveAt,
                leave_prompt: $('schedule-leave-only-prompt').value
            }).then(function (data) {
                button.disabled = false;
                if (!data) return;
                leaveNow = false;
                if (data.task) receive({ task: data.task });
            });
        }

        function createWhisper() {
            const input = $('whisper-text');
            const text = (input && input.value || '').trim();
            if (!text) { App.toast('Напишите, что прошептать нейросети.', 'error'); return; }
            const sendNow = Boolean($('whisper-send-now') && $('whisper-send-now').checked);
            const button = $('schedule-create');
            button.disabled = true;
            App.postJSON(C.urls.whisper, { text: text, send_now: sendNow }).then(function (data) {
                button.disabled = false;
                if (!data) return;
                pendingWhisper = data.whisper || null;
                if (input) input.value = '';
                render();
            });
        }

        function clearWhisper() {
            const btn = $('whisper-clear-btn');
            if (btn) btn.disabled = true;
            App.post(C.urls.whisperClear, {}).then(function (data) {
                if (btn) btn.disabled = false;
                if (!data) return;
                pendingWhisper = null;
                render();
            });
        }

        function create() {
            if (kind === 'leave') { createLeave(); return; }
            if (kind === 'whisper') { createWhisper(); return; }
            const runAt = toEpoch($('schedule-at').value);
            if (runAt === null) { App.toast('Укажите время отправки.', 'error'); return; }
            const auto = $('schedule-auto').checked;
            const leave = auto && $('schedule-leave').checked;
            const payload = {
                run_at: runAt,
                prompt: $('schedule-prompt').value,
                start_auto: auto,
                leave_enabled: leave,
                leave_at: leave ? toEpoch($('schedule-leave-at').value) : null,
                leave_prompt: leave ? $('schedule-leave-prompt').value : ''
            };
            if (leave && payload.leave_at === null) { App.toast('Укажите время ухода.', 'error'); return; }
            const button = $('schedule-create');
            button.disabled = true;
            App.postJSON(C.urls.scheduled, payload).then(function (data) {
                button.disabled = false;
                if (!data) return;
                $('schedule-prompt').value = '';
                if (data.task) receive({ task: data.task });
            });
        }

        function act(button) {
            if (button.dataset.act === 'delete' && !confirm('Удалить задачу из списка?')) return;
            const url = C.urls.scheduled + '/' + encodeURIComponent(button.dataset.id) + '/' + button.dataset.act;
            button.disabled = true;
            App.post(url, {}).then(function () { load(); });
        }

        function init() {
            if (!$('schedule-btn') || !$('schedule-modal')) return;
            $('schedule-btn').addEventListener('click', open);
            $('schedule-create').addEventListener('click', create);
            $('schedule-auto').addEventListener('change', syncFields);
            $('schedule-leave').addEventListener('change', function () { suggestLeave(); syncFields(); });
            $('schedule-at').addEventListener('change', suggestLeave);
            $('schedule-kind').addEventListener('click', function (event) {
                const button = event.target.closest('button[data-kind]');
                if (button) setKind(button.dataset.kind);
            });
            $('schedule-leave-now').addEventListener('click', function () {
                leaveNow = true;
                $('schedule-leave-only-at').value = fmtLocal(new Date());
            });
            $('schedule-leave-only-at').addEventListener('input', function () { leaveNow = false; });
            $('schedule-list').addEventListener('click', function (event) {
                const button = event.target.closest('button[data-act]');
                if (button) act(button);
            });
            if ($('whisper-clear-btn')) $('whisper-clear-btn').addEventListener('click', clearWhisper);
            load();
        }

        return { init: init, load: load, receive: receive, receiveWhisper: receiveWhisper };
    })();

    /* ==================== Запуск ==================== */

    document.addEventListener('DOMContentLoaded', function () {
        AutoActivity.init(C);
        setAutoStatus(C.autoStatus);
        Scattered.applyStatus(C.scattered);
        Scattered.initModalSync();
        scrollToBottom(false);
        loadMedia();
        initModels();
        initModelCombo();
        initStickers();
        initImages();
        initExport();
        Schedule.init();
        KeyManager.init();
        Calls.init();
        connect();
        historyPoll = setInterval(function () { reloadHistory(); }, 5000);
        document.addEventListener('visibilitychange', function () {
            if (!document.hidden) { reloadHistory(); loadMedia(); AutoActivity.refresh(); }
            else clearTimeout(reloadTimer);
        });
        window.addEventListener('pagehide', function () {
            pagePaused = true; clearInterval(historyPoll); clearTimeout(reloadTimer); clearTimeout(reconnectTimer);
            if (source) source.close();
        });
        window.addEventListener('pageshow', function () {
            if (!pagePaused) return;
            pagePaused = false; connect(); reloadHistory(); loadMedia();
            historyPoll = setInterval(function () { reloadHistory(); }, 5000);
        });

        $('reload-history').addEventListener('click', function () { reloadHistory({ force: true }); });
        $('limit-input').addEventListener('change', function () { reloadHistory({ force: true }); });
        $('auto-toggle').addEventListener('click', toggleAuto);
        $('generate-btn').addEventListener('click', generate);
        $('send-btn').addEventListener('click', send);

        const reply = $('reply-text');
        reply.addEventListener('input', function () {
            $('send-btn').disabled = !this.value.trim();
        });
        reply.addEventListener('keydown', function (e) {
            // Ctrl+Enter отправляет - привычно и не мешает переносам строк.
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); send(); }
        });

        $('character-select').addEventListener('change', function () { selectCharacter(this.value); });

        const openCharacter = $('open-character');
        if (openCharacter) openCharacter.addEventListener('click', function () { App.openModal('character-modal'); });
        $('open-new-character').addEventListener('click', function () { App.openModal('new-character-modal'); });
        const saveCharacterBtn = $('save-character');
        if (saveCharacterBtn) saveCharacterBtn.addEventListener('click', saveCharacter);
        const openCopyCharacter = $('open-copy-character');
        if (openCopyCharacter) openCopyCharacter.addEventListener('click', function () { App.openModal('copy-character-modal'); });
        const copyCharacterBtn = $('copy-character');
        if (copyCharacterBtn) copyCharacterBtn.addEventListener('click', copyCharacter);
        const deleteCharacterBtn = $('delete-character');
        if (deleteCharacterBtn) deleteCharacterBtn.addEventListener('click', deleteCharacter);
        $('create-character').addEventListener('click', createCharacter);
        const openDraft = $('open-character-draft');
        if (openDraft) openDraft.addEventListener('click', openCharacterDraft);
        const draftButton = $('draft-character');
        if (draftButton) draftButton.addEventListener('click', draftCharacter);

        $('open-settings').addEventListener('click', function () { App.openModal('settings-modal'); });
        initFallbackEditor();
        initMemoryChainEditor();
        initLexiconEditor();
        $('open-stickers').addEventListener('click', function () { App.openModal('sticker-modal'); });
        const openImages = $('open-images');
        if (openImages) openImages.addEventListener('click', function () { App.openModal('image-modal'); });
        $('open-keys').addEventListener('click', function () { KeyManager.open(); });

        $('save-settings-chat').addEventListener('click', function () { saveSettings('save_for_chat'); });
        $('save-settings-default').addEventListener('click', function () { saveSettings('save_for_chat_and_default'); });
        $('reset-settings').addEventListener('click', async function () {
            if (!confirm('Сбросить настройки этого чата к значениям персонажа по умолчанию?')) return;
            const data = await App.post(C.urls.resetSettings, {});
            if (data) setTimeout(function () { window.location.reload(); }, 600);
        });

        document.querySelectorAll('.preset').forEach(function (button) {
            button.addEventListener('click', function () { applyPreset(this.dataset.preset); });
        });

        $('update-memory').addEventListener('click', async function () {
            if (!C.hasCharacter) { App.toast('Сначала выберите персонажа.', 'warning'); return; }
            if (!confirm('Проанализировать недавние сообщения и дописать их суть в память персонажа?')) return;
            this.disabled = true;
            const data = await App.post(C.urls.updateMemory, {});
            this.disabled = false;
            // Модалка персонажа отрисована при загрузке - подставляем свежую память сами.
            if (data && data.memory_prompt) setMemoryText(data.memory_prompt);
        });

        // Ползунок «игнорировать всё медиа» гасит переключатели типов.
        const ignoreAll = $('ignore_all_media');
        if (ignoreAll) {
            const sync = function () {
                const types = $('media-types');
                types.style.opacity = ignoreAll.checked ? '.45' : '1';
                types.querySelectorAll('input').forEach(function (i) { i.disabled = ignoreAll.checked; });
            };
            ignoreAll.addEventListener('change', sync);
            sync();
        }
    });
})();
