"""Operator recordings with synthetic DSH events, camera frames and WAM workers only."""
import io
import json
import re
import threading
import time
from types import SimpleNamespace

from PIL import Image
import pytest
import zstandard

from steward.ego.real.arm_pose import PoseStream
from steward.ego.real.observation import Frames
from steward.ego.real.console.chat import ConsoleAgent
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console import recording
from steward.ego.real.console.service import Console
from steward.ego.real.console.server import make_server
from steward.net import call, HttpError
from steward.world.chat import HarnessChat


@pytest.fixture
def console(tmp_path, monkeypatch):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    cfg.pop('arm_pose', None)
    cfg.pop('third_camera', None)
    c = Console({cfg['id']: cfg})
    c.phase, c.config = 'connected', cfg
    c.agent = ConsoleAgent(cfg, c.emit, tmp_path, tmp_path/'none.env', motion_enabled=False)
    monkeypatch.setattr(c.agent.chat, 'unavailable_reason', lambda key: None)
    try:
        yield c
    finally:
        c.close()


def jpeg(color='green'):
    data = io.BytesIO()
    Image.new('RGB', (128, 96), color).save(data, format='JPEG')
    return data.getvalue()


def fake_dsh(tmp_path, monkeypatch, agent, work=lambda: None):
    """Feed the same events and session metadata as the real runner without starting a model."""
    def run(chat, robot, text, first):
        try:
            robot.before_turn()
            robot.session_id = robot.session_id or f'test-{chat._next_id}'
            call_id = f'call-{chat._next_id}'
            path = tmp_path/'sessions'/'fixture'/robot.session_id/'session.v4.jsonl.zstd'
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open('ab') as file:
                def write(row):
                    file.write(zstandard.ZstdCompressor().compress((json.dumps(row)+'\n').encode()))
                if first:
                    write(dict(type='session', id=robot.session_id))
                write(dict(type='assistant/message', time=int(time.time()*1000),
                           data=dict(usage=dict(totalTokens=123, outputTokens=23),
                                     message=dict(content=[dict(type='reasoning', text='模拟界面说明'),
                                                           {'type': 'tool-call', 'id': call_id}]))))
            chat._ingest(robot, json.dumps(dict(type='tool_call', tool='fixture', callId=call_id,
                                                 input={'name': '测试'})), None)
            work()
            chat._ingest(robot, json.dumps(dict(type='tool_result', callId=call_id, status='completed',
                                                 result={'data': 'x'*2500})), None)
            agent.motion.monitor_tokens.add(12, 4)
            chat._ingest(robot, json.dumps(dict(type='final', text='模拟回复')), None)
        finally:
            robot.after_turn()
            with chat._lock:
                robot.busy = False
                chat._clear_wait(robot)
    monkeypatch.setattr(HarnessChat, '_run', run)


def wait_idle(agent):
    deadline = time.monotonic() + 6
    while agent.state()['busy']:
        assert time.monotonic() < deadline
        time.sleep(.01)


def turn_folder(tmp_path, title, number=1):
    folder, = (tmp_path/'recordings').glob(f'*/turn-{number:04d}.json')
    assert re.fullmatch(r'\d{8}-\d{6}-\d{6}_' + re.escape(title), folder.parent.name)
    assert folder.with_suffix('.md').is_file()
    return folder.parent


