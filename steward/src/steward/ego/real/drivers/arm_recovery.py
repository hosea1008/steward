"""Operator-only Piper recovery. Never issue joint, mode, gripper or trajectory commands."""
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import time

from .arm_position import frame_stream, read_frames

# Piper V2 0x2A1 carries the arm state and error code. Each driver broadcasts
# its own flags in byte 5. A single SDK timestamp covers all six cached drivers.
DRIVERS = range(0x261, 0x267)
STATUS_IDS = (0x2A1, *DRIVERS)
ENABLED = 0x40


def status(stream, check, *, allow_estop=False):
    """Reject other faults on either side before attempting any recovery command."""
    frames, _, _ = read_frames(stream, check, .5)
    result = {}
    for side, data in frames.items():
        msg = data[0x2A1][1]
        code, error = msg[1], int.from_bytes(msg[6:8], 'big')
        flags = [data[cid][1][5] for cid in DRIVERS]
        if error or (code and not (allow_estop and code == 1)) or any(flag & ~ENABLED for flag in flags):
            raise RuntimeError(f'{side} 机械臂未恢复，请检查设备。状态 {code}，错误码 {error}，驱动状态 {flags}')
        result[side] = dict(arm_status=code, err_code=error, enabled=[flag == ENABLED for flag in flags])
    return result


def restore_enable(arms, stream, check, feedback):
    """Reset only stopped controllers, then verify all twelve drives through settling."""
    before = status(stream, check, allow_estop=True)
    feedback['before'] = before
    reset = [side for side in arms if before[side]['arm_status'] == 1]
    for side in reset:
        check()
        arms[side].MotionCtrl_1(0x02, 0, 0)
    if reset:
        # Reset can temporarily leave old enable bits visible before power drops.
        time.sleep(2.5)
    deadline = time.monotonic() + 3
    while True:
        current = status(stream, check)
        feedback['current'] = current
        pending = [side for side in arms if not all(current[side]['enabled'])]
        if not pending:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f'机械臂使能超时，请检查 {pending} 关节驱动')
        for side in pending:
            check()
            arms[side].EnableArm(7, 0x02)
        time.sleep(.1)
    for _ in range(12):
        time.sleep(.5)
        current = status(stream, check)
        feedback['current'] = current
        for side, data in current.items():
            if not all(data['enabled']):
                raise RuntimeError(f'{side} 机械臂使能状态未保持，请检查设备')
    return dict(state='succeeded', reset=reset, arms=current)


def recover(config, check, feedback):
    """Hold the local teleoperation gate in addition to the worker's Piper lock."""
    from piper_sdk import C_PiperInterface_V2

    devices = {arm['id']: arm['device'] for arm in config}
    gate = Path.home() / '.cache' / 'cobot_magic' / 'teleop-owner'
    gate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with gate.open('a+b') as owner, ExitStack() as stack:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('机械臂控制权正被占用，请先停止遥操作') from exc
        os.utime(owner.fileno(), None)
        arms = {}
        for side in ('left', 'right'):
            check()
            arm = C_PiperInterface_V2(devices[side])
            stack.callback(arm.DisconnectPort)
            arm.ConnectPort(piper_init=False)
            arms[side] = arm
        stream = stack.enter_context(frame_stream(devices, STATUS_IDS))
        # Recovery never starts movement. Sending an e-stop on failure could drop a healthy arm.
        return restore_enable(arms, stream, check, feedback)
