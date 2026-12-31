"""Console-owned motion admission and serialized execution for one selected robot.

The loopback API uses a private connection token. A turn must be active; disconnect,
turn exit, peer disconnect and deadlines cancel pending work. A failed operation ends its
sequence and remains visible as last_result until the next operation completes.
"""
from __future__ import annotations

import math
from pathlib import Path
import secrets
import threading
import time

from steward.net import CancellableHandler, HttpError, JsonServer
from . import composite, composite_flow, monitoring, observation
from .token_usage import TokenUsage
from .lift_origin import LiftOrigin
from .drivers import arm_position, arm_restore, arm_zero, materials
from .drivers.alarm_light import TOOL_MODES
from .drop_detection import DropWatch, PauseSignal, pause_result
from .drivers.navigation import (Navigation, NavigationError, LINEAR_SPEED_M_S, ANGULAR_SPEED_RAD_S,
                                 MAX_LINEAR_SPEED_M_S, MAX_ANGULAR_SPEED_RAD_S)
from .drivers.lift import LiftController, LiftError, LiftInterrupted
from .drivers.lateral import LateralShift
from .drivers.manipulation import ArmWorker, resolve as resolve_manipulation
from .drivers.timed_move import TimedMove, TimedMoveError, DEFAULT_SPEED, MAX_SPEED, resolve as resolve_timed_move


def validate_arguments(tool, args):
    """Validate model JSON before opening any hardware transport; enforce each tool’s speed policy."""
    if not isinstance(args, dict):
        raise HttpError(400, '工具参数必须为对象')
    if tool == composite.TOOL:
        return composite.validate(args)
    if tool == 'move_for_duration':
        return resolve_timed_move(args)
    if tool in ('wam_operate', 'arms_zero', 'control_gripper', 'load_arms_position'):
        return resolve_manipulation(tool, args)
    fields = ({'x', 'y', 'heading_deg', 'map_name', 'timeout_s', 'position_tolerance_m', 'heading_tolerance_deg',
               'linear_speed_m_s', 'angular_speed_rad_s'}
              if tool == 'navigate_to_pose' else {'action', 'height_mm', 'timeout_s', 'speed_rpm'})
    if tool not in ('navigate_to_pose', 'lift_move') or args.keys() - fields:
        raise HttpError(400, '未知工具或参数')
    def number(key, low, high):
        value = args.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise HttpError(400, f'{key} 必须是 {low} 到 {high} 之间的有限数值')
    number('timeout_s', .1, 600)
    if tool == 'navigate_to_pose':
        args = {'linear_speed_m_s': LINEAR_SPEED_M_S, 'angular_speed_rad_s': ANGULAR_SPEED_RAD_S, **args}
        number('linear_speed_m_s', .1, MAX_LINEAR_SPEED_M_S)
        number('angular_speed_rad_s', .1, MAX_ANGULAR_SPEED_RAD_S)
        for key in ('x', 'y'):
            number(key, -1e6, 1e6)
        number('heading_deg', -180, 180)
        number('position_tolerance_m', .001, 1)
        number('heading_tolerance_deg', .1, 30)
        if not isinstance(args.get('map_name'), str) or not args['map_name'].strip():
            raise HttpError(400, 'map_name 必须为非空字符串')
    elif args.get('action') == 'home':
        if 'height_mm' in args:
            raise HttpError(400, 'home 不接受 height_mm')
    elif args.get('action') == 'height':
        if type(args.get('height_mm')) is not int or not 0 <= args['height_mm'] <= 750:
            raise HttpError(400, 'height_mm 必须为 0–750 的整数')
    else:
        raise HttpError(400, 'action 必须为 home 或 height')
    if tool == 'lift_move':
        args = {'speed_rpm': LiftController.DEFAULT_SPEED_RPM, **args}
        try:
            LiftController.validate_speed(args['speed_rpm'])
        except ValueError as exc:
            raise HttpError(400, str(exc)) from exc
    return dict(args)


