"""VeOmni zhongzm client bridge. Only a dedicated Piper worker loads the installed SDK."""
from importlib import import_module
import json
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace

from .manipulation import WAM_SPEED_PERCENT

NAME = 'VeOmni WAM · zhongzm'
PATH_FIELDS = ('client_server_dir', 'piper_client_dir')


def load_client(directory):
    """Bind tasks.client_server to the selected version without importing the training repo."""
    root = Path(directory).resolve()
    if root.name != 'client_server' or not (root / 'client/piper/__main__.py').is_file():
        raise ValueError('找不到 VeOmni Piper 客户端，请检查 wam.client_server_dir')
    # The version snapshot ships client_server as a subtree of the tasks namespace.
    # Limit that namespace to this worker and reject accidental imports of another SDK.
    if 'tasks' not in sys.modules:
        tasks = ModuleType('tasks')
        tasks.__path__ = [str(root.parent)]
        sys.modules['tasks'] = tasks
    if list(getattr(sys.modules['tasks'], '__path__', ())) != [str(root.parent)]:
        raise RuntimeError('当前进程已加载其他版本的 tasks，请在独立 worker 中启动 WAM')
    package = import_module('tasks.client_server')
    if Path(package.__file__).resolve().parent != root:
        raise RuntimeError('VeOmni 客户端加载路径与 wam.client_server_dir 不符，请检查版本覆盖设置')
    return import_module('tasks.client_server.client.piper.__main__')


def configure(config, args, directory):
    """Resolve hardware settings and the requested prompt without opening any devices."""
    deployment = config['wam']
    sdk = load_client(deployment['client_server_dir'])
    hardware = sdk.load_lingbot(deployment['piper_client_dir'])
    cfg = sdk.configuration(SimpleNamespace(config_file=None, control_mode=args['control_mode'],
                        prompt=args['prompt'], max_chunks=args['max_chunks'], host=deployment['host'],
                        port=deployment['port'], output=directory), hardware)
    cfg.__dict__.update({k: v for k, v in args.items() if k not in ('timeout_s', 'expected_execute_steps')})
    arms = {a['id']: a['device'] for a in config['arms']}
    cameras = {c['id']: c['topic'] for c in config['cameras']}
    cfg.__dict__.update(can_left=arms['left'], can_right=arms['right'], cam_high=cameras['head'],
                        cam_left=cameras['left_wrist'], cam_right=cameras['right_wrist'],
                        cam_width=deployment['camera_width'], cam_height=deployment['camera_height'],
                        cam_fps=deployment['camera_fps'], save_dir=directory,
                        movej_speed_percent=WAM_SPEED_PERCENT / 100, model_family='veomni')
    return sdk, hardware, cfg


class BoundaryReached(Exception):
    """Normal finish acknowledged before any command from the next block."""


def monitored_protocol(base, control):
    """Keep the SDK's full run loop, including smoothing and feedback across blocks."""
    class MonitoredProtocol(base):
        def infer(self, observation, stop_check=None):
            # Only finish_block advances observation_step after every upload succeeds.
            completed = self.observation_step // self.execute_steps
            if control.boundary(completed) == 'quit':
                raise BoundaryReached
            result = super().infer(observation, stop_check=stop_check)
            # A finish during inference can still discard this entire unexecuted block.
            if control.finish_requested():
                raise BoundaryReached
            return result
    return MonitoredProtocol


def connect(sdk, cfg, expected_execute_steps, check, control=None):
    """Validate server identity and joint geometry before enabling hardware. No retries."""
    deadline = time.monotonic() + 10
    def waiting():
        check()
        if time.monotonic() >= deadline:
            raise TimeoutError('VeOmni 握手超时，请检查 WAM 服务')
        return False

    # VeOmni uses the Cosmos v2 wire name and CosmosProtocol class for its own SDK.
    client = sdk.InferenceClient(f'ws://{cfg.server_host}:{cfg.server_port}', control_mode='joint',
                                 metadata_stop_check=waiting)
    try:
        meta = client.metadata
        if (meta.get('implementation') not in ('veomni-observation-kv', 'veomni-full-pack')
                or meta.get('mode') != 'policy' or meta.get('action_dim') != 55
                or meta.get('template_id') != 'unified55-xyzw-absolute-gripper-hand-v4'
                or meta.get('camera_keys') != ['cam_high', 'cam_left_wrist', 'cam_right_wrist']
                or meta.get('action_format') != 'unified55-native'
                or meta.get('state_format') != 'unified55-native'
                or any(meta.get(k) != 6 for k in ('left_arm_dof', 'right_arm_dof'))):
            raise ValueError('WAM 握手与 VeOmni 双 Piper joint 协议不兼容，请核对服务端版本和模型')
        protocol = monitored_protocol(sdk.CosmosProtocol, control) if control else sdk.CosmosProtocol
        session = protocol(client, cfg)
        if expected_execute_steps is not None and meta['execute_steps'] != expected_execute_steps:
            raise ValueError('服务端 execute_steps 与请求不匹配')
        return client, session
    except BaseException:
        client.close()
        raise


