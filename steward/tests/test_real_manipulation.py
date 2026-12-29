"""No real devices: arm admission, process cancellation, zero feedback, and skill policy."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.skills import SkillCatalog, SKILL_DIR
from steward.ego.real.drivers import arm_worker, arm_zero, veomni_script, wam
from steward.ego.real.drivers.manipulation import ArmWorker, resolve
from steward.ego.real.motion import Motion
from steward.net import HttpError

WAM = dict(prompt='fixture operation', max_chunks=2)
ZERO = dict(open_grippers=False, timeout_s=30)


def config():
    return deepcopy(load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic'])


@pytest.mark.parametrize('args', [dict(WAM, max_chunks=0), dict(WAM, max_chunks=True),
    dict(WAM, prompt=' '), dict(WAM, host='other'), dict(WAM, movej_speed_percent=1),
    dict(WAM, action_dt=float('nan')), dict(WAM, control_mode='cpv'),
    dict(WAM, savgol_window=4), dict(WAM, savgol_window=3, savgol_order=3),
    dict(WAM, butter_cutoff=30), dict(WAM, save_prediction_video='yes'),
    dict(WAM, expected_execute_steps=0), dict(WAM, max_chunks=1.5)])
def test_invalid_wam_arguments_rejected(args):
    with pytest.raises(HttpError):
        resolve('wam_operate', args)


def test_zero_opens_grippers_by_default_and_preserves_explicit_false():
    assert resolve('arms_zero', {'timeout_s': 30}) == dict(timeout_s=30, open_grippers=True, speed_percent=50)
    assert resolve('arms_zero', dict(ZERO, speed_percent=100)) == dict(ZERO, speed_percent=100)
    assert resolve('arms_zero', ZERO) == dict(ZERO, speed_percent=50)


@pytest.mark.parametrize('speed', [None, False, True, 0, -1, 101, 20.5, '50'])
def test_zero_rejects_invalid_speed_before_opening_devices(speed):
    with pytest.raises(HttpError, match='speed_percent'):
        resolve('arms_zero', dict(ZERO, speed_percent=speed))
    with pytest.raises(ValueError, match='speed_percent'):
        arm_zero.go_zero([], False, lambda: pytest.fail('device preflight'), speed_percent=speed)


@pytest.mark.parametrize('value', [None, 0, 1, 'true', 'false'])
def test_zero_rejects_non_boolean_gripper_choice(value):
    with pytest.raises(HttpError):
        resolve('arms_zero', dict(timeout_s=30, open_grippers=value))


@pytest.mark.parametrize('tool,args', [('wam_operate', WAM), ('arms_zero', ZERO)])
def test_actuation_disabled_never_creates_arm_worker(tool, args):
    def forbidden(*a):
        pytest.fail('arm worker must not start')
    m = Motion(config(), lambda *a: None, enabled=False, arm_factory=forbidden)
    try:
        m.begin()
        with pytest.raises(HttpError):
            m.execute(tool, args)
    finally:
        m.close()


def test_failed_worker_reports_failure_without_replaying():
    calls = []
    class Worker:
        def __init__(self, cfg, cancelled): pass
        def execute(self, tool, args, *, operator_stop):
            calls.append(tool)
            return {'state': 'failed', 'physical_result': 'unknown', 'stop': {'physical_stop_confirmed': False}}
        def close(self): pass
    m = Motion(config(), lambda *a: None, arm_factory=Worker)
    try:
        m.begin()
        assert m.execute('wam_operate', WAM)['state'] == 'failed'
        assert m.last_result['state'] == 'failed'
        assert calls == ['wam_operate']
    finally: m.close()


def test_arm_execution_serializes_with_lift_and_receives_turn_cancel():
    started = threading.Event()
    class Worker:
        def __init__(self, cfg, cancelled): self.cancelled = cancelled
        def execute(self, tool, args, *, operator_stop):
            started.set()
            while not self.cancelled(): time.sleep(.005)
            return {'state': 'failed', 'error': 'cancelled'}
        def close(self): pass
    m = Motion(config(), lambda *a: None, arm_factory=Worker)
    m.begin()
    thread = threading.Thread(target=lambda: m.execute('wam_operate', WAM))
    thread.start()
    try:
        assert started.wait(1)
        with pytest.raises(HttpError): m.execute('lift_move', dict(action='home', timeout_s=1))
        m.stop()
        assert m.state()['last_result']
    finally:
        m.stop(); thread.join(1); m.close()


def test_worker_cancel_kills_stuck_process_and_never_reports_success(tmp_path, monkeypatch):
    monkeypatch.setattr("steward.ego.real.drivers.manipulation.execution_timeout", lambda *_: .1)
    # Stand-in interpreter ignores all module arguments and TERM; no SDK can be imported.
    interpreter = tmp_path/'python'
    interpreter.write_text('#!/bin/sh\ntrap "" TERM\nexec sleep 30\n')
    interpreter.chmod(0o700)
    cfg = config(); cfg['wam'].update(python=str(interpreter), log_dir=str(tmp_path/'logs'))
    worker = ArmWorker(cfg, lambda: False)
    result = worker.execute('wam_operate', resolve('wam_operate', WAM))
    assert result['state'] == 'failed' and result['physical_result'] == 'unknown'
    assert not result['stop']['physical_stop_confirmed']
    assert worker.process.poll() is not None
    assert (Path(result['log_dir'])/'worker.log').exists()


def test_cleanup_attempts_both_stops_and_reports_errors():
    calls = []
    class Arm:
        def __init__(self, name): self.name = name
        def MotionCtrl_1(self, *args):
            calls.append(self.name)
            if self.name == 'left': raise OSError('CAN failed')
        def DisconnectPort(self): pass
    stop, errors = arm_worker.cleanup([(Arm('left'), 'sdk'), (Arm('right'), 'sdk')], True)
    assert calls == ['left', 'right']
    assert stop['arms'][0]['write_acknowledged'] is False
    assert stop['arms'][1]['write_acknowledged'] is True
    assert not stop['physical_stop_confirmed'] and not errors


def healthy_status(self):
    return SimpleNamespace(time_stamp=time.time(), arm_status=SimpleNamespace(arm_status=0, err_code=0))


def test_stale_zero_feedback_is_not_arrival():
    arm = SimpleNamespace(GetArmJointMsgs=lambda: SimpleNamespace(time_stamp=0, Hz=0))
    assert arm_zero.joint_sample(arm) is None


@pytest.mark.parametrize('speed', [None, 1, 35, 100])
def test_zero_without_opening_preserves_gripper_targets(speed):
    calls = []
    class Arm:
        GetArmStatus = healthy_status
        def EnablePiper(self): return True
        def GetArmJointMsgs(self):
            return SimpleNamespace(time_stamp=time.time(), Hz=50,
                joint_state=SimpleNamespace(**{'joint_'+str(i):0 for i in range(1,7)}))
        def ModeCtrl(self, *args): calls.append(('mode', args))
        def JointCtrl(self, *args): calls.append(('joint', args))
        def GripperCtrl(self, *args): pytest.fail('gripper must not be commanded')
    options = {} if speed is None else {'speed_percent': speed}
    started = []
    options['on_start'] = lambda: started.append(sum(c[0] == 'joint' for c in calls))
    result = arm_zero.go_zero([('left', Arm()), ('right', Arm())], False, lambda: None, **options)
    assert started == [2]
    assert result['arrival_confirmed'] and result['gripper_targets_um'] == {}
    assert len([c for c in calls if c[0]=='joint']) == 10
    expected = 50 if speed is None else speed
    assert [c[1][2] for c in calls if c[0]=='mode'] == [expected, expected]
    assert result['speed_percent'] == expected


def test_worker_failure_stops_partial_connection(monkeypatch, tmp_path):
    calls=[]
    class Arm:
        def __init__(self, device): self.device=device
        def ConnectPort(self):
            if self.device == 'can_right': raise OSError('connect failed')
        def MotionCtrl_1(self, *args): calls.append(('stop', self.device))
        def DisconnectPort(self): calls.append(('close', self.device))
    monkeypatch.setitem(sys.modules, 'piper_sdk', SimpleNamespace(C_PiperInterface_V2=Arm))
    result=arm_worker.run(dict(tool='arms_zero', arguments=ZERO, config=config(), directory=str(tmp_path)))
    assert result['state']=='failed'
    assert calls == [('stop','can_left'),('stop','can_right'),('close','can_left'),('close','can_right')]


def test_factory_skill_policy_and_budgets():
    catalog = SkillCatalog(SKILL_DIR)
    try:
        body=catalog.detail('factory-wam-operation')['text']
        assert 'max_chunks' in body and '推理客户端配置' in body
        assert [line for line in body.splitlines() if line.startswith('| 抓取')] == [
            '| 抓取大件物料 | use the right arm to pick up the edge of the large plastic bag from the box in the top center | 128 |',
            '| 抓取小件物料 | use the right arm to pick up the edge of the small plastic bag from the box in the bottom center | 128 |',
            '| 抓取特殊物料（胶带） | use the right arm to pick up the tape pack from the box in the bottom center | 128 |',
        ]
        assert '线缆' not in body and '线缆' not in catalog.detail('factory-wam-operation')['description']
        assert '没有归还预设' in body and 'wam_finish' in body
        assert '允许 WAM 自主重试' in body and '自主重新发起' in body
        assert '优先实时画面' in body and '掉进采集框计一件' in body
        assert 'composite-skills' in body and '不在动作之间插入看图' in body
        assert '本体采集框' in body and '不重复归零，不为收尾移动升降柱' in body
        assert 'task_success=unknown' in body and '不自动调用 `arms_zero`' in body
    finally: catalog.close()


def test_real_worker_process_with_fake_sdk_and_no_agent_path(tmp_path):
    sdk = tmp_path/'sdk'; sdk.mkdir()
    (sdk/'piper_sdk.py').write_text('''
import time
from types import SimpleNamespace
class C_PiperInterface_V2:
    def __init__(self, device): pass
    def ConnectPort(self): pass
    def GetArmStatus(self):
        return SimpleNamespace(time_stamp=time.time(), arm_status=SimpleNamespace(arm_status=0, err_code=0))
    def DisconnectPort(self): pass
    def EnablePiper(self): return True
    def ModeCtrl(self, *args): assert args == (1, 1, 37, 0)
    def JointCtrl(self, *args): pass
    def GetArmJointMsgs(self):
        return SimpleNamespace(time_stamp=time.time(), Hz=50,
            joint_state=SimpleNamespace(**{'joint_'+str(i):0 for i in range(1,7)}))
''')
    cfg=config(); cfg['wam'].update(python=sys.executable, python_paths=[str(sdk)],
                                    log_dir=str(tmp_path/'logs'), environment={})
    args = dict(ZERO, speed_percent=37)
    started = threading.Event()
    result=ArmWorker(cfg, lambda:False).execute('arms_zero', args, zero_started=started)
    assert started.is_set()
    assert result['state']=='succeeded', result
    assert result['arrival_confirmed'] and result['open_grippers'] is False
    assert result['speed_percent'] == 37
    assert json.loads((Path(result['log_dir'])/'request.json').read_text())['arguments']==args


def test_only_prompt_and_chunk_limit_are_forwarded_to_the_client():
    assert resolve('wam_operate', WAM) == WAM
    for bad in ({}, {'prompt': 'x'*8001}, dict(WAM, max_chunks=10001), {'prompt': 'x'}, dict(WAM, timeout_s=600)):
        with pytest.raises(HttpError):
            resolve('wam_operate', bad)
    deployment = config()['wam']
    assert wam.adapter(deployment) is veomni_script
    with pytest.raises(ValueError, match='wam.adapter'):
        wam.adapter(dict(deployment, adapter='cosmos-piper-v2'))


@pytest.mark.parametrize('left,right', [(0, 0), (210, 1200), (10000, 10000), (10001, 0), (0, 25000)])
def test_zero_opening_uses_each_queried_limit_and_fresh_gripper_feedback(left, right):
    commands=[]
    class Arm:
        def __init__(self, maximum): self.maximum=maximum; self.target=None
        def ArmParamEnquiryAndConfig(self, **kw): assert kw=={'param_enquiry':0x04}
        def GetGripperTeachingPendantParamFeedback(self):
            return SimpleNamespace(time_stamp=time.time(),
                arm_gripper_teaching_param_feedback=SimpleNamespace(max_range_config=self.maximum))
        GetArmStatus = healthy_status
        def EnablePiper(self): return True
        def GetArmJointMsgs(self):
            return SimpleNamespace(time_stamp=time.time(),Hz=50,
                joint_state=SimpleNamespace(**{'joint_'+str(i):0 for i in range(1,7)}))
        def ModeCtrl(self,*args): pass
        def GripperCtrl(self,target,*args): self.target=target; commands.append(target)
        def JointCtrl(self,*args): pass
        def GetArmGripperMsgs(self):
            return SimpleNamespace(time_stamp=time.time(),Hz=50,
                gripper_state=SimpleNamespace(grippers_angle=self.target-(left if self.maximum==70 else right)))
    deadline = time.monotonic()+2
    def check(): assert time.monotonic()<deadline, 'gripper error blocked joint arrival'
    result=arm_zero.go_zero([('left',Arm(70)),('right',Arm(100))],True,check)
    assert commands==[70000,100000]
    assert result['gripper_error_um']=={'left':left,'right':right}
    assert result['gripper_measured_um']=={'left':70000-left,'right':100000-right}
    assert result['gripper_arrival_confirmed'] is (max(left, right) <= 10000)
    assert ('warning' in result) is (max(left, right) > 10000)
    assert result['state']=='succeeded'
    assert result['arrival_confirmed']


def test_zero_rejects_existing_estop_without_stopping_peer(monkeypatch, tmp_path):
    closed = []
    class Arm:
        def __init__(self, device): self.device = device
        def ConnectPort(self): pass
        def GetArmStatus(self):
            msg = healthy_status(self)
            msg.arm_status.arm_status = int(self.device == 'can_right')
            return msg
        def DisconnectPort(self): closed.append(self.device)
    monkeypatch.setitem(sys.modules, 'piper_sdk', SimpleNamespace(C_PiperInterface_V2=Arm))
    result = arm_worker.run(dict(tool='arms_zero', arguments=ZERO, config=config(), directory=str(tmp_path)))
    assert '电子急停' in result['error'] and not result['stop']['requested']
    assert closed == ['can_left', 'can_right']


@pytest.mark.parametrize('joint_5', [0, 1001])
def test_zero_rejects_repeated_or_out_of_range_samples_and_logs_on_cancel(monkeypatch, tmp_path, joint_5):
    stops = []
    class Arm:
        def __init__(self, device): self.device, self.count, self.stamp = device, 0, None
        def ConnectPort(self): pass
        def DisconnectPort(self): pass
        GetArmStatus = healthy_status
        def EnablePiper(self): return True
        def ModeCtrl(self, *args): pass
        def JointCtrl(self, *args):
            self.count += 1
            if self.count == 7:
                raise InterruptedError('cancelled')
        def GetArmJointMsgs(self):
            if self.count <= 1 or joint_5:
                self.stamp = time.time()
            joints = SimpleNamespace(**{f'joint_{i}': 0 for i in range(1, 7)})
            joints.joint_5 = joint_5
            return SimpleNamespace(time_stamp=self.stamp, Hz=50, joint_state=joints)
        def MotionCtrl_1(self, *args): stops.append((self.device, args))
    monkeypatch.setitem(sys.modules, 'piper_sdk', SimpleNamespace(C_PiperInterface_V2=Arm))
    result = arm_worker.run(dict(tool='arms_zero', arguments=ZERO, config=config(), directory=str(tmp_path)))
    assert result['state']=='failed' and result['error']=='cancelled'
    assert result['last_feedback']['joint_angles_mdeg']['right'][4] == joint_5
    assert result['last_feedback']['stable_samples'] <= 1
    assert stops == [('can_left', (1,0,0)), ('can_right', (1,0,0))]