def test_recording_shares_pose_clock_and_preserves_interrupted_requests(console, tmp_path, monkeypatch):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    poses = PoseStream(cfg)
    agent = console.agent
    agent.motion.poses = poses
    agent.chat.recorder.config['cameras'] = []

    def sample(stamp):
        poses.append(dict(left=([0]*6, 42), right=([0, 70, -80, 0, 0, 0], 20)), stamp-1_000_000, stamp)

    def work():
        turn = agent.chat.recorder.turn
        base = round(turn.timeline_start * 1000)
        sample((base-100)*1_000_000)
        sample(time.time_ns())
        for attempt, status, offset in [(1, 'start', 5), (1, 'error', 8), (2, 'start', 11)]:
            event = dict(type='steward_inference', attempt=attempt, status=status, time_ms=base+offset)
            agent.chat._ingest(agent.chat.agents['robot'], json.dumps(event), None)

    fake_dsh(tmp_path, monkeypatch, agent, work)
    try:
        agent.send('姿态测试', record=True)
        wait_idle(agent)
        assert poses.recording is None
        data = json.loads((turn_folder(tmp_path, '姿态测试')/'turn-0001.json').read_text())
        assert data['arm_pose']['geometry'] == cfg['arm_pose']
        row, = data['arm_pose']['samples']
        assert row['at_ms'] >= 0
        assert row['left'] == dict(joints_deg=[0]*6, gripper_mm=42)
        assert row['right'] == dict(joints_deg=[0, 70, -80, 0, 0, 0], gripper_mm=20)
        failed, interrupted = data['main_inferences']
        assert (failed['status'], failed['start_ms'], failed['end_ms']) == ('error', 5, 8)
        assert interrupted['status'] == 'incomplete' and interrupted['start_ms'] == 11
        assert interrupted['end_ms'] is interrupted['ended_at'] is None
        assert not data['recording_errors']
        agent.chat.recorder.start('撤销', None)
        agent.chat.recorder.abort()
        assert poses.recording is None
    finally:
        agent.motion.poses = None


def test_third_camera_records_only_opted_in_turn_and_recovers_after_disconnect(console, tmp_path, monkeypatch):
    av = pytest.importorskip('av')
    agent = console.agent
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    cfg['third_camera'].pop('rtsp_url')
    agent.chat.recorder.config['third_camera'] = cfg['third_camera']
    agent.frames = agent.motion.frames = Frames(cfg)
    attempts, turns = [], []
    got_frame = threading.Event()
    in_wam = threading.Event()
    got_wam = threading.Event()

    def stream(url, timeout, stop):
        attempts.append(url)
        if len(attempts) == 1:
            raise OSError('模拟断流')
        yield jpeg('red'), 1
        got_frame.set()
        assert in_wam.wait(2)
        yield jpeg('blue'), 2
        got_wam.set()
        assert stop.wait(2)

    def work():
        turn = agent.motion.wam_recorder
        if not turn:
            return
        turns.append(turn)
        assert got_frame.wait(3)
        turn.wam_started('抓取', 'operation')
        in_wam.set()
        for camera in cfg['cameras']:
            turn.frame(camera['id'], jpeg())
        assert got_wam.wait(2)
        turn.wam_ended({'state': 'succeeded'})

    monkeypatch.setattr(recording, 'mjpeg_frames', stream)
    fake_dsh(tmp_path, monkeypatch, agent, work)
    agent.send('不录制', record=False)
    wait_idle(agent)
    assert not attempts
    agent.send('四路录像', record=True)
    wait_idle(agent)
    turn, = turns
    assert not turn.third_reader.is_alive() and not turn.writer.is_alive()
    assert attempts == [cfg['third_camera']['stream_url']]*2
    assert agent.frames.history['third'][0][0] == jpeg('red')
    agent.new_session()
    assert not agent.frames.history['third']
    info = json.loads(turn.path.read_text())
    assert len(list(turn.path.parent.glob('*.mp4'))) == 4
    third = info['cameras']['third']
    assert third['frames'] == 2 and third['stream_interruptions'] == 1
    assert any('模拟断流' in error for error in info['recording_errors'])
    assert info['wam'][0]['cameras']['third']['last_ms'] == third['last_ms']
    assert 'turn-0002_third.mp4#t=' in turn.path.with_suffix('.md').read_text()
    with av.open(str(turn.path.parent/third['file'])) as clip:
        frames = list(clip.decode(video=0))
        assert len(frames) == 2 and frames[1].to_image().getpixel((0, 0))[2] > 240
    assert agent.motion.done.is_set()


def test_recording_folders_sort_by_time_and_keep_collision_suffix_after_title(tmp_path):
    first = recording._folder(tmp_path, 'Z\n详情', 100)
    duplicate = recording._folder(tmp_path, 'Z', 100)
    later = recording._folder(tmp_path, 'A', 101)
    assert duplicate.name == first.name + ' (2)'
    assert sorted(tmp_path.iterdir()) == [first, duplicate, later]


