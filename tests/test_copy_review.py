"""Re-run with: python -m unittest discover -s tests -p test_copy_review.py -v"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import copy_review
import copywrite
import edition
import revision
import publish
import source_archive

STAMP = '2027-01-04'


def story(sid, kind):
    sources = [{'id': 's1', 'name': '来源一', 'url': 'https://example.com/' + sid + '/one',
                'origin': '来源一', 'kind': 'primary', 'published_at': '2027-01-01'}]
    facts = [{'text': '测试事实甲', 'refs': [{'source': 's1', 'locator': '第一段', 'excerpt': '测试事实甲'}]}]
    result = {'id': sid, 'title': '标题' + sid, 'line': '科技', 'kind': kind,
              'event_date': '2027-01-01', 'risk': 'normal', 'sources': sources, 'facts': facts}
    if kind == '分析':
        sources.append({'id': 's2', 'name': '来源二', 'url': 'https://example.com/' + sid + '/two',
                        'origin': '来源二', 'kind': 'independent', 'published_at': '2027-01-01'})
        facts.append({'text': '测试事实乙', 'refs': [{'source': 's2', 'locator': '第二段', 'excerpt': '测试事实乙'}]})
        result.update(question='问题', baseline='比较基准', limit='范围')
    return result


class ReturnedFacts(unittest.TestCase):
    def test_timestamp_requires_a_real_tag_in_the_verified_original(self):
        import hashlib
        tag = '<meta property="article:published_time" content="2026-12-10" />'
        ref = {'locator': '页面元数据article:published_time', 'excerpt': tag}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path = root / 'article.source'
            for html, expected in [(tag, True), ('<!--' + tag + '-->', False),
                                   ('<script>' + tag + '</script>', False), (tag.replace('10', '09'), False)]:
                path.write_bytes(html.encode())
                snap = {'raw_path': path.name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                self.assertEqual(source_archive._publication_tag_matches(root, snap, ref), expected)
            path.write_bytes(tag.encode())
            self.assertFalse(source_archive._publication_tag_matches(root, snap, ref))

    def test_returned_copy_can_correct_a_verified_excerpt_without_switching_sources(self):
        import copy
        old = story('one', '分析')
        old['facts'].append(dict(copy.deepcopy(old['facts'][0]), text='测试事实丙'))
        revised = copy.deepcopy(old)
        revised['facts'][2]['text'] = '更正日期后的事实丙'
        report = {'facts': [{'number': n, 'status': 'ready',
                             'sources': [{'url': old['sources'][i]['url'], 'status': 'available'}]}
                            for n, i in enumerate([0, 1, 0], 1)]}
        with self.assertRaisesRegex(ValueError, '不得删除或改写'):
            revision._check_fact_changes(old, revised, report, report)
        revision._check_fact_changes(old, revised, report, report, returned=True)
        changed = copy.deepcopy(report)
        changed['facts'][2]['sources'][0]['status'] = 'missing'
        with self.assertRaisesRegex(ValueError, '归档原件'):
            revision._check_fact_changes(old, revised, report, changed, returned=True)
        revised['facts'][2]['refs'][0]['source'] = 's2'
        changed['facts'][2]['sources'][0] = dict(report['facts'][1]['sources'][0])
        with self.assertRaisesRegex(ValueError, '原来源'):
            revision._check_fact_changes(old, revised, report, changed, returned=True)


class CopyPreflight(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stories = {'one': story('one', '分析'), 'two': story('two', '普通')}
        evidence = self.root / 'desk' / '证据' / (STAMP + '.json')
        evidence.parent.mkdir(parents=True)
        evidence.write_text(json.dumps({'date': STAMP, 'stories': list(self.stories.values())}, ensure_ascii=False), encoding='utf-8')
        folder = self.root / 'desk' / '稿件' / STAMP
        folder.mkdir(parents=True)
        for sid, row in self.stories.items():
            text = (f'---\nid: {sid}\nkind: {row["kind"]}\nline: 科技\nhed: 标题{sid}\n'
                    f'evidence_digest: {edition.story_digest(row)}\nvia: author-one\n---\n'
                    f'这是{sid}稿件的可核对正文起始片段。\n\n第二段是具体事实说明。\n\n第三段提供补充信息。\n')
            (folder / (sid + '.md')).write_text(text, encoding='utf-8')
        self.page = 'a1'
        self.figure = False
        self.fingerprint = 'candidate-a'

    def receipt(self, sid):
        row = copy_review.inputs(self.root, STAMP, sid)['drafts'][sid]
        return {'date': STAMP, 'id': sid, 'draft_sha256': row['draft_sha256'],
                'evidence_digest': row['evidence_digest'], 'reviewer': '测试工位', 'status': '通过',
                'basis': row['anchor'] + (' 核对发布数值与日期并确认正文描述一致' if sid == 'one'
                                         else ' 核对来源说法与名称并确认正文表述一致'),
                'source_url': row['sources'][0]['url'], 'source_locator': row['sources'][0]['locator']}

    def save_all(self):
        for sid in self.stories:
            copy_review.save(self.root, STAMP, self.receipt(sid))

    def candidate(self):
        pages, fragments = {}, []
        for sid, row in self.stories.items():
            draft = self.root / 'desk' / '稿件' / STAMP / (sid + '.md')
            meta, body = copywrite.parse_front(draft.read_text(encoding='utf-8'))
            figures = [{'id': 'pic', 'src': 'img/p.png', 'alt': '画面', 'cap': '图注'}] if self.figure and sid == 'one' else []
            fragments.append(copywrite.render_article(meta, body, row, figures=figures))
            current = copy_review.inputs(self.root, STAMP, sid)['drafts'][sid]
            pages[sid] = {'page': self.page, 'anchor': current['anchor'], 'draft_sha256': current['draft_sha256'],
                          'sources': current['sources']}
        dest = self.root / 'desk' / '版面' / STAMP / '候选' / 'index.html'
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text('\n'.join(fragments), encoding='utf-8')
        return {'fingerprint': self.fingerprint, 'stories': pages}

    def project(self):
        context = self.candidate()
        with patch('publish.receipt_details', return_value=context), patch('source_archive.evidence_report', return_value={'stories': []}):
            return copy_review.project(self.root, STAMP)

    def test_inputs_offer_retained_originals_without_repeated_reads(self):
        url = self.stories['one']['sources'][0]['url']
        body = ('测试事实甲，报道原文附带具体背景与数字。' * 20).encode('utf-8')
        saved = source_archive.save_response(self.root, STAMP, url, body, 'text/plain; charset=utf-8', url)
        with patch('source_archive.available_originals', wraps=source_archive.available_originals) as lookup:
            rows = copy_review.inputs(self.root, STAMP)['drafts']
        self.assertEqual(lookup.call_count, 1)
        ref = rows['one']['evidence_refs'][0]
        self.assertEqual(ref['body_path'], saved['snapshot']['body_path'])
        self.assertEqual(ref['locator'], '第一段')
        self.assertEqual(ref['excerpt'], '测试事实甲')
        self.assertIn('测试事实甲', (self.root / ref['body_path']).read_text(encoding='utf-8'))
        self.assertIsNone(rows['one']['evidence_refs'][1]['body_path'])
        self.save_all()
        with patch('source_archive.available_originals', side_effect=AssertionError('已审批量无需重读')):
            self.assertTrue(all('evidence_refs' not in row for row in copy_review.inputs(self.root, STAMP)['drafts'].values()))
        self.assertEqual(copy_review.inputs(self.root, STAMP, 'one')['drafts']['one']['evidence_refs'][0]['body_path'], ref['body_path'])

    def test_one_story_receipt_is_bound_to_draft_and_evidence(self):
        record = self.receipt('one')
        copy_review.save(self.root, STAMP, record)
        self.assertEqual(copy_review.inputs(self.root, STAMP, 'one')['drafts']['one']['status'], 'ready')
        self.assertEqual(copy_review.inputs(self.root, STAMP, 'two')['pending_ids'], ['two'])
        changed = dict(record, evidence_digest='outdated')
        with self.assertRaisesRegex(ValueError, '变化'):
            copy_review.save(self.root, STAMP, changed)

    def test_page_or_picture_changes_reuse_original_observations(self):
        self.save_all()
        first = self.project()
        self.assertTrue(first['ok'])
        prior = json.loads((self.root / first['path']).read_text(encoding='utf-8'))
        self.page, self.figure, self.fingerprint = 'b1', True, 'candidate-b'
        again = self.project()
        updated = json.loads((self.root / again['path']).read_text(encoding='utf-8'))
        self.assertTrue(again['ok'])
        self.assertEqual(updated['items']['one']['page'], 'b1')
        self.assertEqual(updated['items']['one']['basis'], prior['items']['one']['basis'])
        self.assertEqual(updated['items']['one']['reviewer'], prior['items']['one']['reviewer'])

    def test_only_edited_story_becomes_pending(self):
        self.save_all()
        self.assertTrue(self.project()['ok'])
        path = self.root / 'desk' / '稿件' / STAMP / 'one.md'
        path.write_text(path.read_text(encoding='utf-8') + '\n新增一段事实。\n', encoding='utf-8')
        status = copy_review.inputs(self.root, STAMP)
        self.assertEqual(status['pending_ids'], ['one'])
        self.assertEqual(status['drafts']['two']['status'], 'ready')
        self.assertEqual(copy_review.project(self.root, STAMP)['pending_ids'], ['one'])

    def test_generic_basis_and_stale_hash_rejected(self):
        record = self.receipt('one')
        record['basis'] = '审核通过，内容正确，质量良好。'
        with self.assertRaisesRegex(ValueError, '正文锚点'):
            copy_review.save(self.root, STAMP, record)
        record = self.receipt('one')
        record['basis'] = copy_review.inputs(self.root, STAMP, 'one')['drafts']['one']['anchor'] + '已通过'
        with self.assertRaises(ValueError):
            copy_review.save(self.root, STAMP, record)
        record = self.receipt('one')
        record['draft_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, '变化'):
            copy_review.save(self.root, STAMP, record)


    def test_projected_receipt_never_rechecks_source_status(self):
        self.save_all()
        context = self.candidate()
        with patch('publish.receipt_details', return_value=context), \
             patch('source_archive.evidence_report', side_effect=AssertionError('旧来源检查不应执行')):
            result = copy_review.project(self.root, STAMP)
            self.assertTrue(result['ok'])
            record = json.loads((self.root / result['path']).read_text(encoding='utf-8'))
            publish.validate_receipt(record, STAMP, context['fingerprint'], '核稿', set(self.stories), root=self.root)
            for field, value in [('reviewer', '冒充核稿者'), ('basis', '伪造核稿意见'),
                                 ('preflight_evidence_digest', '伪造摘要')]:
                forged = json.loads(json.dumps(record, ensure_ascii=False))
                forged['items']['one'][field] = value
                with self.assertRaisesRegex(ValueError, '预审不一致'):
                    publish.validate_receipt(forged, STAMP, context['fingerprint'], '核稿', set(self.stories), root=self.root)
            candidate = self.root / 'desk' / '版面' / STAMP / '候选' / 'index.html'
            original = candidate.read_text(encoding='utf-8')
            candidate.write_text(original.replace('标题one', '错误标题', 1), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '成报稿件'):
                publish.validate_receipt(record, STAMP, context['fingerprint'], '核稿', set(self.stories), root=self.root)
            candidate.write_text(original, encoding='utf-8')
            local = self.root / 'desk' / '校对' / STAMP / '稿件预审' / 'one.json'
            local.unlink()
            with self.assertRaisesRegex(ValueError, '预审缺失'):
                publish.validate_receipt(record, STAMP, context['fingerprint'], '核稿', set(self.stories), root=self.root)

    def test_old_receipt_still_runs_legacy_source_check(self):
        self.save_all()
        context = self.candidate()
        with patch('publish.receipt_details', return_value=context), \
             patch('source_archive.evidence_report', return_value={'stories': []}):
            result = copy_review.project(self.root, STAMP)
        record = json.loads((self.root / result['path']).read_text(encoding='utf-8'))
        for item in record['items'].values():
            item.pop('preflight_evidence_digest')
        with patch('publish.receipt_details', return_value=context), \
             patch('source_archive.evidence_report', side_effect=RuntimeError('legacy-source-check')):
            with self.assertRaisesRegex(RuntimeError, 'legacy-source-check'):
                publish.validate_receipt(record, STAMP, context['fingerprint'], '核稿', set(self.stories), root=self.root)

    def test_hard_issue_returns_original_and_actual_feedback_to_same_writer(self):
        record = self.receipt('one')
        record.update(status='硬伤', basis='第一段数字与原件不符，请核对统计时间并修正具体数字。')
        copy_review.save(self.root, STAMP, record)
        report = {'stories': [{'id': sid, 'status': 'ready', 'facts': []} for sid in self.stories]}
        draft = self.root / 'desk' / '稿件' / STAMP / 'one.md'
        original = copywrite.parse_front(draft.read_text(encoding='utf-8'))[1]
        with patch('source_archive.evidence_report', return_value=report), \
             patch('revision._check_fact_changes'), \
             patch('copywrite.edition_quality_readonly', return_value={'ok': True}), \
             patch('page_work.plan', return_value={'ok': True}), \
             patch('lineup_recovery._draft_check', return_value={'han': 0}), \
             patch('api.route_for_tag', return_value='original-route'), \
             patch('api.eligible_routes', return_value=['original-route', 'other-route']), \
             patch('copywrite._draft_story', return_value={'ok': False, 'code': 'writer_service_failure', 'error': '测试中止'}) as writer:
            result = revision.revise(self.root, STAMP, 'one', record['evidence_digest'], self.stories['one'])
        self.assertEqual(result['code'], 'writer_service_failure')
        kwargs = writer.call_args.kwargs
        self.assertEqual(kwargs['prior_body'], original)
        self.assertIn(record['basis'], kwargs['editorial_feedback'])
        self.assertEqual(kwargs['preferred_route'], 'original-route')
        self.assertEqual(kwargs['exclude_routes'], {'other-route'})

    def test_stale_hard_issue_cannot_trigger_return(self):
        record = self.receipt('one')
        record.update(status='硬伤', basis='第一段数字与原件不符，请核对统计时间并修正具体数字。')
        copy_review.save(self.root, STAMP, record)
        draft = self.root / 'desk' / '稿件' / STAMP / 'one.md'
        draft.write_text(draft.read_text(encoding='utf-8') + '\n正文已更新。\n', encoding='utf-8')
        report = {'stories': [{'id': sid, 'status': 'ready', 'facts': []} for sid in self.stories]}
        with patch('source_archive.evidence_report', return_value=report), \
             patch('copywrite.edition_quality_readonly', return_value={'ok': True}), \
             patch('page_work.plan', return_value={'ok': True}), \
             patch('copywrite._draft_story') as writer:
            with self.assertRaisesRegex(ValueError, '正常编辑流程'):
                revision.revise(self.root, STAMP, 'one', record['evidence_digest'], self.stories['one'])
        writer.assert_not_called()


if __name__ == '__main__':
    unittest.main()
