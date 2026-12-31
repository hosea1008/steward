"""Task supervision with synthetic feedback, local HTTP fixtures and no robot connections."""
from contextlib import contextmanager
import json
import threading
import time

import pytest

from steward.ego.real import arm_pose, observation
from steward.ego.real.console import service
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.server import make_server
from steward.ego.real.monitoring import Task, _ArmReturn
from steward.ego.real.motion import Motion
from steward.net import HttpError, JsonServer, call

WAM = dict(prompt='fixture', max_chunks=4)
POLICY = dict(action='start', goal='fixture', gripper=False)


def config():
    return load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']


def wait_for(check):
    deadline = time.monotonic() + 3
    while not check():
        assert time.monotonic() < deadline
        time.sleep(.01)


@contextmanager
def task_fixture():
    cfg = config()
    task = Task(cfg, observation.Frames(cfg))
    try:
        yield task
    finally:
        task.close()
        assert not any(w.is_alive() for w in task.workers)


@pytest.fixture
def camera_clock(monkeypatch):
    from types import SimpleNamespace
    from steward.ego.real import monitoring

    clock = SimpleNamespace(now=1000.)
    clock.monotonic = lambda: clock.now
    clock.time = lambda: clock.now + 5000
    monkeypatch.setattr(observation, 'time', clock)
    monkeypatch.setattr(monitoring, 'time', clock)
    return clock


def test_camera_history_survives_chunk_events_and_replays_both_tools_without_recording(camera_clock, monkeypatch):
    import base64

    monkeypatch.setattr(observation, 'providers', lambda: ['deepseek'])
    analyzed = []

    def analyze(provider, goal, frames, *unused):
        analyzed.extend(frames)
        return dict(status='normal')

    monkeypatch.setattr(observation, 'analyze', analyze)
    with task_fixture() as task:
        cameras = list(task.frames.history)
        for i in range(1301):
            camera_clock.now = 1000 + i/10
            for cam in cameras:
                task.frames.received(cam, f'{cam}-{i}'.encode())
            if i == 1110:
                task._publish('wam_ended', 'DECISION_REQUIRED')
                event_id = task.seq
            elif i > 1110:
                task._publish('fixture', 'PROGRESS')
        task.frames.update_health(dict.fromkeys(cameras, True))
        assert event_id not in [e['id'] for e in task.events]
        assert all(len(history) == 1201 for history in task.frames.history.values())
        caps = task.query('monitor_capabilities', {}, lambda: False)
        assert 'third' in caps['cameras']
        assert caps['camera_history_s'] == 120
        assert caps['lookback_ranges'] == {cam: dict(oldest_s=120, newest_s=0) for cam in cameras}

        def observe(**args):
            return task.query('observe_robot', dict(cameras=','.join(cameras), **args), lambda: False)['frames']

        for offset in (-10, -5, -3, 0, 5):
            by_event = observe(event_id=event_id, offset_s=offset)
            assert by_event == observe(lookback_s=19-offset)
            assert [base64.b64decode(f['jpeg']) for f in by_event] == [
                f'{cam}-{1110+offset*10}'.encode() for cam in cameras]
        assert observe(lookback_s=120)[0]['age_s'] == 120
        assert observe(lookback_s=0) == observe()
        for target in (dict(event_id=event_id, offset_s=-10), dict(lookback_s=29)):
            result = task.query('analyze_scene', dict(provider='deepseek', goal='fixture', cameras='third', **target), lambda: False)
            assert result['frames'][0]['age_s'] == 29
        assert [base64.b64decode(f['jpeg']) for f in analyzed] == [b'third-1010']*2


