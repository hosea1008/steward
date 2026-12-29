"""Read fixed robot action sequences only from marked blocks in composite-skills."""
import math
import re

import yaml

from steward.net import HttpError
from ..composite import Travel
from ..composite_flow import compile_flow
from ..motion import validate_arguments
from ..drivers.navigation import MAX_LINEAR_SPEED_M_S, MAX_ANGULAR_SPEED_RAD_S

_FENCE = '```steward-composite'
_TOOLS = {'lift_move', 'load_arms_position', 'control_gripper', 'arms_zero'}
_PARALLEL = ('lift_move', 'load_arms_position')
_ROUTE = ('lift_move', 'manhattan_navigation')


class _Loader(yaml.SafeLoader):
    """Reject ambiguous keys, aliases and deep structures before constructing actions."""

    depth = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        if getattr(event, 'anchor', None) or getattr(event, 'tag', None) or self.depth > 10:
            raise ValueError('不支持 YAML 锚点、别名、显式标签或深层嵌套')
        self.depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self.depth -= 1

    def construct_mapping(self, node, deep=False):
        for key, _ in node.value:
            if key.tag != 'tag:yaml.org,2002:str':
                raise ValueError('字段名必须是字符串')
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError('同一对象中有重复字段')
        return result


def _call(item):
    if not isinstance(item, dict) or len(item) != 1:
        raise ValueError('每项只能声明一个工具和参数对象')
    tool, args = next(iter(item.items()))
    if tool == 'observe_robot':
        if args != {'cameras': 'left_wrist'}:
            raise ValueError('组合观察仅支持 cameras: left_wrist 实时画面')
        return tool, args
    if tool not in _TOOLS:
        raise ValueError(f'组合不支持工具 {tool}')
    try:
        args = validate_arguments(tool, args)
    except HttpError as exc:
        raise ValueError(f'{tool} 参数无效，{exc}') from exc
    if tool == 'lift_move' and (args['action'] != 'height' or args['height_mm'] < 150):
        raise ValueError('组合只能设置升降柱绝对高度，最低 150 mm，不允许 home')
    return tool, args


def _stage(item):
    if not isinstance(item, dict) or 'parallel' not in item:
        return (_call(item),)
    group = item['parallel']
    if len(item) != 1 or not isinstance(group, list) or len(group) != 2:
        raise ValueError('parallel 必须单独包含两个工具')
    calls = dict(_call(child) for child in group)
    if calls.keys() != set(_PARALLEL):
        raise ValueError('只允许 lift_move 和 load_arms_position 并行，各一次')
    return tuple((tool, calls[tool]) for tool in _PARALLEL)


def _travel_stages(steps):
    """Require an explicit warehouse radius on the departure step."""
    if (len(steps) != 2 or not isinstance(steps[0], dict)
            or steps[0].keys() != {'if_within_location_m', 'move_for_duration'}
            or not isinstance(steps[1], dict) or steps[1].keys() != {'parallel'}):
        raise ValueError('移动组合需用 if_within_location_m 声明后退条件，再并行执行升降和曼哈顿导航')
    radius = steps[0]['if_within_location_m']
    if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0:
        raise ValueError('if_within_location_m 必须是正数，单位米')
    group = steps[1]['parallel']
    if (not isinstance(group, list) or len(group) != 2
            or any(not isinstance(item, dict) or len(item) != 1 for item in group)):
        raise ValueError('移动组合的 parallel 必须包含两个动作')
    calls = {key: value for item in group for key, value in item.items()}
    if calls.keys() != set(_ROUTE) or not all(isinstance(args, dict) for args in calls.values()):
        raise ValueError('移动组合只允许 lift_move 和 manhattan_navigation 并行，各一次')
    lift, route = (calls[key] for key in _ROUTE)
    if lift.get('height_mm') != '$height_mm' or lift.get('action') != 'height':
        raise ValueError('并行升降必须设高到 $height_mm')
    if (any(route.get(k) != '$' + k for k in ('x', 'y', 'heading_deg')) or route.get('speed') != 'max'
            or route.keys() != {'x', 'y', 'heading_deg', 'speed', 'timeout_s', 'position_tolerance_m', 'heading_tolerance_deg'}):
        raise ValueError('曼哈顿导航需要 $x、$y、$heading_deg、speed: max、每段超时和两项容差')
    try:
        retreat = validate_arguments('move_for_duration', steps[0]['move_for_duration'])
        if retreat['direction'] != 'backward':
            raise ValueError('移动组合的第一步只能后退')
        # Only constants are available at save time. Revalidate the complete calls before the jog.
        validate_arguments('lift_move', {**lift, 'height_mm': 150})
        settings = {k: route[k] for k in ('timeout_s', 'position_tolerance_m', 'heading_tolerance_deg')}
        settings.update(linear_speed_m_s=MAX_LINEAR_SPEED_M_S, angular_speed_rad_s=MAX_ANGULAR_SPEED_RAD_S)
        validate_arguments('navigate_to_pose', dict(settings, map_name='map', x=0, y=0, heading_deg=0))
    except HttpError as exc:
        raise ValueError(f'移动参数无效，{exc}') from exc
    return Travel(retreat, radius, lift, settings)


def _parse_block(body, plans):
    data = yaml.load(body, Loader=_Loader)
    if not isinstance(data, dict) or not {'name', 'steps'} <= data.keys():
        raise ValueError('组合必须包含且仅包含 name 和 steps')
    name, steps = data['name'], data['steps']
    if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', name):
        raise ValueError('组合名称须以小写英文开头，限 64 位小写字母、数字、下划线和连字符')
    if name in plans:
        raise ValueError(f'组合名称重复，{name}')
    if not isinstance(steps, list) or not steps:
        raise ValueError(f'{name} 的 steps 必须是非空列表')
    if 'for_each' in data:
        plans[name] = data
        return
    if data.keys() != {'name', 'steps'}:
        raise ValueError('普通组合只支持 name 和 steps')
    if isinstance(steps[0], dict) and 'move_for_duration' in steps[0]:
        plans[name] = _travel_stages(steps)
        return
    stages = []
    for index, item in enumerate(steps, 1):
        try:
            stage = _stage(item)
            if stage[0][0] == 'observe_robot' and (
                    index != len(steps) or not stages or len(stages[-1]) != 1
                    or stages[-1][0][0] != 'load_arms_position' or stages[-1][0][1]['follow_gripper']):
                raise ValueError('observe_robot 只能在单独加载保持夹爪的姿态后作为最后一步')
            stages.append(stage)
        except ValueError as exc:
            raise ValueError(f'{name} 第 {index} 步，{exc}') from exc
    plans[name] = tuple(stages)


def parse(text):
    """Validate every marked block before publishing any part of the new catalog."""
    plans = {}
    lines = text.splitlines()
    start = None
    for number, line in enumerate(lines, 1):
        if line.strip().startswith(_FENCE):
            if start is not None or line.rstrip() != _FENCE:
                raise ValueError(f'第 {number} 行组合声明标记无效')
            start = number
        elif start is not None and line.rstrip() == '```':
            try:
                _parse_block('\n'.join(lines[start:number-1]), plans)
            except (ValueError, yaml.YAMLError, OverflowError) as exc:
                raise ValueError(f'第 {start} 行开始的组合无效，{exc}') from exc
            start = None
    if start is not None:
        raise ValueError(f'第 {start} 行组合声明缺少结束标记')
    for name, spec in plans.items():
        if isinstance(spec, dict):
            try:
                plans[name] = compile_flow(spec, plans)
            except ValueError as exc:
                raise ValueError(f'{name} 声明无效，{exc}') from exc
    return plans
