"""Passive Piper V2 feedback capture and immutable, per-robot pose records."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import struct
import tempfile
import time
import unicodedata

from steward.net import HttpError

# Piper V2 broadcasts joint pairs 1/2, 3/4, 5/6, gripper and six motor reports.
JOINT_IDS = (0x2A5, 0x2A6, 0x2A7)
MOTOR_IDS = range(0x251, 0x257)
FRAME_IDS = (*JOINT_IDS, 0x2A8, *MOTOR_IDS)
# Linux SO_TIMESTAMPNS_NEW provides kernel receive times, including time spent queued.
TIMESTAMP_NS = 64
MAX_SPAN_NS = 50_000_000


def resolve(args):
    """Require operator-supplied metadata before opening either CAN interface."""
    if not isinstance(args, dict) or args.keys() != {'name', 'comment'}:
        raise HttpError(400, '请提供姿态名称 name 和姿态注释 comment')
    name = resolve_name(args['name'])
    if not isinstance(args['comment'], str) or not 1 <= len(args['comment'].strip()) <= 2000:
        raise HttpError(400, '姿态注释必须为 1–2000 个字符')
    return {'name': name, 'comment': args['comment'].strip()}


def resolve_name(name):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 128:
        raise HttpError(400, '姿态名称必须为 1–128 个字符')
    return unicodedata.normalize('NFC', name.strip())


def position_path(directory, name):
    return directory / (hashlib.sha256(name.encode('utf-8')).hexdigest() + '.json')


def decode_arm(device, frames):
    """Keep signed integer feedback in hardware order, without floating-point conversion."""
    angles = [angle for cid in JOINT_IDS for angle in struct.unpack('>ii', frames[cid][1])]
    motors = []
    for cid in MOTOR_IDS:
        speed, current, position = struct.unpack('>hhi', frames[cid][1])
        motors.append({'position_raw': position, 'speed_raw': speed, 'current_raw': current})
    data = {'device': device, 'joint_angles_mdeg': angles, 'motors': motors}
    if 0x2A8 in frames:
        opening, effort, status = struct.unpack('>ihBx', frames[0x2A8][1])
        data.update(gripper_opening_um=opening, gripper_effort_raw=effort, gripper_status=status)
    return data


def capture(devices, cancelled):
    """Listen only. Require all twenty fresh frames within one bounded receive window."""
    with feedback_stream(devices) as sockets:
        return read_snapshot(sockets, cancelled, 3)


def feedback_stream(devices, *, include_gripper=True):
    """Keep one pair of receive-only sockets for a snapshot or an entire interpolation."""
    frame_ids = FRAME_IDS if include_gripper else (*JOINT_IDS, *MOTOR_IDS)
    return frame_stream(devices, frame_ids)


@contextmanager
def frame_stream(devices, frame_ids):
    """Receive only the requested Piper feedback frames on the two configured buses."""
    mask = socket.CAN_EFF_FLAG | socket.CAN_RTR_FLAG | socket.CAN_SFF_MASK
    filters = b''.join(struct.pack('=II', cid, mask) for cid in frame_ids)
    with ExitStack() as stack:
        sockets = {}
        for side in ('left', 'right'):
            sock = stack.enter_context(socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW))
            sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, filters)
            sock.setsockopt(socket.SOL_SOCKET, TIMESTAMP_NS, 1)
            sock.bind((devices[side],))
            sockets[sock] = side
        yield sockets, devices, frame_ids


def read_snapshot(stream, cancelled, timeout):
    """Discard queued samples from before this read, including on repeated calls."""
    _, devices, _ = stream
    frames, first, last = read_frames(stream, cancelled, timeout)
    return {'captured_at': datetime.fromtimestamp(last / 1e9, timezone.utc).isoformat(),
            'sample_span_ns': last - first,
            'arms': {side: decode_arm(devices[side], group) for side, group in frames.items()}}


def read_frames(stream, cancelled, timeout):
    """Require fresh kernel timestamps for every requested frame on both arms."""
    sockets, _, frame_ids = stream
    frames = {'left': {}, 'right': {}}
    start = time.time_ns()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancelled():
            raise InterruptedError('双臂反馈读取已取消')
        for sock in select.select(list(sockets), [], [], .05)[0]:
            packet, ancillary, _, _ = sock.recvmsg(16, socket.CMSG_SPACE(16))
            cid, size, payload = struct.unpack('=IB3x8s', packet)
            if cid not in frame_ids or size != 8:
                continue
            for level, kind, data in ancillary:
                if level == socket.SOL_SOCKET and kind == TIMESTAMP_NS:
                    seconds, ns = struct.unpack('=qq', data)
                    received = seconds * 1_000_000_000 + ns
                    if received >= start:
                        frames[sockets[sock]][cid] = (received, payload)
        if all(len(group) == len(frame_ids) for group in frames.values()):
            times = [stamp for group in frames.values() for stamp, _ in group.values()]
            first, last = min(times), max(times)
            if last - first <= MAX_SPAN_NS and 0 <= time.time_ns() - last <= MAX_SPAN_NS:
                return frames, first, last
    missing = {side: [hex(cid) for cid in frame_ids if cid not in group] for side, group in frames.items()}
    raise TimeoutError(f'双臂反馈不完整或不同步。缺失 CAN 帧 {missing}')


def record(config, directory, metadata, cancelled):
    """Publish only a complete JSON file. An existing name always wins, even across processes."""
    name = metadata['name']
    path = position_path(directory, name)
    duplicate = f'姿态名称“{name}”已存在，原记录未修改，请换一个名称'
    if path.exists():
        raise FileExistsError(duplicate)
    if cancelled():
        raise InterruptedError('双臂姿态录制已取消')
    devices = {arm['id']: arm['device'] for arm in config['arms']}
    snapshot = capture(devices, cancelled)
    entry = {'version': 1, 'robot_id': config['id'], 'model': config['model'], **metadata, **snapshot}
    return publish(directory, entry, cancelled)


def publish(directory, entry, cancelled):
    """Install a complete pose without overwriting a recording or derived pose of the same name."""
    name = entry['name']
    path = position_path(directory, name)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            json.dump(entry, temp, ensure_ascii=False, indent=2, allow_nan=False)
            temp.write('\n')
            temp.flush()
            os.fsync(temp.fileno())
            if cancelled():
                raise InterruptedError('双臂姿态录制已取消')
            try:
                os.link(temp_path, path)
            except FileExistsError as exc:
                raise FileExistsError(f'姿态名称“{name}”已存在，原记录未修改，请换一个名称') from exc
        finally:
            temp_path.unlink(missing_ok=True)
    return {'state': 'succeeded', 'path': str(path), **entry}
