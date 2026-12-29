"""Experimental full-frame falling-motion proposals for 640x360 BGR at 10 Hz.

No camera profiles, stored backgrounds, zones, object colours or coordinates.
A hit is a candidate, not proof of release. The caller supplies frame timing,
clears history at a discontinuity, and applies the alert cooldown.
"""
from collections import deque
from typing import NamedTuple

import cv2
import numpy as np


class Blob(NamedTuple):
    x: int
    y: int
    area: int
    width: int
    height: int
    left: int
    top: int

    @property
    def bottom(self):
        return self.top + self.height

    @property
    def complete(self):
        # Don't infer a trajectory from an object clipped at a screen boundary.
        return (self.left > 0 and self.left + self.width < 640
                and self.top > 0 and self.bottom < 360)


def components(mask):
    """Group nearby changed pixels. Positions and motion are in half-resolution pixels."""
    if cv2.countNonZero(mask) < 45:
        return []
    x, y, w, h = cv2.boundingRect(mask)
    active = mask[y:y+h, x:x+w]
    groups = cv2.dilate(active, None, iterations=3)
    contours = cv2.findContours(groups, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
    items = []
    for contour in contours:
        l, t, width, height = cv2.boundingRect(contour)
        if width*height < 60:
            continue
        region = active[t:t+height, l:l+width]
        area = cv2.countNonZero(region)
        if area < 35:
            continue
        m = cv2.moments(region, binaryImage=True)
        items.append(Blob(round(x+l+m['m10']/area), round(y+t+m['m01']/area),
                          area, width, height, x+l, y+t))
    return sorted(items, key=lambda b: -b.area)[:24]


def similar(a, b):
    return cv2.inRange(cv2.absdiff(a, b), (0, 0, 0), (20, 20, 20))


def measure(a, b, c):
    # Flash indicates a transient pixel at B that returned to background at C.
    changed = ~similar(b, c)
    stable = similar(a, c)
    return components(~similar(a, b) & changed & stable), components(changed & ~stable)


def support(flashes, x, edge):
    return sum(p.area for p in flashes if abs(p.x-x) < 50 and edge-70 < p.y < edge+5)


def continuous(first, prev, now, old_flash, flash):
    # Follow the lower edge across three connected regions. Require transient
    # motion in both steps, to reject synchronous translations and shape jumps.
    for c in now:
        if not c.complete or not 200 < c.area <= 8000 or c.width >= 180:
            continue
        for b in prev:
            dy = c.bottom-b.bottom
            if not (b.complete and b.area > 200 and b.width < 180 and
                    12 <= dy <= 105 and abs(c.x-b.x) < 20):
                continue
            if support(flash, c.x, b.bottom) <= 150:
                continue
            for a in first:
                if (a.complete and a.area > 200 and c.y-a.y >= 14 and 5 <= b.bottom-a.bottom <= 70
                        and 28 <= c.bottom-a.bottom <= 140 and abs(a.x-b.x) < 20
                        and abs(a.x-c.x) <= c.bottom-a.bottom
                        and any(u.height <= 1.5*u.width for u in (a, b, c))
                        and support(old_flash, c.x, a.bottom) > 70):
                    return 'track', c.x, c.bottom


def compact(old_flash, flash, prev):
    # A short flight can lack a third lower edge. Require a compact trace at
    # two heights and a separate, compact moving region under the new trace.
    for c in flash:
        if not c.complete or not (c.width <= 46 and c.height <= 50 and
                                  c.area > .09*c.width*c.height):
            continue
        for b in old_flash:
            dy = c.y-b.y
            if not (b.complete and 16 <= dy <= 65 and abs(c.x-b.x) <= min(14, dy*.55)
                    and min(b.area,c.area) >= 45 and b.area+c.area >= 165 and max(b.area,c.area) >= 110
                    and b.width <= 46 and b.height <= 50 and b.area > .09*b.width*b.height):
                continue
            if any(p.complete and p.area >= 75 and p.width <= 55 and p.height <= 70
                   and abs(p.x-c.x) <= 7 and abs(p.y-c.y) <= 13
                   and (c.area >= .4*p.area or b.area >= 2*p.area) for p in prev):
                return 'compact', c.x, c.y


def decide(records):
    (_, first), (old_flash, prev), (flash, now) = records
    return (continuous(first, prev, now, old_flash, flash)
            or compact(old_flash, flash, prev))


class Detector:
    def __init__(self):
        self.frames = deque(maxlen=3)
        self.records = deque(maxlen=3)

    def reset(self):
        self.frames.clear()
        self.records.clear()

    def step(self, small):
        if small.shape != (360, 640, 3) or small.dtype != np.uint8:
            raise ValueError('Expected 640x360 BGR uint8')
        self.frames.append(cv2.GaussianBlur(small, (3, 3), 0))
        if len(self.frames) == 3:
            self.records.append(measure(*self.frames))
        if len(self.records) == 3:
            return decide(self.records)
