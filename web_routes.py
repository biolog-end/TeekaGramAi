"""Обработчики веб-интерфейса.

Регистрируются в main.py через app.add_url_rule (не Blueprint).

Соглашение: страницы (index, chat_page) отдают HTML, всё остальное - JSON вида
{"status": "success"|"error", "message": "..."}. Раньше почти каждый маршрут делал
redirect на chat_page, из-за чего браузер перезагружал страницу целиком и заново
тянул историю из Telegram. Теперь фронтенд сам обновляет нужный кусок.
"""

from flask import render_template, request, jsonify, Response, stream_with_context, send_file
import json
import logging
import math
import os
import threading
import time
import uuid

import instance_paths
from datetime import datetime, timedelta

import ai_router
import app_state
import events
import presets as presets_module
from settings_manager import (
    load_global_settings,
    get_chat_settings,
    generate_sticker_prompt,
    structure_sticker_data,
    save_chat_settings,
    load_chat_settings,
    save_global_settings,
    DEFAULT_CHAT_SETTINGS
    )
import bot_menu
import character_utils
import decision_gate
import media_shrink
import settings_manager
import model_fallbacks
from character_lexicon import parse_lexicon_rules
# shared_storage.locked больше не нужен: все R-M-W идут через
# character_utils.update_character / settings_manager.update_chat_settings_for,
# внутри которых SQLite сам гарантирует атомарность.
import bot_logic
from bot_logic import send_generated_reply
import auto_control
import scattered_chatting
import scheduled_sends
import whispers

from telegram_utils import (
    get_chats,
    get_chat_info,
    send_plain_message,
    get_formatted_history,
    run_in_telegram_loop,
    get_media_for_message,
    get_avatar,
    get_sticker_preview,
    load_sticker_db,
    cleanup_old_cache_files,
    export_chat_range,
    MEDIA_CACHE_DIR,
    MEDIA_LOADING_MESSAGE,
)
import sticker_store
import sticker_ai
import image_store
import calls
import character_from_chat
import voice_messages
import voice_workshop
from sticker_guard import generate_with_sticker_guard
from gemini_utils import (
    build_generation_config,
    parse_temperature,
    BASE_GEMENI_MODEL,
)
import gemini_models
import gemini_budget
import openai_models
import providers
import key_pool

CHAT_LIMIT = 10000


# ---------------------------------------------------------------------------
# Вспомогательное
# ---------------------------------------------------------------------------

def ok(message=None, **extra):
    """Успешный JSON-ответ."""
    payload = {'status': 'success'}
    if message:
        payload['message'] = message
    payload.update(extra)
    return jsonify(payload)


def fail(message, code=400, **extra):
    """Ответ с ошибкой. Текст показывается пользователю как есть."""
    payload = {'status': 'error', 'message': message}
    payload.update(extra)
    return jsonify(payload), code


def _resolve_limit(chat_id, settings_to_use):
    """Сколько сообщений тянуть: из ?limit= или из настроек чата."""
    fallback = settings_to_use.get(
        'num_messages_to_fetch', DEFAULT_CHAT_SETTINGS['num_messages_to_fetch'])
    limit_str = request.args.get('limit', str(fallback))
    try:
        limit = int(limit_str)
    except ValueError:
        logging.warning(f"Некорректный лимит '{limit_str}' из URL, используется {fallback}")
        return fallback
    if not (0 < limit <= CHAT_LIMIT):
        logging.warning(f"Недопустимый лимит {limit} из URL, используется {fallback}")
        return fallback
    return limit


def _current_auto_mode_status(chat_id):
    """Статус авто-режима с попутной уборкой мёртвых воркеров."""
    with app_state.auto_mode_lock:
        worker_info = app_state.auto_mode_workers.get(chat_id)
        if worker_info and worker_info["thread"] and worker_info["thread"].is_alive():
            return worker_info["status"]
        if chat_id in app_state.auto_mode_workers:
            del app_state.auto_mode_workers[chat_id]
    return scattered_chatting.chat_status(chat_id) or "inactive"


def _acknowledge_history(chat_id, settings):
    # В открытой вкладке история обновляется каждые 5 с. Это тоже не должно
    # отмечать чат прочитанным, пока кластер наблюдает за группой пассивно или
    # личка ждёт своей очереди в разрозненном режиме.
    if scattered_chatting.chat_status(chat_id):
        return False
    return not (settings.get('cluster_chatting_enabled') and
                _current_auto_mode_status(chat_id) == 'active')


def _model_options(include_live=True):
    """Список моделей обоих провайдеров: каталог + то, что вернул API (если есть ключ)."""
    options = []

    live_gemini = []
    if include_live and key_pool.is_configured('gemini'):
        live_gemini = gemini_models.fetch_live_model_ids(key_pool.get_any_client('gemini'))
    for option in gemini_models.build_selector_options(live_gemini):
        option['provider'] = 'gemini'
        options.append(option)

    live_openai = []
    if include_live and key_pool.is_configured('openai'):
        live_openai = openai_models.fetch_live_model_ids(key_pool.get_any_client('openai'))
    options.extend(openai_models.build_selector_options(live_openai))
    tier_order = {'strong': 0, 'light': 1, 'unknown': 2, 'paid': 3}
    options.sort(key=lambda item: (item.get('provider', ''), tier_order.get(item.get('tier'), 2),
                                   item.get('rank', 999), item.get('id', '')))
    return options


# ---------------------------------------------------------------------------
# Страницы
# ---------------------------------------------------------------------------

def index():
    """Главная страница - выбор чата."""
    logging.info("Запрос GET /")
    # Все диалоги: у больших аккаунтов это несколько запросов к Telegram, отсюда таймаут.
    chats_data, error = run_in_telegram_loop(get_chats(limit=None), timeout=120)

    if error:
        logging.error(f"Ошибка при получении чатов: {error}")
    elif not chats_data:
        logging.warning("Список чатов пуст или не получен.")

    return render_template('index.html',
                           chats=chats_data if chats_data else [],
                           error=error,
                           global_settings=load_global_settings(),
                           key_status=key_pool.get_status())


def chat_page(chat_id):
    logging.info(f"Запрос GET /chat/{chat_id}")

    auto_control_chat_id = chat_id
    cluster_root = request.args.get('cluster_root', type=int)
    if cluster_root is not None:
        with app_state.auto_mode_lock:
            root_worker = app_state.auto_mode_workers.get(cluster_root, {})
            if root_worker.get('status') in ('active', 'stopping'):
                auto_control_chat_id = cluster_root

    settings_to_use = get_chat_settings(chat_id)
    active_character_id = settings_to_use.get('active_character_id')

    active_character_data = None
    sticker_prompt_text = ""

    if active_character_id:
        active_character_data = character_utils.get_character(active_character_id)
        if active_character_data:
            enabled_packs = active_character_data.get('enabled_sticker_packs', [])
            sticker_prompt_text = generate_sticker_prompt(enabled_packs)

    current_limit = _resolve_limit(chat_id, settings_to_use)

    logging.info(f"Запрос информации для чата {chat_id}")
    chat_info_data, info_error = run_in_telegram_loop(get_chat_info(chat_id))
    if info_error:
        logging.warning(f"Ошибка получения инфо о чате {chat_id}: {info_error}")

    auto_mode_status = _current_auto_mode_status(auto_control_chat_id)

    logging.info(f"Запрос истории для чата {chat_id} с лимитом {current_limit} (быстрый режим)")
    history_data, history_error = run_in_telegram_loop(
        get_formatted_history(chat_id, limit=current_limit,
                              settings=settings_to_use, download_media=False,
                              acknowledge=_acknowledge_history(chat_id, settings_to_use))
    )

    structured_stickers = structure_sticker_data(sticker_store.load())
    sticker_reference_examples = sticker_ai.reference_preview()
    sticker_describer_settings = sticker_ai.get_settings()
    images_data = image_store.list_images()

    return render_template(
        'chat.html',
        chat_id=chat_id,
        auto_control_chat_id=auto_control_chat_id,
        chat_info=chat_info_data,
        info_error=info_error,
        history=history_data if history_data else [],
        history_error=history_error,
        sticker_prompt_text_for_js=sticker_prompt_text,
        structured_sticker_sets=structured_stickers,
        sticker_describer_prompt=sticker_describer_settings['system_prompt'],
        sticker_describer_settings=sticker_describer_settings,
        sticker_batch_min=sticker_ai.MIN_BATCH_SIZE,
        sticker_batch_max=sticker_ai.MAX_BATCH_SIZE,
        sticker_reference_examples=sticker_reference_examples,
        images_list=images_data,
        default_model_name=BASE_GEMENI_MODEL,
        # Live-часть каталога подтянет JS через /api/models уже после рендера:
        # иначе `client.models.list()` блочит ответ, пока Google пагинирует сотни
        # моделей (несколько секунд на холодном кэше). Для dropdown'а «модель памяти»
        # в character modal хватает статического каталога.
        model_options=_model_options(include_live=False),
        presets=presets_module.list_presets(),
        key_status=key_pool.get_status(),
        current_limit=current_limit,
        auto_mode_status=auto_mode_status,
        chat_settings=settings_to_use,
        all_characters=character_utils.load_characters(),
        active_character_id=active_character_id,
        active_character_data=active_character_data,
        scattered=scattered_chatting.status(),
        default_leave_prompt=scheduled_sends.DEFAULT_LEAVE_PROMPT,
        voice_enhance_auto=(voice_messages.enhance_chain() or [''])[0],
        voice_consent_phrase=voice_workshop.CONSENT_PHRASE,
        default_fallback_chain=ai_router.default_chain(),
        default_memory_chain=providers.memory_chain(),
        decision_models=decision_gate.model_options(),
        decision_default_model=decision_gate.model_name({}),
    )


