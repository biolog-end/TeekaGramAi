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
        self.video_frames = []
        self.left = []
        self.left_close = []
        self.play_configs = []
        self.play_streams = []
        self.record_streams = []
        self.play_error = None
        self.ringing = {777}
        self.dialed = []

        async def request_call(user_id, g_a_hash, protocol, has_video):
            self.dialed.append(user_id)

        self._app = SimpleNamespace(request_call=request_call)

    async def play(self, chat_id, stream, config=None):
        await asyncio.sleep(0)
        self.play_configs.append((chat_id, config))
        self.play_streams.append((chat_id, stream))
        if self.play_error is not None:
            raise self.play_error
        if chat_id > 0 and chat_id not in self.ringing:
            await self._app.request_call(chat_id, b'', None, False)

    async def record(self, chat_id, stream):
        await asyncio.sleep(0)
        self.record_streams.append((chat_id, stream))

    async def send_frame(self, chat_id, device, data, info=None):
        if device == calls.Device.CAMERA:
            self.video_frames.append((time.perf_counter(), bytes(data), info))
        else:
            self.frames.append((time.perf_counter(), bytes(data)))

    async def leave_call(self, chat_id, close=False):
        await asyncio.sleep(0)
        self.left.append(chat_id)
        self.left_close.append((chat_id, close))


class FakeLive:
    """events: dict - событие, число - пауза перед следующим (генератор крутится в executor)."""

    def __init__(self, events=(), *, supports_text_input=True):
        self._events = list(events)
        self.closed = False
        self.audio = []
        self.videos = []
        self.texts = []
        self.text_calls = []
        self.supports_text_input = supports_text_input

    def start(self):
        pass

    def send_text(self, text, end_of_turn=True):
        self.texts.append(text)
        self.text_calls.append((text, end_of_turn))

    def send_video(self, data, mime_type='image/jpeg', stream_id=None):
        self.videos.append((bytes(data), mime_type, stream_id))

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