def test_third_camera_rejects_transport_backlog_even_when_source_is_live(camera_clock):
    frames = observation.Frames(config())
    frames.update_health({'third': True}, third_status=dict(frame_id=100, fps=30, age_ms=20))
    camera_clock.now += .2
    assert not frames.received('third', b'old stream', sequence=80)
    assert not frames.received('third', b'slow snapshot', requested_at=camera_clock.now-.6)
    with pytest.raises(HttpError, match='延迟'):
        frames.select(['third'])
    assert frames.select(['third'], camera_clock.now-.6)[0]['age_s'] == .6
    assert frames.received('third', b'live stream', sequence=103)
    assert frames.select(['third'])[0]['estimated_delay_s'] == .12
    camera_clock.now += .4
    with pytest.raises(HttpError, match='延迟'):
        frames.select(['third'])
    assert frames.received('third', b'fresh snapshot', requested_at=camera_clock.now-.03)
    assert frames.select(['third'])[0]['estimated_delay_s'] == .03


def test_external_health_and_session_changes_are_independent_of_onboard_views(camera_clock):
    with task_fixture() as task:
        frames = task.frames
        frames.update_health({'third': True})
        camera_clock.now += frames.stale + 1
        frames.update_health({'head': True})
        frames.received('head', b'onboard')
        frames.received('third', b'external')
        with pytest.raises(HttpError, match='过期'):
            frames.select(['third'])
        frames.update_health({'third': True})
        assert [f['camera'] for f in frames.select(['head', 'third'])] == ['head', 'third']
        assert [f['camera'] for f in task.query('observe_robot', {}, lambda: False)['frames']] == ['head']
        task.policy = dict(gripper=False)
        op = task.start(20)['operation_id']
        for live in (True, False):
            frames.update_health({'third': live})
            task._publish('inspection_due', 'ATTENTION')
            result = task.query('monitor_wait', dict(operation_id=op, cameras='head,third'), lambda: False)
            assert [f['camera'] for f in result['frames']] == (['head', 'third'] if live else ['head'])
            assert ('observation_error' in result) is not live
        frames.new_session()
        assert frames.ranges()['third'] is None and frames.ranges()['head'] is not None
        cfg = config()
        cfg.pop('third_camera')
        assert 'third' not in observation.Frames(cfg).history


def test_wait_bridges_grasp_and_terminal_gaps_only_within_current_operation(camera_clock):
    with task_fixture() as task:
        cameras = ['head', 'right_wrist']
        task.policy = dict(gripper=True, gripper_delta_mm=3)
        def feed(first, last):
            for i in range(first, last+1):
                camera_clock.now = 1000 + i/10
                for camera in cameras:
                    task.frames.received(camera, f'{camera}-{i}'.encode())
            task.frames.update_health(dict.fromkeys(cameras, True))

        def wait(identifier, views='head,right_wrist'):
            return task.query('monitor_wait', dict(operation_id=identifier, cameras=views), lambda: False)

        feed(0, 20)
        op = task.start(20)['operation_id']
        feed(21, 40)
        task._publish('inspection_due', 'ATTENTION')
        assert [f['camera'] for f in wait(op)['frames']] == cameras
        task.gripper('right', 70, 'measured')
        task.gripper('right', 4, 'measured')
        feed(41, 86)
        frames = wait(op)['frames']
        assert [f['age_s'] for f in frames] == [4.1, 2.3, .5, 0, 0]
        assert [f['kind'] for f in frames] == ['history']*3 + ['current']*2
        assert [f['camera'] for f in frames] == ['head']*4 + ['right_wrist']
        assert len(task.query('observe_robot', dict(cameras=','.join(cameras)), lambda: False)['frames']) == 2

        feed(87, 101)
        task._publish('inspection_due', 'ATTENTION')
        assert len(wait(op, 'right_wrist')['frames']) == 1
        feed(102, 126)
        task.ended(dict(state='succeeded'))
        result = wait(op)
        assert result['reason'] == 'ended'
        assert [f['age_s'] for f in result['frames']] == [3.5, 2, .5, 0, 0]
        assert len(wait(op)['frames']) == 2

        retry = task.start(20)['operation_id']
        feed(127, 146)
        task._publish('inspection_due', 'ATTENTION')
        assert len(wait(retry)['frames']) == 2
        feed(147, 166)
        task.ended(dict(state='succeeded'))
        assert [f['age_s'] for f in wait(retry)['frames']] == [1.5, 1, .5, 0, 0]


