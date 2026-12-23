"""Boot-scoped lift homing history with a simulated serial controller."""
from copy import deepcopy
import json

import pytest

from steward.ego.real import lift_origin
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.motion import Motion


HOME = dict(action='home', timeout_s=30)


@pytest.fixture
def boot(monkeypatch):
    host = {'id': 'first-boot'}
    monkeypatch.setattr(lift_origin, 'boot_id', lambda: host['id'])
    return host


@pytest.fixture
def config():
    return deepcopy(load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic'])


class Lift:
    def __init__(self, *args, **kw):
        pass

    def read_status_once(self):
        return dict(height=151, current=0, fault_bits=0, down_limit=False, up_limit=False, speed_rpm=0)

    def set_height(self, height, **kw):
        return dict(self.read_status_once(), height=height)

    def reset(self, **kw):
        return dict(self.read_status_once(), height=0, down_limit=True)

    def close(self):
        pass

    def stop(self):
        return dict(speed_rpm=0)


def runtime(config, directory, factory=Lift):
    return Motion(config, lambda *a: None, lift_factory=factory, lift_origin_dir=directory)


def test_only_successful_home_survives_console_restart_on_same_boot(config, tmp_path, boot):
    m = runtime(config, tmp_path)
    try:
        m.begin()
        assert m.read_lift_state({})['origin'] == 'unverified'
        assert m.execute('lift_move', dict(action='height', height_mm=0, timeout_s=30))['origin'] == 'unverified'
        result = m.execute('lift_move', HOME)
        assert result['state'] == 'succeeded'
        expected = dict(origin='homed_this_boot', homed_at_unix_s=result['homed_at_unix_s'])
        assert m.state()['lift_origin'] == expected
        assert m.execute('lift_move', dict(action='height', height_mm=151, timeout_s=30))['origin'] == 'homed_this_boot'
    finally:
        m.close()
    reopened = runtime(config, tmp_path)
    try:
        assert reopened.state()['lift_origin'] == expected
        sample = reopened.read_lift_state({})
        assert sample['height_mm'] == 151 and expected.items() <= sample.items()
    finally:
        reopened.close()
    boot['id'] = 'second-boot'
    rebooted = runtime(config, tmp_path)
    try:
        assert rebooted.state()['lift_origin'] == {'origin': 'unverified'}
        assert rebooted.read_lift_state({})['origin'] == 'unverified'
    finally:
        rebooted.close()


@pytest.mark.parametrize('field,value', [('motor_id', 2), ('port', '/dev/other'), ('id', 'other'), ('model', 'other')])
def test_wrong_lift_cannot_reuse_origin(config, tmp_path, boot, field, value):
    lift_origin.LiftOrigin(config, tmp_path, print).record_success(123)
    (config['lift'] if field in config['lift'] else config)[field] = value
    assert lift_origin.LiftOrigin(config, tmp_path, print).snapshot() == {'origin': 'unverified'}


@pytest.mark.parametrize('failure', ['reset', 'close', 'cancel'])
def test_interrupted_home_does_not_restore_previous_success(config, tmp_path, boot, failure):
    previous = lift_origin.LiftOrigin(config, tmp_path, print)
    previous.record_success(123)
    class Interrupted(Lift):
        def reset(self, **kw):
            assert not previous.path.exists()
            if failure == 'reset':
                raise TimeoutError('no limit')
            if failure == 'cancel':
                m.cancel.set()
                raise InterruptedError('cancelled')
            return super().reset(**kw)

        def close(self):
            if failure == 'close':
                raise OSError('close failed')

    m = runtime(config, tmp_path, Interrupted)
    try:
        m.begin()
        assert m.execute('lift_move', HOME)['state'] == 'failed'
        assert m.state()['lift_origin'] == {'origin': 'unverified'}
    finally:
        m.close()
    assert lift_origin.LiftOrigin(config, tmp_path, print).snapshot() == {'origin': 'unverified'}


def test_corrupt_record_and_unreadable_boot_id_never_confirm_home(config, tmp_path, boot, monkeypatch):
    store = lift_origin.LiftOrigin(config, tmp_path, print)
    store.path.write_text('not json')
    assert lift_origin.LiftOrigin(config, tmp_path, print).snapshot() == {'origin': 'unverified'}
    store.record_success(123)
    saved = json.loads(store.path.read_text())
    store.path.write_text(json.dumps(dict(saved, homed_at_unix_s=True)))
    assert lift_origin.LiftOrigin(config, tmp_path, print).snapshot() == {'origin': 'unverified'}
    store.record_success(123)
    def unavailable():
        raise OSError('no boot ID')
    monkeypatch.setattr(lift_origin, 'boot_id', unavailable)
    assert lift_origin.LiftOrigin(config, tmp_path, print).snapshot() == {'origin': 'unverified'}


def test_record_failure_preserves_completed_home_and_reports_warning(config, tmp_path, boot, monkeypatch):
    m = runtime(config, tmp_path)
    def fail(*args):
        raise OSError('disk full')
    try:
        m.begin()
        monkeypatch.setattr(lift_origin.os, 'replace', fail)
        result = m.execute('lift_move', HOME)
        assert result['state'] == 'succeeded' and 'disk full' in result['warning']
        assert m.read_lift_state({})['origin'] == 'homed_this_boot'
        assert not list(tmp_path.iterdir())
    finally:
        m.close()
