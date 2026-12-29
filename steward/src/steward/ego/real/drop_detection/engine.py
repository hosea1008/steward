"""VAL-02 V11 adapted to the console's shared third-camera decoder."""
from collections import deque

import cv2
import numpy as np
import av

from .v11_recover import Recovery
from .v11_stabilize import Stabilized


class Engine:
    """Run one 10 Hz slot, retaining original 30 FPS samples for burst recovery."""

    def __init__(self):
        self.reformat = av.video.reformatter.VideoReformatter()
        self.until = -1.
        self.last = None
        self.reset()

    def reset(self):
        self.detector = Stabilized()
        self.recovery = Recovery()
        self.history = deque(maxlen=5)
        self.native = deque(maxlen=13)

    def sample(self, batch, *, armed=True):
        """Consume ordered (monotonic time, camera sequence, PyAV frame or JPEG) tuples."""
        at, seq, frame = batch[-1]
        http = isinstance(frame, bytes)
        if self.last:
            prev, previous_id, was_http = self.last
            # An HTTP snapshot can be ahead of RTSP while the decoder catches up.
            if (was_http != http and seq is not None and previous_id is not None and seq < previous_id):
                return
            if at <= prev or (seq is not None and seq == previous_id):
                return
            if (was_http != http or at - prev > (.2 if http else .5)
                    or (seq is not None and previous_id is not None and seq < previous_id)):
                self.reset()
        extra = None
        for received, frame_id, source in batch:
            if isinstance(source, bytes) != http:
                continue
            if http:
                raw = cv2.imdecode(np.frombuffer(source, np.uint8), cv2.IMREAD_COLOR)
            elif source.is_corrupt:
                raw = None
            else:
                raw = self.reformat.reformat(source, format='bgr24').to_ndarray()
            if raw is None:
                # Never connect a trajectory across damaged data or advance either deadline.
                self.reset()
                extra = None
                if source is frame:
                    return
                continue
            if raw.shape != (720, 1280, 3):
                raise ValueError('V11 需要 1280×720 第三人称画面')
            small = cv2.resize(raw, (640, 360), interpolation=cv2.INTER_AREA)
            if not http:
                self.native.append((received, frame_id, small))
                recovered = self.recovery.push(round(received * 1000), small)
                if recovered:
                    extra = ('burst', *recovered[1:]), tuple(self.native)[::3]
        hit = self.detector.step(small)
        self.history.append((at, seq, small))
        self.last = at, seq, http
        if armed and (hit or extra) and at > self.until:
            self.until = at + 2
            return (hit, tuple(self.history)) if hit else extra