def test_wait_skips_gaps_and_duplicates_without_replacing_live_views(camera_clock):
    with task_fixture() as task:
        op = task.start(20)
        for delay, image in [(0, b'old'), (1, b'old'), (10.5, b'live'), (14, b'middle'),
                             (17.5, b'middle'), (18, b'live')]:
            camera_clock.now = 1000 + delay
            task.frames.received('head', image)
        task.frames.update_health({'head': True})
        task.ended(dict(state='succeeded'))
        args = dict(operation_id=op['operation_id'], cameras='head')
        result = task.query('monitor_wait', args, lambda: False)
        assert [f['age_s'] for f in result['frames']] == [4, 0]
        camera_clock.now += 2
        task.frames.received('head', b'fresh')
        result = task.query('monitor_wait', args, lambda: False)
        assert [f['age_s'] for f in result['frames']] == [0]
        assert result['reason'] == 'ended'


def test_history_reports_bounds_gaps_expiry_and_invalid_requests(camera_clock):
    with task_fixture() as task:
        def observe(**args):
            return task.query('observe_robot', args, lambda: False)
        task._publish('fixture', 'PROGRESS')
        event_id = task.seq
        assert task.frames.ranges()['head'] is None
        with pytest.raises(HttpError, match='暂无可回看'):
            observe(lookback_s=1)
        task.frames.received('head', b'first')
        camera_clock.now += 3
        task.frames.received('head', b'next')
        task.frames.update_health({'head': True})
        for args in (dict(lookback_s=-1), dict(lookback_s=121), dict(lookback_s=True),
                     dict(lookback_s=0, event_id=event_id), dict(lookback_s=1, offset_s=-1),
                     dict(event_id=event_id, offset_s=-121), dict(event_id=event_id, offset_s=6),
                     dict(offset_s=-1)):
            with pytest.raises(HttpError) as error:
                observe(**args)
            assert error.value.status == 400
        with pytest.raises(HttpError, match='尚未到达'):
            observe(event_id=event_id, offset_s=4)
        with pytest.raises(HttpError, match='超出缓存.*0.00–3.00 秒前'):
            observe(lookback_s=29)
        with pytest.raises(HttpError, match='超出缓存.*0.00–3.00 秒前.*双臂姿态采集未启用'):
            observe(lookback_s=29, cameras='head', include_arm_state=True)
        with pytest.raises(HttpError, match='目标时刻缺帧'):
            observe(lookback_s=1.5)
        camera_clock.now += 118
        task.frames.received('head', b'now')
        task.frames.update_health({'head': True})
        assert len(task.frames.history['head']) == 2
        with pytest.raises(HttpError, match='超出缓存.*118.00 秒前'):
            observe(event_id=event_id)
        camera_clock.now += 121
        task._publish('fixture', 'PROGRESS')
        assert task.frames.ranges()['head'] is None
        with pytest.raises(HttpError, match='事件已过期.*lookback_s'):
            observe(event_id=event_id)


def _arm_sample(labels, angle=0):
    return dict(labels=labels, forward_mm=180, elevation_deg=angle, gripper_mm=3.4,
                joints_deg=[0, 20, -20, 0, 0, 0])


