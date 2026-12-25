"""Opt-in operator recordings. No video encoding or file I/O on device threads."""
from __future__ import annotations

from datetime import datetime
from fractions import Fraction
from io import BytesIO
import json
import logging
import queue
import re
import threading
import time

from PIL import Image

from steward.net import HttpError
from ..token_usage import TokenUsage
from .recording_markdown import render_turn


def _name(text):
    # Leave room for a timestamp, camera ID and extension on byte-limited filesystems.
    clean = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', '_', text)
    return clean.encode('utf-8')[:150].decode('utf-8', 'ignore').strip(' .') or '任务'


def _stamp(timestamp):
    return datetime.fromtimestamp(timestamp).strftime('%Y%m%d-%H%M%S-%f')


def _folder(root, instruction, timestamp):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    title = _name(instruction.splitlines()[0])
    stamp = _stamp(timestamp)
    index = 1
    while True:
        suffix = '' if index == 1 else f' ({index})'
        candidate = root / f'{title}{suffix}_{stamp}'
        try:
            candidate.mkdir(mode=0o700)
            return candidate
        except FileExistsError:
            index += 1


def _usage(main, monitor, before=None):
    counts = {}
    for source, current in [('main', main), ('monitor', monitor)]:
        previous = before[source] if before else TokenUsage().snapshot()
        if current is None or previous is None or any(current[k] < previous[k] for k in previous):
            counts[source] = None
            continue
        delta = {k: current[k] - previous[k] for k in previous}
        counts[source] = dict(delta, total=delta['input'] + delta['output'])
    known = [item for item in counts.values() if item is not None]
    total = {k: sum(item[k] for item in known) for k in ('input', 'output', 'total', 'missing')}
    return dict(**counts, combined=total, partial=len(known) != 2 or total['missing'] > 0)


class _Video:
    """Open one MP4 lazily on the encoder thread when its first valid frame arrives."""

    def __init__(self, path, fps, meta):
        self.path, self.fps, self.meta = path, fps, meta
        self.file = None
        self.stream = None
        self.pts = -1

    def add(self, image, elapsed):
        import av
        frame = av.VideoFrame.from_image(image)
        if self.stream is None:
            if self.path.exists():
                raise FileExistsError(self.path.name)
            self.file = av.open(str(self.path), mode='w', format='mp4')
            self.stream = self.file.add_stream('libx264', rate=self.fps)
            self.stream.width, self.stream.height = frame.width, frame.height
            self.stream.pix_fmt = 'yuv420p'
            self.stream.thread_count = 1
            self.stream.options = {'preset': 'ultrafast', 'tune': 'zerolatency', 'crf': '21'}
            self.stream.codec_context.time_base = Fraction(1, 1000)
        self.pts = max(self.pts + 1, round(elapsed * 1000))
        frame.pts, frame.time_base = self.pts, Fraction(1, 1000)
        for packet in self.stream.encode(frame):
            self.file.mux(packet)
        self.meta['frames'] += 1
        self.meta.setdefault('first_ms', self.pts)
        self.meta['last_ms'] = self.pts

    def close(self):
        if self.file is None:
            return
        try:
            if self.stream is not None:
                for packet in self.stream.encode():
                    self.file.mux(packet)
        finally:
            self.file.close()
        if self.meta['frames']:
            self.meta['file'] = self.path.name


