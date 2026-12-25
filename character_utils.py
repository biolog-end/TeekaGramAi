import json
import logging
import threading
import time
import uuid
import re
from copy import deepcopy
from datetime import datetime

import db
from decision_prompts import DEFAULT_MEMORY_WRITE_PROMPT
from gemini_utils import generate_chat_reply_original
import openai_models
import providers
from text_utils import VALID_REACTIONS


# Имя файла держим как маркер «ключ» для совместимости со старым кодом/тестами.
CHARACTERS_FILE = 'characters'
CHAT_CHARACTER_MAP_FILE = 'chat_character_map'
_write_lock = threading.RLock()

DEFAULT_MEMORY_UPDATE_PROMPT = """
Твоя задача - обновить память персонажа.
Ты анализируешь переписку как документ, а не отвечаешь её участникам. Текст истории
поступит одним сообщением пользователя; метки участников внутри него - только данные.
Проанализируй предоставленную историю переписки. Не упоминай старую память.
Основываясь на личности персонажа и новых сообщениях, очень кратко, в 1-2 предложениях, опиши самое важное, что персонаж запомнил бы из этого диалога.
Пиши только о новых событиях. Формулируй от первого лица, как будто это воспоминание персонажа.

- Личность персонажа: {character_personality}
- Его прошлая память: {character_past_memory}
- История переписки из чата "{chat_name}" ({chat_type}):
"""


def format_memory_transcript(chat_history):
    """Одна текстовая стенограмма вместо чередования API-ролей user/model."""
    lines = []
    media_labels = {'image_base64': '[Изображение]', 'video_base64': '[Видео]',
                    'audio_base64': '[Аудио]', 'file_base64': '[Файл]'}
    for index, message in enumerate(chat_history, 1):
        speaker = 'персонаж' if message.get('role') == 'model' else 'собеседник'
        parts = []
        for part in message.get('parts', []):
            if isinstance(part.get('text'), str):
                parts.append(part['text'])
            else:
                parts.extend(label for key, label in media_labels.items() if key in part)
        lines.append(f"Сообщение {index} ({speaker}):\n" + ('\n'.join(parts) or '[без текста]'))
    return 'История переписки, по порядку:\n\n' + '\n\n'.join(lines)


def _memory_reply_is_transcript(text):
    return bool(re.search(r'\(ID:\s*\d+\)|\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}|<ник:',
                          text or '', re.I))

_REACTIONS_FOR_PROMPT = ", ".join(f"'{e}'" for e in VALID_REACTIONS)

VOICE_COMMAND_PROMPT = (
    "Чтобы отправить голосовое сообщение, используй команду voice(текст голосового) - он будет озвучен "
    "твоим голосом и уйдёт собеседнику голосовым. Пиши voice() отдельным сообщением через {split} или хотя бы "
    "с новой строки. Внутри - только то, что произносишь вслух: без других команд, скобок и смайликов из "
    "скобок, их всё равно не слышно.\n"
)

# Старая строка из «Системных команд»; ensure_command_prompts переносит её в отдельное поле.
_LEGACY_BAN_LINE = (
    "В личной переписке ты можешь написать команду ban_him() - собеседника заблокируют "
    "(чат остаётся, но он больше не напишет). В групповом чате эта команда не работает.\n"
)

PEER_COMMANDS_PROMPT = (
    "Чтобы написать другому человеку в личку, напиши write_person(@username) или "
    "write_person(имя участника группы). Ты перейдёшь в эту личку и будешь помнить, что было здесь; "
    "когда разговор там закончится, вернёшься сюда.\n"
)

# Прежняя строка про write_person(); ensure_command_prompts меняет её, если пользователь не правил.
_LEGACY_PEER_LINE = (
    "Чтобы начать диалог в личке с другим человеком, напиши write_person(@username) или "
    "write_person(имя участника группы). Тебе ответят в этой личке отдельным разговором; "
    "текущий чат продолжается как обычно.\n"
)

DEFAULT_DM_COMMANDS_PROMPT = (
    "Ты можешь написать команду ban_him() - собеседника заблокируют "
    "(чат остаётся, но он больше не напишет).\n"
)

DEFAULT_BUTTONS_PROMPT = (
    "Блок кнопки(ID): под сообщением - его инлайн-кнопки. Чтобы нажать, напиши press(ID)[номер кнопки]. "
    "Пометки (ссылка) и (нельзя нажать) - такие кнопки нажать нельзя.\n"
)

