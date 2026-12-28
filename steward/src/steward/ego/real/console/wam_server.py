"""Reuse the configured VeOmni server across console launches and operator sessions."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading
import time

SERVER_ERRORS = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired)


def _identity(pid):
    """Linux start ticks distinguish a previous launch from a recycled PID."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return None if fields[0] == 'Z' else fields[19]


def _listeners(port):
    """Do not connect to the inference socket. A WebSocket handshake resets the session."""
    result = subprocess.run(['lsof', '-nP', '-t', f'-iTCP:{port}', '-sTCP:LISTEN'],
                            capture_output=True, text=True, timeout=5)
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise RuntimeError('无法查询 WAM 端口：' + result.stderr.strip())
    return {int(pid) for pid in result.stdout.split()}


class WamServer:
    """Only an explicit operator command may terminate the selected server."""

    def __init__(self, wam):
        self.server = wam['server']
        self.port = self.server['port']
        self.client = Path(wam['client_script'])
        root = Path(wam['log_dir']).expanduser().resolve()
        self.log = root / f'server-{self.port}.log'
        self.owner = root / f'server-{self.port}.pid'
        self.lock = threading.RLock()
        self.process = self.pid = self.started = None
        self.ready = self.reused = False
        self.error = None
        self.offset = 0
        try:
            if not self._reuse():
                self._launch()
        except SERVER_ERRORS as exc:
            self.error = f'WAM 服务端启动失败：{exc}'

    def _reuse(self):
        listeners = _listeners(self.port)
        if self.owner.is_file():
            record = self.owner.read_text().split()
            if len(record) == 2 and record[0].isdigit():
                pid, stamp = int(record[0]), record[1]
                # CUDA may still be loading before the server has opened its socket.
                if (not listeners or pid in listeners) and _identity(pid) == stamp and self._owns_log(pid):
                    self.pid, self.started, self.reused = pid, stamp, True
                    self.refresh()
                    return True
        if not listeners:
            return False
        # A server started outside Steward has no local warmup log.
        candidates = [pid for pid in listeners if self._is_server(pid)]
        if len(candidates) != 1:
            raise RuntimeError(f'端口 {self.port} 已占用，无法唯一识别 WAM 服务端，保留现有进程')
        self.pid = candidates[0]
        self.started = _identity(self.pid)
        self.ready = self.reused = True
        return True

    def _owns_log(self, pid):
        return Path(f'/proc/{pid}/fd/1').resolve() == self.log

    def _is_server(self, pid):
        if pid == os.getpid():
            return False
        args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        return (self._owns_log(pid) or b'tasks.client_server.server.server' in args
                or os.fsencode(self.server['script']) in args)

    def _check_script(self):
        if not Path(self.server['script']).is_file() or not os.access(self.server['python'], os.X_OK):
            raise ValueError('请检查 wam.server.script 和 wam.server.python')

    def _launch(self):
        self._check_script()
        self.log.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, PYTHON_BIN=self.server['python'])
        for key in ('DEEPSEEK_API_KEY', 'STEWARD_NAV_PASSWORD'):
            env.pop(key, None)
        with self.log.open('wb') as output:
            self.process = subprocess.Popen(
                ['bash', self.server['script'], '--port', str(self.port)], env=env,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        self.pid = self.process.pid
        self.ready = self.reused = False
        self.offset = 0
        try:
            self.started = _identity(self.pid)
            pending = self.owner.with_suffix('.tmp')
            pending.write_text(f'{self.pid} {self.started}\n')
            pending.replace(self.owner)
        except OSError:
            self.process.kill()
            self.process.wait()
            raise

    def _alive(self):
        if self.process:
            return self.process.poll() is None
        return bool(self.started and _identity(self.pid) == self.started)

    def _stop(self):
        for sig, seconds in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
            if not self._alive():
                break
            try:
                if not self._is_server(self.pid) or _identity(self.pid) != self.started:
                    raise RuntimeError('WAM 服务进程已变化，请刷新后重试')
                os.kill(self.pid, sig)
            except ProcessLookupError:
                break  # The selected server exited between the identity check and the signal.
            deadline = time.monotonic() + seconds
            while self._alive() and time.monotonic() < deadline:
                time.sleep(.05)
        if self._alive():
            raise RuntimeError('WAM 服务端未退出')
        self.process = self.pid = self.started = None
        self.ready = self.reused = False

    def control(self, action):
        """Stop the pinned process only. A new listener must never become a kill target."""
        with self.lock:
            self.error = None
            try:
                if action not in ('stop', 'restart'):
                    raise ValueError('未知的 WAM 服务操作')
                if action == 'restart':
                    self._check_script()
                self._stop()
                if _listeners(self.port):
                    raise RuntimeError(f'端口 {self.port} 仍有其他监听进程，未接管')
                if action == 'restart':
                    self._launch()
            except SERVER_ERRORS as exc:
                self.error = f'WAM 服务操作失败：{exc}'
                raise RuntimeError(self.error) from exc
            return self.status()

    def refresh(self):
        """VeOmni binds before warmup and logs readiness after the last CUDA warmup step."""
        with self.lock:
            if self.ready or not self._alive():
                return
            try:
                with self.log.open('rb') as stream:
                    stream.seek(self.offset)
                    self.error = None
                    for line in stream:
                        if not line.endswith(b'\n'):
                            break
                        self.offset += len(line)
                        if b'Causal inference listening on ws://' in line and line.rstrip().endswith(f':{self.port}'.encode()):
                            self.ready = True
                            return
            except OSError as exc:
                self.error = f'无法确认 WAM 预热状态，请检查服务端日志：{exc}'

    def status(self):
        with self.lock:
            if self.error:
                return 'unavailable', self.error
            if self.pid is None:
                return 'stopped', 'WAM 服务端已停止，点击重启以启动'
            if not self._alive():
                code = f'（{self.process.returncode}）' if self.process else ''
                return 'unavailable', f'WAM 服务端已退出{code}，请检查 {self.log}'
            if not self.client.is_file():
                return 'unavailable', f'找不到 Piper 推理启动脚本：{self.client}'
            if not self.ready:
                return 'unknown', f'WAM 模型正在加载或预热，日志 {self.log}'
            mode = '已复用' if self.reused else '已就绪'
            return 'online', f'WAM 服务端{mode}，端口 {self.port}，PID {self.pid}'