def test_arm_return_excludes_zero_and_unraised_oblique_poses_without_consuming_the_reach():
    detector = _ArmReturn(10)
    zero = arm_pose.posture(config()['arm_pose'], 'right', ([0] * 6, 80))
    assert 'retracted' in zero['labels'] and abs(zero['elevation_deg']) <= 10
    assert not detector.update(10.1, _arm_sample(['extended']))
    level = _arm_sample(['retracted'], 10)
    assert not detector.update(10.2, level)
    assert not detector.update(10.4, zero)
    assert not detector.update(10.5, level)
    assert not detector.update(10.7, zero)
    assert not detector.update(10.96, dict(zero, joints_deg=[-1, 1, 0, 0, 0, 0]))
    assert not detector.update(11.1, _arm_sample(['retracted'], 20))
    assert not detector.update(11.36, _arm_sample(['retracted'], -20))
    assert not detector.update(11.5, level)
    assert detector.update(11.76, level)


@pytest.mark.parametrize('extra,angle', [([], 0), (['pointing_down'], -35), (['pointing_up'], 40)])
def test_large_return_requires_continuous_height_regardless_of_wrist_pitch(extra, angle):
    detector = _ArmReturn(10, require_raised=True)
    low = _arm_sample(['retracted', *extra], angle)
    high = _arm_sample(['retracted', 'raised', *extra], angle)
    assert not detector.update(10.1, _arm_sample(['extended', 'raised']))
    assert not detector.update(10.2, low)
    assert not detector.update(10.46, low)
    assert not detector.update(10.5, high)
    assert not detector.update(10.7, low)
    assert not detector.update(10.8, high)
    assert not detector.update(11, high)
    assert detector.update(11.06, high)
    assert not detector.update(11.34, high)


def test_arm_return_requires_a_reach_and_fresh_sustained_samples():
    detector = _ArmReturn(10)
    down = _arm_sample(['retracted', 'pointing_down'], -36)
    extended = _arm_sample(['extended'])
    assert not detector.update(9, extended)
    assert not detector.update(10.1, down)
    assert not detector.update(10.36, down)
    assert not detector.update(10.4, extended)
    assert not detector.update(10.5, down)
    assert not detector.update(10.6, _arm_sample(['raised']))
    assert not detector.update(10.8, down)
    assert not detector.update(10.8, down)
    assert not detector.update(11.3, down)
    assert detector.update(11.55, down)
    assert not detector.update(11.7, _arm_sample([]))
    assert not detector.update(11.8, down)
    assert not detector.update(12.07, down)
    assert not detector.update(12.1, extended)
    assert not detector.update(12.2, _arm_sample(['retracted', 'raised'], 20))
    assert detector.update(12.46, _arm_sample(['retracted', 'pointing_up'], 40))
    assert not detector.update(12.72, down)


@pytest.mark.parametrize('labels,angle,kind', [
    (['retracted', 'pointing_down'], -36, 'right_arm_retracted_down'),
    (['retracted'], 0, 'right_arm_retracted'),
    (['retracted', 'raised'], 20, 'right_arm_retracted'),
    (['retracted', 'pointing_up'], 40, 'right_arm_retracted'),
])
@pytest.mark.parametrize('side', ['left', 'right'])
def test_active_arm_return_wakes_camera_wait_after_feedback_recovers_without_stopping_wam(labels, angle, kind, side):
    kind = kind.replace('right', side)
    wrist = side + '_wrist'
    with task_fixture() as task:
        def query(tool, **args):
            return task.query(tool, args, lambda: False)

        assert kind not in query('monitor_capabilities')['triggers']

        class Poses:
            def __init__(self):
                self.frames = []

            def select(self):
                if not self.frames:
                    raise HttpError(503, 'fixture stale pose')
                return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

        task.poses = Poses()
        assert kind in query('monitor_capabilities')['triggers']
        task.manage(dict(POLICY, wake_attention=False, interval_s=60))
        op = task.start(4, arm=side)
        args = dict(operation_id=op['operation_id'], timeout_s=2)
        error = query('monitor_wait', **args)
        assert error['events'][0]['kind'] == 'observer_unavailable'
        assert f'_{side}_arm' in error['observer_errors']
        with task.cv:
            start = time.time()
            for delta, sample in [(0, ['extended']), (.1, labels), (.36, labels)]:
                arms = {other: _arm_sample(['retracted']) for other in ('left', 'right')}
                arms[side] = _arm_sample(sample, angle)
                task.poses.frames.append(dict(received_at=start+delta, arms=arms))
            task.frames.update_health({'head': True, wrist: True})
            for cam in ('head', wrist):
                task.frames.received(cam, b'image')
        result = query('monitor_wait', **args, cameras='head,' + wrist)
        assert [f['camera'] for f in result['frames']] == ['head', wrist]
        assert 'observer_errors' not in result and result['reason'] == 'event'
        event, = result['events']
        assert event['side'] == side and event['kind'] == kind and event['level'] == 'DECISION_REQUIRED'
        assert event['elevation_deg'] == angle
        assert event['gripper_mm'] == 3.4 and result['operation']['state'] == 'running'
        assert not task.finish.is_set() and not task.cancel.is_set()
        assert query('monitor_wait', **(args | {'timeout_s': .15}))['reason'] == 'timeout'
        task.ended(dict(state='succeeded'))
        retry = task.start(4)
        assert query('monitor_wait', operation_id=retry['operation_id'], timeout_s=.15)['reason'] == 'timeout'
        task.manage(dict(action='stop'))
        wait_for(lambda: not any(w.is_alive() for w in task.workers))


