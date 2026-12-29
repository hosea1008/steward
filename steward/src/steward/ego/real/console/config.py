"""Load trusted local robot configurations; request bodies select IDs, never file paths."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from ..arm_pose import validate_geometry
from ..drivers.wam import adapter

DEFAULT_CONFIG_DIR = Path(__file__).with_name('configs')


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} 必须是非空字符串')
    return value


def _identifier(value, field):
    value = _text(value, field)
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', value):
        raise ValueError(f'{field} 只能包含字母、数字、下划线或连字符')
    return value


def _url(value, field, schemes=('http', 'https')):
    value = _text(value, field)
    parsed = urlsplit(value)
    if parsed.scheme not in schemes or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError(f'{field} 地址无效，不允许在地址中保存凭据')
    _ = parsed.port
    return value


def validate(value: dict) -> dict:
    """Validate deployment fields before creating any network connections."""
    if not isinstance(value, dict):
        raise ValueError('配置必须为 JSON 对象')
    for field in ('id', 'model'):
        _identifier(value.get(field), field)
    for field in ('name', 'description'):
        _text(value.get(field), field)
    for field in ('camera_status_url', 'runtime_url'):
        _url(value.get(field), field)
    if 'system_activate_url' in value:
        _url(value['system_activate_url'], 'system_activate_url')
    cameras = value.get('cameras')
    if not isinstance(cameras, list) or not cameras:
        raise ValueError('至少配置一路相机')
    seen = set()
    for camera in cameras:
        if not isinstance(camera, dict):
            raise ValueError('相机配置必须为对象')
        key = _identifier(camera.get('id'), 'camera.id')
        if key in seen:
            raise ValueError('相机 ID 重复')
        seen.add(key)
        for field in ('name', 'topic', 'status_key'):
            _text(camera.get(field), f'camera.{field}')
        for field in ('stream_url', 'snapshot_url'):
            _url(camera.get(field), f'camera.{field}')
    if 'third_camera' in value:
        third = value['third_camera']
        if not isinstance(third, dict) or 'third' in seen:
            raise ValueError('third_camera 需要独立配置，不能与机载相机共用 third ID')
        _text(third.get('name'), 'third_camera.name')
        if type(third.get('drop_detection', False)) is not bool:
            raise ValueError('third_camera.drop_detection 必须为布尔值')
        for field in ('stream_url', 'snapshot_url', 'status_url'):
            _url(third.get(field), f'third_camera.{field}')
        if 'rtsp_url' in third:
            _url(third['rtsp_url'], 'third_camera.rtsp_url', ('rtsp',))
        if 'preview_url' in third:
            _url(third['preview_url'], 'third_camera.preview_url')
        if type(third.get('fps')) is not int or not 1 <= third['fps'] <= 60:
            raise ValueError('third_camera.fps 必须为 1–60 的整数')
    if "arm_pose" in value:
        validate_geometry(value["arm_pose"])
    arms = value.get('arms')
    if not isinstance(arms, list) or not arms:
        raise ValueError('至少配置一个机械臂设备')
    for arm in arms:
        if not isinstance(arm, dict):
            raise ValueError('机械臂配置必须为对象')
        for field in ('id', 'device'):
            _identifier(arm.get(field), f'arm.{field}')
        _text(arm.get('name'), 'arm.name')
        if 'gripper_max_mm' in arm and arm['gripper_max_mm'] not in (70, 100):
            raise ValueError('Piper 夹爪全开行程 gripper_max_mm 必须为 70 或 100')
    if 'materials_url' in value:
        _url(value['materials_url'], 'materials_url')
        if urlsplit(value['materials_url']).query:
            raise ValueError('materials_url 应为不含查询参数的服务地址')
    nav = value.get('navigation')
    if not isinstance(nav, dict):
        raise ValueError('navigation 必须为对象')
    _url(nav.get('http_url'), 'navigation.http_url')
    _url(nav.get('websocket_url'), 'navigation.websocket_url', ('ws', 'wss'))
    _text(nav.get('map'), 'navigation.map')
    _text(nav.get('username'), 'navigation.username')
    _identifier(nav.get('password_env'), 'navigation.password_env')
    lift = value.get('lift')
    if not isinstance(lift, dict):
        raise ValueError('lift 必须为对象')
    if not _text(lift.get('port'), 'lift.port').startswith('/dev/'):
        raise ValueError('lift.port 必须是 /dev/ 下的设备地址')
    if 'alarm_light' in value:
        light = value['alarm_light']
        if not isinstance(light, dict) or not _text(light.get('port'), 'alarm_light.port').startswith('/dev/'):
            raise ValueError('alarm_light.port 必须是 /dev/ 下的设备地址')
        if Path(light['port']).resolve() == Path(lift['port']).resolve():
            raise ValueError('报警灯不能与升降柱共用串口')
    if type(lift.get('motor_id')) is not int or not 1 <= lift['motor_id'] <= 247:
        raise ValueError('lift.motor_id 必须在 1–247 之间')
    if type(lift.get('serial_timeout_s')) not in (int, float) or not .05 <= lift['serial_timeout_s'] <= 1:
        raise ValueError('lift.serial_timeout_s 必须在 0.05–1 之间')
    wam = value.get('wam')
    adapter(wam)
    if wam['adapter'] == 'veomni-script':
        script = Path(_text(wam.get('client_script'), 'wam.client_script'))
        if not script.is_absolute():
            raise ValueError('wam.client_script 必须使用绝对路径')
        if 'server' in wam:
            server = wam['server']
            if not isinstance(server, dict):
                raise ValueError('wam.server 必须为对象')
            for key in ('python', 'script'):
                if not Path(_text(server.get(key), 'wam.server.' + key)).is_absolute():
                    raise ValueError('wam.server.' + key + ' 必须使用绝对路径')
            if type(server.get('port')) is not int or not 1 <= server['port'] <= 65535:
                raise ValueError('wam.server.port 必须是 1–65535 的整数')
    if wam['adapter'] == 'veomni-web' or 'api_url' in wam:
        _url(wam.get('api_url'), 'wam.api_url')
    for field in ('python', 'log_dir'):
        _text(wam.get(field), 'wam.' + field)
    if not isinstance(wam.get('python_paths', []), list) or any(
            not isinstance(path, str) or not path for path in wam.get('python_paths', [])):
        raise ValueError('wam.python_paths 必须是路径列表')
    if not isinstance(wam.get('environment', {}), dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in wam.get('environment', {}).items()):
        raise ValueError('wam.environment 必须是字符串字典')
    devices = {arm['id']: arm['device'] for arm in arms}
    if not {'left', 'right'} <= devices.keys() or devices['left'] == devices['right']:
        raise ValueError('WAM 和双臂归零需要不同的 left/right CAN 设备')
    if not {'head', 'left_wrist', 'right_wrist'} <= seen:
        raise ValueError('WAM 需要 head、left_wrist 和 right_wrist 相机')
    for field, low, high in [('refresh_fps', 1, 30), ('health_interval_s', .2, 60),
                             ('request_timeout_s', .1, 10), ('stale_after_s', 1, 120)]:
        number = value.get(field)
        if type(number) not in (int, float) or not math.isfinite(number) or not low <= number <= high:
            raise ValueError(f'{field} 必须在 {low}–{high} 之间')
    if value['stale_after_s'] <= value['health_interval_s']:
        raise ValueError('stale_after_s 必须大于 health_interval_s')
    return value


def load_configs(directory: Path) -> dict[str, dict]:
    """Read all JSON profiles, rejecting invalid files and duplicate IDs at launch."""
    result = {}
    for path in sorted(directory.glob('*.json')):
        try:
            config = validate(json.loads(path.read_text(encoding='utf-8')))
            if config['id'] in result:
                raise ValueError('配置 ID 重复')
            result[config['id']] = config
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f'{path.name}: {exc}') from exc
    if not result:
        raise ValueError(f'没有找到真机配置: {directory}')
    return result
