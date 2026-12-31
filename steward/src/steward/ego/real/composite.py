"""Console-owned motion sequences. Only reviewed groups may overlap on the robot."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import math
import threading

from steward.net import HttpError
from .drivers.lateral import MAX_SHIFT_SPEED, angle_error, lateral_axis

TOOL = 'run_composite_skill'
_DESTINATION = {'x', 'y', 'heading_deg', 'height_mm'}
_SHIFT_CORNER_TOLERANCE_M = .10


@dataclass(frozen=True)
class Travel:
    """A proximity-dependent retreat and one lift spanning all Manhattan legs."""

    retreat: dict
    radius_m: float
    lift: dict
    route: dict


def validate(args):
    if (not isinstance(args.get('name'), str) or not args['name']
            or set(args) - {'name'} not in (set(), _DESTINATION, {'items'}, {'review_id', 'choice'})):
        raise HttpError(400, '组合需提供 name，移动组合还需同时提供 x、y、heading_deg 和 height_mm')
    return dict(args)


def destination(plan, args, map_name, validate_arguments):
    """Check both resources before any motion or network I/O."""
    if not _DESTINATION.issubset(args):
        raise HttpError(400, '移动组合缺少 x、y、heading_deg 或 height_mm')
    lift = validate_arguments('lift_move', dict(plan.lift, height_mm=args['height_mm']))
    if lift['height_mm'] < 150:
        raise HttpError(400, '移动组合的升降柱高度不得低于 150 mm')
    goal = validate_arguments('navigate_to_pose', {
        **plan.route, 'map_name': map_name, 'x': args['x'], 'y': args['y'], 'heading_deg': args['heading_deg']})
    return lift, goal


def prepare(plans, args, load_pose, map_name, validate_arguments, read_locations):
    """Resolve all inputs before any motion, including the initial retreat."""
    name = args['name']
    if name not in plans:
        raise HttpError(400, '未知组合，请重新加载 composite-skills 并核对名称')
    plan = plans[name]
    if isinstance(plan, Travel):
        lift, goal = destination(plan, args, map_name, validate_arguments)
        catalog = read_locations()
        if catalog['state'] != 'succeeded':
            raise HttpError(503, '无法判断离站距离，未移动。' + catalog['error'])
        locations = [row for row in catalog['locations'] if row['map_name'] == map_name]
        return Travel(plan.retreat, plan.radius_m, lift, goal), locations
    if set(args) != {'name'}:
        raise HttpError(400, '此组合只接受 name，不能覆盖步骤参数')
    targets = {}
    for stage in plan:
        for tool, args in stage:
            if tool == 'load_arms_position':
                key = (args['name'], args['follow_gripper'])
                if key not in targets:
                    targets[key] = load_pose(*key)
    return plan, targets


class _GroupStop:
    """Ask the arm worker to hold on sibling failure without cancelling later turns."""

    def __init__(self, operator_stop):
        self.operator = operator_stop
        self.failed = threading.Event()

    def is_set(self):
        return self.failed.is_set() or self.operator.is_set()

    def wait(self, timeout):
        return self.is_set() or self.operator.wait(timeout) or self.failed.is_set()


def _check_start(sample, map_name):
    """Require the selected map, valid localization and idle NAVIS before each phase."""
    pose = sample.get('pose') or {}
    status = sample.get('navigation_status') or {}
    if (sample.get('pose_valid') is not True or sample.get('location_lost') is not False
            or sample.get('map_name') != map_name or status.get('map_name') not in ('', map_name)
            or not all(type(pose.get(k)) in (float, int) and math.isfinite(pose[k])
                       for k in ('x', 'y', 'heading_deg'))):
        return '未确认有效定位或当前导航地图不匹配'
    if sample.get('scheduler_status') not in (0, 2, 3) or status.get('status') not in (0, 2, 3):
        return '导航或调度未空闲，禁止继续移动'
    return None


def _departure(pose, locations, radius_m):
    """Compare the live start with every bin on this map, including empty ones."""
    nearest = min(((math.hypot(row['x'] - pose['x'], row['y'] - pose['y']), row['location_code'])
                   for row in locations), default=None)
    return dict(nearest_location=nearest[1] if nearest else None,
                distance_m=nearest[0] if nearest else None, radius_m=radius_m,
                retreat_required=nearest is not None and nearest[0] <= radius_m)


def _waypoints(pose, goal, allow_shift=False):
    """Keep X then Y. Only the cross-body leg may bypass point navigation."""
    axis = lateral_axis(pose['heading_deg'], goal['heading_deg']) if allow_shift else None
    if axis:
        if abs(pose[axis] - goal[axis]) <= goal['position_tolerance_m']:
            yield 'navigate_to_pose', goal
            return

        def shift(target):
            return 'lateral_shift', {**target, 'axis': axis, 'linear_speed_m_s': MAX_SHIFT_SPEED,
                                     'angular_speed_rad_s': 0}

        negligible = min(.01, goal['position_tolerance_m'] / 2)
        if axis == 'x' and abs(goal['y'] - pose['y']) > negligible:
            yield shift(dict(goal, y=pose['y'], heading_deg=pose['heading_deg'],
                             position_tolerance_m=_SHIFT_CORNER_TOLERANCE_M))
            yield 'navigate_to_pose', goal
        else:
            if axis == 'y' and abs(goal['x'] - pose['x']) > negligible:
                yield 'navigate_to_pose', dict(goal, y=pose['y'])
            yield shift(goal)
        return
    if pose['x'] != goal['x'] and pose['y'] != goal['y']:
        yield 'navigate_to_pose', dict(goal, y=pose['y'], heading_deg=90 if goal['y'] > pose['y'] else -90)
    yield 'navigate_to_pose', goal


def _confirmed(tool, args, result):
    if result.get('state') != 'succeeded':
        return False
    if tool == 'move_for_duration':
        return (result.get('command_stream_complete') is True
                and (result.get('stop') or {}).get('write_acknowledged') is True)
    if tool in ('navigate_to_pose', 'lateral_shift'):
        confirmed = (result.get('navigation_status') == 3 if tool == 'navigate_to_pose'
                     else (result.get('stop') or {}).get('physical_stop_confirmed') is True)
        return (confirmed
                and 0 <= result.get('distance_error_m', math.inf) <= args['position_tolerance_m']
                and 0 <= result.get('heading_error_deg', math.inf) <= args['heading_tolerance_deg'])
    if tool == 'get_lift_state':
        return (result.get('speed_rpm') == 0 and result.get('fault_bits') == 0
                and type(result.get('height_mm')) in (int, float) and math.isfinite(result['height_mm']))
    if tool == 'get_navigation_state':
        return True
    if tool == 'observe_robot':
        return bool(result.get('frames'))
    if tool == 'lift_move':
        sample = result.get('feedback') or {}
        height = sample.get('height')
        return (type(height) in (float, int) and abs(height - args['height_mm']) < 2
                and sample.get('speed_rpm') == 0 and sample.get('fault_bits') == 0)
    if tool == 'control_gripper':
        sides = ['left', 'right'] if args['side'] == 'both' else [args['side']]
        return result.get('commanded_sides') == sides and result.get('action') == args['action']
    return tool in ('load_arms_position', 'arms_zero') and result.get('arrival_confirmed') is True


@dataclass(frozen=True)
class Transfer:
    """A validated next travel that can share the current release sequence's final homing."""

    name: str
    plan: tuple


