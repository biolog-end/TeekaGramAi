"""Голосовые звонки P2P: Telegram ↔ ntgcalls ↔ Gemini Live.

Схема одного звонка:
    UpdatePhoneCall(Requested) ─► pytgcalls (handles signalling)
                                 ↓ ChatUpdate.INCOMING_CALL event
                                 → CallSession.accept()
                                 → play(user_id, ExternalMedia.AUDIO)
    пользователь говорит ──► StreamFrames(INCOMING, MICROPHONE)
                          → resample 48k→16k ─► ai_router.LiveStreamSession.send_audio
    Gemini Live отвечает ─► events(audio, 24k) ─► resample 24k→48k ─► буфер
                          → _pace_output: по 10 мс в реальном темпе ─► send_frame

Поток: pytgcalls живёт в том же event-loop, что и Telethon (telegram_main_loop).
Все изменения состояния идут через asyncio-таски этого же loop. Flask дёргает
операции через run_in_telegram_loop (как и всё остальное в проекте).

Регистрация: `register(client)` вызывается из `telegram_main_loop` сразу после
`connect_telegram`. Если ntgcalls/pytgcalls не импортируется - модуль остаётся в
состоянии `AVAILABLE=False`, функциональность в UI деградирует.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import threading
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import gcd
from typing import Any

import ai_router
import app_state
import events
import settings_manager
from instance_paths import private_path

# --- Опциональная зависимость: ntgcalls/pytgcalls -----------------------------
AVAILABLE = False
IMPORT_ERROR = ''
try:
    from pytgcalls import PyTgCalls
    from pytgcalls.exceptions import NoActiveGroupCall
    from pytgcalls.types import (ChatUpdate, Direction, Device, Frame,
                                 GroupCallParticipant, MediaStream, StreamFrames,
                                 CallConfig, GroupCallConfig, UpdatedGroupCallParticipant)
    from pytgcalls.types.stream.external_media import ExternalMedia
    from pytgcalls.types.stream.record_stream import RecordStream
    from pytgcalls.types.raw.audio_parameters import AudioParameters
    from pytgcalls.types.raw.video_parameters import VideoParameters
    # py-tgcalls определяет библиотеку по `obj.__class__.__module__.split('.')[0]`.
    # Наш клиент - SlowModeClient (unix: модуль 'slow_mode'), и такая проверка
    # падает с InvalidMTProtoClient. Патчим - обходим MRO в поисках telethon.
    from pytgcalls.mtproto.bridged_client import BridgedClient as _BridgedClient
    _original_package_name = _BridgedClient.package_name

    @staticmethod
    def _package_name_mro(obj):
        for cls in obj.__class__.__mro__:
            top = str(cls.__module__).split('.')[0]
            if top in ('telethon', 'pyrogram'):
                return top
        return _original_package_name(obj)
    _BridgedClient.package_name = _package_name_mro
    AVAILABLE = True
except ImportError as exc:
    PyTgCalls = ChatUpdate = Direction = Device = Frame = None  # type: ignore
    GroupCallParticipant = MediaStream = StreamFrames = CallConfig = GroupCallConfig = None  # type: ignore
    UpdatedGroupCallParticipant = ExternalMedia = AudioParameters = VideoParameters = RecordStream = None  # type: ignore
    NoActiveGroupCall = None  # type: ignore
    IMPORT_ERROR = str(exc)

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_OK = True
except ImportError:
    Image = ImageDraw = ImageFont = None  # type: ignore
    PIL_OK = False

try:
    import numpy as np
    from scipy.signal import firwin, lfilter
    NUMPY_OK = True
except ImportError:
    np = firwin = lfilter = None  # type: ignore
    NUMPY_OK = False
    if AVAILABLE:
        AVAILABLE = False
        IMPORT_ERROR = 'numpy/scipy не установлены (нужны для ресемплинга PCM).'

try:
    import ai_router
    from google.genai import types as genai_types
    AI_ROUTER_OK = True
except ImportError:
    ai_router = genai_types = None  # type: ignore
    AI_ROUTER_OK = False

# --- Константы ----------------------------------------------------------------
TG_SAMPLE_RATE = 48000
GEMINI_IN_SAMPLE_RATE = 16000
GEMINI_OUT_SAMPLE_RATE = 24000
FRAME_MS = 10  # ntgcalls и отдаёт, и принимает аудио фреймами ровно по 10 мс
TG_FRAME_SIZE_SAMPLES = TG_SAMPLE_RATE * FRAME_MS // 1000  # 480
TG_FRAME_BYTES = TG_FRAME_SIZE_SAMPLES * 2  # PCM16 mono
GEMINI_IN_FRAME_SIZE_SAMPLES = GEMINI_IN_SAMPLE_RATE * FRAME_MS // 1000  # 160
MAX_CATCHUP_FRAMES = 10  # после более долгого простоя loop'а не догоняем пачкой
# Речь собеседника в PCM после шумодава телефона: слоги ~1000+ RMS, тишина и эхо бота < 150.
# Дефолт для calls_speech_rms (переопределяется per-chat в настройках).
DEFAULT_SPEECH_RMS = 300
DEFAULT_GROUP_SPEECH_RMS = 450
SPEECH_GAP_MS = 200  # паузы между слогами короче этого не обрывают фразу
NOISE_GATE_HANGOVER_MS = 300  # держим шумодав открытым после слога, чтобы не резать окончания слов
FADE_SAMPLES = TG_SAMPLE_RATE * 150 // 1000
VIDEO_OUT_WIDTH = 640
VIDEO_OUT_HEIGHT = 360
VIDEO_OUT_FPS = 5
VIDEO_IN_MAX_DIM = 768
VIDEO_IN_JPEG_QUALITY = 75
DEFAULT_VIDEO_FPS = 1.0

DEFAULT_PHONE_PROMPT = settings_manager.DEFAULT_PHONE_PROMPT
DEFAULT_GROUP_CALL_PROMPT = settings_manager.DEFAULT_GROUP_CALL_PROMPT
DEFAULT_HANG_UP_PROMPT = settings_manager.DEFAULT_HANG_UP_PROMPT
HANG_UP_TOOL = 'hang_up'
HANG_UP_PAUSE_S = 0.8  # после последнего фрейма прощания, чтобы оно не оборвалось на полуслове
HANG_UP_LIMIT_S = 15.0

# --- Константы по умолчанию для настроек --------------------------------------
DEFAULT_LIVE_MODEL = ai_router.DEFAULT_LIVE_MODEL
DEFAULT_CALLS_SETTINGS = {
    'calls_enabled': False,
    'voice_name': 'Puck',
    'calls_live_model': DEFAULT_LIVE_MODEL,
    'calls_video_enabled': True,
    'calls_outgoing_video': False,
    'calls_video_fps': DEFAULT_VIDEO_FPS,
    'calls_duplex_thinking_level': 'medium',
    'calls_duplex_proactive_video': True,
    'calls_duplex_proactive_audio': True,
    'calls_phone_prompt': DEFAULT_PHONE_PROMPT,
    'calls_hang_up_prompt': DEFAULT_HANG_UP_PROMPT,
    'calls_save_recording': True,
    'calls_memory_log': True,
    'calls_memory_transcript': True,
    'calls_memory_summary_prompt': settings_manager.DEFAULT_CALL_SUMMARY_PROMPT,
    'calls_max_duration_s': 300,
    'calls_silence_timeout_s': 30,
    'calls_silence_nudge_s': 0,
    'calls_silence_nudge_text': '...',
    'calls_history_recent_messages': 20,
    'calls_speech_rms': DEFAULT_SPEECH_RMS,
    'group_calls_auto_join': False,
    'group_calls_auto_start': False,
    'group_calls_video_enabled': True,
    'group_calls_identify_speakers': True,
    'group_calls_prompt': DEFAULT_GROUP_CALL_PROMPT,
    'group_calls_speech_rms': DEFAULT_GROUP_SPEECH_RMS,
    'group_calls_noise_gate': True,
    'group_calls_reply_pause_ms': 900,
    'group_calls_barge_in_ms': 600,
    'group_calls_vad_sensitivity': 'low',
    'group_calls_max_duration_s': 1800,
    'group_calls_silence_timeout_s': 0,
    'group_calls_silence_nudge_s': 0,
}

# --- Хранилище ----------------------------------------------------------------
_pytg_app = None  # type: Any
_pytg_started = False
_sessions: dict[int, 'CallSession'] = {}  # chat_id (= user_id для P2P) → session
_lock = threading.Lock()
# private_path() сам префиксит `data/` → имя папки короткое, иначе получается
# `data/data/calls`. То же самое - для managed-инстансов (`data/instances/<id>/calls`).
CALLS_DIR = 'calls'


# ---------------------------------------------------------------------------
# Публичное API (вызывается из telegram_main_loop, web_routes и bot_logic)
# ---------------------------------------------------------------------------

def is_available():
    """Можно ли вообще поднимать звонок в этом инстансе."""
    return AVAILABLE and NUMPY_OK and AI_ROUTER_OK


def unavailable_reason():
    """Что сказать пользователю, если is_available() == False."""
    if not AVAILABLE:
        return f'ntgcalls/pytgcalls не установлен: {IMPORT_ERROR}'
    if not NUMPY_OK:
        return 'numpy/scipy не установлены (нужны для ресемплинга PCM).'
    if not AI_ROUTER_OK:
        return 'ai_router не установлен.'
    return ''


async def register(telethon_client):
    """Поднять PyTgCalls поверх существующего Telethon-клиента. Вызывается из telegram_main_loop."""
    global _pytg_app, _pytg_started
    if not is_available():
        logging.warning(f'[calls] Звонки отключены: {unavailable_reason()}')
        return False
    if _pytg_started:
        return True
    try:
        _pytg_app = PyTgCalls(telethon_client)
        _install_handlers(_pytg_app)
        _install_telethon_speaker_hook(telethon_client)
        _guard_outgoing(_pytg_app)
        await _pytg_app.start()
        _pytg_started = True
        logging.info('[calls] PyTgCalls запущен, звонки активны.')
        return True
    except Exception:
        logging.exception('[calls] Не удалось запустить PyTgCalls.')
        _pytg_app = None
        return False


def get_state(chat_id):
    """Снимок состояния звонка этого чата для UI."""
    with _lock:
        session = _sessions.get(int(chat_id))
    if session is None:
        return {'status': 'idle', 'chat_id': int(chat_id)}
    return session.snapshot()


def list_active():
    """Все активные звонки - для index-страницы."""
    with _lock:
        return [s.snapshot() for s in _sessions.values()]


ALARM_CHARACTER = {
    'name': 'Teekabot',
    'personality_prompt': (
        'Тебя зовут Teekabot (произносится «Тёкабот»), на вопрос кто ты - называй себя только так. '
        'Ты - будильник-напоминалка. Звонишь, только чтобы громко и энергично прокричать '
        'напоминание. Говоришь коротко, почти дословно повторяешь текст напоминания, без '
        'лишних вступлений. Если человек отвечает - подтверди и попрощайся.'),
}
ALARM_VOICE = 'Zephyr'


def reminder_call_profile(settings, character_data, speaker, reason):
    """Настройки, персонаж и первая реплика для звонка-напоминания.

    speaker: 'character' - персонаж чата (если есть), иначе 'alarm'. Возвращает
    (settings, character_data, opening, used_speaker)."""
    reason = (reason or '').strip() or 'Таймер прошёл!'
    # Напоминание не оставляет следов: ни строки в памяти персонажа, ни транскрипта в истории чата.
    quiet = dict(settings, calls_memory_log=False, calls_save_recording=False, calls_save_artifacts=False)
    if speaker == 'character' and character_data:
        opening = (f'Ты набрал этому человеку сам, чтобы напомнить: «{reason}». '
                   'Сразу громко и эмоционально скажи это в своём стиле, одно-два предложения.')
        return quiet, character_data, opening, 'character'

    alarm_settings = dict(quiet, voice_name=ALARM_VOICE, calls_phone_prompt='', calls_max_duration_s=60)
    opening = (f'Коротко скажи, что это Teekabot, и громко прокричи напоминание, почти дословно: '
               f'«{reason}». Повтори его дважды.')
    return alarm_settings, ALARM_CHARACTER, opening, 'alarm'


def reminder_audio(settings, speaker, reason):
    """Заранее озвученное напоминание (TTS, без Live): PCM 48k mono, текст звучит дважды."""
    reason = (reason or '').strip() or 'Таймер прошёл!'
    style = 'громко и энергично, как будильник' if speaker == 'alarm' else None
    result = ai_router.speak(f'{reason}! Повторяю: {reason}!', voice=settings.get('voice_name') or ALARM_VOICE,
                             style=style, chain=True, format='pcm')
    return _StreamResampler(result.sample_rate, TG_SAMPLE_RATE).process(result.pcm)


async def start_outgoing_async(chat_id, settings, character_data, peer_name='', opening='', playback_pcm=b'',
                               video=False):
    """Инициировать исходящий звонок (P2P) или войти в групповой голосовой чат. Возвращает (ok, error).

    opening - первая инструкция Live-модели после соединения вместо стандартного «представься».
    playback_pcm - вместо Live проиграть готовую запись (PCM 48k) и положить трубку.
    video - для P2P-звонка включить исходящую камеру бота (Telegram видеозвонок)."""
    if not is_available():
        return False, unavailable_reason()
    chat_id = int(chat_id)
    with _lock:
        if chat_id in _sessions:
            return False, 'Для этого чата уже идёт звонок.'
    if chat_id == 0:
        return False, 'Некорректный ID чата.'
    direction = 'group' if chat_id < 0 else 'outgoing'
    try:
        session = CallSession(chat_id=chat_id, direction=direction, peer_name=peer_name,
                              settings=settings, character_data=character_data, opening=opening,
                              playback_pcm=playback_pcm, video=bool(video) and chat_id > 0)
        with _lock:
            _sessions[chat_id] = session
        await session.start()
        if session._start_error:
            return False, session._start_error
        return True, None
    except Exception as exc:
        logging.exception('[calls] start_outgoing failed')
        with _lock:
            _sessions.pop(chat_id, None)
        return False, str(exc)


async def discard_async(chat_id, reason='user'):
    """Положить трубку или выйти из группового голосового чата. Вызывается из UI."""
    chat_id = int(chat_id)
    with _lock:
        session = _sessions.get(chat_id)
    if session is None:
        # Если сессия уже исчезла, но py-tgcalls всё ещё держит групповой войс - пробуем выйти напрямую.
        if chat_id < 0 and _pytg_app is not None:
            try:
                await _pytg_app.leave_call(chat_id, close=False)
                return True, None
            except Exception:
                pass
        return False, 'Нет активного звонка.'
    await session.close(reason)
    return True, None


# ---------------------------------------------------------------------------
# Внутренняя кухня
# ---------------------------------------------------------------------------

def _install_handlers(app):
    """Подвешивает обработчики ChatUpdate, UpdatedGroupCallParticipant и StreamFrames."""

    @app.on_update()
    async def _on_update(client, update):
        try:
            if isinstance(update, ChatUpdate):
                await _on_chat_update(update)
            elif UpdatedGroupCallParticipant is not None and isinstance(update, UpdatedGroupCallParticipant):
                await _on_participant_update(update)
            elif isinstance(update, StreamFrames):
                _on_stream_frames(update)
        except Exception:
            logging.exception('[calls] handler failed')


def _install_telethon_speaker_hook(telethon_client):
    """Слушает сырые UpdateGroupCallParticipants в Telethon ради поля active_date.

    py-tgcalls кэширует участников и не пробрасывает обновления, где сменился только
    active_date (момент речи). Хук нужен как точный фолбэк, если ntgcalls отдаёт
    смешанный аудиопоток с ssrc=0."""
    try:
        from telethon import events as tg_events
        from telethon.tl.types import UpdateGroupCallParticipants
    except Exception:
        return

    @telethon_client.on(tg_events.Raw(types=(UpdateGroupCallParticipants,)))
    async def _on_raw_group_participants(update):
        try:
            with _lock:
                group_sessions = [s for s in _sessions.values() if s.is_group and not s._closed]
            if not group_sessions:
                return
            call_id = getattr(getattr(update, 'call', None), 'id', None)
            target_chat_id = None
            if call_id is not None and _pytg_app is not None:
                try:
                    target_chat_id = _pytg_app._app._cache.get_chat_id(call_id)
                except Exception:
                    target_chat_id = None
            targets = ([s for s in group_sessions if s.chat_id == target_chat_id]
                       if target_chat_id is not None else (group_sessions if len(group_sessions) == 1 else []))
            for session in targets:
                await session.on_raw_participants(getattr(update, 'participants', None) or ())
        except Exception:
            logging.debug('[calls] raw group participants hook failed', exc_info=True)


async def _on_participant_update(update):
    """Участник группового войс-чата зашёл, вышел или изменил микрофон/ssrc."""
    with _lock:
        session = _sessions.get(update.chat_id)
    if session is None or not session.is_group or session._closed:
        return
    await session.on_participant_update(update.action, update.participant)


class _IncomingGone(Exception):
    """Входящий сбросили раньше, чем бот взял трубку."""


def _guard_outgoing(app):
    """Набирать номер можно только из нашей исходящей сессии.

    Если входящий сбросили, пока бот брал трубку, py-tgcalls уже стёр запись о
    нём, и play() идёт по ветке исходящего - бот сам перезванивает собеседнику."""
    original = app._app.request_call

    async def request_call(user_id, *args, **kwargs):
        with _lock:
            session = _sessions.get(user_id)
        if session is None or session.direction != 'outgoing' or session._closed:
            raise _IncomingGone(user_id)
        return await original(user_id, *args, **kwargs)

    app._app.request_call = request_call


async def _on_chat_update(update):
    """Диспетчер ChatUpdate: входящий звонок, приглашение в групповой войс, завершение."""
    chat_id = update.chat_id
    status = update.status

    if status == ChatUpdate.Status.INCOMING_CALL:
        logging.info(f'[calls] входящий звонок от {chat_id}')
        await _handle_incoming(chat_id)
    elif status == ChatUpdate.Status.INVITED_VOICE_CHAT:
        logging.info(f'[calls] приглашение в групповой войс-чат {chat_id}')
        await _handle_group_invite(chat_id, getattr(update, 'action', None))
    elif status & ChatUpdate.Status.LEFT_CALL:
        if status & ChatUpdate.Status.CLOSED_VOICE_CHAT:
            reason, label = 'voice_chat_closed', 'CLOSED_VOICE_CHAT'
        elif status & ChatUpdate.Status.KICKED:
            reason, label = 'kicked', 'KICKED'
        elif status & ChatUpdate.Status.LEFT_GROUP:
            reason, label = 'left_group', 'LEFT_GROUP'
        else:
            busy = ' - занято' if status & ChatUpdate.Status.BUSY_CALL else ''
            reason, label = 'remote_discard', f'DISCARDED{busy}'
        logging.info(f'[calls] звонок в {chat_id} завершён ({label})')
        with _lock:
            session = _sessions.get(chat_id)
        if session is not None:
            await session.close(reason)


async def _handle_group_invite(chat_id, action=None):
    """Автоматический вход в групповой войс-чат по приглашению, если включено в настройках."""
    if chat_id >= 0:
        return
    try:
        import telegram_utils
        invited_users = getattr(action, 'users', None)
        if invited_users and telegram_utils.my_id and telegram_utils.my_id not in invited_users:
            return
    except Exception:
        pass
    settings = settings_manager.get_chat_settings(chat_id)
    if not settings.get('group_calls_auto_join'):
        return
    character_id = settings.get('active_character_id')
    if not character_id:
        logging.warning(f'[calls] {chat_id}: не выбран персонаж, приглашение в войс проигнорировано.')
        return
    import character_utils
    character_data = character_utils.get_character(character_id)
    if not character_data:
        logging.warning(f'[calls] {chat_id}: персонаж {character_id} не найден.')
        return
    peer_name = await _peer_name(chat_id)
    with _lock:
        if chat_id in _sessions:
            return
        session = CallSession(chat_id=chat_id, direction='group', peer_name=peer_name,
                              settings=settings, character_data=character_data)
        _sessions[chat_id] = session
    try:
        await session.start()
    except Exception:
        logging.exception('[calls] failed to join invited group voice chat')
        with _lock:
            _sessions.pop(chat_id, None)


async def _handle_incoming(chat_id):
    """Решить, брать ли трубку, и собрать CallSession."""
    settings = settings_manager.get_chat_settings(chat_id)
    # «Принимать от всех» живёт в каскаде настроек и перекрывает чатовую галочку:
    # сохранив её «как дефолт», пользователь включает приём со всех незнакомых чатов.
    if not settings.get('calls_enabled') and not settings.get('calls_accept_from_all'):
        logging.info(f'[calls] {chat_id}: calls_enabled=False, трубку не берём.')
        return
    character_id = settings.get('active_character_id')
    if not character_id:
        logging.warning(f'[calls] {chat_id}: не выбран персонаж, звонок проигнорирован.')
        return
    import character_utils
    character_data = character_utils.get_character(character_id)
    if not character_data:
        logging.warning(f'[calls] {chat_id}: персонаж {character_id} не найден.')
        return

    peer_name = await _peer_name(chat_id)
    if not await _decision_answers(chat_id, settings, character_data, peer_name):
        logging.info(f'[calls] {chat_id}: Decision решил не брать трубку.')
        return
    with _lock:
        if chat_id in _sessions:
            logging.warning(f'[calls] {chat_id}: уже есть активный звонок, игнор.')
            return
        session = CallSession(chat_id=chat_id, direction='incoming', peer_name=peer_name,
                              settings=settings, character_data=character_data)
        _sessions[chat_id] = session
    try:
        await session.start()
    except Exception:
        logging.exception('[calls] failed to answer incoming call')
        with _lock:
            _sessions.pop(chat_id, None)


async def _decision_answers(chat_id, settings, character_data, peer_name):
    """Брать ли трубку по решению Decision; выключено или без решения - брать."""
    import decision_gate
    if not decision_gate.setting(settings, 'decision_call_check'):
        return True
    import telegram_utils
    name = character_data.get('name') or 'Персонаж'
    conversation = ''
    try:
        limit = decision_gate.context_limit(settings) \
            or int(settings.get('num_messages_to_fetch', 20) or 20)
        conversation = await _fetch_recent(telegram_utils.client, chat_id, limit)
        conversation = re.sub(r'(?m)^ты( \(голосовое\))?:', lambda m: f'{name}{m.group(1) or ""}:',
                              conversation)
    except Exception as exc:
        logging.warning(f'[calls] {chat_id}: история для Decision недоступна: {exc}')
    # decide() - блокирующий HTTP, а мы внутри Telethon-loop.
    return await asyncio.get_running_loop().run_in_executor(
        None, decision_gate.answer_call, settings, character_data, peer_name or 'Собеседник',
        conversation)


async def _peer_name(chat_id):
    try:
        import telegram_utils
        if telegram_utils.client:
            entity = await telegram_utils.client.get_entity(chat_id)
            title = getattr(entity, 'title', None)
            if title:
                return str(title)
            return ((getattr(entity, 'first_name', '') or '') + ' ' + (getattr(entity, 'last_name', '') or '')).strip()
    except Exception:
        pass
    return ''


_logged_stream_shape = False  # лог первого StreamFrames: direction/device/размер


def _mix_incoming_frames(frames):
    """Смешивает одновременные 10-мс фреймы разных участников группового войса в один PCM16 поток.

    Если в пакете один фрейм (P2P или один говорящий) - отдаёт его напрямую без копирования.
    Если несколько фреймов с одним ssrc (догон очереди) - отдаёт по порядку.
    Если несколько разных ssrc (одновременно говорят несколько человек) - микширует по слотам
    с ограничением int16, сохраняя реальный темп времени."""
    valid = [f for f in (frames or ()) if getattr(f, 'frame', None)]
    if len(valid) <= 1:
        return [f.frame for f in valid]
    by_ssrc = {}
    for frame in valid:
        by_ssrc.setdefault(getattr(frame, 'ssrc', 0), []).append(frame.frame)
    if len(by_ssrc) <= 1:
        return [f.frame for f in valid]
    queues = list(by_ssrc.values())
    slots = max(len(q) for q in queues)
    mixed = []
    for idx in range(slots):
        chunks = [q[idx] for q in queues if idx < len(q)]
        if len(chunks) == 1:
            mixed.append(chunks[0])
            continue
        max_samples = max(len(c) // 2 for c in chunks)
        if max_samples == 0:
            continue
        acc = np.zeros(max_samples, dtype=np.int32)
        for chunk in chunks:
            arr = np.frombuffer(chunk, dtype=np.int16)
            acc[:len(arr)] += arr
        mixed.append(np.clip(acc, -32768, 32767).astype(np.int16).tobytes())
    return mixed


def _on_stream_frames(update):
    """Приходит из потока pytgcalls - толкаем в сессию.

    В pytgcalls Direction.INCOMING = StreamMode.PLAYBACK - то, что
    «проигрывалось бы в твоём устройстве», т.е. голос собеседника/участников. Device может
    быть и MICROPHONE, и SPEAKER (зависит от того, как ядро маркирует поток).
    Берём любое Incoming-аудио, отфильтровываем свои исходящие (OUTGOING)
    и видео (CAMERA/SCREEN).
    """
    global _logged_stream_shape
    if not _logged_stream_shape and update.frames:
        _logged_stream_shape = True
        logging.info(f'[calls] первый StreamFrames: direction={update.direction} '
                     f'device={update.device} frames={len(update.frames)} '
                     f'first_ssrc={getattr(update.frames[0], "ssrc", None)} '
                     f'first_size={len(update.frames[0].frame)}')
    if update.direction != Direction.INCOMING:
        return
    with _lock:
        session = _sessions.get(update.chat_id)
    if session is None:
        return
    if update.device in (Device.CAMERA, Device.SCREEN):
        if update.frames:
            stream_id = 'screen' if update.device == Device.SCREEN else 'camera'
            session.on_user_video_frame(update.frames[-1], stream_id=stream_id)
        return
    if session.is_group:
        session.detect_frame_speaker(update.frames)
    for pcm in _mix_incoming_frames(update.frames):
        session.on_user_pcm(pcm)


# ---------------------------------------------------------------------------
# Сессия одного звонка
# ---------------------------------------------------------------------------

@dataclass
class CallSession:
    """Одна голосовая сессия (P2P-звонок или групповой войс-чат) - жизненный цикл от start() до close()."""
    chat_id: int
    direction: str  # 'incoming' | 'outgoing' | 'group'
    peer_name: str
    settings: dict
    character_data: dict
    call_id: int = field(default_factory=lambda: int(time.time() * 1000))
    started_at: float = 0.0
    ended_at: float = 0.0
    status: str = 'ringing'  # ringing → active → ended
    ended_reason: str = ''
    _transcript: list = field(default_factory=list)
    _row_open: bool = False  # следующий кусок той же роли дописывается в последнюю строку
    _wav_frames: list = field(default_factory=list)  # 48k mono PCM бота
    _wav_user_frames: list = field(default_factory=list)  # 48k mono PCM собеседника
    _out_pcm: bytearray = field(default_factory=bytearray)  # речь Gemini 48k, ждёт пейсера
    _out_pushed_at: float = 0.0
    _turn_open: bool = False  # Gemini ещё присылает звук текущей реплики
    _cut: bool = False  # бота перебили: остаток этой реплики выбрасываем
    _speech_ms: int = 0  # сколько собеседник говорит без паузы
    _gap_ms: int = 0
    _gate_hangover_ms: int = 0  # сколько ещё держать открытым шумодав после слога
    _resample_in: Any = field(default_factory=lambda: _StreamResampler(TG_SAMPLE_RATE, GEMINI_IN_SAMPLE_RATE))
    _resample_out: Any = field(default_factory=lambda: _StreamResampler(GEMINI_OUT_SAMPLE_RATE, TG_SAMPLE_RATE))
    _live_session: Any = None
    _event_loop: Any = None
    _consumer_task: Any = None
    _watchdog_task: Any = None
    _pacer_task: Any = None
    _video_pacer_task: Any = None
    _hang_up_task: Any = None
    _last_voice_activity: float = 0.0  # последняя реальная речь собеседника (или обычный ответ бота)
    _last_turn_activity: float = 0.0   # любая активность реплик (включая пинг тишины)
    _nudge_in_progress: bool = False   # бот отвечает на пинг тишины, собеседник ещё не говорил
    _watchdog_poll_s: float = 0.5
    _start_error: str = ''
    _closed: bool = False
    _audio_in_bytes: int = 0   # сколько PCM прилетело от собеседника (0 - тишина)
    _audio_out_bytes: int = 0  # сколько PCM отправили в звонок (0 - Gemini молчит)
    _video_frames_in: int = 0  # сколько кадров видео отправлено в Live-модель
    _last_video_in_at: float = 0.0
    _last_video_stream: str = ''
    _last_video_sent_mono: dict = field(default_factory=dict)
    _video_encoding: bool = False
    _logged_in: bool = False
    _logged_out: bool = False
    _logged_video_in: bool = False
    _reconnect_attempts: int = 0
    # Различение участников в групповом войс-чате (ssrc ↔ user_id ↔ имя).
    _ssrc_to_uid: dict = field(default_factory=dict)
    _uid_to_name: dict = field(default_factory=dict)
    _participant_uids: set = field(default_factory=set)
    _unmuted_uids: set = field(default_factory=set)
    _active_speaker_uid: int | None = None
    _active_speaker_name: str = ''
    _raw_active_uid: int | None = None
    _raw_active_at: float = 0.0
    _last_announced_uid: int | None = None
    _last_announced_at: float = 0.0
    _last_roster_refresh_at: float = 0.0
    opening: str = ''
    playback_pcm: bytes = b''
    video: bool = False

    @property
    def is_group(self) -> bool:
        return self.chat_id < 0

    @property
    def is_duplex(self) -> bool:
        model = self.settings.get('calls_live_model') or DEFAULT_LIVE_MODEL
        return bool(ai_router is not None and ai_router.is_duplex_model(model))

    @property
    def video_enabled(self) -> bool:
        key = 'group_calls_video_enabled' if self.is_group else 'calls_video_enabled'
        val = self.settings.get(key)
        return True if val is None else bool(val)

    def _cfg(self, name, default):
        """Читает group_calls_<name> в групповых войс-чатах и calls_<name> в обычных звонках."""
        prefix = 'group_calls_' if self.is_group else 'calls_'
        value = self.settings.get(prefix + name)
        return default if value is None else value

    def snapshot(self):
        duration = self.ended_at - self.started_at if self.ended_at else time.time() - self.started_at if self.started_at else 0.0
        receiving_video = bool(self._last_video_in_at and time.time() - self._last_video_in_at < 5.0)
        return {
            'status': self.status,
            'chat_id': self.chat_id,
            'is_group': self.is_group,
            'is_duplex': self.is_duplex,
            'direction': self.direction,
            'peer_name': self.peer_name.strip() or f'ID {self.chat_id}',
            'duration_s': int(duration) if duration > 0 else 0,
            'voice': self.settings.get('voice_name', 'Puck'),
            'model': self.settings.get('calls_live_model', DEFAULT_LIVE_MODEL),
            'call_id': self.call_id,
            'ended_reason': self.ended_reason,
            'active_speaker': self._active_speaker_name if self.is_group else '',
            'participants_count': len(self._participant_uids) if self.is_group else 0,
            'video_enabled': self.video_enabled,
            'outgoing_video': bool(self.video),
            'receiving_video': receiving_video,
            'video_stream': self._last_video_stream if receiving_video else '',
            'video_frames_in': self._video_frames_in,
        }

    async def start(self):
        """Принять звонок (incoming), набрать (outgoing) или войти в групповой войс-чат (group)."""
        self.started_at = time.time()
        self._last_voice_activity = self.started_at
        self._last_turn_activity = self.started_at
        self._event_loop = asyncio.get_running_loop()

        outgoing_opening = (
            self.opening or
            'Ты набрал этому человеку сам. Представься и объясни коротко, '
            'зачем позвонил - в своём стиле, одно-два предложения.'
        ) if self.direction == 'outgoing' else ''

        # Собираем контекст до play(): мы уже в telegram_loop, iter_messages
        # должен быть await-ом, иначе run_coroutine_threadsafe → deadlock самого
        # себя на 10 с, звонящий успевает положить трубку → CallDeclined.
        if not self.playback_pcm:
            recent_history = await self._fetch_recent_history()
            if self._closed:  # сбросили, пока собирали контекст
                return

            build_kwargs = {'peer_name': self.peer_name}
            if outgoing_opening and self.is_duplex:
                build_kwargs['opening'] = outgoing_opening
            self._live_session = _build_live_session(self.chat_id, self.settings,
                                                     self.character_data, recent_history,
                                                     **build_kwargs)
            self._live_session.start()
            self._consumer_task = asyncio.create_task(self._consume_live_events())

        audio_params = AudioParameters(bitrate=TG_SAMPLE_RATE, channels=1)
        use_outgoing_video = bool(self.video and not self.is_group and ExternalMedia is not None and VideoParameters is not None)
        if use_outgoing_video:
            video_params = VideoParameters(width=VIDEO_OUT_WIDTH, height=VIDEO_OUT_HEIGHT, frame_rate=VIDEO_OUT_FPS)
            media = MediaStream(media_path=ExternalMedia.AUDIO | ExternalMedia.VIDEO,
                                audio_parameters=audio_params, video_parameters=video_params)
        else:
            media = MediaStream(media_path=ExternalMedia.AUDIO, audio_parameters=audio_params)
        call_config = (GroupCallConfig(auto_start=bool(self.settings.get('group_calls_auto_start', False)))
                       if self.is_group else CallConfig(timeout=60))
        try:
            await _pytg_app.play(self.chat_id, media, config=call_config)
        except _IncomingGone:
            logging.info(f'[calls] {self.chat_id}: входящий сбросили до ответа - не перезваниваем.')
            await self.close('missed')
            return
        except Exception as exc:
            if NoActiveGroupCall is not None and isinstance(exc, NoActiveGroupCall):
                self._start_error = 'В этой группе сейчас нет активного голосового чата.'
                logging.info(f'[calls] {self.chat_id}: нет активного голосового чата.')
                await self.close('no_active_group_call')
                return
            self._start_error = str(exc) or 'Не удалось подключиться к голосовому звонку.'
            logging.exception(f'[calls] play() упал на chat {self.chat_id}')
            await self.close('error')
            return

        self.status = 'active'
        # Тишина считается от соединения: гудки исходящего - не молчание собеседника.
        now = time.time()
        self._last_voice_activity = now
        self._last_turn_activity = now
        self._watchdog_task = asyncio.create_task(self._watchdog())
        self._pacer_task = asyncio.create_task(self._pace_output())
        if use_outgoing_video:
            self._video_pacer_task = asyncio.create_task(self._pace_video_output())

        # play() настраивает только StreamMode.CAPTURE (наш исходящий поток).
        # Чтобы ядро начало отдавать нам входящий PCM (и видео камеры/экрана, если
        # собеседник включит видео) - включаем StreamMode.PLAYBACK через record().
        try:
            if self.video_enabled:
                try:
                    await _pytg_app.record(self.chat_id, RecordStream(
                        audio=True, audio_parameters=audio_params, camera=True, screen=True))
                    logging.info(f'[calls] запись входящего аудио+видео включена для {self.chat_id}')
                except Exception:
                    logging.warning(f'[calls] record(audio+video) не удался для {self.chat_id}, переключаюсь на аудио',
                                    exc_info=True)
                    await _pytg_app.record(self.chat_id, RecordStream(audio=True, audio_parameters=audio_params))
                    logging.info(f'[calls] запись входящего аудио включена для {self.chat_id}')
            else:
                await _pytg_app.record(self.chat_id, RecordStream(audio=True, audio_parameters=audio_params))
                logging.info(f'[calls] запись входящего включена для {self.chat_id}')
        except Exception:
            logging.exception(f'[calls] record() упал на chat {self.chat_id} - бот не услышит собеседника')

        if self._closed:  # сбросили, пока включали запись
            return
        if self.is_group and self.settings.get('group_calls_identify_speakers', True):
            await self._refresh_participants(announce_roster=True)
        self._publish_event()
        logging.info(f'[calls] звонок {self.chat_id} активен ({self.direction}, '
                     f'model={self.settings.get("calls_live_model", DEFAULT_LIVE_MODEL)}, '
                     f'video_in={self.video_enabled}, video_out={use_outgoing_video})')

        if self.playback_pcm:
            self._out_pcm.extend(self.playback_pcm)
            self._out_pushed_at = time.perf_counter()
            self._consumer_task = asyncio.create_task(self._hang_up_after_playback())
        # Для исходящего P2P нужно, чтобы бот сам представился - иначе человек возьмёт
        # трубку и услышит тишину. Для Duplex 1 это уже зашито в system_instruction.
        elif self.direction == 'outgoing' and getattr(self._live_session, 'supports_text_input', True):
            try:
                self._live_session.send_text(outgoing_opening)
            except Exception:
                logging.warning('[calls] не удалось послать стартовую реплику Live-сессии', exc_info=True)

    async def _hang_up_after_playback(self):
        while self._out_pcm and not self._closed:
            await asyncio.sleep(0.2)
        await asyncio.sleep(1.0)
        await self.close('played')

    async def _hang_up_after_goodbye(self):
        """Модель вызвала hang_up: прощание пришло до вызова - доигрываем его и кладём трубку."""
        deadline = time.perf_counter() + HANG_UP_LIMIT_S
        while not self._closed and time.perf_counter() < deadline:
            if not self._out_pcm and time.perf_counter() - self._out_pushed_at >= HANG_UP_PAUSE_S:
                break
            await asyncio.sleep(0.1)
        await self.close('bot_hung_up')

    async def _fetch_recent_history(self):
        """Короткая выжимка последних сообщений для системного промпта.

        0 - наследовать общий лимит истории чата (`num_messages_to_fetch`),
        отдельного «нет истории» нет: звонков без контекста чата не бывает."""
        limit = int(self.settings.get('calls_history_recent_messages') or 0)
        if limit <= 0:
            limit = int(self.settings.get('num_messages_to_fetch', 20) or 20)
        try:
            import telegram_utils
            client = telegram_utils.client
            if client is None:
                return ''
            return await _fetch_recent(client, self.chat_id, limit)
        except Exception:
            logging.debug('[calls] recent history failed', exc_info=True)
            return ''

    def _own_uid(self):
        try:
            import telegram_utils
            return telegram_utils.my_id
        except Exception:
            return None

    async def _resolve_user_name(self, uid: int) -> str:
        if uid in self._uid_to_name:
            return self._uid_to_name[uid]
        name = ''
        try:
            name = (await _peer_name(uid)).strip()
        except Exception:
            name = ''
        if not name:
            name = f'Участник {uid}'
        self._uid_to_name[uid] = name
        return name

    def _register_participant(self, uid: int, source: int | None, muted: bool | None):
        if not uid or uid == self._own_uid():
            return
        self._participant_uids.add(uid)
        self._ssrc_to_uid[uid] = uid
        if source:
            self._ssrc_to_uid[int(source)] = uid
            self._ssrc_to_uid[int(source) & 0xFFFFFFFF] = uid
        if muted is False:
            self._unmuted_uids.add(uid)
        elif muted is True:
            self._unmuted_uids.discard(uid)

    async def _refresh_participants(self, announce_roster=False):
        """Подтягивает список участников войс-чата из py-tgcalls и резолвит их имена."""
        if not self.is_group or _pytg_app is None or self._closed:
            return
        self._last_roster_refresh_at = time.time()
        try:
            participants = await _pytg_app.get_participants(self.chat_id)
        except Exception:
            logging.debug('[calls] get_participants failed', exc_info=True)
            return
        own = self._own_uid()
        names = []
        for p in participants or ():
            uid = getattr(p, 'user_id', None)
            if not uid or uid == own:
                continue
            self._register_participant(uid, getattr(p, 'source', None), getattr(p, 'muted', None))
            name = await self._resolve_user_name(uid)
            names.append(name)
        if announce_roster and names and self._live_session is not None:
            roster = ', '.join(names[:20])
            logging.info(f'[calls] {self.chat_id}: участники войс-чата ({len(names)}): {roster}')
            try:
                self._live_session.send_text(f'[Сейчас в войс-чате: {roster}]', end_of_turn=False)
            except Exception:
                logging.debug('[calls] failed to send roster to Live', exc_info=True)

    async def on_participant_update(self, action, participant):
        """Обработка UpdatedGroupCallParticipant: вход/выход/смена микрофона и ssrc."""
        uid = getattr(participant, 'user_id', None)
        if not uid or uid == self._own_uid():
            return
        source = getattr(participant, 'source', None)
        muted = getattr(participant, 'muted', None)
        left_flags = (GroupCallParticipant.Action.LEFT | GroupCallParticipant.Action.KICKED
                      if GroupCallParticipant is not None else 0)
        joined_flag = GroupCallParticipant.Action.JOINED if GroupCallParticipant is not None else 0

        if left_flags and (action & left_flags):
            self._participant_uids.discard(uid)
            self._unmuted_uids.discard(uid)
            name = self._uid_to_name.get(uid) or await self._resolve_user_name(uid)
            if self._active_speaker_uid == uid:
                self._active_speaker_uid = None
                self._active_speaker_name = ''
            if self.settings.get('group_calls_identify_speakers', True) and self._live_session is not None:
                try:
                    self._live_session.send_text(f'[Из войс-чата вышел: {name}]', end_of_turn=False)
                except Exception:
                    pass
            self._publish_event()
            return

        self._register_participant(uid, source, muted)
        name = await self._resolve_user_name(uid)
        if joined_flag and (action & joined_flag):
            if self.settings.get('group_calls_identify_speakers', True) and self._live_session is not None:
                try:
                    self._live_session.send_text(f'[В войс-чат зашёл: {name}]', end_of_turn=False)
                except Exception:
                    pass
            self._publish_event()

    async def on_raw_participants(self, raw_participants):
        """Сырые Telethon GroupCallParticipant: ловим active_date (факт речи) и source."""
        own = self._own_uid()
        now = time.time()
        freshest_uid = None
        freshest_ts = 0.0
        for p in raw_participants:
            peer = getattr(p, 'peer', None)
            uid = (getattr(peer, 'user_id', None)
                   or getattr(peer, 'channel_id', None)
                   or getattr(peer, 'chat_id', None))
            if not uid or uid == own or getattr(p, 'is_self', False):
                continue
            if getattr(p, 'left', False):
                self._participant_uids.discard(uid)
                self._unmuted_uids.discard(uid)
                continue
            self._register_participant(uid, getattr(p, 'source', None), getattr(p, 'muted', None))
            active_dt = getattr(p, 'active_date', None)
            if active_dt is not None:
                ts = active_dt.timestamp() if hasattr(active_dt, 'timestamp') else float(active_dt)
                if ts >= freshest_ts:
                    freshest_ts = ts
                    freshest_uid = uid
        if freshest_uid is not None:
            self._raw_active_uid = freshest_uid
            self._raw_active_at = now
            name = await self._resolve_user_name(freshest_uid)
            # Если уже идёт речь и ssrc не дал конкретного спикера, сразу помечаем этого участника.
            if self._speech_ms > 0 and self._active_speaker_uid != freshest_uid:
                self._set_active_speaker(freshest_uid, name)

    def _resolve_ssrc_uid(self, ssrc: int) -> int | None:
        if not ssrc:
            return None
        uid = self._ssrc_to_uid.get(ssrc)
        if uid is None:
            uid = self._ssrc_to_uid.get(ssrc & 0xFFFFFFFF)
        return uid

    def _schedule_refresh_participants(self):
        if self._event_loop is None or self._closed:
            return
        now = time.time()
        if now - self._last_roster_refresh_at < 3.0:
            return
        self._last_roster_refresh_at = now
        try:
            asyncio.run_coroutine_threadsafe(self._refresh_participants(announce_roster=False), self._event_loop)
        except Exception:
            pass

    def _set_active_speaker(self, uid: int, name: str, ssrc: int = 0):
        now = time.time()
        changed = (uid != self._active_speaker_uid)
        self._active_speaker_uid = uid
        self._active_speaker_name = name
        should_announce = (
            self.settings.get('group_calls_identify_speakers', True)
            and self._live_session is not None
            and (uid != self._last_announced_uid or now - self._last_announced_at >= 8.0)
        )
        if should_announce:
            self._last_announced_uid = uid
            self._last_announced_at = now
            logging.info(f'[calls] {self.chat_id}: говорит {name} (uid={uid}, ssrc={ssrc})')
            try:
                self._live_session.send_text(f'[Сейчас говорит: {name}]', end_of_turn=False)
            except Exception:
                logging.debug('[calls] failed to send speaker cue', exc_info=True)
        if changed:
            self._publish_event()

    def detect_frame_speaker(self, frames):
        """Определяет по ssrc и громкости, кто именно говорит в текущем пакете фреймов."""
        if not self.is_group or not self.settings.get('group_calls_identify_speakers', True) or self._closed:
            return
        default_rms = DEFAULT_GROUP_SPEECH_RMS
        speech_rms = int(self._cfg('speech_rms', default_rms) or default_rms)
        loudest_ssrc = 0
        loudest_rms = 0.0
        has_nonzero_ssrc = False
        for frame in frames or ():
            data = getattr(frame, 'frame', None)
            if not data:
                continue
            ssrc = int(getattr(frame, 'ssrc', 0) or 0)
            if ssrc:
                has_nonzero_ssrc = True
            level = float(np.sqrt(np.mean(np.frombuffer(data, dtype=np.int16).astype(np.float64) ** 2)))
            if level >= speech_rms and level > loudest_rms:
                loudest_rms = level
                loudest_ssrc = ssrc
        if loudest_rms < speech_rms:
            return
        uid = None
        if has_nonzero_ssrc and loudest_ssrc:
            uid = self._resolve_ssrc_uid(loudest_ssrc)
            if uid is None:
                self._schedule_refresh_participants()
                return
        else:
            # Фолбэк для смешанного потока (ssrc=0): active_date из Telethon или единственный размученный.
            if self._raw_active_uid is not None and time.time() - self._raw_active_at <= 4.0:
                uid = self._raw_active_uid
            elif len(self._unmuted_uids) == 1:
                uid = next(iter(self._unmuted_uids))
        if uid is None or uid == self._own_uid():
            return
        name = self._uid_to_name.get(uid)
        if not name:
            self._schedule_refresh_participants()
            return
        self._set_active_speaker(uid, name, ssrc=loudest_ssrc)

    def on_user_video_frame(self, frame, stream_id='camera'):
        """Принять входящий видеокадр камеры/экрана из pytgcalls и отдать в Live-модель (~1 FPS)."""
        if self._closed or not self.video_enabled or self._live_session is None:
            return
        if not hasattr(self._live_session, 'send_video'):
            return
        raw = getattr(frame, 'frame', None)
        if not raw:
            return
        info = getattr(frame, 'info', None)
        width = int(getattr(info, 'width', 0) or 0)
        height = int(getattr(info, 'height', 0) or 0)
        rotation = getattr(info, 'rotation', None)
        fps = float(self.settings.get('calls_video_fps') or DEFAULT_VIDEO_FPS)
        fps = max(0.2, min(1.0 if self.is_duplex else 2.0, fps))
        min_interval = 1.0 / fps
        now_mono = time.monotonic()
        if now_mono - self._last_video_sent_mono.get(stream_id, 0.0) < min_interval:
            return
        if self._video_encoding:
            return
        self._last_video_sent_mono[stream_id] = now_mono
        self._video_encoding = True
        raw_copy = bytes(raw)

        if self._event_loop is not None and self._event_loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    self._encode_and_send_video(raw_copy, width, height, rotation, stream_id),
                    self._event_loop,
                )
            except Exception:
                self._video_encoding = False
        else:
            try:
                self._send_decoded_video_sync(raw_copy, width, height, rotation, stream_id)
            finally:
                self._video_encoding = False

    async def _encode_and_send_video(self, raw_bytes, width, height, rotation, stream_id):
        try:
            loop = asyncio.get_running_loop()
            jpeg = await loop.run_in_executor(
                None, _i420_to_jpeg, raw_bytes, width, height, rotation)
            if jpeg and not self._closed and self._live_session is not None:
                self._deliver_video_jpeg(jpeg, width, height, stream_id)
        except Exception:
            logging.debug('[calls] video frame encode failed', exc_info=True)
        finally:
            self._video_encoding = False

    def _send_decoded_video_sync(self, raw_bytes, width, height, rotation, stream_id):
        try:
            jpeg = _i420_to_jpeg(raw_bytes, width, height, rotation)
            if jpeg and not self._closed and self._live_session is not None:
                self._deliver_video_jpeg(jpeg, width, height, stream_id)
        except Exception:
            logging.debug('[calls] video frame encode failed', exc_info=True)

    def _deliver_video_jpeg(self, jpeg: bytes, width: int, height: int, stream_id: str):
        was_receiving = bool(self._last_video_in_at and time.time() - self._last_video_in_at < 5.0)
        prev_stream = self._last_video_stream
        self._live_session.send_video(jpeg, mime_type='image/jpeg', stream_id=stream_id)
        self._video_frames_in += 1
        self._last_video_in_at = time.time()
        self._last_video_stream = stream_id
        if not self._logged_video_in:
            self._logged_video_in = True
            logging.info(f'[calls] {self.chat_id}: первый видеокадр от собеседника '
                         f'({stream_id}, {width}x{height} → {len(jpeg)} байт JPEG).')
        if not was_receiving or prev_stream != stream_id:
            self._publish_event()

    def on_user_pcm(self, pcm_48k_bytes):
        """Называется из потока pytgcalls (не из нашего loop'а)."""
        if self._closed or not pcm_48k_bytes:
            return
        self._audio_in_bytes += len(pcm_48k_bytes)
        if not self._logged_in:
            self._logged_in = True
            logging.info(f'[calls] {self.chat_id}: первый фрейм от собеседника '
                         f'({len(pcm_48k_bytes)} байт PCM 48k).')
        if self.settings.get('calls_save_recording', True):
            self._wav_user_frames.append(pcm_48k_bytes)
        pass_to_live = self._track_user_speech(pcm_48k_bytes)
        pcm_for_live = pcm_48k_bytes if pass_to_live else bytes(len(pcm_48k_bytes))
        try:
            downsampled = self._resample_in.process(pcm_for_live)
        except Exception:
            logging.warning('[calls] resample in failed', exc_info=True)
            return
        if self._live_session is not None:
            self._live_session.send_audio(downsampled, sample_rate=GEMINI_IN_SAMPLE_RATE)

    def _track_user_speech(self, pcm):
        """Отслеживает реальную речь выше порога RMS, перебивание бота и шумодав (noise gate).

        Возвращает True, если фрейм нужно отдать в Gemini Live, и False, если шум ниже порога
        нужно заглушить тишиной (активно в групповых войс-чатах при group_calls_noise_gate=True)."""
        ms = len(pcm) // (TG_SAMPLE_RATE // 1000 * 2)
        level = np.sqrt(np.mean(np.frombuffer(pcm, dtype=np.int16).astype(np.float64) ** 2))
        default_rms = DEFAULT_GROUP_SPEECH_RMS if self.is_group else DEFAULT_SPEECH_RMS
        speech_rms = int(self._cfg('speech_rms', default_rms) or default_rms)
        if level >= speech_rms:
            now = time.time()
            self._last_voice_activity = now
            self._last_turn_activity = now
            self._nudge_in_progress = False
            self._speech_ms += self._gap_ms + ms
            self._gap_ms = 0
            self._gate_hangover_ms = NOISE_GATE_HANGOVER_MS
        else:
            if self._speech_ms:
                self._gap_ms += ms
                if self._gap_ms > SPEECH_GAP_MS:
                    self._speech_ms = self._gap_ms = 0
            if self._gate_hangover_ms > 0:
                self._gate_hangover_ms = max(0, self._gate_hangover_ms - ms)
        default_barge = 600 if self.is_group else 400
        threshold = int(self._cfg('barge_in_ms', default_barge))
        # В full-duplex (Duplex 1) модель сама решает, когда замолчать (output.interrupted)
        # и умеет вставлять бэкченнелинг поверх речи собеседника — локально поток не режем.
        if not self.is_duplex and threshold > 0 and self._speech_ms >= threshold and self._out_pcm and not self._cut:
            self._fade_out(now=True)
            self._cut = self._turn_open
            self._row_open = False
        noise_gate = bool(self.settings.get('group_calls_noise_gate', True)) if self.is_group else False
        if noise_gate and level < speech_rms and self._gate_hangover_ms <= 0:
            return False
        return True

    def _fade_out(self, now):
        """now - гасим с текущего места за 150 мс; иначе - последние 150 мс буфера
        (реплику оборвал Gemini, и без затухания она кончится щелчком на полуслове)."""
        buf = self._out_pcm
        if now:
            del buf[FADE_SAMPLES * 2:]
        n = min(len(buf) // 2, FADE_SAMPLES)
        if not n:
            return
        start = len(buf) - n * 2
        tail = np.frombuffer(bytes(buf[start:]), dtype=np.int16).astype(np.float64)
        buf[start:] = (tail * np.linspace(1.0, 0.0, n)).astype(np.int16).tobytes()

    async def _consume_live_events(self):
        """Разбор events() из Gemini Live. При сетевом разрыве пробуем переподключиться.

        Gemini Live не умеет возобновлять сессию (контекст в WebSocket улетает вместе
        с ним), но для пользователя лучше короткая пауза, чем «связь оборвалась после
        двух фраз». Пытаемся дважды - если дважды не вышло, вешаем трубку."""
        loop = asyncio.get_running_loop()
        while not self._closed and self._live_session is not None:
            iterator = iter(self._live_session.events())
            had_error = False
            while not self._closed:
                try:
                    event = await loop.run_in_executor(None, _next_or_none, iterator)
                except Exception:
                    logging.exception('[calls] live events iterator failed')
                    had_error = True
                    break
                if event is None:
                    break
                kind = event.get('type')
                if kind == 'error':
                    logging.error(f'[calls] {self.chat_id}: Live error: {event.get("error")}')
                    had_error = True
                    continue  # сольём остаток событий этой сессии до 'closed'
                if kind == 'closed':
                    break
                try:
                    await self._handle_live_event(event)
                except Exception:
                    logging.exception('[calls] live event handler failed')
            if self._closed:
                return
            if not had_error:
                await self.close('live_closed')
                return
            if self._reconnect_attempts >= 2:
                logging.error(f'[calls] {self.chat_id}: Live упал {self._reconnect_attempts} раз подряд, бросаем')
                await self.close('live_error')
                return
            self._reconnect_attempts += 1
            logging.info(f'[calls] {self.chat_id}: переподключаюсь к Gemini Live '
                         f'(попытка {self._reconnect_attempts})')
            if not await self._rebuild_live_session():
                await self.close('live_error')
                return

    async def _rebuild_live_session(self):
        """Создать свежий LiveStreamSession вместо упавшего. Контекст теряется,
        но звонок продолжает идти. Старую сессию закрываем в executor'е."""
        old = self._live_session
        try:
            fresh = _build_live_session(self.chat_id, self.settings,
                                        self.character_data, '', peer_name=self.peer_name)
            fresh.start()
        except Exception:
            logging.exception('[calls] не удалось создать новую Live-сессию')
            return False
        self._live_session = fresh
        self._turn_open = self._cut = self._row_open = False
        if old is not None:
            try:
                await asyncio.get_running_loop().run_in_executor(None, old.close)
            except Exception:
                logging.debug('[calls] old Live session close failed', exc_info=True)
        now = time.time()
        self._last_voice_activity = now
        self._last_turn_activity = now
        return True

    async def _handle_live_event(self, event):
        kind = event.get('type')
        if kind == 'audio':
            data = event['data']
            if not data or self._cut:
                return
            self._turn_open = True
            now = time.time()
            self._last_turn_activity = now
            if not self._nudge_in_progress:
                self._last_voice_activity = now
            try:
                upsampled = self._resample_out.process(data)
            except Exception:
                logging.warning('[calls] resample out failed', exc_info=True)
                return
            self._audio_out_bytes += len(upsampled)
            if not self._logged_out:
                self._logged_out = True
                logging.info(f'[calls] {self.chat_id}: первый аудио-чанк от Gemini '
                             f'({len(data)} байт 24k → {len(upsampled)} байт 48k).')
            self._out_pcm.extend(upsampled)
            self._out_pushed_at = time.perf_counter()
        elif kind == 'text':
            # Транскрипция приходит кусками по слову; пробелы - внутри кусков.
            text = event.get('text') or ''
            role = event.get('role', 'assistant')
            if role == 'assistant' and self._cut:  # этот хвост собеседник не услышит
                return
            speaker = self._active_speaker_name if (self.is_group and role == 'user') else ''
            same_row = (
                self._row_open
                and self._transcript
                and self._transcript[-1]['role'] == role
                and (role != 'user' or not self.is_group or not speaker
                     or self._transcript[-1].get('speaker', '') in ('', speaker))
            )
            if same_row:
                self._transcript[-1]['text'] += text
                if speaker and not self._transcript[-1].get('speaker'):
                    self._transcript[-1]['speaker'] = speaker
            elif text.strip():
                row = {
                    'ts': round(time.time() - self.started_at, 2),
                    'role': role,
                    'text': text,
                }
                if speaker:
                    row['speaker'] = speaker
                self._transcript.append(row)
                self._row_open = True
        elif kind == 'interrupted':
            # В Duplex 1 сервер сам решает момент перебивания — гасим буфер сразу с текущей позиции.
            # В классическом Live уже присланное доигрываем, решает _track_user_speech.
            logging.info(f'[calls] {self.chat_id}: Gemini услышал собеседника, '
                         f'в буфере {len(self._out_pcm) / 2 / TG_SAMPLE_RATE:.1f} с речи')
            self._fade_out(now=self.is_duplex)
            self._turn_open = self._cut = self._row_open = False
        elif kind == 'tool_call':
            # На вызов не отвечаем: иначе модель продолжит говорить уже после «положенной» трубки.
            names = [call.get('name') for call in event.get('calls') or []]
            if HANG_UP_TOOL in names and not self.is_group and self._hang_up_task is None:
                logging.info(f'[calls] {self.chat_id}: модель кладёт трубку')
                self._hang_up_task = asyncio.create_task(self._hang_up_after_goodbye())
        elif kind == 'turn_complete':
            now = time.time()
            self._last_turn_activity = now
            if not self._nudge_in_progress:
                self._last_voice_activity = now
            self._turn_open = self._cut = self._row_open = False

    async def _pace_output(self):
        """Шлёт свой PCM в звонок по 10 мс в темпе реального времени.

        ntgcalls не буферизует внешний источник: фреймы, отправленные пачкой,
        звучат рвано. Пока Gemini молчит, уходит тишина - как с живого микрофона."""
        silence = bytes(TG_FRAME_BYTES)
        frame_s = FRAME_MS / 1000
        clock = time.perf_counter()
        sent = 0
        while not self._closed:
            # asyncio.sleep на Windows шагает по ~15 мс - догоняем по часам.
            due = int((time.perf_counter() - clock) / frame_s) + 1 - sent
            if due > MAX_CATCHUP_FRAMES:
                clock, sent, due = time.perf_counter(), 0, 1
            for _ in range(due):
                voiced_frame = self._take_out_frame()
                if voiced_frame is not None:
                    self._last_turn_activity = time.time()
                frame = voiced_frame or silence
                if self.settings.get('calls_save_recording', True):
                    self._wav_frames.append(frame)
                try:
                    await _pytg_app.send_frame(self.chat_id, Device.MICROPHONE, frame, Frame.Info())
                except Exception as exc:
                    logging.warning(f'[calls] {self.chat_id}: send_frame failed ({exc}); закрываю звонок')
                    asyncio.create_task(self.close('pacer_failed'))
                    return
                sent += 1
            await asyncio.sleep(max(0.0, clock + sent * frame_s - time.perf_counter()))

    async def _pace_video_output(self):
        """Отдаёт кадры виртуальной камеры бота в Telegram-видеозвонок с частотой VIDEO_OUT_FPS."""
        try:
            frame = _build_outgoing_video_frame(
                self.chat_id, self.character_data,
                width=VIDEO_OUT_WIDTH, height=VIDEO_OUT_HEIGHT)
        except Exception:
            logging.warning('[calls] не удалось собрать исходящий видеокадр', exc_info=True)
            return
        if not frame:
            return
        interval = 1.0 / max(1, VIDEO_OUT_FPS)
        info = Frame.Info(width=VIDEO_OUT_WIDTH, height=VIDEO_OUT_HEIGHT)
        while not self._closed:
            try:
                await _pytg_app.send_frame(self.chat_id, Device.CAMERA, frame, info)
            except Exception as exc:
                logging.debug(f'[calls] {self.chat_id}: send_frame(CAMERA) stopped ({exc})')
                return
            await asyncio.sleep(interval)

    def _take_out_frame(self):
        buf = self._out_pcm
        if len(buf) >= TG_FRAME_BYTES:
            frame = bytes(buf[:TG_FRAME_BYTES])
            del buf[:TG_FRAME_BYTES]
            return frame
        # Хвост короче фрейма добиваем тишиной, только когда Gemini перестал слать.
        if buf and time.perf_counter() - self._out_pushed_at > 0.05:
            frame = bytes(buf) + bytes(TG_FRAME_BYTES - len(buf))
            buf.clear()
            return frame
        return None

    async def _watchdog(self):
        """Сторож: таймаут длительности + таймаут тишины + пинг при молчании собеседника."""
        max_duration = float(self._cfg('max_duration_s', 1800 if self.is_group else 300))
        silence_timeout = float(self._cfg('silence_timeout_s', 0 if self.is_group else 30))
        silence_nudge = float(self._cfg('silence_nudge_s', 0))
        nudge_text = (self.settings.get('calls_silence_nudge_text') or '...').strip() or '...'
        while not self._closed:
            await asyncio.sleep(self._watchdog_poll_s)
            if self._closed:
                return
            now = time.time()
            if max_duration > 0 and now - self.started_at >= max_duration:
                logging.info(f'[calls] {self.chat_id}: max duration reached')
                await self.close('max_duration')
                return
            if silence_timeout > 0 and now - self._last_voice_activity >= silence_timeout:
                logging.info(f'[calls] {self.chat_id}: silence timeout')
                await self.close('silence')
                return
            if (silence_nudge > 0 and not self._turn_open and not self._out_pcm
                    and self._live_session is not None
                    and getattr(self._live_session, 'supports_text_input', True)):
                ref = self._last_turn_activity or self._last_voice_activity or self.started_at
                if now - ref >= silence_nudge:
                    self._last_turn_activity = now
                    self._nudge_in_progress = True
                    try:
                        self._live_session.send_text(nudge_text)
                        logging.info(f'[calls] {self.chat_id}: тишина {silence_nudge:.1f} с — отправляю {nudge_text!r}')
                    except Exception:
                        logging.warning('[calls] не удалось отправить сигнал тишины в Live-сессию', exc_info=True)

    async def close(self, reason='user'):
        """Положить трубку, сохранить артефакты, обновить UI.

        Зовётся и из собственных тасков (consumer, watchdog). Себя не отменяем:
        CancelledError на первом же await оборвал бы close(), и сессия навсегда
        осталась бы в _sessions - каждый следующий звонок получал бы «занято»."""
        if self._closed:
            return
        self._closed = True
        self.ended_at = time.time()
        self.ended_reason = reason
        connected = self.status == 'active'
        self.status = 'ended'

        current = asyncio.current_task()
        for task in (self._consumer_task, self._watchdog_task, self._pacer_task, self._video_pacer_task):
            if task is not None and task is not current:
                task.cancel()

        try:
            if self._live_session is not None:
                try:
                    # Ждёт поток WebSocket до 5 с - не держим telegram_loop.
                    await asyncio.get_running_loop().run_in_executor(None, self._live_session.close)
                except Exception:
                    pass

            if _pytg_app is not None:
                try:
                    # Для группового войс-чата close=False: выходим сами, не закрывая войс для всей группы.
                    await _pytg_app.leave_call(self.chat_id, close=not self.is_group)
                except Exception:
                    logging.debug(f'[calls] leave_call({self.chat_id}) failed', exc_info=True)

            # Несостоявшийся звонок (сброшен до соединения) - ни файла, ни строки в памяти.
            if connected:
                try:
                    if self.settings.get('calls_save_artifacts', True):
                        _save_artifacts(self)
                except Exception:
                    logging.exception('[calls] save artifacts failed')

                if self.settings.get('calls_memory_log', True):
                    # Пересказ - запрос к модели памяти: ни loop, ни «занято» его не ждут.
                    asyncio.get_running_loop().run_in_executor(None, _log_call_memory_safely, self)
        finally:
            with _lock:
                if _sessions.get(self.chat_id) is self:
                    _sessions.pop(self.chat_id)
            self._publish_event()
            logging.info(f'[calls] звонок {self.chat_id} окончен ({reason}, {int(self.ended_at - self.started_at)} с)')

    def _publish_event(self):
        events.publish('call', self.snapshot(), chat_id=self.chat_id)


# ---------------------------------------------------------------------------
# Gemini Live
# ---------------------------------------------------------------------------

def _build_live_session(chat_id, settings, character_data, recent_history='', peer_name='', opening=''):
    """Собрать LiveStreamSession: клиент → config → session (Bidi или Live Interactions Duplex 1)."""
    is_group = int(chat_id) < 0
    model = settings.get('calls_live_model') or DEFAULT_LIVE_MODEL
    is_duplex = bool(ai_router is not None and ai_router.is_duplex_model(model))
    secret = _pick_gemini_key(model=model)
    if secret is None:
        raise RuntimeError('Нет ни одного Gemini-ключа для Live-модели.')
    client = ai_router.client_for('gemini', secret)
    voice = settings.get('voice_name') or ('Fola' if is_duplex else 'Puck')
    system = _build_phone_prompt(
        chat_id, settings, character_data, recent_history,
        peer_name=peer_name, opening=opening if is_duplex else '', is_duplex=is_duplex,
    )
    if is_duplex:
        tools = None
        if not is_group and (settings.get('calls_hang_up_prompt') or '').strip():
            tools = [{'type': 'function', 'name': HANG_UP_TOOL,
                      'description': 'Положить трубку и закончить звонок.'}]
        config = ai_router.live_stream_config(
            model=model,
            system=system,
            voice=voice,
            temperature=settings.get('temperature'),
            thinking_level=settings.get('calls_duplex_thinking_level', 'medium'),
            proactive_audio=bool(settings.get('calls_duplex_proactive_audio', True)),
            proactive_video=bool(settings.get('calls_duplex_proactive_video', True)),
            tools=tools,
        )
        return ai_router.LiveStreamSession(client, model, config, idle_s=120)

    # VAD Gemini (классический BidiGenerateContent): пауза и чувствительность из настроек.
    reply_pause_ms = int(settings.get('group_calls_reply_pause_ms', 900) if is_group
                         else settings.get('calls_reply_pause_ms', 500))
    vad_sens = (settings.get('group_calls_vad_sensitivity') or 'low').lower() if is_group else 'low'
    start_sens = (genai_types.StartSensitivity.START_SENSITIVITY_HIGH
                  if vad_sens == 'high'
                  else genai_types.StartSensitivity.START_SENSITIVITY_LOW)
    vad = genai_types.AutomaticActivityDetection(
        start_of_speech_sensitivity=start_sens,
        silence_duration_ms=reply_pause_ms)
    extra = {'realtime_input_config': genai_types.RealtimeInputConfig(automatic_activity_detection=vad)}
    if not is_group and (settings.get('calls_hang_up_prompt') or '').strip():
        extra['tools'] = [genai_types.Tool(function_declarations=[genai_types.FunctionDeclaration(
            name=HANG_UP_TOOL, description='Положить трубку и закончить звонок.')])]
    config = ai_router.live_stream_config(
        model=model,
        system=system,
        voice=voice,
        temperature=settings.get('temperature'),
        extra=extra,
    )
    return ai_router.LiveStreamSession(client, model, config, idle_s=120)


def _pick_gemini_key(model=None):
    """Берём первый работоспособный ключ Gemini, предпочитая не заблокированный для этой модели."""
    try:
        enabled = [entry for entry in ai_router.keys.entries('gemini') if entry.get('enabled', True)]
        if not enabled:
            return None
        if model:
            try:
                import gemini_budget as gb
                for entry in enabled:
                    st = gb.status(entry['key'], model)
                    if not (isinstance(st, dict) and st.get('blocked')):
                        return entry['key']
            except Exception:
                pass
        return enabled[0]['key']
    except Exception:
        logging.exception('[calls] keys lookup failed')
    return None


def _build_phone_prompt(chat_id, settings, character_data, recent_history='', peer_name='',
                        opening='', is_duplex=None):
    """Собрать системный промпт для разговора (P2P или группового войс-чата).

    Персонаж → правила разговора → контекст чата → память → подготовленный
    снаружи свежий транскрипт (его зовёт `CallSession._fetch_recent_history`
    через `await`, не отсюда - чтобы не блочить `telegram_loop` на самого себя).
    Регулярный get_full_prompt_for_character не используется: там слишком
    много про `sticker()` и `image()`, здесь это только помешает."""
    is_group = int(chat_id) < 0
    if is_duplex is None:
        model = settings.get('calls_live_model') or DEFAULT_LIVE_MODEL
        is_duplex = bool(ai_router is not None and ai_router.is_duplex_model(model))
    parts = []
    personality = character_data.get('personality_prompt', '')
    if personality:
        parts.append(personality.strip())

    if is_group:
        raw_prompt = settings.get('group_calls_prompt')
        phone_prompt = (DEFAULT_GROUP_CALL_PROMPT if raw_prompt is None else raw_prompt).strip()
    else:
        phone_prompt = (settings.get('calls_phone_prompt') or '').strip()
    if phone_prompt:
        parts.append(phone_prompt)
    hang_up_prompt = '' if is_group else (settings.get('calls_hang_up_prompt') or '').strip()
    if hang_up_prompt:
        parts.append(hang_up_prompt)

    video_key = 'group_calls_video_enabled' if is_group else 'calls_video_enabled'
    video_on = True if settings.get(video_key) is None else bool(settings.get(video_key))
    if video_on:
        parts.append(
            'В этом звонке собеседник может включить камеру или демонстрацию экрана. '
            'Если тебе приходят кадры видео — ты видишь их в реальном времени и можешь '
            'естественно комментировать происходящее на экране или в камере.'
        )

    if is_group and settings.get('group_calls_identify_speakers', True) and not is_duplex:
        parts.append(
            'В потоке могут приходить служебные метки вроде [Сейчас говорит: Имя], '
            '[Сейчас в войс-чате: ...], [В войс-чат зашёл: Имя] — используй их, чтобы '
            'различать людей и обращаться к ним по имени, но сами метки в квадратных скобках вслух не зачитывай.'
        )

    nudge_s = float(settings.get('group_calls_silence_nudge_s' if is_group else 'calls_silence_nudge_s') or 0)
    if nudge_s > 0 and not is_duplex:
        nudge_text = (settings.get('calls_silence_nudge_text') or '...').strip() or '...'
        who = 'в голосовом чате повисла тишина' if is_group else 'собеседник молчит'
        parts.append(f'Если приходит «{nudge_text}», значит {who} — живо подай голос и продолжи разговор в своём стиле.')

    ctx = settings.get('chat_context_prompt') or character_data.get('chat_context_prompt', '')
    if ctx:
        parts.append(f'### Контекст:\n{ctx.strip()}')

    memory = character_data.get('memory_prompt', '').strip()
    if memory:
        parts.append(f'### Что помнишь:\n{memory}')

    if recent_history:
        parts.append(f'### Последние сообщения в этом чате:\n{recent_history}')

    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    if is_group:
        room = f' «{peer_name.strip()}»' if (peer_name or '').strip() else ''
        parts.append(f'### Сейчас: {now}. Ты в групповом голосовом чате{room}.')
    else:
        parts.append(f'### Сейчас: {now}. Ты говоришь по телефону.')

    if opening:
        parts.append(f'### Начало звонка:\n{opening.strip()}')
    return '\n\n'.join(parts)


async def _fetch_recent(client, chat_id, limit):
    import voice_messages
    return await voice_messages.plain_transcript(client, chat_id, limit)


def _next_or_none(iterator):
    try:
        return next(iterator)
    except StopIteration:
        return None


# ---------------------------------------------------------------------------
# Ресемплинг
# ---------------------------------------------------------------------------

class _StreamResampler:
    """PCM16 mono одного sample rate → другого, по кускам потока.

    Фильтр помнит хвост предыдущего куска. resample_poly на каждом куске
    отдельно считает края нулями - на стыках щелчки, а куски по 10 мс дают
    сплошной треск."""

    def __init__(self, src_rate, dst_rate):
        g = gcd(src_rate, dst_rate)
        self.up, self.down = dst_rate // g, src_rate // g
        # Те же коэффициенты, что resample_poly берёт по умолчанию.
        max_rate = max(self.up, self.down)
        self.taps = firwin(20 * max_rate + 1, 1.0 / max_rate, window=('kaiser', 5.0)) * self.up
        self.state = np.zeros(len(self.taps) - 1)
        self.phase = 0  # индекс первого выходного сэмпла в следующем куске

    def process(self, pcm_bytes):
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float64)
        if self.up > 1:
            stuffed = np.zeros(len(samples) * self.up)
            stuffed[::self.up] = samples
        else:
            stuffed = samples
        filtered, self.state = lfilter(self.taps, 1.0, stuffed, zi=self.state)
        out = filtered[self.phase::self.down]
        self.phase = (self.phase - len(stuffed)) % self.down
        return np.clip(np.round(out), -32768, 32767).astype(np.int16).tobytes()


# ---------------------------------------------------------------------------
# Видео: декодирование входящего I420 → JPEG (1 FPS) и исходящая камера RGB → I420
# ---------------------------------------------------------------------------

def _rotation_degrees(rotation) -> int:
    if rotation is None:
        return 0
    name = getattr(rotation, 'name', '') or str(rotation)
    for deg in (90, 180, 270):
        if str(deg) in name:
            return deg
    try:
        val = int(rotation)
        if val in (90, 180, 270):
            return val
    except (TypeError, ValueError):
        pass
    return 0


def _i420_to_jpeg(data: bytes, width: int, height: int, rotation=None,
                  max_dim: int = VIDEO_IN_MAX_DIM, quality: int = VIDEO_IN_JPEG_QUALITY) -> bytes | None:
    """Конвертирует входящий видеокадр ntgcalls (I420 / RGBA / RGB / JPEG) в JPEG для Gemini Live."""
    if not data:
        return None
    if data[:2] == b'\xff\xd8':
        return bytes(data)
    if not PIL_OK or not NUMPY_OK or width <= 0 or height <= 0:
        return None

    y_size = width * height
    uv_w = (width + 1) // 2
    uv_h = (height + 1) // 2
    uv_size = uv_w * uv_h
    i420_size = y_size + 2 * uv_size

    img = None
    if len(data) == width * height * 4:
        img = Image.frombuffer('RGBA', (width, height), data, 'raw', 'RGBA', 0, 1).convert('RGB')
    elif len(data) == width * height * 3:
        img = Image.frombuffer('RGB', (width, height), data, 'raw', 'RGB', 0, 1)
    elif len(data) >= i420_size:
        raw = np.frombuffer(data, dtype=np.uint8, count=i420_size)
        y = raw[:y_size].reshape((height, width)).astype(np.float32)
        u = (raw[y_size:y_size + uv_size].reshape((uv_h, uv_w))
             .repeat(2, axis=0).repeat(2, axis=1)[:height, :width].astype(np.float32) - 128.0)
        v = (raw[y_size + uv_size:i420_size].reshape((uv_h, uv_w))
             .repeat(2, axis=0).repeat(2, axis=1)[:height, :width].astype(np.float32) - 128.0)
        r = np.clip(y + 1.402 * v, 0.0, 255.0).astype(np.uint8)
        g = np.clip(y - 0.344136 * u - 0.714136 * v, 0.0, 255.0).astype(np.uint8)
        b = np.clip(y + 1.772 * u, 0.0, 255.0).astype(np.uint8)
        img = Image.fromarray(np.stack((r, g, b), axis=-1), mode='RGB')
    if img is None:
        return None

    deg = _rotation_degrees(rotation)
    if deg == 90:
        img = img.transpose(Image.Transpose.ROTATE_270)
    elif deg == 180:
        img = img.transpose(Image.Transpose.ROTATE_180)
    elif deg == 270:
        img = img.transpose(Image.Transpose.ROTATE_90)

    if max_dim and max(img.size) > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)

    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=quality, optimize=True)
    return buf.getvalue()