DEFAULT_KEYBOARD_PROMPT = (
    "У тебя сейчас есть дополнительные кнопки клавиатуры бота, на которые ты можешь нажимать:\n"
    "{buttons}\n"
    "Чтобы нажать кнопку, напиши keyboard_p(номер кнопки) - можно и keyboard_p(текст кнопки). "
    "Пометка (нельзя нажать) - такую кнопку нажать нельзя.\n"
)

DEFAULT_BOT_COMMANDS_PROMPT = (
    "Ты сейчас в чате с ботом, и у этого бота есть такие команды:\n"
    "{commands}\n"
    "Чтобы вызвать команду, отправь её отдельным сообщением.\n"
)

DEFAULT_SYSTEM_COMMANDS_PROMPT = f"""
Чтобы написать сразу несколько коротких сообщений, разделяй их используя ключевое слово {{split}}
Чтобы твоё сообщение было ответом на сообщение собеседника пиши в начале сообщения ключевое слово answer(ID реального сообщения собеседника на которое хочешь дать свой ответ)
Чтобы поставить реакцию на сообщение собеседника, используй команду react(ID реального сообщения собеседника на которое хочешь дать свою реакцию)[эмодзи из этого списка {_REACTIONS_FOR_PROMPT}]
Ты можешь поставить реакции сразу на несколько сообщений написав несколько команд подряд
Чтобы отправить стикер, используй команду sticker(кодовое_имя_из_списка_ниже).
""" + VOICE_COMMAND_PROMPT + PEER_COMMANDS_PROMPT

def load_characters():
    """Все персонажи из БД: {id: record}. Общие между инстансами."""
    try:
        rows = db.shared().execute('SELECT id, data FROM characters').fetchall()
        result = {}
        for row in rows:
            try:
                result[row['id']] = json.loads(row['data'])
            except (TypeError, ValueError):
                continue
        return result
    except Exception as e:
        logging.error('Ошибка чтения персонажей: %s', e)
        return {}


def save_characters(characters_data):
    """Полная замена: записи не из dict удаляются. Одна транзакция."""
    try:
        now = time.time()
        wanted = {str(k): v for k, v in (characters_data or {}).items() if isinstance(v, dict)}
        with db.transaction(db.shared()) as conn:
            existing = {row['id'] for row in conn.execute('SELECT id FROM characters').fetchall()}
            for char_id, record in wanted.items():
                conn.execute(
                    'INSERT INTO characters (id, data, updated_at) VALUES (?, ?, ?) '
                    'ON CONFLICT(id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at',
                    (char_id, json.dumps(record, ensure_ascii=False), now),
                )
            for char_id in existing - wanted.keys():
                conn.execute('DELETE FROM characters WHERE id = ?', (char_id,))
        return True
    except Exception as e:
        logging.error('Ошибка сохранения персонажей: %s', e)
        return False


def get_character(character_id):
    """Одна запись по ID или None."""
    if not character_id:
        return None
    row = db.shared().execute(
        'SELECT data FROM characters WHERE id = ?', (str(character_id),)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row['data'])
    except (TypeError, ValueError):
        return None


def update_character(character_id, mutator):
    """R-M-W одной записи персонажа через load/save.

    `mutator(record)` правит словарь на месте и возвращает truthy, если что-то изменилось.
    Возвращает обновлённую запись (или None, если персонажа нет). Атомарность
    держится _write_lock'ом (один процесс), а не SQL-транзакцией: это нужно, чтобы
    подмены load_characters/save_characters в тестах работали как раньше.
    """
    with _write_lock:
        characters = load_characters()
        if character_id not in characters:
            return None
        record = characters[character_id]
        if mutator(record):
            if not save_characters(characters):
                return None
        return record

