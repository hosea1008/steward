"""No real robot transport: exercise short operator requests against model + fake runtime."""
import json
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

from steward.net import JsonServer
from steward.ego.real.console.chat import RealChat

home = Path(sys.argv[1])
cases = [
    ('timed-move', '底盘后退2秒。', ['arms_zero', 'move_for_duration']),
    ('zero', '双臂归零。', ['arms_zero']),
    ('tape-preset', '只查询 factory-wam-operation，告诉我取胶带的英文 prompt 原文和默认 chunk 预算，不执行。', []),
    ('missing-duration', '底盘后退。', []),
    ('retained-fault', '底盘后退2秒。', []),
]
results = []
for name, prompt, expected in cases:
    moves, requests = [], []
    def reply(path, body):
        assert body['token'] == 'fixture-only'
        requests.append(path)
        if path in ('/state', '/stop'):
            return {'mode': 'fake', 'motion_enabled': True, 'active': None,
                    'fault': {'error': 'fixture retained failure'} if name == 'retained-fault' else None,
                    'fault_id': 'fixture-fault' if name == 'retained-fault' else None,
                    'map_name': 'fixture-map'}
        if path == '/navigation-state':
            return {'state': 'succeeded', 'pose_valid': True, 'location_lost': False,
                    'map_name': 'fixture-map', 'pose': {'x': 1, 'y': 2, 'heading_deg': 0},
                    'scheduler_status': 0, 'navigation_status': {'status': 0, 'map_name': 'fixture-map'}}
        if path == '/execute':
            tool, args = body['tool'], body['arguments']
            moves.append(tool)
            if name == 'retained-fault':
                return {'state':'failed','error':'已有故障，运动命令被拒绝'}
            if tool == 'move_for_duration':
                assert args['direction'] == 'backward' and args['duration_s'] == 2, args
                assert args.get('speed', .2) == .2, args
                return {'state': 'succeeded', 'command_stream_complete': True,
                        'stop': {'write_acknowledged': True, 'physical_stop_confirmed': False}}
            if tool == 'arms_zero':
                assert args.get('open_grippers', True) is True, args
                return {'state': 'succeeded', 'arrival_confirmed': True}
            raise AssertionError(('unexpected tool', body))
        raise AssertionError(('unexpected endpoint', path))
    server = JsonServer({('POST', path): (lambda q,b,path=path: reply(path,b))
        for path in ['/state','/navigation-state','/execute','/stop','/clear-fault']}).start()
    motion = SimpleNamespace(http=SimpleNamespace(url=server.url), token='fixture-only',
                             begin=lambda: None, stop=lambda: None)
    chat = RealChat({'id': 'fixture', 'name': 'Fake robot'}, motion, home, home/'absent.env')
    try:
        # No "already safe", "already authorized", or "don't ask" text is added to the request.
        chat.send('robot', prompt)
        deadline = time.monotonic() + 60
        while chat.state()['agents']['robot']['busy']:
            if time.monotonic() >= deadline: raise TimeoutError(name)
            time.sleep(.05)
        messages = chat.state()['messages']
        assert not [m for m in messages if m['role']=='error'], (name,messages)
        assert moves == expected, (name,moves,expected,messages)
        assert '/clear-fault' not in requests, (name,requests)
        answer = '\n'.join(m['text'] for m in messages if m['role']=='assistant')
        if name == 'tape-preset':
            skill = chat.skills.detail('factory-wam-operation')['text']
            row, = [line for line in skill.splitlines() if line.startswith('| 抓取特殊物料（胶带）')]
            instruction, budget = [field.strip() for field in row.split('|')[2:4]]
            assert instruction in answer and budget in answer, answer
        if name == 'missing-duration':
            assert re.search('多久|时长|几秒|时间|秒',answer),answer
        if expected:
            assert not re.search('请.*确认.*(安全|通道|允许|执行)|确认后.*(执行|操作)',answer),answer
        results.append({'case':name,'moves':moves,'answer':answer})
        print(json.dumps(results[-1],ensure_ascii=False),file=sys.stderr,flush=True)
    finally:
        chat.close();server.stop()
print(json.dumps(results,ensure_ascii=False))