def test_event_wait_deduplicates_gripper_travel_and_reads_historical_images(monkeypatch):
    with task_fixture() as task:
        monkeypatch.setattr(task, '_grippers', lambda *unused: None)
        task.manage(dict(POLICY, gripper=True))
        task.frames.update_health({'head': True})
        task.frames.received('head', b'event')
        task.gripper('right', 58, 'measured')
        task.gripper('right', 56, 'measured')
        assert not task.pending
        task.gripper('right', 54, 'measured')
        task.gripper('right', 45, 'measured')
        task.gripper('right', 41, 'commanded')
        task.gripper('right', 46, 'commanded')
        result = task.wait({}, lambda: False)
        assert [e['kind'] for e in result['events']] == ['gripper_closing', 'gripper_opening']
        assert result['grippers']['right_measured']['mm'] == 45
        assert not task.pending
        time.sleep(.02)
        task.frames.received('head', b'current')
        args = {'event_id': result['events'][0]['id']}
        assert task.query('observe_robot', args, lambda: False)['frames'][0]['jpeg'] == 'ZXZlbnQ='
        assert task.query('observe_robot', {}, lambda: False)['frames'][0]['jpeg'] != 'ZXZlbnQ='
        task.frames.update_health({'head': False})
        with pytest.raises(HttpError):
            task.query('observe_robot', {}, lambda: False)


def test_monitor_rules_timeout_update_stop_and_supersession():
    with task_fixture() as task:
        with pytest.raises(HttpError):
            task.manage(dict(POLICY, interval_s=0))
        with pytest.raises(HttpError):
            task.manage(dict(POLICY, cameras='file:///tmp/foo'))
        task.manage(dict(POLICY, wake_attention=False, timeout_s=1))
        task._publish('fixture', 'ATTENTION')
        assert task.wait({'timeout_s': .1}, lambda: False)['reason'] == 'timeout'
        result = task.wait({'timeout_s': 2}, lambda: False)
        assert result['events'][0]['kind'] == 'no_progress'
        task.manage(dict(action='update', wake_attention=True, idle_interval_s=1, timeout_s=5))
        assert task.wait({'timeout_s': 2}, lambda: False)['events'][0]['kind'] == 'inspection_due'
        task.manage(dict(action='stop'))
        with pytest.raises(HttpError):
            task.wait({}, lambda: False)


