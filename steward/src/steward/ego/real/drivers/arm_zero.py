"""Dual Piper joint zero with fresh feedback; optional full gripper opening is explicit.

Ported from the locally validated robot_agent/arm_zero.py algorithm. No agent imports.
The caller owns CAN handles, stop on failure, and exclusive robot access.
"""
import time

DEFAULT_SPEED_PERCENT = 50
MAX_SPEED_PERCENT = 100
ZERO_GRIPPER_TOLERANCE_UM = 10_000


class ZeroPreflightError(RuntimeError):
    """Reject an existing device fault before issuing any enable or motion command."""


def check_status(arms, check, *, preflight=False):
    deadline = time.monotonic() + 2
    for name, arm in arms:
        while True:
            check()
            status = arm.GetArmStatus()
            if abs(time.time() - status.time_stamp) <= .5:
                break
            if not preflight:
                raise RuntimeError(f'{name} 机械臂状态过期')
            if time.monotonic() >= deadline:
                raise ZeroPreflightError(f'{name} 未收到机械臂状态')
            time.sleep(.02)
        code = int(status.arm_status.arm_status)
        error = int(status.arm_status.err_code)
        if code or error:
            reason = '处于电子急停，清除软件锁不能解除硬件急停' if code == 1 else '报告故障'
            exc = ZeroPreflightError if preflight else RuntimeError
            raise exc(f'{name} 机械臂{reason} (arm_status={code}, err_code={error})')


def fresh(feedback):
    return feedback.Hz > 0 and abs(time.time() - feedback.time_stamp) <= .5


def joint_sample(arm):
    feedback = arm.GetArmJointMsgs()
    if not fresh(feedback):
        return None
    return feedback.time_stamp, [getattr(feedback.joint_state, f'joint_{i}') for i in range(1, 7)]


def gripper_limits(arms, check):
    """Query each connected gripper's configured travel in micrometers."""
    targets = {}
    requested_at, deadline = time.time(), time.monotonic() + 2
    while len(targets) != len(arms):
        check()
        if time.monotonic() >= deadline:
            raise RuntimeError('夹爪最大行程参数缺失或无效')
        for _, arm in arms:
            arm.ArmParamEnquiryAndConfig(param_enquiry=0x04)
        time.sleep(.1)
        for name, arm in arms:
            f = arm.GetGripperTeachingPendantParamFeedback()
            maximum = f.arm_gripper_teaching_param_feedback.max_range_config
            if f.time_stamp >= requested_at and maximum in (70, 100):
                targets[name] = maximum * 1000
    return targets


def enable_arms(arms, check):
    for name, arm in arms:
        deadline = time.monotonic() + 3
        while True:
            check()
            if arm.EnablePiper():
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(name + '使能超时')
            time.sleep(.02)


def go_zero(arms, open_grippers, check, feedback=None, *, speed_percent=DEFAULT_SPEED_PERCENT, commanded=None, on_start=None):
    """Notify once after both first joint writes. Only five fresh arrival samples confirm completion."""
    if type(speed_percent) is not int or not 1 <= speed_percent <= MAX_SPEED_PERCENT:
        raise ValueError(f'speed_percent 必须是 1–{MAX_SPEED_PERCENT} 的整数')
    check_status(arms, check, preflight=True)
    targets = gripper_limits(arms, check) if open_grippers else {}
    enable_arms(arms, check)
    deadline = time.monotonic() + 2
    while any(joint_sample(arm) is None for _, arm in arms):
        check()
        if time.monotonic() >= deadline:
            raise RuntimeError('双臂反馈缺失或过期，取消归零')
        time.sleep(.02)
    for name, arm in arms:
        check()
        arm.ModeCtrl(0x01, 0x01, speed_percent, 0x00)
        if open_grippers:
            check()
            arm.GripperCtrl(targets[name], 1000, 0x01, 0)
    stable = 0
    started = time.time()
    stamps = {name: started for name, _ in arms}
    while stable < 5:
        check()
        check_status(arms, check)
        for name, arm in arms:
            check()
            if commanded is not None:
                commanded.add(name)
            arm.JointCtrl(0, 0, 0, 0, 0, 0)
        if on_start is not None:
            on_start()
            on_start = None
        time.sleep(.05)
        samples = {name: joint_sample(arm) for name, arm in arms}
        if any(sample is None for sample in samples.values()):
            raise RuntimeError('归零过程中关节反馈缺失或过期')
        angles = {name: sample[1] for name, sample in samples.items()}
        errors = {name: max(map(abs, joints)) for name, joints in angles.items()}
        measured = {}
        if open_grippers:
            for name, arm in arms:
                grip = arm.GetArmGripperMsgs()
                if fresh(grip) and grip.time_stamp > started:
                    measured[name] = grip.gripper_state.grippers_angle
        grips = {name: abs(value - targets[name]) for name, value in measured.items()}
        if max(errors.values()) > 1000:
            stable = 0
        elif all(sample[0] > stamps[name] for name, sample in samples.items()):
            stable += 1
        stamps = {name: sample[0] for name, sample in samples.items()}
        if feedback is not None:
            feedback.update(joint_angles_mdeg=angles, joint_error_mdeg=errors,
                            joint_sample_times=stamps, stable_samples=stable,
                            gripper_targets_um=targets, gripper_measured_um=measured, gripper_error_um=grips)
    check_status(arms, check)
    result = {'state': 'succeeded', 'speed_percent': speed_percent,
              'joint_error_mdeg': errors, 'gripper_error_um': grips,
              'open_grippers': open_grippers, 'gripper_targets_um': targets, 'arrival_confirmed': True}
    if open_grippers:
        if measured.keys() != targets.keys():
            raise RuntimeError('归零时夹爪反馈缺失或过期')
        # A valid opening measurement outside tolerance is advisory, never a stop condition.
        deviations = [f'{label}夹爪误差 {grips[side]/1000:g} mm'
                      for side, label in [('left', '左'), ('right', '右')]
                      if grips[side] > ZERO_GRIPPER_TOLERANCE_UM]
        result.update(gripper_measured_um=measured, gripper_arrival_confirmed=not deviations)
        if deviations:
            result['warning'] = '双臂关节已到位，夹爪未到位。' + '，'.join(deviations)
    return result
