"""Exercise the operator HTTP path and the real child process using simulated actuators."""
from contextlib import nullcontext
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from steward.ego.real.console.chat import ConsoleAgent
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.server import make_server
from steward.ego.real.console.service import Console
from steward.ego.real.drivers import arm_worker, arm_position
from steward.ego.real.motion import Motion
from steward.net import call, HttpError, JsonServer


@pytest.fixture
def website(tmp_path):
    """A loopback website owns the simulated client. No process opens a Piper device."""
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    saved = dict(prompt='previous', version='arbitrary', checkpoint='chosen', server={'async': True},
                 client=dict(max_chunks=64, movej_speed_percent=.3, extension=[1, 2], save_dagger=True))
    web = SimpleNamespace(saved=saved, calls=[], running=False, phase='stopped', pid=456, chunks=0,
                          exit_code=130, ready=True, starting=threading.Event(), pause_start=False,
                          during_start=threading.Event(), block_status=False, outcome=None,
                          reading=threading.Event(), stopped=threading.Event())

    def status(q, b):
        if web.running and web.block_status:
            web.reading.set()
            assert web.stopped.wait(2)
        return dict(ok=True, server=dict(ready=web.ready, restart_required=False),
                    client=dict(running=web.running, phase=web.phase, pids=[web.pid] if web.running else [],
                                exit_code=web.exit_code, progress=dict(completed_chunks=web.chunks, status=web.phase)))

    def save(q, body):
        web.calls.append('save')
        web.saved = body
        if web.outcome == 'mutated':
            web.saved['client']['extension'] = []
        return dict(ok=True, config=body)

    def start(q, body):
        web.calls.append('start')
        web.starting.set()
        if web.pause_start:
            assert web.during_start.wait(2)
        web.running, web.phase, web.chunks, web.exit_code = True, 'executing', 2, None
        if web.outcome == 'complete':
            web.running, web.phase, web.chunks, web.exit_code = False, 'complete', web.saved['client']['max_chunks'], 0
        if web.outcome == 'rejected':
            web.running = False
            raise HttpError(409, 'busy')
        if web.outcome == 'lost':
            raise HttpError(500, 'lost')
        if web.outcome == 'changed':
            web.pid += 1
        return dict(ok=True, pid=456)

    def stop(q, body):
        web.calls.append('stop')
        web.running, web.phase, web.exit_code = False, 'stopped', 130
        web.stopped.set()
        return dict(ok=True)

    server = JsonServer({('GET','/status'): status, ('GET','/config'): lambda q,b: dict(ok=True,config=web.saved),
                         ('POST','/config'): save, ('POST','/client/start'): start, ('POST','/client/stop'): stop}).start()
    cfg['wam'].update(adapter='veomni-web', api_url=server.url, python=sys.executable, log_dir=str(tmp_path), python_paths=[], environment={})
    try:
        yield cfg, web
    finally:
        server.stop()


@pytest.mark.parametrize('outcome,expected', [
    ('busy', []), ('offline', []), ('mutated', ['save']),
    ('rejected', ['save', 'start']), ('changed', ['save', 'start']),
    ('lost', ['save', 'start', 'stop']), ('complete', ['save', 'start']),
])
def test_web_client_configuration_ownership_and_failure(website, outcome, expected):
    cfg, web = website
    args = dict(prompt='new task', max_chunks=128)
    desired = dict(web.saved, prompt=args['prompt'], client=dict(web.saved['client'], max_chunks=128))
    web.running = outcome == 'busy'
    web.ready = outcome != 'offline'
    web.outcome = outcome
    motion = Motion(cfg, lambda *_: None)
    try:
        motion.begin()
        result = motion.execute('wam_operate', args)
        assert web.calls == expected
        if outcome == 'complete':
            assert web.saved == desired
            assert result['state'] == 'succeeded' and result['finish_reason'] == 'budget'
            assert result['task_success'] == 'unknown' and result['report']['completed_chunks'] == 128
        else:
            assert result['state'] == 'failed' and motion.last_result == result
    finally:
        motion.close()


def test_web_finish_waits_for_exit_without_fault(website):
    cfg, web = website
    motion = Motion(cfg, lambda *_: None)
    try:
        motion.begin()
        op = motion.monitor('wam_start', dict(prompt='fixture', max_chunks=19))
        ref = dict(operation_id=op['operation_id'])
        deadline = time.monotonic() + 4
        while motion.monitor('wam_status', ref)['completed_chunks'] != 2:
            assert time.monotonic() < deadline
            time.sleep(.02)
        assert motion.monitor('wam_finish', ref)['state'] == 'finishing'
        assert motion.done.wait(4)
        result = motion.monitor('wam_status', ref)
        assert result['state'] == 'succeeded' and result['finish_reason'] == 'web_finish'
        assert result['stop']['command_stream_stopped']
        assert web.calls == ['save', 'start', 'stop'] and not web.running
    finally:
        motion.close()


