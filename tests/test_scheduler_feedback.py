"""Regression coverage for unattended editor feedback and layout routing."""
import io
import json
import sys
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '.qwen' / 'tools'))
import copywrite
import scheduled_run as scheduler


def use(call_id, tool):
    return {'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'id': call_id, 'name': tool}]}}


def result(call_id, error, content):
    return {'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': call_id, 'is_error': error, 'content': content}]}}


def read_events(events):
    stream = io.BytesIO(b''.join((json.dumps(item) + '\n').encode('utf-8') for item in events))
    log = io.BytesIO()
    disconnected = threading.Event()
    scheduler._read_editor_events(stream, log, disconnected)
    return disconnected.is_set(), [json.loads(line) for line in log.getvalue().splitlines()]


class SchedulerFeedbackTests(unittest.TestCase):
    def test_successful_file_and_desk_results_with_historical_text_do_not_disconnect(self):
        history = 'MCP desk server awaiting approval; tools are not loaded'
        events = [use('file', 'read_file'), result('file', False, history),
                  use('desk', 'mcp__desk__pack'), result('desk', False, history),
                  use('file-error', 'read_file'), result('file-error', True, history)]
        disconnected, log = read_events(events)
        self.assertFalse(disconnected)
        self.assertFalse(any(row['type'] == 'desk_failure' for row in log))
        self.assertEqual([row['tool'] for row in log], ['read_file', 'mcp__desk__pack', 'read_file'])
        self.assertNotIn('awaiting approval', json.dumps(log))

    def test_correlated_failed_desk_tool_disconnects_and_records_safe_reason(self):
        disconnected, log = read_events([
            use('desk', 'mcp__desk__pack'),
            result('desk', True, 'MCP server connection closed; private diagnostics')])
        self.assertTrue(disconnected)
        self.assertIn({'type': 'desk_failure', 'tool': 'mcp__desk__pack',
                       'reason': 'connection_closed'}, log)
        self.assertNotIn('private diagnostics', json.dumps(log))
        disconnected, _ = read_events([result('unknown', True, 'desk server awaiting approval')])
        self.assertFalse(disconnected)

    def test_current_eligible_issue_repairs_formal_layout_before_saved_proof(self):
        journal = SimpleNamespace(record=lambda *args, **kwargs: None)
        args = SimpleNamespace(node='node', qwen_cli='qwen')
        context = ('fingerprint', {'story'}, ['a1'], {'figure'})
        with patch.object(scheduler, 'layout_lock', side_effect=lambda stamp: nullcontext()), \
             patch.object(scheduler.publish, 'receipt_context', side_effect=ValueError('not reviewed')), \
             patch.object(copywrite, 'pack', return_value={'quality': {'ok': True}}), \
             patch.object(scheduler.lineup_recovery, 'status', return_value={'open_slots': []}), \
             patch.object(scheduler.page_work, 'plan', return_value={'ok': True}), \
             patch.object(scheduler, 'prepare_layout', side_effect=[(None, 'makeup', '版面缺陷'), (context, '', '')]) as formal, \
             patch.object(scheduler, 'preflight'), \
             patch.object(scheduler, 'command', return_value=(0, Path('unused'), Path('unused'))), \
             patch.object(scheduler, 'review_reading_proof', side_effect=AssertionError('旧样报不可截断正式修版')):
            answer = scheduler.layout_only(args, journal, '2026-11-30', time.monotonic() + 300)
        self.assertEqual(answer['outcome'], 'layout_reviewed')
        self.assertEqual(answer['fingerprint'], 'fingerprint')
        self.assertEqual(formal.call_count, 2)


if __name__ == '__main__':
    unittest.main()
