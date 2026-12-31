"""Bounded iteration over reviewed composites. Only a turn can own a pending decision."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import re
import time

from steward.net import HttpError
from . import composite, monitoring


@dataclass(frozen=True)
class Flow:
    """A static step list with flat, typed inputs and optional WAM decision branches."""

    steps: tuple
    fields: frozenset
    choices: dict
    overlap: bool


@dataclass(frozen=True)
class Review:
    name: str
    operation_id: str
    rows: tuple
    index: int
    choices: dict


def _leaf(plans, name):
    value = plans.get(name) if isinstance(name, str) else None
    if not isinstance(value, (tuple, composite.Travel)):
        raise ValueError(f'子组合 {name} 必须是已声明的基础组合，禁止循环或嵌套迭代')
    if isinstance(value, tuple) and any(tool == 'observe_robot' for stage in value for tool, _ in stage):
        raise ValueError('带图像的组合须单独交给 Agent 调用')
    return value


def compile_flow(data, plans):
    """Resolve names at catalog load. Item values cannot choose tools or edit steps."""
    if data.keys() - {'name', 'for_each', 'steps', 'overlap'} or data.get('for_each') != 'items':
        raise ValueError('迭代组合只支持 for_each: items')
    steps = data['steps']
    fields, calls, choices = set(), [], {}
    overlap = data.get('overlap')
    if 'overlap' in data and overlap != 'return_and_retreat':
        raise ValueError('未知的重叠执行条件')

    def params(obj, keys):
        if not isinstance(obj, dict) or obj.keys() != set(keys):
            raise ValueError(f'步骤参数需为 {sorted(keys)}')
        for ref in obj.values():
            if not isinstance(ref, str) or not re.fullmatch(r'\$[a-z][a-z_0-9]{0,63}', ref) or ref in ('$repeat', '$label'):
                raise ValueError('迭代参数只接受 $字段 引用，label 和 repeat 保留')
            fields.add(ref[1:])
        return {key: ref[1:] for key, ref in obj.items()}

    for i, step in enumerate(steps):
        if not isinstance(step, dict) or len(step) != 1:
            raise ValueError('每一步需要一个声明')
        kind, spec = next(iter(step.items()))
        monitor = None
        if kind == 'parallel':
            if (not isinstance(spec, list) or len(spec) != 2
                    or any(not isinstance(v, dict) or len(v) != 1 for v in spec)):
                raise ValueError('迭代并行组需要一个 skill 和一个 monitor_manage')
            group = {k: v for part in spec for k, v in part.items()}
            if group.keys() != {'skill', 'monitor_manage'}:
                raise ValueError('迭代只允许监控准备与一个子组合并行')
            monitor = params(group['monitor_manage'], {'goal'})
            kind, spec = 'skill', group['skill']
        if kind == 'skill':
            if not isinstance(spec, dict) or 'name' not in spec:
                raise ValueError('skill 需要固定名称')
            name = spec['name']
            travel = isinstance(_leaf(plans, name), composite.Travel)
            keys = {'x', 'y', 'heading_deg', 'height_mm'} if travel else set()
            refs = params({k: v for k, v in spec.items() if k != 'name'}, keys)
            calls.append((name, refs, monitor))
        elif kind == 'monitor_manage':
            calls.append((None, {}, params(spec, {'goal'})))
        elif kind == 'wam_start':
            if i != len(steps)-2 or not any(m for _, _, m in calls):
                raise ValueError('wam_start 需要先声明监控，且紧接最后的 agent_review')
            calls.append((None, params(spec, {'prompt', 'max_chunks'}), None))
        elif kind == 'agent_review':
            if (i != len(steps)-1 or not i or 'wam_start' not in steps[i-1]
                    or not isinstance(spec, dict) or spec.keys() != {'choices'}
                    or not isinstance(spec['choices'], dict) or not spec['choices']):
                raise ValueError('agent_review 需紧跟 wam_start 并声明 choices')
            for key, name in spec['choices'].items():
                if not re.fullmatch('[a-z][a-z0-9_-]{0,63}', key) or isinstance(_leaf(plans, name), composite.Travel):
                    raise ValueError('决策分支须引用固定动作组合')
                choices[key] = name
        else:
            raise ValueError(f'未知的迭代步骤 {kind}')
    if not calls or (not choices and (overlap or not all(name for name, _, _ in calls))):
        raise ValueError('迭代需要子组合，WAM 只允许在决策点交回 Agent')
    if overlap:
        travel = plans.get(calls[0][0])
        if (not isinstance(travel, composite.Travel) or travel.radius_m > 1
                or travel.retreat['speed'] > .2 or travel.retreat['duration_s'] > 1.5):
            raise ValueError('提前直退要求首步为移动组合，库位半径最多 1 m，后退最多 0.2 m/s、1.5 秒')
    return Flow(tuple(calls), frozenset(fields), choices, bool(overlap))


def bind(flow, items, plans, validate, map_name):
    """Check the complete list before submitting its first action. Never interpret item text as code."""
    if not isinstance(items, list) or not items or len(items) > 50:
        raise HttpError(400, 'items 必须包含 1–50 行')
    rows = []
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict) or item.keys() - {'repeat', 'label'} != flow.fields:
            raise HttpError(400, f'第 {i} 行需提供 {sorted(flow.fields)}，可选 label、repeat')
        count, label = item.get('repeat', 1), item.get('label', str(i))
        if (type(count) is not int or count < 1 or len(rows)+count > 50
                or not isinstance(label, str) or not 1 <= len(label) <= 128):
            raise HttpError(400, 'label 限 1–128 字符，repeat 为正整数，展开最多 50 项')
        bound = []
        for name, refs, monitor in flow.steps:
            goal = monitoring.prompt(item[monitor['goal']]) if monitor else None
            args = {k: item[field] for k, field in refs.items()}
            if name:
                if isinstance(plans[name], composite.Travel):
                    composite.destination(plans[name], args, map_name, validate)
                args['name'] = name
            elif not goal:
                args = validate('wam_operate', args)
            bound.append((name, args, goal))
        rows.extend([(label, tuple(bound))] * count)
    return tuple(rows)


def release_end(plan):
    """Only a successful open followed by a standalone zero can share departure."""
    return (len(plan) >= 2 and len(plan[-1]) == len(plan[-2]) == 1
            and plan[-1][0][0] == 'arms_zero' and not plan[-1][0][1]['open_grippers']
            and plan[-2][0][0] == 'control_gripper' and plan[-2][0][1]['action'] == 'open')


def _finish(motion, task, review, check):
    """Keep control with WAM until both its worker and measured joint motion settle."""
    op = {'operation_id': review.operation_id}
    task.wam(op, True)
    deadline = time.monotonic() + 10
    while not motion.done.wait(.025):
        check()
        if time.monotonic() >= deadline:
            raise HttpError(504, '等待 WAM 停止超时，请检查当前操作状态')
    check()
    status = task.wam(op, False)
    stop = status.get('stop') or {}
    if (status['state'] != 'succeeded' or not status.get('execution_complete')
            or not stop.get('command_stream_stopped') or stop.get('forced') or stop.get('error')):
        raise HttpError(409, 'WAM 未正常结束，后续动作已取消，请核实现场')
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        check()
        try:
            sample = motion.poses.joint_motion()
        except HttpError:
            time.sleep(.05)
            continue
        if sample['age_ms'] <= 150 and all(
                sample['arms'][side]['max_joint_span_deg'] <= 1 for side in ('left', 'right')):
            return status
        time.sleep(.05)
    raise HttpError(409, '双臂反馈不足或仍在运动，未执行决策分支')


def run(motion, task, args, flow, validate, peer_gone):
    """Advance to the next review, failure or end. A decision is consumed exactly once."""
    name = args['name']
    steps = []
    index = 0
    branch = None
    generation = task.drops.interrupt_count if task.drops else None
    if 'items' in args:
        if not motion.done.is_set() or task.review is not None:
            raise HttpError(409, '已有动作或待复核计划，请勿重新提交')
        rows = bind(flow, args['items'], motion.composites, validate, motion.config['navigation']['map'])
    else:
        with task.cv:
            review = task.review
        choice = args.get('choice')
        if (not review or review.name != name or args.get('review_id') != review.operation_id
                or not isinstance(choice, str) or choice not in review.choices):
            raise HttpError(409, '决策编号过期或分支无效，未执行动作')
        rows, index, branch = review.rows, review.index, review.choices[choice]
        with task.cv:
            if task.review is not review:
                raise HttpError(409, '决策已被中断，请复核现场')
            task.review = None

    def check():
        if motion.task is not task or task.cancel.is_set() or motion.cancel.is_set() or peer_gone():
            raise HttpError(409, '组合被取消')
        if task.drops and (task.drops.error or task.drops.unread or task.drops.interrupt_count != generation):
            raise HttpError(409, '掉落事件或监控异常，中断组合，请复核现场')

    def record(tool, result):
        steps.append(dict(tool=tool, item=index+1, result=result))
        return result['state'] == 'succeeded'

    def report(state, **extra):
        if task.drops and task.drops.interrupt_count != generation:
            extra['drop_detection'] = task.drops.status()
        return dict(name=name, state=state, steps=steps, completed_items=index, total_items=len(rows), **extra)

    def prepare(goal, row):
        # During an overlapping transfer this is already the next item's monitor.
        prompt = rows[row][1][-1][1].get('prompt', '')
        wrist = motion.wam_arm(prompt) + '_wrist'
        cameras = ','.join(k for k in ('head', wrist, 'third') if k in task.frames.history)
        task.manage(dict(action='update' if task.policy else 'start', goal=goal, cameras=cameras,
                         provider='events', gripper=True, wake_attention=True))

    def perform(request, goal=None, transfer=None):
        check()
        if not goal:
            return motion._execute(composite.TOOL, request, peer_gone, transfer=transfer, in_flow=True)
        # Monitor setup owns no actuator. Join before a WAM worker can be started.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='composite-monitor') as pool:
            pending = pool.submit(prepare, goal, index + (1 if transfer else 0))
            result = motion._execute(composite.TOOL, request, peer_gone, transfer=transfer, in_flow=True)
            try:
                pending.result()
            except Exception as exc:
                record(request['name'], result)
                raise HttpError(503, f'监控准备失败，未启动 WAM。{exc}') from exc
            steps.append(dict(tool='monitor_manage', item=index + (2 if transfer else 1),
                              goal=goal, result=dict(state='succeeded')))
            return result

    try:
        check()
        skip_first = False
        if branch:
            record('wam_finish', _finish(motion, task, review, check))
            transfer = goal = None
            if (flow.overlap and index+1 < len(rows) and release_end(motion.composites[branch])):
                following, params, goal = rows[index+1][1][0]
                transfer = composite.Transfer(following, motion._prepare(params, peer_gone))
                skip_first = True
            result = perform({'name': branch}, goal, transfer)
            if not record(branch, result):
                return report(result['state'], error=result.get('error') or '分支或下一项移动中断，按步骤核实已完成动作')
            index += 1
        while index < len(rows):
            label, calls = rows[index]
            for child, params, goal in calls[int(skip_first):]:
                check()
                if child:
                    result = perform(params, goal)
                    if not record(child, result):
                        return report(result['state'], error=result.get('error') or '子组合已中断')
                elif goal:
                    prepare(goal, index)
                    record('monitor_manage', dict(state='succeeded', goal=goal))
                else:
                    side = motion.wam_arm(params['prompt'])
                    choices = {k: child_name for k, child_name in flow.choices.items()
                               if composite.release_side(motion.composites[child_name]) in (None, side)}
                    if not choices:
                        raise HttpError(409, '没有与抓取侧匹配的决策分支，未启动 WAM')
                    op = motion.monitor('wam_start', params, peer_gone)
                    key = op['operation_id']
                    with task.cv:
                        try:
                            check()
                        except HttpError:
                            task.finish.set()
                            raise
                        task.review = Review(name, key, rows, index, choices)
                    steps.append(dict(tool='wam_start', item=index+1, result=op))
                    return report('awaiting_review', item=index+1, label=label, operation=op, review_id=key,
                                  choices=list(choices), next_tool='monitor_wait')
            skip_first = False
            index += 1
        return report('succeeded')
    except Exception as exc:
        return report('failed', error=str(exc), physical_result='unknown')
