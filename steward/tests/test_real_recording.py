"""Operator recordings with synthetic DSH events, camera frames and WAM workers only."""
import io
import json
import re
import threading
import time

from PIL import Image
import pytest
import zstandard

from steward.ego.real.console.chat import ConsoleAgent
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.service import Console
from steward.ego.real.console.server import make_server
from steward.net import call, HttpError
from steward.world.chat import HarnessChat


@pytest.fixture
def console(tmp_path, monkeypatch):
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    cfg.pop('arm_pose', None)
    c = Console({cfg['id']: cfg})
    c.phase, c.config = 'connected', cfg
    c.agent = ConsoleAgent(cfg, c.emit, tmp_path, tmp_path/'none.env', motion_enabled=False)
    monkeypatch.setattr(c.agent.chat, 'unavailable_reason', lambda key: None)
    try:
        yield c
    finally:
        c.close()


def jpeg():
    data = io.BytesIO()
    Image.new('RGB', (128, 96), 'green').save(data, format='JPEG')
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


def test_http_opt_in_full_transcript_costs_and_session_folders(console, tmp_path, monkeypatch):
    fake_dsh(tmp_path, monkeypatch, console.agent)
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
        send('继续', record=True)
        folder, = root.iterdir()
        assert folder.name == '_取料_测试'
        saved = json.loads((folder/'turn-0002.json').read_text())
        assert not saved['wam'] and not saved['recording_errors']
        user, tool, reply = saved['messages']
        assert user['text'] == '继续' and reply['text'] == '模拟回复'
        assert user['t'] <= tool['t'] <= tool['result_at'] <= reply['t'] <= saved['ended_at']
        assert tool['input'] == {'name': '测试'} and json.loads(tool['text'])['data'] == 'x'*2500
        assert tool['thinking'] == '模拟界面说明' and tool['thinking_at'] > 0
        assert saved['token_usage']['main'] == dict(input=100, output=23, total=123, missing=0)
        assert saved['token_usage']['monitor']['total'] == 16
        assert saved['token_usage']['combined']['total'] == 139
        assert saved['session_token_usage']['combined']['total'] == 278
        send('继续2', record=True)
        send('关闭录制', record=False)
        assert sorted(p.name for p in folder.iterdir()) == ['turn-0002.json', 'turn-0003.json']
        console.new_session(0)
        send('../取料/测试', record=True)
        again = json.loads((root/'_取料_测试 (2)'/'turn-0001.json').read_text())
        assert again['session_token_usage']['combined']['total'] == 139
    finally:
        http.stop()


def test_two_wam_attempts_each_write_three_decodable_mp4s(console, tmp_path, monkeypatch):
    av = pytest.importorskip('av')
    agent = console.agent
    motion = agent.motion
    sample = jpeg()
    line = next(s for s in agent.chat.skills.detail('factory-wam-operation')['text'].splitlines()
                if s.startswith('|') and s.split('|')[-2].strip().isdigit())
    name, prompt = [part.strip() for part in line.split('|')[1:3]]

    class Worker:
        def __init__(self, *_):
            pass

        def execute(self, tool, args, **kwargs):
            assert tool == 'wam_operate'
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
        for _ in range(2):
            op = motion.monitor('wam_start', dict(prompt=prompt, max_chunks=3, timeout_s=10))
            ids.append(op['operation_id'])
            assert motion.done.wait(2) and motion.last_result['state'] == 'succeeded'
            assert motion.wam_recorder.current is None

    fake_dsh(tmp_path, monkeypatch, agent, work)
    agent.send('两次抓取', record=True)
    wait_idle(agent)
    folder = tmp_path/'recordings'/'两次抓取'
    data = json.loads((folder/'turn-0001.json').read_text())
    assert not data['recording_errors']
    assert len(list(folder.glob('*.mp4'))) == 6
    assert [op['operation_id'] for op in data['wam']] == ids
    for op in data['wam']:
        assert op['started_at'] < op['ended_at'] and op['result']['state'] == 'succeeded'
        assert set(op['cameras']) == {'head', 'left_wrist', 'right_wrist'}
        for cam, video in op['cameras'].items():
            assert re.fullmatch(re.escape(name)+r'_\d{8}-\d{6}-\d{6}_'+cam+r'\.mp4', video['file'])
            with av.open(str(folder/video['file'])) as clip:
                frames = list(clip.decode(video=0))
                assert len(frames) == video['frames'] == 3
                assert frames[0].time < frames[-1].time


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
    data = json.loads((tmp_path/'recordings'/'中止'/'turn-0001.json').read_text())
    assert data['stopped'] and len(data['recording_errors']) == 3
    assert data['token_usage']['partial'] and data['token_usage']['monitor']['missing'] == 1
    assert agent.state()['recording']['error']
    assert not list(tmp_path.rglob('*.mp4'))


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
        agent.motion.execute('wam_operate', dict(prompt='自定义/抓取', max_chunks=3, timeout_s=10))

    fake_dsh(tmp_path, monkeypatch, agent, work)
    agent.send('相机接入', record=True)
    wait_idle(agent)
    folder = tmp_path/'recordings'/'相机接入'
    record = json.loads((folder/'turn-0001.json').read_text())
    cameras = record['wam'][0]['cameras']
    assert cameras['head']['frames'] >= 1 and cameras['right_wrist']['frames'] >= 1
    assert cameras['left_wrist']['error'] and len(list(folder.glob('自定义_抓取_*.mp4'))) == 2
    assert not agent.motion.fault
