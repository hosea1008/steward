"""Console-owned connections, bounded frame cache and diagnostic event history."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import logging
import re
import secrets
import threading
import time

from steward.net import HttpError
from ..drivers import materials
from .adapters import BOOT_ADAPTERS, arm_device, fetch, read_json
from .third_camera import ThirdCamera


HEARTBEAT_TIMEOUT_S = 5.0


class Console:
    """Own one selected robot connection; unload joins readers before discarding frames."""

    def __init__(self, configs: dict[str, dict], *, agent_factory=None):
        for config in configs.values():
            if config['model'] not in BOOT_ADAPTERS:
                raise ValueError(f"没有该型号的启动适配器: {config['model']}")
        self.configs = configs
        self.wam_servers = {}
        self.wam_nonce = None
        self.buzzer_nonce = None
        self.agent_factory = agent_factory
        self.agent = None
        self.lock = threading.RLock()
        self.lifecycle = threading.Lock()
        self.events = deque(maxlen=1000)
        self.sequence = 0
        self.generation = 0
        self.enable_nonce = None
        self.enabling_arms = False
        self.config = None
        self.phase = 'idle'
        self.devices = []
        self.frames = {}
        self.camera_health = {}
        self.health_at = 0.
        self.runtime = None
        self.runtime_error = None
        self.cancel = threading.Event()
        self.worker = None
        self.readers = []
        self.closed = False
        self.owner = None
        self.expires = 0.
        self.watchdog = None
        self.emit('INFO', 'console', '控制台已启动，请选择真机配置')

    def emit(self, level: str, source: str, message: str, detail=None):
        """Append a diagnostic or connection-call event, never a fabricated model response."""
        with self.lock:
            self.sequence += 1
            event = dict(id=self.sequence, time=time.time(), level=level, source=source,
                         message=message, detail=detail)
            self.events.append(event)
        logging.getLogger(__name__).log(getattr(logging, level), '%s: %s', source, message)

    def load(self, identifier: str):
        """Start a model adapter asynchronously; reject overlapping connection attempts."""
        with self.lifecycle, self.lock:
            if self.closed:
                raise HttpError(409, '控制台正在关闭')
            if self.phase != 'idle':
                raise HttpError(409, '请先断开当前配置，再加载其他配置')
            if identifier not in self.configs:
                raise HttpError(404, '未知的真机配置')
            self.config = self.configs[identifier]
            self.generation += 1
            self.phase = 'connecting'
            self.cancel = threading.Event()
            self.emit('INFO', 'boot', '正在连接 ' + self.config['name'], {'model': self.config['model']})
            self.worker = threading.Thread(target=self._boot, name='real-console-boot', daemon=True)
            self.worker.start()
            return {'generation': self.generation}

    def _wam_server(self, config):
        wam = config['wam']
        if wam['adapter'] == 'veomni-script' and 'server' in wam:
            return self.wam_servers.get(wam['server']['port'])

    def _boot(self):
        try:
            config = self.config
            devices = BOOT_ADAPTERS[config['model']](config, self.emit)
            with self.lock:
                if self.cancel.is_set():
                    return
                self.devices = devices
                if 'third_camera' in config:
                    third = config['third_camera']
                    self.devices.append(dict(id='third', name=third['name'], address=third.get('rtsp_url', third['stream_url']),
                                             status='unknown', detail='正在检查第三人称画面'))
                    reader = threading.Thread(target=self._third_health, args=(config,),
                                              name='real-third-health', daemon=True)
                    self.readers.append(reader)
                    reader.start()
                if 'materials_url' in config:
                    self.devices.append(dict(id='materials', name='物料系统', address=config['materials_url'],
                                             status='unknown', detail='检查库存与库位接口'))
                    reader = threading.Thread(target=self._materials_health, args=(config,),
                                              name='real-materials-health', daemon=True)
                    self.readers.append(reader)
                    reader.start()
                if self.agent_factory:
                    self.agent = self.agent_factory(config, self.emit)
                    light = getattr(getattr(self.agent, 'motion', None), 'alarm_light', None)
                    if light:
                        self.buzzer_nonce = secrets.token_urlsafe(24)
                        status, detail = light.status
                        self.devices.append(dict(id='alarm_light', name='虹明串口报警灯', address=light.port,
                                                 status=status, detail=detail))
                    server = self._wam_server(config)
                    if server:
                        self.agent.motion.wam_server_status = server.status
                    if 'third_camera' in config and hasattr(self.agent, 'frames'):
                        rtsp = None
                        if third.get('rtsp_url'):
                            rtsp = ThirdCamera(third['rtsp_url'], self.agent.motion, self.cancel, self.emit)
                            reader = threading.Thread(target=rtsp.run, name='real-third-rtsp', daemon=True)
                            self.readers.append(reader)
                            reader.start()
                        reader = threading.Thread(target=self._third_snapshots, args=(self.agent, rtsp),
                                                  name='real-third-snapshots', daemon=True)
                        self.readers.append(reader)
                        reader.start()
                for camera in config['cameras']:
                    reader = threading.Thread(target=self._camera, args=(camera,),
                                              name='real-camera-' + camera['id'], daemon=True)
                    self.readers.append(reader)
                    reader.start()
                self.phase = 'connected'
                self.watchdog = threading.Thread(target=self._watch, name='real-browser-watch', daemon=True)
                self.watchdog.start()
                self.enable_nonce = secrets.token_urlsafe(24)
                if self._wam_server(config):
                    self.wam_nonce = secrets.token_urlsafe(24)
            self.emit('INFO', 'boot', '连接入口已建立，正在检查实时画面')
            while not self.cancel.is_set():
                self._health(config)
                self.cancel.wait(config['health_interval_s'])
        except Exception as exc:
            with self.lock:
                self.phase = 'error'
            self.emit('ERROR', 'boot', '启动连接失败，请断开后重试', {'error': str(exc)})
            self.cancel.set()
            agent = self.agent
            if agent:
                agent.stop()

    def _device_health(self, identifier, status, detail):
        with self.lock:
            if self.cancel.is_set():
                return
            for i, device in enumerate(self.devices):
                if device['id'] == identifier and (device['status'], device['detail']) != (status, detail):
                    self.devices[i] = dict(device, status=status, detail=detail)
                    self.emit('DEBUG' if status in ('online', 'available') else 'WARNING', identifier,
                              device.get('name', identifier), self.devices[i])

    def _third_health(self, config):
        """Poll the external camera independently of onboard perception and motion."""
        while not self.cancel.is_set():
            try:
                data = read_json(config['third_camera']['status_url'], config['request_timeout_s'])
                age = data.get('age_ms')
                if (data.get('running') is not True or data['topics'].get('third') is not True
                        or type(age) not in (float, int) or not 0 <= age <= config['stale_after_s'] * 1000):
                    raise ValueError('第三人称相机未运行或画面已过期')
                status, detail = 'online', f"{data['width']}×{data['height']} · {data['fps']} FPS"
            except Exception as exc:
                status, detail = 'unavailable', str(exc)
            with self.lock:
                if self.agent and hasattr(self.agent, 'frames'):
                    self.agent.frames.update_health({'third': status == 'online'},
                                                    third_status=data if status == 'online' else None)
            self._device_health('third', status, detail)
            self.cancel.wait(config['health_interval_s'])

    def _third_snapshots(self, agent, rtsp=None):
        """Sample the latest decode at refresh_fps. Keep HTTP fallback off the receiver thread."""
        camera = self.config['third_camera']
        period = 1 / self.config['refresh_fps']
        motion = agent.motion
        failure = None
        last_sample = time.monotonic() if rtsp else 0.
        while not self.cancel.is_set():
            started = time.monotonic()
            task = motion.task
            recorder = motion.wam_recorder
            if task is None:
                last_sample = started if rtsp else 0.
            elif rtsp:
                try:
                    sample = rtsp.sample(task)
                    if sample:
                        jpeg, sequence, received = sample
                        with motion.lock:
                            if motion.task is task and not self.cancel.is_set():
                                if agent.frames.received('third', jpeg, sequence=sequence, received_at=received):
                                    last_sample = started
                                    failure = None
                except Exception as exc:
                    if failure != str(exc):
                        self.emit('WARNING', 'third', '第三人称采样失败，将尝试快照', {'error': str(exc)})
                        failure = str(exc)
            else:
                last_sample = recorder.last_third_sample if recorder else 0.
            if task is not None and started - last_sample > .5:
                try:
                    watch = getattr(task, 'drops', None)
                    if watch:
                        headers = {}
                        jpeg = self._snapshot(camera, self.config['request_timeout_s'], headers)
                        seq = headers.get('frame_id')
                        if seq and seq.isdecimal():
                            watch.offer(jpeg, int(seq), started)
                    else:
                        jpeg = self._snapshot(camera, self.config['request_timeout_s'])
                    with motion.lock:
                        if motion.task is task and not self.cancel.is_set():
                            agent.frames.received('third', jpeg, requested_at=started)
                    failure = None
                except Exception as exc:
                    if failure != str(exc):
                        self.emit('WARNING', 'third', '第三人称快照读取失败', {'error': str(exc)})
                        failure = str(exc)
            self.cancel.wait(max(.01, period - (time.monotonic() - started)))

    def _materials_health(self, config):
        """Poll both warehouse endpoints independently so timeouts cannot age camera health."""
        while not self.cancel.is_set():
            try:
                records = materials.catalog(config, self.cancel.is_set)
                status = 'online'
                detail = f"库存与库位接口在线，{len(records)} 个物料编码"
                if any(not item['inventory_consistent'] for item in records.values()):
                    detail += '，部分库存与库位不一致'
            except Exception as exc:
                status, detail = 'unavailable', str(exc)
            self._device_health('materials', status, detail)
            self.cancel.wait(config['health_interval_s'])

    def _health(self, config):
        light = getattr(getattr(self.agent, 'motion', None), 'alarm_light', None)
        if light:
            self._device_health('alarm_light', *light.status)
        server = self._wam_server(config)
        if server:
            self._device_health('wam', *server.status())
        arms = {arm['id']: arm_device(arm) for arm in config['arms']}
        try:
            status = read_json(config['camera_status_url'], config['request_timeout_s'])
            topics = status.get('topics')
            if not isinstance(topics, dict):
                raise ValueError('相机状态缺少 topics')
            health = {c['id']: topics.get(c['status_key']) is True for c in config['cameras']}
            error = None
        except Exception as exc:
            health, error = {c['id']: False for c in config['cameras']}, str(exc)
        with self.lock:
            self.devices = [arms.get(device['id'], device) for device in self.devices]
            changed = health != self.camera_health
            self.camera_health, self.health_at = health, time.monotonic()
            if self.agent and hasattr(self.agent, 'frames'):
                self.agent.frames.update_health(health)
        if changed:
            self.emit('DEBUG' if all(health.values()) else 'WARNING', 'camera',
                      '相机采集状态已更新', {'receiving': health, 'error': error})
        try:
            runtime = read_json(config['runtime_url'].rstrip('/') + '/ego/summary', config['request_timeout_s'])
            if runtime.get('mode') not in ('real', 'fake'):
                raise ValueError('ER 状态缺少设备模式')
            runtime_error = None
        except Exception as exc:
            runtime, runtime_error = None, str(exc)
        with self.lock:
            changed = (runtime is None) != (self.runtime is None) or runtime_error != self.runtime_error
            self.runtime, self.runtime_error = runtime, runtime_error
        if changed:
            self.emit('DEBUG' if runtime else 'WARNING', 'runtime',
                      'ER 状态已读取' if runtime else 'ER 不可达；控制台画面仍可使用',
                      runtime if runtime else {'error': runtime_error})

    @staticmethod
    def _snapshot(camera, timeout, headers=None):
        options = {'headers': headers} if headers is not None else {}
        data, media = fetch(camera['snapshot_url'], timeout, **options)
        if media != 'image/jpeg' or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
            raise ValueError('快照接口未返回完整 JPEG 图像')
        return data

    def _camera(self, camera):
        failure = None
        timeout = self.config['request_timeout_s']
        period = 1 / self.config['refresh_fps']
        while not self.cancel.is_set():
            started = time.monotonic()
            try:
                data = self._snapshot(camera, timeout)
                with self.lock:
                    first = camera['id'] not in self.frames
                    turn = None
                    if self.agent and hasattr(self.agent, 'frames'):
                        self.agent.frames.received(camera['id'], data)
                        if (self.camera_health.get(camera['id'])
                                and time.monotonic() - self.health_at <= self.config['stale_after_s']):
                            turn = getattr(self.agent.motion, 'wam_recorder', None)
                    self.frames[camera['id']] = (data, time.monotonic(), time.time())
                if turn:
                    turn.frame(camera['id'], data)
                if first or failure:
                    self.emit('DEBUG', 'camera', camera['name'] + '快照接收正常', {'bytes': len(data)})
                failure = None
            except Exception as exc:
                error = str(exc)
                if error != failure:
                    self.emit('WARNING', 'camera', camera['name'] + '快照接收失败', {'error': error})
                failure = error
            self.cancel.wait(max(.01, period - (time.monotonic() - started)))

    def frame(self, identifier: str, generation: int) -> bytes:
        """Return only fresh frames with fresh upstream health, never offline placeholders."""
        with self.lock:
            if self.config is None or generation != self.generation:
                raise HttpError(409, '相机配置已切换')
            frame = self.frames.get(identifier)
            now = time.monotonic()
            if (self.phase != 'connected' or not frame or not self.camera_health.get(identifier)
                    or now - frame[1] > self.config['stale_after_s']
                    or now - self.health_at > self.config['stale_after_s']):
                raise HttpError(503, '未收到有效的实时画面')
            return frame[0]

    def arm_pose(self, generation):
        """Read the active generation's passive cache without touching either arm."""
        with self.lock:
            if self.phase != 'connected' or generation != self.generation or not self.agent:
                raise HttpError(409, '设备连接已切换')
            stream = self.agent.motion.poses
            if stream is None:
                raise HttpError(503, '此配置未提供双臂几何参数')
            return stream.select()

    def state(self, since=0):
        """Describe read-only connectivity separately from agent and motion readiness."""
        with self.lock:
            now = time.monotonic()
            cameras = []
            if self.config:
                for camera in self.config['cameras']:
                    frame = self.frames.get(camera['id'])
                    live = (self.phase == 'connected' and frame is not None and self.camera_health.get(camera['id'], False)
                            and now - frame[1] <= self.config['stale_after_s']
                            and now - self.health_at <= self.config['stale_after_s'])
                    cameras.append({**camera, 'live': live, 'received_at': frame[2] if frame else None,
                                    'age_s': round(now-frame[1], 2) if frame else None})
            agent = self.agent
            light = getattr(getattr(agent, 'motion', None), 'alarm_light', None)
            snapshot = dict(
                buzzer_enabled=bool(light and light.buzzer_enabled),
                buzzer_nonce=self.buzzer_nonce if self.phase == 'connected' else None,
                phase=self.phase, generation=self.generation, config=self.config,
                enable_nonce=self.enable_nonce if self.phase == 'connected' else None,
                wam_nonce=self.wam_nonce if self.phase == 'connected' else None,
                enabling_arms=self.enabling_arms,
                devices=list(self.devices), cameras=cameras, runtime=self.runtime,
                runtime_error=self.runtime_error,
                agent=agent.state() if agent else {'connected': False, 'reason': 'Agent 未启用或配置尚未加载', 'messages': []},
                events=[e for e in self.events if e['id'] > since], cursor=self.sequence)
        # Disk reads must never hold the device lock or delay a stop request.
        if agent and snapshot['agent'].get('sessionId'):
            agent.chat.attach_thinking(snapshot['agent'])
        return snapshot

    @contextmanager
    def _operator_action(self):
        """Never queue an operator command behind recovery or a configuration change."""
        if not self.lifecycle.acquire(blocking=False):
            raise HttpError(409, '控制台正在处理其他操作')
        try:
            yield
        finally:
            self.lifecycle.release()

    def set_buzzer(self, generation, nonce, enabled):
        """Apply a console-only preference without holding up the task stop handler."""
        with self.lock:
            if (self.phase != 'connected' or self.generation != generation or not self.buzzer_nonce
                    or not secrets.compare_digest(self.buzzer_nonce, nonce)):
                raise HttpError(409, '蜂鸣器开关状态已变化，请刷新页面')
            light = self.agent.motion.alarm_light
            self.buzzer_nonce = None
            pending = light.set_buzzer(enabled)
        try:
            result = pending.result(timeout=3)
            if result['state'] != 'succeeded':
                raise HttpError(503, result['error'])
            self.emit('INFO', 'alarm_light', '已允许蜂鸣器报警' if enabled else '已关闭蜂鸣器，告警仅红闪')
            return dict(enabled=enabled)
        except TimeoutError as exc:
            raise HttpError(504, '蜂鸣器切换超时，请检查开关与实际灯声状态') from exc
        finally:
            with self.lock:
                if self.phase == 'connected' and generation == self.generation:
                    self.buzzer_nonce = secrets.token_urlsafe(24)

    def control_wam(self, generation, nonce, action):
        """Pin the current deployment and reject overlapping tasks or repeated button clicks."""
        with self._operator_action():
            with self.lock:
                if (self.phase != 'connected' or generation != self.generation or not self.wam_nonce
                        or not secrets.compare_digest(nonce, self.wam_nonce)):
                    raise HttpError(409, 'WAM 操作请求已过期，请刷新页面')
                server = self._wam_server(self.config)
                if not server:
                    raise HttpError(409, '当前配置没有本地 WAM 服务端')
                if self.agent:
                    state = self.agent.state()
                    if state['busy'] or state.get('motion', {}).get('active'):
                        raise HttpError(409, '请先停止当前任务，再操作 WAM 服务端')
                self.wam_nonce = None
            try:
                status, detail = server.control(action)
                self._device_health('wam', status, detail)
                return dict(status=status, detail=detail)
            except RuntimeError as exc:
                self._device_health('wam', *server.status())
                raise HttpError(503, str(exc)) from exc
            finally:
                with self.lock:
                    self.wam_nonce = secrets.token_urlsafe(24)

    def enable_arms(self, generation, nonce, fault_id):
        """Consume a single operator action and pin the selected robot through recovery."""
        with self._operator_action():
            with self.lock:
                if (self.phase != 'connected' or self.agent is None or generation != self.generation
                        or not self.enable_nonce or not secrets.compare_digest(nonce, self.enable_nonce)):
                    raise HttpError(409, '连接或使能请求已过期，请刷新页面')
                if self.agent.state()['busy']:
                    raise HttpError(409, '请等待当前操作员任务结束')
                self.enabling_arms = True
                self.enable_nonce = None
            try:
                return self.agent.motion.enable_arms(fault_id)
            finally:
                with self.lock:
                    self.enabling_arms = False
                    self.enable_nonce = secrets.token_urlsafe(24)

    def heartbeat(self, owner, leave=False):
        """An expired tab cannot revive its task or cancel the next one."""
        with self.lock:
            if not self.owner or self.owner != owner or time.monotonic() >= self.expires:
                return {'active': False}
            if not self.agent or not self.agent.state()['busy']:
                self.owner = None
                return {'active': False}
            self.expires = 0. if leave else time.monotonic() + HEARTBEAT_TIMEOUT_S
            return {'active': not leave}

    def _watch(self):
        while not self.cancel.wait(.15):
            with self.lock:
                if not self.owner or time.monotonic() < self.expires:
                    continue
            if not self.lifecycle.acquire(blocking=False):
                continue
            try:
                with self.lock:
                    if not self.owner or not self.agent or time.monotonic() < self.expires:
                        continue
                    self.owner = None
                    if not self.agent.state()['busy']:
                        continue
                self.emit('WARNING', 'console', '任务页面已离线，正在取消任务和监控，请检查设备状态')
                try:
                    self.agent.stop()
                except Exception as exc:
                    self.emit('ERROR', 'console', '离线停止结果未知，请检查设备', {'error': str(exc)})
            finally:
                self.lifecycle.release()

    def chat(self, text, generation=None, owner=None, record=False):
        """Accept messages only while the selected configuration remains connected."""
        with self._operator_action():
            with self.lock:
                if self.phase != 'connected' or self.agent is None:
                    raise HttpError(409, '请先加载配置并启用 Agent')
                if generation != self.generation or type(generation) is not int:
                    raise HttpError(409, '配置已切换，请刷新页面')
                if not isinstance(owner, str) or not re.fullmatch('[a-f0-9]{32}', owner):
                    raise HttpError(400, '缺少任务页面标识，请刷新控制台')
            # Pin the generation, but never hold the camera lock through recording setup.
            result = self.agent.send(text, record=True) if record else self.agent.send(text)
            with self.lock:
                self.owner = owner
                self.expires = time.monotonic() + HEARTBEAT_TIMEOUT_S
                self.enable_nonce = secrets.token_urlsafe(24)
            return result

    def skill_detail(self, name, generation):
        """Expose only the selected agent's skill snapshot, rejecting stale configuration views."""
        with self.lifecycle, self.lock:
            if self.phase != 'connected' or self.agent is None or generation != self.generation:
                raise HttpError(409, '真机配置已切换或断开，请刷新后再查看 skill')
            return self.agent.chat.skills.detail(name)

    def save_skill(self, name, text, previous, generation):
        """Serialize disk edits against configuration changes and operator turn admission."""
        with self.lifecycle, self.lock:
            if self.phase != 'connected' or self.agent is None or generation != self.generation:
                raise HttpError(409, '真机配置已切换或断开，请刷新后再保存 skill')
            result = self.agent.chat.save_skill(name, text, previous)
            self.emit('INFO', 'skill', '已保存 skill：' + name, {'revision': result['revision']})
            return result

    def stop_agent(self):
        """Cancel the operator turn and return the motion runtime's stop report."""
        with self.lifecycle:
            if self.agent is None:
                raise HttpError(409, 'Agent 未启用')
            self.owner = None
            return self.agent.stop(operator=True)

    def new_session(self, generation):
        """Serialize a conversation reset against sends and configuration changes."""
        with self.lifecycle, self.lock:
            if self.phase != 'connected' or self.agent is None or generation != self.generation:
                raise HttpError(409, '真机配置已切换或断开，请刷新后再新建会话')
            return self.agent.new_session()

    def set_thinking_level(self, level, generation):
        """Serialize main-model changes with operator messages and robot selection."""
        with self._operator_action(), self.lock:
            if self.phase != 'connected' or self.agent is None or generation != self.generation:
                raise HttpError(409, '真机配置已切换或断开，请刷新后再设置思考档位')
            return self.agent.chat.set_thinking_level(level)

    def set_context(self, text, previous, generation):
        """Reject edits for a disconnected or replaced robot before persisting task context."""
        with self.lifecycle, self.lock:
            if self.phase != 'connected' or self.agent is None or generation != self.generation:
                raise HttpError(409, '真机配置已切换或断开，请刷新后再保存')
            return self.agent.set_context(text, previous)

    def unload(self):
        """Cancel owned motion and conversation before releasing camera subscriptions."""
        with self.lifecycle:
            self._unload()

    def _unload(self):
        with self.lock:
            self.cancel.set()
            worker = self.worker
            self.phase = 'disconnecting'
        self.owner = None
        if self.watchdog:
            self.watchdog.join()
            self.watchdog = None
        if self.agent:
            self.agent.close()
            self.agent = None
        if worker:
            worker.join()
        for reader in self.readers:
            reader.join()
        with self.lock:
            self.readers.clear()
            self.worker = None
            self.config = None
            self.frames.clear()
            self.camera_health.clear()
            self.devices.clear()
            self.wam_nonce = None
            self.buzzer_nonce = None
            self.runtime = None
            self.runtime_error = None
            self.phase = 'idle'
            self.generation += 1
        self.emit('INFO', 'console', '已断开控制台连接；本控制台发起的任务已结束')

    def close(self):
        """Reject future loads and wait for all console-owned readers to settle."""
        with self.lifecycle:
            with self.lock:
                self.closed = True
            self._unload()
