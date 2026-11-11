/* Гайд по интерфейсу: меню сценариев и пошаговая подсветка.

   Шаг подсвечивает элемент и либо объясняет его (кнопка «Дальше»), либо ждёт,
   пока пользователь сам нажмёт подсвеченное (action). Сам гайд ничего не жмёт,
   кроме одного: при шаге назад и после перезагрузки он возвращает нужное окно и
   вкладку. Прогресс хранится в sessionStorage, поэтому переход в чат и
   перезагрузка страницы тур не обрывают. Сценарии - в guide_scenarios.js.

   Поля шага:
     target       селектор или функция → элемент; без него - карточка по центру
     also         селекторы, которые подсвечиваются вместе с target (выпадающий список)
     action       'click' | 'change' - ждать действия пользователя внутри подсветки
     actionTarget засчитывать только клик по такому элементу внутри подсветки
     optional     у шага с action есть «Пропустить»; skipTo - id шага, куда пропускать
     reload       действие перезагружает страницу: ждём перезагрузку, а не идём дальше
     modal, tab   окно и вкладка, в которых живёт шаг
     page         'index' | 'chat'; на другой странице шаг пропускается
     when(ctx)    пропустить шаг, если вернёт false
     wait, waitText  сколько ждать появления элемента и что писать, пока ждём
     inside       'top' | 'bottom' - куда ставить подсказку, если элемент на весь экран
     focus        поставить курсор в поле внутри подсветки */

