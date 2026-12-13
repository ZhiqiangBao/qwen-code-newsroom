"""Offline bad-sample checks for the publication image gate."""
import io
import json
import pathlib
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import copywrite
import issue_quality
import publish


class ImageGate(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.stamp = '2027-01-04'
        self.path = self.root / 'img' / 'image.png'
        self.path.parent.mkdir()
        self.plan = {'id': 'figure1', 'article': 'story1', 'page': 'a1', 'src': 'img/image.png',
                     'cap': '测试新闻配图 人工智能生成／本报制图', 'alt': '报道示意画面',
                     'kind': 'generated-illustration', 'origin': '没有可用授权照片', 'class': 'wrap'}
        self.image = self.make_image()
        self.path.write_bytes(self.image)
        self.write_layout()

    def test_public_image_import_validates_original_and_keeps_existing_asset(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import desk
        import net
        args = SimpleNamespace(date=self.stamp, root=self.root, src='https://example.org/photo', name='official.jpg')
        with patch.object(net, 'get_public', return_value=(200, self.image, 'image/png')) as fetch:
            first = desk.cmd_place(args)
            self.assertTrue(fetch.call_args.kwargs['https_only'])
            self.assertEqual(desk.cmd_place(args)['sha256'], first['sha256'])
        path = self.root / first['path']
        self.assertEqual(path.read_bytes(), self.image)
        with patch.object(net, 'get_public', return_value=(200, self.make_image('blue'), 'image/png')):
            with self.assertRaisesRegex(ValueError, '同名'):
                desk.cmd_place(args)
        self.assertEqual(path.read_bytes(), self.image)
        with patch.object(net, 'get_public', return_value=(200, b'bad', 'image/png')):
            with self.assertRaisesRegex(ValueError, '解码'):
                desk.cmd_place(args)
        for url in ['http://example.org/file.jpg', 'https://127.0.0.1/a', 'https://example.org:8080/']:
            self.assertEqual(net.get_public(url, https_only=True)[0], 0)

    def make_image(self, color='red'):
        image = Image.new('RGB', (128, 96), 'white')
        draw = ImageDraw.Draw(image)
        draw.rectangle((12, 12, 100, 70), fill=color)
        out = io.BytesIO()
        image.save(out, format='PNG')
        return out.getvalue()

    def write_layout(self):
        path = self.root / 'desk' / '版式' / f'{self.stamp}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'figures': [self.plan]}, ensure_ascii=False), encoding='utf-8')

    def check(self, actual=None, story='story1', data=None):
        figure = copywrite.render_figure(actual or self.plan)
        document = f'<section class="page" id="a1"><article data-story-id="{story}">{figure}</article></section>'
        quality = issue_quality.check_issue(document, {})
        publish._check_images(quality, {'img/image.png': self.image if data is None else data}, self.root, self.stamp)

    def test_matching_image_and_binding(self):
        self.check()

    def test_missing_figure_rejected(self):
        q = issue_quality.check_issue('<section class="page" id="a1"></section>', {})
        with self.assertRaisesRegex(ValueError, '缺失'):
            publish._check_images(q, {}, self.root, self.stamp)

    def test_bad_and_missing_image_rejected(self):
        self.path.write_bytes(b'not an image')
        with self.assertRaisesRegex(ValueError, '无法解码'):
            self.check(data=b'not an image')
        self.path.unlink()
        with self.assertRaises(ValueError):
            self.check()

    def test_solid_placeholder_rejected(self):
        output = io.BytesIO()
        Image.new('RGB', (128, 96), 'white').save(output, 'PNG')
        self.path.write_bytes(output.getvalue())
        with self.assertRaisesRegex(ValueError, '占位'):
            self.check(data=output.getvalue())

    def test_transparent_png_with_hidden_rgb_noise_rejected(self):
        image = Image.effect_noise((128, 96), 80).convert('RGBA')
        image.putalpha(0)
        output = io.BytesIO()
        image.save(output, 'PNG')
        self.path.write_bytes(output.getvalue())
        with self.assertRaisesRegex(ValueError, '占位'):
            self.check(data=output.getvalue())

    def test_misbound_story_and_caption_rejected(self):
        with self.assertRaisesRegex(ValueError, '稿件'):
            self.check(story='story2')
        with self.assertRaisesRegex(ValueError, '图注'):
            self.check(actual={**self.plan, 'cap': '另一张图的图注'})

    def test_replaced_picture_rejected(self):
        with self.assertRaisesRegex(ValueError, '图片内容'):
            self.check(data=self.make_image('blue'))

    def test_detached_caption_is_reported(self):
        document = '<section class="page" id="a1"><article data-story-id="story1"><figcaption>脱离的图注</figcaption></article></section>'
        quality = issue_quality.check_issue(document, {})
        self.assertTrue(any('图注不在图位内' in error for error in quality['errors']))


if __name__ == '__main__':
    unittest.main()