def test_asynchronous_motion_exclusive_and_normal_finish_distinct_from_cancellation():
    class Worker:
        def __init__(self, cfg, cancelled):
            self.cancelled = cancelled

        def execute(self, tool, args, *, finish, progress, operator_stop):
            assert not operator_stop.is_set()
            progress(dict(completed_chunks=1))
            assert finish.wait(2)
            assert not self.cancelled()
            return dict(state='succeeded', finish_reason='web_finish', report=dict(completed_chunks=2))

        def close(self):
            pass

    m = Motion(config(), lambda *a: None, arm_factory=Worker)
    try:
        m.begin()
        def invoke(tool, args):
            return call('POST', m.http.url+'/monitor', dict(token=m.token, tool=tool, arguments=args))
        invoke('monitor_manage', POLICY)
        operation = invoke('wam_start', WAM)
        op = {'operation_id': operation['operation_id']}
        assert operation['state'] == 'running'
        with pytest.raises(HttpError):
            invoke('wam_start', WAM)
        with pytest.raises(HttpError):
            m.execute('arms_zero', {'timeout_s': 30})
        with pytest.raises(HttpError):
            invoke('wam_finish', {'operation_id': 'stale'})
        assert invoke('wam_finish', op)['state'] == 'finishing'
        result = invoke('monitor_wait', op)
        assert result['reason'] == 'ended'
        assert result['operation']['finish_reason'] == 'web_finish'
        assert result['operation']['completed_chunks'] == 2
        assert result['operation']['task_success'] == 'unknown'
        assert m.state()['last_result']['state'] == 'succeeded' and m.state()['active'] is None
        assert invoke('wam_finish', op)['state'] == 'succeeded'
        retry = {'operation_id': invoke('wam_start', WAM)['operation_id']}
        assert retry != op
        with pytest.raises(HttpError):
            invoke('wam_finish', op)
        assert invoke('wam_status', retry)['state'] == 'running'
        assert invoke('wam_finish', retry)['state'] == 'finishing'
        assert invoke('monitor_wait', retry)['operation']['state'] == 'succeeded'
        m.stop()
        assert m.state()['monitoring'] is None
        m.begin()
        with pytest.raises(HttpError):
            invoke('wam_status', op)
    finally:
        m.close()


def test_disabled_motion_and_worker_failure_are_visible():
    class Failing:
        def __init__(self, *_):
            raise RuntimeError('fixture failure')
    m = Motion(config(), lambda *a: None, enabled=False, arm_factory=Failing)
    try:
        m.begin()
        with pytest.raises(HttpError):
            m.monitor('wam_start', WAM)
        m.enabled = True
        op = m.monitor('wam_start', WAM)
        state = m.monitor('monitor_wait', {'operation_id': op['operation_id']})
        assert state['events'][0]['level'] == 'CRITICAL'
        assert state['operation']['state'] == 'failed'
        assert m.state()['last_result']['error'] == 'fixture failure'
        retry = m.monitor('wam_start', WAM)
        assert retry['operation_id'] != op['operation_id']
        outcome = m.monitor('monitor_wait', {'operation_id': retry['operation_id']})
        assert outcome['operation']['state'] == 'failed'
    finally:
        m.close()


def test_stop_cancels_wam_and_unblocks_waiter():
    class Worker:
        def __init__(self, cfg, cancelled):
            self.cancelled = cancelled
        def execute(self, *a, **kw):
            wait_for(self.cancelled)
            return {'state': 'failed', 'physical_result': 'unknown'}
        def close(self):
            pass
    m = Motion(config(), lambda *a: None, arm_factory=Worker)
    try:
        m.begin()
        op = m.monitor('wam_start', WAM)
        errors = []
        def wait():
            try:
                m.monitor('monitor_wait', {'operation_id': op['operation_id']})
            except HttpError as exc:
                errors.append(exc.status)
        thread = threading.Thread(target=wait)
        thread.start()
        wait_for(lambda: m.readers)
        result = m.stop()
        thread.join(2)
        assert errors == [409]
        assert result['monitoring'] is None and result['active'] is None and result['last_result']
    finally:
        m.close()


