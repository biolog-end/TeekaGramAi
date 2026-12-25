"""Голосовые сообщения бота: команда voice(…), улучшение текста эмоциональными тегами,
озвучка через ai_router и упаковка в OGG/Opus, как ждёт Telegram."""
import logging
import os
import random
import re
import subprocess

import numpy as np

import ai_router
import providers
import sticker_media
import voice_history

DEFAULT_VOICE = 'Puck'
DEFAULT_TTS_MODEL = ai_router.DEFAULT_TTS_CHAIN[0]
ENHANCE_TIMEOUT_S = 120
TTS_TIMEOUT_S = 180
# Дольше этого озвучка не ждётся: голосовое уходит текстом.
PREPARE_LIMIT_S = 480

DEFAULT_ENHANCE_PROMPT = """Ты - звукорежиссёр озвучки голосовых сообщений. Тебе дают переписку и текст голосового,
которое сейчас будет озвучено синтезатором речи Gemini TTS. Твоя задача - расставить в тексте
эмоциональные теги, чтобы голос звучал живо и к месту.

ГЛАВНОЕ ПРАВИЛО: НЕ МЕНЯЙ ТЕКСТ. Ни одного слова, буквы, знака препинания, регистра или порядка.
Ничего не добавляй, не убирай, не исправляй опечатки и не переводи. Ты только вставляешь теги
между словами. В ответе - ТОЛЬКО исходный текст голосового с тегами: без кавычек, пояснений,
заголовков и вариантов. Если ни один тег не подходит - верни текст без изменений.

Переписка дана только чтобы понять настроение и отношения. Не отвечай на неё и не продолжай её.

Как писать теги:
- Теги - по-английски, в квадратных скобках, даже в русском тексте. Русские слова в скобках
  синтезатор читает вслух или блокирует.
- Два тега подряд нельзя - объединяй в один через запятую: [sad, whispers].
- Немного: обычно 1–3 тега на короткое сообщение. Нейтральный текст - без тегов.

Манера (ставится в начало фразы, действует до следующего тега манеры):
- эмоции: [excited], [happy], [sad], [angry], [annoyed], [frustrated], [nervous], [scared],
  [curious], [confused], [surprised], [tender], [sarcastic], [bored], [tired], [relieved],
  [playful], [serious], [embarrassed], [hopeful], [disappointed];
- подача: [whispers], [shouting], [trembling], [mischievously], [calm], [warm];
- темп: [slow], [fast];
- свободная форма из 2–4 английских слов тоже работает: [sleepy, grumpy], [holding back tears].

Звуки (ставятся ровно туда, где звучат):
[laughs], [chuckles], [giggles], [sighs], [gasp], [coughs], [clears throat], [yawns], [sniffs],
[snorts], [sobbing], [groans], [tsk].

Паузы: [short pause], [long pause]. Обычные запятые, многоточия и тире уже дают паузы -
тег нужен, только когда пауза важна по смыслу.

Пример.
Текст: Ну ты даёшь… Я же говорила, что так будет. Ладно, приезжай, разберёмся.
Ответ: [sighs] Ну ты даёшь… Я же говорила, что так будет. [short pause] [warm] Ладно, приезжай, разберёмся.
"""

_VOICE_OPEN = re.compile(r'(?<!\w)voice\s*\(', re.IGNORECASE)
_TAG = re.compile(r'\[[^\[\]\n]*\]|<[^<>\n]*>')
_CYRILLIC_TAG = re.compile(r'\s*\[[^\[\]\n]*[А-Яа-яЁё][^\[\]\n]*\]')
_SPACE_BEFORE_PUNCT = re.compile(r'\s+([,.!?…:;)])')
_SMILEY_OPEN = re.compile(r'[:;=]-?\(+|\({2,}')
_JUNK = re.compile(r'[\s`"\'«»„“”*_~]*')


def _closes_cleanly(body):
    """В теле нет незакрытой «(» (смайлики не в счёт) - иначе «)» закрывала её, а не voice."""
    depth = 0
    for char in _SMILEY_OPEN.sub('', body):
        if char == '(':
            depth += 1
        elif char == ')':
            depth = max(0, depth - 1)
    return depth == 0


def _voice_close(segment):
    """Индекс «)», закрывающей голосовое, в тексте после «voice(», или None."""
    first = segment.find(')')
    if first < 0:
        return None
    # Голосовое не переходит строку, где впервые закрылась скобка: ниже - обычный текст.
    line_end = segment.find('\n', first)
    line = segment if line_end < 0 else segment[:line_end]
    closes = [index for index, char in enumerate(line) if char == ')']
    return next((index for index in reversed(closes) if _closes_cleanly(line[:index])), closes[-1])


