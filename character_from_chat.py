"""Черновик персонажа из истории чата: модель читает переписку и предлагает
имя, личность, контекст, память, задержки, опечатки, лексикон и стикеры одним
JSON-ответом (`ai_router.generate(json_schema=...)`). После валидации результат
записывается как обычный персонаж `character_utils.create_new_character` +
`save_characters`.

Запускается из «Новый персонаж» → «Создать из чата». Telegram не трогается:
история берётся обычным `get_formatted_history` в формате для модели.
"""

import json
import logging
from copy import deepcopy

import ai_router

import character_utils
import settings_manager
import sticker_store
from telegram_utils import get_formatted_history, run_in_telegram_loop, get_chat_info


DEFAULT_CONTEXT_MESSAGES = 400
# По умолчанию - только аудио: голосовые и записи почти всегда дают сильный
# сигнал о манере речи. Фото реже, видео редко того стоит (много токенов).
DEFAULT_INCLUDE_AUDIO = True
DEFAULT_INCLUDE_PHOTO = False
DEFAULT_INCLUDE_VIDEO = False
DEFAULT_STICKERS_MODE = 'packs'  # packs | all
DEFAULT_MODEL = 'gemini-3.6-flash'

GENERATE_TIMEOUT_S = 600


DEFAULT_DRAFT_PROMPT = """Ты - помощник, который рождает цифрового двойника человека из этого чата. Твоя
задача - прочитать переписку и собрать персонажа, который будет писать так же,
как один из участников: теми же словами, в той же манере, с теми же привычками
и опечатками.

Отдай ровно один JSON по схеме. Без вступлений, без markdown, без ``` вокруг.

{target}

Как писать поля:

**name** - короткое имя (так в Telegram), без эмодзи и приписок.

**personality_prompt** - развёрнутый системный промпт от второго лица («ты»),
который задаёт личность. Структура: кто человек (возраст, род занятий, роль в
чате), что любит и не любит, как относится к собеседникам, какая у него манера
речи (длина сообщений, пунктуация, регистр - писать ли с заглавной, ставить ли
точки/запятые, использовать ли многоточия и тире), типичные словечки, табу
(что он никогда не напишет и что никогда не делает). Не выписывай правила
общими словами - приводи характерные примеры из переписки. 1500-4000 символов.
Не пиши «ты бот/нейросеть», не упоминай, что это из чата.

**chat_context_prompt** - краткий контекст именно этого чата: кто с кем, о чём,
какие важные прошлые события, как к собеседникам обращаются. 300-1500 символов.

**memory_prompt** - 3-8 строк вида `- YYYY-MM-DD, короткая заметка от первого
лица`. Это воспоминания персонажа о том, что уже обсуждалось. Начинается с
`# Начало памяти персонажа` с пустой строкой после.

**advanced_settings** - словарь с параметрами симуляции. Подбирай на основе
того, как участник реально писал:

- `typing_delay_ms_min`/`max` - миллисекунды на символ набора. 40/90 обычный
  темп, 60/150 медленнее (длинные сообщения), 25/60 быстрее (короткие частые).
- `base_thinking_delay_s_min`/`max` - секунды «обдумывания» перед отправкой.
  1.2/2.8 обычный, 0.5/1.5 отвечает сразу, 3/8 часто думает долго.
- `max_typing_duration_s` - сколько может быть видно «печатает» (сек). Для
  длинных сообщений 40, для коротких реплик 15.
- `substitution_chance` - шанс опечатки «нажал соседнюю клавишу» на букву
  (0..1). 0.005 редко, 0.02 часто, 0 - никогда.
- `transposition_chance` - шанс перестановки двух соседних букв (0..1).
- `skip_chance` - шанс пропустить букву (0..1).
- `duplication_chance` - шанс удвоить букву (0..1).
- `lower_chance` - шанс на сообщение сорвать Shift у первой буквы (0..1).
  0.05 почти всегда с большой, 0.6 часто пишет со строчной.
- `word_loss_chance` - шанс «потерять» слово в сообщении (0..1). 0 - никогда,
  0.3 у разговорного стиля, когда роняет короткие слова.
- `max_lost_words` - сколько слов максимум можно потерять за раз (целое 1-3).

Если явной привычки к опечаткам в переписке нет - ставь мелкие значения
(0.003-0.008), а не нули: живой текст всё равно не идеальный.

**lexicon_rules** - список правил `{find, replace, chance}`, чтобы воспроизвести
орфографические привычки персонажа: «коммент» вместо «комментарий», «оч»
вместо «очень», «тян» вместо «девушка». Поле `chance` от 0 до 1; 1 значит
«всегда», 0.6 - «часто». Включай только то, что видишь в переписке, 0-8 правил.

**enabled_sticker_packs** - массив строк из списка стикеров ниже. Можно
указывать имена наборов (set_name - отмечено дефисом без отступа): тогда
включатся все стикеры этого набора. А если список выдан в развёрнутом виде
(codename отдельных стикеров под набором с отступом) - можно выбирать
конкретные codename. Пусто - если персонаж стикерами не пользуется. Если
список стикеров пуст, верни пустой массив.

### Переписка в чате «{chat_name}»

{chat_messages}

### Стикеры (codename наборов)

{stickers}
"""


