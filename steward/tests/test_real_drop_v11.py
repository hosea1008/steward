import unittest

import cv2
import numpy as np

from steward.ego.real.drop_detection.motion_v11 import Detector
from steward.ego.real.drop_detection.v11_recover import Recovery
from steward.ego.real.drop_detection.v11_stabilize import consensus


def sample(x, y):
    image = np.full((360,640,3), 80, np.uint8)
    cv2.circle(image, (x,y), 12, (250,240,225), -1)
    return image


class NoZones(unittest.TestCase):
    def test_same_drop_anywhere(self):
        for x in (55,225,575):
            detector = Detector()
            hits = [detector.step(sample(x,y)) for y in (60,70,95,125,165)]
            self.assertEqual(hits[:4], [None]*4)
            self.assertEqual(hits[-1][:2], ('track',x))

    def test_horizontal_slow_and_upward(self):
        for dx,dy in ((25,0),(0,2),(0,-24),(0,0)):
            detector = Detector()
            for j in range(8):
                self.assertIsNone(detector.step(sample(65+dx*j,240+dy*j)))

    def test_reset_does_not_join_trajectories(self):
        detector = Detector()
        for y in (60,70,95,125):
            detector.step(sample(110,y))
        detector.reset()
        self.assertIsNone(detector.step(sample(110,165)))

    def test_recovery_requires_burst(self):
        for times,expected in ((list(range(0,390,30)),False),
                               ([0,33,66,99,370,371,372,373,374,375,376,377,378],True),
                               ([0,33,66,99,670,671,672,673,674,675,676,677,678],False)):
            recovery = Recovery()
            for i,t in enumerate(times):
                hit = recovery.push(t,sample(110,60+7*i))
            self.assertEqual(bool(hit),expected)

    def test_consensus(self):
        image = np.random.default_rng(12).integers(0,255,(360,640),dtype=np.uint8)
        self.assertEqual(consensus(image,np.roll(image,(-4,7),axis=(0,1))), (7,-4))
        self.assertIsNone(consensus(image*0,image))
