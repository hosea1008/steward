"""Inspect saved Piper poses and coordinate all fourteen position targets."""
from datetime import datetime
import json
import math
import os
import time

from steward.net import HttpError
from . import arm_position
from .arm_zero import enable_arms, gripper_limits

DEFAULT_SPEED_PERCENT = 80
# Piper V2 ModeCtrl (0x151) and the interpolation share the same speed setting.
MAX_SPEED_PERCENT = 100
PERIOD = .02
TRACKING_LIMIT_MDEG = 15_000
HOLD_TOLERANCE_MDEG = 3_000
# Piper V2 JointCtrl limits, in J1–J6 order and thousandths of a degree.
JOINT_LIMITS = ((-150000, 150000), (0, 180000), (-170000, 0),
                (-100000, 100000), (-70000, 70000), (-120000, 120000))
SIDES = ('left', 'right')


class PoseTrackingError(RuntimeError):
    """Valid joint feedback warrants holding position without disabling the drives."""

    def __init__(self, current, reference, step, *, arrival_timeout=False):
        delta, side, i = max((abs(current[s][j] - reference[s][j]), s, j)
                             for s in SIDES for j in range(6))
        actual, target = current[side][i], reference[side][i]
        self.reason = 'arrival_timeout' if arrival_timeout else 'tracking_error'
        self.detail = dict(step=step, side=side, joint=i+1, measured_mdeg=actual,
                           target_mdeg=target, error_mdeg=delta)
        arm = '左臂' if side == 'left' else '右臂'
        reason = '未确认关节到位' if arrival_timeout else f'关节跟踪偏差超过 {TRACKING_LIMIT_MDEG/1000:g}°'
        super().__init__(f'{reason}，{arm} J{i+1} 偏差 {delta/1000:g}°')


def resolve(args):
    if not isinstance(args, dict) or args.keys() - {'name', 'speed_percent', 'follow_gripper'}:
        raise HttpError(400, '加载姿态仅接受 name、speed_percent 和 follow_gripper')
    follow = args.get('follow_gripper', False)
    if type(follow) is not bool:
        raise HttpError(400, 'follow_gripper 必须为布尔值')
    speed = args.get('speed_percent', DEFAULT_SPEED_PERCENT)
    if type(speed) is not int or not 1 <= speed <= MAX_SPEED_PERCENT:
        raise HttpError(400, f'speed_percent 必须是 1–{MAX_SPEED_PERCENT} 的整数')
    return {'name': arm_position.resolve_name(args.get('name')), 'speed_percent': speed, 'follow_gripper': follow}


def bounded(values, maximum):
    """Feedback may cross a mechanical endpoint by up to the arrival tolerance."""
    ranges = JOINT_LIMITS if maximum is None else (*JOINT_LIMITS, (0, maximum))
    if not isinstance(values, list) or len(values) != len(ranges) or any(type(v) is not int for v in values):
        raise ValueError('每臂必须有 6 个整数关节角，跟随夹爪时还需整数开度')
    result = []
    for i, (value, (low, high)) in enumerate(zip(values, ranges)):
        target = min(high, max(low, value))
        if abs(target - value) > 1000:
            raise ValueError(f'{"J" + str(i+1) if i < 6 else "夹爪"}超出行程范围')
        result.append(target)
    return result


def vector(feedback, follow_gripper):
    joints = feedback.get('joint_angles_mdeg')
    if not isinstance(joints, list):
        raise ValueError('缺少关节角度')
    return [*joints, feedback.get('gripper_opening_um')] if follow_gripper else joints


def _target(config, entry, name, follow_gripper):
    """Use the same robot identity, device and axis checks for listing and loading."""
    if (not isinstance(entry, dict) or type(entry.get('version')) is not int or entry['version'] != 1
            or entry.get('name') != name or entry.get('robot_id') != config['id']
            or entry.get('model') != config['model'] or not isinstance(entry.get('arms'), dict)):
        raise ValueError('版本、名称或机器人配置不匹配')
    devices = {a['id']: a['device'] for a in config['arms']}
    target = {}
    for side in SIDES:
        data = entry['arms'].get(side)
        if not isinstance(data, dict) or data.get('device') != devices[side]:
            raise ValueError(f'{side} 机械臂缺失或设备不匹配')
        target[side] = vector(data, follow_gripper)
        bounded(target[side], 100000 if follow_gripper else None)
    return target