class Turn:
    """One accepted instruction. Frame capacity is bounded independently of WAM start/stop events."""

    def __init__(self, folder, number, config, skills, before):
        self.path = folder / f'turn-{number:04d}.json'
        self.before = before
        self.cameras = [c['id'] for c in config.get('cameras', [])]
        self.fps = round(config.get('refresh_fps', 10))
        self.names = {}
        for line in skills.entries.get('factory-wam-operation', {}).get('text', '').splitlines():
            fields = [s.strip(' `') for s in line.strip().strip('|').split('|')]
            if len(fields) == 3 and fields[2].isdigit():
                self.names[fields[1]] = fields[0]
        self.entries = []
        self.results = {}
        self.operations = []
        self.video_prefixes = set()
        self.errors = []
        self.stopped = False
        self.lock = threading.Lock()
        self.current = None
        self.closed = False
        self.started = time.monotonic()
        self.videos = self._videos(self.path.stem)
        self.latest = {}
        self.events = queue.SimpleQueue()
        self.capacity = threading.BoundedSemaphore(90)
        self.writer = threading.Thread(target=self._write_video, name='console-recording', daemon=True)
        self.writer.start()

    def _videos(self, prefix):
        return {cam: _Video(self.path.parent / f'{prefix}_{cam}.mp4', self.fps, dict(frames=0, dropped=0))
                for cam in self.cameras}

    def wam_started(self, prompt, operation_id):
        """Start a fresh clip per operation, including retries with identical prompts."""
        with self.lock:
            if self.closed:
                return
            now = time.monotonic()
            started = time.time()
            name = self.names.get(prompt.strip()) or prompt.strip()
            prefix = f'{_name(name)}_{_stamp(started)}'
            if prefix in self.video_prefixes:
                prefix += f'_{len(self.operations) + 1}'
            self.video_prefixes.add(prefix)
            videos = self._videos(prefix)
            op = dict(task=name, prompt=prompt, operation_id=operation_id, started_at=started,
                      cameras={cam: video.meta for cam, video in videos.items()})
            self.operations.append(op)
            self.current = now, op, videos
            for cam, (jpeg, at) in self.latest.items():
                if now - at <= .25:
                    # This snapshot is already in the full turn.
                    self._queue_frame(jpeg, [(videos[cam], 0.)])

    def _queue_frame(self, jpeg, targets):
        if self.capacity.acquire(blocking=False):
            self.events.put(('frame', jpeg, targets))
        else:
            for video, _ in targets:
                video.meta['dropped'] += 1

    def frame(self, cam, jpeg):
        with self.lock:
            if self.closed:
                return
            now = time.monotonic()
            targets = [(self.videos[cam], now - self.started)]
            if self.current:
                start, _, videos = self.current
                targets.append((videos[cam], now - start))
            else:
                self.latest[cam] = jpeg, now
            self._queue_frame(jpeg, targets)

    def wam_ended(self, result):
        with self.lock:
            if self.current:
                start, op, videos = self.current
                op.update(ended_at=time.time(), duration_s=time.monotonic()-start, result=result)
                self.current = None
                self.latest.clear()
                self.events.put(('end', op['task'], videos))

    def _write_video(self):
        while True:
            event = self.events.get()
            if event is None:
                return
            if event[0] == 'frame':
                _, jpeg, targets = event
                try:
                    # Decode once, keeping the full turn and WAM clip on separate timelines.
                    with Image.open(BytesIO(jpeg)) as source:
                        image = source.convert('RGB')
                except Exception as exc:
                    for video, _ in targets:
                        video.meta['invalid_frames'] = video.meta.get('invalid_frames', 0) + 1
                        video.meta.setdefault('decode_error', str(exc))
                else:
                    for video, elapsed in targets:
                        if 'error' not in video.meta:
                            try:
                                video.add(image, elapsed)
                            except Exception as exc:
                                video.meta['error'] = str(exc)
                finally:
                    self.capacity.release()
                continue
            _, label, videos = event
            for cam, video in videos.items():
                meta = video.meta
                try:
                    video.close()
                except Exception as exc:
                    meta['error'] = str(exc)
                if not meta['frames']:
                    meta.setdefault('error', meta.get('decode_error', '没有收到在线相机画面'))
                error = meta.get('error') or meta.get('decode_error', '')
                if error or meta['dropped']:
                    self.errors.append(f"{label} {cam} {error} 丢帧 {meta['dropped'] + meta.get('invalid_frames', 0)}")

    def close_videos(self):
        """Exclude late camera callbacks before flushing all accepted frames and finalizing files."""
        with self.lock:
            self.closed = True
        self.wam_ended({'state': 'unknown'})
        self.events.put(('end', '全程', self.videos))
        self.events.put(None)
        self.writer.join()

    def finish(self, session_id, thinking, monitor):
        """Drain encoder work and export copies of the same entries and usage shown on screen."""
        ended = time.time()
        self.close_videos()
        messages = []
        calls = {}
        for entry in self.entries:
            row = entry.to_dict()
            if entry.call_id:
                calls[entry.call_id] = entry.id
                row.update(call_id=entry.call_id, result_at=self.results.get(entry.id))
            messages.append(row)
        snapshot = dict(sessionId=session_id, messages=messages, token_usage={})
        if session_id:
            thinking.attach(snapshot, calls, recording=True)
        main = snapshot['token_usage'].get('main')
        if main is None:
            self.errors.append('无法读取主 Agent 会话用量和 Thinking')
        record = dict(session_id=session_id, started_at=messages[0]['t'], ended_at=ended,
                      stopped=self.stopped, messages=messages, wam=self.operations,
                      cameras={cam: video.meta for cam, video in self.videos.items()},
                      token_usage=_usage(main, monitor, self.before),
                      session_token_usage=_usage(main, monitor), recording_errors=self.errors)
        partial = self.path.with_suffix('.json.part')
        with partial.open('x', encoding='utf-8') as output:
            json.dump(record, output, ensure_ascii=False, indent=2)
            output.write('\n')
        partial.rename(self.path)
        markdown = self.path.with_suffix('.md')
        partial = markdown.with_suffix('.md.part')
        partial.write_text(render_turn(record, self.path.name), encoding='utf-8')
        partial.rename(markdown)


