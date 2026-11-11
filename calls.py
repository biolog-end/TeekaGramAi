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

import app_state
import events
import settings_manager
from instance_paths import private_path

# --- Опциональная зависимость: ntgcalls/pytgcalls -----------------------------
AVAILABLE = False
IMPORT_ERROR = ''
try:
    from pytgcalls import PyTgCalls
    from pytgcalls.types import (ChatUpdate, Direction, Device, Frame,
                                 MediaStream, StreamFrames, CallConfig)
    from pytgcalls.types.stream.external_media import ExternalMedia
    from pytgcalls.types.stream.record_stream import RecordStream
    from pytgcalls.types.raw.audio_parameters import AudioParameters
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
    MediaStream = StreamFrames = CallConfig = ExternalMedia = AudioParameters = RecordStream = None  # type: ignore
    IMPORT_ERROR = str(exc)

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
SPEECH_GAP_MS = 200  # паузы между слогами короче этого не обрывают фразу
FADE_SAMPLES = TG_SAMPLE_RATE * 150 // 1000

DEFAULT_PHONE_PROMPT = settings_manager.DEFAULT_PHONE_PROMPT

# --- Константы по умолчанию для настроек --------------------------------------
DEFAULT_CALLS_SETTINGS = {
    'calls_enabled': False,
    'voice_name': 'Puck',
    'calls_live_model': 'gemini-3.8-live',
    'calls_phone_prompt': DEFAULT_PHONE_PROMPT,
    'calls_save_recording': True,
    'calls_memory_log': True,
    'calls_memory_transcript': True,
    'calls_max_duration_s': 300,
    'calls_silence_timeout_s': 30,
    'calls_history_recent_messages': 20,
    'calls_speech_rms': DEFAULT_SPEECH_RMS,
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


async def start_outgoing_async(chat_id, settings, character_data, peer_name=''):
    """Инициировать исходящий звонок. Возвращает (ok, error)."""
    if not is_available():
        return False, unavailable_reason()
    with _lock:
        if chat_id in _sessions:
            return False, 'Для этого чата уже идёт звонок.'
    if chat_id <= 0:
        return False, 'Звонить можно только в личные чаты.'
    try:
        session = CallSession(chat_id=chat_id, direction='outgoing', peer_name=peer_name,
                              settings=settings, character_data=character_data)
        with _lock:
            _sessions[chat_id] = session
        await session.start()
        return True, None
    except Exception as exc:
        logging.exception('[calls] start_outgoing failed')
        with _lock:
            _sessions.pop(chat_id, None)
        return False, str(exc)


async def discard_async(chat_id, reason='user'):
    """Положить трубку. Вызывается из UI."""
    with _lock:
        session = _sessions.get(int(chat_id))
    if session is None:
        return False, 'Нет активного звонка.'
    await session.close(reason)
    return True, None


# ---------------------------------------------------------------------------
# Внутренняя кухня
# ---------------------------------------------------------------------------

def _install_handlers(app):
    """Подвешивает обработчики ChatUpdate (входящий звонок) и StreamFrames (аудио)."""

    @app.on_update()
    async def _on_update(client, update):
        try:
            if isinstance(update, ChatUpdate):
                await _on_chat_update(update)
            elif isinstance(update, StreamFrames):
                _on_stream_frames(update)
        except Exception:
            logging.exception('[calls] handler failed')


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
    """Диспетчер ChatUpdate: входящий звонок, конец звонка."""
    chat_id = update.chat_id
    status = update.status

    if status == ChatUpdate.Status.INCOMING_CALL:
        logging.info(f'[calls] входящий звонок от {chat_id}')
        await _handle_incoming(chat_id)
    elif status & ChatUpdate.Status.DISCARDED_CALL:
        busy = ' - занято' if status & ChatUpdate.Status.BUSY_CALL else ''
        logging.info(f'[calls] звонок с {chat_id} завершён (DISCARDED{busy})')
        with _lock:
            session = _sessions.get(chat_id)
        if session is not None:
            await session.close('remote_discard')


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


async def _peer_name(chat_id):
    try:
        import telegram_utils
        if telegram_utils.client:
            entity = await telegram_utils.client.get_entity(chat_id)
            return (getattr(entity, 'first_name', '') or '') + ' ' + (getattr(entity, 'last_name', '') or '')
    except Exception:
        pass
    return ''


_logged_stream_shape = False  # лог первого StreamFrames: direction/device/размер


def _on_stream_frames(update):
    """Приходит из потока pytgcalls - толкаем в сессию.

    В pytgcalls Direction.INCOMING = StreamMode.PLAYBACK - то, что
    «проигрывалось бы в твоём устройстве», т.е. голос собеседника. Device может
    быть и MICROPHONE, и SPEAKER (зависит от того, как ядро маркирует поток в
    P2P). Берём любое Incoming-аудио, отфильтровываем свои исходящие (OUTGOING)
    и видео (CAMERA/SCREEN).
    """
    global _logged_stream_shape
    if not _logged_stream_shape and update.frames:
        _logged_stream_shape = True
        logging.info(f'[calls] первый StreamFrames: direction={update.direction} '
                     f'device={update.device} frames={len(update.frames)} '
                     f'first_size={len(update.frames[0].frame)}')
    if update.direction != Direction.INCOMING:
        return
    if update.device in (Device.CAMERA, Device.SCREEN):
        return
    with _lock:
        session = _sessions.get(update.chat_id)
    if session is None:
        return
    for frame in update.frames:
        session.on_user_pcm(frame.frame)


# ---------------------------------------------------------------------------
# Сессия одного звонка
# ---------------------------------------------------------------------------

@dataclass
class CallSession:
    """Одна P2P-сессия - жизненный цикл от accept() до close()."""
    chat_id: int
    direction: str  # 'incoming' | 'outgoing'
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
    _resample_in: Any = field(default_factory=lambda: _StreamResampler(TG_SAMPLE_RATE, GEMINI_IN_SAMPLE_RATE))
    _resample_out: Any = field(default_factory=lambda: _StreamResampler(GEMINI_OUT_SAMPLE_RATE, TG_SAMPLE_RATE))
    _live_session: Any = None
    _event_loop: Any = None
    _consumer_task: Any = None
    _watchdog_task: Any = None
    _pacer_task: Any = None
    _last_voice_activity: float = 0.0
    _closed: bool = False
    _audio_in_bytes: int = 0   # сколько PCM прилетело от собеседника (0 - тишина)
    _audio_out_bytes: int = 0  # сколько PCM отправили в звонок (0 - Gemini молчит)
    _logged_in: bool = False
    _logged_out: bool = False
    _reconnect_attempts: int = 0

    def snapshot(self):
        duration = self.ended_at - self.started_at if self.ended_at else time.time() - self.started_at if self.started_at else 0.0
        return {
            'status': self.status,
            'chat_id': self.chat_id,
            'direction': self.direction,
            'peer_name': self.peer_name.strip() or f'ID {self.chat_id}',
            'duration_s': int(duration) if duration > 0 else 0,
            'voice': self.settings.get('voice_name', 'Puck'),
            'model': self.settings.get('calls_live_model', 'gemini-3.8-live'),
            'call_id': self.call_id,
        }

    async def start(self):
        """Принять звонок (incoming) или инициировать (outgoing), поднять Gemini Live, запустить насосы."""
        self.started_at = time.time()
        self._last_voice_activity = self.started_at
        self._event_loop = asyncio.get_running_loop()

        # Собираем контекст до play(): мы уже в telegram_loop, iter_messages
        # должен быть await-ом, иначе run_coroutine_threadsafe → deadlock самого
        # себя на 10 с, звонящий успевает положить трубку → CallDeclined.
        recent_history = await self._fetch_recent_history()
        if self._closed:  # сбросили, пока собирали контекст
            return

        self._live_session = _build_live_session(self.chat_id, self.settings,
                                                 self.character_data, recent_history)
        self._live_session.start()
        self._consumer_task = asyncio.create_task(self._consume_live_events())

        audio_params = AudioParameters(bitrate=TG_SAMPLE_RATE, channels=1)
        media = MediaStream(media_path=ExternalMedia.AUDIO, audio_parameters=audio_params)
        try:
            await _pytg_app.play(self.chat_id, media, config=CallConfig(timeout=60))
        except _IncomingGone:
            logging.info(f'[calls] {self.chat_id}: входящий сбросили до ответа - не перезваниваем.')
            await self.close('missed')
            return
        except Exception:
            logging.exception(f'[calls] play() упал на chat {self.chat_id}')
            await self.close('error')
            return

        self.status = 'active'
        # Тишина считается от соединения: гудки исходящего - не молчание собеседника.
        self._last_voice_activity = time.time()
        self._watchdog_task = asyncio.create_task(self._watchdog())
        self._pacer_task = asyncio.create_task(self._pace_output())

        # play() настраивает только StreamMode.CAPTURE (наш исходящий поток).
        # Чтобы ядро начало отдавать нам входящий PCM собеседника как
        # StreamFrames(Direction.INCOMING, …) - нужно отдельно включить
        # StreamMode.PLAYBACK = EXTERNAL через record(RecordStream(audio=True)).
        # Без этого бот глухой: его микрофон работает, но ушей нет.
        try:
            await _pytg_app.record(self.chat_id, RecordStream(audio=True,
                                                              audio_parameters=audio_params))
            logging.info(f'[calls] запись входящего включена для {self.chat_id}')
        except Exception:
            logging.exception(f'[calls] record() упал на chat {self.chat_id} - бот не услышит собеседника')

        if self._closed:  # сбросили, пока включали запись
            return
        self._publish_event()
        logging.info(f'[calls] звонок {self.chat_id} активен ({self.direction})')

        # Для исходящего нужно, чтобы бот сам представился - иначе человек возьмёт
        # трубку и услышит тишину. Для входящего - молчим и ждём: пользователь
        # сам скажет «Алло?», сервер-side VAD Gemini это услышит и ответит.
        if self.direction == 'outgoing':
            try:
                self._live_session.send_text(
                    'Ты набрал этому человеку сам. Представься и объясни коротко, '
                    'зачем позвонил - в своём стиле, одно-два предложения.')
            except Exception:
                logging.warning('[calls] не удалось послать стартовую реплику Live-сессии', exc_info=True)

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

    def on_user_pcm(self, pcm_48k_bytes):
        """Называется из потока pytgcalls (не из нашего loop'а)."""
        if self._closed or not pcm_48k_bytes:
            return
        self._last_voice_activity = time.time()
        self._audio_in_bytes += len(pcm_48k_bytes)
        if not self._logged_in:
            self._logged_in = True
            logging.info(f'[calls] {self.chat_id}: первый фрейм от собеседника '
                         f'({len(pcm_48k_bytes)} байт PCM 48k).')
        if self.settings.get('calls_save_recording', True):
            self._wav_user_frames.append(pcm_48k_bytes)
        self._track_user_speech(pcm_48k_bytes)
        try:
            downsampled = self._resample_in.process(pcm_48k_bytes)
        except Exception:
            logging.warning('[calls] resample in failed', exc_info=True)
            return
        if self._live_session is not None:
            self._live_session.send_audio(downsampled, sample_rate=GEMINI_IN_SAMPLE_RATE)

    def _track_user_speech(self, pcm):
        """Глушит уже полученную речь бота, только когда собеседник говорит дольше порога.

        Генерацию обрывает сам Gemini (событие interrupted), но присланное до этого
        доигрывается: «угу» или шорох не затыкают бота на полуслове."""
        ms = len(pcm) // (TG_SAMPLE_RATE // 1000 * 2)
        level = np.sqrt(np.mean(np.frombuffer(pcm, dtype=np.int16).astype(np.float64) ** 2))
        speech_rms = int(self.settings.get('calls_speech_rms') or DEFAULT_SPEECH_RMS)
        if level >= speech_rms:
            self._speech_ms += self._gap_ms + ms
            self._gap_ms = 0
        elif self._speech_ms:
            self._gap_ms += ms
            if self._gap_ms > SPEECH_GAP_MS:
                self._speech_ms = self._gap_ms = 0
        threshold = int(self.settings.get('calls_barge_in_ms', 400))
        if threshold > 0 and self._speech_ms >= threshold and self._out_pcm and not self._cut:
            self._fade_out(now=True)
            self._cut = self._turn_open
            self._row_open = False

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
                                        self.character_data, '')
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
        self._last_voice_activity = time.time()
        return True

    async def _handle_live_event(self, event):
        kind = event.get('type')
        if kind == 'audio':
            data = event['data']
            if not data or self._cut:
                return
            self._turn_open = True
            self._last_voice_activity = time.time()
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
            if self._row_open and self._transcript[-1]['role'] == role:
                self._transcript[-1]['text'] += text
            elif text.strip():
                self._transcript.append({
                    'ts': round(time.time() - self.started_at, 2),
                    'role': role,
                    'text': text,
                })
                self._row_open = True
        elif kind == 'interrupted':
            # Генерация оборвана; присланное доигрываем, решает _track_user_speech.
            logging.info(f'[calls] {self.chat_id}: Gemini услышал собеседника, '
                         f'в буфере {len(self._out_pcm) / 2 / TG_SAMPLE_RATE:.1f} с речи')
            self._fade_out(now=False)
            self._turn_open = self._cut = self._row_open = False
        elif kind == 'turn_complete':
            self._last_voice_activity = time.time()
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
                frame = self._take_out_frame() or silence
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
        """Сторож: таймаут максимальной длительности + таймаут тишины."""
        max_duration = float(self.settings.get('calls_max_duration_s', 300))
        silence_timeout = float(self.settings.get('calls_silence_timeout_s', 30))
        while not self._closed:
            await asyncio.sleep(1.0)
            now = time.time()
            if now - self.started_at >= max_duration:
                logging.info(f'[calls] {self.chat_id}: max duration reached')
                await self.close('max_duration')
                return
            if silence_timeout > 0 and now - self._last_voice_activity >= silence_timeout:
                logging.info(f'[calls] {self.chat_id}: silence timeout')
                await self.close('silence')
                return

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
        for task in (self._consumer_task, self._watchdog_task, self._pacer_task):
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
                    await _pytg_app.leave_call(self.chat_id, close=True)
                except Exception:
                    logging.debug(f'[calls] leave_call({self.chat_id}) failed', exc_info=True)

            # Несостоявшийся звонок (сброшен до соединения) - ни файла, ни строки в памяти.
            if connected:
                try:
                    _save_artifacts(self)
                except Exception:
                    logging.exception('[calls] save artifacts failed')

                try:
                    if self.settings.get('calls_memory_log', True):
                        _log_to_character_memory(self)
                except Exception:
                    logging.exception('[calls] memory log failed')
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

