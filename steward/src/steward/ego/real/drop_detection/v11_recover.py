"""Run a secondary decision only when a packet burst compresses motion.

Keep a ring of original samples in decode order. A candidate is keyed to the
current slot, never backdated. Assumes ~30 fps H.264 with no B-frame reorder.
"""
from collections import deque

from .motion_v11 import Detector
import numpy as np


def burst(times, i):
    # A 5-sample detector at stride 3 spans exactly 12 source intervals.
    if i < 12:
        return False
    gaps = np.diff(times[i-12:i+1])
    return bool(150 < gaps.max() <= 500 and np.count_nonzero(gaps <= 5) >= 3)


class Recovery:
    def __init__(self):
        self.history = deque(maxlen=13)
        self.hits = 0

    def push(self, pts_ms, frame):
        if self.history and pts_ms-self.history[-1][0]>500:
            self.history.clear()
        self.history.append((pts_ms,frame))
        if len(self.history)<13 or not burst([t for t,_ in self.history],12):
            return None
        # Process 5 distinct frames. Do not interpolate or consume future data.
        detector=Detector()
        for pos in (0,3,6,9,12):
            hit=detector.step(self.history[pos][1])
        if hit:
            self.hits+=1
        return hit
