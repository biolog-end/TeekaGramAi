import threading
import asyncio
import time
import logging
import math
import random
import os
import re

# Импорты наших модулей
import app_state
import events
import auto_activity
import key_pool
import providers
import model_fallbacks
import voice_messages
import neuro_timer
import bot_commands
import bot_menu
import decision_gate
import inline_buttons
from settings_manager import DEFAULT_CHAT_SETTINGS, get_chat_settings, stickers_for_request
import sticker_store
from text_utils import (
    parse_time_from_message,
    replace_standalone_sticker_names,
    split_message_by_limit,
    NEUTRAL_REACTION,
    VALID_REACTIONS,
)
from reply_protocol import ANSWER_RE, extract_reply, strip_system_lines, split_outside_reply
import character_utils
from telegram_utils import (
    telegram_main_loop,
    run_in_telegram_loop,
    get_formatted_history,
    get_chat_info,
    wait_for_chat_send_slot,
    send_telegram_message,
    send_voice_message,
    send_sticker_by_codename,
    send_sticker_by_id,
    send_image_by_codename,
    send_images_with_caption,
    send_telegram_reaction,
    max_send_duration,
    go_offline,
)
from gemini_utils import build_generation_config, BASE_GEMENI_MODEL
from sticker_guard import generate_with_sticker_guard
import thought_guard
import whispers
from auto_chat_cycle import (AutoChatDecision, AutoChatState, AutoTarget, check_auto_chat,
                             register_chat, unregister_chat, notify_chat)
TELAGRAMM_API_ID = os.getenv('TELAGRAMM_API_ID')
TELAGRAMM_API_HASH = os.getenv('TELAGRAMM_API_HASH')

# Глобальная константа (или можно брать из settings_manager)
TELEGRAM_MAX_MESSAGE_LENGTH = 4006
# Пауза после ошибки всей цепочки памяти, чтобы не жечь квоту на каждом ходу.
MEMORY_RETRY_DELAY_S = 300

def start_telegram_thread(session_name_to_use: str):
    """Запускает поток для Telethon с УКАЗАННЫМ именем сессии."""
    if app_state.telegram_thread and app_state.telegram_thread.is_alive():
        logging.warning("Поток Telethon уже запущен.")
        return

    logging.info(f"Запуск потока для Telethon с сессией '{session_name_to_use}'...")
    thread = threading.Thread(
        target=asyncio.run, 
        args=(telegram_main_loop( 
            TELAGRAMM_API_ID,
            TELAGRAMM_API_HASH,
            session_name_to_use,  
            app_state.telegram_ready_event 
        ),),
        name=f"TelegramThread-{session_name_to_use}", 
        daemon=True 
    )
    thread.start()
    app_state.telegram_thread = thread
    logging.info("Поток Telethon запущен. Ожидание сигнала готовности...")

def stop_telegram_thread():
    """Останавливает цикл событий Telethon и ждет завершения потока."""
    logging.info("Остановка всех активных потоков авто-режима...")
    import instance_auth
    instance_auth.cancel()
    import scattered_chatting
    scattered_chatting.stop()
    with app_state.auto_mode_lock:
        for chat_id, worker_info in list(app_state.auto_mode_workers.items()):
            if worker_info["thread"] and worker_info["thread"].is_alive():
                logging.info(f"Отправка сигнала остановки потоку для чата {chat_id}")
                worker_info["stop_event"].set()
                notify_chat(chat_id)
                worker_info["status"] = "stopping" 
        
        active_threads = [wi["thread"] for wi in app_state.auto_mode_workers.values() if wi["thread"] and wi["thread"].is_alive()]
    if active_threads:
        logging.info(f"Ожидание завершения {len(active_threads)} потоков авто-режима (макс 5 секунд)...")
        for thread in active_threads:
            thread.join(timeout=5.0 / len(active_threads) if len(active_threads) > 0 else 5.0)
            if thread.is_alive():
                logging.warning(f"Поток {thread.name} не завершился вовремя.")
    logging.info("Все потоки авто-режима остановлены или им дан сигнал.")

    logging.info("Получен сигнал завершения. Остановка потока Telethon...")
    from telegram_utils import telegram_loop, client as telethon_client, disconnect_telegram 

    if telegram_loop and telegram_loop.is_running():
        if telethon_client and telethon_client.is_connected():
            logging.info("Отправка команды disconnect в цикл Telethon...")
            future = asyncio.run_coroutine_threadsafe(disconnect_telegram(), telegram_loop)
            try:
                future.result(timeout=10)
                logging.info("Команда disconnect выполнена.")
            except asyncio.TimeoutError:
                logging.warning("Отключение Telethon заняло слишком много времени.")
            except Exception as e:
                 logging.error(f"Ошибка при выполнении disconnect_telegram: {e}")
        else:
            logging.info("Клиент не подключен, остановка цикла Telethon...")
            telegram_loop.call_soon_threadsafe(telegram_loop.stop)

    if app_state.telegram_thread and app_state.telegram_thread.is_alive():
        logging.info("Ожидание завершения потока Telethon (до 15 секунд)...")
        app_state.telegram_thread.join(timeout=15)
        if app_state.telegram_thread.is_alive():
            logging.warning("Поток Telethon не завершился вовремя.")
        else:
            logging.info("Поток Telethon успешно завершен.")
    else:
        logging.info("Поток Telethon не был активен.")

def _bundle_image_tasks(tasks):
    """В непрерывном блоке текста/картинок подпись и до 9 фото - одна задача."""
    result, pending = [], []
    def flush():
        if not pending: return
        images = [item['content'] for item in pending if item['type'] == 'image']
        if not images:
            result.extend(pending)
        else:
            if len(images) > 9: raise ValueError('В одном альбоме максимум 9 картинок. Сократите число картинок.')
            caption = '\n\n'.join(item['content'] for item in pending if item['type'] == 'text')
            if len(extract_reply(caption)[0].encode('utf-16-le')) // 2 > 1024:
                raise ValueError('Подпись к картинкам длиннее 1024 символов. Сократите её.')
            result.append({'type': 'images', 'content': {'codenames': images, 'caption': caption}})
        pending.clear()
    for task in tasks:
        if task['type'] in ('text', 'image'): pending.append(task)
        else: flush(); result.append(task)
    flush()
    return result


class StickerPicker:
    """Какой стикер уйдёт на место sticker() / sticker(набор): решает Decision.

    Без history (ручная отправка) контекст загружается при первом стикере, а вопрос
    «уместен ли» не задаётся: текст с sticker() отправил сам пользователь.
    """

    def __init__(self, chat_id, settings, character=None, chat_name=None, history=None):
        self.chat_id, self.settings = chat_id, settings
        self.character, self.chat_name, self.history = character, chat_name, history
        self.check_fit = history is not None
        self.sent = []

    def _load(self):
        self.character = character_utils.get_character(self.settings.get('active_character_id')) or {}
        info, _ = run_in_telegram_loop(get_chat_info(self.chat_id))
        self.chat_name = (info or {}).get('name', str(self.chat_id))
        limit = self.settings.get('num_messages_to_fetch', DEFAULT_CHAT_SETTINGS['num_messages_to_fetch'])
        history, _ = run_in_telegram_loop(get_formatted_history(
            self.chat_id, limit=limit, settings=self.settings, download_media=False, acknowledge=False))
        self.history = history or []

    def pick(self, index, tasks, progress=None):
        """Кодовое имя для задачи index или None - стикер не отправлять."""
        if self.history is None:
            self._load()
        stickers = [item for item in stickers_for_request(
            self.character.get('enabled_sticker_packs'), tasks[index]['content'])
            if item['codename'] not in self.sent]
        if not stickers:
            return None
        before = [SendReview.visible(task) for task in tasks[:index] if task['type'] in ('text', 'voice', 'images')]
        rest = [SendReview.visible(task) for task in tasks[index:] if task['type'] in ('text', 'voice', 'images')]
        lines = [text for text in before or rest if text] + [f'sticker({name})' for name in self.sent]
        codename = decision_gate.pick_sticker(
            self.settings, self.history, self.character, self.chat_name, '\n'.join(lines),
            stickers, check_fit=self.check_fit, progress=progress)
        if codename:
            self.sent.append(codename)
        return codename


