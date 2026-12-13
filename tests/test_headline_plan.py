"""Headlines must remain editorial preferences within valid whole-issue plans."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import page_work


class HeadlinePlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stamp = '2026-11-30'
        self.items = []
        self.rows = []
        self.evidence = {}
        self.add('headline', '人工智能', 1000)
        self.add('companion', '科技', 400)
        self.add('heavy', '人工智能', 2600, kind='深挖', heavy=True)
        self.add('b2', '人工智能', 2400)
        self.add('c1', '科技', 2400)
        self.add('c2', '科技', 2400)
        self.add('d1', '娱乐', 2400)
        self.add('d2', '娱乐', 2400)
        self.add('f1', '动漫', 2400)

    def add(self, sid, line, chars, kind='普通', heavy=False):
        self.items.append({'id': sid, 'line': line, 'kind': kind})
        self.rows.append({'id': sid, 'ok': True, 'body_chars': chars})
        self.evidence[sid] = {'id': sid, 'sources': [{'kind': 'primary', 'origin': 'source'}]}
        if heavy:
            self.heavy = sid

    def plan(self):
        return page_work.plan(self.root, self.stamp,
            {'items': self.items, 'quality': {'ok': True, 'items': self.rows, 'heavy_ids': [self.heavy]}},
            stories=self.evidence)

    def save_headline(self, sid, *, pending=False, stamp=None):
        path = (self.root / '.qwen' / 'tmp' / f'pending-layout-{self.stamp}.json' if pending
                else self.root / 'desk' / '版式' / f'{self.stamp}.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {'pages': [{'id': 'a1', 'lead': sid}]}
        if stamp is not None:
            data['date'] = stamp
        path.write_text(json.dumps(data), encoding='utf-8')

    def test_revision_uses_full_page_slack_and_offers_other_stories(self):
        self.rows[-1]['body_chars'] = 1100
        self.add('f2', '动漫', 910)
        result = self.plan()
        self.assertFalse(result['ok'])
        change, = result['revision_plan']['revisions']
        self.assertEqual(change['page_extra_range'], [190, 790])
        self.assertEqual(change['max_chars'] - change['min_chars'], 600)
        self.assertEqual({change['id'], *change['alternative_ids']}, {'f1', 'f2'})
        for row in self.rows:
            if row['id'] in ('f1', 'f2'):
                row['body_chars'] += 95
        self.assertTrue(self.plan()['ok'])

    def test_underfilled_issue_reports_page_gap_without_passing_or_changing_quality(self):
        self.rows[-1]['body_chars'] = 1933
        quality = {'ok': False, 'volume_only': True, 'errors': ['正文不足'], 'body_chars': 17933,
                   'items': self.rows, 'heavy_ids': [self.heavy]}
        result = page_work.plan(self.root, self.stamp, {'quality': quality, 'items': self.items},
                                stories=self.evidence)
        self.assertFalse(result['ok'])
        self.assertEqual(result['pages'], [])
        self.assertEqual(result['revision_plan']['revisions'][0]['page_extra_range'], [267, 867])
        self.assertFalse(quality['ok'])
        self.assertEqual(quality['body_chars'], 17933)
        self.assertEqual(self.rows[-1]['body_chars'], 1933)

    def test_companion_wins_when_both_front_choices_are_possible(self):
        result = self.plan()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['pages'][0]['lead'], 'headline')
        self.assertEqual(result['pages'][0]['articles'], ['companion'])
        self.assertEqual(len(result['pages']), 8)

    def test_eligible_companions_closest_to_front_target_tried_first(self):
        next(row for row in self.rows if row['id'] == 'c1')['body_chars'] = 2000
        self.add('closer-companion', '科技', 480)
        result = self.plan()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['pages'][0]['articles'], ['closer-companion'])

    def test_existing_valid_headline_precedes_other_possible_lead(self):
        self.rows = [row for row in self.rows if row['id'] != 'b2']
        self.items = [item for item in self.items if item['id'] != 'b2']
        del self.evidence['b2']
        self.add('remainder', '人工智能', 1400)
        self.add('existing-lead', '人工智能', 1000)
        self.save_headline('existing-lead')
        result = self.plan()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['pages'][0]['lead'], 'existing-lead')
        self.assertEqual(result['pages'][0]['articles'], ['companion'])

    def test_saved_pending_headline_and_invalid_headline_fallback(self):
        self.save_headline('not-in-lineup')
        self.save_headline('headline', pending=True)
        result = self.plan()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['pages'][0]['lead'], 'headline')
        self.assertEqual(result['pages'][0]['articles'], ['companion'])

    def test_existing_headline_losing_evidence_is_not_preferred(self):
        self.rows = [row for row in self.rows if row['id'] != 'b2']
        self.items = [item for item in self.items if item['id'] != 'b2']
        del self.evidence['b2']
        self.add('remainder', '人工智能', 1400)
        self.add('unqualified-lead', '人工智能', 1000)
        self.evidence['unqualified-lead']['sources'] = []
        self.save_headline('unqualified-lead')
        result = self.plan()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['pages'][0]['lead'], 'headline')

    def test_companion_needed_on_inner_page_falls_back_to_single_lead(self):
        next(row for row in self.rows if row['id'] == 'c1')['body_chars'] = 2000
        result = self.plan()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['pages'][0]['lead'], 'headline')
        self.assertEqual(result['pages'][0]['articles'], [])
        c_pages = [p for p in result['pages'] if p['id'].startswith('c')]
        self.assertTrue(any('companion' in [p['lead'], *p['articles']] for p in c_pages))


if __name__ == '__main__':
    unittest.main()
