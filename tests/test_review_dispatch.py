"""Dispatch written copy to real editorial flow without waiting for the whole issue."""
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import copy_review
import copywrite
import edition
import scheduled_run as scheduler


class ReviewDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stamp = '2026-11-30'
        evidence = self.root / 'desk' / '证据' / f'{self.stamp}.json'
        evidence.parent.mkdir(parents=True)
        evidence.write_text('{}', encoding='utf-8')
        (self.root / 'weekly_prompt.txt').write_text('brief', encoding='utf-8')
        self.journal = SimpleNamespace(record=lambda *a, **kw: None, data={})
        self.deadline = time.monotonic() + 1000

    def check(self, report, *, lock=True, extra=()):
        with ExitStack() as stack:
            for item in (patch.object(scheduler, 'ROOT', self.root),
                         patch.object(copywrite, '_copy_lock', return_value=nullcontext(lock)),
                         patch.object(scheduler.publish, 'final_status', return_value={'ok': False}),
                         patch.object(copy_review, 'inputs', return_value=report), *extra):
                stack.enter_context(item)
            return scheduler.candidate_check(self.journal, self.stamp, 1, self.deadline)

    def test_written_draft_dispatches_before_quality_and_open_slot_checks(self):
        report = {'pending_ids': ['new', 'not-written'], 'drafts': {
            'new': {'status': 'pending', 'draft_sha256': 'abc'},
            'not-written': {'status': 'pending', 'reason': '缺少与当前证据匹配的成稿'}}}
        _, stage, reason = self.check(report, extra=(
            patch.object(copywrite, 'pack', side_effect=AssertionError('must not wait for pack')),
            patch.object(scheduler.lineup_recovery, 'status', side_effect=AssertionError('must not wait for slots')),))
        self.assertEqual(stage, 'copy_preflight')
        self.assertEqual(json.loads(reason)['pending_ids'], ['new'])

    def test_real_partial_evidence_and_open_analysis_slot_dispatch_written_copy(self):
        stamp = '2027-01-04'
        story = {'id': 'written', 'title': '测试稿', 'line': '科技', 'kind': '普通',
                 'event_date': '2027-01-01', 'risk': 'normal',
                 'sources': [{'id': 's1', 'name': '来源', 'url': 'https://example.com/one',
                              'origin': '来源', 'kind': 'primary', 'published_at': '2027-01-01'}],
                 'facts': [{'text': '已核事实', 'refs': [{'source': 's1', 'locator': '第一段', 'excerpt': '已核事实'}]}]}
        doc = {'date': stamp, 'stories': [story], 'recovery': {'open_slots': [{'kind': '分析', 'withdrawn_id': 'retired'}]}}
        evidence = self.root / 'desk' / '证据' / f'{stamp}.json'
        evidence.write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')
        folder = self.root / 'desk' / '稿件' / stamp
        folder.mkdir(parents=True)
        (folder / 'written.md').write_text(
            f'---\nid: written\nkind: 普通\nline: 科技\nhed: 测试稿\nevidence_digest: {edition.story_digest(story)}\n---\n\n这是一篇已经交付且可以独立核查的正文。', encoding='utf-8')
        with patch.object(scheduler, 'ROOT', self.root), \
             patch.object(scheduler.publish, 'final_status', return_value={'ok': False}), \
             patch.object(scheduler.lineup_recovery, 'status', side_effect=AssertionError('must review before reserve')):
            _, stage, reason = scheduler.candidate_check(self.journal, stamp, 1, self.deadline)
        self.assertEqual(stage, 'copy_preflight')
        self.assertEqual(json.loads(reason)['pending_ids'], ['written'])
        current = copy_review.inputs(self.root, stamp, 'written', include_originals=False)['drafts']['written']
        copy_review.save(self.root, stamp, {'date': stamp, 'id': 'written', 'draft_sha256': current['draft_sha256'],
            'evidence_digest': current['evidence_digest'], 'reviewer': '测试核稿', 'status': '硬伤',
            'basis': '正文具体论断需要退回原写手核对证据并修订。'})
        with patch.object(scheduler, 'ROOT', self.root), patch.object(scheduler.publish, 'final_status', return_value={'ok': False}):
            _, stage, _ = scheduler.candidate_check(self.journal, stamp, 1, self.deadline)
            self.assertEqual(stage, 'copy_revision')
            path = folder / 'written.md'
            path.write_text(path.read_text(encoding='utf-8') + '\n修回后新增的可核查说明。', encoding='utf-8')
            _, stage, reason = scheduler.candidate_check(self.journal, stamp, 1, self.deadline)
        self.assertEqual(stage, 'copy_preflight')
        self.assertEqual(json.loads(reason)['pending_ids'], ['written'])

    def test_different_draft_can_be_reviewed_while_writer_lock_held(self):
        report = {'pending_ids': ['new'], 'drafts': {'new': {'status': 'pending', 'draft_sha256': 'abc'}}}
        _, stage, reason = self.check(report, lock=False)
        self.assertEqual(stage, 'copy_preflight')
        self.assertEqual(json.loads(reason)['pending_ids'], ['new'])

    def test_rejected_written_copy_dispatched_while_another_is_unwritten(self):
        report = {'pending_ids': ['bad', 'missing'], 'drafts': {
            'bad': {'status': 'pending', 'draft_sha256': 'abc', 'review_status': '硬伤', 'reason': '核稿具体意见'},
            'missing': {'status': 'pending', 'reason': '缺少与当前证据匹配的成稿'}}}
        _, stage, reason = self.check(report)
        self.assertEqual(stage, 'copy_revision')
        self.assertEqual(json.loads(reason)['pending_ids'], ['bad'])
        self.assertEqual(json.loads(reason)['feedback']['bad'], '核稿具体意见')
        # The editor must not try to revise while another writer owns the lock.
        self.assertEqual(self.check(report, lock=False)[1], 'copy_busy')

    def test_unwritten_only_never_dispatched_as_empty_review(self):
        report = {'pending_ids': ['missing'], 'drafts': {'missing': {'status': 'pending'}}}
        quality = {'ok': False, 'items': [], 'pending_ids': ['missing'], 'errors': ['缺稿']}
        _, stage, _ = self.check(report, extra=(
            patch.object(copywrite, 'pack', return_value={'quality': quality}),
            patch.object(scheduler.lineup_recovery, 'status', return_value={'open_slots': []}),))
        self.assertEqual(stage, 'copy')

    def test_advance_copy_yields_immediately_after_one_written_draft(self):
        row = {'ok': False, 'continue': True, 'items': [{'id': 'new', 'ok': True}], 'quality': {'ok': False}}
        with patch.object(scheduler, 'ROOT', self.root), \
             patch.object(scheduler, 'command', return_value=(0, self.root / 'out', self.root / 'err')) as command, \
             patch.object(scheduler, 'last_record', return_value=row), \
             patch.object(scheduler, 'candidate_check', return_value=({}, 'copy_preflight', '{"pending_ids":["new"]}')):
            result = scheduler.advance_copy(self.journal, self.stamp, 1, 0, self.deadline)
        self.assertEqual(result[1], 'copy_preflight')
        self.assertEqual(command.call_count, 1)

    def test_other_desk_keeps_writing_without_open_slots_during_review(self):
        stop = threading.Event()
        incomplete = {'quality': {'ok': False}}
        complete = {'quality': {'ok': True}}
        with patch.object(scheduler, 'ROOT', self.root), \
             patch.object(scheduler, 'Journal', return_value=self.journal), \
             patch.object(scheduler.lineup_recovery, 'status', return_value={'open_slots': [], 'reserve_details': []}), \
             patch.object(copywrite, 'pack', side_effect=[incomplete, complete]), \
             patch.object(scheduler, 'command', return_value=(0, self.root / 'out', self.root / 'err')) as command, \
             patch.object(scheduler, 'last_record', return_value={'continue': True}):
            scheduler.work_other_desks(self.stamp, self.deadline, stop, self.deadline, continue_copy=True)
        self.assertEqual(command.call_count, 1)
        self.assertIn('--materials', command.call_args.args[0])

    def test_candidate_keeps_writing_while_reviewing_returned_drafts(self):
        state = {'first': 'pending', 'second': 'missing'}
        prompts, started = [], []
        def rows(*args, **kwargs):
            data = {}
            for sid, status in state.items():
                data[sid] = {'status': 'ready' if status == 'ready' else 'pending'}
                if status != 'missing':
                    data[sid]['draft_sha256'] = sid + '-digest'
            return {'drafts': data, 'pending_ids': [sid for sid in state if state[sid] != 'ready']}
        def final(*args):
            return ({'ok': True, 'fingerprint': 'fp', 'index': '候选/index.html'}
                    if all(value == 'ready' for value in state.values()) else {'ok': False})
        class FakeThread:
            def __init__(self, *, target, args, daemon):
                self.target, self.args = target, args
            def start(self):
                started.append(self.args)
            def join(self, timeout=None): pass
            def is_alive(self): return False
        def command(argv, *args, **kwargs):
            prompt = argv[argv.index('-p') + 1]
            prompts.append(prompt)
            if len(prompts) == 1:
                self.assertIn('first', prompt)
                state['second'] = 'pending'
                self.assertTrue(kwargs['handoff'](), 'newly returned draft must request a safe handoff')
                state['first'] = 'ready'
            else:
                self.assertIn('second', prompt)
                state['second'] = 'ready'
            return 0, self.root / 'out', self.root / 'err'
        with patch.object(scheduler, 'ROOT', self.root), \
             patch.object(copywrite, '_copy_lock', side_effect=lambda *a: nullcontext(True)), \
             patch.object(copy_review, 'inputs', side_effect=rows), \
             patch.object(scheduler.publish, 'final_status', side_effect=final), \
             patch.object(scheduler.lineup_recovery, 'status', return_value={'open_slots': []}), \
             patch.object(scheduler, 'preflight'), patch.object(scheduler, 'record_desk_progress'), \
             patch.object(scheduler, '_fit_layout_stalls', return_value=set()), \
             patch.object(scheduler, '_open_slot_signature', return_value='[]'), \
             patch.object(scheduler, '_completed_source_identity', return_value=None), \
             patch.object(scheduler, 'editorial_progress', side_effect=lambda *a: str(state)), \
             patch.object(scheduler, 'transient_qwen_exit', return_value=False), \
             patch.object(scheduler.threading, 'Thread', FakeThread), \
             patch.object(scheduler, 'command', side_effect=command):
            answer = scheduler.candidate(SimpleNamespace(node='node', qwen_cli='qwen'),
                                         self.journal, self.stamp, 1, self.deadline)
        self.assertEqual(answer['outcome'], 'candidate_ready')
        self.assertEqual(len(prompts), 2)
        self.assertTrue(started and started[0][-1] is True)
        self.assertEqual(state, {'first': 'ready', 'second': 'ready'})

    def test_real_threads_review_and_write_progress_together(self):
        state = {'first': 'pending', 'second': 'missing'}
        reviewing, written = threading.Event(), threading.Event()
        prompts, writer_calls = [], []
        def rows(*args, **kwargs):
            data = {}
            for sid, status in state.items():
                row = {'status': 'ready' if status == 'ready' else 'pending'}
                if status != 'missing':
                    row['draft_sha256'] = sid + '-digest'
                data[sid] = row
            return {'drafts': data, 'pending_ids': [sid for sid in state if state[sid] != 'ready']}
        def final(*args):
            return ({'ok': True, 'fingerprint': 'fp', 'index': '候选/index.html'}
                    if all(status == 'ready' for status in state.values()) else {'ok': False})
        def command(argv, *args, **kwargs):
            if '--materials' in argv:
                writer_calls.append(1)
                if not reviewing.wait(3):
                    raise RuntimeError('review did not start while writer was active')
                state['second'] = 'pending'
                written.set()
                return 0, self.root / 'out', self.root / 'err'
            prompt = argv[argv.index('-p') + 1]
            prompts.append(prompt)
            if len(prompts) == 1:
                reviewing.set()
                self.assertTrue(written.wait(3), 'writer stalled behind reviewer')
                self.assertTrue(kwargs['handoff']())
                state['first'] = 'ready'
            else:
                state['second'] = 'ready'
            return 0, self.root / 'out', self.root / 'err'
        def packed(*args):
            return {'quality': {'ok': state['second'] != 'missing'}}
        with patch.object(scheduler, 'ROOT', self.root), \
             patch.object(scheduler, 'Journal', return_value=self.journal), \
             patch.object(copywrite, '_copy_lock', side_effect=lambda *a: nullcontext(True)), \
             patch.object(copywrite, 'pack', side_effect=packed), \
             patch.object(copy_review, 'inputs', side_effect=rows), \
             patch.object(scheduler.publish, 'final_status', side_effect=final), \
             patch.object(scheduler.lineup_recovery, 'status', return_value={'open_slots': [], 'reserve_details': []}), \
             patch.object(scheduler, 'preflight'), patch.object(scheduler, 'record_desk_progress'), \
             patch.object(scheduler, '_fit_layout_stalls', return_value=set()), \
             patch.object(scheduler, '_open_slot_signature', return_value='[]'), \
             patch.object(scheduler, '_completed_source_identity', return_value=None), \
             patch.object(scheduler, 'editorial_progress', side_effect=lambda *a: str(state)), \
             patch.object(scheduler, 'transient_qwen_exit', return_value=False), \
             patch.object(scheduler, 'last_record', return_value={'continue': True}), \
             patch.object(scheduler, 'command', side_effect=command):
            answer = scheduler.candidate(SimpleNamespace(node='node', qwen_cli='qwen'),
                                         self.journal, self.stamp, 1, self.deadline)
        self.assertEqual(answer['outcome'], 'candidate_ready')
        self.assertEqual(len(writer_calls), 1)
        self.assertEqual(len(prompts), 2)
        self.assertEqual(state, {'first': 'ready', 'second': 'ready'})

    def test_candidate_revises_rejected_copy_and_writes_missing_copy(self):
        state = {'bad': 'rejected', 'new': 'missing'}
        prompts, started = [], []
        def rows(*args, **kwargs):
            data = {}
            for sid, status in state.items():
                row = {'status': 'ready' if status == 'ready' else 'pending'}
                if status != 'missing':
                    row['draft_sha256'] = sid + '-' + status
                if status == 'rejected':
                    row.update(review_status='硬伤', reason='需核对具体事实后修订')
                data[sid] = row
            return {'drafts': data, 'pending_ids': [sid for sid in state if state[sid] != 'ready']}
        def final(*args):
            return ({'ok': True, 'fingerprint': 'fp', 'index': '候选/index.html'}
                    if all(status == 'ready' for status in state.values()) else {'ok': False})
        class FakeThread:
            def __init__(self, *, target, args, daemon): self.args = args
            def start(self): started.append(self.args)
            def join(self, timeout=None): pass
            def is_alive(self): return False
        def command(argv, *args, **kwargs):
            prompt = argv[argv.index('-p') + 1]
            prompts.append(prompt)
            if len(prompts) == 1:
                self.assertIn('bad', prompt)
                self.assertIn('退修', prompt)
                state['bad'] = 'revised'
                state['new'] = 'pending'
            else:
                self.assertIn('bad', prompt)
                self.assertIn('new', prompt)
                state['bad'] = state['new'] = 'ready'
            return 0, self.root / 'out', self.root / 'err'
        with patch.object(scheduler, 'ROOT', self.root), \
             patch.object(copywrite, '_copy_lock', side_effect=lambda *a: nullcontext(True)), \
             patch.object(copy_review, 'inputs', side_effect=rows), \
             patch.object(scheduler.publish, 'final_status', side_effect=final), \
             patch.object(scheduler.lineup_recovery, 'status', return_value={'open_slots': []}), \
             patch.object(scheduler, 'preflight'), patch.object(scheduler, 'record_desk_progress'), \
             patch.object(scheduler, '_fit_layout_stalls', return_value=set()), \
             patch.object(scheduler, '_open_slot_signature', return_value='[]'), \
             patch.object(scheduler, '_completed_source_identity', return_value=None), \
             patch.object(scheduler, 'editorial_progress', side_effect=lambda *a: str(state)), \
             patch.object(scheduler, 'transient_qwen_exit', return_value=False), \
             patch.object(scheduler.threading, 'Thread', FakeThread), \
             patch.object(scheduler, 'command', side_effect=command):
            answer = scheduler.candidate(SimpleNamespace(node='node', qwen_cli='qwen'),
                                         self.journal, self.stamp, 1, self.deadline)
        self.assertEqual(answer['outcome'], 'candidate_ready')
        self.assertEqual(len(prompts), 2)
        self.assertTrue(started and started[0][-1] is True)
        self.assertEqual(state, {'bad': 'ready', 'new': 'ready'})

    def test_new_revision_version_is_queued_for_independent_review(self):
        report = {'pending_ids': ['revised', 'old-rejected', 'not-written'], 'drafts': {
            'revised': {'status': 'pending', 'draft_sha256': 'new-digest'},
            'old-rejected': {'status': 'pending', 'draft_sha256': 'old-digest', 'review_status': '硬伤'},
            'not-written': {'status': 'pending'}}}
        with patch.object(scheduler, 'ROOT', self.root), patch.object(copy_review, 'inputs', return_value=report):
            self.assertEqual(scheduler._unreviewed_copy_versions(self.stamp), {('revised', 'new-digest')})


if __name__ == '__main__':
    unittest.main()