class HangUpTests(CallsTestCase):
    """Модель кладёт трубку функцией hang_up."""

    def tools_for(self, chat_id, settings):
        captured = {}

        def fake_session(client, model, config, idle_s=120):
            captured['config'] = config

        with patch.object(calls, '_pick_gemini_key', return_value='k'), \
                patch.object(calls.ai_router, 'client_for', return_value=None), \
                patch.object(calls.ai_router, 'LiveStreamSession', fake_session):
            calls._build_live_session(chat_id, settings, {})
        tools = captured['config'].tools or []
        return [decl.name for tool in tools for decl in tool.function_declarations or []]

    def test_tool_declared_only_with_prompt_and_only_in_private_calls(self):
        prompt = {'calls_hang_up_prompt': 'Клади трубку, когда попрощались.'}
        self.assertEqual(self.tools_for(1, prompt), [calls.HANG_UP_TOOL])
        self.assertEqual(self.tools_for(1, {'calls_hang_up_prompt': '  '}), [])
        self.assertEqual(self.tools_for(-100, prompt), [])

    def test_prompt_reaches_system_instruction(self):
        text = calls._build_phone_prompt(1, {'calls_hang_up_prompt': 'Клади трубку сам.'}, {})
        self.assertIn('Клади трубку сам.', text)
        self.assertNotIn('Клади трубку сам.', calls._build_phone_prompt(-100, {'calls_hang_up_prompt': 'Клади трубку сам.'}, {}))
        self.assertEqual(settings_manager.DEFAULT_CHAT_SETTINGS['calls_hang_up_prompt'], calls.DEFAULT_HANG_UP_PROMPT)

    def test_goodbye_is_played_before_hanging_up(self):
        goodbye = sine(calls.GEMINI_OUT_SAMPLE_RATE, 0.3)

        async def scenario():
            session = make_session()
            session._pacer_task = asyncio.create_task(session._pace_output())
            await session._handle_live_event({'type': 'audio', 'data': goodbye})
            await session._handle_live_event({'type': 'tool_call', 'calls': [
                {'id': 'c1', 'name': calls.HANG_UP_TOOL, 'args': {}}]})
            self.assertFalse(session._closed)
            await asyncio.wait_for(session._hang_up_task, 5)
            return session

        session = asyncio.run(scenario())
        self.assertEqual(session.ended_reason, 'bot_hung_up')
        self.assertNotIn(session.chat_id, calls._sessions)
        self.assertEqual(calls._pytg_app.left, [session.chat_id])
        voiced = [data for _, data in calls._pytg_app.frames if any(data)]
        self.assertEqual(len(voiced), 30)

    def test_other_functions_are_ignored(self):
        async def scenario():
            session = make_session()
            await session._handle_live_event({'type': 'tool_call', 'calls': [{'id': 'c1', 'name': 'x', 'args': {}}]})
            return session

        session = asyncio.run(scenario())
        self.assertIsNone(session._hang_up_task)
        self.assertFalse(session._closed)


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

    def setUp(self):
        import character_utils
        self.model = patch.object(character_utils, 'generate_chat_reply_original',
                                  return_value=(None, 'нет сети')).start()
        self.addCleanup(patch.stopall)

    def _run(self, transcript, peer_name='Соня', direction='incoming', **settings):
        import character_utils
        session = calls.CallSession(chat_id=777, direction=direction, peer_name=peer_name,
                                    settings={'active_character_id': 'c1', **settings},
                                    character_data={})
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
                          {'role': 'assistant', 'text': 'Привет!'}], calls_memory_summary_prompt='')
        self.assertIn('📞 звонок', text)
        self.assertIn('тебе позвонил(а) Соня', text)
        self.assertIn('Соня: Алло?', text)
        self.assertIn('Боб: Привет!', text)
        self.model.assert_not_called()

    def test_summary_by_memory_models(self):
        self.model.return_value = ('Соня звала  гулять\nв субботу.', None)
        lines = [{'role': 'user', 'text': 'Алло?'}, {'role': 'assistant', 'text': 'Привет!'}] * 5
        text = self._run(lines, calls_memory_summary_prompt='Ты {name}, звонил(а) {peer}.')
        self.assertTrue(text.endswith('тебе позвонил(а) Соня]: Соня звала гулять в субботу.'))
        kwargs = self.model.call_args.kwargs
        self.assertEqual(kwargs['system_prompt'], 'Ты Боб, звонил(а) Соня.')
        request = kwargs['chat_history'][0]['parts'][0]['text']
        self.assertIn('📞 звонок', request)
        self.assertEqual(request.count('Соня: Алло?'), 5)

    def test_summary_failure_writes_header_only(self):
        text = self._run([{'role': 'user', 'text': 'Алло?'}, {'role': 'assistant', 'text': 'Привет!'}])
        self.assertTrue(text.endswith('тебе позвонил(а) Соня]'))
        self.assertNotIn('Алло', text)

    def test_outgoing_direction(self):
        text = self._run([{'role': 'user', 'text': 'Да.'},
                          {'role': 'assistant', 'text': 'Привет!'}], direction='outgoing')
        self.assertIn('ты позвонил Соня', text)
        self.assertNotIn('трубку', text)

    def test_bot_hung_up_is_remembered(self):
        import character_utils
        session = calls.CallSession(chat_id=777, direction='incoming', peer_name='Соня',
                                    settings={'active_character_id': 'c1'}, character_data={})
        session.started_at, session.ended_at = time.time() - 60, time.time()
        session.ended_reason = 'bot_hung_up'
        session._transcript = [{'role': 'user', 'text': 'Пока!'}, {'role': 'assistant', 'text': 'Давай.'}]
        chars = {'c1': {'name': 'Боб', 'memory_prompt': ''}}
        with patch.object(character_utils, 'load_characters', return_value=chars), \
                patch.object(character_utils, 'save_characters') as save:
            calls._log_to_character_memory(session)
        self.assertIn('тебе позвонил(а) Соня, ты положил(а) трубку]', save.call_args[0][0]['c1']['memory_prompt'])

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

    def test_group_voice_chat_memory_log_format(self):
        import character_utils
        session = calls.CallSession(chat_id=-100777, direction='group', peer_name='ОВЕРЧЕССНИКИ',
                                    settings={'active_character_id': 'c1',
                                              'calls_memory_summary_prompt': ''},
                                    character_data={})
        session.started_at = time.time() - 75
        session.ended_at = time.time()
        session._transcript = [{'role': 'user', 'speaker': 'Саша', 'text': 'Всем привет'},
                               {'role': 'user', 'text': 'Ага'},
                               {'role': 'assistant', 'text': 'Здарова!'}]
        chars = {'c1': {'name': 'Махир', 'memory_prompt': ''}}
        with patch.object(character_utils, 'load_characters', return_value=chars), \
                patch.object(character_utils, 'save_characters') as save:
            calls._log_to_character_memory(session)
        logged = save.call_args[0][0]['c1']['memory_prompt']
        self.assertIn('📞 войс-чат', logged)
        self.assertIn('группа «ОВЕРЧЕССНИКИ»', logged)
        self.assertIn('Саша: Всем привет', logged)
        self.assertIn('Участники: Ага', logged)
        self.assertIn('Махир: Здарова!', logged)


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


