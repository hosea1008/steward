"""No hardware. Barriers require the two device calls to overlap."""
from concurrent.futures import ThreadPoolExecutor
import base64
import threading
from types import SimpleNamespace

import pytest

from steward.ego.real import composite
from steward.ego.real.console.skills import SkillCatalog
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.drivers import arm_restore
from steward.ego.real.motion import Motion
from steward.net import HttpError

SMALL = {'name': 'place_small_in_bin'}


@pytest.fixture
def robot(monkeypatch, tmp_path):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    r = SimpleNamespace(mode='ok', calls=[], barrier=threading.Barrier(2, timeout=3),
                        ready=threading.Event(), lift_closed=threading.Event(), arm_closed=threading.Event(),
                        stopped=threading.Event(), held=threading.Event(), gone=threading.Event())

    def load(config, path, name, follow):
        assert path == tmp_path / cfg['id'] and not follow
        return {'pose': name}

    monkeypatch.setattr(arm_restore, 'load', load)

    class Lift:
        def __init__(self, port, *, cancelled, **kwargs):
            self.cancelled = cancelled

        def set_height(self, height, *, timeout, speed_rpm):
            r.calls.append('lift_move')
            assert height == 150 and timeout == 60 and speed_rpm == 900
            r.barrier.wait()
            if r.mode == 'lift_error':
                raise TimeoutError('lift timeout')
            if r.mode in ('stop', 'disconnect', 'arm_error'):
                for _ in range(300):
                    if self.cancelled():
                        raise InterruptedError('halt lift')
                    r.gone.wait(.01)
                raise AssertionError('lift cancellation missing')
            return dict(height=140 if r.mode == 'height' else 150, speed_rpm=0, fault_bits=0)

        def stop(self):
            r.stopped.set()
            return dict(speed_rpm=0)

        def close(self):
            r.lift_closed.set()
            if r.mode == 'close':
                raise OSError('close failed')

    class Arm:
        def __init__(self, config, cancelled):
            self.cancelled = cancelled

        def execute(self, tool, args, *, operator_stop, target=None):
            r.calls.append(tool)
            if tool == 'load_arms_position':
                assert target == {'pose': args['name']} and not args['follow_gripper']
                assert args['speed_percent'] == 80
                r.barrier.wait()
                r.ready.set()
                if r.mode in ('stop', 'lift_error', 'disconnect'):
                    for _ in range(300):
                        if operator_stop.wait(.01):
                            r.held.set()
                            return dict(state='failed', error='holding')
                        if self.cancelled() and r.mode == 'disconnect':
                            return dict(state='failed', error='disconnected')
                    raise AssertionError('arm cancellation missing')
                if r.mode == 'arm_error':
                    return dict(state='failed', error='arm error')
                return dict(state='succeeded', arrival_confirmed=r.mode != 'arrival')
            if tool == 'control_gripper':
                assert r.lift_closed.is_set() and r.arm_closed.is_set()
                side = getattr(r, 'release_side', 'right')
                assert args == {'side': side, 'action': 'open'}
                if r.mode == 'after_open':
                    r.gone.set()
                return dict(state='succeeded', action='open', commanded_sides=[] if r.mode == 'open' else [side])
            assert tool == 'arms_zero' and r.calls[-2] == 'control_gripper'
            assert args == dict(timeout_s=30, speed_percent=50, open_grippers=False)
            return dict(state='succeeded', arrival_confirmed=r.mode != 'zero')

        def close(self):
            r.arm_closed.set()

    r.motion = Motion(cfg, lambda *a: None, positions_root=tmp_path, arm_factory=Arm, lift_factory=Lift)
    r.motion.begin(SkillCatalog().composites)
    try:
        yield r
    finally:
        r.motion.close()


@pytest.mark.parametrize('size,pose', [('small', '右臂下放小物体姿态'), ('large', '右臂下放大物体姿态'),
                                       ('left_small', '左臂下放小物体姿态')])
def test_join_before_open_then_zero(robot, size, pose):
    robot.release_side = 'left' if size == 'left_small' else 'right'
    result = robot.motion.execute(composite.TOOL, {'name': f'place_{size}_in_bin'})
    assert result['state'] == 'succeeded', result
    assert result['release_verified'] is False
    assert [s['tool'] for s in result['steps']] == ['lift_move', 'load_arms_position', 'control_gripper', 'arms_zero']
    assert result['steps'][1]['arguments']['name'] == pose
    assert robot.calls[2:] == ['control_gripper', 'arms_zero']
    assert robot.motion.done.is_set()


