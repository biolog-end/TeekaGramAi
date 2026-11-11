"""Проверки звонков без Telegram, ntgcalls-соединения и Gemini: всё внешнее - фейки."""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np

import calls
import settings_manager


class FakePytg:
    """Как py-tgcalls: play() без ожидающего входящего набирает собеседника сам."""

    def __init__(self):
        self.frames = []
        self.left = []
        self.ringing = {777}
        self.dialed = []

        async def request_call(user_id, g_a_hash, protocol, has_video):
            self.dialed.append(user_id)

        self._app = SimpleNamespace(request_call=request_call)

    async def play(self, chat_id, stream, config=None):
        await asyncio.sleep(0)
        if chat_id not in self.ringing:
            await self._app.request_call(chat_id, b'', None, False)

    async def record(self, chat_id, stream):
        await asyncio.sleep(0)

    async def send_frame(self, chat_id, device, data, info=None):
        self.frames.append((time.perf_counter(), bytes(data)))

    async def leave_call(self, chat_id, close=False):
        await asyncio.sleep(0)
        self.left.append(chat_id)


class FakeLive:
    """events: dict - событие, число - пауза перед следующим (генератор крутится в executor)."""

    def __init__(self, events=()):
        self._events = list(events)
        self.closed = False
        self.audio = []

    def start(self):
        pass

    def send_text(self, text, end_of_turn=True):
        pass

    def events(self):
        for item in self._events:
            if isinstance(item, (int, float)):
                time.sleep(item)
            else:
                yield item
        while not self.closed:
            time.sleep(0.05)
        yield {'type': 'closed'}

    def send_audio(self, pcm, sample_rate=16000):
        self.audio.append(pcm)

    def close(self):
        self.closed = True


def make_session(chat_id=777, active=True, live=None):
    session = calls.CallSession(chat_id=chat_id, direction='incoming', peer_name='Тест',
                                settings={'calls_save_recording': True, 'calls_memory_log': True,
                                          'calls_silence_timeout_s': 30, 'calls_max_duration_s': 300},
                                character_data={})
    session.started_at = time.time()
    session._last_voice_activity = session.started_at
    session._live_session = live or FakeLive()
    if active:
        session.status = 'active'
    calls._sessions[chat_id] = session
    return session


def sine(rate, seconds, freq=440.0, amp=8000.0):
    t = np.arange(int(rate * seconds)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.int16).tobytes()


def residual_vs_sine(pcm, rate, freq):
    """Доля сигнала, которую не объясняет чистая синусоида этой частоты (фаза любая)."""
    y = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)[200:-200]
    t = np.arange(len(y)) / rate
    basis = np.column_stack([np.sin(2 * np.pi * freq * t), np.cos(2 * np.pi * freq * t)])
    coef, *_ = np.linalg.lstsq(basis, y, rcond=None)
    return np.sqrt(np.mean((y - basis @ coef) ** 2)) / np.sqrt(np.mean(y ** 2))


class CallsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='teeka_calls_')
        self.patches = [
            patch.object(calls, 'private_path', lambda name: os.path.join(self.tmp, name)),
            patch.object(calls, '_pytg_app', FakePytg()),
            patch.object(calls, '_log_to_character_memory'),
            patch.object(calls.events, 'publish'),
        ]
        for item in self.patches:
            item.start()
        self.memory = calls._log_to_character_memory
        calls._sessions.clear()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        calls._sessions.clear()

    def saved(self):
        folder = os.path.join(self.tmp, calls.CALLS_DIR)
        if not os.path.isdir(folder):
            return []
        return [name for name in os.listdir(folder) if name.endswith('.json')]


class CloseTests(CallsTestCase):
    def test_close_from_consumer_task_finishes(self):
        async def scenario():
            session = make_session(live=FakeLive([{'type': 'closed'}]))
            session._consumer_task = asyncio.create_task(session._consume_live_events())
            try:
                await session._consumer_task
            except asyncio.CancelledError:
                pass
            return session

        session = asyncio.run(scenario())
        self.assertNotIn(session.chat_id, calls._sessions)
        self.assertEqual(calls._pytg_app.left, [session.chat_id])
        self.assertEqual(len(self.saved()), 1)

    def test_close_from_watchdog_finishes(self):
        async def scenario():
            session = make_session()
            session.settings['calls_silence_timeout_s'] = 0.5
            session._last_voice_activity = time.time() - 10
            session._watchdog_task = asyncio.create_task(session._watchdog())
            try:
                await asyncio.wait_for(session._watchdog_task, 5)
            except asyncio.CancelledError:
                pass
            return session

        session = asyncio.run(scenario())
        self.assertNotIn(session.chat_id, calls._sessions)
        self.assertEqual(calls._pytg_app.left, [session.chat_id])

    def test_call_that_never_connected_leaves_no_artifacts(self):
        async def scenario():
            session = make_session(active=False)
            await session.close('error')
            return session

        session = asyncio.run(scenario())
        self.assertNotIn(session.chat_id, calls._sessions)
        self.assertEqual(self.saved(), [])
        self.memory.assert_not_called()


