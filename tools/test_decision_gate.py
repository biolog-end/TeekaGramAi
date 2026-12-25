"""Gemini Decision: решения перед ходом, перед отправкой и перед звонком. Без Telegram и API."""
import os as _os
import tempfile as _tempfile

_STATE_ROOT = _tempfile.mkdtemp(prefix='teeka_tests_')
for _name in ('AI_ROUTER_DIR', 'GEMINI_BUDGET_DIR', 'OPENAI_BUDGET_DIR'):
    _os.environ.setdefault(_name, _os.path.join(_STATE_ROOT, _name.lower()))

import asyncio
import math
import random
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import auto_chat_cycle
import bot_logic
import calls
import cluster_chatting as branches
import decision_gate
import events
from decision_prompts import DECISION_DEFAULTS
from pathlib import Path
import settings_manager
import text_utils

# Журнал решений тестов - во временной папке, не в logs/ проекта.
decision_gate.JOURNAL = Path(_STATE_ROOT) / 'decision.log'


CHARACTER = {'name': 'Тика', 'personality_prompt': 'весёлая студентка'}


def _history(message_id=7, text='тика, ты идёшь?'):
    return [{'role': 'model', 'message_id': 6, 'parts': [{'text': 'всем привет'}]},
            {'role': 'user', 'message_id': message_id,
             'parts': [{'text': f'(ID: {message_id}) \n[2026-12-21 10:00:00]\n<ник:Вова> {text}'}]}]


def _choice(probabilities):
    top = max(probabilities, key=probabilities.get)
    return {'type': 'choice', 'choice': top, 'probabilities': probabilities, 'confidence': 0.9}


def _decide(*answers):
    """Фейк ai_router.decide: по ответу на каждый вызов, вопросы запоминаются."""
    calls_made = []
    queue = list(answers)

    def decide(input_text, questions, model=None):
        calls_made.append({'input': input_text, 'questions': questions, 'model': model})
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(data=answer)
    return decide, calls_made


class HelpersTests(unittest.TestCase):
    def test_pick_top_and_chance(self):
        answer = _choice({'reply': 0.7, 'ignore': 0.3})
        self.assertEqual(decision_gate.pick(answer, 'top'), 'reply')
        rng = random.Random(1)
        picks = [decision_gate.pick(answer, 'chance', rng) for _ in range(2000)]
        self.assertAlmostEqual(picks.count('ignore') / len(picks), 0.3, delta=0.04)

    def test_says_yes(self):
        self.assertTrue(decision_gate.says_yes({'noul': 0.6}, 'top'))
        self.assertFalse(decision_gate.says_yes({'noul': 0.4}, 'top'))
        rng = MagicMock(random=MagicMock(return_value=0.5))
        self.assertTrue(decision_gate.says_yes({'noul': 0.6}, 'chance', rng))
        self.assertFalse(decision_gate.says_yes({'noul': 0.4}, 'chance', rng))

    def test_pace_and_minutes_and_markers(self):
        self.assertAlmostEqual(decision_gate.pace_factor(2), 1.0)
        self.assertAlmostEqual(decision_gate.pace_factor(0), 1.8)
        self.assertAlmostEqual(decision_gate.pace_factor(1), 1.8 ** 0.5)
        self.assertAlmostEqual(decision_gate.pace_factor(9), 0.55)
        self.assertAlmostEqual(decision_gate.pace_factor(3, 3.0, 0.25), 0.5)
        self.assertAlmostEqual(decision_gate.pace_factor(0, 1, 1), 1.0)
        paced = decision_gate.apply_pace({'typing_delay_ms_min': 40, 'model_name': 'm'}, 1.5)
        self.assertEqual(paced, {'typing_delay_ms_min': 60, 'model_name': 'm'})
        self.assertEqual(decision_gate.leave_minutes({'decision_leave_minutes': '5, 15;x 0 2.5 5'}),
                         [5.0, 15.0, 2.5])
        self.assertEqual(decision_gate.duration_label(90), 'через 1.5 ч')
        self.assertEqual(decision_gate._format('{name} и {json: 1} {chat_name}', name='Тика',
                                               chat_name='Вова'), 'Тика и {json: 1} Вова')

    def test_transcript_signs_own_messages_and_strips_ids(self):
        dm = [{'role': 'user', 'message_id': 1, 'parts': [{'text': '(ID: 1) привет{split}как ты'}]},
              {'role': 'model', 'message_id': 2, 'parts': [{'text': 'норм'}]},
              {'role': 'user', 'message_id': 3, 'parts': [{'mime_type': 'image/jpeg'}]}]
        self.assertEqual(decision_gate.transcript(dm, 'Тика', 'Маша', 10),
                         'Маша: привет\nкак ты\nТика: норм\nМаша: [медиа]')
        self.assertEqual(decision_gate.transcript(_history(), 'Тика', 'Группа', 1),
                         '[2026-12-21 10:00:00]\n<ник:Вова> тика, ты идёшь?')

    def test_read_form_keeps_previous_without_tab_and_parses_values(self):
        previous = {'decision_gate_group': True}
        kept = decision_gate.read_form({}, previous)
        self.assertTrue(kept['decision_gate_group'])
        self.assertEqual(kept['decision_mode'], DECISION_DEFAULTS['decision_mode'])

        form = {'decision_form_present': '1', 'decision_gate_dm': 'on', 'decision_mode': 'chance',
                'decision_context_messages': '999', 'decision_group_prompt': '',
                'decision_model': ' gemini-decision-1 '}
        values = decision_gate.read_form(form, previous)
        self.assertFalse(values['decision_gate_group'])
        self.assertTrue(values['decision_gate_dm'])
        self.assertEqual(values['decision_mode'], 'chance')
        self.assertEqual(values['decision_context_messages'], 200)
        self.assertEqual(values['decision_react_by'], 'decision')
        values = decision_gate.read_form(dict(form, decision_context_messages='-1',
                                              decision_react_by='model'), previous)
        self.assertEqual((values['decision_context_messages'], values['decision_react_by']), (-1, 'model'))
        # Пустой промпт остаётся пустым: подстановки дефолта нет.
        self.assertEqual(values['decision_group_prompt'], '')
        self.assertEqual(values['decision_model'], 'gemini-decision-1')
        self.assertEqual(values['decision_dm_prompt'], DECISION_DEFAULTS['decision_dm_prompt'])

    def test_read_form_numbers_are_clamped_and_ordered(self):
        form = {'decision_form_present': '1', 'decision_ignore_pause_s_min': '90',
                'decision_ignore_pause_s_max': '30', 'decision_pace_slowest': '0,5',
                'decision_pace_fastest': 'abc'}
        values = decision_gate.read_form(form, {})
        self.assertEqual((values['decision_ignore_pause_s_min'], values['decision_ignore_pause_s_max']),
                         (30.0, 90.0))
        self.assertEqual(values['decision_pace_slowest'], 1.0)
        self.assertEqual(values['decision_pace_fastest'], DECISION_DEFAULTS['decision_pace_fastest'])

    def test_ignore_pause_is_random_in_range(self):
        self.assertEqual(decision_gate.ignore_pause({}), 0.0)
        rng = random.Random(3)
        pauses = [decision_gate.ignore_pause({'decision_ignore_pause_s_min': 10,
                                              'decision_ignore_pause_s_max': 20}, rng)
                  for _ in range(200)]
        self.assertTrue(all(10 <= pause <= 20 for pause in pauses))
        self.assertGreater(max(pauses) - min(pauses), 5)