def execute(config, args, directory, resources, check, *, monitored=False):
    """Run a finite chunk budget. Completion does not establish grasp/place success."""
    sdk, hardware, cfg = configure(config, args, directory)
    control = ChunkControl(Path(directory), hardware.send_action, check) if monitored else None
    check()
    client, protocol = connect(sdk, cfg, args.get('expected_execute_steps'), check, control)
    resources.extend(((client, 'close'), (protocol, 'protocol')))
    check()
    import rospy
    if not rospy.core.is_initialized():
        rospy.init_node('steward_wam', anonymous=True, disable_signals=True)
    camera = hardware.CameraManager(cam_high_topic=cfg.cam_high, cam_left_topic=cfg.cam_left,
             cam_right_topic=cfg.cam_right, width=cfg.cam_width, height=cfg.cam_height, fps=cfg.cam_fps)
    resources.append((camera, 'stop'))
    camera.start()
    check()
    piper = hardware.PiperController(can_left=cfg.can_left, can_right=cfg.can_right)
    # Register before connect so partial left/right connection failures also stop and close.
    resources.append((piper, 'piper'))
    piper.connect()
    for robot in (piper.robot_l, piper.robot_r):
        check()
        deadline = time.monotonic() + 3
        while not robot.enable():
            check()
            if time.monotonic() >= deadline:
                raise RuntimeError('机械臂使能超时')
            time.sleep(.02)
        robot.set_speed_percent(WAM_SPEED_PERCENT)
        hardware.restore_movej_mode(robot)
    smoother = None if cfg.smooth_method == 'none' else hardware.JointTrajectorySmoother(
        smooth_method=cfg.smooth_method, smooth_factor=cfg.smooth_factor, v_max=cfg.v_max,
        dt=cfg.action_dt, outlier_threshold_deg=cfg.outlier_threshold,
        savgol_window=cfg.savgol_window, savgol_order=cfg.savgol_order, butter_cutoff=cfg.butter_cutoff)
    logger = hardware.InferenceLogger(directory, cfg.prompt)
    logger.start(cfg.control_mode)
    resources.append((logger, 'logger'))
    report = sdk.RunReport(cfg)
    def stop_check():
        check()
        return False
    def send_action(*args):
        # The SDK can read feedback between its last check and the actual CAN send.
        check()
        hardware.send_action(*args)
    try:
        sdk.run_loop(piper, camera, protocol, cfg, logger, smoother,
                     control.send if control else send_action, stop_check, report)
    except KeyboardInterrupt as exc:
        try:
            report.update(status='stopped', error=str(exc))
        except OSError as error:
            # Preserve the operator interrupt even if the log volume is full.
            print(f'无法记录 WAM 中断状态。{error}', file=sys.stderr, flush=True)
        raise
    except BoundaryReached:
        if not control or not control.finished or control.completed != report.data['completed_chunks']:
            raise RuntimeError('无法核对 VeOmni 已完成的 chunk 数')
        report.update(status='complete')
    check()
    result = completion(report.data, cfg.max_chunks, bool(control and control.finished))
    if cfg.save_prediction_video and protocol.predicted_chunks:
        result['prediction_video'] = protocol.save_prediction_video(Path(directory) / 'prediction.mp4',
                                                                    stop_check=stop_check)
    return result


class ChunkControl:
    """Publish completed blocks and gripper targets to the task monitor."""

    def __init__(self, directory, send, check):
        self.directory, self.dispatch, self.check = directory, send, check
        self.finished = False
        self.completed = 0
        self.targets = None

    def boundary(self, completed):
        self.check()
        self.completed = completed
        self.publish()
        return 'quit' if self.finish_requested() else 'next'

    def finish_requested(self):
        self.check()
        self.finished = (self.directory / 'finish').exists()
        return self.finished

    def publish(self):
        record = dict(completed_chunks=self.completed, targets_mm=self.targets or {})
        with (self.directory / 'events.jsonl').open('a') as stream:
            stream.write(json.dumps(record) + '\n')

    def send(self, piper, left, right, gl, gr, mode, first):
        self.check()
        self.dispatch(piper, left, right, gl, gr, mode, first)
        targets = dict(left=round(float(gl)*1000, 2), right=round(float(gr)*1000, 2))
        if self.targets != targets:
            self.targets = targets
            self.publish()


def completion(report, budget, finished):
    """An early exit requires explicit acknowledgement from the chunk callback."""
    count = report['completed_chunks']
    if report['status'] != 'complete' or not (count == budget or finished and 0 <= count < budget):
        raise RuntimeError('WAM 未执行完请求的 chunk 数')
    return dict(state='succeeded', execution_complete=True, task_success='unknown', report=report,
                finish_reason='chunk_boundary' if finished else 'budget',
                message='WAM 已结束，未验证抓取或放置成功，不自动归零或重试')