# ---------------------------------------------------------------------------
# Живые обновления (SSE)
# ---------------------------------------------------------------------------

def events_stream(chat_id):
    """Поток событий для одной вкладки. Держится открытым, пока вкладка жива."""
    also_chat_id = request.args.get('also_chat_id', type=int)
    extra_chat_ids = [also_chat_id] if also_chat_id is not None and also_chat_id != chat_id else []
    response = Response(
        stream_with_context(events.stream(chat_id=chat_id, extra_chat_ids=extra_chat_ids)),
        mimetype='text/event-stream',
    )
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Connection'] = 'keep-alive'
    # Отключаем буферизацию, иначе события копятся и приходят пачкой.
    response.headers['X-Accel-Buffering'] = 'no'
    return response


def history_fragment(chat_id):
    """Свежая история чата, отрендеренная в HTML.

    Фронтенд подставляет её на место списка сообщений - так разметка сообщений
    остаётся в одном месте (шаблон), а не дублируется в JavaScript.
    """
    settings_to_use = get_chat_settings(chat_id)
    limit = _resolve_limit(chat_id, settings_to_use)

    history_data, history_error = run_in_telegram_loop(
        get_formatted_history(chat_id, limit=limit,
                              settings=settings_to_use, download_media=False,
                              acknowledge=_acknowledge_history(chat_id, settings_to_use))
    )
    if history_error:
        return fail(f"Не удалось обновить историю: {history_error}", 500)

    html = render_template('_messages.html',
                           history=history_data or [],
                           chat_id=chat_id)
    return ok(html=html, count=len(history_data or []))


def auto_mode_status(chat_id):
    """Текущее состояние авто-режима - на случай, если событие потерялось."""
    return ok(auto_mode_status=_current_auto_mode_status(chat_id))


# ---------------------------------------------------------------------------
# Генерация и отправка
# ---------------------------------------------------------------------------

def generate_reply(chat_id):
    """Ручная генерация ответа. Возвращает текст, но НЕ отправляет его."""
    logging.info(f"Запрос POST /generate/{chat_id}")

    settings_for_generation = get_chat_settings(chat_id)
    character_id = settings_for_generation.get('active_character_id')

    if not character_id:
        return fail('Активный персонаж не выбран.')

    chat_info_data, _ = run_in_telegram_loop(get_chat_info(chat_id))

    limit = settings_for_generation.get(
        'num_messages_to_fetch', DEFAULT_CHAT_SETTINGS['num_messages_to_fetch'])
    history_data, history_error = run_in_telegram_loop(
        get_formatted_history(chat_id, limit=limit, settings=settings_for_generation))

    if history_error:
        return fail(f'Ошибка получения истории: {history_error}', 500)

    pending_whisper = whispers.get_whisper(chat_id)
    final_system_prompt = character_utils.get_full_prompt_for_character(
        character_id,
        chat_name=chat_info_data.get('name') if chat_info_data else str(chat_id),
        is_group=(chat_id < 0),
        chat_context_prompt=settings_for_generation.get('chat_context_prompt'),
        stickers_as_images=bool(settings_for_generation.get('stickers_as_images')),
        reply_include_quote=bool(settings_for_generation.get('reply_include_quote')),
        reply_include_name=bool(settings_for_generation.get('reply_include_name')),
        inline_buttons=any(message.get('has_buttons') for message in history_data or []),
        bot_keyboard=bot_menu.buttons_text(chat_id),
        bot_commands=bot_menu.commands_text(chat_id),
        whisper=pending_whisper['text'] if pending_whisper else '',
        sticker_packs_prompt=decision_gate.sticker_packs_prompt(settings_for_generation),
    )
    if not history_data:
        # Пустой чат: пусть модель сама откроет разговор системным сообщением.
        history_data = [{
            'role': 'user',
            'parts': [{'text': '[Вы ещё не общались с этим человеком. Напиши первое сообщение.]'}],
        }]

    # Явно выбранная в форме модель важнее сохранённой в настройках: пользователь
    # только что ткнул в неё пальцем, значит хочет именно её.
    model_name_input = request.form.get('model_name', '').strip()
    model_from_settings = settings_for_generation.get('model_name', '')
    model_name_to_use = model_name_input or model_from_settings or BASE_GEMENI_MODEL

    logging.info(f"Вызов Gemini для генерации (чат {chat_id}, модель: {model_name_to_use})")
    events.publish('generation', {'state': 'started', 'model': model_name_to_use},
                   chat_id=chat_id)

    generated_text, generation_error_message = generate_with_sticker_guard(
        model_name=model_name_to_use,
        system_prompt=final_system_prompt,
        chat_history=history_data,
        config=build_generation_config(settings_for_generation, model_name_to_use,
                                       cache_key=f"teeka-{chat_id}"),
        chat_id=chat_id,
    )

    if generation_error_message:
        logging.error(f"Ошибка Gemini: {generation_error_message}")
        events.publish('generation', {'state': 'error', 'message': generation_error_message},
                       chat_id=chat_id)
        events.publish('keys', key_pool.get_status())
        return fail(generation_error_message, 500)

    reply_to_send = generated_text.strip() if isinstance(generated_text, str) else ""
    if pending_whisper:
        whispers.clear_whisper(chat_id, expected_id=pending_whisper['id'])
    logging.info(f"Gemini успешно сгенерировал ответ для чата {chat_id}")
    events.publish('generation', {'state': 'done'}, chat_id=chat_id)
    events.publish('keys', key_pool.get_status())

    return ok(reply=reply_to_send, model=model_name_to_use)


def send_reply(chat_id):
    logging.info(f"Запрос POST /send/{chat_id}")

    message_to_send = request.form.get('message_to_send')

    if not message_to_send or not message_to_send.strip():
        return fail("Нет текста для отправки.")

    success, error_message = send_generated_reply(chat_id, message_to_send)

    if not success:
        logging.error(f"Ошибка отправки сообщения в чат {chat_id}: {error_message}")
        return fail(f"При отправке произошла ошибка: {error_message}", 500)

    logging.info(f"Сообщение для чата {chat_id} успешно отправлено через веб-интерфейс.")
    return ok("Сообщение отправлено.")


# ---------------------------------------------------------------------------
# Авто-режим
# ---------------------------------------------------------------------------

def auto_activity_route(chat_id):
    """Последние события и текущая операция авто-режима, без внешних запросов."""
    import auto_activity
    return ok(**auto_activity.snapshot(chat_id))


def start_auto_mode(chat_id):
    logging.info(f"Запрос POST /start_auto_mode/{chat_id}")
    error, payload = auto_control.start(chat_id)
    if error:
        return fail(error)
    return ok(**payload)


def stop_auto_mode(chat_id):
    logging.info(f"Запрос POST /stop_auto_mode/{chat_id}")
    return ok(**auto_control.stop(chat_id))


# ---------------------------------------------------------------------------
# Отложенные отправки
# ---------------------------------------------------------------------------

def scheduled_list_route(chat_id):
    return ok(tasks=scheduled_sends.list_tasks(chat_id), server_now=time.time())


def scheduled_create_route(chat_id):
    payload = request.get_json(silent=True) or request.form.to_dict()
    error, task = scheduled_sends.create(chat_id, payload)
    if error:
        return fail(error)
    return ok('Отложенная отправка запланирована.', task=task)


def scheduled_cancel_route(chat_id, task_id):
    error, task = scheduled_sends.cancel(chat_id, task_id)
    if error:
        return fail(error)
    return ok('Отменено.', task=task)


def scheduled_delete_route(chat_id, task_id):
    error, _task = scheduled_sends.delete(chat_id, task_id)
    if error:
        return fail(error)
    return ok('Удалено.', task_id=task_id)


# ---------------------------------------------------------------------------
# Разрозненный режим
# ---------------------------------------------------------------------------

def scattered_status_route():
    return ok(**scattered_chatting.status())


def _save_scattered_form():
    form = request.form
    character_id = form.get('character_id') or ''
    # На странице чата галочку сохраняем без указания персонажа: берём его из чата.
    if not character_id and 'chat_id' in (request.view_args or {}):
        chat_settings = get_chat_settings(request.view_args['chat_id'])
        character_id = chat_settings.get('active_character_id') or ''
    enabled = form.get('enabled')
    enabled_value = None if enabled is None else enabled in ('true', 'on', '1')
    return scattered_chatting.save_config(
        character_id, form.get('max_threads'),
        form.get('default_context'), form.get('blacklist'),
        enabled=enabled_value)


def scattered_save_route(chat_id=None):
    _, error = _save_scattered_form()
    if error:
        return fail(error)
    scattered_chatting.publish_status()
    return ok("Настройки разрозненного режима сохранены.", **scattered_chatting.status())


def scattered_active_history_route():
    """Компактная история активных чатов сессии - для мини-панелей."""
    settings_by_id = {}
    chats = []
    for row in scattered_chatting.status().get('active', []):
        chat_id = int(row['id'])
        chat_settings = settings_by_id.setdefault(chat_id, get_chat_settings(chat_id))
        limit = min(30, int(chat_settings.get('num_messages_to_fetch', 30)))
        history, error = run_in_telegram_loop(get_formatted_history(
            chat_id, limit=limit, settings=chat_settings, download_media=False,
            acknowledge=False))
        chats.append({
            'id': chat_id, 'name': row['name'],
            'html': render_template('_messages.html',
                                    history=history or [], chat_id=chat_id),
            'error': error,
        })
    return ok(chats=chats)


