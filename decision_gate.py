"""Gemini Decision: быстрые решения «как поступил бы живой человек» без генерации текста.

Один запрос `ai_router.decide` (~0.4 с) отвечает на закрытые вопросы вероятностями:
- перед ходом авто-режима: ответить / только реакция / промолчать / уйти и вернуться /
  уйти насовсем, плюс какая реакция (или реакции ставит основная модель - `decision_react_by`)
  и темп (`before_turn`); длительность ухода -
  вторым запросом, только когда уход выпал (в одном выборе дробление на длительности
  раздувает суммарную вероятность ухода); перед уходом основная модель пишет прощание
  с причиной (`farewell_event`);
- перед отправкой: не устарел ли ответ (`still_fits`) и нет ли в итоговых частях
  утечки рассуждений или промпта (`find_leak`); оба - всегда самый вероятный вариант;
- стикер по просьбе основной модели: уместен ли он и какой из набора (`pick_sticker`);
- перед автоматической записью в память: есть ли что запоминать (`worth_remembering`);
- перед входящим звонком: брать ли трубку (`answer_call`).

Картинки модели не отдаются - только текст переписки, чтобы запрос оставался быстрым.
Кончился лимит модели - вопрос уходит другой Decision-модели. Не ответила ни одна или другая
ошибка API = «решения нет»: бот ведёт себя так, будто Decision выключен.
"""

from dataclasses import dataclass
from datetime import datetime
import logging
from logging.handlers import RotatingFileHandler
import random
import re
import threading

import ai_router
import gemini_budget

from decision_prompts import DECISION_DEFAULTS, DEFAULT_MEMORY_WRITE_PROMPT
from instance_paths import INSTANCE_ID, ROOT

ACTIONS = ('reply', 'react', 'ignore', 'leave', 'quit')
# Подмножество text_utils.VALID_REACTIONS: длинный список размывает выбор.
REACTIONS = ('👍', '❤️', '😁', '🔥', '🤔', '😢', '😱', '👌', '🥰', '🤡', '💯', '👎')
PACE_LEGEND = ['очень неторопливо', 'спокойно', 'обычно', 'быстро', 'очень быстро']
PACE_KEYS = ('typing_delay_ms_min', 'typing_delay_ms_max', 'max_typing_duration_s',
             'base_thinking_delay_s_min', 'base_thinking_delay_s_max')
LEAK_KINDS = {
    'ok': 'обычное сообщение человека в чате',
    'thoughts': 'рассуждения ИИ о том, что и как ответить',
    'prompt': 'кусок инструкций, правил или описания персонажа',
    'markup': 'служебные метки: ники в угловых скобках, ID сообщений, команды',
}
LEAK_LOG = ROOT / 'logs' / 'decision_leaks.log'
# Каждое решение с вероятностями: журнал авто-режима живёт только в памяти.
JOURNAL = ROOT / 'logs' / f'decision_{INSTANCE_ID}.log'
LEAVING = ('leave', 'quit')
# API принимает до 255 вариантов в одном вопросе: больше - по частям, затем финал.
STICKER_CHUNK = 250
STICKER_FINALISTS = 15
# Числовые поля вкладки «Решения»: допустимый диапазон.
_NUMBER_LIMITS = {
    'decision_ignore_pause_s_min': (0.0, 86400.0),
    'decision_ignore_pause_s_max': (0.0, 86400.0),
    'decision_pace_slowest': (1.0, 5.0),
    'decision_pace_fastest': (0.1, 1.0),
}

_ID_PREFIX_RE = re.compile(r'\(ID:\s*\d+\s*\)\s*')
_MARKERS_RE = re.compile(r'\{(name|chat_name|peer|part|duration)\}')
_REACTION_RE = re.compile(r'react\s*\(\s*\d+\s*\)\s*\[[^\]\n]+?\]', re.I)


