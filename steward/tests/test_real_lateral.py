"""Offline rosbridge stream with a rolling cost map and independent wheel feedback."""
import json
import math
import threading
from types import SimpleNamespace

import pytest

from steward.ego.real.drivers import lateral as lat, navigation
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
            yield '/slam_status', dict(nav=dict(state=True, name='map'))
            if self.issue != 'stuck':
                self.x -= self.velocity * .05 * math.sin(yaw)
                self.y += self.velocity * .05 * math.cos(yaw)
            issue = self.issue if self.commands else None
            stamp = dict(secs=int(self.now), nsecs=int(self.now%1*1e9))
            yield lat._BASE, dict(header=dict(stamp=stamp), x_linear_vel=0, angular_velocity=0,
                                  lateral_velocity=.31 if issue == 'fast' and self.velocity else 0,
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
    result = driver.shift(args)
    assert result['stop']['physical_stop_confirmed'] and result['distance_error_m'] < .02
    assert bridge.commands[-3:] == [0, 0, 0]
    assert all(0 < v * direction <= .3 for v in bridge.commands[:-3])
    assert abs(bridge.commands[0]) < max(map(abs, bridge.commands)) == .3
    assert abs(bridge.commands[-4]) < .1


def test_fast_wheel_feedback_does_not_abort_shift(monkeypatch):
    driver, bridge, args = setup_driver(monkeypatch, 90, -.8, 'fast')
    result = driver.shift(args)
    assert result['state'] == 'succeeded' and result['stop']['physical_stop_confirmed']
    assert max(map(abs, bridge.commands)) <= .3 and bridge.commands[-3:] == [0, 0, 0]


@pytest.mark.parametrize('issue', ['unknown', 'stale', 'obstacle', 'fault', 'base_error', 'lost', 'cancel',
                                   'stuck', 'coast'])
def test_interruption_requests_zero_and_never_resumes(monkeypatch, issue):
    driver, bridge, args = setup_driver(monkeypatch, 90, -.8, issue)
    with pytest.raises((NavigationError, RuntimeError, InterruptedError)):
        driver.shift(args)
    stop = driver.stop()
    if issue == 'unknown':
        assert not bridge.commands and not stop['requested']
    else:
        assert bridge.commands[0] > 0 and bridge.commands[-3:] == [0, 0, 0]
        assert stop['physical_stop_confirmed'] is (issue not in ('coast', 'fault', 'base_error'))


def handoff(monkeypatch, issue=None, heading=90):
    """Record calls on a single fake connection. No network or device access."""
    driver, bridge, corner = setup_driver(monkeypatch, heading, -.8, issue)
    goal = dict(corner, y=.6, heading_deg=90, linear_speed_m_s=.5, angular_speed_rad_s=.8)
    corner['position_tolerance_m'] = .10
    del goal['axis']
    monkeypatch.setattr(navigation, 'time', SimpleNamespace(monotonic=lambda: bridge.now, time=lambda: bridge.now))
    calls = []
    owner = threading.get_ident()
    saved = threading.Event()
    original_send = bridge.send
    original_recv = bridge.recv
    original_connect = driver.connect
    events = []

    def connect():
        calls.append('connect')
        original_connect()

    def send(raw):
        assert threading.get_ident() == owner
        msg = json.loads(raw)
        if msg['op'] == 'subscribe':
            calls.append(msg['topic'])
        if msg['op'] == 'call_service':
            assert driver.stop_result['physical_stop_confirmed'] and driver.corner == corner
            calls.append(msg['service'])
            if issue == 'busy':
                events.append(dict(op='publish', topic=STATUS_TOPIC, msg=dict(map_name='map', status=1)))
            if issue == 'map':
                events.append(dict(op='publish', topic=lat.MAP_TOPIC, msg=dict(nav=dict(state=True, name='other'))))
            events.append(dict(op='service_response', id=msg['id'], result=True,
                               values=dict(success=True, result=True)))
        original_send(raw)

    def recv():
        if events:
            return json.dumps(events.pop(0))
        if bridge.commands and not saved.is_set():
            assert saved.wait(2)
        return original_recv()

    def http(method, path, body=None):
        calls.append(path.split('?')[0])
        if path == '/set_task':
            try:
                assert threading.get_ident() != owner
                assert bridge.velocity != 0 and driver.dispatched
                assert body['points'][0]['position'] == dict(x=-.8, y=.6, theta=90)
                assert (body['speed'], body['rotateSpeed'], body['evadible']) == (.5, .8, 1)
                if issue == 'save':
                    raise TimeoutError('save reply lost')
            finally:
                saved.set()
        elif path == '/run_list_task':
            assert threading.get_ident() == owner
            assert bridge.commands[-3:] == [0, 0, 0]
            assert driver.corner == corner and driver.stop_result['physical_stop_confirmed']
            if issue == 'lost_reply':
                raise TimeoutError('run reply lost')
            bridge.now += .02
            stamp = dict(secs=int(bridge.now), nsecs=int(bridge.now%1*1e9))
            events.append(dict(op='publish', topic=lat._BASE, msg=dict(header=dict(stamp=stamp), x_linear_vel=.1)))
            for status in (1, 3):
                events.append(dict(op='publish', topic=STATUS_TOPIC, msg=dict(map_name='map', status=status)))
                events.append(dict(op='publish', topic=POSE_TOPIC, msg=dict(
                    mapName='map', locationLost=False, x=-.8, y=.6, rotation=90,
                    smachStatus=status, taskName=body['taskName'])))
        else:
            assert method == 'DELETE' and driver.task in path
        return {'code': 0}

    bridge.close = lambda timeout: calls.append('close')
    driver.connect, driver._request_http = connect, http
    bridge.send, bridge.recv = send, recv
    return driver, bridge, corner, goal, calls


def test_cross_track_drift_between_five_and_ten_cm_only_allowed_before_point_navigation(monkeypatch):
    driver, bridge, corner, goal, calls = handoff(monkeypatch, heading=94.5)
    try:
        result = driver.shift(corner, goal)
        assert .05 < abs(bridge.y) < result['distance_error_m'] <= .10
        assert driver.navigate(goal)['navigation_status'] == 3
    finally:
        driver.close()
    assert calls.count('/run_list_task') == 1

    driver, bridge, final = setup_driver(monkeypatch, 94.5, -.8)
    with pytest.raises(NavigationError, match='沿 Y 轴偏离路径') as error:
        driver.shift(final)
    assert driver.stop()['physical_stop_confirmed']
    check = error.value.feedback['path_check']
    assert check['limit'] == .05 and .05 < check['value'] < .10


def test_intermediate_shift_rejects_drift_above_ten_cm(monkeypatch):
    driver, bridge, corner, goal, calls = handoff(monkeypatch)
    original_send = bridge.send

    def send(raw):
        original_send(raw)
        if bridge.velocity:
            bridge.y = .101

    bridge.send = send
    try:
        with pytest.raises(NavigationError, match='偏离路径') as error:
            driver.shift(corner, goal)
        assert driver.stop()['physical_stop_confirmed']
        check = error.value.feedback['path_check']
        assert check['value'] == .101 and check['limit'] == .10
    finally:
        driver.close()
    assert '/run_list_task' not in calls


def test_prepared_point_uses_one_socket_and_only_runs_after_verified_stop(monkeypatch):
    driver, bridge, corner, goal, calls = handoff(monkeypatch)
    try:
        assert driver.shift(corner, goal)['state'] == 'succeeded'
        assert '/run_list_task' not in calls
        assert driver.navigate(goal)['navigation_status'] == 3
        assert {'shift_setup', 'zero_to_stopped', 'stopped_to_pose', 'save_task', 'remaining_save_wait',
                'configure', 'zero_to_dispatch', 'run_list_task'} <= driver.timings_ms.keys()
        assert driver.timings_ms['zero_to_forward_feedback'] > driver.timings_ms['zero_to_dispatch']
    finally:
        driver.close()
    for name in ('connect', POSE_TOPIC, STATUS_TOPIC, lat.MAP_TOPIC, '/set_task', '/run_list_task', '/delete_task', 'close'):
        assert calls.count(name) == 1
    assert calls.index('/set_task') < calls.index('/run_management/set_navi_params') < calls.index('/run_list_task')


@pytest.mark.parametrize('issue', ['save', 'obstacle', 'coast', 'cancel', 'busy', 'map', 'changed', 'stale_map',
                                   'moving', 'cancel_at_corner'])
def test_failed_handoff_discards_only_saved_task(monkeypatch, issue):
    driver, bridge, corner, goal, calls = handoff(monkeypatch, issue)
    try:
        with pytest.raises((NavigationError, RuntimeError, InterruptedError, TimeoutError)):
            driver.shift(corner, goal)
            if issue == 'changed':
                goal['y'] += 1
            if issue == 'cancel_at_corner':
                driver.cancelled = lambda: True
            if issue == 'stale_map':
                driver.received[lat.MAP_TOPIC] -= 3
            if issue == 'moving':
                driver.samples[lat._BASE]['y_linear_vel'] = .05
            driver.navigate(goal)
        driver.stop()
    finally:
        driver.close()
    assert bridge.commands[-3:] == [0, 0, 0] and '/run_list_task' not in calls
    assert calls.count('/set_task') == calls.count('/delete_task') == calls.count('close') == 1


def test_lost_dispatch_reply_uses_controller_stop_and_never_deletes_uncertain_task(monkeypatch):
    driver, bridge, corner, goal, calls = handoff(monkeypatch, 'lost_reply')
    try:
        driver.shift(corner, goal)
        with pytest.raises(TimeoutError, match='run reply'):
            driver.navigate(goal)
        assert driver.stop()['controller_acknowledged']
    finally:
        driver.close()
    assert '/agx_smach_operate' in calls and '/delete_task' not in calls


def test_slow_http_save_never_blocks_joystick_stop(monkeypatch):
    driver, bridge, corner = setup_driver(monkeypatch, 90, -.8)
    goal = dict(corner, y=.6, linear_speed_m_s=.5, angular_speed_rad_s=.8)
    del goal['axis']
    started = threading.Event()
    release = threading.Event()
    requests = []

    def delayed(method, path, body=None):
        requests.append(path.split('?')[0])
        if path == '/set_task':
            started.set()
            assert release.wait(3)

    driver._request_http = delayed
    bridge.close = lambda timeout: None
    driver.cancelled = lambda: len(bridge.commands) >= 2 and started.is_set()
    try:
        with pytest.raises(InterruptedError):
            driver.shift(corner, goal)
        assert driver.stop()['physical_stop_confirmed']
        assert bridge.commands[-3:] == [0, 0, 0]
        assert not driver.save_future.done()
    finally:
        release.set()
        driver.close()
    assert requests == ['/set_task', '/delete_task']


def sampled_driver(monkeypatch):
    driver, bridge, goal = setup_driver(monkeypatch, 90, -.8)
    driver.connect()
    while not all(t in driver.samples for t in (*lat._MAX_AGE, STATUS_TOPIC, lat.MAP_TOPIC)):
        driver._receive(.25)
    return driver, bridge, goal


def test_pose_agreement_tolerance_is_independent_of_arrival(monkeypatch):
    driver, bridge, goal = sampled_driver(monkeypatch)
    pose = driver.samples[POSE_TOPIC]
    pose.update(x=.10, rotation=95)
    driver._check(goal)
    with pytest.raises(NavigationError, match='未确认目标位姿'):
        driver._arrival(dict(goal, x=0))
    pose.update(x=.101)
    with pytest.raises(NavigationError, match='位置差超限') as error:
        driver._check(goal)
    check = error.value.feedback['pose_check']
    assert check['distance_m'] == .101 and check['distance_limit_m'] == .10
    assert check['map_pose']['x'] == .101 and check['odom']['x'] == 0
    assert check['violations'] == ['位置差超限']
    pose.update(x=0, rotation=95.01)
    with pytest.raises(NavigationError, match='朝向差超限') as error:
        driver._check(goal)
    check = error.value.feedback['pose_check']
    assert check['heading_limit_deg'] == 5 and check['heading_error_deg'] == pytest.approx(5.01)
    pose.update(rotation=90)
    with pytest.raises(NavigationError, match='车身横向偏离目标轴'):
        driver._check(dict(goal, heading_deg=96))
    assert not bridge.commands


def test_moving_pose_allowance_accounts_for_time_gap_only_during_motion(monkeypatch):
    driver, _, goal = sampled_driver(monkeypatch)
    driver.received[POSE_TOPIC] = driver.received[lat._ODOM] - .5
    driver.samples[POSE_TOPIC]['x'] = .25
    driver.dispatched = True
    driver._check(goal)
    driver.samples[POSE_TOPIC]['x'] = .251
    with pytest.raises(NavigationError, match='位置差超限') as error:
        driver._check(goal)
    check = error.value.feedback['pose_check']
    assert check['gap_s'] == .5 and check['distance_limit_m'] == pytest.approx(.25)
    driver.dispatched = False
    with pytest.raises(NavigationError) as error:
        driver._check(goal)
    assert error.value.feedback['pose_check']['distance_limit_m'] == .10
