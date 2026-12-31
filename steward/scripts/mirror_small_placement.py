"""Derive the split Cobot's left placement from its local right pose, without opening CAN."""
from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np

from steward.ego.real.arm_pose import posture
from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs
from steward.ego.real.drivers import arm_position, arm_restore

SOURCE = '右臂下放小物体姿态'
TARGET = '左臂下放小物体姿态'


def generate(config, directory):
    """Reflect the arm pair about the robot centre plane and verify the resulting geometry."""
    source = arm_restore.load(config, directory, SOURCE, True)
    original = json.loads(arm_position.position_path(directory, SOURCE).read_text())
    arms = {}
    for device in config['arms']:
        side = device['id']
        other = 'right' if side == 'left' else 'left'
        values = source[other]
        angles = [a * sign for a, sign in zip(values[:6], (-1, 1, 1, -1, 1, -1), strict=True)]
        opening = values[6]
        if arm_restore.bounded(angles + [opening], device['gripper_max_mm'] * 1000) != angles + [opening]:
            raise ValueError(f'{side} 镜像目标超出行程')
        arms[side] = dict(device=device['device'], joint_angles_mdeg=angles, gripper_opening_um=opening)
        def geometry(which, joints):
            return posture(config['arm_pose'], which, ([a/1000 for a in joints], opening/1000))['geometry']
        src, dst = geometry(other, values[:6]), geometry(side, angles)
        for key in ('line', 'fingers'):
            reflected = np.array(src[key]) * [1, -1, 1]
            actual = dst[key] if key == 'line' else dst[key][::-1]
            if not np.allclose(reflected, actual, atol=.1, rtol=0):
                raise ValueError(f'{side} 镜像几何不匹配')
    entry = dict(version=1, robot_id=config['id'], model=config['model'], name=TARGET,
                 comment='由右臂下放小物体姿态镜像生成，非实测。左爪持小件入框，右臂归零。加载时保持夹爪，随后仅开左爪。',
                 captured_at=original['captured_at'], derived_from=SOURCE,
                 derived_at=datetime.now(timezone.utc).isoformat(), arms=arms)
    return arm_position.publish(directory, entry, lambda: False)


if __name__ == '__main__':
    cfg = load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic']
    folder = Path(__file__).resolve().parents[1] / 'var' / 'arm-positions' / cfg['id']
    print(generate(cfg, folder)['path'])
