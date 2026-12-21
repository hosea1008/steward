"""Read-only per-model connection boot. Connection checks never enable or move devices."""
from __future__ import annotations

import json
from pathlib import Path
import socket
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from ..drivers.wam import adapter


def fetch(url: str, timeout: float, limit: int = 4_000_000) -> tuple[bytes, str]:
    """Read a bounded device response directly, without workstation proxy settings."""
    with build_opener(ProxyHandler({})).open(url, timeout=timeout) as response:
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError('设备响应超过大小限制')
        return data, response.headers.get_content_type()


def read_json(url: str, timeout: float) -> dict:
    """Require an object response from a device's status endpoint."""
    data, _ = fetch(url, timeout)
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError('设备状态不是 JSON 对象')
    return result


def arm_device(arm: dict) -> dict:
    """Report the live CAN link independently of joint feedback and motor power."""
    try:
        state = (Path('/sys/class/net') / arm['device'] / 'operstate').read_text().strip()
        detail = 'CAN 接口已启动，关节使能需单独验证' if state == 'up' else f'CAN 接口状态为 {state}'
    except FileNotFoundError:
        state, detail = None, '未找到 CAN 接口'
    except OSError as exc:
        state, detail = None, f'无法读取 CAN 接口状态。{exc}'
    return dict(id=arm['id'], name=arm['name'], address=arm['device'],
                status='available' if state == 'up' else 'unavailable', detail=detail)


def boot_cobot_magic(config: dict, emit) -> list[dict]:
    """Probe CAN link state and navigation ports; return read-only entry points."""
    devices = []
    for arm in config['arms']:
        item = arm_device(arm)
        devices.append(item)
        level = 'DEBUG' if item['status'] == 'available' else 'WARNING'
        emit(level, 'device', item['name'] + '：' + item['detail'], item)
    for key, label in [('http_url', '导航 HTTP'), ('websocket_url', '导航 WebSocket')]:
        address = config['navigation'][key]
        parsed = urlsplit(address)
        port = parsed.port or (443 if parsed.scheme in ('https', 'wss') else 80)
        try:
            with socket.create_connection((parsed.hostname, port), timeout=config['request_timeout_s']):
                pass
            status, detail = 'reachable', '端口可达；未登录或发送导航指令'
        except OSError as exc:
            status, detail = 'unavailable', str(exc)
        item = dict(id=key, name=label, address=address, status=status, detail=detail)
        devices.append(item)
        emit('DEBUG' if status == 'reachable' else 'WARNING', 'device', label + '：' + detail, item)
    wam = config['wam']
    name = adapter(wam).NAME
    try:
        with socket.create_connection((wam['host'], wam['port']), timeout=config['request_timeout_s']):
            pass
        status, detail = 'reachable', '端口可达；调用时校验服务端协议和模型实现，未推理或使能机械臂'
    except OSError as exc:
        status, detail = 'unavailable', str(exc)
    item = dict(id='wam', name=name, address=f"ws://{wam['host']}:{wam['port']}",
                status=status, detail=detail)
    devices.append(item)
    emit('DEBUG' if status == 'reachable' else 'WARNING', 'device', name + '：' + detail, item)
    return devices


# Deployment files name a supported model; they cannot inject executable code.
BOOT_ADAPTERS = {'agilex-cobot-magic': boot_cobot_magic}
