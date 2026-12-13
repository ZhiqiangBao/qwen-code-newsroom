"""Offline tests for daily original collection and the selection-facing feed."""
import datetime
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import catalog
import desk
import source_archive


class CollectionOriginals(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        today = datetime.date.today()
        self.stamp = (today + datetime.timedelta(days=(6 - today.weekday()) % 7 or 7)).isoformat()
        self.args = SimpleNamespace(root=str(self.root), date=self.stamp, line='科技')
        self.good = 'https://example.org/good'
        self.bad = 'https://example.org/bad'
        self.legacy = 'https://example.org/legacy'
        self.text = '原件正文中有能够找到的特定离线测试文字。' + '这是用于原件保存与离线读取的完整测试内容。' * 12
        self.body = ('<html><body><p>' + self.text + '</p></body></html>').encode('utf-8')
        self.long_rss = '这是足够长的订阅摘要但它不能替代原件正文。' * 12
        def entry(url, rank):
            return {'url': url, 'title': '测试条目', 'source': '测试来源', 'date': today.isoformat(),
                    'role': 'article', 'rank': rank, 'excerpt': self.long_rss}
        self.rows = [entry(self.bad, 1), entry(self.good, 2), entry(self.legacy, 3)]
        self.feeds = {line: [] for line in catalog.LINES}
        self.feeds['科技'] = self.rows
        source_archive.merge(self.root, self.stamp, [{'url': self.legacy, 'line': '科技',
                              'title': '历史摘要', 'excerpt': '保留历史摘要', 'excerpt_origin': 'rss'}])

    def test_div_news_article_uses_visible_body_and_keeps_hashed_original(self):
        url = 'https://myanimelist.net/news/12345'
        article = ('<div class="news-container "><a href="' + url + '">Title</a>'
                   '<div class="content clearfix">A <b>quoted</b> title<br><br>'
                   + 'Verified facts. ' * 15 + '<script>Hidden</script></div></div>'
                   + '<p>' + 'Reader comments ' * 22 + '</p>')
        raw = article.encode()
        self.assertTrue(catalog._material_text(article).startswith("A quoted title\nVerified facts."))
        with patch.object(source_archive, '_body', return_value='old sidebar text'):
            source_archive.save_response(self.root, self.stamp, url, raw, 'text/html', url)
        def record():
            return next(row for row in source_archive.read(self.root, self.stamp)['materials'] if row['url'] == url)
        prior = record()['snapshot']
        self.assertEqual(source_archive.refresh_news_bodies(self.root, self.stamp), 1)
        self.assertEqual(source_archive.refresh_news_bodies(self.root, self.stamp), 0)
        row = record()
        self.assertTrue(source_archive._valid_snapshot(self.root, row))
        self.assertEqual((self.root / prior['raw_path']).read_bytes(), raw)
        self.assertEqual((self.root / prior['body_path']).read_text(encoding='utf8'), 'old sidebar text')
        self.assertNotIn('Reader comments', row['excerpt'])
        self.assertNotIn('Hidden', row['excerpt'])
        self.assertIn('Verified facts', row['excerpt'])

    def test_daily_batch_fetches_fulltext_and_feed_excludes_failure(self):
        calls = []
        def get(url, timeout):
            calls.append((url, timeout))
            if url == self.bad:
                return 503, b'', 'text/html'
            if url == self.legacy:
                return 404, b'', 'text/html'
            return 200, self.body, 'text/html; charset=utf-8'
        sources = ([], self.feeds, [{'id': 'local', 'status': 'ok'}])
        with patch.object(desk, '_cfg', return_value={}), \
             patch.object(catalog, 'collect_sources', return_value=sources), \
             patch.object(desk, 'cmd_quotes', return_value={}), \
             patch.object(catalog, 'get_public', side_effect=get):
            result = desk.cmd_collect(self.args)
            self.assertTrue(result['ok'])
            self.assertEqual({x[0] for x in calls}, {self.good, self.bad, self.legacy})
            self.assertTrue(all(x[1] == 8 for x in calls))
            self.assertEqual(result['originals_saved'], 1)
            available = source_archive.available_originals(self.root, self.stamp)
            self.assertEqual(set(available), {self.good})
            self.assertIn(self.text, (self.root / available[self.good]['body_path']).read_text(encoding='utf-8'))
            archived = source_archive.read(self.root, self.stamp)['materials']
            self.assertNotIn(self.bad, [x['url'] for x in archived])
            self.assertEqual(next(x for x in archived if x['url'] == self.legacy)['excerpt'], '保留历史摘要')
            calls.clear()
            feed = desk.cmd_feed(self.args)
            self.assertEqual([x['url'] for x in feed['materials']], [self.good])
            self.assertEqual(feed['clues'], [])
            self.assertEqual(feed['fetch_urls'], [])
            self.assertEqual(calls, [])
            desk.cmd_collect(self.args)
            self.assertNotIn(self.good, [x[0] for x in calls])

    def test_ranked_fetches_are_bounded_and_concurrent(self):
        today = datetime.date.today().isoformat()
        feeds = {line: [] for line in catalog.LINES}
        for line in ('科技', '人工智能'):
            for n in range(7):
                feeds[line].append({'url': f'https://example.org/{line}/{n}', 'date': today,
                                    'role': 'article', 'rank': n + 1, 'labs': ['重点'] if n == 6 else []})
        lock = threading.Lock()
        active = peak = 0
        called = []
        def get(url, timeout):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                called.append(url)
            time.sleep(0.03)
            with lock:
                active -= 1
            return 503, b'', 'text/html'
        with patch.object(catalog, 'get_public', side_effect=get):
            rows = catalog.collect_materials(feeds, [], today)
        self.assertEqual(rows, [])
        self.assertEqual(len(called), 10)
        self.assertTrue(any(url.endswith('/6') for url in called))
        self.assertLessEqual(peak, 6)
        self.assertGreater(peak, 1)

    def test_archive_limit_does_not_promote_unsaved_article(self):
        sources = ([], self.feeds, [{'id': 'local', 'status': 'ok'}])
        with patch.object(desk, '_cfg', return_value={}), \
             patch.object(catalog, 'collect_sources', return_value=sources), \
             patch.object(desk, 'cmd_quotes', return_value={}), \
             patch.object(catalog, 'get_public', return_value=(200, self.body, 'text/html; charset=utf-8')), \
             patch.object(source_archive, 'MAX_ARTICLES', 0):
            result = desk.cmd_collect(self.args)
        self.assertEqual(result['originals_saved'], 0)
        self.assertEqual(source_archive.available_originals(self.root, self.stamp), {})
        self.assertTrue(result['original_errors'])


if __name__ == '__main__':
    unittest.main()
