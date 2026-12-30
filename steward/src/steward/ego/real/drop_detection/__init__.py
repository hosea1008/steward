"""Turn-local V11 observation. Decoding, actuator stops and agent review have separate owners."""
from __future__ import annotations

import base64
from collections import deque
import threading
import time

from steward.net import HttpError

PERIOD = .1
MAX_GAP = 8.0
MAX_WINDOW_GAP = MAX_GAP + 2.0  # Allow a late reconnect to rebuild the five-frame window.


class DropWatch:
    """The task condition serializes evidence, motion admission, alerts and review."""

    def __init__(self, task, emit, light):
        self.task, self.emit, self.light = task, emit, light
        self.lock = threading.Lock()
        self.batch = deque(maxlen=13)
        self.reports = deque(maxlen=8)
        self.interrupt = threading.Event()
        self.interrupt_count = 0
        self.error = self.unread = self.last = None
        self.armed = self.ready = False
        self.empty_move = False
        self.required_since = self.last_window = None
        self.source = self.sequence = self.start_error = None

    def start(self):
        for fn in (self._run, self._watchdog):
            worker = threading.Thread(target=fn, name='drop-' + fn.__name__, daemon=True)
            worker.start()
            self.task.workers.append(worker)

    def offer(self, image, sequence, at):
        """Never convert images or call a driver on the RTSP/recording thread."""
        with self.lock:
            self.batch.append((at, sequence, image))

    def _run(self):
        try:
            from .engine import Engine
            engine = Engine()
            target = time.monotonic()
            while not self.task.cancel.wait(max(0., target - time.monotonic())):
                with self.lock:
                    batch = tuple(self.batch)
                    self.batch.clear()
                now = time.monotonic()
                target = target + PERIOD if target + PERIOD > now else now + PERIOD
                if not batch or now - batch[-1][0] > .5:
                    continue
                # HTTP already samples at 10 Hz. A jittery response may put two
                # consecutive snapshots in one slot. Do not discard either one.
                slots = ([(frame,) for frame in batch if isinstance(frame[2], bytes)]
                         if isinstance(batch[-1][2], bytes) else [batch])
                for slot in slots:
                    at, seq, _ = slot[-1]
                    if not self.task.frames.third_fresh(seq, at):
                        continue
                    hit = engine.sample(slot, armed=self.armed)
                    if engine.last is None:
                        continue
                    if hit:
                        self.detected(*hit)
                    with self.task.cv:
                        if self.error or self.task.cancel.is_set():
                            return
                        self.last, self.sequence, http = engine.last
                        self.source = 'snapshot' if http else 'rtsp'
                        self.ready = len(engine.history) >= 5
                        if self.ready:
                            self.last_window = self.last
                        self.task.cv.notify_all()
        except Exception as exc:
            reason = f'本地掉落检测异常：{exc}'
            with self.task.cv:
                self.start_error = reason
                self.task.cv.notify_all()
                if self.required_since is None:
                    return
            self.fail(reason)

    def _timeout(self, now):
        """Fresh frames keep the stream alive. Only complete windows restore detection."""
        start = self.required_since
        if start is None:
            return None
        if now - max(start, self.last or start) >= MAX_GAP:
            return f'第三人称相机连续 {MAX_GAP:g} 秒无可用新帧，掉落检测中断'
        if now - max(start, self.last_window or start) >= MAX_WINDOW_GAP:
            return f'第三人称仍有新帧，但连续 {MAX_WINDOW_GAP:g} 秒未形成完整的 5 帧掉落检测窗口'
        return None

    def _watchdog(self):
        """Watch both deadlines even while a driver or the decoder is blocked."""
        while not self.task.cancel.wait(PERIOD):
            with self.task.cv:
                if self.error:
                    return
                if self.empty_move:
                    if self.both_open():
                        self.required_since = None
                    elif self.required_since is None:
                        self.required_since = time.monotonic()
                if self.required_since is None:
                    continue
                reason = self.start_error or self._timeout(time.monotonic())
            if reason:
                self.fail(reason)

    def require(self):
        """Protected movements wait for a new window after any background outage."""
        with self.task.cv:
            self.empty_move = False
            if self.required_since is None:
                self.required_since = time.monotonic()
            while True:
                self.task._check()
                reason = self.error or self.start_error or self._timeout(time.monotonic())
                if reason:
                    break
                if self.fresh():
                    return
                self.task.cv.wait(PERIOD)
        self.fail(reason)
        raise HttpError(503, self.error or '任务已结束')

    def fresh(self):
        return (self.ready and self.last is not None and time.monotonic() - self.last <= .5
                and (self.sequence is None or self.task.frames.third_fresh(self.sequence, self.last)))

    def both_open(self):
        """Without live passive feedback, treat either gripper as potentially loaded."""
        return self.task.poses is not None and self.task.poses.both_open()

    def admit(self, *, empty_move=False):
        """Only empty travel, lift and homing may run without a fresh detector window."""
        self.task._check()
        if self.unread:
            raise HttpError(409, f'疑似掉落，先调用 detect_drops(live=true) 查看现场，判断是否掉落及落点（事件 {self.unread}）')
        if self.error:
            raise HttpError(503, self.error)
        self.empty_move = empty_move and self.both_open()
        if self.empty_move:
            self.required_since = None
        elif not self.fresh() or self.start_error:
            raise HttpError(503, self.start_error or '第三人称检测未就绪，请检查相机')
        elif self.required_since is None:
            self.required_since = time.monotonic()
        self.interrupt.clear()
        self.armed = True

    def released(self):
        """After a release sequence, only actual open feedback can relax the watchdog."""
        with self.task.cv:
            if not self.interrupt.is_set():
                self.empty_move = True
                if self.both_open():
                    self.required_since = None

    def _interrupt(self):
        self.interrupt_count += 1
        self.task.review = None
        self.interrupt.set()
        if self.task._active():
            self.task.operation['state'] = 'finishing'
            self.task.finish.set()

    def fail(self, reason):
        with self.task.cv:
            if self.task.cancel.is_set() or self.error or self.required_since is None:
                return
            self.error = 'drop_detector_unavailable · ' + reason + '，本轮禁止运动，请检查第三人称相机后重新下达任务'
            self._interrupt()
            self.task._publish('drop_detector_unavailable', 'CRITICAL', error=self.error)
        if self.light:
            self.light.request('attention', lambda: False)
        self.emit('ERROR', 'drop_detection', self.error)

    def detected(self, hit, history):
        with self.task.cv:
            if not self.armed or self.error or self.task.cancel.is_set():
                return
            branch, x, y = hit
            at, seq, _ = history[-1]
            self._interrupt()
            event = self.task._publish('object_dropped', 'CRITICAL', branch=branch, x=x, y=y,
                                       size=[640, 360], camera_frame=seq, review_tool='detect_drops')
            self.task.times[event['id']] = at
            self.unread = event['id']
            self.reports.append((event, history))
        self.emit('WARNING', 'drop_detection', '疑似物料掉落，请复核现场', event)

    def status(self):
        with self.task.cv:
            error = self.error or self.start_error
            return dict(state='unavailable' if error else 'ready' if self.fresh() else 'warming',
                        source=self.source, armed=self.armed, required=self.required_since is not None,
                        error=error, review_event_id=self.unread)

    def review(self, args):
        """Acknowledge only the selected event after obtaining live or archived views."""
        key = args.get('event_id')
        live = args.get('live', False)
        if type(live) is not bool or ('event_id' in args and type(key) is not int):
            raise HttpError(400, 'live 需要布尔值，event_id 需要本轮整数事件编号')
        with self.task.cv:
            self.task._check()
            report = next((r for r in reversed(self.reports) if key is None or r[0]['id'] == key), None)
            if not report and key is not None:
                raise HttpError(409, '掉落事件不在本轮近期记录中。不要追溯旧事件，必要时用 observe_robot 看当前现场')
            result = dict(detector=self.status(), events=[e for e, _ in self.reports])
        if not report:
            return result
        event, history = report
        result.update(event_id=event['id'], frames=[])
        if 'operation_id' in event:
            result['operation_id'] = event['operation_id']
        if live:
            result['events'] = [event]
            self.task.observe_drop(result)
        else:
            import cv2
            for at, seq, image in history[-5:]:
                ok, jpeg = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if not ok:
                    raise HttpError(503, '第三人称掉落证据编码失败')
                result['frames'].append(dict(camera='third', camera_frame=seq, kind='drop_history',
                                             age_s=round(time.monotonic() - at, 3),
                                             jpeg=base64.b64encode(jpeg).decode('ascii')))
        with self.task.cv:
            if self.unread == event['id']:
                self.unread = None
                self.task.pending.pop(('object_dropped', None), None)
            result['detector'] = self.status()
        return result


