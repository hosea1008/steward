"""Run the console's arm worker against an isolated bash/exec client, without CAN or a web service."""
import json
import os
from pathlib import Path
import sys
import time

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs, validate
from steward.ego.real.drivers.manipulation import ArmWorker
from steward.ego.real.motion import Motion
from steward.net import HttpError


CLIENT = """
import json, os, signal, sys, time
from pathlib import Path

root = Path(__file__).parent
prompt = sys.argv[2]
budget = int(sys.argv[4])
def status(state, count):
    print('CLIENT_STATUS ' + json.dumps(dict(status=state, completed_chunks=count)), flush=True)

def stop(sig, frame):
    (root / 'signal').write_text(str(sig))
    if prompt != 'ignore':
        status('stopped', 1)
        sys.exit(130)

signal.signal(signal.SIGTERM, stop)
(root / 'args').write_text(json.dumps(sys.argv[1:]))
(root / 'pid').write_text(str(os.getpid()))
print('diagnostic output', flush=True)
status('executing', 1)
if prompt in ('wait', 'ignore'):
    time.sleep(25)
elif prompt == 'failed':
    status('failed', 1)
    sys.exit(4)
elif prompt == 'short':
    status('complete', 1)
else:
    status('complete', budget)
"""


@pytest.fixture
def deployment(tmp_path):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    assert cfg['wam']['adapter'] == 'veomni-script'
    script = tmp_path / 'client script.sh'
    (tmp_path / 'client.py').write_text(CLIENT)
    script.write_text('echo $$ > "$ROOT/bash-pid"\nexec "$TEST_PYTHON" "$ROOT/client.py" "$@"\n')
    cfg['wam'].update(client_script=str(script), python=sys.executable, log_dir=str(tmp_path), python_paths=[],
                      environment={'ROOT': str(tmp_path), 'TEST_PYTHON': sys.executable},
                      api_url='http://127.0.0.1:1/api/veomni')
    return validate(cfg)


@pytest.mark.parametrize('managed', [True, False])
def test_script_arguments_are_literal_and_exit_report_matches_budget(deployment, tmp_path, managed):
    if not managed:
        deployment['wam'].pop('server')
    prompt = f'抓取 "item"; $(touch {tmp_path}/unsafe)\n$HOME'
    result = ArmWorker(deployment, lambda: False).execute('wam_operate', dict(prompt=prompt, max_chunks=128))
    assert result['state'] == 'succeeded' and result['finish_reason'] == 'budget'
    assert result['task_success'] == 'unknown' and result['report']['completed_chunks'] == 128
    assert result['report']['pid'] == int((tmp_path/'bash-pid').read_text()) == int((tmp_path/'pid').read_text())
    endpoint = ['--port', '8003'] if managed else []
    assert json.loads((tmp_path/'args').read_text()) == ['--prompt', prompt, '--max-chunks', '128', *endpoint]
    assert not (tmp_path/'unsafe').exists() and not (tmp_path/'signal').exists()
    assert 'diagnostic output' in (Path(result['log_dir'])/'client.log').read_text()


@pytest.mark.parametrize('mode', ['short', 'failed', 'missing'])
def test_incomplete_or_failed_script_is_not_success(deployment, mode, tmp_path):
    if mode == 'missing':
        deployment['wam']['client_script'] = str(tmp_path/'missing.sh')
    result = ArmWorker(deployment, lambda: False).execute('wam_operate', dict(prompt=mode, max_chunks=8))
    assert result['state'] == 'failed' and not result['execution_complete']
    assert 'client.log' in result['error']


@pytest.mark.parametrize('intent', ['finish', 'operator', 'disconnect', 'ignore', 'drop'])
def test_script_stop_targets_only_launched_pid_and_waits_for_exit(deployment, tmp_path, intent):
    motion = Motion(deployment, lambda *_: None)
    motion.drop_enabled = intent == 'drop'
    try:
        motion.begin()
        watch = motion.task.drops
        if watch:
            watch.ready = True
            watch.last = time.monotonic()
        assert motion.monitor('monitor_capabilities', {})['finish'] == 'script_stop'
        op = motion.monitor('wam_start', dict(prompt='ignore' if intent == 'ignore' else 'wait', max_chunks=32))
        ref = dict(operation_id=op['operation_id'])
        deadline = time.monotonic() + 5
        while motion.monitor('wam_status', ref)['completed_chunks'] != 1:
            assert time.monotonic() < deadline, motion.last_result
            time.sleep(.02)
        if watch:
            watch.detected(('track', 45, 50), [(time.monotonic(), 7, None)])
        elif intent in ('finish', 'ignore'):
            motion.monitor('wam_finish', ref)
        else:
            motion.stop(operator=intent == 'operator')
        assert motion.done.wait(7)
        result = motion.last_result
        assert result['stop']['command_stream_stopped'] and not result['stop']['electronic_estop_requested']
        assert int((tmp_path/'signal').read_text()) == 15
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path/'bash-pid').read_text()), 0)
        if watch:
            assert result['state'] == 'paused' and result['finish_reason'] == 'object_dropped'
            assert motion.done.is_set() and result['report']['exit_code'] == 130
        elif intent == 'finish':
            assert result['state'] == 'succeeded' and result['finish_reason'] == 'script_finish'
            assert motion.done.is_set() and result['report']['exit_code'] == 130
        else:
            assert result['state'] == 'failed' and motion.last_result == result
            if intent == 'operator':
                assert result['finish_reason'] == 'operator_stop'
            if intent == 'ignore':
                assert result['stop']['forced'] and result['report']['exit_code'] == -9
    finally:
        motion.close()


def test_agent_cannot_select_a_script_and_config_requires_absolute_path(deployment):
    from steward.ego.real.motion import validate_arguments
    with pytest.raises(HttpError):
        validate_arguments('wam_operate', dict(prompt='task', max_chunks=1, client_script='/tmp/test'))
    with pytest.raises(HttpError):
        validate_arguments('wam_operate', dict(prompt='task', max_chunks=1, port=8000))
    deployment['wam']['client_script'] = 'relative.sh'
    with pytest.raises(ValueError, match='client_script'):
        validate(deployment)