def _build_live_session(chat_id, settings, character_data, recent_history=''):
    """Собрать LiveStreamSession: клиент → config → session."""
    import key_pool
    model = settings.get('calls_live_model') or 'gemini-3.8-live'
    secret = _pick_gemini_key()
    if secret is None:
        raise RuntimeError('Нет ни одного Gemini-ключа для Live-модели.')
    client = ai_router.client_for('gemini', secret)
    voice = settings.get('voice_name') or 'Puck'
    system = _build_phone_prompt(chat_id, settings, character_data, recent_history)
    # VAD Gemini: тишина до ответа - из настроек; низкая чувствительность начала речи,
    # чтобы шорох не обрывал генерацию.
    vad = genai_types.AutomaticActivityDetection(
        start_of_speech_sensitivity=genai_types.StartSensitivity.START_SENSITIVITY_LOW,
        silence_duration_ms=int(settings.get('calls_reply_pause_ms', 500)))
    config = ai_router.live_stream_config(
        model=model,
        system=system,
        voice=voice,
        temperature=settings.get('temperature'),
        extra={'realtime_input_config': genai_types.RealtimeInputConfig(automatic_activity_detection=vad)},
    )
    return ai_router.LiveStreamSession(client, model, config, idle_s=120)


def _pick_gemini_key():
    """Берём первый работоспособный ключ Gemini. Live не любит бесплатные ключи при `search`,
    но мы его не включаем в stream-режиме."""
    try:
        for entry in ai_router.keys.entries('gemini'):
            if entry.get('enabled', True):
                return entry['key']
    except Exception:
        logging.exception('[calls] keys lookup failed')
    return None


