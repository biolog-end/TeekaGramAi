"""Сжатие картинок и видео истории перед отправкой модели. Без Telegram и API."""
import base64
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

import media_shrink
import sticker_media


def _png(size=(1600, 1200)):
    image = Image.new('RGBA', size, (255, 255, 255, 0))
    draw = ImageDraw.Draw(image)
    for x in range(0, size[0], 20):
        draw.line([(x, 0), (size[0] - x, size[1])], fill=(x % 255, 90, 200, 255), width=4)
    buffer = io.BytesIO()
    image.save(buffer, 'PNG')
    return buffer.getvalue()


def _b64(data):
    return base64.b64encode(data).decode()


class AnnotateTests(unittest.TestCase):
    def test_resolution_for_images_and_fps_for_video(self):
        image = {'mime_type': 'image/jpeg', 'image_base64': 'x'}
        video = {'mime_type': 'video/mp4', 'video_base64': 'x'}
        self.assertNotIn('media_resolution', media_shrink.annotate(dict(image), {}))
        self.assertEqual(media_shrink.annotate(dict(video), {})['fps'], 1.0)
        settings = {'media_image_resolution': 'low', 'media_video_fps': 0.25}
        self.assertEqual(media_shrink.annotate(dict(image), settings)['media_resolution'], 'low')
        annotated = media_shrink.annotate(dict(video), settings)
        self.assertEqual(annotated['fps'], 0.25)
        self.assertNotIn('media_resolution', annotated)
        self.assertEqual(media_shrink.annotate({'mime_type': 'audio/ogg'}, settings), {'mime_type': 'audio/ogg'})

    def test_read_form(self):
        self.assertEqual(media_shrink.read_form({}, {'media_video_fps': 0.5})['media_video_fps'], 0.5)
        values = media_shrink.read_form({'media_form_present': '1', 'media_image_resolution': 'LOW',
                                         'media_video_fps': '100', 'media_image_max_side': '-5',
                                         'media_image_quality': 'abc', 'media_video_max_height': '480'}, {})
        self.assertEqual(values, {'media_image_resolution': 'low', 'media_video_fps': 24.0,
                                  'media_image_max_side': 0, 'media_image_quality': 85,
                                  'media_video_max_height': 480})


class ShrinkTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='teeka_shrink_')
        self.stem = os.path.join(self.dir, '-100_7')

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_image_is_shrunk_once_and_then_read_from_cache(self):
        original = _png()
        part = {'mime_type': 'image/png', 'image_base64': _b64(original)}
        settings = {'media_image_max_side': 512, 'media_image_quality': 80, 'media_image_resolution': 'low'}
        first = media_shrink.prepare([part], settings, self.stem)[0]
        data = base64.b64decode(first['image_base64'])
        self.assertEqual(first['mime_type'], 'image/jpeg')
        self.assertEqual(first['media_resolution'], 'low')
        self.assertLess(len(data), len(original))
        self.assertEqual(max(Image.open(io.BytesIO(data)).size), 512)
        # Исходная часть не меняется: её же держит кэш истории.
        self.assertEqual(part['mime_type'], 'image/png')
        with patch.object(media_shrink, 'shrink_image', side_effect=AssertionError('уже в кэше')):
            again = media_shrink.prepare([part], settings, self.stem)[0]
        self.assertEqual(again['image_base64'], first['image_base64'])

    def test_off_by_default_and_not_bigger(self):
        original = _png()
        part = {'mime_type': 'image/png', 'image_base64': _b64(original)}
        self.assertEqual(media_shrink.prepare([part], {}, self.stem)[0]['image_base64'], part['image_base64'])
        noisy = io.BytesIO()
        Image.frombytes('RGB', (128, 128), os.urandom(128 * 128 * 3)).save(noisy, 'JPEG', quality=20)
        self.assertIsNone(media_shrink.shrink_image(noisy.getvalue(), 512, 95))
        # GIF не трогаем: Pillow взял бы только первый кадр.
        gif = {'mime_type': 'image/gif', 'image_base64': _b64(b'GIF89a')}
        self.assertEqual(media_shrink.prepare([gif], {'media_image_max_side': 64}, self.stem)[0]['image_base64'],
                         gif['image_base64'])

    @unittest.skipUnless(sticker_media.ffmpeg_executable(), 'нет FFmpeg')
    def test_video_is_shrunk_with_ffmpeg_and_failure_is_remembered(self):
        source = self.stem + '.mp4'
        subprocess.run([sticker_media.ffmpeg_executable(), '-y', '-loglevel', 'error', '-f', 'lavfi',
                        '-i', 'testsrc=duration=6:size=1280x720:rate=30', '-pix_fmt', 'yuv420p',
                        '-c:v', 'libx264', '-crf', '18', source], check=True)
        with open(source, 'rb') as stream:
            original = stream.read()
        part = {'mime_type': 'video/mp4', 'video_base64': _b64(original)}
        settings = {'media_video_max_height': 360, 'media_video_fps': 0.5}
        shrunk = media_shrink.prepare([part], settings, self.stem)[0]
        data = base64.b64decode(shrunk['video_base64'])
        self.assertLess(len(data), len(original))
        self.assertEqual(shrunk['fps'], 0.5)
        probe = subprocess.run([sticker_media.ffmpeg_executable(), '-i', '-'], input=data,
                               capture_output=True).stderr.decode('utf-8', 'replace')
        self.assertIn('x360', probe)
        self.assertIn('2 fps', probe)

        with patch.object(media_shrink, 'shrink_video', return_value=None) as shrink:
            other = {'media_video_max_height': 240}
            for _ in range(2):
                kept = media_shrink.prepare([part], other, self.stem)[0]
                self.assertEqual(kept['video_base64'], part['video_base64'])
        shrink.assert_called_once()


if __name__ == '__main__':
    unittest.main()