def release_side(stages):
    """Return the release wrist for a fixed, single-sided placement."""
    if isinstance(stages, Travel):
        return None
    sides = {args['side'] for stage in stages for tool, args in stage
             if tool == 'control_gripper' and args['action'] == 'open'}
    return next(iter(sides)) if len(sides) == 1 and 'both' not in sides else None


def run(name, plan, drive, cancelled, operator_stop, *, route_factory, ranger=False,
        transfer=None, if_needed=False, poses=None):
    """Keep one motion reservation until all stages have settled or the sequence stops."""
    stages, targets = plan
    interrupt = _GroupStop(operator_stop)
    results = []

    def halted():
        return interrupt.is_set() or cancelled()

    def execute(step, route=None, next_goal=None, *, zero_started=None, guard=None):
        tool, args = step
        try:
            target = targets[args['name'], args['follow_gripper']] if tool == 'load_arms_position' else None
            options = {'zero_started': zero_started} if zero_started is not None else {}
            def stopped():
                if guard and not guard():
                    interrupt.failed.set()
                return halted()
            feedback = drive(tool, args, target, stopped, interrupt, on_failure=interrupt.failed.set,
                             route=route, next_goal=next_goal, **options)
            if not _confirmed(tool, args, feedback):
                interrupt.failed.set()
                if feedback.get('state') != 'failed':
                    feedback = {**feedback, 'state': 'failed', 'error': '缺少有效的动作完成反馈'}
        except Exception as exc:
            interrupt.failed.set()
            feedback = dict(state='failed', error=str(exc), physical_result='unknown')
        return dict(tool=tool, arguments=args, result=feedback)

    def read_start(goal):
        record = execute(('get_navigation_state', {'timeout_s': 5}))
        results.append(record)
        sample = record['result']
        if sample['state'] == 'succeeded':
            error = _check_start(sample, goal['map_name'])
            if error:
                sample.update(state='failed', error=error)
                interrupt.failed.set()
        return sample.get('pose')

    def reject(message):
        interrupt.failed.set()
        results.append(dict(tool='departure_check', arguments={}, result=dict(state='failed', error=message)))

    def depart(travel, locations, zero=None):
        # Only an explicit release -> zero transition may overlap a straight retreat.
        started = threading.Event()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='composite-zero') as pool:
            future = pool.submit(execute, zero, zero_started=started) if zero else None
            first = read_start(travel.route)
            pose = first
            here = False
            if not halted():
                goal = travel.route
                here = (if_needed and math.hypot(first['x']-goal['x'], first['y']-goal['y'])
                        <= min(.05, goal['position_tolerance_m'])
                        and angle_error(first['heading_deg'], goal['heading_deg'])
                        <= min(5, goal['heading_tolerance_deg']))
                departure = _departure(first, locations, travel.radius_m)
                departure['target_already_reached'] = here
                if here:
                    departure['retreat_required'] = False
                results[-1]['result']['departure'] = departure
                if departure['retreat_required']:
                    if future:
                        while not future.done() and not halted():
                            if started.wait(.025) and poses.both_open():
                                break
                            if started.is_set():
                                interrupt.wait(.025)
                    if not halted() and if_needed and not poses.both_open():
                        reject('双爪全开反馈不足，未继续离站')
                    if not halted():
                        departure['overlap_zero'] = bool(future and not future.done())
                        results.append(execute(('move_for_duration', travel.retreat),
                                               guard=poses.both_open if if_needed else None))
                        if not halted():
                            pose = read_start(goal)
            if future:
                results.append(future.result())
                if not halted() and not poses.both_open():
                    reject('归零后未确认双爪全开，已取消后续动作')
        if halted():
            return first, pose, ()
        if here:
            height = execute(('get_lift_state', {}))
            results.append(height)
            if halted() or abs(height['result']['height_mm'] - travel.lift['height_mm']) <= 10:
                return first, pose, ()
            return first, pose, ((('lift_move', travel.lift),),)
        return first, pose, ((('lift_move', travel.lift), ('manhattan_navigation', travel.route)),)

    travel_name = name
    if isinstance(stages, Travel):
        start, pose, stages = depart(stages, targets)
    pending = deque(stages)
    while pending:
        stage = pending.popleft()
        if transfer and not pending and not halted():
            travel_name, if_needed = transfer.name, True
            start, pose, following = depart(*transfer.plan, zero=stage[0])
            pending.extend(following)
            transfer = None
            continue
        if halted():
            interrupt.failed.set()
            break
        if len(stage) == 1:
            results.append(execute(stage[0]))
            continue
        lift, other = stage
        if other[0] == 'manhattan_navigation':
            allow_shift = (ranger and travel_name == 'move_to_target'
                           and angle_error(start['heading_deg'], other[1]['heading_deg']) <= 5)
            sequence = list(_waypoints(pose, other[1], allow_shift))
        else:
            sequence = [other]
        # Only this travel group owns a shared transport. An inert task is not a dispatched goal.
        shared = other[0] == 'manhattan_navigation' and travel_name == 'move_to_target' and len(sequence) == 2
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='composite-lift') as pool:
            route = route_factory(sequence, halted) if shared else None
            branch = []
            try:
                future = pool.submit(execute, lift)
                for index, step in enumerate(sequence):
                    if halted():
                        interrupt.failed.set()
                        break
                    ahead = sequence[1][1] if shared and index == 0 and step[0] == 'lateral_shift' else None
                    branch.append(execute(step, route, ahead))
            finally:
                if route is not None:
                    try:
                        route.close()
                    except Exception as exc:
                        interrupt.failed.set()
                        branch.append(dict(tool='navigation_cleanup', arguments={},
                                           result=dict(state='failed', error=str(exc))))
            results.extend((future.result(), *branch))
    report = dict(name=name, steps=results)
    if travel_name != name:
        report['following_skill'] = travel_name
    frames = (results[-1]['result'].pop('frames', None)
              if results and results[-1]['tool'] == 'observe_robot' else None)
    if any(step['tool'] == 'control_gripper' and step['arguments']['action'] == 'open' for step in results):
        report['release_verified'] = False
    if halted():
        errors = [f"{s['tool']}: {s['result'].get('error', '未确认完成')}" for s in results
                  if s['result']['state'] != 'succeeded']
        return dict(report, state='failed', physical_result='unknown',
                    error='组合已中止，请核对现场和各步结果。' + '；'.join(errors))
    if frames:
        report['frames'] = frames
    return dict(report, state='succeeded')