class BeforeTurnTests(unittest.TestCase):
    SETTINGS = {'decision_gate_group': True, 'decision_pace_enabled': True}

    def test_disabled_gate_makes_no_request(self):
        with patch.object(decision_gate.ai_router, 'decide') as decide:
            self.assertIsNone(decision_gate.before_turn({}, _history(), CHARACTER, 'Группа', True))
        decide.assert_not_called()

    def test_one_request_gives_action_emoji_and_pace(self):
        fake, made = _decide({'action': _choice({'reply': 0.2, 'react': 0.7, 'ignore': 0.1}),
                              'emoji': _choice({'r0': 0.1, 'r3': 0.8}),
                              'pace': {'type': 'score', 'score': 3.0, 'probabilities': {}}})
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            plan = decision_gate.before_turn(self.SETTINGS, _history(), CHARACTER, 'Группа', True)
        self.assertEqual((plan.action, plan.emoji), ('react', '🔥'))
        self.assertAlmostEqual(plan.pace, 0.55 ** 0.5)
        self.assertEqual(len(made), 1)
        questions = made[0]['questions']
        self.assertEqual(set(questions['action']['criteria']), {'reply', 'react', 'ignore', 'leave'})
        self.assertIn('Тика - участник группового чата «Группа»', questions['action']['instructions'])
        self.assertIn('весёлая студентка', made[0]['input'])
        self.assertIn('<ник:Вова> тика, ты идёшь?', made[0]['input'])
        self.assertEqual(made[0]['model'], decision_gate.gemini_budget.DEFAULT_DECISION_MODEL)

    def test_reactions_by_model_skip_emoji_question(self):
        fake, made = _decide({'action': _choice({'reply': 0.2, 'react': 0.8})})
        settings = dict(self.SETTINGS, decision_react_by='model', decision_pace_enabled=False)
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            plan = decision_gate.before_turn(settings, _history(), CHARACTER, 'Группа', True)
        self.assertEqual((plan.action, plan.emoji), ('react', None))
        self.assertNotIn('emoji', made[0]['questions'])

    def test_context_follows_main_model_by_default(self):
        history = _history() * 30
        self.assertIsNone(decision_gate.context_limit({}))
        self.assertEqual(decision_gate.context_limit({'decision_context_messages': 5}), 5)
        full = decision_gate.transcript(history, 'Тика', 'Группа', None)
        self.assertEqual(full, decision_gate.transcript(history, 'Тика', 'Группа', len(history)))

    def test_leave_asks_duration_in_a_second_request(self):
        fake, made = _decide({'action': _choice({'reply': 0.1, 'leave': 0.9})},
                             {'minutes': _choice({'m0': 0.2, 'm1': 0.8})})
        settings = {'decision_gate_dm': True, 'decision_allow_react': False,
                    'decision_leave_minutes': '10, 60'}
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            plan = decision_gate.before_turn(settings, _history(), CHARACTER, 'Маша', False)
        self.assertEqual((plan.action, plan.minutes), ('leave', 60.0))
        self.assertEqual(len(made), 2)
        self.assertNotIn('emoji', made[0]['questions'])
        self.assertEqual(made[1]['questions']['minutes']['criteria'],
                         {'m0': 'через 10 мин', 'm1': 'через 1 ч'})

    def test_leave_only_when_it_is_the_most_likely(self):
        answer = {'probabilities': {'reply': 0.5, 'ignore': 0.2, 'quit': 0.3}}
        always_last = SimpleNamespace(choices=lambda keys, weights: [keys[-1]])
        settings = {'decision_leave_top_only': True}
        # Шанс выбрал уход не с первого места - перевыбор без ухода.
        self.assertEqual(decision_gate._pick_action(answer, settings, 'chance', always_last),
                         ('ignore', True))
        self.assertEqual(decision_gate._pick_action(answer, {}, 'chance', always_last),
                         ('quit', False))
        top_quit = {'probabilities': {'reply': 0.2, 'quit': 0.8}}
        self.assertEqual(decision_gate._pick_action(top_quit, settings, 'chance', always_last),
                         ('quit', False))

    def test_every_decision_goes_to_the_journal(self):
        fake, _ = _decide({'action': _choice({'reply': 0.3, 'ignore': 0.6, 'react': 0.1}),
                           'emoji': _choice({'r0': 1.0}),
                           'pace': {'type': 'score', 'score': 2.0, 'probabilities': {}}})
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            decision_gate.before_turn(self.SETTINGS, _history(), CHARACTER, 'Журнальная', True)
        for handler in decision_gate.journal.__globals__['_journal_logger'].handlers:
            handler.flush()
        text = decision_gate.JOURNAL.read_text(encoding='utf-8')
        self.assertIn('[Журнальная] ход (группа, режим top): ignore', text)
        self.assertIn('все варианты: ignore 0.60, reply 0.30, react 0.10', text)

    def test_ignore_gets_pause_and_custom_pace(self):
        fake, _ = _decide({'action': _choice({'reply': 0.3, 'ignore': 0.7}),
                           'pace': {'type': 'score', 'score': 0.0, 'probabilities': {}}})
        settings = dict(self.SETTINGS, decision_allow_react=False, decision_ignore_pause_s_min=40,
                        decision_ignore_pause_s_max=40, decision_pace_slowest=2.5)
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            plan = decision_gate.before_turn(settings, _history(), CHARACTER, 'Группа', True)
        self.assertEqual((plan.action, plan.pause_s, plan.pace), ('ignore', 40.0, 2.5))
        self.assertIn('не читаю чат 40 с', plan.summary)

    def test_busy_model_hands_over_to_the_other_decision_model(self):
        busy = decision_gate.ai_router.KeysBusyError('лимит', model='gemini-decision-2', provider='gemini')
        questions = {'q': {'type': 'noul', 'instructions': '?'}}
        with patch.object(decision_gate, 'model_options',
                          return_value=[{'id': 'gemini-decision-2'}, {'id': 'gemini-decision-1'}]):
            fake, made = _decide(busy, {'q': {'noul': 0.7}})
            with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
                self.assertEqual(decision_gate.ask({}, 'текст', questions), {'q': {'noul': 0.7}})
            self.assertEqual([call['model'] for call in made], ['gemini-decision-2', 'gemini-decision-1'])
            # Выбрана первая версия - запасной становится вторая; обе заняты - решения нет.
            fake, made = _decide(busy, busy)
            with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
                self.assertIsNone(decision_gate.ask({'decision_model': 'gemini-decision-1'}, 'текст', questions))
            self.assertEqual([call['model'] for call in made], ['gemini-decision-1', 'gemini-decision-2'])

    def test_api_error_means_no_decision(self):
        fake, _ = _decide(RuntimeError('429'))
        progress = MagicMock()
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            self.assertIsNone(decision_gate.before_turn(self.SETTINGS, _history(), CHARACTER,
                                                        'Группа', True, progress))
        self.assertEqual(progress.call_args.kwargs['level'], 'warning')

    def test_stale_and_leak_use_top_answer(self):
        fake, _ = _decide({'fits': {'type': 'noul', 'noul': 0.3}},
                          {'p0': _choice({'ok': 0.9}), 'p1': _choice({'ok': 0.2, 'thoughts': 0.8})})
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake), \
             patch.object(decision_gate, '_log_leak') as log:
            self.assertFalse(decision_gate.still_fits({}, _history(), CHARACTER, 'Группа', 'иду'))
            reason = decision_gate.find_leak({}, ['привет', 'Вова спрашивает, Тика должна'],
                                             CHARACTER, 'Группа', -5)
        self.assertEqual(reason, 'часть 2: рассуждения ИИ о том, что и как ответить')
        log.assert_called_once()


