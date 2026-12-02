"""Real Edge regression for column skylights, independent of image pixel colour."""
import base64
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import layout_gaps
import review


def lines(count):
    return ''.join('<div>正文内容内容内容内容内容内容。</div>' for _ in range(count))


def document(left, right=None, footer_margin=0):
    if right is None:
        flow_style = 'display:block'
        articles = '<article data-story-id="one">' + left + '</article>'
    else:
        flow_style = 'display:grid;grid-template-columns:1fr 1fr;column-gap:20px'
        articles = ('<article data-story-id="left">' + left + '</article>'
                    '<article data-story-id="right">' + right + '</article>')
    return ('''<!doctype html><html><head><meta charset="utf-8"><style>
body{margin:0}.page{width:912px;background:white}.folio{height:32px}
.flow div{height:20px;line-height:20px}.foot{height:24px}
img.white{display:block;width:180px;height:180px}
</style></head><body><section class="page" id="c1"><header class="folio">C1 科技</header>'''
            + '<div class="flow" style="' + flow_style + '">' + articles + '</div>'
            + '<footer class="foot" style="margin-top:' + str(footer_margin) + 'px">页脚</footer>'
            + '</section></body></html>')


class BrowserGaps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.edge = review.find_edge()

    def inspect(self, html, *, legacy=False):
        with tempfile.TemporaryDirectory(prefix='gap-test-') as tmp:
            path = Path(tmp) / 'page.html'
            path.write_text(html, encoding='utf-8')
            # Disable only the new injected function to run the prior browser
            # checks on the exact same page as a reproducible baseline.
            replacement = 'function checkPageGaps(page, errors) {}'
            if legacy:
                with patch.object(layout_gaps, 'GAP_CHECK', replacement):
                    errors, _ = review.inspect_page(self.edge, path, 912, 1, True)
            else:
                errors, _ = review.inspect_page(self.edge, path, 912, 1, True)
        return [error for error in errors if '[天窗]' in error]

    def test_equal_column_endings_do_not_hide_internal_skylight(self):
        left = lines(2) + '<div style="height:180px"></div>' + lines(2)
        html = document(left, lines(13))
        self.assertEqual(self.inspect(html, legacy=True), [])
        gaps = self.inspect(html)
        self.assertTrue(any('c1' in error and '第1栏' in error and 'y=' in error and '高' in error
                            for error in gaps), gaps)

    def test_css_multicolumn_skylight_is_reported(self):
        left = lines(2) + '<div style="height:180px"></div>' + lines(2)
        html = document(left, lines(13))
        html = html.replace('display:grid;grid-template-columns:1fr 1fr;column-gap:20px',
                            'column-count:2;column-gap:20px;column-fill:auto;height:260px')
        html = html.replace('<article data-story-id="left">',
                            '<article data-story-id="left" style="break-after:column">')
        self.assertTrue(any('第1栏' in error for error in self.inspect(html)))

    def test_white_image_is_occupied_space(self):
        buf = io.BytesIO()
        Image.new('RGB', (180, 180), 'white').save(buf, 'PNG')
        src = base64.b64encode(buf.getvalue()).decode('ascii')
        image = '<img class="white" alt="白底图" src="data:image/png;base64,' + src + '">'
        html = document(lines(2) + image + lines(2), lines(13))
        self.assertEqual(self.inspect(html), [])

    def test_single_column_and_above_footer(self):
        inside = document(lines(2) + '<div style="height:180px"></div>' + lines(2))
        self.assertTrue(any('第1栏' in error for error in self.inspect(inside)))
        foot = document(lines(4), footer_margin=180)
        self.assertTrue(any('第1栏' in error for error in self.inspect(foot)))

    def test_normal_paragraph_spacing_is_not_skylight(self):
        html = document(lines(3) + '<div style="height:30px"></div>' + lines(3), lines(8))
        self.assertEqual(self.inspect(html), [])


if __name__ == '__main__':
    unittest.main()
