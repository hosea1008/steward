"""Run the real console chat against caller-owned mock model and motion endpoints."""
import json
import os
from pathlib import Path
import sys
import shutil
import time
from types import SimpleNamespace

from steward.ego.real.console.chat import RealChat
from steward.ego.real.console.skills import SkillCatalog, SKILL_DIR
from steward.ego.real.token_usage import TokenUsage

home, endpoint, gateway = sys.argv[1:]
os.environ['DEEPSEEK_API_KEY'] = 'fixture'
os.environ['DEEPSEEK_BASE_URL'] = gateway
os.environ.pop('STEWARD_LOCAL_VLM_BASE_URL', None)
os.environ.pop('STEWARD_LOCAL_VLM_MODEL', None)
motion = SimpleNamespace(http=SimpleNamespace(url=endpoint), token='fixture-token', begin=lambda: None, stop=lambda: None)
motion.poses = None
motion.alarm_light = SimpleNamespace(automatic=lambda mode: None)
motion.drop_enabled = True
motion.monitor_tokens = TokenUsage()
chat = RealChat({'id': 'fixture-robot', 'name': 'Fixture robot'}, motion, Path(home), Path(home)/'absent.env')
source=Path(home)/'editable-skills'
shutil.copytree(SKILL_DIR,source)
chat.skills.close()
chat.skills=SkillCatalog(source)


def turn(text, *, record=False):
    if record:
        chat.recorder.start(text, chat.agents['robot'].session_id)
    chat.send('robot', text)
    deadline = time.monotonic()+60
    while chat.state()['agents']['robot']['busy']:
        if time.monotonic() >= deadline:
            raise TimeoutError('fixture conversation did not settle')
        time.sleep(.02)
    assert chat.recorder.done.wait(5)
    result = chat.state()
    errors = [m for m in result['messages'] if m['role'] == 'error']
    if errors:
        raise RuntimeError(str(errors))
    if record:
        data = json.loads(Path(chat.recorder.status['file']).read_text())
        result['inferences'] = data['main_inferences']
    return result


try:
    chat.set_context('模拟物料位置由操作员提供；只用于测试。', '')
    first = turn('在模拟设备依次调用已有导航与升降工具。此前模拟故障已检查，操作员确认已停稳，请先清除软件故障。最后录制双臂姿态，名称“准备”，注释“右臂靠近工作台”。随后查询已保存的双臂姿态并加载“准备”姿态，夹爪保持不动。加载完成后单独打开右夹爪。', record=True)
    original=chat.skills.detail('factory-wam-operation')['text']
    chat.save_skill('factory-wam-operation', original+'\n编辑后的模拟规程标记。\n', original)
    assert (source/'factory-wam-operation/SKILL.md').read_text().endswith('编辑后的模拟规程标记。\n')
    chat.set_context('', chat.context())
    chat.set_thinking_level('off')
    os.environ['STEWARD_LOCAL_VLM_BASE_URL'] = gateway
    second = turn('只读确认当前上下文已清空。', record=True)
    chat.set_context('新会话保留的任务资料', '')
    skill = chat.skills.detail('composite-skills')['text']
    chat.save_skill('composite-skills', skill + '''
## 模拟开爪
```steward-composite
name: fixture_open
steps:
  - control_gripper: {side: left, action: open}
```
''', skill)
    chat.set_thinking_level('max')
    chat.new_session()
    third = turn('新会话检查独立历史，在模拟设备测试新增的模拟开爪组合，再快速移动到坐标 (2, -1)，朝向 75 度，高度 250 mm。')
    chat.set_thinking_level('high')
    os.environ['STEWARD_LOCAL_VLM_MODEL'] = 'fixture-vision'
    turn('只读结束测试。')
    print(json.dumps({'first': first, 'second': second, 'third': third}, ensure_ascii=False))
finally:
    chat.close()
