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
FRAMES = {
    'off': bytes.fromhex('A0 00 00 A0'),
    'idle': bytes.fromhex('A0 02 01 A3'),
    'running': bytes.fromhex('A0 01 02 A3'),
    'attention': bytes.fromhex('A0 07 02 A9'),
}
LABELS = {'idle': '绿灯常亮', 'running': '黄灯闪烁', 'attention': '红灯和蜂鸣器闪烁', 'off': '全部关闭'}
GAP_S = .11
ATTENTION_S = 10


class AlarmLight:
    """Serialize signals outside the motion lock. Only an explicit tool request can sound the buzzer."""

    def __init__(self, config, emit):
        self.port = config['alarm_light']['port']
        self.lift = config['lift']['port']
        self.emit = emit
        self.status = ('unknown', '等待首次发送')
        self._queue = queue.Queue()
        self._fd = None
        self._next_write = 0.
        self._worker = threading.Thread(target=self._run, name='real-alarm-light', daemon=True)
        self._worker.start()
        self.automatic('idle')

    def automatic(self, mode):
        """Queue the underlying task state without cancelling an active ten-second alert."""
        if mode not in ('idle', 'running'):
            raise ValueError('自动指示只支持空闲和运行')
        self._queue.put((mode, None, None))

    def request(self, mode, cancelled):
        """Return the completion for this exact command, without claiming hardware confirmation."""
        result = Future()
        self._queue.put((mode, cancelled, result))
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
        try:
            self._connect()
            self._write('off')
            if mode != 'off':
                time.sleep(max(0, self._next_write - time.monotonic()))
                if cancelled and cancelled():
                    return dict(state='cancelled', mode=mode)
                self._write(mode)
        except (OSError, termios.error) as exc:
            self._disconnect()
            message = f'报警灯发送失败，请检查串口和现场灯声状态：{exc}'
            self.status = ('unavailable', message)
            self.emit('ERROR', 'alarm_light', message)
            return dict(state='failed', mode=mode, error=message, physical_result='unknown')
        message = LABELS[mode] + '指令已发送，设备无回执'
        self.status = ('available', message)
        self.emit('INFO', 'alarm_light', message)
        return dict(state='succeeded', mode=mode, physical_result='unconfirmed')

    def _run(self):
        base = 'idle'
        deadline = None
        try:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    deadline = None
                    self._show(base)
                    continue
                try:
                    mode, cancelled, future = self._queue.get(timeout=remaining)
                except queue.Empty:
                    continue  # The buzzer deadline has elapsed.
                if mode == 'off':
                    self._show('off')
                    return
                if future is None:
                    base = mode
                    if deadline is None:
                        self._show(base)
                    continue
                if cancelled():
                    result = dict(state='cancelled', mode=mode)
                elif deadline is not None:
                    result = dict(state='failed', error='报警正在执行，不延长或提前覆盖本次报警')
                else:
                    result = self._show(mode, cancelled)
                    if mode == 'attention' and result['state'] == 'succeeded':
                        deadline = time.monotonic() + ATTENTION_S
                        result['duration_s'] = ATTENTION_S
                    elif result['state'] == 'cancelled':
                        self._show(base)
                future.set_result(result)
        finally:
            self._disconnect()
