"""Per-device homing evidence for the current Linux host boot."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile
from uuid import UUID


def boot_id():
    return str(UUID(Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()))


class LiftOrigin:
    """The console supplies a private directory. Standalone runtimes may keep only local evidence."""

    def __init__(self, config, directory, emit):
        lift = config['lift']
        self.device = dict(robot_id=config['id'], model=config['model'], port=lift['port'], motor_id=lift['motor_id'])
        self.path = directory / (config['id'] + '.json') if directory is not None else None
        self.emit = emit
        self.homed_at = None
        if self.path is None:
            return
        try:
            record = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            emit('WARNING', 'lift', f'升降柱归零记录读取失败，零点未确认：{exc}')
            return
        try:
            if not isinstance(record, dict) or record.get('device') != self.device or record.get('boot_id') != boot_id():
                return
            stamp = record.get('homed_at_unix_s')
            if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0:
                raise ValueError('归零时间无效')
            self.homed_at = stamp
        except (OSError, ValueError, OverflowError) as exc:
            emit('WARNING', 'lift', f'无法核对本次开机的升降柱归零记录：{exc}')

    def snapshot(self):
        stamp = self.homed_at
        if stamp is None:
            return {'origin': 'unverified'}
        return {'origin': 'homed_this_boot', 'homed_at_unix_s': stamp}

    def invalidate(self):
        """Forget the previous home before a new attempt can move or reset the encoder."""
        if self.path is not None:
            try:
                self.path.unlink(missing_ok=True)
            except OSError as exc:
                raise RuntimeError(f'无法撤销旧归零记录，未启动升降柱归零：{exc}') from exc
        self.homed_at = None

    def record_success(self, stamp):
        """Keep measured success in memory even if storage cannot survive a console restart."""
        self.homed_at = stamp
        if self.path is None:
            return
        try:
            record = dict(device=self.device, boot_id=boot_id(), homed_at_unix_s=stamp)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix='.home-')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(record, stream)
                    stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.path)
            finally:
                Path(name).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            warning = f'升降柱已归零，记录保存失败，重新连接后需重新核实：{exc}'
            self.emit('WARNING', 'lift', warning)
            return warning
