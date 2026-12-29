"""Read-only per-model connection boot. Connection checks never enable or move devices."""
from __future__ import annotations

import json
from http.client import parse_headers
from pathlib import Path
import socket
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from ..drivers.wam import adapter


def fetch(url: str, timeout: float, limit: int = 4_000_000, *, headers=None) -> tuple[bytes, str]:
    """Read a bounded device response directly, without workstation proxy settings."""
    with build_opener(ProxyHandler({})).open(url, timeout=timeout) as response:
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError('设备响应超过大小限制')
        if headers is not None:
            headers['frame_id'] = response.headers.get('X-Frame-Id')
        return data, response.headers.get_content_type()


def mjpeg_frames(url, timeout, stop):
    """Yield bounded JPEGs and their optional source sequence numbers."""
    with build_opener(ProxyHandler({})).open(url, timeout=timeout) as response:
        boundary = response.headers.get_boundary()
        if response.headers.get_content_type() != 'multipart/x-mixed-replace' or not boundary:
            raise ValueError('第三人称视频接口未返回 MJPEG')
        marker = b'--' + boundary.encode('ascii')
        previous = None
        last_frame = time.monotonic()
        while not stop.is_set():
            line = response.readline(256)
            if time.monotonic() - last_frame > timeout:
                raise TimeoutError('第三人称视频流没有新画面')
            if line in (b'\r\n', b'\n'):
                continue
            if not line or line.rstrip() != marker:
                raise ValueError('第三人称视频流中断或分隔符无效')
            headers = parse_headers(response)
            size = int(headers.get('Content-Length', '0'))
            if headers.get_content_type() != 'image/jpeg' or not 0 < size <= 4_000_000:
                raise ValueError('第三人称视频帧类型或长度无效')
            data = response.read(size)
            if len(data) != size or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
                raise ValueError('第三人称视频帧不完整')
            frame_id = headers.get('X-Frame-Id')
            if frame_id is None or frame_id != previous:
                last_frame = time.monotonic()
                sequence = int(frame_id) if frame_id and len(frame_id) <= 19 and frame_id.isdecimal() else None
                yield data, sequence
            previous = frame_id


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
    driver = adapter(wam)
    name = driver.NAME
    scripted = wam['adapter'] == 'veomni-script'
    address = wam['client_script'] if scripted else wam['api_url']
    try:
        if scripted:
            if not Path(address).is_file():
                raise ValueError('找不到 Piper 推理启动脚本')
            status, detail = 'available', '本地推理脚本可用，未验证模型服务'
            if 'server' in wam:
                address = f"ws://127.0.0.1:{wam['server']['port']}"
                status, detail = 'unknown', '正在检查本地 WAM 服务端'
            elif wam.get('api_url'):
                # The optional website probe is informational only. Execution needs no website API.
                service = read_json(wam['api_url'].rstrip('/') + '/status', config['request_timeout_s'])
                if service['server']['ready'] is not True:
                    raise ValueError('网站报告模型服务未就绪')
                status, detail = 'reachable', '网站报告模型服务就绪，推理由本地脚本启动'
        else:
            driver.ready(read_json(address.rstrip('/') + '/status', config['request_timeout_s']))
            status, detail = 'reachable', '网页推理服务已就绪，执行时沿用网页保存的配置'
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        status, detail = 'unavailable', str(exc)
    item = dict(id='wam', name=name, address=address, status=status, detail=detail)
    devices.append(item)
    emit('DEBUG' if status != 'unavailable' else 'WARNING', 'device', name + '：' + detail, item)
    return devices


# Deployment files name a supported model; they cannot inject executable code.
BOOT_ADAPTERS = {'agilex-cobot-magic': boot_cobot_magic}
