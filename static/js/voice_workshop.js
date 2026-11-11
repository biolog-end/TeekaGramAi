/* Мастерская голосов: свои голоса, создание по описанию, клон по записи, библиотека Google.
   Выбранный голос попадает в «Голос голосовых сообщений» модалки настроек;
   в силу он входит после «Сохранить» настроек чата. */

(function () {
    'use strict';

    const C = window.CHAT;
    const $ = function (id) { return document.getElementById(id); };
    const GENDER = { female: 'женский', male: 'мужской', neutral: 'нейтральный' };
    const PITCH = { low: 'низкий', medium: 'средний', high: 'высокий' };
    const KIND = { prompted: 'по описанию', replicated: 'клон' };

    let mine = [];
    let libraryTimer = null;
    let librarySeq = 0;
    let languagesFilled = false;

    function node(tag, className, text) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        if (text != null) element.textContent = text;
        return element;
    }

    function button(text, onClick, extraClass) {
        const element = node('button', 'btn btn-sm' + (extraClass ? ' ' + extraClass : ''), text);
        element.type = 'button';
        element.addEventListener('click', function () { onClick(element); });
        return element;
    }

    function voiceTitle(voice) {
        return voice.name || voice.id;
    }

    function voiceMeta(parts) {
        return parts.filter(Boolean).join(' · ');
    }

    /* ---------- Поле выбора в настройках ---------- */

    function baseVoice() {
        return ($('voice_name') || {}).value || 'Puck';
    }

    function addOption(parent, value, label) {
        const option = node('option', null, label);
        option.value = value;
        parent.appendChild(option);
        return option;
    }

    function renderSelect(current, currentLabel) {
        const select = $('voice_message_voice');
        if (!select) return;
        select.innerHTML = '';
        addOption(select, '', 'Как у персонажа (' + baseVoice() + ')');
        if (mine.length) {
            const group = node('optgroup');
            group.label = 'Мои голоса';
            mine.forEach(function (voice) {
                addOption(group, voice.id, voiceMeta([voiceTitle(voice), KIND[voice.type], GENDER[voice.gender]]));
            });
            select.appendChild(group);
        }
        if (current && !mine.some(function (voice) { return voice.id === current; })) {
            addOption(select, current, currentLabel || current);
        }
        select.value = current;
    }

    async function refresh() {
        const select = $('voice_message_voice');
        const current = select ? select.value : '';
        const data = await App.get(C.urls.voicesCustom + (current ? '?current=' + encodeURIComponent(current) : ''));
        if (!data) return;
        mine = data.voices || [];
        renderSelect(current, data.current_label);
        renderMine();
    }

    function choose(id, label) {
        const select = $('voice_message_voice');
        if (!select) return;
        if (!Array.prototype.some.call(select.options, function (option) { return option.value === id; })) {
            addOption(select, id, label);
        }
        select.value = id;
        renderMine();
        App.closeModal('voice-workshop-modal');
        App.toast('Голос выбран. Сохрани настройки чата, чтобы голосовые зазвучали им.', 'info');
    }

    /* ---------- Пробы ---------- */

    async function play(id, control) {
        const audio = $('vw-audio');
        const label = control ? control.textContent : '';
        if (control) { control.disabled = true; control.textContent = 'Загружаю…'; }
        try {
            const response = await fetch(C.urls.voiceSampleTpl.replace('__VOICE__', encodeURIComponent(id)), { cache: 'no-store' });
            if (!response.ok) {
                const data = await response.json().catch(function () { return {}; });
                throw new Error(data.message || response.statusText);
            }
            audio.src = URL.createObjectURL(await response.blob());
            await audio.play().catch(function () { /* автоплей запрещён: файл всё равно загружен */ });
        } catch (err) {
            App.toast('Не удалось прослушать голос: ' + (err.message || err), 'error');
        } finally {
            if (control) { control.disabled = false; control.textContent = label; }
        }
    }

    function previewSelected(control) {
        const select = $('voice_message_voice');
        if (select && select.value) { play(select.value, control); return; }
        const basePreview = $('calls-preview-voice');
        if (basePreview) basePreview.click();
    }

    /* ---------- Мои голоса ---------- */

    function renderMine() {
        const list = $('vw-mine-list');
        if (!list) return;
        const current = ($('voice_message_voice') || {}).value || '';
        list.innerHTML = '';
        if (!mine.length) {
            list.appendChild(node('div', 'empty', 'Своих голосов пока нет. Создай голос по описанию или подтяни из Google.'));
            return;
        }
        mine.forEach(function (voice) {
            const row = node('div', 'vw-row' + (voice.id === current ? ' vw-current' : ''));
            const main = node('div', 'vw-main');
            const title = node('div', 'vw-title', voiceTitle(voice) + ' ');
            title.appendChild(node('span', 'vw-meta', voiceMeta([KIND[voice.type], GENDER[voice.gender], voice.language,
                voice.key_label && 'ключ ' + voice.key_label, voice.id === current && 'выбран'])));
            main.appendChild(title);
            if (voice.prompt) main.appendChild(node('div', 'vw-desc', voice.prompt));
            const actions = node('div', 'vw-actions');
            actions.appendChild(button('Прослушать', function (control) { play(voice.id, control); }));
            actions.appendChild(button('Выбрать', function () { choose(voice.id, voiceTitle(voice)); }));
            actions.appendChild(button('Удалить', function (control) { removeVoice(voice, control); }, 'btn-danger'));
            row.append(main, actions);
            list.appendChild(row);
        });
    }

    async function removeVoice(voice, control) {
        if (!confirm('Удалить голос «' + voiceTitle(voice) + '» из проекта Google? Вернуть его не получится.')) return;
        control.disabled = true;
        const data = await App.post(C.urls.voiceDeleteTpl.replace('__VOICE__', encodeURIComponent(voice.id)), {});
        control.disabled = false;
        if (!data) return;
        const select = $('voice_message_voice');
        mine = mine.filter(function (item) { return item.id !== voice.id; });
        renderSelect(select && select.value === voice.id ? '' : (select ? select.value : ''));
        renderMine();
    }

    async function sync(control) {
        control.disabled = true;
        const data = await App.post(C.urls.voicesSync, {});
        control.disabled = false;
        if (!data) return;
        mine = data.voices || [];
        const select = $('voice_message_voice');
        renderSelect(select ? select.value : '');
        renderMine();
    }

    /* ---------- По описанию ---------- */

    async function draft(control) {
        const status = $('vw-draft-status');
        control.disabled = true;
        status.textContent = 'Пишу черновик…';
        const data = await App.post(C.urls.voicesDraft, {}, { successToast: false });
        control.disabled = false;
        if (!data) { status.textContent = ''; return; }
        $('vw-description').value = data.description;
        if (data.gender) $('vw-gender').value = data.gender;
        if (!$('vw-name').value.trim() && data.name) $('vw-name').value = data.name;
        status.textContent = data.message || '';
    }

    async function create(control) {
        const label = control.textContent;
        control.disabled = true;
        control.textContent = 'Создаю…';
        const data = await App.post(C.urls.voicesDesign, {
            description: $('vw-description').value,
            name: $('vw-name').value,
            gender: $('vw-gender').value,
            language: $('vw-language').value
        });
        control.disabled = false;
        control.textContent = label;
        if (!data || !data.voice) return;
        mine.unshift(data.voice);
        const select = $('voice_message_voice');
        renderSelect(select ? select.value : '');
        renderMine();
        document.querySelector('#voice-workshop-modal .tab[data-tab="vw-mine"]').click();
        play(data.voice.id);
    }

    /* ---------- Клон по записи ---------- */

    async function cloneVoice(control) {
        const source = $('vw-source').files[0];
        const consent = $('vw-consent').files[0];
        if (!source || !consent) { App.toast('Нужны обе записи: речь и фраза согласия.', 'warning'); return; }
        const form = new FormData();
        form.append('source', source);
        form.append('consent', consent);
        form.append('name', $('vw-clone-name').value);
        const label = control.textContent;
        control.disabled = true;
        control.textContent = 'Клонирую…';
        const data = await App.post(C.urls.voicesClone, form);
        control.disabled = false;
        control.textContent = label;
        if (!data || !data.voice) return;
        mine.unshift(data.voice);
        const select = $('voice_message_voice');
        renderSelect(select ? select.value : '');
        renderMine();
        document.querySelector('#voice-workshop-modal .tab[data-tab="vw-mine"]').click();
    }

    /* ---------- Библиотека Google ---------- */

    function fillLanguages(languages) {
        if (languagesFilled || !languages) return;
        languagesFilled = true;
        const select = $('vw-lib-language');
        languages.forEach(function (code) { addOption(select, code, code); });
    }

    async function loadLibrary() {
        const seq = ++librarySeq;
        const params = new URLSearchParams({
            search: $('vw-lib-search').value, gender: $('vw-lib-gender').value,
            pitch: $('vw-lib-pitch').value, language: $('vw-lib-language').value
        });
        const count = $('vw-lib-count');
        if (!languagesFilled) count.textContent = 'Загружаю каталог Google (первый раз до минуты)…';
        const data = await App.get(C.urls.voicesLibrary + '?' + params.toString());
        if (seq !== librarySeq || !data) return;
        fillLanguages(data.languages);
        const list = $('vw-lib-list');
        list.innerHTML = '';
        const shown = (data.voices || []).length;
        count.textContent = 'Найдено: ' + data.total + (data.total > shown ? ', показаны первые ' + shown : '') + '.';
        (data.voices || []).forEach(function (voice) {
            const row = node('div', 'vw-row');
            const main = node('div', 'vw-main');
            const title = node('div', 'vw-title', (voice.display_name || voice.id) + ' ');
            title.appendChild(node('span', 'vw-meta', voiceMeta([GENDER[voice.gender], PITCH[voice.pitch],
                voice.language_code, voice.accent, voice.persona])));
            main.appendChild(title);
            if (voice.description) main.appendChild(node('div', 'vw-desc', voice.description));
            const actions = node('div', 'vw-actions');
            actions.appendChild(button('Прослушать', function (control) { play(voice.id, control); }));
            actions.appendChild(button('Выбрать', function () {
                choose(voice.id, (voice.display_name || voice.id) + ' · библиотека Google');
            }));
            row.append(main, actions);
            list.appendChild(row);
        });
    }

    function scheduleLibrary() {
        clearTimeout(libraryTimer);
        libraryTimer = setTimeout(loadLibrary, 300);
    }

    /* ---------- Подключение ---------- */

    function init() {
        if (!$('voice-workshop-modal')) return;
        document.querySelectorAll('.tab[data-tab="tab-voice"]').forEach(function (tab) {
            tab.addEventListener('click', refresh);
        });
        const open = $('vw-open');
        if (open) open.addEventListener('click', function () { refresh(); App.openModal('voice-workshop-modal'); });
        const preview = $('vw-preview-selected');
        if (preview) preview.addEventListener('click', function () { previewSelected(preview); });
        const baseSelect = $('voice_name');
        if (baseSelect) baseSelect.addEventListener('change', function () {
            const first = ($('voice_message_voice') || {}).options;
            if (first && first.length) first[0].textContent = 'Как у персонажа (' + baseVoice() + ')';
        });
        $('vw-sync').addEventListener('click', function () { sync($('vw-sync')); });
        $('vw-draft').addEventListener('click', function () { draft($('vw-draft')); });
        $('vw-create').addEventListener('click', function () { create($('vw-create')); });
        $('vw-clone-btn').addEventListener('click', function () { cloneVoice($('vw-clone-btn')); });
        $('vw-lib-search').addEventListener('input', scheduleLibrary);
        ['vw-lib-gender', 'vw-lib-pitch', 'vw-lib-language'].forEach(function (id) {
            $(id).addEventListener('change', loadLibrary);
        });
        document.querySelector('#voice-workshop-modal .tab[data-tab="vw-library"]').addEventListener('click', function () {
            if (!$('vw-lib-list').children.length) loadLibrary();
        });
    }

    document.addEventListener('DOMContentLoaded', init);
})();
