"""Experimental compensation of small integer translations between frames."""
from collections import Counter
import cv2
import numpy as np

from .motion_v11 import Detector


def consensus(previous, current):
    # Uniform, scene-independent sample points for camera motion estimation.
    # Only textured patches with high normalized correlation may vote.
    votes = Counter()
    for y in range(60,360,120):
        for x in range(64,640,128):
            patch = previous[y-24:y+24, x-24:x+24]
            if cv2.meanStdDev(patch)[1][0,0] < 5:
                continue
            search = current[y-36:y+36, x-36:x+36]
            score = cv2.matchTemplate(search, patch, cv2.TM_CCOEFF_NORMED)
            _, confidence, _, (u,v) = cv2.minMaxLoc(score)
            if confidence >= .85:
                votes[(u-12, v-12)] += 1
    if votes:
        shift, count = votes.most_common(1)[0]
        if count >= 4 and count > sum(votes.values())/2:
            return shift
    return None


class Stabilized:
    def __init__(self):
        self.detector = Detector()
        self.previous = None
        self.resets = 0
        self.shift = (0,0)

    def step(self, frame):
        gray = cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
        if self.previous is not None:
            shift = consensus(self.previous, gray)
            if shift is not None:
                self.shift = shift
            elif cv2.mean(cv2.absdiff(self.previous,gray))[0] > 8:
                self.shift = (0,0)
                self.detector.reset()
                self.resets += 1
        x,y = self.shift
        if x or y:
            # Integer translation preserves original colour differences.
            frame = cv2.warpAffine(frame, np.float32([[1,0,-x],[0,1,-y]]),
                                   (640,360), flags=cv2.INTER_NEAREST,
                                   borderMode=cv2.BORDER_REPLICATE)
            gray = cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
        self.previous = gray
        return self.detector.step(frame)