class OutputPacingTests(CallsTestCase):
    def test_frames_are_10ms_and_realtime(self):
        speech = sine(calls.GEMINI_OUT_SAMPLE_RATE, 0.2)

        async def scenario():
            session = make_session()
            await session._handle_live_event({'type': 'audio', 'data': speech})
            session._pacer_task = asyncio.create_task(session._pace_output())
            await asyncio.sleep(0.4)
            session._closed = True
            await asyncio.wait_for(session._pacer_task, 2)

        asyncio.run(scenario())
        frames = calls._pytg_app.frames
        self.assertTrue(frames)
        self.assertEqual({len(data) for _, data in frames}, {960})
        voiced = [ts for ts, data in frames if any(data)]
        self.assertEqual(len(voiced), 20)
        self.assertGreater(voiced[-1] - voiced[0], 0.15)
        self.assertLess(abs(len(frames) - 40), 8)



def samples(buf):
    return np.frombuffer(bytes(buf), dtype=np.int16)


class BargeInTests(CallsTestCase):
    """Сервер обрывает генерацию; уже полученную речь бот глушит сам и не от первого шороха."""

    def speak(self, session, ms, gap_every=0):
        voice, quiet = sine(48000, 0.01, amp=3000), bytes(960)
        for i in range(ms // 10):
            session.on_user_pcm(quiet if gap_every and i % gap_every == gap_every - 1 else voice)

    def run_with(self, steps, settings=None):
        async def scenario():
            session = make_session()
            session.settings.update(settings or {})
            for step in steps:
                if callable(step):
                    step(session)
                else:
                    await session._handle_live_event(step)
            return session
        return asyncio.run(scenario())

    def test_server_interrupt_keeps_buffer_and_fades_its_end(self):
        session = self.run_with([{'type': 'audio', 'data': sine(24000, 2.0)}, {'type': 'interrupted'}])
        out = samples(session._out_pcm)
        self.assertEqual(len(out), 96000)
        self.assertLess(abs(int(out[-1])), 50)
        self.assertGreater(np.abs(out[:48000]).max(), 7000)

    def test_short_noise_does_not_cut(self):
        session = self.run_with([{'type': 'audio', 'data': sine(24000, 2.0)},
                                 lambda s: self.speak(s, 200)])
        self.assertEqual(len(samples(session._out_pcm)), 96000)

    def test_long_speech_fades_out_and_drops_rest_of_turn(self):
        session = self.run_with([{'type': 'audio', 'data': sine(24000, 2.0)},
                                 lambda s: self.speak(s, 500, gap_every=7),
                                 {'type': 'audio', 'data': sine(24000, 0.5)},
                                 {'type': 'text', 'role': 'assistant', 'text': 'хвост'}])
        out = samples(session._out_pcm)
        self.assertLessEqual(len(out), calls.TG_SAMPLE_RATE * 150 // 1000)
        self.assertLess(abs(int(out[-1])), 50)
        self.assertNotIn('хвост', [row['text'] for row in session._transcript])

    def test_reply_after_cut_is_played(self):
        session = self.run_with([{'type': 'audio', 'data': sine(24000, 2.0)},
                                 lambda s: self.speak(s, 500),
                                 {'type': 'interrupted'},
                                 {'type': 'audio', 'data': sine(24000, 1.0)}])
        self.assertGreater(len(samples(session._out_pcm)), 48000)

    def test_zero_threshold_never_cuts(self):
        session = self.run_with([{'type': 'audio', 'data': sine(24000, 2.0)},
                                 lambda s: self.speak(s, 1500)], {'calls_barge_in_ms': 0})
        self.assertEqual(len(samples(session._out_pcm)), 96000)


class LiveConfigTests(unittest.TestCase):
    def test_vad_settings_reach_live_config(self):
        captured = {}

        def fake_session(client, model, config, idle_s=120):
            captured['config'] = config

        with patch.object(calls, '_pick_gemini_key', return_value='k'), \
                patch.object(calls.ai_router, 'client_for', return_value=None), \
                patch.object(calls.ai_router, 'LiveStreamSession', fake_session):
            calls._build_live_session(1, {'calls_reply_pause_ms': 350}, {})
        vad = captured['config'].realtime_input_config.automatic_activity_detection
        self.assertEqual(vad.silence_duration_ms, 350)
        self.assertEqual(vad.start_of_speech_sensitivity, calls.genai_types.StartSensitivity.START_SENSITIVITY_LOW)


class NoCallbackTests(CallsTestCase):
    """Входящий сбросили, пока бот брал трубку, - бот не должен набирать в ответ."""

    def setUp(self):
        super().setUp()
        calls._guard_outgoing(calls._pytg_app)

    def start_incoming(self, during_history=None):
        async def history(session):
            if during_history:
                await during_history(session)
            return ''

        async def scenario():
            session = calls.CallSession(chat_id=777, direction='incoming', peer_name='Тест',
                                        settings={}, character_data={})
            calls._sessions[777] = session
            with patch.object(calls, '_build_live_session', return_value=FakeLive()), \
                    patch.object(calls.CallSession, '_fetch_recent_history', history):
                await session.start()
            return session

        return asyncio.run(scenario())

    def test_discard_while_preparing(self):
        async def discard(session):
            calls._pytg_app.ringing.clear()
            await calls._on_chat_update(calls.ChatUpdate(777, calls.ChatUpdate.Status.DISCARDED_CALL))

        self.start_incoming(discard)
        self.assertEqual(calls._pytg_app.dialed, [])
        self.assertNotIn(777, calls._sessions)

    def test_discard_before_answer(self):
        calls._pytg_app.ringing.clear()
        session = self.start_incoming()
        self.assertEqual(calls._pytg_app.dialed, [])
        self.assertNotIn(777, calls._sessions)
        self.assertEqual(session.status, 'ended')
        self.assertEqual(self.saved(), [])

    def test_outgoing_still_dials(self):
        calls._pytg_app.ringing.clear()

        async def scenario():
            with patch.object(calls, '_build_live_session', return_value=FakeLive()), \
                    patch.object(calls.CallSession, '_fetch_recent_history', return_value=''):
                await calls.start_outgoing_async(777, {}, {})
            await calls.discard_async(777)

        with patch.object(calls, 'is_available', return_value=True):
            asyncio.run(scenario())
        self.assertEqual(calls._pytg_app.dialed, [777])


class ResamplerTests(unittest.TestCase):
    def check(self, src, dst, chunk_ms):
        pcm = sine(src, 1.0)
        chunk = src * chunk_ms // 1000 * 2
        resampler = calls._StreamResampler(src, dst)
        out = b''.join(resampler.process(pcm[i:i + chunk]) for i in range(0, len(pcm), chunk))
        self.assertAlmostEqual(len(out) / 2 / dst, 1.0, delta=0.01)
        self.assertLess(residual_vs_sine(out, dst, 440.0), 0.002)

    def test_input_10ms_chunks_48k_to_16k(self):
        self.check(48000, 16000, 10)

    def test_output_80ms_chunks_24k_to_48k(self):
        self.check(24000, 48000, 80)


class TranscriptTests(CallsTestCase):
    def test_fragments_of_one_turn_are_one_row(self):
        async def scenario():
            session = make_session()
            for role, text in (('user', 'Ал'), ('user', 'ло?'), ('assistant', 'При'),
                               ('assistant', 'вет, как'), ('assistant', ' дела?')):
                await session._handle_live_event({'type': 'text', 'role': role, 'text': text})
            await session._handle_live_event({'type': 'turn_complete'})
            await session._handle_live_event({'type': 'text', 'role': 'assistant', 'text': 'Ещё'})
            return session

        session = asyncio.run(scenario())
        self.assertEqual([(row['role'], row['text']) for row in session._transcript],
                         [('user', 'Алло?'), ('assistant', 'Привет, как дела?'), ('assistant', 'Ещё')])


class WholeCallTests(CallsTestCase):
    def test_two_turns_then_remote_hangup(self):
        turn = sine(calls.GEMINI_OUT_SAMPLE_RATE, 0.1)
        live = FakeLive([0.05, {'type': 'text', 'role': 'user', 'text': 'Алло?'},
                         {'type': 'audio', 'data': turn}, {'type': 'text', 'role': 'assistant', 'text': 'Привет!'},
                         {'type': 'turn_complete'}, 0.1,
                         {'type': 'text', 'role': 'user', 'text': 'Как дела?'},
                         {'type': 'audio', 'data': turn}, {'type': 'text', 'role': 'assistant', 'text': 'Отлично.'},
                         {'type': 'turn_complete'}])
        user_frame = sine(48000, 0.01)

        async def scenario():
            session = calls.CallSession(chat_id=777, direction='incoming', peer_name='Тест',
                                        settings={'calls_save_recording': True}, character_data={})
            calls._sessions[777] = session
            with patch.object(calls, '_build_live_session', return_value=live), \
                    patch.object(calls.CallSession, '_fetch_recent_history', return_value=''):
                await session.start()
            for _ in range(30):
                calls._on_stream_frames(calls.StreamFrames(
                    777, calls.Direction.INCOMING, calls.Device.MICROPHONE,
                    [calls.Frame(1, user_frame, calls.Frame.Info())]))
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.3)
            await calls._on_chat_update(calls.ChatUpdate(777, calls.ChatUpdate.Status.DISCARDED_CALL))
            return session

        session = asyncio.run(scenario())
        self.assertNotIn(777, calls._sessions)
        self.assertTrue(live.closed)
        self.assertTrue(live.audio)
        saved = self.saved()
        self.assertEqual(len(saved), 1)
        with open(os.path.join(self.tmp, calls.CALLS_DIR, saved[0]), encoding='utf-8') as fp:
            payload = json.load(fp)
        self.assertEqual([row['text'] for row in payload['transcript']],
                         ['Алло?', 'Привет!', 'Как дела?', 'Отлично.'])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, calls.CALLS_DIR, saved[0][:-5] + '.wav')))
        voiced = sum(1 for _, data in calls._pytg_app.frames if any(data))
        self.assertEqual(voiced, 20)
        self.memory.assert_called_once()


