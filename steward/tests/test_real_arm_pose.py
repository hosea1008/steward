"""Dual-arm proprioception with simulated CAN feedback and no actuators."""
import base64
from contextlib import nullcontext
from io import BytesIO
import json
import math
import struct
import time
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from steward.ego.real import arm_pose, monitoring, observation
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.server import make_server
from steward.ego.real.console.service import Console
from steward.net import HttpError, call


@pytest.fixture
def config():
    return load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']


ZERO = dict(left=([0]*6, 69.51), right=([0]*6, 99.5))
MOVED = dict(left=([0, 70, -80, 0, 0, 0], 45), right=([0, 115, -35, 0, 40, 0], 0))


def append(stream, sample=ZERO, age=0):
    stamp = time.time_ns() - int(age*1e9)
    stream.append(sample, stamp-2_000_000, stamp)


def test_drop_feedback_uses_measured_joint_range_not_stop_ack(config):
    stream = arm_pose.PoseStream(config)
    append(stream, sample=MOVED, age=1)
    append(stream, age=.2)
    with pytest.raises(HttpError):
        stream.joint_motion()
    append(stream, sample=MOVED, age=.1)
    append(stream)
    motion = stream.joint_motion()
    assert motion['samples'] == 3
    assert motion['arms']['right'] == dict(gripper_mm=99.5, max_joint_span_deg=115)
    assert motion['arms']['left']['max_joint_span_deg'] == 80
    assert 'physical_stop_confirmed' not in motion


def test_empty_grippers_require_three_fresh_bilateral_full_open_samples(config):
    stream = arm_pose.PoseStream(config)
    assert not stream.both_open()
    append(stream, age=.5)
    append(stream, age=.1)
    append(stream, age=.05)
    assert not stream.both_open()
    append(stream)
    assert stream.both_open()
    for side in ('left', 'right'):
        append(stream, ZERO | {side: MOVED[side]})
        assert not stream.both_open()
        for _ in range(3):
            append(stream)
        assert stream.both_open()
    stream.error = 'offline'
    assert not stream.both_open()
    stream.error = None
    del stream.gripper_max['left']
    assert not stream.both_open()


@pytest.mark.parametrize('angles,expected', [
    ([0]*6, [56.127512, 0, 213.266268]),
    ([.3, 1, -.9, .4, .7, -.5], [184.12963373, 80.85445811, 345.39140638]),
])
def test_flange_matches_pyagxarm_piper_reference(angles, expected):
    points, rotation = arm_pose.forward(np.degrees(angles), [0, 0, 0])
    assert points[-1] == pytest.approx(expected, abs=1e-5)
    assert rotation.T @ rotation == pytest.approx(np.eye(3))


def test_lift_frame_gripper_and_motion_semantics(config):
    stream = arm_pose.PoseStream(config)
    append(stream, age=.35)
    first = stream.select(time.monotonic()-.35)
    assert first['tcp_spacing_mm'] == 612
    assert first['arms']['left']['tcp_mm'] == [200.6, 306, 225.9]
    assert first['arms']['left']['trend'] is None
    for side, (_, gap) in ZERO.items():
        f1, f2 = first['arms'][side]['geometry']['fingers']
        assert math.dist(f1[1], f2[1]) == pytest.approx(gap, abs=.11)
    append(stream, MOVED)
    pose = stream.select()
    assert pose['sample_span_ms'] == 2
    assert .3 <= pose['trend_window_s'] <= .45
    left, right = pose['arms'].values()
    assert {'raised', 'extended'} <= set(left['labels'])
    assert 'reaching_down' in right['labels']
    assert 'rising' in left['trend'] and 'descending' in right['trend']
    json.dumps(pose, allow_nan=False)


def test_camera_axis_and_near_head_do_not_imply_visibility(config):
    cfg = config['arm_pose']
    head = np.array(cfg['head_mm'])
    arms = dict(front=dict(tcp_mm=head+[321, 0, -383]), behind=dict(tcp_mm=head+[0, 0, 5]))
    view = arm_pose.head_view(cfg, arms)
    assert view['axis_xyz'] == pytest.approx([.6428, 0, -.766])
    assert len(view['corners_mm']) == 4
    assert arms['front']['tcp_in_head_frustum']
    assert not arms['behind']['tcp_in_head_frustum']
    near = arm_pose.describe(dict(cfg, head_mm=[200, 306, 234]), ZERO)
    assert 'near_head_camera' in near['arms']['left']['labels']
    missing = arm_pose.describe(dict(cfg, head_mm=None, head_angles_deg=None), ZERO)
    assert missing['head_view'] is None
    assert missing['arms']['left']['tcp_to_head_mm'] is None
    assert 'tcp_in_head_frustum' not in missing['arms']['right']


@pytest.mark.parametrize('change', [
    dict(base_spacing_mm=True), dict(left_tcp_mm=-1), dict(head_mm=[0, 0, float('nan')]),
    dict(head_angles_deg=[0, 105]), dict(head_intrinsics={'fx': 0}), dict(thresholds_mm={}),
])
def test_invalid_mount_calibration_rejected(config, change):
    with pytest.raises(ValueError):
        arm_pose.validate_geometry(config['arm_pose'] | change)