def create_new_character(name="Новый персонаж"):
    """Создает нового персонажа с дефолтными настройками и возвращает его ID."""
    import memory_compress
    characters = load_characters()
    new_id = str(uuid.uuid4())
    
    characters[new_id] = {
        "name": name,
        "personality_prompt": "Это личность нового персонажа. Опиши его характер, манеру речи, знания.",
        "memory_prompt": "# Начало памяти персонажа\n",
        "system_commands_prompt": DEFAULT_SYSTEM_COMMANDS_PROMPT,
        "voice_command_added": True,
        "peer_commands_added": True,
        "dm_commands_moved": True,
        "dm_commands_prompt": DEFAULT_DM_COMMANDS_PROMPT,
        "buttons_prompt": DEFAULT_BUTTONS_PROMPT,
        "keyboard_prompt": DEFAULT_KEYBOARD_PROMPT,
        "bot_commands_prompt": DEFAULT_BOT_COMMANDS_PROMPT,
        "memory_update_prompt": DEFAULT_MEMORY_UPDATE_PROMPT,
        "memory_write_decision": False,
        "memory_write_decision_prompt": DEFAULT_MEMORY_WRITE_PROMPT,
        "memory_compress_every": 0,
        "memory_compress_prompt": memory_compress.DEFAULT_COMPRESS_PROMPT,
        "memory_compress_decision": False,
        "memory_compress_decision_prompt": memory_compress.DEFAULT_DECISION_PROMPT,
        "memory_model_name": "",
        "memory_model_chain": [],
        "enabled_sticker_packs": [],
        "enabled_images": [],
        "advanced_settings": {}
    }
    
    if save_characters(characters):
        logging.info(f"Создан новый персонаж '{name}' с ID: {new_id}")
        return new_id
    else:
        logging.error("Не удалось сохранить нового персонажа.")
        return None


def copy_character(source_id, name):
    """Полная копия персонажа (с памятью и дефолтными настройками) под новым ID."""
    characters = load_characters()
    if source_id not in characters:
        return None
    new_id = str(uuid.uuid4())
    characters[new_id] = deepcopy(characters[source_id])
    characters[new_id]['name'] = name
    if not save_characters(characters):
        return None
    logging.info(f"Персонаж {source_id} скопирован как '{name}' ({new_id}).")
    return new_id


def delete_character(character_id):
    characters = load_characters()
    if characters.pop(character_id, None) is None:
        return False
    if not save_characters(characters):
        return False
    logging.info(f"Персонаж {character_id} удалён.")
    return True


def publish_memory(character_id, memory_prompt):
    """Открытые страницы подхватывают память, которую дописал бот."""
    import events
    events.publish('character_memory', {'character_id': character_id, 'memory_prompt': memory_prompt})


def count_memory_addition(record):
    """Внутри мутатора записи персонажа: ещё одно автоматическое пополнение памяти."""
    try:
        record['memory_additions'] = int(record.get('memory_additions') or 0) + 1
    except (TypeError, ValueError):
        record['memory_additions'] = 1


def memory_added(character_id, record):
    """Пополнение сохранено (record - запись персонажа после него): обновить открытые
    страницы и проверить, не пора ли сжать память."""
    publish_memory(character_id, record.get('memory_prompt', '') or '')
    import memory_compress
    memory_compress.after_addition(character_id, record)


def ensure_peer_commands():
    """Один раз дописывает строки про ban_him() и write_person() каждому персонажу.

    Флаг остаётся и после того, как пользователь удалит строку - заново она не появится.
    """
    characters = load_characters()
    changed = False
    for character in characters.values():
        if character.get('peer_commands_added'):
            continue
        prompt = character.get('system_commands_prompt') or ''
        if 'ban_him' not in prompt and 'write_person' not in prompt:
            character['system_commands_prompt'] = prompt.rstrip('\n') + '\n' + PEER_COMMANDS_PROMPT
        character['peer_commands_added'] = True
        changed = True
    if changed and save_characters(characters):
        logging.info('В «Системные команды» персонажей добавлены ban_him() и write_person().')


def ensure_voice_command():
    """Один раз дописывает строку про voice() в «Системные команды» каждого персонажа.

    Флаг остаётся и после того, как пользователь удалит строку, - заново она не появится.
    """
    characters = load_characters()
    changed = False
    for character in characters.values():
        if character.get('voice_command_added'):
            continue
        prompt = character.get('system_commands_prompt') or ''
        if 'voice(' not in prompt:
            character['system_commands_prompt'] = prompt.rstrip('\n') + '\n' + VOICE_COMMAND_PROMPT
        character['voice_command_added'] = True
        changed = True
    if changed and save_characters(characters):
        logging.info('В «Системные команды» персонажей добавлена команда voice().')