class ArtifactLookupTests(CallsTestCase):
    def write(self, started, ended, chat_id=777):
        folder = os.path.join(self.tmp, calls.CALLS_DIR)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, 'call.json'), 'w', encoding='utf-8') as fp:
            json.dump({'call_id': 1, 'chat_id': chat_id, 'started_at': started.isoformat(),
                       'ended_at': ended.isoformat(), 'transcript': [{'role': 'user', 'text': 'Алло'}]}, fp)

    def test_message_date_in_another_timezone(self):
        started = datetime(2026, 7, 1, 12, 0, 0)
        self.write(started, started + timedelta(seconds=40))
        aware = started.astimezone().astimezone(timezone(timedelta(hours=5)))
        self.assertIsNotNone(calls.load_call_artifact(999, chat_id=777, msg_date=aware))

    def test_long_call_matches_by_start(self):
        started = datetime(2026, 7, 1, 12, 0, 0)
        self.write(started, started + timedelta(minutes=5))
        self.assertIsNotNone(calls.load_call_artifact(999, chat_id=777, msg_date=started.astimezone()))


class MemoryLogTests(unittest.TestCase):
    """Что уходит в память персонажа после отбоя."""

    def _run(self, transcript, peer_name='Соня', direction='incoming'):
        import character_utils
        session = calls.CallSession(chat_id=777, direction=direction, peer_name=peer_name,
                                    settings={'active_character_id': 'c1'}, character_data={})
        session.started_at = time.time() - 60
        session.ended_at = time.time()
        session._transcript = transcript
        chars = {'c1': {'name': 'Боб', 'memory_prompt': 'предыдущее.'}}
        with patch.object(character_utils, 'load_characters', return_value=chars), \
                patch.object(character_utils, 'save_characters') as save:
            calls._log_to_character_memory(session)
        return save.call_args[0][0]['c1']['memory_prompt'] if save.called else chars['c1']['memory_prompt']

    def test_includes_peer_and_direction(self):
        text = self._run([{'role': 'user', 'text': 'Алло?'},
                          {'role': 'assistant', 'text': 'Привет!'}])
        self.assertIn('📞 звонок', text)
        self.assertIn('тебе позвонил(а) Соня', text)
        self.assertIn('Соня: Алло?', text)
        self.assertIn('Боб: Привет!', text)

    def test_outgoing_direction(self):
        text = self._run([{'role': 'user', 'text': 'Да.'},
                          {'role': 'assistant', 'text': 'Привет!'}], direction='outgoing')
        self.assertIn('ты позвонил Соня', text)

    def test_empty_transcript_not_logged(self):
        text = self._run([])
        self.assertEqual(text, 'предыдущее.')

    def test_only_bot_speaking_not_logged(self):
        text = self._run([{'role': 'assistant', 'text': 'Алло?'},
                          {'role': 'assistant', 'text': 'Алло, слышно?'}])
        self.assertEqual(text, 'предыдущее.')

    def _run_without_transcript(self, transcript, peer_name='Соня', direction='incoming'):
        import character_utils
        session = calls.CallSession(chat_id=777, direction=direction, peer_name=peer_name,
                                    settings={'active_character_id': 'c1',
                                              'calls_memory_transcript': False},
                                    character_data={})
        session.started_at = time.time() - 60
        session.ended_at = time.time()
        session._transcript = transcript
        chars = {'c1': {'name': 'Боб', 'memory_prompt': 'предыдущее.'}}
        with patch.object(character_utils, 'load_characters', return_value=chars), \
                patch.object(character_utils, 'save_characters') as save:
            calls._log_to_character_memory(session)
        return save.call_args[0][0]['c1']['memory_prompt'] if save.called else chars['c1']['memory_prompt']

    def test_transcript_disabled_writes_header_only(self):
        text = self._run_without_transcript([{'role': 'user', 'text': 'Алло?'},
                                             {'role': 'assistant', 'text': 'Привет!'}])
        self.assertIn('📞 звонок', text)
        self.assertIn('тебе позвонил(а) Соня', text)
        self.assertNotIn('Соня: Алло?', text)
        self.assertNotIn('Боб: Привет!', text)

    def test_transcript_disabled_still_writes_empty_calls(self):
        text = self._run_without_transcript([])
        self.assertIn('📞 звонок', text)