def send_generated_reply(chat_id: int, message_text: str, settings: dict = None, progress=None, stop_event=None,
                         review=None, sticker_picker=None):
    """
    Централизованная функция для отправки сгенерированного ответа.
    Обрабатывает команды react(), разделитель {split}, команды sticker() и смешанный контент.
    review - проверки Decision (`SendReview`): всех частей перед отправкой и
    оставшихся частей, если во время отправки пришло новое сообщение.
    sticker_picker - выбор стикеров через Decision с историей хода (`StickerPicker`).
    """

    if not message_text or not message_text.strip():
        logging.warning(f"В send_generated_reply передано пустое сообщение для чата {chat_id}.")
        return True, "Empty message provided."

    if settings is None:
        logging.debug(f"send_generated_reply: настройки не переданы, загружаются для чата {chat_id}")
        settings_to_use = get_chat_settings(chat_id)
    else:
        logging.debug(f"send_generated_reply: используются переданные настройки для чата {chat_id}")
        settings_to_use = dict(settings)

    if stop_event is not None:
        settings_to_use = {**settings_to_use, '_send_stop_event': stop_event}

    if sticker_picker is None and decision_gate.picks_stickers(settings_to_use):
        sticker_picker = StickerPicker(chat_id, settings_to_use)

    try:
        message_text = replace_standalone_sticker_names(message_text, skip_packs=sticker_picker is not None)
    except Exception as e:
        logging.error(f"Ошибка при исправлении имен стикеров: {e}", exc_info=True)


    message_text = strip_system_lines(message_text)
    message_text, model_actions = bot_commands.extract_actions(message_text, chat_id)
    message_text = inline_buttons.strip_copied_blocks(message_text)
    message_text, presses = inline_buttons.extract_presses(message_text)
    press_tasks = [{'type': 'press', 'message_id': message_id, 'choice': choice}
                   for message_id, choice in presses]
    message_text, keyboard_choices = bot_menu.extract_presses(chat_id, message_text)
    press_tasks += [{'type': 'keyboard', 'choice': choice} for choice in keyboard_choices]
    inline_buttons.take_changed(chat_id)
    reaction_tasks = []
    if 'react' in message_text: 
        react_pattern_with_id = re.compile(r"react\s*\(\s*(\d+)\s*\)\s*(?:\[([^\]\n]+?)\]|([^\s\w\d,.<>{|}]+))", re.IGNORECASE)
        
        matches = list(react_pattern_with_id.finditer(message_text))
        reply_ranges = [(m.start(), m.end()) for m in ANSWER_RE.finditer(message_text)]
        for match in matches:
            if any(start <= match.start() < end for start, end in reply_ranges): continue
            msg_id_str = match.group(1)
            emoji_str = match.group(2) or match.group(3)

            if not emoji_str: continue
            
            try:
                msg_id = int(msg_id_str)
            except ValueError:
                logging.warning(f"Невалидный ID сообщения '{msg_id_str}' в команде реакции. Пропуск.")
                continue

            if emoji_str not in VALID_REACTIONS:
                logging.warning(f"Невалидный эмодзи для реакции '{emoji_str}'. "
                                f"Заменён на нейтральный: '{NEUTRAL_REACTION}'.")
                emoji_str = NEUTRAL_REACTION
            
            reaction_tasks.append({"type": "reaction", "message_id": msg_id, "emoji": emoji_str})

        message_text = re.sub(r'react\s*\(\s*\d+\s*\)\s*(?:\[[^\]\n]+?\]|[^\s\w\d,.<>{|}]+)\s*',
            lambda match: match.group(0) if any(start <= match.start() < end for start, end in reply_ranges) else '',
            message_text, flags=re.IGNORECASE).strip()
        message_text = re.sub(r'react\s*\[[^\]\n]+?\]', '', message_text, flags=re.IGNORECASE).strip()

    if not message_text.strip() and not reaction_tasks and not press_tasks \
            and not model_actions['ban'] and not model_actions['writes']:
        logging.warning(f"В send_generated_reply для чата {chat_id} не осталось ни текста, ни задач на реакцию. Отправка отменена.")
        return True, "Empty message and no reaction tasks."


    # Принимаем и старое `sticker(codename)`, и новое `sticker(id=NNN[, codename=…])`
    # - с двумя формами через опциональный префикс id=. Пустые скобки sticker() - «любой стикер»,
    # его выбирает Decision. Плюс image(codename) для картинок
    # из data/images/. Обе команды парсятся одной регуляркой - иначе порядок «текст-стикер-
    # картинка» пришлось бы восстанавливать двумя проходами.
    sticker_pattern = (r"(?:(sticker)|(image))\s*\(\s*"
                       r"(?:id\s*=\s*([^)]*)|([\w\d_-]*))\s*\)"
                       r"(?:\s*-\s*не удалось загрузить\.?)?")
    split_separator = "{split}"

    tasks_to_send = []
    tasks_to_send.extend(reaction_tasks)
    tasks_to_send.extend(press_tasks)
    
    if message_text.strip():
        initial_parts = []
        for chunk in split_outside_reply(message_text, split_separator):
            pieces = voice_messages.split_voice(chunk)
            for index, (kind, value) in enumerate(pieces):
                if kind == 'voice':
                    initial_parts.append({'type': 'voice', 'content': value})
                elif index + 1 < len(pieces) and pieces[index + 1][0] == 'voice' and not extract_reply(value)[0]:
                    # Строка из одного answer(…) перед voice(…) - это ответ голосовым.
                    pieces[index + 1] = ('voice', f'{value}\n{pieces[index + 1][1]}')
                else:
                    initial_parts.append(value)
        
        for part in initial_parts:
            if isinstance(part, dict):
                tasks_to_send.append(part)
                continue
            found_stickers = list(re.finditer(sticker_pattern, part, re.IGNORECASE))
            reply_ranges = [(m.start(), m.end()) for m in ANSWER_RE.finditer(part)]
            found_stickers = [m for m in found_stickers if not any(start <= m.start() < end for start, end in reply_ranges)]
            
            if not found_stickers:
                if len(part) > TELEGRAM_MAX_MESSAGE_LENGTH:
                    text_chunks = split_message_by_limit(part, TELEGRAM_MAX_MESSAGE_LENGTH)
                    for chunk in text_chunks:
                        tasks_to_send.append({"type": "text", "content": chunk})
                else:
                    tasks_to_send.append({"type": "text", "content": part})
                continue

            last_index = 0
            for match in found_stickers:
                start, end = match.span()
                if start > last_index:
                    text_before = part[last_index:start].strip()
                    if text_before:
                        if len(text_before) > TELEGRAM_MAX_MESSAGE_LENGTH:
                            text_chunks = split_message_by_limit(text_before, TELEGRAM_MAX_MESSAGE_LENGTH)
                            for chunk in text_chunks:
                                tasks_to_send.append({"type": "text", "content": chunk})
                        else:
                            tasks_to_send.append({"type": "text", "content": text_before})

                is_sticker = bool(match.group(1))
                sticker_id_raw = match.group(3)
                codename = match.group(4)
                if is_sticker and sticker_id_raw is not None:
                    # Любую sticker(id=...) вырезаем из текста. Задачу создаём только
                    # для целого положительного Telegram id; мусорная команда исчезает.
                    sticker_id_text = sticker_id_raw.split(',', 1)[0].strip()
                    if sticker_id_text.isdigit() and int(sticker_id_text) > 0:
                        if sticker_picker is not None and not settings_to_use.get('stickers_as_images'):
                            # Модель скопировала строку своего стикера из истории: картинок она не видит.
                            known_name = sticker_store.find_by_id(sticker_id_text)[0]
                            tasks_to_send.append({"type": "sticker", "content": known_name or ''})
                        else:
                            tasks_to_send.append({"type": "sticker_id", "content": int(sticker_id_text)})
                elif is_sticker:
                    tasks_to_send.append({"type": "sticker", "content": codename})
                else:
                    # image(id=…) значения не имеет - только codename.
                    image_name = codename or ''
                    if image_name:
                        tasks_to_send.append({"type": "image", "content": image_name})

                last_index = end
            
            if last_index < len(part):
                text_after = part[last_index:].strip()
                if text_after:
                     if len(text_after) > TELEGRAM_MAX_MESSAGE_LENGTH:
                        text_chunks = split_message_by_limit(text_after, TELEGRAM_MAX_MESSAGE_LENGTH)
                        for chunk in text_chunks:
                            tasks_to_send.append({"type": "text", "content": chunk})
                     else:
                        tasks_to_send.append({"type": "text", "content": text_after})

    try:
        tasks_to_send = _bundle_image_tasks(tasks_to_send)
    except ValueError as err:
        auto_activity.emit(progress, 'error', str(err), level='error')
        return False, str(err)
    logging.info(f"Будет выполнено {len(tasks_to_send)} задач на отправку в чат {chat_id}.")
    if review is not None and not review.before_send(tasks_to_send):
        return True, None

    all_success = True
    first_error_message = None

    for i, task in enumerate(tasks_to_send):
        if stop_event is not None and stop_event.is_set():
            return False, 'Отправка отменена: авто-режим остановлен.'
        if review is not None and i > 0 and not review.before_part(i, tasks_to_send):
            break
        kind = task['type']
        preview = (f"react({task['message_id']})[{task['emoji']}]" if kind == 'reaction'
                   else f"press({task['message_id']})[{task['choice']}]" if kind == 'press'
                   else f"keyboard_p({task['choice']})" if kind == 'keyboard'
                   else str(task.get('content', '')))
        if kind == 'images':
            preview = task['content']['caption'] + '\n' + ' '.join(f'image({name})' for name in task['content']['codenames'])
        kind_label = {'text': 'текст', 'voice': 'голосовое', 'sticker': 'стикер', 'sticker_id': 'стикер по ID',
                      'image': 'картинка', 'images': 'картинки с подписью', 'reaction': 'реакция',
                      'press': 'нажатие кнопки', 'keyboard': 'кнопка клавиатуры бота'}[kind]
        auto_activity.emit(progress, 'part', f'Часть {i + 1} из {len(tasks_to_send)}: {kind_label}',
                           text=preview, part=i + 1, total=len(tasks_to_send), kind=kind)
        success = False
        error_message = None

        timeout = 60 

        if task["type"] == "text":
            logging.info(f"Отправка текста в чат {chat_id}: \"{task['content'][:50]}...\"")
            
            timeout = max_send_duration(settings_to_use) + 20
            logging.info(f"Таймаут отправки (худший случай печати и правки): {timeout:.0f}s.")
            
            success, error_message = run_in_telegram_loop(
                send_telegram_message(chat_id, task["content"], settings=settings_to_use, progress=progress),
                timeout=timeout
            )

        elif task["type"] == "voice":
            logging.info(f"Отправка голосового в чат {chat_id}: \"{task['content'][:50]}...\"")
            success, error_message = run_in_telegram_loop(
                send_voice_message(chat_id, task["content"], settings=settings_to_use, progress=progress),
                timeout=voice_messages.bridge_timeout(task["content"], settings_to_use, max_send_duration(settings_to_use)))
            if success and error_message:
                logging.warning(f"Голосовое в чат {chat_id}: {error_message}")

        elif task["type"] == "sticker":
            codename = task['content']
            if sticker_picker is not None:
                codename = sticker_picker.pick(i, tasks_to_send, progress)
            if sticker_picker is not None and not codename:
                success, error_message = True, 'Стикер не отправлен: Decision ничего не выбрал'
            else:
                logging.info(f"Отправка стикера '{codename}' в чат {chat_id}.")
                success, error_message = run_in_telegram_loop(send_sticker_by_codename(chat_id, codename, settings=settings_to_use, progress=progress))

            if success and error_message:
                logging.warning(f"Задача отправки стикера '{task['content']}' пропущена: {error_message}")

        elif task["type"] == "sticker_id":
            logging.info(f"Отправка стикера по id={task['content']} в чат {chat_id}.")
            success, error_message = run_in_telegram_loop(send_sticker_by_id(chat_id, task["content"], settings=settings_to_use, progress=progress))
            if success and error_message:
                logging.warning(f"Задача отправки стикера id={task['content']} пропущена: {error_message}")

        elif task["type"] == "images":
            content = task['content']
            image_timeout = (max_send_duration(settings_to_use)
                + max(0, float(settings_to_use.get('image_choosing_delay_min', 2)), float(settings_to_use.get('image_choosing_delay_max', 5.5)))
                + (len(content['codenames']) - 1) * max(0, float(settings_to_use.get('image_additional_delay_min', .2)), float(settings_to_use.get('image_additional_delay_max', .8)))
                + 180)
            success, error_message = run_in_telegram_loop(
                send_images_with_caption(chat_id, content['codenames'], content['caption'], settings_to_use, progress),
                timeout=image_timeout)
            if success and error_message:
                logging.warning(f"Задача отправки картинки '{task['content']}' пропущена: {error_message}")
        
        elif task["type"] == "reaction":
            logging.info(f"Отправка реакции '{task['emoji']}' на сообщение {task['message_id']} в чат {chat_id}.")
            success, error_message = run_in_telegram_loop(
                send_telegram_reaction(chat_id, task["message_id"], task["emoji"])
            )
            if success and error_message:
                logging.warning(f"Задача отправки реакции '{task['emoji']}' пропущена: {error_message}")
            elif not success:
                # Реакция - необязательное дополнение. Её ошибка не должна
                # отменять текст: иначе ответ генерируется заново и снова не уходит.
                logging.warning(f"Реакция '{task['emoji']}' не поставлена, продолжаю отправку: {error_message}")
                success, error_message = True, f'Реакция пропущена: {error_message}'

        elif task["type"] == "press":
            logging.info(f"Нажатие кнопки [{task['choice']}] в сообщении {task['message_id']} чата {chat_id}.")
            success, error_message = run_in_telegram_loop(
                inline_buttons.press_button(chat_id, task["message_id"], task["choice"]))
            if not success:
                # Как и реакция, нажатие не должно отменять текст ответа.
                logging.warning(f"Кнопка не нажата, продолжаю отправку: {error_message}")
                success, error_message = True, f'Кнопка не нажата: {error_message}'

        elif task["type"] == "keyboard":
            logging.info(f"Нажатие кнопки клавиатуры бота [{task['choice']}] в чате {chat_id}.")
            success, error_message = run_in_telegram_loop(bot_menu.press(chat_id, task["choice"]))
            if not success:
                logging.warning(f"Кнопка клавиатуры не нажата, продолжаю отправку: {error_message}")
                success, error_message = True, f'Кнопка клавиатуры не нажата: {error_message}'


        auto_activity.emit(progress, 'part_done' if success else 'error',
                           f'Часть {i + 1}: ' + ('отправлена' if success and not error_message else str(error_message or 'ошибка')),
                           part=i + 1, total=len(tasks_to_send), level='error' if not success else 'warning' if error_message else 'info')
        if not success:
            all_success = False
            logging.error(f"Ошибка отправки задачи {i+1} ({task['type']}) в чат {chat_id}: {error_message}")
            if first_error_message is None:
                first_error_message = error_message
            break 

        if i < len(tasks_to_send) - 1:
            delay = 0.0
            current_type = task["type"]
            next_type = tasks_to_send[i+1]["type"]

            if current_type == "reaction" and next_type == "reaction":
                delay = random.uniform(0.3, 0.8)
                logging.info(f"Короткая пауза между реакциями: {delay:.2f} сек.")
            else:
                min_pause = settings_to_use.get('base_thinking_delay_s_min', 1.0)
                max_pause = settings_to_use.get('base_thinking_delay_s_max', 2.0)
                if max_pause < min_pause: max_pause = min_pause
                delay = random.uniform(min_pause, max_pause)
                logging.info(f"Пауза перед следующей частью: {delay:.2f} сек.")
            
            if delay > 0.05:
                auto_activity.emit(progress, 'pause', 'Пауза перед следующей частью', duration_s=delay)
                if stop_event is not None:
                    if stop_event.wait(delay):
                        return False, 'Отправка отменена: авто-режим остановлен.'
                else:
                    time.sleep(delay)

    if all_success and (model_actions['ban'] or model_actions['writes']):
        _apply_model_actions(chat_id, settings_to_use, model_actions, progress)

    return all_success, first_error_message


