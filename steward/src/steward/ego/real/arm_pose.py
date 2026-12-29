"""Read-only Piper posture in a frame rigidly attached to the lift carriage."""
from __future__ import annotations

from collections import deque
import math
import struct
import threading
import time

import numpy as np

from steward.net import HttpError
from .drivers.arm_position import JOINT_IDS, frame_stream, read_frames

# pyAgxArm ROBOT_MDH_PRESET['piper'], millimetres/radians. The joint offsets
# belong to the SDK convention, not the robot's individual zero calibration.
MDH = (
    (123, 0, 0, 0),
    (0, 0, -math.pi/2, -3.0058060377846343),
    (0, 285.03, 0, -1.793849405199772),
    (250.75, -21.98, math.pi/2, 0),
    (0, 0, -math.pi/2, 0),
    (91, 0, math.pi/2, 0),
)
SIDES = ('left', 'right')
FEEDBACK = (*JOINT_IDS, 0x2A8)
MAX_AGE_S = .3
OPEN_TOLERANCE_MM = 2


def validate_geometry(cfg):
    """Reject invalid geometry at configuration load. Missing camera data stays unknown."""
    def bounded(value, lo, hi):
        return type(value) in (float, int) and lo <= value <= hi

    def vector(value):
        return isinstance(value, list) and len(value) == 3 and all(bounded(x, -2000, 2000) for x in value)

    if not isinstance(cfg, dict) or not bounded(cfg.get('base_spacing_mm'), 1, 2000):
        raise ValueError('arm_pose.base_spacing_mm 必须是有效的基座间距')
    for side in SIDES:
        if not bounded(cfg.get(side + '_tcp_mm'), 1, 400):
            raise ValueError(f'arm_pose.{side}_tcp_mm 必须在 1–400 mm 之间')
    if cfg.get('head_mm') is not None and not vector(cfg['head_mm']):
        raise ValueError('arm_pose.head_mm 必须为 [前, 左, 上] 毫米坐标或 null')
    angles = cfg.get('head_angles_deg')
    if angles is not None and (cfg.get('head_mm') is None or not isinstance(angles, list)
            or len(angles) != 2 or not bounded(angles[0], -180, 180) or not bounded(angles[1], -90, 90)):
        raise ValueError('arm_pose.head_angles_deg 须配合镜头位置使用，依次为左偏角和下俯角')
    intrinsics = cfg.get('head_intrinsics')
    if intrinsics is not None:
        if not isinstance(intrinsics, dict) or not all(
                bounded(intrinsics.get(k), 1, 100000) for k in ('fx', 'fy', 'width', 'height')):
            raise ValueError('arm_pose.head_intrinsics 焦距和图像尺寸无效')
        if not (bounded(intrinsics.get('cx'), 0, intrinsics['width'])
                and bounded(intrinsics.get('cy'), 0, intrinsics['height'])):
            raise ValueError('arm_pose.head_intrinsics 主点坐标无效')
    thresholds = cfg.get('thresholds_mm')
    for key in ('vertical', 'extended', 'retracted', 'near_head', 'near_each_other', 'trend'):
        if not isinstance(thresholds, dict) or not bounded(thresholds.get(key), 1, 2000):
            raise ValueError(f'arm_pose.thresholds_mm.{key} 无效')
    if thresholds['retracted'] >= thresholds['extended']:
        raise ValueError('收回阈值必须小于前伸阈值')


def forward(joints_deg, base):
    """Compute joint centres and the J6 flange rotation using modified DH."""
    transform = np.eye(4)
    transform[:3, 3] = base
    points = []
    for angle, (d, a, alpha, offset) in zip(joints_deg, MDH, strict=True):
        theta = math.radians(angle) + offset
        ca, sa = math.cos(alpha), math.sin(alpha)
        ct, st = math.cos(theta), math.sin(theta)
        transform = transform @ [[ct, -st, 0, a], [ca*st, ca*ct, -sa, -sa*d],
                                 [sa*st, sa*ct, ca, ca*d], [0, 0, 0, 1]]
        points.append(transform[:3, 3])
    return points, transform[:3, :3]


def distance(a, b):
    return round(math.dist(a, b), 1)


def segment_distance(point, start, end):
    direction = end - start
    denom = direction @ direction
    t = np.clip((point-start) @ direction / denom, 0., 1.) if denom else 0.
    return distance(point, start + t*direction)


