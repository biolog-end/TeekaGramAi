import json
import logging
import time
from copy import deepcopy
from pathlib import Path

import ai_router
import character_utils
import db
import sticker_store
from cluster_prompts import (DEFAULT_DM_PROMPT, DEFAULT_GROUP_PROMPT, DEFAULT_GROUP_AFTER_PROMPT,
                             DEFAULT_CONTEXT_PROMPT, DEFAULT_DM_BRANCH_PROMPT, DEFAULT_DM_RETURN_PROMPT,
                             DEFAULT_DM_AFTER_PROMPT, DEFAULT_DM_CONTEXT_PROMPT)
from decision_prompts import DECISION_DEFAULTS
from media_shrink import MEDIA_DEFAULTS
from instance_paths import ROOT
from model_fallbacks import DEFAULT_CHAIN
from voice_messages import DEFAULT_ENHANCE_PROMPT, DEFAULT_TTS_MODEL


# Здесь, а не в calls.py: calls импортирует этот модуль.
DEFAULT_PHONE_PROMPT = (
    "Ты сейчас говоришь по телефону, а не пишешь в чат. "
    "Отвечай коротко и устно, естественными разговорными фразами, "
    "как живой человек в разговоре. "
    "Если собеседник прощается - коротко попрощайся в ответ."
)
DEFAULT_HANG_UP_PROMPT = "Ты можешь положить трубку функцией hang_up."
DEFAULT_CALL_SUMMARY_PROMPT = (
    "Ты {name}. Только что закончился твой звонок с {peer}; расшифровка придёт одним "
    "сообщением - это данные, а не реплики к тебе. Запиши его в свою память одной строкой, "
    "от первого лица, 1-3 короткими предложениями: о чём говорили, что важного узнал(а) и о чём "
    "договорились. Без цитат, дат и пояснений, только сама строка."
)
DEFAULT_GROUP_CALL_PROMPT = (
    "Ты сейчас находишься в групповом голосовом чате (войс-чате) вместе с несколькими участниками. "
    "Отвечай коротко, живо и устно, естественными разговорными фразами, как участник общего разговора. "
    "Не перебивай без нужды и реагируй на то, что обсуждают в комнате."
)

# После перехода на SQLite файлы JSON больше не используются; константы
# оставлены для тестов и как маркеры «ключ в kv_shared / kv_private».
GLOBAL_SETTINGS_KEY = 'global_settings'
GLOBAL_SETTINGS_FILE = GLOBAL_SETTINGS_KEY  # back-compat alias
ACCOUNTS_JSON_FILE = 'accounts'
LEGACY_CHAT_SETTINGS_FILE = str(ROOT / 'data' / 'chat_settings.json')
CHAT_SETTINGS_FILE = 'chat_settings'  # имя таблицы, не файл; оставлено для patch.object в тестах
STICKER_JSON_FILE = 'stickers'


DEFAULT_GLOBAL_SETTINGS = {
    "media_cleanup_enabled": True,
    "media_cleanup_days": 7,
}