# ---------------------------------------------------------------------------
# Медиа и стикеры
# ---------------------------------------------------------------------------

def get_media(chat_id, message_id):
    """Подгрузка медиа для одного сообщения (ленивая, по мере прокрутки)."""
    media_parts, error = run_in_telegram_loop(
        get_media_for_message(chat_id, message_id, wait_for_download=False))

    if error == MEDIA_LOADING_MESSAGE:
        return ok(loading=True)
    if error:
        return fail(error, 500)

    return ok(parts=media_parts)


def get_avatar_route(chat_id):
    """Аватарка чата. URL версионирован photo_id, поэтому кэшируется навсегда."""
    raw = request.args.get('v', '')
    if not raw.isdigit():
        return fail("Нет версии аватарки.", 404)
    path, error = run_in_telegram_loop(get_avatar(chat_id, int(raw)), timeout=30)
    if error or not path:
        return fail(error or "Нет аватарки.", 404)
    response = send_file(path, mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return response


def get_sticker_preview_route(sticker_id):
    """Отдаёт превью стикера как jpg. Кэш вечный: id стикера в Telegram не меняется."""
    # get_sticker_preview отдаёт путь или None; при отказе цикла прилетает пара (None, error).
    result = run_in_telegram_loop(get_sticker_preview(sticker_id), timeout=30)
    path = result[0] if isinstance(result, tuple) else result
    if not path:
        return fail("Нет превью.", 404)
    response = send_file(path, mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return response


def list_quarantine_route():
    """Карантинные стикеры без решения пользователя - для модалки ревью."""
    return ok(items=sticker_store.list_quarantined())


def quarantine_decision_route():
    """{sticker_id, action: release|describe|ignore, codename?, description?}

    release - снова показывать модели картинкой; describe - дать имя/описание,
    остаётся текстом; ignore - остаётся текстом, из списка ревью уходит.
    """
    payload = request.get_json(silent=True) or {}
    sticker_id = payload.get('sticker_id')
    action = payload.get('action')
    if action == 'ignore':
        success, msg = sticker_store.ignore(sticker_id)
        return ok("Скрыли из списка, стикер остаётся текстом.") if success else fail(msg)
    if action == 'release':
        success, msg = sticker_store.release(sticker_id)
        load_sticker_db()
        return ok("Модель снова видит стикер картинкой.") if success else fail(msg)
    if action == 'describe':
        success, msg = sticker_store.describe(
            sticker_id, payload.get('codename', ''), payload.get('description', ''))
        load_sticker_db()
        return ok(f"Сохранено как «{msg}».") if success else fail(msg)
    return fail("Неизвестное действие.")


def find_stickers_in_chat_route(chat_id):
    """Ищет безымянные стикеры и загружает медиа, не вызывая AI."""
    payload = request.get_json(silent=True) or {}
    try:
        limit = max(1, min(500, int(payload.get('limit') or 100)))
    except (TypeError, ValueError):
        return fail("Количество сообщений должно быть числом от 1 до 500.")
    result, error = run_in_telegram_loop(
        sticker_ai.find_stickers_in_chat(chat_id, limit=limit), timeout=300)
    if error:
        return fail(error, 500)
    if not result['found']:
        message = "В выбранной части чата нет новых безымянных стикеров."
    elif not result['media_ready']:
        message = (f"Найдено {result['found']}, но Telegram не отдал ни одного "
                   "пригодного медиа.")
    else:
        message = (f"Найдено {result['found']}; медиа загружено: "
                   f"{result['media_ready']}. Проверьте карточки и отправьте их нейросети.")
    return ok(message, **result)


def describe_from_chat_route(chat_id):
    """Просит AI описать стикеры, ранее показанные пользователю на первом шаге."""
    payload = request.get_json(silent=True) or {}
    try:
        limit = max(1, min(500, int(payload.get('limit') or 100)))
    except (TypeError, ValueError):
        return fail("Количество сообщений должно быть числом от 1 до 500.")
    settings = get_chat_settings(chat_id)
    chat_model_name = settings.get('model_name') or BASE_GEMENI_MODEL
    system_prompt = payload.get('system_prompt')
    explicit_model = payload.get('model_name') if 'model_name' in payload else None
    batch_size = None
    if 'batch_size' in payload and payload.get('batch_size') not in (None, ''):
        try:
            batch_size = int(payload.get('batch_size'))
        except (TypeError, ValueError):
            return fail(f"Размер пачки должен быть числом от {sticker_ai.MIN_BATCH_SIZE} до {sticker_ai.MAX_BATCH_SIZE}.")
        if not (sticker_ai.MIN_BATCH_SIZE <= batch_size <= sticker_ai.MAX_BATCH_SIZE):
            return fail(f"Размер пачки должен быть от {sticker_ai.MIN_BATCH_SIZE} до {sticker_ai.MAX_BATCH_SIZE}.")
    batch_index = None
    batch_total = None
    try:
        if payload.get('batch_index') is not None:
            batch_index = max(1, int(payload.get('batch_index')))
        if payload.get('batch_total') is not None:
            batch_total = max(1, int(payload.get('batch_total')))
    except (TypeError, ValueError):
        batch_index = batch_total = None

    reference_ids = payload.get('reference_ids')
    if not isinstance(reference_ids, list):
        reference_ids = None
    candidate_ids = payload.get('candidate_ids')
    if not isinstance(candidate_ids, list):
        return fail("Сначала найдите стикеры и передайте их список.")
    if not candidate_ids:
        return fail("Не загрузилось ни одного стикера. Нажмите «Найти стикеры» ещё раз.")

    if system_prompt is not None or explicit_model is not None or batch_size is not None:
        try:
            saved = sticker_ai.save_settings(
                system_prompt=system_prompt,
                model_name=explicit_model,
                batch_size=batch_size,
            )
            if system_prompt is not None:
                system_prompt = saved['system_prompt']
        except ValueError as exc:
            return fail(str(exc))

    effective_model = sticker_ai.resolve_model(chat_model_name, explicit_model=explicit_model)
    effective_batch = sticker_ai.clamp_batch_size(
        batch_size if batch_size is not None else sticker_ai.get_settings()['batch_size'])
    logging.info("AI-описание стикеров: чат %s, модель %s, пачка %s, кандидатов %s",
                 chat_id, effective_model, effective_batch, len(candidate_ids))

    def publish_progress(phase, message, **details):
        events.publish('sticker_describe', {
            'phase': phase,
            'message': message,
            **details,
        }, chat_id=chat_id)

    result, error = run_in_telegram_loop(
        sticker_ai.describe_from_chat(chat_id, chat_model_name, limit=limit,
                                      system_prompt=system_prompt,
                                      reference_ids=reference_ids,
                                      candidate_ids=candidate_ids,
                                      batch_size=effective_batch,
                                      explicit_model=explicit_model,
                                      batch_index=batch_index,
                                      batch_total=batch_total,
                                      progress=publish_progress), timeout=300)
    if error:
        publish_progress('error', str(error), model=effective_model,
                         batch_index=batch_index or 1, batch_total=batch_total or 1)
        return fail(error, 500)
    message = (f"Найдено новых: {result['found']}; модели отправлено: {result.get('media_sent', 0)}; "
               f"эталонов: {result.get('reference_examples', 0)}; "
               f"успешных API-запросов: {result.get('requests', 0)}; описано: {result['described']} "
               f"(модель {result.get('model', '-')}, пачка {result.get('batch_size', effective_batch)}).")
    if result['found'] and not result.get('attempts'):
        message += " Запрос к модели не выполнялся: Telegram не отдал ни одного пригодного превью или файла."
    elif result.get('errors'):
        message += " Ошибка модели: " + result['errors'][0]
    if result.get('quarantined'):
        message += f" Модель отказалась описывать {result['quarantined']} - они в карантине."
    return ok(message, **result)


def sticker_describer_prompt_route():
    """Сохраняет или сбрасывает общие для инстансов настройки и текст описателя."""
    payload = request.get_json(silent=True) or {}
    try:
        if payload.get('reset'):
            sticker_ai.reset_system_prompt()
            saved = sticker_ai.get_settings()
        else:
            batch_size = None
            if 'batch_size' in payload and payload.get('batch_size') not in (None, ''):
                try:
                    batch_size = int(payload.get('batch_size'))
                except (TypeError, ValueError):
                    return fail(f"Размер пачки должен быть числом от {sticker_ai.MIN_BATCH_SIZE} до {sticker_ai.MAX_BATCH_SIZE}.")
                if not (sticker_ai.MIN_BATCH_SIZE <= batch_size <= sticker_ai.MAX_BATCH_SIZE):
                    return fail(f"Размер пачки должен быть от {sticker_ai.MIN_BATCH_SIZE} до {sticker_ai.MAX_BATCH_SIZE}.")
            saved = sticker_ai.save_settings(
                system_prompt=payload.get('system_prompt') if 'system_prompt' in payload else None,
                model_name=payload.get('model_name') if 'model_name' in payload else None,
                batch_size=batch_size,
            )
    except ValueError as exc:
        return fail(str(exc))
    return ok("Настройки описателя сохранены.", **saved)


def update_sticker_status(chat_id):
    """Обновляет набор включённых стикеров у активного персонажа."""
    logging.info(f"Запрос POST /update_sticker_status/{chat_id}")

    enabled_codenames = request.form.getlist('sticker_enabled')
    character_id = get_chat_settings(chat_id).get('active_character_id')

    if not character_id:
        return fail("Не выбран персонаж для обновления стикеров.")

    def mutate(record):
        record['enabled_sticker_packs'] = enabled_codenames
        return True

    if character_utils.update_character(character_id, mutate) is None:
        return fail("Персонаж не найден.")
    return ok(f"Сохранено стикеров: {len(enabled_codenames)}.")


def sticker_prompt_route(chat_id):
    """Текущий текст промпта стикеров активного персонажа - для кнопки «Скопировать»."""
    settings = get_chat_settings(chat_id)
    character_id = settings.get('active_character_id')
    if not character_id:
        return ok(text="")
    character = character_utils.get_character(character_id) or {}
    text = generate_sticker_prompt(character.get('enabled_sticker_packs', []),
                                   packs_prompt=decision_gate.sticker_packs_prompt(settings))
    return ok(text=text or "")


# ---------------------------------------------------------------------------
# Картинки: как стикеры, но берутся из папки data/images/
# ---------------------------------------------------------------------------

def list_images_route():
    """Список картинок из data/images/ + описания из data/images.json."""
    return ok(items=image_store.list_images())


def get_image_route(codename):
    """Отдаёт файл картинки - <img src="/image/<codename>"> в модалке и чате."""
    path = image_store.find_file(codename)
    if not path:
        return fail("Нет такой картинки.", 404)
    response = send_file(path)
    response.headers['Cache-Control'] = 'public, max-age=3600'
    return response


def update_image_status_route(chat_id):
    """Сохраняет набор включённых картинок у активного персонажа."""
    enabled_codenames = request.form.getlist('image_enabled')
    character_id = get_chat_settings(chat_id).get('active_character_id')
    if not character_id:
        return fail("Не выбран персонаж.")

    def mutate(record):
        record['enabled_images'] = enabled_codenames
        return True

    if character_utils.update_character(character_id, mutate) is None:
        return fail("Персонаж не найден.")
    return ok(f"Сохранено картинок: {len(enabled_codenames)}.")


def describe_image_route():
    """{codename, description} - правка описания из UI."""
    payload = request.get_json(silent=True) or {}
    if not image_store.set_description(payload.get('codename', ''), payload.get('description', '')):
        return fail("Не удалось сохранить описание.", 500)
    return ok("Описание сохранено.")


def image_prompt_route(chat_id):
    """Текст промпта картинок - для кнопки «Скопировать промпт» на вкладке."""
    character_id = get_chat_settings(chat_id).get('active_character_id')
    if not character_id:
        return ok(text="")
    character = character_utils.get_character(character_id) or {}
    return ok(text=image_store.prompt_text(character.get('enabled_images', [])) or "")


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

def save_global_settings_route():
    logging.info("Запрос POST /save_global_settings")

    try:
        settings_to_save = {
            'media_cleanup_enabled': request.form.get('media_cleanup_enabled') in ('true', 'on', '1'),
            'media_cleanup_days': int(request.form.get('media_cleanup_days', 7)),
        }
    except (ValueError, TypeError) as e:
        return fail(f"Ошибка в переданных данных: {e}")

    if not save_global_settings(settings_to_save):
        return fail("Ошибка при сохранении глобальных настроек.", 500)

    if settings_to_save['media_cleanup_enabled']:
        days = settings_to_save['media_cleanup_days']
        logging.info(f"Очистка кэша медиа (файлы старше {days} дней).")
        cleanup_old_cache_files(directory=MEDIA_CACHE_DIR, max_age_days=days)

    return ok("Глобальные настройки сохранены.")


def _read_advanced_settings_form():
    """Разбирает форму продвинутых настроек. Кидает ValueError при кривых числах."""
    form = request.form

    def flag(name):
        return form.get(name) in ('true', 'on', '1')

    chat_id = (request.view_args or {}).get('chat_id')
    previous_settings = get_chat_settings(chat_id) if chat_id is not None else {}

    chain = model_fallbacks.parse_chain(form.get('auto_fallback_models', '\n'.join(model_fallbacks.DEFAULT_CHAIN)))
    if flag('auto_fallback_enabled') and not chain:
        raise ValueError('Включённой цепочке нужна хотя бы одна модель.')

    lexicon = form.get('lexicon_rules')
    if lexicon is None:
        # Старое открытое окно без редактора не должно стирать уже сохранённые правила.
        lexicon = previous_settings.get('lexicon_rules', [])
    lexicon = parse_lexicon_rules(lexicon)
    previous_temperature = previous_settings.get('temperature')
    temperature = parse_temperature(form.get('temperature', previous_temperature))
    enhance_prompt = (form.get('voice_enhance_prompt') or '').strip()
    # Форма группы несёт только промпты веток из группы, форма лички - из лички;
    # отсутствующее поле сохраняет прежнее значение, а не стирает его.
    branch_prompts = {key: form.get(key, previous_settings.get(key, ''))
                      for key in ('cluster_dm_prompt', 'cluster_group_prompt',
                                  'cluster_group_after_prompt', 'cluster_context_prompt',
                                  'dm_branch_prompt', 'dm_branch_return_prompt',
                                  'dm_branch_after_prompt', 'dm_branch_context_prompt')}
    return_after = form.get('dm_branch_return_after_messages')
    return_after = (max(0, int(return_after)) if return_after not in (None, '') else
                    previous_settings.get('dm_branch_return_after_messages',
                                          DEFAULT_CHAT_SETTINGS['dm_branch_return_after_messages']))

    if 'cluster_dm_overrides_present' not in form:
        dm_overrides = dict(previous_settings.get('cluster_dm_settings_overrides') or {})
    else:
        dm_overrides = {}
        dm_float_fields = {
            'auto_mode_check_interval': (0.5, None),
            'auto_mode_initial_wait': (0.0, None),
            'typing_delay_ms_min': (0.0, None),
            'typing_delay_ms_max': (0.0, None),
            'max_typing_duration_s': (0.0, None),
            'base_thinking_delay_s_min': (0.0, None),
            'base_thinking_delay_s_max': (0.0, None),
            'substitution_chance': (0.0, 1.0),
            'transposition_chance': (0.0, 1.0),
            'skip_chance': (0.0, 1.0),
            'duplication_chance': (0.0, 1.0),
            'lower_chance': (0.0, 1.0),
            'word_loss_chance': (0.0, 1.0),
            'sticker_choosing_delay_min': (0.0, None),
            'sticker_choosing_delay_max': (0.0, None),
            'image_choosing_delay_min': (0.0, None),
            'image_choosing_delay_max': (0.0, None),
            'image_additional_delay_min': (0.0, None),
            'image_additional_delay_max': (0.0, None),
        }
        for key, (minimum, maximum) in dm_float_fields.items():
            raw = (form.get('cluster_dm_' + key) or '').strip()
            if not raw:
                continue
            value = float(raw)
            if not math.isfinite(value) or value < minimum \
                    or (maximum is not None and value > maximum):
                raise ValueError(f'Некорректное переопределение лички: {key}')
            dm_overrides[key] = value
        raw_lost_words = (form.get('cluster_dm_max_lost_words') or '').strip()
        if raw_lost_words:
            value = int(raw_lost_words)
            if value < 0:
                raise ValueError('Максимум потерянных слов в личке не может быть отрицательным.')
            dm_overrides['max_lost_words'] = value

    return {
        'can_see_photos': flag('can_see_photos'),
        'can_see_videos': flag('can_see_videos'),
        'can_see_audio': flag('can_see_audio'),
        'can_see_files_pdf': flag('can_see_files_pdf'),
        'ignore_all_media': flag('ignore_all_media'),
        'enable_auto_memory': flag('enable_auto_memory'),
        'stickers_as_images': flag('stickers_as_images'),
        'reply_include_quote': flag('reply_include_quote'),
        'reply_include_name': flag('reply_include_name'),
        'reply_load_outside_context': flag('reply_load_outside_context'),
        'reply_context_depth': max(1, min(3, int(form.get(
            'reply_context_depth', get_chat_settings(chat_id).get('reply_context_depth', 3))))),
        'image_choosing_delay_min': float(form.get('image_choosing_delay_min', form.get('sticker_choosing_delay_min', 2.0))),
        'image_choosing_delay_max': float(form.get('image_choosing_delay_max', form.get('sticker_choosing_delay_max', 5.5))),
        'image_additional_delay_min': max(0.0, float(form.get('image_additional_delay_min', 0.2))),
        'image_additional_delay_max': max(0.0, float(form.get('image_additional_delay_max', 0.8))),
        'image_history_ttl_hours': max(0.0, float(form.get('image_history_ttl_hours', 168))),
        'auto_mode_check_interval': float(form.get('auto_mode_check_interval')),
        'auto_mode_initial_wait': float(form.get('auto_mode_initial_wait')),
        'auto_mode_no_reply_timeout': float(form.get('auto_mode_no_reply_timeout')),
        'auto_mode_no_reply_suffix': form.get('auto_mode_no_reply_suffix', ''),
        'neuro_timer_enabled': flag('neuro_timer_enabled'),
        'neuro_timer_offline_limit_s': max(0.0, float(form.get(
            'neuro_timer_offline_limit_s',
            DEFAULT_CHAT_SETTINGS['neuro_timer_offline_limit_s']))),
        'cluster_chatting_enabled': flag('cluster_chatting_enabled'),
        'cluster_no_commitment': flag('cluster_no_commitment'),
        'cluster_dm_idle_minutes': max(0.1, float(form.get('cluster_dm_idle_minutes', 4))),
        **branch_prompts,
        'dm_branch_return_after_messages': return_after,
        'cluster_dm_settings_overrides': dm_overrides,
        'auto_fallback_enabled': flag('auto_fallback_enabled'),
        'auto_fallback_models': chain,
        'auto_fallback_request_timeout_s': max(5, int(form.get('auto_fallback_request_timeout_s', 300))),
        'auto_fallback_timeout_version': 2,
        'model_name': form.get('model_name_advanced', '').strip(),
        'enable_google_search': flag('enable_google_search'),
        'enable_thinking': flag('enable_thinking'),
        'reasoning_effort': (form.get('reasoning_effort') or 'high').strip().lower(),
        'temperature': temperature,
        'allow_paid_overage': flag('allow_paid_overage'),
        'num_messages_to_fetch': int(form.get('num_messages_to_fetch')),
        'sticker_choosing_delay_min': float(form.get('sticker_choosing_delay_min')),
        'sticker_choosing_delay_max': float(form.get('sticker_choosing_delay_max')),
        'base_thinking_delay_s_min': float(form.get('base_thinking_delay_s_min')),
        'base_thinking_delay_s_max': float(form.get('base_thinking_delay_s_max')),
        'typing_delay_ms_min': float(form.get('typing_delay_ms_min')),
        'typing_delay_ms_max': float(form.get('typing_delay_ms_max')),
        'max_typing_duration_s': float(form.get('max_typing_duration_s')),
        'substitution_chance': float(form.get('substitution_chance')),
        'transposition_chance': float(form.get('transposition_chance')),
        'skip_chance': float(form.get('skip_chance')),
        'duplication_chance': float(form.get('duplication_chance', DEFAULT_CHAT_SETTINGS['duplication_chance'])),
        'lower_chance': float(form.get('lower_chance')),
        'word_loss_chance': float(form.get('word_loss_chance', 0.0)),
        'max_lost_words': int(form.get('max_lost_words', 1)),
        'lexicon_rules': lexicon,
        'calls_enabled': flag('calls_enabled'),
        'calls_accept_from_all': flag('calls_accept_from_all'),
        'voice_name': (form.get('voice_name') or previous_settings.get('voice_name') or 'Puck').strip(),
        'voice_message_voice': (form.get('voice_message_voice') or '').strip(),
        'voice_tts_model': (form.get('voice_tts_model') or previous_settings.get('voice_tts_model')
                            or voice_messages.DEFAULT_TTS_MODEL).strip(),
        'voice_enhance_enabled': flag('voice_enhance_enabled'),
        'voice_enhance_model': (form.get('voice_enhance_model') or '').strip(),
        'voice_enhance_prompt': enhance_prompt,
        'voice_enhance_context_messages': max(0, min(200, int(form.get('voice_enhance_context_messages') or 0))),
        'voice_record_attempt_s_min': max(0.5, float(form.get('voice_record_attempt_s_min', 2.0))),
        'voice_record_attempt_s_max': max(0.5, float(form.get('voice_record_attempt_s_max', 6.0))),
        'voice_record_break_chance': max(0.0, min(1.0, float(form.get('voice_record_break_chance', 0.3)))),
        'voice_record_break_s_min': max(0.0, float(form.get('voice_record_break_s_min', 1.0))),
        'voice_record_break_s_max': max(0.0, float(form.get('voice_record_break_s_max', 4.0))),
        'calls_live_model': (form.get('calls_live_model') or calls.DEFAULT_LIVE_MODEL).strip(),
        'calls_video_enabled': flag('calls_video_enabled'),
        'calls_outgoing_video': flag('calls_outgoing_video'),
        'calls_video_fps': max(0.2, min(2.0, float(form.get('calls_video_fps') or 1.0))),
        'calls_duplex_thinking_level': ('low' if (form.get('calls_duplex_thinking_level') or '').strip().lower() == 'low' else 'medium'),
        'calls_duplex_proactive_video': flag('calls_duplex_proactive_video'),
        'calls_duplex_proactive_audio': flag('calls_duplex_proactive_audio'),
        'calls_phone_prompt': form.get('calls_phone_prompt', ''),
        'calls_hang_up_prompt': form.get('calls_hang_up_prompt', ''),
        'calls_save_recording': flag('calls_save_recording'),
        'calls_memory_log': flag('calls_memory_log'),
        'calls_memory_transcript': flag('calls_memory_transcript'),
        'calls_memory_summary_prompt': form.get('calls_memory_summary_prompt', ''),
        'calls_max_duration_s': max(10, int(form.get('calls_max_duration_s', 300))),
        'calls_silence_timeout_s': max(0, int(form.get('calls_silence_timeout_s', 30))),
        'calls_silence_nudge_s': max(0, min(600, int(form.get('calls_silence_nudge_s') or 0))),
        'calls_silence_nudge_text': (form.get('calls_silence_nudge_text') or '...').strip() or '...',
        # 0 - наследовать от num_messages_to_fetch; это не отключение, таких звонков нет.
        'calls_history_recent_messages': max(0, min(200, int(form.get('calls_history_recent_messages') or 0))),
        'calls_reply_pause_ms': max(100, min(3000, int(form.get('calls_reply_pause_ms', 500)))),
        'calls_barge_in_ms': max(0, min(3000, int(form.get('calls_barge_in_ms', 400)))),
        'calls_speech_rms': max(50, min(5000, int(form.get('calls_speech_rms', 300)))),
        # Групповые голосовые чаты (войс-чаты)
        'group_calls_auto_join': flag('group_calls_auto_join'),
        'group_calls_auto_start': flag('group_calls_auto_start'),
        'group_calls_video_enabled': flag('group_calls_video_enabled'),
        'group_calls_identify_speakers': flag('group_calls_identify_speakers'),
        'group_calls_prompt': form.get('group_calls_prompt', ''),
        'group_calls_speech_rms': max(50, min(5000, int(form.get('group_calls_speech_rms', 450)))),
        'group_calls_noise_gate': flag('group_calls_noise_gate'),
        'group_calls_reply_pause_ms': max(100, min(5000, int(form.get('group_calls_reply_pause_ms', 900)))),
        'group_calls_barge_in_ms': max(0, min(5000, int(form.get('group_calls_barge_in_ms', 600)))),
        'group_calls_vad_sensitivity': ('high' if (form.get('group_calls_vad_sensitivity') or '').strip().lower() == 'high' else 'low'),
        'group_calls_max_duration_s': max(0, int(form.get('group_calls_max_duration_s', 1800))),
        'group_calls_silence_timeout_s': max(0, int(form.get('group_calls_silence_timeout_s', 0))),
        'group_calls_silence_nudge_s': max(0, min(600, int(form.get('group_calls_silence_nudge_s') or 0))),
        **decision_gate.read_form(form, previous_settings),
        **media_shrink.read_form(form, previous_settings),
    }


def _store_advanced_settings(chat_id, character_id, advanced_settings_data, also_as_default):
    """Кладёт настройки в chat_settings и, если просят, в дефолты персонажа."""
    def write_chat(chat):
        specifics = chat.setdefault('character_specifics', {}).setdefault(character_id, {})
        specifics['advanced_settings'] = advanced_settings_data
        return True
    settings_manager.update_chat_settings_for(chat_id, write_chat)
    logging.info(f"Сохранены настройки для персонажа {character_id} в чате {chat_id}.")

    if not also_as_default:
        return True, "Настройки сохранены для этого чата."

    def write_character(record):
        record['advanced_settings'] = advanced_settings_data
        return True
    if character_utils.update_character(character_id, write_character) is None:
        return True, "Настройки чата сохранены, но персонаж для дефолтов не найден."

    logging.info(f"Обновлены настройки по умолчанию для персонажа {character_id}.")
    return True, "Сохранено для чата и как настройки по умолчанию для персонажа."


def save_chat_settings_route(chat_id):
    """Сохраняет продвинутые настройки чата (и опционально дефолты персонажа)."""
    logging.info(f"Запрос POST /save_chat_settings/{chat_id}")

    save_action = request.form.get('save_action')
    if not save_action:
        return fail("Действие для сохранения не определено.")

    character_id = load_chat_settings().get(chat_id, {}).get('active_character_id')
    if not character_id:
        return fail("Активный персонаж не выбран. Настройки не сохранены.")

    try:
        advanced_settings_data = _read_advanced_settings_form()
    except (ValueError, TypeError) as e:
        return fail(f"Ошибка в настройках: {e}")

    saved, message = _store_advanced_settings(
        chat_id, character_id, advanced_settings_data,
        also_as_default=(save_action == 'save_for_chat_and_default'))

    if not saved:
        return fail(message, 500)
    return ok(message)


def reset_chat_settings_route(chat_id):
    """Сбрасывает настройки персонажа в этом чате к его дефолтам."""
    logging.info(f"Запрос POST /reset_chat_settings/{chat_id}")

    active_id = {'id': None, 'had_specifics': True}

    def mutate(chat):
        character_id = chat.get('active_character_id')
        active_id['id'] = character_id
        if not character_id:
            return False
        specifics = chat.get('character_specifics', {})
        if character_id not in specifics:
            active_id['had_specifics'] = False
            return False
        del specifics[character_id]
        if not specifics:
            chat.pop('character_specifics', None)
        return True

    changed = settings_manager.update_chat_settings_for(chat_id, mutate)
    if not active_id['id']:
        return fail("Не выбран персонаж, настройки которого нужно сбросить.")
    if not active_id['had_specifics']:
        return ok("Здесь и так используются настройки персонажа по умолчанию.")
    if not changed:
        return fail("Не удалось сохранить сброс настроек.", 500)
    return ok("Настройки сброшены к значениям персонажа по умолчанию.")


def apply_preset_route(chat_id):
    """Накладывает пресет на текущие настройки чата."""
    preset_id = request.form.get('preset_id', '')
    logging.info(f"Запрос POST /apply_preset/{chat_id} (пресет '{preset_id}')")

    character_id = load_chat_settings().get(chat_id, {}).get('active_character_id')
    if not character_id:
        return fail("Сначала выберите персонажа для этого чата.")

    current = get_chat_settings(chat_id)
    updated, error = presets_module.apply_preset(preset_id, current)
    if error:
        return fail(error)

    # Оставляем только те ключи, которые реально хранятся в advanced_settings.
    advanced = {k: v for k, v in updated.items() if k in DEFAULT_CHAT_SETTINGS}

    saved, message = _store_advanced_settings(
        chat_id, character_id, advanced, also_as_default=False)
    if not saved:
        return fail(message, 500)

    preset = presets_module.get_preset(preset_id)
    return ok(f"Применён пресет «{preset['name']}».", settings=advanced)


def list_presets_route():
    return ok(presets=presets_module.list_presets())


def set_chat_model_route(chat_id):
    """Сохраняет модель для этого чата - в настройки активного персонажа в чате.

    Единственная точка выбора модели: её используют и ручная генерация, и авто-режим.
    """
    model_name = request.form.get('model_name', '').strip()
    logging.info(f"Запрос POST /chat/{chat_id}/set_model ('{model_name}')")

    active = {'id': None}

    def mutate(chat):
        character_id = chat.get('active_character_id')
        active['id'] = character_id
        if not character_id:
            return False
        specifics = chat.setdefault('character_specifics', {}).setdefault(character_id, {})
        specifics.setdefault('advanced_settings', {})['model_name'] = model_name
        return True

    settings_manager.update_chat_settings_for(chat_id, mutate)
    if not active['id']:
        return fail("Сначала выберите персонажа для этого чата.")

    retired = providers.is_retired(model_name)
    if retired:
        return ok(f"Модель сохранена, но её больше нет - ответы пойдут через замену. {retired}", model_name=model_name)
    return ok(f"Модель для чата: {model_name or 'по умолчанию'}.", model_name=model_name)


# ---------------------------------------------------------------------------
# Модели и ключи
# ---------------------------------------------------------------------------

def list_models_route():
    """Список моделей с ценами для выпадающего списка."""
    return ok(models=_model_options(),
              default=BASE_GEMENI_MODEL,
              defaults={'gemini': BASE_GEMENI_MODEL, 'openai': openai_models.DEFAULT_MODEL},
              providers=key_pool.get_status()['providers'],
              retired={**gemini_models.RETIRED_MODELS, **openai_models.RETIRED_MODELS},
              catalog_updated=gemini_models.CATALOG_UPDATED)


def keys_status_route():
    return ok(openai_admin_key_masked=key_pool.openai_admin_key_masked(), **key_pool.get_status())


def copy_keys_route():
    payload = request.get_json(silent=True) or {}
    ids = payload.get('key_ids') if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not ids or any(not isinstance(identity, str) for identity in ids):
        return fail('Выберите ключи для копирования.')
    try:
        response = ok(values=key_pool.key_values_for_copy(ids))
    except ValueError as exc:
        return fail(str(exc))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Pragma'] = 'no-cache'
    return response


def gemini_usage_route():
    """Общая для проектов таблица Gemini, показанная для ключей текущего инстанса."""
    status = key_pool.get_status()
    if status.get('gemini_quota_error'):
        return fail(status['gemini_quota_error'], 500)
    return ok(keys=[k for k in status['keys'] if k['provider'] == 'gemini'],
              blocked_models=status['blocked_models'],
              source='gemini_budget', profile_date=gemini_budget.PROFILE_DATE)


def correct_gemini_usage_route():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict) or not isinstance(payload.get('values'), dict):
        return fail('Ожидались ключ, модель и числовые значения строки.')
    try:
        row = key_pool.correct_gemini_usage(payload.get('key_id'), payload.get('model'), payload['values'])
    except (ValueError, TypeError) as exc:
        return fail(str(exc))
    except Exception as exc:
        logging.exception('Ошибка коррекции общего журнала Gemini')
        return fail(f'Не удалось изменить журнал Gemini: {exc}', 500)
    events.publish('keys', key_pool.get_status())
    return ok('Счётчики и лимиты обновлены для всех проектов с этим ключом. Пауза этой модели на ключе сброшена.', row=row)


def openai_usage_route():
    """Реальное потребление организации OpenAI за сегодня (UTC) - нужен Admin-ключ."""
    summary, error = key_pool.fetch_openai_org_usage()
    if error:
        return fail(error, 502 if 'OpenAI' in error else 400)
    return ok(**summary)


def openai_budget_route():
    """Быстрый приблизительный остаток общих бесплатных групп без принудительного запроса к API."""
    budget = providers.budget()
    if not budget:
        return ok(available=False)
    return ok(available=True, **budget.status())


def save_keys_route():
    """Сохраняет пул ключей.

    Ждёт JSON: {"keys": [{"id": "...", "label": "...", "key": "...", "enabled": true,
                          "provider": "gemini"|"openai"}]}
    Ключ со значением-маской (в нём есть '…') считается неизменённым и берётся
    из уже сохранённых - чтобы не гонять секреты в браузер и обратно.
    """
    payload = request.get_json(silent=True) or {}
    incoming = payload.get('keys')
    if not isinstance(incoming, list):
        return fail("Ожидался список ключей.")

    existing = {k['id']: k for k in key_pool.load_keys()}

    cleaned = []
    for i, item in enumerate(incoming):
        if not isinstance(item, dict):
            continue
        raw_key = (item.get('key') or '').strip()
        key_id = str(item.get('id') or '').strip()

        if '…' in raw_key or not raw_key:
            # Пользователь не менял этот ключ - берём сохранённое значение.
            previous = existing.get(key_id)
            if not previous:
                continue
            raw_key = previous['key']

        cleaned.append({
            'id': key_id or f'key{uuid.uuid4().hex[:8]}',
            'label': (item.get('label') or f'Ключ {i + 1}').strip(),
            'key': raw_key,
            'enabled': bool(item.get('enabled', True)),
            'provider': item.get('provider') or (existing.get(key_id) or {}).get('provider') or 'gemini',
        })

    # Admin-ключ: отсутствует в payload - не трогаем; маска - не трогаем; '' - убираем.
    admin_key = payload.get('openai_admin_key')
    if admin_key is not None:
        admin_key = str(admin_key).strip()
        if '…' in admin_key:
            admin_key = None

    if not key_pool.save_keys(cleaned, openai_admin_key=admin_key):
        return fail("Не удалось сохранить файл с ключами.", 500)

    status = key_pool.get_status()
    events.publish('keys', status)
    return ok(f"Сохранено ключей: {len(cleaned)}.",
              openai_admin_key_masked=key_pool.openai_admin_key_masked(), **status)


# ---------------------------------------------------------------------------
# Персонажи
# ---------------------------------------------------------------------------

def set_active_character(chat_id):
    logging.info(f"Запрос POST /chat/{chat_id}/set_active_character")
    character_id = request.form.get('character_id')

    character = character_utils.get_character(character_id)
    if not character:
        return fail("Персонаж не найден.")

    def mutate(chat):
        chat['active_character_id'] = character_id
        return True

    settings_manager.update_chat_settings_for(chat_id, mutate)
    return ok(f"Выбран персонаж «{character.get('name', 'без имени')}».")


def create_character():
    logging.info("Запрос POST /character/create")
    character_name = request.form.get('new_character_name', '').strip() or 'Новый персонаж'

    new_id = character_utils.create_new_character(character_name)
    if not new_id:
        return fail("Не удалось создать персонажа.", 500)

    return ok(f"Персонаж «{character_name}» создан.", character_id=new_id)


def character_draft_defaults_route(chat_id):
    """Дефолты для модалки «Создать персонажа из чата»."""
    defaults = character_from_chat.draft_defaults(chat_id)
    defaults['models'] = _model_options(include_live=False)
    return jsonify({'status': 'success', **defaults})


def character_draft_route(chat_id):
    """Генерирует черновик персонажа из истории чата. Долгая операция."""
    payload = request.get_json(silent=True) or {}
    try:
        character_id, warnings = character_from_chat.draft_character(chat_id, payload)
    except RuntimeError as exc:
        return fail(str(exc))
    except Exception as exc:
        logging.exception("Черновик персонажа упал")
        return fail(f"Не удалось создать черновик: {exc}", 500)
    return ok("Черновик персонажа создан - проверьте и доработайте.",
              character_id=character_id, warnings=warnings)


def copy_character_route(character_id):
    source = character_utils.get_character(character_id)
    if not source:
        return fail("Персонаж не найден.", 404)
    name = request.form.get('name', '').strip() or f"{source.get('name', 'Персонаж')} (копия)"
    new_id = character_utils.copy_character(character_id, name)
    if not new_id:
        return fail("Не удалось скопировать персонажа.", 500)
    settings_manager.copy_character_specifics(character_id, new_id)
    return ok(f"Создана копия «{name}».", character_id=new_id)


def _character_busy_reason(character_id):
    """Почему персонажа нельзя удалить прямо сейчас (в этом инстансе), или None."""
    with app_state.auto_mode_lock:
        running = [chat_id for chat_id, info in app_state.auto_mode_workers.items()
                   if info.get('thread') and info['thread'].is_alive()]
    for chat_id in running:
        if get_chat_settings(chat_id).get('active_character_id') == character_id:
            return f"в чате {chat_id} с ним работает авто-режим"
    if scattered_chatting.is_running() and scattered_chatting.load_config().get('character_id') == character_id:
        return "с ним работает разрозненный режим"
    return None


def delete_character_route(character_id):
    character = character_utils.get_character(character_id)
    if not character:
        return fail("Персонаж не найден.", 404)
    busy = _character_busy_reason(character_id)
    if busy:
        return fail(f"Нельзя удалить: {busy}. Сначала выключите его.")
    if not character_utils.delete_character(character_id):
        return fail("Не удалось удалить персонажа.", 500)
    settings_manager.forget_character(character_id)
    return ok(f"Персонаж «{character.get('name', 'без имени')}» удалён.")


def _is_memory_model(model):
    return openai_models.is_text_model(model) or (
        model.startswith('gemini-') and gemini_models.is_text_model(model) and not gemini_models.is_retired(model))


def merge_memory(current, submitted, base):
    """Память из формы персонажа без потери записей, которые бот добавил, пока форма была открыта.

    base - память, которую форма показала при открытии. Если пользователь её не менял, остаётся
    текущая память из файла. Если менял - берётся его текст, а к нему дописываются строки,
    появившиеся в файле после открытия формы (их нет ни в base, ни в форме).
    Без base (старая страница) форма, как раньше, заменяет память целиком.
    """
    if base is None:
        return submitted
    current = (current or '').replace('\r\n', '\n')
    submitted = (submitted or '').replace('\r\n', '\n')
    base = base.replace('\r\n', '\n')
    if submitted == base:
        return current
    known = set(base.split('\n')) | set(submitted.split('\n'))
    added = [line for line in current.split('\n') if line.strip() and line not in known]
    if not added:
        return submitted
    return submitted.rstrip('\n') + '\n' + '\n'.join(added)


def save_character(character_id, chat_id):
    """Сохраняет данные персонажа и контекст, специфичный для этого чата."""
    logging.info(f"Запрос POST /character/save/{character_id} для чата {chat_id}")

    if 'memory_model_chain' in request.form:
        try:
            memory_chain = model_fallbacks.parse_chain(request.form.get('memory_model_chain') or '')
        except ValueError as exc:
            return fail(str(exc))
    elif 'memory_model_name' in request.form:
        memory_model = (request.form.get('memory_model_name') or '').strip()
        memory_chain = [memory_model] if memory_model else []
    else:
        memory_chain = None
    if memory_chain is not None:
        memory_chain = list(dict.fromkeys(memory_chain))
        for memory_model in memory_chain:
            if not _is_memory_model(memory_model):
                return fail(f"«{memory_model}» не подходит для памяти: выберите текстовую модель из списка.")

    try:
        memory_compress_every = max(0, int(request.form.get('memory_compress_every') or 0))
    except ValueError:
        return fail("«Сжимать раз в N пополнений» - нужно целое число.")

    memory_prompt_base = request.form.get('memory_prompt_base')
    result = {'memory_prompt': ''}

    def mutate(record):
        if memory_chain is not None:
            record['memory_model_chain'] = memory_chain
            record['memory_model_name'] = memory_chain[0] if memory_chain else ''
        if 'memory_compress_present' in request.form:
            record['memory_compress_every'] = memory_compress_every
            record['memory_write_decision'] = \
                request.form.get('memory_write_decision') in ('true', 'on', '1')
            record['memory_compress_decision'] = \
                request.form.get('memory_compress_decision') in ('true', 'on', '1')
        for field in ('character_name', 'personality_prompt', 'memory_prompt',
                      'system_commands_prompt', 'memory_update_prompt', 'buttons_prompt',
                      'dm_commands_prompt', 'keyboard_prompt', 'bot_commands_prompt',
                      'memory_write_decision_prompt', 'memory_compress_prompt',
                      'memory_compress_decision_prompt'):
            if field not in request.form:
                continue
            key = 'name' if field == 'character_name' else field
            value = request.form.get(field)
            if field == 'memory_prompt':
                value = merge_memory(record.get('memory_prompt', ''), value, memory_prompt_base)
            record[key] = value
        result['memory_prompt'] = record.get('memory_prompt', '')
        result['name'] = record.get('name', '')
        return True

    updated = character_utils.update_character(character_id, mutate)
    if updated is None:
        return fail("Персонаж для сохранения не найден.")

    def write_context(chat):
        specifics = chat.setdefault('character_specifics', {}).setdefault(character_id, {})
        specifics['chat_context_prompt'] = request.form.get('chat_context_prompt', '')
        return True
    settings_manager.update_chat_settings_for(chat_id, write_context)
    logging.info(f"Контекст для персонажа {character_id} в чате {chat_id} обновлён.")

    return ok(f"Персонаж «{result.get('name') or 'без имени'}» сохранён.",
              memory_prompt=result['memory_prompt'])


def export_chat_route(chat_id):
    """Скачивает историю чата за диапазон дат в виде JSON-файла.

    Query-параметры:
        from, to - локальное время в формате datetime-local: 'YYYY-MM-DDTHH:MM'.
    """
    logging.info(f"Запрос GET /export/{chat_id} from={request.args.get('from')} to={request.args.get('to')}")

    def parse(name):
        raw = (request.args.get(name) or '').strip()
        if not raw:
            return None
        # datetime-local: '2026-08-01T14:30' или с секундами
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None

    dt_from = parse('from')
    dt_to = parse('to')
    if not dt_from or not dt_to:
        return fail("Укажите диапазон 'from' и 'to' в формате YYYY-MM-DDTHH:MM.")
    if dt_from > dt_to:
        return fail("Начало диапазона позже его конца.")
    if dt_to - dt_from > timedelta(days=366):
        return fail("Диапазон больше года - сузьте его, иначе выгрузка будет слишком долгой.")

    # Экспорт может занимать минуты для длинных периодов - расширяем таймаут.
    payload, error = run_in_telegram_loop(
        export_chat_range(chat_id, dt_from, dt_to), timeout=600)
    if error:
        return fail(f"Не удалось выгрузить историю: {error}", 500)

    body = json.dumps(payload, ensure_ascii=False, indent=2)

    stamp_from = dt_from.strftime('%Y%m%d_%H%M')
    stamp_to = dt_to.strftime('%Y%m%d_%H%M')
    # Не даём пользовательскому имени чата попасть в имя файла - только id.
    filename = f'chat_{chat_id}_{stamp_from}-{stamp_to}.json'

    response = Response(body, mimetype='application/json; charset=utf-8')
    response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    response.headers['Cache-Control'] = 'no-store'
    return response


def update_memory_route(chat_id):
    """Сжимает недавнюю историю в одну строку памяти персонажа."""
    logging.info(f"Запрос POST /chat/{chat_id}/update_memory")

    settings_to_use = get_chat_settings(chat_id)
    character_id = settings_to_use.get('active_character_id')

    if not character_id:
        return fail("Не выбран персонаж для обновления памяти.")

    limit_for_memory = settings_to_use.get(
        'num_messages_to_fetch', DEFAULT_CHAT_SETTINGS['num_messages_to_fetch'])
    logging.info(f"Для анализа памяти будет использовано {limit_for_memory} сообщений.")

    chat_info, _ = run_in_telegram_loop(get_chat_info(chat_id))
    history, history_error = run_in_telegram_loop(
        get_formatted_history(chat_id, limit=limit_for_memory, settings=settings_to_use))

    if history_error:
        return fail(f"Ошибка получения истории для анализа: {history_error}", 500)
    if not history:
        return fail("История сообщений пуста, нечего добавлять в память.")

    memory, error = character_utils.update_character_memory(
        character_id=character_id,
        chat_name=chat_info.get('name', str(chat_id)) if chat_info else str(chat_id),
        is_group=chat_id < 0,
        chat_history=history,
        model_name=settings_to_use.get('model_name') or BASE_GEMENI_MODEL,
        allow_paid_overage=bool(settings_to_use.get('allow_paid_overage')),
    )

    events.publish('keys', key_pool.get_status())

    if error:
        return fail(f"Ошибка обновления памяти: {error}", 500)

    return ok("Память персонажа обновлена.", memory_prompt=memory)


# ---------------------------------------------------------------------------
# Голосовые звонки
# ---------------------------------------------------------------------------

def calls_availability_route():
    """Можно ли вообще поднимать звонок в этом инстансе."""
    return jsonify({
        'available': calls.is_available(),
        'reason': calls.unavailable_reason(),
    })


def calls_voices_route():
    """Список доступных голосов Gemini Live (30 prebuilt)."""
    try:
        import ai_router
        voices = ai_router.voices.prebuilt()
    except Exception as exc:
        return jsonify({'voices': [], 'error': str(exc)})
    return jsonify({'voices': voices})


def voice_models_route():
    """TTS-модели для голосовых: лимиты на ключ, остаток на сегодня и TTS-лестница."""
    import ai_router
    try:
        models = voice_messages.tts_models_for_ui()
        chain = ai_router.default_tts_chain()
    except Exception as exc:
        return jsonify({'models': [], 'error': str(exc)})
    return jsonify({'models': models, 'chain': chain, 'default': voice_messages.DEFAULT_TTS_MODEL})


# ---------------------------------------------------------------------------
# Мастерская голосов (только голосовые сообщения: Live знает лишь базовые голоса)
# ---------------------------------------------------------------------------

def _workshop_fail(exc):
    logging.warning('[voice] Мастерская голосов: %s', exc)
    return fail(getattr(exc, 'message', None) or str(exc))


def voices_custom_route():
    """Свои голоса; ?current=<id> добавляет подпись выбранного голоса голосовых."""
    current = (request.args.get('current') or '').strip()
    try:
        voices = voice_workshop.custom_voices()
        current_label = voice_workshop.label(voice_workshop.check_id(current)) if current else ''
    except Exception as exc:
        return _workshop_fail(exc)
    return jsonify({'voices': voices, 'current_label': current_label})


def voices_sync_route():
    try:
        voices = voice_workshop.sync()
    except Exception as exc:
        return _workshop_fail(exc)
    return ok(f'Своих голосов в проектах ключей: {len(voices)}.', voices=voices)


def voices_design_route():
    form = request.form
    try:
        voice = voice_workshop.design(form.get('description', ''), (form.get('name') or '').strip(),
                                      (form.get('gender') or '').strip(), (form.get('language') or '').strip())
    except Exception as exc:
        return _workshop_fail(exc)
    return ok(f'Голос «{voice["name"] or voice["id"]}» создан.', voice=voice)


def voices_clone_route():
    source, consent = request.files.get('source'), request.files.get('consent')
    try:
        voice = voice_workshop.clone(source.read() if source else b'', consent.read() if consent else b'',
                                     (request.form.get('name') or '').strip())
    except Exception as exc:
        return _workshop_fail(exc)
    return ok(f'Голос «{voice["name"] or voice["id"]}» склонирован.', voice=voice)


def voices_delete_route(voice_id):
    try:
        voice_workshop.delete(voice_id)
    except Exception as exc:
        return _workshop_fail(exc)
    return ok('Голос удалён из проекта Google.')


def voices_sample_route(voice_id):
    try:
        path = voice_workshop.sample(voice_id)
    except Exception as exc:
        return _workshop_fail(exc)
    return send_file(path, mimetype='audio/wav', max_age=0)


def voices_library_route():
    args = request.args
    try:
        data = voice_workshop.library(args.get('search', ''), args.get('gender', ''), args.get('pitch', ''),
                                      args.get('language', ''))
    except Exception as exc:
        return _workshop_fail(exc)
    return jsonify(data)


def voices_draft_route(chat_id):
    """Черновик описания голоса по личности активного персонажа чата."""
    settings = get_chat_settings(chat_id)
    character = character_utils.get_character(settings.get('active_character_id') or '')
    if not character:
        return fail('Сначала выберите персонажа.')
    try:
        draft = voice_workshop.draft_description(character, settings)
    except Exception as exc:
        return _workshop_fail(exc)
    return ok(f'Черновик написала {draft["model"]}.', **draft)


def calls_live_models_route():
    """Live-модели Gemini из каталога gemini_budget (dropdown в табе «Звонки»)."""
    try:
        import ai_router
        import gemini_budget as gb
        models = [{
            'id': m.get('id'),
            'label': m.get('label'),
            'status': m.get('status'),
            'note': m.get('note') or '',
            'duplex': ai_router.is_duplex_model(m.get('id') or ''),
            'limits': m.get('limits'),
        } for m in gb.models(task='live')]
    except Exception as exc:
        return jsonify({'models': [], 'error': str(exc), 'default': calls.DEFAULT_LIVE_MODEL})
    return jsonify({'models': models, 'default': calls.DEFAULT_LIVE_MODEL})


def calls_voice_sample_route(voice):
    """Отдать WAV с короткой фразой выбранным голосом.

    Файл кэшируется в `data/voice_samples/<voice>.wav`. Если его нет -
    синтезируем через `ai_router.generate(audio=True)` (одна Live-сессия) и
    кладём туда. Для разных голосов фразы одинаковые - проще сравнивать на
    слух."""
    import ai_router
    name = (voice or '').strip()
    if not ai_router.voices.is_prebuilt(name):
        return fail('Голос не из списка prebuilt.', 404)
    name = ai_router.voices.canonical(name)
    folder = instance_paths.private_path('voice_samples')
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f'{name}.wav')
    if not os.path.exists(path):
        try:
            result = ai_router.generate(
                prompt='Привет! Это пример моего голоса - так я буду звучать во время звонков.',
                model=calls.DEFAULT_LIVE_MODEL, audio=True, voice=name)
            result.save(path)
        except Exception as exc:
            logging.exception('[calls] voice sample generation failed')
            return fail(f'Не удалось сгенерировать семпл голоса: {exc}', 500)
    return send_file(path, mimetype='audio/wav', max_age=0,
                     download_name=f'{name}.wav')


