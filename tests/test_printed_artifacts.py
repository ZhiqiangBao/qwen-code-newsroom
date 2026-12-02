"""The actual A1/B2 failure shapes, from returned copy to reader-facing HTML."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import catalog
import copy_review
import copywrite
import issue_quality
import print_copy
import test_copy_review as fixtures


class PrintedArtifacts(unittest.TestCase):
    def test_original_proof_reports_page_story_and_visible_text(self):
        document = ('<section class="page" id="a1"><article data-story-id="lead">'
                    '<p class="lede">**正文**</p></article></section>'
                    '<section class="page" id="b2"><article data-story-id="audit"><p>正文</p></article>'
                    '<article data-story-id="model"><p>**发布时间与核心事实**</p>'
                    '<p>据模型卡 <span>&#96;nvidia/Nemotron-Labs-Image-30B-A3B&#96;</span> 显示。</p></article></section>')
        findings = issue_quality.check_issue(document, {})['copy_artifacts']
        self.assertEqual([(item['page'], item['id'], item['code']) for item in findings],
                         [('a1', 'lead', 'body_label'), ('b2', 'audit', 'body_label'),
                          ('b2', 'model', 'raw_markdown'), ('b2', 'model', 'raw_markdown')])

    def test_editor_removes_markup_before_structured_copy_is_printed(self):
        fixture = fixtures.CopyPreflight()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        sid = 'one'
        path = fixture.root / 'desk' / '稿件' / fixtures.STAMP / (sid + '.md')
        original = path.read_text(encoding='utf-8').replace('这是one', '**正文**\n\n这是one')
        original += '\n\n**发布时间与核心事实**\n\n据模型卡 `nvidia/Nemotron-Labs-Image-30B-A3B` 显示。\n'
        path.write_text(original, encoding='utf-8')
        vote = fixture.receipt(sid)
        copy_review.save(fixture.root, fixtures.STAMP, vote)
        record = print_copy.read(fixture.root, fixtures.STAMP, sid, fixture.stories[sid])
        html = copywrite.render_article(record['meta'], record['paragraphs'], record)
        result = issue_quality.read_issue('<section class="page" id="b2">' + html + '</section>')
        self.assertEqual(result.copy_artifacts, [])
        self.assertIn('发布时间与核心事实', record['paragraphs'])
        self.assertIn('据模型卡 nvidia/Nemotron-Labs-Image-30B-A3B 显示。', record['paragraphs'])
        self.assertEqual(path.read_text(encoding='utf-8'), original)
        self.assertEqual(catalog.edit_reader_text('合同正文规定交付期限。')[0], '合同正文规定交付期限。')
