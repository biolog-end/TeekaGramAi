"""Мастерская голосов для голосовых сообщений: свои голоса ai_router (по описанию и клоны),
библиотека Google и пробы звучания. В звонках они не работают: Live знает только базовые голоса."""
import logging
import os
import re
import subprocess
import tempfile

import ai_router
import instance_paths
import sticker_media
import voice_messages

SAMPLES_DIR = instance_paths.private_path(os.path.join('voice_samples', 'tts'))
SAMPLE_PHRASE = 'Привет! Вот так я буду звучать в голосовых сообщениях.'
# Только модели 3.8: старые подменили бы свой голос базовым, и проба врала бы.
SAMPLE_CHAIN = ['gemini-3.8-flash-tts', 'gemini-3.8-flash-lite-tts']
LIBRARY_LIMIT = 60
CONSENT_PHRASE = ai_router.voices.CONSENT_PHRASES['ru-RU']
_SAFE_ID = re.compile(r'^[A-Za-z0-9_.-]{1,120}$')

DRAFT_PROMPT = """По описанию персонажа опиши его голос для синтезатора речи Gemini.
Пиши только то, что в голосе не меняется: пол, примерный возраст, тембр, фактуру (хрипотца,
придыхание, звонкость), обычный темп, акцент и общий характер звучания. Настроение и эмоции
момента не пиши: их задаёт каждое голосовое отдельно. 1-3 коротких предложения по-русски,
без имени персонажа и без противоречий.
Пример: «Хрипловатый мужчина лет семидесяти, тёплый и неторопливый, говорит с добродушной усмешкой.»
Ответь JSON: {"description": "...", "gender": "female" или "male"}."""

_DRAFT_SCHEMA = {'type': 'object', 'required': ['description', 'gender'], 'properties': {
    'description': {'type': 'string'}, 'gender': {'type': 'string', 'enum': ['female', 'male']}}}


def check_id(voice_id):
    if not _SAFE_ID.match(voice_id or ''):
        raise ValueError('Некорректный id голоса.')
    return voice_id


def _row(entry):
    return {'id': entry['id'], 'name': entry.get('name') or entry.get('display_name') or '',
            'type': entry.get('type') or '', 'gender': entry.get('gender') or '',
            'language': entry.get('language_code') or '', 'prompt': entry.get('prompt') or '',
            'key_label': entry.get('key_label') or '', 'expire_time': entry.get('expire_time') or ''}


def custom_voices():
    return [_row(entry) for entry in ai_router.voices.custom()]


def sync():
    """Голоса из проектов всех ключей, в том числе созданные в AI Studio."""
    ai_router.voices.sync()
    return custom_voices()


def label(voice_id):
    """Подпись голоса в списке выбора."""
    info = ai_router.voices.describe(voice_id) or {}
    name = info.get('name') or info.get('display_name') or voice_id
    kind = {'prompted': 'по описанию', 'replicated': 'клон'}.get(info.get('type'), 'библиотека Google')
    return f'{name} · {kind}'


def _sample_path(voice_id):
    return os.path.join(SAMPLES_DIR, f'{check_id(voice_id)}.wav')


def _store_sample(voice_id, audio):
    os.makedirs(SAMPLES_DIR, exist_ok=True)
    with open(_sample_path(voice_id), 'wb') as stream:
        stream.write(audio)


def sample(voice_id):
    """Путь к WAV с пробой. Голосу по описанию её бесплатно отдаёт Google; остальным она
    синтезируется (1 TTS-запрос) и дальше берётся из кэша."""
    path = _sample_path(voice_id)
    if os.path.exists(path):
        return path
    audio = None
    if ai_router.voices.is_custom(voice_id):
        try:
            audio = ai_router.voices.get(voice_id).get('sample_audio')
        except Exception as exc:
            logging.warning('[voice] Google не отдал пробу голоса %s: %s', voice_id, exc)
    if not audio:
        audio = ai_router.speak(SAMPLE_PHRASE, voice=voice_id, chain=SAMPLE_CHAIN).audio
    _store_sample(voice_id, audio)
    return path