@pytest.mark.parametrize('name,pose', [
    ('observe_collection_bin', '左臂观察采集框'),
    ('observe_nearby_floor', '左臂观察采集框附近地面'),
])
def test_observation_combines_arrival_and_new_wrist_frame(robot, monkeypatch, name, pose):
    robot.barrier = threading.Barrier(1)
    motion = robot.motion
    motion.frames.update_health({'left_wrist': True})
    motion.frames.received('left_wrist', b'before')
    waiting = threading.Event()
    wait = motion.frames.received_frame.wait
    def entered(timeout):
        waiting.set()
        return wait(timeout)
    monkeypatch.setattr(motion.frames.received_frame, 'wait', entered)
    with ThreadPoolExecutor() as pool:
        request = pool.submit(motion.execute, composite.TOOL, dict(name=name))
        assert waiting.wait(1) and robot.arm_closed.is_set()
        motion.frames.received('left_wrist', b'in flight')
        assert not request.done()
        motion.frames.received('left_wrist', b'after')
        result = request.result(timeout=1)
    assert result['state'] == 'succeeded'
    assert [s['tool'] for s in result['steps']] == ['load_arms_position', 'observe_robot']
    assert result['steps'][0]['arguments']['name'] == pose
    assert robot.calls == ['load_arms_position']
    assert len(result['frames']) == 1 and result['frames'][0]['camera'] == 'left_wrist'
    assert base64.b64decode(result['frames'][0]['jpeg']) == b'after'
    assert 'jpeg' not in str(motion.last_result)


@pytest.mark.parametrize('mode', ['arrival', 'timeout', 'stop'])
def test_observation_fails_without_returning_a_pre_move_image(robot, mode):
    robot.mode = 'arrival' if mode == 'arrival' else 'ok'
    robot.barrier = threading.Barrier(1)
    motion = robot.motion
    motion.frames.received('left_wrist', b'before')
    motion.config['request_timeout_s'] = .1 if mode == 'timeout' else 2
    with ThreadPoolExecutor() as pool:
        request = pool.submit(motion.execute, composite.TOOL, dict(name='observe_collection_bin'))
        if mode == 'stop':
            assert robot.arm_closed.wait(1)
            motion.stop(operator=True)
        result = request.result(timeout=1)
    assert result['state'] == 'failed' and 'frames' not in result
    assert robot.calls == ['load_arms_position']
    if mode == 'arrival':
        assert len(result['steps']) == 1
    if mode == 'timeout':
        assert result['steps'][0]['result']['arrival_confirmed']
        assert 'observe_robot' in result['steps'][1]['result']['error']


def test_unknown_or_modified_plan_and_missing_pose_never_move(robot, monkeypatch):
    for args in [{}, {'name': []}, {'name': 'other'}, {**SMALL, 'height_mm': 0}, {**SMALL, 'steps': []}]:
        with pytest.raises(HttpError):
            robot.motion.execute(composite.TOOL, args)
    monkeypatch.undo()
    with pytest.raises(HttpError):
        robot.motion.execute(composite.TOOL, SMALL)
    assert not robot.calls and not robot.motion.active


@pytest.mark.parametrize('mode', ['lift_error', 'arm_error', 'height', 'arrival', 'close', 'open', 'after_open', 'zero'])
def test_incomplete_step_blocks_dependent_steps_and_reports_failure(robot, mode):
    robot.mode = mode
    result = robot.motion.execute(composite.TOOL, SMALL, robot.gone.is_set)
    assert result['state'] == 'failed' and robot.motion.last_result == result
    assert robot.calls[2:] == (['control_gripper', 'arms_zero'] if mode == 'zero'
                               else ['control_gripper'] if mode in ('open', 'after_open') else [])
    if mode == 'lift_error':
        assert robot.held.is_set() and robot.stopped.is_set()
    if mode == 'arm_error':
        assert robot.stopped.is_set()
    assert robot.motion.done.is_set()


@pytest.mark.parametrize('mode', ['stop', 'disconnect'])
def test_reservation_and_stop_cover_both_devices(robot, mode):
    robot.mode = mode
    m = robot.motion
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(m.execute, composite.TOOL, SMALL, robot.gone.is_set)
        assert robot.ready.wait(3)
        assert m.active['tool'] == composite.TOOL and not m.done.is_set()
        with pytest.raises(HttpError):
            m.read_lift_state({})
        with pytest.raises(HttpError):
            m.execute('control_gripper', dict(side='right', action='open'))
        if mode == 'stop':
            response = m.stop(operator=True)
            assert response['interrupted_tool'] == composite.TOOL
            assert robot.held.is_set() and robot.arm_closed.is_set() and robot.lift_closed.is_set()
        else:
            robot.gone.set()
        result = request.result(timeout=4)
        assert result['state'] == 'failed' and m.last_result == result and m.done.is_set()
        assert robot.stopped.is_set() and len(robot.calls) == 2