def test_http_opt_in_full_transcript_costs_and_turn_folders(console, tmp_path, monkeypatch):
    def work():
        turn = console.agent.motion.wam_recorder
        if turn:
            for cam in turn.cameras:
                turn.frame(cam, jpeg())

    fake_dsh(tmp_path, monkeypatch, console.agent, work)
    http = make_server(console, 0, '127.0.0.1').start()
    root = tmp_path/'recordings'
    try:
        def send(text, **opts):
            result = call('POST', http.url+'/api/chat', dict(text=text, generation=0, owner='a'*32, **opts))
            assert result['accepted']
            wait_idle(console.agent)
        with pytest.raises(HttpError):
            send('invalid', record='false')
        send('../取料/测试')
        assert not root.exists()
        send('继续\n第二行', record=True)
        folder = turn_folder(tmp_path, '继续', 2)
        saved = json.loads((folder/'turn-0002.json').read_text())
        assert not saved['wam'] and not saved['recording_errors']
        user, tool, reply = saved['messages']
        assert user['text'] == '继续\n第二行' and reply['text'] == '模拟回复'
        assert user['t'] <= tool['t'] <= tool['result_at'] <= reply['t'] <= saved['ended_at']
        assert tool['input'] == {'name': '测试'} and json.loads(tool['text'])['data'] == 'x'*2500
        assert tool['thinking'] == '模拟界面说明' and tool['thinking_at'] > 0
        assert saved['token_usage']['main'] == dict(input=100, output=23, total=123, missing=0)
        assert saved['token_usage']['monitor']['total'] == 16
        assert saved['token_usage']['combined']['total'] == 139
        assert saved['session_token_usage']['combined']['total'] == 278
        md = (folder/'turn-0002.md').read_text()
        for text in ('继续', '第二行', 'Thinking', '模拟界面说明', 'fixture', '调用参数', '测试',
                     '返回详情', 'x'*2500, '模拟回复', '本轮', '会话累计', '139', '278', './turn-0002.json'):
            assert text in md
        assert '全程录像' in md and 'WAM 录像' not in md
        for cam, video in saved['cameras'].items():
            assert video['frames'] == 1 and video['file'] == f'turn-0002_{cam}.mp4'
            assert f"](./{video['file']})" in md
        send('继续', record=True)
        other = turn_folder(tmp_path, '继续', 3)
        assert folder != other and '第二行' not in (other/'turn-0003.md').read_text()
        send('关闭录制', record=False)
        assert set(root.iterdir()) == {folder, other}
        for i, directory in enumerate((folder, other), 2):
            assert {p.name for p in directory.iterdir()} == {
                f'turn-{i:04d}.json', f'turn-{i:04d}.md', f'turn-{i:04d}_head.mp4',
                f'turn-{i:04d}_left_wrist.mp4', f'turn-{i:04d}_right_wrist.mp4'}
        console.new_session(0)
        send('../取料/测试', record=True)
        again = json.loads((turn_folder(tmp_path, '_取料_测试')/'turn-0001.json').read_text())
        assert again['session_token_usage']['combined']['total'] == 139
    finally:
        http.stop()