def split_voice(part):
    """[('text' | 'voice', строка)] в исходном порядке; {split} модель может и не поставить.

    Голосовое кончается на строке, где впервые встретилась «)», - на последней её «)», при
    которой внутри не остаётся незакрытой «(». Так «))» внутри голосового его не обрывают, а
    «(пояснение)» после него уходит текстом. Незакрытая voice( забирает часть до конца.
    """
    matches = list(_VOICE_OPEN.finditer(part))
    if not matches:
        return [('text', part.strip())] if part.strip() else []
    pieces = [('text', part[:matches[0].start()])]
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(part)
        segment = part[match.end():end]
        close = _voice_close(segment)
        body, tail = (segment[:close], segment[close + 1:]) if close is not None else (segment, '')
        body = body.strip()
        if (len(body) > 2 and body[0] + body[-1] in ('""', '«»', '“”', '„“', "''")
                and body[0] not in body[1:-1] and body[-1] not in body[1:-1]):
            body = body[1:-1]
        pieces += [('voice', body), ('text', tail)]
    return [(kind, value.strip()) for kind, value in pieces if not _JUNK.fullmatch(value)]


def strip_tags(text):
    plain = re.sub(r'\s+', ' ', _TAG.sub(' ', text or '')).strip()
    return _SPACE_BEFORE_PUNCT.sub(r'\1', plain)


def same_words(original, enhanced):
    """Совпадает ли текст после удаления тегов - модель улучшения не должна его менять."""
    return strip_tags(original) == strip_tags(enhanced)


def enhance_chain():
    """Самые умные бесплатные модели OpenAI: сначала большой бесплатный пул, потом малый."""
    budget = providers.budget()
    if budget is None:
        return []
    rows = [row for row in budget.models() if row.get('free_group')]
    rows.sort(key=lambda row: (row['free_group'] != 'large', row.get('rank', 999)))
    return [row['id'] for row in rows[:3]]


def enhance(text, transcript, settings, stop_event=None, progress=None):
    """(текст для озвучки, заметка). Ошибка или изменённый текст → исходный текст и причина.
    Модель - voice_enhance_model; пусто - самые умные бесплатные GPT (enhance_chain)."""
    from auto_activity import emit
    model = (settings.get('voice_enhance_model') or '').strip()
    chain = [model] if model else enhance_chain()
    if not chain:
        return text, 'Улучшение пропущено: нет openai_budget.'
    emit(progress, 'voice_enhance', f'Расставляю эмоции в голосовом: {chain[0]}')
    prompt = (settings.get('voice_enhance_prompt') or '').strip()
    request = ('### Переписка (только чтобы понять настроение, не отвечай на неё):\n'
               f'{transcript or "(сообщений нет)"}\n\n### Текст голосового:\n{text}')
    try:
        result = ai_router.generate(request, system=prompt, chain=chain, stop_event=stop_event,
                                    allow_paid=bool(settings.get('allow_paid_overage')),
                                    timeout_s=ENHANCE_TIMEOUT_S)
    except ai_router.RouterError as exc:
        return text, f'Улучшение не удалось: {exc.message}'
    enhanced = _CYRILLIC_TAG.sub('', (result.text or '').strip()).strip()
    logging.info('[voice] Улучшение (%s): %r → %r', result.model, text, enhanced)
    if not enhanced or not same_words(text, enhanced):
        return text, f'{result.model} изменила текст голосового - озвучиваю без тегов.'
    return enhanced, None


def tts_chain(model):
    """Выбранная модель первой, дальше - общая TTS-лестница ai_router."""
    chain = ai_router.default_tts_chain()
    return [model] + [m for m in chain if m != model] if model else chain


def to_ogg_opus(pcm, sample_rate):
    """Моно 16-бит PCM → OGG/Opus: только такой файл Telegram показывает голосовым."""
    executable = sticker_media.ffmpeg_executable()
    if not executable:
        raise RuntimeError('FFmpeg не найден: голосовое не собрать.')
    command = [executable, '-hide_banner', '-loglevel', 'error', '-f', 's16le', '-ar', str(int(sample_rate)),
               '-ac', '1', '-i', 'pipe:0', '-c:a', 'libopus', '-b:a', '32k', '-application', 'voip',
               '-f', 'ogg', 'pipe:1']
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    result = subprocess.run(command, input=pcm, capture_output=True, timeout=60, check=False,
                            creationflags=creationflags)
    if result.returncode != 0 or not result.stdout.startswith(b'OggS'):
        raise RuntimeError('FFmpeg не собрал OGG/Opus: '
                           + result.stderr.decode('utf-8', errors='replace').strip()[:300])
    return result.stdout


