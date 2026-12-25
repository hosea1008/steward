"""Control the Cobot Magic website's VeOmni client. Only the website owns Piper and model settings."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import time

from steward.net import HttpError, call

NAME = 'VeOmni WAM · Cobot Magic'


def api(url, path, body=None, *, timeout=3):
    """Send one request. Never replay a configuration write or a possibly accepted start."""
    result = call('GET' if body is None else 'POST', url.rstrip('/') + path, body, timeout=timeout)
    if not isinstance(result, dict) or result.get('ok') is not True:
        raise ValueError(f'WAM 网页 {path} 未确认请求')
    return result


def ready(status):
    """The website checks the running model against its saved configuration."""
    server = status['server']
    if server.get('ready') is not True or server.get('restart_required') is not False:
        raise ValueError('请先在 Cobot Magic 网页启动与已保存配置匹配的 VeOmni 服务')


def client_state(status, pid):
    client = status['client']
    if type(client.get('running')) is not bool or not isinstance(client.get('pids'), list):
        raise ValueError('WAM 网页缺少客户端状态')
    if client['pids'] and client['pids'] != [pid]:
        raise ChangedClient('网页客户端 PID 已变化，未向其他客户端发送停止请求')
    return client


class ChangedClient(RuntimeError):
    """The website has a global stop endpoint, so it cannot target a replaced client."""


def execute(request):
    """Supervise one exclusive web run, including interrupted starts and loss of the console."""
    directory = Path(request['directory'])
    url = request['config']['wam']['api_url']
    prompt = request['arguments']['prompt']
    interrupted = None
    pid = None
    owned = False
    reason = None
    budget = request['arguments']['max_chunks']
    stop = dict(requested=False, command_stream_stopped=False, electronic_estop_requested=False,
                physical_stop_confirmed=False)
    report = dict(completed_chunks=0)

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = 'operator_stop' if signum == signal.SIGINT else 'cancelled'

    def intent():
        if (directory / 'operator-stop').exists():
            return 'operator_stop'
        if interrupted or os.getppid() != request['parent_pid']:
            return interrupted or 'cancelled'
        if request.get('monitored') and (directory / 'finish').exists():
            return 'web_finish'
        return None

    def before_start():
        if intent():
            raise InterruptedError('WAM 已取消，未启动网页客户端')

    def publish():
        if request.get('monitored'):
            with (directory / 'events.jsonl').open('a') as events:
                events.write(json.dumps(dict(completed_chunks=report['completed_chunks'])) + '\n')

    def stop_client():
        stop['requested'] = True
        api(url, '/client/stop', {})
        stop['write_acknowledged'] = True

    def poll():
        # A slow status request must not delay sending the operator's stop request.
        nonlocal reason
        with ThreadPoolExecutor(max_workers=1) as pool:
            while True:
                reason = intent()
                if reason:
                    stop_client()
                future = pool.submit(api, url, '/status')
                while not future.done() and not reason:
                    time.sleep(.025)
                    reason = intent()
                    if reason:
                        stop_client()
                status = future.result()
                client = client_state(status, pid)
                progress = client.get('progress') or {}
                count = progress.get('completed_chunks')
                if type(count) is int and count > report['completed_chunks']:
                    report['completed_chunks'] = count
                    publish()
                if not client['running'] and not client['pids']:
                    stop['command_stream_stopped'] = True
                    if (status.get('dagger') or {}).get('active') and not stop['requested']:
                        stop_client()
                    return client
                if reason:
                    return wait_exit()
                if client.get('phase') in ('failed', 'paused', 'pausing') or not status['server']['ready']:
                    raise RuntimeError('WAM 客户端异常、暂停或服务端离线')
                for _ in range(6):
                    if intent():
                        break
                    time.sleep(.025)

    def wait_exit():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            client = client_state(api(url, '/status', timeout=2), pid)
            if not client['running'] and not client['pids']:
                stop['command_stream_stopped'] = True
                return client
            time.sleep(.1)
        raise TimeoutError('WAM 网页客户端仍在运行')

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        before_start()
        status = api(url, '/status')
        ready(status)
        client = status['client']
        if (client.get('running') is not False or client.get('pids') != []
                or status.get('collection_running') or (status.get('dagger') or {}).get('active')):
            raise RuntimeError('网页已有推理或采集任务，未修改配置')
        before_start()
        config = api(url, '/config')['config']
        if not isinstance(config.get('prompt'), str) or not isinstance(config.get('client'), dict):
            raise ValueError('WAM 网页配置缺少 prompt 或 client')
        if 'max_chunks' not in config['client']:
            raise ValueError('网页配置缺少 client.max_chunks，未启动')
        before_start()
        updated = dict(config, prompt=prompt, client=dict(config['client'], max_chunks=budget))
        if api(url, '/config', updated)['config'] != updated:
            raise ValueError('网页保存后的推理配置与预期不同，未启动')
        before_start()
        owned = True
        try:
            pid = api(url, '/client/start', {})['pid']
        except HttpError as exc:
            if exc.status == 409:
                owned = False
            raise
        if type(pid) is not int or pid <= 0:
            raise ValueError('网页未返回有效客户端 PID')
        report['pid'] = pid
        client = poll()
        owned = False
        reason = intent() or reason
        progress = client.get('progress') or {}
        report.update(status=client['phase'], exit_code=client['exit_code'])
        count = progress.get('completed_chunks')
        if type(count) is int:
            report['completed_chunks'] = count
        natural = (client['phase'] == progress.get('status') == 'complete'
                   and client['exit_code'] == 0 and count == budget)
        finished = (reason == 'web_finish' and stop.get('write_acknowledged')
                    and client['phase'] == progress.get('status') == 'stopped'
                    and client['exit_code'] in (0, 130))
        if reason in ('operator_stop', 'cancelled'):
            raise InterruptedError('WAM 网页客户端已退出，本轮已中止')
        if not (natural or finished):
            raise RuntimeError(f'WAM 网页客户端未正常结束，状态 {client["phase"]}，退出码 {client["exit_code"]}')
        return dict(state='succeeded', execution_complete=True, task_success='unknown', report=report,
                    max_chunks=budget, finish_reason='budget' if natural else 'web_finish', stop=stop)
    except Exception as exc:
        if owned and not isinstance(exc, ChangedClient) and not stop['requested']:
            try:
                stop_client()
                if pid is not None:
                    wait_exit()
            except Exception as stop_error:
                stop['error'] = str(stop_error)
        error = str(exc)
        if owned and not stop['command_stream_stopped']:
            error += '。无法确认 WAM 已停止，请立即检查真机和 Cobot Magic 网页'
        return dict(state='failed', error=error, physical_result='unknown', execution_complete=False,
                    task_success='unknown', report=report, stop=stop, finish_reason=intent() or 'error')
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
