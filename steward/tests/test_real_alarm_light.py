"""Exercise the alarm light over a pseudo-terminal, never either robot serial device."""
import os
import select
import threading
import time

import pytest

from steward.ego.real.console.chat import ConsoleAgent
from steward.ego.real.console.server import make_server
from steward.ego.real.console.service import Console
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs, validate
from steward.ego.real.drivers import alarm_light, arm_restore
from steward.net import HttpError, call
from steward.world.chat import HarnessChat

OFF = bytes.fromhex('A0 00 00 A0')
GREEN = bytes.fromhex('A0 02 01 A3')
GREEN_FLASH = bytes.fromhex('A0 02 02 A4')
YELLOW = bytes.fromhex('A0 01 02 A3')
RED_FLASH = bytes.fromhex('A0 03 02 A5')
RED_BUZZER = bytes.fromhex('A0 07 02 A9')


@pytest.fixture
def fixture():
    master, slave = os.openpty()
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    cfg.pop('arm_pose')
    cfg['third_camera'].pop('drop_detection', None)
    cfg['alarm_light']['port'] = os.ttyname(slave)
    try:
        yield master, cfg
    finally:
        os.close(master)
        os.close(slave)


def frame(master, expected, timeout=2):
    assert select.select([master], [], [], timeout)[0], expected
    data = os.read(master, 4)
    assert data == expected
    return time.monotonic()


def test_agent_attention_is_explicit_timed_and_independent_of_faults(fixture, tmp_path):
    master, cfg = fixture
    agent = ConsoleAgent(cfg, lambda *_: None, tmp_path, tmp_path/'missing.env')
    motion = agent.motion
    def send(**args):
        return call('POST', motion.http.url+'/alarm-light', dict(token=motion.token, arguments=args))
    try:
        assert 'set_alarm_light' in motion.state()['tools']
        assert 'set_alarm_light' in agent.chat.system_prompt
        start = frame(master, OFF)
        assert frame(master, GREEN) - start >= .09
        with pytest.raises(HttpError):
            send(mode='attention', reason='inactive')
        motion.begin()
        with motion.lock:
            motion.last_result = dict(error='fixture')
        for args in ({}, {'mode': 'attention'}, {'mode': 'attention', 'reason': '  '},
                     {'mode': 'blue'}, {'mode': 'idle', 'port': '/dev/ttyUSB0'}):
            with pytest.raises(HttpError):
                send(**args)
        assert not select.select([master], [], [], .15)[0]
        result = send(mode='attention', reason='需人工移除障碍物')
        assert result == dict(state='succeeded', mode='attention', duration_s=6, physical_result='unconfirmed')
        frame(master, OFF)
        alarm = frame(master, RED_FLASH)
        assert send(mode='attention', reason='重复')['state'] == 'failed'
        assert send(mode='idle')['state'] == 'failed'
        motion.stop()
        motion.alarm_light.automatic('idle')
        assert motion.last_result == dict(error='fixture')
        assert 5.8 <= frame(master, OFF, 8) - alarm < 7.5
        frame(master, GREEN)
    finally:
        agent.close()
    frame(master, OFF)


def test_operator_presets_write_documented_frames_without_intervention_reason(fixture, tmp_path):
    master, cfg = fixture
    agent = ConsoleAgent(cfg, lambda *_: None, tmp_path, tmp_path/'absent.env')
    motion = agent.motion
    try:
        frame(master, OFF)
        frame(master, GREEN)
        motion.begin()
        motion.alarm_light.set_buzzer(True).result(2)
        for mode, raw in [
            ('red_flash', 'A0 03 02 A5'), ('buzzer', 'A0 04 02 A6'), ('red_flash_buzzer', 'A0 07 02 A9'),
            ('off', 'A0 00 00 A0'), ('red', 'A0 03 01 A4'), ('red_buzzer', 'A0 07 01 A8'),
            ('yellow', 'A0 01 01 A2'), ('yellow_flash', 'A0 01 02 A3'), ('yellow_buzzer', 'A0 05 01 A6'),
            ('yellow_flash_buzzer', 'A0 05 02 A7'), ('green_flash', 'A0 02 02 A4'),
            ('green_buzzer', 'A0 06 01 A7'), ('green_flash_buzzer', 'A0 06 02 A8'),
            ('buzzer_on', 'A0 04 01 A5'), ('green', 'A0 02 01 A3'),
        ]:
            result = call('POST', motion.http.url+'/alarm-light', dict(token=motion.token, arguments=dict(mode=mode)))
            assert result['state'] == 'succeeded' and result['mode'] == mode
            if mode != 'green':
                assert result['duration_s'] == (10 if mode in ('off', 'red', 'yellow') else 6)
            if mode != 'off':
                frame(master, OFF)
            frame(master, bytes.fromhex(raw))
        assert not motion.attention_requested
    finally:
        agent.close()
    frame(master, OFF)


