"""Manual dual-arm recovery with synthetic CAN frames and a fake Piper SDK."""
from contextlib import nullcontext
import fcntl
from types import SimpleNamespace
import sys
import threading

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.server import make_server
from steward.ego.real.console.service import Console
from steward.ego.real.drivers import arm_recovery as recovery, arm_worker
from steward.ego.real.motion import Motion, validate_arguments
from steward.net import Binary, HttpError, JsonServer, call


def config():
    return load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']


@pytest.mark.parametrize('case', ['both', 'right', 'ready', 'disabled', 'other_fault', 'driver_error',
                                  'missing', 'lost_enable', 'timeout', 'latched'])
def test_worker_recovers_only_estopped_arms_and_requires_all_drives(monkeypatch, tmp_path, case):
    clock = SimpleNamespace(now=100.)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda dt: setattr(clock, 'now', clock.now+dt)
    for module in (recovery, arm_worker):
        monkeypatch.setattr(module, 'time', clock)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(arm_worker, 'open', lambda *a: (tmp_path/'lock').open('a+'), raising=False)
    monkeypatch.setattr(recovery, 'frame_stream', lambda devices, ids: nullcontext(devices))
    devices = {}
    cfg = config()
    activations = []
    def activate(url):
        assert not devices
        activations.append(url)
        clock.sleep(70)
        return {'ok': True, 'message': 'ready'}
    monkeypatch.setattr(recovery, 'activate_system', activate)
    if case not in ('ready', 'disabled'):
        cfg['system_activate_url'] = 'http://fixture.invalid/api/system/activate'
    class Arm:
        def __init__(self, device):
            self.side = device.removeprefix('can_')
            devices[self.side] = self
            self.code = int(case == 'both' or (self.side == 'right' and case not in ('ready','disabled')))
            self.enabled = case != 'disabled'
            self.calls = []
        def ConnectPort(self, *, piper_init): assert piper_init is False
        def DisconnectPort(self): self.calls.append('close')
        def MotionCtrl_1(self, *args):
            assert args == (2,0,0)
            self.calls.append('reset')
            if case != 'latched': self.code = 0
            self.enabled = False
        def EnableArm(self, *args):
            assert args == (7,2)
            assert case == 'disabled' or clock.now >= 172.5
            self.calls.append('enable')
            if case != 'timeout': self.enabled = True
    def read(stream, check, timeout):
        check()
        if case == 'missing': raise TimeoutError('missing')
        frames = {}
        for side, arm in devices.items():
            assert stream[side] == 'can_'+side
            error = int(case == 'other_fault' and side == 'right')
            data = {0x2A1: (0, bytes([0,arm.code,1,0,0,0,0,error]))}
            for cid in recovery.DRIVERS:
                flag = 64 if arm.enabled else 0
                if side == 'left' and cid == 0x266:
                    if case == 'lost_enable' and clock.now > 177: flag = 0
                    if case == 'driver_error': flag |= 4
                data[cid] = (0, bytes([0,0,0,0,0,flag,0,0]))
            frames[side] = data
        return frames, 0, 0
    monkeypatch.setattr(recovery, 'read_frames', read)
    monkeypatch.setitem(sys.modules, 'piper_sdk', SimpleNamespace(C_PiperInterface_V2=Arm))
    result = arm_worker.run(dict(tool='enable_arms', arguments={}, config=cfg, directory=str(tmp_path)))
    assert activations == ([] if case in ('ready', 'disabled') else [cfg['system_activate_url']])
    assert (tmp_path/'activated').exists() == bool(activations)
    assert set(devices) == {'left','right'}
    if case in ('both','right','ready','disabled'):
        assert result['state'] == 'succeeded'
        if activations:
            assert result['activation']['message'] == 'ready'
        for side, arm in devices.items():
            assert result['arms'][side]['enabled'] == [True]*6
            if case == 'both' or (case == 'right' and side == 'right'):
                assert arm.calls == ['reset','enable','close']
            elif case == 'disabled':
                assert arm.calls == ['enable','close']
            else:
                assert arm.calls == ['close']
    else:
        assert result['state'] == 'failed' and not result['stop']['requested']
        assert all(arm.calls[-1] == 'close' for arm in devices.values())
        if case in ('other_fault','driver_error','missing'):
            assert all(arm.calls == ['close'] for arm in devices.values())