@dataclass
class TurnPlan:
    action: str = 'reply'
    minutes: float | None = None
    emoji: str | None = None
    pace: float = 1.0
    # Сколько секунд после «промолчать» чат не читается.
    pause_s: float = 0.0
    summary: str = ''


def setting(settings, key):
    value = settings.get(key)
    return DECISION_DEFAULTS[key] if value is None else value


def model_name(settings):
    return (setting(settings, 'decision_model') or '').strip() or gemini_budget.DEFAULT_DECISION_MODEL


def read_form(form, previous):
    """Поля вкладки «Решения». Нет вкладки в форме - прежние значения."""
    if 'decision_form_present' not in form:
        return {key: setting(previous, key) for key in DECISION_DEFAULTS}
    values = {}
    for key, default in DECISION_DEFAULTS.items():
        if isinstance(default, bool):
            values[key] = form.get(key) in ('true', 'on', '1')
        elif key == 'decision_context_messages':
            try:
                count = int(form.get(key) or default)
            except ValueError:
                count = default
            values[key] = -1 if count < 0 else max(1, min(200, count))
        elif key == 'decision_mode':
            values[key] = 'chance' if form.get(key) == 'chance' else 'top'
        elif key == 'decision_react_by':
            values[key] = 'model' if form.get(key) == 'model' else 'decision'
        elif key in _NUMBER_LIMITS:
            low, high = _NUMBER_LIMITS[key]
            try:
                number = float(str(form.get(key, default)).replace(',', '.'))
            except ValueError:
                number = default
            values[key] = max(low, min(high, number))
        else:
            values[key] = (form.get(key, default) or '').strip() if key in (
                'decision_model', 'decision_leave_minutes') else form.get(key, default)
    low, high = 'decision_ignore_pause_s_min', 'decision_ignore_pause_s_max'
    if values[low] > values[high]:
        values[low], values[high] = values[high], values[low]
    return values


def model_options():
    """Decision-модели каталога для выпадающего списка настроек."""
    try:
        return [{'id': model['id'], 'label': model.get('label') or model['id'],
                 'note': model.get('note') or ''}
                for model in gemini_budget.models(task='decision')]
    except Exception as exc:
        logging.warning('Каталог Decision-моделей недоступен: %s', exc)
        return [{'id': gemini_budget.DEFAULT_DECISION_MODEL,
                 'label': gemini_budget.DEFAULT_DECISION_MODEL, 'note': ''}]


def _format(template, **values):
    # str.format упал бы на чужих фигурных скобках в редактируемом промпте.
    return _MARKERS_RE.sub(lambda match: str(values.get(match.group(1), match.group(0))),
                           template or '')


_journal_logger = None
_journal_lock = threading.Lock()


def journal(where, text):
    """Строка в журнал решений Decision. Ошибка записи не мешает решению."""
    global _journal_logger
    try:
        with _journal_lock:
            if _journal_logger is None:
                JOURNAL.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(JOURNAL, maxBytes=5_000_000, backupCount=3,
                                              encoding='utf-8')
                handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
                logger = logging.getLogger('teeka.decision_journal')
                logger.setLevel(logging.INFO)
                logger.propagate = False
                logger.addHandler(handler)
                _journal_logger = logger
        _journal_logger.info('[%s] %s', where or '-', text)
    except Exception as exc:
        logging.warning('Журнал Decision недоступен: %s', exc)


def _probs(answer):
    probabilities = (answer or {}).get('probabilities') or {}
    if not probabilities:
        return str((answer or {}).get('choice') or (answer or {}).get('noul') or '-')
    return ', '.join(f'{key} {value:.2f}' for key, value in
                     sorted(probabilities.items(), key=lambda item: -item[1]))


def _emit(progress, message, level='info', **details):
    if progress:
        try:
            progress('decision', message, level=level, **details)
        except Exception:
            logging.exception('Не удалось записать решение Decision в журнал.')


