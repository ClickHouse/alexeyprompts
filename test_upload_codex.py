"""Codex import regression tests. No ClickHouse connection or real sessions needed."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from upload_codex import Rollouts, transcript


THREAD = '11111111-1111-4111-8111-111111111111'
REVISION = '22222222-2222-4222-8222-222222222222'
CHILD = '33333333-3333-4333-8333-333333333333'


def message(role, text, **fields):
    part = dict(type='input_text' if role == 'user' else 'output_text', text=text)
    return 'response_item', dict(type='message', role=role, content=[part], **fields)


def usage(n):
    return dict(input_tokens=n, cached_input_tokens=3, cache_write_input_tokens=2, output_tokens=1)


def legacy(n, total):
    return 'event_msg', dict(type='token_count', info=dict(last_token_usage=usage(n), total_token_usage=usage(total)))


def request(response_id, n):
    return 'token_usage_record', dict(response_id=response_id, model='gpt-6-sol', usage=usage(n))


def write(root, owner, rows, revision=None, base=None, **meta):
    root.mkdir(parents=True, exist_ok=True)
    suffix = owner if not revision else owner + '_' + revision
    path = root / f'rollout-2026-12-22T18-00-00-{suffix}.jsonl'
    start = base['end_ordinal_exclusive'] if base else 0
    first = dict(id=owner, cwd='/test/project', history_base=base, **meta)
    with path.open('wb') as stream:
        for i, (kind, payload) in enumerate([('session_meta', first)] + rows, start):
            row = dict(type=kind, ordinal=i, payload=payload, timestamp=f'2026-12-22T18:00:{i:02d}Z')
            stream.write((json.dumps(row, ensure_ascii=False) + '\n').encode())
    return path, dict(thread_id=revision or owner, end_ordinal_exclusive=i + 1, end_byte_offset=path.stat().st_size)


def prompts(records):
    return [r['message']['content'] for r in records if r['type'] == 'user']


class TestUploadCodex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.sessions = self.home / 'sessions'
        env = patch.dict(os.environ, CODEX_SQLITE_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def read(self, owner=THREAD, previous=None):
        rollouts = Rollouts(self.sessions)
        path = dict(rollouts.current())[owner]
        return transcript(rollouts, owner, path, 'Title', previous or {})[1]

    def test_legacy_rollback_after_upload(self):
        rows = [message('user', 'Keep'), message('assistant', 'Kept'), legacy(10, 10),
                message('user', 'Discard'), message('assistant', 'Discarded'), legacy(20, 30)]
        path, _ = write(self.sessions, THREAD, rows)
        old = self.read()
        keys = {(r['uuid'], r['timestamp']): path.name for r in old if 'timestamp' in r}
        rows += [message('user', '<turn_aborted>Interrupted</turn_aborted>'),
                 message('user', 'Warning: The maximum number of unified exec processes you can keep open is 32'),
                 message('user', 'Warning: Your account was flagged for potentially high-risk cyber activity'),
                 message('user', ' Warning: apply_patch was requested via exec_command. '
                                 'Use the apply_patch tool instead of exec_command.\n'),
                 ('event_msg', dict(type='thread_rolled_back', num_turns=1)),
                 message('user', 'Replacement'), message('assistant', 'New answer'), legacy(30, 40)]
        write(self.sessions, THREAD, rows)
        records = self.read(previous=keys)
        self.assertEqual(prompts(records), ['Keep', 'Replacement'])
        self.assertEqual([r['message']['usage']['input_tokens'] for r in records if r['type'] == 'assistant'], [5, 25])
        self.assertEqual(records[3]['parentUuid'], old[2]['uuid'])
        self.assertEqual([r['uuid'] for r in records if r['type'] == 'codex_removed'], [old[3]['uuid'], old[4]['uuid']])
        self.assertNotIn('Discard', json.dumps(records))

    def test_upgrade_preserves_keys_and_newer_tail(self):
        rows = [message('user', 'Keep'), message('assistant', 'Kept'), legacy(10, 10)]
        path, _ = write(self.sessions, THREAD, rows)
        # The SQL importer used zero-based line numbers and separate usage rows.
        old = {(f'{THREAD}:{i}', f'2026-12-22T18:00:{i:02d}Z'): path.name for i in range(5)}
        records = self.read(previous=old)
        self.assertEqual(records[2]['message']['usage']['input_tokens'], 5)
        self.assertEqual([(r['uuid'], r['timestamp']) for r in records if r['type'] == 'codex_removed'],
                         [(f'{THREAD}:3', '2026-12-22T18:00:03Z')])

    def test_image_only_prompt_starts_a_turn(self):
        rows = [message('user', 'Keep'), message('assistant', 'Kept'),
                ('response_item', dict(type='message', role='user', content=[dict(type='input_image')])),
                message('assistant', 'Discarded'), request('image', 30),
                ('event_msg', dict(type='thread_rolled_back', num_turns=1))]
        write(self.sessions, THREAD, rows)
        records = self.read()
        self.assertEqual(prompts(records), ['Keep'])
        self.assertNotIn('Discarded', json.dumps(records))
        self.assertNotIn('usage', records[2]['message'])

    def test_resumed_usage_and_tools(self):
        start = 'event_msg', dict(type='task_started')
        rows = [('turn_context', dict(model='gpt-6-astra')), message('user', 'Warning: check this'),
                message('assistant', 'First'), legacy(10, 10), legacy(10, 10),
                start, message('user', 'Next'),
                ('response_item', dict(type='function_call', name='test', call_id='a', arguments='{"x":1}')),
                request('one', 20), request('one', 20), legacy(20, 30),
                ('response_item', dict(type='function_call_output', call_id='a', output='ok')),
                start, message('user', 'Last'), legacy(20, 30), request('two', 30), legacy(30, 60),
                message('assistant', 'Partial', phase='partial_answer'), request('three', 40)]
        path, _ = write(self.sessions, THREAD, rows)
        with path.open('ab') as stream:
            stream.write(b'{truncated\n')
        records = self.read()
        self.assertEqual(records, self.read())
        self.assertEqual(records[1]['message']['content'], 'Warning: check this')
        msgs = [r['message'] for r in records if r['type'] == 'assistant']
        self.assertEqual([m['model'] for m in msgs], ['gpt-6-astra'] + ['gpt-6-sol'] * 3)
        self.assertEqual([m['usage']['input_tokens'] for m in msgs], [5, 15, 25, 35])
        self.assertEqual(msgs[1]['usage'], dict(input_tokens=15, output_tokens=1,
                                                cache_read_input_tokens=3, cache_creation_input_tokens=2))
        self.assertEqual(msgs[1]['content'][0]['input'], {'x': 1})
        self.assertEqual(msgs[2]['content'], [])
        self.assertEqual(msgs[3]['content'][0]['text'], 'Partial')

    def test_revert_and_fork(self):
        original, base = write(self.sessions, THREAD, [message('user', 'café')], history_mode='paginated')
        with original.open('ab') as stream:
            stream.write(b'unreadable after cutoff\n')
        selected, fork = write(self.sessions, THREAD, [message('user', 'current')], REVISION, base, history_mode='paginated')
        with self.assertRaises(ValueError):
            self.read()
        with sqlite3.connect(self.home / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?, ?)', (THREAD, str(selected)))
        db.close()
        self.assertEqual(prompts(self.read()), ['café', 'current'])
        write(self.sessions, CHILD, [message('user', 'child')], base=fork)
        child = self.read(CHILD)
        self.assertEqual(prompts(child), ['café', 'current', 'child'])
        self.assertTrue(all(r['uuid'].startswith(CHILD) for r in child))
        selected.unlink()
        with self.assertRaises(ValueError):
            self.read()

    def test_private_or_incomplete_parent(self):
        parent, base = write(self.home / 'archived_sessions', THREAD, [message('user', 'private')], history_mode='paginated')
        rows = [message('user', 'visible')]
        write(self.sessions, CHILD, rows, base=base, attached_thread=True)
        self.assertEqual(prompts(self.read(CHILD)), ['visible'])
        source = dict(subagent=dict(thread_spawn=dict(parent_thread_id=THREAD)))
        write(self.sessions, CHILD, rows, base=base, source=source,
              subagent_history_start_ordinal=base['end_ordinal_exclusive'] + 1)
        child = self.read(CHILD)
        self.assertEqual(prompts(child), ['visible'])
        self.assertTrue(all(r['isSidechain'] and r['sessionId'] == THREAD for r in child))
        for key in ('end_byte_offset', 'end_ordinal_exclusive'):
            write(self.sessions, CHILD, rows, base={**base, key: base[key] - 1})
            with self.assertRaises(ValueError):
                self.read(CHILD)
        parent.unlink()
        write(self.sessions, CHILD, rows, base=base)
        with self.assertRaises(ValueError):
            self.read(CHILD)


if __name__ == '__main__':
    unittest.main()