def _history_messages(chat_id, settings, limit, download_media):
    """История чата в том же формате, что отдают в модель."""
    history, error = run_in_telegram_loop(
        get_formatted_history(chat_id, limit=limit, settings=settings,
                              download_media=download_media, acknowledge=False),
        timeout=180,
    )
    if error:
        raise RuntimeError(error)
    return history or []


def _available_sticker_packs(mode):
    """Названия наборов и доступных codename для подсказки модели.

    mode='packs' - только set_name; mode='all' - set_name + все codename внутри.
    Пустой список - если стикеров нет, модель получит явный флаг.
    """
    db = sticker_store.load()
    packs = settings_manager.structure_sticker_data(db)
    lines = []
    for pack in packs:
        set_name = pack.get('set_name')
        description = (pack.get('description') or '').strip()
        label = f"- {set_name}"
        if description:
            label += f": {description[:200]}"
        lines.append(label)
        if mode == 'all':
            for sticker in pack.get('stickers', []):
                codename = sticker.get('codename')
                if codename:
                    lines.append(f"    - {codename}")
    return lines


def _sticker_index():
    """{set_name: [codename, ...]}, set всех codename - для валидации ответа."""
    packs = settings_manager.structure_sticker_data(sticker_store.load())
    pack_to_codenames = {}
    codenames = set()
    for pack in packs:
        set_name = pack.get('set_name')
        names = [s.get('codename') for s in pack.get('stickers', []) if s.get('codename')]
        if set_name:
            pack_to_codenames[set_name] = names
        codenames.update(names)
    return pack_to_codenames, codenames


def _schema():
    """JSON-схема ответа модели. Передаётся как dict - ai_router подставит
    `response_json_schema`/`response_schema` под выбранный провайдер."""
    advanced_fields = {
        'typing_delay_ms_min': {'type': 'number', 'minimum': 5, 'maximum': 500},
        'typing_delay_ms_max': {'type': 'number', 'minimum': 5, 'maximum': 500},
        'base_thinking_delay_s_min': {'type': 'number', 'minimum': 0, 'maximum': 60},
        'base_thinking_delay_s_max': {'type': 'number', 'minimum': 0, 'maximum': 60},
        'max_typing_duration_s': {'type': 'number', 'minimum': 1, 'maximum': 120},
        'substitution_chance': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'transposition_chance': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'skip_chance': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'duplication_chance': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'lower_chance': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'word_loss_chance': {'type': 'number', 'minimum': 0, 'maximum': 1},
        'max_lost_words': {'type': 'integer', 'minimum': 1, 'maximum': 5},
    }
    return {
        'type': 'object',
        'properties': {
            'name': {'type': 'string'},
            'personality_prompt': {'type': 'string'},
            'chat_context_prompt': {'type': 'string'},
            'memory_prompt': {'type': 'string'},
            'advanced_settings': {
                'type': 'object',
                'properties': advanced_fields,
            },
            'lexicon_rules': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'find': {'type': 'string'},
                        'replace': {'type': 'string'},
                        'chance': {'type': 'number', 'minimum': 0, 'maximum': 1},
                    },
                    'required': ['find', 'replace'],
                },
            },
            'enabled_sticker_packs': {
                'type': 'array',
                'items': {'type': 'string'},
            },
        },
        'required': ['name', 'personality_prompt'],
    }


def _history_text(history):
    """Переписка в читаемом для модели виде - через встроенное форматирование.

    role=model помечается «ты» - это сообщения с аккаунта пользователя (владельца),
    то есть по умолчанию образец для копирования; role=user - «собеседник»."""
    lines = []
    for entry in history:
        role = entry.get('role', 'user')
        who = 'ты' if role == 'model' else 'собеседник'
        parts = entry.get('parts', [])
        text_parts = []
        for part in parts:
            text = part.get('text')
            if text:
                text_parts.append(text)
            elif 'sticker_preview' in part:
                text_parts.append(f"[стикер {part.get('sticker_id')}]")
            elif any(k in part for k in ('image_base64', 'video_base64', 'audio_base64', 'file_base64')):
                text_parts.append('[медиа]')
        if not text_parts:
            continue
        lines.append(f"[{who}] " + ' '.join(text_parts))
    return '\n'.join(lines)


PLACEHOLDERS = ('{chat_name}', '{chat_messages}', '{stickers}', '{target}')


