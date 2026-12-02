"""Browser regression tests for the real layout inspection entry points."""
import sys
import tempfile
import threading
from unittest.mock import patch
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import review
import prelayout_measure

SVG = 'data:image/svg+xml,%3Csvg xmlns="http://www.w3.org/2000/svg" width="200" height="100"%3E%3Crect width="200" height="100" fill="blue"/%3E%3C/svg%3E'

class LayoutGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.edge = review.find_edge()
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def page(self, content, style=''):
        doc = ('<!doctype html><html><head><meta charset="utf-8"><style>'
               'body{margin:0}.page{width:min(912px,100%);height:1300px;}'
               '@media(max-width:400px){.page{height:auto}}' + style + '</style></head><body>'
               '<nav><a href="#a1">版面</a></nav><section class="page" id="a1">'
               '<article><h2>测试标题</h2>' + content +
               '<div class="article-sources"><a href="https://example.org/source">来源</a></div>'
               '</article></section></body></html>')
        path = self.root / 'issue.html'; path.write_text(doc, encoding='utf-8')
        return path

    def desktop(self, path):
        return review.inspect_page(self.edge, path, 912, 1, False)[0]

    def test_compact_spacing_recovers_minor_overflow(self):
        css = (Path(__file__).resolve().parents[1] / 'css/page-spacing.css').read_text(encoding='utf-8')
        style = '.flow{height:70px;overflow:hidden}.flow p{margin:0;font:16px/1.6 sans-serif;width:100px}' + css
        text = '<div class="flow"><article><p>第一行<br>第二行<br>第三行</p></article></div>'
        path = self.page(text, style)
        self.assertTrue(self.desktop(path))
        document = path.read_text(encoding='utf-8')
        path.write_text(document.replace('id="a1"', 'id="a1" data-spacing="compact"'), encoding='utf-8')
        self.assertEqual(self.desktop(path), [])

    def test_pages_run_concurrently_with_distinct_profiles(self):
        from PIL import Image
        path = self.page('<p>测试内容</p>')
        content = path.read_text(encoding='utf-8').replace('</body>',
            '<section class="page" id="a2"><article>第二版</article></section></body>')
        path.write_text(content, encoding='utf-8')
        barrier = threading.Barrier(2, timeout=5)
        dirs = []
        def screenshot(edge, src, dest, width, scale):
            dirs.append(src.parent)
            barrier.wait()
            Image.new('RGB', (912 * scale, 1400 * scale), 'white').save(dest)
        preliminary = {'ok': True, 'pages': [{'id': sid, 'paper_errors': [], 'natural_height_px': 1400, 'last_content_bottom_px': 1390, 'artificial_height': False} for sid in ('a1', 'a2')]}
        with patch.object(prelayout_measure, 'measure', return_value=preliminary), \
             patch.object(review, 'screenshot', side_effect=screenshot), \
             patch.object(review, 'inspect_page', return_value=([], [])), \
             patch.object(review, 'crop_sentinel', return_value=None):
            result = review.run(path, self.root / 'output')
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(set(dirs)), 2)
        self.assertEqual([m['id'] for m in result['measure']], ['a1', 'a2'])

    def test_long_page_feedback_identifies_page_and_ratio(self):
        from PIL import Image
        path = self.page('<p>测试内容</p>')
        def shot(edge, src, dest, width, scale):
            Image.new('RGB', (912 * scale, 1900 * scale), 'white').save(dest)
        preliminary = {'ok': True, 'pages': [{'id': 'a1', 'paper_errors': ['[长卷] 超出'], 'natural_height_px': 1900, 'last_content_bottom_px': 1890, 'artificial_height': False}]}
        with patch.object(prelayout_measure, 'measure', return_value=preliminary), \
             patch.object(review, 'screenshot', side_effect=shot), \
             patch.object(review, 'inspect_page', return_value=([], [])), \
             patch.object(review, 'crop_sentinel', return_value=None):
            result = review.run(path, self.root / 'output')
        self.assertFalse(result['ok'])
        self.assertEqual(result['page_feedback'][0]['id'], 'a1')
        self.assertGreater(result['page_feedback'][0]['ratio'], review.MAX_RATIO)
        self.assertTrue(any(x.startswith('a1: [长卷]') for x in result['page_feedback'][0]['errors']))

    def test_full_issue_reports_two_bad_pages_in_order(self):
        path = self.root / 'issue.html'
        path.write_text('<!doctype html><html><head><meta charset="utf-8"><style>'
                        'body{margin:0}.page{width:min(912px,100%);height:1300px}'
                        '.cut{height:12px;overflow:hidden}'
                        '.cut p{margin:0;line-height:24px}</style></head><body>'
                        '<nav><a href="#a1">一版</a><a href="#a2">二版</a></nav>'
                        '<section class="page" id="a1"><article><div class="cut"><p>第一版被截断的正文文字。</p></div>'
                        '<div class="article-sources"><a href="https://example.org/one">来源</a></div></article></section>'
                        '<section class="page" id="a2"><div class="folio">二版</div><article><div class="cut">'
                        '<p>第二版被截断的正文文字。</p></div><div class="article-sources">'
                        '<a href="https://example.org/two">来源</a></div></article></section></body></html>', encoding='utf-8')
        result = review.run(path, self.root / 'output')
        self.assertFalse(result['ok'], result)
        errors = result.get('errors', [])
        first = next(i for i, x in enumerate(errors) if x.startswith('a1:') and '桌面文字裁切' in x)
        second = next(i for i, x in enumerate(errors) if x.startswith('a2:') and '桌面文字裁切' in x)
        self.assertLess(first, second, errors)
        self.assertEqual([m['id'] for m in result['measure']], ['a1', 'a2'])
        self.assertEqual([m['id'] for m in result['page_feedback']], ['a1', 'a2'])
        self.assertTrue(all(row['errors'] for row in result['page_feedback']))

    def test_full_review_entry_rejects_desktop_cut(self):
        path = self.page('<div class="cut"><p>桌面正文这一行必须完整可见。</p></div>',
                         '@media(min-width:401px){.cut{height:12px;overflow:hidden}.cut p{margin:0;line-height:24px}}')
        result = review.run(path, self.root / 'output', pages='a1')
        self.assertFalse(result['ok'], result)
        self.assertTrue(any('桌面文字裁切' in x for x in result.get('errors', [])), result)


    def test_desktop_partly_clipped_text(self):
        path = self.page('<div class="cut"><p>这一行文字应该完整可见并保留所有内容。</p></div>',
                         '.cut{height:12px;overflow:hidden}.cut p{margin:0;line-height:24px}')
        self.assertTrue(any('文字裁切' in x for x in self.desktop(path)))


    def test_desktop_column_bottom_gap(self):
        path = self.page('<div class="flow"><p>' + '栏中文字。<br>' * 18 +
                         '</p><p class="next">第二栏只有一行文字。</p></div>',
                         '.flow{width:400px;height:500px;column-count:2;column-gap:20px;column-fill:auto}'
                         '.flow p{margin:0;line-height:20px}.next{break-before:column}')
        errors = self.desktop(path)
        self.assertTrue(any('栏尾' in x for x in errors), errors)


    def test_image_stretch_and_caption_displacement(self):
        path = self.page(f'<figure><img alt="样图" src=\'{SVG}\'><figcaption>测试图注</figcaption></figure>',
                         'img{width:200px;height:200px;object-fit:fill}figcaption{margin-top:100px}')
        errors = self.desktop(path)
        self.assertTrue(any('图片拉伸' in x for x in errors), errors)
        self.assertTrue(any('图注错位' in x for x in errors), errors)

    def test_contain_is_not_stretched(self):
        path = self.page(f'<figure><img alt="样图" src=\'{SVG}\'><figcaption>测试图注</figcaption></figure>',
                         'img{width:200px;height:200px;object-fit:contain;display:block}')
        self.assertFalse(any('图片拉伸' in x or '图注错位' in x for x in self.desktop(path)))

if __name__ == '__main__':
    unittest.main()