def test_manual_red_survives_quick_reply_and_resumes_current_task_state(fixture, monkeypatch):
    master, cfg = fixture
    monkeypatch.setattr(alarm_light, 'SIGNAL_S', .6)
    light = alarm_light.AlarmLight(cfg, lambda *_: None)
    try:
        frame(master, OFF)
        frame(master, GREEN)
        light.automatic('task')
        frame(master, OFF)
        frame(master, GREEN_FLASH)
        assert light.request('red_flash', lambda: False).result(2)['state'] == 'succeeded'
        frame(master, OFF)
        start = frame(master, bytes.fromhex('A0 03 02 A5'))
        light.automatic('idle')
        assert frame(master, OFF) - start >= .5
        frame(master, GREEN)
    finally:
        light.close()


@pytest.mark.parametrize('cancel', [False, True])
def test_operator_turn_flashes_green_and_returns_steady_after_stop_or_error(fixture, tmp_path, monkeypatch, cancel):
    master, cfg = fixture
    agent = ConsoleAgent(cfg, lambda *_: None, tmp_path, tmp_path/'absent.env')
    release = threading.Event()
    monkeypatch.setattr(agent.chat, 'unavailable_reason', lambda key: None)

    def run(chat, robot, text, first):
        robot.before_turn()
        try:
            release.wait(4)
            if not cancel:
                chat._report(robot, '模拟任务失败')
        finally:
            robot.after_turn()
            robot.busy = False

    monkeypatch.setattr(HarnessChat, '_run', run)
    try:
        frame(master, OFF)
        frame(master, GREEN)
        agent.send('查询任务')
        frame(master, OFF)
        frame(master, GREEN_FLASH)
        if cancel:
            agent.motion.stop(operator=True)
        release.set()
        frame(master, OFF)
        frame(master, GREEN)
    finally:
        release.set()
        agent.close()
    frame(master, OFF)


def test_motion_switches_to_yellow_once_per_operation_and_returns_to_task(fixture, tmp_path, monkeypatch):
    master, cfg = fixture
    agent = ConsoleAgent(cfg, lambda *_: None, tmp_path, tmp_path/'absent.env')
    motion = agent.motion
    monkeypatch.setattr(arm_restore, 'load', lambda *_: {})
    def drive(tool, args, *rest, **options):
        if tool == 'lift_move':
            return dict(state='succeeded', feedback=dict(height=args['height_mm'], speed_rpm=0, fault_bits=0))
        return dict(state='succeeded', arrival_confirmed=True)

    monkeypatch.setattr(motion, '_run_driver', drive)
    pose = dict(name='fixture', follow_gripper=False)
    lift = dict(action='height', height_mm=150, timeout_s=5)
    plan = [[('lift_move', lift), ('load_arms_position', pose)], [('arms_zero', {})]]
    try:
        frame(master, OFF)
        frame(master, GREEN)
        motion.begin({'fixture': plan})
        motion.alarm_light.automatic('task')
        frame(master, OFF)
        frame(master, GREEN_FLASH)
        motion.state()
        with pytest.raises(HttpError):
            motion.execute('lift_move', {})
        assert not select.select([master], [], [], .15)[0]
        for tool, args in [
            ('load_arms_position', pose), ('arms_zero', dict(timeout_s=5)),
            ('control_gripper', dict(side='right', action='open')), ('lift_move', lift),
            ('move_for_duration', dict(direction='forward', duration_s=1)),
            ('navigate_to_pose', dict(x=0, y=0, heading_deg=0, map_name='test', timeout_s=5,
                                      position_tolerance_m=.1, heading_tolerance_deg=5)),
            ('wam_operate', dict(prompt='test', max_chunks=1)),
            ('run_composite_skill', dict(name='fixture')),
        ]:
            result = motion.execute(tool, args)
            assert result['state'] == 'succeeded', result
            for expected in (OFF, YELLOW, OFF, GREEN_FLASH):
                frame(master, expected)
        assert not select.select([master], [], [], .2)[0]
    finally:
        agent.close()


@pytest.mark.parametrize('early_idle', [False, True])
def test_background_wam_stays_yellow_until_driver_exits(fixture, tmp_path, monkeypatch, early_idle):
    master, cfg = fixture
    agent = ConsoleAgent(cfg, lambda *_: None, tmp_path, tmp_path/'absent.env')
    motion = agent.motion
    release = threading.Event()

    def drive(*args):
        assert release.wait(5)
        raise RuntimeError('mock WAM failure')

    monkeypatch.setattr(motion, '_run_driver', drive)
    try:
        frame(master, OFF)
        frame(master, GREEN)
        motion.begin()
        motion.alarm_light.automatic('task')
        assert motion.monitor('wam_start', dict(prompt='test', max_chunks=1))['state'] == 'running'
        for expected in (OFF, GREEN_FLASH, OFF, YELLOW):
            frame(master, expected)
        if early_idle:
            motion.alarm_light.automatic('idle')
        assert not select.select([master], [], [], .2)[0]
        release.set()
        assert motion.done.wait(2)
        assert motion.last_result['error'] == 'mock WAM failure'
        frame(master, OFF)
        frame(master, GREEN if early_idle else GREEN_FLASH)
    finally:
        release.set()
        agent.close()


