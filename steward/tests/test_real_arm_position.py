"""Single-pose capture, cancellation, and durable duplicate rejection without hardware."""
import json
from pathlib import Path
import struct
import threading
from types import SimpleNamespace

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.drivers import arm_position as pose
from steward.ego.real.motion import Motion
from steward.net import HttpError, call

META = {'name': '准备', 'comment': '左夹爪半开，右臂靠近工作台'}


def config():
    return load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']


def feedback(device):
    sign = 1 if device == 'can_left' else -1
    frames = {cid: (0, struct.pack('>ii', sign * (i*2+1), sign * (i*2+2)))
              for i, cid in enumerate(pose.JOINT_IDS)}
    frames[0x2A8] = (0, struct.pack('>ihBx', 34567 if sign == 1 else 0, -123, 64))
    for i, cid in enumerate(pose.MOTOR_IDS):
        frames[cid] = (0, struct.pack('>hhi', -1, -2, sign * (i+100)))
    return frames


def fake_capture(devices, cancelled):
    return {'captured_at': '2026-12-17T00:00:00+00:00', 'sample_span_ns': 2000000,
            'arms': {side: pose.decode_arm(device, feedback(device)) for side, device in devices.items()}}


def test_record_persists_one_snapshot_and_rejects_same_name_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(pose, 'capture', fake_capture)
    def invoke(args):
        m = Motion(config(), lambda *a: None, enabled=False, positions_root=tmp_path)
        try:
            m.begin()
            previous = m.last_result = {'error': 'retained'}
            assert 'record_arms_position' in m.state()['tools']
            result = call('POST', m.http.url+'/record-arms-position', {'token': m.token, 'arguments': args})
            assert m.last_result is previous
            return result
        finally:
            m.close()
    result = invoke(META)
    assert result['state'] == 'succeeded'
    path = Path(result['path'])
    original = path.read_bytes()
    record = json.loads(original)
    assert record['name'] == META['name'] and record['comment'] == META['comment']
    left, right = record['arms']['left'], record['arms']['right']
    assert left['joint_angles_mdeg'] == [1, 2, 3, 4, 5, 6]
    assert right['joint_angles_mdeg'] == [-1, -2, -3, -4, -5, -6]
    assert [m['position_raw'] for m in left['motors']] == list(range(100, 106))
    assert right['motors'][5] == dict(position_raw=-105, speed_raw=-1, current_raw=-2)
    assert left['gripper_opening_um'] == 34567 and right['gripper_opening_um'] == 0
    assert right['gripper_effort_raw'] == -123 and right['gripper_status'] == 64
    monkeypatch.setattr(pose, 'capture', lambda *a: pytest.fail('duplicate opened device'))
    duplicate = invoke({'name': ' 准备 ', 'comment': '冲突'})
    assert duplicate['state'] == 'failed' and '已存在' in duplicate['error']
    assert list(path.parent.iterdir()) == [path] and path.read_bytes() == original


@pytest.mark.parametrize('args', [{}, {'name': '准备'}, {'comment': '注释'}, dict(META, name=' '),
                                  dict(META, comment=None), dict(META, path='other')])
def test_missing_metadata_or_path_override_rejected(args):
    with pytest.raises(HttpError):
        pose.resolve(args)


def test_concurrent_same_name_preserves_first_commit(tmp_path, monkeypatch):
    def race(devices, cancelled):
        monkeypatch.setattr(pose, 'capture', fake_capture)
        pose.record(config(), tmp_path, META, cancelled)
        return fake_capture(devices, cancelled)
    monkeypatch.setattr(pose, 'capture', race)
    with pytest.raises(FileExistsError, match='已存在'):
        pose.record(config(), tmp_path, dict(META, comment='冲突'), lambda: False)
    path, = tmp_path.iterdir()
    assert json.loads(path.read_text())['comment'] == META['comment']


def test_cancel_before_publication_leaves_no_record(tmp_path, monkeypatch):
    cancelled = threading.Event()
    def cancel(devices, check):
        cancelled.set()
        return fake_capture(devices, check)
    monkeypatch.setattr(pose, 'capture', cancel)
    with pytest.raises(InterruptedError):
        pose.record(config(), tmp_path, META, cancelled.is_set)
    assert not list(tmp_path.iterdir())


def test_recording_excludes_motion_and_stop_cancels_only_the_reader(tmp_path, monkeypatch):
    entered = threading.Event()
    results = []
    def capture(devices, cancelled):
        entered.set()
        assert m.cancel.wait(3)
        with m.lock:
            assert cancelled()
        raise InterruptedError('已取消')
    monkeypatch.setattr(pose, 'capture', capture)
    m = Motion(config(), lambda *a: None, positions_root=tmp_path,
               arm_factory=lambda *a: pytest.fail('motion opened during capture'))
    worker = threading.Thread(target=lambda: results.append(m.record_arms_position(META)))
    try:
        m.begin()
        worker.start()
        assert entered.wait(2)
        with pytest.raises(HttpError, match='录制期间不能运动'):
            m.execute('arms_zero', {'timeout_s': 5})
        m.stop()
        worker.join(3)
        assert results == [{'state': 'failed', 'error': '已取消'}]
        assert not m.readers and not m.recording
        assert not list(tmp_path.iterdir())
    finally:
        m.close()
        worker.join(3)


