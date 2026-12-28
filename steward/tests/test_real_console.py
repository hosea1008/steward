"""Read-only console connections, frame freshness and shutdown behavior."""
from copy import deepcopy
import json
import threading
import time

import pytest

from steward.ego.real.console import adapters, service
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs, validate
from steward.ego.real.console.server import make_server
from steward.ego.real.console.service import Console
from steward.net import Binary, HttpError, JsonServer, call


def config():
    return deepcopy(load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic'])


@pytest.mark.parametrize('change', [
    lambda c: c.update(refresh_fps=0),
    lambda c: c.update(refresh_fps=True),
    lambda c: c.update(system_activate_url='file:///activate'),
    lambda c: c.update(stale_after_s=c['health_interval_s']),
    lambda c: c['cameras'][0].update(snapshot_url='file:///etc/passwd'),
    lambda c: c['cameras'][0].update(snapshot_url='http://user:secret@localhost/frame'),
    lambda c: c['third_camera'].update(stream_url='file:///stream'),
    lambda c: c['third_camera'].update(rtsp_url='http://localhost/third'),
    lambda c: c['third_camera'].update(rtsp_url='rtsp://user:pass@localhost/third'),
    lambda c: c['third_camera'].update(preview_url='rtsp://localhost/third'),
    lambda c: c['third_camera'].update(snapshot_url='rtsp://localhost/third'),
    lambda c: c['third_camera'].update(fps=True),
    lambda c: c['cameras'][0].update(id='third'),
    lambda c: c['arms'][0].update(device='../can0'),
    lambda c: c['cameras'].append(deepcopy(c['cameras'][0])),
    lambda c: c.update(cameras=[]),
])
def test_invalid_deployment_fails_before_connections(change):
    value = config()
    change(value)
    with pytest.raises(ValueError):
        validate(value)


def test_health_refreshes_can_links_after_reconnection(monkeypatch, tmp_path):
    cfg = config()
    monkeypatch.setattr(adapters, 'Path', lambda path: tmp_path)
    monkeypatch.setattr(service, 'read_json', lambda url, timeout: {'topics': {}, 'mode': 'real'})
    c = Console({cfg['id']: cfg})
    c.devices = [adapters.arm_device(arm) for arm in cfg['arms']]
    assert all(row['status'] == 'unavailable' for row in c.devices)
    for side, state in [('left', 'up'), ('right', 'down')]:
        device = tmp_path / ('can_' + side)
        device.mkdir()
        (device / 'operstate').write_text(state)
    c._health(cfg)
    assert [row['status'] for row in c.devices] == ['available', 'unavailable']
    (tmp_path / 'can_right/operstate').write_text('up')
    c._health(cfg)
    assert all(row['status'] == 'available' for row in c.devices)


def test_unknown_model_and_duplicate_profile_fail_at_launch(tmp_path):
    value = config()
    value['model'] = 'unregistered'
    with pytest.raises(ValueError, match='适配器'):
        Console({value['id']: value})
    for name in ('a.json', 'b.json'):
        (tmp_path / name).write_text(json.dumps(config()))
    with pytest.raises(ValueError, match='重复'):
        load_configs(tmp_path)


def test_unload_waits_for_boot_and_no_reader_survives(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def boot(config, emit):
        entered.set()
        assert release.wait(10)
        return []
    monkeypatch.setitem(service.BOOT_ADAPTERS, 'agilex-cobot-magic', boot)
    c = Console({'agilex-cobot-magic': config()})
    stopped = threading.Event()
    closer = threading.Thread(target=lambda: (c.unload(), stopped.set()))
    try:
        c.load('agilex-cobot-magic')
        assert entered.wait(10)
        with pytest.raises(HttpError, match='先断开'):
            c.load('agilex-cobot-magic')
        closer.start()
        assert c.cancel.wait(10)
        assert not stopped.is_set()
        release.set()
        closer.join(10)
        assert not closer.is_alive()
        assert c.state()['phase'] == 'idle'
        assert c.worker is None and not c.readers and not c.frames
    finally:
        release.set()
        if closer.ident:
            closer.join(10)
        c.close()
    with pytest.raises(HttpError, match='关闭'):
        c.load('agilex-cobot-magic')


def test_frame_requires_health_freshness_and_matching_generation():
    c = Console({'agilex-cobot-magic': config()})
    try:
        c.config = config()
        c.phase = 'connected'
        c.frames['head'] = (b'jpeg', time.monotonic(), time.time())
        c.health_at = time.monotonic()
        c.camera_health = {'head': True}
        assert c.frame('head', 0) == b'jpeg'
        with pytest.raises(HttpError, match='切换'):
            c.frame('head', 1)
        c.camera_health['head'] = False
        with pytest.raises(HttpError, match='实时'):
            c.frame('head', 0)
        c.camera_health['head'] = True
        c.health_at -= 60
        assert not c.state()['cameras'][0]['live']
        with pytest.raises(HttpError):
            c.frame('head', 0)
        c.health_at = time.monotonic()
        c.frames['head'] = (b'jpeg', time.monotonic() - 60, time.time() - 60)
        with pytest.raises(HttpError):
            c.frame('head', 0)
    finally:
        c.close()


def wait_for(predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if predicate():
            return
        threading.Event().wait(.01)
    raise AssertionError('observable state did not arrive')


def test_mjpeg_reads_each_frame_id_once_and_rejects_a_truncated_part():
    stop = threading.Event()
    def part(frame_id, body=b'\xff\xd8jpeg\xff\xd9'):
        return (f'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 8\r\n'
                f'X-Frame-Id: {frame_id}\r\n\r\n').encode() + body + b'\r\n'
    data = part(1) + part(1) + part(2) + part(3, b'bad')
    source = JsonServer({('GET', '/stream'): lambda q, b: Binary(
        data, 'multipart/x-mixed-replace; boundary=frame')}, port=0).start()
    try:
        frames = adapters.mjpeg_frames(source.url+'/stream', 1, stop)
        assert next(frames) == (b'\xff\xd8jpeg\xff\xd9', 1)
        assert next(frames) == (b'\xff\xd8jpeg\xff\xd9', 2)
        with pytest.raises(ValueError, match='不完整'):
            next(frames)
    finally:
        source.stop()


@pytest.mark.parametrize('rtsp', [False, True])
def test_unrecorded_external_views_expire_on_session_change_and_ignore_late_snapshots(monkeypatch, rtsp):
    from types import SimpleNamespace
    from steward.ego.real.observation import Frames

    cfg = config()
    cfg.pop('materials_url', None)
    opened = threading.Event()
    def offline(url):
        opened.set()
        raise ConnectionError('RTSP offline')
    monkeypatch.setattr('steward.ego.real.console.third_camera.open_rtsp', offline)
    if not rtsp:
        cfg['third_camera'].pop('rtsp_url')
    motion = SimpleNamespace(task=object(), wam_recorder=None, lock=threading.Lock())
    agent = SimpleNamespace(frames=Frames(cfg), motion=motion, close=lambda: None)
    requested, release = threading.Event(), threading.Event()
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        if len(calls) == 2:
            requested.set()
            release.wait(3)
        return b'\xff\xd8external\xff\xd9', 'image/jpeg'

    monkeypatch.setattr(service, 'fetch', fetch)
    monkeypatch.setattr(service, 'read_json', lambda *a: dict(running=True, topics={'third': True},
                                                              age_ms=4, width=1280, height=720, fps=30))
    monkeypatch.setitem(service.BOOT_ADAPTERS, cfg['model'], lambda *_: [])
    monkeypatch.setattr(Console, '_camera', lambda self, camera: self.cancel.wait())
    monkeypatch.setattr(Console, '_health', lambda *_: None)
    c = Console({cfg['id']: cfg}, agent_factory=lambda *_: agent)
    try:
        c.load(cfg['id'])
        assert requested.wait(3)
        if rtsp:
            assert opened.wait(1)
        wait_for(lambda: any(d['id'] == 'third' and d['status'] == 'online' for d in c.devices))
        assert agent.frames.select(['third'])[0]['camera'] == 'third'
        with motion.lock:
            motion.task = None
            agent.frames.new_session()
        assert calls == [cfg['third_camera']['snapshot_url']]*2
    finally:
        release.set()
        c.close()
    assert agent.frames.ranges()['third'] is None


def test_http_connect_live_frames_health_loss_and_disconnect(monkeypatch):
    from urllib.request import urlopen
    healthy = threading.Event()
    healthy.set()
    third = dict(running=True, topics={'third': True}, age_ms=5, width=1280, height=720, fps=30)
    jpeg = b'\xff\xd8fixture\xff\xd9'
    source = JsonServer({
        ('GET', '/status'): lambda q, b: {'topics': {k: healthy.is_set() for k in ('f', 'l', 'r')}},
        ('GET', '/third'): lambda q, b: third,
        ('GET', '/snapshot'): lambda q, b: Binary(jpeg, 'image/jpeg'),
        ('GET', '/ego/summary'): lambda q, b: {'mode': 'fake', 'ready': True},
    }, port=0).start()
    c = http = None
    try:
        value = config()
        value.update(camera_status_url=source.url+'/status', runtime_url=source.url, health_interval_s=.2)
        value.pop('materials_url', None)
        value['third_camera']['status_url'] = source.url+'/third'
        for camera in value['cameras']:
            camera['snapshot_url'] = source.url+'/snapshot'
        monkeypatch.setitem(service.BOOT_ADAPTERS, value['model'], lambda cfg, emit: [])
        c = Console({value['id']: value})
        http = make_server(c, 0, host='127.0.0.1').start()
        with urlopen(http.url+'/console') as response:
            assert b'/console/app.js' in response.read()
        assert call('GET', http.url+'/api/state')['phase'] == 'idle'
        result = call('POST', http.url+'/api/connect', {'id': value['id']})
        wait_for(lambda: all(camera['live'] for camera in c.state()['cameras']) and len(c.state()['cameras']) == 3)
        def third_device():
            return next(d for d in c.state()['devices'] if d['id'] == 'third')
        wait_for(lambda: third_device()['status'] == 'online')
        assert third_device()['detail'] == '1280×720 · 30 FPS'
        assert third_device()['address'] == value['third_camera']['rtsp_url']
        third['age_ms'] = 6000
        wait_for(lambda: third_device()['status'] == 'unavailable')
        assert all(camera['live'] for camera in c.state()['cameras'])
        third['age_ms'] = 10
        wait_for(lambda: third_device()['status'] == 'online')
        with urlopen(http.url+f"/api/camera/frame?id=head&generation={result['generation']}") as response:
            assert response.read() == jpeg
            assert response.headers['Cache-Control'] == 'no-store'
        wait_for(lambda: c.state()['runtime'] is not None)
        assert c.state()['runtime']['mode'] == 'fake'
        assert not c.state()['agent']['connected']
        with pytest.raises(HttpError, match='启用 Agent') as rejected:
            call('POST', http.url+'/api/chat', {'text': 'navigate'})
        assert rejected.value.status == 409
        healthy.clear()
        wait_for(lambda: not any(camera['live'] for camera in c.state()['cameras']))
        with pytest.raises(HttpError, match='实时') as offline:
            call('GET', http.url+f"/api/camera/frame?id=head&generation={result['generation']}")
        assert offline.value.status == 503
        call('POST', http.url+'/api/disconnect', {})
        assert c.state()['phase'] == 'idle'
        assert not c.readers
    finally:
        if http:
            http.stop()
        if c:
            c.close()
        source.stop()


def test_console_routes_only_operator_messages_and_stops_agent_before_unload(monkeypatch):
    calls = []
    class Agent:
        def state(self):
            return {'connected': True, 'busy': False, 'messages': []}
        def send(self, text):
            calls.append(('send', text))
            return {'accepted': True}
        def stop(self, *, operator=False):
            assert operator
            calls.append(('stop',))
            return {'active': None}
        def close(self):
            calls.append(('close',))
        def set_context(self, text, previous):
            calls.append(('context', text, previous))
            return {'task_context': text}
    value = config()
    value.pop('third_camera', None)
    value.pop('materials_url', None)
    monkeypatch.setitem(service.BOOT_ADAPTERS, value['model'], lambda cfg, emit: [])
    monkeypatch.setattr(Console, '_camera', lambda self, camera: self.cancel.wait())
    monkeypatch.setattr(Console, '_health', lambda self, config: None)
    c = Console({value['id']: value}, agent_factory=lambda cfg, emit: Agent())
    http = make_server(c, 0, host='127.0.0.1').start()
    try:
        call('POST', http.url+'/api/connect', {'id': value['id']})
        wait_for(lambda: c.state()['phase'] == 'connected')
        c.emit('DEBUG', 'fixture', 'diagnostic only')
        assert c.state()['agent']['messages'] == []
        assert call('POST', http.url+'/api/chat', {'text': '只读任务', 'generation': c.generation, 'owner': 'a'*32})['accepted']
        assert call('POST', http.url+'/api/chat/stop', {})['active'] is None
        generation = c.state()['generation']
        with pytest.raises(HttpError, match='切换'):
            call('POST', http.url+'/api/context', {'text': '旧页面', 'previous': '', 'generation': generation-1})
        assert call('POST', http.url+'/api/context', {'text': '位置资料', 'previous': '', 'generation': generation}) == {'task_context': '位置资料'}
        call('POST', http.url+'/api/disconnect', {})
        assert calls == [('send', '只读任务'), ('stop',), ('context', '位置资料', ''), ('close',)]
        with pytest.raises(HttpError):
            call('POST', http.url+'/api/chat', {'text': '配置已断开'})
    finally:
        http.stop()
        c.close()


def test_task_context_persists_per_robot_and_rejects_busy_or_stale_edits(tmp_path):
    from types import SimpleNamespace
    from steward.ego.real.console.chat import RealChat
    motion = SimpleNamespace(begin=lambda: None, stop=lambda: None)
    cfg = {'id': 'fixture', 'name': 'Fixture robot'}
    chat = RealChat(cfg, motion, tmp_path, tmp_path/'absent.env')
    chat.set_context('物料资料', '')
    assert RealChat(cfg, motion, tmp_path, tmp_path/'absent.env').context() == '物料资料'
    assert RealChat({**cfg, 'id': 'another'}, motion, tmp_path, tmp_path/'absent.env').context() == ''
    with pytest.raises(HttpError, match='其他页面'):
        chat.set_context('覆盖内容', '')
    chat.agents['robot'].busy = True
    with pytest.raises(HttpError, match='执行期间'):
        chat.set_context('', '物料资料')
    chat.agents['robot'].busy = False
    chat.set_context('', '物料资料')
    assert RealChat(cfg, motion, tmp_path, tmp_path/'absent.env').context() == ''


def test_failed_context_save_keeps_previous_context(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from steward.ego.real.console.chat import RealChat
    chat = RealChat({'id': 'fixture', 'name': 'Fixture robot'}, SimpleNamespace(begin=lambda: None, stop=lambda: None),
                    tmp_path, tmp_path/'absent.env')
    chat.set_context('原内容', '')
    def fail_replace(self, target):
        raise OSError('fixture disk write failure')
    monkeypatch.setattr(Path, 'replace', fail_replace)
    with pytest.raises(OSError):
        chat.set_context('新内容', '原内容')
    assert chat.context() == chat.context_path.read_text() == '原内容'
    assert not list(chat.context_path.parent.glob('.context-*'))


def test_main_thinking_level_is_scoped_to_the_connected_robot(tmp_path):
    from steward.ego.real.console.chat import ConsoleAgent
    cfg = config()
    cfg.pop('arm_pose', None)
    console = Console({})
    agent = ConsoleAgent(cfg, lambda *a: None, tmp_path, tmp_path/'missing.env', motion_enabled=False)
    console.phase, console.agent, console.generation = 'connected', agent, 3
    server = make_server(console, 0, '127.0.0.1').start()
    robot = agent.chat.agents['robot']

    def change(level, generation=3):
        return call('POST', server.url+'/api/chat/thinking', dict(generation=generation, level=level))

    try:
        assert console.state()['agent']['thinking_level'] == 'low'
        for bad in ('minimal', 'medium', None, True, []):
            with pytest.raises(HttpError) as err:
                change(bad)
            assert err.value.status == 400
        with pytest.raises(HttpError, match='切换或断开'):
            change('off', 2)
        for level in ('off', 'low', 'high', 'max'):
            assert change(level) == {'thinking_level': level}
            assert console.state()['agent']['thinking_level'] == level
        robot.busy = True
        with pytest.raises(HttpError, match='任务运行中'):
            change('off')
        robot.busy = False
        assert agent.new_session()['thinking_level'] == 'max'
    finally:
        robot.busy = False
        server.stop()
        console.close()


def test_new_session_rejects_busy_turn_and_preserves_context(tmp_path):
    from types import SimpleNamespace
    from steward.ego.real.console.chat import RealChat
    chat = RealChat({'id': 'fixture', 'name': 'Fixture robot'}, SimpleNamespace(begin=lambda: None, stop=lambda: None),
                    tmp_path, tmp_path/'absent.env')
    chat.set_context('保留的任务资料', '')
    agent = chat.agents['robot']
    agent.session_id = 'previous-session'
    chat.post_note('robot', '旧对话')
    agent.busy = True
    with pytest.raises(HttpError, match='执行期间'):
        chat.new_session()
    assert agent.session_id == 'previous-session'
    agent.busy = False
    chat.new_session()
    assert agent.session_id is None
    assert [m['text'] for m in chat.state()['messages']] == ['已开启新会话，请输入任务']
    assert chat.context() == chat.context_path.read_text() == '保留的任务资料'


def test_real_tool_details_preserve_json_beyond_preview_length(tmp_path):
    from types import SimpleNamespace
    from steward.ego.real.console.chat import RealChat
    chat = RealChat({'id': 'fixture', 'name': 'Fixture robot'}, SimpleNamespace(begin=lambda: None, stop=lambda: None),
                    tmp_path, tmp_path/'absent.env')
    agent = chat.agents['robot']
    chat._ingest(agent, json.dumps({'type': 'tool_call', 'callId': 'c1', 'tool': 'ego_state', 'input': {}}), None)
    result = {'state': 'failed', 'error': 'fixture', 'feedback': 'x' * 1600}
    chat._ingest(agent, json.dumps({'type': 'tool_result', 'callId': 'c1', 'status': 'completed',
                                   'result': json.dumps(result)}), None)
    entry = chat.state()['messages'][-1]
    assert json.loads(entry['text']) == result
    assert entry['input'] == {}
    assert entry['status'] == 'completed'


def test_web_thinking_matches_current_calls_and_replies_without_editing_chat(tmp_path):
    from types import SimpleNamespace
    import zstandard
    from steward.ego.real.console.chat import RealChat

    motion = SimpleNamespace(begin=lambda: None, stop=lambda: None)
    chat = RealChat({'id': 'test', 'name': 'Test'}, motion, tmp_path, tmp_path/'absent.env')
    robot = chat.agents['robot']
    robot.session_id = 'session-test'
    for call_id in ('first', 'second', 'parallel'):
        chat._ingest(robot, json.dumps(dict(type='tool_call', tool='monitor_wait', callId=call_id, input={})), None)
    chat._ingest(robot, json.dumps(dict(type='text', text='模拟回复')), None)
    path = tmp_path/'sessions'/'workspace'/robot.session_id/'session.v4.jsonl.zstd'
    path.parent.mkdir(parents=True)

    def frame(row):
        return zstandard.ZstdCompressor().compress((json.dumps(row) + '\n').encode())

    def output(reasoning, *parts):
        content = [dict(type='reasoning', text=reasoning), *parts]
        return frame(dict(type='assistant/message', time=int(time.time()*1000), data=dict(message=dict(content=content))))

    header = frame(dict(type='session', id=robot.session_id))
    path.write_bytes(header + output('模拟监控说明', {'type': 'tool-call', 'id': 'second'},
                                     {'type': 'tool-call', 'id': 'parallel'}))
    other = path.parent.parent/'session-other'/path.name
    other.parent.mkdir()
    other.write_bytes(frame(dict(type='session', id='session-other')) +
                      output('其他会话', {'type': 'tool-call', 'id': 'first'}))

    def snapshot():
        raw = chat.state()
        return {**raw['agents']['robot'], 'messages': raw['messages']}

    console = Console({})
    console.phase = 'connected'
    console.agent = SimpleNamespace(chat=chat, state=snapshot)
    try:
        messages = console.state()['agent']['messages']
        assert [m.get('thinking') for m in messages] == [None, '模拟监控说明', None, None]
        with path.open('ab') as stream:
            stream.write(output('模拟回复说明', dict(type='text', text='模拟回复')))
        now = console.state()['agent']['messages']
        assert now[-1]['thinking'] == '模拟回复说明'
        assert all('thinking' not in m for m in snapshot()['messages'])
        path.write_bytes(other.read_bytes())
        failed = console.state()['agent']
        assert failed['thinking_error'] and failed['messages'] == snapshot()['messages']
        path.write_bytes(header)
        assert 'thinking_error' not in console.state()['agent']
        chat.new_session()
        assert [m.get('thinking') for m in console.state()['agent']['messages']] == [None]
    finally:
        console.agent = None
        console.close()
        chat.close()


def test_session_tokens_follow_log_and_visual_requests_without_entering_tools(tmp_path, monkeypatch):
    import zstandard
    from steward.ego.real.console.chat import ConsoleAgent

    def frame(row):
        return zstandard.ZstdCompressor().compress((json.dumps(row) + '\n').encode())

    def response(query, body):
        content = json.dumps({'status': 'normal', 'evidence': 'fixture'})
        return dict(choices=[dict(message=dict(content=content))],
                    usage=dict(prompt_tokens=90, completion_tokens=4, total_tokens=94))

    model = JsonServer({('POST', '/chat/completions'): response}).start()
    monkeypatch.setenv('STEWARD_LOCAL_VLM_BASE_URL', model.url)
    monkeypatch.setenv('STEWARD_LOCAL_VLM_MODEL', 'fixture')
    cfg = config()
    cfg.pop('arm_pose', None)
    cfg['wam']['log_dir'] = str(tmp_path)
    console = Console({})
    agent = ConsoleAgent(cfg, lambda *a: None, tmp_path, tmp_path/'missing.env', motion_enabled=False)
    console.phase = 'connected'
    console.agent = agent
    zero = dict(input=0, output=0, missing=0)

    def usage():
        return console.state()['agent']['token_usage']

    try:
        assert usage() == dict(main=zero, monitor=zero)
        robot = agent.chat.agents['robot']
        robot.session_id = 'session-test'
        assert usage()['main'] is None
        path = tmp_path/'sessions'/'workspace'/robot.session_id/'session.v4.jsonl.zstd'
        path.parent.mkdir(parents=True)
        sample = dict(inputTokens=12, cacheReadTokens=80, outputTokens=6, reasoningTokens=3, totalTokens=98)
        stream = [dict(type='chunk', chunk=dict(type='usage', usage=sample))]
        message = dict(type='assistant/message', data=dict(message=dict(content=[]), usage=sample, stream=stream))
        path.write_bytes(frame(dict(type='session', id=robot.session_id)) + frame(message))
        for _ in range(2):
            assert usage() == dict(main=dict(input=92, output=6, missing=0), monitor=zero)
        with path.open('ab') as f:
            f.write(frame(dict(type='assistant/attempt', data=dict(stream=stream))))
            f.write(frame(dict(type='assistant/message', data=dict(message=dict(content=[])))))
        assert usage()['main'] == dict(input=184, output=12, missing=1)

        motion = agent.motion
        for index in (1, 2):
            motion.begin()
            motion.frames.update_health({'head': True})
            motion.frames.received('head', b'fixture'+bytes([index]))
            result = motion.monitor('analyze_scene', dict(provider='local', goal='fixture', cameras='head'))
            assert 'usage' not in result and 'token_usage' not in motion.state()
            expected = dict(input=90*index, output=4*index, missing=0)
            assert usage()['monitor'] == expected
            motion.stop()
            assert usage()['monitor'] == expected
        old = motion.monitor_tokens
        old.add_vision(None)
        assert usage()['monitor'] == dict(input=180, output=8, missing=1)
        agent.new_session()
        old.add_vision(dict(prompt_tokens=50, completion_tokens=3))
        assert usage() == dict(main=zero, monitor=zero)
    finally:
        console.close()
        model.stop()
