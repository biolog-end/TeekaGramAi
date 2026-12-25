import asyncio
import io
import time
import re
import random
import string
import emoji
import os
import json  
import shutil
from telethon import errors, functions
from telethon import events as telethon_events
from telethon import utils as telethon_utils
import events
import image_history
import voice_history
import inline_buttons
import bot_menu
import media_shrink
import slow_mode
import instance_paths
import instance_auth
import instance_manager
import sticker_media
from reply_protocol import extract_reply, normalize_hint, quote_preview, sanitize_outgoing_text
from character_lexicon import apply_character_lexicon
import text_shield
from telethon.tl.functions.account import UpdateStatusRequest
from telethon.tl.types import (
    MessageMediaPhoto, MessageMediaDocument, MessageMediaUnsupported, MessageMediaContact,
    MessageMediaGeo, MessageMediaGame, MessageMediaInvoice, MessageMediaPoll,
    MessageMediaVenue,
    MessageService, DocumentAttributeVideo, DocumentAttributeAudio, DocumentAttributeAnimated,
    InputDocument, SendMessageChooseStickerAction, ReactionEmoji,
    MessageReactions, ReactionCustomEmoji, PeerUser, PeerChannel
)
from datetime import datetime, timedelta
import logging
import base64

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(threadName)s - %(message)s') 
logging.getLogger('telethon').setLevel(logging.WARNING)

client = None
my_id = None
telegram_loop = None

MEDIA_CACHE_DIR = instance_paths.private_path('media_cache')
LEGACY_MEDIA_CACHE_DIR = (str(instance_paths.ROOT.parent / 'media_c')
                          if not instance_paths.IS_MANAGED else None)
MEDIA_DOWNLOAD_CONCURRENCY = 4
MEDIA_LOADING_MESSAGE = "Media is loading in background."
# Аватарки живут отдельно от media-кэша: их не должна выметать плановая очистка.
AVATARS_DIR = "data/avatars"
# Превью стикеров - маленькие jpg, id стикера неизменяем, файл никогда не устаревает.
STICKERS_CACHE_DIR = "data/stickers_c"
STICKER_DB = {}
STICKER_ID_TO_CODENAME = {}
STICKER_KNOWN_IDS = set()
STICKER_QUARANTINED_IDS = set()
_sticker_stamp = None
STICKER_JSON_FILE = 'data/stickers.json'
_image_selection_chats = {}
_media_download_tasks = {}
_recent_media_messages = {}
# (chat_id, message_id) -> канал ли: чужие непрослушанные голосовые и кружки из
# прочитанной истории. Прослушанными они становятся, когда прогрузились.
_listen_pending = {}
_sticker_media_tasks = {}
_sticker_gif_fallback = set()
_media_download_gate = None
_media_download_gate_loop = None


def _get_media_download_gate():
    global _media_download_gate, _media_download_gate_loop
    loop = asyncio.get_running_loop()
    if _media_download_gate_loop is not loop:
        _media_download_gate = asyncio.Semaphore(MEDIA_DOWNLOAD_CONCURRENCY)
        _media_download_gate_loop = loop
    return _media_download_gate

def get_extension_from_mime(mime_type):
    """Возвращает расширение файла на основе MIME-типа."""
    mapping = {
        'image/jpeg': '.jpg',
        'image/png': '.png',
        'image/webp': '.webp',
        'image/gif': '.gif',
        'video/mp4': '.mp4',
        'audio/mpeg': '.mp3',
        'audio/ogg': '.ogg',
        'application/pdf': '.pdf',
    }
    return mapping.get(mime_type)

def cleanup_old_cache_files(directory, max_age_days):
    """
    Проверяет указанную директорию и удаляет все файлы,
    которые не изменялись больше чем max_age_days дней.
    """
    logging.info(f"Запуск очистки старых файлов в директории '{directory}' (старше {max_age_days} дней)...")
    try:
        if not os.path.isdir(directory):
            logging.info(f"Директория для очистки '{directory}' не найдена. Пропуск.")
            return

        now = datetime.now()
        max_age = timedelta(days=max_age_days)
        deleted_count = 0

        for filename in os.listdir(directory):
            file_path = os.path.join(directory, filename)
            
            if os.path.isfile(file_path):
                try:
                    file_mod_time_ts = os.path.getmtime(file_path)
                    file_mod_time = datetime.fromtimestamp(file_mod_time_ts)
                    
                    if now - file_mod_time > max_age:
                        os.remove(file_path)
                        logging.info(f"Удален старый файл из кэша: {filename}")
                        deleted_count += 1
                except Exception as e:
                    logging.error(f"Не удалось обработать или удалить файл {file_path}: {e}")

        logging.info(f"Очистка завершена. Удалено файлов: {deleted_count}.")

    except Exception as e:
        logging.error(f"Критическая ошибка во время очистки кэша: {e}", exc_info=True)

def load_sticker_db():
    """Обновляет глобальный STICKER_DB из файла через sticker_store.

    Рядом собираем индексы для разметки истории: id → codename (только названные),
    все известные id (чтобы не дёргать диск на каждый raw_ стикер) и карантин.
    """
    global STICKER_DB, STICKER_ID_TO_CODENAME, STICKER_KNOWN_IDS, STICKER_QUARANTINED_IDS, _sticker_stamp
    import sticker_store  # локальный импорт - sticker_store сам ни от чего не зависит

    try:
        _sticker_stamp = _sticker_file_stamp()
        STICKER_DB = sticker_store.load()
        STICKER_ID_TO_CODENAME = sticker_store.id_to_codename(STICKER_DB)
        STICKER_KNOWN_IDS = sticker_store.known_ids(STICKER_DB)
        STICKER_QUARANTINED_IDS = sticker_store.quarantined_ids(STICKER_DB)
        logging.info(f"База стикеров: {len(STICKER_DB)} записей, названных id {len(STICKER_ID_TO_CODENAME)}, "
                     f"в карантине {len(STICKER_QUARANTINED_IDS)}.")
    except Exception as e:
        logging.error(f"Не удалось загрузить базу стикеров: {e}", exc_info=True)
        STICKER_DB = {}
        STICKER_ID_TO_CODENAME = {}
        STICKER_KNOWN_IDS = set()
        STICKER_QUARANTINED_IDS = set()


def _sticker_file_stamp():
    import sticker_store
    try:
        info = os.stat(sticker_store.STICKER_JSON_FILE)
        return info.st_mtime_ns, info.st_size
    except FileNotFoundError: return None


def refresh_shared_stickers():
    """Подхватывает изменения общей базы из другого инстанса."""
    if _sticker_file_stamp() != _sticker_stamp:
        load_sticker_db()


load_sticker_db()


def _sticker_history_text(sticker_id, codename='', *, visible=False, own=False):
    """Текст стикера в истории, симметричный команде отправки модели."""
    if codename:
        return f"sticker({codename})"
    text = f"sticker(id={sticker_id})"
    if not visible and not own:
        text += " - не удалось загрузить."
    return text


async def get_sticker_preview(sticker_id, access_hash=None, message=None):
    """Скачивает превью стикера в data/stickers_c/{id}.jpg (или переиспользует).

    Кэш вечный: id стикера в Telegram неизменяем. Возвращает путь или None.
    """
    if not client or not client.is_connected():
        return None
    try:
        sticker_id = int(sticker_id)
    except (TypeError, ValueError):
        return None

    path = os.path.join(STICKERS_CACHE_DIR, f"{sticker_id}.jpg")
    if os.path.exists(path):
        return path

    if access_hash is None:
        # По id мы стикер не найдём - нужен access_hash из базы или из истории.
        import sticker_store
        _, sticker = sticker_store.find_by_id(sticker_id)
        if not sticker:
            return None
        access_hash = sticker.get('access_hash')

    try:
        os.makedirs(STICKERS_CACHE_DIR, exist_ok=True)
        source = message or InputDocument(
            id=sticker_id, access_hash=access_hash, file_reference=b'')
        # Живой Message содержит актуальный file_reference. Он особенно важен для
        # только что найденных WebM/TGS: восстановленный InputDocument часто даёт 404.
        raws = [await client.download_media(source, file=bytes, thumb=-1)]
        if not raws[0]:
            raws.append(await client.download_media(source, file=bytes))

        from PIL import Image
        import io as _io
        for raw in raws:
            if not raw:
                continue
            try:
                with Image.open(_io.BytesIO(raw)) as img:
                    img.thumbnail((256, 256))
                    img.convert('RGB').save(path, 'JPEG', quality=85)
                return path
            except Exception as exc:
                logging.debug(f"Не получилось растеризовать превью стикера {sticker_id}: {exc}")
        # Не пишем WebM/TGS как файл с расширением .jpg: браузер всё равно его не покажет.
        return None
    except Exception as e:
        logging.warning(f"Не удалось скачать превью стикера {sticker_id}: {e}")
        return None


async def get_sticker_gif(sticker_id, access_hash=None, message=None):
    """Скачивает WebM-стикер, конвертирует всю анимацию в GIF и кэширует её."""
    if not client or not client.is_connected():
        return None
    try:
        sticker_id = int(sticker_id)
    except (TypeError, ValueError):
        return None

    path = os.path.join(STICKERS_CACHE_DIR, f"{sticker_id}.gif")
    if os.path.exists(path):
        return path

    if access_hash is None:
        import sticker_store
        _, sticker = sticker_store.find_by_id(sticker_id)
        if not sticker:
            return None
        access_hash = sticker.get('access_hash')

    try:
        source = message or InputDocument(
            id=sticker_id, access_hash=access_hash, file_reference=b'')
        webm_bytes = await client.download_media(source, file=bytes)
        if not webm_bytes:
            return None
        gif_bytes = await asyncio.to_thread(sticker_media.webm_to_gif, webm_bytes)
        if not gif_bytes:
            return None

        os.makedirs(STICKERS_CACHE_DIR, exist_ok=True)
        temporary = os.path.join(
            STICKERS_CACHE_DIR, f".{sticker_id}.{os.getpid()}.{id(asyncio.current_task())}.gif.tmp")
        try:
            with open(temporary, 'wb') as stream:
                stream.write(gif_bytes)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                try:
                    os.remove(temporary)
                except OSError:
                    pass
        return path
    except Exception as exc:
        logging.warning("Не удалось подготовить GIF стикера %s: %s", sticker_id, exc)
        return None


async def _prepare_sticker_model_media(sticker_id, access_hash=None, message=None):
    """Возвращает (путь, MIME) для vision-модели: WebM как GIF, прочее как JPEG."""
    async with _get_media_download_gate():
        document = getattr(message, 'document', None)
        if document is None and getattr(message, 'mime_type', None):
            document = message
        source_mime = getattr(document, 'mime_type', '') or ''
        if source_mime == 'video/webm':
            gif_path = await get_sticker_gif(sticker_id, access_hash, message=message)
            if gif_path:
                return gif_path, 'image/gif'
        preview_path = await get_sticker_preview(sticker_id, access_hash, message=message)
        if preview_path:
            return preview_path, 'image/jpeg'
        return None, None


async def get_sticker_model_media(sticker_id, access_hash=None, message=None,
                                  wait_for_download=True):
    """Повторные запросы используют ту же фоновую подготовку анимированного стикера."""
    document = getattr(message, 'document', None)
    if document is None and getattr(message, 'mime_type', None):
        document = message
    is_webm = getattr(document, 'mime_type', '') == 'video/webm'
    if is_webm:
        gif_path = os.path.join(STICKERS_CACHE_DIR, f'{sticker_id}.gif')
        if os.path.isfile(gif_path):
            return gif_path, 'image/gif'
    preview_path = os.path.join(STICKERS_CACHE_DIR, f'{sticker_id}.jpg')
    if os.path.isfile(preview_path) and (not is_webm or int(sticker_id) in _sticker_gif_fallback):
        return preview_path, 'image/jpeg'
    loop = asyncio.get_running_loop()
    task_key = (id(loop), int(sticker_id))
    task = _sticker_media_tasks.get(task_key)
    if task is None or task.done():
        task = asyncio.create_task(_prepare_sticker_model_media(
            sticker_id, access_hash, message=message))
        _sticker_media_tasks[task_key] = task

        def forget(completed, key=task_key):
            if _sticker_media_tasks.get(key) is completed:
                _sticker_media_tasks.pop(key, None)
            if is_webm:
                try:
                    if completed.result()[1] != 'image/gif':
                        _sticker_gif_fallback.add(int(sticker_id))
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logging.warning('Не удалось подготовить стикер %s: %s', sticker_id, exc)
                    _sticker_gif_fallback.add(int(sticker_id))
            elif not completed.cancelled() and completed.exception():
                logging.warning('Не удалось подготовить стикер %s: %s',
                                sticker_id, completed.exception())
        task.add_done_callback(forget)
    if not wait_for_download:
        return None, None
    return await asyncio.shield(task)

_offline_until = 0.0  # time.monotonic(): до этого момента аккаунт держится «не в сети»


async def go_offline(seconds):
    """Персонаж «вышел из сети» (решение Decision): статус offline на seconds секунд."""
    global _offline_until
    _offline_until = max(_offline_until, time.monotonic() + max(0.0, float(seconds)))
    try:
        await client(UpdateStatusRequest(offline=True))
        logging.info("Статус 'offline' на %.0f с.", seconds)
        return True, None
    except Exception as e:
        logging.warning(f"Не удалось поставить статус 'offline': {e}")
        return False, str(e)


async def update_online_status_periodically(client_instance):
    """Фоновая задача для поддержания статуса 'online' (или 'offline', пока персонаж вышел)."""
    while client_instance and client_instance.is_connected():
        try:
            offline = time.monotonic() < _offline_until
            await client_instance(UpdateStatusRequest(offline=offline))
            logging.info("Статус '%s' обновлен.", 'offline' if offline else 'online')
        except Exception as e:
            logging.warning(f"Не удалось обновить статус 'online': {e}")
        
        await asyncio.sleep(75)

def make_human_like_typos(text: str, *args, **kwargs) -> str:
    """Опечатки во всём тексте, кроме ссылок, почты и @юзернеймов (см. text_shield)."""
    return text_shield.map_unprotected(
        text, lambda part: _typos_in_plain_text(part, *args, **kwargs))