def waveform(pcm, points=100):
    """Полоска громкости под голосовым: значения 0–31, упакованные по 5 бит."""
    from telethon.utils import encode_waveform
    samples = np.abs(np.frombuffer(pcm, dtype='<i2').astype(np.int32))
    if not samples.size:
        return b''
    peaks = np.array([chunk.max() for chunk in np.array_split(samples, min(points, samples.size))], dtype=float)
    top = peaks.max() or 1.0
    return encode_waveform(bytes(int(round(peak / top * 31)) for peak in peaks))


def prepare(text, transcript, settings, stop_event=None, progress=None):
    """Блокирующая часть: улучшение (если включено), озвучка, OGG. Ошибки - исключениями."""
    from auto_activity import emit
    spoken, note = text, None
    if settings.get('voice_enhance_enabled'):
        spoken, note = enhance(text, transcript, settings, stop_event, progress)
        if note:
            emit(progress, 'voice_enhance', note, level='warning')
    chain = tts_chain(settings.get('voice_tts_model') or DEFAULT_TTS_MODEL)
    voice = settings.get('voice_message_voice') or settings.get('voice_name') or DEFAULT_VOICE
    emit(progress, 'voice_tts', f'Озвучиваю голосовое: {chain[0]}, голос {voice}', text=spoken)
    speech = ai_router.speak(spoken, voice=voice, chain=chain, stop_event=stop_event, timeout_s=TTS_TIMEOUT_S)
    pcm = speech.pcm
    return {'text': spoken, 'enhanced': spoken != text, 'ogg': to_ogg_opus(pcm, speech.sample_rate),
            'duration_s': speech.duration_s, 'waveform': waveform(pcm), 'model': speech.model,
            'voice': next(iter(speech.voices.values()), voice), 'notes': list(speech.notes)}


def record_attempt_s(settings, rng=random):
    low = max(0.5, float(settings.get('voice_record_attempt_s_min', 2.0)))
    return rng.uniform(low, max(low, float(settings.get('voice_record_attempt_s_max', 6.0))))


def record_break_s(settings, rng=random):
    """Пауза «не получилось, перезаписываю» после попытки или 0."""
    if rng.random() >= float(settings.get('voice_record_break_chance', 0.3)):
        return 0.0
    low = max(0.0, float(settings.get('voice_record_break_s_min', 1.0)))
    return rng.uniform(low, max(low, float(settings.get('voice_record_break_s_max', 4.0))))


def bridge_timeout(text, settings, text_send_s):
    """Худший случай для run_in_telegram_loop: подготовка, перерыв, запись и запасной текст."""
    speech_s = len(text) / 8 + 10
    breaks = float(settings.get('voice_record_break_s_max', 4.0)) + float(settings.get('voice_record_attempt_s_max', 6.0))
    return PREPARE_LIMIT_S + breaks + 2 * speech_s + text_send_s + 60


async def plain_transcript(client, chat_id, limit):
    """Последние сообщения простым текстом. Медиа пропускаются, свои голосовые - их текстом."""
    spoken = voice_history.for_chat(chat_id)
    rows = []
    async for msg in client.iter_messages(chat_id, limit=limit):
        text = (msg.message or '').strip()
        voice_text = voice_history.spoken_text(chat_id, msg.id, spoken) if msg.out and not text else None
        if voice_text:
            text = voice_text
        if not text:
            continue
        if msg.out:
            who = 'ты (голосовое)' if voice_text else 'ты'
        else:
            who = (chat_id < 0 and getattr(msg.sender, 'first_name', None)) or 'собеседник'
        rows.append(f'{who}: {text}')
    rows.reverse()
    return '\n'.join(rows)


def tts_models_for_ui():
    """TTS-модели каталога с лимитами на ключ и остатком на сегодня по всем Gemini-ключам."""
    try:
        status = ai_router.status('gemini', with_openai_budget=False)
    except Exception as exc:
        logging.warning('[voice] Статус ключей недоступен: %s', exc)
        status = {'keys': []}
    keys = [key for key in status.get('keys', []) if key.get('available')]
    rows = []
    for model in ai_router.models('gemini', task='tts'):
        limits = model.get('limits') or {}
        quota = [row for key in keys for row in key.get('quota', []) if row.get('model') == model['id']]
        rows.append({
            'id': model['id'], 'label': model.get('label') or model['id'], 'status': model.get('status'),
            'note': model.get('note') or '', 'free': bool(model.get('free_tier')),
            'rpm': limits.get('rpm'), 'rpd': limits.get('rpd'),
            'remaining_today': sum(int(row.get('remaining_day') or 0) for row in quota),
            'limit_today': sum(int((row.get('limits') or {}).get('rpd') or 0) for row in quota),
            'keys': len(keys),
        })
    return rows