def calls_state_route(chat_id):
    """Текущее состояние звонка этого чата (для баннера на chat-странице)."""
    return jsonify(calls.get_state(chat_id))


def calls_active_route():
    """Все активные звонки (index-страница)."""
    return jsonify({'calls': calls.list_active()})


def calls_start_route(chat_id):
    """Инициировать исходящий звонок."""
    if not calls.is_available():
        return fail(calls.unavailable_reason() or 'Звонки недоступны.')
    settings = get_chat_settings(chat_id)
    # Звонок-напоминание: {"speaker": "character"|"alarm", "reason": "...", "mode": "live"|"audio"}.
    body = request.get_json(silent=True) or {}
    speaker = body.get('speaker')
    character_id = settings.get('active_character_id')
    character_data = character_utils.get_character(character_id) if character_id else None
    opening = ''
    playback_pcm = b''
    if speaker:
        settings, character_data, opening, speaker = calls.reminder_call_profile(
            settings, character_data, speaker, body.get('reason'))
        if body.get('mode') == 'audio':
            settings = dict(settings, calls_barge_in_ms=0)
            try:
                playback_pcm = calls.reminder_audio(settings, speaker, body.get('reason'))
            except Exception as exc:
                logging.exception('[calls] reminder TTS failed')
                return fail(f'Не удалось озвучить напоминание: {exc}', 500)
    elif not character_id:
        return fail('Сначала выберите персонажа для чата.')
    elif character_data is None:
        return fail('Персонаж не найден.')
    chat_info, _ = run_in_telegram_loop(get_chat_info(chat_id))
    peer_name = (chat_info or {}).get('name', '')
    video_flag = body.get('video')
    use_video = False if speaker else (bool(video_flag) if video_flag is not None else bool(settings.get('calls_outgoing_video', False)))

    ok_flag, error = run_in_telegram_loop(calls.start_outgoing_async(
        chat_id, settings, character_data, peer_name, opening=opening, playback_pcm=playback_pcm,
        video=use_video), timeout=90)
    if not ok_flag:
        return fail(error or 'Не удалось начать звонок.')
    msg = ('Бот подключился к голосовому чату.' if chat_id < 0
           else ('Видеозвонок инициирован.' if use_video else 'Звонок инициирован.'))
    return ok(msg, call=calls.get_state(chat_id), speaker=speaker)