def _apply_model_actions(chat_id, settings, actions, progress):
    """Исполняет ban_him() / write_person() после отправки текста.

    Ошибки записываются в журнал активности и в лог, но не возвращаются наружу:
    сам ответ уже ушёл, а эти действия - побочный эффект.
    """
    character_id = settings.get('active_character_id')
    if actions['ban']:
        peer_info, _ = run_in_telegram_loop(get_chat_info(chat_id))
        peer_name = (peer_info or {}).get('name', str(chat_id))
        auto_activity.emit(progress, 'ban',
                           f'Блокирую собеседника {peer_name} по команде ban_him().')
        success, error = run_in_telegram_loop(bot_commands.block_peer(chat_id))
        if not success:
            auto_activity.emit(progress, 'error',
                               f'Не удалось заблокировать: {error}', level='error')
        else:
            if character_id and settings.get('enable_auto_memory', True):
                bot_commands.log_ban_to_memory(character_id, peer_name)
            bot_commands.stop_auto_mode_for(chat_id)
            auto_activity.emit(progress, 'ban_done',
                               f'{peer_name} заблокирован. Авто-режим чата остановлен.')

    import cluster_chatting
    for target in actions['writes']:
        error = cluster_chatting.request_write(chat_id, target)
        if error:
            auto_activity.emit(progress, 'error', f'write_person({target}): {error}',
                               level='error')
        else:
            auto_activity.emit(progress, 'write_person',
                               f'write_person({target}): авто-режим этого чата уходит в личку.')