def _build_phone_prompt(chat_id, settings, character_data, recent_history=''):
    """Собрать системный промпт для разговора.

    Персонаж → телефонные правила → контекст чата → память → подготовленный
    снаружи свежий транскрипт (его зовёт `CallSession._fetch_recent_history`
    через `await`, не отсюда - чтобы не блочить `telegram_loop` на самого себя).
    Регулярный get_full_prompt_for_character не используется: там слишком
    много про `sticker()` и `image()`, здесь это только помешает."""
    parts = []
    personality = character_data.get('personality_prompt', '')
    if personality:
        parts.append(personality.strip())

    phone_prompt = (settings.get('calls_phone_prompt') or '').strip()
    if phone_prompt:
        parts.append(phone_prompt)

    ctx = settings.get('chat_context_prompt') or character_data.get('chat_context_prompt', '')
    if ctx:
        parts.append(f'### Контекст:\n{ctx.strip()}')

    memory = character_data.get('memory_prompt', '').strip()
    if memory:
        parts.append(f'### Что помнишь:\n{memory}')

    if recent_history:
        parts.append(f'### Последние сообщения в этом чате:\n{recent_history}')

    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    parts.append(f'### Сейчас: {now}. Ты говоришь по телефону.')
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


def _log_to_character_memory(session):
    """Записать строку о звонке в memory_prompt активного персонажа.

    С транскриптом: `[... звонок N:NN, ...]: <персонаж>: привет; <собеседник>: ...`.
    Без транскрипта (`calls_memory_transcript=False`) - только шапка со временем,
    направлением и длительностью: модель помнит факт звонка, но не его содержание.
    В режиме с транскриптом звонки без внятной речи собеседника пропускаем, иначе
    модель галлюцинирует «мы о чём-то говорили»."""
    character_id = session.settings.get('active_character_id')
    if not character_id:
        return
    import character_utils
    from shared_storage import file_lock
    with file_lock(character_utils.CHARACTERS_FILE):
        _append_call_memory(session, character_utils, character_id)


