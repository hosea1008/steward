"""Hongming CH341 stack light. One writer owns the port and the timed buzzer."""
from __future__ import annotations

from concurrent.futures import Future
import fcntl
import os
import queue
import select
import termios
import threading
import time


# Each change first clears all outputs. The controller has no documented acknowledgement.
# The combined channels synchronize the lamp and buzzer in a single command.
_PRESETS = {
    'green': (2, 1, '绿灯常亮'),
    'green_flash': (2, 2, '绿灯闪烁'),
    'yellow': (1, 1, '黄灯常亮'),
    'yellow_flash': (1, 2, '黄灯闪烁'),
    'red': (3, 1, '红灯常亮'),
    'red_flash': (3, 2, '红灯闪烁'),
    'buzzer_on': (4, 1, '蜂鸣器连续鸣响'),
    'buzzer': (4, 2, '蜂鸣器间歇鸣响'),
    'green_buzzer': (6, 1, '绿灯常亮和连续蜂鸣'),
    'green_flash_buzzer': (6, 2, '绿灯闪烁和间歇蜂鸣'),
    'yellow_buzzer': (5, 1, '黄灯常亮和连续蜂鸣'),
    'yellow_flash_buzzer': (5, 2, '黄灯闪烁和间歇蜂鸣'),
    'red_buzzer': (7, 1, '红灯常亮和连续蜂鸣'),
    'red_flash_buzzer': (7, 2, '红灯闪烁和间歇蜂鸣'),
    'off': (0, 0, '全部关闭'),
}
_PRESETS['idle'] = _PRESETS['green']
_PRESETS['running'] = _PRESETS['yellow_flash']
_PRESETS['attention'] = (7, 2, '人工介入，红灯闪烁和间歇蜂鸣')
FRAMES = {mode: bytes((0xA0, address, op, 0xA0 + address + op))
          for mode, (address, op, _) in _PRESETS.items()}
TOOL_MODES = tuple(_PRESETS)
# Hongming channels 4–7 all drive the buzzer, including combined light commands.
_AUDIBLE = {name for name, (address, _, _) in _PRESETS.items() if 4 <= address <= 7}
GAP_S = .11
SIGNAL_S = 6
STEADY_S = 10


class AlarmLight:
    """One serial writer gates all audible output for the lifetime of this connection."""

    def __init__(self, config, emit):
        self.port = config['alarm_light']['port']
        self.lift = config['lift']['port']
        self.emit = emit
        self.status = ('unknown', '等待首次发送')
        self.buzzer_enabled = False
        self._queue = queue.Queue()
        self._fd = None
        self._next_write = 0.
        self._worker = threading.Thread(target=self._run, name='real-alarm-light', daemon=True)
        self._worker.start()
        self.automatic('idle')

    def automatic(self, event):
        """Track the operator turn and the exclusive motion independently of timed signals."""
        if event not in ('idle', 'task', 'motion_start', 'motion_end'):
            raise ValueError('未知的任务或动作状态')
        self._queue.put((event, None, None))

    def request(self, mode, cancelled):
        """Return the completion for this exact command, without claiming hardware confirmation."""
        result = Future()
        self._queue.put((mode, cancelled, result))
        return result

    def set_buzzer(self, enabled: bool) -> Future:
        """Serialize the console switch with all manual and automatic alarm requests."""
        result = Future()
        self._queue.put(('allow_sound' if enabled else 'mute_sound', None, result))
        return result

    def close(self):
        self._queue.put(('off', None, None))
        self._worker.join()

    def _connect(self):
        if os.path.realpath(self.port) == os.path.realpath(self.lift):
            raise OSError('报警灯与升降柱指向同一串口，拒绝发送')
        if self._fd is not None:
            if os.path.samestat(os.stat(self.port), os.fstat(self._fd)):
                return
            self._disconnect()
        self._fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        attrs = termios.tcgetattr(self._fd)
        attrs[0] = attrs[1] = attrs[3] = 0
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[4] = attrs[5] = termios.B9600
        termios.tcsetattr(self._fd, termios.TCSANOW, attrs)

    def _disconnect(self):
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)

    def _write(self, mode):
        time.sleep(max(0, self._next_write - time.monotonic()))
        if not select.select([], [self._fd], [], .3)[1]:
            raise OSError('报警灯串口写入超时')
        count = os.write(self._fd, FRAMES[mode])
        self._next_write = time.monotonic() + GAP_S
        if count != 4:
            raise OSError('报警灯串口帧写入不完整')

    def _show(self, mode, cancelled=None):
        # Keep the requested mode and timer in the tool result. Only change the wire output.
        output = 'red_flash' if mode in _AUDIBLE and not self.buzzer_enabled else mode
        try:
            self._connect()
            self._write('off')
            if mode != 'off':
                time.sleep(max(0, self._next_write - time.monotonic()))
                if cancelled and cancelled():
                    return dict(state='cancelled', mode=mode)
                self._write(output)
        except (OSError, termios.error) as exc:
            self._disconnect()
            message = f'报警灯发送失败，请检查串口和现场灯声状态：{exc}'
            self.status = ('unavailable', message)
            self.emit('ERROR', 'alarm_light', message)
            return dict(state='failed', mode=mode, error=message, physical_result='unknown')
        message = _PRESETS[output][2] + '指令已发送，设备无回执'
        self.status = ('available', message)
        self.emit('INFO', 'alarm_light', message)
        return dict(state='succeeded', mode=mode, physical_result='unconfirmed')

    def _run(self):
        task_active = moving = False
        base = 'idle'
        override = None
        deadline = None
        try:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    override = None
                    deadline = None
                    self._show(base)
                    continue
                try:
                    mode, cancelled, future = self._queue.get(timeout=remaining)
                except queue.Empty:
                    continue  # The buzzer deadline has elapsed.
                if mode == 'off' and future is None:
                    self._show('off')
                    return
                if mode in ('allow_sound', 'mute_sound'):
                    self.buzzer_enabled = mode == 'allow_sound'
                    result = dict(state='succeeded')
                    # Muting takes effect during an alarm. Enabling never replays a muted request.
                    if not self.buzzer_enabled and override in _AUDIBLE:
                        result = self._show('red_flash')
                    future.set_result(result)
                    continue
                if future is None:
                    if mode in ('motion_start', 'motion_end'):
                        moving = mode == 'motion_start'
                    else:
                        task_active = mode == 'task'
                        if moving:
                            continue  # A stop can end the chat before driver cleanup finishes.
                    base = 'yellow_flash' if moving else 'green_flash' if task_active else 'idle'
                    if deadline is None:
                        self._show(base)
                    continue
                if cancelled():
                    result = dict(state='cancelled', mode=mode)
                elif override == 'attention' and mode != 'off':
                    result = dict(state='failed', error='人工介入报警正在执行，不延长或提前覆盖本次报警')
                else:
                    result = self._show(mode, cancelled)
                    if result['state'] == 'succeeded':
                        # A quick final reply must not erase the operator's signal.
                        override = None if mode in ('idle', 'green') else mode
                        duration = STEADY_S if mode in ('red', 'yellow', 'off') else SIGNAL_S
                        deadline = time.monotonic() + duration if override else None
                        if override:
                            result['duration_s'] = duration
                    elif result['state'] == 'cancelled':
                        override = deadline = None
                        self._show(base)
                future.set_result(result)
        finally:
            self._disconnect()