class Recorder:
    """Allocate one private directory per recorded instruction, preserving the session turn number."""

    def __init__(self, home, config, thinking, skills, motion):
        self.root = home / 'recordings'
        self.config, self.thinking, self.skills, self.motion = config, thinking, skills, motion
        self.done = threading.Event()
        self.reset()

    def reset(self):
        self.turn = None
        self.number = 0
        self.status = {}
        self.done.set()

    def start(self, text, session_id):
        requested_at = time.time()
        try:
            import av
            av.codec.Codec('libx264', 'w')
            baseline = dict(main=TokenUsage().snapshot(), monitor=self.motion.monitor_tokens.snapshot())
            if session_id:
                baseline['main'] = None
                self.thinking.attach(dict(sessionId=session_id, messages=[], token_usage=baseline), {})
            folder = _folder(self.root, text, requested_at)
            self.turn = Turn(folder, self.number + 1, self.config, self.skills, baseline)
        except Exception as exc:
            self.status = dict(active=False, error=f'录制未启动。{exc}')
            raise HttpError(503, f'无法开始录制，本轮未发送。请检查录制目录和 PyAV 依赖。{exc}') from exc
        self.done.clear()
        self.motion.wam_recorder = self.turn
        self.status = dict(active=True, file=str(self.turn.path))

    def abort(self):
        """Release a prepared writer if the harness rejected the instruction."""
        self.motion.wam_recorder = None
        try:
            self.turn.close_videos()
            for video in self.turn.videos.values():
                if video.file is not None:
                    video.path.unlink(missing_ok=True)
            self.turn.path.parent.rmdir()
        except OSError as exc:
            logging.warning('无法清理未发送的录制目录 %s', exc)
        finally:
            self.turn = None
            self.status = {}
            self.done.set()

    def finish(self, session_id):
        turn = self.turn
        if not turn:
            return
        self.motion.wam_recorder = None
        try:
            turn.finish(session_id, self.thinking, self.motion.monitor_tokens.snapshot())
            error = '，'.join(turn.errors)
        except Exception as exc:
            error = f'录制写入失败。{exc}'
        if error:
            logging.error('控制台录制异常 %s', error)
        self.status = dict(active=False, file=str(turn.path), error=error)
        self.turn = None
        self.done.set()