const Guide = (function () {
    'use strict';

    const RUN_KEY = 'teeka-guide-run';
    const DONE_KEY = 'teeka-guide-done';
    const OFFER_KEY = 'teeka-guide-offered';
    const PAGE = window.CHAT ? 'chat' : 'index';
    const PAD = 6;
    const GAP = 12;
    const EDGE = 12;
    const DEFAULT_WAIT = 1200;

    // Окно открываем той же кнопкой, что и пользователь: некоторые при открытии подгружают данные.
    const MODAL_OPENERS = {
        'settings-modal': '#open-settings',
        'character-modal': '#open-character',
        'new-character-modal': '#open-new-character',
        'sticker-modal': '#open-stickers',
        'image-modal': '#open-images',
        'keys-modal': '#open-keys',
        'export-modal': '#open-export',
        'instances-modal': '#instances-open',
        'gemini-limits-modal': '[data-open-gemini-limits]'
    };

    let run = null;
    let ui = null;
    let frame = 0;

    function scenarios() { return window.GUIDE_SCENARIOS || []; }

    function findScenario(id) {
        return scenarios().find(function (s) { return s.id === id; }) || null;
    }

    function availability(scenario) {
        return scenario.available ? scenario.available(PAGE) : true;
    }

    /* ---------------------- Хранилище ---------------------- */

    function storageGet(storage, key) {
        try { return storage.getItem(key); } catch (e) { return null; }
    }

    function storageSet(storage, key, value) {
        try {
            if (value === null) storage.removeItem(key); else storage.setItem(key, value);
        } catch (e) { /* приватный режим */ }
    }

    function doneIds() {
        try { return JSON.parse(storageGet(localStorage, DONE_KEY) || '[]'); } catch (e) { return []; }
    }

    function markDone(id) {
        const done = doneIds();
        if (done.indexOf(id) === -1) done.push(id);
        storageSet(localStorage, DONE_KEY, JSON.stringify(done));
    }

    function persist(index) {
        storageSet(sessionStorage, RUN_KEY, JSON.stringify({
            id: run.scenario.id, index: index, startPage: run.startPage
        }));
    }

    /* ---------------------- Элементы ---------------------- */

    function isVisible(el) {
        if (!el || !el.isConnected) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
    }

    function firstVisible(selector) {
        if (!selector) return null;
        const nodes = document.querySelectorAll(selector);
        for (let i = 0; i < nodes.length; i++) if (isVisible(nodes[i])) return nodes[i];
        return null;
    }

    function resolveTarget(step) {
        const el = typeof step.target === 'function' ? step.target() : firstVisible(step.target);
        return isVisible(el) ? el : null;
    }

    function extras(step) {
        const out = [];
        (step.also || []).forEach(function (selector) {
            document.querySelectorAll(selector).forEach(function (el) { if (isVisible(el)) out.push(el); });
        });
        return out;
    }

    function isOpen(modalId) {
        const modal = document.getElementById(modalId);
        return !!(modal && modal.classList.contains('open'));
    }

    /* ---------------------- Шаги ---------------------- */

    function buildSteps(scenario) {
        const steps = scenario.steps.map(function (step) {
            return Object.assign({ page: scenario.page }, step);
        });
        if (scenario.page === 'chat') {
            steps.unshift({
                page: 'index',
                target: function () {
                    const filter = document.getElementById('chat-filter');
                    return filter && filter.closest('.card');
                },
                action: 'click',
                actionTarget: scenario.bridgeTarget || '.chat-item',
                reload: true,
                hint: 'Кликни на чат',
                title: 'Сначала открой чат',
                text: scenario.bridgeText ||
                      '<p>Это делается на странице чата. Кликни на любой чат - гайд продолжится там.</p>' +
                      '<p>Открытый чат станет прочитанным, как в обычном Telegram.</p>'
            });
        }
        return steps;
    }

    function applies(step) {
        if (step.page && step.page !== PAGE) return false;
        return !step.when || step.when({ startPage: run.startPage });
    }

    function nextApplicable(from, dir) {
        for (let i = from; i >= 0 && i < run.steps.length; i += dir) {
            if (applies(run.steps[i])) return i;
        }
        return dir > 0 ? run.steps.length : -1;
    }

    /* Шаги чужой страницы, куда этот проход уже не попадёт, в нумерации не участвуют. */
    function counted(step) {
        return !step.page || step.page === run.startPage || (run.startPage === 'index' && step.page === 'chat');
    }

    function progress() {
        let position = 0;
        let total = 0;
        run.steps.forEach(function (step, i) {
            if (!counted(step)) return;
            total++;
            if (i <= run.index) position++;
        });
        return { position: position, total: total };
    }

    function start(id, index, startPage, resumed) {
        const scenario = findScenario(id);
        if (!scenario || availability(scenario) !== true) return false;
        stop();
        App.closeModal('guide-modal');
        removeOffer();
        run = {
            scenario: scenario,
            steps: buildSteps(scenario),
            index: index || 0,
            startPage: startPage || PAGE,
            resumed: !!resumed,
            token: 0,
            armed: false,
            el: null,
            placement: null
        };
        mount();
        show(run.index, 1);
        return true;
    }

    function resume() {
        let saved = null;
        try { saved = JSON.parse(storageGet(sessionStorage, RUN_KEY) || 'null'); } catch (e) { saved = null; }
        if (!saved) return false;
        if (start(saved.id, saved.index, saved.startPage, true)) return true;
        // Например, сценарий про память привёл в чат, где нет персонажа.
        const scenario = findScenario(saved.id);
        const reason = scenario && availability(scenario);
        if (typeof reason === 'string') App.toast(reason, 'warning');
        storageSet(sessionStorage, RUN_KEY, null);
        return false;
    }

    function stop() {
        if (frame) cancelAnimationFrame(frame);
        frame = 0;
        if (ui) ui.layer.remove();
        ui = null;
        run = null;
        document.body.classList.remove('guide-toasts-top');
        storageSet(sessionStorage, RUN_KEY, null);
    }

    function finish() {
        markDone(run.scenario.id);
        stop();
    }

    async function show(index, dir) {
        if (!run) return;
        const token = ++run.token;
        run.armed = false;
        run.el = null;

        let i = nextApplicable(index, dir);
        if (i < 0) { i = nextApplicable(0, 1); dir = 1; }
        if (i >= run.steps.length) {
            // После перезагрузки на этой странице сценарию может быть нечего показать
            // (ушли назад по истории браузера) - это не прохождение.
            if (run.resumed) stop(); else finish();
            return;
        }
        run.index = i;
        persist(i);

        const step = run.steps[i];
        ui.layer.classList.remove('is-waiting');
        ui.layer.classList.add('is-busy');
        syncContext(step);
        let el = null;
        if (step.target) {
            el = await waitFor(step, token);
            if (!run || token !== run.token) return;
            // Элемента нет (нет персонажа, режим скрыт) - шаг не про этот случай.
            if (!el) { show(i + dir, dir); return; }
        }

        run.el = el;
        run.placement = null;
        run.resumed = false;
        paint(step, el);
        if (el) reveal(step, el);
        run.armed = !!step.action;
        focusFor(step, el);
    }

    function waitFor(step, token) {
        return new Promise(function (resolve) {
            const started = Date.now();
            const limit = step.wait || DEFAULT_WAIT;
            let waiting = false;
            (function poll() {
                if (!run || token !== run.token) { resolve(null); return; }
                const el = resolveTarget(step);
                if (el) { resolve(el); return; }
                const elapsed = Date.now() - started;
                if (elapsed >= limit) { resolve(null); return; }
                if (!waiting && step.waitText && elapsed > 400) {
                    waiting = true;
                    paintWaiting(step);
                }
                setTimeout(poll, 120);
            })();
        });
    }

    /* Возвращает окно и вкладку, в которых живёт шаг. Лишние окна закрывает. */
    function syncContext(step) {
        const want = step.modal || null;
        document.querySelectorAll('.modal.open').forEach(function (modal) {
            if (modal.id !== want) App.closeModal(modal.id);
        });
        if (want && !isOpen(want)) {
            const opener = firstVisible(MODAL_OPENERS[want]);
            if (opener) opener.click();
        }
        if (step.tab) {
            const tab = document.querySelector('.tab[data-tab="' + step.tab + '"]');
            if (tab && !tab.classList.contains('active')) tab.click();
        }
    }

    function advance() {
        show(run.index + 1, 1);
    }

    function indexOfId(id) {
        const i = run.steps.findIndex(function (s) { return s.id === id; });
        return i === -1 ? run.index + 1 : i;
    }

    /* Действие пользователя внутри подсветки: клик или выбор в списке. */
    function onUserAction(e) {
        if (!run || !run.armed || !run.el) return;
        if (ui && ui.layer.contains(e.target)) return;
        const step = run.steps[run.index];
        if (step.action !== e.type) return;
        const zone = step.actionTarget ? e.target.closest(step.actionTarget) : e.target;
        if (!zone) return;
        const areas = [run.el].concat(extras(step));
        if (!areas.some(function (area) { return area.contains(zone); })) return;

        const next = run.index + 1;
        // Сохраняем до того, как клик уведёт на другую страницу.
        persist(next);
        // Перезагрузки может не случиться (пустое имя, ошибка сервера) - тогда шаг можно повторить.
        if (step.reload) return;
        run.armed = false;
        const token = run.token;
        setTimeout(function () {
            if (run && run.token === token) show(next, 1);
        }, 150);
    }

    /* ---------------------- Отрисовка ---------------------- */

    function mount() {
        const layer = document.createElement('div');
        layer.className = 'guide-layer';
        layer.innerHTML =
            '<div class="guide-hole"></div>' +
            '<div class="guide-block"></div><div class="guide-block"></div>' +
            '<div class="guide-block"></div><div class="guide-block"></div>' +
            '<div class="guide-pop" role="dialog" aria-labelledby="guide-pop-title">' +
                '<div class="guide-progress"><span></span></div>' +
                '<div class="guide-pop-body">' +
                    '<div class="guide-pop-head">' +
                        '<span class="guide-pop-scn"></span>' +
                        '<button type="button" class="guide-pop-close" data-guide-act="close" ' +
                                'aria-label="Закрыть гайд" title="Закрыть гайд (Esc)">✕</button>' +
                    '</div>' +
                    '<div class="guide-pop-title" id="guide-pop-title"></div>' +
                    '<div class="guide-pop-text" aria-live="polite"></div>' +
                    '<div class="guide-pop-hint"></div>' +
                    '<div class="guide-pop-foot">' +
                        '<span class="guide-pop-count"></span>' +
                        '<span class="guide-pop-btns">' +
                            '<button type="button" class="btn btn-sm" data-guide-act="back">Назад</button>' +
                            '<button type="button" class="btn btn-sm" data-guide-act="skip">Пропустить</button>' +
                            '<button type="button" class="btn btn-sm btn-primary" data-guide-act="next">Дальше</button>' +
                        '</span>' +
                    '</div>' +
                '</div>' +
            '</div>';
        document.body.appendChild(layer);

        const pick = function (selector) { return layer.querySelector(selector); };
        ui = {
            layer: layer,
            hole: pick('.guide-hole'),
            blocks: Array.prototype.slice.call(layer.querySelectorAll('.guide-block')),
            pop: pick('.guide-pop'),
            bar: pick('.guide-progress > span'),
            scenario: pick('.guide-pop-scn'),
            title: pick('.guide-pop-title'),
            text: pick('.guide-pop-text'),
            hint: pick('.guide-pop-hint'),
            count: pick('.guide-pop-count'),
            back: pick('[data-guide-act="back"]'),
            skip: pick('[data-guide-act="skip"]'),
            next: pick('[data-guide-act="next"]')
        };
        layer.addEventListener('click', onLayerClick);
        frame = requestAnimationFrame(tick);
    }

    function onLayerClick(e) {
        const button = e.target.closest('[data-guide-act]');
        if (button && run) {
            const act = button.dataset.guideAct;
            if (act === 'close') stop();
            else if (act === 'back') show(run.index - 1, -1);
            else if (act === 'skip') {
                const step = run.steps[run.index];
                show(step.skipTo ? indexOfId(step.skipTo) : run.index + 1, 1);
            } else if (act === 'next') advance();
            return;
        }
        // Клик мимо подсветки: встряхиваем подсказку, чтобы было видно, где продолжать.
        if (e.target.classList.contains('guide-block')) {
            ui.pop.classList.remove('nudge');
            void ui.pop.offsetWidth;
            ui.pop.classList.add('nudge');
        }
    }

    function actionHint(step) {
        if (step.hint) return step.hint;
        if (step.reload) return 'Нажми - страница перезагрузится, гайд продолжит сам';
        return step.action === 'change' ? 'Выбери вариант в подсвеченном списке' : 'Нажми на подсвеченное';
    }

    function paintFrame(step) {
        ui.scenario.textContent = run.scenario.title;
        ui.title.textContent = step.title || '';
        const p = progress();
        ui.count.textContent = p.position + ' из ' + p.total;
        ui.bar.style.width = (p.total ? p.position / p.total * 100 : 100) + '%';
        ui.back.hidden = nextApplicable(run.index - 1, -1) < 0;
    }

    function paint(step, el) {
        const layer = ui.layer;
        layer.classList.remove('is-waiting', 'is-busy');
        layer.classList.toggle('is-action', !!(el && step.action));
        paintFrame(step);

        ui.text.innerHTML = step.text || '';
        const hint = step.action ? actionHint(step) : '';
        ui.hint.textContent = hint;
        ui.hint.hidden = !hint;

        const last = nextApplicable(run.index + 1, 1) >= run.steps.length;
        ui.skip.hidden = !(step.action && step.optional);
        ui.next.hidden = !!step.action;
        ui.next.textContent = last ? 'Готово' : 'Дальше';
    }

    function paintWaiting(step) {
        ui.layer.classList.add('is-waiting');
        ui.layer.classList.remove('is-action', 'is-busy');
        paintFrame(step);
        ui.text.textContent = step.waitText;
        ui.hint.hidden = true;
        ui.next.hidden = true;
        ui.skip.hidden = false;
    }

    function focusFor(step, el) {
        if (step.focus && el) {
            const field = el.matches('input, textarea, select') ? el : el.querySelector('input, textarea, select');
            if (field) { field.focus({ preventScroll: true }); return; }
        }
        if (!ui.next.hidden) ui.next.focus({ preventScroll: true });
    }

    function scrollerOf(el) {
        for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (/(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 1) return node;
        }
        return null;
    }

    /* Прокручивает так, чтобы подсветка (элемент вместе с also) была видна целиком, а если
       не влезает - хотя бы её верх. Мгновенно: пока идёт плавная прокрутка, подсветки не видно. */
    function reveal(step, el) {
        const clip = clipFor(el, document.documentElement.clientWidth, document.documentElement.clientHeight);
        let top = Infinity;
        let bottom = -Infinity;
        [el].concat(extras(step)).forEach(function (node) {
            const r = node.getBoundingClientRect();
            top = Math.min(top, r.top);
            bottom = Math.max(bottom, r.bottom);
        });
        if (top >= clip.top && bottom <= clip.bottom) return;
        const room = clip.bottom - clip.top;
        const wanted = bottom - top > room - 16 ? clip.top + 8 : clip.top + (room - (bottom - top)) / 2;
        const scroller = scrollerOf(el);
        if (scroller) scroller.scrollTop += top - wanted;
        else window.scrollBy(0, top - wanted);
    }

    /* Видимая область элемента: окно минус липкая шапка минус обрезающие контейнеры. */
    function clipFor(el, vw, vh) {
        const clip = { left: 0, top: 0, right: vw, bottom: vh };
        if (!el.closest('.topbar, .modal')) {
            const bar = document.querySelector('.topbar');
            if (bar) clip.top = Math.max(0, bar.getBoundingClientRect().bottom);
        }
        for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
            const r = node.getBoundingClientRect();
            clip.left = Math.max(clip.left, r.left);
            clip.top = Math.max(clip.top, r.top);
            clip.right = Math.min(clip.right, r.right);
            clip.bottom = Math.min(clip.bottom, r.bottom);
        }
        return clip;
    }

    function intersect(a, b) {
        const box = {
            left: Math.max(a.left, b.left), top: Math.max(a.top, b.top),
            right: Math.min(a.right, b.right), bottom: Math.min(a.bottom, b.bottom)
        };
        return box.right > box.left && box.bottom > box.top ? box : null;
    }

    /* Видимая часть элемента: без того, что прокручено за край своего контейнера. */
    function visiblePart(el, vw, vh) {
        const r = el.getBoundingClientRect();
        return intersect({ left: r.left, top: r.top, right: r.right, bottom: r.bottom }, clipFor(el, vw, vh));
    }

    function spotlight(step, vw, vh) {
        let box = null;
        [run.el].concat(extras(step)).forEach(function (node) {
            const x = visiblePart(node, vw, vh);
            if (!x) return;
            box = box ? {
                left: Math.min(box.left, x.left), top: Math.min(box.top, x.top),
                right: Math.max(box.right, x.right), bottom: Math.max(box.bottom, x.bottom)
            } : x;
        });
        if (!box) return null;
        return intersect({
            left: box.left - PAD, top: box.top - PAD, right: box.right + PAD, bottom: box.bottom + PAD
        }, { left: 0, top: 0, right: vw, bottom: vh });
    }

    function place(node, left, top, width, height) {
        node.style.left = left + 'px';
        node.style.top = top + 'px';
        node.style.width = Math.max(0, width) + 'px';
        node.style.height = Math.max(0, height) + 'px';
    }

    function tick() {
        frame = requestAnimationFrame(tick);
        if (run && ui) layout();
    }

    function layout() {
        const vw = document.documentElement.clientWidth;
        const vh = document.documentElement.clientHeight;
        const step = run.steps[run.index];
        const waiting = ui.layer.classList.contains('is-waiting');
        if (run.el && !run.el.isConnected) run.el = resolveTarget(step);

        const rect = run.el && !waiting ? spotlight(step, vw, vh) : null;
        ui.layer.classList.toggle('no-spot', !rect);
        // Уведомления лежат выше гайда и в углу, где у модалок кнопки «Сохранить», - уводим их от подсветки.
        document.body.classList.toggle('guide-toasts-top', !!rect && (rect.top + rect.bottom) / 2 > vh / 2);
        const b = ui.blocks;
        if (rect) {
            place(ui.hole, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top);
            place(b[0], 0, 0, vw, rect.top);
            place(b[1], 0, rect.bottom, vw, vh - rect.bottom);
            place(b[2], 0, rect.top, rect.left, rect.bottom - rect.top);
            place(b[3], rect.right, rect.top, vw - rect.right, rect.bottom - rect.top);
        } else {
            // Дырка нулевого размера: тень от неё затемняет весь экран.
            place(ui.hole, vw / 2, vh / 2, 0, 0);
            place(b[0], 0, 0, vw, vh);
            place(b[1], 0, 0, 0, 0);
            place(b[2], 0, 0, 0, 0);
            place(b[3], 0, 0, 0, 0);
        }
        placePop(step, rect, waiting, vw, vh);
    }

    function placePop(step, rect, waiting, vw, vh) {
        const w = ui.pop.offsetWidth;
        const h = ui.pop.offsetHeight;
        let x;
        let y;
        if (waiting) {
            x = EDGE;
            y = vh - h - EDGE;
        } else if (!rect) {
            x = (vw - w) / 2;
            y = (vh - h) / 2;
        } else {
            const fits = {
                bottom: rect.bottom + GAP + h <= vh - EDGE,
                top: rect.top - GAP - h >= EDGE,
                right: rect.right + GAP + w <= vw - EDGE,
                left: rect.left - GAP - w >= EDGE
            };
            const order = ['bottom', 'top', 'right', 'left'];
            const anySide = order.some(function (side) { return fits[side]; });
            // Не прыгаем с места на место, пока выбранная сторона ещё подходит.
            const keep = run.placement && (run.placement === 'inside' ? !anySide : fits[run.placement]);
            if (!keep) run.placement = order.find(function (side) { return fits[side]; }) || 'inside';

            const cx = (rect.left + rect.right) / 2;
            const cy = (rect.top + rect.bottom) / 2;
            if (run.placement === 'bottom') { x = cx - w / 2; y = rect.bottom + GAP; }
            else if (run.placement === 'top') { x = cx - w / 2; y = rect.top - GAP - h; }
            else if (run.placement === 'right') { x = rect.right + GAP; y = cy - h / 2; }
            else if (run.placement === 'left') { x = rect.left - GAP - w; y = cy - h / 2; }
            else {
                x = rect.right - w - GAP;
                y = step.inside === 'top' ? rect.top + GAP : rect.bottom - h - GAP;
            }
        }
        x = Math.max(EDGE, Math.min(x, vw - w - EDGE));
        y = Math.max(EDGE, Math.min(y, vh - h - EDGE));
        ui.pop.style.left = Math.round(x) + 'px';
        ui.pop.style.top = Math.round(y) + 'px';
    }

    /* ---------------------- Меню ---------------------- */

    function node(tag, className, text) {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    function buildMenu() {
        const modal = node('div', 'modal');
        modal.id = 'guide-modal';
        modal.innerHTML =
            '<div class="modal-box guide-menu" role="dialog" aria-labelledby="guide-menu-title">' +
                '<div class="modal-head">' +
                    '<h2 id="guide-menu-title">Гайд</h2>' +
                    '<button type="button" class="btn btn-icon" data-close-modal="guide-modal" aria-label="Закрыть">✕</button>' +
                '</div>' +
                '<div class="modal-body">' +
                    '<p class="guide-menu-intro">Выбери, с чем разобраться. Я подсвечу, куда нажимать, и объясню, ' +
                    'зачем это нужно. Нажимать будешь сам - так быстрее запоминается. Выйти можно в любой момент: ' +
                    'крестик или Esc.</p>' +
                    '<div id="guide-menu-featured"></div>' +
                    '<div class="section-title">Как сделать</div>' +
                    '<div class="guide-list" id="guide-menu-list"></div>' +
                '</div>' +
            '</div>';
        document.body.appendChild(modal);
        modal.addEventListener('click', function (e) {
            const item = e.target.closest('[data-scenario]');
            if (item && !item.disabled) start(item.dataset.scenario);
        });
    }

    function menuItem(scenario, done) {
        const available = availability(scenario);
        const item = node('button', 'guide-item' + (scenario.featured ? ' featured' : ''));
        item.type = 'button';
        item.dataset.scenario = scenario.id;
        item.disabled = available !== true;

        const head = node('span', 'guide-item-head');
        head.appendChild(node('span', 'guide-item-title', scenario.title));
        if (available === true && done.indexOf(scenario.id) !== -1) {
            head.appendChild(node('span', 'guide-item-meta done', 'пройден'));
        } else if (available === true && scenario.page === 'chat' && PAGE !== 'chat') {
            head.appendChild(node('span', 'guide-item-meta', 'начнётся с выбора чата'));
        }
        item.appendChild(head);
        item.appendChild(node('span', 'guide-item-desc', scenario.description));
        if (available !== true) item.appendChild(node('span', 'guide-item-note', available));
        return item;
    }

    function renderMenu() {
        const done = doneIds();
        const featured = document.getElementById('guide-menu-featured');
        const list = document.getElementById('guide-menu-list');
        featured.replaceChildren();
        list.replaceChildren();
        scenarios().forEach(function (scenario) {
            (scenario.featured ? featured : list).appendChild(menuItem(scenario, done));
        });
    }

    function openMenu() {
        if (run) stop();
        storageSet(localStorage, OFFER_KEY, '1');
        removeOffer();
        renderMenu();
        App.openModal('guide-modal');
    }

    /* ---------------------- Первый визит ---------------------- */

    function removeOffer() {
        const card = document.getElementById('guide-offer');
        if (card) card.remove();
    }

    function offer() {
        if (run || storageGet(localStorage, OFFER_KEY)) return;
        const card = node('div', 'guide-offer');
        card.id = 'guide-offer';
        card.setAttribute('role', 'dialog');
        card.setAttribute('aria-labelledby', 'guide-offer-title');
        card.innerHTML =
            '<div class="guide-offer-title" id="guide-offer-title">Первый раз тут?</div>' +
            '<div class="guide-offer-text">Могу показать, что где лежит и зачем оно нужно. Займёт пару минут, ' +
            'выйти можно в любой момент.</div>' +
            '<div class="btn-row">' +
                '<button type="button" class="btn btn-sm btn-primary" data-offer="tour">Показать</button>' +
                '<button type="button" class="btn btn-sm" data-offer="menu">Выбрать тему</button>' +
                '<button type="button" class="btn btn-sm" data-offer="no">Не надо</button>' +
            '</div>';
        card.addEventListener('click', function (e) {
            const button = e.target.closest('[data-offer]');
            if (!button) return;
            storageSet(localStorage, OFFER_KEY, '1');
            card.remove();
            if (button.dataset.offer === 'tour') start('overview');
            else if (button.dataset.offer === 'menu') openMenu();
            else App.toast('Если передумаешь - кнопка «Гайд» справа вверху.', 'info');
        });
        document.body.appendChild(card);
    }

    /* ---------------------- Клавиатура ---------------------- */

    function onKey(e) {
        if (!run || !ui) return;
        if (e.key === 'Escape') { stop(); return; }
        const target = e.target;
        if (target && target.closest && target.closest('input, textarea, select, [contenteditable="true"]')) return;
        if (e.key === 'ArrowRight' && !ui.next.hidden) { e.preventDefault(); advance(); }
        else if (e.key === 'ArrowLeft' && !ui.back.hidden) { e.preventDefault(); show(run.index - 1, -1); }
    }

    document.addEventListener('DOMContentLoaded', function () {
        buildMenu();
        const button = document.getElementById('guide-open');
        if (button) button.addEventListener('click', openMenu);
        document.addEventListener('click', onUserAction, true);
        document.addEventListener('change', onUserAction, true);
        document.addEventListener('keydown', onKey);
        window.addEventListener('resize', function () { if (run) run.placement = null; });
        // chat.js тоже стартует на DOMContentLoaded - даём ему дорисовать страницу.
        setTimeout(function () {
            if (!resume()) setTimeout(offer, 700);
        }, 250);
    });

    return { start: start, open: openMenu };
})();
