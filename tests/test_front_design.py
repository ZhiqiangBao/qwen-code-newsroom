"""A1 hierarchy through composition, offline packaging and real Edge layout."""
import html
import hashlib
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / '.qwen' / 'tools'))
import copywrite
import edition
import publish
import review


class FrontPageDesign(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.edge = review.find_edge()
        except FileNotFoundError as exc:
            raise unittest.SkipTest(str(exc))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stamp = '2026-11-30'
        (self.root / 'css').mkdir()
        for name in ('front-page.css', 'paper-frame.css'):
            shutil.copyfile(PROJECT / 'css' / name, self.root / 'css' / name)
        base = (PROJECT / 'css' / 'site.css').read_text(encoding='utf-8-sig')
        base = re.sub(r'@import[^;]+;', '', base)
        (self.root / 'css' / 'site.css').write_text(base, encoding='utf-8')
        self.copy = {
            'lead': '头条正文逐项交代已核对的事件及来源。' * 30,
            'second': '第二篇正文介绍同一刊期内的另一条报道。' * 18,
            'inner': '内页报道正文继续保持原有的排版方式。' * 15,
            'inner2': '另一篇内页报道保留既有标题和正文。' * 12,
        }
        self.stories = {}
        self.items = []
        folder = self.root / 'desk' / '稿件' / self.stamp
        folder.mkdir(parents=True)
        for sid, body in self.copy.items():
            self.stories[sid] = {'id': sid, 'kind': '普通', 'line': '科技',
                                 'sources': [{'id': 's1', 'name': '资料', 'url': 'https://example.org/article'}],
                                 'facts': [{'text': '版面测试', 'refs': [{'source': 's1', 'locator': '第一段'}]}]}
            path = folder / f'{sid}.md'
            path.write_text(f'---\nid: {sid}\nline: 科技\nkind: 普通\nhed: {sid} 标题文字\nevidence_digest: digest\n---\n\n{body}\n', encoding='utf-8')
            receipts = self.root / 'desk' / '校对' / self.stamp / '稿件预审'
            receipts.mkdir(parents=True, exist_ok=True)
            receipt = {'date': self.stamp, 'id': sid, 'status': '通过', 'reviewer': '排版测试夹具',
                       'draft_sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'evidence_digest': 'digest',
                       'source_url': 'https://example.org/article', 'source_locator': '第一段',
                       'basis': body[:12] + ' 版面测试使用固定正文观察标题层级和栏宽。'}
            (receipts / (sid + '.json')).write_text(json.dumps(receipt, ensure_ascii=False), encoding='utf-8')
            self.items.append({'id': sid, 'path': path.relative_to(self.root).as_posix()})

    def compose(self, pair, issue_css):
        if issue_css:
            folder = self.root / 'desk' / '版式'
            folder.mkdir(parents=True, exist_ok=True)
            css = (self.root / 'css' / 'site.css').read_text(encoding='utf-8')
            (folder / f'{self.stamp}.css').write_text(css + '\n/* issue style */', encoding='utf-8')
        pages = [{'id': 'a1', 'label': 'A1 头版', 'lead': 'lead', 'flow': 'n2',
                  'articles': ['second'] if pair else [], 'shorts': []},
                 {'id': 'c1', 'label': 'C1 科技', 'lead': 'inner', 'flow': 'n2',
                  'articles': ['inner2'], 'shorts': []}]
        used = {'lead', 'inner', 'inner2'} | ({'second'} if pair else set())
        packed = {'items': [x for x in self.items if x['id'] in used],
                  'n': len(used), 'total_chars': 18000}
        with patch.object(edition, 'load_evidence', return_value={k: self.stories[k] for k in used}), \
             patch.object(edition, 'story_digest', return_value='digest'), \
             patch.object(edition, 'check_headline'), patch.object(copywrite, 'pack', return_value=packed):
            result = copywrite.compose(self.root, self.stamp, {'pages': pages, 'figures': []})
        self.assertTrue(result['ok'], result)
        return self.root / f'{self.stamp}.html'

    def measure(self, source):
        script = '''<script>addEventListener('load',()=>{
const collect=id=>{let p=document.querySelector('#'+id),a=[...p.querySelectorAll('.flow > article')],
h=a.map(x=>x.querySelector('.hed')),r=x=>{let q=x.getBoundingClientRect();return {width:q.width,height:q.height}};
return {headings:h.map(x=>({rect:r(x),size:parseFloat(getComputedStyle(x).fontSize)})),
head:r(a[0].querySelector('.article-heading')),
secondBorder:a[1]?parseFloat(getComputedStyle(a[1]).borderTopWidth):null,
bodies:a.map(x=>[...x.querySelectorAll(':scope > p:not(.article-sources)')].map(y=>y.textContent).join(''))}};
document.body.setAttribute('data-result',JSON.stringify({front:collect('a1'),inner:collect('c1')}));});</script>'''
        probe = self.root / 'measure.html'
        probe.write_text(source.read_text(encoding='utf-8').replace('</body>', script + '</body>'), encoding='utf-8')
        output = review.run_edge([str(self.edge), '--headless=new', '--disable-gpu', '--hide-scrollbars',
            '--no-first-run', '--disable-extensions', '--allow-file-access-from-files',
            f'--user-data-dir={self.root / "edge-profile"}', '--virtual-time-budget=10000',
            '--window-size=912,3600', '--dump-dom', probe.resolve().as_uri()],
            check=False, capture_output=True, timeout=50)
        self.assertEqual(output.returncode, 0, output.stderr.decode(errors='replace')[-1000:])
        match = re.search(r'data-result="([^"]*)"', output.stdout.decode('utf-8', errors='replace'))
        self.assertIsNotNone(match)
        return json.loads(html.unescape(match.group(1)))

    def test_two_story_hierarchy_and_offline_packaging_with_issue_style(self):
        source = self.compose(pair=True, issue_css=True)
        raw = source.read_text(encoding='utf-8')
        self.assertLess(raw.index(f'desk/版式/{self.stamp}.css'), raw.index('css/front-page.css'))
        packaged, assets = publish._package(self.root, self.stamp, raw)
        self.assertNotIn('css/front-page.css', packaged)
        self.assertIn((self.root / 'css' / 'front-page.css').read_bytes(), assets.values())
        metrics = self.measure(source)
        front, inner = metrics['front'], metrics['inner']
        self.assertGreater(front['head']['width'], inner['head']['width'] * 1.8)
        self.assertGreater(front['headings'][0]['size'], front['headings'][1]['size'])
        self.assertGreater(front['secondBorder'], 0)
        self.assertEqual(inner['secondBorder'], 0)
        self.assertEqual(front['bodies'], [self.copy['lead'], self.copy['second']])
        self.assertEqual(inner['bodies'], [self.copy['inner'], self.copy['inner2']])
        review.screenshot(self.edge, source, self.root / 'front.png', 912, 1)
        self.assertTrue((self.root / 'front.png').is_file())

    def test_single_lead_uses_same_hierarchy_without_new_content(self):
        source = self.compose(pair=False, issue_css=False)
        metrics = self.measure(source)
        self.assertGreater(metrics['front']['head']['width'], metrics['inner']['head']['width'] * 1.8)
        self.assertIsNone(metrics['front']['secondBorder'])
        self.assertEqual(metrics['front']['bodies'], [self.copy['lead']])
        self.assertEqual(metrics['inner']['secondBorder'], 0)
        review.screenshot(self.edge, source, self.root / 'single.png', 912, 1)
        self.assertTrue((self.root / 'single.png').is_file())


if __name__ == '__main__':
    unittest.main()