def test_task_can_request_text_render_or_time_matched_views(config):
    stream = arm_pose.PoseStream(config)
    frames = observation.Frames(config)
    task = monitoring.Task(config, frames, stream)
    def observe(**args):
        return task.query('observe_robot', args, lambda: False)
    with pytest.raises(HttpError, match='布尔'):
        observe(include_arm_state=1)
    append(stream, age=.7)
    with pytest.raises(HttpError, match='过期'):
        observe(include_arm_state=True)
    task._publish('test', 'ATTENTION')
    task.times[task.seq] -= .7
    append(stream, MOVED)
    old = observe(include_arm_state=True, event_id=task.seq)
    assert old['arm_state']['arms']['left']['gripper_mm'] == 69.51
    assert 'frames' not in old and 'geometry' not in old['arm_state']['arms']['left']
    with pytest.raises(HttpError, match='对应时刻'):
        observe(include_arm_render=True, event_id=task.seq, offset_s=-1)
    partial = observe(include_arm_state=True, cameras='head')
    assert partial['observation_error'] and partial['arm_state']['arms']['left']['gripper_mm'] == 45
    frames.update_health({name: True for name in frames.history})
    for name in frames.history:
        frames.received(name, b'fixture')
    assert [f['camera'] for f in observe()['frames']] == ['head']
    result = observe(cameras=','.join(frames.history), include_arm_render=True, include_arm_state=True)
    assert [f['camera'] for f in result['frames']] == [*frames.history, 'arm_skeleton']
    assert set(result['arm_state']['camera_skew_ms']) == set(frames.history)
    render = result['frames'][-1]
    assert render['received_at'] == result['arm_state']['received_at']
    with Image.open(BytesIO(base64.b64decode(render['jpeg']))) as image:
        assert image.size == (1200, 960) and image.format == 'JPEG'
        image.verify()
    task.close()


def test_wait_keeps_live_evidence_and_leaves_full_status_and_calibration_available(config):
    stream = arm_pose.PoseStream(config)
    task = monitoring.Task(config, observation.Frames(config), stream)
    try:
        task.policy = dict(goal='fixture', gripper=True, gripper_delta_mm=3)
        op = task.start(4)
        task.gripper('right', 44, 'measured')
        task.observer_errors['_timer'] = 'fixture'
        task.ended(dict(state='failed', error='fixture failure'))
        append(stream, MOVED)
        result = task.query('monitor_wait', dict(operation_id=op['operation_id'], include_arm_state=True), lambda: False)
        assert result['monitor_active'] and not {'monitor', 'recent', 'task_id'} & result.keys()
        assert result['observer_errors'] == {'_timer': 'fixture'}
        assert result['grippers']['right_measured']['mm'] == 44
        assert result['operation']['error'] == 'fixture failure'
        assert result['operation']['operation_id'] == op['operation_id']
        event = result['events'][0]
        assert event['kind'] == 'wam_ended' and 'operation_id' not in event
        assert 'task_id' not in event and event['level'] == 'CRITICAL'
        pose = result['arm_state']
        assert not {'head_mm', 'head_view', 'thresholds_mm'} & pose.keys()
        assert pose['arms']['right']['joints_deg'] == MOVED['right'][0]
        status = task.query('monitor_status', {}, lambda: False)
        assert status['monitor']['goal'] == 'fixture'
        assert status['recent'][-1] == dict(event, task_id=task.id, operation_id=op['operation_id'])
        full = task.query('observe_robot', dict(include_arm_state=True), lambda: False)
        assert full['arm_state']['head_mm'] and full['arm_state']['thresholds_mm']
    finally:
        task.close()


@pytest.mark.parametrize('failure', ['no_feedback', 'render'])
def test_wait_preserves_terminal_wam_event_when_pose_unavailable(config, monkeypatch, failure):
    stream = arm_pose.PoseStream(config)
    task = monitoring.Task(config, observation.Frames(config), stream)
    if failure == 'render':
        def fail(_):
            raise OSError('fixture')
        monkeypatch.setattr(monitoring, 'render_pose', fail)
        append(stream)
    op = task.start(1)
    task.ended(dict(state='succeeded'))
    result = task.query('monitor_wait', dict(operation_id=op['operation_id'], include_arm_render=True), lambda: False)
    assert result['operation']['state'] == 'succeeded'
    assert result['events'][0]['kind'] == 'wam_ended' and result['arm_pose_error']
    task.close()


@pytest.mark.parametrize('gap', [69510, 1000000])
def test_passive_feedback_and_console_generation(config, monkeypatch, gap):
    stream = arm_pose.PoseStream(config)
    def receive(devices, ids):
        assert ids == (0x2A5, 0x2A6, 0x2A7, 0x2A8)
        return nullcontext(ids)
    def read(ids, cancelled, timeout):
        stamp = time.time_ns()
        arm = {cid: (stamp, struct.pack('>ii', gap if cid == 0x2A8 else 1200, -3500)) for cid in ids}
        return dict(left=arm, right=arm), stamp, stamp
    monkeypatch.setattr(arm_pose, 'frame_stream', receive)
    monkeypatch.setattr(arm_pose, 'read_frames', read)
    console = Console({config['id']: config})
    console.phase, console.generation = 'connected', 3
    console.agent = SimpleNamespace(motion=SimpleNamespace(poses=stream))
    server = make_server(console, 0, '127.0.0.1').start()
    stream.start()
    try:
        deadline = time.monotonic()+2
        while stream.error == '等待双臂关节反馈':
            assert time.monotonic() < deadline
            time.sleep(.005)
        url = server.url+'/api/arms/pose?generation='
        with pytest.raises(HttpError, match='切换'):
            call('GET', url+'2')
        if gap == 69510:
            right = call('GET', url+'3')['arms']['right']
            assert right['joints_deg'] == [1.2, -3.5]*3 and right['gripper_mm'] == 69.51
        else:
            with pytest.raises(HttpError, match='超出有效范围'):
                call('GET', url+'3')
    finally:
        stream.close()
        server.stop()
    assert not stream.worker.is_alive() and not stream.history