def ask(settings, input_text, questions, progress=None):
    """Один запрос Decision. None - решения нет (ошибка API или нечего спрашивать).

    Модель занята или не ответила ни на одном ключе - тот же вопрос другой Decision-модели:
    у каждой свой лимит.
    """
    if not questions:
        return None
    first = model_name(settings)
    models = [first] + [option['id'] for option in model_options() if option['id'] != first]
    for index, model in enumerate(models):
        try:
            return ai_router.decide(input_text, questions, model=model).data
        except Exception as exc:
            logging.warning('Decision недоступна (%s): %s', model, exc)
            journal(None, f'ошибка запроса к {model} ({", ".join(questions)}): {exc}')
            if index + 1 < len(models) and isinstance(
                    exc, (ai_router.KeysBusyError, ai_router.AllFailedError)):
                _emit(progress, f'{model} недоступна, спрашиваю {models[index + 1]}.', level='warning')
                continue
            _emit(progress, f'Decision недоступна, действую как обычно: {exc}', level='warning')
            return None


def pick(answer, mode, rng=random):
    """Вариант выбора: по шансу из вероятностей или самый вероятный."""
    probabilities = (answer or {}).get('probabilities') or {}
    if not probabilities:
        return (answer or {}).get('choice')
    if mode == 'chance':
        keys = list(probabilities)
        return rng.choices(keys, weights=[max(0.0, probabilities[key]) for key in keys])[0]
    return max(probabilities, key=probabilities.get)


def _pick_action(answer, settings, mode, rng):
    """Действие перед ходом. С decision_leave_top_only уход - только если он самый
    вероятный: иначе перевыбор из остальных вариантов тем же режимом."""
    action = pick(answer, mode, rng) or 'reply'
    if action not in LEAVING or not setting(settings, 'decision_leave_top_only') \
            or action == pick(answer, 'top'):
        return action, False
    rest = {key: value for key, value in ((answer or {}).get('probabilities') or {}).items()
            if key not in LEAVING}
    if sum(max(0.0, value) for value in rest.values()) <= 0:
        return 'reply', True
    return pick({'probabilities': rest}, mode, rng) or 'reply', True


def says_yes(answer, mode, rng=random):
    probability = float((answer or {}).get('noul', 0.5))
    return rng.random() < probability if mode == 'chance' else probability >= 0.5


def context_limit(settings):
    """Сколько сообщений переписки давать Decision; None - сколько получает основная модель."""
    try:
        count = int(setting(settings, 'decision_context_messages'))
    except (TypeError, ValueError):
        return None
    return None if count < 0 else max(1, count)


def reactions_by_model(settings):
    return setting(settings, 'decision_react_by') == 'model'


def react_model_prompt(settings, character, chat_name):
    name = (character or {}).get('name') or 'Персонаж'
    return _format(setting(settings, 'decision_react_model_prompt'), name=name, chat_name=chat_name)


def farewell_event(settings, plan, character, chat_name):
    """Задание основной модели написать прощание перед уходом. '' - уйти молча."""
    if plan is None or plan.action not in ('leave', 'quit'):
        return ''
    name = (character or {}).get('name') or 'Персонаж'
    template = setting(settings, f'decision_{plan.action}_farewell_prompt')
    duration = duration_label(plan.minutes) if plan.minutes else ''
    return _format(template, name=name, chat_name=chat_name, duration=duration).strip()


def reactions_only(text):
    """Из ответа основной модели - только команды react(id)[эмодзи], остальное выброшено."""
    return '\n'.join(match.group(0) for match in _REACTION_RE.finditer(text or ''))


def transcript(history, name, peer_name, limit):
    """Переписка простым текстом: свои сообщения подписаны именем персонажа.

    limit None - вся переданная история.
    """
    rows = []
    history = history or []
    for entry in (history[-max(1, int(limit)):] if limit else history):
        parts = entry.get('parts') or []
        text = '\n'.join(part['text'] for part in parts if part.get('text'))
        text = _ID_PREFIX_RE.sub('', text).replace('{split}', '\n').strip()
        if not text and parts:
            text = '[медиа]'
        if not text:
            continue
        if entry.get('role') == 'model':
            rows.append(f'{name}: {text}')
        else:
            rows.append(text if '<ник:' in text else f'{peer_name}: {text}')
    return '\n'.join(rows)


