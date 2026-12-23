"""Private subprocess entrypoint. Own the shared arm lock and stop before releasing devices."""
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time

from .arm_zero import ZeroPreflightError, go_zero
from .arm_restore import PoseTrackingError, hold_position, restore
from .manipulation import execution_timeout, resolve


class OperatorStop(KeyboardInterrupt):
    """The operator ended the current operation without requesting an electronic stop."""


def interrupt_operation(tool, arms, devices, commanded, *, tracking_error=None):
    """Run with exclusive access before SDK disconnect. Never replay a gripper command."""
    stop = dict(requested=True, command_stream_stopped=True, electronic_estop_requested=False,
                physical_stop_confirmed=False)
    if tool == 'wam_operate':
        message = 'WAM 已停止下发动作，未发送电子急停'
    elif tool == 'control_gripper':
        message = '已停止下发夹爪指令，已发送的开合指令可能仍会执行'
    elif commanded:
        try:
            stop['hold_targets_mdeg'] = hold_position(arms, devices, commanded)
            message = '已按最新关节反馈下发保持指令，未改变夹爪目标'
        except Exception as exc:
            stop['error'] = str(exc)
            message = '无法确认关节保持，机械臂可能仍在运动，请立即检查现场'
    else:
        message = '已停止操作，本次尚未下发关节目标'
    result = dict(state='failed', error=message, physical_result='unknown', stop=stop,
                  finish_reason='operator_stop', execution_complete=False, task_success='unknown')
    if tracking_error is not None:
        result.update(error=f'{tracking_error}。{message}', finish_reason=tracking_error.reason,
                      tracking=tracking_error.detail)
    return result


def cleanup(resources, failed, *, preserve_enable=False):
    """Attempt both arms even if one fails; retain all cleanup errors, never imply physical rest."""
    errors, stops = [], []
    arms = []
    for resource, kind in resources:
        if kind == 'sdk':
            arms.append((resource, 'MotionCtrl_1', (0x01, 0, 0), 'DisconnectPort'))
        elif kind == 'piper':
            for robot in (resource.robot_l, resource.robot_r):
                if robot is not None:
                    arms.append((robot, 'electronic_emergency_stop', (), 'disconnect'))
    if failed and not preserve_enable:
        for arm, method, args, _ in arms:
            try:
                getattr(arm, method)(*args)
                stops.append({'write_acknowledged': True})
            except Exception as exc:
                stops.append({'write_acknowledged': False, 'error': str(exc)})
    for arm, _, _, method in arms:
        try:
            getattr(arm, method)()
        except Exception as exc:
            errors.append(str(exc))
    for resource, method in reversed(resources):
        if method in ('piper', 'sdk'):
            continue
        try:
            if method == 'protocol':
                resource.close(abort=failed)
            elif method == 'logger':
                resource.va_client = None
                report_path = Path(resource.save_dir) / 'report.json'
                report = json.loads(report_path.read_text()) if report_path.exists() else {}
                resource.finish(report.get('robot_commands_sent', 0), success=not failed,
                                error='execution failed' if failed else None)
            else:
                getattr(resource, method)()
        except Exception as exc:
            errors.append(str(exc))
    return {'requested': bool(stops), 'arms': stops, 'physical_stop_confirmed': False}, errors


