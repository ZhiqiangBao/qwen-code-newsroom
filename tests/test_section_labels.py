"""Section names belong in the folio; story kickers keep editorial labels only."""
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import copywrite
import issue_quality


class KickerReader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.active = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == 'p' and 'kicker' in dict(attrs).get('class', '').split():
            self.active = True

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'p':
            self.active = False


def kicker_text(document):
    reader = KickerReader()
    reader.feed(document)
    return ''.join(reader.parts).strip()


def make_story(sid, kind='普通'):
    return {'id': sid, 'line': '科技', 'kind': kind,
            'sources': [{'name': '来源', 'url': 'https://example.com/article'}]}


def article(sid, kicker, kind='普通'):
    meta = {'id': sid, 'line': '科技', 'kind': kind, 'hed': '测试标题', 'kicker': kicker}
    return copywrite.render_article(meta, '正文第一段。\n\n正文第二段。\n\n正文第三段。', make_story(sid, kind))


class SectionLabels(unittest.TestCase):
    def test_old_section_kickers_are_not_printed(self):
        for kind, old_kicker, retained in [
            ('普通', '科技', ''),
            ('分析', '科技·分析', '分析'),
            ('分析', '科技 · 分析', '分析'),
            ('普通', '科技 · 专题', '专题'),
        ]:
            with self.subTest(kind=kind, kicker=old_kicker):
                text = kicker_text(article('story1', old_kicker, kind))
                self.assertNotIn('科技', text)
                if retained:
                    self.assertIn(retained, text)
                else:
                    self.assertEqual(text, '')

    def test_folio_retains_section_name(self):
        folio = copywrite.render_folio({'id': 'c1', 'label': 'C1 科技'}, date(2027, 1, 4), '一')
        self.assertIn('科技', folio)
        self.assertIn('C1', folio)

    def test_old_repeated_kickers_are_reported_per_story(self):
        def with_old_kicker(rendered, label):
            # Construct a previously composed page even if the new renderer
            # omits empty kicker elements entirely.
            rendered = re.sub(r'<p\s+class=["\']kicker["\'][^>]*>.*?</p>', '', rendered, count=1, flags=re.S)
            return rendered.replace('<header class="article-heading">',
                                    '<header class="article-heading"><p class="kicker">' + label + '</p>', 1)
        one = with_old_kicker(article('story1', '', '普通'), '科技')
        two = with_old_kicker(article('story2', '', '分析'), '科技 · 分析')
        folio = copywrite.render_folio({'id': 'c1', 'label': 'C1 科技'}, date(2027, 1, 4), '一')
        html = '<section class="page" id="c1">' + folio + '<div class="flow n2">' + one + two + '</div></section>'
        result = issue_quality.check_issue(html, {'story1': make_story('story1'), 'story2': make_story('story2', '分析')})
        for sid in ('story1', 'story2'):
            with self.subTest(story=sid):
                self.assertTrue(any(sid in err and any(term in err for term in ('版名', '栏目', '版别'))
                                    for err in result['errors']), result['errors'])


if __name__ == '__main__':
    unittest.main()