def build_input(settings, character, conversation, extra=''):
    name = (character or {}).get('name') or 'Персонаж'
    blocks = []
    personality = ((character or {}).get('personality_prompt') or '').strip()
    if setting(settings, 'decision_include_personality') and personality:
        blocks.append(f'### О персонаже {name}:\n{personality}')
    blocks.append('### Переписка:\n' + (conversation or '(сообщений нет)'))
    if extra:
        blocks.append(extra)
    blocks.append('### Сейчас: ' + datetime.now().strftime('%Y-%m-%d %H:%M'))
    return '\n\n'.join(blocks)


def leave_minutes(settings):
    values = []
    for raw in re.split(r'[,;\s]+', str(setting(settings, 'decision_leave_minutes'))):
        try:
            value = float(raw)
        except ValueError:
            continue
        if value > 0 and value not in values:
            values.append(value)
    return values


def duration_label(minutes):
    if minutes < 60:
        return f'через {minutes:g} мин'
    if minutes < 24 * 60:
        return f'через {minutes / 60:g} ч'
    return f'через {minutes / (24 * 60):g} дн'


def pace_factor(score, slowest=1.8, fastest=0.55):
    """Множитель задержек по ожиданию шкалы темпа (0 - неторопливо, 2 - ×1, 4 - очень быстро).

    Между серединой и краем - геометрически: шаг шкалы множит задержку на одно и то же число.
    """
    middle = (len(PACE_LEGEND) - 1) / 2
    score = max(0.0, min(float(score), len(PACE_LEGEND) - 1))
    if score <= middle:
        return float(slowest) ** ((middle - score) / middle)
    return float(fastest) ** ((score - middle) / middle)


def ignore_pause(settings, rng=random):
    """Секунды, на которые чат не читается после «промолчать». 0 - без паузы."""
    try:
        low = max(0.0, float(setting(settings, 'decision_ignore_pause_s_min')))
        high = max(0.0, float(setting(settings, 'decision_ignore_pause_s_max')))
    except (TypeError, ValueError):
        return 0.0
    low, high = min(low, high), max(low, high)
    return rng.uniform(low, high) if high > 0 else 0.0


def apply_pace(settings, factor):
    if abs(factor - 1.0) < 1e-6:
        return settings
    paced = dict(settings)
    for key in PACE_KEYS:
        if isinstance(paced.get(key), (int, float)):
            paced[key] = paced[key] * factor
    return paced


def _top(answer, limit=3):
    probabilities = (answer or {}).get('probabilities') or {}
    ranked = sorted(probabilities.items(), key=lambda item: -item[1])[:limit]
    return ', '.join(f'{key} {value:.2f}' for key, value in ranked)


