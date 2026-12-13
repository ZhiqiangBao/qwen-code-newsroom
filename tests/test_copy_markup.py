"""Deterministic reader-view edits and preflight receipt regression tests."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import api
import catalog
import copy_review
import copywrite
import edition

STAMP = '2026-11-29'

def story():
    return {'id': 'story', 'title': '测试标题', 'line': '科技', 'kind': '普通',
            'sources': [{'id': 'src', 'name': '来源', 'url': 'https://example.org/a'}],
            'facts': [{'text': '测试事实', 'refs': [{'source': 'src', 'locator': '第一段', 'excerpt': '测试事实'}]}]}

class CopyMarkup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.story = story()
        self.draft = self.root / 'desk' / '稿件' / STAMP / 'story.md'; self.draft.parent.mkdir(parents=True)
        self.digest = edition.story_digest(self.story)
        self.body = '报道中的真实事实保持完整。' * 35
        self.head = f'---\nid: story\nkind: 普通\nline: 科技\nhed: 测试标题\nvia: original\nevidence_digest: {self.digest}\n---\n\n'

    def test_end_credit_keeps_source_but_excludes_internal_paragraph_numbers(self):
        raw = '甲。（来源：甲报，正文第1、2段）\r\n乙（来源：乙报，正文第4至7段）。\n丙。（来源：丙报，正文末段）'
        clean, changes = catalog.edit_reader_text(raw)
        self.assertEqual(clean, '甲。（来源：甲报）\r\n乙（来源：乙报）。\n丙。（来源：丙报）')
        self.assertEqual([e['code'] for e in changes], ['source_locator'] * 3)
        self.assertEqual(catalog.edit_reader_text(clean), (clean, []))
        for unchanged in ('正文第5段说明如下。', '“（来源：甲报，正文第1段）”是原话。',
                          '见（来源：甲报，正文第1段）和附表。', '（来源：甲报，正文第3段带有更正）'):
            self.assertEqual(catalog.edit_reader_text(unchanged), (unchanged, []))

    def test_safe_edits_preserve_words_links_data_and_explicit_examples(self):
        raw = '正文\n\n**发布时间与核心事实**\n\n模型 `nvidia/Nemotron-Labs-Image-30B-A3B` 发布，增长 20%。\n来源：[原文](https://example.org/a)'
        clean, changes = catalog.edit_reader_text(raw)
        self.assertNotIn('正文\n', clean)
        self.assertIn('发布时间与核心事实', clean)
        self.assertIn('nvidia/Nemotron-Labs-Image-30B-A3B', clean)
        self.assertIn('增长 20%', clean)
        self.assertIn('[原文](https://example.org/a)', clean)
        self.assertEqual(len(changes), 3)
        self.assertEqual(catalog.reader_copy_artifacts(clean), [])
        self.assertEqual(catalog.edit_reader_text('**正文**：\n报道事实')[0], '报道事实')
        for sample in ('Markdown 教程展示 `**加粗**` 的写法。',
                       '以下是 Markdown 语法示例：\n```markdown\n**正文**\n```',
                       '全文发布后，引发读者讨论。', '编辑备注被公开成为新闻的一部分。',
                       '数据背后的变化', '正文中的三项指标均有改善。'):
            with self.subTest(sample=sample): self.assertEqual(catalog.edit_reader_text(sample), (sample, []))

    def test_identical_attributions_are_bounded_and_preserve_quotes_and_sources(self):
        credit = '（据IT之家《一则实际报道标题》）'
        body = '\n\n'.join('段落内容' + str(i) + '。' + credit for i in range(5))
        clean, edits = catalog.edit_reader_text(body)
        self.assertEqual(clean.count(credit), 2)
        data = '\n\n'.join('数据内容' + str(i) + '。' + credit for i in range(4))
        self.assertEqual(catalog.edit_reader_text(data)[0].count(credit), 2)
        self.assertEqual(sum(x['code'] == 'repeated_attribution' for x in edits), 3)
        for i in range(5): self.assertIn('段落内容' + str(i), clean)
        two = '第一段。' + credit + '\n\n第二段。' + credit
        self.assertEqual(catalog.edit_reader_text(two), (two, []))
        mixed = ('首段。' + credit + '\n\n据其他媒体称，第二段。' + credit +
                 '\n\n他说“引语内容”。' + credit + '\n\n末段。' + credit)
        self.assertEqual(catalog.edit_reader_text(mixed), (mixed, []))
        multi = '（据新华社和路透社）'
        text = '\n\n'.join('正文内容。' + multi for _ in range(4))
        self.assertEqual(catalog.edit_reader_text(text), (text, []))
        different = '第一段。' + credit + '\n\n第二段。（据新华社）\n\n第三段。' + credit
        self.assertEqual(catalog.edit_reader_text(different), (different, []))

    def test_old_production_only_hard_issue_requires_independent_clean_review(self):
        credit = '（据IT之家《一则实际报道标题》）'
        body = '正文\n\n' + '\n\n'.join('第' + str(i) + '段报道事实内容充足。' + credit for i in range(5))
        self.draft.write_text(self.head + body, encoding='utf-8')
        entry = {'story': {'path': self.draft.relative_to(self.root).as_posix()}}
        target = copy_review._record_path(self.root, STAMP, 'story'); target.parent.mkdir(parents=True)
        old = {'id': 'story', 'date': STAMP, 'status': '硬伤', 'reviewer': 'test',
               'draft_sha256': hashlib.sha256(self.draft.read_bytes()).hexdigest(), 'evidence_digest': self.digest,
               'basis': '原件逐项已核。剩余硬伤：独立正文标签不得见报；同一条（据IT之家）在五段末重复，应合并署名。下一步：重新核稿。',
               'source_url': 'https://example.org/a', 'source_locator': '第一段'}
        def store(record): target.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        store(old)
        row = copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry)
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(row['review_status'], '待复核')
        self.assertTrue(row['reader_recheck_required'])
        self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['status'], '硬伤')
        mixed = {**old, 'basis': old['basis'].replace('同一条', '数字错误，且同一条')}
        store(mixed)
        row_mixed = copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry)
        self.assertEqual(row_mixed['review_status'], '硬伤')
        quoted = {**old, 'basis': old['basis'].replace('同一条', '『关键事实错误』以及同一条')}
        store(quoted)
        quoted_row = copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry)
        self.assertEqual(quoted_row['review_status'], '硬伤')
        two_body = '正文\n\n第一段事实内容充足。' + credit + '\n\n第二段事实内容充足。' + credit
        self.draft.write_text(self.head + two_body, encoding='utf-8')
        store({**old, 'draft_sha256': hashlib.sha256(self.draft.read_bytes()).hexdigest()})
        unresolved = copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry)
        self.assertEqual(unresolved['review_status'], '硬伤')
        self.draft.write_text(self.head + body, encoding='utf-8')
        store({**old, 'draft_sha256': 'f' * 64})
        stale = copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry)
        self.assertNotEqual(stale.get('review_status'), '待复核')
        store(old)
        self.assertEqual(self.draft.read_text(encoding='utf-8'), self.head + body)
        # New independent vote, not an automatic pass, binds the computed clean view.
        current = copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry)
        new = {'id': 'story', 'date': STAMP, 'status': '通过', 'reviewer': '独立复核',
               'draft_sha256': current['draft_sha256'], 'evidence_digest': self.digest,
               'basis': current['anchor'] + '，已逐项核验此稿来源和事实内容',
               'source_url': 'https://example.org/a', 'source_locator': '第一段'}
        with patch.object(edition, 'load_evidence', return_value={'story': self.story}), \
             patch('print_copy.write'):
            copy_review.save(self.root, STAMP, new)
        saved = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual(saved['reader_sha256'], current['reader_sha256'])
        after = copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry)
        self.assertEqual(after['status'], 'ready')
        invalid = {**new, 'reader_sha256': '0' * 64}
        with patch.object(edition, 'load_evidence', return_value={'story': self.story}), \
             self.assertRaises(ValueError): copy_review.save(self.root, STAMP, invalid)

    def test_instruction_fields_remain_and_block_pack_compose(self):
        for label in ('标题：本期新闻', '导语：这里是导语', '写作说明：应先描述背景',
                      '编辑备注：核实数字', 'hed: 泄漏标题', 'evidence_digest: abc123'):
            with self.subTest(label=label):
                self.assertEqual(catalog.edit_reader_text(label), (label, []))
                self.assertTrue(catalog.reader_copy_artifacts(label))
        raw = self.head + '编辑备注：需要删除\n\n' + self.body
        self.draft.write_text(raw, encoding='utf-8')
        with patch.object(edition, 'load_evidence', return_value={'story': self.story}):
            packed = copywrite.pack(self.root, STAMP)
            result = copywrite.compose(self.root, STAMP, {'pages': [{'id': 'a1', 'lead': 'story'}]})
        self.assertEqual(packed['items'], [])
        self.assertFalse(result['ok']); self.assertEqual(result['ids'], ['story'])
        self.assertEqual(self.draft.read_text(encoding='utf-8'), raw)

    def test_new_generated_safe_markup_needs_no_second_writer_call(self):
        bad = '**正文**\n\n**发布时间**\n\n' + self.body + '模型 `model-v1`。'
        response = {'ok': True, 'text': bad, 'route_key': 'route'}
        with patch.object(edition, 'load_evidence', return_value={'story': self.story}), \
             patch.object(copywrite, 'edition_quality_readonly', return_value={'items': [{'id': 'story'}]}), \
             patch.object(api, 'eligible_routes', return_value=['route']), \
             patch.object(api, 'complete', return_value=response) as writer:
            result = copywrite.write_copy(self.root, STAMP, 'story', '测试标题', '科技', '普通', '')
        self.assertTrue(result['ok'], result); self.assertEqual(writer.call_count, 1)
        content = self.draft.read_text(encoding='utf-8')
        self.assertNotIn('**正文**', content); self.assertIn('发布时间', content)
        self.assertNotIn('`model-v1`', content); self.assertIn('model-v1', content)
        original = self.draft.parent / '.copy-failures' / 'story.reader-original.json'
        archived = json.loads(original.read_text(encoding='utf-8'))
        self.assertEqual(archived['original_body'], bad)
        self.assertNotIn('prompt', archived)
        self.assertNotIn('original_text', archived)

    def test_old_safe_markup_requires_no_writer_and_original_stays_untouched(self):
        original = self.head + '**正文**\n\n**小标题**\n\n' + self.body
        self.draft.write_text(original, encoding='utf-8')
        initial = self.draft.read_bytes()
        with patch.object(edition, 'load_evidence', return_value={'story': self.story}), \
             patch.object(api, 'complete', side_effect=AssertionError('不得调用写手')) as writer:
            packed = copywrite.pack(self.root, STAMP)
            result = copywrite.write_copy(self.root, STAMP, 'story', '测试标题', '科技', '普通', '')
        self.assertEqual([x['id'] for x in packed['items']], ['story'])
        self.assertTrue(packed['quality']['items'][0]['ok'])
        self.assertTrue(result['ok'], result); writer.assert_not_called()
        self.assertEqual(self.draft.read_bytes(), initial)

    def test_single_review_receives_clean_text_but_summary_stays_light(self):
        original = self.head + '**正文**\n\n**小标题**\n\n' + self.body
        self.draft.write_text(original, encoding='utf-8')
        with patch.object(edition, 'load_evidence', return_value={'story': self.story}):
            single = copy_review.inputs(self.root, STAMP, 'story')
            summary = copy_review.inputs(self.root, STAMP, include_originals=False)
        row = single['drafts']['story']
        self.assertIn('小标题', row['reader_text'])
        self.assertNotIn('**', row['reader_text'])
        self.assertNotIn('正文', row['reader_text'].splitlines()[:1])
        self.assertEqual(row['reader_meta']['hed'], '测试标题')
        self.assertNotIn('reader_text', summary['drafts']['story'])
        self.assertNotIn('reader_meta', summary['drafts']['story'])
        self.assertEqual(self.draft.read_text(encoding='utf-8'), original)

    def test_same_hash_legacy_anchor_reused_only_with_real_text(self):
        def check(body, status='通过'):
            self.draft.write_text(self.head + body, encoding='utf-8')
            entry = {'story': {'path': self.draft.relative_to(self.root).as_posix()}}
            raw_anchor = ' '.join(body.split())[:12]
            record = {'id': 'story', 'date': STAMP, 'status': status, 'reviewer': 'test',
                      'draft_sha256': hashlib.sha256(self.draft.read_bytes()).hexdigest(),
                      'evidence_digest': self.digest, 'basis': raw_anchor + '，已经逐项核实原始报道材料',
                      'source_url': 'https://example.org/a', 'source_locator': '第一段'}
            target = copy_review._record_path(self.root, STAMP, 'story'); target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            return copy_review._detail(self.root, STAMP, 'story', {'story': self.story}, entry), record
        row, record = check('正文\n\n' + self.body)
        self.assertEqual(row['status'], 'ready')
        self.assertIn('legacy_anchor', row)
        with self.assertRaises(ValueError): copy_review.validate(record, STAMP, row)
        copy_review.validate(record, STAMP, row, allow_legacy_anchor=True)
        row, _ = check('正文开始\n\n**正文**\n\n' + self.body)
        self.assertEqual(row['status'], 'pending')
        row, _ = check('正文\n\n' + self.body, status='硬伤')
        self.assertEqual(row['status'], 'pending'); self.assertEqual(row['review_status'], '硬伤')

if __name__ == '__main__':
    unittest.main()