_WRITE_FORBIDDEN_MARKERS = (
    'no permission to write', 'has blocked the bot', "can't write in this chat",
    'chat_write_forbidden', 'user_banned_in_channel', 'channel_private',
)


def is_write_forbidden(error):
    """Ошибка, которая не исчезнет при повторе: писать в этот чат нельзя."""
    text = str(error or '').casefold()
    return any(marker in text for marker in _WRITE_FORBIDDEN_MARKERS)


def _history_anchor(history, newest=False):
    for message in (reversed(history) if newest else history):
        if message.get('outside_context'):
            continue
        if message.get('message_id'):
            return message['message_id']
        for part in message.get('parts', []):
            if 'text' in part:
                return part['text']
    return None


def _history_newest_anchor(history):
    return _history_anchor(history, newest=True)


def _anchor_visible(history, anchor):
    if isinstance(anchor, int):
        return any(message.get('message_id') == anchor
                   for message in history if not message.get('outside_context'))
    return any(part.get('text') == anchor
               for message in history if not message.get('outside_context')
               for part in message.get('parts', []) if 'text' in part)


def _auto_memory_step(state, history, character_id, character_data, chat_name, chat_id, model,
                      settings, progress):
    """Автопамять: сжимает прошлое окно истории, когда его якорь уходит из выборки.

    Воспоминание пишется в фоновом потоке, ход его не ждёт. Итог забирает следующий ход:
    якорь и снимок меняет только поток авто-режима.
    """
    job = state.memory_job
    if job:
        if not job['done'].is_set():
            return
        state.memory_job = None
        if job['error']:
            state.memory_retry_at = job['finished_at'] + MEMORY_RETRY_DELAY_S
        else:
            # Следующее воспоминание - когда из окна уйдёт последнее уже разобранное
            # сообщение, а не самое старое: иначе окна почти целиком повторяются.
            newest = _history_newest_anchor(job['snapshot'])
            state.memory_anchor = newest if _anchor_visible(history, newest) else _history_anchor(history)
            state.memory_retry_at = 0.0
    if not state.memory_anchor:
        state.memory_anchor = _history_anchor(history)
        state.memory_snapshot = history
    elif _anchor_visible(history, state.memory_anchor):
        state.memory_snapshot = history
    elif time.monotonic() >= state.memory_retry_at:
        job = {'done': threading.Event(), 'snapshot': state.memory_snapshot or history,
               'error': None, 'finished_at': 0.0}
        state.memory_job = job
        threading.Thread(
            target=_write_memory, daemon=True, name=f'memory-{chat_id}',
            args=(job, character_id, character_data, chat_name, chat_id, model, settings,
                  auto_activity.in_background(progress))).start()


def _write_memory(job, character_id, character_data, chat_name, chat_id, model, settings, progress):
    """Фоновая запись воспоминания по снимку окна."""
    try:
        # Свежая запись: character_data хода не видит воспоминаний, добавленных другими чатами.
        if not decision_gate.worth_remembering(
                character_utils.get_character(character_id) or character_data,
                chat_name, chat_id < 0, job['snapshot'], progress):
            return
        memory_chain = character_utils.memory_model_chain(character_data)
        progress('memory', f'Обновляю память персонажа: {" → ".join(memory_chain)}',
                 model=memory_chain[0] if memory_chain else None)
        _, job['error'] = character_utils.update_character_memory(
            character_id=character_id, chat_name=chat_name, is_group=chat_id < 0,
            chat_history=job['snapshot'], model_name=model,
            allow_paid_overage=bool(settings.get('allow_paid_overage')))
        if job['error']:
            # Не повторяем на каждом ходу: каждая попытка тратит квоту всей цепочки.
            progress('error', f'Ошибка обновления памяти: {job["error"]}. '
                     f'Повтор не раньше чем через {MEMORY_RETRY_DELAY_S // 60} мин.', level='error')
        else:
            progress('memory_done', 'Память персонажа обновлена.')
    except Exception as exc:
        logging.exception('Ошибка фоновой записи памяти персонажа %s', character_id)
        job['error'] = str(exc) or type(exc).__name__
    finally:
        job['finished_at'] = time.monotonic()
        job['done'].set()