class Motion:
    """Reserve the robot per request and keep uncertain outcomes visible."""

    def __init__(self, config, emit, *, enabled=True, positions_root=None, lift_origin_dir=None,
                 navigation_factory=Navigation, lift_factory=LiftController, arm_factory=ArmWorker,
                 timed_move_factory=TimedMove, lateral_factory=LateralShift):
        self.config, self.emit, self.enabled = config, emit, enabled
        self.positions_dir = (positions_root or Path(__file__).resolve().parents[4] / 'var' / 'arm-positions') / config['id']
        self.recording = False
        self.wam_recorder = None
        self.wam_server_status = None
        self.alarm_light = None
        self.drop_enabled = False
        self.attention_requested = False
        self.reading_lift = False
        self.lift_origin = LiftOrigin(config, lift_origin_dir, emit)
        self.navigation_factory, self.lift_factory = navigation_factory, lift_factory
        self.lateral_factory = lateral_factory
        self.arm_factory = arm_factory
        self.timed_move_factory = timed_move_factory
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.operator_stop = threading.Event()
        self.done = threading.Event()
        self.done.set()
        self.accepting = False
        self.closed = False
        self.active = None
        self.composites = {}
        self.last_result = None
        self.readers = {}
        self.frames = observation.Frames(config)
        self.poses = None
        self.monitor_tokens = TokenUsage()
        self.task = None
        self.pending_turn = False
        self.flow_owner = None
        self.flow_done = threading.Event()
        self.flow_done.set()
        self.reading_navigation = False
        self.waiting_camera = None
        self.http = JsonServer({
            ('POST', '/state'): lambda q, b: self._request(b, lambda: self.state()),
            ('POST', '/monitor'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.monitor(b.get('tool'), b.get('arguments'), gone))),
            ('POST', '/execute'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.execute(b.get('tool'), b.get('arguments'), gone))),
            ('POST', '/stop'): lambda q, b: self._request(b, self.stop),
            ('POST', '/alarm-light'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.set_alarm_light(b.get('arguments'), gone))),
            ('POST', '/query-locations'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.query_locations(b.get('arguments'), gone))),
            ('POST', '/query-materials'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.query_materials(b.get('arguments'), gone))),
            ('POST', '/navigation-state'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.read_navigation_state(b.get('arguments'), gone))),
            ('POST', '/lift-state'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.read_lift_state(b.get('arguments'), gone))),
            ('POST', '/list-arms-positions'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.list_arms_positions(b.get('arguments'), gone))),
            ('POST', '/record-arms-position'): CancellableHandler(lambda q, b, gone: self._request(
                b, lambda: self.record_arms_position(b.get('arguments'), gone))),
        }, name='real-motion').start()

    def _request(self, body, action):
        if not isinstance(body, dict) or not isinstance(body.get('token'), str) or not secrets.compare_digest(body['token'], self.token):
            raise HttpError(403, '无效的真机连接凭据')
        task = self.task
        result = action()
        if task and task.drops and isinstance(result, dict):
            status = task.drops.status()
            if status['review_event_id'] or status['error']:
                result = dict(result, drop_detection=status)
        return result

    def state(self):
        """Read cached execution state and deployment metadata without touching actuators."""
        with self.lock:
            return {'mode': 'real', 'motion_enabled': self.enabled, 'active': self.active,
                    'last_result': self.last_result,
                    'map_name': self.config['navigation']['map'],
                    'limits': {'linear_m_s': LINEAR_SPEED_M_S, 'angular_rad_s': ANGULAR_SPEED_RAD_S,
                               'max_linear_m_s': MAX_LINEAR_SPEED_M_S, 'max_angular_rad_s': MAX_ANGULAR_SPEED_RAD_S,
                               'timed_move_default_speed': DEFAULT_SPEED, 'timed_move_max_speed': MAX_SPEED,
                               'zero_arm_percent': arm_zero.DEFAULT_SPEED_PERCENT,
                               'max_zero_arm_percent': arm_zero.MAX_SPEED_PERCENT,
                               'load_arms_default_percent': arm_restore.DEFAULT_SPEED_PERCENT,
                               'load_arms_max_percent': arm_restore.MAX_SPEED_PERCENT,
                               'lift_rpm': LiftController.DEFAULT_SPEED_RPM,
                               'max_lift_rpm': LiftController.MAX_SPEED_RPM, 'lift_height_mm': [0, 750]},
                    'monitoring': self.task.status() if self.task else None,
                    'tools': [*(k for k in monitoring.TOOLS if k != 'detect_drops' or self.drop_enabled),
                              *(['set_alarm_light'] if self.alarm_light else []),
                              composite.TOOL, 'query_materials', 'query_locations', 'navigate_to_pose', 'lift_move', 'get_lift_state', 'get_navigation_state', 'wam_operate', 'arms_zero', 'control_gripper', 'record_arms_position', 'list_arms_positions', 'load_arms_position', 'move_for_duration'],
                    'lift_origin': self.lift_origin.snapshot(),
                    'lift_home': 'explicit only; use lift_origin for this boot unless the motor separately lost power'}

    def set_alarm_light(self, args, peer_gone=lambda: False):
        """Signal without commanding motion. Never infer an alarm from a failed motion."""
        if (not isinstance(args, dict) or args.keys() - {'mode', 'reason'}
                or args.get('mode') not in TOOL_MODES):
            raise HttpError(400, '报警灯模式应为 ' + '、'.join(TOOL_MODES))
        reason = args.get('reason', '')
        if not isinstance(reason, str) or len(reason) > 500 or (args['mode'] == 'attention' and not reason.strip()):
            raise HttpError(400, '人工介入报警需要说明原因，最多 500 字')
        cancelled, done = threading.Event(), threading.Event()
        with self.lock:
            if not self.enabled or not self.alarm_light:
                raise HttpError(403, '当前连接未启用报警灯')
            if self.closed or not self.accepting or self.cancel.is_set() or peer_gone():
                raise HttpError(409, '当前任务已结束')
            if self.active:
                raise HttpError(409, '请先结束当前动作，再发送报警灯指令')
            if args['mode'] == 'attention':
                if self.attention_requested:
                    return dict(state='failed', error='本轮已请求过人工介入，不重复鸣响')
                self.attention_requested = True
            self.readers[cancelled] = done
            result = self.alarm_light.request(args['mode'], lambda: cancelled.is_set() or peer_gone())
        try:
            return result.result(timeout=3)
        except TimeoutError as exc:
            cancelled.set()
            raise HttpError(504, '报警灯通信超时，现场状态未知') from exc
        finally:
            with self.lock:
                del self.readers[cancelled]
                done.set()

    def query_materials(self, args, peer_gone=lambda: False):
        """Query inventory by exact code or name."""
        return self._warehouse_read('物料查询', materials.query, materials.resolve(args), peer_gone)

    def query_locations(self, args, peer_gone=lambda: False):
        """Query bin coordinates or count without consulting inventory."""
        return self._warehouse_read('库位查询', materials.query_locations, materials.resolve_locations(args), peer_gone)

    def _warehouse_read(self, label, read, queries, peer_gone):
        """Own a turn-scoped read without changing motion results."""
        cancelled, done = threading.Event(), threading.Event()
        with self.lock:
            if self.closed or not self.accepting or self.cancel.is_set():
                raise HttpError(409, '当前会话未接受' + label)
            self.readers[cancelled] = done
        try:
            if 'materials_url' not in self.config:
                raise ValueError('当前真机未配置物料系统')
            result = read(self.config, queries, lambda: cancelled.is_set() or peer_gone())
            if cancelled.is_set() or peer_gone():
                raise InterruptedError(label + '已取消')
        except (ValueError, OSError, OverflowError) as exc:
            result = dict(state='failed', error=str(exc))
        finally:
            with self.lock:
                del self.readers[cancelled]
                done.set()
        self.emit('INFO' if result['state'] == 'succeeded' else 'ERROR', 'materials', label,
                  dict(queries=queries, state=result['state'], error=result.get('error')))
        return result

    def list_arms_positions(self, args, peer_gone=lambda: False):
        """Inspect the configured pose directory without device access or motion state changes."""
        if args != {}:
            raise HttpError(400, '查询姿态列表不接受参数')
        with self.lock:
            if self.closed or not self.accepting or self.cancel.is_set():
                raise HttpError(409, '当前会话未接受姿态查询')
        def cancelled():
            return self.cancel.is_set() or peer_gone()
        try:
            if cancelled():
                raise InterruptedError('姿态列表读取已取消')
            result = arm_restore.list_positions(self.config, self.positions_dir, cancelled)
        except OSError as exc:
            result = {'state': 'failed', 'error': f'无法读取姿态列表：{exc}'}
        self.emit('ERROR' if result.get('error') else 'WARNING' if result.get('warning') else 'INFO',
                  'arms', '查询已保存双臂姿态', {k: v for k, v in result.items() if k != 'positions'})
        return result

    def record_arms_position(self, args, peer_gone=lambda: False):
        """Serialize capture against motion without changing the last motion result."""
        metadata = arm_position.resolve(args)
        cancelled, done = threading.Event(), threading.Event()
        with self.lock:
            if self.closed or not self.accepting or self.cancel.is_set():
                raise HttpError(409, '当前会话未接受姿态录制')
            if self.readers or self.active is not None:
                raise HttpError(409, '设备正在读取或运动，无法录制姿态')
            self.readers[cancelled] = done
            self.recording = True
        try:
            result = arm_position.record(self.config, self.positions_dir, metadata,
                                         lambda: cancelled.is_set() or peer_gone())
        except Exception as exc:
            result = {'state': 'failed', 'error': str(exc)}
        finally:
            with self.lock:
                self.recording = False
                del self.readers[cancelled]
                done.set()
        self.emit('INFO' if result['state'] == 'succeeded' else 'ERROR', 'arms', '录制双臂姿态', result)
        return result

    def read_navigation_state(self, args, peer_gone=lambda: False):
        """Own one cancellable read transport, independently of motion.

        Reads work with actuation disabled. Failure never stops
        an actuator or replaces its last result.
        """
        if (not isinstance(args, dict) or args.keys() != {'timeout_s'}
                or type(args.get('timeout_s')) not in (int, float)
                or not math.isfinite(args['timeout_s']) or not .1 <= args['timeout_s'] <= 30):
            raise HttpError(400, '导航状态读取只接受 timeout_s，范围 0.1–30 秒')
        cancelled, done = threading.Event(), threading.Event()
        with self.lock:
            if self.closed or self.reading_navigation or self.recording:
                raise HttpError(409, '运行时正在关闭或已有设备读取')
            self.reading_navigation = True
            self.readers[cancelled] = done
        driver = None
        try:
            is_cancelled = lambda: cancelled.is_set() or peer_gone()
            if is_cancelled():
                raise InterruptedError('导航状态读取已取消')
            driver = self.navigation_factory(self.config['navigation'], is_cancelled)
            result = driver.read_state(args['timeout_s'])
        except Exception as exc:
            result = {'state': 'failed', 'error': str(exc)}
            if isinstance(exc, NavigationError):
                result['feedback'] = exc.feedback
        finally:
            try:
                if driver is not None:
                    driver.close()
            except Exception as exc:
                result = {'state': 'failed', 'error': '导航读取连接关闭失败: ' + str(exc)}
            finally:
                with self.lock:
                    self.reading_navigation = False
                    del self.readers[cancelled]
                    done.set()
        self.emit('INFO' if result['state'] == 'succeeded' else 'ERROR', 'navigation', '读取底盘导航状态', result)
        return result

    def _open_lift(self, cancelled):
        cfg = self.config['lift']
        return self.lift_factory(cfg['port'], motor_id=cfg['motor_id'],
                                 serial_timeout=cfg['serial_timeout_s'], cancelled=cancelled)

    def read_lift_state(self, args, peer_gone=lambda: False):
        """Read live encoder feedback without taking motion ownership."""
        if args != {}:
            raise HttpError(400, '读取升降柱状态不接受参数')
        cancelled, done = threading.Event(), threading.Event()
        with self.lock:
            if self.closed or self.reading_lift or (self.active or {}).get('tool') in ('lift_move', composite.TOOL):
                raise HttpError(409, '升降柱串口正在使用或运行时正在关闭')
            self.reading_lift = True
            self.readers[cancelled] = done

        def is_cancelled():
            return cancelled.is_set() or peer_gone()

        try:
            if is_cancelled():
                raise InterruptedError('升降柱状态读取已取消')
            sample = self._open_lift(is_cancelled).read_status_once()
            if is_cancelled():
                raise InterruptedError('升降柱状态读取已取消')
            result = dict(state='succeeded', height_mm=sample['height'], **self.lift_origin.snapshot(),
                          speed_rpm=sample['speed_rpm'], current_a=sample['current'],
                          fault_bits=sample['fault_bits'], down_limit=sample['down_limit'],
                          up_limit=sample['up_limit'], received_at_unix_s=time.time())
        except Exception as exc:
            result = {'state': 'failed', 'error': str(exc)}
        finally:
            with self.lock:
                self.reading_lift = False
                del self.readers[cancelled]
                done.set()
        self.emit('INFO' if result['state'] == 'succeeded' else 'ERROR', 'lift', '读取升降柱状态', result)
        return result

    def enable_arms(self):
        """Manual recovery only, outside model turns."""
        with self.lock:
            if not self.enabled or self.closed or self.accepting or self.readers or not self.done.is_set():
                raise HttpError(409, '当前未允许控制或有任务正在执行，无法使能双臂')
            self.done.clear()
            self.active = {'tool': 'enable_arms', 'arguments': {}}
        result = {'state': 'failed', 'error': '使能意外中断', 'physical_result': 'unknown'}
        try:
            message = ('操作员请求激活 Cobot Magic 系统，确认就绪后恢复双臂使能'
                       if 'system_activate_url' in self.config else '操作员请求解除双臂电子急停并使能')
            self.emit('INFO', 'arms', message)
            # Complete verification even if the initiating tab closes after reset.
            worker = self.arm_factory(self.config, lambda: False)
            try:
                result = worker.execute('enable_arms', {})
            finally:
                worker.close()
        except Exception as exc:
            result = {'state': 'failed', 'error': str(exc), 'physical_result': 'unknown'}
        finally:
            with self.lock:
                self.last_result = result
                self.active = None
                self.done.set()
        ok = result['state'] == 'succeeded'
        self.emit('INFO' if ok else 'ERROR', 'arms', '双臂已使能' if ok else '双臂使能未确认，请检查现场', result)
        return result

    def prepare_turn(self):
        """Rotate private credentials before the launcher creates its profile patch."""
        with self.lock:
            if self.closed or self.accepting or self.task or not self.done.is_set():
                raise HttpError(409, '上一个任务仍在执行或清理')
            self.token = secrets.token_urlsafe(32)
            self.pending_turn = True

    def begin_prepared(self, composites=None, *, raised_return_prompts=frozenset(), left_arm_prompts=frozenset()):
        """A stop arriving during profile setup must also revoke the pending turn."""
        with self.lock:
            if not self.pending_turn:
                raise HttpError(409, '任务启动已取消')
            self.pending_turn = False
            self.begin(composites, raised_return_prompts=raised_return_prompts, left_arm_prompts=left_arm_prompts)

    def begin(self, composites=None, *, raised_return_prompts=frozenset(), left_arm_prompts=frozenset()):
        """Admit one harness turn after the previous turn's requests have settled."""
        with self.lock:
            if self.closed or not self.done.is_set():
                raise HttpError(409, '真机执行器正在关闭或仍有动作未结束')
            if self.task:
                raise HttpError(409, '上一个任务尚未结束')
            self.task = monitoring.Task(self.config, self.frames, self.poses, monitor_tokens=self.monitor_tokens)
            if self.drop_enabled:
                self.task.drops = DropWatch(self.task, self.emit, self.alarm_light)
                self.task.drops.start()
            self.attention_requested = False
            self.composites = composites or {}
            self.raised_return_prompts = raised_return_prompts
            self.left_arm_prompts = left_arm_prompts
            self.accepting = True
            self.operator_stop.clear()
            self.cancel.clear()

    def wam_arm(self, prompt):
        """Resolve the wrist and return detector from this turn's preset snapshot."""
        return 'left' if prompt.strip() in self.left_arm_prompts else 'right'

    def monitor(self, tool, args, peer_gone=lambda: False):
        """Pin a tool request to its originating task, including pending vision requests."""
        if tool == 'wam_start':
            params = validate_arguments('wam_operate', args)
            owner = self._require_camera()
        with self.lock:
            task = self.task
            if not task or not self.accepting or self.closed or peer_gone():
                raise HttpError(409, '任务已关闭')
            if tool in ('wam_start', 'monitor_manage') and self.flow_owner not in (None, threading.current_thread()):
                raise HttpError(409, '组合执行中')
            if tool == 'wam_start':
                if task is not owner:
                    raise HttpError(409, '所属任务已结束')
                with task.cv:
                    self._reserve('wam_start', params)
                    try:
                        raised = params['prompt'].strip() in self.raised_return_prompts
                        op = task.start(params['max_chunks'], arm=self.wam_arm(params['prompt']), require_raised=raised)
                        threading.Thread(target=self._drive, args=('wam_operate', params, None, lambda: False, task),
                                         kwargs={'watch': task.drops}, name='real-wam', daemon=True).start()
                    except Exception as exc:
                        self.active = None
                        self.done.set()
                        if task.operation:
                            task.ended(dict(state='failed', error=str(exc)))
                        raise
                return op
            cancelled, done = threading.Event(), threading.Event()
            self.readers[cancelled] = done
        try:
            result = task.query(tool, args, lambda: cancelled.is_set() or peer_gone())
            if cancelled.is_set() or peer_gone():
                raise HttpError(409, '观测已取消')
            return result
        finally:
            with self.lock:
                del self.readers[cancelled]
                done.set()

    def execute(self, tool, args, peer_gone=lambda: False):
        """Execute one validated operation, with no automatic retry on uncertain results."""
        args = validate_arguments(tool, args)
        if tool == composite.TOOL:
            with self.lock:
                plan = self.composites.get(args['name'])
                if isinstance(plan, composite_flow.Flow):
                    task = self.task
                    if not task or not self.accepting or self.closed or self.flow_owner or not self.enabled:
                        raise HttpError(409, '组合执行中或任务不可用')
                    self.flow_owner = threading.current_thread()
                    self.flow_done.clear()
            if isinstance(plan, composite_flow.Flow):
                try:
                    return composite_flow.run(self, task, args, plan, validate_arguments, peer_gone)
                finally:
                    with self.lock:
                        self.flow_owner = None
                        self.flow_done.set()
            if 'items' in args or 'review_id' in args:
                raise HttpError(400, '普通组合不接受迭代参数')
        return self._execute(tool, args, peer_gone)

    def _prepare(self, args, peer_gone):
        return composite.prepare(
            self.composites, args, lambda name, follow: arm_restore.load(self.config, self.positions_dir, name, follow),
            self.config['navigation']['map'], validate_arguments, lambda: self.query_locations({}, peer_gone))

    def _execute(self, tool, args, peer_gone, *, transfer=None, in_flow=False):
        turn = self.task
        target = None
        if tool == 'load_arms_position':
            target = arm_restore.load(self.config, self.positions_dir, args['name'], args['follow_gripper'])
        elif tool == composite.TOOL:
            target = self._prepare(args, peer_gone)
            if in_flow and isinstance(target[0], composite.Travel):
                self._check_stowed()
        empty_move = (tool in ('navigate_to_pose', 'move_for_duration', 'lift_move', 'arms_zero')
                      or (tool == composite.TOOL and isinstance(target[0], composite.Travel)))
        owner = self._require_camera(empty_move=empty_move)
        with self.lock:
            if self.task is not owner or owner is not turn or peer_gone():
                raise HttpError(409, '所属任务已结束')
            self._reserve(tool, args, empty_move=empty_move)
            if owner:
                with owner.cv:
                    if tool == 'wam_operate':
                        owner.drop_arm = self.wam_arm(args['prompt'])
                    elif tool == composite.TOOL and (side := composite.release_side(target[0])):
                        owner.drop_arm = side
        return self._drive(tool, args, target, peer_gone, watch=owner.drops if owner else None,
                           transfer=transfer, in_flow=in_flow)

    def _check_stowed(self):
        if not self.poses or not self.poses.both_open():
            raise HttpError(409, '批量移动前需要双爪全开反馈')
        arms = self.poses.select()['arms']
        if any(len(arms[side]['joints_deg']) != 6 or any(not abs(q) <= 1 for q in arms[side]['joints_deg'])
               for side in ('left', 'right')):
            raise HttpError(409, '批量移动前双臂未归零')

    def _require_camera(self, *, empty_move=False):
        # Camera readers can need the runtime lock during warm-up.
        with self.lock:
            owner = self.task
            if not owner or not owner.drops:
                return owner
            if self.waiting_camera is owner or not self.done.is_set():
                raise HttpError(409, '已有动作或正在等待掉落检测就绪')
            if empty_move and owner.drops.both_open():
                return owner
            self.waiting_camera = owner
        try:
            owner.drops.require()
        finally:
            with self.lock:
                if self.waiting_camera is owner:
                    self.waiting_camera = None
        return owner

    def _reserve(self, tool, args, *, empty_move=False):
        with self.lock:
            if not self.enabled or not self.accepting or self.closed:
                raise HttpError(409, '当前连接不接受运动命令')
            if self.flow_owner not in (None, threading.current_thread()):
                raise HttpError(409, '已有组合正在执行')
            if self.recording:
                raise HttpError(409, '双臂姿态录制期间不能运动')
            if tool in ('lift_move', composite.TOOL) and self.reading_lift:
                raise HttpError(409, '升降柱状态读取期间不能执行升降')
            if not self.done.is_set() or self.cancel.is_set() or self.waiting_camera is not None:
                raise HttpError(409, '已有动作或任务已取消，请检查状态')
            if tool in ('wam_start', 'wam_operate') and self.wam_server_status:
                status, detail = self.wam_server_status()
                if status != 'online':
                    raise HttpError(503, detail)
            if self.task and self.task.drops:
                with self.task.cv:
                    self.task.drops.admit(empty_move=empty_move)
            if self.task:
                with self.task.cv:
                    self.task.review = None
            self.done.clear()
            self.active = {'tool': tool, 'arguments': args}

    def _drive(self, tool, args, target, peer_gone, task=None, *, watch=None, transfer=None, in_flow=False):
        result = None
        frames = None
        # WAM has its own finish protocol. For other drivers combine cancellation
        # with the operator hold path so a detected drop never requests an e-stop.
        pause = watch.interrupt if watch and tool != 'wam_operate' else None
        stop = PauseSignal(self.operator_stop, pause) if pause else self.operator_stop
        cancelled = lambda: self.cancel.is_set() or peer_gone() or (pause is not None and pause.is_set())
        # One reservation spans a whole composite or background WAM operation.
        light = self.alarm_light
        recorder = self.wam_recorder if tool == 'wam_operate' else None
        if recorder:
            try:
                recorder.wam_started(args['prompt'], task.operation['operation_id'] if task else None)
            except Exception as exc:
                recorder.errors.append(f'WAM 录像启动失败。{exc}')
        try:
            if light:
                light.automatic('motion_start')
            homing = tool == 'lift_move' and args['action'] == 'home'
            if homing and not cancelled():
                self.lift_origin.invalidate()
            if watch and watch.interrupt.is_set():
                result = dict(state='failed', interrupted=True, not_started=True)
            elif tool == composite.TOOL:
                result = composite.run(args['name'], target, self._run_driver, cancelled, stop,
                                       route_factory=self._route_driver, ranger=self.config['model'] == 'agilex-cobot-magic',
                                       transfer=transfer, if_needed=in_flow, poses=self.poses)
                # Only the requesting tool receives JPEGs. Keep status and event logs image-free.
                frames = result.pop('frames', None)
            elif tool == 'wam_operate' and watch and not task:
                result = self._run_driver(tool, args, target, cancelled, stop, finish=watch.interrupt)
            else:
                result = self._run_driver(tool, args, target, cancelled, stop, task)
            if homing and result['state'] == 'succeeded' and not cancelled():
                warning = self.lift_origin.record_success(time.time())
                if warning:
                    result['warning'] = warning
            if tool == 'lift_move':
                result.update(self.lift_origin.snapshot())
        except Exception as exc:
            result = {'state': 'failed', 'error': str(exc), 'physical_result': 'unknown'}
        finally:
            if light:
                light.automatic('motion_end')
            if watch and result and result.get('state') == 'succeeded' and (
                    (tool == 'control_gripper' and args['action'] == 'open')
                    or (tool == 'arms_zero' and args['open_grippers'])
                    or (tool == composite.TOOL and 'release_verified' in result)):
                watch.released()
            paused = False
            if watch and watch.interrupt.is_set() and result and not self.cancel.is_set():
                result = pause_result(tool, result, watch.status())
                paused = result['state'] == 'paused'
            if recorder:
                try:
                    recorder.wam_ended(result)
                except Exception as exc:
                    recorder.errors.append(f'WAM 录像结束失败。{exc}')
            with self.lock:
                if task:
                    task.ended(result or {'state': 'failed', 'physical_result': 'unknown'})
                self.last_result = result
                self.active = None
                self.done.set()
        level = 'WARNING' if paused else 'INFO' if result['state'] == 'succeeded' else 'ERROR'
        self.emit(level, 'motion', '执行结果 ' + tool, result)
        return dict(result, frames=frames) if frames and result['state'] == 'succeeded' else result

    def _route_driver(self, sequence, cancelled):
        factory = self.lateral_factory if any(tool == 'lateral_shift' for tool, _ in sequence) else self.navigation_factory
        return factory(self.config['navigation'], cancelled)

    def _run_driver(self, tool, args, target, cancelled, operator_stop, task=None, *,
                    on_failure=lambda: None, route=None, next_goal=None, finish=None, zero_started=None):
        """Stop on failure. The composite closes a shared route after its last attempted leg."""
        driver = None
        result = None
        try:
            if cancelled():
                raise InterruptedError('调用已取消')
            self.emit('INFO', 'motion', '开始执行 ' + ('wam_start' if task else tool), args)
            if tool == 'get_navigation_state':
                result = self.read_navigation_state(args, cancelled)
            elif tool == 'get_lift_state':
                sample = self._open_lift(cancelled).read_status_once()
                result = dict(state='succeeded', height_mm=sample['height'], fault_bits=sample['fault_bits'],
                              speed_rpm=sample['speed_rpm'])
            elif tool == 'observe_robot':
                frames = self.frames.after_motion(args['cameras'], cancelled, self.config['request_timeout_s'])
                result = dict(state='succeeded', frames=frames)
            elif tool in ('navigate_to_pose', 'lateral_shift'):
                factory = self.lateral_factory if tool == 'lateral_shift' else self.navigation_factory
                driver = route if route is not None else factory(self.config['navigation'], cancelled)
                result = driver.shift(args, next_goal) if tool == 'lateral_shift' else driver.navigate(args)
            elif tool == 'move_for_duration':
                driver = self.timed_move_factory(self.config['navigation'], cancelled)
                result = driver.move(args)
            elif tool in ('wam_operate', 'arms_zero', 'load_arms_position', 'control_gripper'):
                driver = self.arm_factory(self.config, cancelled)
                options = dict(finish=task.finish, progress=task.progress) if task else {}
                if finish is not None:
                    options.update(finish=finish, progress=lambda _: None)
                if zero_started is not None:
                    options['zero_started'] = zero_started
                if target is not None:
                    options['target'] = target
                result = driver.execute(tool, args, operator_stop=operator_stop, **options)
            elif tool == 'lift_move':
                driver = self._open_lift(cancelled)
                options = dict(timeout=args['timeout_s'], speed_rpm=args['speed_rpm'])
                state = (driver.reset(**options) if args['action'] == 'home'
                         else driver.set_height(args['height_mm'], **options))
                result = {'state': 'succeeded', 'action': args['action'],
                          'requested_speed_rpm': args['speed_rpm'], 'feedback': state}
            else:
                raise ValueError('未知运动设备')
            if result['state'] != 'succeeded':
                on_failure()
        except Exception as exc:
            on_failure()
            result = {'state': 'failed', 'error': str(exc), 'physical_result': 'unknown'}
            cause = exc.__cause__ if isinstance(exc, TimedMoveError) else exc
            if isinstance(cause, (InterruptedError, LiftInterrupted)) and cancelled():
                result['interrupted'] = True
                if driver is None:
                    result['not_started'] = True
            if isinstance(exc, (LiftError, NavigationError, TimedMoveError)) and exc.feedback is not None:
                result['feedback'] = exc.feedback
            if driver is not None:
                try:
                    acknowledgement = driver.stop()
                    result['stop'] = acknowledgement if tool != 'lift_move' else {
                        'requested': True, 'write_acknowledged': True,
                        'physical_stop_confirmed': acknowledgement['speed_rpm'] == 0,
                        'feedback': acknowledgement}
                except Exception as stop_error:
                    result['stop'] = {'error': str(stop_error), 'physical_stop_confirmed': False}
                    if isinstance(stop_error, (LiftError, NavigationError, TimedMoveError)) and stop_error.feedback is not None:
                        result['stop']['feedback'] = stop_error.feedback
            if isinstance(exc, NavigationError) and exc.feedback and 'pose_check' in exc.feedback:
                check = exc.feedback['pose_check']
                self.emit('ERROR', 'navigation',
                          f"{exc}，里程计 {check['odom']}，地图定位 {check['map_pose']}", check)
            elif isinstance(exc, NavigationError) and exc.feedback and 'path_check' in exc.feedback:
                check = exc.feedback['path_check']
                self.emit('ERROR', 'navigation', f"{exc}，起点 {check['start']}，里程计 {check['odom']}", check)
        finally:
            if route is not None and getattr(route, 'timings_ms', None):
                self.emit('DEBUG', 'navigation', tool + ' 分阶段耗时（毫秒）', dict(route.timings_ms))
            if driver is not None and route is None:
                try:
                    driver.close()
                except Exception as close_error:
                    result = {'state': 'failed', 'physical_result': 'unknown',
                              'error': '设备关闭失败: ' + str(close_error), 'operation_result': result}
        return result

    def stop(self, *, operator=False):
        """Revoke the turn first. Each driver stops on its own device thread."""
        with self.lock:
            tool = (self.active or {}).get('tool')
            if operator and not self.cancel.is_set():
                self.operator_stop.set()
            self.cancel.set()
            self.accepting = False
            self.pending_turn = False
            task, self.task = self.task, None
            readers = list(self.readers.items())
            for cancelled, _ in readers:
                cancelled.set()
        if operator:
            self.emit('WARNING', 'motion', '操作员请求停止当前任务', {'tool': tool})
        if task:
            task.close()
        for _, done in readers:
            if not done.wait(10):
                raise HttpError(504, '设备只读连接尚未关闭')
        if not self.flow_done.wait(20):
            raise HttpError(504, '组合执行尚未结束，请现场核实')
        if not self.done.wait(20):
            raise HttpError(504, '停止等待超时，请现场检查或使用急停')
        state = self.state()
        if operator:
            state['interrupted_tool'] = tool
        return state

    def close(self):
        """Revoke admission before stopping the private server; retain failures for the caller."""
        with self.lock:
            self.closed = True
        self.stop()
        self.http.stop()
        if self.alarm_light:
            self.alarm_light.close()
