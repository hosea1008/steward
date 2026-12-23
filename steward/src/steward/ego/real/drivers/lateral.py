"""Ranger Mini cross-body leg internal to move_to_target. No NAVIS point goal."""
import math
import time

from .navigation import Navigation, POSE_TOPIC, STATUS_TOPIC
from .timed_move import TimedMove, PUBLISH_INTERVAL_S

MAX_SHIFT_SPEED = .2
_POSE_LAG_ALLOWANCE_M_S = .2
_ODOM = '/odom'
_BASE = '/ranger_status'
_GRID = '/move_base/local_costmap/costmap'
_MAX_AGE = {_ODOM: .34, _BASE: .25, _GRID: .52, POSE_TOPIC: 1.7}
_VELOCITIES = ('x_linear_vel', 'y_linear_vel', 'lateral_velocity', 'angular_velocity')


def angle_error(a, b):
    return abs((a - b + 180) % 360 - 180)


def lateral_axis(heading, target):
    """A body-frame shift can only follow a map axis near a cardinal heading."""
    cardinal = round(heading / 90) * 90
    if max(angle_error(heading, target), angle_error(heading, cardinal), angle_error(target, cardinal)) <= 5:
        return 'x' if cardinal % 180 else 'y'
    return None


def _numbers(data, *keys):
    values = tuple(data[key] for key in keys)
    if not all(type(v) in (float, int) and math.isfinite(v) for v in values):
        raise ValueError('横移反馈包含无效数值')
    return values


def _odom(data):
    if data['header']['frame_id'] != 'odom' or data['child_frame_id'] != 'base_link_2d':
        raise ValueError('横移里程计坐标系不匹配')
    pose = data['pose']['pose']
    x, y, z, w = _numbers(pose['orientation'], 'x', 'y', 'z', 'w')
    if abs(x*x + y*y + z*z + w*w - 1) > .01:
        raise ValueError('横移里程计姿态无效')
    yaw = math.degrees(math.atan2(2*(w*z + x*y), 1 - 2*(y*y + z*z)))
    px, py = _numbers(pose['position'], 'x', 'y')
    return dict(x=px, y=py, heading_deg=yaw)


def _clear_path(grid, pose, axis, remaining):
    """Check a rolling metre of swept footprint on the local map, including unknown cells."""
    info = grid['info']
    origin = info['origin']
    x, y = _numbers(origin['position'], 'x', 'y')
    width, height = info['width'], info['height']
    resolution, = _numbers(info, 'resolution')
    cells = grid['data']
    if (grid['header']['frame_id'] != 'map_2d'
            or _numbers(origin['orientation'], 'x', 'y', 'z', 'w') != (0, 0, 0, 1)
            or not .01 < resolution < .11 or len(cells) != width * height):
        raise ValueError('横移局部地图无效')
    # NAVIS footprint extends 0.56 m forward, 0.40 m elsewhere. Include yaw and tracking margin.
    bounds = {k: [pose[k] - .53, pose[k] + .53] for k in ('x', 'y')}
    forward = 'y' if axis == 'x' else 'x'
    direction = math.sin if forward == 'y' else math.cos
    positive = direction(math.radians(pose['heading_deg'])) > 0
    bounds[forward][int(positive)] += .16 if positive else -.16
    bounds[axis][int(remaining > 0)] += max(-1., min(1., remaining))
    x0, x1 = (math.floor((v - x) / resolution) for v in bounds['x'])
    y0, y1 = (math.floor((v - y) / resolution) for v in bounds['y'])
    if (x0 < 0 or y0 < 0 or x1 >= width or y1 >= height
            or any(cells[i*width+j] != 0 for i in range(y0, y1+1) for j in range(x0, x1+1))):
        raise RuntimeError('横移路径有障碍、未知区域或超出局部地图')


def _stamp(data):
    seconds, nanos = _numbers(data['header']['stamp'], 'secs', 'nsecs')
    return seconds + nanos * 1e-9


def _speed(base):
    return max(map(abs, _numbers(base, *_VELOCITIES)))


