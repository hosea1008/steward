"""Supervise one local VeOmni Piper client without changing the website or the model server."""
import json
import os
from pathlib import Path
import signal
import subprocess
import time

NAME = 'VeOmni WAM · Piper 脚本'
# Leave time for the worker to report the outcome before ArmWorker's 8 s shutdown limit.
STOP_GRACE_S = 4


def _read_progress(stream, report, events):
    """Read complete status lines without blocking the stop path on a silent client."""
    for _ in range(128):
        pos = stream.tell()
        line = stream.readline()
        if not line.endswith(b'\n'):
            stream.seek(pos)
            return False
        if not line.startswith(b'CLIENT_STATUS '):
            continue
        status = json.loads(line[len(b'CLIENT_STATUS '):])
        count = status['completed_chunks']
        if type(count) is not int or count < report['completed_chunks']:
            raise ValueError('WAM 客户端 chunk 计数无效')
        if events and count > report['completed_chunks']:
            events.write(json.dumps(dict(completed_chunks=count)) + '\n')
            events.flush()
        report.update(status=status['status'], completed_chunks=count,
                      robot_commands_sent=status.get('robot_commands_sent'))
    return True


def _stop(client, stop):
    """Only signal the client we spawned. The deployed bash script execs Python in place."""
    if client.poll() is not None:
        return
    stop['requested'] = True
    client.terminate()
    try:
        client.wait(timeout=STOP_GRACE_S)
    except subprocess.TimeoutExpired:
        stop['forced'] = True
        client.kill()
        client.wait(timeout=2)


def execute(request):
    """Stop on agent finish, cancellation or parent exit. Only a verified finish can advance the task."""
    directory = Path(request['directory'])
    wam = request['config']['wam']
    script = wam['client_script']
    args = request['arguments']
    budget = args['max_chunks']
    command = ['bash', script, '--prompt', args['prompt'], '--max-chunks', str(budget)]
    if 'server' in wam:
        command.extend(['--port', str(wam['server']['port'])])
    report = dict(completed_chunks=0)
    stop = dict(requested=False, command_stream_stopped=False, electronic_estop_requested=False,
                physical_stop_confirmed=False)
    interrupted = None
    client = None

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = 'operator_stop' if signum == signal.SIGINT else 'cancelled'

    def intent():
        if (directory / 'operator-stop').exists():
            return 'operator_stop'
        if interrupted or os.getppid() != request['parent_pid']:
            return interrupted or 'cancelled'
        if request.get('monitored') and (directory / 'finish').exists():
            return 'script_finish'
        return None

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        log = directory / 'client.log'
        with log.open('wb') as output, log.open('rb') as stream, (directory / 'events.jsonl').open('a') as events:
            initial = intent()
            if initial == 'script_finish':
                return dict(state='failed', interrupted=True, not_started=True, execution_complete=False,
                            error='WAM 已收到结束请求，未启动客户端', stop=stop, report=report, task_success='unknown')
            if initial:
                raise InterruptedError('WAM 已取消，未启动客户端')
            client = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
            try:
                report['pid'] = client.pid
                while client.poll() is None:
                    if intent():
                        break
                    if not _read_progress(stream, report, events):
                        time.sleep(.025)
            finally:
                _stop(client, stop)
            while _read_progress(stream, report, events):
                pass
        reason = intent()
        code = client.returncode
        if reason in ('operator_stop', 'cancelled'):
            raise InterruptedError('WAM 客户端已退出，本轮已中止')
        natural = code == 0 and report.get('status') == 'complete' and report['completed_chunks'] == budget
        finished = (reason == 'script_finish' and stop['requested'] and code == 130
                    and report.get('status') == 'stopped')
        if not (natural or finished):
            raise RuntimeError(f'WAM 脚本未正常结束，退出码 {code}，请检查 client.log')
        result = dict(state='succeeded', execution_complete=True, finish_reason='budget' if natural else 'script_finish')
    except Exception as exc:
        result = dict(state='failed', error=str(exc), physical_result='unknown', execution_complete=False,
                      finish_reason=interrupted or ('operator_stop' if (directory / 'operator-stop').exists() else 'error'))
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if client is not None:
        report['exit_code'] = client.returncode
        stop['command_stream_stopped'] = client.returncode is not None
    return dict(result, report=report, stop=stop, max_chunks=budget, task_success='unknown')