def _append_call_memory(session, character_utils, character_id):
    characters = character_utils.load_characters()
    character = characters.get(character_id)
    if not character:
        return
    character_name = (character.get('name') or '').strip() or 'ты'
    peer = session.peer_name.strip() or f'ID {session.chat_id}'
    with_transcript = bool(session.settings.get('calls_memory_transcript', True))
    highlights = []
    if with_transcript:
        for row in session._transcript:
            text = (row.get('text') or '').strip()
            if text:
                speaker = character_name if row.get('role') == 'assistant' else peer
                highlights.append(f'{speaker}: {text}')
        user_lines = sum(1 for row in session._transcript if row.get('role') == 'user'
                         and (row.get('text') or '').strip())
        if user_lines < 1 or len(highlights) < 2:
            logging.info(f'[calls] {session.chat_id}: разговор пустой '
                         f'({len(highlights)} реплик), в память не пишем.')
            return
    duration = int(session.ended_at - session.started_at) if session.ended_at else 0
    minutes, seconds = divmod(duration, 60)
    duration_text = f'{minutes}:{seconds:02d}' if minutes else f'{seconds} с'
    date_text = datetime.fromtimestamp(session.started_at).strftime('%Y-%m-%d %H:%M')
    direction = 'ты позвонил' if session.direction == 'outgoing' else 'тебе позвонил(а)'
    header = f'[{date_text} 📞 звонок {duration_text}, {direction} {peer}]'
    if highlights:
        line = '\n' + header + ': ' + '; '.join(highlights[-6:])
    else:
        line = '\n' + header
    character['memory_prompt'] = (character.get('memory_prompt', '') or '').rstrip() + line
    if character_utils.save_characters(characters):
        character_utils.publish_memory(character_id, character['memory_prompt'])