def before_turn(settings, history, character, chat_name, is_group, progress=None, rng=random):
    """Что персонаж делает с новыми сообщениями. None - решения нет, ход как обычно."""
    gate = setting(settings, 'decision_gate_group' if is_group else 'decision_gate_dm')
    pace = setting(settings, 'decision_pace_enabled')
    if not gate and not pace:
        return None
    name = (character or {}).get('name') or 'Персонаж'
    values = {'name': name, 'chat_name': chat_name}
    actions = ['reply'] + [action for action in ACTIONS[1:]
                           if setting(settings, f'decision_allow_{action}')]
    questions = {}
    if gate and len(actions) > 1:
        prompt = setting(settings, 'decision_group_prompt' if is_group else 'decision_dm_prompt')
        questions['action'] = {
            'type': 'choice', 'instructions': _format(prompt, **values),
            'criteria': {action: setting(settings, f'decision_label_{action}') or action
                         for action in actions}}
        if 'react' in actions and not reactions_by_model(settings):
            questions['emoji'] = {
                'type': 'choice',
                'instructions': _format(setting(settings, 'decision_react_prompt'), **values),
                'criteria': {f'r{index}': emoji for index, emoji in enumerate(REACTIONS)}}
    if pace:
        questions['pace'] = {'type': 'score',
                             'instructions': _format(setting(settings, 'decision_pace_prompt'), **values),
                             'criteria': PACE_LEGEND}
    if not questions:
        return None

    input_text = build_input(settings, character,
                             transcript(history, name, chat_name, context_limit(settings)))
    data = ask(settings, input_text, questions, progress)
    if data is None:
        return None
    mode = setting(settings, 'decision_mode')
    plan = TurnPlan()
    notes = []
    if 'action' in data:
        plan.action, redrawn = _pick_action(data['action'], settings, mode, rng)
        notes.append(f'{plan.action} ({_top(data["action"])})')
        if redrawn:
            notes.append('уход не на первом месте - выбрал другое')
    if plan.action == 'react' and reactions_by_model(settings):
        notes.append('реакции ставит основная модель')
    elif plan.action == 'react':
        choice = pick(data.get('emoji'), 'top') or 'r0'
        plan.emoji = REACTIONS[int(choice[1:])] if choice[1:].isdigit() else REACTIONS[0]
        notes.append(plan.emoji)
    if 'pace' in data and data['pace'].get('score') is not None:
        plan.pace = pace_factor(data['pace']['score'], setting(settings, 'decision_pace_slowest'),
                                setting(settings, 'decision_pace_fastest'))
        notes.append(f'темп ×{plan.pace:.2f}')
    if plan.action == 'leave':
        plan.minutes = _leave_for(settings, input_text, values, mode, progress, rng)
        if plan.minutes is None:
            plan.action = 'ignore'
            notes.append('длительность ухода не выбрана - промолчу')
        else:
            notes.append(duration_label(plan.minutes))
    if plan.action == 'ignore':
        plan.pause_s = ignore_pause(settings, rng)
        if plan.pause_s:
            notes.append(f'не читаю чат {plan.pause_s:.0f} с')
    plan.summary = '; '.join(notes)
    _emit(progress, f'Decision: {plan.summary}')
    journal(chat_name, f'ход ({"группа" if is_group else "личка"}, режим {mode}): '
                        f'{plan.summary} | все варианты: {_probs(data.get("action"))}')
    return plan


def _leave_for(settings, input_text, values, mode, progress, rng):
    options = leave_minutes(settings)
    if not options:
        return None
    if len(options) == 1:
        return options[0]
    data = ask(settings, input_text, {'minutes': {
        'type': 'choice', 'instructions': _format(setting(settings, 'decision_leave_prompt'), **values),
        'criteria': {f'm{index}': duration_label(value) for index, value in enumerate(options)}}},
        progress)
    if data is None:
        return None
    choice = pick(data.get('minutes'), mode, rng) or ''
    journal(values.get('chat_name'), f'длительность ухода: {choice or "-"} '
                                      f'({_probs(data.get("minutes"))}), варианты {options}')
    return options[int(choice[1:])] if choice[1:].isdigit() else None


def still_fits(settings, history, character, chat_name, reply_text, progress=None):
    """Не устарел ли ответ, пока он писался. Без решения - считается уместным."""
    name = (character or {}).get('name') or 'Персонаж'
    input_text = build_input(
        settings, character, transcript(history, name, chat_name, context_limit(settings)),
        extra=f'### Ответ, который {name} собирается отправить:\n{reply_text}')
    data = ask(settings, input_text, {'fits': {'type': 'noul', 'instructions': _format(
        setting(settings, 'decision_stale_prompt'), name=name, chat_name=chat_name)}}, progress)
    if data is None:
        return True
    probability = float(data['fits'].get('noul', 1.0))
    fits = probability >= 0.5
    journal(chat_name, f'ответ {"уместен" if fits else "устарел"} ({probability:.2f}): '
                        f'{reply_text[:200]!r}')
    _emit(progress, f'Decision: ответ {"уместен" if fits else "устарел"} ({probability:.2f})',
          level='info' if fits else 'warning')
    return fits


