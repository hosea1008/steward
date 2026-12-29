"""Exercise named pose loading without connecting to robot hardware."""
from contextlib import nullcontext
import json
from types import SimpleNamespace
import sys

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.drivers import arm_restore as restore, arm_position, arm_worker, arm_zero
from steward.ego.real.motion import Motion, validate_arguments
from steward.net import HttpError

TOOL = 'load_arms_position'
START = {'left': [-12000, 2000, -5000, 6000, -8000, 7000, 54000],
         'right': [8000, 20000, -10000, 1000, 6000, -3000, 1000]}
GOAL = {'left': [6000, 9000, -1000, -2000, 4000, 3000, 3000],
        'right': [-4000, 10000, -20000, 0, -3000, 4000, 70000]}


def config():
    return load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']


@pytest.mark.parametrize('args', [{}, {'name': ''}, {'name': '准备', 'target': GOAL},
    *[{'name': '准备', 'follow_gripper': v} for v in [None, 0, 1, 'false']],
    *[{'name': '准备', 'speed_percent': v} for v in [True, 0, 101, 200, 1.5, '5', None]]])
def test_invalid_arguments_never_become_arm_commands(args):
    with pytest.raises(HttpError):
        validate_arguments(TOOL, args)


def test_named_pose_uses_validated_snapshot_and_never_accepts_cross_robot_targets(tmp_path):
    calls = []
    class Worker:
        def __init__(self, cfg, cancelled): pass
        def execute(self, tool, args, *, target, operator_stop):
            calls.append((tool, args, target))
            return {'state': 'succeeded'}
        def close(self): pass
    cfg = config()
    motion = Motion(cfg, lambda *a: None, positions_root=tmp_path, arm_factory=Worker)
    try:
        limits = motion.state()['limits']
        assert limits['load_arms_default_percent'] == 80 and limits['load_arms_max_percent'] == 100
        motion.begin()
        path = arm_position.position_path(motion.positions_dir, '准备')
        path.parent.mkdir()
        entry = dict(version=1, robot_id=cfg['id'], model=cfg['model'], name='准备',
                     arms={s: dict(device='can_'+s, joint_angles_mdeg=v[:6], gripper_opening_um=v[6])
                           for s, v in GOAL.items()})
        for invalid in [None, 'bad JSON', dict(entry, robot_id='other'), dict(entry, arms={}),
                        dict(entry, arms={**entry['arms'], 'right': entry['arms']['left']}),
                        dict(entry, arms={**entry['arms'], 'left': dict(entry['arms']['left'], joint_angles_mdeg=[0]*5)}),
                        dict(entry, arms={**entry['arms'], 'left': dict(entry['arms']['left'], gripper_opening_um=True)})]:
            if invalid is not None:
                path.write_text(json.dumps(invalid) if isinstance(invalid, dict) else invalid)
            with pytest.raises(HttpError):
                motion.execute(TOOL, {'name': '准备', 'follow_gripper': True})
            assert not calls
        path.write_text(json.dumps(entry))
        motion.execute(TOOL, {'name': ' 准备 '})
        joints = {side: angles[:6] for side, angles in GOAL.items()}
        assert calls == [(TOOL, {'name': '准备', 'speed_percent': 80, 'follow_gripper': False}, joints)]
        assert restore.load(cfg, motion.positions_dir, '准备') == joints
        motion.execute(TOOL, {'name': '准备', 'follow_gripper': False})
        assert calls[-1] == calls[0]
        motion.execute(TOOL, {'name': '准备', 'follow_gripper': True})
        assert calls[-1][2] == GOAL
    finally:
        motion.close()