@pytest.mark.parametrize('case', ['ready', 'failed', 'unavailable', 'invalid', 'partial', 'locked', 'timeout'])
def test_activation_is_exclusive_and_gates_sdk_recovery(monkeypatch, tmp_path, case):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(arm_worker, 'open', lambda *a: (tmp_path/'lock').open('a+'), raising=False)
    calls = []
    def activate(query, body):
        calls.append('activate')
        if case == 'unavailable':
            raise HttpError(503, '右主臂应答缺失')
        if case == 'failed':
            return {'ok': False, 'error': 'CAN 激活失败: private command'}
        if case == 'invalid':
            return Binary(b'not-json', 'text/plain')
        return {'ok': True, 'steps': [{'step': 'arms', 'ok': case != 'partial'}]}
    def recover(arms, check, feedback):
        calls.append('recover')
        check()
        return {'state': 'succeeded'}
    monkeypatch.setattr(recovery, 'recover', recover)
    server = JsonServer({('POST','/api/system/activate'): activate}).start()
    try:
        cfg = config()
        cfg['system_activate_url'] = server.url + '/api/system/activate'
        if case == 'timeout':
            def timeout(self, *args, **kwargs):
                raise TimeoutError()
            monkeypatch.setattr(recovery.HTTPConnection, 'request', timeout)
        owner = tmp_path/'.cache/cobot_magic/teleop-owner'
        owner.parent.mkdir(parents=True)
        with owner.open('a+b') as lock:
            if case == 'locked':
                fcntl.flock(lock, fcntl.LOCK_EX)
            result = arm_worker.run(dict(tool='enable_arms', arguments={}, config=cfg, directory=str(tmp_path)))
        if case == 'ready':
            assert calls == ['activate', 'recover']
            assert result['state'] == 'succeeded' and result['activation']['ok']
        else:
            assert result['state'] == 'failed' and not result['stop']['requested']
            assert calls == ([] if case in ('locked', 'timeout') else ['activate'])
            if case == 'unavailable':
                assert '右主臂应答缺失' in result['error']
            if case == 'failed':
                assert 'CAN 激活失败' in result['error'] and 'private command' not in result['error']
            if case == 'timeout':
                assert '激活超时' in result['error']
    finally:
        server.stop()


def test_console_single_use_recovery_preserves_unrelated_faults_and_rejects_busy_turns():
    cfg = config()
    started, release = threading.Event(), threading.Event()
    calls = []
    class Worker:
        def __init__(self, config, cancelled): pass
        def execute(self, tool, args):
            calls.append((tool, args))
            started.set()
            assert release.wait(5)
            return {'state': 'succeeded'} if len(calls) < 3 else {'state': 'failed', 'error': 'timeout'}
        def close(self): pass
    c = Console({cfg['id']: cfg})
    m = Motion(cfg, c.emit, arm_factory=Worker)
    agent = SimpleNamespace(busy=False, motion=m, close=m.close)
    agent.state = lambda: dict(busy=agent.busy, motion=m.state())
    c.agent, c.phase, c.enable_nonce = agent, 'connected', 'fixture'
    http = make_server(c, 0, '127.0.0.1').start()
    def request():
        state = call('GET', http.url+'/api/state')
        return dict(generation=state['generation'], nonce=state['enable_nonce'], fault_id=m.fault_id)
    def send(body): return call('POST', http.url+'/api/arms/enable', body)
    try:
        with pytest.raises(HttpError):
            validate_arguments('enable_arms', {})
        with m.lock:
            m._latch_fault({'error': 'estop'}, 'arms_zero')
        first = request()
        for body in ({}, dict(first, generation=7), dict(first, nonce='expired'), dict(first, fault_id='old')):
            with pytest.raises(HttpError): send(body)
        agent.busy = True
        with pytest.raises(HttpError): send(request())
        agent.busy = False
        m.enabled = False
        with pytest.raises(HttpError): send(request())
        m.enabled = True
        assert not calls
        first = request()
        out = []
        thread = threading.Thread(target=lambda: out.append(send(first)))
        thread.start()
        assert started.wait(3)
        assert c.state()['enabling_arms']
        with pytest.raises(HttpError): send(first)
        with pytest.raises(HttpError): c.chat('归零')
        release.set()
        thread.join(5)
        assert out[0]['cleared_fault_id'] == first['fault_id'] and not m.fault
        assert m.last_fault_clear['previous_fault']['error'] == 'estop'
        with pytest.raises(HttpError): send(first)
        with m.lock:
            m._latch_fault({'error': 'unrelated'}, 'lift_move')
        before = m.fault_id
        assert send(request())['fault_remaining'] and m.fault_id == before
        assert send(request())['state'] == 'failed' and m.fault_id == before
        assert calls == [('enable_arms', {})]*3
    finally:
        release.set()
        http.stop()
        c.close()
