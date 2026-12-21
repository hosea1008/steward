"""Session totals from model-reported usage. Keep accounting out of tool results."""
import threading


def _count(value):
    return type(value) is int and value >= 0


class TokenUsage:
    """One counter per conversation and source, shared by concurrent visual requests."""

    def __init__(self):
        self._lock = threading.Lock()
        self._input = self._output = self._missing = 0

    def add(self, inputs, outputs):
        with self._lock:
            if _count(inputs) and _count(outputs):
                self._input += inputs
                self._output += outputs
            else:
                self._missing += 1

    def add_dsh(self, data):
        """Count a settled attempt once, preferring the message over its last stream sample."""
        usage = data.get('usage')
        if usage is None:
            for event in reversed(data.get('stream') or []):
                chunk = event.get('chunk') if event.get('type') == 'chunk' else None
                if chunk and chunk.get('type') == 'usage':
                    usage = chunk.get('usage')
                    break
        usage = usage if isinstance(usage, dict) else {}
        total, outputs = usage.get('totalTokens'), usage.get('outputTokens')
        # DSH separates cache hits from uncached input. Reasoning is already in output.
        inputs = None
        if _count(total) and _count(outputs):
            inputs = total - outputs
        elif total is None:
            parts = [usage.get(key) for key in ('inputTokens', 'cacheReadTokens', 'cacheWriteTokens')]
            if all(map(_count, parts)):
                inputs = sum(parts)
        self.add(inputs, outputs)

    def add_vision(self, usage):
        """OpenAI-compatible prompt counts already include cached input."""
        usage = usage if isinstance(usage, dict) else {}
        self.add(usage.get('prompt_tokens'), usage.get('completion_tokens'))

    def snapshot(self):
        with self._lock:
            return {'input': self._input, 'output': self._output, 'missing': self._missing}