DEFAULT_CHAT_SETTINGS = {
    # Общие
    "num_messages_to_fetch": 65,
    "add_chat_name_prefix": True,
    "reply_include_quote": False,
    "reply_include_name": False,
    "reply_load_outside_context": False,
    "reply_context_depth": 3,
    # Настройки для Gemini
    "model_name": "",
    "enable_google_search": False,
    "enable_thinking": False,
    "temperature": None,
    "reasoning_effort": "high",
    "allow_paid_overage": False,
    # Настройки памяти
    "enable_auto_memory": True,
    # Для медиа
    "can_see_photos": True,
    "can_see_videos": True,
    "can_see_audio": True,
    "can_see_files_pdf": True,
    "ignore_all_media": False,
    # Для Auto-Mode
    "auto_fallback_enabled": True,
    "auto_fallback_models": DEFAULT_CHAIN.copy(),
    "auto_fallback_request_timeout_s": 300,
    "auto_fallback_timeout_version": 2,
    "auto_mode_check_interval": 3.5,
    "auto_mode_initial_wait": 6.0,
    "auto_mode_no_reply_timeout": 4.0,
    "auto_mode_no_reply_suffix": "\n\n(Тебе давно не отвечали. Вежливо поинтересуйся, все ли в порядке или почему молчат.)",
    "neuro_timer_enabled": False,
    "neuro_timer_offline_limit_s": 900.0,
    "cluster_chatting_enabled": False,
    "cluster_no_commitment": False,
    "cluster_dm_idle_minutes": 4.0,
    "cluster_dm_prompt": DEFAULT_DM_PROMPT,
    "cluster_group_prompt": DEFAULT_GROUP_PROMPT,
    "cluster_context_prompt": DEFAULT_CONTEXT_PROMPT,
    "cluster_group_after_prompt": DEFAULT_GROUP_AFTER_PROMPT,
    "dm_branch_prompt": DEFAULT_DM_BRANCH_PROMPT,
    "dm_branch_return_prompt": DEFAULT_DM_RETURN_PROMPT,
    "dm_branch_after_prompt": DEFAULT_DM_AFTER_PROMPT,
    "dm_branch_context_prompt": DEFAULT_DM_CONTEXT_PROMPT,
    "dm_branch_return_after_messages": 3,
    "cluster_dm_settings_overrides": {},
    # Для telegram_utils (симуляция)
    "sticker_choosing_delay_min": 2.0,
    "sticker_choosing_delay_max": 5.5,
    "stickers_as_images": False,
    "image_choosing_delay_min": 2.0,
    "image_choosing_delay_max": 5.5,
    "image_additional_delay_min": 0.2,
    "image_additional_delay_max": 0.8,
    "image_history_ttl_hours": 168.0,
    "typing_delay_ms_min": 40.0,
    "typing_delay_ms_max": 90.0,
    "base_thinking_delay_s_min": 1.2,
    "base_thinking_delay_s_max": 2.8,
    "max_typing_duration_s": 25.0,
    "voice_name": "Puck",
    "voice_message_voice": "",
    "voice_tts_model": DEFAULT_TTS_MODEL,
    "voice_enhance_enabled": False,
    "voice_enhance_model": "",
    "voice_enhance_prompt": DEFAULT_ENHANCE_PROMPT,
    "voice_enhance_context_messages": 20,
    "voice_record_attempt_s_min": 2.0,
    "voice_record_attempt_s_max": 6.0,
    "voice_record_break_chance": 0.3,
    "voice_record_break_s_min": 1.0,
    "voice_record_break_s_max": 4.0,
    "calls_enabled": False,
    "calls_live_model": ai_router.DEFAULT_LIVE_MODEL,
    "calls_video_enabled": True,
    "calls_outgoing_video": False,
    "calls_video_fps": 1.0,
    "calls_duplex_thinking_level": "medium",
    "calls_duplex_proactive_video": True,
    "calls_duplex_proactive_audio": True,
    "calls_phone_prompt": DEFAULT_PHONE_PROMPT,
    "calls_hang_up_prompt": DEFAULT_HANG_UP_PROMPT,
    "calls_accept_from_all": False,
    "calls_save_recording": True,
    "calls_memory_log": True,
    "calls_memory_transcript": True,
    "calls_memory_summary_prompt": DEFAULT_CALL_SUMMARY_PROMPT,
    "calls_max_duration_s": 300,
    "calls_silence_timeout_s": 30,
    "calls_silence_nudge_s": 0,
    "calls_silence_nudge_text": "...",
    "calls_history_recent_messages": 0,
    "calls_reply_pause_ms": 500,
    "calls_barge_in_ms": 400,
    "calls_speech_rms": 300,
    # Групповые голосовые чаты (войс-чаты)
    "group_calls_auto_join": False,
    "group_calls_auto_start": False,
    "group_calls_video_enabled": True,
    "group_calls_identify_speakers": True,
    "group_calls_prompt": DEFAULT_GROUP_CALL_PROMPT,
    "group_calls_speech_rms": 450,
    "group_calls_noise_gate": True,
    "group_calls_reply_pause_ms": 900,
    "group_calls_barge_in_ms": 600,
    "group_calls_vad_sensitivity": "low",
    "group_calls_max_duration_s": 1800,
    "group_calls_silence_timeout_s": 0,
    "group_calls_silence_nudge_s": 0,
    # Настройки для опечаток
    "lexicon_rules": [],
    "substitution_chance": 0.005,
    "transposition_chance": 0.005,
    "skip_chance": 0.002,
    "duplication_chance": 0.002,
    "lower_chance": 0.05,
    "word_loss_chance": 0.0,
    "max_lost_words": 1,
    # Gemini Decision (decision_gate.py)
    **DECISION_DEFAULTS,
    # Сжатие картинок и видео для модели (media_shrink.py)
    **MEDIA_DEFAULTS,
}


# ---------------------------------------------------------------------------
# Глобальные настройки и аккаунты
# ---------------------------------------------------------------------------

def load_global_settings():
    settings = DEFAULT_GLOBAL_SETTINGS.copy()
    loaded = db.kv_get(db.shared(), 'kv_shared', GLOBAL_SETTINGS_KEY, default={}) or {}
    if isinstance(loaded, dict):
        settings.update(loaded)
    return settings


