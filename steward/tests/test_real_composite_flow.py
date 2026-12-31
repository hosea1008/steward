"""Exercise the turn scheduler with fake feedback and no hardware transports."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import threading

import pytest

from steward.ego.real import composite
from steward.ego.real.console import composite_plans
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.console.skills import SkillCatalog
from steward.ego.real.drivers import arm_restore
from steward.ego.real.drop_detection import DropWatch
from steward.ego.real.motion import Motion
from steward.net import HttpError

ITEM = dict(label='A', x=0, y=0, heading_deg=0, height_mm=150, goal='watch grip', prompt='pick one', max_chunks=8)
NEXT = dict(ITEM, label='B', x=2, height_mm=350, goal='watch B')


@pytest.fixture
def robot(tmp_path, monkeypatch):
    catalog = SkillCatalog()
    config = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    motion = Motion(config, lambda *a: None, positions_root=tmp_path)
    arms = {s: dict(joints_deg=[0]*6, max_joint_span_deg=0) for s in ('left', 'right')}
    r = SimpleNamespace(m=motion, calls=[], opened=True, arms=arms, mode='', x=0, height=150,
                        reverse=threading.Event(), home=threading.Event(), started=threading.Event())
    motion.poses = SimpleNamespace(both_open=lambda: r.opened, select=lambda: dict(arms=arms),
                                   joint_motion=lambda: dict(age_ms=0, arms=arms))
    motion.prepare_turn()
    motion.begin_prepared(catalog.composites, raised_return_prompts=catalog.raised_return_prompts,
                          left_arm_prompts=catalog.left_arm_prompts)
    motion.task._spawn = lambda *a: None
    monkeypatch.setattr(arm_restore, 'load', lambda *a: {})
    map_name = config['navigation']['map']
    motion.query_locations = lambda *a: dict(state='succeeded', locations=[
        dict(map_name=map_name, x=0, y=0, location_code='A')])

    def drive(tool, args, target, cancelled, operator_stop, task=None, **kw):
        r.calls.append(tool)
        ok = dict(state='succeeded')
        if tool == 'wam_operate':
            while not task.finish.wait(.01):
                if cancelled():
                    return dict(state='failed')
            return dict(ok, execution_complete=True, stop=dict(command_stream_stopped=r.mode != 'bad_stop'))
        if tool == 'arms_zero':
            if r.mode == 'fail_zero':
                return dict(state='failed', error='zero failed')
            if kw.get('zero_started') and r.mode != 'no_signal':
                r.started.set()
                kw['zero_started'].set()
                if r.mode in ('overlap', 'cancel', 'fail_retreat'):
                    assert r.reverse.wait(2)
            r.home.set()
            return dict(ok, arrival_confirmed=True)
        if tool == 'move_for_duration':
            if r.mode == 'overlap':
                assert r.started.is_set() and not r.home.is_set()
            if r.mode == 'no_signal':
                assert r.home.is_set()
            r.reverse.set()
            if r.mode == 'cancel':
                assert operator_stop.wait(2) and cancelled()
                return dict(state='failed')
            if r.mode == 'fail_retreat':
                return dict(state='failed')
            r.x -= .3
            return dict(ok, command_stream_complete=True, stop=dict(write_acknowledged=True))
        if tool == 'get_navigation_state':
            return dict(ok, pose=dict(x=r.x, y=0, heading_deg=0), pose_valid=True, location_lost=False,
                        map_name=map_name, scheduler_status=0, navigation_status=dict(status=0, map_name=map_name))
        if tool == 'navigate_to_pose':
            assert r.home.is_set()
            r.x = args['x']
            return dict(ok, navigation_status=3, distance_error_m=0, heading_error_deg=0)
        if tool == 'get_lift_state':
            return dict(ok, height_mm=r.height, speed_rpm=0, fault_bits=0)
        if tool == 'lift_move':
            if args['height_mm'] != 150:
                assert r.home.is_set()
            r.height = args['height_mm']
            return dict(ok, feedback=dict(height=r.height, speed_rpm=0, fault_bits=0))
        if tool == 'control_gripper':
            r.opened = r.mode != 'closed'
            return dict(ok, commanded_sides=[args['side']], action='open')
        assert tool == 'load_arms_position'
        return dict(ok, arrival_confirmed=True)

    motion._run_driver = drive
    r.run = lambda **kw: motion.execute(composite.TOOL, dict(name='visit_and_pick', **kw))
    r.choose = lambda res: r.run(review_id=res['review_id'], choice='small')
    try:
        yield r
    finally:
        motion.close()
        catalog.close()


@pytest.mark.parametrize('mode', ['overlap', 'no_signal'])
def test_release_then_transfer_and_reject_replayed_choice(robot, mode):
    r = robot
    r.mode = mode
    first = r.run(items=[ITEM, NEXT])
    assert first['state'] == 'awaiting_review', first
    second = r.choose(first)
    assert second['state'] == 'awaiting_review', second
    assert r.m.task.policy['goal'] == 'watch B'
    assert r.reverse.is_set() and r.x == 2 and r.height == 350
    assert second['completed_items'] == 1 and second['label'] == 'B'
    with pytest.raises(HttpError):
        r.choose(first)
    assert r.choose(second)['state'] == 'succeeded'
    assert r.calls.count('wam_operate') == 2 and r.calls.count('move_for_duration') == 1
    with pytest.raises(HttpError):
        r.choose(second)


def test_repeat_without_departure(robot):
    r = robot
    first = r.run(items=[dict(ITEM, repeat=2)])
    result = r.choose(r.choose(first))
    assert result['completed_items'] == 2
    assert r.calls.count('control_gripper') == 2
    assert not r.reverse.is_set() and 'navigate_to_pose' not in r.calls


@pytest.mark.parametrize('mode', ['closed', 'fail_zero', 'fail_retreat', 'bad_stop'])
def test_uncertain_stop_or_failed_branch_does_not_advance(robot, mode):
    r = robot
    r.mode = mode
    first = r.run(items=[ITEM, NEXT])
    assert r.choose(first)['state'] == 'failed'
    assert r.calls.count('wam_operate') == 1 and 'navigate_to_pose' not in r.calls
    assert r.reverse.is_set() == (mode == 'fail_retreat')
    if mode == 'bad_stop':
        assert 'load_arms_position' not in r.calls
    with pytest.raises(HttpError):
        r.choose(first)


def test_stop_during_overlap(robot):
    r = robot
    r.mode = 'cancel'
    first = r.run(items=[ITEM, NEXT])
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(r.choose, first)
        assert r.reverse.wait(3)
        r.m.stop(operator=True)
        assert result.result()['state'] == 'failed'
    assert 'navigate_to_pose' not in r.calls and r.m.flow_done.is_set()


def test_drop_revokes_review_even_after_ack(robot):
    r = robot
    first = r.run(items=[ITEM])
    task = r.m.task
    task.drops = DropWatch(task, r.m.emit, None)
    with task.cv:
        task.drops._interrupt()
    with pytest.raises(HttpError):
        r.choose(first)
    assert 'control_gripper' not in r.calls


@pytest.mark.parametrize('bad', [dict(height_mm=0), dict(repeat=50), dict(prompt=''), dict(tool='arms_zero')])
def test_validate_whole_list_before_motion(robot, bad):
    with pytest.raises(HttpError):
        robot.run(items=[ITEM, dict(NEXT, **bad)])
    assert robot.calls == []


def test_editor_resolves_named_steps_without_a_factory_or_wam(robot):
    text = """```steward-composite
name: repeated
for_each: items
steps:
  - skill: {name: reset}
```
```steward-composite
name: reset
steps:
  - arms_zero: {open_grippers: false, timeout_s: 20}
```"""
    robot.m.composites = composite_plans.parse(text)
    result = robot.m.execute(composite.TOOL, dict(name='repeated', items=[dict(repeat=2)]))
    assert result['state'] == 'succeeded' and robot.calls == ['arms_zero', 'arms_zero']
    for invalid in ['repeated', 'missing']:
        with pytest.raises(ValueError):
            composite_plans.parse(text.replace('{name: reset}', '{name: ' + invalid + '}'))


def test_no_retreat_far_from_any_bin(robot):
    robot.x = -2
    first = robot.run(items=[dict(ITEM, x=-2), NEXT])
    second = robot.choose(first)
    assert second['state'] == 'awaiting_review' and robot.x == 2
    assert not robot.reverse.is_set()


def test_standalone_finish_allows_review_but_another_motion_invalidates_it(robot):
    first = robot.run(items=[ITEM, NEXT])
    robot.m.monitor('wam_finish', dict(operation_id=first['review_id']))
    assert robot.m.done.wait(2)
    second = robot.choose(first)
    assert second['state'] == 'awaiting_review'
    robot.m.monitor('wam_finish', dict(operation_id=second['review_id']))
    assert robot.m.done.wait(2)
    robot.m.execute('arms_zero', dict(timeout_s=15))
    with pytest.raises(HttpError):
        robot.choose(second)
    assert robot.calls.count('control_gripper') == 1


def test_unstowed_arm_prevents_first_departure(robot):
    robot.arms['right']['joints_deg'][0] = 20
    assert robot.run(items=[NEXT])['state'] == 'failed'
    assert not robot.calls


def test_missing_monitor_prevents_wam(robot):
    def unavailable(args):
        raise HttpError(503, 'offline')
    robot.m.task.manage = unavailable
    response = robot.run(items=[ITEM])
    assert response['state'] == 'failed' and '监控准备失败' in response['error']
    assert 'wam_operate' not in robot.calls and response['steps'][0]['tool'] == 'move_to_target'


def test_declarations_reject_unbounded_overlap_and_missing_decisions():
    catalog = SkillCatalog()
    try:
        text = catalog.detail('composite-skills')['text']
        for source, replacement in [('speed: 0.2', 'speed: 0.4'), ('agent_review:', 'skill:'),
                                    ('place_small_in_bin, large:', 'visit_and_pick, large:'),
                                    ('goal: $goal', 'goal: literal')]:
            assert source in text
            with pytest.raises(ValueError):
                composite_plans.parse(text.replace(source, replacement))
    finally:
        catalog.close()


def test_large_item_rule_applies_to_individual_and_sequential_wam_calls(robot):
    catalog = SkillCatalog()
    try:
        prompt, = catalog.raised_return_prompts
    finally:
        catalog.close()
    m = robot.m
    op = m.monitor('wam_start', dict(prompt=prompt, max_chunks=8))
    assert m.task.arm_return.require_raised
    m.monitor('wam_finish', dict(operation_id=op['operation_id']))
    assert m.done.wait(2)
    first = robot.run(items=[dict(ITEM, prompt=prompt), ITEM])
    assert first['state'] == 'awaiting_review' and m.task.arm_return.require_raised
    second = robot.choose(first)
    assert second['state'] == 'awaiting_review' and not m.task.arm_return.require_raised


def test_alternating_grasp_sides_select_wrist_and_only_offer_matching_release(robot):
    m = robot.m
    tape = dict(ITEM, prompt=next(iter(m.left_arm_prompts)))
    first = robot.run(items=[ITEM, tape, ITEM])
    assert first['choices'] == ['small', 'large']
    second = robot.choose(first)
    assert second['operation']['arm'] == 'left' and second['choices'] == ['left_small']
    assert m.task.policy['cameras'] == 'head,left_wrist,third'
    assert m.task.drop_arm == 'left' and not m.task.arm_return.require_raised
    with pytest.raises(HttpError):
        robot.choose(second)
    assert robot.calls.count('control_gripper') == 1
    third = robot.run(review_id=second['review_id'], choice='left_small')
    assert third['operation']['arm'] == 'right' and third['choices'] == ['small', 'large']
    assert m.task.policy['cameras'] == 'head,right_wrist,third'
    release = next(step['result'] for step in third['steps'] if step['tool'] == 'place_left_small_in_bin')
    assert release['steps'][1]['arguments']['name'] == '左臂下放小物体姿态'
    assert release['steps'][2]['arguments'] == dict(side='left', action='open')
    assert robot.choose(third)['completed_items'] == 3