def _move_pending_user_to_end(history, marker=None):
    """Для follow-up после отправки делает пропущенное входящее последним ходом API."""
    result = list(history or [])
    candidates = [index for index, message in enumerate(result)
                  if message.get('role') == 'user' and not message.get('outside_context')]
    if not candidates:
        return result
    chosen = next((index for index in reversed(candidates)
                   if marker is not None and result[index].get('message_id') == marker),
                  candidates[-1])
    message = result.pop(chosen)
    result.append(message)
    return result


def _alone_in_auto_mode(root_id):
    """Нигде, кроме этого чата, авто-режим не идёт: статус «в сети» общий на аккаунт."""
    import scattered_chatting
    with app_state.auto_mode_lock:
        others = [chat for chat, info in app_state.auto_mode_workers.items()
                  if chat != root_id and info.get('status') == 'active']
    return not others and not scattered_chatting.is_running()


def _send_reactions(chat_id, commands, settings, stop_event, progress, send_fn, done_message):
    success, error = send_fn(chat_id, commands, settings=settings, progress=progress,
                             stop_event=stop_event)
    if stop_event.is_set():
        return 'stopped', None
    if success:
        progress('idle', done_message)
        return 'sent', None
    progress('error', f'Реакция не поставлена: {error}', level='error')
    return 'failed', None


def _act_on_plan(plan, chat_id, settings, history, state, stop_event, progress, bridge,
                 send_fn, activity_chat_id):
    """Ход, на котором Decision выбрал не отвечать текстом.

    Возвращает (outcome, action): `('skipped', ('away', минуты) | ('quit', None) | None)`
    или исход отправки реакции. Уход в ветке-личке контроллер превращает в выход из неё.
    """
    if plan.action == 'react':
        target = next((entry.get('message_id') for entry in reversed(history)
                       if entry.get('role') == 'user' and entry.get('message_id')), None)
        if target and plan.emoji:
            return _send_reactions(chat_id, f'react({target})[{plan.emoji}]', settings,
                                   stop_event, progress, send_fn,
                                   f'Поставил реакцию {plan.emoji} вместо ответа.')
        progress('idle', 'Decision: реакция, но ставить не на что - промолчу.')
        return 'skipped', None
    if plan.action == 'leave':
        state.away_until = time.monotonic() + plan.minutes * 60
        state.away_note = ''
        # Из лички-ветки бот возвращается в основной чат, поэтому из сети не выходит.
        offline = decision_gate.setting(settings, 'decision_leave_offline') \
            and chat_id == activity_chat_id and _alone_in_auto_mode(activity_chat_id)
        if offline:
            bridge(go_offline(plan.minutes * 60))
        progress('away', f'Вышел из чата{" и из сети" if offline else ""} на '
                 f'{plan.minutes:g} мин.', duration_s=plan.minutes * 60)
        return 'skipped', ('away', plan.minutes)
    if plan.action == 'quit':
        state.away_until = math.inf
        state.away_note = ''
        progress('away', 'Decision: ушёл из этого разговора насовсем.')
        return 'skipped', ('quit', None)
    if plan.pause_s > 0:
        state.away_until = time.monotonic() + plan.pause_s
        state.away_note = 'Decision: промолчал и пока не читает чат.'
        progress('away', f'Decision: прочитал и промолчал, чат не читаю {plan.pause_s:.0f} с.',
                 duration_s=plan.pause_s)
        return 'skipped', None
    progress('idle', 'Decision: прочитал и промолчал.')
    return 'skipped', None


class SendReview:
    """Проверки Decision внутри send_generated_reply: утечка и устаревшие части.

    Утечка ищется в том, что реально уйдёт в Telegram (команды уже вырезаны).
    Остальные части проверяются, только если во время отправки пришло входящее.
    """

    def __init__(self, chat_id, settings, character, chat_name, state, progress, refresh_history):
        self.chat_id, self.settings, self.character = chat_id, settings, character
        self.chat_name, self.state, self.progress = chat_name, state, progress
        self.refresh_history = refresh_history
        self.blocked = None
        self.checked_serial = None

    @staticmethod
    def visible(task):
        kind = task['type']
        if kind in ('text', 'voice'):
            return extract_reply(task['content'])[0]
        if kind == 'images':
            return task['content'].get('caption') or ''
        if kind in ('sticker', 'sticker_id'):
            return '[стикер]'
        if kind == 'image':
            return '[картинка]'
        return ''

    def before_send(self, tasks):
        if not decision_gate.setting(self.settings, 'decision_leak_check'):
            return True
        texts = [self.visible(task) for task in tasks
                 if task['type'] in ('text', 'voice', 'images')]
        self.blocked = decision_gate.find_leak(self.settings, texts, self.character,
                                               self.chat_name, self.chat_id, self.progress)
        return self.blocked is None

    def before_part(self, index, tasks):
        if not decision_gate.setting(self.settings, 'decision_split_check'):
            return True
        pending = self.state.pending_incoming()
        if not pending or pending[0] == self.checked_serial:
            return True
        self.checked_serial = pending[0]
        history = self.refresh_history()
        if history is None:
            return True
        rest = '\n'.join(text for text in (self.visible(task) for task in tasks[index:]) if text)
        if not rest or decision_gate.still_fits(self.settings, history, self.character,
                                                self.chat_name, rest, self.progress):
            return True
        auto_activity.emit(self.progress, 'decision',
                           f'Пришло новое сообщение - оставшиеся части ({len(tasks) - index}) '
                           'уже не к месту, не отправляю.')
        return False