class PauseSignal:
    """Share the arm hold handler without setting the operator's turn-cancellation flag."""

    def __init__(self, operator, pause):
        self.operator, self.pause = operator, pause

    def is_set(self):
        return self.operator.is_set() or self.pause.is_set()

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while not self.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self.pause.wait(min(.01, left))
        return True


def _settled(tool, result):
    """Accept only a normal completion or an identified interruption with clean feedback."""
    stop = result.get('stop') or {}
    if stop.get('error') or result.get('cleanup_errors') or result.get('cleanup_error') or result.get('ack_error'):
        return False
    if result.get('not_started') and result.get('interrupted'):
        return True
    if tool == 'run_composite_skill' and 'steps' in result:
        return all(_settled(step['tool'], step['result']) for step in result['steps'])
    if result.get('state') == 'succeeded':
        return tool != 'wam_operate' or (stop.get('command_stream_stopped') is True and not stop.get('forced'))
    if tool in ('arms_zero', 'load_arms_position', 'control_gripper'):
        return (result.get('finish_reason') == 'operator_stop' and stop.get('command_stream_stopped') is True
                and stop.get('electronic_estop_requested') is False)
    if result.get('interrupted') is not True:
        return False
    if tool == 'lift_move':
        sample = stop.get('feedback') or {}
        return (stop.get('physical_stop_confirmed') is True and sample.get('fault_bits') == 0
                and sample.get('current', 18) <= 17 and not (sample.get('up_limit') and sample.get('down_limit')))
    if tool == 'lateral_shift':
        return stop.get('physical_stop_confirmed') is True
    if tool == 'navigate_to_pose':
        return stop.get('controller_acknowledged') is True
    return tool == 'move_for_duration' and stop.get('write_acknowledged') is True


def pause_result(tool, result, status):
    """Keep device errors and partial composite results visible to the operator and agent."""
    if not _settled(tool, result):
        return dict(result, state='failed', drop_detection=status)
    reason = 'drop_detector_unavailable' if status['error'] else 'object_dropped'
    return dict(state='paused', finish_reason=reason, task_success='unknown', physical_result='unknown',
                drop_detection=status, operation_result=result, stop=result.get('stop'), report=result.get('report'),
                log_dir=result.get('log_dir'))