def _typos_in_plain_text(text: str,
                    substitution_chance=0.005,
                    transposition_chance=0.005,
                    skip_chance=0.002,
                    lower_chance=0.01,
                    duplication_chance=0.002) -> str:
    """
    Добавляет в текст человекоподобные опечатки для русского и английского языков,
    cтрого избешая замены букв одного языка на буквы другого.

    Args:
        text: Исходный текст.
        substitution_chance: Вероятность замены буквы на соседнюю по той же ракадке (на символ).
        transposition_chance: Вероятность перестановки двух соседних букв (на символ).
        skip_chance: Вероятность пропуска (удаления) буквы или цифры (на символ).
        duplication_chance: Вероятность двойного нажатия буквы, цифры или знака (на символ).

    Returns:
        Текст с возможными опечатками.
    """

    RU_LOWER = "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
    RU_UPPER = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
    RU_ALPHABET = set(RU_LOWER + RU_UPPER)

    EN_LOWER = string.ascii_lowercase
    EN_UPPER = string.ascii_uppercase
    EN_ALPHABET = set(EN_LOWER + EN_UPPER)

    RU_TYPO_SUBSTITUTIONS = {
        '.': ['ж', 'ю'],
        '\\': ['ъ'],
        'А': ['К', 'М', 'В', 'П'],
        'Б': ['Л', 'Ь', 'Ю'],
        'В': ['У', 'С', 'Ы', 'А'],
        'Г': ['О', 'Н', 'Ш'],
        'Д': ['Щ', 'Ю', 'Л', 'Ж'],
        'Е': ['П', 'К', 'Н'],
        'Ж': ['З', '.', 'Д', 'Э'],
        'З': ['Ж', 'Щ', 'Х'],
        'И': ['П', 'М', 'Т'],
        'Й': ['Ф', 'Ц'],
        'К': ['А', 'У', 'Е'],
        'Л': ['Ш', 'Б', 'О', 'Д'],
        'М': ['А', 'С', 'И'],
        'Н': ['Р', 'Е', 'Г'],
        'О': ['Г', 'Ь', 'Р', 'Л'],
        'П': ['Е', 'И', 'А', 'Р'],
        'Р': ['Н', 'Т', 'П', 'О'],
        'С': ['В', 'Ч', 'М'],
        'Т': ['Р', 'И', 'Ь'],
        'У': ['В', 'Ц', 'К'],
        'Ф': ['Й', 'Я', 'Ы'],
        'Х': ['Э', 'З', 'Ъ'],
        'Ц': ['Ы', 'Й', 'У'],
        'Ч': ['Ы', 'Я', 'С'],
        'Ш': ['Л', 'Г', 'Щ'],
        'Щ': ['Д', 'Ш', 'З'],
        'Ъ': ['Х', '\\'],
        'Ы': ['Ц', 'Ч', 'Ф', 'В'],
        'Ь': ['О', 'Т', 'Б'],
        'Э': ['Х', 'Ж'],
        'Ю': ['Д', 'Б', '.'],
        'Я': ['Ф', 'Ч'],
        'а': ['к', 'м', 'в', 'п'],
        'б': ['л', 'ь', 'ю'],
        'в': ['у', 'с', 'ы', 'а'],
        'г': ['о', 'н', 'ш'],
        'д': ['щ', 'ю', 'л', 'ж'],
        'е': ['п', 'к', 'н'],
        'ж': ['з', '.', 'д', 'э'],
        'з': ['ж', 'щ', 'х'],
        'и': ['п', 'м', 'т'],
        'й': ['ф', 'ц'],
        'к': ['а', 'у', 'е'],
        'л': ['ш', 'б', 'о', 'д'],
        'м': ['а', 'с', 'и'],
        'н': ['р', 'е', 'г'],
        'о': ['г', 'ь', 'р', 'л'],
        'п': ['е', 'и', 'а', 'р'],
        'р': ['н', 'т', 'п', 'о'],
        'с': ['в', 'ч', 'м'],
        'т': ['р', 'и', 'ь'],
        'у': ['в', 'ц', 'к'],
        'ф': ['й', 'я', 'ы'],
        'х': ['э', 'з', 'ъ'],
        'ц': ['ы', 'й', 'у'],
        'ч': ['ы', 'я', 'с'],
        'ш': ['л', 'г', 'щ'],
        'щ': ['д', 'ш', 'з'],
        'ъ': ['х', '\\'],
        'ы': ['ц', 'ч', 'ф', 'в'],
        'ь': ['о', 'т', 'б'],
        'э': ['х', 'ж'],
        'ю': ['д', 'б', '.'],
        'я': ['ф', 'ч']
    }

    EN_TYPO_SUBSTITUTIONS = {
        'A': ['Q', 'Z', 'S'],
        'B': ['G', 'V', 'N'],
        'C': ['D', 'X', 'V'],
        'D': ['E', 'C', 'S', 'F'],
        'E': ['D', 'W', 'R'],
        'F': ['R', 'V', 'D', 'G'],
        'G': ['T', 'B', 'F', 'H'],
        'H': ['Y', 'N', 'G', 'J'],
        'I': ['K', 'U', 'O'],
        'J': ['U', 'M', 'H', 'K'],
        'K': ['I', ',', 'J', 'L'],
        'L': ['O', '.', 'K', ';'],
        'M': ['J', 'N', ','],
        'N': ['H', 'B', 'M'],
        'O': ['L', 'I', 'P'],
        'P': [';', 'O', '['],
        'Q': ['A', 'W'],
        'R': ['F', 'E', 'T'],
        'S': ['W', 'X', 'A', 'D'],
        'T': ['G', 'R', 'Y'],
        'U': ['J', 'Y', 'I'],
        'V': ['F', 'C', 'B'],
        'W': ['S', 'Q', 'E'],
        'X': ['S', 'Z', 'C'],
        'Y': ['H', 'T', 'U'],
        'Z': ['A', 'X'],
        'a': ['q', 'z', 's'],
        'b': ['g', 'v', 'n'],
        'c': ['d', 'x', 'v'],
        'd': ['e', 'c', 's', 'f'],
        'e': ['d', 'w', 'r'],
        'f': ['r', 'v', 'd', 'g'],
        'g': ['t', 'b', 'f', 'h'],
        'h': ['y', 'n', 'g', 'j'],
        'i': ['k', 'u', 'o'],
        'j': ['u', 'm', 'h', 'k'],
        'k': ['i', ',', 'j', 'l'],
        'l': ['o', '.', 'k', ';'],
        'm': ['j', 'n', ','],
        'n': ['h', 'b', 'm'],
        'o': ['l', 'i', 'p'],
        'p': [';', 'o', '['],
        'q': ['a', 'w'],
        'r': ['f', 'e', 't'],
        's': ['w', 'x', 'a', 'd'],
        't': ['g', 'r', 'y'],
        'u': ['j', 'y', 'i'],
        'v': ['f', 'c', 'b'],
        'w': ['s', 'q', 'e'],
        'x': ['s', 'z', 'c'],
        'y': ['h', 't', 'u'],
        'z': ['a', 'x']
    }

    RU_TYPO_TRANSPOSITIONS = [
        "ст", "тс", "ол", "ло", "ть", "ьт", "но", "он", "ер", "ре",
        "ов", "во", "пр", "рп", "на", "ан", "ко", "ок", "то", "от", "ет", "те",
        "СТ", "ТС", "ОЛ", "ЛО", "ТЬ", "ЬТ", "НО", "ОН", "ЕР", "РЕ",
        "ОВ", "ВО", "ПР", "РП", "НА", "АН", "КО", "ОК", "ТО", "ОТ", "ЕТ", "ТЕ"
    ]

    EN_TYPO_TRANSPOSITIONS = [
        "on", "no", "re", "er", "th", "ht", "in", "ni", "at", "ta",
        "en", "ne", "es", "se", "ou", "uo", "is", "si", "of", "fo", "he", "eh",
        "ON", "NO", "RE", "ER", "TH", "HT", "IN", "NI", "AT", "TA",
        "EN", "NE", "ES", "SE", "OU", "UO", "IS", "SI", "OF", "FO", "HE", "EH"
    ]

    ALL_TYPO_TRANSPOSITIONS_SET = set(RU_TYPO_TRANSPOSITIONS + EN_TYPO_TRANSPOSITIONS)


    chars = list(text)
    new_chars = []
    i = 0
    is_after_punctuation = True
    while i < len(chars):
        char = chars[i]
        processed = False
        
        if is_after_punctuation and char.isupper():
            if random.random() < lower_chance:
                char = char.lower()

        if char in '.?!':
            is_after_punctuation = True
        
        elif char not in ' \t\n\r':
            is_after_punctuation = False

        if duplication_chance > 0 and (char.isalnum() or char in string.punctuation) and \
                random.random() < duplication_chance:
            new_chars.extend((char, char))
            i += 1
            continue
        
        if i + 1 < len(chars):
            next_char = chars[i+1]
            current_pair = char + next_char
            
            is_letter_pair = char.isalpha() and next_char.isalpha()
            same_language = (char in RU_ALPHABET and next_char in RU_ALPHABET) or \
                            (char in EN_ALPHABET and next_char in EN_ALPHABET)

          
            should_check_transposition = (current_pair in ALL_TYPO_TRANSPOSITIONS_SET) or \
                                         (is_letter_pair and same_language) or \
                                         (char.isdigit() and next_char.isdigit()) 

            if should_check_transposition and random.random() < transposition_chance:
                new_chars.append(next_char)
                new_chars.append(char)
                i += 2 
                processed = True

        if not processed:

            if char.isalnum() and random.random() < skip_chance:
                i += 1
                processed = True 

            
            elif random.random() < substitution_chance:
                substituted = False
                
                if char in RU_ALPHABET and char in RU_TYPO_SUBSTITUTIONS:
                    possible_typos = RU_TYPO_SUBSTITUTIONS[char]
                    if possible_typos: 
                        typo_char = random.choice(possible_typos)
                        new_chars.append(typo_char)
                        substituted = True
                
                elif char in EN_ALPHABET and char in EN_TYPO_SUBSTITUTIONS:
                     possible_typos = EN_TYPO_SUBSTITUTIONS[char]
                     if possible_typos:
                        typo_char = random.choice(possible_typos)
                        new_chars.append(typo_char)
                        substituted = True
             
                elif (not char.isalnum()) and char in RU_TYPO_SUBSTITUTIONS:
                    possible_typos = RU_TYPO_SUBSTITUTIONS[char]
                    if possible_typos:
                        typo_char = random.choice(possible_typos)
                        new_chars.append(typo_char)
                        substituted = True
                 
                elif (not char.isalnum()) and char in EN_TYPO_SUBSTITUTIONS:
                    possible_typos = EN_TYPO_SUBSTITUTIONS[char]
                    if possible_typos:
                        typo_char = random.choice(possible_typos)
                        new_chars.append(typo_char)
                        substituted = True

                
                if substituted:
                    i += 1
                    processed = True

        
        if not processed:
            new_chars.append(char)
            i += 1

    return "".join(new_chars)

EMOJI_PATTERN = re.compile(
    "({})".format(
        "|".join(re.escape(e) for e in sorted(emoji.EMOJI_DATA.keys(), key=len, reverse=True))
    )
)