def generate_auto_turn(chat_id, settings, character_id, character_data, state,
                       decision, stop_event, progress, *, prompt_modifier=None,
                       response_parser=None, enable_standard_memory=True,
                       activity_chat_id=None, acknowledge=True,
                       bridge=None, get_history_fn=None, get_info_fn=None,
                       send_fn=None, system_event=None, button_turns=0, prepared_reply=None):
    """Общая генерация/отправка одного хода обычного и кластерного авто-режима.

    system_event - задание для разового хода (отложенная отправка, прощание):
    добавляется в конец истории системным событием от собеседника.
    button_turns - сколько ходов подряд уже вызвано правкой сообщения с кнопками.
    prepared_reply - готовый текст вместо ответа модели (первое сообщение лички,
    написанное после write_person()).
    """
    bridge = bridge or run_in_telegram_loop
    get_history_fn = get_history_fn or get_formatted_history
    get_info_fn = get_info_fn or get_chat_info
    send_fn = send_fn or send_generated_reply
    activity_chat_id = chat_id if activity_chat_id is None else activity_chat_id
    progress('history', 'Загружаю историю и собираю промпт персонажа.')
    chat_info, _ = bridge(get_info_fn(chat_id))
    chat_info = chat_info or {}
    chat_name = chat_info.get('name', str(chat_id))
    model = settings.get('model_name') or BASE_GEMENI_MODEL
    limit = settings.get('num_messages_to_fetch', DEFAULT_CHAT_SETTINGS['num_messages_to_fetch'])
    history, error = bridge(get_history_fn(
        chat_id, limit=limit, settings=settings, acknowledge=acknowledge))
    empty_start_triggers = ('start_dm', 'start_conversation')
    if error or (not history and decision.trigger not in empty_start_triggers
                 and not system_event):
        progress('error', f'Не удалось загрузить историю: {error or "история пуста"}',
                 level='error')
        return 'retry', None

    latest = next((item for item in reversed(history) if not item.get('outside_context')),
                  history[-1] if history else None)
    latest_marker = ((latest.get('message_id') or parse_time_from_message(latest))
                     if latest else None)
    if decision.trigger == 'timeout' and latest and latest.get('role') == 'user':
        progress('idle', f'В {chat_name} появилось входящее сообщение; напоминание отменено.')
        state.force_check()
        return 'obsolete', None
    if decision.trigger == 'incoming' and (not latest or latest.get('role') != 'user'
                                           or (decision.marker is not None
                                               and latest_marker != decision.marker)):
        # Генерация ещё не началась: новое входящее должно выдержать свою полную
        # паузу. После начала запроса новые сообщения ответ уже не отменяют.
        state.force_check()
        progress('idle', f'В {chat_name} изменились сообщения; проверю их заново до генерации.')
        return 'obsolete', None

    plan = None
    react_only = False
    farewell = ''
    if decision.trigger in ('incoming', 'pending_incoming') and not system_event \
            and not prepared_reply:
        plan = decision_gate.before_turn(settings, history, character_data, chat_name,
                                         chat_id < 0, progress)
        # Реакции ставит основная модель: ход генерируется, но уходят только react().
        react_only = bool(plan) and plan.action == 'react' \
            and decision_gate.reactions_by_model(settings)
        # Перед уходом персонаж пишет, почему уходит; уход - после отправки.
        farewell = decision_gate.farewell_event(settings, plan, character_data, chat_name)
        if farewell:
            system_event = farewell
            progress('decision', 'Decision: ухожу - сначала напишу почему.')
        elif plan and plan.action != 'reply' and not react_only:
            return _act_on_plan(plan, chat_id, settings, history, state, stop_event, progress,
                                bridge, send_fn, activity_chat_id)

    pending_whisper = whispers.get_whisper(chat_id)
    if pending_whisper:
        logging.info(f"Шёпот добавлен в промпт для чата {chat_id} (id={pending_whisper['id']}): {pending_whisper['text'][:160]!r}")
        progress('whisper', f'Использую шёпот для этого ответа: {pending_whisper["text"][:120]}')

    prompt = character_utils.get_full_prompt_for_character(
        character_id, chat_name=chat_name, is_group=chat_id < 0,
        chat_context_prompt=settings.get('chat_context_prompt'),
        stickers_as_images=bool(settings.get('stickers_as_images')),
        reply_include_quote=bool(settings.get('reply_include_quote')),
        reply_include_name=bool(settings.get('reply_include_name')),
        inline_buttons=any(message.get('has_buttons') for message in history or []),
        bot_keyboard=bot_menu.buttons_text(chat_id),
        bot_commands=bot_menu.commands_text(chat_id),
        whisper=pending_whisper['text'] if pending_whisper else '',
        sticker_packs_prompt=decision_gate.sticker_packs_prompt(settings))
    if prompt_modifier:
        prompt, modifier_error = prompt_modifier(prompt, history, chat_info)
        if modifier_error:
            progress('error', modifier_error, level='error')
            return 'retry', None
    if decision.trigger == 'timeout':
        prompt += '\n\n' + settings.get(
            'auto_mode_no_reply_suffix', DEFAULT_CHAT_SETTINGS['auto_mode_no_reply_suffix'])
    if react_only:
        prompt += '\n\n' + decision_gate.react_model_prompt(settings, character_data, chat_name)

    if enable_standard_memory and settings.get('enable_auto_memory', True):
        _auto_memory_step(state, history, character_id, character_data, chat_name, chat_id, model,
                          settings, progress)

    request_history = history
    if decision.trigger == 'pending_incoming':
        request_history = _move_pending_user_to_end(history, decision.marker)
    elif decision.trigger == 'start_dm':
        request_history = list(history)
        request_history.append({
            'role': 'user',
            'parts': [{'text': '[Системное событие: начни личный разговор первым прямо сейчас.]'}],
        })
    elif decision.trigger == 'start_conversation':
        # Пустая история: даём модели видимый повод написать первым.
        request_history = list(history) if history else []
        request_history.append({
            'role': 'user',
            'parts': [{'text': '[Вы ещё не общались с этим человеком. Напиши первое сообщение.]'}],
        })
    if system_event:
        request_history = list(request_history or [])
        request_history.append({
            'role': 'user',
            'parts': [{'text': f'[Системное событие: {system_event}]'}],
        })

    if prepared_reply:
        generated, generation_error, used_model = prepared_reply, None, None
    else:
        generated, generation_error, used_model = model_fallbacks.generate(
            settings, model, prompt.strip(), request_history, chat_id, progress, stop_event,
            generate_fn=generate_with_sticker_guard, config_fn=build_generation_config)
        events.publish('keys', key_pool.get_status())
    if generation_error:
        events.publish('generation', {'state': 'error', 'message': generation_error,
                                      'source': 'auto'}, chat_id=activity_chat_id)
        progress('error', f'Ошибка модели: {generation_error}. Пауза перед повтором.',
                 duration_s=20, level='error')
        stop_event.wait(20)
        return 'retry', None
    if react_only:
        progress('response', 'Ответ модели получен.', text=generated, model=used_model)
        events.publish('generation', {'state': 'done', 'source': 'auto'}, chat_id=activity_chat_id)
        reactions = decision_gate.reactions_only(generated)
        if stop_event.is_set():
            return 'stopped', None
        if not reactions:
            progress('idle', 'Decision: только реакция, но модель не поставила ни одной - промолчу.')
            return 'skipped', None
        return _send_reactions(chat_id, reactions, settings, stop_event, progress, send_fn,
                               'Поставил реакции вместо ответа.')
    if not generated or not generated.strip():
        progress('error', 'Модель вернула пустой ответ.', level='error')
        return 'retry', None

    leak_reason = thought_guard.detect_thought_leak(generated, prompt)
    if leak_reason:
        logging.error(f"Авто-режим (чат {chat_id}): отправка заблокирована из-за утечки рассуждений ({leak_reason}).")
        events.publish('generation', {'state': 'error',
                                      'message': f'Утечка рассуждений ({leak_reason}) — отправка отменена.',
                                      'source': 'auto'}, chat_id=activity_chat_id)
        progress('error', f'Отправка отменена: в ответе обнаружены внутренние рассуждения ({leak_reason}).',
                 level='error')
        return 'retry', None

    progress('response', 'Ответ модели получен.', text=generated, model=used_model)
    if stop_event.is_set():
        progress('stopped', 'Авто-режим остановлен до отправки полученного ответа.')
        return 'stopped', None

    text, action = (response_parser(generated, history) if response_parser
                    else (generated.strip(), None))
    if not text and action is None:
        progress('error', 'Модель не вернула текст для отправки.', level='error')
        return 'retry', None

    # Нейро-таймер: модель сама ставит время отправки `[YYYY-MM-DD HH:MM:SS]`.
    # system_event (отложенная отправка, прощание) идёт мимо: у него своё время.
    if text and settings.get('neuro_timer_enabled') and not system_event:
        target_dt = neuro_timer.parse_target_time(generated)
        if target_dt is not None:
            timer_outcome = neuro_timer.wait_for_target(
                state, stop_event, target_dt, settings, progress)
            if timer_outcome == 'stopped':
                progress('stopped', 'Авто-режим остановлен во время ожидания нейро-таймера.')
                return 'stopped', None
            if timer_outcome == 'obsolete':
                events.publish('generation', {'state': 'done', 'source': 'auto'},
                               chat_id=activity_chat_id)
                return 'obsolete', None

    def refresh_history():
        fresh, fresh_error = bridge(get_history_fn(
            chat_id, limit=limit, settings=settings, acknowledge=acknowledge))
        return None if fresh_error else fresh

    # Пока модель писала, пришли сообщения: Decision решает, не устарел ли ответ.
    if text and decision_gate.setting(settings, 'decision_stale_check') \
            and not system_event and not prepared_reply and state.pending_incoming():
        fresh = refresh_history()
        if fresh is not None and not decision_gate.still_fits(
                settings, fresh, character_data, chat_name, text, progress):
            events.publish('generation', {'state': 'done', 'source': 'auto'},
                           chat_id=activity_chat_id)
            state.force_check()
            return 'obsolete', None

    if text:
        events.publish('generation', {'state': 'sending', 'source': 'auto'},
                       chat_id=activity_chat_id)
        send_kwargs = {}
        review = None
        if decision_gate.setting(settings, 'decision_leak_check') \
                or decision_gate.setting(settings, 'decision_split_check'):
            review = SendReview(chat_id, settings, character_data, chat_name, state, progress,
                                refresh_history)
            send_kwargs['review'] = review
        if decision_gate.picks_stickers(settings):
            send_kwargs['sticker_picker'] = StickerPicker(
                chat_id, settings, character_data or {}, chat_name, history or [])
        send_settings = decision_gate.apply_pace(settings, plan.pace) if plan else settings
        success, send_error = send_fn(chat_id, text, settings=send_settings,
                                      progress=progress, stop_event=stop_event, **send_kwargs)
        if review is not None and review.blocked:
            logging.error(f"Авто-режим (чат {chat_id}): Decision заблокировал отправку - "
                          f"утечка ({review.blocked}), см. {decision_gate.LEAK_LOG}.")
            events.publish('generation', {'state': 'error',
                                          'message': f'Утечка ({review.blocked}) — отправка отменена.',
                                          'source': 'auto'}, chat_id=activity_chat_id)
            progress('error', f'Отправка отменена Decision: утечка ({review.blocked}).',
                     level='error')
            return 'retry', None
        if not success:
            events.publish('generation', {'state': 'error', 'message': send_error,
                                          'source': 'auto'}, chat_id=activity_chat_id)
            if stop_event.is_set():
                progress('stopped', 'Авто-режим остановлен во время отправки.')
                return 'stopped', None
            if is_write_forbidden(send_error):
                progress('error', f'Аккаунт не может писать в {chat_name}: нет прав или '
                         f'аккаунт не участник чата.', level='error')
                return 'forbidden', None
            progress('error', f'Отправка прервана: {send_error}', level='error')
            return 'failed', None
    if pending_whisper:
        whispers.clear_whisper(chat_id, expected_id=pending_whisper['id'])
    events.publish('generation', {'state': 'done', 'source': 'auto'},
                   chat_id=activity_chat_id)
    if farewell:
        _, away = _act_on_plan(plan, chat_id, settings, history, state, stop_event, progress,
                               bridge, send_fn, activity_chat_id)
        return 'sent', away

    # Бот отредактировал сообщение после нашего нажатия: правку авто-режим сам
    # не заметит, поэтому модель получает ещё один ход.
    changed = inline_buttons.take_changed(chat_id) if text else []
    if changed and not stop_event.is_set():
        if button_turns >= inline_buttons.BUTTON_TURNS_MAX:
            progress('idle', f'Сообщение с кнопками снова изменилось, но лимит '
                     f'{inline_buttons.BUTTON_TURNS_MAX} ходов подряд исчерпан.')
        else:
            progress('buttons', 'Сообщение с кнопками изменилось после нажатия - делаю ещё ход.')
            nested, nested_action = generate_auto_turn(
                chat_id, settings, character_id, character_data, state,
                AutoChatDecision('buttons'), stop_event, progress,
                prompt_modifier=prompt_modifier, response_parser=response_parser,
                enable_standard_memory=enable_standard_memory,
                activity_chat_id=activity_chat_id, acknowledge=acknowledge, bridge=bridge,
                get_history_fn=get_history_fn, get_info_fn=get_info_fn, send_fn=send_fn,
                system_event=inline_buttons.changed_event_text(changed),
                button_turns=button_turns + 1)
            if nested in ('stopped', 'forbidden'):
                return nested, action
            return 'sent', action if action is not None else nested_action
    progress('idle', 'Обработка ответа завершена. Ожидаю сообщения собеседника.')
    return 'sent', action