def run(request):
    """The dedicated operator request alone permits reset. All commands share the Piper lock."""
    resources, result = [], None
    handlers = {}
    feedback = {}
    preflight_rejected = False
    arms, devices, commanded = [], {}, set()
    preserve_enable = False
    recovery = request['tool'] == 'enable_arms'
    directory = Path(request['directory'])
    stop_file = None if recovery else directory / 'operator-stop'
    args = {} if recovery else resolve(request['tool'], request['arguments'])
    deadline = time.monotonic() + execution_timeout(request['tool'], args)
    def interrupt_operator():
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise OperatorStop('操作员停止任务')
    def check():
        if stop_file is not None and stop_file.exists():
            interrupt_operator()
        if request.get('monitored') and os.getppid() != request['parent_pid']:
            raise InterruptedError('控制台已退出')
        if time.monotonic() >= deadline:
            raise TimeoutError('机械臂执行超时')
    def interrupt(signum, frame):
        if signum == signal.SIGINT and stop_file is not None and request.get('operator_interrupt'):
            interrupt_operator()
        raise InterruptedError('机械臂调用已取消')
    with open('/tmp/piper-real-robot.lock', 'a+') as lock:
        locked = False
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
            for sig in (signal.SIGTERM, signal.SIGINT):
                handlers[sig] = signal.signal(sig, interrupt)
            if recovery:
                from .arm_recovery import activate_system, recover, teleop_gate
                config = request['config']
                with teleop_gate():
                    if 'system_activate_url' in config:
                        check()
                        feedback['activation'] = activate_system(config['system_activate_url'])
                        (Path(request['directory']) / 'activated').touch()
                        deadline = time.monotonic() + execution_timeout(request['tool'], args)
                    result = recover(config['arms'], check, feedback)
                    if 'activation' in feedback:
                        result['activation'] = feedback['activation']
            elif request['tool'] == 'control_gripper':
                from .gripper import control
                result = control(request['config']['arms'], args, resources, check, feedback)
            elif request['tool'] in ('arms_zero', 'load_arms_position'):
                from piper_sdk import C_PiperInterface_V2
                devices = {a['id']: a['device'] for a in request['config']['arms']}
                for name in ('left', 'right'):
                    check()
                    arm = C_PiperInterface_V2(devices[name])
                    resources.append((arm, 'sdk'))
                    arms.append((name, arm))
                    arm.ConnectPort()
                if request['tool'] == 'load_arms_position':
                    result = restore(arms, devices, request['target'], args, check, commanded=commanded)
                else:
                    result = go_zero(arms, args['open_grippers'], check, feedback,
                                     speed_percent=args['speed_percent'], commanded=commanded)
            else:
                from .wam import adapter
                check()
                execute = adapter(request['config']['wam']).execute
                result = execute(request['config'], args, request['directory'], resources, check,
                                 monitored=request.get('monitored', False))
        except BaseException as exc:
            if locked:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
            result = {'state': 'failed', 'error': str(exc) or type(exc).__name__, 'physical_result': 'unknown'}
            tracking = exc if request['tool'] == 'load_arms_position' and isinstance(exc, PoseTrackingError) else None
            preserve_enable = isinstance(exc, OperatorStop) or tracking is not None
            if preserve_enable:
                result = interrupt_operation(request['tool'], arms, devices, commanded, tracking_error=tracking)
            if isinstance(exc, OperatorStop):
                try:
                    (directory / 'operator-stopped').touch()
                except OSError as error:
                    result['ack_error'] = str(error)
            preflight_rejected = isinstance(exc, ZeroPreflightError)
            if feedback:
                result['last_feedback'] = feedback
            report_path = Path(request['directory']) / 'report.json'
            if report_path.exists():
                try:
                    result['report'] = json.loads(report_path.read_text())
                except (OSError, ValueError) as report_error:
                    result['report_error'] = str(report_error)
        finally:
            if locked:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    signal.signal(sig, signal.SIG_IGN)
            # An arm already in emergency stop must not cause its healthy peer to lose support.
            failed = result is None or result['state'] != 'succeeded'
            stop, errors = cleanup(resources, failed and not preflight_rejected, preserve_enable=preserve_enable)
            if preserve_enable:
                stop = result['stop']
            if result is None:
                result = {'state': 'failed', 'physical_result': 'unknown'}
            if result['state'] != 'succeeded':
                result['stop'] = stop
            if errors:
                result = {'state': 'failed', 'physical_result': 'unknown', 'error': '设备清理失败',
                          'cleanup_errors': errors, 'operation_result': result, 'stop': stop}
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    return result


def main():
    request = json.loads(Path(sys.argv[1]).read_text())
    result = run(request)
    path = Path(request['directory']) / 'result.json'
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(result, ensure_ascii=False, default=str) + '\n')
    temp.replace(path)
    return 0 if result['state'] == 'succeeded' else 1


if __name__ == '__main__':
    raise SystemExit(main())