class PromptAndHistoryTests(unittest.TestCase):
    """Инструкции разговора, окно истории, перекрытие calls_enabled."""

    def test_empty_prompt_adds_nothing(self):
        text = calls._build_phone_prompt(1, {'calls_phone_prompt': ''}, {})
        self.assertNotIn(calls.DEFAULT_PHONE_PROMPT.split('.')[0], text)
        self.assertEqual(settings_manager.DEFAULT_CHAT_SETTINGS['calls_phone_prompt'],
                         calls.DEFAULT_PHONE_PROMPT)

    def test_custom_prompt_fully_replaces_default(self):
        text = calls._build_phone_prompt(1, {'calls_phone_prompt': 'Отвечай одним словом.'}, {})
        self.assertIn('Отвечай одним словом.', text)
        self.assertNotIn('никаких команд sticker()', text)

    def test_history_limit_falls_back_to_num_messages(self):
        session = calls.CallSession(chat_id=1, direction='incoming', peer_name='',
                                    settings={'calls_history_recent_messages': 0,
                                              'num_messages_to_fetch': 42},
                                    character_data={})
        import telegram_utils
        captured = {}

        async def fake_fetch(client, chat_id, limit):
            captured['limit'] = limit
            return ''

        with patch.object(telegram_utils, 'client', object()), \
                patch.object(calls, '_fetch_recent', fake_fetch):
            asyncio.run(session._fetch_recent_history())
        self.assertEqual(captured['limit'], 42)

    def test_history_limit_respects_explicit_value(self):
        session = calls.CallSession(chat_id=1, direction='incoming', peer_name='',
                                    settings={'calls_history_recent_messages': 5,
                                              'num_messages_to_fetch': 42},
                                    character_data={})
        import telegram_utils
        captured = {}

        async def fake_fetch(client, chat_id, limit):
            captured['limit'] = limit
            return ''

        with patch.object(telegram_utils, 'client', object()), \
                patch.object(calls, '_fetch_recent', fake_fetch):
            asyncio.run(session._fetch_recent_history())
        self.assertEqual(captured['limit'], 5)


class AcceptFromAllTests(unittest.TestCase):
    """calls_accept_from_all перекрывает чатовый calls_enabled."""

    def _handle(self, chat_settings):
        import character_utils, settings_manager, telegram_utils
        taken = []

        async def fake_start(self):
            taken.append(self.chat_id)
            self.status = 'active'

        async def scenario():
            with patch.object(settings_manager, 'get_chat_settings', return_value=chat_settings), \
                    patch.object(character_utils, 'get_character', return_value={'name': 'Боб'}), \
                    patch.object(telegram_utils, 'client', None), \
                    patch.object(calls.CallSession, 'start', fake_start):
                calls._sessions.clear()
                await calls._handle_incoming(777)

        asyncio.run(scenario())
        calls._sessions.clear()
        return taken

    def test_disabled_everywhere_skips(self):
        self.assertEqual(self._handle({'calls_enabled': False, 'active_character_id': 'c1'}), [])

    def test_accept_from_all_takes_the_call(self):
        self.assertEqual(self._handle({'calls_enabled': False, 'calls_accept_from_all': True,
                                        'active_character_id': 'c1'}), [777])


if __name__ == '__main__':
    unittest.main()