class SilenceNudgeTests(CallsTestCase):
    """Пинг тишины в обычном звонке («...») и корректный таймаут при реальной тишине."""

    def test_sends_ellipsis_after_silence_even_with_silent_pcm_frames(self):
        live = FakeLive()

        async def scenario():
            session = make_session(live=live)
            session.settings['calls_silence_nudge_s'] = 0.15
            session.settings['calls_silence_timeout_s'] = 0
            session._watchdog_poll_s = 0.05
            session._last_voice_activity = time.time()
            session._last_turn_activity = session._last_voice_activity
            session._watchdog_task = asyncio.create_task(session._watchdog())
            # Поступают пустые/тихие PCM-фреймы (ниже порога RMS) — они не должны сбрасывать тишину!
            quiet = sine(48000, 0.01, amp=40)
            for _ in range(8):
                session.on_user_pcm(quiet)
                await asyncio.sleep(0.03)
            await session.close('user')

        asyncio.run(scenario())
        self.assertGreaterEqual(len(live.texts), 1)
        self.assertEqual(live.texts[0], '...')

    def test_does_not_nudge_while_bot_is_speaking_and_respects_silence_timeout(self):
        live = FakeLive()

        async def scenario():
            session = make_session(live=live)
            session.settings['calls_silence_nudge_s'] = 0.1
            session.settings['calls_silence_timeout_s'] = 0.35
            session.settings['calls_silence_nudge_text'] = 'ау...'
            session._watchdog_poll_s = 0.05
            session._last_voice_activity = time.time()
            session._last_turn_activity = session._last_voice_activity
            session._turn_open = True
            session._watchdog_task = asyncio.create_task(session._watchdog())
            await asyncio.sleep(0.15)
            during_speaking = list(live.texts)
            session._turn_open = False
            await asyncio.wait_for(session._watchdog_task, 2)
            return session, during_speaking

        session, during_speaking = asyncio.run(scenario())
        self.assertEqual(during_speaking, [])
        self.assertIn('ау...', live.texts)
        self.assertEqual(session.ended_reason, 'silence')

    def test_prompt_mentions_nudge_cue_when_enabled(self):
        prompt = calls._build_phone_prompt(1, {'calls_phone_prompt': 'Правило.',
                                               'calls_silence_nudge_s': 10,
                                               'calls_silence_nudge_text': '...'}, {})
        self.assertIn('«...»', prompt)
        self.assertIn('собеседник молчит', prompt)