@pytest.mark.parametrize('same_stamp', [False, True])
def test_all_three_full_videos_span_two_independent_wam_attempts(console, tmp_path, monkeypatch, same_stamp):
    av = pytest.importorskip('av')
    agent = console.agent
    motion = agent.motion
    if same_stamp:
        monkeypatch.setattr(recording, '_stamp', lambda _: '20261225-103042-123456')
    samples = iter([jpeg('red'), jpeg('blue')])
    line = next(s for s in agent.chat.skills.detail('factory-wam-operation')['text'].splitlines()
                if s.startswith('|') and s.split('|')[-2].strip().isdigit())
    name, prompt = [part.strip() for part in line.split('|')[1:3]]

    class Worker:
        def __init__(self, *_):
            pass

        def execute(self, tool, args, **kwargs):
            assert tool == 'wam_operate'
            sample = next(samples)
            for _ in range(3):
                for c in motion.config['cameras']:
                    motion.wam_recorder.frame(c['id'], sample)
                time.sleep(.025)
            return dict(state='succeeded')

        def close(self):
            pass

    motion.arm_factory = Worker
    motion.enabled = True
    ids = []

    def work():
        turn = motion.wam_recorder
        for color in ('white', 'lime'):
            for cam in turn.cameras:
                turn.frame(cam, jpeg(color))
            op = motion.monitor('wam_start', dict(prompt=prompt, max_chunks=3))
            ids.append(op['operation_id'])
            assert motion.done.wait(2) and motion.last_result['state'] == 'succeeded'
            assert turn.current is None
        for cam in turn.cameras:
            turn.frame(cam, jpeg('black'))

    fake_dsh(tmp_path, monkeypatch, agent, work)
    agent.send('两次抓取', record=True)
    wait_idle(agent)
    folder = turn_folder(tmp_path, '两次抓取')
    data = json.loads((folder/'turn-0001.json').read_text())
    md = (folder/'turn-0001.md').read_text()
    assert not data['recording_errors']
    assert len(list(folder.glob('*.mp4'))) == 3
    assert len(list(folder.iterdir())) == 5
    assert md.count('](./') == 10
    assert set(data['cameras']) == {'head', 'left_wrist', 'right_wrist'}
    for cam, video in data['cameras'].items():
        assert video['file'] == f'turn-0001_{cam}.mp4'
        assert f"](./{video['file']})" in md
        with av.open(str(folder/video['file'])) as clip:
            frames = list(clip.decode(video=0))
            assert len(frames) == video['frames'] == 9
            assert all(a.time < b.time for a, b in zip(frames, frames[1:]))
            colors = [tuple(int(c > 128) for c in f.to_image().getpixel((0, 0))) for f in frames]
            assert colors == [(1, 1, 1)] + [(1, 0, 0)]*3 + [(0, 1, 0)] + [(0, 0, 1)]*3 + [(0, 0, 0)]
    assert [op['operation_id'] for op in data['wam']] == ids
    for index, op in enumerate(data['wam']):
        assert op['started_at'] < op['ended_at'] and op['result']['state'] == 'succeeded'
        assert op['task'] == name and 0 <= op['start_ms'] <= op['end_ms']
        assert f"全程录像位置 · {op['start_ms']/1000:.3f}–{op['end_ms']/1000:.3f} 秒" in md
        assert set(op['cameras']) == {'head', 'left_wrist', 'right_wrist'}
        for cam, video in op['cameras'].items():
            assert 'file' not in video and video['source_file'] == data['cameras'][cam]['file']
            assert f"](./{video['source_file']}#t={video['first_ms']/1000:.3f},{(video['last_ms']+1)/1000:.3f})" in md
            with av.open(str(folder/video['source_file'])) as clip:
                first = video['start_frame']
                frames = list(clip.decode(video=0))[first:first + video['frames']]
                assert first + video['frames'] == (index + 1) * 4
                assert len(frames) == video['frames'] and len(frames) in (3, 4)
                assert round(frames[0].time * 1000) == video['first_ms']
                assert round(frames[-1].time * 1000) == video['last_ms']
                for frame in frames[-3:]:
                    assert frame.to_image().getpixel((0, 0))[index * 2] > 240


def test_wam_frame_ranges_ignore_invalid_frames_and_do_not_reuse_previous_attempt(tmp_path, monkeypatch):
    now = 0
    monkeypatch.setattr(recording, 'time', SimpleNamespace(monotonic=lambda: now, time=time.time))
    turn = recording.Turn(tmp_path, 1, {'cameras': [{'id': 'head'}]}, SimpleNamespace(entries={}), {})
    try:
        turn.frame('head', jpeg())
        now = .5  # Outside the leading snapshot window.
        turn.wam_started('pick', 'a')
        turn.frame('head', b'invalid')
        now = .6
        turn.frame('head', jpeg('red'))
        turn.wam_ended({'state': 'succeeded'})
        now = .65
        turn.wam_started('pick', 'b')
        now = .7
        turn.frame('head', jpeg('blue'))
    finally:
        turn.close_videos()
    first, second = [op['cameras']['head'] for op in turn.operations]
    assert first['invalid_frames'] == 1 and first['start_frame'] == 1
    assert second['start_frame'] == 2 and 'invalid_frames' not in second
    assert first['frames'] == second['frames'] == 1
    assert first['first_ms'] == 600 and second['first_ms'] == 700
    assert turn.operations[-1]['result']['state'] == 'unknown'
    assert len(list(tmp_path.glob('*.mp4'))) == 1


