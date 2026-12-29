"""Bounded, isolated arm workers. Deployment selects adapters; tools select task parameters."""
from __future__ import annotations

from contextlib import nullcontext
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from steward.net import HttpError
from . import arm_restore, arm_zero, gripper
from .arm_recovery import ACTIVATION_TIMEOUT_S

ZERO_DEFAULTS = dict(open_grippers=True, speed_percent=arm_zero.DEFAULT_SPEED_PERCENT)


def execution_timeout(tool, args):
    """Allow a full-range interpolation even at the minimum speed."""
    if tool == 'control_gripper':
        return 10
    if tool == 'enable_arms':
        return 18
    return 600 if tool in ('load_arms_position', 'wam_operate') else args['timeout_s']


def resolve(tool, args):
    """Validate model input before process/device creation; the client resolves WAM execution settings."""
    if tool == 'control_gripper':
        return gripper.resolve(args)
    if tool == 'load_arms_position':
        return arm_restore.resolve(args)
    if tool == 'wam_operate':
        if not isinstance(args, dict) or args.keys() != {'prompt', 'max_chunks'}:
            raise HttpError(400, 'WAM 只接受 prompt 和 max_chunks，其他参数由推理客户端配置')
        if not isinstance(args['prompt'], str) or not args['prompt'].strip() or len(args['prompt']) > 8000:
            raise HttpError(400, 'prompt 必须为非空字符串，最多 8000 字符')
        if type(args['max_chunks']) is not int or not 1 <= args['max_chunks'] <= 10000:
            raise HttpError(400, 'max_chunks 必须为 1–10000 的整数')
        return dict(args)
    fields = {'timeout_s'} | ZERO_DEFAULTS.keys()
    if not isinstance(args, dict) or args.keys() - fields:
        raise HttpError(400, '未知机械臂工具参数')
    def number(key, low, high, integer=False):
        v = values.get(key)
        if (type(v) not in ((int,) if integer else (int, float))
                or not math.isfinite(v) or not low <= v <= high):
            raise HttpError(400, f'{key} 必须在 {low}–{high} 之间' + ('且为整数' if integer else ''))
    values = {**ZERO_DEFAULTS, **args}
    number('timeout_s', .1, 600)
    number('speed_percent', 1, arm_zero.MAX_SPEED_PERCENT, integer=True)
    if type(values.get('open_grippers')) is not bool:
        raise HttpError(400, 'open_grippers 必须为布尔值；默认 true，会释放持物')
    return values


class ArmWorker:
    """Own one process and report unknown physical state if cancellation cannot finish cleanup."""

    def __init__(self, config, cancelled):
        self.config, self.cancelled = config, cancelled
        self.process = None
        self.result = None

    def execute(self, tool, args, *, target=None, finish=None, progress=None, operator_stop=None, zero_started=None):
        cfg = self.config['wam']
        root = Path(cfg['log_dir']).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix=tool + '-', dir=root))
        result_path = directory / 'result.json'
        request = {'tool': tool, 'arguments': args, 'config': self.config, 'directory': str(directory)}
        if zero_started is not None:
            request['notify_zero'] = True
        if tool == 'load_arms_position':
            request['target'] = target
        if finish is not None:
            request['monitored'] = True
        if tool == 'wam_operate':
            request['parent_pid'] = os.getpid()
        if operator_stop is not None:
            request['operator_interrupt'] = True
        request_path = directory / 'request.json'
        request_path.write_text(json.dumps(request), encoding='utf-8')
        env = dict(os.environ)
        # Explicit source root permits a separate ROS/Piper interpreter without installing ../agent.
        src = str(Path(__file__).resolve().parents[4])
        env['PYTHONPATH'] = os.pathsep.join([src, *cfg.get('python_paths', []), env.get('PYTHONPATH', '')])
        env.update(cfg.get('environment', {}))
        reason = None
        channel = (directory / 'events.jsonl').open('w+') if finish is not None else nullcontext()
        with channel as events, (directory / 'worker.log').open('w') as log:
            sent = False
            if self.cancelled():
                raise InterruptedError('机械臂调用已取消，未启动设备连接')
            self.process = subprocess.Popen([cfg['python'], '-m', 'steward.ego.real.drivers.arm_worker',
                                             str(request_path)], stdout=log, stderr=subprocess.STDOUT,
                                            env=env, start_new_session=True)
            activating = tool == 'enable_arms' and 'system_activate_url' in self.config
            timeout = execution_timeout(tool, args)
            deadline = time.monotonic() + (ACTIVATION_TIMEOUT_S + 5 if activating else timeout)
            while self.process.poll() is None:
                # Keep the original hard deadline on SDK calls even if ROS starts quickly.
                if activating and (directory / 'activated').exists():
                    activating = False
                    deadline = time.monotonic() + timeout
                cancelled = self.cancelled()
                if operator_stop is not None and operator_stop.is_set():
                    self._stop_execution(directory)
                    break
                if cancelled or time.monotonic() >= deadline:
                    reason = '系统激活超时，就绪状态未知' if activating else '机械臂执行超时'
                    if cancelled:
                        reason = '调用已取消'
                    self._terminate()
                    break
                if zero_started is not None and (directory / 'zero-started').exists():
                    zero_started.set()
                    zero_started = None
                if finish is not None:
                    if finish.is_set() and not sent:
                        (directory / 'finish').touch()
                        sent = True
                    while not self.cancelled():
                        pos = events.tell()
                        line = events.readline()
                        if not line.endswith('\n'):
                            events.seek(pos)
                            break
                        progress(json.loads(line))
                if operator_stop is None:
                    time.sleep(.05)
                else:
                    operator_stop.wait(.05)
        try:
            result = json.loads(result_path.read_text())
            if not isinstance(result, dict) or result.get('state') not in ('failed', 'succeeded'):
                raise ValueError('无效的 worker 结果')
        except (OSError, ValueError) as exc:
            result = {'state': 'failed', 'physical_result': 'unknown', 'error': str(exc),
                      'stop': {'physical_stop_confirmed': False}}
        if reason or self.process.returncode != 0:
            result = {**result, 'state': 'failed', 'error': reason or result.get('error', '机械臂进程异常退出'),
                      'physical_result': 'unknown'}
        result['log_dir'] = str(directory)
        self.result = result
        return result

    def _stop_execution(self, directory):
        """Request the current tool's stop handler, interrupting blocked SDK waits."""
        try:
            (directory / 'operator-stop').touch()
        except OSError:
            # A full log volume must not suppress the independent interrupt.
            self.process.send_signal(signal.SIGINT)
        else:
            # Allow an in-flight two-arm write to finish before interrupting a blocked SDK.
            try:
                self.process.wait(timeout=.08)
                return
            except subprocess.TimeoutExpired:
                if not (directory / 'operator-stopped').exists():
                    self.process.send_signal(signal.SIGINT)
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)

    def _terminate(self):
        if self.process is None or self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)

    def stop(self):
        """Interrupt the worker; exit alone is never evidence of physical rest."""
        self._terminate()
        return (self.result or {}).get('stop', {'requested': True, 'physical_stop_confirmed': False})

    def close(self):
        self._terminate()
