"""Real preflight, revision and selection regression for second returns."""
import hashlib
import json
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import copy_review
import copywrite
import desk
import edition
import revision
import scheduled_run as scheduler

STAMP = '2027-01-04'


def story(sid, kind):
    sources = [{'id': 's1', 'name': '来源一', 'url': 'https://example.org/' + sid,
                'origin': '来源一', 'kind': 'primary', 'published_at': '2027-01-01'}]
    facts = [{'text': '已核事实甲', 'refs': [{'source': 's1', 'locator': '第一段', 'excerpt': '已核事实甲'}]}]
    row = {'id': sid, 'title': '标题' + sid, 'line': '科技', 'kind': kind,
           'event_date': '2027-01-01', 'risk': 'normal', 'sources': sources, 'facts': facts}
    if kind == '分析':
        sources.append({'id': 's2', 'name': '来源二', 'url': 'https://example.org/other',
                        'origin': '来源二', 'kind': 'independent', 'published_at': '2027-01-01'})
        facts.append({'text': '已核事实乙', 'refs': [{'source': 's2', 'locator': '第二段', 'excerpt': '已核事实乙'}]})
        row.update(question='问题', baseline='比较基准', limit='证据范围')
    return row


class SecondReturn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stories = {'long': story('long', '分析'), 'target': story('target', '普通')}
        evidence = self.root / 'desk' / '证据' / (STAMP + '.json')
        evidence.parent.mkdir(parents=True)
        evidence.write_text(json.dumps({'date': STAMP, 'stories': list(self.stories.values())}, ensure_ascii=False), encoding='utf-8')
        self.folder = self.root / 'desk' / '稿件' / STAMP
        self.folder.mkdir(parents=True)
        for sid in self.stories:
            (self.folder / f'{sid}.md').write_text(self.draft(sid, '原稿'), encoding='utf-8')
        (self.root / 'weekly_prompt.txt').write_text('test brief', encoding='utf-8')
        self.journal = SimpleNamespace(record=lambda *a, **kw: None, data={})

    def draft(self, sid, text):
        row = self.stories[sid]
        return (f'---\nid: {sid}\nkind: {row["kind"]}\nline: 科技\nhed: 标题{sid}\n'
                f'evidence_digest: {edition.story_digest(row)}\nvia: author-one\n---\n\n'
                + (f'{text}的具体事实和证据说明。' * 40) + '\n\n第二段具体事实。\n\n第三段可核查内容。\n')

    def save_review(self, sid, status, issue_type=None):
        row = copy_review.inputs(self.root, STAMP, sid, include_originals=False)['drafts'][sid]
        record = {'date': STAMP, 'id': sid, 'draft_sha256': row['draft_sha256'],
                  'evidence_digest': row['evidence_digest'], 'reviewer': '独立核稿工位', 'status': status,
                  'basis': (row['anchor'] + ' 核对来源日期与事实后给出逐项具体结论。' if status == '通过'
                            else '正文具体数字与原件不符，需逐项核实后修订。')}
        if status == '通过':
            record.update(source_url=row['sources'][0]['url'], source_locator=row['sources'][0]['locator'])
        if issue_type is not None:
            record['issue_type'] = issue_type
        saved = copy_review.save(self.root, STAMP, record)
        return json.loads((self.root / saved['path']).read_text(encoding='utf-8'))

    def perform_return(self, *, service_failure=False, legacy_first=False):
        first = self.save_review('target', '硬伤')
        if legacy_first:
            first.pop('reader_sha256')
            path = self.root / 'desk' / '校对' / STAMP / '稿件预审' / 'target.json'
            path.write_text(json.dumps(first, ensure_ascii=False), encoding='utf-8')
        report = {'stories': [{'id': sid, 'status': 'ready', 'facts': []} for sid in self.stories]}
        revised = {'ok': True, 'draft': self.draft('target', '修回稿')}
        if service_failure:
            revised = {'ok': False, 'code': 'writer_service_failure', 'error': '服务不可用'}
        with patch('source_archive.evidence_report', return_value=report), \
             patch('revision._check_fact_changes'), \
             patch('copywrite.edition_quality_readonly', return_value={'ok': True}), \
             patch('page_work.plan', return_value={'ok': True}), \
             patch('lineup_recovery._draft_check', return_value={'han': 0, 'body_chars': 500}), \
             patch('api.route_for_tag', return_value='original-route'), \
             patch('api.eligible_routes', return_value=['original-route', 'other-route']), \
             patch('copywrite._draft_story', return_value=revised):
            result = revision.revise(self.root, STAMP, 'target', first['evidence_digest'], self.stories['target'])
        return first, result

    def test_classification_and_formal_candidate_select_withdraw_only_target(self):
        self.save_review('long', '通过')
        first, result = self.perform_return()
        self.assertTrue(result['ok'], result)
        second = self.save_review('target', '硬伤')
        digest = second['evidence_digest']
        with patch.object(scheduler, 'ROOT', self.root):
            stage, reason = scheduler._ready_copy_review(STAMP)
        self.assertEqual(stage, 'copy_classify')
        self.assertEqual(json.loads(reason)['id'], 'target')
        second['issue_type'] = '事实硬伤'
        copy_review.save(self.root, STAMP, second)
        proof = revision.preflight_return(self.root, STAMP, 'target', digest)
        self.assertTrue(proof['replace'])
        self.assertEqual(proof['first_preflight'], first)
        self.assertEqual(proof['second_preflight'], second)
        def real_select(argv, *args, **kwargs):
            self.assertIn('select', argv)
            raw = argv[argv.index('--body') + 1]
            output = desk.cmd_select(SimpleNamespace(root=str(self.root), date=STAMP, body=raw, body_file=''))
            path = self.root / 'select-result.json'
            path.write_text(json.dumps(output, ensure_ascii=False), encoding='utf-8')
            return 0, path, self.root / 'err'
        actual_check = scheduler.candidate_check
        def candidate_status(*args):
            document = edition._read_evidence_document(self.root, STAMP)
            if 'target' in edition._recovery_state(document)['withdrawn']:
                return {'ok': True, 'fingerprint': 'test', 'index': 'done'}, 'delivery', ''
            return actual_check(*args)
        with patch.object(scheduler, 'ROOT', self.root), \
             patch.object(scheduler, 'candidate_check', side_effect=candidate_status), \
             patch.object(scheduler, 'preflight'), patch.object(scheduler, 'command', side_effect=real_select), \
             patch.object(scheduler.publish, 'final_status', return_value={'ok': False}), \
             patch.object(scheduler, '_fit_layout_stalls', return_value=set()), \
             patch.object(scheduler, 'editorial_progress', return_value='before'):
            result = scheduler.candidate(SimpleNamespace(node='node', qwen_cli='qwen'),
                                         self.journal, STAMP, 1, time.monotonic() + 600)
        self.assertEqual(result['outcome'], 'candidate_ready')
        document = edition._read_evidence_document(self.root, STAMP)
        self.assertEqual([row['id'] for row in document['stories']], ['long'])
        withdrawn = edition._recovery_state(document)['withdrawn']
        self.assertEqual(set(withdrawn), {'target'})
        self.assertEqual(withdrawn['target']['withdrawal_evidence']['first_preflight'], first)
        self.assertEqual(withdrawn['target']['withdrawal_evidence']['second_preflight'], second)

    def test_not_withdraw_on_pending_editable_stale_or_legacy(self):
        self.save_review('long', '通过')
        first, result = self.perform_return()
        self.assertTrue(result['ok'], result)
        for status, kind in [('待核', '事实硬伤'), ('硬伤', '可编辑问题')]:
            self.save_review('target', status, kind)
            proof = revision.preflight_return(self.root, STAMP, 'target', first['evidence_digest'])
            self.assertFalse(proof and proof.get('replace'))
            receipt = self.root / 'desk' / '校对' / STAMP / '稿件预审' / 'target.json'
            request = {'operation': 'withdraw', 'cause': 'copy_preflight', 'id': 'target',
                       'evidence_digest': first['evidence_digest'],
                       'receipt_sha256': hashlib.sha256(receipt.read_bytes()).hexdigest()}
            with self.assertRaisesRegex(ValueError, '事实硬伤'):
                desk.cmd_select(SimpleNamespace(root=str(self.root), date=STAMP,
                                                body=json.dumps(request), body_file=''))
            self.assertEqual({row['id'] for row in edition._read_evidence_document(self.root, STAMP)['stories']}, {'long', 'target'})
        with patch.object(scheduler, 'ROOT', self.root):
            stage, _ = scheduler._ready_copy_review(STAMP)
        self.assertEqual(stage, 'copy_edit_review')
        second = self.save_review('target', '硬伤', '事实硬伤')
        path = self.folder / 'target.md'
        path.write_text(path.read_text(encoding='utf-8') + '\n正文再次改变。', encoding='utf-8')
        self.assertIsNone(revision.preflight_return(self.root, STAMP, 'target', first['evidence_digest']))
        # An old committed entry with no archived first review is not a proven chain.
        path.write_text(self.draft('target', '修回稿'), encoding='utf-8')
        ledger = self.root / 'schedule' / STAMP / 'revision' / 'target.attempts.json'
        data = json.loads(ledger.read_text(encoding='utf-8'))
        for entry in data['requests'].values(): entry.pop('first_preflight', None)
        ledger.write_text(json.dumps(data), encoding='utf-8')
        self.assertIsNone(revision.preflight_return(self.root, STAMP, 'target', first['evidence_digest']))

    def test_new_return_captures_valid_legacy_first_receipt_with_reader_hash(self):
        first, result = self.perform_return(legacy_first=True)
        self.assertTrue(result['ok'], result)
        second = self.save_review('target', '硬伤', '事实硬伤')
        proof = revision.preflight_return(self.root, STAMP, 'target', second['evidence_digest'])
        self.assertTrue(proof and proof['replace'])
        self.assertEqual(proof['first_preflight'], first)
        self.assertNotIn('reader_sha256', proof['first_preflight'])

    def test_first_reader_hash_mismatch_cannot_be_used_as_return_proof(self):
        first, result = self.perform_return()
        self.assertTrue(result['ok'], result)
        self.save_review('target', '硬伤', '事实硬伤')
        ledger = self.root / 'schedule' / STAMP / 'revision' / 'target.attempts.json'
        data = json.loads(ledger.read_text(encoding='utf-8'))
        for entry in data['requests'].values():
            entry['first_reader_sha256'] = '0' * 64
        ledger.write_text(json.dumps(data), encoding='utf-8')
        self.assertIsNone(revision.preflight_return(self.root, STAMP, 'target', first['evidence_digest']))

    def test_service_failure_does_not_create_completed_chain(self):
        first, result = self.perform_return(service_failure=True)
        self.assertEqual(result['code'], 'writer_service_failure')
        second = self.save_review('target', '硬伤', '事实硬伤')
        self.assertIsNone(revision.preflight_return(self.root, STAMP, 'target', second['evidence_digest']))


if __name__ == '__main__':
    unittest.main()