class SingleChatController:
    """Один чат без веток: разовый ход без работающего авто-режима.

    Работающий авто-режим использует cluster_chatting.BranchController с теми же
    методами. Контроллер меняет только выбор чата и реакцию на итог хода, а
    проверка истории, паузы, генерация и отправка остаются общими.
    """

    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.worker_name = f'AutoMode-{chat_id}'
        self.stopped_message = 'Авто-режим выключен.'
        self.progress = lambda phase, message, **details: auto_activity.record(
            chat_id, phase, message, **details)
        self.bridge = run_in_telegram_loop
        self.get_history = get_formatted_history
        self.get_info = get_chat_info
        self.wait_slot = wait_for_chat_send_slot
        self.now = lambda: time.monotonic()
        self.root_state = AutoChatState(last_own_sent_at=self.now())

    def start(self, stop_event):
        register_chat(self.chat_id, self.root_state)
        return True

    def root_target(self, stop_event):
        """Ход в самом чате с текущими настройками; None, если персонажа нет."""
        settings = get_chat_settings(self.chat_id)
        character_id = settings.get('active_character_id')
        character = character_utils.get_character(character_id) if character_id else None
        if not character:
            self.progress('error', 'Персонаж не выбран или не найден.', level='error')
            return None
        return AutoTarget(self.chat_id, self.root_state, settings, character_id, character)

    def select(self, stop_event):
        """Возвращает AutoTarget, None (повторить оборот) или False (остановиться)."""
        target = self.root_target(stop_event)
        if target is None:
            self.progress('idle', 'Повторная проверка персонажа через 60 секунд.', duration_s=60)
            stop_event.wait(60)
            return None
        with app_state.auto_mode_lock:
            status = app_state.auto_mode_workers.get(self.chat_id, {}).get('status', 'inactive')
        if status != 'active':
            return False
        return target

    def on_check_error(self, target, error, stop_event):
        self.progress('error', f'Не удалось проверить сообщения: {error}',
                      duration_s=30, level='error')
        stop_event.wait(30)

    def after_idle(self, target, stop_event):
        pass

    def after_turn(self, target, decision, outcome, action, stop_event):
        """False останавливает авто-режим."""
        if outcome == 'forbidden':
            self.stopped_message = FORBIDDEN_STOP_MESSAGE
            return False
        return True

    def close(self):
        unregister_chat(self.chat_id, self.root_state)


FORBIDDEN_STOP_MESSAGE = ('Авто-режим остановлен: аккаунт не может писать в этот чат. '
                          'Проверьте, что он состоит в чате и ему разрешено отправлять сообщения.')

# Разовые ходы по заданию: отложенное сообщение ('scheduled') и прощание
# перед выключением авто-режима ('leave'). Работающий авто-режим выполняет их
# между своими обычными ходами, поэтому начатый ответ сначала дописывается.
SPECIAL_TURN_ATTEMPTS = 3
SPECIAL_TURN_LABELS = {'scheduled': 'отложенное сообщение', 'leave': 'прощание', 'whisper': 'сообщение по шёпоту'}


