"""Real-browser tests for one-pass initial pagination measurement."""
import sys
import json
import html as html_lib
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import prelayout_measure as initial
import review
import publish

SVG = 'data:image/svg+xml,%3Csvg xmlns="http://www.w3.org/2000/svg" width="200" height="100"%3E%3Crect width="200" height="100" fill="blue"/%3E%3C/svg%3E'

class PrelayoutMeasure(unittest.TestCase):
    def test_all_pages_real_css_one_browser_no_screenshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            css = (Path(__file__).resolve().parents[1] / 'css' / 'site.css').as_uri()
            text = '离线样本文字用于验证相同字数。' * 32
            images = ''.join(f'<figure class="article-figure" data-figure-id="f{i}"><img src=\'{SVG}\'><figcaption>图注</figcaption></figure>' for i in range(2))
            def page(id, title, figures=''):
                return (f'<section class="page" id="{id}"><div class="flow n2"><article>'
                        f'<h2 class="hed xl">{title}</h2><p>{text}</p>{figures}</article></div></section>')
            path = root / 'issue.html'
            path.write_text('<!doctype html><html><head><meta charset="utf-8">'
                            f'<link rel="stylesheet" href="{css}"></head><body>' +
                            page('a1', '短标题') + page('b1', '很长的标题用于验证标题断行会占用真实版面空间' * 5, images) +
                            '</body></html>', encoding='utf-8')
            with patch.object(review, 'run_edge', wraps=review.run_edge) as edge, \
                 patch.object(review, 'screenshot', side_effect=AssertionError('截图不应发生')):
                result = initial.measure(path)
            self.assertTrue(result['ok'], result)
            self.assertEqual(edge.call_count, 1)
            first, second = result['pages']
            self.assertEqual([first['id'], second['id']], ['a1', 'b1'])
            self.assertEqual(first['paper_width_px'], 912)
            self.assertEqual(len(second['figures']), 2)
            self.assertTrue(all(f['image_loaded'] and f['height_px'] > 0 for f in second['figures']))
            self.assertGreater(second['natural_height_px'], first['natural_height_px'])
            self.assertLess(second['remaining_px'], first['remaining_px'])
            self.assertGreater(first['line_height_px'], 0)
            self.assertIn('不代替', result['notice'])

    def test_natural_paper_long_short_and_artificial_padding(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'issue.html'
            def page(pid, lines, extra=''):
                return (f'<section class="page" id="{pid}"{" style=\"min-height:1440px\"" if extra else ""}><header class="folio">版头</header>'
                        '<div class="flow n1"><article><p>' + ('正文测量<br>' * lines) +
                        '</p></article></div><footer class="foot">版尾</footer></section>')
            path.write_text('<!doctype html><html><head><meta charset="utf-8"><style>'
                            'body{margin:0}.page{width:912px;box-sizing:border-box}.folio,.foot{height:24px}'
                            'p{margin:0;font-size:16px;line-height:24px}.fake{min-height:1440px}'
                            '</style></head><body>' + page('good', 56) + page('long', 60) +
                            page('short', 30) + page('fake', 30, 'fake') + '</body></html>', encoding='utf-8')
            result = initial.measure(path)
            self.assertTrue(result['ok'], result)
            pages = {x['id']: x for x in result['pages']}
            self.assertEqual(pages['good']['paper_errors'], [])
            self.assertGreaterEqual(pages['good']['natural_height_px'], 1368)
            self.assertLessEqual(pages['good']['natural_height_px'], 1440)
            self.assertTrue(any('长卷' in x for x in pages['long']['paper_errors']))
            self.assertTrue(any('过短' in x for x in pages['short']['paper_errors']))
            self.assertTrue(pages['fake']['artificial_height'])
            self.assertTrue(any('人为撑高' in x for x in pages['fake']['paper_errors']))
            self.assertGreater(pages['good']['last_content_bottom_px'], 0)
            with tempfile.TemporaryDirectory() as out:
                rendered = review.run(path, out, pages='good', scale=1)
                self.assertTrue(rendered['ok'], rendered)
                self.assertEqual(rendered['measure'][0]['px'], [912, 1440])
            single = Path(tmp) / 'single.html'
            single.write_text(dict(review.split_pages(path.read_text(encoding='utf-8'), path, 912, '#f4f1ea'))['good'], encoding='utf-8')
            with tempfile.TemporaryDirectory() as out:
                genuine = review.run(single, out, scale=1)
                self.assertTrue(genuine['ok'], genuine)
                (Path(out) / 'layout.json').write_text(json.dumps({'fingerprint': 'fp', 'result': genuine}), encoding='utf-8')
                publish._require_layout(Path(out), 'fp', ['good'])
            with tempfile.TemporaryDirectory() as out:
                oversized = review.run(path, out, pages='long', scale=1)
                self.assertFalse(oversized['ok'], oversized)
                self.assertTrue(any('长卷' in x for x in oversized['errors']))
                self.assertGreater(oversized['measure'][0]['px'][1], 1440)

    def test_one_pixel_rounding_tolerance(self):
        data = {'natural_height_px': 1441, 'last_content_bottom_px': 1441, 'artificial_height': False}
        self.assertEqual(initial.paper_errors(data), [])
        self.assertTrue(initial.paper_errors({**data, 'natural_height_px': 1441.01}))
        self.assertEqual(initial.paper_errors({**data, 'natural_height_px': 1367}), [])
        self.assertTrue(initial.paper_errors({**data, 'natural_height_px': 1366.99}))

    def test_reader_paper_frame_is_uniform_and_preserves_natural_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            css = (Path(__file__).resolve().parents[1] / 'css' / 'paper-frame.css').as_uri()
            def page(pid, lines):
                return (f'<div class="paper-frame"><section class="page" id="{pid}"><article><p>' +
                        ('正文<br>' * lines) + '</p></article></section></div>')
            script = """<script>addEventListener('load',()=>{document.body.dataset.heights=JSON.stringify(
                [...document.querySelectorAll('.paper-frame')].map(e=>[e.getBoundingClientRect().height,e.firstElementChild.getBoundingClientRect().height]));});</script>"""
            path = root / 'issue.html'
            path.write_text('<html><head><meta charset="utf-8"><style>body{margin:0}.page{padding:0}p{margin:0;line-height:24px}</style>'
                            f'<link rel="stylesheet" href="{css}"></head><body>' + page('a1', 57) + page('b1', 59) +
                            page('c1', 65) + script + '</body></html>', encoding='utf-8')
            result = initial.measure(path)
            self.assertTrue(result['ok'], result)
            self.assertEqual([row['artificial_height'] for row in result['pages']], [False, False, False])
            profile = root / 'profile'
            out = review.run_edge([str(review.find_edge()), '--headless=new', '--disable-gpu', '--hide-scrollbars',
                 '--allow-file-access-from-files', f'--user-data-dir={profile}', '--window-size=912,3600',
                 '--virtual-time-budget=20000', '--dump-dom', path.as_uri()], capture_output=True, timeout=50)
            match = re.search(r'data-heights="([^"]*)"', out.stdout.decode('utf-8', errors='replace'))
            self.assertIsNotNone(match)
            sizes = json.loads(html_lib.unescape(match.group(1)))
            self.assertEqual(sizes[0][0], 1440)
            self.assertEqual(sizes[1][0], 1440)
            self.assertLess(sizes[0][1], sizes[1][1])
            self.assertGreater(sizes[2][0], 1440)
            self.assertEqual(sizes[2][0], sizes[2][1])

    def test_out_of_range_target_rejected_without_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'issue.html'; path.write_text('<head></head><body></body>', encoding='utf-8')
            with patch.object(review, 'run_edge', side_effect=AssertionError('不应调用浏览器')):
                self.assertFalse(initial.measure(path, target_ratio=2)['ok'])

if __name__ == '__main__':
    unittest.main()
