"""Картинки и видео истории перед отправкой модели: меньше токенов и веса запроса.

Две разные вещи (замерено на Gemini 3.x):
- токены задаёт сам API: `media_resolution` картинки (по умолчанию ~1070 токенов, на `low`
  ~270) и `fps` видео (~66 токенов на кадр, по умолчанию 1 кадр/с). Это ключи части,
  ai_router передаёт их в Gemini (`Part.media_resolution`, `Part.video_metadata.fps`), а у
  OpenAI уровень картинки становится её `detail`;
- вес запроса - наше сжатие файла. Gemini 3.x считает токены картинки по уровню, а не по
  пикселям, поэтому уменьшение картинки экономит трафик и токены OpenAI. Видео пережимается
  FFmpeg (меньше кадров и высота): запрос с видео не упирается в лимит ~20 МБ.

Сжатые копии лежат в кэше медиа рядом с оригиналом (`<stem>.shrunk-<подпись><ext>`) и
чистятся вместе с ним; при сбое FFmpeg/Pillow уходит оригинал.
"""

import base64
import hashlib
import io
import logging
import math
import os
import subprocess

MEDIA_DEFAULTS = {
    # '' - уровень модели по умолчанию; иначе low | medium | high.
    'media_image_resolution': '',
    # Кадров в секунду, которые Gemini берёт из видео (у API по умолчанию 1).
    'media_video_fps': 1.0,
    # 0 - не сжимать файл.
    'media_image_max_side': 0,
    'media_image_quality': 85,
    'media_video_max_height': 0,
}
IMAGE_RESOLUTIONS = ('low', 'medium', 'high')
SHRINKABLE_IMAGES = ('image/jpeg', 'image/png', 'image/webp')
VIDEO_TIMEOUT_S = 180


def _setting(settings, key):
    value = (settings or {}).get(key)
    return MEDIA_DEFAULTS[key] if value is None else value


def _number(settings, key, cast=float):
    try:
        return max(0, cast(_setting(settings, key) or 0))
    except (TypeError, ValueError):
        return 0


def read_form(form, previous):
    """Поля сжатия вкладки «Медиа». Нет их в форме - прежние значения."""
    if 'media_form_present' not in form:
        return {key: _setting(previous, key) for key in MEDIA_DEFAULTS}
    level = (form.get('media_image_resolution') or '').strip().lower()

    def number(key, cast, low, high):
        try:
            return min(high, max(low, cast(form.get(key) or 0)))
        except (TypeError, ValueError):
            return MEDIA_DEFAULTS[key]

    return {
        'media_image_resolution': level if level in IMAGE_RESOLUTIONS else '',
        'media_video_fps': number('media_video_fps', float, 0.05, 24.0),
        'media_image_max_side': number('media_image_max_side', int, 0, 8192),
        'media_image_quality': number('media_image_quality', int, 30, 95),
        'media_video_max_height': number('media_video_max_height', int, 0, 2160),
    }


def annotate(part, settings):
    """Ключи API для одной части: уровень детализации картинки, кадры в секунду видео."""
    mime = str(part.get('mime_type') or '')
    if mime.startswith('image/'):
        level = str(_setting(settings, 'media_image_resolution') or '').lower()
        if level in IMAGE_RESOLUTIONS:
            part['media_resolution'] = level
    elif mime.startswith('video/'):
        fps = _number(settings, 'media_video_fps')
        if fps:
            part['fps'] = fps
    return part


def _signature(*values):
    return hashlib.sha1(repr(values).encode()).hexdigest()[:10]


def _cached(path, build):
    """Готовая сжатая копия с диска или build() → bytes | None (тогда оригинал).

    Неудача тоже запоминается - пустым файлом, иначе FFmpeg запускался бы на каждом ходу.
    """
    if os.path.isfile(path):
        with open(path, 'rb') as stream:
            return stream.read() or None
    data = build() or b''
    temporary = f'{path}.{os.getpid()}.tmp'
    with open(temporary, 'wb') as stream:
        stream.write(data)
    os.replace(temporary, path)
    return data or None