def render_prompt(template, chat_name, history_text, sticker_lines, target_hint):
    """Подставляет плейсхолдеры в шаблон промпта. Используется в UI и в генерации -
    пользователь видит в модалке тот же текст, который получит модель (минус
    собственно переписка и стикеры)."""
    if target_hint:
        target = (
            f"Пользователь просит скопировать вот этого участника: «{target_hint}». "
            "Ориентируйся на его сообщения в переписке ниже."
        )
    else:
        target = (
            "Ориентируйся на владельца аккаунта - это сообщения, помеченные «ты» "
            "в переписке ниже. С этого Telegram-аккаунта пишет пользователь, и "
            "нейросеть будет писать за него, так что копируй именно его манеру."
        )
    stickers = ('\n'.join(sticker_lines) if sticker_lines
                else '(стикеров в базе нет - верни enabled_sticker_packs: [])')
    body = template
    body = body.replace('{target}', target)
    body = body.replace('{chat_name}', chat_name)
    body = body.replace('{stickers}', stickers)
    body = body.replace('{chat_messages}', history_text)
    return body


def _build_messages(prompt_template, chat_name, history_text, sticker_lines, target_hint):
    """Один пользовательский ход с подробным заданием + сам чат внутри него."""
    body = render_prompt(prompt_template, chat_name, history_text, sticker_lines, target_hint)
    return [{'role': 'user', 'parts': [{'text': body}]}]


def _coerce_advanced(raw):
    """Отфильтровывает пустые/битые значения и клипует к допустимым диапазонам."""
    schema = _schema()['properties']['advanced_settings']['properties']
    result = {}
    for key, rule in schema.items():
        value = (raw or {}).get(key)
        if value is None:
            continue
        try:
            value = int(value) if rule['type'] == 'integer' else float(value)
        except (TypeError, ValueError):
            continue
        low = rule.get('minimum')
        high = rule.get('maximum')
        if low is not None:
            value = max(low, value)
        if high is not None:
            value = min(high, value)
        result[key] = value
    # min не должен быть больше max
    for lo, hi in (('typing_delay_ms_min', 'typing_delay_ms_max'),
                   ('base_thinking_delay_s_min', 'base_thinking_delay_s_max')):
        if lo in result and hi in result and result[lo] > result[hi]:
            result[lo], result[hi] = result[hi], result[lo]
    return result


def _coerce_lexicon(raw):
    if not isinstance(raw, list):
        return []
    rules = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        source = item.get('find')
        replacement = item.get('replace', '')
        if not isinstance(source, str) or not source:
            continue
        if not isinstance(replacement, str):
            continue
        chance = item.get('chance', 1)
        try:
            chance = float(chance)
        except (TypeError, ValueError):
            chance = 1.0
        chance = max(0.0, min(1.0, chance))
        rules.append({'find': source, 'replace': replacement, 'chance': chance})
    return rules


def _coerce_sticker_packs(raw, pack_to_codenames, all_codenames):
    """Ответ модели -> плоский список codename. Поле персонажа
    `enabled_sticker_packs` на самом деле хранит codename конкретных стикеров,
    поэтому set_name пакета нужно разворачивать во все его codename. Принимаем
    и то, и другое - модель в режиме packs вернёт имена наборов, в режиме all
    может вернуть и codename отдельных стикеров."""
    if not isinstance(raw, list):
        return []
    result = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        if item in pack_to_codenames:
            for codename in pack_to_codenames[item]:
                if codename and codename not in seen:
                    seen.add(codename)
                    result.append(codename)
        elif item in all_codenames:
            if item not in seen:
                seen.add(item)
                result.append(item)
    return result


def parse_response(payload, allowed_packs):
    """Нормализует ответ модели и валидирует обязательные поля.

    `allowed_packs` - либо `{set_name: [codename, ...]}` + множество codename
    (в виде кортежа), либо (для обратной совместимости тестов) простой список
    строк: тогда он трактуется и как set_name, и как codename."""
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError('Ответ модели - не объект JSON.')

    if isinstance(allowed_packs, tuple) and len(allowed_packs) == 2:
        pack_to_codenames, all_codenames = allowed_packs
    else:
        names = set(allowed_packs or [])
        pack_to_codenames = {name: [name] for name in names}
        all_codenames = names

    name = (payload.get('name') or '').strip()
    personality = (payload.get('personality_prompt') or '').strip()
    if not name:
        raise ValueError('Модель не указала имя персонажа.')
    if len(personality) < 200:
        raise ValueError('Модель вернула слишком короткий personality_prompt.')

    memory = payload.get('memory_prompt') or ''
    if memory and not memory.lstrip().startswith('#'):
        memory = '# Начало памяти персонажа\n\n' + memory.lstrip()

    return {
        'name': name,
        'personality_prompt': personality,
        'chat_context_prompt': (payload.get('chat_context_prompt') or '').strip(),
        'memory_prompt': memory or '# Начало памяти персонажа\n',
        'advanced_settings': _coerce_advanced(payload.get('advanced_settings')),
        'lexicon_rules': _coerce_lexicon(payload.get('lexicon_rules')),
        'enabled_sticker_packs': _coerce_sticker_packs(
            payload.get('enabled_sticker_packs'), pack_to_codenames, all_codenames),
    }