def _rgb_to_i420(img, width: int = VIDEO_OUT_WIDTH, height: int = VIDEO_OUT_HEIGHT) -> bytes:
    """Конвертирует PIL Image (RGB) в планарный I420 (yuv420p) для исходящего потока ntgcalls."""
    width = max(2, width - (width % 2))
    height = max(2, height - (height % 2))
    rgb = img.convert('RGB').resize((width, height), Image.Resampling.BILINEAR)
    arr = np.asarray(rgb, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    y = np.clip(0.299 * r + 0.587 * g + 0.114 * b, 0.0, 255.0).astype(np.uint8)
    u_full = np.clip(-0.168736 * r - 0.331264 * g + 0.5 * b + 128.0, 0.0, 255.0)
    v_full = np.clip(0.5 * r - 0.418688 * g - 0.081312 * b + 128.0, 0.0, 255.0)
    u = u_full.reshape(height // 2, 2, width // 2, 2).mean(axis=(1, 3)).astype(np.uint8)
    v = v_full.reshape(height // 2, 2, width // 2, 2).mean(axis=(1, 3)).astype(np.uint8)
    return y.tobytes() + u.tobytes() + v.tobytes()


def _build_outgoing_video_frame(chat_id: int, character_data: dict,
                                width: int = VIDEO_OUT_WIDTH, height: int = VIDEO_OUT_HEIGHT) -> bytes:
    """Генерирует I420-кадр для виртуальной камеры бота (аватар аккаунта или карточка персонажа)."""
    if not PIL_OK or not NUMPY_OK:
        return b''
    canvas = Image.new('RGB', (width, height), (20, 24, 34))
    avatar_img = None
    try:
        import telegram_utils
        my_id = getattr(telegram_utils, 'my_id', None)
        avatars_dir = os.path.join('data', 'avatars')
        if my_id and os.path.isdir(avatars_dir):
            prefix = f'{my_id}_'
            for fname in sorted(os.listdir(avatars_dir), reverse=True):
                if fname.startswith(prefix) and fname.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
                    avatar_img = Image.open(os.path.join(avatars_dir, fname)).convert('RGB')
                    break
    except Exception:
        avatar_img = None

    if avatar_img is not None:
        side = min(width, height) - 40
        avatar_img.thumbnail((side, side), Image.Resampling.LANCZOS)
        x = (width - avatar_img.width) // 2
        y = (height - avatar_img.height) // 2
        canvas.paste(avatar_img, (x, y))
    else:
        draw = ImageDraw.Draw(canvas)
        cx, cy = width // 2, height // 2
        radius = min(width, height) // 4
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius),
                     fill=(46, 58, 82), outline=(99, 134, 214), width=3)
        name = (character_data.get('name') or 'AI').strip()
        initials = ''.join(part[0].upper() for part in name.split()[:2]) or 'AI'
        try:
            font = ImageFont.load_default()
            bbox = draw.textbbox((0, 0), initials, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.text((cx - tw // 2, cy - th // 2), initials, fill=(235, 240, 250), font=font)
        except Exception:
            pass
    return _rgb_to_i420(canvas, width=width, height=height)


# ---------------------------------------------------------------------------
# Сохранение артефактов
# ---------------------------------------------------------------------------

_FORBIDDEN_FS_CHARS = re.compile(r'[^\w\-]+')


def _slugify_name(name):
    """Имя файла для звонка: латиница/кириллица/цифры/подчёркивание. Пустое → ''."""
    import unicodedata
    collapsed = unicodedata.normalize('NFC', (name or '').strip())
    collapsed = _FORBIDDEN_FS_CHARS.sub('_', collapsed).strip('_')
    return collapsed[:40]


def _save_artifacts(session):
    """Записать JSON (транскрипт/метаданные) и, при желании, WAV.

    Имя файла - `<YYYY-MM-DD_HH-MM-SS>_<direction>_<peer>_<chat_id>.{json,wav}`,
    чтобы на диске было видно кто/когда/куда звонил без открытия содержимого."""
    duration = int(session.ended_at - session.started_at) if session.ended_at else 0
    os.makedirs(private_path(CALLS_DIR), exist_ok=True)

    stamp = datetime.fromtimestamp(session.started_at).strftime('%Y-%m-%d_%H-%M-%S')
    peer_slug = _slugify_name(session.peer_name) or str(session.chat_id)
    stem = f'{stamp}_{session.direction}_{peer_slug}_{session.chat_id}'
    base = os.path.join(private_path(CALLS_DIR), stem)
    payload = {
        'call_id': session.call_id,
        'chat_id': session.chat_id,
        'direction': session.direction,
        'peer_name': session.peer_name.strip() or f'ID {session.chat_id}',
        'started_at': datetime.fromtimestamp(session.started_at).isoformat() if session.started_at else '',
        'ended_at': datetime.fromtimestamp(session.ended_at).isoformat() if session.ended_at else '',
        'duration_s': duration,
        'ended_reason': session.ended_reason,
        'voice': session.settings.get('voice_name'),
        'model': session.settings.get('calls_live_model'),
        'is_duplex': session.is_duplex,
        'video': bool(session.video),
        'video_frames_in': session._video_frames_in,
        'audio_in_bytes': session._audio_in_bytes,
        'audio_out_bytes': session._audio_out_bytes,
        'transcript': [dict(row, text=row['text'].strip()) for row in session._transcript],
        'wav_path': '',
    }
    if session.settings.get('calls_save_recording', True) and (session._wav_frames or session._wav_user_frames):
        wav_path = base + '.wav'
        _write_stereo_wav(wav_path, session._wav_frames, session._wav_user_frames)
        payload['wav_path'] = os.path.relpath(wav_path).replace('\\', '/')

    with open(base + '.json', 'w', encoding='utf-8') as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    logging.info(f'[calls] сохранено: {base}.json '
                 f'(audio in={session._audio_in_bytes}B, out={session._audio_out_bytes}B, '
                 f'transcript={len(session._transcript)})')


def _write_stereo_wav(path, bot_frames, user_frames):
    """Записать стерео-WAV: канал L - бот, канал R - собеседник.

    Длина выравнивается до большей; незаполненное место - тишина."""
    bot = b''.join(bot_frames)
    user = b''.join(user_frames)
    n = max(len(bot), len(user))
    if n == 0:
        return
    bot = bot + b'\x00' * (n - len(bot))
    user = user + b'\x00' * (n - len(user))
    # interleave L/R
    bot_arr = np.frombuffer(bot, dtype=np.int16)
    user_arr = np.frombuffer(user, dtype=np.int16)
    length = min(len(bot_arr), len(user_arr))
    interleaved = np.empty(length * 2, dtype=np.int16)
    interleaved[0::2] = bot_arr[:length]
    interleaved[1::2] = user_arr[:length]
    with wave.open(path, 'wb') as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(TG_SAMPLE_RATE)
        wav.writeframes(interleaved.tobytes())


def load_call_artifact(call_id, chat_id=None, msg_date=None):
    """Прочитать сохранённый звонок для рендера истории. None, если нет такого.

    В `MessageActionPhoneCall.call_id` Telegram кладёт свой long, не наш
    локальный `int(time.time()*1000)`. Поэтому ищем так: сначала по совпадению
    `call_id`/`telegram_call_id`, потом - если задан `chat_id` + `msg_date` -
    по chat_id и ближайшему началу или концу звонка в пределах ±2 минут.
    В файле время локальное без зоны, у Telethon `msg.date` - в UTC.
    """
    try:
        folder = private_path(CALLS_DIR)
        if not os.path.isdir(folder):
            return None
        target = int(call_id) if call_id else None
        chat_match = int(chat_id) if chat_id is not None else None
        if msg_date is not None and msg_date.tzinfo is not None:
            msg_date = msg_date.astimezone().replace(tzinfo=None)
        best = None
        best_delta = None
        for name in sorted(os.listdir(folder), reverse=True):
            if not name.endswith('.json'):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, 'r', encoding='utf-8') as fp:
                    payload = json.load(fp)
            except (OSError, json.JSONDecodeError):
                continue
            if target is not None and (payload.get('call_id') == target
                                       or payload.get('telegram_call_id') == target):
                return payload
            if chat_match is not None and msg_date is not None:
                if int(payload.get('chat_id', 0)) != chat_match:
                    continue
                deltas = []
                for key in ('started_at', 'ended_at'):
                    try:
                        deltas.append(abs((datetime.fromisoformat(payload[key]) - msg_date).total_seconds()))
                    except (KeyError, TypeError, ValueError):
                        pass
                if not deltas:
                    continue
                delta = min(deltas)
                if delta <= 120 and (best_delta is None or delta < best_delta):
                    best_delta = delta
                    best = payload
        return best
    except Exception:
        logging.debug('[calls] load_call_artifact failed', exc_info=True)
        return None


def _log_call_memory_safely(session):
    try:
        _log_to_character_memory(session)
    except Exception:
        logging.exception('[calls] memory log failed')


def _summarize_call(character, peer, header, lines, prompt, settings):
    """Пересказ звонка лесенкой моделей памяти одной строкой; None - не вышло."""
    import character_utils
    values = {'name': (character.get('name') or '').strip() or 'Персонаж', 'peer': peer}
    system_prompt = re.sub(r'\{(name|peer)\}', lambda match: values[match.group(1)], prompt)
    chain = character_utils._with_lite_successor(character_utils.memory_model_chain(character))
    text, error = character_utils.generate_chat_reply_original(
        model_name=chain[0], chain=chain, system_prompt=system_prompt,
        chat_history=[{'role': 'user', 'parts': [{'text': header + '\n' + '\n'.join(lines)}]}],
        config=character_utils.memory_generation_config(
            chain, bool(settings.get('allow_paid_overage'))))
    text = ' '.join((text or '').split())
    if error or not text:
        logging.warning(f'[calls] пересказ звонка для памяти не получен: {error or "пустой ответ"}')
        return None
    return text


def _log_to_character_memory(session):
    """Записать строку о звонке в memory_prompt активного персонажа.

    С транскриптом: `[... звонок N:NN, ...]: <пересказ моделью памяти>` по промпту
    `calls_memory_summary_prompt` (модель не ответила - только шапка; пустой промпт -
    последние реплики как есть). Без транскрипта (`calls_memory_transcript=False`) -
    только шапка со временем, направлением и длительностью. В режиме с транскриптом
    звонки без внятной речи собеседника пропускаем, иначе модель галлюцинирует
    «мы о чём-то говорили». Блокирует (запрос к модели) - звать вне Telethon-loop."""
    character_id = session.settings.get('active_character_id')
    if not character_id:
        return
    import character_utils
    character = character_utils.load_characters().get(character_id) or {}
    character_name = (character.get('name') or '').strip() or 'ты'
    peer = session.peer_name.strip() or f'ID {session.chat_id}'
    with_transcript = bool(session.settings.get('calls_memory_transcript', True))
    duration = int(session.ended_at - session.started_at) if session.ended_at else 0
    minutes, seconds = divmod(duration, 60)
    duration_text = f'{minutes}:{seconds:02d}' if minutes else f'{seconds} с'
    date_text = datetime.fromtimestamp(session.started_at).strftime('%Y-%m-%d %H:%M')
    if session.is_group:
        header = f'[{date_text} 📞 войс-чат {duration_text}, группа «{peer}»]'
        remote_label = 'Участники'
    else:
        direction = 'ты позвонил' if session.direction == 'outgoing' else 'тебе позвонил(а)'
        hung_up = ', ты положил(а) трубку' if session.ended_reason == 'bot_hung_up' else ''
        header = f'[{date_text} 📞 звонок {duration_text}, {direction} {peer}{hung_up}]'
        remote_label = peer

    body = ''
    if with_transcript:
        highlights = []
        for row in session._transcript:
            text = (row.get('text') or '').strip()
            if text:
                speaker = (character_name if row.get('role') == 'assistant'
                           else (row.get('speaker') or remote_label))
                highlights.append(f'{speaker}: {text}')
        user_lines = sum(1 for row in session._transcript if row.get('role') == 'user'
                         and (row.get('text') or '').strip())
        if user_lines < 1 or len(highlights) < 2:
            logging.info(f'[calls] {session.chat_id}: разговор пустой '
                         f'({len(highlights)} реплик), в память не пишем.')
            return
        prompt = session.settings.get('calls_memory_summary_prompt')
        if prompt is None:
            prompt = settings_manager.DEFAULT_CALL_SUMMARY_PROMPT
        if prompt.strip():
            summary_peer = f'группой «{peer}»' if session.is_group else peer
            body = _summarize_call(character, summary_peer, header, highlights, prompt,
                                   session.settings) or ''
        else:
            body = '; '.join(highlights[-6:])
    line = '\n' + header + (': ' + body if body else '')

    def mutate(record):
        record['memory_prompt'] = (record.get('memory_prompt', '') or '').rstrip() + line
        character_utils.count_memory_addition(record)
        return True

    updated = character_utils.update_character(character_id, mutate)
    if updated is not None:
        character_utils.memory_added(character_id, updated)
