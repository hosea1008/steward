"""Operator-only Piper recovery. Never issue joint, mode, gripper or trajectory commands."""
from contextlib import ExitStack, contextmanager
import fcntl
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

from .arm_position import frame_stream, read_frames

# Piper V2 0x2A1 carries the arm state and error code. Each driver broadcasts
# its own flags in byte 5. A single SDK timestamp covers all six cached drivers.
DRIVERS = range(0x261, 0x267)
STATUS_IDS = (0x2A1, *DRIVERS)
ENABLED = 0x40
# Cobot Magic can wait 30 s for ROS, 90 s for CAN and 20 s for device feedback.
ACTIVATION_TIMEOUT_S = 165


def activate_system(url):
    """Use the Cobot Magic operator action once, directly, without following redirects."""
    parsed = urlsplit(url)
    connection = HTTPSConnection if parsed.scheme == 'https' else HTTPConnection
    client = connection(parsed.hostname, parsed.port, timeout=ACTIVATION_TIMEOUT_S)
    try:
        path = parsed.path or '/'
        client.request('POST', path + ('?' + parsed.query if parsed.query else ''), body=b'')
        response = client.getresponse()
        raw = response.read(65537)
    except InterruptedError:
        raise
    except TimeoutError as exc:
        raise RuntimeError('系统激活超时，Cobot Magic 可能仍在处理，请检查系统状态') from exc
    except (OSError, HTTPException) as exc:
        raise RuntimeError(f'系统激活结果未知，请检查 Cobot Magic 服务。{exc}') from exc
    finally:
        client.close()
    if len(raw) > 65536:
        raise RuntimeError('系统激活响应过大，无法确认就绪')
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f'系统激活响应无效（HTTP {response.status}）') from exc
    if not isinstance(data, dict):
        raise RuntimeError('系统激活响应缺少就绪状态')
    steps = data.get('steps', [])
    if (response.status != 200 or data.get('ok') is not True or not isinstance(steps, list)
            or any(not isinstance(step, dict) or step.get('ok') is not True for step in steps)):
        reason = data.get('error')
        # The upstream CAN script can include its full command in a subprocess error.
        if not isinstance(reason, str) or not reason:
            reason = '未确认相机及主从臂就绪'
        elif reason.startswith('CAN 激活失败:'):
            reason = 'CAN 激活失败，请检查 Cobot Magic 服务日志'
        raise RuntimeError(f'系统激活失败（HTTP {response.status}）{reason}')
    return dict(ok=True, message=data.get('message'), steps=steps)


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


@contextmanager
def teleop_gate():
    """Block teleoperation across both system activation and drive recovery."""
    gate = Path.home() / '.cache' / 'cobot_magic' / 'teleop-owner'
    gate.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with gate.open('a+b') as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('机械臂控制权正被占用，请先停止遥操作') from exc
        os.utime(owner.fileno(), None)
        yield


def recover(config, check, feedback):
    """Open SDK ports only after the configured activation step has succeeded."""
    from piper_sdk import C_PiperInterface_V2

    devices = {arm['id']: arm['device'] for arm in config}
    with ExitStack() as stack:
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
