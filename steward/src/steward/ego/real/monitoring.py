"""One turn owns optional observers, local drop detection and at most one active WAM."""
from __future__ import annotations

from collections import deque
from pathlib import Path
import secrets
import struct
import threading
import time

from steward.net import HttpError
from . import observation
from .arm_pose import MAX_AGE_S as POSE_MAX_AGE_S
from .token_usage import TokenUsage
from .pose_render import render_pose
from .drivers.arm_position import frame_stream, read_frames

TOOLS = ('monitor_capabilities', 'monitor_manage', 'monitor_status', 'monitor_wait', 'detect_drops',
         'observe_robot', 'analyze_scene', 'wam_start', 'wam_status', 'wam_finish')
POSE_FLAGS = ('include_arm_state', 'include_arm_render')
VIEW_FIELDS = ('cameras', 'event_id', 'offset_s', 'lookback_s')
MAX_EVENT_DELAY_S = 5
LEVELS = ('DEBUG', 'PROGRESS', 'ATTENTION', 'DECISION_REQUIRED', 'CRITICAL')
RETURN_HOLD_S = .25
RETURN_LEVEL_DEG = 10
RETURN_ZERO_DEG = 1


class _ArmReturn:
    """Detect one sustained return per reach, using distinct measured samples."""

    def __init__(self, started_at, *, require_raised=False):
        self.require_raised = require_raised
        self.last = started_at
        self.since = None
        self.armed = False
        self.reported = False

    def update(self, timestamp, arm):
        if timestamp <= self.last:
            return False
        if timestamp - self.last > POSE_MAX_AGE_S:
            self.since = None
        self.last = timestamp
        labels = arm['labels']
        # After the first alert, require a full new reach to avoid wrist oscillation.
        if 'extended' in labels or (not self.reported and 'retracted' not in labels):
            self.armed = True
        # The Piper zero pose is both retracted and almost level (about +5°).
        at_zero = all(abs(joint) <= RETURN_ZERO_DEG for joint in arm['joints_deg'])
        eligible = 'raised' in labels or (not self.require_raised and (
            abs(arm['elevation_deg']) <= RETURN_LEVEL_DEG or 'pointing_up' in labels or 'pointing_down' in labels))
        if not self.armed or 'retracted' not in labels or at_zero or not eligible:
            self.since = None
            return False
        if self.since is None:
            self.since = timestamp
        if timestamp - self.since < RETURN_HOLD_S:
            return False
        self.armed = False
        self.reported = True
        self.since = None
        return True


def number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise HttpError(400, f'参数必须在 {low} 到 {high} 范围内')
    return value


def fields(args, *allowed):
    if not isinstance(args, dict) or args.keys() - set(allowed):
        raise HttpError(400, '监控参数无效或包含未知字段')


def prompt(text):
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 1500:
        raise HttpError(400, '请提供 1–1500 字符的观察目标')
    return text