def test_deepseek_observer_keeps_thinking_disabled(monkeypatch):
    requests = []
    def model(query, body):
        requests.append(body)
        return dict(choices=[dict(message=dict(content='{"status":"normal","evidence":"fixture"}'))])

    server = JsonServer({('POST', '/chat/completions'): model}).start()
    try:
        monkeypatch.setenv('DEEPSEEK_BASE_URL', server.url)
        monkeypatch.setenv('DEEPSEEK_API_KEY', 'fixture')
        result = observation._vision(dict(provider='deepseek', question='fixture', frames=[]))
        assert result['status'] == 'normal'
        assert requests[0]['thinking'] == {'type': 'disabled'}
        assert 'reasoning_effort' not in requests[0]
        assert 'third' not in requests[0]['messages'][0]['content']
        observation._vision(dict(provider='deepseek', question='fixture', frames=[dict(camera='third', jpeg='abc')]))
        assert '方向未知' in requests[1]['messages'][0]['content']
        assert requests[1]['messages'][1]['content'][1]['text'] == 'third'
    finally:
        server.stop()


def test_visual_observer_calls_only_selected_model_and_retains_evidence(monkeypatch, tmp_path):
    requests = []
    def model(query, body):
        requests.append(body)
        content = json.dumps({'status': 'attention', 'evidence': 'fixture'})
        return dict(choices=[dict(message=dict(content=content))],
                    usage=dict(prompt_tokens=123, completion_tokens=7, total_tokens=130))
    server = JsonServer({('POST', '/chat/completions'): model}, name='vision-fixture').start()
    try:
        monkeypatch.setenv('STEWARD_LOCAL_VLM_MODEL', 'fixture')
        monkeypatch.setenv('STEWARD_LOCAL_VLM_BASE_URL', server.url)
        with task_fixture() as task:
            task.config['wam']['log_dir'] = str(tmp_path)
            task.frames.update_health({'head': True})
            op = task.start(2)
            task.frames.received('head', b'test')
            task.manage(dict(POLICY, provider='local', interval_s=.25))
            result = task.query('monitor_wait', {'operation_id': op['operation_id'], 'timeout_s': 3, 'cameras': 'head'}, lambda: False)
            assert result['frames'][0]['camera'] == 'head'
            event = result['events'][0]
            assert event['kind'] == 'visual' and event['evidence'] == 'fixture'
            assert 'usage' not in event
            assert task.monitor_tokens.snapshot() == dict(input=123, output=7, missing=0)
            path = tmp_path/'observations'/task.id/event['evidence_id']
            assert (path/'input.json').exists() and (path/'result.json').exists()
            assert len(requests) == 1 and 'tools' not in requests[0]
            assert 'data:image/jpeg' in json.dumps(requests)
    finally:
        server.stop()


@pytest.mark.parametrize('leave', [True, False])
def test_only_owner_can_keep_task_online_or_end_it(monkeypatch, leave):
    class Agent:
        busy = False
        def state(self):
            return dict(busy=self.busy)
        def send(self, text):
            self.busy = True
            return dict(accepted=True)
        def stop(self):
            self.busy = False
        def close(self):
            self.stop()
    cfg = config()
    cfg.pop('third_camera', None)
    cfg.pop('materials_url', None)
    monkeypatch.setitem(service.BOOT_ADAPTERS, cfg['model'], lambda *_: [])
    monkeypatch.setattr(service.Console, '_camera', lambda self, _: self.cancel.wait())
    monkeypatch.setattr(service.Console, '_health', lambda *_: None)
    monkeypatch.setattr(service, 'HEARTBEAT_TIMEOUT_S', .45)
    console = service.Console({cfg['id']: cfg}, agent_factory=lambda *_: Agent())
    server = make_server(console, 0, '127.0.0.1').start()
    try:
        console.load(cfg['id'])
        wait_for(lambda: console.phase == 'connected')
        def send(path, owner, **extra):
            return call('POST', server.url + '/api/chat'+path, dict(owner=owner, **extra))
        with pytest.raises(HttpError):
            send('', 'a'*32, generation=0, text='fixture')
        send('', 'a'*32, generation=console.generation, text='fixture')
        assert not send('/leave', 'b'*32)['active']
        assert not send('/heartbeat', 'b'*32)['active']
        assert send('/heartbeat', 'a'*32)['active']
        assert console.agent.busy
        if leave:
            send('/leave', 'a'*32)
            assert not send('/heartbeat', 'a'*32)['active']
        wait_for(lambda: not console.agent.busy)
        send('', 'b'*32, generation=console.generation, text='fixture')
        assert not send('/leave', 'a'*32)['active'] and console.agent.busy
    finally:
        server.stop()
        console.close()


