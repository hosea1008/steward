"""One external H.264 receiver per console connection, with a latest-frame observer."""

from bisect import bisect_left, bisect_right
from fractions import Fraction
from io import BytesIO
import threading
import time


def camera_sequence(frame):
    """Read the camera's decimal sequence from the custom unregistered SEI payload."""
    for item in frame.side_data:
        if item.type.name == 'SEI_UNREGISTERED':
            tag = bytes(item)
            if tag.startswith(b'steward-frame-id') and 16 < len(tag) <= 35 and tag[16:].isdigit():
                return int(tag[16:])
    return None


def open_rtsp(url):
    import av
    return av.open(url, format='rtsp', timeout=(8, 4), options={
        'rtsp_transport': 'tcp', 'flags': 'low_delay', 'probesize': '32768',
        'analyzeduration': '100000', 'max_delay': '0',
    })


class ThirdCamera:
    """Decode continuously. JPEG conversion runs on the sampler, never in the packet loop."""

    def __init__(self, url, motion, cancel, emit):
        self.url, self.motion, self.cancel, self.emit = url, motion, cancel, emit
        self.lock = threading.Lock()
        self.latest = None

    def sample(self, task):
        with self.lock:
            sample, self.latest = self.latest, None
        if not sample or sample[0] is not task:
            return None
        _, frame, received = sample
        jpeg = BytesIO()
        frame.to_image().save(jpeg, format='JPEG', quality=85)
        return jpeg.getvalue(), camera_sequence(frame), received

    def run(self):
        failure = None
        while not self.cancel.is_set():
            try:
                with open_rtsp(self.url) as source:
                    stream = source.streams.video[0]
                    codec = stream.codec_context
                    if codec.name != 'h264' or codec.has_b_frames:
                        raise ValueError('需要低延迟无 B 帧的 H.264 视频')
                    codec.thread_count = 1
                    connection = object()
                    ready = False
                    for packet in source.demux(stream):
                        if self.cancel.is_set():
                            return
                        if not packet.size or (not ready and not packet.is_keyframe):
                            continue
                        now = time.monotonic()
                        turn = self.motion.wam_recorder
                        task = self.motion.task
                        if packet.is_corrupt:
                            raise ValueError('RTSP 视频包损坏')
                        decoded = packet.decode()
                        if decoded:
                            watch = getattr(task, 'drops', None)
                            if watch:
                                for frame in decoded:
                                    watch.offer(frame, camera_sequence(frame), now)
                            with self.lock:
                                self.latest = (task, decoded[-1], now) if task is not None else None
                        if turn is not None and turn.rtsp is not None:
                            turn.rtsp.write(packet, connection, now)
                        if not ready and failure:
                            self.emit('INFO', 'third', '第三人称 RTSP 已恢复')
                            failure = None
                        ready = True
                    raise EOFError('第三人称 RTSP 视频流中断')
            except Exception as exc:
                if self.cancel.is_set():
                    return
                with self.lock:
                    self.latest = None
                turn = self.motion.wam_recorder
                if turn is not None and turn.rtsp is not None:
                    turn.rtsp.interrupted(str(exc))
                if failure != str(exc):
                    failure = str(exc)
                    self.emit('WARNING', 'third', '第三人称 RTSP 不可用，观察改用快照，正在重连', {'error': failure})
                self.cancel.wait(.5)


class PacketVideo:
    """Mux packets on the receiver thread. Only finalization waits for a pending write."""

    def __init__(self, path, fps, started):
        self.path, self.fps, self.started = path, fps, started
        self.meta = dict(frames=0, dropped=0, transport='rtsp', codec='h264', remux=True)
        self.file = self.stream = self.connection = None
        self.times = []
        self.indexed = 0
        self.lock = threading.Lock()
        self.closed = False

    def interrupted(self, error):
        with self.lock:
            if not self.closed:
                self.meta['stream_interruptions'] = self.meta.get('stream_interruptions', 0) + 1
                self.meta['stream_error'] = error

    def write(self, packet, connection, received):
        """Start each connection at a keyframe and preserve gaps on the turn clock."""
        with self.lock:
            if self.closed or received < self.started or 'error' in self.meta:
                return
            try:
                if self.connection is not connection:
                    if not packet.is_keyframe:
                        return
                    self._connect(packet.stream)
                    self.connection = connection
                # The low-delay stream has no reordering. Initial RTSP packets may lack PTS/DTS.
                pts = round((received - self.started) * 1000)
                if self.times:
                    pts = max(pts, self.times[-1] + 1)
                packet.stream = self.stream
                packet.time_base = Fraction(1, 1000)
                packet.pts = packet.dts = pts
                packet.duration = round(1000 / self.fps)
                self.file.mux(packet)
                self.times.append(pts)
                self.meta['frames'] = len(self.times)
                self.meta.setdefault('first_ms', pts)
                self.meta['last_ms'] = pts
            except Exception as exc:
                self.meta['error'] = f'第三人称 MP4 转封装失败，已停止写入。{exc}'

    def _connect(self, source):
        import av
        codec = source.codec_context
        params = codec.width, codec.height, codec.extradata
        if self.file is not None:
            if params != self.params:
                raise ValueError('重连后 H.264 参数已改变，请检查视频服务')
            return
        if self.path.exists():
            raise FileExistsError(self.path.name)
        self.params = params
        self.file = av.open(str(self.path), mode='w', format='mp4')
        self.stream = self.file.add_stream_from_template(source)

    def index(self, operation):
        """Count only muxed packets. Match the onboard cameras' leading-frame allowance."""
        start = bisect_left(self.times, operation['start_ms'])
        end = bisect_right(self.times, operation['end_ms'])
        start = max(start, self.indexed)
        if start > self.indexed and operation['start_ms'] - self.times[start-1] <= 250:
            start -= 1
        self.indexed = end
        if start < end:
            operation['cameras']['third'].update(start_frame=start, frames=end-start,
                                                first_ms=self.times[start], last_ms=self.times[end-1])

    def close(self):
        with self.lock:
            self.closed = True
            if self.file is not None:
                self.file.close()
                if self.times:
                    self.meta['file'] = self.path.name