class Task:
    """Only the independent drop detector may request a pause without the agent."""

    def __init__(self, config, frames, poses=None, *, monitor_tokens=None):
        self.poses = poses
        self.monitor_tokens = monitor_tokens if monitor_tokens is not None else TokenUsage()
        self.id = secrets.token_hex(10)
        self.config, self.frames = config, frames
        self.cv = threading.Condition()
        self.cancel = threading.Event()
        self.events = deque(maxlen=32)
        self.pending = {}
        self.times = {}
        self.seq = secrets.randbits(40)
        self.policy = None
        self.revision = 0
        self.workers = []
        self.operation = None
        self.drop_arm = 'right'
        self.review = None
        self.head_since = None
        self.grasp_started = False
        self.finish = threading.Event()
        self.telemetry = {}
        self.last_change = {}
        self.progress_at = time.monotonic()
        self.wake_attention = True
        self.observer_errors = {}
        self.analysis = threading.Lock()
        self.drops = None

    def _check(self):
        if self.cancel.is_set():
            raise HttpError(409, '监控所属任务已结束')

    def _publish(self, kind, level, **detail):
        with self.cv:
            if self.cancel.is_set():
                return
            self.seq += 1
            event = dict(id=self.seq, task_id=self.id, time=time.time(), kind=kind, level=level, **detail)
            if self.operation and (self._active() or kind == 'wam_ended'):
                event.update(operation_id=self.operation['operation_id'], chunk=self.operation['completed_chunks'])
            # A burst of chunk events must not invalidate IDs while their frames are buffered.
            now = time.monotonic()
            while self.times:
                oldest = next(iter(self.times))
                if now - self.times[oldest] <= observation.HISTORY_S + MAX_EVENT_DELAY_S:
                    break
                del self.times[oldest]
            self.times[self.seq] = now
            self.events.append(event)
            if LEVELS.index(level) >= (2 if self.wake_attention else 3):
                self.pending[(kind, detail.get('side'))] = event
                self.cv.notify_all()
            return event

    def _cameras(self, args):
        value = args.get('cameras', 'head')
        if not isinstance(value, str):
            raise HttpError(400, 'cameras 必须为逗号分隔的相机 ID')
        cameras = [c.strip() for c in value.split(',')]
        if len(cameras) > 4 or len(set(cameras)) != len(cameras) or any(c not in self.frames.history for c in cameras):
            raise HttpError(400, '请选择 1–4 个不同的已配置相机')
        return cameras

    def _spawn(self, callback, revision, policy):
        def run():
            try:
                callback(revision, policy)
            except Exception as exc:
                with self.cv:
                    if self._current(revision):
                        self.observer_errors[callback.__name__] = str(exc)
                        self._publish('observer_unavailable', 'DECISION_REQUIRED',
                                      source=callback.__name__, error=str(exc), status='unknown')
        worker = threading.Thread(target=run, name='monitor-' + callback.__name__, daemon=True)
        self.workers = [w for w in self.workers if w.is_alive()]
        self.workers.append(worker)
        worker.start()

    def manage(self, args):
        fields(args, 'action', 'goal', 'interval_s', 'idle_interval_s', 'timeout_s', 'gripper_delta_mm',
               'gripper', 'cameras', 'provider', 'wake_attention')
        with self.cv:
            self._check()
            action = args.get('action')
            allowed = ('start',) if self.policy is None else ('update', 'stop')
            if action not in allowed:
                raise HttpError(409, '一个任务仅有一个活动监控，请检查 start/update/stop 和当前状态')
            if action == 'stop':
                fields(args, 'action')
                self._reset()
                return self.status()
            p = dict(self.policy or {}, **args)
            provider = p.get('provider', 'events')
            if provider != 'events' and provider not in observation.providers():
                raise HttpError(400, '未配置该观测后端')
            if type(p.get('gripper', True)) is not bool or type(p.get('wake_attention', True)) is not bool:
                raise HttpError(400, 'gripper 和 wake_attention 必须为布尔值')
            policy = dict(goal=prompt(p.get('goal')), provider=provider, cameras=','.join(self._cameras(p)),
                          interval_s=number(p.get('interval_s', 4), 2 if provider == 'deepseek' else .25, 120),
                          idle_interval_s=number(p.get('idle_interval_s', 15), 1, 300),
                          timeout_s=number(p.get('timeout_s', 20), 1, 600),
                          gripper_delta_mm=number(p.get('gripper_delta_mm', 3), .5, 80),
                          gripper=p.get('gripper', True), wake_attention=p.get('wake_attention', True))
            self._reset()
            self.policy = policy
            self.progress_at = time.monotonic()
            self.wake_attention = policy['wake_attention']
            self._spawn(self._timer, self.revision, policy)
            if self.poses is not None:
                self._spawn(self._arm_return, self.revision, policy)
            if policy['gripper']:
                self._spawn(self._grippers, self.revision, policy)
            self._publish('monitor_started', 'PROGRESS')
            return self.status()

    def _reset(self):
        self.revision += 1
        self.policy = None
        self.last_change.clear()
        self.telemetry.clear()
        self.observer_errors.clear()
        self.pending = {k: v for k, v in self.pending.items()
                        if k[0] in ('wam_ended', 'object_dropped', 'drop_detector_unavailable')}
        self.cv.notify_all()

    def _current(self, revision):
        return not self.cancel.is_set() and revision == self.revision

    def _active(self):
        return self.operation is not None and self.operation['state'] in ('running', 'finishing')

    def _timer(self, revision, policy):
        last, timed_out = time.monotonic(), None
        while self._current(revision):
            with self.cv:
                if not self._current(revision):
                    return
                now = time.monotonic()
                if now - self.progress_at >= policy['timeout_s'] and timed_out != self.progress_at:
                    timed_out = self.progress_at
                    self._publish('no_progress', 'DECISION_REQUIRED')
                interval = policy['interval_s' if self._active() else 'idle_interval_s']
                if now - last < interval:
                    self.cv.wait(.15)
                    continue
                last = now
                if policy['provider'] == 'events':
                    self._publish('inspection_due', 'ATTENTION')
                else:
                    if not self.analysis.acquire(blocking=False):
                        continue
                    self._spawn(self._background, revision, policy)

    def _background(self, revision, policy):
        try:
            with self.cv:
                operation = self.operation
                active = bool(self._active())
                chunk = operation['completed_chunks'] if active else None
            def stale():
                return (not self._current(revision) or self.operation is not operation
                        or active != bool(self._active()))
            if stale():
                return
            try:
                result = self._analyze(policy, stale)
            except (HttpError, OSError, InterruptedError) as exc:
                result = dict(status='unknown', error=str(exc))
            with self.cv:
                if stale():
                    return
                level = dict(normal='PROGRESS', unknown='DECISION_REQUIRED', attention='ATTENTION')[result['status']]
                self._publish('visual', level, observed_chunk=chunk, **result)
                if result.get('frames'):
                    captured = max(frame['received_at'] for frame in result['frames'])
                    self.times[self.seq] = time.monotonic() - (time.time() - captured)
        finally:
            self.analysis.release()

    def _arm_return(self, revision, policy):
        """Read the shared pose cache. A return wakes the agent without stopping WAM."""
        while True:
            with self.cv:
                if not self._current(revision):
                    return
                if not self.operation or self.operation['state'] != 'running':
                    self.cv.wait()
                    continue
                side = self.operation['arm']
                source = f'_{side}_arm'
                try:
                    pose = self.poses.select()
                except HttpError as exc:
                    self.arm_return.since = None
                    if source not in self.observer_errors:
                        self._publish('observer_unavailable', 'DECISION_REQUIRED',
                                      source=source, error=str(exc), status='unknown')
                    self.observer_errors[source] = str(exc)
                else:
                    self.observer_errors.pop(source, None)
                    arm = pose['arms'][side]
                    if self.arm_return.update(pose['received_at'], arm):
                        self.grasp_started = True
                        kind = f'{side}_arm_retracted' + ('_down' if 'pointing_down' in arm['labels'] else '')
                        self._publish(kind, 'DECISION_REQUIRED', side=side,
                                      forward_mm=arm['forward_mm'], elevation_deg=arm['elevation_deg'],
                                      gripper_mm=arm['gripper_mm'], received_at=pose['received_at'])
                self.cv.wait(.05)

    def _grippers(self, revision, policy):
        devices = {arm['id']: arm['device'] for arm in self.config['arms']}
        with frame_stream(devices, (0x2A8,)) as stream:
            while self._current(revision):
                frames, _, _ = read_frames(stream, lambda: not self._current(revision), .6)
                with self.cv:
                    if not self._current(revision):
                        return
                    for side, group in frames.items():
                        opening = struct.unpack_from('>i', group[0x2A8][1])[0] / 1000
                        self.gripper(side, opening, 'measured')
                self.cancel.wait(.04)

    def gripper(self, side, mm, source):
        """Accumulate partial changes and debounce sustained travel separately per source."""
        with self.cv:
            if not self.policy or not self.policy['gripper']:
                return
            now = time.monotonic()
            key = side + '_' + source
            self.telemetry[key] = dict(mm=round(mm, 2), time=time.time())
            previous, direction, changed = self.last_change.setdefault(key, (mm, None, 0))
            if abs(mm - previous) < self.policy['gripper_delta_mm']:
                return
            current = 'opening' if mm > previous else 'closing'
            if current != direction or now - changed >= .65:
                if self._active():
                    self.grasp_started = True
                self._publish('gripper_' + current, 'ATTENTION', side=side, source=source,
                              from_mm=round(previous, 2), to_mm=round(mm, 2))
                self.progress_at = changed = now
            self.last_change[key] = (mm, current, changed)

    def start(self, budget, *, arm='right', require_raised=False):
        with self.cv:
            self._check()
            self.finish = threading.Event()
            self.drop_arm = arm
            for key in ('_left_arm', '_right_arm'):
                self.observer_errors.pop(key, None)
            self.operation = dict(state='running', arm=arm, task_id=self.id, operation_id=secrets.token_hex(10),
                                  completed_chunks=0, max_chunks=budget, task_success='unknown')
            self.pending = {k: e for k, e in self.pending.items()
                            if k[0] in ('observer_unavailable', 'object_dropped', 'drop_detector_unavailable')}
            self.last_change.clear()
            self.progress_at = time.monotonic()
            self.head_since = self.progress_at
            self.grasp_started = False
            self.arm_return = _ArmReturn(time.time(), require_raised=require_raised)
            self._publish('wam_started', 'PROGRESS')
            self.cv.notify_all()
            return self.operation.copy()

    def progress(self, data):
        with self.cv:
            if self.cancel.is_set() or not self._active():
                return
            completed = data['completed_chunks']
            if completed > self.operation['completed_chunks']:
                self.operation['completed_chunks'] = completed
                self.progress_at = time.monotonic()
                self._publish('chunk_completed', 'PROGRESS')
            for side, mm in data.get('targets_mm', {}).items():
                self.gripper(side, mm, 'commanded')

    def ended(self, result):
        with self.cv:
            self.operation.update({k: result[k] for k in ('state', 'error', 'log_dir', 'stop', 'finish_reason',
                                   'physical_result', 'execution_complete') if k in result})
            report = result.get('report')
            if isinstance(report, dict) and type(report.get('completed_chunks')) is int:
                self.operation['completed_chunks'] = report['completed_chunks']
            self._publish('wam_ended', 'CRITICAL' if result['state'] == 'failed' else 'DECISION_REQUIRED')
            self.cv.notify_all()

    def _operation(self, identifier):
        self._check()
        if not self.operation or identifier != self.operation['operation_id']:
            raise HttpError(409, 'WAM 操作 ID 已过期或不属于本任务')
        return self.operation

    def wam(self, args, finish):
        fields(args, 'operation_id')
        with self.cv:
            op = self._operation(args.get('operation_id'))
            if finish and self._active():
                op['state'] = 'finishing'
                self.finish.set()
                self._publish('finish_requested', 'PROGRESS')
            return op.copy()

    def wait(self, args, gone):
        fields(args, 'timeout_s', 'operation_id', 'cameras', *POSE_FLAGS)
        self._pose_requested(args)
        if 'cameras' in args:
            self._cameras(args)
        deadline = time.monotonic() + number(args.get('timeout_s', 30), .1, 120)
        with self.cv:
            self._check()
            if self._active() or 'operation_id' in args:
                self._operation(args.get('operation_id'))
            elif not self.policy and not self.drops:
                raise HttpError(409, '当前没有活动监控或指定的 WAM')
            while True:
                self._check()
                if gone():
                    raise HttpError(409, '等待已取消')
                if 'operation_id' in args:
                    self._operation(args['operation_id'])
                    if not self._active():
                        reason = 'ended'
                        break
                if self.pending:
                    reason = 'event'
                    break
                if not self.policy and not self._active() and not self.drops:
                    raise HttpError(409, '监控已停止')
                left = deadline - time.monotonic()
                if left <= 0:
                    reason = 'timeout'
                    break
                self.cv.wait(min(.15, left))
            events = sorted(self.pending.values(), key=lambda e: LEVELS.index(e['level']), reverse=True)
            self.pending.clear()
            return dict(reason=reason, events=events, **self.status(0))

    def status(self, limit=6):
        with self.cv:
            return dict(task_id=self.id, monitor=self.policy, observer_errors=dict(self.observer_errors),
                        **({'drop_detection': self.drops.status()} if self.drops else {}),
                        operation=self.operation.copy() if self.operation else None,
                        grippers=dict(self.telemetry), recent=list(self.events)[-limit:] if limit else [])

    @staticmethod
    def _wait_evidence(result):
        """Trim repeated setup data without modifying shared events or pose samples."""
        operation = result.get('operation') or {}
        evidence = {k: v for k, v in result.items() if k not in ('monitor', 'recent', 'task_id')}
        evidence['monitor_active'] = bool(result.get('monitor'))
        for key in ('observer_errors', 'grippers'):
            if not evidence.get(key):
                evidence.pop(key, None)
        # Event IDs remain usable for lookback. Preserve any different operation ID.
        evidence['events'] = [
            {k: v for k, v in event.items() if k != 'task_id'
             and not (k == 'operation_id' and v == operation.get('operation_id'))}
            for event in result['events']
        ]
        if pose := result.get('arm_state'):
            evidence['arm_state'] = {k: v for k, v in pose.items()
                                     if k not in ('head_mm', 'head_view', 'thresholds_mm')}
        return evidence

    def _target_time(self, args):
        with self.cv:
            self._check()
            at = None
            if 'lookback_s' in args:
                if 'event_id' in args or 'offset_s' in args:
                    raise HttpError(400, 'lookback_s 不能与 event_id 或 offset_s 同时使用')
                return time.monotonic() - number(args['lookback_s'], 0, observation.HISTORY_S)
            if 'event_id' in args:
                if type(args['event_id']) is not int or args['event_id'] not in self.times:
                    raise HttpError(409, '事件已过期或不属于本轮。请用 monitor_capabilities 查看缓存范围，改用 lookback_s')
                offset = number(args.get('offset_s', 0), -observation.HISTORY_S, MAX_EVENT_DELAY_S)
                at = self.times[args['event_id']] + offset
                if at > time.monotonic():
                    raise HttpError(409, '目标时刻尚未到达')
            elif 'offset_s' in args:
                raise HttpError(400, 'offset_s 需要 event_id。相对当前回看请用 lookback_s')
        return at

    def _images(self, args):
        return self.frames.select(self._cameras(args), self._target_time(args))

    def _wait_images(self, cameras, identifier):
        """Only successful head observations advance this operation's sampling window."""
        with self.cv:
            self._operation(identifier)
            sampling = (self.grasp_started or not self._active() or not self.policy
                        or not self.policy['gripper'] or '_grippers' in self.observer_errors)
            since = self.head_since if sampling else None
        captured = time.monotonic()
        images = self.frames.select(cameras, head_since=since)
        with self.cv:
            self._operation(identifier)
            self.head_since = max(self.head_since, captured)
        return images

    @staticmethod
    def _pose_requested(args):
        if any(type(args.get(key, False)) is not bool for key in POSE_FLAGS):
            raise HttpError(400, '姿态选项必须为布尔值')
        return any(args.get(key) for key in POSE_FLAGS)

    def _views(self, cameras, at, operation_id, result):
        """An optional external view must not discard usable onboard evidence."""
        def read(ids):
            if operation_id is not None and 'head' in ids:
                return self._wait_images(ids, operation_id)
            return self.frames.select(ids, at)

        try:
            return read(cameras)
        except HttpError as exc:
            if 'third' not in cameras or len(cameras) == 1:
                raise
            images = read([cam for cam in cameras if cam != 'third'])
            result['observation_error'] = f'未附上第三人称画面。{exc}'
            return images

    def _observe(self, args, result, waiting=False):
        """Return partial evidence explicitly. Camera failure cannot suppress a WAM result."""
        requested = self._pose_requested(args)
        at = self._target_time(args)
        images = []
        if 'cameras' in args or (not requested and not waiting):
            cameras = self._cameras(args)

            try:
                images = self._views(cameras, at, args.get('operation_id') if waiting else None, result)
            except HttpError as exc:
                if not waiting and not requested:
                    raise
                result['observation_error'] = str(exc)
        if requested:
            try:
                if not self.poses:
                    raise HttpError(503, '双臂姿态采集未启用')
                pose = self.poses.select(at)
                if images:
                    pose['camera_skew_ms'] = {image['camera']: round((pose['received_at']-image['received_at'])*1000)
                                              for image in images if image.get('kind') != 'history'}
                if args.get('include_arm_state'):
                    arms = {side: {k: v for k, v in arm.items() if k != 'geometry'}
                            for side, arm in pose['arms'].items()}
                    view = {k: v for k, v in (pose['head_view'] or {}).items() if k != 'corners_mm'}
                    result['arm_state'] = dict(pose, arms=arms, head_view=view or None)
                if args.get('include_arm_render'):
                    try:
                        images.append(render_pose(pose))
                    except OSError as exc:
                        raise HttpError(503, f'双臂骨架图生成失败。{exc}') from exc
            except HttpError as exc:
                result['arm_pose_error'] = str(exc)
                if not waiting and not images and 'arm_state' not in result:
                    if 'observation_error' in result:
                        raise HttpError(exc.status, f"{result['observation_error']}。{exc}") from exc
                    raise
        if images:
            result['frames'] = images
        return result

    def observe_drop(self, result):
        """Capture current views and WAM state without fetching the grasp history."""
        with self.cv:
            if self.operation:
                result['operation'] = self.operation.copy()
            wrist = self.drop_arm + '_wrist'
        self._observe({'cameras': 'third,head,' + wrist}, result)
        for frame in result['frames']:
            frame['kind'] = 'current'
        if self.poses:
            try:
                result['joint_motion'] = self.poses.joint_motion()
            except HttpError as exc:
                result['arm_pose_error'] = str(exc)

    def _analyze(self, args, cancelled):
        frames = self._images(args)
        root = Path(self.config['wam']['log_dir']).expanduser() / 'observations' / self.id
        evidence_id = secrets.token_hex(8)
        result = observation.analyze(args['provider'], prompt(args.get('goal')), frames, cancelled,
                                     root / evidence_id, self.monitor_tokens)
        metadata = [{k: v for k, v in f.items() if k != 'jpeg'} for f in frames]
        return dict(**result, evidence_id=evidence_id, frames=metadata)

    def query(self, tool, args, gone):
        self._check()
        if tool == 'detect_drops':
            fields(args, 'event_id', 'live')
            if not self.drops:
                raise HttpError(409, '未启用第三人称掉落检测')
            return self.drops.review(args)
        if tool == 'monitor_manage':
            return self.manage(args)
        if tool == 'monitor_wait':
            return self._wait_evidence(self._observe(args, self.wait(args, gone), waiting=True))
        if tool in ('wam_finish', 'wam_status'):
            return self.wam(args, tool == 'wam_finish')
        if tool == 'observe_robot':
            fields(args, *VIEW_FIELDS, *POSE_FLAGS)
            return self._observe(args, self.status(0))
        if tool == 'analyze_scene':
            fields(args, *VIEW_FIELDS, 'goal', 'provider')
            if args.get('provider') not in observation.providers():
                raise HttpError(400, '请指定已配置的视觉服务')
            return self._analyze(args, lambda: self.cancel.is_set() or gone())
        fields(args)
        if tool == 'monitor_status':
            return self.status()
        if tool == 'monitor_capabilities':
            return dict(cameras=list(self.frames.history), arm_pose=self.poses is not None, time_source='host_receive', providers=observation.providers(),
                        **({'third_time_source': 'estimated_sample'} if 'third' in self.frames.history else {}),
                        camera_history_s=observation.HISTORY_S, lookback_ranges=self.frames.ranges(),
                        wait_head_history=dict(max_frames=3, window_s=observation.WAIT_WINDOW_S),
                        triggers=['interval', 'gripper', 'no_progress', 'visual', 'wam_ended']
                                 + (['object_dropped', 'drop_detector_unavailable'] if self.drops else [])
                                 + ([f'{side}_arm_retracted{suffix}' for side in ('right', 'left')
                                     for suffix in ('', '_down')] if self.poses is not None else []),
                        finish='script_stop' if self.config['wam']['adapter'] == 'veomni-script' else 'web_stop',
                        levels=LEVELS)
        raise HttpError(400, '未知监控工具')

    def close(self):
        with self.cv:
            self.cancel.set()
            self._reset()
            self.pending.clear()
            workers = self.workers.copy()
        for worker in workers:
            worker.join(2)
            if worker.is_alive():
                raise HttpError(504, '监控工作线程未能退出')