def queue_special_turn(chat_id, kind, instruction, on_done=None):
    """Ставит разовый ход в очередь работающего авто-режима чата.

    on_done(outcome) вызывается из потока авто-режима после хода. Если режим
    завершится раньше, outcome будет 'not_run'. False - режим не работает.
    """
    request = {'kind': kind, 'instruction': instruction, 'on_done': on_done}
    with app_state.auto_mode_lock:
        info = app_state.auto_mode_workers.get(chat_id)
        thread = (info or {}).get('thread')
        wake = (info or {}).get('wake')
        if not info or info.get('status') != 'active' or not wake \
                or not (thread and thread.is_alive()):
            return False
        info.setdefault('special_turns', []).append(request)
    wake()
    return True


def _take_special_turn(chat_id):
    with app_state.auto_mode_lock:
        queued = app_state.auto_mode_workers.get(chat_id, {}).get('special_turns')
        return queued.pop(0) if queued else None


def _report_special(request, outcome):
    callback = request.get('on_done')
    if callback:
        try:
            callback(outcome)
        except Exception:
            logging.exception('Ошибка обработчика разового хода')


def _special_turn(controller, request, stop_event):
    """Один ход по заданию в корневом чате контроллера.

    Возвращает (outcome, action, target, decision). Ошибки модели и кулдауна
    повторяются несколько раз, потом ход считается неудачным ('failed').
    """
    kind = request['kind']
    decision = AutoChatDecision(kind)
    label = SPECIAL_TURN_LABELS.get(kind, 'сообщение по заданию')
    outcome, action, target = 'failed', None, None
    for _attempt in range(SPECIAL_TURN_ATTEMPTS):
        if stop_event.is_set():
            outcome = 'stopped'
            break
        target = controller.root_target(stop_event)
        if target is None:
            outcome = 'failed'
            break
        controller.progress('special_turn', f'Пишу {label}.')
        slot, error = controller.bridge(controller.wait_slot(
            target.chat_id, stop_event=stop_event, progress=controller.progress,
            force_refresh=True))
        if stop_event.is_set():
            outcome = 'stopped'
            break
        if error or not slot or not slot.get('ready'):
            controller.progress('error', f'Не удалось дождаться кулдауна чата: {error}',
                                duration_s=10, level='error')
            outcome = 'retry'
            stop_event.wait(10)
            continue
        target.state.begin_turn()
        try:
            outcome, action = generate_auto_turn(
                target.chat_id, target.settings, target.character_id, target.character,
                target.state, decision, stop_event, controller.progress,
                bridge=controller.bridge, get_history_fn=controller.get_history,
                get_info_fn=controller.get_info,
                **dict(target.turn_kwargs, system_event=request['instruction']))
            target.state.complete_turn(decision, outcome, target.settings,
                                       now_fn=controller.now)
        finally:
            target.state.finish_turn()
        if outcome != 'retry':
            break
    if outcome == 'retry':
        outcome = 'failed'
    _report_special(request, outcome)
    return outcome, action, target, decision


def run_special_turn(chat_id, kind, instruction, stop_event=None):
    """Разовый ход без работающего авто-режима: те же генерация и отправка."""
    controller = SingleChatController(chat_id)
    outcome, _, _, _ = _special_turn(
        controller, {'kind': kind, 'instruction': instruction},
        stop_event or threading.Event())
    return outcome


def auto_mode_worker(chat_id: int, stop_event: threading.Event, controller=None):
    """Единый авто-режим для обычного чата и кластера.

    controller выбирает чат на каждом обороте и добавляет свои правила к ходу.
    Без него - BranchController: один чат плюс лички, открытые write_person().
    """
    if controller is None:
        from cluster_chatting import BranchController
        controller = BranchController(
            chat_id, bridge=run_in_telegram_loop, get_history=get_formatted_history,
            get_info=get_chat_info, wait_slot=wait_for_chat_send_slot,
            load_settings=get_chat_settings, now=lambda: time.monotonic())
    logging.info('[%s] Поток запущен.', controller.worker_name)
    try:
        if controller.start(stop_event):
            with app_state.auto_mode_lock:
                info = app_state.auto_mode_workers.get(chat_id, {})
                controller.root_state.memory_anchor = info.get('memory_window_anchor')
                if chat_id in app_state.auto_mode_workers:
                    # force_check, а не только wake_event: событие не потеряется,
                    # даже если проверка чата сбросит его перед ожиданием.
                    info['wake'] = controller.root_state.force_check
            _run_auto_loop(chat_id, controller, stop_event)
    finally:
        with app_state.auto_mode_lock:
            info = app_state.auto_mode_workers.get(chat_id, {})
            info.pop('wake', None)
            leftover = info.pop('special_turns', None) or []
        for request in leftover:
            _report_special(request, 'not_run')
        try:
            controller.close()
        except Exception:
            logging.exception('[%s] Ошибка при завершении авто-режима', controller.worker_name)
        logging.info('[%s] Поток завершает работу.', controller.worker_name)
        with app_state.auto_mode_lock:
            if chat_id in app_state.auto_mode_workers \
                    and app_state.auto_mode_workers[chat_id].get('status') != 'stopping':
                app_state.auto_mode_workers[chat_id]['status'] = 'inactive'
        events.publish('auto_mode', {'status': 'inactive'}, chat_id=chat_id)
        controller.progress('stopped', controller.stopped_message)


def _run_auto_loop(chat_id, controller, stop_event):
    progress = controller.progress
    while not stop_event.is_set():
        try:
            request = _take_special_turn(chat_id)
            if request:
                outcome, action, target, decision = _special_turn(controller, request,
                                                                  stop_event)
                if outcome == 'stopped':
                    break
                if request['kind'] == 'leave':
                    controller.stopped_message = (
                        'Авто-режим выключен после прощания.' if outcome == 'sent' else
                        'Авто-режим выключен: прощальное сообщение отправить не удалось.')
                    break
                if target is not None and controller.after_turn(
                        target, decision, outcome, action, stop_event) is False:
                    break
                continue
            target = controller.select(stop_event)
            if target is False:
                break
            if target is None:
                continue
            decision, error = check_auto_chat(
                target.chat_id, target.settings, target.state, stop_event, progress,
                controller.bridge, controller.get_history, controller.wait_slot,
                allow_timeout=target.allow_timeout, acknowledge=True,
                block_until_due=target.block_until_due,
                forced_trigger=target.forced_trigger, now_fn=controller.now)
            if error == 'stopped':
                break
            if error:
                controller.on_check_error(target, error, stop_event)
                continue
            if not decision:
                controller.after_idle(target, stop_event)
                continue
            target.state.begin_turn()
            try:
                outcome, action = generate_auto_turn(
                    target.chat_id, target.settings, target.character_id, target.character,
                    target.state, decision, stop_event, progress,
                    bridge=controller.bridge, get_history_fn=controller.get_history,
                    get_info_fn=controller.get_info, **target.turn_kwargs)
                target.state.complete_turn(decision, outcome, target.settings,
                                           now_fn=controller.now)
            finally:
                # Держим флаг до mark_sent: входящее в самом конце отправки
                # должно пережить назначение следующего обычного интервала.
                target.state.finish_turn()
            if outcome == 'stopped':
                break
            if target.state is controller.root_state:
                with app_state.auto_mode_lock:
                    if chat_id in app_state.auto_mode_workers:
                        app_state.auto_mode_workers[chat_id]['memory_window_anchor'] = \
                            target.state.memory_anchor
            if controller.after_turn(target, decision, outcome, action, stop_event) is False:
                break
        except Exception as exc:
            logging.exception('[%s] Неперехваченная ошибка: %s', controller.worker_name, exc)
            progress('error', f'Ошибка авто-режима: {exc}. Повтор через 60 секунд.',
                     duration_s=60, level='error')
            stop_event.wait(60)