def test_web_leave_during_start_stops_client_once(website):
    cfg, web = website
    web.pause_start = True
    motion = Motion(cfg, lambda *_: None)
    try:
        motion.begin()
        motion.monitor('wam_start', dict(prompt='fixture', max_chunks=12))
        assert web.starting.wait(4)
        thread = threading.Thread(target=motion.stop)
        thread.start()
        assert motion.cancel.wait(1)
        web.during_start.set()
        thread.join(5)
        assert motion.done.is_set() and motion.last_result['state'] == 'failed'
        assert not web.running and web.calls == ['save', 'start', 'stop']
    finally:
        motion.close()


@pytest.mark.parametrize('monitored', [True, False])
def test_stop_button_interrupts_wam_without_disabling_arms(website, monitored):
    cfg, web = website
    web.block_status = True
    c = Console({cfg['id']: cfg})
    motion = Motion(cfg, c.emit)
    c.agent = ConsoleAgent.__new__(ConsoleAgent)
    c.agent.motion = motion
    turns = []
    c.agent.chat = SimpleNamespace(stop_turn=turns.append)
    http = make_server(c, 0, '127.0.0.1').start()
    args = dict(prompt='fixture', max_chunks=10)
    motion.begin()
    thread = None
    try:
        if monitored:
            motion.monitor('wam_start', args)
        else:
            thread = threading.Thread(target=motion.execute, args=('wam_operate', args))
            thread.start()
        assert web.reading.wait(4), motion.last_result
        state = call('POST', http.url+'/api/chat/stop', {})
        assert turns == ['robot']
        assert state['interrupted_tool'] == ('wam_start' if monitored else 'wam_operate')
        assert state['monitoring'] is None and state['active'] is None
        result = state['last_result']
        assert result['finish_reason'] == 'operator_stop' and not result['execution_complete']
        assert result['stop']['command_stream_stopped'] and not result['stop']['physical_stop_confirmed']
        assert state['last_result']['state'] == 'failed' and not result['stop']['electronic_estop_requested']
        assert web.calls == ['save', 'start', 'stop'] and not web.running
        with pytest.raises(HttpError):
            motion.execute('wam_operate', args)
    finally:
        http.stop()
        motion.close()
        if thread:
            thread.join(2)


def test_operator_stop_replaces_zero_with_measured_angles_only_on_commanded_arms(monkeypatch, tmp_path):
    writes = []
    actual = [15000, 10000, -1000, 0, 0, 0]
    class Arm:
        def __init__(self, device):
            self.device = device
        def ConnectPort(self): pass
        def DisconnectPort(self): pass
        def EnablePiper(self): return True
        def ModeCtrl(self, *args): pass
        def GetArmStatus(self):
            return SimpleNamespace(time_stamp=time.time(), arm_status=SimpleNamespace(arm_status=0, err_code=0))
        def GetArmJointMsgs(self):
            return SimpleNamespace(time_stamp=time.time(), Hz=50,
                                   joint_state=SimpleNamespace(**{f'joint_{i}': v for i,v in enumerate(actual, 1)}))
        def JointCtrl(self, *args):
            writes.append((self.device, list(args)))
            (tmp_path/'operator-stop').touch()
        def MotionCtrl_1(self, *args):
            pytest.fail('manual stop should preserve drive enable')
    monkeypatch.setitem(sys.modules, 'piper_sdk', SimpleNamespace(C_PiperInterface_V2=Arm))
    monkeypatch.setattr(arm_worker, 'open', lambda *a: (tmp_path/'lock').open('a+'), raising=False)
    monkeypatch.setattr(arm_position, 'feedback_stream', lambda *a, **kw: nullcontext())
    monkeypatch.setattr(arm_position, 'read_snapshot', lambda *a: {
        'arms': {s: {'joint_angles_mdeg': actual} for s in ('left', 'right')}})
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    result = arm_worker.run(dict(tool='arms_zero', config=cfg, directory=str(tmp_path),
                                  arguments=dict(timeout_s=5, open_grippers=False)))
    assert writes == [('can_left', [0]*6), ('can_left', actual)]
    assert result['stop']['hold_targets_mdeg'] == {'left': actual}
    assert result['finish_reason'] == 'operator_stop'
