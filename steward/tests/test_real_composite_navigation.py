"""Exercise rapid repositioning on isolated NAVIS, joystick and lift doubles."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace

import pytest

from steward.ego.real import composite
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.skills import SkillCatalog
from steward.ego.real.console.composite_plans import parse
from steward.ego.real.drivers import materials
from steward.ego.real.drivers.navigation import NavigationError
from steward.ego.real.motion import Motion
from steward.net import HttpError

GOAL = dict(name='move_to_target', x=3.25, y=-1, heading_deg=65, height_mm=285)


def wait_cancel(cancelled):
    deadline = time.monotonic() + 3
    while not cancelled():
        if time.monotonic() > deadline:
            raise AssertionError('sibling cancellation did not arrive')
        time.sleep(.005)
    raise InterruptedError('cancelled')


@pytest.fixture
def rig(monkeypatch):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    r = SimpleNamespace(drivers=[], closed=[], mode='ok', events=[], goals=[], stops=[], map=cfg['navigation']['map'],
                        overlap=threading.Barrier(2, timeout=3), moving=threading.Event(),
                        lifted=threading.Event(), gone=threading.Event())
    r.bins = [dict(location_code='near', map_name=r.map, x=0, y=2, yaw=0, height=600)]

    def locations(config, path, cancelled):
        assert path == '/locations'
        if r.mode == 'offline':
            raise ValueError('warehouse offline')
        return r.bins

    monkeypatch.setattr(materials, '_read', locations)

    class Nav:
        def __init__(self, config, cancelled):
            self.cancelled = cancelled

        def read_state(self, timeout):
            assert timeout == 5
            first = not r.events
            r.events.append('read')
            return dict(state='succeeded', pose_valid=True, location_lost=False,
                        pose=dict(x=0, y=2 if first else 1.5, heading_deg=90),
                        map_name='other' if r.mode == 'map' else r.map,
                        scheduler_status=1 if r.mode == 'busy' else 3,
                        navigation_status=dict(map_name=r.map, status=1 if r.mode == 'busy_after' and not first else 0))

        def navigate(self, args):
            r.drivers.append(self)
            r.events.append('nav')
            r.goals.append(args)
            if len(r.goals) == 1:
                r.overlap.wait()
                r.moving.set()
                if r.mode in ('lift_error', 'stop', 'disconnect'):
                    wait_cancel(self.cancelled)
                if r.mode == 'nav_error':
                    raise TimeoutError('corner timeout')
            if len(r.goals) == 2 and r.mode == 'final_error':
                raise TimeoutError('goal timeout')
            return dict(state='succeeded', navigation_status=3, pose=args,
                        distance_error_m=1 if r.mode == 'miss' else .01, heading_error_deg=.5)

        def stop(self):
            r.stops.append('nav')
            return dict(controller_acknowledged=True, physical_stop_confirmed=False)

        def close(self):
            r.closed.append(self)

    class Shift(Nav):
        def shift(self, args, next_goal=None):
            r.prepared = next_goal
            result = super().navigate(args)
            if r.mode == 'pose_error':
                raise NavigationError('横移位置差超限', dict(pose_check=r.pose_check))
            result.pop('navigation_status')
            result['stop'] = dict(physical_stop_confirmed=r.mode != 'coasting')
            return result

    class Jog:
        def __init__(self, config, cancelled):
            self.cancelled = cancelled

        def move(self, args):
            r.events.append('back')
            assert args == dict(direction='backward', speed=.2, duration_s=1.5)
            if r.mode == 'back_error':
                raise TimeoutError('joystick')
            return dict(state='succeeded', command_stream_complete=True,
                        stop=dict(write_acknowledged=r.mode != 'zero_missing'))

        def stop(self):
            r.stops.append('back')
            return dict(write_acknowledged=True)

        def close(self):
            pass

    class Lift:
        def __init__(self, port, *, cancelled, **kwargs):
            self.cancelled = cancelled

        def set_height(self, height, *, timeout, speed_rpm):
            assert (height, timeout, speed_rpm) == (GOAL['height_mm'], 60, 900)
            r.events.append('lift')
            r.overlap.wait()
            if r.mode == 'lift_error':
                raise TimeoutError('lift')
            if r.mode in ('stop', 'disconnect', 'nav_error', 'miss', 'final_error'):
                wait_cancel(self.cancelled)
            r.lifted.set()
            return dict(height=height, speed_rpm=0, fault_bits=0)

        def stop(self):
            r.stops.append('lift')
            return dict(speed_rpm=0)

        def close(self):
            pass

    r.motion = Motion(cfg, lambda *a: None, navigation_factory=Nav, timed_move_factory=Jog,
                      lift_factory=Lift, lateral_factory=Shift)
    r.motion.begin(SkillCatalog().composites)
    try:
        yield r
    finally:
        r.motion.close()


def test_empty_travel_can_retreat_shift_and_lift_without_third_camera(rig):
    motion = rig.motion
    motion.stop()
    motion.drop_enabled = True
    motion.poses = SimpleNamespace(both_open=lambda: True)
    motion.begin(SkillCatalog().composites)
    result = motion.execute(composite.TOOL, dict(GOAL, heading_deg=90))
    assert result['state'] == 'succeeded'
    assert {'move_for_duration', 'lateral_shift', 'lift_move', 'navigate_to_pose'} <= {
        step['tool'] for step in result['steps']}
    status = motion.task.drops.status()
    assert status['armed'] and not status['required'] and not status['error']


@pytest.mark.parametrize('x,y,corner', [(3.25, -1, -90), (1, 3, 90), (0, 3, None), (3, 1.5, None), (0, 1.5, None)])
def test_post_retreat_origin_and_one_lift_for_whole_route(rig, x, y, corner):
    result = rig.motion.execute(composite.TOOL, dict(GOAL, x=x, y=y))
    assert result['state'] == 'succeeded', result
    assert rig.events[:3] == ['read', 'back', 'read']
    assert rig.lifted.is_set() and rig.events.count('lift') == 1 and not rig.stops
    expected = [(x, y, 65)] if corner is None else [(x, 1.5, corner), (x, y, 65)]
    assert [(g['x'], g['y'], g['heading_deg']) for g in rig.goals] == expected
    for goal in rig.goals:
        assert goal['map_name'] == rig.map and goal['timeout_s'] == 120
        assert (goal['linear_speed_m_s'], goal['angular_speed_rad_s']) == (.5, .8)
    assert result['steps'][-1]['result']['pose'] == rig.goals[-1]
    assert 'release_verified' not in result


@pytest.mark.parametrize('x,y,retreat', [(.6, 2.8, True), (1, 2, True), (1.0001, 2, False), (.8, 2.8, False)])
def test_departure_uses_nearest_bin_on_current_map_not_destination(rig, x, y, retreat):
    base = rig.bins[0]
    rig.bins = [dict(base, location_code='target', x=GOAL['x'], y=GOAL['y']),
                dict(base, map_name='other'), dict(base, x=x, y=y, quantity=0)]
    result = rig.motion.execute(composite.TOOL, GOAL)
    assert result['state'] == 'succeeded', result
    departure = result['steps'][0]['result']['departure']
    assert departure['nearest_location'] == 'near'
    assert departure['retreat_required'] is retreat
    assert departure['radius_m'] == 1
    assert rig.events.count('back') == int(retreat)
    assert rig.events.count('read') == 1 + int(retreat)
    assert rig.goals[0]['y'] == (1.5 if retreat else 2)
    assert rig.events.count('lift') == 1


def test_no_local_bins_skips_retreat_and_keeps_lateral_route(rig):
    rig.bins[0]['map_name'] = 'other'
    result = rig.motion.execute(composite.TOOL, dict(GOAL, heading_deg=90))
    assert result['state'] == 'succeeded', result
    assert result['steps'][0]['result']['departure']['nearest_location'] is None
    assert [step['tool'] for step in result['steps']] == [
        'get_navigation_state', 'lift_move', 'lateral_shift', 'navigate_to_pose']
    assert rig.goals[0]['y'] == 2


@pytest.mark.parametrize('mode', ['offline', 'bad_coordinate'])
def test_unknown_warehouse_prevents_departure_before_motion(rig, mode):
    rig.mode = mode
    rig.bins[0]['x'] = None
    with pytest.raises(HttpError, match='无法判断离站距离'):
        rig.motion.execute(composite.TOOL, GOAL)
    assert not rig.events


@pytest.mark.parametrize('change', [dict(height_mm=149), dict(height_mm=751), dict(height_mm=200.5),
    dict(x=float('nan')), dict(y=False), dict(heading_deg=181), dict(speed=.3), dict(name='place_small_in_bin')])
def test_invalid_target_never_starts_retreat(rig, change):
    for args in [{**GOAL, **change}, dict(name='move_to_target'), dict(name='move_to_target', x=1)]:
        with pytest.raises(HttpError):
            rig.motion.execute(composite.TOOL, args)
    assert not rig.events


@pytest.mark.parametrize('mode,goals', [('map', 0), ('busy', 0), ('busy_after', 0), ('back_error', 0),
    ('zero_missing', 0), ('lift_error', 1), ('nav_error', 1), ('miss', 1), ('final_error', 2)])
def test_failure_prevents_remaining_steps_and_interrupts_peer(rig, mode, goals):
    rig.mode = mode
    result = rig.motion.execute(composite.TOOL, GOAL)
    assert result['state'] == 'failed' and rig.motion.last_result == result
    assert len(rig.goals) == goals
    if not goals:
        assert 'lift' not in rig.events
        assert ('back' in rig.events) == (mode not in ('map', 'busy'))
    else:
        assert 'lift' in rig.stops
        if mode != 'miss':
            assert 'nav' in rig.stops


@pytest.mark.parametrize('mode', ['stop', 'disconnect'])
def test_stop_cancels_navigation_and_lift_before_releasing_ownership(rig, mode):
    rig.mode = mode
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(rig.motion.execute, composite.TOOL, GOAL, rig.gone.is_set)
        assert rig.moving.wait(3)
        if mode == 'stop':
            assert rig.motion.stop(operator=True)['interrupted_tool'] == composite.TOOL
        else:
            rig.gone.set()
        result = future.result(timeout=4)
    assert result['state'] == 'failed' and sorted(rig.stops) == ['lift', 'nav']
    assert len(rig.goals) == 1 and rig.motion.done.is_set()


@pytest.mark.parametrize('old,new', [('direction: backward', 'direction: forward'), ('speed: max', 'speed: 1'),
    ('if_within_location_m: 1', 'if_within_location_m: 0'), ('if_within_location_m: 1', 'if_within_location_m: true'),
    ('if_within_location_m: 1', 'if_within_location_m: .nan'), ('if_within_location_m: 1', 'other: 1'),
    ('x: $x', 'x: $y'), ('height_mm: $height_mm', 'height_mm: 0'), ('manhattan_navigation:', 'navigate_to_pose:')])
def test_malformed_route_rejected_on_edit(old, new):
    text = SkillCatalog().detail('composite-skills')['text']
    assert old in text
    with pytest.raises(ValueError):
        parse(text.replace(old, new))


@pytest.mark.parametrize('heading,shift', [(90, True), (95, True), (85, True), (95.01, False), (-90, False)])
def test_lateral_corner_only_with_matching_heading(rig, heading, shift):
    result = rig.motion.execute(composite.TOOL, dict(GOAL, x=-.8, y=1.85, heading_deg=heading))
    assert result['state'] == 'succeeded'
    assert [s['tool'] for s in result['steps']][-2:] == [
        'lateral_shift' if shift else 'navigate_to_pose', 'navigate_to_pose']
    corner, final = rig.goals
    assert rig.drivers[0] is rig.drivers[1] and rig.closed.count(rig.drivers[0]) == 1
    assert getattr(rig, 'prepared', None) == (final if shift else None)
    assert (corner['x'], corner['y'], corner['heading_deg']) == (-.8, 1.5, 90)
    assert (corner['linear_speed_m_s'], corner['angular_speed_rad_s']) == ((.3, 0) if shift else (.5, .8))
    assert corner['position_tolerance_m'] == (.10 if shift else .05)
    assert final['position_tolerance_m'] == .05
    assert final['heading_deg'] == heading and final['linear_speed_m_s'] == .5


@pytest.mark.parametrize('mode', ['coasting', 'lift_error', 'miss'])
def test_shift_failure_blocks_next_leg(rig, mode):
    rig.mode = mode
    result = rig.motion.execute(composite.TOOL, dict(GOAL, heading_deg=90))
    assert rig.motion.last_result == result and result['state'] == 'failed'
    assert len(rig.goals) == 1 and result['steps'][-1]['tool'] == 'lateral_shift'
    assert rig.closed.count(rig.drivers[0]) == 1


def test_pose_disagreement_is_logged_after_stop_and_retained_in_failed_step(rig):
    rig.mode = 'pose_error'
    rig.pose_check = dict(odom=dict(x=.101), map_pose=dict(x=0), distance_m=.101, distance_limit_m=.10)
    logs = []

    def emit(level, source, message, detail=None):
        if (level, source) == ('ERROR', 'navigation'):
            logs.append((message, detail, 'nav' in rig.stops))

    rig.motion.emit = emit
    result = rig.motion.execute(composite.TOOL, dict(GOAL, heading_deg=90))
    assert result['state'] == 'failed' and len(rig.goals) == 1
    assert result['steps'][-1]['result']['feedback']['pose_check'] == rig.pose_check
    (message, detail, stopped), = logs
    assert stopped and detail == rig.pose_check
    assert '横移位置差超限' in message and '里程计' in message and '地图定位' in message


def test_cross_body_second_leg_and_no_public_shift_tool(rig):
    goal = dict(GOAL, heading_deg=-179, position_tolerance_m=.05)
    steps = list(composite._waypoints(dict(x=5, y=2, heading_deg=179), goal, True))
    assert [tool for tool, _ in steps] == ['navigate_to_pose', 'lateral_shift']
    assert steps[0][1]['heading_deg'] == -179 and steps[1][1]['axis'] == 'y'
    assert steps[1][1]['position_tolerance_m'] == .05
    with pytest.raises(HttpError):
        rig.motion.execute('lateral_shift', steps[1][1])
