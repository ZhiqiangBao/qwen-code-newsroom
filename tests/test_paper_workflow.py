"""Receipt and compose handoff checks for the uniform paper workflow."""
import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import copywrite
import desk
import draft_proof
import edition
import prelayout_measure
import publish
import scheduled_run

class PaperWorkflow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = self.root / 'layout'; self.folder.mkdir()
        self.png = self.folder / '01_A1.png'
        Image.new('RGB', (912, 1440), 'white').save(self.png)
        self.row = {'id': 'a1', 'page': self.png.name, 'px': [912, 1440],
                    'sha256': hashlib.sha256(self.png.read_bytes()).hexdigest(),
                    'natural_height_px': 1400, 'last_content_bottom_px': 1390, 'artificial_height': False}
        self.result = {'ok': True, 'errors': [], 'quality_version': 4, 'scale': 1,
                       'page_width_px': 912, 'paper_height_px': 1440, 'measure': [self.row]}
    def receipt(self):
        (self.folder / 'layout.json').write_text(json.dumps({'fingerprint': 'fp', 'result': self.result}), encoding='utf-8')
    def test_new_receipt_checks_natural_geometry_actual_png_and_artificial_padding(self):
        self.receipt(); publish._require_layout(self.folder, 'fp', ['a1'])
        for update in ({'natural_height_px': 1360}, {'last_content_bottom_px': 1450}, {'artificial_height': True}):
            with self.subTest(update=update):
                before = self.row.copy(); self.row.update(update); self.receipt()
                with self.assertRaises(ValueError): publish._require_layout(self.folder, 'fp', ['a1'])
                self.row.clear(); self.row.update(before)
        Image.new('RGB', (912, 1300), 'white').save(self.png)
        self.row['sha256'] = hashlib.sha256(self.png.read_bytes()).hexdigest()
        self.receipt()
        with self.assertRaisesRegex(ValueError, '实际尺寸'):
            publish._require_layout(self.folder, 'fp', ['a1'])
    def test_legacy_receipt_retains_old_paper_ratio(self):
        Image.new('RGB', (912, 1400), 'white').save(self.png)
        self.row.update(px=[912, 1400], sha256=hashlib.sha256(self.png.read_bytes()).hexdigest())
        self.result.pop('paper_height_px'); self.result['quality_version'] = 2
        self.receipt(); publish._require_layout(self.folder, 'fp', ['a1'], legacy=True)
    def test_pack_gives_one_size_plan_without_retrying_all_below_target_stories(self):
        packed = {'quality': {'ok': False, 'volume_only': True, 'body_chars': 17928,
                              'items': [{'id': 'a', 'ok': True}], 'pending_ids': ['a', 'b']},
                  'pagination': {'ok': False, 'revision_plan': {'revisions': [{'id': 'b'}]}},
                  'items': [{'id': 'a', 'hed': '标题', 'deck': '副题', 'chars': 800}],
                  'recovery': {'open_slots': []}, 'next': 'copy_lineup', 'continue': True,
                  'preflight': {'review_ids': ['a']}}
        summary = desk._pack_summary(packed)
        self.assertNotIn('next', summary)
        self.assertNotIn('deck', summary['items'][0])
        self.assertFalse(summary['quality']['ok'])
        self.assertEqual(summary['quality']['pending_ids'], [])
        self.assertEqual(summary['preflight']['review_ids'], ['a'])
        self.assertEqual(packed['quality']['pending_ids'], ['a', 'b'])
        self.assertEqual(packed['items'][0]['deck'], '副题')

    def test_preflight_queue_keeps_other_work_moving(self):
        rows = {'unchanged': {'status': 'ready'}, 'absent': {'status': 'pending'},
                'new': {'status': 'pending', 'draft_sha256': 'new'},
                'fix': {'status': 'pending', 'draft_sha256': 'fix', 'review_status': '硬伤'},
                'edited': {'status': 'pending', 'draft_sha256': 'edit', 'review_status': '待复核'}}
        with patch('copy_review.inputs', return_value={'drafts': rows}):
            pending = desk._preflight_queue(self.root, '2026-11-30')
        self.assertEqual(pending['review_ids'], ['new', 'edited'])
        self.assertEqual(pending['returned_ids'], ['fix'])
        self.assertEqual(pending['missing_ids'], ['absent'])
        with patch('copy_review.inputs', side_effect=ValueError('stale')):
            self.assertEqual(desk._preflight_queue(self.root, '2026-11-30')['status'], 'unknown')

    def test_compose_returns_page_feedback_without_destroying_html(self):
        html = self.root / '2026-11-30.html'; html.write_text('原样内容', encoding='utf-8')
        page = {'id': 'a1', 'paper_errors': ['[长卷] 太长'], 'natural_height_px': 1600,
                'remaining_lines': -6, 'figures': []}
        with patch.object(edition, 'require_current_layout'), \
             patch.object(copywrite, 'compose', return_value={'ok': True, 'html': html.name}), \
             patch.object(prelayout_measure, 'measure', return_value={'ok': True, 'pages': [page]}):
            result = desk.cmd_compose(SimpleNamespace(root=self.root, date='2026-11-30'))
        self.assertFalse(result['ok'])
        self.assertEqual(result['page_feedback'][0]['id'], 'a1')
        self.assertEqual(html.read_text(encoding='utf-8'), '原样内容')
    def test_compose_emits_paper_frame_and_single_page_can_be_split(self):
        import review
        stamp = '2026-11-30'
        folder = self.root / 'desk' / '稿件' / stamp
        folder.mkdir(parents=True)
        draft = folder / 'story.md'
        draft.write_text('---\nid: story\nkind: 普通\nevidence_digest: digest\nhed: 样例\n---\n\n正文内容', encoding='utf-8')
        stories = {'story': {'id': 'story', 'kind': '普通'}}
        packed = {'items': [{'id': 'story', 'path': draft.relative_to(self.root).as_posix()}], 'n': 1, 'total_chars': 4}
        lineup = {'pages': [{'id': 'a1', 'lead': 'story', 'articles': [], 'shorts': []}], 'figures': []}
        print_record = {'meta': {'hed': '样例'}, 'paragraphs': ['样例段落'], 'figures': [], 'sources': []}
        with patch.object(edition, 'load_evidence', return_value=stories), \
             patch('print_copy.read', return_value=print_record), \
             patch.object(edition, 'story_digest', return_value='digest'), \
             patch.object(edition, 'check_headline'), patch.object(copywrite, 'pack', return_value=packed), \
             patch.object(copywrite, 'render_mast', return_value='<header class="mast">刊头</header>'), \
             patch.object(copywrite, 'render_foot', return_value='<footer>版尾</footer>'), \
             patch.object(copywrite, 'render_article', return_value='<article data-story-id="story"><p>正文</p></article>'):
            result = copywrite.compose(self.root, stamp, lineup)
        self.assertTrue(result['ok'], result)
        path = self.root / result['html']; document = path.read_text(encoding='utf-8')
        self.assertIn('href="css/paper-frame.css"', document)
        self.assertIn('<div class="paper-frame"><section class="page"', document)
        self.assertEqual([sid for sid, _ in review.split_pages(document, path, 912, '#f4f1ea')], ['a1'])

    def test_new_paper_css_is_packaged_without_touching_old_html(self):
        css_dir = self.root / 'css'; css_dir.mkdir()
        source = Path(__file__).resolve().parents[1] / 'css' / 'paper-frame.css'
        (css_dir / 'paper-frame.css').write_bytes(source.read_bytes())
        original = '<html><head><link rel="stylesheet" href="css/paper-frame.css"></head><body><div class="paper-frame"><section class="page" id="a1">文本</section></div></body></html>'
        packed, assets = publish._package(self.root, '2026-11-30', original)
        self.assertIn('class="paper-frame"', packed)
        self.assertTrue(any(b'.paper-frame' in data for data in assets.values()))
        old = '<html><head></head><body><section class="page" id="a1">旧刊</section></body></html>'
        self.assertEqual(publish._package(self.root, '2026-11-23', old)[0], old)

    def test_scheduler_sends_failed_compose_feedback_to_makeup(self):
        journal = SimpleNamespace(path=self.root, record=lambda *args, **kwargs: None)
        result = {'ok': False, 'html': '2026-11-30.html', 'errors': ['a1: [长卷] 超出'],
                  'page_feedback': [{'id': 'a1', 'remaining_lines': -6}]}
        with patch.object(scheduled_run, 'command', return_value=(1, self.root / 'out', self.root / 'err')), \
             patch.object(scheduled_run, 'last_record', return_value=result), \
             patch.object(draft_proof, 'save', return_value={'path': 'preview'}):
            stage, reason = scheduled_run.finish_saved_layout(journal, '2026-11-30', 1, time.monotonic() + 60)
        self.assertEqual(stage, 'makeup')
        self.assertIn('a1', reason)
        self.assertIn('remaining_lines', reason)

if __name__ == '__main__':
    unittest.main()