def list_positions(config, directory, cancelled):
    """Read committed poses for one robot. Values reflect the original snapshot, not clamped commands."""
    positions = []
    skipped = 0
    try:
        files = os.scandir(directory)
    except FileNotFoundError:
        return {'state': 'succeeded', 'count': 0, 'positions': [], 'skipped': 0}
    with files:
        for file in files:
            if cancelled():
                raise InterruptedError('姿态列表读取已取消')
            if not file.name.endswith('.json'):
                continue
            try:
                if not file.is_file(follow_symlinks=False):
                    raise ValueError('无效的姿态文件')
                with open(file.path, encoding='utf-8') as stream:
                    entry = json.load(stream)
                if not isinstance(entry, dict) or not isinstance(entry.get('captured_at'), str):
                    raise ValueError('缺少录制时间')
                datetime.fromisoformat(entry['captured_at'])
                meta = arm_position.resolve({'name': entry.get('name'), 'comment': entry.get('comment')})
                if arm_position.position_path(directory, meta['name']).name != file.name:
                    raise ValueError('姿态名称与文件不匹配')
                target = _target(config, entry, meta['name'], True)
            except (OSError, ValueError, HttpError):
                skipped += 1
                continue
            arms = {side: {'joint_angles_deg': [value / 1000 for value in values[:6]],
                           'gripper_opening_mm': values[6] / 1000}
                    for side, values in target.items()}
            positions.append({**meta, 'captured_at': entry['captured_at'], 'arms': arms})
    positions.sort(key=lambda pose: pose['name'])
    result = {'state': 'succeeded', 'count': len(positions), 'positions': positions, 'skipped': skipped}
    if skipped:
        result['warning'] = f'跳过 {skipped} 条不可读、损坏或与当前配置不匹配的姿态，列表可能不完整'
    return result


def load(config, directory, name, follow_gripper=False):
    """Resolve the name once before motion admission. Ignore recorded currents and speeds."""
    try:
        entry = json.loads(arm_position.position_path(directory, name).read_text(encoding='utf-8'))
        return _target(config, entry, name, follow_gripper)
    except FileNotFoundError as exc:
        raise HttpError(404, f'未找到双臂姿态“{name}”') from exc
    except (OSError, ValueError) as exc:
        raise HttpError(400, f'无法加载姿态“{name}”：{exc}') from exc


def trajectory(start, goal, speed):
    """One quintic progress curve, with zero endpoint velocity and acceleration."""
    # Peak derivative is 1.875. Each percentage point allows 1 deg/s or 1 mm/s.
    distance = max(abs(b-a) for side in SIDES for a, b in zip(start[side], goal[side]))
    steps = math.ceil(max(1., 1.875 * distance / (1000 * speed)) / PERIOD)
    for i in range(steps+1):
        t = i / steps
        progress = t**3 * (10 + t * (-15 + 6*t))
        yield {side: [round(a + (b-a)*progress) for a, b in zip(start[side], goal[side])]
               for side in SIDES}


def measured(arms, stream, check, follow_gripper):
    """Require fresh feedback for the controlled axes on both buses."""
    snapshot = arm_position.read_snapshot(stream, check, .15)
    values = {}
    for side, arm in arms:
        status = arm.GetArmStatus()
        if not abs(time.time() - status.time_stamp) <= .25:
            raise RuntimeError(f'{side} 机械臂状态过期')
        data = snapshot['arms'][side]
        if status.arm_status.arm_status or status.arm_status.err_code or (follow_gripper and data['gripper_status'] & 0x3F):
            raise RuntimeError(f'{side} 机械臂或夹爪报告故障')
        values[side] = vector(data, follow_gripper)
    return values


def errors(values, reference):
    joints, grips = {}, {}
    for side in SIDES:
        delta = [abs(x-y) for x, y in zip(values[side], reference[side])]
        joints[side] = max(delta[:6])
        if len(delta) == 7:
            grips[side] = delta[6]
    return joints, grips