class LateralShift(Navigation):
    """One guarded joystick stream. Motion calls stop on every exception, including cancellation."""

    def __init__(self, config, cancelled):
        super().__init__(config, cancelled)
        self.samples = {}
        self.received = {}
        self.stamps = {}
        self.clock_offset = None
        self.stop_result = None

    def _receive(self, timeout):
        event = self._wait(lambda m: (m.get('op') == 'publish' and m.get('topic') in (*_MAX_AGE, STATUS_TOPIC))
                           or (m.get('op') == 'status' and m.get('level') == 'error'), timeout)
        if event['op'] == 'status':
            self._fail('NAVIS 拒绝横移指令或订阅')
        topic, data = event['topic'], event['msg']
        now = time.monotonic()
        if topic in (_ODOM, _GRID, _BASE):
            stamp = _stamp(data)
            if stamp <= self.stamps.get(topic, -math.inf):
                return
            self.stamps[topic] = stamp
            # ROS clock is offset from the console. Detect accumulating transport lag relative to it.
            offset = now - stamp
            if self.clock_offset is None or offset < self.clock_offset:
                self.clock_offset = offset
            now = stamp + self.clock_offset
        self.samples[topic] = data
        self.received[topic] = now

    def _check(self, args):
        for topic, age in _MAX_AGE.items():
            if time.monotonic() - self.received[topic] > age:
                self._fail('横移反馈过期 ' + topic)
        state, status, base = (self.samples[t] for t in (POSE_TOPIC, STATUS_TOPIC, _BASE))
        if (state['locationLost'] is not False or state['mapName'] != args['map_name']
                or status['map_name'] not in ('', args['map_name'])
                or state['smachStatus'] not in (0, 2, 3) or status['status'] not in (0, 2, 3)
                or base['base_state'] != 0 or base['fault_code'] != 0):
            self._fail('横移定位、调度状态或底盘反馈异常')
        _numbers(base, *_VELOCITIES)
        p = _odom(self.samples[_ODOM])
        x, y, heading = _numbers(state, 'x', 'y', 'rotation')
        # The scheduler pose is slower than odometry. Account for travel between samples.
        gap = abs(self.received[POSE_TOPIC] - self.received[_ODOM]) if self.dispatched else 0
        if (math.hypot(x-p['x'], y-p['y']) > .035 + _POSE_LAG_ALLOWANCE_M_S*gap
                or angle_error(heading, p['heading_deg']) > 2
                or lateral_axis(p['heading_deg'], args['heading_deg']) != args['axis']):
            self._fail('横移里程计与地图定位不一致或朝向偏离')
        return p

    def navigate(self, args):
        """Track one map coordinate and verify a fresh map pose after wheel feedback settles."""
        self.connect()
        nav = self._topic('/slam_status')['nav']
        if nav['state'] is not True or nav['name'] != args['map_name']:
            self._fail('横移地图未就绪或不匹配')
        for topic in (*_MAX_AGE, STATUS_TOPIC):
            self._subscribe(topic)
        deadline = time.monotonic() + 5
        while len(self.samples) < len(_MAX_AGE) + 1:
            self._receive(deadline - time.monotonic())
        start = self._check(args)
        axis = args['axis']
        other = 'y' if axis == 'x' else 'x'
        if _speed(self.samples[_BASE]) >= .01 or abs(start[other] - args[other]) > args['position_tolerance_m']:
            self._fail('横移前未停稳或起点偏离路径')
        # Body +Y points along (-sin(yaw), cos(yaw)) in map coordinates.
        yaw = math.radians(start['heading_deg'])
        left = -math.sin(yaw) if axis == 'x' else math.cos(yaw)
        sign = math.copysign(1, args[axis] - start[axis])
        deadline = time.monotonic() + args['timeout_s']
        progress_time = time.monotonic()
        best = math.inf
        next_send = 0.
        speed = .08
        while True:
            p = self._check(args)
            now = time.monotonic()
            remaining = sign * (args[axis] - p[axis])
            if (abs(p[other] - start[other]) > .05 or angle_error(p['heading_deg'], start['heading_deg']) > 2.5
                    or sign*(p[axis] - start[axis]) < -.03 or remaining < -.035):
                self._fail('横移偏离路径或越过目标')
            if self.cancelled():
                raise InterruptedError('横移已取消')
            if now >= deadline or now - progress_time > 2.6:
                self._fail('横移超时或持续没有进展')
            if remaining < best - .015:
                best, progress_time = remaining, now
            if remaining <= min(.017, args['position_tolerance_m'] / 2):
                break
            _clear_path(self.samples[_GRID], p, axis, sign * remaining)
            if now >= next_send:
                # Leave room for transient wheel-speed overshoot during acceleration.
                increment = .02 if _speed(self.samples[_BASE]) < MAX_SHIFT_SPEED else 0.
                speed = min(speed + increment, MAX_SHIFT_SPEED, max(.055, remaining * .95))
                if self.cancelled():
                    raise InterruptedError('横移已取消')
                self.dispatched = True
                self._send(TimedMove._twist(y=math.copysign(speed, sign * left)))
                next_send = now + PUBLISH_INTERVAL_S
            self._receive(.25)
        stop = self.stop()
        if not stop['physical_stop_confirmed']:
            self._fail('横移停止后未确认底盘静止')
        state = self._topic(POSE_TOPIC, timeout=2)
        x, y, heading = _numbers(state, 'x', 'y', 'rotation')
        distance = math.hypot(x - args['x'], y - args['y'])
        error = angle_error(heading, args['heading_deg'])
        status = self.feedback[STATUS_TOPIC]
        if (state['locationLost'] is not False or state['mapName'] != args['map_name']
                or state['smachStatus'] not in (0, 2, 3) or status['status'] not in (0, 2, 3)
                or status['map_name'] not in ('', args['map_name'])
                or distance > args['position_tolerance_m'] or error > args['heading_tolerance_deg']):
            self._fail('横移结束后未确认目标位姿')
        return dict(state='succeeded', pose=state, distance_error_m=distance, heading_error_deg=error, stop=stop)

    def stop(self):
        """Write zero even on cancellation. Require consecutive fresh stationary wheel samples."""
        if self.stop_result is not None:
            return self.stop_result
        if not self.dispatched:
            return dict(requested=False, physical_stop_confirmed=False)
        last = self.stamps[_BASE]
        self.ws.settimeout(.2)
        for _ in range(3):
            self._send(TimedMove._twist())
        sent = time.monotonic()
        deadline = sent + 1.5
        stable = 0
        while time.monotonic() < deadline:
            try:
                base = self._topic(_BASE, timeout=deadline-time.monotonic(), stopping=True)
            except TimeoutError:
                break
            stamp = _stamp(base)
            if stamp <= last:
                continue
            last = stamp
            if (_speed(base) < .01 and base['base_state'] == base['fault_code'] == 0
                    and stamp + self.clock_offset >= sent + .1):
                stable += 1
                if stable >= 3:
                    break
            else:
                stable = 0
        self.dispatched = False
        self.stop_result = dict(requested=True, write_acknowledged=True, physical_stop_confirmed=stable >= 3)
        return self.stop_result