def draft_defaults(chat_id):
    """Что показать в модалке черновика до того, как пользователь нажмёт «Создать»."""
    return {
        'prompt': DEFAULT_DRAFT_PROMPT,
        'context_messages': DEFAULT_CONTEXT_MESSAGES,
        'include_audio': DEFAULT_INCLUDE_AUDIO,
        'include_photo': DEFAULT_INCLUDE_PHOTO,
        'include_video': DEFAULT_INCLUDE_VIDEO,
        'stickers_mode': DEFAULT_STICKERS_MODE,
        'model': DEFAULT_MODEL,
    }


def draft_character(chat_id, params):
    """Полный цикл: промпт → генерация → валидация → создание персонажа.

    params: {prompt, context_messages, include_audio, include_photo, include_video,
             stickers_mode, model, target_hint?}
    Возвращает (character_id, warnings[]). Исключения прокидываются наверх.
    """
    prompt_template = (params.get('prompt') or '').strip()
    if not prompt_template:
        raise RuntimeError('Промпт для модели пуст.')
    context_messages = int(params.get('context_messages') or DEFAULT_CONTEXT_MESSAGES)
    include_audio = bool(params.get('include_audio'))
    include_photo = bool(params.get('include_photo'))
    include_video = bool(params.get('include_video'))
    stickers_mode = params.get('stickers_mode') or DEFAULT_STICKERS_MODE
    model = (params.get('model') or '').strip() or DEFAULT_MODEL
    target_hint = (params.get('target_hint') or '').strip()

    chat_info, info_error = run_in_telegram_loop(get_chat_info(chat_id), timeout=30)
    if info_error:
        raise RuntimeError(info_error)
    chat_name = (chat_info or {}).get('name') or str(chat_id)

    chat_settings = settings_manager.get_chat_settings(chat_id)
    settings = deepcopy(chat_settings)
    settings['num_messages_to_fetch'] = context_messages
    settings['add_chat_name_prefix'] = True
    # Пер-тип разрешения перекрывают общий ignore_all_media на время сбора
    # истории для черновика - пользователь ждёт именно то, что отметил.
    settings['ignore_all_media'] = False
    settings['can_see_audio'] = include_audio
    settings['can_see_photos'] = include_photo
    settings['can_see_videos'] = include_video
    download_media = include_audio or include_photo or include_video

    history = _history_messages(chat_id, settings, context_messages, download_media)
    if not history:
        raise RuntimeError('В чате нет сообщений для анализа.')

    sticker_lines = _available_sticker_packs(stickers_mode)
    history_text = _history_text(history)
    messages = _build_messages(prompt_template, chat_name, history_text,
                               sticker_lines, target_hint)

    logging.info("Черновик персонажа: чат %s, модель %s, сообщений %s, аудио=%s фото=%s видео=%s",
                 chat_id, model, len(history),
                 include_audio, include_photo, include_video)

    result = ai_router.generate(
        messages=messages,
        model=model,
        json_schema=_schema(),
        timeout_s=GENERATE_TIMEOUT_S,
        allow_paid=True,
    )
    payload = result.data if result.data is not None else result.text
    parsed = parse_response(payload, _sticker_index())

    character_id = character_utils.create_new_character(parsed['name'])
    if not character_id:
        raise RuntimeError('Не удалось создать запись персонажа.')

    characters = character_utils.load_characters()
    character = characters[character_id]
    character['personality_prompt'] = parsed['personality_prompt']
    character['memory_prompt'] = parsed['memory_prompt']
    character['enabled_sticker_packs'] = parsed['enabled_sticker_packs']
    character['advanced_settings'] = dict(parsed['advanced_settings'])
    if parsed['lexicon_rules']:
        character['advanced_settings']['lexicon_rules'] = parsed['lexicon_rules']
    character_utils.save_characters(characters)

    if parsed['chat_context_prompt']:
        chats = settings_manager.load_chat_settings()
        chat = chats.setdefault(chat_id, {})
        specifics = chat.setdefault('character_specifics', {}).setdefault(character_id, {})
        specifics['chat_context_prompt'] = parsed['chat_context_prompt']
        settings_manager.save_chat_settings(chats)

    warnings = [str(note) for note in (getattr(result, 'notes', []) or [])]
    return character_id, warnings