def test_interpolation_bounds_every_axis_and_shares_one_progress_curve():
    slow = list(restore.trajectory(START, GOAL, 5))
    fast = list(restore.trajectory(START, GOAL, 10))
    assert len(slow) == pytest.approx(2*len(fast), abs=2)
    assert slow[0] == START and slow[-1] == GOAL
    for side in START:
        for axis in range(7):
            a, b = START[side][axis], GOAL[side][axis]
            values = [p[side][axis] for p in slow]
            assert values == sorted(values, reverse=b<a)
            assert values[len(slow)//2] == pytest.approx((a+b)/2, abs=50)
            steps = [abs(v-u) for u,v in zip(values, values[1:])]
            assert max(steps) <= 100
            assert steps[0] == steps[-1] == 0
    for sample in slow:
        progress = (sample['right'][6] - 1000) / 69000
        for side in START:
            for x,a,b in zip(sample[side], START[side], GOAL[side]):
                assert abs(x - (a + (b-a)*progress)) <= 1


@pytest.mark.parametrize('scenario', ['success', 'reduced', 'maximum', 'stalled', 'feedback_lost', 'cancel', 'limit',
                                      'grip_offset', 'grip_blocked', 'joints_only', 'grip_fault',
                                      'operator', 'operator_no_feedback', 'lag_5007', 'lag_15000',
                                      'lag_15001', 'lag_hold_failed', 'arrival_timeout', 'late_lag'])
def test_worker_coordinates_both_arms_and_stops_on_failure(monkeypatch, tmp_path, scenario):
    expected_speed = {'reduced': 35, 'maximum': 100}.get(scenario, 80)
    initial = {s: values.copy() for s, values in START.items()}
    if scenario == 'grip_offset':
        initial['right'][6] = 40000
    clock = SimpleNamespace(now=100.)
    clock.time = clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, 'now', clock.now+seconds)
    for module in (arm_zero, restore, arm_worker):
        monkeypatch.setattr(module, 'time', clock)
    # The fake SDK and stream contain no device access. Keep the real worker lock private to this test.
    monkeypatch.setattr(arm_worker, 'open', lambda *a: (tmp_path/'lock').open('a+'), raising=False)
    arms = {}
    class Arm:
        def __init__(self, device):
            self.side = side = device.split('_')[1]
            arms[side] = self
            self.current = initial[side].copy()
            self.sent = []
            self.joint_commands = []
            self.closed = self.stopped = False
        def ConnectPort(self): pass
        def DisconnectPort(self): self.closed = True
        def MotionCtrl_1(self, *args): self.stopped = True
        def ArmParamEnquiryAndConfig(self, **kwargs):
            assert scenario != 'joints_only'
        def GetGripperTeachingPendantParamFeedback(self):
            return SimpleNamespace(time_stamp=clock.now,
                arm_gripper_teaching_param_feedback=SimpleNamespace(max_range_config=70))
        def EnablePiper(self): return True
        def GetArmStatus(self):
            return SimpleNamespace(time_stamp=clock.now, arm_status=SimpleNamespace(arm_status=0, err_code=0))
        def ModeCtrl(self, *args): assert args == (1, 1, expected_speed, 0)
        def JointCtrl(self, *values):
            self.joint_commands.append(list(values))
            if scenario != 'stalled': self.current[:6] = values
            if self.side == 'right' and len(self.joint_commands) == 10 and scenario.startswith('lag_'):
                self.current[0] -= {'lag_5007': 5007, 'lag_15000': 15000}.get(scenario, 15001)
            if scenario == 'joints_only': self.sent.append(self.current.copy())
        def GripperCtrl(self, opening, effort, code, reset):
            assert scenario != 'joints_only'
            assert (effort, code, reset) == (1000, 1, 0)
            if scenario != 'grip_blocked': self.current[6] = opening
            if scenario == 'grip_offset' and self.side == 'right':
                self.current[6] = max(opening, 3400)
            self.sent.append(self.current.copy())
    final_reads = 0
    def snapshot(stream, check, timeout):
        nonlocal final_reads
        if stream == 'hold' and scenario == 'lag_hold_failed':
            raise TimeoutError('hold feedback lost')
        if scenario in ('arrival_timeout', 'late_lag') and arms['right'].sent and arms['right'].sent[-1] == GOAL['right']:
            final_reads += 1
            if final_reads == 2:
                arms['right'].current[0] += 5007 if scenario == 'arrival_timeout' else 15001
        if len(arms['left'].sent) == 10:
            if scenario.startswith('operator'):
                if (tmp_path/'operator-stop').exists() and scenario == 'operator_no_feedback':
                    raise TimeoutError('feedback lost')
                (tmp_path/'operator-stop').touch()
                check()
            if scenario == 'feedback_lost': raise TimeoutError('missing feedback')
            if scenario == 'cancel': raise InterruptedError('cancelled')
        if scenario == 'joints_only':
            return {'arms': {s: dict(joint_angles_mdeg=a.current[:6]) for s,a in arms.items()}}
        return {'arms': {s: dict(joint_angles_mdeg=a.current[:6], gripper_opening_um=a.current[6],
                                gripper_status=65 if scenario == 'grip_fault' else 64) for s, a in arms.items()}}
    def stream(devices, *, include_gripper):
        if not include_gripper and scenario != 'joints_only':
            return nullcontext('hold')
        assert include_gripper == (scenario != 'joints_only')
        return nullcontext('motion')
    monkeypatch.setattr(arm_position, 'feedback_stream', stream)
    monkeypatch.setattr(arm_position, 'read_snapshot', snapshot)
    monkeypatch.setitem(sys.modules, 'piper_sdk', SimpleNamespace(C_PiperInterface_V2=Arm))
    target = {s: v.copy() for s,v in GOAL.items()}
    target['left'][2] = 264
    if scenario == 'limit': target['right'][6] = 90000
    args = {'name': '准备', 'follow_gripper': True}
    if scenario == 'maximum': args['speed_percent'] = 100
    if scenario == 'reduced': args['speed_percent'] = 35
    if scenario == 'grip_offset': target['right'][6] = 1600
    if scenario == 'joints_only':
        del args['follow_gripper']
        target = {s: v[:6] for s, v in target.items()}
    result = arm_worker.run(dict(tool=TOOL, arguments=args, config=config(),
                                 target=target, directory=str(tmp_path)))
    assert all(a.closed for a in arms.values())
    if scenario.startswith('operator'):
        assert result['finish_reason'] == 'operator_stop'
        assert not result['stop']['electronic_estop_requested']
        assert not result['stop']['physical_stop_confirmed']
        assert all(not a.stopped and len(a.sent) == 10 for a in arms.values())
        if scenario == 'operator_no_feedback':
            assert result['stop']['error'] == 'feedback lost'
            assert all(len(a.joint_commands) == 10 for a in arms.values())
        else:
            for side, arm in arms.items():
                assert len(arm.joint_commands) == 11
                assert arm.joint_commands[-1] == result['stop']['hold_targets_mdeg'][side] == arm.sent[-1][:6]
        return
    if scenario in ('stalled', 'lag_15001', 'lag_hold_failed', 'arrival_timeout', 'late_lag'):
        assert result['state'] == 'failed' and not result['execution_complete']
        assert result['finish_reason'] == ('arrival_timeout' if scenario == 'arrival_timeout' else 'tracking_error')
        assert not result['stop']['electronic_estop_requested'] and not (tmp_path/'operator-stopped').exists()
        assert all(not a.stopped for a in arms.values())
        if scenario.startswith('lag_'):
            tracking = result['tracking']
            assert (tracking['step'], tracking['side'], tracking['joint']) == (10, 'right', 1)
            assert tracking['target_mdeg'] - tracking['measured_mdeg'] == tracking['error_mdeg'] == 15001
            assert all(len(arm.sent) == 10 for arm in arms.values())
        if scenario == 'lag_hold_failed':
            assert result['stop']['error'] == 'hold feedback lost'
            assert all(len(a.joint_commands) == 10 for a in arms.values())
        else:
            for side, arm in arms.items():
                assert len(arm.joint_commands) == len(arm.sent) + 1
                assert arm.joint_commands[-1] == result['stop']['hold_targets_mdeg'][side] == arm.current[:6]
        return
    if scenario in ('feedback_lost', 'cancel', 'limit', 'grip_fault'):
        assert result['state'] == 'failed' and all(a.stopped for a in arms.values())
        assert result['stop']['requested']
        if scenario == 'limit': assert not any(a.sent for a in arms.values())
        return
    assert result['arrival_confirmed'] and result['state'] == 'succeeded'
    assert result['speed_percent'] == result['controller_speed_percent'] == expected_speed
    if scenario == 'maximum':
        assert len(arms['left'].sent) == 66
        assert len(arms['left'].sent) < len(list(restore.trajectory(initial, target, 80)))
    assert result['limit_adjustments']['left']['commanded'][2] == 0
    assert result['joint_error_mdeg']['left'] == 264
    assert len(arms['left'].sent) == len(arms['right'].sent) >= 51
    for side, arm in arms.items():
        assert not arm.stopped and arm.sent[0] == initial[side]
        assert arm.sent[-1][:6] == restore.bounded(target[side][:6], None)
    if scenario == 'joints_only':
        assert not result['follow_gripper'] and 'gripper_error_um' not in result
        assert all(a.current[6] == START[s][6] for s,a in arms.items())
        assert len(arms['left'].sent) == len(list(restore.trajectory(
            {s:v[:6] for s,v in START.items()}, {s:restore.bounded(v, None) for s,v in target.items()}, 80)))
    elif scenario in ('grip_offset', 'grip_blocked'):
        assert result['follow_gripper'] and not result['gripper_arrival_confirmed']
        assert '夹爪未到位' in result['warning']
        if scenario == 'grip_offset':
            assert result['gripper_error_um'] == {'left': 0, 'right': 1800}
            assert '右夹爪误差 1.8 mm' in result['warning']
        else:
            assert min(result['gripper_error_um'].values()) > 5000
    else:
        assert result['gripper_arrival_confirmed'] and 'warning' not in result
        assert all(a.current[6] == target[s][6] for s,a in arms.items())


@pytest.mark.parametrize('offset', [1001, 3000, -3000, 3001, -3001])
def test_hold_checks_three_degree_limit_without_moving_gripper(monkeypatch, offset):
    writes = []
    arm = SimpleNamespace(JointCtrl=lambda *angles: writes.append(list(angles)))
    initial = START['left'][:6]
    shifted = [initial[0] + offset, *initial[1:]]
    readings = iter([initial, initial, initial, initial, initial, shifted])
    monkeypatch.setattr(arm_position, 'feedback_stream', lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(restore, 'measured', lambda *args: {'left': next(readings)})
    if abs(offset) <= 3000:
        assert restore.hold_position([('left', arm)], {}, {'left'}) == {'left': initial}
    else:
        with pytest.raises(RuntimeError, match='关节保持反馈偏差超过 3°'):
            restore.hold_position([('left', arm)], {}, {'left'})
    assert writes == [initial]
