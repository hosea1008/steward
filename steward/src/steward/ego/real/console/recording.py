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
from .adapters import mjpeg_frames
from .recording_markdown import render_turn
from .third_camera import PacketVideo


def _name(text):
    # Leave room for a timestamp and collision suffix on byte-limited filesystems.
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
        candidate = root / f'{stamp}_{title}{suffix}'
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

    def __init__(self, folder, number, config, skills, before, poses=None, frames=None):
        self.path = folder / f'turn-{number:04d}.json'
        self.before = before
        self.names = {}
        for line in skills.entries.get('factory-wam-operation', {}).get('text', '').splitlines():
            fields = [s.strip(' `') for s in line.strip().strip('|').split('|')]
            if len(fields) == 3 and fields[2].isdigit():
                self.names[fields[1]] = fields[0]
        self.entries = []
        self.results = {}
        self.inferences = []
        self.operations = []
        self.errors = []
        self.stopped = False
        self.lock = threading.Lock()
        self.current = None
        self.closed = False
        self.started = time.monotonic()
        self.timeline_start = time.time()
        self.poses = poses
        self.pose_samples = []
        third = config.get('third_camera')
        rates = {c['id']: round(config.get('refresh_fps', 10)) for c in config.get('cameras', [])}
        if third and not third.get('rtsp_url'):
            rates['third'] = third['fps']
        self.videos = {cam: _Video(folder / f'{self.path.stem}_{cam}.mp4', rate, dict(frames=0, dropped=0))
                       for cam, rate in rates.items()}
        self.rtsp = None
        if third and third.get('rtsp_url'):
            self.rtsp = PacketVideo(folder / f'{self.path.stem}_third.mp4', third['fps'], self.started)
            self.videos['third'] = self.rtsp
        self.cameras = list(self.videos)
        self.events = queue.SimpleQueue()
        self.capacity = dict.fromkeys(rates, threading.BoundedSemaphore(90))
        if third and not self.rtsp:
            # A burst on the remote stream must not consume the onboard queue's slots.
            self.capacity['third'] = threading.BoundedSemaphore(third['fps'])
        self.third_stop = threading.Event()
        self.last_third_sample = self.started
        self.third_reader = None
        self.writer = threading.Thread(target=self._write_video, name='console-recording', daemon=True)
        self.writer.start()
        if poses is not None:
            try:
                poses.begin_recording(self.started, self.pose_samples)
            except Exception:
                self.events.put(None)
                self.writer.join()
                raise
        if third and not self.rtsp:
            self.third_reader = threading.Thread(target=self._record_third,
                                                 args=(third['stream_url'], config['request_timeout_s'],
                                                       frames, 1 / config.get('refresh_fps', 10)),
                                                 name='console-recording-third', daemon=True)
            try:
                self.third_reader.start()
            except RuntimeError as exc:
                self.third_reader = None
                self.videos['third'].meta['error'] = f'无法启动第三人称录像线程。{exc}'

    def inference(self, event):
        """Pair private DSH events by attempt. A killed process may leave the last end unknown."""
        attempt, status, stamp = event.get('attempt'), event.get('status'), event.get('time_ms')
        if type(attempt) is not int or attempt < 1 or type(stamp) is not int or not 0 < stamp < 10**14:
            self.errors.append('主 Agent 推理时间事件无效，回放可能缺少片段。')
            return
        offset = stamp - round(self.timeline_start * 1000)
        if status == 'start' and attempt == len(self.inferences) + 1:
            self.inferences.append(dict(attempt=attempt, started_at=stamp/1000, start_ms=offset,
                                        ended_at=None, end_ms=None, status='incomplete'))
        elif (status in ('completed', 'error', 'aborted', 'incomplete') and attempt <= len(self.inferences)
              and self.inferences[attempt-1]['end_ms'] is None and offset >= self.inferences[attempt-1]['start_ms']):
            self.inferences[attempt-1].update(ended_at=stamp/1000, end_ms=offset, status=status)
        else:
            self.errors.append('主 Agent 推理时间事件不匹配，请核对录制时间轴。')

    def _record_third(self, url, timeout, frames, period):
        """Record at source rate, sharing only sampled external frames with the observer."""
        meta = self.videos['third'].meta
        next_sample = 0.
        while not self.third_stop.is_set():
            try:
                for jpeg, sequence in mjpeg_frames(url, timeout, self.third_stop):
                    self.frame('third', jpeg)
                    now = time.monotonic()
                    if frames is not None and now >= next_sample:
                        if frames.received('third', jpeg, sequence=sequence):
                            self.last_third_sample = now
                        next_sample = now + period
            except Exception as exc:
                if self.third_stop.is_set():
                    return
                meta['stream_interruptions'] = meta.get('stream_interruptions', 0) + 1
                meta['stream_error'] = str(exc)
                self.third_stop.wait(.5)

    def wam_started(self, prompt, operation_id):
        """Order operation boundaries with camera callbacks, even when encoding lags."""
        with self.lock:
            if self.closed:
                return
            now = time.monotonic()
            name = self.names.get(prompt.strip()) or prompt.strip()
            op = dict(task=name, prompt=prompt, operation_id=operation_id, started_at=time.time(),
                      start_ms=round((now - self.started) * 1000),
                      cameras={cam: dict(frames=0, dropped=0) for cam in self.cameras})
            self.operations.append(op)
            self.current = now, op
            self.events.put(('start', op, now - self.started))

    def frame(self, cam, jpeg):
        with self.lock:
            if self.closed:
                return
            if self.capacity[cam].acquire(blocking=False):
                self.events.put(('frame', cam, jpeg, time.monotonic() - self.started))
            else:
                self.videos[cam].meta['dropped'] += 1
                if self.current:
                    self.current[1]['cameras'][cam]['dropped'] += 1

    def wam_ended(self, result):
        with self.lock:
            if self.current:
                start, op = self.current
                now = time.monotonic()
                op.update(ended_at=time.time(), duration_s=now-start, result=result,
                          end_ms=round((now - self.started) * 1000))
                self.current = None
                self.events.put(('end',))

    @staticmethod
    def _index_frame(segment, video):
        # Index successfully encoded frames, never input counts or nominal FPS.
        segment.setdefault('start_frame', video.meta['frames'] - 1)
        segment.setdefault('first_ms', video.pts)
        segment['last_ms'] = video.pts
        segment['frames'] += 1

    def _write_video(self):
        active = None
        latest = {}
        while (event := self.events.get()) is not None:
            if event[0] == 'start':
                _, op, elapsed = event
                active = op['cameras']
                # Preserve the previous clip's leading snapshot without encoding it twice.
                for cam, at in latest.items():
                    if elapsed - at <= .25:
                        self._index_frame(active[cam], self.videos[cam])
                latest.clear()
                continue
            if event[0] == 'end':
                active = None
                continue
            _, cam, jpeg, elapsed = event
            video = self.videos[cam]
            try:
                if 'error' in video.meta:
                    continue
                try:
                    with Image.open(BytesIO(jpeg)) as source:
                        image = source.convert('RGB')
                except Exception as exc:
                    for meta in ([video.meta, active[cam]] if active else [video.meta]):
                        meta['invalid_frames'] = meta.get('invalid_frames', 0) + 1
                        meta.setdefault('decode_error', str(exc))
                    continue
                try:
                    video.add(image, elapsed)
                except Exception as exc:
                    video.meta['error'] = str(exc)
                    continue
                if active is None:
                    latest[cam] = elapsed
                else:
                    self._index_frame(active[cam], video)
            finally:
                self.capacity[cam].release()

        for cam, video in self.videos.items():
            try:
                video.close()
            except Exception as exc:
                video.meta['error'] = str(exc)
            self._report('全程', cam, video.meta)
            for op in self.operations:
                if video is self.rtsp:
                    video.index(op)
                segment = op['cameras'][cam]
                if segment['frames'] and 'file' in video.meta:
                    segment['source_file'] = video.meta['file']
                elif video.meta.get('error'):
                    segment['error'] = video.meta['error']
                self._report(op['task'], cam, segment)

    def _report(self, label, cam, meta):
        if not meta['frames']:
            meta.setdefault('error', meta.get('decode_error') or meta.get('stream_error') or '没有收到在线相机画面')
        if meta.get('stream_interruptions'):
            self.errors.append(f"{label} {cam} 视频流中断 {meta['stream_interruptions']} 次，录像可能有缺口。"
                               f"请检查相机服务。{meta['stream_error']}")
            if not meta['frames']:
                return
        error = meta.get('error') or meta.get('decode_error', '')
        if error or meta['dropped']:
            self.errors.append(f"{label} {cam} {error} 丢帧 {meta['dropped'] + meta.get('invalid_frames', 0)}")

    def close_videos(self):
        """Exclude late camera callbacks before flushing all accepted frames and finalizing files."""
        with self.lock:
            self.closed = True
            self.third_stop.set()
        self.wam_ended({'state': 'unknown'})
        if self.poses is not None:
            self.poses.end_recording(self.pose_samples)
        if self.third_reader:
            self.third_reader.join()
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
                      timeline_start=self.timeline_start, main_inferences=self.inferences,
                      stopped=self.stopped, messages=messages, wam=self.operations,
                      cameras={cam: video.meta for cam, video in self.videos.items()},
                      token_usage=_usage(main, monitor, self.before),
                      session_token_usage=_usage(main, monitor), recording_errors=self.errors)
        if self.poses is not None:
            record['arm_pose'] = dict(geometry=self.poses.cfg, samples=self.pose_samples)
            if not self.pose_samples:
                self.errors.append('未收到双臂姿态，回放将显示无数据。请检查双臂反馈。')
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
            self.turn = Turn(folder, self.number + 1, self.config, self.skills, baseline, self.motion.poses,
                             self.motion.frames if 'third_camera' in self.config else None)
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