def find_leak(settings, parts, character, chat_name, chat_id=None, progress=None):
    """Части, которые уйдут в Telegram, на утечку. Возвращает описание или None."""
    parts = [part for part in parts if (part or '').strip()]
    if not parts:
        return None
    name = (character or {}).get('name') or 'Персонаж'
    input_text = '\n\n'.join(f'### Часть {index + 1}:\n{part}' for index, part in enumerate(parts))
    template = setting(settings, 'decision_leak_prompt')
    questions = {f'p{index}': {
        'type': 'choice', 'criteria': LEAK_KINDS,
        'instructions': _format(template, name=name, chat_name=chat_name, part=index + 1)}
        for index in range(len(parts))}
    data = ask(settings, input_text, questions, progress)
    if data is None:
        return None
    journal(chat_name, 'утечки: ' + ' | '.join(
        f'часть {index + 1} {_probs(data.get(f"p{index}"))}: {part[:120]!r}'
        for index, part in enumerate(parts)))
    for index, part in enumerate(parts):
        kind = pick(data.get(f'p{index}'), 'top') or 'ok'
        if kind != 'ok':
            reason = f'часть {index + 1}: {LEAK_KINDS.get(kind, kind)}'
            _log_leak(chat_id, reason, parts)
            return reason
    return None


def _log_leak(chat_id, reason, parts):
    try:
        LEAK_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LEAK_LOG, 'a', encoding='utf-8') as log:
            log.write(f'=== {datetime.now():%Y-%m-%d %H:%M:%S} чат {chat_id}: {reason}\n')
            log.write('\n{split}\n'.join(parts) + '\n\n')
    except OSError as exc:
        logging.warning('Не удалось записать утечку в %s: %s', LEAK_LOG, exc)


def picks_stickers(settings):
    return bool(setting(settings, 'decision_sticker_pick'))


def sticker_packs_prompt(settings):
    """Промпт основной модели про наборы стикеров; None - обычный список стикеров."""
    return setting(settings, 'decision_sticker_packs_prompt') if picks_stickers(settings) else None