def resolve_user_route():
    """Найти пользователя по @username: {id, name}."""
    username = (request.args.get('username') or '').strip().lstrip('@')
    if not username:
        return fail('Нужен username.')
    chat_info, error = run_in_telegram_loop(get_chat_info(username))
    if not chat_info:
        return fail(error or 'Пользователь не найден.', code=404)
    return ok(id=chat_info['id'], name=chat_info['name'])


def recent_chats_route():
    """Последние диалоги аккаунта: [{id, name, is_group}]."""
    limit = min(max(request.args.get('limit', 15, type=int), 1), 50)
    chats, error = run_in_telegram_loop(get_chats(limit=limit), timeout=30)
    if error:
        return fail(error, 503)
    return ok(chats=[{'id': c['id'], 'name': c['name'], 'is_group': c['is_group']} for c in chats])


def send_text_route():
    """Отправить простой текст: {"chat_id": int} или {"username": "..."}, плюс "text"."""
    body = request.get_json(silent=True) or {}
    target = body.get('chat_id') or (body.get('username') or '').strip().lstrip('@')
    text = (body.get('text') or '').strip()
    if not target or not text:
        return fail('Нужны получатель и текст.')
    chat_info, error = run_in_telegram_loop(send_plain_message(target, text))
    if not chat_info:
        return fail(error or 'Не удалось отправить.', 404)
    return ok(id=chat_info['id'], name=chat_info['name'])


