"""Import current Codex threads into claude_code.raw for upload_incremental.sh.

History and request handling follow ClickHouse/ClickHouse#145602 and #146677.
The local viewer also needs tool calls, reasoning summaries and stable row ids.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path


ROLLOUT = re.compile(r'rollout-.*-([0-9a-f-]{36})(?:_([0-9a-f-]{36}))?\.jsonl')


def header(stream):
    row = json.loads(stream.readline())
    if row.get('type') != 'session_meta' or not row['payload'].get('id'):
        raise ValueError(f'Missing Codex session metadata in {stream.name}')
    return row


class Rollouts:
    def __init__(self, sessions):
        self.home = sessions.parent
        self.threads = defaultdict(list)
        self.files = defaultdict(list)
        self.reverted = set()
        for root in (sessions, self.home / 'archived_sessions'):
            for path in root.rglob('rollout-*.jsonl'):
                if path.is_symlink() or not path.is_file():
                    continue
                ids = ROLLOUT.fullmatch(path.name)
                if ids:
                    owner, revision = ids.groups()
                else:
                    # Older or renamed copies can lack a thread id in the filename.
                    with path.open('rb') as stream:
                        owner, revision = header(stream)['payload']['id'], None
                self.files[revision or owner].append((path, owner))
                if root == sessions:
                    self.threads[owner].append(path)
                if revision:
                    # Archived revisions also make filename-only selection ambiguous.
                    self.reverted.add(owner)

    def current(self):
        # A revert switches the SQLite pointer. The original file can still be
        # present, and can even be newer than the selected file after a sync.
        state = Path(os.environ.get('CODEX_SQLITE_HOME') or self.home) / 'state_5.sqlite'
        selected = {}
        if state.is_file():
            with closing(sqlite3.connect(state.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                selected = dict(db.execute('SELECT id, rollout_path FROM threads'))
        for owner, paths in self.threads.items():
            if owner in selected:
                path = Path(selected[owner]).absolute()
                if path not in paths:
                    if self.home / 'archived_sessions' in path.parents:
                        continue
                    raise ValueError(f'Selected Codex rollout unavailable for {owner}')
            elif len(paths) == 1 and owner not in self.reverted:
                path = paths[0]
            else:
                raise ValueError(f'Cannot identify current Codex rollout for {owner} without {state}')
            yield owner, path

    def rows(self, stream, first, covered, end=None, visible_from=0):
        """Read only the visible prefix of each ancestor, oldest first."""
        meta = first['payload']
        base = meta.get('history_base')
        if base is not None and not (
            isinstance(base, dict) and isinstance(base.get('thread_id'), str)
            and all(type(base.get(k)) is int and base[k] > 0 for k in ('end_ordinal_exclusive', 'end_byte_offset'))
        ):
            raise ValueError('Invalid Codex history reference')
        start = base['end_ordinal_exclusive'] if base else 0
        # Ordinals span files. A decreasing cutoff also rules out cycles.
        if ((base or end) and first.get('ordinal', start) != start
                or end and start >= end['end_ordinal_exclusive']):
            raise ValueError('Invalid Codex history ordinals')
        visible_from = max(visible_from, meta.get('subagent_history_start_ordinal') or 0)
        if meta.get('attached_thread'):
            visible_from = max(visible_from, meta.get('forked_from_ordinal_exclusive', start))
        if base and visible_from < start:
            # history_base identifies an immutable rollout, not the parent's
            # current revision. Never follow a path supplied by the transcript.
            matches = self.files.get(base['thread_id'], [])
            if len(matches) != 1:
                raise ValueError(f'Missing or ambiguous inherited rollout for {meta["id"]}')
            path, owner = matches[0]
            with path.open('rb') as parent:
                origin = header(parent)
                if origin['payload']['id'] != owner or origin['payload'].get('history_mode') != 'paginated':
                    raise ValueError('Wrong inherited Codex session metadata')
                yield from self.rows(parent, origin, covered, base, visible_from)

        ordinal = start + 1
        line_number = 0
        while not end or ordinal < end['end_ordinal_exclusive']:
            remaining = end['end_byte_offset'] - stream.tell() if end else -1
            if end and remaining <= 0:
                break
            line = stream.readline(remaining)
            if not line:
                break
            line_number += 1
            if end and not line.endswith(b'\n'):
                raise ValueError('Codex history cutoff splits a record')
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                if end or visible_from:
                    raise
                continue  # Skip a corrupt or partially written line, keeping physical line numbers.
            if end and row.get('ordinal', ordinal) != ordinal:
                raise ValueError('Invalid Codex history ordinals')
            # Use child-local ids for inherited rows. Cross-thread parentUuid
            # links would make the viewer merge the parent's later turns too.
            number = f'base:{ordinal}' if end else str(line_number)
            covered.add(number)
            if ordinal >= visible_from:
                yield number, row
            ordinal += 1
        if end and (stream.tell() != end['end_byte_offset'] or ordinal != end['end_ordinal_exclusive']):
            raise ValueError('Incomplete or inconsistent inherited Codex history')


def is_context(part):
    if part.get('type') not in ('input_text', 'output_text'):
        return False
    text = part['text'].strip()
    return (text.startswith(('<environment_context>', '<turn_aborted>', '<permissions', '<user_instructions>',
                             '# AGENTS.md instructions', '<skill>', '<subagent_notification>', '<user_shell_command>',
                             '<hook_prompt ', '<codex_internal_context', '<goal_context>',
                             '<agent_message_board_notification>', '<recommended_plugins>',
                             'Another language model started to solve this problem and produced a summary of its thinking process.'))
            # Legacy Codex recorded these warnings as user messages.
            or text.startswith('Warning: The maximum number of unified exec processes you can keep open is')
            or (text.startswith('Warning: apply_patch was requested via ')
                and text.endswith('Use the apply_patch tool instead of exec_command.'))
            or text.startswith('Warning: Your account was flagged for potentially high-risk cyber activity'))


def tool_input(p):
    if p['type'] == 'web_search_call':
        return p.get('action') or {}
    if p['type'] == 'custom_tool_call':
        return {'input': p.get('input', '')}
    args = p.get('arguments', '')
    try:
        parsed = json.loads(args)
        if isinstance(parsed, dict):
            return parsed
    except (TypeError, ValueError):
        pass
    return {'arguments': args}


def tool_output(p):
    output = p.get('output', '')
    if not isinstance(output, str):
        output = json.dumps(output, ensure_ascii=False)
    if p['type'] == 'custom_tool_call_output':
        try:
            decoded = json.loads(output)
            if isinstance(decoded, dict):
                return decoded.get('output', output)
        except ValueError:
            pass
    return output


def token_counts(usage):
    # Codex includes cache hits and writes in input, and reasoning in output.
    read = usage.get('cached_input_tokens', 0)
    write = usage.get('cache_write_input_tokens', 0)
    return dict(input_tokens=max(0, usage['input_tokens'] - read - write), output_tokens=usage['output_tokens'],
                cache_read_input_tokens=read, cache_creation_input_tokens=write)


def parent_thread(meta):
    source = meta.get('source')
    subagent = source.get('subagent') if isinstance(source, dict) else None
    if isinstance(subagent, dict):
        return subagent.get('thread_spawn', {}).get('parent_thread_id')


def convert(first, rows, title='', revision=None):
    meta = first['payload']
    own_id = meta['id']
    prefix = f'{own_id}:{revision}' if revision else own_id
    parent = parent_thread(meta)
    cwd = meta.get('cwd', '')
    model = ''
    records = []
    turns = []
    started = {}
    previous_total = None
    seen = set()
    has_requests = False

    def append(role, content=None, **fields):
        entry = dict(sessionId=parent or own_id, uuid=f'{prefix}:{number}',
                     parentUuid=records[-1]['uuid'] if records else '', timestamp=row.get('timestamp', ''),
                     type=role, cwd=cwd, gitBranch=(meta.get('git') or {}).get('branch', ''),
                     version=meta.get('cli_version', ''), isSidechain=bool(parent), **fields)
        if content is not None:
            entry['message'] = dict(role=role, model=model, content=content)
        records.append(entry)
        return entry

    number, row = 0, first
    append('system', subtype='session_start')
    for number, row in rows:
        kind = row['type']
        p = row.get('payload') or {}
        pt = p.get('type')
        if kind == 'turn_context':
            model = p.get('model') or model
            cwd = p.get('cwd') or cwd
        elif kind == 'world_state':
            model = ((p.get('state') or {}).get('collaboration_mode') or {}).get('model') or model
        elif kind == 'event_msg' and pt == 'task_started':
            started[p.get('turn_id')] = row.get('timestamp')
            has_requests = False
        elif kind == 'event_msg' and pt == 'thread_rolled_back':
            count = p.get('num_turns')
            if type(count) is not int or count < 0:
                raise ValueError('Invalid Codex rollback count')
            if count and turns:
                cut = max(0, len(turns) - count)
                del records[turns[cut]:]
                del turns[cut:]
                has_requests = False
        elif kind == 'response_item' and pt == 'agent_message':
            turns.append(len(records))
        elif kind == 'response_item' and pt == 'message':
            role = p['role']
            if role not in ('user', 'assistant'):
                continue
            parts = p['content']
            if role == 'user':
                # Image-only prompts count as turns. Injected context does not.
                visible = [part for part in parts if not is_context(part)]
                if len(visible) == len(parts) and not (row.get('metadata') or {}).get('realtime_session_end_input'):
                    turns.append(len(records))
                parts = visible
            if p.get('phase') not in (None, 'commentary', 'partial_answer', 'final_answer'):
                continue
            text = '\n'.join(part['text'] for part in parts if part.get('type') in ('input_text', 'output_text'))
            if text.strip():
                if role == 'user':
                    append(role, text, isMeta=bool(re.match(r'\s*<[A-Za-z_]+>', text)))
                else:
                    append(role, [dict(type='text', text=text)])
        elif kind == 'response_item' and pt == 'reasoning':
            text = '\n\n'.join(part.get('text', '') for part in p.get('summary') or p.get('content') or [])
            if text:
                append('assistant', [dict(type='thinking', thinking=text)])
        elif kind == 'response_item' and pt in ('function_call', 'custom_tool_call', 'web_search_call'):
            name = 'web_search' if pt == 'web_search_call' else p.get('name', '')
            append('assistant', [dict(type='tool_use', id=p.get('call_id', ''), name=name, input=tool_input(p))])
        elif kind == 'response_item' and pt in ('function_call_output', 'custom_tool_call_output'):
            append('user', [dict(type='tool_result', tool_use_id=p.get('call_id', ''), content=tool_output(p), is_error=False)])
        elif kind == 'event_msg' and pt == 'task_complete':
            duration = p.get('duration_ms')
            start = started.pop(p.get('turn_id'), None)
            if duration is None and start:
                delta = (datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
                         - datetime.fromisoformat(start.replace('Z', '+00:00')))
                duration = round(delta.total_seconds() * 1000)
            if duration and duration > 0:
                append('system', subtype='turn_duration', durationMs=duration)
        elif kind == 'event_msg' and pt == 'turn_aborted':
            append('user', '[Request interrupted by user]')
        elif kind == 'compacted':
            append('system', subtype='compact_boundary')
        elif kind == 'token_usage_record' or (kind == 'event_msg' and pt == 'token_count'):
            if kind == 'token_usage_record':
                has_requests = True
                response = p.get('response_id')
                if response and response in seen:
                    continue
                seen.add(response)
                usage = p['usage']
            else:
                info = p.get('info') or {}
                usage = info.get('last_token_usage')
                total = info.get('total_token_usage')
                if not usage or (total and total == previous_total):
                    continue
                # Track legacy totals even for already accounted requests. A
                # rate update can repeat the total at the start of the next turn.
                previous_total = total
                if has_requests:
                    continue
            last = records[-1] if len(records) > (turns[-1] if turns else 0) else None
            if not last or last['type'] != 'assistant' or 'usage' in last['message']:
                last = append('assistant', [])
            if p.get('model'):
                last['message']['model'] = p['model']
            last['message']['usage'] = token_counts(usage)

    if title and not parent:
        records.append(dict(sessionId=own_id, uuid=f'{own_id}:summary', type='summary', summary=title))
    return records


def read_titles(index):
    titles = {}
    if index.is_file():
        with index.open('rb') as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if item.get('id') and item.get('updated_at', '') >= titles.get(item['id'], ('', ''))[0]:
                    titles[item['id']] = (item.get('updated_at', ''), item.get('thread_name', ''))
    return {owner: title for owner, (_, title) in titles.items()}


def previous_rows(client, sessions):
    # Only fetch replacement keys, never transcript contents. Include sidechains
    # by sessionId and distinguish them by the thread prefix of their uuid.
    query = """
        SELECT data.uuid::String, data.timestamp::String, basename(path)
        FROM claude_code.raw FINAL
        WHERE data.sessionId::String IN {sessions:Array(String)}
          AND path LIKE '%/rollout-%.jsonl' AND data.type::String NOT IN ('codex_removed', 'summary')
        FORMAT JSONCompactEachRow"""
    keys = defaultdict(dict)
    if sessions:
        result = subprocess.check_output([*client, '-q', query, '--param_sessions=' + repr(sorted(sessions))])
        for uid, ts, name in map(json.loads, result.splitlines()):
            keys[uid.partition(':')[0]][uid, ts] = name
    return keys


def transcript(rollouts, owner, path, title, previous):
    ids = ROLLOUT.fullmatch(path.name)
    revision = ids and ids[2]
    with path.open('rb') as stream:
        first = header(stream)
        if first['payload']['id'] != owner:
            raise ValueError(f'Codex thread id mismatch in {path}')
        # An older synced copy may lack a newer tail already in ClickHouse.
        # Only clear keys from lines we read, or from superseded revisions.
        covered = {'0'}
        records = convert(first, rollouts.rows(stream, first, covered), title, revision)
    project = re.sub('[^A-Za-z0-9]', '-', first['payload'].get('cwd', ''))
    stored = str(rollouts.home / 'projects' / project / path.name)
    # Omitting an already uploaded row leaves it visible in a ReplacingMergeTree.
    # Replace discarded turns and superseded usage under their old sorting key.
    for row in records:
        previous.pop((row['uuid'], row.get('timestamp', '')), None)
    for (uid, timestamp), name in previous.items():
        number = uid.partition(':')[2]
        if revision:
            number = number.removeprefix(revision + ':')
        if (name == path.name and number in covered) or (name != path.name and owner in rollouts.reverted):
            records.append(dict(sessionId=records[0]['sessionId'], uuid=uid, timestamp=timestamp, type='codex_removed'))
    return stored, records


def upload(rollouts, paths, titles, known, force, client):
    # Keep timestamp strings identical to the original Native importer. Date
    # inference would change the sorting key and duplicate rows on re-upload.
    insert = [*client, '--input_format_try_infer_dates=0', '--input_format_try_infer_datetimes=0',
              '-q', 'INSERT INTO claude_code.raw FORMAT JSONEachRow']
    for offset in range(0, len(paths), 100):
        batch = paths[offset:offset + 100]
        existing = set()
        for owner, path in batch:
            if force or path.name in known or owner in rollouts.reverted:
                with path.open('rb') as stream:
                    existing.add(parent_thread(header(stream)['payload']) or owner)
        old = previous_rows(client, existing)
        with subprocess.Popen(insert, stdin=subprocess.PIPE) as proc:
            for owner, path in batch:
                stored, records = transcript(rollouts, owner, path, titles.get(owner), old[owner])
                for row in records:
                    proc.stdin.write((json.dumps(dict(path=stored, data=row), ensure_ascii=False) + '\n').encode())
        if proc.returncode:
            raise SystemExit(proc.returncode)


def main():
    sessions, index, marker, force, *client = sys.argv[1:]
    known = set(sys.stdin.read().splitlines())
    since = Path(marker).stat().st_mtime_ns if Path(marker).is_file() else None
    rollouts = Rollouts(Path(sessions).absolute())
    paths = [(owner, path) for owner, path in rollouts.current()
             if force or path.name not in known or (since is not None and path.stat().st_mtime_ns > since)]
    if paths:
        print(f'Uploading {len(paths)} new/changed Codex thread(s)...', flush=True)
        upload(rollouts, paths, read_titles(Path(index)), known, force, client)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as error:
        sys.exit(f'Codex upload failed: {error}')