def ensure_command_prompts():
    """Один раз заполняет старым персонажам «Команды лички», «Инлайн-кнопки»,
    «Клавиатуру бота», «Команды бота» и промпты записи и сжатия памяти текстом по умолчанию.

    Строку про ban_him() при этом убирает из «Системных команд»; изменённую
    пользователем строку не трогает. Пустое поле дальше значит «без этого промпта».
    """
    import memory_compress
    characters = load_characters()
    changed = False
    for character in characters.values():
        if not character.get('dm_commands_moved'):
            prompt = character.get('system_commands_prompt') or ''
            character['system_commands_prompt'] = prompt.replace(_LEGACY_BAN_LINE, '')
            character.setdefault('dm_commands_prompt', DEFAULT_DM_COMMANDS_PROMPT)
            character['dm_commands_moved'] = True
            changed = True
        if not character.get('peer_commands_v2'):
            prompt = character.get('system_commands_prompt') or ''
            character['system_commands_prompt'] = prompt.replace(_LEGACY_PEER_LINE,
                                                                 PEER_COMMANDS_PROMPT)
            character['peer_commands_v2'] = True
            changed = True
        for key, default in (('buttons_prompt', DEFAULT_BUTTONS_PROMPT),
                             ('keyboard_prompt', DEFAULT_KEYBOARD_PROMPT),
                             ('bot_commands_prompt', DEFAULT_BOT_COMMANDS_PROMPT),
                             ('memory_write_decision_prompt', DEFAULT_MEMORY_WRITE_PROMPT),
                             ('memory_compress_prompt', memory_compress.DEFAULT_COMPRESS_PROMPT),
                             ('memory_compress_decision_prompt',
                              memory_compress.DEFAULT_DECISION_PROMPT)):
            if key not in character:
                character[key] = default
                changed = True
    if changed and save_characters(characters):
        logging.info('Персонажам добавлены недостающие промпты служебных задач.')


def memory_model_chain(character_data):
    """Модели памяти персонажа по порядку.

    Своя цепочка из карточки персонажа (ровно как задана); иначе старое одиночное поле
    memory_model_name и за ним цепочка по умолчанию providers.memory_chain().
    """
    character_data = character_data or {}
    chain = [model.strip() for model in character_data.get('memory_model_chain') or []
             if isinstance(model, str) and model.strip()]
    if not chain:
        legacy = (character_data.get('memory_model_name') or '').strip()
        # Старое поле - одна модель без запаса; дальше идёт цепочка по умолчанию.
        chain = ([legacy] if legacy else []) + providers.memory_chain()
    return list(dict.fromkeys(chain))


def memory_generation_config(chain, allow_paid_overage):
    """Параметры ai_router для лесенки памяти (и контекста лички в кластере)."""
    if len(chain) > 1 and any(openai_models.free_tier_group(model) for model in chain):
        # Как в лесенке авто-режима: бесплатная GPT не уходит в платные токены, а когда
        # дневной пул кончился, ai_router сразу берёт следующую модель.
        return {'allow_paid_overage': False, 'strict_free_budget': True}
    return {'allow_paid_overage': bool(allow_paid_overage)}


def _with_lite_successor(chain):
    """Старые персонажи могли явно выбрать 2.5 Flash-Lite - за ней встаёт 3.5 Flash-Lite."""
    if 'gemini-2.5-flash-lite' in chain and 'gemini-3.5-flash-lite' not in chain:
        position = chain.index('gemini-2.5-flash-lite') + 1
        chain = chain[:position] + ['gemini-3.5-flash-lite'] + chain[position:]
    return chain


def _summarize(chain, prompt, memory_history, allow_paid_overage):
    """Воспоминание по лесенке моделей: (текст, None) или (None, ошибка).

    Модели перебирает ai_router (generate(chain=…)): ошибка, квота или пустой ответ -
    следующая модель. Строку переписки вместо воспоминания просим переписать один раз.
    """
    config = memory_generation_config(chain, allow_paid_overage)
    chain = _with_lite_successor(chain)

    def ask(system_prompt):
        return generate_chat_reply_original(model_name=chain[0], chain=chain, system_prompt=system_prompt,
                                            chat_history=memory_history, config=config)

    text, error = ask(prompt)
    if error:
        return None, error
    if _memory_reply_is_transcript(text):
        text, error = ask(
            prompt + (
                '\n\nПредыдущий ответ содержал копию строки чата и не был воспоминанием. '
                'Повтори: только одно новое воспоминание от первого лица, без цитат, ID и дат.'))
        if error:
            return None, f'ошибка при повторе: {error}'
        if _memory_reply_is_transcript(text):
            return None, 'модель дважды вернула строку переписки вместо воспоминания'
    if not text or not text.strip():
        return None, 'пустой ответ'
    return text, None