def simulate_word_loss(text: str, chance: float, max_words: int) -> tuple[str, str]:
    """
    Симулирует "потерю" случайных слов в тексте.

    Args:
        text: Исходный текст.
        chance: Вероятность того, что потеря слов произойдет (0.0 до 1.0).
        max_words: Максимальное количество слов для удаления.

    Returns:
        Кортеж из (текст с возможными потерями, исходный полный текст).
    """
    if max_words <= 0 or chance <= 0:
        return text, text
    if random.random() < chance:
        words = text.split()
        # Ссылки, почта и @юзернеймы не теряются: их вставляют целиком.
        candidates = [index for index, word in enumerate(words)
                      if not text_shield.is_protected_word(word)]
        limit = min(max_words, len(words) // 3, len(candidates))
        if len(words) > 4 and limit > 0:
            num_to_remove = random.randint(1, limit)

            lost_indices = sorted(random.sample(candidates, num_to_remove), reverse=True)

            for index in lost_indices:
                words.pop(index)

            modified_text = " ".join(words)
            return modified_text, text

    return text, text


def final_fine_tune_sms(comment: str,                     
                    substitution_chance=0.005,
                    transposition_chance=0.005,
                    skip_chance=0.002,
                    lower_chance=0.01,
                    word_loss_chance=0.0,
                    max_lost_words=0,
                    duplication_chance=0.002
                    ) -> tuple[str, str]:
    if not comment:
        return "", ""

    cleaned_comment = comment.replace('&quot;', '"')

    cleaned_comment = cleaned_comment.replace('—', '-')

    nickname_tag_pattern = r"<\s*ник\s*:.*?>"
    cleaned_comment = re.sub(nickname_tag_pattern, '', cleaned_comment, flags=re.IGNORECASE)

    timestamp_pattern = r'^\[\d{4}-\d{2}-\d{2}\s\d{2}:\d{2}:\d{2}\]\s*'
    cleaned_comment = re.sub(timestamp_pattern, '', cleaned_comment, flags=re.MULTILINE)

    spurious_id_pattern = r'\s*\(\s*(U?ID)\s*:\s*\d+\s*\)\s*'
    cleaned_comment = re.sub(spurious_id_pattern, ' ', cleaned_comment, flags=re.IGNORECASE)

    cleaned_comment = re.sub(r'(.)\1{45,}', lambda m: m.group(1) * 25, cleaned_comment)

    cleaned_comment = re.sub(
        f'{EMOJI_PATTERN.pattern}\\1{{5,}}', 
        lambda m: m.group(1) * 5, 
        cleaned_comment
    )

    def truncate_emoji_sequence(match):
        long_sequence = match.group(0)
        emojis_in_sequence = EMOJI_PATTERN.findall(long_sequence)
        return ''.join(emojis_in_sequence[:14])

    cleaned_comment = re.sub(
        f'(?:{EMOJI_PATTERN.pattern}){{15,}}', 
        truncate_emoji_sequence, 
        cleaned_comment
    )
    
    
    n = len(cleaned_comment)
    last_significant_char_index = -1

    for i in range(n - 1, -1, -1):
        char = cleaned_comment[i]
        if not char.isspace() and not emoji.is_emoji(char):
            last_significant_char_index = i
            break 

    if last_significant_char_index != -1 and cleaned_comment[last_significant_char_index] == '.':
        if last_significant_char_index == 0 or cleaned_comment[last_significant_char_index - 1] != '.':
            cleaned_comment = cleaned_comment[:last_significant_char_index] + cleaned_comment[last_significant_char_index + 1:]

    text_with_typos = make_human_like_typos(cleaned_comment, substitution_chance, transposition_chance,
                                          skip_chance, lower_chance, duplication_chance=duplication_chance)
    
    modified_text, original_text_with_typos = simulate_word_loss(text_with_typos, word_loss_chance, max_lost_words)

    return modified_text, original_text_with_typos


def humanize_outgoing_text(text, settings=None):
    """Один путь для текста и подписей; обязательная замена тире сохраняется при сбое."""
    import math

    settings = dict(settings or {})
    try:
        rules = settings.get('lexicon_rules', [])
        baseline = text_shield.map_unprotected(
            text, lambda part: apply_character_lexicon(part, rules)).replace('—', '-')
    except (ValueError, TypeError):
        logging.exception('Некорректный лексикон персонажа; отправка продолжается без замен.')
        baseline = text.replace('—', '-')
    defaults = {'substitution_chance': .005, 'transposition_chance': .005,
                'skip_chance': .002, 'duplication_chance': .002,
                'lower_chance': .05, 'word_loss_chance': 0.0}
    arguments = {}
    for name, default in defaults.items():
        try:
            value = float(settings.get(name, default))
            arguments[name] = min(1.0, max(0.0, value)) if math.isfinite(value) else default
        except (TypeError, ValueError):
            arguments[name] = default
    try:
        arguments['max_lost_words'] = max(0, int(settings.get('max_lost_words', 1)))
    except (TypeError, ValueError):
        arguments['max_lost_words'] = 1
    try:
        initial, full = final_fine_tune_sms(baseline, **arguments)
        if not initial.strip() and full.strip():
            initial = full
        return initial.replace('—', '-'), full.replace('—', '-')
    except Exception:
        logging.exception('Ошибка очеловечивания исходящего сообщения; замена тире сохранена.')
        return baseline, baseline

async def connect_telegram(api_id, api_hash, session_name='telegram_session'):
    """Подключается к Telegram (выполняется в цикле telegram_loop)."""
    global client, my_id
    if client and client.is_connected() and await client.is_user_authorized():
        logging.info("Уже подключены к Telegram.")
        if my_id is None:
            try:
                me = await client.get_me()
                if me: my_id = me.id
            except Exception as e:
                 logging.error(f"Не удалось получить ID пользователя при проверке: {e}")
        return client

    logging.info("Подключение к Telegram в выделенном цикле...")
    client = slow_mode.SlowModeClient(session_name, api_id, api_hash,
                            loop=telegram_loop, 
                            system_version="4.16.30-vxCUSTOM")

    try:
        await client.connect()
        if not await client.is_user_authorized():
            if instance_paths.IS_MANAGED:
                await instance_auth.login(client)
            else:
                logging.info("Требуется авторизация (в консоли, где запущен поток)...")
                async def console_input(stage, message):
                    logging.info(message)
                    prompt = {'phone': 'Введите ваш номер телефона (+...): ',
                              'code': 'Введите код из Telegram: ',
                              'password': 'Введите пароль 2FA: '}[stage]
                    return input(prompt)
                await instance_auth.login(client, request_input=console_input)
            logging.info("Авторизация прошла успешно.")
        else:
            logging.info("Авторизация уже пройдена.")

        me = await client.get_me()
        if me:
            instance_manager.claim_identity(me.id)
            my_id = me.id
            instance_auth.set_state('ready', 'Telegram-аккаунт подключён.')
            logging.info(f"Подключены как {me.first_name} (ID: {my_id}).")
        else:
             logging.error("Не удалось получить информацию о себе после подключения.")
             await client.disconnect()
             return None
        return client
    except asyncio.CancelledError:
        if client and client.is_connected(): await client.disconnect()
        instance_auth.set_state('stopped', 'Инстанс остановлен.')
        return None
    except errors.PhoneNumberInvalidError:
        logging.error("Неверный формат номера телефона.")
        instance_auth.set_state('error', 'Неверный формат номера телефона.')
        return None
    except errors.FloodWaitError as e:
         logging.error(f"Слишком много запросов при подключении. Подождите {e.seconds} секунд.")
         instance_auth.set_state('error', f'Telegram просит подождать {e.seconds} секунд перед входом. Затем перезапустите инстанс.')
         return None
    except Exception as e:
        logging.error(f"Ошибка подключения к Telegram: {e}")
        instance_auth.set_state('error', f'Ошибка подключения к Telegram: {e}')
        if client and client.is_connected():
             await client.disconnect()
        return None

_WEEKDAYS_RU = ('пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс')

_PREVIEW_LABELS = {
    'photo': '[Фото]', 'sticker': '[Стикер]', 'video': '[Видео]', 'video_note': '[Кружок]',
    'voice': '[Голосовое]', 'audio': '[Аудио]', 'file': '[Файл]', 'poll': '[Опрос]',
    'contact': '[Контакт]', 'location': '[Геопозиция]',
}


def _dialog_date_label(aware_dt):
    """Короткая метка даты как в списке чатов Telegram: время, день недели или дата."""
    if not aware_dt:
        return ''
    local = aware_dt.astimezone().replace(tzinfo=None)
    now = datetime.now()
    if local.date() == now.date():
        return local.strftime('%H:%M')
    if (now.date() - local.date()).days < 7:
        return _WEEKDAYS_RU[local.weekday()]
    return local.strftime('%d.%m.%y')


def _dialog_preview(message):
    """Одна строка превью последнего сообщения."""
    if not message:
        return ''
    text = (getattr(message, 'message', '') or '').strip()
    if text:
        return text.replace('\n', ' ')[:80]
    media = _describe_media_for_export(message)
    if not media:
        return ''
    return _PREVIEW_LABELS.get(media.get('kind'), '[Медиа]')


async def get_chats(limit=None):
    """Список диалогов (личные и группы, без каналов) для страницы выбора чата.

    limit=None - все диалоги аккаунта. Для каждого - данные для строки списка:
    имя, превью последнего сообщения, короткая дата, непрочитанные и photo_id
    (меняется только при смене аватарки, по нему версионируется кэш).
    """
    if not client or not client.is_connected() or not await client.is_user_authorized():
        logging.warning("get_chats: Клиент Telegram не подключен или не авторизован.")
        return [], "Telegram client not connected or authorized."
    chats = []
    error = None
    try:
        dialogs = await client.get_dialogs(limit=limit)
        for dialog in dialogs:
            entity = dialog.entity
            if hasattr(entity, 'broadcast') and entity.broadcast:
                continue
            if not (dialog.is_user or dialog.is_group):
                continue
            chats.append({
                'id': dialog.id,
                'name': dialog.name or f"Chat ID: {dialog.id}",
                'is_group': bool(dialog.is_group),
                'photo_id': getattr(getattr(entity, 'photo', None), 'photo_id', None),
                'preview': _dialog_preview(dialog.message),
                'date_label': _dialog_date_label(dialog.date),
                'unread': int(getattr(dialog, 'unread_count', 0) or 0),
            })

        logging.info(f"Получено {len(chats)} чатов (личные и группы).")
    except errors.AuthKeyError:
        logging.error("Ошибка ключа авторизации при получении чатов. Возможно, сессия повреждена.")
        error = "Authorization key error. Please try restarting the application or deleting the session file."
    except Exception as e:
        logging.error(f"Ошибка получения списка чатов: {e}")
        error = f"Error getting chat list: {e}"
    return chats, error


async def get_chat_info(chat_id):
    """Получает информацию о конкретном чате по ID."""
    if not client or not client.is_connected() or not await client.is_user_authorized():
        logging.warning(f"get_chat_info({chat_id}): Клиент Telegram не подключен или не авторизован.")
        return None, "Telegram client not connected or authorized."
    chat_info = None
    error = None
    try:
        entity = await client.get_entity(chat_id)
        name = getattr(entity, 'title', None) 
        if not name: 
            name = getattr(entity, 'first_name', '')
            last_name = getattr(entity, 'last_name', '')
            if last_name:
                name = f"{name} {last_name}".strip()
        if not name: 
            name = f"ID: {entity.id}"

        chat_info = {
            'id': entity.id,
            'name': name,
            'photo_id': getattr(getattr(entity, 'photo', None), 'photo_id', None),
        }
    except ValueError:
         logging.error(f"Не удалось найти чат с ID: {chat_id}")
         error = f"Could not find chat with ID: {chat_id}"
    except errors.AuthKeyError:
        logging.error(f"Ошибка ключа авторизации при получении информации о чате {chat_id}.")
        error = "Authorization key error. Please try restarting the application or deleting the session file."
    except Exception as e:
        logging.error(f"Ошибка получения информации о чате {chat_id}: {e}")
        error = f"Error getting chat info for {chat_id}: {e}"
    return chat_info, error


async def send_plain_message(target, text):
    """Отправить текст как есть (без команд и «очеловечивания») по ID или @username. (chat_info, error)."""
    if not client or not client.is_connected() or not await client.is_user_authorized():
        return None, "Telegram client not connected or authorized."
    try:
        # Сущность, а не entity.id: у групп ID в диалогах с префиксом -100, у сущности - без.
        entity = await client.get_entity(target)
        await client.send_message(entity, text)
    except Exception as e:
        logging.error(f"send_plain_message({target}): {e}")
        return None, f"Не удалось отправить: {e}"
    return {'id': entity.id, 'name': telethon_utils.get_display_name(entity)}, None


async def get_avatar(chat_id, photo_id):
    """Путь к аватарке чата, скачивая её при первом обращении.

    Файл называется {chat_id}_{photo_id}.jpg: photo_id меняется только вместе с
    аватаркой, поэтому «перекачать» = «файла с таким именем ещё нет». Старые
    версии для того же чата удаляются.
    Возвращает (path | None, error | None); отсутствие фото - не ошибка.
    """
    if not photo_id:
        return None, None
    if not client or not client.is_connected():
        return None, "Telegram client is not connected."

    path = os.path.join(AVATARS_DIR, f"{chat_id}_{photo_id}.jpg")
    if os.path.exists(path):
        return path, None

    try:
        os.makedirs(AVATARS_DIR, exist_ok=True)
        prefix = f"{chat_id}_"
        for name in os.listdir(AVATARS_DIR):
            if name.startswith(prefix) and name.endswith('.jpg'):
                try:
                    os.remove(os.path.join(AVATARS_DIR, name))
                except OSError:
                    pass
        result = await client.download_profile_photo(chat_id, file=path, download_big=False)
        if not result:
            return None, None
        return path, None
    except Exception as e:
        logging.warning(f"Не удалось скачать аватарку чата {chat_id}: {e}")
        return None, f"Avatar download failed: {e}"

def _media_descriptor(message):
    """Возвращает (тип части, MIME, расширение) для поддерживаемого медиа."""
    if isinstance(message.media, MessageMediaPhoto):
        return 'image', 'image/jpeg', '.jpg'
    if not isinstance(message.media, MessageMediaDocument):
        return None
    mime_type = getattr(message.media.document, 'mime_type', '') or ''
    file_ext = get_extension_from_mime(mime_type)
    if file_ext == '.mp4':
        media_type = 'video'
    elif file_ext in ('.jpg', '.png', '.webp', '.gif'):
        media_type = 'image'
    elif file_ext in ('.mp3', '.ogg'):
        media_type = 'audio'
    elif file_ext == '.pdf':
        media_type = 'file'
    else:
        return None
    return media_type, mime_type, file_ext


def _write_media_cache(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        with open(temporary, 'wb') as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            try:
                os.remove(temporary)
            except OSError:
                pass


def _read_media_cache(cache_path, legacy_path=None):
    for candidate in (cache_path, legacy_path):
        if not candidate or not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, 'rb') as stream:
                data = stream.read()
            if data and candidate != cache_path:
                _write_media_cache(cache_path, data)
            return data, candidate
        except OSError as exc:
            logging.warning("Не удалось прочитать медиа-кэш %s: %s", candidate, exc)
    return None, None


async def _download_media_to_cache(message, cache_path, legacy_path=None):
    async with _get_media_download_gate():
        # Пока задача ждала свободное место, другой запрос мог заполнить кэш.
        cached, source_path = await asyncio.to_thread(
            _read_media_cache, cache_path, legacy_path)
        if cached:
            logging.info("Медиа найдено в кэше: %s", source_path)
            return cached, None

        logging.info("Медиа не найдено в кэше. Фоновая загрузка из Telegram: message_id=%s",
                     message.id)
        try:
            media_bytes = await message.download_media(file=bytes)
        except Exception as exc:
            logging.warning("Telegram не отдал медиа message_id=%s: %s", message.id, exc)
            return None, f"Failed to download media from Telegram: {exc}"

        if not media_bytes:
            return None, "Failed to download media from Telegram."
        try:
            await asyncio.to_thread(_write_media_cache, cache_path, media_bytes)
            logging.info("Медиа сохранено в кэш: %s", cache_path)
        except OSError as exc:
            logging.error("Не удалось сохранить медиа в кэш %s: %s", cache_path, exc)
        return media_bytes, None


def _remember_unlistened(chat_id, messages):
    for message in messages:
        if (message and not getattr(message, 'out', False) and getattr(message, 'media_unread', False)
                and (getattr(message, 'voice', None) or getattr(message, 'video_note', None))):
            _listen_pending[(chat_id, message.id)] = isinstance(getattr(message, 'peer_id', None), PeerChannel)
    while len(_listen_pending) > 500:
        _listen_pending.pop(next(iter(_listen_pending)))


def _mark_listened(chat_id, message_id):
    is_channel = _listen_pending.pop((chat_id, message_id), None)
    if is_channel is not None:
        asyncio.create_task(_send_listened(chat_id, message_id, is_channel))


async def _send_listened(chat_id, message_id, is_channel):
    try:
        if is_channel:
            await client(functions.channels.ReadMessageContentsRequest(channel=chat_id, id=[message_id]))
        else:
            await client(functions.messages.ReadMessageContentsRequest(id=[message_id]))
        logging.info("Голосовое/кружок %s в чате %s отмечено прослушанным.", message_id, chat_id)
    except Exception as exc:
        logging.warning("Не удалось отметить %s в чате %s прослушанным: %s", message_id, chat_id, exc)


async def get_media_for_message(chat_id, message_id, message=None, wait_for_download=True):
    """Возвращает медиа одного сообщения и дедуплицирует параллельные загрузки."""
    if not client or not client.is_connected():
        return None, "Telegram client is not connected."

    try:
        msg = message or _recent_media_messages.get((chat_id, message_id))
        if msg is None:
            msg = await client.get_messages(chat_id, ids=message_id)
        if not msg or not msg.media:
            return None, "Message not found or has no media."
        descriptor = _media_descriptor(msg)
        if not descriptor:
            return None, "Unsupported media type for download."
        media_type, mime_type, file_ext = descriptor
        cache_filename = f"{chat_id}_{msg.id}{file_ext}"
        cache_filepath = os.path.join(MEDIA_CACHE_DIR, cache_filename)
        legacy_path = (os.path.join(LEGACY_MEDIA_CACHE_DIR, cache_filename)
                       if LEGACY_MEDIA_CACHE_DIR else None)

        media_bytes, _ = await asyncio.to_thread(
            _read_media_cache, cache_filepath, legacy_path)

        error = None
        if not media_bytes:
            loop = asyncio.get_running_loop()
            task_key = (id(loop), os.path.normcase(os.path.abspath(cache_filepath)))
            task = _media_download_tasks.get(task_key)
            if task is None or task.done():
                task = asyncio.create_task(
                    _download_media_to_cache(msg, cache_filepath, legacy_path))
                _media_download_tasks[task_key] = task

                def forget(completed, key=task_key, loaded_id=msg.id):
                    if _media_download_tasks.get(key) is completed:
                        _media_download_tasks.pop(key, None)
                    if not completed.cancelled() and completed.exception():
                        logging.warning('Фоновая загрузка медиа завершилась ошибкой: %s',
                                        completed.exception())
                    elif not completed.cancelled() and completed.result()[0]:
                        _mark_listened(chat_id, loaded_id)
                task.add_done_callback(forget)

            if not wait_for_download:
                return None, MEDIA_LOADING_MESSAGE
            media_bytes, error = await asyncio.shield(task)
        if not media_bytes:
            return None, error or "Failed to download media from Telegram."
        _mark_listened(chat_id, msg.id)
        part_key = f"{media_type}_base64"
        base64_data = base64.b64encode(media_bytes).decode('utf-8')
        return [{"mime_type": mime_type, part_key: base64_data}], None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.error("Ошибка при получении медиа для сообщения %s в чате %s: %s",
                      message_id, chat_id, exc, exc_info=True)
        return None, f"An unexpected error occurred: {exc}"

# Окно истории с гистерезисом. Prefix-кэш провайдеров живёт, пока начало промпта не
# меняется, а окно «последние N» сдвигается на каждом сообщении. Держим якорь - самое
# старое сообщение окна - и переносим его, только когда окно переросло N на slack.
_history_window_anchor = {}   # chat_id -> id самого старого сообщения текущего окна
HISTORY_WINDOW_MIN = 10       # коротким проверкам (limit=2 в авто-режиме) якорь не нужен


def _window_slack(limit):
    return max(10, int(limit) // 3)


def _stable_window(chat_id, messages, limit):
    """messages - от новых к старым, длиной до limit + slack. Возвращает срез окна."""
    limit = int(limit)
    if limit < HISTORY_WINDOW_MIN or len(messages) <= limit:
        return messages
    anchor = _history_window_anchor.get(chat_id)
    if anchor is not None and messages[-1].id <= anchor:
        kept = [m for m in messages if m.id >= anchor]
        if len(kept) >= limit:
            return kept
    kept = list(messages[:limit])
    _history_window_anchor[chat_id] = kept[-1].id
    return kept


def _format_phone_call_entry(msg, my_id):
    """Для `MessageActionPhoneCall` достаём транскрипт (если звонок был наш) и
    отдаём обычную text-only запись истории. Нормальные сервисные сообщения
    (join/add/pin/…) всё так же пропускаются."""
    action = getattr(msg, 'action', None)
    if type(action).__name__ != 'MessageActionPhoneCall':
        return None
    try:
        import calls
    except Exception:
        calls = None
    duration = getattr(action, 'duration', 0) or 0
    reason = type(getattr(action, 'reason', None)).__name__ if getattr(action, 'reason', None) else ''
    direction = 'outgoing' if msg.out else 'incoming'
    role = 'model' if msg.sender_id == my_id else 'user'
    time_str = msg.date.strftime('%Y-%m-%d %H:%M:%S')
    minutes, seconds = divmod(int(duration), 60)
    dur_text = f'{minutes}:{seconds:02d}' if minutes else f'{seconds} с'
    if duration <= 0:
        dur_text = 'не состоялся'
    dir_text = 'исходящий' if direction == 'outgoing' else 'входящий'
    header = f'[{time_str}]\n📞 Телефонный звонок ({dir_text}, {dur_text})'
    transcript_text = ''
    if calls is not None:
        try:
            # Telegram call_id (long) != наш локальный call_id (ms-timestamp),
            # поэтому load_call_artifact умеет искать и по chat_id + близости
            # по времени - если прямого совпадения нет.
            payload = calls.load_call_artifact(
                getattr(action, 'call_id', 0),
                chat_id=getattr(msg, 'chat_id', None) or getattr(msg, 'peer_id', None),
                msg_date=msg.date,
            )
            if payload and payload.get('transcript'):
                rows = []
                for row in payload['transcript']:
                    speaker = 'бот' if row.get('role') == 'assistant' else 'собеседник'
                    text = (row.get('text') or '').strip()
                    if text:
                        rows.append(f'  {speaker}: {text}')
                if rows:
                    transcript_text = '\nРазговор:\n' + '\n'.join(rows)
        except Exception:
            logging.debug('[calls] не удалось подгрузить транскрипт', exc_info=True)
    reason_text = ''
    if reason and 'Missed' in reason:
        reason_text = ' - пропущенный'
    elif reason and 'Busy' in reason:
        reason_text = ' - занято'
    body = f'{header}{reason_text}{transcript_text}'
    return {
        'role': role,
        'parts': [{'text': body}],
        'is_media': False,
        '_original_msg': msg,
        '_sender_id': msg.sender_id,
        '_msg_id': msg.id,
        'outside_context': False,
        '_reactions_to_prepend': [],
    }


def _history_should_download_media(message, settings):
    """Нужно ли передавать это медиа модели с учётом настроек чата."""
    if not message or not getattr(message, 'media', None) or getattr(message, 'sticker', None):
        return False
    descriptor = _media_descriptor(message)
    if not descriptor or settings.get('ignore_all_media'):
        return False
    media_type, mime_type, _ = descriptor
    if media_type == 'image':
        return bool(settings.get('can_see_photos', True))
    if media_type == 'video':
        return bool(settings.get('can_see_videos', True))
    if media_type == 'audio':
        return bool(settings.get('can_see_audio', True))
    if media_type == 'file' and mime_type == 'application/pdf':
        return bool(settings.get('can_see_files_pdf', True))
    return False


async def _sender_label(message, character_name=''):
    if message.sender_id == my_id and character_name:
        return character_name + '(ты)'
    sender = getattr(message, 'sender', None)
    if sender is None and hasattr(message, 'get_sender'):
        try: sender = await message.get_sender()
        except Exception: pass
    name = ' '.join(filter(None, (getattr(sender, 'first_name', ''), getattr(sender, 'last_name', ''))))
    return name or getattr(sender, 'title', '') or getattr(sender, 'username', '') or str(message.sender_id)


async def _resolve_reply_target(chat_id, target, settings=None, skip_id=False):
    """ID в этом чате → начало цитаты → имя автора. Поиск не отмечает сообщения прочитанными."""
    if not target: return None
    original_id = target.get('id')
    if original_id and not skip_id:
        original = await client.get_messages(chat_id, ids=original_id)
        if original and getattr(original, 'chat_id', chat_id) == chat_id:
            return original_id
    quote = normalize_hint(target.get('quote')).rstrip('.… ')
    name = normalize_hint(target.get('name'))
    if not quote and not name: return None
    settings = settings or {}
    import character_utils
    character = character_utils.get_character(settings.get('active_character_id')) or {}
    character_name = normalize_hint(character.get('name', ''))
    own = bool(re.search(r'\(\s*ты\s*\)', name))
    name = re.sub(r'\(\s*ты\s*\)', '', name).strip()
    if name and name == character_name: own = True
    recent = await client.get_messages(chat_id, limit=max(100, min(300, int(settings.get('num_messages_to_fetch', 65)))))
    candidates = [m for m in recent if m and getattr(m, 'chat_id', chat_id) == chat_id
                  and (not skip_id or m.id != original_id)]
    async def matches_name(message):
        if own: return message.sender_id == my_id
        label = normalize_hint(await _sender_label(message))
        sender = getattr(message, 'sender', None)
        return (label == name or normalize_hint(getattr(sender, 'first_name', '')) == name
                or normalize_hint(getattr(sender, 'username', '')).lstrip('@') == name.lstrip('@'))
    quoted = [m for m in candidates if len(quote) >= 3 and normalize_hint(getattr(m, 'message', '')).startswith(quote)]
    if len(quote) >= 3 and not quoted:
        found = await client.get_messages(chat_id, search=quote, limit=25)
        quoted = [m for m in found if m and getattr(m, 'chat_id', chat_id) == chat_id
                  and (not skip_id or m.id != original_id)
                  and normalize_hint(getattr(m, 'message', '')).startswith(quote)]
    if quoted:
        if name or own:
            for message in quoted:
                if await matches_name(message): return message.id
        return quoted[0].id
    if name or own:
        for message in candidates:
            if await matches_name(message): return message.id
    return None


async def get_formatted_history(chat_id, limit=60, group_threshold_minutes=4.5, settings=None, download_media=True,
                                acknowledge=True):
    """
    Получает историю сообщений, форматирует ее по особому, чтобы нейросеть
    могла лучше понимать команды и общение, и объединяет последовательные сообщения.
    """
    global my_id
    if not client or not client.is_connected() or not await client.is_user_authorized():
        return [], "Telegram client not connected or authorized."

    final_formatted_messages = []
    error_message = None

    if my_id is None:
        try:
            me = await client.get_me()
            if me: my_id = me.id
            else: return [], "Error: Could not determine user ID."
        except Exception as e:
            return [], f"Error getting user ID: {e}"

    if settings is None:
        settings = {}

    replace_placeholder_with_empty = settings.get('ignore_all_media', False)
    refresh_shared_stickers()
    loading_error_suffix = " - не удалось загрузить."
    group_delta = timedelta(minutes=group_threshold_minutes)
    split_separator = "\n{split}\n"
    is_group_chat = chat_id < 0

    try:
        logging.info(f"Запрос истории для чата {chat_id}, лимит {limit}, режим загрузки: {download_media}")
        fetch_limit = limit + _window_slack(limit) if int(limit) >= HISTORY_WINDOW_MIN else limit
        messages = await client.get_messages(chat_id, limit=fetch_limit)
        messages = _stable_window(chat_id, messages, limit)
        for media_message in messages:
            if media_message and getattr(media_message, 'media', None) and not getattr(media_message, 'sticker', None):
                key = (chat_id, media_message.id)
                _recent_media_messages.pop(key, None)
                _recent_media_messages[key] = media_message
        while len(_recent_media_messages) > 500:
            _recent_media_messages.pop(next(iter(_recent_media_messages)))
        logging.info(f"Получено {len(messages)} сообщений (окно {limit}+{fetch_limit - limit}).")

        if not messages:
            return [], None

        await bot_menu.refresh(client, chat_id, messages, my_id)

        try:
            if acknowledge and not _image_selection_chats.get(chat_id):
                await client.send_read_acknowledge(chat_id, max_id=messages[0].id)
                _remember_unlistened(chat_id, messages)
        except Exception as read_err:
            logging.warning(f"Не удалось отметить сообщения как прочитанные: {read_err}")


        all_reactions_on_messages = {}
        for msg in messages:
            if msg and isinstance(msg.reactions, MessageReactions) and msg.reactions.recent_reactions:
                reactions_list = []
                for recent_reaction in msg.reactions.recent_reactions:
                    reactor_id = None
                    peer = recent_reaction.peer_id
                    if isinstance(peer, PeerUser):
                        reactor_id = peer.user_id
                    elif isinstance(peer, PeerChannel):
                        reactor_id = peer.channel_id
                    
                    if reactor_id and hasattr(recent_reaction, 'reaction'):
                        emoji = ''
                        if isinstance(recent_reaction.reaction, ReactionEmoji):
                            emoji = recent_reaction.reaction.emoticon
                        if emoji:
                            reactions_list.append({'reactor_id': reactor_id, 'emoji': emoji})
                if reactions_list:
                    all_reactions_on_messages[msg.id] = reactions_list

        raw_intermediate_list = []
        messages.reverse()
        image_links = image_history.for_chat(chat_id, float(settings.get('image_history_ttl_hours', 168)))
        voice_links = voice_history.for_chat(chat_id)
        button_presses = inline_buttons.presses_for_chat(chat_id)
        keyboard_presses = bot_menu.presses_for_chat(chat_id) if chat_id > 0 else {}
        reply_sources = {m.id: m for m in messages if m}
        show_quote = settings.get('reply_include_quote', False)
        show_name = settings.get('reply_include_name', False)
        load_reply_context = settings.get('reply_load_outside_context', False)
        reply_context_depth = max(1, min(3, int(settings.get('reply_context_depth', 3) or 3)))
        loaded_reply_ids = set()
        character_name = ''
        if show_name:
            import character_utils
            character_name = (character_utils.get_character(settings.get('active_character_id')) or {}).get('name', '')
        if show_quote or show_name or load_reply_context:
            frontier = messages
            for _ in range(reply_context_depth if load_reply_context else 1):
                missing = {m.reply_to_msg_id for m in frontier if m and m.reply_to_msg_id
                           and m.reply_to_msg_id not in reply_sources}
                if not missing:
                    break
                try:
                    # Не более трёх звеньев цепочки; каждый уровень читается одной пачкой.
                    originals = await client.get_messages(chat_id, ids=sorted(missing))
                    originals_by_id = {m.id: m for m in originals if m and m.id in missing
                                       and getattr(m, 'sender_id', None) and not isinstance(m, MessageService)}
                    reply_sources.update(originals_by_id)
                    if load_reply_context:
                        loaded_reply_ids.update(originals_by_id)
                        messages.extend(originals_by_id.values())
                        frontier = list(originals_by_id.values())
                    else:
                        break
                except Exception as err:
                    logging.warning(f'Не удалось подгрузить исходные сообщения ответов в чате {chat_id}: {err}')
                    break
            if loaded_reply_ids:
                messages.sort(key=lambda m: (m.date, m.id))

        media_results = {}
        if download_media:
            async def preload_media(message):
                result = await get_media_for_message(
                    chat_id, message.id, message=message, wait_for_download=False)
                if result and result[0]:
                    # Сжатие (FFmpeg/Pillow) - блокирующее, а мы внутри Telethon-loop.
                    parts = await asyncio.to_thread(
                        media_shrink.prepare, result[0], settings,
                        os.path.join(MEDIA_CACHE_DIR, f'{chat_id}_{message.id}'))
                    result = (parts, result[1])
                return message.id, result

            jobs = []
            for message in messages:
                if not _history_should_download_media(message, settings):
                    continue
                is_own_link = (message.sender_id == my_id
                               and (str(message.id) in image_links or str(message.id) in voice_links))
                if not is_own_link:
                    jobs.append(asyncio.create_task(preload_media(message)))
            if jobs:
                for job in await asyncio.gather(*jobs, return_exceptions=True):
                    try:
                        if isinstance(job, Exception):
                            raise job
                        message_id, result = job
                        media_results[message_id] = result
                    except Exception as exc:
                        logging.warning("Не удалось подготовить медиа истории: %s", exc)

        for msg in messages:
            if isinstance(msg, MessageService):
                call_entry = _format_phone_call_entry(msg, my_id)
                if call_entry:
                    raw_intermediate_list.append(call_entry)
                continue
            if not msg.sender_id:
                continue

            role = "model" if msg.sender_id == my_id else "user"
            timestamp_str = msg.date.strftime("%Y-%m-%d %H:%M:%S")
            id_prefix = f"(ID: {msg.id}) " if role == "user" or is_group_chat or msg.id in loaded_reply_ids else ""
            timestamp_info = f"{id_prefix}\n[{timestamp_str}]"
            sender_prefix = ""
            if is_group_chat and role == "user":
                sender = msg.sender
                sender_name = getattr(sender, 'first_name', '')
                last_name = getattr(sender, 'last_name', '')
                if last_name: sender_name = f"{sender_name} {last_name}".strip()
                if not sender_name: sender_name = getattr(sender, 'username', f"User_{sender.id}") or f"User_{sender.id}"
                sender_prefix = f"<ник:{sender_name.strip()}> "
            
            
            reply_prefix = ''
            if msg.reply_to_msg_id:
                original = reply_sources.get(msg.reply_to_msg_id)
                annotation = ''
                if original and show_quote:
                    preview = quote_preview(getattr(original, 'message', '') or '[медиа]')
                    annotation += f'[{preview}]'
                if original and show_name:
                    name = (await _sender_label(original, character_name)).replace('<', '').replace('>', '').replace('\n', ' ')
                    annotation += f'<{name}>'
                reply_prefix = f'answer{annotation}({msg.reply_to_msg_id})\n'
            
            is_media_message = False
            content_parts = []
            content_text = ""

            if msg.media:
                media_processed = False
                link = image_links.get(str(msg.id)) if role == 'model' else None
                spoken = voice_history.spoken_text(chat_id, msg.id, voice_links) if role == 'model' else None
                if link:
                    content_text = f'image({link["codename"]})'
                    media_processed = True
                elif spoken:
                    # Своё голосовое модель видит той же командой, которой его отправила.
                    content_text = f'voice({spoken})'
                    media_processed = True
                elif msg.sticker:
                    # Стикеры обрабатываются отдельно, включая WebP и видео-стикеры.
                    media_processed = True
                elif isinstance(msg.media, MessageMediaPhoto):
                    placeholder = "[Изображение]" + loading_error_suffix
                    if settings.get('can_see_photos', True) and not settings.get('ignore_all_media'):
                        is_media_message = True
                        if download_media:
                            media_data, _ = media_results.get(msg.id, (None, None))
                            if media_data: content_parts.extend(media_data)
                            else: is_media_message = False; content_text = placeholder
                        else:
                            content_parts.append({"type": "media_placeholder", "chat_id": chat_id, "message_id": msg.id})
                    else:
                        content_text = placeholder
                    media_processed = True
                elif isinstance(msg.media, MessageMediaDocument):
                    doc = msg.media.document; doc_attrs = getattr(doc, 'attributes', []); doc_mime = getattr(doc, 'mime_type', '')
                    is_video = any(isinstance(attr, DocumentAttributeVideo) for attr in doc_attrs)
                    is_audio = any(isinstance(attr, DocumentAttributeAudio) for attr in doc_attrs)
                    is_pdf = doc_mime == 'application/pdf'
                    is_image = doc_mime in ('image/jpeg', 'image/png', 'image/webp', 'image/gif')
                    if is_image:
                        placeholder = '[Изображение]' + loading_error_suffix
                        if settings.get('can_see_photos', True) and not settings.get('ignore_all_media'):
                            is_media_message = True
                            if download_media:
                                media_data, _ = media_results.get(msg.id, (None, None))
                                if media_data: content_parts.extend(media_data)
                                else: is_media_message = False; content_text = placeholder
                            else:
                                content_parts.append({'type': 'media_placeholder', 'chat_id': chat_id, 'message_id': msg.id})
                        else: content_text = placeholder
                        media_processed = True
                    elif is_video:
                        is_round = any(getattr(attr, 'round_message', False) for attr in doc_attrs)
                        placeholder = ("[Видео-кружок]" if is_round else "[Видео]") + loading_error_suffix
                        if settings.get('can_see_videos', True) and not settings.get('ignore_all_media'):
                            is_media_message = True
                            if download_media:
                                media_data, _ = media_results.get(msg.id, (None, None))
                                if media_data: content_parts.extend(media_data)
                                else: is_media_message = False; content_text = placeholder
                            else:
                                content_parts.append({"type": "media_placeholder", "chat_id": chat_id, "message_id": msg.id})
                        else: content_text = "" if replace_placeholder_with_empty else placeholder
                        media_processed = True
                    elif is_audio:
                        is_voice = any(getattr(attr, 'voice', False) for attr in doc_attrs)
                        placeholder = ("[Голосовое сообщение]" if is_voice else "[Аудиофайл]") + loading_error_suffix
                        if settings.get('can_see_audio', True) and not settings.get('ignore_all_media'):
                            is_media_message = True
                            if download_media:
                                media_data, _ = media_results.get(msg.id, (None, None))
                                if media_data: content_parts.extend(media_data)
                                else: is_media_message = False; content_text = placeholder
                            else:
                                content_parts.append({"type": "media_placeholder", "chat_id": chat_id, "message_id": msg.id})
                        else: content_text = "" if replace_placeholder_with_empty else placeholder
                        media_processed = True
                    elif is_pdf:
                        placeholder = "[PDF-файл]" + loading_error_suffix
                        if settings.get('can_see_files_pdf', True) and not settings.get('ignore_all_media'):
                            is_media_message = True
                            if download_media:
                                media_data, _ = media_results.get(msg.id, (None, None))
                                if media_data: content_parts.extend(media_data)
                                else: is_media_message = False; content_text = placeholder
                            else:
                                content_parts.append({"type": "media_placeholder", "chat_id": chat_id, "message_id": msg.id})
                        else: content_text = "" if replace_placeholder_with_empty else placeholder
                        media_processed = True
                if not media_processed:
                    placeholder_text = "[Медиа]"
                    if isinstance(msg.media, MessageMediaContact): placeholder_text = "[Контакт]"
                    elif isinstance(msg.media, MessageMediaGeo): placeholder_text = "[Геопозиция]"
                    elif isinstance(msg.media, MessageMediaPoll): placeholder_text = "[Опрос]"
                    elif isinstance(msg.media, MessageMediaVenue): placeholder_text = "[Место]"
                    elif isinstance(msg.media, MessageMediaGame): placeholder_text = "[Игра]"
                    elif isinstance(msg.media, MessageMediaInvoice): placeholder_text = "[Счет]"
                    elif isinstance(msg.media, MessageMediaUnsupported): placeholder_text = "[Неподдерживаемое сообщение]"
                    else: placeholder_text = "[Документ]"
                    content_text = "" if replace_placeholder_with_empty else (placeholder_text + loading_error_suffix)
            keyboard_press = bot_menu.history_text(msg.id, keyboard_presses) if role == 'model' else None
            if keyboard_press:
                content_text = keyboard_press
            elif msg.text:
                if content_text:
                    content_text = f"{msg.text}\n{content_text}"
                else:
                    content_text = msg.text
            elif msg.sticker and not content_parts:
                import sticker_store as _sticker_store
                # Незнакомый стикер запоминаем (id, access_hash, пак) - без карантина:
                # туда он попадёт только после отказа модели (sticker_guard).
                sticker_meta = _sticker_store.telegram_sticker_meta(msg.sticker)
                set_id = sticker_meta.get('set_id')
                set_hash = sticker_meta.get('set_access_hash')
                # Вызов нужен и для уже известных стикеров: старый collector не
                # сохранял set_id, а сообщение позволяет дописать его без смены имени.
                _, stored_sticker = _sticker_store.find_by_id(msg.sticker.id, STICKER_DB)
                missing_meta = (not stored_sticker or any(
                    sticker_meta.get(field) and not stored_sticker.get(field)
                    for field in ('set_id', 'set_access_hash', 'set_title', 'set_short_name', 'emoji')))
                if missing_meta:
                    if _sticker_store.ingest_unknown(msg.sticker.id, msg.sticker.access_hash,
                                                     set_id, set_hash,
                                                     sticker_meta.get('set_title', ''),
                                                     sticker_meta.get('set_short_name', ''),
                                                     sticker_meta.get('emoji', '')):
                        load_sticker_db()

                codename = STICKER_ID_TO_CODENAME.get(msg.sticker.id, '')
                # Без vision модель получает тот же честный маркер ошибки загрузки, что
                # и у прочих невидимых медиа. Для собственных сообщений команда остаётся
                # чистой: модель уже сама выбрала и отправила этот стикер.
                content_text = _sticker_history_text(
                    msg.sticker.id, codename,
                    visible=bool(settings.get('stickers_as_images')),
                    own=(role == 'model'))

                # Картинка - только для чужих стикеров в vision-режиме и не из карантина.
                # Свои стикеры модель знает по codename; картинок в model-роли API не ждёт.
                # Страница чата (download_media=False) получает ту же развилку в виде
                # sticker_preview, чтобы показывать ровно то, что увидит модель.
                if settings.get('stickers_as_images') and role == "user":
                    quarantined = msg.sticker.id in STICKER_QUARANTINED_IDS
                    if not download_media:
                        content_parts.append({"type": "sticker_preview", "sticker_id": msg.sticker.id,
                                              "quarantined": quarantined})
                    elif not quarantined:
                        media_path, media_mime = await get_sticker_model_media(
                            msg.sticker.id, msg.sticker.access_hash, message=msg,
                            wait_for_download=False)
                        if media_path:
                            try:
                                with open(media_path, 'rb') as f:
                                    content_parts.append(media_shrink.annotate({
                                        'mime_type': media_mime,
                                        'image_base64': base64.b64encode(f.read()).decode('utf-8'),
                                        'sticker_id': msg.sticker.id,
                                    }, settings))
                            except IOError as e:
                                logging.debug(f"Не удалось прочитать медиа стикера {media_path}: {e}")
                        elif not codename:
                            content_text = _sticker_history_text(msg.sticker.id)

            buttons_text = (inline_buttons.history_block(msg.id, getattr(msg, 'reply_markup', None), button_presses.get(str(msg.id)))
                            if role == 'user' else '')
            if buttons_text:
                content_text = f"{content_text}\n{buttons_text}" if content_text else buttons_text

            full_text_block = f"{reply_prefix}{timestamp_info}\n{sender_prefix}{content_text}".strip()
            if full_text_block:
                content_parts.insert(0, {"text": full_text_block})

            raw_intermediate_list.append({
                "role": role, "parts": content_parts, "is_media": is_media_message,
                "_original_msg": msg, "_sender_id": msg.sender_id, "_msg_id": msg.id,
                "outside_context": msg.id in loaded_reply_ids,
                "has_buttons": bool(buttons_text),
                "_reactions_to_prepend": []
            })
        
        msg_id_to_index = {item['_msg_id']: i for i, item in enumerate(raw_intermediate_list)}
        for reacted_on_msg_id, reactions in all_reactions_on_messages.items():
            if reacted_on_msg_id not in msg_id_to_index:
                continue

            start_index = msg_id_to_index[reacted_on_msg_id]
            for reaction in reactions:
                reactor_id = reaction['reactor_id']
                reaction_command = f"react({reacted_on_msg_id})[{reaction['emoji']}]"
                for i in range(start_index + 1, len(raw_intermediate_list)):
                    if raw_intermediate_list[i]['_sender_id'] == reactor_id:
                        if reaction_command not in raw_intermediate_list[i]['_reactions_to_prepend']:
                            raw_intermediate_list[i]['_reactions_to_prepend'].append(reaction_command)
                        break
        
        for item_data in raw_intermediate_list:
            if item_data['_reactions_to_prepend']:
                reactions_text = "\n".join(item_data['_reactions_to_prepend'])
                found_text_part = False
                for part in item_data['parts']:
                    if 'text' in part:
                        part['text'] = f"{reactions_text}\n{part['text']}"
                        found_text_part = True
                        break
                if not found_text_part:
                    item_data['parts'].insert(0, {'text': reactions_text})

        if not raw_intermediate_list:
            return [], None
        for item_data in raw_intermediate_list:
            current_msg_obj, current_parts, current_role, current_is_media = item_data["_original_msg"], item_data["parts"], item_data["role"], item_data["is_media"]
            can_group = False
            same_album = False
            if final_formatted_messages:
                last_entry = final_formatted_messages[-1]
                last_msg_obj, last_is_media = last_entry.get("_original_msg"), last_entry.get("is_media", False)
                separate_reply_context = bool(current_msg_obj.id in loaded_reply_ids
                                              or (last_msg_obj and last_msg_obj.id in loaded_reply_ids))
                same_album = bool(last_msg_obj and not separate_reply_context and getattr(current_msg_obj, 'grouped_id', None)
                                  and current_msg_obj.grouped_id == getattr(last_msg_obj, 'grouped_id', None)
                                  and current_msg_obj.sender_id == last_msg_obj.sender_id)
                
                has_reaction_prefix = any('react(' in p.get('text', '') for p in current_parts if 'text' in p)
                if same_album:
                    can_group = True
                elif (last_msg_obj and not separate_reply_context and not getattr(current_msg_obj, 'grouped_id', None)
                    and not getattr(last_msg_obj, 'grouped_id', None)
                    and not current_is_media and not last_is_media and not has_reaction_prefix and
                    current_role == last_entry["role"] and current_msg_obj.sender_id == last_msg_obj.sender_id and
                    (current_msg_obj.date - last_msg_obj.date) < group_delta):
                    can_group = True
            if can_group:
                text_to_append = "\n".join([p['text'] for p in current_parts if 'text' in p])
                for part in last_entry["parts"]:
                    if 'text' in part:
                        from reply_protocol import strip_system_lines
                        text_to_append_cleaned = (extract_reply(text_to_append)[0] if same_album else strip_system_lines(text_to_append))
                        if text_to_append_cleaned:
                            part["text"] += ('\n' if same_album else split_separator) + text_to_append_cleaned
                        break
                # Картинки стикеров сгруппированного сообщения переезжают вместе с текстом -
                # иначе стикер, пришедший следом за репликой, терял превью.
                last_entry["parts"].extend(p for p in current_parts if 'text' not in p)
                last_entry["_original_msg"] = current_msg_obj
                # Маркер блока всегда должен указывать на последнее реальное
                # сообщение. Иначе один и тот же хвост истории получает разные
                # message_id при limit=2 и при полном окне, а авто-режим считает,
                # что переписка изменилась перед самой генерацией.
                last_entry["message_id"] = current_msg_obj.id
                if item_data.get("has_buttons"):
                    last_entry["has_buttons"] = True
            else:
                entry = {"role": current_role, "parts": current_parts,
                    "is_media": current_is_media, "_original_msg": current_msg_obj,
                    "message_id": current_msg_obj.id,
                    "outside_context": item_data["outside_context"]}
                if item_data.get("has_buttons"):
                    entry["has_buttons"] = True
                final_formatted_messages.append(entry)
        
        for entry in final_formatted_messages:
            entry.pop("_original_msg", None)
            entry.pop("is_media", None)
            if '_sender_id' in entry: del entry['_sender_id']
            if '_msg_id' in entry: del entry['_msg_id']
            if '_reactions_to_prepend' in entry: del entry['_reactions_to_prepend']


        logging.info(f"Успешно отформатировано и сгруппировано {len(final_formatted_messages)} блоков.")
        error_message = None

    except ValueError as e:
        error_message = f"Error: Chat ID {chat_id} not found or invalid."
    except errors.FloodWaitError as e:
         error_message = f"Error: Too many requests to Telegram (history). Wait {e.seconds} sec."
    except errors.AuthKeyError:
        error_message = "Authorization key error. Please try restarting the application or deleting the session file."
    except Exception as e:
        logging.exception(f"Неизвестная ошибка получения истории чата {chat_id}: {e}")
        error_message = f"Unknown error getting chat history: {e}"

    return final_formatted_messages, error_message

async def send_telegram_reaction(chat_id, message_id, emoji):
    """
    Отправляет реакцию на конкретное сообщение.
    Возвращает (bool: success, str: error_message | None).
    """
    if not client or not client.is_connected():
        return False, "Telegram client not connected."

    try:
        logging.info(f"Попытка поставить реакцию '{emoji}' на сообщение {message_id} в чате {chat_id}.")
        
        await client(functions.messages.SendReactionRequest(
            peer=chat_id,
            msg_id=message_id,
            reaction=[ReactionEmoji(emoticon=emoji)]  
        ))

        logging.info(f"Реакция '{emoji}' успешно поставлена.")
        return True, None
    except errors.MessageNotModifiedError:
        logging.warning(f"Реакция '{emoji}' уже была установлена на сообщение {message_id}. Пропуск.")
        return True, "Reaction was already set (skipped)."
    except errors.MessageIdInvalidError:
        logging.warning(f"Не удалось поставить реакцию: сообщение с ID {message_id} не найдено в чате {chat_id}.")
        return True, f"Message ID {message_id} not found (skipped)."
    except errors.ReactionInvalidError:
        # text_utils импортирует этот модуль - на уровне модуля был бы цикл.
        from text_utils import NEUTRAL_REACTION
        if emoji != NEUTRAL_REACTION:
            logging.warning(f"Реакции '{emoji}' нет в этом чате - ставлю нейтральную '{NEUTRAL_REACTION}'.")
            return await send_telegram_reaction(chat_id, message_id, NEUTRAL_REACTION)
        logging.error(f"Не удалось поставить реакцию: эмодзи '{emoji}' не является валидной реакцией в этом чате.")
        return True, f"Emoji '{emoji}' is not a valid reaction (skipped)."
    except (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError,
            errors.UserBannedInChannelError, errors.ChannelPrivateError):
         logging.warning(f"Не удалось поставить реакцию в чате {chat_id}: нет прав на реакции в этом чате.")
         return True, "No permission to send reactions in this chat (skipped)."
    except Exception as e:
        logging.error(f"Неизвестная ошибка при отправке реакции: {e}", exc_info=True)
        return False, f"An unexpected error occurred while sending reaction: {e}"


def calculate_telegram_send_delay(message_text: str, settings: dict) -> float:
    """
    Рассчитывает полную задержку для симуляции печати сообщения в Telegram.
    Эта логика вынесена из send_telegram_message для предрасчета таймаутов.
    """
    settings_dict = settings if isinstance(settings, dict) else {}
    min_delay_ms = settings_dict.get('typing_delay_ms_min', 40.0)
    max_delay_ms = settings_dict.get('typing_delay_ms_max', 90.0)
    min_think_s = settings_dict.get('base_thinking_delay_s_min', 1.2)
    max_think_s = settings_dict.get('base_thinking_delay_s_max', 2.8)
    max_duration = settings_dict.get('max_typing_duration_s', 25.0)
    
    chars_count = len(message_text)
    typing_delay_per_char_ms = random.uniform(min_delay_ms, max_delay_ms)
    base_thinking_delay_s = random.uniform(min_think_s, max_think_s)
    total_typing_duration_s = (chars_count * typing_delay_per_char_ms) / 1000.0
    
    if max_duration > 0:
        total_typing_duration_s = max(1.5, min(total_typing_duration_s, max_duration))
    else:
        total_typing_duration_s = 0.0
        base_thinking_delay_s = 0.0 
    
    full_delay_s = base_thinking_delay_s + total_typing_duration_s
    return full_delay_s

def max_send_duration(settings):
    """Верхняя граница времени отправки одного текста.

    Печать + исправление опечаток, каждая со своей случайной паузой «думает».
    Таймаут для run_in_telegram_loop нужно считать от неё, а не от отдельного
    случайного розыгрыша: иначе отправка иногда обрывается на этапе правки.
    """
    s = settings if isinstance(settings, dict) else {}
    max_think = max(0.0, float(s.get('base_thinking_delay_s_max', 2.8)))
    max_typing = max(0.0, float(s.get('max_typing_duration_s', 25.0)))
    return 2 * max_think + 2 * max_typing


def _choose_sticker_delay(codename, settings):
    """Задержка перед отправкой стикера: короткая, если недавно уже пользовались набором.

    Люди не залипают на «выборе», когда шлют пятый стикер подряд из одного пака,
    и наоборот подолгу листают, если стикер редкий и «нужен именно тот».
    """
    import sticker_store as _sticker_store

    s = settings if isinstance(settings, dict) else {}
    min_delay = float(s.get('sticker_choosing_delay_min', 2.0))
    max_delay = float(s.get('sticker_choosing_delay_max', 5.5))
    ago = _sticker_store.last_set_use_ago(codename)
    if ago is None:
        return random.uniform(min_delay, max_delay)
    if ago < 60:
        return max(min_delay * 0.4, 0.5)
    if ago < 300:
        return random.uniform(min_delay * 0.6, min_delay)
    return random.uniform(min_delay, max_delay)


async def _send_sticker_document(chat_id, sticker_data, codename, settings=None, progress=None):
    """Общая часть отправки: симуляция «выбора», сам send_file, учёт использования."""
    import sticker_store as _sticker_store
    try:
        choosing_delay = _choose_sticker_delay(codename, settings)
        from auto_activity import emit
        logging.info(f"Симуляция выбора стикера в чате {chat_id} на ~{choosing_delay:.2f} сек...")
        async with client.action(chat_id, SendMessageChooseStickerAction()):
            emit(progress, 'choosing_sticker', f'Выбираю стикер: {codename}, ID {sticker_data["id"]}',
                 duration_s=choosing_delay)
            await asyncio.sleep(choosing_delay)

        sticker_to_send = InputDocument(
            id=sticker_data['id'],
            access_hash=sticker_data['access_hash'],
            file_reference=b'',
        )
        await slow_mode.send(client, chat_id, lambda: client.send_file(chat_id, file=sticker_to_send),
                             settings, progress, 'Отправляю выбранный стикер в Telegram.')
        _sticker_store.record_use(sticker_data['id'])
        logging.info(f"Стикер {sticker_data['id']} (набор '{codename}') отправлен в чат {chat_id}.")
        return True, None
    except slow_mode.SendCancelled as e:
        return False, str(e)
    except Exception as e:
        logging.error(f"Ошибка отправки стикера {sticker_data.get('id')}: {e}", exc_info=True)
        return False, f"API error while sending sticker: {e}"


async def send_sticker_by_codename(chat_id, codename, settings=None, progress=None):
    """Отправляет случайный стикер из набора по кодовому имени."""
    if not client or not client.is_connected():
        return False, "Telegram client not connected."

    codename_lower = codename.strip().lower()
    refresh_shared_stickers()

    if codename_lower not in STICKER_DB:
        logging.warning(f"Стикер с именем '{codename_lower}' не найден в базе. Пропуск.")
        return True, f"Sticker set '{codename_lower}' not found (skipped)."

    sticker_set = STICKER_DB[codename_lower]
    if not sticker_set.get("enabled", False):
        logging.info(f"Набор стикеров '{codename_lower}' отключен. Пропуск.")
        return True, f"Sticker set '{codename_lower}' is disabled (skipped)."

    sticker_list = sticker_set.get("stickers", [])
    if not sticker_list:
        logging.warning(f"Набор стикеров '{codename_lower}' пуст. Пропуск.")
        return True, f"Sticker set '{codename_lower}' has no stickers (skipped)."

    return await _send_sticker_document(chat_id, random.choice(sticker_list), codename_lower, settings, progress)


def _choose_image_delay(settings, count=1):
    """Задержка «выбора картинки» из настроек чата - та же схема, что у стикеров.

    Учёта «недавно уже слали такую» у картинок нет: их обычно немного, повторов почти нет.
    """
    s = settings if isinstance(settings, dict) else {}
    min_delay = float(s.get('image_choosing_delay_min', s.get('sticker_choosing_delay_min', 2.0)))
    max_delay = float(s.get('image_choosing_delay_max', s.get('sticker_choosing_delay_max', 5.5)))
    min_delay = max(0.0, min_delay); max_delay = max(min_delay, max_delay)
    extra_min = max(0.0, float(s.get('image_additional_delay_min', 0.2)))
    extra_max = max(extra_min, float(s.get('image_additional_delay_max', 0.8)))
    return random.uniform(min_delay, max_delay) + sum(random.uniform(extra_min, extra_max) for _ in range(max(0, count - 1)))


async def send_image_by_codename(chat_id, codename, settings=None, progress=None):
    """Совместимый вход для одиночной картинки."""
    return await send_images_with_caption(chat_id, [codename], '', settings, progress)


async def send_images_with_caption(chat_id, codenames, caption='', settings=None, progress=None):
    """Одна картинка с подписью или один альбом. Выбор - online, без action и прочтения."""
    if not client or not client.is_connected():
        return False, "Telegram client not connected."
    import image_store
    from auto_activity import emit
    settings = dict(settings) if isinstance(settings, dict) else {}
    codenames = [name.strip().lower() for name in codenames]
    if not 1 <= len(codenames) <= 9:
        return False, 'В одном альбоме должно быть от 1 до 9 картинок.'
    caption, target = extract_reply(caption)
    if len(caption.encode('utf-16-le')) // 2 > 1024:
        return False, 'Подпись к картинкам длиннее 1024 символов. Сократите подпись.'
    meta = {image['codename']: image for image in image_store.list_images()}
    images = []
    for codename in codenames:
        path = image_store.find_file(codename)
        if not path:
            return False, f'Картинка «{codename}» не найдена. Альбом не отправлен.'
        images.append({'codename': codename, 'path': path,
                       'description': meta.get(codename, {}).get('description', '')})
    gif_images = [image for image in images if image['path'].lower().endswith('.gif')]
    if gif_images and len(images) > 1:
        return False, 'GIF-анимацию нельзя включить в фотоальбом. Отправьте GIF отдельно с подписью.'
    original_caption = caption.replace('—', '-')
    caption, full_caption = humanize_outgoing_text(caption, settings) if caption else ('', '')
    caption = sanitize_outgoing_text(caption)
    full_caption = sanitize_outgoing_text(full_caption)
    if any(len(value.encode('utf-16-le')) // 2 > 1024 for value in (caption, full_caption)):
        caption = full_caption = original_caption
    selecting = False
    try:
        reply_to = await _resolve_reply_target(chat_id, target, settings)
        if caption:
            typing_delay = calculate_telegram_send_delay(caption, settings)
            async with client.action(chat_id, 'typing'):
                emit(progress, 'typing', 'Печатаю подпись к картинкам', duration_s=typing_delay, text=caption)
                await asyncio.sleep(typing_delay)
        _image_selection_chats[chat_id] = _image_selection_chats.get(chat_id, 0) + 1
        selecting = True
        try: await client(UpdateStatusRequest(offline=False))
        except Exception as err: logging.warning(f'Не удалось обновить online при выборе картинок: {err}')
        delay = _choose_image_delay(settings, len(images))
        emit(progress, 'choosing_image', f'Выбираю картинки ({len(images)}): ' + ', '.join(codenames), duration_s=delay)
        await asyncio.sleep(delay)
        files = [image['path'] for image in images]
        file_arg = files[0] if len(files) == 1 else files
        caption_arg = caption if len(files) == 1 else [caption] + [''] * (len(files) - 1)
        animation_options = {'attributes': [DocumentAttributeAnimated()], 'mime_type': 'image/gif'} if gif_images else {}
        try:
            sent = await slow_mode.send(client, chat_id,
                lambda: client.send_file(chat_id, file=file_arg, caption=caption_arg, reply_to=reply_to, parse_mode=None, **animation_options),
                settings, progress, 'Отправляю картинки и подпись одним сообщением/альбомом.')
        except (errors.MsgIdInvalidError, errors.MessageIdInvalidError):
            if not reply_to: raise
            reply_to = await _resolve_reply_target(chat_id, target, settings, skip_id=True)
            sent = await slow_mode.send(client, chat_id,
                lambda: client.send_file(chat_id, file=file_arg, caption=caption_arg, reply_to=reply_to, parse_mode=None, **animation_options),
                settings, progress, 'Исходное сообщение исчезло. Отправляю с найденной цитатой или без ответа.')
        sent_messages = list(sent) if isinstance(sent, (list, tuple)) else [sent]
        try:
            image_history.remember(chat_id, sent_messages, images, float(settings.get('image_history_ttl_hours', 168)))
        except Exception:
            logging.exception('Картинки отправлены, но не удалось сохранить их связь с сообщениями.')
            return True, 'Картинки отправлены, но связь image(код) с ID сообщения не сохранена.'
        if caption != full_caption and sent_messages and sent_messages[0]:
            try:
                await edit_message_with_correction_simulation(sent_messages[0], full_caption, settings, client, progress)
            except Exception:
                logging.exception('Картинки отправлены, но не удалось исправить потерянные слова подписи.')
                return True, 'Картинки отправлены, но исправление подписи не удалось.'
        return True, None
    except slow_mode.SendCancelled as e:
        return False, str(e)
    except Exception as e:
        logging.error(f'Ошибка отправки картинок в чат {chat_id}: {e}', exc_info=True)
        return False, f'Ошибка отправки картинок: {e}'
    finally:
        if selecting:
            remaining = _image_selection_chats.get(chat_id, 1) - 1
            if remaining: _image_selection_chats[chat_id] = remaining
            else: _image_selection_chats.pop(chat_id, None)


async def send_sticker_by_id(chat_id, sticker_id, settings=None, progress=None):
    """Отправляет конкретный стикер по telegram-id (для vision-режима, где модель
    отвечает `sticker(id=NNN)` - тем самым, что и получила картинкой).

    Любой известный id отправляется, включая raw_/карантинный: явная команда модели
    имеет приоритет. Неизвестный id безопасно пропускается, а сама команда уже удалена
    парсером из остального текста.
    """
    if not client or not client.is_connected():
        return False, "Telegram client not connected."

    import sticker_store as _sticker_store
    codename, sticker = _sticker_store.find_by_id(sticker_id)
    if not sticker:
        logging.warning(f"Стикер с id={sticker_id} неизвестен. Пропуск.")
        return True, f"Sticker id {sticker_id} not found (skipped)."
    return await _send_sticker_document(chat_id, sticker, codename, settings, progress)
    
async def edit_message_with_correction_simulation(sent_message, full_corrected_text: str, settings: dict, client, progress=None):
    logging.info(f"Сообщение {sent_message.id} требует исправления. Запуск симуляции.")
    
    settings_dict = settings if isinstance(settings, dict) else {}
    min_delay_ms = settings_dict.get('typing_delay_ms_min', 40.0)
    max_delay_ms = settings_dict.get('typing_delay_ms_max', 90.0)
    min_think_s = settings_dict.get('base_thinking_delay_s_min', 1.2)
    max_think_s = settings_dict.get('base_thinking_delay_s_max', 2.8)
    max_duration = settings_dict.get('max_typing_duration_s', 25.0)

    base_thinking_delay_s = random.uniform(min_think_s, max_think_s)
    realization_delay = base_thinking_delay_s * 0.9
    
    logging.info(f"Пауза 'осознания' ошибки: {realization_delay:.2f} сек.")
    from auto_activity import emit
    emit(progress, 'correction_wait', 'Пауза перед исправлением опечатки', duration_s=realization_delay)
    await asyncio.sleep(realization_delay)

    chars_to_type_count = max(0, len(full_corrected_text) - len(sent_message.text))
    typing_delay_per_char_ms = random.uniform(min_delay_ms, max_delay_ms)
    total_typing_duration_s = (chars_to_type_count * typing_delay_per_char_ms) / 1000.0

    if max_duration > 0:
        total_typing_duration_s = max(0.5, min(total_typing_duration_s, max_duration))
    else:
        total_typing_duration_s = 0.0
            
    logging.info(f"Симуляция печати исправления на ~{total_typing_duration_s:.2f} сек...")
    async with client.action(sent_message.peer_id, 'typing'):
        emit(progress, 'correction_typing', 'Печатаю исправление опечатки',
             duration_s=total_typing_duration_s, text=full_corrected_text)
        if total_typing_duration_s > 0.1:
            await asyncio.sleep(total_typing_duration_s)

    emit(progress, 'correction_send', 'Сохраняю исправленный текст в Telegram.')
    await client.edit_message(sent_message.peer_id, sent_message.id, text=full_corrected_text)
    logging.info(f"Сообщение {sent_message.id} отредактировано на полную версию.")

async def send_telegram_message(chat_id, message_text, settings=None, progress=None):
    """
    Отправляет сообщение, удаляя answer[цитата]<имя>(ID) и служебные строки.
    Цель первой команды ищется по ID, затем по цитате и имени; все остальные удаляются.
    """

    if not client or not client.is_connected() or not await client.is_user_authorized():
        logging.warning(f"send_telegram_message({chat_id}): Клиент Telegram не подключен или не авторизован.")
        return False, "Telegram client not connected or authorized."

    message_text, reply_target = extract_reply(message_text)
    try:
        reply_to_id = await _resolve_reply_target(chat_id, reply_target, settings)
    except Exception as err:
        return False, f'Не удалось найти сообщение для ответа: {err}'

    if not message_text or not message_text.strip():
         logging.warning(f"Попытка отправить пустое сообщение в чат {chat_id} (возможно, после удаления 'answer()'). Отправка отменена.")
         return True, "Message became empty after removing 'answer()' tag, sending cancelled."
    
    settings_dict = dict(settings) if isinstance(settings, dict) else {}
    message_to_send_initially, original_message_full = humanize_outgoing_text(message_text, settings_dict)
    message_to_send_initially = sanitize_outgoing_text(message_to_send_initially)
    original_message_full = sanitize_outgoing_text(original_message_full)
    
    if not message_to_send_initially or not message_to_send_initially.strip():
        logging.warning(f"Попытка отправить пустое сообщение в чат {chat_id}(вероятно из-за final_fine_tune_sms). Отправка отменена.")
        return True, "Message empty after final_fine_tune_sms, sending cancelled."

    success = False
    error = None

    try:
        full_delay_s = calculate_telegram_send_delay(message_to_send_initially, settings_dict)
        from auto_activity import emit
        
        logging.info(f"Симуляция печати в чате {chat_id} на ~{full_delay_s:.2f} сек...")
        async with client.action(chat_id, 'typing'):
            emit(progress, 'typing', 'Печатаю сообщение', duration_s=full_delay_s, text=message_to_send_initially)
            await asyncio.sleep(full_delay_s)

        logging.info(f"Отправка сообщения в чат {chat_id} (ответ на {reply_to_id if reply_to_id else 'нет'})...")
        sent_message = await slow_mode.send(client, chat_id,
            lambda: client.send_message(chat_id, message_to_send_initially, reply_to=reply_to_id),
            settings, progress, 'Отправляю напечатанный текст в Telegram.')
        logging.info(f"Сообщение успешно отправлено в чат {chat_id}.")
        
        if message_to_send_initially != original_message_full and sent_message:
            await edit_message_with_correction_simulation(sent_message, original_message_full, settings_dict, client, progress)
            
        success = True

    except errors.MsgIdInvalidError as e:
        if reply_to_id:
            logging.warning(f"Не удалось ответить на сообщение ID {reply_to_id} в чате {chat_id}: неверный ID сообщения ({e}). Попытка отправить без ответа...")
            error = f"Invalid reply message ID {reply_to_id}. Sending without reply."
            try:
                reply_to_id = await _resolve_reply_target(chat_id, reply_target, settings, skip_id=True)
                logging.info(f"Повторная отправка в чат {chat_id} (уже без ответа). Текст: '{original_message_full[:50].replace(chr(10), ' ')}...'")
                await slow_mode.send(client, chat_id,
                    lambda: client.send_message(chat_id, original_message_full, reply_to=reply_to_id),
                    settings, progress, 'Не удалось ответить на исходное сообщение. Отправляю с найденной цитатой или без ответа.')
                logging.info(f"Сообщение успешно отправлено в чат {chat_id} (без ответа после ошибки MsgIdInvalidError).")
                success = True
                error = None
            except Exception as e_retry:
                logging.exception(f"Ошибка при повторной отправке сообщения (без ответа) в чат {chat_id}: {e_retry}")
                success = False
                error = f"Failed to send message even after reply error ({e}): {e_retry}"
        else:
            logging.exception(f"Неожиданная ошибка MsgIdInvalidError при отправке в чат {chat_id}, хотя reply_to_id был None: {e}")
            success = False
            error = f"Unexpected MsgIdInvalidError without reply attempt: {e}"

    except slow_mode.SendCancelled as e:
        return False, str(e)
    except ValueError as e:
         logging.error(f"Ошибка отправки в чат {chat_id}: Неверный ID чата или чат не найден. ({e})")
         success = False
         error = f"Error: Chat ID '{chat_id}' not found or invalid for sending."
    except errors.FloodWaitError as e:
         logging.error(f"Слишком много запросов при отправке в чат {chat_id}. Подождите {e.seconds} секунд.")
         success = False
         error = f"Error: Too many requests to Telegram (sending). Wait {e.seconds} sec."
    except errors.AuthKeyError as e:
        logging.error(f"Ошибка ключа авторизации при отправке сообщения в чат {chat_id}: {e}")
        success = False
        error = "Authorization key error. Please try restarting the application or deleting the session file."
    except errors.UserIsBlockedError as e:
        logging.error(f"Не удалось отправить сообщение в чат {chat_id}: пользователь заблокировал бота (или вас). {e}")
        success = False
        error = "Message could not be sent: User has blocked the bot (or you)."
    except (errors.ChatWriteForbiddenError, errors.UserBannedInChannelError,
            errors.ChannelPrivateError) as e:
        logging.error(f"Не удалось отправить сообщение в чат {chat_id}: нет прав на отправку сообщений. {e}")
        success = False
        error = "Message could not be sent: No permission to write in this chat."
    except Exception as e:
        logging.exception(f"Непредвиденная ошибка отправки сообщения в чат {chat_id}: {e}")
        success = False
        error = f"Unexpected error sending message: {e}"

    return success, error


async def send_voice_message(chat_id, voice_text, settings=None, progress=None):
    """Голосовое из voice(…). Пока текст озвучивается - «записывает» с паузами-неудачами,
    потом записывает ровно на длину готового аудио и отправляет. Не озвучилось - уходит текстом."""
    if not client or not client.is_connected():
        return False, "Telegram client not connected."
    import voice_messages
    from auto_activity import emit
    settings_dict = dict(settings) if isinstance(settings, dict) else {}
    stop_event = settings_dict.get('_send_stop_event')
    text, target = extract_reply(voice_text)
    if not text:
        return True, 'Пустое голосовое - пропущено.'
    try:
        reply_to = await _resolve_reply_target(chat_id, target, settings)
    except Exception as err:
        return False, f'Не удалось найти сообщение для ответа: {err}'

    transcript = ''
    if settings_dict.get('voice_enhance_enabled'):
        try:
            transcript = await voice_messages.plain_transcript(
                client, chat_id, max(0, int(settings_dict.get('voice_enhance_context_messages', 20) or 0)))
        except Exception as err:
            logging.warning(f'Не удалось собрать переписку для улучшения голосового в чате {chat_id}: {err}')

    job = asyncio.get_running_loop().run_in_executor(
        None, voice_messages.prepare, text, transcript, settings_dict, stop_event, progress)
    deadline = time.monotonic() + voice_messages.PREPARE_LIMIT_S
    while not job.done() and time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False, 'Отправка отменена: авто-режим остановлен.'
        attempt = voice_messages.record_attempt_s(settings_dict)
        async with client.action(chat_id, 'record-audio'):
            emit(progress, 'recording_voice', 'Записываю голосовое, пока оно озвучивается', duration_s=attempt)
            await asyncio.wait({job}, timeout=attempt)
        if job.done():
            break
        pause = voice_messages.record_break_s(settings_dict)
        if pause:
            emit(progress, 'voice_break', 'Перестал записывать, сейчас попробую ещё раз', duration_s=pause)
            await asyncio.sleep(pause)

    if stop_event is not None and stop_event.is_set():
        return False, 'Отправка отменена: авто-режим остановлен.'
    try:
        if not job.done():
            raise TimeoutError(f'озвучка идёт дольше {voice_messages.PREPARE_LIMIT_S} с')
        voice = job.result()
    except Exception as err:
        logging.warning(f'Голосовое для чата {chat_id} не озвучилось: {err}')
        emit(progress, 'voice_failed', f'Голосовое не озвучилось ({err}). Отправляю текстом.', level='warning')
        # Теги озвучки вроде [sighs] в тексте выдали бы бота.
        fallback = (f'answer({reply_to})\n' if reply_to else '') + voice_messages.strip_tags(text)
        return await send_telegram_message(chat_id, fallback, settings, progress)
    for note in voice['notes']:
        logging.info(f'[voice] {note}')

    duration = max(1.0, float(voice['duration_s']))
    attributes = [DocumentAttributeAudio(duration=int(round(duration)), voice=True,
                                         waveform=voice['waveform'] or None)]

    def upload(reply):
        file = io.BytesIO(voice['ogg'])
        file.name = 'voice.ogg'
        return client.send_file(chat_id, file=file, voice_note=True, attributes=attributes,
                                mime_type='audio/ogg', reply_to=reply)

    try:
        async with client.action(chat_id, 'record-audio'):
            emit(progress, 'recording_voice', f'Записываю голосовое ({voice["model"]}, {voice["voice"]})',
                 duration_s=duration, text=voice['text'])
            await asyncio.sleep(duration)
        try:
            sent = await slow_mode.send(client, chat_id, lambda: upload(reply_to), settings, progress,
                                        'Отправляю записанное голосовое.')
        except (errors.MsgIdInvalidError, errors.MessageIdInvalidError):
            if not reply_to:
                raise
            reply_to = await _resolve_reply_target(chat_id, target, settings, skip_id=True)
            sent = await slow_mode.send(client, chat_id, lambda: upload(reply_to), settings, progress,
                                        'Исходное сообщение исчезло. Отправляю голосовое с найденной цитатой или без ответа.')
    except slow_mode.SendCancelled as e:
        return False, str(e)
    except Exception as e:
        logging.error(f'Ошибка отправки голосового в чат {chat_id}: {e}', exc_info=True)
        return False, f'Ошибка отправки голосового: {e}'

    try:
        voice_history.remember(chat_id, sent.id, voice['text'], original=text if voice['enhanced'] else None,
                               model=voice['model'], voice=voice['voice'], duration_s=voice['duration_s'])
    except Exception:
        logging.exception('Голосовое отправлено, но его текст не сохранён.')
        return True, 'Голосовое отправлено, но связь voice(текст) с ID сообщения не сохранена.'
    return True, None


def _first_sentence(text, limit=140):
    """Первое «предложение» из текста для превью ответа.

    Не пытаемся угадать сложные случаи (сокращения, многоточия) - этого достаточно,
    чтобы человек в JSON-выгрузке узнал, о каком сообщении речь.
    """
    if not text:
        return None
    normalized = re.sub(r'\s+', ' ', text.strip())
    match = re.match(r'^(.+?[.!?…])(?:\s|$)', normalized)
    fragment = match.group(1) if match else normalized
    if len(fragment) > limit:
        fragment = fragment[:limit].rstrip() + '…'
    return fragment


def _describe_media_for_export(msg):
    """Короткое описание вложения - без base64, только тип и мета."""
    media = msg.media
    if not media:
        return None
    if isinstance(media, MessageMediaPhoto):
        return {'kind': 'photo'}
    if isinstance(media, MessageMediaDocument):
        doc = media.document
        mime = getattr(doc, 'mime_type', '') or ''
        size = getattr(doc, 'size', None)
        for attr in getattr(doc, 'attributes', []) or []:
            name = type(attr).__name__
            if 'Sticker' in name:
                return {'kind': 'sticker', 'emoji': getattr(attr, 'alt', ''), 'mime': mime}
            if 'Video' in name:
                return {'kind': 'video_note' if getattr(attr, 'round_message', False) else 'video',
                        'duration': getattr(attr, 'duration', None), 'mime': mime, 'size': size}
            if 'Audio' in name:
                if getattr(attr, 'voice', False):
                    return {'kind': 'voice', 'duration': getattr(attr, 'duration', None), 'mime': mime}
                return {'kind': 'audio', 'duration': getattr(attr, 'duration', None),
                        'title': getattr(attr, 'title', None), 'performer': getattr(attr, 'performer', None)}
            if 'Filename' in name:
                return {'kind': 'file', 'filename': getattr(attr, 'file_name', None),
                        'mime': mime, 'size': size}
        return {'kind': 'document', 'mime': mime, 'size': size}
    if isinstance(media, MessageMediaPoll):
        return {'kind': 'poll', 'question': getattr(media.poll, 'question', '')}
    if isinstance(media, MessageMediaContact):
        return {'kind': 'contact', 'phone': getattr(media, 'phone_number', None)}
    if isinstance(media, MessageMediaGeo):
        geo = media.geo
        return {'kind': 'location', 'lat': getattr(geo, 'lat', None), 'lon': getattr(geo, 'long', None)}
    return {'kind': type(media).__name__.replace('MessageMedia', '').lower() or 'other'}


def _reaction_emoji(reaction):
    """Единый вид эмодзи-строки: обычные - как есть, кастомные - c префиксом."""
    if isinstance(reaction, ReactionEmoji):
        return reaction.emoticon
    if isinstance(reaction, ReactionCustomEmoji):
        return f'custom:{reaction.document_id}'
    return getattr(reaction, 'emoticon', None) or str(reaction)


async def export_chat_range(chat_id, date_from, date_to):
    """Выгружает историю чата за диапазон дат в чистый JSON.

    Формат - компактный, ориентирован на человека, не на модель: у каждого
    сообщения дата, отправитель, текст, вложение (только метка), реакции с
    именами тех, кто их поставил (насколько это отдаёт Telegram), и ответ с
    превью оригинала - цитата, если пользователь её выделил, иначе первое
    предложение того сообщения.

    Args:
        chat_id (int)
        date_from (datetime): naive, в локальном времени; включительно
        date_to (datetime): naive, в локальном времени; включительно

    Returns:
        tuple: (dict | None, str | None)
    """
    if not client or not client.is_connected() or not await client.is_user_authorized():
        logging.warning(f"export_chat_range({chat_id}): клиент не подключён.")
        return None, "Telegram client not connected or authorized."

    if date_from > date_to:
        return None, "Начало диапазона позже его конца."

    # Telethon отдаёт msg.date как aware UTC. Пользователь мыслит в своей
    # локали - сравниваем в наивном локальном времени, чтобы «сегодня 10:00»
    # означало сегодня 10:00, а не UTC.
    def _local_naive(aware):
        return aware.astimezone().replace(tzinfo=None)

    try:
        chat = await client.get_entity(chat_id)
    except Exception as e:
        return None, f"Чат не найден: {e}"

    chat_name = (getattr(chat, 'title', None)
                 or getattr(chat, 'first_name', None)
                 or getattr(chat, 'username', None)
                 or str(chat_id))

    # iter_messages с offset_date фильтрует «эта дата и старше» - идём от конца
    # диапазона в прошлое и обрываемся, как только уходим ниже начала.
    offset = date_to + timedelta(seconds=1)
    collected = []
    try:
        async for msg in client.iter_messages(chat_id, offset_date=offset):
            if msg is None:
                continue
            local = _local_naive(msg.date)
            if local < date_from:
                break
            if local > date_to:
                continue
            collected.append(msg)
    except Exception as e:
        logging.exception(f"Ошибка при чтении истории чата {chat_id}: {e}")
        return None, f"Ошибка при чтении истории: {e}"

    collected.reverse()  # хронологический порядок
    logging.info(f"export_chat_range({chat_id}): выбрано {len(collected)} сообщений.")

    # Для превью ответов дотягиваем сообщения, оказавшиеся вне диапазона.
    known_ids = {m.id for m in collected}
    need_ids = set()
    for m in collected:
        rt = getattr(m, 'reply_to', None)
        rt_id = getattr(rt, 'reply_to_msg_id', None) if rt else None
        if rt_id and rt_id not in known_ids:
            need_ids.add(rt_id)

    resolved_replies = {m.id: m for m in collected}
    if need_ids:
        try:
            extras = await client.get_messages(chat_id, ids=list(need_ids))
            for m in extras or []:
                if m:
                    resolved_replies[m.id] = m
        except Exception as e:
            logging.warning(f"Не удалось дозагрузить оригиналы ответов: {e}")

    # Отправителей резолвим с кэшем - один запрос на человека.
    sender_cache = {}

    async def resolve_sender(sender_id):
        if not sender_id:
            return None
        if sender_id in sender_cache:
            return sender_cache[sender_id]
        try:
            entity = await client.get_entity(sender_id)
        except Exception:
            info = {'id': int(sender_id), 'name': f'User_{sender_id}', 'username': None}
            sender_cache[sender_id] = info
            return info
        first = getattr(entity, 'first_name', '') or ''
        last = getattr(entity, 'last_name', '') or ''
        name = (first + ' ' + last).strip() or getattr(entity, 'title', None) \
               or getattr(entity, 'username', None) or f'User_{sender_id}'
        info = {
            'id': int(sender_id),
            'name': name,
            'username': getattr(entity, 'username', None),
        }
        sender_cache[sender_id] = info
        return info

    messages_out = []
    for msg in collected:
        entry = {
            'id': msg.id,
            'date': _local_naive(msg.date).isoformat(sep=' ', timespec='seconds'),
            'sender': await resolve_sender(msg.sender_id),
            'text': msg.message or '',
        }
        if getattr(msg, 'edit_date', None):
            entry['edited_at'] = _local_naive(msg.edit_date).isoformat(sep=' ', timespec='seconds')

        # Ответ
        rt = getattr(msg, 'reply_to', None)
        rt_id = getattr(rt, 'reply_to_msg_id', None) if rt else None
        if rt_id:
            quote = getattr(rt, 'quote_text', None)
            original = resolved_replies.get(rt_id)
            preview = quote or (_first_sentence(original.message) if original else None)
            entry['reply_to'] = {
                'id': rt_id,
                'preview': preview,
                'is_quote': bool(quote),
                'author': await resolve_sender(original.sender_id) if original else None,
            }

        # Медиа
        media = _describe_media_for_export(msg)
        if media:
            entry['media'] = media

        # Реакции
        reactions = getattr(msg, 'reactions', None)
        if reactions and getattr(reactions, 'results', None):
            # recent_reactions отдаёт до нескольких недавних (полный список Telegram
            # не даёт без отдельных запросов) - используем их для «кто поставил».
            recents_by_emoji = {}
            for peer_r in (getattr(reactions, 'recent_reactions', None) or []):
                emoji = _reaction_emoji(peer_r.reaction)
                uid = (getattr(peer_r.peer_id, 'user_id', None)
                       or getattr(peer_r.peer_id, 'channel_id', None)
                       or getattr(peer_r.peer_id, 'chat_id', None))
                if uid:
                    recents_by_emoji.setdefault(emoji, []).append(uid)

            entry_reactions = []
            for r in reactions.results:
                emoji = _reaction_emoji(r.reaction)
                users_ids = recents_by_emoji.get(emoji, [])
                users = [await resolve_sender(u) for u in users_ids]
                entry_reactions.append({
                    'emoji': emoji,
                    'count': r.count,
                    'users': users,
                    'users_incomplete': r.count > len(users),
                })
            entry['reactions'] = entry_reactions

        messages_out.append(entry)

    return {
        'chat': {'id': chat_id, 'name': chat_name},
        'range': {
            'from': date_from.isoformat(sep=' ', timespec='seconds'),
            'to': date_to.isoformat(sep=' ', timespec='seconds'),
        },
        'exported_at': datetime.now().isoformat(sep=' ', timespec='seconds'),
        'message_count': len(messages_out),
        'messages': messages_out,
    }, None


async def disconnect_telegram():
    """Отключается от Telegram (выполняется в цикле telegram_loop)."""
    global client
    if client and client.is_connected():
        logging.info("Отключение от Telegram в выделенном цикле...")
        await client.disconnect()
        logging.info("Отключено.")
    client = None

async def _notify_new_message(event):
    """Сообщает веб-интерфейсу о новом сообщении.

    Обработчик обновляет локальное время собственной отправки и кладёт событие
    в шину, чтобы открытая вкладка подтянула сообщение сама. При активном
    кластере ставит отдельную задачу проверки участника/ответа; подтверждения
    прочтения, ответа и реакции из этого обработчика нет.

    Любое исключение гасится: падение обработчика не должно ронять клиент.
    """
    try:
        message = event.message
        outgoing = bool(getattr(message, 'out', False))
        from auto_chat_cycle import notify_chat
        notify_chat(event.chat_id, incoming=not outgoing, message_id=message.id)
        if outgoing:
            slow_mode.note_outgoing(client, event.chat_id, message)
        events.publish(
            'new_message',
            {
                'chat_id': event.chat_id,
                'message_id': message.id,
                'outgoing': outgoing,
                'preview': (getattr(message, 'message', '') or '')[:200],
                'date': message.date.strftime('%Y-%m-%d %H:%M:%S') if message.date else None,
            },
            chat_id=event.chat_id,
        )
        if not outgoing:
            # Кластер и разрозненный режим разбирают сообщение без подтверждения прочтения.
            import cluster_chatting
            cluster_chatting.notify(event)
            import scattered_chatting
            scattered_chatting.notify(event)
    except Exception as e:
        logging.error(f"Ошибка в обработчике нового сообщения: {e}", exc_info=True)


async def _notify_message_change(event):
    """Редактирование/удаление: только уведомление, без прочтения и Telegram-запросов."""
    events.publish('history_changed', {}, chat_id=getattr(event, 'chat_id', None))


async def cleanup_image_history_periodically():
    from settings_manager import get_chat_settings
    while client and client.is_connected():
        try: image_history.cleanup(get_chat_settings)
        except Exception: logging.exception('Не удалось очистить связи отправленных изображений.')
        await asyncio.sleep(60)


async def telegram_main_loop(api_id, api_hash, session_name, ready_event):
    global telegram_loop, client
    telegram_loop = asyncio.get_running_loop()
    logging.info(f"Цикл событий Telethon запущен: {telegram_loop}")

    client = await connect_telegram(api_id, api_hash, session_name)

    if client:
        logging.info(">>> Клиент готов к работе в режиме активных запросов.")

        asyncio.create_task(update_online_status_periodically(client))
        asyncio.create_task(cleanup_image_history_periodically())
        logging.info("Фоновая задача для поддержания статуса 'online' запущена.")

        client.add_event_handler(_notify_new_message, telethon_events.NewMessage())
        client.add_event_handler(_notify_message_change, telethon_events.MessageEdited())
        client.add_event_handler(_notify_message_change, telethon_events.MessageDeleted())
        logging.info("Подписка на новые сообщения включена (для живого обновления веб-интерфейса).")

        try:
            import calls
            await calls.register(client)
        except Exception:
            logging.exception("Не удалось поднять модуль звонков.")

        ready_event.set()
        await client.run_until_disconnected()
    else:
        logging.error("Не удалось подключиться к Telegram. Поток завершается.")
        ready_event.set()

    logging.info("Поток Telethon завершает работу.")

async def wait_for_chat_send_slot(chat_id, stop_event=None, progress=None, force_refresh=False):
    """Перед проверкой авто-режима ждёт фактического окончания текущего кулдауна."""
    if not client or not client.is_connected():
        return None, 'Telegram не подключён.'
    try:
        waited = await slow_mode.wait_until_ready(client, chat_id, stop_event, progress, force_refresh)
        return {'ready': True, 'waited': waited}, None
    except slow_mode.SendCancelled as error:
        return None, str(error)
    except Exception as error:
        logging.exception(f'Не удалось проверить кулдаун чата {chat_id}.')
        return None, f'Не удалось проверить кулдаун чата: {error}'


def run_in_telegram_loop(coro, timeout=60):
    """
    Выполняет корутину в цикле событий потока Telethon и возвращает результат.
    Блокирует вызывающий поток Flask до получения результата.
    """
    default_error_results = {
        'get_chats': ([], "Telegram event loop not available or not running."),
        'get_chat_info': (None, "Telegram event loop not available or not running."),
        'get_formatted_history': ([], "Telegram event loop not available or not running."),
        'send_telegram_message': (False, "Telegram event loop not available or not running."),
    }
    coro_name = getattr(coro, '__name__', 'unknown')

    if not telegram_loop or not telegram_loop.is_running():
        logging.error(f"{coro_name}: Цикл событий Telethon не запущен или недоступен.")
        return default_error_results.get(coro_name, (None, "Telegram event loop not available or not running."))

    global client
    if coro_name != 'connect_telegram':
        if not client or not client.is_connected():
             logging.warning(f"{coro_name}: Попытка выполнить задачу, когда клиент не подключен.")
             error_msg = "Telegram client is not connected."
             return default_error_results.get(coro_name, (None, error_msg))


    wait_state = {'paused_s': 0.0, 'waiting_since': None}
    async def tracked_send():
        token = slow_mode.bridge_wait_state.set(wait_state)
        try:
            return await coro
        finally:
            slow_mode.bridge_wait_state.reset(token)
    is_send = coro_name in {'send_telegram_message', 'send_sticker_by_codename', 'send_voice_message',
        'send_sticker_by_id', 'send_image_by_codename', 'send_images_with_caption', 'wait_for_chat_send_slot'}
    future = asyncio.run_coroutine_threadsafe(tracked_send() if is_send else coro, telegram_loop)
    try:
        if not is_send or timeout is None:
            return future.result(timeout=timeout)
        started = time.monotonic()
        while True:
            remaining = timeout - (time.monotonic() - started - slow_mode.paused_seconds(wait_state))
            if remaining <= 0:
                raise asyncio.TimeoutError()
            try:
                return future.result(timeout=min(1, remaining))
            except asyncio.TimeoutError:
                if future.done():
                    raise
    except asyncio.TimeoutError:
         logging.error(f"Операция '{coro_name}' в потоке Telethon заняла слишком много времени (>{timeout}s).")
         telegram_loop.call_soon_threadsafe(future.cancel)
         error_msg = f"Telegram operation '{coro_name}' timed out."
         return default_error_results.get(coro_name, (None, error_msg))
    except Exception as e:
        logging.exception(f"Ошибка при выполнении/получении результата '{coro_name}' из потока Telethon: {e}")
        error_msg = f"Error during '{coro_name}' execution in Telegram thread: {e}"
        return default_error_results.get(coro_name, (None, error_msg))