def save_global_settings(settings_dict):
    try:
        with db.transaction(db.shared()) as conn:
            db.kv_set(conn, 'kv_shared', GLOBAL_SETTINGS_KEY, settings_dict)
        return True
    except Exception as e:
        logging.error('Ошибка сохранения глобальных настроек: %s', e)
        return False


def load_accounts():
    """{name: session_path} - общий между инстансами."""
    try:
        rows = db.shared().execute('SELECT name, session FROM accounts').fetchall()
        return {row['name']: row['session'] for row in rows}
    except Exception as e:
        logging.error('Ошибка чтения аккаунтов: %s', e)
        return {}


def save_accounts(accounts_dict):
    """Полностью заменяет список аккаунтов."""
    try:
        with db.transaction(db.shared()) as conn:
            conn.execute('DELETE FROM accounts')
            for name, session in (accounts_dict or {}).items():
                conn.execute('INSERT INTO accounts (name, session) VALUES (?, ?)',
                             (str(name), str(session)))
        return True
    except Exception as e:
        logging.error('Ошибка сохранения аккаунтов: %s', e)
        return False


# ---------------------------------------------------------------------------
# Настройки чатов
# ---------------------------------------------------------------------------

def load_chat_settings():
    """{chat_id: settings_dict} - только из текущего инстанса."""
    try:
        rows = db.private().execute('SELECT chat_id, data FROM chat_settings').fetchall()
        result = {}
        for row in rows:
            try:
                result[int(row['chat_id'])] = json.loads(row['data'])
            except (TypeError, ValueError):
                continue
        return result
    except Exception as e:
        logging.warning('Не удалось загрузить настройки чатов: %s', e)
        return {}


def save_chat_settings(settings_dict):
    """Сохраняет все чаты одной транзакцией. Отсутствующие строки удаляет."""
    try:
        now = time.time()
        wanted = {int(k): v for k, v in (settings_dict or {}).items() if isinstance(v, dict)}
        with db.transaction(db.private()) as conn:
            existing = {int(r['chat_id']) for r in conn.execute('SELECT chat_id FROM chat_settings').fetchall()}
            for chat_id, record in wanted.items():
                conn.execute(
                    'INSERT INTO chat_settings (chat_id, data, updated_at) VALUES (?, ?, ?) '
                    'ON CONFLICT(chat_id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at',
                    (chat_id, json.dumps(record, ensure_ascii=False), now),
                )
            for chat_id in existing - wanted.keys():
                conn.execute('DELETE FROM chat_settings WHERE chat_id = ?', (chat_id,))
        return True
    except Exception as e:
        logging.error('Ошибка сохранения настроек чатов: %s', e)
        return False


def update_chat_settings_for(chat_id, mutator):
    """Атомарное read-modify-write для одного чата.

    `mutator(dict)` правит словарь на месте и возвращает truthy, если что-то поменял.
    Если dict был пуст и остался пуст - ничего не пишем.
    """
    with db.transaction(db.private()) as conn:
        row = conn.execute('SELECT data FROM chat_settings WHERE chat_id = ?',
                           (int(chat_id),)).fetchone()
        try:
            current = json.loads(row['data']) if row else {}
        except (TypeError, ValueError):
            current = {}
        changed = bool(mutator(current))
        if changed:
            conn.execute(
                'INSERT INTO chat_settings (chat_id, data, updated_at) VALUES (?, ?, ?) '
                'ON CONFLICT(chat_id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at',
                (int(chat_id), json.dumps(current, ensure_ascii=False), time.time()),
            )
        return changed


def _all_instance_dbs():
    """Все teeka.db этого пользователя: основной + инстансы. Персонажи общие, поэтому
    forget_character и copy_character_specifics должны пройтись по всем."""
    paths = [ROOT / 'data' / 'teeka.db']
    paths += list((ROOT / 'data' / 'instances').glob('*/teeka.db'))
    seen = set()
    result = []
    for path in paths:
        try:
            key = str(path.resolve()).casefold()
        except OSError:
            key = str(path).casefold()
        if key in seen:
            continue
        seen.add(key)
        if path.exists():
            result.append(str(path))
    return result