def hold_position(arms, devices, commanded):
    """Replace outstanding joint targets with fresh measurements, leaving grippers untouched."""
    with arm_position.feedback_stream(devices, include_gripper=False) as stream:
        current = measured(arms, stream, lambda: False, False)
        targets = {side: bounded(current[side], None) for side in commanded}
        failures = {}
        for side, arm in arms:
            if side in targets:
                try:
                    arm.JointCtrl(*targets[side])
                except Exception as exc:
                    failures[side] = str(exc)
        if failures:
            raise RuntimeError(f'关节保持指令发送失败。{failures}')
        for _ in range(5):
            time.sleep(PERIOD)
            sample = measured(arms, stream, lambda: False, False)
            if any(max(abs(a-b) for a, b in zip(sample[side], goal)) > HOLD_TOLERANCE_MDEG
                   for side, goal in targets.items()):
                raise RuntimeError(f'关节保持反馈偏差超过 {HOLD_TOLERANCE_MDEG / 1000:g}°')
        return targets


def restore(arms, devices, target, args, check, *, commanded=None):
    """Issue one common waypoint per tick. Never skip ahead after a delayed tick."""
    follow = args['follow_gripper']
    limits = gripper_limits(arms, check) if follow else {}
    goal = {side: bounded(target[side], limits.get(side)) for side in SIDES}
    speed = args['speed_percent']
    with arm_position.feedback_stream(devices, include_gripper=follow) as stream:
        measured(arms, stream, check, follow)
        enable_arms(arms, check)
        current = measured(arms, stream, check, follow)
        start = {side: bounded(current[side], limits.get(side)) for side in SIDES}
        for _, arm in arms:
            check()
            arm.ModeCtrl(0x01, 0x01, speed, 0x00)
        for step, waypoint in enumerate(trajectory(start, goal, speed), 1):
            check()
            tick = time.monotonic()
            for side, arm in arms:
                check()
                if commanded is not None:
                    commanded.add(side)
                arm.JointCtrl(*waypoint[side][:6])
                if follow:
                    check()
                    arm.GripperCtrl(waypoint[side][6], 1000, 0x01, 0)
            current = measured(arms, stream, check, follow)
            joints, _ = errors(current, waypoint)
            if max(joints.values()) > TRACKING_LIMIT_MDEG:
                raise PoseTrackingError(current, waypoint, step)
            time.sleep(max(0., PERIOD - (time.monotonic() - tick)))
        stable = 0
        deadline = time.monotonic() + 5
        while stable < 5:
            check()
            if time.monotonic() >= deadline:
                raise PoseTrackingError(current, target, step, arrival_timeout=True)
            time.sleep(PERIOD)
            current = measured(arms, stream, check, follow)
            tracking, _ = errors(current, goal)
            if max(tracking.values()) > TRACKING_LIMIT_MDEG:
                raise PoseTrackingError(current, goal, step)
            joints, grips = errors(current, target)
            stable = stable + 1 if max(joints.values()) <= 1000 else 0
        result = {'state': 'succeeded', 'name': args['name'], 'speed_percent': speed,
                  'controller_speed_percent': speed,
                  'follow_gripper': follow, 'arrival_confirmed': True, 'joint_error_mdeg': joints,
                  'limit_adjustments': {side: {'recorded': target[side], 'commanded': goal[side]}
                                        for side in SIDES if target[side] != goal[side]}}
        if follow:
            # Opening error is advisory. A held object can prevent full closure.
            result.update(gripper_error_um=grips, gripper_arrival_confirmed=max(grips.values()) <= 1000,
                          gripper_target_um={s: target[s][6] for s in SIDES},
                          gripper_measured_um={s: current[s][6] for s in SIDES})
            if not result['gripper_arrival_confirmed']:
                deviations = [f'{label}夹爪误差 {grips[s]/1000:g} mm'
                              for s, label in [('left', '左'), ('right', '右')] if grips[s] > 1000]
                result['warning'] = '双臂关节已到位，夹爪未到位。' + '，'.join(deviations)
        return result