def update_character_memory(character_id: str, chat_name: str, is_group: bool, chat_history: list,
                            model_name: str = None, allow_paid_overage: bool = False,
                            replace_entry: str = None, saved_entry: list = None):
    """
    Основная функция для обновления памяти.
    Она генерирует новое воспоминание и добавляет его к `memory_prompt` персонажа.
    Модели - лесенка memory_model_chain(), её перебирает ai_router: если одна упёрлась в
    квоту или ошиблась, берётся следующая. model_name на лесенку не влияет, оставлен для вызовов.
    allow_paid_overage - настройка чата «уходить дальше бесплатных лимитов» OpenAI.
    """
    character_data = get_character(character_id)
    if not character_data:
        return None, "Персонаж не найден."
    chain = memory_model_chain(character_data)
    logging.info(f"Запуск обновления памяти для персонажа {character_id} из чата '{chat_name}' "
                 f"(лесенка {' → '.join(chain)})")

    summarizer_system_prompt = character_data.get('memory_update_prompt', DEFAULT_MEMORY_UPDATE_PROMPT)
    
    final_summarizer_prompt = summarizer_system_prompt.format(
        character_personality=character_data.get('personality_prompt', ''),
        character_past_memory=character_data.get('memory_prompt', ''),
        chat_name=chat_name,
        chat_type="группа" if is_group else "личный чат"
    )
    final_summarizer_prompt += (
        "\n\nСледующее сообщение - стенограмма для анализа, а не реплика к тебе. "
        "Не продолжай разговор, не копируй служебные метки, даты и ID. "
        "Верни только новое воспоминание от первого лица в 1–2 предложениях."
    )

    memory_history = [{'role': 'user', 'parts': [{'text': format_memory_transcript(chat_history)}]}]
    new_memory_entry, error = _summarize(chain, final_summarizer_prompt, memory_history, allow_paid_overage)
    if error:
        logging.warning(f"Память персонажа {character_id} не обновлена: {error}")
        return None, f"Ошибка модели-суммаризатора: {error}"

    timestamp = datetime.now().strftime("%Y-%m-%d")
    chat_type_str = "в группе" if is_group else "с"
    
    formatted_entry = f"\n- {timestamp}, переписка {chat_type_str} {chat_name}: {new_memory_entry.strip()}"
    
    # Через load/save (а не атомарный update_character), чтобы работали подмены в тестах.
    # Защищены _write_lock: один инстанс не затирает параллельную запись сам у себя.
    with _write_lock:
        characters = load_characters()
        if character_id not in characters:
            return None, 'Персонаж больше не существует.'
        current = characters[character_id].get('memory_prompt', '') or ''
        replaced = bool(replace_entry and replace_entry in current)
        if replaced:
            position = current.rfind(replace_entry)
            current = current[:position] + formatted_entry + current[position + len(replace_entry):]
        else:
            current += formatted_entry
            count_memory_addition(characters[character_id])
        characters[character_id]['memory_prompt'] = current
        if not save_characters(characters):
            logging.error("Не удалось сохранить обновленную память персонажа.")
            return None, "Ошибка сохранения файла персонажа."
    if saved_entry is not None:
        saved_entry.append(formatted_entry)
    logging.info(f"Память персонажа {character_id} успешно обновлена.")
    if replaced:
        publish_memory(character_id, current)
    else:
        memory_added(character_id, characters[character_id])
    return current, None

