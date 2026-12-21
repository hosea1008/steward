"""Exercise the operator HTTP path and the real child process using simulated actuators."""
from pathlib import Path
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
from steward.net import call, HttpError


# The subprocess shares no CAN locks, device modules, WAM sessions or files with the robot.
WORKER = '''
import sys, time
from pathlib import Path
from types import SimpleNamespace
from steward.ego.real.drivers import arm_worker, wam

sys.argv = [sys.argv[0], sys.argv[-1]]
root = Path(sys.argv[-1]).parent
arm_worker.open = lambda *a: (root / "lock").open("a+")
class Arm:
    def electronic_emergency_stop(self):
        (root / "estop").touch()
    def disconnect(self):
        with (root / "disconnects").open("a") as f:
            f.write("closed\\n")
def simulate(config, args, directory, resources, check, *, monitored):
    resources.append((SimpleNamespace(robot_l=Arm(), robot_r=Arm()), "piper"))
    (root / "running").touch()
    if args["prompt"] == "blocked":
        time.sleep(20)
    while True:
        check()
        if (root / "operator-stopped").exists():
            (root / "late-command").touch()
        time.sleep(.005)
wam.adapter = lambda cfg: SimpleNamespace(execute=simulate)
raise SystemExit(arm_worker.main())
'''


@pytest.mark.parametrize('monitored,mode', [(True, 'streaming'), (False, 'blocked')])
def test_stop_button_interrupts_wam_without_disabling_arms(tmp_path, monitored, mode):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    interpreter = tmp_path / 'fixture'
    interpreter.write_text('#!' + sys.executable + '\n' + WORKER)
    interpreter.chmod(0o700)
    cfg['wam'].update(python=str(interpreter), log_dir=str(tmp_path), python_paths=[], environment={})
    c = Console({cfg['id']: cfg})
    motion = Motion(cfg, c.emit)
    c.agent = ConsoleAgent.__new__(ConsoleAgent)
    c.agent.motion = motion
    turns = []
    c.agent.chat = SimpleNamespace(stop_turn=turns.append)
    http = make_server(c, 0, '127.0.0.1').start()
    args = dict(prompt=mode, max_chunks=10, timeout_s=30)
    motion.begin()
    thread = None
    try:
        if monitored:
            motion.monitor('wam_start', args)
        else:
            thread = threading.Thread(target=motion.execute, args=('wam_operate', args))
            thread.start()
        deadline = time.monotonic() + 5
        while not list(tmp_path.glob('wam_operate-*/running')):
            assert time.monotonic() < deadline, motion.last_result
            time.sleep(.01)
        state = call('POST', http.url+'/api/chat/stop', {})
        assert turns == ['robot']
        assert state['interrupted_tool'] == ('wam_start' if monitored else 'wam_operate')
        assert state['monitoring'] is None and state['active'] is None
        result = state['last_result']
        assert result['finish_reason'] == 'operator_stop' and not result['execution_complete']
        assert result['stop']['command_stream_stopped'] and not result['stop']['physical_stop_confirmed']
        assert state['fault_id'] and not result['stop']['electronic_estop_requested']
        folder = Path(result['log_dir'])
        assert not (folder / 'estop').exists() and not (folder / 'late-command').exists()
        assert (folder / 'disconnects').read_text().splitlines() == ['closed', 'closed']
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
