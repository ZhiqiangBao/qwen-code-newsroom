"""Run: python -m unittest discover -s tests -p test_print_copy.py -v"""
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import catalog
import copy_review
import edition
import print_copy


class PrintCopy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stamp, self.sid = '2027-01-04', 'story1'
        self.story = {'id': self.sid, 'line': '科技', 'kind': '普通', 'title': '测试稿',
                      'sources': [{'id': 's1', 'name': '来源', 'url': 'https://example.com/a'}],
                      'facts': [{'text': '经过核对的事实', 'refs': [{'source': 's1', 'locator': '第一段', 'excerpt': '经过核对'}]}]}
        self.draft = self.root / 'desk' / '稿件' / self.stamp / (self.sid + '.md')
        self.draft.parent.mkdir(parents=True)
        self.body = '**正文**\n\n经过核对的事实说明了事件。\n\n**背景分析**\n\n技术名称 `model-v1` 来自资料。\n'
        self.write_draft(self.body)
        self.sign()

    def write_draft(self, body):
        front = (f'---\nid: {self.sid}\nline: 科技\nkind: 普通\nhed: 测试标题\ndeck: 测试导语\nby: 本报\n'
                 f'evidence_digest: {edition.story_digest(self.story)}\n---\n')
        self.draft.write_text(front + body, encoding='utf-8')

    def sign(self, status='通过', anchor=None):
        text, _ = catalog.edit_reader_text(self.body)
        anchor = anchor or re.sub(r'\s+', ' ', text).strip()[:12]
        record = {'date': self.stamp, 'id': self.sid, 'draft_sha256': hashlib.sha256(self.draft.read_bytes()).hexdigest(),
                  'evidence_digest': edition.story_digest(self.story), 'reviewer': '测试核稿工位', 'status': status,
                  'basis': anchor + ' 已核对具体数字及对应日期和来源说法',
                  'source_url': 'https://example.com/a', 'source_locator': '第一段'}
        dest = copy_review._record_path(self.root, self.stamp, self.sid)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        return dest

    def read(self, figures=None):
        return print_copy.read(self.root, self.stamp, self.sid, self.story, figures=figures)

    def test_migration_keeps_original_and_creates_readable_stable_meta(self):
        before = self.draft.read_bytes()
        package = self.read()
        self.assertEqual(self.draft.read_bytes(), before)
        self.assertEqual(package['meta']['hed'], '测试标题')
        self.assertEqual(package['meta']['line'], '科技')
        self.assertEqual(package['meta']['deck'], '测试导语')
        self.assertEqual(package['meta']['by'], '本报')
        self.assertEqual(package['paragraphs'], ['经过核对的事实说明了事件。', '背景分析', '技术名称 model-v1 来自资料。'])
        self.assertEqual(package['sources'], self.story['sources'])
        clean = '\n\n'.join(package['paragraphs'])
        self.assertEqual(package['meta']['body_chars'], catalog.count_chars(clean))
        self.assertEqual(package['meta']['paragraph_count'], len(package['paragraphs']))
        self.assertNotIn('body_han', package['meta'])
        self.assertNotIn('table_rows', package['meta'])
        self.assertNotIn('table_columns', package['meta'])
        self.assertNotIn('**正文**', json.dumps(package, ensure_ascii=False))
        self.assertNotIn('`model-v1`', json.dumps(package, ensure_ascii=False))
        self.assertNotIn('table', package)
        self.assertEqual(self.read()['fingerprint'], package['fingerprint'])
        self.assertEqual(len(list((self.draft.parent / '.print').iterdir())), 1)

    def test_legacy_v1_metrics_upgrade_preserves_verified_content(self):
        self.read()
        path = self.draft.parent / '.print' / (self.sid + '.json')
        current = json.loads(path.read_text(encoding='utf-8'))
        previous = json.loads(json.dumps(current, ensure_ascii=False))
        previous['meta'].pop('body_chars')
        previous['meta'].pop('paragraph_count')
        previous.pop('fingerprint')
        previous['fingerprint'] = hashlib.sha256(json.dumps(previous, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
        path.write_text(json.dumps(previous, ensure_ascii=False), encoding='utf-8')
        new = self.read()
        disk = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(disk, current)
        self.assertEqual(new['meta']['body_chars'], catalog.count_chars('\n\n'.join(new['paragraphs'])))
        self.assertEqual(new['meta']['paragraph_count'], 3)
        self.assertEqual(len(list(path.parent.iterdir())), 1)
        # Explicit single-story re-pack supports the same safe migration.
        path.write_text(json.dumps(previous, ensure_ascii=False), encoding='utf-8')
        print_copy.write(self.root, self.stamp, self.sid, self.story)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), current)

    def test_legacy_tampering_is_never_upgraded(self):
        self.read()
        path = self.draft.parent / '.print' / (self.sid + '.json')
        old = json.loads(path.read_text(encoding='utf-8'))
        old['meta'].pop('body_chars')
        old['meta'].pop('paragraph_count')
        for forged in ('hash', 'content', 'binding'):
            altered = json.loads(json.dumps(old, ensure_ascii=False))
            if forged == 'hash':
                altered['fingerprint'] = '0' * 64
            else:
                if forged == 'content':
                    altered['paragraphs'][0] = '经过篡改的内容。'
                else:
                    altered['draft_sha256'] = 'f' * 64
                altered.pop('fingerprint')
                altered['fingerprint'] = hashlib.sha256(json.dumps(altered, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
            path.write_text(json.dumps(altered, ensure_ascii=False), encoding='utf-8')
            before = path.read_bytes()
            with self.subTest(forged=forged), self.assertRaises(ValueError):
                self.read()
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(ValueError):
                print_copy.write(self.root, self.stamp, self.sid, self.story)
            self.assertEqual(path.read_bytes(), before)

    def test_unreviewed_or_stale_draft_rejected(self):
        receipt = copy_review._record_path(self.root, self.stamp, self.sid)
        receipt.unlink()
        with self.assertRaisesRegex(ValueError, '预审'):
            self.read()
        self.sign(status='硬伤')
        with self.assertRaisesRegex(ValueError, '预审'):
            self.read()
        self.sign()
        self.draft.write_text(self.draft.read_text(encoding='utf-8') + '\n新内容。', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '预审'):
            self.read()

    def test_tampering_and_forged_fingerprint_are_not_overwritten(self):
        self.read()
        path = self.draft.parent / '.print' / (self.sid + '.json')
        data = json.loads(path.read_text(encoding='utf-8'))
        data['paragraphs'][0] = '伪造成稿。'
        core = {k: v for k, v in data.items() if k != 'fingerprint'}
        data['fingerprint'] = print_copy._digest(core)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.read()
        with self.assertRaisesRegex(ValueError, '拒绝覆盖'):
            print_copy.write(self.root, self.stamp, self.sid, self.story)
        self.assertEqual(path.read_bytes(), original)

    def test_legacy_anchor_must_include_real_content(self):
        self.sign(anchor='**正文**')
        with self.assertRaisesRegex(ValueError, '预审'):
            self.read()
        self.body = '**经过核对事实**后续说明。\n\n第二段说明背景。'
        self.write_draft(self.body)
        self.sign(anchor=re.sub(r'\s+', ' ', self.body).strip()[:12])
        self.assertTrue(self.read()['fingerprint'])

    def test_image_binding_and_dimensions(self):
        image = Image.new('RGB', (160, 100), 'white')
        ImageDraw.Draw(image).rectangle((10, 10, 80, 80), fill='black')
        path = self.root / 'img' / 'a.png'
        path.parent.mkdir()
        image.save(path)
        figure = {'id': 'fig1', 'article': self.sid, 'src': 'img/a.png', 'alt': '示意画面',
                  'cap': '**资料画面**', 'class': 'wrap'}
        package = self.read(figures=[figure])
        self.assertEqual(package['figures'][0]['cap'], '资料画面')
        self.assertEqual(package['figures'][0]['width_px'], 160)
        self.assertEqual(package['figures'][0]['review_status'], '待核图')
        with self.assertRaisesRegex(ValueError, '尺寸'):
            self.read(figures=[{**figure, 'width_px': 10}])
        with self.assertRaisesRegex(ValueError, '本稿'):
            self.read(figures=[{**figure, 'article': 'another'}])
        with self.assertRaisesRegex(ValueError, '路径'):
            self.read(figures=[{**figure, 'src': '../outside.png'}])

    def test_table_is_structured_and_bound(self):
        # A new evidence version needs a matching draft and a new real preflight.
        self.story['table'] = {'caption': '指标', 'columns': ['项目', '数值'],
                               'rows': [{'cells': ['样本', '1'], 'fact': 1}]}
        self.write_draft(self.body)
        self.sign()
        self.assertEqual(self.read()['table'], self.story['table'])


if __name__ == '__main__':
    unittest.main()
