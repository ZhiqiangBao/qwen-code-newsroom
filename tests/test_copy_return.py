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
        self.assert_original_return(writer.call_args_list[1], first)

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