def posture(cfg, side, sample):
    """Keep encoder measurements separate from derived, approximate spatial relations."""
    joints, opening = sample
    base = np.array([0., (.5 if side == 'left' else -.5)*cfg['base_spacing_mm'], 0.])
    points, rotation = forward(joints, base)
    shoulder, elbow, wrist, flange = (points[i] for i in (1, 2, 4, 5))
    approach = rotation[:, 2]
    tcp = flange + cfg[side + '_tcp_mm'] * approach
    lateral = rotation[:, 1] * max(0., opening) / 2
    palm = tcp - approach * min(55., cfg[side + '_tcp_mm']*.4)
    line = [base, shoulder, elbow, wrist, flange, palm, tcp]
    fingers = [[palm + sign*lateral, tcp + sign*lateral] for sign in (-1, 1)]
    limits = cfg['thresholds_mm']
    forward_mm, _, height = tcp - shoulder
    labels = []
    if height >= limits['vertical']:
        labels.append('raised')
    elif height <= -limits['vertical']:
        labels.append('below_shoulder')
    if forward_mm >= limits['extended']:
        labels.append('extended')
    elif forward_mm <= limits['retracted']:
        labels.append('retracted')
    elevation = math.degrees(math.asin(float(np.clip(approach[2], -1, 1))))
    if elevation <= -30:
        labels.append('pointing_down')
        if height <= -limits['vertical']:
            labels.append('reaching_down')
    elif elevation >= 30:
        labels.append('pointing_up')
    if tcp[1] * base[1] < 0:
        labels.append('across_midline')

    head = cfg.get('head_mm')
    head_distance = closest = None
    if head is not None:
        head_distance = distance(tcp, head)
        segments = [*zip(line, line[1:]), *fingers]
        closest = min(segment_distance(np.array(head), a, b) for a, b in segments)
        if closest <= limits['near_head']:
            labels.append('near_head_camera')

    return dict(joints_deg=joints, gripper_mm=opening, tcp_mm=tcp.round(1).tolist(),
                above_shoulder_mm=round(float(height), 1), forward_mm=round(float(forward_mm), 1),
                approach_xyz=approach.round(3).tolist(), elevation_deg=round(elevation, 1),
                tcp_to_head_mm=head_distance, skeleton_to_head_mm=closest, labels=labels,
                geometry=dict(line=np.round(line, 1).tolist(), fingers=np.round(fingers, 1).tolist()))


def describe(cfg, samples, previous=None):
    """Both arms share a single receive window. Trends use a preceding real sample."""
    arms = {side: posture(cfg, side, samples[side]) for side in SIDES}
    spacing = distance(*(arms[side]['tcp_mm'] for side in SIDES))
    limits = cfg['thresholds_mm']
    for side, arm in arms.items():
        arm['trend'] = None
        if previous is None:
            continue
        old = previous['arms'][side]
        delta = np.array(arm['tcp_mm']) - old['tcp_mm']
        trend = []
        for change, pos, neg in zip(delta, ('forward', 'left', 'rising'), ('backward', 'right', 'descending')):
            if abs(change) >= limits['trend']:
                trend.append(pos if change > 0 else neg)
        if arm['tcp_to_head_mm'] is not None:
            change = arm['tcp_to_head_mm'] - old['tcp_to_head_mm']
            if abs(change) >= limits['trend']:
                trend.append('approaching_head' if change < 0 else 'away_from_head')
        arm['trend'] = trend
        arm['tcp_delta_mm'] = delta.round(1).tolist()
    view = head_view(cfg, arms)
    return dict(frame='lift_mount_midpoint', xyz_mm='forward,left,up', geometry_estimated=True,
                head_mm=cfg.get('head_mm'), head_view=view, arms=arms,
                tcp_spacing_mm=spacing, tips_close=spacing <= limits['near_each_other'], thresholds_mm=limits)


def head_view(cfg, arms):
    """Project TCP centres with an estimated pinhole model, without testing occlusion."""
    if cfg.get('head_angles_deg') is None:
        return None
    yaw, down = map(math.radians, cfg['head_angles_deg'])
    axis = np.array([math.cos(yaw)*math.cos(down), math.sin(yaw)*math.cos(down), -math.sin(down)])
    right = np.array([math.sin(yaw), -math.cos(yaw), 0.])
    vertical = np.cross(axis, right)
    camera = np.array(cfg['head_mm'])
    view = dict(axis_xyz=axis.round(4).tolist(), down_deg=cfg['head_angles_deg'][1])
    k = cfg.get('head_intrinsics')
    if not k:
        return view
    w, h = k['width'], k['height']
    view['image_px'] = [w, h]
    view['corners_mm'] = []
    for u, v in ((0, 0), (w, 0), (w, h), (0, h)):
        ray = axis + (u-k['cx'])/k['fx']*right + (v-k['cy'])/k['fy']*vertical
        view['corners_mm'].append((camera + ray*700).round(1).tolist())
    for arm in arms.values():
        offset = np.array(arm['tcp_mm']) - camera
        depth = offset @ axis
        arm['tcp_in_head_frustum'] = False
        if depth > 0:
            u = k['cx'] + k['fx']*(offset @ right)/depth
            v = k['cy'] + k['fy']*(offset @ vertical)/depth
            arm['tcp_in_head_frustum'] = bool(0 <= u < w and 0 <= v < h)
    return view