def test_early_cancel_prevents_late_start_and_rotates_private_token():
    m = Motion(config(), lambda *a: None, enabled=False)
    try:
        m.prepare_turn()
        token = m.token
        m.stop()
        with pytest.raises(HttpError):
            m.begin_prepared()
        m.prepare_turn()
        m.begin_prepared()
        assert m.token != token
        with pytest.raises(HttpError) as exc:
            call('POST', m.http.url+'/monitor', dict(token=token, tool='monitor_status', arguments={}))
        assert exc.value.status == 403
    finally:
        m.close()


def test_wait_preserves_terminal_result_even_if_camera_is_unavailable():
    with task_fixture() as task:
        operation = task.start(1)
        task.ended(dict(state='succeeded', finish_reason='budget', report=dict(completed_chunks=1)))
        result = task.query('monitor_wait', dict(operation_id=operation['operation_id'], cameras='head'), lambda: False)
        assert result['operation']['state'] == 'succeeded'
        assert result['observation_error'] and 'frames' not in result


def test_old_visual_result_cannot_wake_new_monitor(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    with task_fixture() as task:
        def slow(policy, cancelled):
            started.set()
            assert release.wait(2)
            assert cancelled()
            return dict(status='attention', evidence='expired')
        monkeypatch.setattr(observation, 'providers', lambda: ['local'])
        monkeypatch.setattr(task, '_analyze', slow)
        task.start(4)
        task.manage(dict(POLICY, provider='local', interval_s=.25))
        assert started.wait(2)
        task.manage(dict(action='update', goal='replacement', provider='events', interval_s=15))
        release.set()
        wait_for(lambda: not task.analysis.locked())
        assert not task.pending and 'expired' not in str(task.status())


def test_worker_receives_finish_request_without_termination(tmp_path):
    import sys
    from steward.ego.real.drivers.manipulation import ArmWorker

    interpreter = tmp_path/'mock-worker'
    interpreter.write_text(f'#!{sys.executable}\n' + """
import json, os, sys, time
from pathlib import Path
request = json.loads(Path(sys.argv[-1]).read_text())
assert request['monitored'] and request['parent_pid'] == os.getppid()
root = Path(request['directory'])
with (root/'events.jsonl').open('a') as events:
    print(json.dumps({'completed_chunks': 1, 'targets_mm': {'right': 20}}), file=events)
while not (root/'finish').exists():
    time.sleep(.01)
(root/'result.json').write_text(json.dumps({'state': 'succeeded', 'finish_reason': 'web_finish'}))
""")
    interpreter.chmod(0o700)
    cfg = config()
    cfg['wam'].update(python=str(interpreter), log_dir=str(tmp_path))
    finish = threading.Event()
    received = []
    def progress(event):
        received.append(event)
        finish.set()
    result = ArmWorker(cfg, lambda: False).execute('wam_operate', WAM, finish=finish, progress=progress)
    assert received == [dict(completed_chunks=1, targets_mm={'right': 20})]
    assert result['state'] == 'succeeded' and result['finish_reason'] == 'web_finish'