def pick_sticker(settings, history, character, chat_name, reply_text, stickers, *,
                 check_fit=True, progress=None, rng=random):
    """Кодовое имя стикера к ответу или None - ничего не присылать.

    stickers - [{'codename', 'description'}]. «Уместен ли» - отдельный вопрос, а не вариант
    «никакой» в общем списке: среди десятков стикеров он почти никогда не выигрывает.
    Без решения (ошибка API) стикер не уходит: случайный из набора бил бы мимо.
    """
    if not stickers:
        return None
    name = (character or {}).get('name') or 'Персонаж'
    values = {'name': name, 'chat_name': chat_name}
    input_text = build_input(
        settings, character, transcript(history, name, chat_name, context_limit(settings)),
        extra=f'### Ответ, который {name} сейчас отправляет:\n{reply_text or "(только стикер, без текста)"}')
    instructions = _format(setting(settings, 'decision_sticker_prompt'), **values)

    def question(indexes):
        return {'type': 'choice', 'instructions': instructions, 'criteria': {
            f's{index}': ': '.join(filter(None, (stickers[index]['codename'],
                                                 stickers[index].get('description'))))
            for index in indexes}}

    questions = {}
    fit_prompt = _format(setting(settings, 'decision_sticker_fit_prompt'), **values).strip()
    if check_fit and fit_prompt:
        questions['fit'] = {'type': 'noul', 'instructions': fit_prompt}
    if len(stickers) > 1:
        # Шаг вместо среза: последний кусок не окажется из одного варианта.
        chunks = -(-len(stickers) // STICKER_CHUNK)
        for start in range(chunks):
            questions[f'pick{start}'] = question(range(start, len(stickers), chunks))
    data = ask(settings, input_text, questions, progress) if questions else {}
    if data is None:
        return None
    fit = float(data['fit'].get('noul', 1.0)) if 'fit' in data else 1.0
    if fit < 0.5:
        journal(chat_name, f'стикер не к месту ({fit:.2f}): {reply_text[:120]!r}')
        _emit(progress, f'Decision: стикер здесь не к месту ({fit:.2f}), не присылаю.')
        return None

    answers = [data[key] for key in data if key.startswith('pick')]
    if len(answers) > 1:
        finalists = [int(key[1:]) for answer in answers for key in sorted(
            answer['probabilities'], key=answer['probabilities'].get, reverse=True)[:STICKER_FINALISTS]]
        data = ask(settings, input_text, {'final': question(finalists)}, progress)
        if data is None:
            return None
        answers = [data['final']]
    if answers:
        probabilities = answers[0].get('probabilities') or {}
        # У длинного списка хвост из мелких шансов в сумме перевешивает лучших.
        floor = max(probabilities.values(), default=0) / 3
        likely = {key: value for key, value in probabilities.items() if value >= floor}
        choice = pick(dict(answers[0], probabilities=likely), setting(settings, 'decision_mode'), rng)
        codename = stickers[int(choice[1:])]['codename']
        top = ', '.join(f'{stickers[int(key[1:])]["codename"]} {value:.2f}' for key, value in
                        sorted(probabilities.items(), key=lambda item: -item[1])[:3])
    else:
        codename = top = stickers[0]['codename']
    journal(chat_name, f'стикер {codename} из {len(stickers)}, уместен {fit:.2f} ({top}): '
                       f'{reply_text[:120]!r}')
    _emit(progress, f'Decision: стикер {codename} ({top})')
    return codename


def worth_remembering(character, chat_name, is_group, history, progress=None):
    """Есть ли в переписке что записать в память. Выключено или нет решения - записывать."""
    character = character or {}
    template = character.get('memory_write_decision_prompt')
    if template is None:
        template = DEFAULT_MEMORY_WRITE_PROMPT
    if not character.get('memory_write_decision') or not template.strip():
        return True
    name = character.get('name') or 'Персонаж'
    where = f'в группе «{chat_name}»' if is_group else f'с {chat_name}'
    # Без нынешней памяти модель считает новым и то, что персонаж уже помнит.
    input_text = (f'### Что {name} уже помнит:\n{(character.get("memory_prompt") or "").strip() or "(ничего)"}\n\n'
                  f'### Переписка {where}:\n{transcript(history, name, chat_name, None)}')
    data = ask({}, input_text, {'remember': {'type': 'noul', 'instructions': _format(
        template, name=name, chat_name=chat_name)}}, progress)
    if data is None:
        return True
    probability = float(data['remember'].get('noul', 1.0))
    worth = probability >= 0.5
    verdict = 'есть что запомнить' if worth else 'запоминать нечего, запись пропущена'
    journal(chat_name, f'память персонажа {name}: {verdict} ({probability:.2f})')
    _emit(progress, f'Decision: {verdict} ({probability:.2f})')
    return worth


def answer_call(settings, character, peer_name, conversation, rng=random):
    """Брать ли трубку. Без решения - брать, как без Decision."""
    name = (character or {}).get('name') or 'Персонаж'
    input_text = build_input(settings, character, conversation,
                             extra=f'### Событие:\n{peer_name} звонит {name}.')
    data = ask(settings, input_text, {'answer': {'type': 'noul', 'instructions': _format(
        setting(settings, 'decision_call_prompt'), name=name, peer=peer_name)}})
    if data is None:
        return True
    answer = says_yes(data['answer'], setting(settings, 'decision_mode'), rng)
    logging.info('[calls] Decision: брать трубку = %s (%.2f)', answer, data['answer'].get('noul', 0))
    journal(peer_name, f'звонок: брать трубку = {answer} ({data["answer"].get("noul", 0):.2f})')
    return answer