def calls_discard_route(chat_id):
    """Положить трубку или выйти из голосового чата."""
    ok_flag, error = run_in_telegram_loop(calls.discard_async(chat_id, reason='user'), timeout=15)
    if not ok_flag:
        return fail(error or 'Не удалось завершить звонок.')
    return ok('Вышли из голосового чата.' if chat_id < 0 else 'Звонок завершён.')


def calls_transcript_route(call_id):
    """Отдать транскрипт сохранённого звонка (для раскрытия в истории)."""
    payload = calls.load_call_artifact(call_id)
    if payload is None:
        return fail('Транскрипт не найден.', 404)
    return jsonify(payload)


def whisper_get_route(chat_id):
    """Текущий ожидающий шёпот для чата."""
    return ok(whisper=whispers.get_whisper(chat_id))


def whisper_set_route(chat_id):
    """Задать (или очистить пустым текстом) одноразовый шёпот для следующего ответа в чате."""
    data = request.get_json(silent=True) or {}
    text = str(data.get('text', '')).strip()
    if not text:
        whispers.clear_whisper(chat_id)
        return ok('Шёпот сброшен.', whisper=None)
    item = whispers.set_whisper(chat_id, text)
    triggered = False
    if data.get('send_now'):
        triggered = bot_logic.queue_special_turn(chat_id, 'whisper', '')
    msg = ('Прошептали персонажу — уже пишет ответ.' if triggered
           else 'Прошептали персонажу — учтёт в следующем ответе.')
    return ok(msg, whisper=item, triggered=triggered)


def whisper_clear_route(chat_id):
    """Сбросить ожидающий шёпот для чата."""
    whispers.clear_whisper(chat_id)
    return ok('Шёпот сброшен.', whisper=None)