def test_stop_and_bad_camera_keep_partial_record_and_mark_unknown_usage(console, tmp_path, monkeypatch):
    agent = console.agent
    started, release = threading.Event(), threading.Event()

    def work():
        agent.motion.monitor_tokens.add_vision(None)
        turn = agent.motion.wam_recorder
        turn.wam_started('../../自定义任务', 'test-id')
        turn.frame('head', b'not a jpeg')
        started.set()
        release.wait(2)
        turn.wam_ended(dict(state='interrupted'))

    fake_dsh(tmp_path, monkeypatch, agent, work)
    agent.send('中止', record=True)
    assert started.wait(2)
    with pytest.raises(HttpError):
        agent.new_session()
    monkeypatch.setattr(agent.chat, 'stop_turn', lambda key: release.set())
    agent.stop(operator=True)
    wait_idle(agent)
    folder = turn_folder(tmp_path, '中止')
    data = json.loads((folder/'turn-0001.json').read_text())
    md = (folder/'turn-0001.md').read_text()
    assert '已停止' in md and '录制异常' in md and '无视频' in md and '已知下限' in md
    assert data['stopped'] and len(data['recording_errors']) == 6
    assert data['token_usage']['partial'] and data['token_usage']['monitor']['missing'] == 1
    assert agent.state()['recording']['error']
    assert not list(tmp_path.rglob('*.mp4'))


def test_video_keeps_good_frames_after_bad_jpeg_and_stops_at_turn_end(console, tmp_path, monkeypatch):
    agent = console.agent
    turns = []

    def work():
        turn = agent.motion.wam_recorder
        turns.append(turn)
        turn.frame('head', jpeg('blue'))
        turn.frame('head', b'invalid')
        turn.frame('head', jpeg('red'))
        turn.stopped = True

    fake_dsh(tmp_path, monkeypatch, agent, work)
    agent.send('部分画面', record=True)
    wait_idle(agent)
    turn, = turns
    turn.frame('head', jpeg('green'))
    assert not turn.writer.is_alive() and turn.events.empty()
    record = json.loads(turn.path.read_text())
    assert record['stopped'] and record['recording_errors']
    assert record['cameras']['head']['invalid_frames'] == 1
    assert record['cameras']['head']['frames'] == 2
    assert len(list(turn.path.parent.glob('*.mp4'))) == 1


def test_rejected_turn_removes_prepared_videos(console, tmp_path, monkeypatch):
    agent = console.agent

    def reject(*args):
        agent.motion.wam_recorder.frame('head', jpeg())
        raise HttpError(409, '拒绝')

    monkeypatch.setattr(agent.chat, 'send', reject)
    with pytest.raises(HttpError, match='拒绝'):
        agent.send('未发送', record=True)
    assert not list((tmp_path/'recordings').iterdir())
    assert agent.motion.wam_recorder is None and agent.chat.recorder.done.is_set()


def test_unwritable_recording_root_rejects_before_start(console, tmp_path):
    (tmp_path/'recordings').touch()
    with pytest.raises(HttpError, match='无法开始录制'):
        console.agent.send('不会启动', record=True)
    assert not console.agent.motion.pending_turn and not console.agent.state()['busy']