class GroupVoiceChatTests(CallsTestCase):
    """Групповые голосовые чаты: вход, GroupCallConfig, close=False, микшер, шумодав, отдельные пороги."""

    def test_join_and_leave_group_voice_chat(self):
        live = FakeLive()
        group_id = -1003986598731

        async def scenario():
            with patch.object(calls, 'is_available', return_value=True), \
                    patch.object(calls, '_build_live_session', return_value=live), \
                    patch.object(calls.CallSession, '_fetch_recent_history', return_value=''):
                ok, err = await calls.start_outgoing_async(
                    group_id, {'group_calls_auto_start': False}, {}, peer_name='ОВЕРЧЕССНИКИ')
                snap = calls.get_state(group_id)
                await calls.discard_async(group_id)
            return ok, err, snap

        ok, err, snap = asyncio.run(scenario())
        self.assertTrue(ok, err)
        self.assertIsNone(err)
        self.assertTrue(snap['is_group'])
        self.assertEqual(snap['direction'], 'group')
        self.assertEqual(snap['status'], 'active')
        # Передан GroupCallConfig (не CallConfig), бот не начинает сам с «ты набрал сам»,
        # а при выходе close=False чтобы не закрыть войс-чат для всей группы.
        self.assertEqual(len(calls._pytg_app.play_configs), 1)
        self.assertIsInstance(calls._pytg_app.play_configs[0][1], calls.GroupCallConfig)
        self.assertFalse(calls._pytg_app.play_configs[0][1].auto_start)
        self.assertEqual(live.texts, [])
        self.assertEqual(calls._pytg_app.left_close, [(group_id, False)])

    def test_no_active_group_call_returns_friendly_error(self):
        group_id = -100123456
        calls._pytg_app.play_error = calls.NoActiveGroupCall()

        async def scenario():
            with patch.object(calls, 'is_available', return_value=True), \
                    patch.object(calls, '_build_live_session', return_value=FakeLive()), \
                    patch.object(calls.CallSession, '_fetch_recent_history', return_value=''):
                return await calls.start_outgoing_async(group_id, {}, {}, peer_name='Тест')

        ok, err = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertIn('нет активного голосового чата', err)
        self.assertNotIn(group_id, calls._sessions)

    def test_closed_voice_chat_event_closes_group_session(self):
        group_id = -100999

        async def scenario():
            session = make_session(chat_id=group_id)
            await calls._on_chat_update(calls.ChatUpdate(group_id, calls.ChatUpdate.Status.CLOSED_VOICE_CHAT))
            return session

        session = asyncio.run(scenario())
        self.assertEqual(session.ended_reason, 'voice_chat_closed')
        self.assertNotIn(group_id, calls._sessions)

    def test_mix_incoming_frames_combines_simultaneous_speakers(self):
        a = np.full(480, 10000, dtype=np.int16).tobytes()
        b = np.full(480, 15000, dtype=np.int16).tobytes()
        mixed = calls._mix_incoming_frames([
            calls.Frame(101, a, calls.Frame.Info()),
            calls.Frame(202, b, calls.Frame.Info()),
        ])
        self.assertEqual(len(mixed), 1)
        arr = np.frombuffer(mixed[0], dtype=np.int16)
        self.assertTrue(np.all(arr == 25000))

        # Один ssrc (последовательные фреймы) не склеивается в один слот.
        seq = calls._mix_incoming_frames([
            calls.Frame(101, a, calls.Frame.Info()),
            calls.Frame(101, b, calls.Frame.Info()),
        ])
        self.assertEqual(len(seq), 2)

    def test_group_noise_gate_and_separate_thresholds(self):
        live = FakeLive()
        session = make_session(chat_id=-100555, live=live)
        session.settings.update({
            'calls_speech_rms': 100,          # личный порог ниже
            'group_calls_speech_rms': 800,    # групповой порог выше
            'group_calls_noise_gate': True,
            'group_calls_barge_in_ms': 200,
        })
        # Шум амплитудой 300 (RMS ~212) — выше личного порога, но ниже группового (800).
        noise = sine(48000, 0.01, amp=300)
        for _ in range(5):
            session.on_user_pcm(noise)
        # Шумодав заглушил все фреймы в ноль перед отправкой в Live.
        self.assertTrue(all(not any(chunk) for chunk in live.audio))

        # Громкая речь (амплитуда 4000, RMS ~2828) открывает gate и проходит в Live.
        live.audio.clear()
        voice = sine(48000, 0.01, amp=4000)
        for _ in range(5):
            session.on_user_pcm(voice)
        self.assertTrue(any(any(chunk) for chunk in live.audio))

    def test_group_live_config(self):
        captured = {}

        def fake_session(client, model, config, idle_s=120):
            captured['config'] = config

        with patch.object(calls, '_pick_gemini_key', return_value='k'), \
                patch.object(calls.ai_router, 'client_for', return_value=None), \
                patch.object(calls.ai_router, 'LiveStreamSession', fake_session):
            calls._build_live_session(-100777, {
                'calls_reply_pause_ms': 400,
                'group_calls_reply_pause_ms': 1100,
                'group_calls_vad_sensitivity': 'high',
                'group_calls_prompt': 'Групповое правило.',
            }, {}, peer_name='ОВЕРЧЕССНИКИ')
        vad = captured['config'].realtime_input_config.automatic_activity_detection
        self.assertEqual(vad.silence_duration_ms, 1100)
        self.assertEqual(vad.start_of_speech_sensitivity, calls.genai_types.StartSensitivity.START_SENSITIVITY_HIGH)
        self.assertIn('Групповое правило.', captured['config'].system_instruction)
        self.assertIn('ОВЕРЧЕССНИКИ', captured['config'].system_instruction)

    def test_identifies_speakers_by_ssrc_and_tags_transcript(self):
        live = FakeLive()
        session = make_session(chat_id=-100888, live=live)
        session.settings['group_calls_identify_speakers'] = True
        session.settings['group_calls_speech_rms'] = 300
        session._register_participant(10, source=1111, muted=False)
        session._register_participant(20, source=2222, muted=False)
        session._uid_to_name[10] = 'Саша'
        session._uid_to_name[20] = 'Петя'

        voice = sine(48000, 0.01, amp=3500)
        quiet = sine(48000, 0.01, amp=50)

        async def scenario():
            # Говорит Саша (ssrc=1111)
            session.detect_frame_speaker([
                calls.Frame(1111, voice, calls.Frame.Info()),
                calls.Frame(2222, quiet, calls.Frame.Info()),
            ])
            await session._handle_live_event({'type': 'text', 'role': 'user', 'text': 'привет'})
            snap1 = session.snapshot()

            # Переключился на Петю (ssrc=2222)
            session.detect_frame_speaker([
                calls.Frame(1111, quiet, calls.Frame.Info()),
                calls.Frame(2222, voice, calls.Frame.Info()),
            ])
            await session._handle_live_event({'type': 'text', 'role': 'user', 'text': 'здарова'})
            snap2 = session.snapshot()
            return snap1, snap2

        snap1, snap2 = asyncio.run(scenario())
        self.assertEqual(snap1['active_speaker'], 'Саша')
        self.assertEqual(snap2['active_speaker'], 'Петя')
        # Метки спикеров отправляются с end_of_turn=False, чтобы не обрывать реплику.
        self.assertEqual(live.text_calls, [
            ('[Сейчас говорит: Саша]', False),
            ('[Сейчас говорит: Петя]', False),
        ])
        self.assertEqual([(r['speaker'], r['text']) for r in session._transcript], [
            ('Саша', 'привет'),
            ('Петя', 'здарова'),
        ])

    def test_mixed_ssrc_zero_falls_back_to_raw_active_date_and_join_leave(self):
        live = FakeLive()
        session = make_session(chat_id=-100889, live=live)
        session.settings['group_calls_identify_speakers'] = True
        session.settings['group_calls_speech_rms'] = 300
        session._uid_to_name[42] = 'Катя'

        voice = sine(48000, 0.01, amp=3500)

        async def scenario():
            raw_p = SimpleNamespace(
                peer=SimpleNamespace(user_id=42),
                source=9999,
                muted=False,
                left=False,
                is_self=False,
                active_date=time.time(),
            )
            await session.on_raw_participants([raw_p])
            # Смешанный поток с ssrc=0: фолбэк определяет Катю по active_date.
            session.detect_frame_speaker([calls.Frame(0, voice, calls.Frame.Info())])

            part_obj = SimpleNamespace(user_id=42, source=9999, muted=False)
            await session.on_participant_update(calls.GroupCallParticipant.Action.LEFT, part_obj)

        asyncio.run(scenario())
        self.assertIn(('[Сейчас говорит: Катя]', False), live.text_calls)
        self.assertIn(('[Из войс-чата вышел: Катя]', False), live.text_calls)