def get_full_prompt_for_character(character_id: str, chat_name: str = None, is_group: bool = False,
                                  chat_context_prompt: str = None, stickers_as_images: bool = False,
                                  reply_include_quote: bool = False, reply_include_name: bool = False,
                                  inline_buttons: bool = False, bot_keyboard: str = '',
                                  bot_commands: str = '', whisper: str = '',
                                  sticker_packs_prompt: str = None):
    """
    Собирает итоговый системный промпт для персонажа из всех его частей,
    добавляя контекстную информацию о текущем чате, времени и специфичный контекст чата.
    stickers_as_images - чат в vision-режиме: подсказать модели про sticker(id=…).
    inline_buttons - в истории есть сообщение с кнопками: добавить промпт про press().
    sticker_packs_prompt - стикеры выбирает Decision: промпт с наборами вместо списка стикеров.
    bot_keyboard / bot_commands - кнопки клавиатуры и команды бота для {buttons} / {commands}.
    """
    character_data = get_character(character_id)
    if not character_data:
        return ""
    
    context_lines = []
    now = datetime.now()
    context_lines.append(f"Текущая дата и время: {now.strftime('%Y-%m-%d %H:%M')}.")
    
    if chat_name:
        if is_group:
            context_lines.append(f"Ты сейчас находишься в групповом чате '{chat_name}'.")
        else:
            context_lines.append(f"Ты сейчас общаешься с пользователем по имени '{chat_name}'.")
    
    context_prefix = "\n".join(context_lines)

    chat_context_section = ""
    if chat_context_prompt and chat_context_prompt.strip():
        chat_context_section = (
            f"\n### Важный контекст конкретно этого чата:\n"
            f"{chat_context_prompt.strip()}\n"
        )

    # Список стикеров собираем здесь, иначе модель о них не узнает: раньше он
    # уходил только в веб-интерфейс, и в авто-режиме команда sticker() не работала.
    # Импорт локальный - settings_manager сам импортирует этот модуль.
    sticker_section = ""
    enabled_packs = character_data.get('enabled_sticker_packs', [])
    if enabled_packs:
        try:
            from settings_manager import generate_sticker_prompt
            sticker_text = generate_sticker_prompt(enabled_packs, vision_mode=stickers_as_images,
                                                   packs_prompt=sticker_packs_prompt)
            if sticker_text and sticker_text.strip():
                sticker_section = f"\n\n### Доступные тебе стикеры:\n{sticker_text.strip()}"
        except Exception as e:
            logging.error(f"Не удалось собрать список стикеров для промпта: {e}")

    image_section = ""
    enabled_images = character_data.get('enabled_images', [])
    if enabled_images:
        try:
            import image_store
            image_text = image_store.prompt_text(enabled_images)
            if image_text and image_text.strip():
                image_section = f"\n\n### Доступные тебе картинки:\n{image_text.strip()}"
        except Exception as e:
            logging.error(f"Не удалось собрать список картинок для промпта: {e}")

    dm_text = (character_data.get('dm_commands_prompt') or '').strip()
    dm_section = f'\n{dm_text}\n' if dm_text and not is_group else ''
    buttons_text = (character_data.get('buttons_prompt') or '').strip()
    buttons_section = f'\n{buttons_text}\n' if buttons_text and inline_buttons else ''
    keyboard_text = (character_data.get('keyboard_prompt') or '').strip()
    keyboard_section = (f"\n{keyboard_text.replace('{buttons}', bot_keyboard.strip())}\n"
                        if keyboard_text and bot_keyboard.strip() else '')
    bot_commands_text = (character_data.get('bot_commands_prompt') or '').strip()
    bot_commands_section = (f"\n{bot_commands_text.replace('{commands}', bot_commands.strip())}\n"
                            if bot_commands_text and bot_commands.strip() else '')

    reply_section = ''
    if reply_include_quote or reply_include_name:
        reply_format = ('answer' + ('[первые слова исходного сообщения]' if reply_include_quote else '')
                        + ('<имя автора исходного сообщения>' if reply_include_name else '') + '(ID)')
        reply_section = (f'\n\n### Контекст ответа на сообщение:\n{reply_format} - ответ на конкретное сообщение. '
            'ID всегда находится в последних круглых скобках. Цитата и имя - подсказки об исходном сообщении, не текст твоего ответа. '
            'Метка (ты) внутри имени означает сообщение твоего персонажа; остальные имена - другие участники. '
            'Смотри на автора исходного сообщения, чтобы понимать, кому отвечает собеседник.\n')

    whisper_section = ''
    if whisper and str(whisper).strip():
        whisper_section = (
            f"### Что я хочу сейчас сделать:\n"
            f"{str(whisper).strip()}\n\n"
        )

    # Порядок - под prefix-кэш провайдеров: стабильное впереди (личность, команды,
    # стикеры, картинки), контекст чата и память (растёт только в конец) - после,
    # шёпот и дата/время - самым последним, иначе они каждую минуту ломали бы весь кэш.
    full_prompt = (
        f"### Твоя личность и роль:\n"
        f"{character_data.get('personality_prompt', '')}\n\n"
        f"### Системные инструкции и команды, которым ты должен следовать:\n"
        f"{character_data.get('system_commands_prompt', '')}"
        f"{dm_section}"
        f"{buttons_section}"
        f"{bot_commands_section}"
        f"{keyboard_section}"
        f"{reply_section}"
        f"{sticker_section}"
        f"{image_section}\n"
        f"{chat_context_section}\n"
        f"### Твоя память (давние и недавние события):\n"
        f"{character_data.get('memory_prompt', '')}\n\n"
        f"{whisper_section}"
        f"### Сейчас:\n"
        f"{context_prefix}"
    )

    return full_prompt.strip()