def test_blocking_wam_captures_only_healthy_snapshot_streams(console, tmp_path, monkeypatch):
    from steward.ego.real.console import service

    agent = console.agent
    sample = jpeg()
    monkeypatch.setattr(service, 'fetch', lambda *_: (sample, 'image/jpeg'))
    console.camera_health = {'head': True, 'left_wrist': False, 'right_wrist': True}
    console.health_at = time.monotonic()

    class Worker:
        def __init__(self, *_):
            pass

        def execute(self, *args, **kwargs):
            readers = [threading.Thread(target=console._camera, args=(cam,)) for cam in console.config['cameras']]
            for reader in readers:
                reader.start()
            try:
                deadline = time.monotonic() + 2
                while len(console.frames) < 3:
                    assert time.monotonic() < deadline
                    time.sleep(.005)
            finally:
                console.cancel.set()
                for reader in readers:
                    reader.join()
            return dict(state='succeeded')

        def close(self):
            pass

    agent.motion.arm_factory = Worker
    agent.motion.enabled = True
    def work():
        agent.motion.execute('wam_operate', dict(prompt='自定义/抓取', max_chunks=3))

    fake_dsh(tmp_path, monkeypatch, agent, work)
    agent.send('相机接入', record=True)
    wait_idle(agent)
    folder = turn_folder(tmp_path, '相机接入')
    record = json.loads((folder/'turn-0001.json').read_text())
    assert record['cameras']['left_wrist']['error']
    assert len(list(folder.glob('turn-0001_*.mp4'))) == 2
    cameras = record['wam'][0]['cameras']
    assert cameras['head']['frames'] >= 1 and cameras['right_wrist']['frames'] >= 1
    assert cameras['left_wrist']['error'] and 'source_file' not in cameras['left_wrist']
    assert len(list(folder.glob('*.mp4'))) == 2
    assert agent.motion.done.is_set()


def test_markdown_counts_composite_images_only_if_observation_was_attempted():
    from steward.ego.real.console.recording_markdown import _vision_counts

    def entry(last, frames):
        result = dict(steps=[dict(tool=last)], frames=frames, state='succeeded' if frames else 'failed')
        return dict(tool='run_composite_skill', input={}, t=1, result_at=2, text=json.dumps(result))

    overall, _ = _vision_counts(dict(wam=[], messages=[
        entry('observe_robot', [{'camera': 'left_wrist'}]), entry('observe_robot', []),
        entry('load_arms_position', []), entry('lift_move', [])]))
    assert overall == {'run_composite_skill': dict(calls=2, images=1, failed=1)}


def test_markdown_vision_usage_groups_terminal_wait_and_excludes_nested_images():
    from steward.ego.real.console.recording_markdown import _vision_counts, _vision_table

    def call_at(t, tool, frames, **args):
        return dict(role='tool', tool=tool, input=args, status='completed', t=t, result_at=t+.1,
                    text=json.dumps(dict(frames=[{'camera': 'head'}]*frames, events=[{'frames': [{}]}])))

    record = dict(wam=[dict(operation_id='a', started_at=10, ended_at=20),
                       dict(operation_id='b', started_at=30, ended_at=40)],
                  messages=[call_at(5, 'observe_robot', 1), call_at(10, 'monitor_manage', 3),
                            call_at(12, 'monitor_wait', 2, operation_id='a'),
                            call_at(21, 'monitor_wait', 2, operation_id='a'),
                            call_at(31, 'observe_robot', 0, include_arm_state=True),
                            call_at(33, 'analyze_scene', 1, provider='deepseek'),
                            dict(call_at(34, 'analyze_scene', 0, provider='local'),
                                 status='error', text='未配置服务'),
                            dict(call_at(35, 'monitor_wait', 0), status='running', result_at=None, text='')])
    overall, (first, second) = _vision_counts(record)
    assert first == {'monitor_wait': dict(calls=2, failed=0, images=4)}
    assert second['observe_robot'] == dict(calls=1, failed=0, images=0)
    assert second['monitor_wait'] == dict(calls=1, failed=1, images=0)
    assert second['local'] == dict(calls=1, failed=1, images=0)
    assert second['deepseek'] == dict(calls=1, failed=0, images=1)
    table = _vision_table(overall)
    assert '| `monitor_wait` | 3 | 1 | 4 | 主 Agent |' in table
    assert '| `observe_robot` | 2 | 0 | 1 | 主 Agent |' in table
    assert '| `analyze_scene`（DeepSeek） | 1 | 0 | 1 | 监控 Agent |' in table
    assert '| `analyze_scene`（本地模型） | 1 | 1 | 0 | 监控 Agent |' in table
    assert '| **合计** | **7** | **2** | **6** | — |' in table
