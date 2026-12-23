"""Offline rosbridge stream with a rolling cost map and independent wheel feedback."""
import json
import math
from types import SimpleNamespace

import pytest

from steward.ego.real.drivers import lateral as lat
from steward.ego.real.drivers.navigation import POSE_TOPIC, STATUS_TOPIC, NavigationError


class Bridge:
    def __init__(self, heading, issue=None):
        self.now = 1.
        self.x = self.y = self.velocity = 0.
        self.commands = []
        self.heading = heading
        self.issue = issue
        self.stream = self.frames()

    def send(self, raw):
        message = json.loads(raw)
        if message['op'] == 'publish':
            twist = message['msg']
            assert twist['linear']['x'] == twist['angular']['z'] == 0
            self.velocity = twist['linear']['y']
            self.commands.append(self.velocity)

    def settimeout(self, timeout):
        pass

    def recv(self):
        topic, msg = next(self.stream)
        return json.dumps(dict(op='publish', topic=topic, msg=msg))

    def frames(self):
        yield '/slam_status', dict(nav=dict(state=True, name='map'))
        yield STATUS_TOPIC, dict(status=0, map_name='map')
        yaw = math.radians(self.heading)
        while True:
            self.now += .05
            if self.issue != 'stuck':
                self.x -= self.velocity * .05 * math.sin(yaw)
                self.y += self.velocity * .05 * math.cos(yaw)
            issue = self.issue if self.commands else None
            stamp = dict(secs=int(self.now), nsecs=int(self.now%1*1e9))
            yield lat._BASE, dict(header=dict(stamp=stamp), x_linear_vel=0, angular_velocity=0,
                                  lateral_velocity=.21 if issue == 'fast' and self.velocity else 0,
                                  y_linear_vel=.1 if issue == 'coast' else self.velocity,
                                  base_state=int(issue == 'base_error'), fault_code=int(issue == 'fault'),
                                  control_mode=int(bool(self.velocity)))
            yield lat._ODOM, dict(header=dict(frame_id='odom', stamp=stamp), child_frame_id='base_link_2d',
                                  pose=dict(pose=dict(position=dict(x=self.x, y=self.y), orientation=dict(
                                      x=0, y=0, z=math.sin(yaw/2), w=math.cos(yaw/2)))))
            yield POSE_TOPIC, dict(x=self.x, y=self.y, rotation=self.heading, mapName='map',
                                   locationLost=issue == 'lost', smachStatus=0)
            if issue != 'stale':
                cells = [0]*1600
                if issue == 'obstacle' or self.issue == 'unknown':
                    cells[20*40+13] = -1 if self.issue == 'unknown' else 100
                origin = dict(position=dict(x=self.x-2, y=self.y-2), orientation=dict(x=0, y=0, z=0, w=1))
                yield lat._GRID, dict(header=dict(frame_id='map_2d', stamp=stamp), data=cells,
                                      info=dict(origin=origin, width=40, height=40, resolution=.1))


def setup_driver(monkeypatch, heading, distance, issue=None):
    bridge = Bridge(heading, issue)
    driver = lat.LateralShift({}, lambda: bool(bridge.commands) and issue == 'cancel')
    driver.connect = lambda: setattr(driver, 'ws', bridge)
    monkeypatch.setattr(lat, 'time', SimpleNamespace(monotonic=lambda: bridge.now))
    axis = lat.lateral_axis(heading, heading)
    args = dict(heading_deg=heading, x=0, y=0, axis=axis, map_name='map', position_tolerance_m=.05,
                heading_tolerance_deg=5, timeout_s=120)
    args[axis] = distance
    return driver, bridge, args


@pytest.mark.parametrize('heading,distance,direction', [(90, -.8, 1), (90, 4.5, -1), (-90, -.8, -1),
                                                        (0, -.8, -1), (180, -.8, 1)])
def test_shift_on_rolling_map(monkeypatch, heading, distance, direction):
    driver, bridge, args = setup_driver(monkeypatch, heading, distance)
    result = driver.navigate(args)
    assert result['stop']['physical_stop_confirmed'] and result['distance_error_m'] < .02
    assert bridge.commands[-3:] == [0, 0, 0]
    assert all(0 < v * direction <= .2 for v in bridge.commands[:-3])
    assert abs(bridge.commands[0]) < max(map(abs, bridge.commands)) == .2
    assert abs(bridge.commands[-4]) < .1


def test_fast_wheel_feedback_does_not_abort_shift(monkeypatch):
    driver, bridge, args = setup_driver(monkeypatch, 90, -.8, 'fast')
    result = driver.navigate(args)
    assert result['state'] == 'succeeded' and result['stop']['physical_stop_confirmed']
    assert max(map(abs, bridge.commands)) <= .2 and bridge.commands[-3:] == [0, 0, 0]


@pytest.mark.parametrize('issue', ['unknown', 'stale', 'obstacle', 'fault', 'base_error', 'lost', 'cancel',
                                   'stuck', 'coast'])
def test_interruption_requests_zero_and_never_resumes(monkeypatch, issue):
    driver, bridge, args = setup_driver(monkeypatch, 90, -.8, issue)
    with pytest.raises((NavigationError, RuntimeError, InterruptedError)):
        driver.navigate(args)
    stop = driver.stop()
    if issue == 'unknown':
        assert not bridge.commands and not stop['requested']
    else:
        assert bridge.commands[0] > 0 and bridge.commands[-3:] == [0, 0, 0]
        assert stop['physical_stop_confirmed'] is (issue not in ('coast', 'fault', 'base_error'))
