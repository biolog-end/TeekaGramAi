"""Служебные команды модели: `ban_him()` и `write_person(кто)`.

Команды разбирает `send_generated_reply` до начала отправки: находит, убирает
из текста, а после отправки исполняет.

- `ban_him()` работает только в ЛС (`chat_id > 0`). Блокирует собеседника
  (`contacts.BlockRequest`), чат остаётся. Если у чата включено авто-обновление
  памяти (`enable_auto_memory`), в `memory_prompt` персонажа дописывается одна
  строка с датой и именем. Авто-режим этого чата останавливается - ответов
  больше ждать не от кого.
- `write_person(кто)` - по @username или имени. @username резолвится напрямую,
  имя - только в групповом источнике через `cluster_chatting.resolve_group_member`.
  Личка становится веткой авто-режима текущего чата (`cluster_chatting.BranchController`):
  в ходах авто-режима команду разбирает контроллер, а здесь она доходит только
  из ручной генерации и отдельных ходов - тогда `cluster_chatting.request_write`
  передаёт её авто-режиму чата или включает его.
"""

from datetime import datetime
import logging
import re


# `(?<![\w])` чтобы `my_ban_him()` в тексте моделью случайно не задел.
BAN_RE = re.compile(r'(?<![\w])ban_him\s*\(\s*\)', re.I)
WRITE_RE = re.compile(r'(?<![\w])write_person\s*\(\s*([^)\r\n]*?)\s*\)', re.I)


def extract_actions(text, chat_id):
    """Вырезает команды из ответа модели и возвращает (очищенный текст, действия).

    Структура действий: `{'ban': bool, 'writes': [строка, ...]}`. Пустые цели
    отбрасываются; `ban_him()` в группе игнорируется, потому что блокировать в
    групповом чате нечего.
    """
    actions = {'ban': False, 'writes': []}
    if not text:
        return text, actions

    def ban_sub(_match):
        if chat_id > 0:
            actions['ban'] = True
        return ''

    cleaned = BAN_RE.sub(ban_sub, text)
    cleaned, actions['writes'] = extract_writes(cleaned)
    return cleaned, actions


def extract_writes(text):
    """Вырезает только write_person(); возвращает (текст, [цели])."""
    writes = []

    def write_sub(match):
        target = (match.group(1) or '').strip().strip('"\'`«»')
        if target:
            writes.append(target)
        return ''

    return WRITE_RE.sub(write_sub, text or ''), writes


async def block_peer(chat_id):
    """Блокирует собеседника ЛС. Возвращает (ok, error_message)."""
    from telethon.tl.functions.contacts import BlockRequest
    import telegram_utils
    client = telegram_utils.client
    if not client or not client.is_connected():
        return False, 'Клиент Telegram не подключен.'
    try:
        peer = await client.get_input_entity(chat_id)
        await client(BlockRequest(id=peer))
        return True, None
    except Exception as exc:
        logging.exception('ban_him: не удалось заблокировать %s', chat_id)
        return False, str(exc)


async def resolve_write_target(target, source_chat_id):
    """Находит chat_id ЛС для `write_person(target)`.

    @username резолвится через `client.get_entity`. Имя без @ - только в
    групповом источнике, через поиск участников (`cluster_chatting.
    resolve_group_member`). Возвращает `({'id', 'name'}, None)` или `(None, ошибка)`.
    """
    import telegram_utils
    import cluster_chatting

    client = telegram_utils.client
    if not client or not client.is_connected():
        return None, 'Клиент Telegram не подключен.'

    query = (target or '').strip()
    if not query:
        return None, 'В команде write_person() не указано имя.'

    if query.startswith('@'):
        try:
            entity = await client.get_entity(query)
        except Exception as exc:
            return None, f'Не удалось найти {query}: {exc}'
        name = (getattr(entity, 'first_name', '') or '').strip()
        last = (getattr(entity, 'last_name', '') or '').strip()
        display = (name + ' ' + last).strip() or query
        return {'id': int(entity.id), 'name': display}, None

    if source_chat_id >= 0:
        return None, 'В ЛС укажите @username для write_person().'

    me = await client.get_me()
    member, error = await cluster_chatting.resolve_group_member(
        source_chat_id, query, getattr(me, 'id', None))
    if error:
        return None, error
    return member, None


def log_ban_to_memory(character_id, peer_name):
    """Приписывает факт бана к памяти персонажа одной строкой.

    Без вызова LLM: мы точно знаем, что произошло, и переснимать историю
    бессмысленно.
    """
    import character_utils
    from shared_storage import file_lock

    with file_lock(character_utils.CHARACTERS_FILE):
        characters = character_utils.load_characters()
        character = characters.get(character_id)
        if not character:
            return
        line = f'\n- {datetime.now():%Y-%m-%d %H:%M}, я заблокировал(а) {peer_name} в личке.'
        character['memory_prompt'] = (character.get('memory_prompt', '') or '').rstrip() + line
        if character_utils.save_characters(characters):
            character_utils.publish_memory(character_id, character['memory_prompt'])


def stop_auto_mode_for(chat_id):
    """Останавливает авто-режим чата или закрывает его ветку. Без ошибок при отсутствии."""
    import auto_control
    import cluster_chatting
    if auto_control.worker_active(chat_id):
        auto_control.stop(chat_id)
    cluster_chatting.close_branch(chat_id)


def ensure_character_in_dm(dm_chat_id, character_id):
    """Ставит персонажа активным в ЛС, если там ещё никого нет."""
    import settings_manager
    from shared_storage import file_lock

    with file_lock(settings_manager.CHAT_SETTINGS_FILE):
        chats = settings_manager.load_chat_settings()
        chat = chats.setdefault(dm_chat_id, {})
        if not chat.get('active_character_id'):
            chat['active_character_id'] = character_id
            settings_manager.save_chat_settings(chats)
