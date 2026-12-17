"""Send one endpoint command per selected Piper gripper, without commanding any joints."""
import logging
import threading

from steward.net import HttpError
from .arm_zero import check_status, gripper_limits


def resolve(args):
    """Require an explicit side and binary action before opening any devices."""
    if (not isinstance(args, dict) or args.keys() != {'side', 'action'}
            or args['side'] not in ('left', 'right', 'both') or args['action'] not in ('open', 'close')):
        raise HttpError(400, '夹爪控制需要 side（left、right、both）和 action（open、close）')
    return dict(args)


class _SendErrors(logging.Handler):
    """Piper V2 logs CAN write failures and returns None even when a send fails."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.thread = threading.get_ident()
        self.failed = False

    def emit(self, record):
        if record.thread == self.thread:
            self.failed = True


def _command(arm, side, target):
    logger = arm.logger
    if isinstance(logger, logging.LoggerAdapter):
        logger = logger.logger
    errors = _SendErrors()
    logger.addHandler(errors)
    try:
        arm.GripperCtrl(target, 1000, 0x01, 0)
        if errors.failed:
            raise OSError(f'{side} 夹爪指令发送失败，请检查 CAN 连接')
    finally:
        logger.removeHandler(errors)
        errors.close()


def control(config, args, resources, check, feedback):
    """Read limits before either opening command. Keep partial sends visible after interruption."""
    from piper_sdk import C_PiperInterface_V2

    devices = {a['id']: a['device'] for a in config}
    sides = ('left', 'right') if args['side'] == 'both' else (args['side'],)
    arms = []
    for side in sides:
        check()
        arm = C_PiperInterface_V2(devices[side])
        # Disconnect only. The joint worker's emergency stop would drop arm support.
        resources.append((arm, 'DisconnectPort'))
        arm.ConnectPort(piper_init=False)
        arms.append((side, arm))
    targets = gripper_limits(arms, check) if args['action'] == 'open' else {side: 0 for side in sides}
    check_status(arms, check, preflight=True)
    feedback.update(gripper_targets_um=targets, commanded_sides=[], arrival_checked=False)
    for side, arm in arms:
        check()
        _command(arm, side, targets[side])
        feedback['commanded_sides'].append(side)
    return {'state': 'succeeded', **args, **feedback, 'physical_result': 'unverified'}