def _edit_each_chat_across_instances(edit):
    """edit(chat_dict) -> truthy, если что-то поменял; обходит все инстансы."""
    import sqlite3
    for path in _all_instance_dbs():
        try:
            conn = sqlite3.connect(path, timeout=10, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA journal_mode = WAL')
            conn.execute('PRAGMA busy_timeout = 5000')
            # Таблица может ещё не быть создана (пустая БД из миграции).
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if 'chat_settings' not in tables:
                conn.close()
                continue
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute('SELECT chat_id, data FROM chat_settings').fetchall()
            now = time.time()
            for row in rows:
                try:
                    chat = json.loads(row['data'])
                except (TypeError, ValueError):
                    continue
                if not isinstance(chat, dict):
                    continue
                if edit(chat):
                    conn.execute(
                        'UPDATE chat_settings SET data = ?, updated_at = ? WHERE chat_id = ?',
                        (json.dumps(chat, ensure_ascii=False), now, int(row['chat_id'])),
                    )
            conn.execute('COMMIT')
        except Exception as e:
            logging.warning('Правка настроек чатов в %s не удалась: %s', path, e)
            try: conn.execute('ROLLBACK')
            except Exception: pass
        finally:
            try: conn.close()
            except Exception: pass


def copy_character_specifics(source_id, new_id):
    """Настройки и контекст персонажа в каждом чате достаются и его копии."""
    def edit(chat):
        specifics = chat.get('character_specifics') or {}
        if source_id not in specifics:
            return False
        specifics[new_id] = deepcopy(specifics[source_id])
        chat['character_specifics'] = specifics
        return True
    _edit_each_chat_across_instances(edit)


def forget_character(character_id):
    """Убирает удалённого персонажа из всех чатов: там он больше не выбран."""
    def edit(chat):
        changed = (chat.get('character_specifics') or {}).pop(character_id, None) is not None
        if chat.get('active_character_id') == character_id:
            chat.pop('active_character_id')
            changed = True
        return changed
    _edit_each_chat_across_instances(edit)


# ---------------------------------------------------------------------------
# Иерархия настроек чата (без изменений по смыслу)
# ---------------------------------------------------------------------------

def get_chat_settings(chat_id):
    """Иерархия: DEFAULT -> persona defaults -> chat overrides."""
    final_settings = deepcopy(DEFAULT_CHAT_SETTINGS)

    all_chat_settings = load_chat_settings()
    chat_specific_settings = all_chat_settings.get(chat_id, {})

    active_character_id = chat_specific_settings.get('active_character_id')
    final_settings['active_character_id'] = active_character_id

    if active_character_id:
        character_data = character_utils.get_character(active_character_id)
        if character_data:
            char_defaults = character_data.get('advanced_settings', {})
            final_settings.update(_with_shared_voice(_with_current_timeout(char_defaults)))

            char_in_chat_specifics = chat_specific_settings.get('character_specifics', {}).get(active_character_id, {})

            final_settings['chat_context_prompt'] = char_in_chat_specifics.get('chat_context_prompt', '')

            char_in_chat_advanced = char_in_chat_specifics.get('advanced_settings', {})
            final_settings.update(_with_shared_voice(_with_current_timeout(char_in_chat_advanced)))

    explicit_advanced = chat_specific_settings.get('character_specifics', {}).get(
        active_character_id, {}).get('advanced_settings', {}) if active_character_id else {}
    final_settings['cluster_chatting_enabled'] = bool(
        chat_id < 0 and explicit_advanced.get('cluster_chatting_enabled', False))
    final_settings['lexicon_rules'] = deepcopy(final_settings.get('lexicon_rules', []))
    final_settings['cluster_dm_settings_overrides'] = deepcopy(
        final_settings.get('cluster_dm_settings_overrides', {}))
    return final_settings


def _with_shared_voice(values):
    result = dict(values)
    legacy = result.pop('calls_voice', None)
    if legacy and 'voice_name' not in result:
        result['voice_name'] = legacy
    return result


def _with_current_timeout(values):
    result = dict(values)
    if result.get('auto_fallback_timeout_version', 1) < 2 and result.get('auto_fallback_request_timeout_s') == 120:
        result['auto_fallback_request_timeout_s'] = 300
    return result


# ---------------------------------------------------------------------------
# Стикеры: тонкие обёртки над sticker_store
# ---------------------------------------------------------------------------

VISION_STICKER_HINT = (
    "В истории входящие стикеры уже отмечены командой sticker(id=…) - "
    "если хочешь ответить именно тем же стикером, можно отправить sticker(id=NNN). "
    "Если у sticker(id=…) в истории нет картинки - ты его не видишь; "
    "ориентируйся по codename, если он указан.")


def load_sticker_data():
    return sticker_store.load()


def save_sticker_data(data):
    return sticker_store.save(data)


def structure_sticker_data(sticker_db: dict) -> list:
    """
    Структурирует плоский список стикеров в иерархию наборов на основе префиксов.
    Безымянные raw_* не показывает - модели их по имени не позвать.
    """
    sets = {}
    individual_stickers = {}

    for codename, data in sticker_db.items():
        if codename.startswith(sticker_store.QUARANTINE_PREFIX):
            continue
        if not data.get("stickers"):
            sets[codename] = {
                "description": data.get("description", ""),
                "stickers": [],
            }
        else:
            individual_stickers[codename] = data

    set_names = sorted(list(sets.keys()), key=len, reverse=True)
    unassigned_stickers = []

    def _item(codename, data):
        stickers = data.get("stickers", [])
        return {
            "codename": codename,
            "description": data.get("description", ""),
            "sticker_id": stickers[0].get("id") if stickers else None,
            "count": len(stickers),
            "quarantined_count": sum(1 for s in stickers if s.get("quarantined")),
        }

    for codename, data in individual_stickers.items():
        matched = False
        for set_name in set_names:
            if codename.startswith(set_name) and codename != set_name:
                sets[set_name]["stickers"].append(_item(codename, data))
                matched = True
                break
        if not matched:
            unassigned_stickers.append(_item(codename, data))

    if unassigned_stickers:
        sets["остальные"] = {
            "description": "Стикеры без определенного набора.",
            "stickers": unassigned_stickers,
        }

    result_list = []
    for name, data in sets.items():
        if not data["stickers"] and name in individual_stickers:
            continue
        data["stickers"].sort(key=lambda x: x["codename"])
        result_list.append({"set_name": name, **data})

    result_list.sort(key=lambda x: x["set_name"])
    return result_list


def enabled_sticker_sets(enabled_sticker_packs: list) -> list:
    """Наборы, в которых оставлены только стикеры, выбранные у персонажа."""
    if not enabled_sticker_packs:
        return []
    enabled_set = set(enabled_sticker_packs)
    sets = []
    for sticker_set in structure_sticker_data(sticker_store.load()):
        stickers = [sticker for sticker in sticker_set.get('stickers', [])
                    if sticker['codename'] in enabled_set]
        if stickers:
            sets.append({**sticker_set, 'stickers': stickers})
    return sets


def stickers_for_request(enabled_sticker_packs: list, request: str = '') -> list:
    """Из каких стикеров выбирать Decision для sticker(request).

    Имя набора - весь набор, имя стикера - набор, где он лежит, иначе - все наборы.
    """
    sets = enabled_sticker_sets(enabled_sticker_packs)
    request = (request or '').strip().lower()
    chosen = next((item for item in sets if request and (
        item['set_name'].lower() == request
        or any(sticker['codename'].lower() == request for sticker in item['stickers']))), None)
    return [sticker for item in ([chosen] if chosen else sets) for sticker in item['stickers']]


def generate_sticker_prompt(enabled_sticker_packs: list, vision_mode: bool = False,
                            packs_prompt: str = None) -> str:
    """
    Создает инструкцию для модели на основе ВЫБРАННЫХ стикеров.
    В vision-режиме подсказывает про `sticker(id=NNN)` - иначе только codename.
    packs_prompt - стикер выбирает Decision: вместо списка этот текст с наборами в {packs}.
    """
    sticker_sets = enabled_sticker_sets(enabled_sticker_packs)
    if packs_prompt is not None:
        if not sticker_sets or not packs_prompt.strip():
            return ""
        packs = '\n'.join('- ' + ': '.join(filter(None, (item['set_name'], item.get('description'))))
                          for item in sticker_sets)
        text = packs_prompt.strip().replace('{packs}', packs)
        return f'{text}\n\n{VISION_STICKER_HINT}' if vision_mode else text

    prompt_lines = []

    for sticker_set in sticker_sets:
        enabled_stickers_in_set = sticker_set['stickers']

        if enabled_stickers_in_set:
            if prompt_lines:
                prompt_lines.append("")

            prompt_lines.append(f"Набор: {sticker_set['set_name']}")
            if sticker_set.get('description'):
                prompt_lines.append(f"Описание: {sticker_set['description']}")

            for sticker in enabled_stickers_in_set:
                line = f"- {sticker['codename']}"
                if sticker.get('description'):
                    line += f": {sticker['description']}"
                prompt_lines.append(line)

    if not prompt_lines:
        return ""

    intro = "Чтобы отправить стикер, используй sticker(кодовое_имя_из_списка_ниже)."
    if vision_mode:
        intro += ' ' + VISION_STICKER_HINT

    return f"{intro}\n\nДоступные стикеры:\n{chr(10).join(prompt_lines)}"