class AutoTurnTests(unittest.TestCase):
    def _turn(self, plan=None, settings=None, state=None, send=None, generate=None, fits=True):
        sent = []
        state = state or auto_chat_cycle.AutoChatState()

        async def get_info(chat_id): return None
        async def get_history(chat_id, limit, settings, acknowledge=True): return None

        def bridge(coro, timeout=60):
            name = coro.__name__
            coro.close()
            if name == 'get_info':
                return {'name': 'Группа'}, None
            if name == 'go_offline':
                return True, None
            return _history(), None

        def send_fn(chat_id, text, **kwargs):
            sent.append((chat_id, text, kwargs))
            return send(chat_id, text, **kwargs) if send else (True, None)

        generate = generate or MagicMock(return_value=('ответ', None, 'm'))
        with patch.object(bot_logic.character_utils, 'get_full_prompt_for_character', return_value='BASE'), \
             patch.object(bot_logic.model_fallbacks, 'generate', generate), \
             patch.object(bot_logic.key_pool, 'get_status', return_value={}), \
             patch.object(bot_logic.decision_gate, 'before_turn', return_value=plan), \
             patch.object(bot_logic.decision_gate, 'still_fits', return_value=fits), \
             patch.object(events, 'publish'):
            result = bot_logic.generate_auto_turn(
                -900, dict({'model_name': 'm', 'enable_auto_memory': False}, **(settings or {})),
                'c', CHARACTER, state, auto_chat_cycle.AutoChatDecision('incoming', 7),
                threading.Event(), lambda *args, **kwargs: None,
                bridge=bridge, get_history_fn=get_history, get_info_fn=get_info, send_fn=send_fn)
        return result, sent, generate, state

    def test_ignore_skips_generation(self):
        (outcome, action), sent, generate, _ = self._turn(decision_gate.TurnPlan('ignore'))
        self.assertEqual((outcome, action, sent), ('skipped', None, []))
        generate.assert_not_called()

    def test_ignore_pause_stops_reading_the_chat(self):
        (outcome, action), sent, generate, state = self._turn(
            decision_gate.TurnPlan('ignore', pause_s=120))
        self.assertEqual((outcome, action, sent), ('skipped', None, []))
        self.assertAlmostEqual(state.away_until - time.monotonic(), 120, delta=5)
        self.assertIn('промолчал', state.away_note)
        progress = MagicMock()
        decision, error = auto_chat_cycle.check_auto_chat(
            -900, {}, state, threading.Event(), progress, None, None, None, block_until_due=False)
        self.assertEqual((decision, error), (None, None))

    def test_sticker_picker_goes_with_the_reply_when_enabled(self):
        _, sent, _, _ = self._turn()
        self.assertNotIn('sticker_picker', sent[0][2])
        _, sent, _, _ = self._turn(settings={'decision_sticker_pick': True})
        picker = sent[0][2]['sticker_picker']
        self.assertEqual((picker.history, picker.chat_name, picker.check_fit), (_history(), 'Группа', True))

    def test_react_only_sends_reaction_to_last_incoming(self):
        (outcome, _), sent, generate, _ = self._turn(decision_gate.TurnPlan('react', emoji='👍'))
        self.assertEqual(outcome, 'sent')
        self.assertEqual(sent[0][1], 'react(7)[👍]')
        generate.assert_not_called()

    def test_reactions_by_main_model_send_only_react_commands(self):
        settings = {'decision_react_by': 'model', 'decision_react_model_prompt': 'Только реакции, {name}.'}
        generate = MagicMock(return_value=('react(5)[👍] ну привет\nwrite_person(@x)\nreact(7)[🔥]', None, 'm'))
        (outcome, _), sent, _, _ = self._turn(decision_gate.TurnPlan('react'), settings, generate=generate)
        self.assertEqual(outcome, 'sent')
        self.assertEqual([text for _, text, _ in sent], ['react(5)[👍]\nreact(7)[🔥]'])
        self.assertTrue(generate.call_args[0][2].endswith('Только реакции, Тика.'))

        generate = MagicMock(return_value=('просто текст', None, 'm'))
        (outcome, _), sent, _, _ = self._turn(decision_gate.TurnPlan('react'), settings, generate=generate)
        self.assertEqual((outcome, sent), ('skipped', []))

    def test_leave_marks_chat_away_and_quit_forever(self):
        silent = {'decision_leave_farewell_prompt': '', 'decision_quit_farewell_prompt': ''}
        with patch.object(bot_logic, '_alone_in_auto_mode', return_value=True):
            (outcome, action), sent, generate, state = self._turn(
                decision_gate.TurnPlan('leave', minutes=30), silent)
        self.assertEqual((outcome, action, sent), ('skipped', ('away', 30), []))
        generate.assert_not_called()
        self.assertAlmostEqual(state.away_until - time.monotonic(), 1800, delta=5)
        (outcome, action), _, _, state = self._turn(decision_gate.TurnPlan('quit'), silent)
        self.assertEqual((outcome, action), ('skipped', ('quit', None)))
        self.assertTrue(math.isinf(state.away_until))

    def test_farewell_is_written_before_leaving(self):
        generate = MagicMock(return_value=('всё, я ужинать, позже загляну', None, 'm'))
        with patch.object(bot_logic, '_alone_in_auto_mode', return_value=True):
            (outcome, action), sent, _, state = self._turn(
                decision_gate.TurnPlan('leave', minutes=30), generate=generate)
        self.assertEqual((outcome, action), ('sent', ('away', 30)))
        self.assertEqual([text for _, text, _ in sent], ['всё, я ужинать, позже загляну'])
        event = generate.call_args[0][3][-1]['parts'][0]['text']
        self.assertTrue(event.startswith('[Системное событие: Тика решает отойти'))
        self.assertIn('через 30 мин', event)
        self.assertAlmostEqual(state.away_until - time.monotonic(), 1800, delta=5)

        settings = {'decision_quit_farewell_prompt': '{name} уходит, напиши почему.'}
        (outcome, action), sent, generate, state = self._turn(decision_gate.TurnPlan('quit'), settings)
        self.assertEqual((outcome, action), ('sent', ('quit', None)))
        self.assertIn('Тика уходит, напиши почему.', generate.call_args[0][3][-1]['parts'][0]['text'])
        self.assertTrue(math.isinf(state.away_until))

        # Прощание не ушло - персонаж никуда не уходит, Decision спросят снова.
        (outcome, action), _, _, state = self._turn(
            decision_gate.TurnPlan('quit'), send=lambda *args, **kwargs: (False, 'сеть'))
        self.assertEqual((outcome, action), ('failed', None))
        self.assertEqual(state.away_until, 0)

    def test_reply_plan_applies_pace_to_send_settings(self):
        (outcome, _), sent, _, _ = self._turn(decision_gate.TurnPlan('reply', pace=2.0),
                                              settings={'typing_delay_ms_min': 40})
        self.assertEqual(outcome, 'sent')
        self.assertEqual(sent[0][2]['settings']['typing_delay_ms_min'], 80)
        self.assertNotIn('review', sent[0][2])

    def test_stale_reply_is_not_sent_when_messages_came_meanwhile(self):
        state = auto_chat_cycle.AutoChatState()
        state.begin_turn()
        state.note_incoming(8)
        (outcome, _), sent, _, _ = self._turn(settings={'decision_stale_check': True},
                                              state=state, fits=False)
        self.assertEqual((outcome, sent), ('obsolete', []))
        # Без новых сообщений проверка не нужна.
        (outcome, _), sent, _, _ = self._turn(settings={'decision_stale_check': True}, fits=False)
        self.assertEqual(outcome, 'sent')

    def test_leak_blocked_by_review_is_retry(self):
        def send(chat_id, text, review=None, **kwargs):
            review.blocked = 'часть 1: рассуждения'
            return True, None
        (outcome, _), sent, _, _ = self._turn(settings={'decision_leak_check': True}, send=send)
        self.assertEqual(outcome, 'retry')
        self.assertIsInstance(sent[0][2]['review'], bot_logic.SendReview)