def design(description, name='', gender='', language='ru-RU'):
    description = (description or '').strip()
    if len(description) < 10:
        raise ValueError('Опишите голос подробнее: возраст, тембр, манеру речи.')
    voice = ai_router.voices.design(description, name=name or None, gender=gender or None,
                                    language=language or None)
    if voice.get('sample_audio'):
        _store_sample(voice['id'], voice['sample_audio'])
    return _row(voice)


def to_wav(data):
    """Любая запись → WAV 24 кГц моно 16 бит, как требует клонирование Google."""
    executable = sticker_media.ffmpeg_executable()
    if not executable:
        raise RuntimeError('FFmpeg не найден: запись не перевести в WAV.')
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    # Через файлы, а не pipe: у m4a/mp4 оглавление бывает в конце, из трубы его не прочитать.
    with tempfile.TemporaryDirectory() as folder:
        source, target = os.path.join(folder, 'in'), os.path.join(folder, 'out.wav')
        with open(source, 'wb') as stream:
            stream.write(data)
        result = subprocess.run([executable, '-hide_banner', '-loglevel', 'error', '-i', source, '-ar', '24000',
                                 '-ac', '1', '-sample_fmt', 's16', target], capture_output=True, timeout=120,
                                check=False, creationflags=creationflags)
        if result.returncode != 0 or not os.path.exists(target):
            raise ValueError('Не удалось прочитать запись: '
                             + result.stderr.decode('utf-8', errors='replace').strip()[:300])
        with open(target, 'rb') as stream:
            return stream.read()


def clone(source, consent, name=''):
    """Клон голоса по записи и фразе согласия. Google пускает только с платного тарифа."""
    if not source or not consent:
        raise ValueError('Нужны обе записи: речь и фраза согласия.')
    return _row(ai_router.voices.replicate(to_wav(source), to_wav(consent), name=name or None))


def delete(voice_id):
    ai_router.voices.delete(check_id(voice_id))
    path = _sample_path(voice_id)
    if os.path.exists(path):
        os.remove(path)


def library(search='', gender='', pitch='', language='', limit=LIBRARY_LIMIT):
    """Голоса библиотеки Google (кэш ai_router на неделю), отфильтрованные здесь."""
    rows = ai_router.voices.library()
    words = (search or '').lower().split()

    def fits(row):
        if (gender and row.get('gender') != gender) or (pitch and row.get('pitch') != pitch) \
                or (language and row.get('language_code') != language):
            return False
        text = ' '.join(str(row.get(name) or '') for name in
                        ('id', 'display_name', 'accent', 'persona', 'context', 'description')).lower()
        return all(word in text for word in words)

    found = [row for row in rows if fits(row)]
    fields = ('id', 'display_name', 'gender', 'pitch', 'language_code', 'accent', 'persona', 'description')
    return {'voices': [{name: row.get(name) for name in fields} for row in found[:limit]],
            'total': len(found),
            'languages': sorted({row['language_code'] for row in rows if row.get('language_code')})}


def draft_description(character, settings):
    """Черновик описания голоса по личности персонажа; пишет модель улучшения голосовых."""
    personality = ((character or {}).get('personality_prompt') or '').strip()
    if not personality:
        raise ValueError('У персонажа не заполнена личность.')
    model = (settings.get('voice_enhance_model') or '').strip()
    chain = [model] if model else (voice_messages.enhance_chain() or [ai_router.default_model()])
    result = ai_router.generate(f'Персонаж:\n{personality}', system=DRAFT_PROMPT, chain=chain,
                                json_schema=_DRAFT_SCHEMA, allow_paid=bool(settings.get('allow_paid_overage')),
                                timeout_s=120)
    data = result.data if isinstance(result.data, dict) else {}
    description = str(data.get('description') or '').strip()
    if not description:
        raise ValueError(f'{result.model} не написала описание.')
    gender = data.get('gender') if data.get('gender') in ('female', 'male') else ''
    return {'description': description, 'gender': gender, 'name': character.get('name', ''), 'model': result.model}