class PoseStream:
    """One passive CAN reader per loaded console, independent of task and actuator ownership."""

    def __init__(self, config):
        self.cfg = config['arm_pose']
        self.devices = {arm['id']: arm['device'] for arm in config['arms']}
        self.gripper_max = {arm['id']: arm.get('gripper_max_mm') for arm in config['arms']}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.history = deque(maxlen=200)
        self.recording = None
        self.error = '等待双臂关节反馈'
        self.worker = threading.Thread(target=self._run, name='arm-pose-feedback', daemon=True)

    def start(self):
        self.worker.start()

    def begin_recording(self, started, samples):
        """Copy validated joint feedback into one turn without a second CAN reader."""
        with self.lock:
            if self.recording is not None:
                raise RuntimeError('上一轮双臂姿态录制尚未结束')
            self.recording = started, samples

    def end_recording(self, samples):
        """Detach the sample list before serialization, including aborted turns."""
        with self.lock:
            if self.recording and self.recording[1] is samples:
                self.recording = None

    def close(self):
        self.stop.set()
        self.worker.join()
        with self.lock:
            self.history.clear()

    def _run(self):
        while not self.stop.is_set():
            try:
                with frame_stream(self.devices, FEEDBACK) as stream:
                    while not self.stop.is_set():
                        started = time.monotonic()
                        frames, first, last = read_frames(stream, self.stop.is_set, .25)
                        samples = {}
                        for side, group in frames.items():
                            angles = [v/1000 for cid in JOINT_IDS for v in struct.unpack('>ii', group[cid][1])]
                            opening = struct.unpack_from('>i', group[0x2A8][1])[0]/1000
                            if any(abs(v) > 360 for v in angles) or not -5 <= opening <= 155:
                                raise ValueError('关节角或夹爪反馈超出有效范围')
                            samples[side] = angles, opening
                        self.append(samples, first, last)
                        self.stop.wait(max(.001, .05 - (time.monotonic() - started)))
            except InterruptedError:
                return
            except (OSError, TimeoutError, ValueError, struct.error) as exc:
                with self.lock:
                    self.error = '双臂反馈不可用，请检查 CAN 连接。' + str(exc)
                self.stop.wait(.75)

    def append(self, samples, first, last):
        now = time.monotonic() - (time.time_ns()-last)/1e9
        with self.lock:
            previous = next(((ts, pose) for ts, pose in reversed(self.history) if .3 <= now-ts <= .45), None)
        pose = describe(self.cfg, samples, previous[1] if previous else None)
        pose.update(received_at=last/1e9, sample_span_ms=round((last-first)/1e6, 2),
                    trend_window_s=round(now-previous[0], 3) if previous else None)
        with self.lock:
            self.history.append((now, pose))
            self.error = None
            if self.recording and now >= self.recording[0]:
                started, rows = self.recording
                rows.append(dict(at_ms=round((now-started)*1000), **{
                    side: dict(joints_deg=list(arm['joints_deg']), gripper_mm=arm['gripper_mm'])
                    for side, arm in pose['arms'].items()}))

    def joint_motion(self):
        """Report measured multi-sample joint travel, without inferring physical stop or grasp."""
        with self.lock:
            now = time.monotonic()
            rows = [(t, p) for t, p in self.history if now - t <= MAX_AGE_S]
            if self.error or len(rows) < 3 or rows[-1][0] - rows[0][0] < .1:
                raise HttpError(503, self.error or '近期双臂关节样本不足')
        arms = {}
        for side in SIDES:
            angles = zip(*(p['arms'][side]['joints_deg'] for _, p in rows))
            arms[side] = dict(max_joint_span_deg=round(max(max(v)-min(v) for v in angles), 3),
                              gripper_mm=rows[-1][1]['arms'][side]['gripper_mm'])
        return dict(samples=len(rows), span_ms=round((rows[-1][0]-rows[0][0])*1000),
                    age_ms=round((now-rows[-1][0])*1000), arms=arms)

    def both_open(self):
        """Use three fresh passive samples, never a target or a previous turn's tool result."""
        with self.lock:
            if self.error or len(self.history) < 3:
                return False
            cutoff = time.monotonic() - MAX_AGE_S
            for i in range(1, 4):
                at, pose = self.history[-i]
                if at < cutoff:
                    return False
                for side in SIDES:
                    limit = self.gripper_max.get(side)
                    if limit is None or abs(pose['arms'][side]['gripper_mm'] - limit) > OPEN_TOLERANCE_MM:
                        return False
            return True

    def select(self, at=None):
        with self.lock:
            now = time.monotonic()
            if not self.history or (at is None and self.error):
                raise HttpError(503, self.error or '没有双臂姿态反馈')
            ts, pose = self.history[-1] if at is None else min(self.history, key=lambda item: abs(item[0]-at))
            if abs(ts - (now if at is None else at)) > (.15 if at is not None else MAX_AGE_S):
                raise HttpError(503, '双臂反馈过期或缺少对应时刻的姿态')
            return dict(pose, age_s=round(now-ts, 3))