class DuplexAndVideoTests(CallsTestCase):
    """Gemini Live Duplex 1 (Interactions API) и видеозвонки в Telegram."""

    def test_duplex_live_config_and_prompt(self):
        captured = {}

        def fake_session(client, model, config, idle_s=120):
            captured['model'] = model
            captured['config'] = config

        with patch.object(calls, '_pick_gemini_key', return_value='k'), \
                patch.object(calls.ai_router, 'client_for', return_value=None), \
                patch.object(calls.ai_router, 'LiveStreamSession', fake_session):
            calls._build_live_session(
                777,
                {
                    'calls_live_model': 'gemini-live-duplex-1',
                    'voice_name': 'Zephyr',
                    'calls_hang_up_prompt': 'Клади трубку в конце.',
                    'calls_duplex_thinking_level': 'low',
                    'calls_duplex_proactive_audio': True,
                    'calls_duplex_proactive_video': True,
                    'calls_video_enabled': True,
                },
                {'name': 'Боб', 'personality_prompt': 'Ты Боб.'},
                opening='Скажи привет!',
            )
        self.assertEqual(captured['model'], 'gemini-live-duplex-1')
        cfg = captured['config']
        self.assertIsInstance(cfg, dict)
        self.assertFalse(cfg['store'])
        self.assertIn('Скажи привет!', cfg['system_instruction'])
        self.assertIn('камеру или демонстрацию экрана', cfg['system_instruction'])
        gen = cfg['generation_config']
        self.assertEqual(gen['thinking_level'], 'low')
        self.assertEqual(gen['speech_config'], [{'voice': 'Zephyr'}])
        self.assertEqual(gen['proactivity_config'], {'proactive_audio': True, 'proactive_video': True})
        self.assertEqual(cfg['tools'][0]['name'], calls.HANG_UP_TOOL)

    def test_duplex_outgoing_skips_send_text_and_full_duplex_interrupt(self):
        live = FakeLive(supports_text_input=False)
        captured_opening = {}

        def fake_build(chat_id, settings, character_data, recent_history='', peer_name='', opening=''):
            captured_opening['opening'] = opening
            return live

        async def scenario():
            with patch.object(calls, 'is_available', return_value=True), \
                    patch.object(calls, '_build_live_session', fake_build), \
                    patch.object(calls.CallSession, '_fetch_recent_history', return_value=''):
                ok, err = await calls.start_outgoing_async(
                    777,
                    {'calls_live_model': 'gemini-live-duplex-1', 'calls_barge_in_ms': 200},
                    {'name': 'Боб'},
                    peer_name='Тест',
                    opening='Напомни про чай',
                )
                session = calls._sessions[777]
                # Duplex 1 не режет свой буфер локально по barge_in_ms (бэкченнелинг),
                # а мгновенно гасит его по серверному событию interrupted.
                await session._handle_live_event({'type': 'audio', 'data': sine(24000, 1.5)})
                loud = sine(48000, 0.01, amp=4000)
                for _ in range(30):
                    session.on_user_pcm(loud)
                before_interrupt = len(samples(session._out_pcm))
                await session._handle_live_event({'type': 'interrupted'})
                after_interrupt = len(samples(session._out_pcm))
                await calls.discard_async(777)
            return ok, err, before_interrupt, after_interrupt

        ok, err, before_int, after_int = asyncio.run(scenario())
        self.assertTrue(ok, err)
        self.assertEqual(captured_opening['opening'], 'Напомни про чай')
        self.assertEqual(live.texts, [])
        self.assertGreater(before_int, 48000)
        self.assertLessEqual(after_int, calls.FADE_SAMPLES)

    def test_i420_to_jpeg_and_rgb_to_i420_roundtrip_with_rotation(self):
        from PIL import Image
        img = Image.new('RGB', (160, 80), (200, 60, 40))
        i420 = calls._rgb_to_i420(img, width=160, height=80)
        self.assertEqual(len(i420), 160 * 80 * 3 // 2)
        jpeg = calls._i420_to_jpeg(i420, 160, 80, rotation=90)
        self.assertIsNotNone(jpeg)
        self.assertEqual(jpeg[:2], b'\xff\xd8')
        decoded = Image.open(calls.io.BytesIO(jpeg))
        self.assertEqual(decoded.size, (80, 160))

    def test_incoming_camera_and_screen_frames_throttled_and_sent(self):
        from PIL import Image
        live = FakeLive()
        session = make_session(chat_id=777, live=live)
        session.settings.update({'calls_live_model': 'gemini-live-duplex-1', 'calls_video_enabled': True, 'calls_video_fps': 1.0})
        i420 = calls._rgb_to_i420(Image.new('RGB', (120, 80), (40, 180, 90)), width=120, height=80)
        frame = calls.Frame(1, i420, calls.Frame.Info(width=120, height=80))

        # Два подряд кадра с камеры — второй отбрасывается троттлингом 1 FPS,
        # а демонстрация экрана (другой stream_id) проходит независимо.
        calls._on_stream_frames(calls.StreamFrames(777, calls.Direction.INCOMING, calls.Device.CAMERA, [frame]))
        calls._on_stream_frames(calls.StreamFrames(777, calls.Direction.INCOMING, calls.Device.CAMERA, [frame]))
        calls._on_stream_frames(calls.StreamFrames(777, calls.Direction.INCOMING, calls.Device.SCREEN, [frame]))

        self.assertEqual(len(live.videos), 2)
        self.assertEqual([v[2] for v in live.videos], ['camera', 'screen'])
        self.assertTrue(all(v[0][:2] == b'\xff\xd8' and v[1] == 'image/jpeg' for v in live.videos))
        snap = session.snapshot()
        self.assertTrue(snap['receiving_video'])
        self.assertEqual(snap['video_stream'], 'screen')
        self.assertEqual(snap['video_frames_in'], 2)
        self.assertTrue(snap['is_duplex'])

    def test_outgoing_video_call_enables_camera_and_record_video(self):
        live = FakeLive()

        async def scenario():
            with patch.object(calls, 'is_available', return_value=True), \
                    patch.object(calls, '_build_live_session', return_value=live), \
                    patch.object(calls.CallSession, '_fetch_recent_history', return_value=''):
                ok, err = await calls.start_outgoing_async(
                    777, {'calls_video_enabled': True}, {'name': 'Алиса'}, peer_name='Тест', video=True)
                await asyncio.sleep(0.25)
                snap = calls.get_state(777)
                await calls.discard_async(777)
            return ok, err, snap

        ok, err, snap = asyncio.run(scenario())
        self.assertTrue(ok, err)
        self.assertTrue(snap['outgoing_video'])
        self.assertEqual(len(calls._pytg_app.play_streams), 1)
        play_stream = calls._pytg_app.play_streams[0][1]
        self.assertIsNotNone(play_stream.camera)
        rec_stream = calls._pytg_app.record_streams[0][1]
        self.assertIsNotNone(rec_stream.camera)
        self.assertIsNotNone(rec_stream.screen)
        self.assertTrue(calls._pytg_app.video_frames)
        self.assertEqual(len(calls._pytg_app.video_frames[0][1]),
                         calls.VIDEO_OUT_WIDTH * calls.VIDEO_OUT_HEIGHT * 3 // 2)

    def test_live_models_route_exposes_duplex_flag(self):
        import main as app_main
        client = app_main.app.test_client()
        resp = client.get('/api/calls/models')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        duplex_rows = [m for m in data['models'] if m['id'] == 'gemini-live-duplex-1']
        self.assertEqual(len(duplex_rows), 1)
        self.assertTrue(duplex_rows[0]['duplex'])
        self.assertEqual(duplex_rows[0]['limits']['rpd'], 5)

    def test_default_settings_contain_duplex_and_video_keys(self):
        d = settings_manager.DEFAULT_CHAT_SETTINGS
        self.assertTrue(d['calls_video_enabled'])
        self.assertFalse(d['calls_outgoing_video'])
        self.assertEqual(d['calls_video_fps'], 1.0)
        self.assertEqual(d['calls_duplex_thinking_level'], 'medium')
        self.assertTrue(d['calls_duplex_proactive_video'])
        self.assertTrue(d['calls_duplex_proactive_audio'])
        self.assertTrue(d['group_calls_video_enabled'])


if __name__ == '__main__':
    unittest.main()
