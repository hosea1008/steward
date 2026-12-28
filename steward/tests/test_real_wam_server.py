"""Use an isolated loopback server, without inference or robot connections."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs, validate
from steward.ego.real.console.server import make_server
from steward.ego.real.console.service import Console
from steward.ego.real.console.wam_server import WamServer, _identity
from steward.ego.real.motion import Motion
from steward.net import HttpError, call


SERVER = """
import os, socket, sys, time
from pathlib import Path
root = Path(__file__).parent
assert os.environ["PYTHON_BIN"] == sys.executable
assert 'DEEPSEEK_API_KEY' not in os.environ
assert sys.argv[1] == '--port' and len(sys.argv) == 3
port = int(sys.argv[2])
while (root / 'loading').exists():
    time.sleep(.02)
s = socket.socket()
s.bind(('127.0.0.1', port))
s.listen()
(root / 'pid').write_text(str(os.getpid()))
while not (root / 'warm').exists():
    time.sleep(.02)
print(f'Causal inference listening on ws://127.0.0.1:{port}', flush=True)
time.sleep(45)
"""


def wait_for(predicate):
    deadline = time.monotonic() + 8
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.05)


@pytest.fixture
def profile(tmp_path):
    config = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    wam = config['wam']
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    script = tmp_path / 'server.sh'
    script.write_text('exec "$PYTHON_BIN" "$(dirname "$0")/fake.py" "$@"\n')
    (tmp_path/'fake.py').write_text(SERVER)
    wam.update(log_dir=str(tmp_path), client_script=str(tmp_path/'client.sh'),
               server=dict(script=str(script), python=sys.executable, port=port))
    (tmp_path/'client.sh').touch()
    return validate(config)


@pytest.mark.parametrize('key,value', [('port', True), ('port', 65536), ('script', 'relative'), ('python', '')])
def test_invalid_server_config_rejected_before_launch(profile, key, value):
    profile['wam']['server'][key] = value
    with pytest.raises(ValueError, match='wam.server'):
        validate(profile)


def test_preheat_and_exit_reject_both_wam_calls_before_reserving_motion(profile, tmp_path, monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'test-only')
    server = WamServer(profile['wam'])
    motion = Motion(profile, lambda *_: None, arm_factory=lambda *_: pytest.fail('unexpected arm worker'))
    try:
        motion.wam_server_status = server.status
        motion.begin()
        wait_for((tmp_path/'pid').exists)
        server.refresh()
        assert server.status()[0] == 'unknown'
        args = dict(prompt='fixture', max_chunks=1)
        with pytest.raises(HttpError, match='预热'):
            motion.monitor('wam_start', args)
        assert motion.done.is_set() and not motion.task.operation and not motion.fault
        (tmp_path/'warm').touch()
        wait_for(lambda: (server.refresh() or server.status()[0]) == 'online')
        server.process.terminate()
        server.process.wait(timeout=3)
        with pytest.raises(HttpError, match='已退出'):
            motion.execute('wam_operate', args)
        assert motion.done.is_set() and not motion.fault
    finally:
        motion.close()
        if server.process and server.process.poll() is None:
            server.process.kill()
            server.process.wait(timeout=3)


def test_launch_reuses_a_model_still_loading_before_bind(profile, tmp_path):
    (tmp_path/'loading').touch()
    first = WamServer(profile['wam'])
    servers = [first]
    try:
        assert first.process.poll() is None
        second = WamServer(profile['wam'])
        servers.append(second)
        assert second.process is None and second.pid == first.process.pid
        assert second.status()[0] == "unknown"
        (tmp_path/'loading').unlink()
        wait_for((tmp_path/'pid').exists)
        assert int((tmp_path/'pid').read_text()) == second.pid
        (tmp_path/'warm').touch()
        wait_for(lambda: (second.refresh() or second.status()[0]) == 'online')
    finally:
        for server in servers:
            if server.process:
                server.process.kill()
                server.process.wait(timeout=3)


def test_console_cli_keeps_server_and_reuses_listener_on_next_start(profile, tmp_path, request):
    profiles = tmp_path/'configs'
    profiles.mkdir()
    (profiles/'test.json').write_text(json.dumps(profile))
    (tmp_path/'warm').touch()
    pid_file = tmp_path/'pid'

    def stop_fixture(pid, identity):
        if identity and _identity(pid) == identity:
            os.kill(pid, signal.SIGTERM)
            wait_for(lambda: not _identity(pid))

    previous = None
    for _ in range(2):
        (tmp_path/'console.log').unlink(missing_ok=True)
        with (tmp_path/'console.log').open('a') as log:
            console = subprocess.Popen(
                [sys.executable, '-m', 'steward.ego.real.console', '--config-dir', str(profiles),
                 '--env-file', str(tmp_path/'empty.env'), '--host', '127.0.0.1', '--port', '0'],
                env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src')),
                stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_for(lambda: pid_file.exists() and pid_file.read_text().isdigit())
            current = int(pid_file.read_text())
            if previous is None:
                request.addfinalizer(lambda pid=current, stamp=_identity(current): stop_fixture(pid, stamp))
            else:
                assert current == previous
            assert os.getsid(current) == current
            wait_for(lambda: f'PID {current}' in (tmp_path/'console.log').read_text())
        finally:
            console.terminate()
            console.wait(timeout=5)
        assert console.returncode == 0
        os.kill(current, 0)
        previous = current
        # A matching service can also be discovered by its listener without a PID file.
        (tmp_path/f"server-{profile['wam']['server']['port']}.pid").unlink(missing_ok=True)


def test_buttons_stop_and_restart_reused_server_and_reject_stale_or_busy_calls(profile, tmp_path):
    (tmp_path/'warm').touch()
    original = WamServer(profile['wam'])
    wait_for((tmp_path/'pid').exists)
    server = WamServer(profile['wam'])
    console = Console({profile['id']: profile})
    console.wam_servers[server.port] = server
    console.phase, console.config, console.wam_nonce = 'connected', profile, 'test'
    console.devices = [dict(id='wam', name='WAM', status='online', detail='')]
    agent = SimpleNamespace(busy=False, close=lambda: None)
    agent.state = lambda: dict(busy=agent.busy)
    console.agent = agent
    http = make_server(console, 0, '127.0.0.1').start()

    def request(action):
        state = call('GET', http.url+'/api/state')
        return dict(generation=state['generation'], nonce=state['wam_nonce'], action=action)

    def send(body):
        return call('POST', http.url+'/api/wam/server', body)

    try:
        first = request('stop')
        for invalid in (dict(first, action='kill'), dict(first, generation=1), dict(first, port=8003)):
            with pytest.raises(HttpError):
                send(invalid)
        agent.busy = True
        with pytest.raises(HttpError):
            send(first)
        agent.busy = False
        assert original.process.poll() is None
        assert send(first)['status'] == 'stopped'
        assert original.process.wait(timeout=3) == -signal.SIGTERM
        with pytest.raises(HttpError):
            send(first)
        server.refresh()
        assert server.status()[0] == 'stopped'
        assert send(request('restart'))['status'] == 'unknown'
        wait_for(lambda: (server.refresh() or server.status()[0]) == 'online')
        running = server.process
        assert send(request('restart'))['status'] == 'unknown'
        assert running.poll() == -signal.SIGTERM and server.pid != running.pid
        wait_for(lambda: (server.refresh() or server.status()[0]) == 'online')
    finally:
        http.stop()
        console.close()
        for proc in (original.process, server.process):
            if proc:
                proc.kill()
                proc.wait(timeout=3)


def test_unrelated_listener_is_never_killed(profile):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', profile['wam']['server']['port']))
        listener.listen()
        server = WamServer(profile['wam'])
        assert server.status()[0] == 'unavailable'
        with pytest.raises(RuntimeError, match='监听进程'):
            server.control('restart')
        assert listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