def test_disabled_console_and_colliding_ports_never_write(fixture, tmp_path):
    master, cfg = fixture
    agent = ConsoleAgent(cfg, lambda *_: None, tmp_path, tmp_path/'absent.env', motion_enabled=False)
    try:
        assert 'set_alarm_light' not in agent.motion.state()['tools']
        assert 'set_alarm_light' not in agent.chat.system_prompt
        with pytest.raises(HttpError):
            agent.motion.set_alarm_light(dict(mode='idle'))
    finally:
        agent.close()
    cfg['lift']['port'] = cfg['alarm_light']['port']
    with pytest.raises(ValueError, match='共用串口'):
        validate(cfg)
    alias = tmp_path/'lift'
    alias.symlink_to(cfg['alarm_light']['port'])
    cfg['lift']['port'] = str(alias)
    light = alarm_light.AlarmLight(cfg, lambda *_: None)
    try:
        assert light.request('attention', lambda: False).result(2)['state'] == 'failed'
    finally:
        light.close()
    assert not select.select([master], [], [], .1)[0]


def test_pending_command_cancellation_and_disconnect_silence_alarm(fixture):
    master, cfg = fixture
    light = alarm_light.AlarmLight(cfg, lambda *_: None)
    try:
        frame(master, OFF)
        frame(master, GREEN)
        light.set_buzzer(True).result(2)
        assert light.request('attention', lambda: True).result(2)['state'] == 'cancelled'
        assert not select.select([master], [], [], .2)[0]
        assert light.request('attention', lambda: False).result(2)['state'] == 'succeeded'
        frame(master, OFF)
        frame(master, RED_BUZZER)
    finally:
        light.close()
    frame(master, OFF)
    assert not light._worker.is_alive()


def test_all_audible_modes_default_to_red_flash_with_original_result(fixture, monkeypatch):
    master, cfg = fixture
    monkeypatch.setattr(alarm_light, 'GAP_S', .005)
    light = alarm_light.AlarmLight(cfg, lambda *_: None)
    try:
        frame(master, OFF)
        frame(master, GREEN)
        assert not light.buzzer_enabled
        for mode in ('buzzer', 'buzzer_on', 'green_buzzer', 'green_flash_buzzer', 'yellow_buzzer',
                     'yellow_flash_buzzer', 'red_buzzer', 'red_flash_buzzer', 'attention'):
            result = light.request(mode, lambda: False).result(2)
            assert result == dict(state='succeeded', mode=mode, duration_s=6, physical_result='unconfirmed')
            frame(master, OFF)
            frame(master, RED_FLASH)
            assert '红灯闪烁' in light.status[1] and '蜂鸣' not in light.status[1]
    finally:
        light.close()


def test_console_gate_mutes_active_alert_and_never_replays_it(fixture, tmp_path, monkeypatch):
    master, cfg = fixture
    monkeypatch.setattr(alarm_light, 'SIGNAL_S', 1.6)
    console = Console({cfg['id']: cfg})
    agent = ConsoleAgent(cfg, console.emit, tmp_path, tmp_path/'missing.env')
    console.agent, console.phase, console.config, console.buzzer_nonce = agent, 'connected', cfg, 'once'
    server = make_server(console, 0, '127.0.0.1').start()

    def state():
        return call('GET', server.url+'/api/state')

    def send(**body):
        return call('POST', server.url+'/api/alarm-light/buzzer', body)

    try:
        light = agent.motion.alarm_light
        frame(master, OFF)
        frame(master, GREEN)
        assert state()['buzzer_enabled'] is False
        assert 'buzzer_enabled' not in agent.motion.state()
        first = dict(enabled=True, generation=0, nonce='once')
        for invalid in (dict(first, generation=1), dict(first, enabled=1), dict(first, extra=True)):
            with pytest.raises(HttpError):
                send(**invalid)
        assert send(**first) == {'enabled': True}
        with pytest.raises(HttpError):
            send(**first)
        assert state()['buzzer_enabled'] and not select.select([master], [], [], .15)[0]
        light.request('attention', lambda: False).result(2)
        frame(master, OFF)
        start = frame(master, RED_BUZZER)
        time.sleep(.5)
        send(generation=0, nonce=state()['buzzer_nonce'], enabled=False)
        frame(master, OFF)
        frame(master, RED_FLASH)
        assert not state()['buzzer_enabled']
        send(generation=0, nonce=state()['buzzer_nonce'], enabled=True)
        assert 1.45 <= frame(master, OFF) - start < 2.1
        frame(master, GREEN)
    finally:
        server.stop()
        console.close()
    frame(master, OFF)
    new_light = alarm_light.AlarmLight(cfg, lambda *_: None)
    try:
        assert not new_light.buzzer_enabled
    finally:
        new_light.close()
