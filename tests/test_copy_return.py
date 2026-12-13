"""Offline tests of the original-writer revision and recovery workflow."""
import sys
import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import api
import copywrite
import edition
import revision

STAMP = '2026-11-29'

def sample():
    return {'id': 'sample', 'title': '测试标题', 'line': '科技', 'kind': '普通',
            'sources': [{'id': 'src', 'name': '测试来源', 'url': 'https://example.org/a'}],
            'facts': [{'text': '用于验证流程的事实', 'refs': [
                {'source': 'src', 'locator': '第一段', 'excerpt': '用于验证流程的事实'}]}]}

class CopyReturn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.story = sample()
        self.stack = [patch.object(edition, 'load_evidence', return_value={'sample': self.story}),
                      patch.object(copywrite, 'edition_quality_readonly', return_value={'items': [{'id': 'sample'}]}),
                      patch.object(api, 'eligible_routes', return_value=['original', 'other'])]
        for patcher in self.stack:
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self):
        s = self.story
        return copywrite.write_copy(self.root, STAMP, s['id'], s['title'], s['line'], s['kind'], '')

    def response(self, text):
        return {'ok': True, 'text': text, 'route_key': 'original'}

    def assert_original_return(self, call, first):
        messages = call.args[0]
        self.assertTrue(any(x['role'] == 'assistant' and x['content'] == first for x in messages))
        self.assertTrue(any(x['role'] == 'user' and '不足' in x['content'] for x in messages))
        self.assertEqual(call.kwargs.get('exclude_routes'), {'other'})

    def test_bad_first_draft_returns_to_original_and_fixed_copy_passes(self):
        first = '初稿长度不够。'
        with patch.object(api, 'complete', side_effect=[self.response(first), self.response('合格正文内容。' * 70)]) as writer:
            result = self.write()
        self.assertTrue(result['ok'], result)
        self.assert_original_return(writer.call_args_list[1], first)
        self.assertTrue((self.root / result['path']).is_file())

    def test_revised_copy_failure_is_the_only_replacement_trigger(self):
        first, revised = '初稿长度不够。', '修回正文仍然太短。'
        with patch.object(api, 'complete', side_effect=[self.response(first), self.response(revised)]) as writer:
            result = self.write()
        self.assertFalse(result['ok'])
        self.assertEqual(result['code'], 'replace_story')
        self.assertTrue(result['revision_failed'])
        self.assertEqual(result['quality']['body_chars'], copywrite.count_chars(revised))
        archived = self.root / 'desk' / '稿件' / STAMP / '.copy-failures' / 'sample.rejected.json'
        self.assertEqual(json.loads(archived.read_text(encoding='utf8'))['body'], revised)
        self.assertFalse((archived.parent.parent / 'sample.md').exists())
        self.assert_original_return(writer.call_args_list[1], first)

    def test_revision_identifies_added_facts_and_net_space(self):
        old = self.story['facts'][0]
        self.story['facts'].append(dict(old, text='新增事实'))
        with patch.object(api, 'complete', return_value=self.response('文' * 520)) as writer:
            result = copywrite._draft_story(self.root, self.story, minimum_chars=500, maximum_chars=600,
                                            prior_body='文' * 461, prior_facts={old['text']})
        self.assertTrue(result['ok'], result)
        prompt = writer.call_args.args[0][-1]['content']
        self.assertIn('净增 39–139 字', prompt)
        self.assertIn('新增事实编号 2，', prompt)

    def test_long_copy_uses_inner_page_count_including_words_and_numbers(self):
        import lineup_recovery
        story = dict(self.story, kind='分析', target_chars=2700)
        body = '甲' * 900 + '\n\n' + '乙' * 900 + '\n\n' + '丙' * 411 + ' AI 42' * 151
        with patch.object(api, 'complete', return_value=self.response(body)) as writer:
            result = copywrite._draft_story(self.root, story)
        self.assertTrue(result['ok'], result)
        self.assertEqual(writer.call_count, 1)
        quality = lineup_recovery._draft_check(story, result['draft'])
        self.assertEqual((quality['han'], quality['body_chars']), (2211, 2513))
        slot = {'kind': '分析', 'requires_heavy': True, 'requires_draft': True}
        self.assertTrue(lineup_recovery._eligible(slot, {'story': story, 'draft': result['draft'],
                                                        'draft_quality': quality}))
        path = self.root / 'sample.md'
        path.write_text(result['draft'], encoding='utf8')
        packed = copywrite._edition_quality(self.root, {'sample': story}, [{'id': 'sample', 'path': path.name}])
        self.assertEqual(packed['heavy_ids'], ['sample'])
        self.assertNotIn('sample', packed['pending_ids'])
        for size, ok in [(2199, False), (2200, True), (2800, True), (2801, False)]:
            self.assertEqual(copywrite._body_quality(story, '文' * size)['ok'], ok, size)

    def test_targeted_withdrawal_resumes_issue_without_retrying_rejected_id(self):
        import desk
        import lineup_recovery
        from types import SimpleNamespace
        args = SimpleNamespace(root=self.root, date=STAMP, lineup=True, ids='withdrawn')
        packed = copywrite.pack(self.root, STAMP)
        failed = {'ok': False, 'continue': False, 'replacement_requests': [
            {'id': 'withdrawn', 'reason': '修回仍不合格'}]}
        state = {'open_slots': [{'kind': '分析'}], 'changed': False}
        with patch.object(copywrite, 'copy_materials', return_value=failed), \
             patch.object(lineup_recovery, 'withdraw', return_value={}), \
             patch.object(lineup_recovery, 'status', return_value=state), \
             patch.object(lineup_recovery, 'reconcile', return_value=state):
            result = desk.cmd_copy(args)
        self.assertTrue(result['continue'])
        self.assertEqual(result['ready_ids'], ['sample'])
        self.assertEqual(result['next'], f'copy_lineup(date="{STAMP}", from_materials=true, ids="sample")')
        with patch.object(copywrite, 'write_reserve_copy', return_value={'code': 'replace_story'}), \
             patch.object(lineup_recovery, 'decline_exhausted'), \
             patch.object(lineup_recovery, 'status', return_value=state):
            reserve = desk._write_reserve(self.root, STAMP, 'withdrawn')
        self.assertEqual(reserve['next'], result['next'])
        with patch.object(api, 'complete', return_value=self.response('完成这条新闻。' * 90)):
            completed = copywrite.copy_materials(self.root, STAMP)
        self.assertEqual(completed['items'][0]['id'], 'sample')
        self.assertTrue(completed['items'][0]['ok'])
        copywrite.resume_lineup(self.root, STAMP, result, copywrite.pack(self.root, STAMP))
        self.assertFalse(result['continue'])
        self.assertNotIn('next', result)

    def test_mixed_text_full_issue_passes_only_with_dedicated_two_column_page(self):
        import issue_quality
        pages, stories = [], {}
        ids = ['a1', 'b1', 'b2', 'c1', 'c2', 'd1', 'd2', 'f1']
        nav = '<nav class="nav">' + ''.join(f'<a href="#{pid}">{pid}</a>' for pid in ids) + '</nav>'
        for pid in ids:
            stories[pid] = {'kind': '分析' if pid == 'b1' else '普通',
                            'line': issue_quality.PAGE_LINES.get(pid[0], '科技')}
            text = '文' * (1000 if pid == 'a1' else 2450)
            if pid == 'b1':
                text = '稿' * 2211 + ' AI 42' * 151
            fig = (f'<figure data-figure-id="fig-{pid}" data-image-kind="generated-illustration" '
                   'data-image-origin="测试"><img src="photo.jpg" alt="图"><figcaption>'
                   '人工智能生成／本报制图</figcaption></figure>') if pid in ('c1', 'd1') else ''
            pages.append(f'<section class="page" id="{pid}"><header class="folio"></header>'
                         f'<div class="flow n2"><article data-story-id="{pid}">'
                         f'<p class="lede">{text}</p>{fig}</article></div></section>')
        html = nav + ''.join(pages)
        result = issue_quality.check_issue(html, stories)
        self.assertTrue(result['ok'], result['errors'])
        self.assertEqual(result['heavy'][0]['body_chars'], 2513)
        self.assertFalse(issue_quality.check_issue(html.replace('flow n2', 'flow n3', 2), stories)['heavy'])

    def test_editor_can_reassign_only_a_legacy_length_rejection(self):
        import desk
        import lineup_recovery
        import source_archive
        story = dict(self.story, kind='分析', target_chars=2700, event_date='2026-11-27',
                     risk='normal', question='问题', baseline='基准', limit='边界')
        story['sources'] = [dict(id=k, origin=k, name=k, kind='primary', published_at='2026-11-27',
                                 url=f'https://example.org/{k}') for k in ('one', 'two')]
        story['facts'] = [dict(text=k, refs=[dict(source=k, locator='正文', excerpt=k)]) for k in ('one', 'two')]
        reason = '重稿正文 2211 个汉字，不足 2500 个汉字'
        old = {'story': story, 'reason': reason}
        self.assertFalse(lineup_recovery.legacy_length_only(dict(old, reason=reason + '；缺少来源')))
        state = {'withdrawn': {'prior': {'story': {'id': 'prior', 'kind': '分析'}}},
                 'open_slots': [{'kind': '分析', 'line': '科技', 'withdrawn_id': 'prior',
                                 'requires_heavy': True, 'requires_draft': True}],
                 'reserves': {}, 'declined_reserves': {'sample': old}}
        edition._write_evidence_document(self.root, STAMP, {'date': STAMP, 'stories': [], 'recovery': state})
        ticket = self.root / 'desk' / '稿件' / STAMP / '.copy-failures' / 'sample.assignment.json'
        ticket.parent.mkdir(parents=True)
        ticket.write_text(json.dumps(dict(attempts=2, revision_failed=True, last_error=reason)), encoding='utf8')
        self.assertIn('sample', lineup_recovery.status(self.root, STAMP)['declined_reserves'])
        with patch.object(source_archive, 'require_collected_sources') as sources, \
             patch.object(api, 'complete', return_value=self.response('\n\n'.join(['甲'*800, '乙'*800, '丙'*800]))):
            result = desk._write_reserve(self.root, STAMP, 'sample')
        sources.assert_called_once()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['replacement_id'], 'sample')
        self.assertEqual(result['open_slots'], [])
        self.assertTrue((ticket.parent.parent / 'sample.md').is_file())
        saved = edition._read_evidence_document(self.root, STAMP)
        self.assertEqual(saved['recovery']['withdrawn']['prior']['previous_length_rejection'], reason)

    def test_model_header_needs_a_clear_boundary_before_repair(self):
        text = '---\nkicker: 科技\nhed: 题目\ndeck: 导语\n\n\n内容。'
        meta, body = copywrite.parse_front(copywrite._writer_text(text))
        self.assertEqual((meta['hed'], body), ('题目', '内容。'))
        for invalid in ('---\nhed: 题目\n不明文字\n\n内容。', '---\nhed: 题目\nhed: 另一个\n\n内容。'):
            self.assertEqual(copywrite._writer_text(invalid), invalid)

    def test_short_long_form_returns_to_original_in_evidence_groups(self):
        story = dict(self.story, kind='分析', target_chars=2500)
        story['sources'] = [dict(id=key, name=key, url='https://example.org/'+key) for key in ('one', 'two')]
        story['facts'] = [{'text': ch * 90, 'refs': [{'source': 'one' if i % 2 else 'two',
                           'locator': str(i), 'excerpt': ch * 12}]} for i, ch in enumerate('甲乙丙丁戊己庚辛壬癸子丑')]
        first = self.response('原稿。\n\n数据。\n\n比较。')
        answers = [first] + [dict(self.response(ch * 800), via='original') for ch in '甲乙丙']
        with patch.object(api, 'complete', side_effect=answers) as writer:
            result = copywrite._draft_story(self.root, story)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['quality']['body_chars'], 2400)
        self.assertEqual(result['via'], 'original')
        self.assertEqual(result['writer_receipt']['method'], 'segmented_evidence_revision')
        self.assertEqual(writer.call_count, 4)
        for call in writer.call_args_list[1:]:
            self.assertEqual(call.kwargs['exclude_routes'], {'other'})

    def test_adjusting_only_the_requested_range_rechecks_the_retained_revision(self):
        def request(minimum, prior='旧稿', feedback=''):
            return copywrite._draft_story(self.root, self.story, minimum_chars=minimum, maximum_chars=900,
                                          preferred_route='original', prior_body=prior, editorial_feedback=feedback,
                                          return_path=self.root / f'{minimum}.return.json')
        draft = '已核事实。' * 140
        with patch.object(api, 'complete', return_value=dict(self.response(draft), via='original')) as writer:
            self.assertFalse(request(600)['ok'])
            self.assertEqual(writer.call_count, 2)
            result = request(550)
            self.assertTrue(result['ok'])
            self.assertEqual(result['writer_receipt']['method'], 'rechecked_revision_range')
            self.assertEqual(writer.call_count, 2)
            self.assertTrue(request(550, prior='已更新的底稿')['ok'])
            self.assertTrue(request(550, feedback='新核稿意见')['ok'])
            self.assertEqual(writer.call_count, 4)

    def test_disconnect_then_restart_resumes_same_original_and_feedback(self):
        first = '首稿没有达到篇幅。'
        with patch.object(api, 'complete', side_effect=[self.response(first),
                          {'ok': False, 'code': 'writer_service_failure', 'error': '连接失败'}]):
            result = self.write()
        self.assertFalse(result['ok'])
        self.assertNotEqual(result.get('code'), 'replace_story')
        saved = self.root / 'desk' / '稿件' / STAMP / '.copy-failures' / 'sample.return.json'
        self.assertTrue(saved.is_file())
        with patch.object(api, 'complete', return_value=self.response('修回合格内容。' * 70)) as writer:
            result = self.write()
        self.assertTrue(result['ok'], result)
        self.assertEqual(writer.call_count, 1)
        self.assert_original_return(writer.call_args_list[0], first)
        self.assertFalse(saved.exists())

    def test_withdrawal_receipt_requires_same_draft_evidence_and_review(self):
        digest, receipt = 'a' * 64, 'b' * 64
        _, draft, _, ledger = revision._paths(self.root, STAMP, 'sample')
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text('原稿', encoding='utf-8')
        ledger.parent.mkdir(parents=True, exist_ok=True)
        entry = {'status': 'failed_quality', 'request': 'r', 'expected_digest': digest,
                 'original_draft_sha256': hashlib.sha256(draft.read_bytes()).hexdigest(),
                 'feedback': '修回稿仍未达标', 'review_receipt_sha256': receipt}
        def store(value):
            ledger.write_text(json.dumps({'requests': {'r': value}}, ensure_ascii=False), encoding='utf-8')
        store(entry)
        self.assertTrue(revision.failed_revision(self.root, STAMP, 'sample', digest, cause='copy_review', receipt_sha256=receipt))
        self.assertFalse(revision.failed_revision(self.root, STAMP, 'sample', digest, cause='copy_review', receipt_sha256='c' * 64))
        self.assertFalse(revision.failed_revision(self.root, STAMP, 'sample', 'd' * 64, cause='copy_review', receipt_sha256=receipt))
        store({**entry, 'status': 'in_flight'})
        self.assertFalse(revision.failed_revision(self.root, STAMP, 'sample', digest, cause='copy_review', receipt_sha256=receipt))
        store(entry)
        draft.write_text('原稿已变', encoding='utf-8')
        self.assertFalse(revision.failed_revision(self.root, STAMP, 'sample', digest, cause='copy_review', receipt_sha256=receipt))

    def test_empty_revision_does_not_trigger_replacement(self):
        with patch.object(api, 'complete', side_effect=[self.response('首稿太短。'), self.response('')]):
            result = self.write()
        self.assertFalse(result['ok'])
        self.assertNotEqual(result.get('code'), 'replace_story')
        self.assertFalse(result.get('revision_failed'))

if __name__ == '__main__':
    unittest.main()
