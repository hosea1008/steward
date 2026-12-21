"""Gripper-only requests against a Piper stand-in with no joint or arrival API."""
import logging
import sys
import time
from types import SimpleNamespace

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.drivers import arm_worker
from steward.ego.real.motion import Motion, validate_arguments
from steward.net import HttpError, call

TOOL = 'control_gripper'


def config():
    return load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']


@pytest.mark.parametrize('args', [{}, {'side': 'both'}, {'action': 'open'}, {'side': 'all', 'action': 'open'},
    {'side': 'left', 'action': True}, {'side': 'right', 'action': 'half'},
    {'side': 'both', 'action': 'close', 'effort': 5000}])
def test_gripper_requires_both_choices_before_device_access(args):
    with pytest.raises(HttpError):
        validate_arguments(TOOL, args)


@pytest.fixture
def sdk(monkeypatch, tmp_path):
    state = SimpleNamespace(events=[], fault=None, failed_send=None, interrupt=None)
    class Arm:
        def __init__(self, device):
            self.side = device.removeprefix('can_')
            self.logger = logging.LoggerAdapter(logging.getLogger('fixture-gripper'), {})
        def ConnectPort(self, *, piper_init):
            assert piper_init is False
            state.events.append(('connect', self.side))
        def GetArmStatus(self):
            return SimpleNamespace(time_stamp=time.time(),
                arm_status=SimpleNamespace(arm_status=int(self.side == state.fault), err_code=0))
        def ArmParamEnquiryAndConfig(self, *, param_enquiry):
            assert param_enquiry == 4
            state.events.append(('limit', self.side))
        def GetGripperTeachingPendantParamFeedback(self):
            return SimpleNamespace(time_stamp=time.time(),
                arm_gripper_teaching_param_feedback=SimpleNamespace(max_range_config=70 if self.side == 'left' else 100))
        def GripperCtrl(self, *args):
            state.events.append(('send', self.side, args))
            if self.side == state.failed_send:
                self.logger.error('CAN send failed')
            if self.side == state.interrupt:
                raise InterruptedError('cancelled')
        def MotionCtrl_1(self, *args): state.events.append(('unexpected-stop', self.side))
        def DisconnectPort(self): state.events.append(('disconnect', self.side))
    monkeypatch.setitem(sys.modules, 'piper_sdk', SimpleNamespace(C_PiperInterface_V2=Arm))
    monkeypatch.setattr(arm_worker, 'open', lambda *a: (tmp_path/'lock').open('a+'), raising=False)
    state.run = lambda side, action: arm_worker.run(dict(tool=TOOL, arguments=dict(side=side, action=action),
                                                         config=config(), directory=str(tmp_path)))
    return state


@pytest.mark.parametrize('side', ['left', 'right', 'both'])
@pytest.mark.parametrize('action', ['open', 'close'])
def test_only_selected_grippers_receive_one_command_without_waiting(sdk, side, action):
    result = sdk.run(side, action)
    sides = ['left', 'right'] if side == 'both' else [side]
    targets = {s: 0 if action == 'close' else {'left': 70000, 'right': 100000}[s] for s in sides}
    assert result == dict(state='succeeded', side=side, action=action, gripper_targets_um=targets,
                          commanded_sides=sides, arrival_checked=False, physical_result='unverified')
    expected = [('connect', s) for s in sides]
    if action == 'open':
        expected.extend(('limit', s) for s in sides)
    expected.extend(('send', s, (targets[s], 1000, 1, 0)) for s in sides)
    expected.extend(('disconnect', s) for s in reversed(sides))
    assert sdk.events == expected


@pytest.mark.parametrize('case', ['fault', 'failed_send', 'interrupt'])
def test_failure_never_emergency_stops_joints_or_retries(sdk, case):
    setattr(sdk, case, 'right' if case != 'interrupt' else 'left')
    result = sdk.run('both', 'close')
    assert result['state'] == 'failed' and result['physical_result'] == 'unknown'
    assert not result['stop']['requested']
    assert all(e[0] != 'unexpected-stop' for e in sdk.events)
    assert sdk.events[-2:] == [('disconnect', 'right'), ('disconnect', 'left')]
    sent = [e[1] for e in sdk.events if e[0] == 'send']
    assert sent == {'fault': [], 'failed_send': ['left', 'right'], 'interrupt': ['left']}[case]
    if case == 'failed_send':
        assert result['last_feedback']['commanded_sides'] == ['left']


def test_gripper_uses_motion_admission_and_retains_send_failure():
    calls = []
    class Worker:
        def __init__(self, config, cancelled): pass
        def execute(self, tool, args, *, operator_stop):
            calls.append((tool, args))
            return {'state': 'failed', 'error': 'write error'}
        def close(self): pass
    m = Motion(config(), lambda *a: None, enabled=False, arm_factory=Worker)
    try:
        args = {'side': 'left', 'action': 'open'}
        assert TOOL in m.state()['tools']
        m.begin()
        with pytest.raises(HttpError): m.execute(TOOL, args)
        assert not calls
        m.enabled = True
        result = call('POST', m.http.url+'/execute', dict(token=m.token, tool=TOOL, arguments=args))
        assert result['state'] == 'failed' and m.fault == result
        with pytest.raises(HttpError): m.execute(TOOL, args)
        assert calls == [(TOOL, args)]
    finally:
        m.close()
