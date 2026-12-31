"""Local V11 with synthetic camera frames, no robot transports or audible output."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from steward.ego.real import drop_detection
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.drivers import arm_restore
from steward.ego.real.motion import Motion
from steward.net import HttpError

WAM = dict(prompt='test', max_chunks=1)
GRIP = dict(side='right', action='open')
HOLD = dict(state='failed', finish_reason='operator_stop',
            stop=dict(command_stream_stopped=True, electronic_estop_requested=False, hold_targets_mdeg=[0]*6))


def jpeg(y):
    image = np.full((720, 1280, 3), 80, np.uint8)
    cv2.circle(image, (450, 2*y), 24, (250, 240, 225), -1)
    return cv2.imencode('.jpg', image)[1].tobytes()


def inject(watch):
    watch.detected(('track', 55, 88), [(time.monotonic(), 20, np.zeros((360, 640, 3), np.uint8))])


def fake_camera(watch):
    watch.ready = True
    watch.last = time.monotonic()


@pytest.fixture
def rig(tmp_path):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    def unexpected(*a, **kw):
        pytest.fail('unexpected device connection')
    runtime = Motion(cfg, lambda *a: None, lift_origin_dir=tmp_path, arm_factory=unexpected,
                     lift_factory=unexpected, navigation_factory=unexpected, timed_move_factory=unexpected)
    runtime.drop_enabled = True
    alarms = []
    runtime.alarm_light = SimpleNamespace(automatic=lambda mode: None, close=lambda: None,
                                          request=lambda mode, cancelled: alarms.append(mode))
    runtime.begin()
    task = runtime.task
    try:
        yield runtime, task.drops, alarms
    finally:
        runtime.close()
        assert all(not worker.is_alive() for worker in task.workers)


def test_v11_wakes_waiter_requests_finish_and_retains_review_frames(rig, monkeypatch):
    motion, watch, alarms = rig
    counter = 0
    def camera(y):
        nonlocal counter
        counter += 3
        data = jpeg(y)
        now = time.monotonic()
        motion.frames.update_health({'third': True}, third_status=dict(frame_id=counter, age_ms=0, fps=30))
        watch.offer(data, counter, now)
        with watch.task.cv:
            assert watch.task.cv.wait_for(lambda: watch.sequence == counter, 1)
    for _ in range(6):
        camera(60)
    def driver(tool, args, target, cancelled, stop, task):
        assert task.finish.wait(4) and not cancelled()
        return dict(state='succeeded', stop=dict(command_stream_stopped=True))
    monkeypatch.setattr(motion, '_run_driver', driver)
    op = motion.monitor('wam_start', WAM)
    with ThreadPoolExecutor() as pool:
        wait = pool.submit(motion.monitor, 'monitor_wait', dict(operation_id=op['operation_id'], timeout_s=3))
        for y in (60, 70, 95, 125, 165):
            camera(y)
        result = wait.result(1)
    event = next(e for e in result['events'] if e['kind'] == 'object_dropped')
    assert event['level'] == 'CRITICAL'
    assert motion.done.wait(1)
    assert motion.last_result['state'] == 'paused' and not alarms
    with pytest.raises(HttpError, match='detect_drops'):
        motion.execute('control_gripper', GRIP)
    motion.frames.update_health({'head': True, 'right_wrist': True})
    for camera_id in ('head', 'right_wrist'):
        motion.frames.received(camera_id, jpeg(180))
    live = motion.monitor('detect_drops', dict(live=True))
    assert live['operation']['state'] == 'paused' and live['operation_id'] == op['operation_id']
    assert 'observation_error' in live
    assert [frame['camera'] for frame in live['frames']] == ['head', 'right_wrist']
    evidence = motion.monitor('detect_drops', dict(event_id=event['id']))
    assert len(evidence['frames']) == 5 and not evidence['detector']['review_event_id']
    assert all(f['jpeg'] and f['camera'] == 'third' for f in evidence['frames'])
    assert motion.monitor('wam_status', dict(operation_id=op['operation_id']))['state'] == 'paused'
    motion.stop()
    motion.begin()
    with pytest.raises(HttpError, match='近期记录'):
        motion.monitor('detect_drops', dict(event_id=event['id']))


@pytest.mark.parametrize('bad', [True, False])
def test_drop_holds_arm_skips_followups_and_allows_new_request_after_review(rig, monkeypatch, bad):
    motion, watch, alarms = rig
    fake_camera(watch)
    monkeypatch.setattr(arm_restore, 'load', lambda *a: {})
    calls = []
    class Arm:
        def execute(self, tool, args, *, operator_stop, target):
            calls.append(tool)
            if len(calls) > 1:
                assert not operator_stop.is_set()
                return dict(state='succeeded', arrival_confirmed=True)
            inject(watch)
            assert operator_stop.is_set()
            return dict(HOLD, stop=dict(HOLD['stop'], error='hold failed')) if bad else HOLD
        def close(self):
            pass
    motion.arm_factory = lambda *_: Arm()
    motion.composites = {'test': [[('load_arms_position', dict(name='test', follow_gripper=False))],
                                  [('control_gripper', GRIP)], [('arms_zero', {})]]}
    result = motion.execute('run_composite_skill', dict(name='test'))
    assert calls == ['load_arms_position'] and not alarms
    assert result['state'] == ('failed' if bad else 'paused')
    assert motion.last_result == result
    args = dict(name='左臂观察采集框', follow_gripper=False)
    with pytest.raises(HttpError, match='detect_drops'):
        motion.execute('load_arms_position', args)
    motion.monitor('detect_drops', {})
    assert calls == ['load_arms_position']
    fake_camera(watch)
    assert motion.execute('load_arms_position', args)['state'] == 'succeeded'
    assert calls == ['load_arms_position', 'load_arms_position']
    assert not motion.operator_stop.is_set() and not motion.cancel.is_set()


@pytest.mark.parametrize('tool,args', [
    ('arms_zero', dict(timeout_s=30)),
    ('lift_move', dict(action='height', height_mm=150, timeout_s=10)),
    ('move_for_duration', dict(direction='backward', duration_s=1)),
    ('navigate_to_pose', dict(x=0, y=0, heading_deg=0, map_name='test', timeout_s=30,
                              position_tolerance_m=.05, heading_tolerance_deg=5)),
])
def test_empty_move_neither_waits_nor_alarms_but_next_wam_requires_camera(rig, monkeypatch, tool, args):
    motion, watch, alarms = rig
    watch.task.poses = SimpleNamespace(both_open=lambda: True)
    monkeypatch.setattr(drop_detection, 'MAX_GAP', .02)
    def driver(*args, **kwargs):
        assert watch.armed and not watch.interrupt.wait(.15)
        return dict(state='succeeded')
    monkeypatch.setattr(motion, '_run_driver', driver)
    assert motion.execute(tool, args)['state'] == 'succeeded'
    assert watch.required_since is None and not alarms
    with pytest.raises(HttpError, match='drop_detector_unavailable'):
        motion.monitor('wam_start', WAM)
    assert alarms == ['attention']


def test_blind_empty_motion_still_pauses_on_candidate_and_needs_review(rig, monkeypatch):
    motion, watch, alarms = rig
    watch.task.poses = SimpleNamespace(both_open=lambda: True)
    def driver(*args, **kwargs):
        inject(watch)
        return dict(state='succeeded')
    monkeypatch.setattr(motion, '_run_driver', driver)
    assert motion.execute('arms_zero', dict(timeout_s=30))['finish_reason'] == 'object_dropped'
    with pytest.raises(HttpError, match='detect_drops'):
        motion.execute('arms_zero', dict(timeout_s=30))
    assert not alarms


def test_lost_open_feedback_restores_protection_during_empty_travel(rig, monkeypatch):
    motion, watch, alarms = rig
    watch.task.poses = SimpleNamespace(both_open=lambda: True)
    monkeypatch.setattr(drop_detection, 'MAX_GAP', .02)
    def driver(*args, **kwargs):
        watch.task.poses.both_open = lambda: False
        assert watch.interrupt.wait(1)
        return dict(state='succeeded')
    monkeypatch.setattr(motion, '_run_driver', driver)
    result = motion.execute('move_for_duration', dict(direction='backward', duration_s=2))
    assert result['finish_reason'] == 'drop_detector_unavailable' and alarms == ['attention']


@pytest.mark.parametrize('opened,tool,args', [
    (True, 'run_composite_skill', dict(name='test')),
    (False, 'move_for_duration', dict(direction='backward', duration_s=2.5)),
    (False, 'arms_zero', dict(timeout_s=30)),
])
def test_unloading_and_possible_cargo_still_require_detector(rig, monkeypatch, opened, tool, args):
    motion, watch, alarms = rig
    monkeypatch.setattr(drop_detection, 'MAX_GAP', .02)
    motion.composites = {'test': [[('control_gripper', GRIP)]]}
    watch.task.poses = SimpleNamespace(both_open=lambda: opened)
    with pytest.raises(HttpError, match='drop_detector_unavailable'):
        motion.execute(tool, args)
    assert alarms == ['attention']


def test_open_command_needs_feedback_before_relaxing_between_actions(rig, monkeypatch):
    motion, watch, alarms = rig
    fake_camera(watch)
    watch.task.poses = SimpleNamespace(both_open=lambda: False)
    monkeypatch.setattr(motion, '_run_driver', lambda *a: dict(state='succeeded'))
    motion.execute('control_gripper', GRIP)
    assert watch.status()['required']
    watch.task.poses.both_open = lambda: True
    deadline = time.monotonic() + 1
    while watch.status()['required'] and time.monotonic() < deadline:
        time.sleep(.01)
    assert not watch.status()['required'] and not alarms
    fake_camera(watch)
    motion.execute('control_gripper', dict(side='right', action='close'))
    assert watch.status()['required']


def test_blind_at_start_refuses_motion_alarms_once_keeps_queries(rig, monkeypatch):
    motion, watch, alarms = rig
    monkeypatch.setattr(drop_detection, 'MAX_GAP', .02)
    for _ in range(2):
        with pytest.raises(HttpError, match='本轮禁止运动'):
            motion.monitor('wam_start', WAM)
    assert alarms == ['attention'] and not motion.active
    assert motion.monitor('detect_drops', {})['detector']['state'] == 'unavailable'
    assert motion.monitor('monitor_status', {})['recent'][-1]['kind'] == 'drop_detector_unavailable'


def test_stale_camera_interrupts_blocking_wam_and_blocks_further_motion(rig, monkeypatch):
    motion, watch, alarms = rig
    fake_camera(watch)
    monkeypatch.setattr(drop_detection, 'MAX_GAP', .2)
    class Arm:
        def execute(self, tool, args, *, finish, progress, operator_stop):
            assert finish.wait(1) and not operator_stop.is_set()
            return dict(state='succeeded', stop=dict(command_stream_stopped=True))
        def close(self):
            pass
    motion.arm_factory = lambda *_: Arm()
    result = motion.execute('wam_operate', WAM)
    assert result['finish_reason'] == 'drop_detector_unavailable' and result['state'] == 'paused'
    assert alarms == ['attention']
    fake_camera(watch)
    with pytest.raises(HttpError, match='本轮禁止运动'):
        motion.execute('control_gripper', GRIP)


@pytest.mark.parametrize('ack', [True, False])
def test_held_retreat_stops_at_detection_and_requires_stop_write(rig, ack):
    motion, watch, alarms = rig
    fake_camera(watch)
    class Jog:
        def __init__(self, cfg, cancelled):
            self.cancelled = cancelled
        def move(self, args):
            inject(watch)
            assert self.cancelled()
            raise InterruptedError('interrupted')
        def stop(self):
            return dict(requested=True, write_acknowledged=ack)
        def close(self):
            pass
    motion.timed_move_factory = Jog
    result = motion.execute('move_for_duration', dict(direction='backward', duration_s=2.5))
    assert result['state'] == ('paused' if ack else 'failed')
    assert motion.last_result == result
    assert not alarms


@pytest.mark.parametrize('side', ['right', 'left'])
def test_live_review_only_acknowledges_after_reading_current_views(rig, side):
    motion, watch, _ = rig
    watch.task.start(4, arm=side)
    fake_camera(watch)
    with watch.task.cv:
        watch.admit()
    inject(watch)
    event_id = watch.unread
    with pytest.raises(HttpError, match='布尔'):
        motion.monitor('detect_drops', dict(live='true'))
    with pytest.raises(HttpError, match='画面'):
        motion.monitor('detect_drops', dict(live=True))
    assert watch.unread == event_id
    cameras = ['third', 'head', side + '_wrist']
    motion.frames.update_health(dict.fromkeys(cameras, True))
    for camera in cameras:
        motion.frames.received(camera, jpeg(110))
    watch.task.poses = SimpleNamespace(joint_motion=lambda: {'samples': 5})
    report = motion.monitor('detect_drops', dict(live=True))
    assert report['joint_motion'] == {'samples': 5}
    assert report['event_id'] == event_id and watch.unread is None
    assert [f['camera'] for f in report['frames']] == cameras
    assert all(f['kind'] == 'current' and f['jpeg'] for f in report['frames'])
    assert watch.interrupt.is_set()
    assert motion.monitor('detect_drops', dict(event_id=event_id))['frames'][0]['kind'] == 'drop_history'


def test_review_of_older_drop_does_not_clear_later_one_or_get_lost_on_policy_update(rig):
    motion, watch, _ = rig
    fake_camera(watch)
    with watch.task.cv:
        watch.admit()
    inject(watch)
    first = watch.unread
    inject(watch)
    second = watch.unread
    motion.monitor('monitor_manage', dict(action='start', goal='test', gripper=False))
    motion.monitor('monitor_manage', dict(action='stop'))
    assert motion.monitor('monitor_wait', dict(timeout_s=.1))['events'][0]['id'] == second
    assert motion.monitor('detect_drops', dict(event_id=first))['detector']['review_event_id'] == second
    assert motion.monitor('detect_drops', {})['event_id'] == second
    assert watch.unread is None


@pytest.mark.parametrize('fault_bits', [0, 4])
def test_parallel_release_holds_both_branches_before_opening(rig, monkeypatch, fault_bits):
    from steward.ego.real.drivers.lift import LiftInterrupted

    motion, watch, alarms = rig
    fake_camera(watch)
    monkeypatch.setattr(arm_restore, 'load', lambda *a: {})
    moving = threading.Event()
    calls = []

    class Lift:
        def __init__(self, *args, cancelled, **kwargs):
            self.cancelled = cancelled

        def set_height(self, *args, **kwargs):
            moving.set()
            assert watch.interrupt.wait(1) and self.cancelled()
            raise LiftInterrupted('运动已停止')

        def stop(self):
            calls.append('lift_stop')
            return dict(speed_rpm=0, current=1., fault_bits=fault_bits, up_limit=False, down_limit=False)

        def close(self):
            pass

    class Arm:
        def execute(self, tool, args, *, operator_stop, **kwargs):
            calls.append(tool)
            assert moving.wait(1)
            inject(watch)
            assert operator_stop.is_set()
            return HOLD

        def close(self):
            pass

    motion.lift_factory = Lift
    motion.arm_factory = lambda *_: Arm()
    motion.composites = {'place': [
        [('lift_move', dict(action='height', height_mm=150, timeout_s=30, speed_rpm=900)),
         ('load_arms_position', dict(name='test', follow_gripper=False))],
        [('control_gripper', GRIP)], [('arms_zero', {})]]}
    result = motion.execute('run_composite_skill', dict(name='place'))
    assert calls == ['load_arms_position', 'lift_stop'] and not alarms
    assert result['state'] == ('failed' if fault_bits else 'paused')
    assert motion.last_result == result


def test_pre_motion_hits_do_not_suppress_first_drop_and_frozen_ids_do_not_refresh():
    from steward.ego.real.drop_detection.engine import Engine

    detector = Engine()
    for seq, y in enumerate((60, 70, 95, 125, 165, 165, 165, 165)):
        assert not detector.sample([(seq * .1, seq, jpeg(y))], armed=False)
    hits = [detector.sample([(seq * .1, seq, jpeg(y))])
            for seq, y in enumerate((60, 70, 95, 125, 165), start=8)]
    assert any(hits)
    last = detector.last
    detector.sample([(1.3, 12, jpeg(170))])
    assert detector.last == last


def test_burst_review_uses_actual_original_frames():
    import av
    from steward.ego.real.drop_detection.engine import Engine

    engine = Engine()
    batch = []
    for i, ms in enumerate((0, 33, 66, 99, 370, 371, 372, 373, 374, 375, 376, 377, 378)):
        image = cv2.imdecode(np.frombuffer(jpeg(60 + 7*i), np.uint8), cv2.IMREAD_COLOR)
        batch.append((ms/1000, i, av.VideoFrame.from_ndarray(image, format='bgr24')))
    hit, frames = engine.sample(batch)
    assert hit[0] == 'burst'
    assert [frame[1] for frame in frames] == [0, 3, 6, 9, 12]


def test_jittered_snapshot_pairs_fill_a_complete_window(rig):
    motion, watch, alarms = rig
    jpeg_frame = jpeg(60)
    now = time.monotonic()
    motion.frames.update_health({'third': True}, third_status=dict(frame_id=5, age_ms=0, fps=30))
    with watch.lock:
        for seq in range(1, 6):
            watch.batch.append((now - (5 - seq)*.08, seq, jpeg_frame))
    watch.require()
    assert watch.source == 'snapshot' and watch.sequence == 5 and not alarms


def test_invalid_camera_input_only_sounds_alarm_on_motion_request(rig):
    motion, watch, alarms = rig
    motion.frames.update_health({'third': True}, third_status=dict(frame_id=1, age_ms=0, fps=30))
    watch.offer(cv2.imencode('.jpg', np.zeros((120, 160, 3), np.uint8))[1].tobytes(), 1, time.monotonic())
    with watch.task.cv:
        assert watch.task.cv.wait_for(lambda: watch.start_error, 1)
    assert motion.monitor('detect_drops', {})['detector']['state'] == 'unavailable'
    assert not alarms
    with pytest.raises(HttpError, match='drop_detector_unavailable'):
        motion.execute('control_gripper', GRIP)
    assert alarms == ['attention']


def test_fresh_frame_and_window_have_independent_deadlines(rig):
    _, watch, _ = rig
    with watch.task.cv:
        watch.required_since = 100.
        assert watch._timeout(107.99) is None
        assert '8 秒无可用新帧' in watch._timeout(108.)
        watch.last = 107.99
        assert watch._timeout(109.99) is None
        assert '10 秒未形成完整' in watch._timeout(110.)
        watch.last_window = watch.last = 109.9
        assert watch._timeout(110.) is None
        watch.required_since = None


def test_recovering_snapshot_stream_keeps_motion_alive_but_new_motion_waits(rig):
    motion, watch, alarms = rig
    fake_camera(watch)
    watch.require()
    with watch.task.cv:
        watch.admit()
        watch.last = time.monotonic() - 6.5
        watch.last_window = watch.required_since = time.monotonic() - 7.0
    data = jpeg(60)
    motion.frames.update_health({'third': True}, third_status=dict(frame_id=5, age_ms=0, fps=30))
    now = time.monotonic()
    with watch.lock:
        for i in range(1, 5):
            watch.batch.append((now - (4 - i) * .08, i, data))
    with watch.task.cv:
        assert watch.task.cv.wait_for(lambda: watch.sequence == 4, 1)
        assert watch.last == now and watch.last_window < now - 6
        assert not watch.fresh() and not watch.interrupt.is_set()
        with pytest.raises(HttpError, match='未就绪'):
            watch.admit()
    watch.offer(data, 5, time.monotonic())
    watch.require()
    assert watch.last_window == watch.last and watch.fresh() and not alarms


def test_continuous_partial_windows_still_interrupt_and_alert_once(rig):
    motion, watch, alarms = rig
    fake_camera(watch)
    watch.require()
    with watch.task.cv:
        watch.admit()
        watch.ready = False
        watch.last_window = watch.required_since = time.monotonic() - 10.1
        watch.last = time.monotonic()
    assert watch.interrupt.wait(1)
    with pytest.raises(HttpError, match='未形成完整'):
        motion.execute('control_gripper', GRIP)
    assert alarms == ['attention'] and not motion.active


def test_fallback_does_not_regress_to_delayed_rtsp_frame():
    from steward.ego.real.drop_detection.engine import Engine
    engine = Engine()
    engine.sample([(1., 50, jpeg(60))])
    engine.sample([(1.1, 49, object())])
    assert engine.last == (1., 50, True) and len(engine.history) == 1


@pytest.mark.parametrize('damaged', [b'bad frame', SimpleNamespace(is_corrupt=True)])
def test_corrupt_input_does_not_refresh_clock_or_poison_next_window(damaged):
    from steward.ego.real.drop_detection.engine import Engine
    engine = Engine()
    frame = jpeg(60)
    engine.sample([(1., 50, frame)])
    engine.sample([(1.1, 51, damaged)])
    assert engine.last == (1., 50, True) and not engine.history
    for i in range(5):
        engine.sample([(1.2 + .1*i, 52+i, frame)])
    assert len(engine.history) == 5 and engine.last[1] == 56