class NeutralReactionTests(unittest.TestCase):
    def test_unknown_emoji_becomes_neutral(self):
        sent = []

        async def reaction(_chat, message_id, emoji):
            sent.append(emoji)
            return True, None

        with patch.object(bot_logic, 'send_telegram_reaction', side_effect=reaction), \
             patch.object(bot_logic, 'run_in_telegram_loop',
                          side_effect=lambda coro, timeout=60: asyncio.run(coro)):
            bot_logic.send_generated_reply(-900, 'react(7)[🥳]\nreact(8)[❄]', settings={
                'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0})
        self.assertEqual(sent, [text_utils.NEUTRAL_REACTION] * 2)


class SendReviewTests(unittest.TestCase):
    def _send(self, review, text):
        sent = []

        async def text_send(_chat, content, settings=None, progress=None):
            sent.append(content)
            return True, None

        with patch.object(bot_logic, 'replace_standalone_sticker_names', side_effect=lambda t, **kwargs: t), \
             patch.object(bot_logic, 'send_telegram_message', side_effect=text_send), \
             patch.object(bot_logic, 'run_in_telegram_loop',
                          side_effect=lambda coro, timeout=60: asyncio.run(coro)):
            result = bot_logic.send_generated_reply(
                -900, text, settings={'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0},
                review=review)
        return result, sent

    def _review(self, settings, state=None, history=None):
        return bot_logic.SendReview(-900, settings, CHARACTER, 'Группа',
                                    state or auto_chat_cycle.AutoChatState(), None,
                                    lambda: history or _history())

    def test_leak_check_sees_final_text_and_blocks_everything(self):
        review = self._review({'decision_leak_check': True})
        with patch.object(decision_gate, 'find_leak', return_value='часть 2: рассуждения') as leak:
            (success, _), sent = self._send(review, 'answer(7) да иду{split}react(7)[👍] Тика должна ответить')
        self.assertTrue(success)
        self.assertEqual(sent, [])
        self.assertEqual(leak.call_args.args[1], ['да иду', 'Тика должна ответить'])
        self.assertEqual(review.blocked, 'часть 2: рассуждения')

    def test_rest_of_parts_dropped_after_new_message_if_stale(self):
        state = auto_chat_cycle.AutoChatState()
        state.begin_turn()
        review = self._review({'decision_split_check': True}, state=state)
        sent_holder = []

        def fits(settings, history, character, chat_name, rest, progress=None):
            sent_holder.append(rest)
            return False

        async def text_send(_chat, content, settings=None, progress=None):
            if content == 'раз':
                state.note_incoming(9)
            return True, None

        with patch.object(decision_gate, 'still_fits', side_effect=fits), \
             patch.object(bot_logic, 'replace_standalone_sticker_names', side_effect=lambda t, **kwargs: t), \
             patch.object(bot_logic, 'send_telegram_message', side_effect=text_send) as sender, \
             patch.object(bot_logic, 'run_in_telegram_loop',
                          side_effect=lambda coro, timeout=60: asyncio.run(coro)):
            success, _ = bot_logic.send_generated_reply(
                -900, 'раз{split}два{split}три',
                settings={'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0},
                review=review)
        self.assertTrue(success)
        self.assertEqual([call.args[1] for call in sender.call_args_list], ['раз'])
        self.assertEqual(sent_holder, ['два\nтри'])


class AwayAndBranchTests(unittest.TestCase):
    def test_check_does_not_read_chat_while_away(self):
        state = auto_chat_cycle.AutoChatState()
        state.away_until = time.monotonic() + 60
        bridge = MagicMock()
        stop = MagicMock()
        decision, error = auto_chat_cycle.check_auto_chat(
            -900, {}, state, stop, MagicMock(), bridge, MagicMock(), MagicMock())
        self.assertEqual((decision, error), (None, None))
        bridge.assert_not_called()
        stop.wait.assert_called_once()

    def test_skipped_actions_in_branch_controller(self):
        controller = branches.BranchController(500, bridge=None)
        root = SimpleNamespace(chat_id=500, state=controller.root_state)
        decision = auto_chat_cycle.AutoChatDecision('incoming', 1)
        self.assertFalse(controller.after_turn(root, decision, 'skipped', ('quit', None), None))
        self.assertIn('ушёл из разговора', controller.stopped_message)

        dm = SimpleNamespace(chat_id=11, state=auto_chat_cycle.AutoChatState())
        controller.after_turn(dm, decision, 'skipped', ('away', 30), None)
        self.assertEqual(controller.sessions.exit_action[11], ('ignore', 30))
        controller.after_turn(dm, decision, 'skipped', ('quit', None), None)
        self.assertEqual(controller.sessions.exit_action[11], ('ignore', -1))
        # После прощания ход «отправлен», но уход тот же.
        controller.after_turn(dm, decision, 'sent', ('away', 15), None)
        self.assertEqual(controller.sessions.exit_action[11], ('ignore', 15))
        self.assertFalse(controller.after_turn(root, decision, 'sent', ('quit', None), None))


class CallDecisionTests(unittest.TestCase):
    def test_call_answer_follows_decision_only_when_enabled(self):
        async def fetch(client, chat_id, limit):
            return 'Маша: позвоню?\nты: давай'

        with patch.object(calls, '_fetch_recent', side_effect=fetch), \
             patch.object(decision_gate, 'answer_call', return_value=False) as answer:
            self.assertTrue(asyncio.run(calls._decision_answers(5, {}, CHARACTER, 'Маша')))
            answer.assert_not_called()
            self.assertFalse(asyncio.run(calls._decision_answers(
                5, {'decision_call_check': True}, CHARACTER, 'Маша')))
        self.assertEqual(answer.call_args.args[3], 'Маша: позвоню?\nТика: давай')


STICKER_DB = {
    'cats': {'enabled': True, 'description': 'коты', 'stickers': []},
    'cats_blep': {'enabled': True, 'description': 'кот с языком', 'stickers': [{'id': 1}]},
    'cats_angry': {'enabled': True, 'description': 'злой кот', 'stickers': [{'id': 2}]},
    'cats_off': {'enabled': True, 'description': 'не выбран', 'stickers': [{'id': 3}]},
    'dance': {'enabled': True, 'description': 'танец', 'stickers': [{'id': 4}]},
}
STICKER_CHARACTER = dict(CHARACTER, enabled_sticker_packs=['cats_blep', 'cats_angry', 'dance'])


class MemoryWriteTests(unittest.TestCase):
    ON = dict(CHARACTER, memory_write_decision=True, memory_prompt='- кот Барсик')

    def _ask(self, character, *answers):
        fake, made = _decide(*answers)
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            return decision_gate.worth_remembering(character, 'Группа', True, _history()), made

    def test_decision_sees_memory_and_can_skip(self):
        worth, made = self._ask(self.ON, {'remember': {'noul': 0.04}})
        self.assertFalse(worth)
        self.assertIn('кот Барсик', made[0]['input'])
        self.assertIn('тика, ты идёшь?', made[0]['input'])
        self.assertTrue(self._ask(self.ON, {'remember': {'noul': 0.9}})[0])

    def test_writes_without_a_decision(self):
        self.assertTrue(self._ask(self.ON, RuntimeError('429'))[0])
        for character in (CHARACTER, dict(self.ON, memory_write_decision_prompt=''), None):
            self.assertEqual(self._ask(character), (True, []))

    def test_auto_memory_skips_and_moves_on(self):
        def window(ids):
            return [{'role': 'user', 'message_id': i, 'parts': [{'text': str(i)}]} for i in ids]
        state = auto_chat_cycle.AutoChatState()

        def step(ids):
            bot_logic._auto_memory_step(state, window(ids), 'c', {}, 'Чат', -5, 'm', {}, lambda *a, **k: None)
            if state.memory_job:
                self.assertTrue(state.memory_job['done'].wait(5))
        with patch.object(bot_logic.character_utils, 'get_character', return_value=self.ON), \
             patch.object(bot_logic.character_utils, 'update_character_memory', return_value=('', None)) as update, \
             patch.object(decision_gate, 'worth_remembering', side_effect=[False, True]) as worth:
            step([1, 2, 3])
            step([2, 3, 4])
            update.assert_not_called()
            # Окно 1-3 разобрано: до ухода сообщения 3 больше не спрашиваем.
            step([3, 4, 5])
            self.assertEqual((state.memory_anchor, worth.call_count), (3, 1))
            step([4, 5, 6])
        update.assert_called_once()

    def test_turn_does_not_wait_for_the_memory(self):
        release = threading.Event()
        state = auto_chat_cycle.AutoChatState()
        window = lambda ids: [{'role': 'user', 'message_id': i, 'parts': [{'text': str(i)}]} for i in ids]
        entries = []

        def step(ids):
            bot_logic._auto_memory_step(state, window(ids), 'c', {}, 'Чат', -5, 'm', {},
                                        lambda phase, message, **kwargs: entries.append((phase, kwargs)))
        with patch.object(bot_logic.character_utils, 'get_character', return_value=CHARACTER), \
             patch.object(bot_logic.character_utils, 'update_character_memory',
                          side_effect=lambda **kwargs: (release.wait(5), ('', None))[1]) as update:
            step([1, 2, 3])
            step([2, 3, 4])
            # Модель памяти ещё пишет, а ходы идут дальше и вторую запись не начинают.
            step([3, 4, 5])
            job = state.memory_job
            self.assertFalse(job['done'].is_set())
            release.set()
            self.assertTrue(job['done'].wait(5))
            step([3, 4, 5, 6])
        update.assert_called_once()
        self.assertEqual((state.memory_job, state.memory_anchor), (None, 3))
        self.assertEqual([phase for phase, _ in entries], ['memory', 'memory_done'])
        self.assertTrue(all(kwargs['background'] for _, kwargs in entries))

    def test_crash_in_the_background_is_retried_later(self):
        state = auto_chat_cycle.AutoChatState(memory_anchor=1)
        history = [{'role': 'user', 'message_id': 2, 'parts': [{'text': 'а'}]}]
        step = lambda: bot_logic._auto_memory_step(state, history, 'c', {}, 'Чат', -5, 'm', {},
                                                   lambda *a, **k: None)
        with patch.object(bot_logic.character_utils, 'get_character', side_effect=RuntimeError('db')) as get:
            step()
            self.assertTrue(state.memory_job['done'].wait(5))
            step()
            self.assertEqual((get.call_count, state.memory_job, state.memory_anchor), (1, None, 1))
            self.assertGreater(state.memory_retry_at, time.monotonic() + 60)

    def _leave_dm(self, save, closing=False):
        sessions = MagicMock()

        async def get_history(*args, **kwargs): return None

        def bridge(coro, timeout=60):
            coro.close()
            return _history(), None
        with patch.object(branches, '_save_dm_memory', side_effect=save) as self.saving, \
             patch.object(branches, 'DM_MEMORY_RETRY_S', 0):
            left = branches._leave_dm(11, sessions, 'c', -5, {}, lambda *a, **k: None, get_history, None,
                                      bridge, dm_name='Маша', closing=closing)
            for thread in threading.enumerate():
                if thread.name == 'dm-memory-11' and isinstance(save, list):
                    thread.join(5)
        return left, sessions

    def hanging(self, *args):
        self.release.wait(5)
        return True

    def test_dm_exit_does_not_wait_for_the_memory(self):
        self.release = threading.Event()
        started = time.monotonic()
        left, sessions = self._leave_dm(self.hanging)
        self.release.set()
        self.assertTrue(left)
        sessions.leave.assert_called_once()
        self.assertLess(time.monotonic() - started, 2)

    def test_dm_memory_is_retried_and_stop_writes_at_once(self):
        results = [False, RuntimeError('сеть'), True]
        left, _ = self._leave_dm(results)
        self.assertEqual(self.saving.call_count, 3)
        self.assertTrue(left)
        # При остановке режима неудача видна сразу, фонового потока нет.
        self.assertFalse(self._leave_dm([False], closing=True)[0])

    def test_dm_exit_skips_once_and_keeps_the_old_entry(self):
        stored = {'k': {'entry': 'старая', 'anchor_id': 7, 'last_history': 'x'}}
        with patch.object(branches, '_memory_state_key', return_value='k'), \
             patch.object(branches, 'db') as db, \
             patch.object(branches.character_utils, 'get_character', return_value=self.ON), \
             patch.object(branches.character_utils, 'update_character_memory') as update, \
             patch.object(decision_gate, 'worth_remembering', return_value=False) as worth:
            db.kv_get.side_effect = lambda conn, table, key, default=None: stored.get(key, default)
            db.kv_set.side_effect = lambda conn, table, key, value: stored.update({key: value})
            for _ in range(2):
                self.assertTrue(branches._save_dm_memory('c', -5, 11, 'Маша', _history(), 'm', {}, MagicMock()))
        update.assert_not_called()
        worth.assert_called_once()
        self.assertEqual((stored['k']['entry'], stored['k']['anchor_id']), ('старая', 7))


class StickerPickTests(unittest.TestCase):
    ON = {'decision_sticker_pick': True, 'typing_delay_ms_min': 0, 'typing_delay_ms_max': 0,
          'base_thinking_delay_s_min': 0, 'base_thinking_delay_s_max': 0}

    def setUp(self):
        for patcher in (patch.object(settings_manager.sticker_store, 'load', return_value=STICKER_DB),
                        patch.object(settings_manager.sticker_store, 'find_by_id',
                                     side_effect=lambda sid: ('cats_blep', {}) if int(sid) == 1 else (None, None)),
                        patch.object(text_utils.telegram_utils, 'STICKER_DB', STICKER_DB)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _pick(self, *answers, stickers=None, settings=None, **kwargs):
        fake, made = _decide(*answers)
        stickers = stickers or settings_manager.stickers_for_request(
            STICKER_CHARACTER['enabled_sticker_packs'])
        with patch.object(decision_gate.ai_router, 'decide', side_effect=fake):
            result = decision_gate.pick_sticker(settings or {}, _history(), STICKER_CHARACTER,
                                                'Группа', 'ахаха', stickers, **kwargs)
        return result, made

    def _send(self, text, picks, settings=None, manual=False):
        """Отправка ответа с фейковым выбором: что ушло и из чего выбирали."""
        sent, asked = [], []

        def bridge(coro, timeout=60):
            name, frame = coro.__name__, dict(coro.cr_frame.f_locals)
            coro.close()
            if name == 'send_telegram_message':
                sent.append(frame.get('text') or frame.get('message_text') or frame.get('message'))
            elif name == 'send_sticker_by_codename':
                sent.append('sticker:' + frame['codename'])
            elif name == 'send_sticker_by_id':
                sent.append(f"id:{frame['sticker_id']}")
            elif name == 'get_formatted_history':
                return _history(), None
            elif name == 'get_chat_info':
                return {'name': 'Группа'}, None
            return True, None

        def pick(settings, history, character, chat_name, reply, stickers, **kwargs):
            asked.append(([item['codename'] for item in stickers], reply, kwargs['check_fit']))
            return picks.pop(0)

        settings = dict(self.ON, **(settings or {}))
        picker = None if manual else bot_logic.StickerPicker(-900, settings, STICKER_CHARACTER,
                                                             'Группа', _history())
        with patch.object(bot_logic, 'run_in_telegram_loop', side_effect=bridge), \
             patch.object(bot_logic.character_utils, 'get_character', return_value=STICKER_CHARACTER), \
             patch.object(decision_gate, 'pick_sticker', side_effect=pick):
            success, _ = bot_logic.send_generated_reply(-900, text, settings=settings,
                                                        sticker_picker=picker)
        self.assertTrue(success)
        return sent, asked

    def test_fit_and_choice_in_one_request(self):
        result, made = self._pick({'fit': {'noul': 0.8}, 'pick0': _choice({'s0': 0.2, 's1': 0.7, 's2': 0.1})})
        self.assertEqual(result, 'cats_blep')
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0]['questions']['pick0']['criteria']['s1'], 'cats_blep: кот с языком')
        self.assertIn('ахаха', made[0]['input'])

    def test_unfit_or_api_error_sends_nothing(self):
        choice = _choice({'s0': 0.9, 's1': 0.05, 's2': 0.05})
        self.assertIsNone(self._pick({'fit': {'noul': 0.3}, 'pick0': choice})[0])
        self.assertIsNone(self._pick(RuntimeError('429'))[0])
        # Без вопроса об уместности (ручная отправка или пустое поле) - только выбор.
        for kwargs in ({'check_fit': False}, {'settings': {'decision_sticker_fit_prompt': ''}}):
            result, made = self._pick({'pick0': choice}, **kwargs)
            self.assertEqual((result, list(made[0]['questions'])), ('cats_angry', ['pick0']))

    def test_big_pack_is_split_and_finished_by_a_final(self):
        stickers = [{'codename': f'st{index}', 'description': ''} for index in range(600)]

        def decide(input_text, questions, model=None):
            asked.append(questions)
            return SimpleNamespace(data={
                name: {'noul': 0.9} if name == 'fit' else _choice(
                    {key: 0.9 if key == 's421' else 0.001 for key in question['criteria']})
                for name, question in questions.items()})
        asked = []
        with patch.object(decision_gate.ai_router, 'decide', side_effect=decide):
            result = decision_gate.pick_sticker({}, _history(), CHARACTER, 'Группа', '', stickers)
        self.assertEqual(result, 'st421')
        sizes = [len(question['criteria']) for name, question in asked[0].items() if name != 'fit']
        self.assertEqual((sum(sizes), max(sizes) <= 255, len(asked)), (600, True, 2))
        self.assertEqual(len(asked[1]['final']['criteria']), 45)

    def test_chance_ignores_the_long_tail(self):
        seen = []
        rng = SimpleNamespace(choices=lambda keys, weights: seen.append(keys) or [keys[-1]])
        self._pick({'fit': {'noul': 0.9}, 'pick0': _choice({'s0': 0.5, 's1': 0.4, 's2': 0.1})},
                   settings={'decision_mode': 'chance'}, rng=rng)
        self.assertEqual(seen, [['s0', 's1']])

    def test_request_limits_the_pool(self):
        enabled = STICKER_CHARACTER['enabled_sticker_packs']

        def pool(request):
            return sorted(item['codename'] for item in settings_manager.stickers_for_request(enabled, request))
        self.assertEqual(pool('Cats'), ['cats_angry', 'cats_blep'])
        self.assertEqual(pool('cats_blep'), ['cats_angry', 'cats_blep'])
        self.assertEqual(pool(''), ['cats_angry', 'cats_blep', 'dance'])
        self.assertEqual(pool('выдумка'), pool(''))

    def test_prompt_shows_packs_instead_of_stickers(self):
        enabled = STICKER_CHARACTER['enabled_sticker_packs']
        self.assertIsNone(decision_gate.sticker_packs_prompt({}))
        text = settings_manager.generate_sticker_prompt(
            enabled, packs_prompt=decision_gate.sticker_packs_prompt(self.ON))
        self.assertIn('sticker()', text)
        self.assertIn('- cats: коты', text)
        self.assertNotIn('cats_blep', text)
        self.assertEqual(settings_manager.generate_sticker_prompt(enabled, packs_prompt=''), '')
        self.assertIn('- cats_blep: кот с языком', settings_manager.generate_sticker_prompt(enabled))

    def test_reply_sends_picked_stickers(self):
        sent, asked = self._send('люблю cats {split} sticker(cats) {split} sticker()', ['cats_blep', 'dance'])
        self.assertEqual(sent[1:], ['sticker:cats_blep', 'sticker:dance'])
        # Обычное слово, совпавшее с именем набора, осталось текстом.
        self.assertIn('люблю cats', sent[0])
        self.assertEqual(sorted(asked[0][0]), ['cats_angry', 'cats_blep'])
        # Второй стикер - без уже отправленного, и Decision знает, что один уже ушёл.
        self.assertEqual(sorted(asked[1][0]), ['cats_angry', 'dance'])
        self.assertIn('sticker(cats_blep)', asked[1][1])
        self.assertTrue(asked[0][2])

    def test_nothing_chosen_keeps_the_text(self):
        sent, _ = self._send('sticker() {split} привет', [None])
        self.assertEqual([text.strip() for text in sent], ['привет'])

    def test_copied_id_goes_to_decision_unless_model_sees_images(self):
        sent, asked = self._send('sticker(id=1, codename=cats_blep)', ['cats_angry'])
        self.assertEqual((sent, sorted(asked[0][0])), (['sticker:cats_angry'], ['cats_angry', 'cats_blep']))
        sent, asked = self._send('sticker(id=1)', [], settings={'stickers_as_images': True})
        self.assertEqual((sent, asked), (['id:1'], []))

    def test_manual_send_loads_context_and_skips_fit(self):
        sent, asked = self._send('sticker()', ['dance'], manual=True)
        self.assertEqual((sent, asked[0][2]), (['sticker:dance'], False))

    def test_disabled_option_sends_named_sticker_as_before(self):
        sent, asked = self._send('sticker(dance)', [], settings={'decision_sticker_pick': False}, manual=True)
        self.assertEqual((sent, asked), (['sticker:dance'], []))


if __name__ == '__main__':
    unittest.main()
