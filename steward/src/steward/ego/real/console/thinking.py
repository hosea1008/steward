"""Read display text and token usage together from the current DSH session."""
from collections import deque
import json
from pathlib import Path
import re
import threading

import zstandard

from ..token_usage import TokenUsage


def _session_data(path: Path, session_id: str, window=400):
    blocks = deque(maxlen=window)
    usage = TokenUsage()
    with zstandard.open(path, 'rt', encoding='utf-8') as stream:
        header = json.loads(next(stream, '{}'))
        if header.get('type') != 'session' or header.get('id') != session_id:
            raise ValueError('session header mismatch')
        for line in stream:
            row = json.loads(line)
            if row.get('type') in ('assistant/message', 'assistant/attempt'):
                usage.add_dsh(row['data'])
            if row.get('type') != 'assistant/message':
                continue
            parts = row['data']['message']['content']
            thinking = ''.join(p['text'] for p in parts if p['type'] == 'reasoning').strip()
            if thinking:
                calls = [p['id'] for p in parts if p['type'] == 'tool-call']
                reply = ''.join(p['text'] for p in parts if p['type'] == 'text').strip()
                blocks.append((row['time'] / 1000, calls, reply, thinking))
    return blocks, usage.snapshot()


class SessionThinking:
    """Cache only the selected session's display data, independently of device and chat locks."""

    def __init__(self, home: Path):
        self.root = home / 'sessions'
        self._lock = threading.Lock()
        self._version = None
        self._data = None

    def _read(self, session_id, window=400):
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', session_id):
            raise ValueError('invalid session id')
        paths = list(self.root.glob(f'*/{session_id}/session.v4.jsonl.zstd'))
        if not paths:
            return (), None
        if len(paths) != 1 or paths[0].resolve() != paths[0].absolute():
            raise ValueError('ambiguous session path')
        path = paths[0]
        with self._lock:
            stat = path.stat()
            version = (path, stat.st_ino, stat.st_mtime_ns, stat.st_size, window)
            if version != self._version:
                self._data = _session_data(path, session_id, window)
                self._version = version
            return self._data

    def attach(self, snapshot, call_ids, *, recording=False):
        """Annotate the first visible output. Exports may span more than one web window."""
        try:
            window = max(400, len(snapshot['messages'])) if recording else 400
            blocks, usage = self._read(snapshot['sessionId'], window)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, zstandard.ZstdError):
            snapshot['thinking_error'] = True
            return
        snapshot.setdefault('token_usage', {})['main'] = usage
        if not blocks:
            return
        messages = {m['id']: m for m in snapshot['messages']}
        replies = [m for m in messages.values() if m['role'] == 'assistant']
        for timestamp, calls, reply, thinking in blocks:
            targets = [call_ids[c] for c in calls if c in call_ids and call_ids[c] in messages]
            if reply:
                # Text events have no call ID. Match the exact reply near its DSH commit.
                matches = [m for m in replies if m['text'] == reply and abs(m['t'] - timestamp) <= 5]
                if matches:
                    targets.append(min(matches, key=lambda m: abs(m['t'] - timestamp))['id'])
            if targets:
                messages[min(targets)]['thinking'] = thinking
                if recording:
                    messages[min(targets)]['thinking_at'] = timestamp