@pytest.mark.parametrize('mode', ['complete', 'missing', 'stale', 'skew'])
def test_only_one_complete_fresh_sample_is_accepted(mode, monkeypatch):
    closed = []
    class Socket:
        def __enter__(self): return self
        def __exit__(self, *args): closed.append(self.device)
        def setsockopt(self, *args): pass
        def bind(self, address):
            self.device, = address
            self.frames = list(feedback(self.device).items())
            if mode == 'missing' and self.device == 'can_left':
                del self.frames[3]
        def recvmsg(self, *args):
            cid, (_, data) = self.frames.pop(0)
            now = 2_000_000_000
            if mode == 'stale' or (mode == 'skew' and self.device == 'can_left'):
                now -= 100_000_000
            stamp = struct.pack('=qq', *divmod(now, 10**9))
            return struct.pack('=IB3x8s', cid, 8, data), [(pose.socket.SOL_SOCKET, pose.TIMESTAMP_NS, stamp)], 0, None
    ticks = iter([0] + [1]*10 + [4])
    wall = iter([1_000_000_000, 2_000_000_000])
    monkeypatch.setattr(pose, 'time', SimpleNamespace(monotonic=lambda: next(ticks), time_ns=lambda: next(wall)))
    monkeypatch.setattr(pose.socket, 'socket', lambda *a: Socket())
    monkeypatch.setattr(pose.select, 'select', lambda sockets, *a: ([s for s in sockets if s.frames], [], []))
    devices = {'left': 'can_left', 'right': 'can_right'}
    if mode == 'complete':
        assert pose.capture(devices, lambda: False)['arms'] == fake_capture(devices, None)['arms']
    else:
        with pytest.raises(TimeoutError):
            pose.capture(devices, lambda: False)
    assert sorted(closed) == ['can_left', 'can_right']


def test_list_saved_positions_reads_only_current_robot_metadata_and_recorded_axes(tmp_path, monkeypatch):
    monkeypatch.setattr(pose, 'capture', fake_capture)
    m = Motion(config(), lambda *a: None, enabled=False, positions_root=tmp_path)
    try:
        m.begin()
        m.last_result = {'state': 'failed'}
        state = m.state()
        assert 'list_arms_positions' in state['tools']
        url = m.http.url + '/list-arms-positions'
        request = {'token': m.token, 'arguments': {}}
        with pytest.raises(HttpError) as unauthorized:
            call('POST', url, dict(request, token='incorrect'))
        assert unauthorized.value.status == 403
        with pytest.raises(HttpError) as invalid:
            call('POST', url, dict(request, arguments={'directory': '/tmp'}))
        assert invalid.value.status == 400
        assert call('POST', url, request) == {'state': 'succeeded', 'count': 0, 'positions': [], 'skipped': 0}
        assert not m.positions_dir.exists()
        for name in ('B', 'A'):
            pose.record(m.config, m.positions_dir, dict(META, name=name), lambda: False)
        monkeypatch.setattr(pose, 'capture', lambda *args: pytest.fail('listing must not access hardware'))
        files = {p: p.read_bytes() for p in m.positions_dir.iterdir()}
        result = call('POST', url, request)
        assert result['count'] == 2 and result['skipped'] == 0
        assert [p['name'] for p in result['positions']] == ['A', 'B']
        assert result['positions'][0] == {
            'name': 'A', 'comment': META['comment'], 'captured_at': '2026-12-17T00:00:00+00:00',
            'arms': {'left': {'joint_angles_deg': [.001, .002, .003, .004, .005, .006], 'gripper_opening_mm': 34.567},
                     'right': {'joint_angles_deg': [-.001, -.002, -.003, -.004, -.005, -.006], 'gripper_opening_mm': 0}},
        }
        assert {p: p.read_bytes() for p in m.positions_dir.iterdir()} == files
        assert m.list_arms_positions({}, lambda: True)['state'] == 'failed'
        assert m.state() == state
    finally:
        m.close()


def test_list_reports_malformed_and_mismatched_records_without_exposing_other_robots(tmp_path, monkeypatch):
    monkeypatch.setattr(pose, 'capture', fake_capture)
    m = Motion(config(), lambda *a: None, positions_root=tmp_path)
    try:
        m.begin()
        record = pose.record(m.config, m.positions_dir, META, lambda: False)
        directory = m.positions_dir
        (directory/'broken.json').write_text('{')
        (directory/'wrong-name.json').write_text(json.dumps(record))
        pose.position_path(directory, '其他').write_text(json.dumps(dict(record, robot_id='other', name='其他')))
        (directory/'pending.tmp').write_text('partial')
        result = m.list_arms_positions({})
        assert result['count'] == 1 and result['skipped'] == 3 and result['warning']
        assert result['positions'][0]['name'] == META['name']
        assert '其他' not in str(result)
        assert m.last_result is None
    finally:
        m.close()


def test_offline_mirror_installs_a_loadable_pose_and_cannot_replace_it(tmp_path):
    import runpy
    from steward.ego.real.drivers import arm_restore

    mirror = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/mirror_small_placement.py'))
    cfg = config()
    right = [68000, 134000, -49000, 26000, 5000, -25000]
    original = fake_capture({a['id']: a['device'] for a in cfg['arms']}, None)
    original['arms']['right']['joint_angles_mdeg'] = right
    original['arms']['left']['joint_angles_mdeg'] = [0]*6
    pose.publish(tmp_path, dict(original, version=1, robot_id=cfg['id'], model=cfg['model'],
                                name=mirror['SOURCE'], comment='fixture'), lambda: False)
    generate = mirror['generate']
    result = generate(cfg, tmp_path)
    assert result['derived_from'] == mirror['SOURCE']
    assert 'motors' not in result['arms']['left']
    assert arm_restore.load(cfg, tmp_path, mirror['TARGET']) == {
        'left': [-68000, 134000, -49000, -26000, 5000, 25000], 'right': [0]*6}
    assert arm_restore.list_positions(cfg, tmp_path, lambda: False)['count'] == 2
    with pytest.raises(FileExistsError):
        generate(cfg, tmp_path)
