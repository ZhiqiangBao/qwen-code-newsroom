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
        other = self.stories['two']['sources'][0]['url']
        source_archive.save_response(self.root, STAMP, other, body, 'text/plain; charset=utf-8', other)
        with patch('source_archive._valid_snapshot', wraps=source_archive._valid_snapshot) as validate:
            self.assertEqual(copy_review.inputs(self.root, STAMP, 'one')['drafts']['one']['evidence_refs'][0]['body_path'], ref['body_path'])
        self.assertEqual([call.args[1]['url'] for call in validate.call_args_list], [url])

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

    def test_accepted_copy_stays_with_editors_but_old_signature_expires(self):
        self.save_all()
        draft = self.root / 'desk' / '稿件' / STAMP / 'one.md'
        draft.write_bytes(draft.read_bytes().replace('第二段'.encode(), '修改段'.encode()))
        row = copy_review.inputs(self.root, STAMP, 'one')['drafts']['one']
        self.assertEqual(row['status'], 'pending')
        self.assertIn('第二段', copy_review.adopted(self.root, STAMP, 'one')['text'])
        with patch('copywrite._draft_story') as writer, patch('api.complete') as chat:
            with self.assertRaisesRegex(ValueError, '已采用'):
                revision.revise(self.root, STAMP, 'one', row['evidence_digest'], self.stories['one'],
                                paragraphs=[2], note='材料：补齐依据', draft_sha256=row['draft_sha256'])
            self.assertTrue(copywrite._write_copy(self.root, STAMP, 'one', '', '', '', '')['unchanged'])
            writer.assert_not_called()
            chat.assert_not_called()

    def test_passages_with_original_and_evidence(self):
        import desk
        from types import SimpleNamespace
        original = (self.root / 'desk' / '稿件' / STAMP / 'one.md').read_bytes()
        row = self.receipt('one')
        req = dict(operation='revise_story', reason='材料', note='补第二段论据', paragraphs=[2],
                   id='one', draft_sha256=row['draft_sha256'], evidence_digest=row['evidence_digest'])
        args = SimpleNamespace(root=self.root, date=STAMP, body=json.dumps(req))
        report = {'stories': [{'id': sid, 'status': 'ready', 'facts': []} for sid in self.stories]}
        response = {'ok': True, 'text': '{"2":"第二段已补论据。"}', 'route_key': 'same'}
        with patch('source_archive.evidence_report', return_value=report), \
             patch('revision._check_fact_changes'), patch('copywrite.edition_quality_readonly', return_value={'ok': True}), \
             patch('page_work.plan', return_value={'ok': True}), patch('lineup_recovery._draft_check', return_value={'body_chars': 600}), \
             patch('api.route_for_tag', return_value='same'), patch('api.eligible_routes', return_value=['same','other']), \
             patch('api.complete', return_value=response) as writer, patch('copywrite._draft_story') as whole:
            self.assertTrue(desk.cmd_select(args)['ok'])
            whole.assert_not_called()
        packet = json.loads(writer.call_args.args[0][1]['content'])
        self.assertEqual(packet['原稿'], original.decode())
        self.assertIn('补第二段论据', packet['任务'])
        self.assertTrue(packet['依据']['facts'])
        self.assertEqual(writer.call_args.kwargs['exclude_routes'], {'other'})
        updated = (self.root / 'desk' / '稿件' / STAMP / 'one.md').read_bytes()
        self.assertEqual(updated, original.replace('第二段是具体事实说明。'.encode(), '第二段已补论据。'.encode()))

    def test_reject_extra_passages_and_implicit_whole_rewrite(self):
        import desk
        from types import SimpleNamespace
        original = (self.root / 'desk' / '稿件' / STAMP / 'one.md').read_text(encoding='utf8')
        with patch('api.complete', return_value={'ok': True, 'text': '{"1":"多改","2":"补"}', 'route_key': 'same'}):
            answer = revision._passage_revision(original, self.stories['one'], [2], '补', 'same', set(), 'ordinary', 0, 900)
            self.assertEqual(answer['code'], 'bad_passages')
        req = dict(operation='revise_story', reason='质量', note='不合格', id='one', draft_sha256='old')
        with self.assertRaisesRegex(ValueError,'初审退单'):
            desk.cmd_select(SimpleNamespace(root=self.root, date=STAMP, body=json.dumps(req)))

    def test_precise_editor_patch(self):
        from desk_checks import patched
        raw = '\ufeff---\r\nhed: 同名\r\n---\r\n同名\r\n重复重复\r\n'.encode()
        edit = dict(field='body', before='同名', after='正名')
        self.assertEqual(patched(raw, [edit]), raw.replace('\n同名'.encode(), '\n正名'.encode()))
        for changes in [[edit, edit], [dict(edit, before='重复')], [dict(edit, field='via')]]:
            with self.assertRaises(ValueError):
                patched(raw, changes)

    def test_type_trials_are_cached_and_selective(self):
        import type_trials
        html = self.root / (STAMP + '.html')
        html.write_bytes(b'proof')
        css = self.root / 'desk' / '版式' / (STAMP + '.fit.css')
        css.parent.mkdir(exist_ok=True, parents=True)
        css.write_bytes(b'/* manual */')
        pages = [dict(id=k, fit_css=k+'{line-height:1.5}', paper_errors=[], before_fit_px=1450,
                      natural_height_px=1400) for k in ['a1', 'b1']]
        with patch('edition.require_current_layout'), patch('copywrite.compose', return_value={'ok': True}) as compose, \
             patch('prelayout_measure.measure', return_value={'ok': True, 'pages': pages}) as measure, \
             patch('desk.cmd_compose', return_value={'ok': True}):
            for _ in range(2):
                type_trials.run(self.root, STAMP, {'operation': 'trial_layout'})
            compose.assert_called_once()
            measure.assert_called_once()
            choice = dict(operation='apply_layout', pages=['b1'])
            self.assertTrue(type_trials.run(self.root, STAMP, choice)['ok'])
            self.assertIn(b'manual', css.read_bytes())
            self.assertNotIn(b'a1{', css.read_bytes())
            self.assertIn(b'b1{', css.read_bytes())
            self.assertFalse(type_trials.run(self.root, STAMP, choice)['ok'])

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