def shrink_image(data, max_side, quality):
    """JPEG не больше max_side по длинной стороне. None - сжимать нечего или не вышло."""
    from PIL import Image
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:
        logging.warning('Картинку не удалось открыть для сжатия: %s', exc)
        return None
    if image.mode not in ('RGB', 'L'):
        image = image.convert('RGBA')
        background = Image.new('RGB', image.size, 'white')
        background.paste(image, mask=image.split()[-1])
        image = background
    if max(image.size) > max_side:
        image.thumbnail((max_side, max_side))
    output = io.BytesIO()
    image.save(output, 'JPEG', quality=int(quality), optimize=True)
    result = output.getvalue()
    return result if len(result) < len(data) else None


def video_file_fps(api_fps):
    """Кадров в секунду в пережатом файле: вдвое чаще, чем их берёт модель, но не меньше 2."""
    return max(2, math.ceil(2 * (api_fps or 1)))


def shrink_video(source_path, max_height, file_fps):
    """MP4 H.264 не выше max_height и с file_fps кадрами в секунду; None - не вышло или не меньше."""
    import sticker_media
    executable = sticker_media.ffmpeg_executable()
    if not executable:
        logging.warning('FFmpeg не найден - видео уходит модели без сжатия.')
        return None
    target = f'{source_path}.{os.getpid()}.shrinking.mp4'
    command = [executable, '-y', '-loglevel', 'error', '-i', source_path,
               '-vf', f"scale=-2:'min({int(max_height)},ih)':flags=bicubic,fps={file_fps}",
               '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '30', '-pix_fmt', 'yuv420p',
               '-c:a', 'aac', '-b:a', '48k', '-ac', '1', '-movflags', '+faststart', target]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=VIDEO_TIMEOUT_S)
        with open(target, 'rb') as stream:
            result = stream.read()
    except Exception as exc:
        stderr = getattr(exc, 'stderr', b'') or b''
        logging.warning('Видео не удалось сжать: %s %s', exc, stderr.decode('utf-8', 'replace')[-300:])
        return None
    finally:
        if os.path.exists(target):
            os.remove(target)
    return result if result and len(result) < os.path.getsize(source_path) else None


def prepare(parts, settings, cache_stem):
    """Части медиа одного сообщения → сжатые по настройкам и с ключами API.

    cache_stem - путь кэша без расширения (`<MEDIA_CACHE_DIR>/<chat>_<msg>`); оригинал
    видео ищется по нему же с `.mp4`, сжатые копии пишутся рядом.
    """
    prepared = []
    for part in parts or []:
        part = dict(part)
        mime = str(part.get('mime_type') or '')
        try:
            if 'image_base64' in part and mime in SHRINKABLE_IMAGES:
                _shrink_image_part(part, settings, cache_stem)
            elif 'video_base64' in part and mime.startswith('video/'):
                _shrink_video_part(part, settings, cache_stem)
        except Exception:
            logging.exception('Сжатие медиа %s не удалось - уходит оригинал.', cache_stem)
        prepared.append(annotate(part, settings))
    return prepared


def _shrink_image_part(part, settings, cache_stem):
    max_side = _number(settings, 'media_image_max_side', int)
    if not max_side:
        return
    quality = min(95, max(30, _number(settings, 'media_image_quality', int) or 85))
    path = f'{cache_stem}.shrunk-{_signature(max_side, quality)}.jpg'
    data = _cached(path, lambda: shrink_image(base64.b64decode(part['image_base64']), max_side, quality))
    if data:
        part['image_base64'] = base64.b64encode(data).decode('utf-8')
        part['mime_type'] = 'image/jpeg'


def _shrink_video_part(part, settings, cache_stem):
    max_height = _number(settings, 'media_video_max_height', int)
    if not max_height:
        return
    file_fps = video_file_fps(_number(settings, 'media_video_fps'))
    path = f'{cache_stem}.shrunk-{_signature(max_height, file_fps)}.mp4'
    source = f'{cache_stem}.mp4'

    def build():
        if os.path.isfile(source):
            return shrink_video(source, max_height, file_fps)
        temporary = f'{cache_stem}.{os.getpid()}.source.mp4'
        try:
            with open(temporary, 'wb') as stream:
                stream.write(base64.b64decode(part['video_base64']))
            return shrink_video(temporary, max_height, file_fps)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)

    data = _cached(path, build)
    if data:
        part['video_base64'] = base64.b64encode(data).decode('utf-8')
        part['mime_type'] = 'video/mp4'
