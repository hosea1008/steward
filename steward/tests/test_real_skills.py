"""Packaged skill discovery, idle disk edits, and consistent UI/model snapshots."""
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from steward.ego.real.console.chat import RealChat
from steward.ego.real.console.skills import SkillCatalog, SKILL_DIR
from steward.ego.real.console.server import make_server
from steward.ego.real.console.service import Console
from steward.net import call, HttpError


def write_skill(root, name='fixture-skill', description='测试描述', body='正文'):
    folder = root / name
    folder.mkdir(exist_ok=True)
    path = folder / 'SKILL.md'
    path.write_text(f'---\nname: {name}\ndescription: {description}\n---\n{body}\n')
    return path


def test_catalog_freezes_exact_instructions_and_cleans_up(tmp_path):
    path = write_skill(tmp_path)
    catalog = SkillCatalog(tmp_path)
    try:
        original = path.read_text()
        path.write_text('changed after connection')
        assert catalog.summaries() == [{'name': 'fixture-skill', 'description': '测试描述',
                                       'revision': catalog.detail('fixture-skill')['revision']}]
        assert catalog.detail('fixture-skill')['text'] == original
        directory = Path(catalog.directory)
        assert (directory/'fixture-skill/SKILL.md').read_text() == original
        assert Path(catalog.directory) == directory
        for name in ['../key.txt', 'unknown']:
            with pytest.raises(HttpError):
                catalog.detail(name)
    finally:
        catalog.close()
    assert not directory.exists()


@pytest.mark.parametrize('text', ['no frontmatter', '---\n[]\n---\nbody',
    '---\nname: mismatch\ndescription: valid\n---\nbody',
    '---\nname: fixture-skill\ndescription: valid\ndisable-model-invocation: true\n---\nbody',
    '---\nname: fixture-skill\ndescription: valid\n---\n'])
def test_malformed_or_non_model_skill_fails_at_connection(tmp_path, text):
    write_skill(tmp_path).write_text(text)
    with pytest.raises(ValueError):
        SkillCatalog(tmp_path)


def test_added_skill_automatically_reaches_snapshot_and_ui_catalog(tmp_path):
    write_skill(tmp_path, 'first-skill')
    write_skill(tmp_path, 'second-skill', body='第二个规程')
    catalog = SkillCatalog(tmp_path)
    try:
        assert [s['name'] for s in catalog.summaries()] == ['first-skill', 'second-skill']
        assert sorted(p.parent.name for p in Path(catalog.directory).glob('*/SKILL.md')) == ['first-skill', 'second-skill']
    finally:
        catalog.close()


def test_failed_snapshot_write_does_not_publish_partial_directory(tmp_path, monkeypatch):
    write_skill(tmp_path)
    catalog = SkillCatalog(tmp_path)
    attempted = []
    def fail_write(path, *args, **kwargs):
        attempted.append(path.parent.parent)
        raise OSError('fixture snapshot disk failure')
    monkeypatch.setattr(Path, 'write_text', fail_write)
    with pytest.raises(OSError):
        _ = catalog.directory
    assert catalog._snapshot is None
    assert attempted and not attempted[0].exists()


def test_console_overlay_loads_only_packaged_skills_without_code_tools(tmp_path):
    motion = SimpleNamespace(begin=lambda: None, stop=lambda: None, token='fixture', http=SimpleNamespace(url='http://127.0.0.1:1'))
    chat = RealChat({'id': 'fixture', 'name': 'Fixture'}, motion, tmp_path, tmp_path/'absent.env')
    try:
        patch = {row['id']: row for row in (json.loads(line[2:]) for line in chat.patch(motion).splitlines()) if 'id' in row}
        provider = patch['llm-pi-ai']['config']['providers']['deepseek']
        assert provider['streamIdleTimeoutMs'] == 30_000
        assert provider['retryPolicy'] == {'mode': 'normal', 'maxRetries': 2}
        assert patch['tool-skill']['disabled'] is False
        cfg = patch['skill-filesystem']['config']
        assert cfg['includeDefaultRoots'] is False and cfg['watch'] is False
        assert patch['ptc-runtime']['disabled'] is True
        assert patch['workflow-ptc']['disabled'] is True
        assert 'tool-bash' not in patch and 'tool-fs' not in patch
        assert [s['name'] for s in chat.skills.summaries()] == ['composite-skills', 'factory-wam-operation', 'manhattan-navigation']
        composite = (Path(cfg['bundledSkillDir'])/'composite-skills/SKILL.md').read_text()
        assert composite == chat.skills.detail('composite-skills')['text']
        placement = composite.split('## 将右爪持有的物体放入本体采集框\n', 1)[1].split('\n## ', 1)[0]
        for size in ('大', '小'):
            assert f'右臂下放{size}物体姿态' in placement
        assert '并行执行' in composite and '禁止重复下发' in composite
        for size in ('small', 'large'):
            name = f'place_{size}_in_bin'
            assert f'run_composite_skill(name="{name}")' in placement
            stages = chat.skills.composites[name]
            assert [[tool for tool, args in stage] for stage in stages] == [
                ['lift_move', 'load_arms_position'], ['control_gripper'], ['arms_zero']]
            assert stages[0][0][1]['height_mm'] == 150
            assert not stages[0][1][1]['follow_gripper']
            assert stages[1][0][1] == {'side': 'right', 'action': 'open'}
            assert not stages[2][0][1]['open_grippers']
        assert 'observe_robot' not in placement and 'list_arms_positions' not in placement
        assert (Path(cfg['bundledSkillDir'])/'manhattan-navigation/SKILL.md').read_text() == (SKILL_DIR/'manhattan-navigation/SKILL.md').read_text()
    finally:
        chat.close()


def test_skill_viewer_rejects_stale_generation_and_unknown_names():
    catalog = SkillCatalog()
    console = Console({})
    console.phase, console.generation = 'connected', 7
    console.agent = SimpleNamespace(chat=SimpleNamespace(skills=catalog))
    server = make_server(console, port=0, host='127.0.0.1').start()
    try:
        detail = call('GET', server.url+'/api/skill?generation=7&name=manhattan-navigation')
        assert detail['text'] == catalog.detail('manhattan-navigation')['text']
        for query, status in [('generation=6&name=manhattan-navigation', 409),
                              ('generation=7&name=unknown', 404), ('generation=7&name=../key.txt', 404)]:
            with pytest.raises(HttpError) as error:
                call('GET', server.url+'/api/skill?'+query)
            assert error.value.status == status
        console.phase = 'idle'
        with pytest.raises(HttpError) as error:
            call('GET', server.url+'/api/skill?generation=7&name=manhattan-navigation')
        assert error.value.status == 409
    finally:
        server.stop()
        catalog.close()


def test_saved_skill_updates_disk_snapshot_and_rejects_stale_edits(tmp_path):
    path = write_skill(tmp_path)
    catalog = SkillCatalog(tmp_path)
    original = path.read_text()
    old_directory = Path(catalog.directory)
    updated = original.replace('正文', '新规程')
    try:
        detail = catalog.save('fixture-skill', updated, original)
        assert detail['text'] == path.read_text() == updated
        assert not old_directory.exists()
        assert (Path(catalog.directory)/'fixture-skill/SKILL.md').read_text() == updated
        assert catalog.summaries()[0]['revision'] == detail['revision']
        with pytest.raises(HttpError) as error:
            catalog.save('fixture-skill', original, original)
        assert error.value.status == 409 and path.read_text() == updated
        path.write_text(updated + '外部修改\n')
        with pytest.raises(HttpError) as error:
            catalog.save('fixture-skill', original, updated)
        assert error.value.status == 409 and '外部修改' in path.read_text()
    finally: catalog.close()


@pytest.mark.parametrize('edit', ['invalid yaml', '---\nname: other\ndescription: x\n---\nbody',
    '---\nname: fixture-skill\ndescription: x\ndisable-model-invocation: true\n---\nbody', 'x'*64001])
def test_invalid_skill_save_leaves_disk_and_snapshot_unchanged(tmp_path, edit):
    path=write_skill(tmp_path); catalog=SkillCatalog(tmp_path); original=path.read_text()
    try:
        directory=catalog.directory
        with pytest.raises(HttpError): catalog.save('fixture-skill',edit,original)
        assert path.read_text()==original
        assert catalog.directory==directory
    finally: catalog.close()


def test_skill_save_failure_does_not_publish_new_text(tmp_path, monkeypatch):
    path=write_skill(tmp_path); catalog=SkillCatalog(tmp_path); original=path.read_text()
    def fail_replace(*args): raise OSError('disk failure')
    monkeypatch.setattr(Path,'replace',fail_replace)
    try:
        with pytest.raises(OSError): catalog.save('fixture-skill',original+'new\n',original)
        assert path.read_text()==catalog.detail('fixture-skill')['text']==original
        assert not list(path.parent.glob('.skill-*'))
        assert (Path(catalog.directory)/'fixture-skill/SKILL.md').read_text()==original
    finally: catalog.close()


def test_skill_editor_http_rejects_busy_stale_generation_and_paths(tmp_path):
    source=tmp_path/'skills';source.mkdir(); path=write_skill(source)
    motion=SimpleNamespace(begin=lambda:None,stop=lambda:None)
    chat=RealChat({'id':'fixture','name':'Fixture'},motion,tmp_path/'home',tmp_path/'absent.env')
    chat.skills.close(); chat.skills=SkillCatalog(source)
    console=Console({}); console.phase='connected';console.generation=7
    console.agent=SimpleNamespace(chat=chat)
    server=make_server(console,port=0,host='127.0.0.1').start()
    original=path.read_text()
    body=dict(name='fixture-skill',generation=7,previous=original,text=original+'新行\n')
    try:
        chat.agents['robot'].busy=True
        with pytest.raises(HttpError) as error: call('POST',server.url+'/api/skill',body)
        assert error.value.status==409 and path.read_text()==original
        chat.agents['robot'].busy=False
        for patch,status in [({'generation':6},409),({'name':'../key.txt'},404),({'generation':True},400)]:
            with pytest.raises(HttpError) as error: call('POST',server.url+'/api/skill',{**body,**patch})
            assert error.value.status==status
        result=call('POST',server.url+'/api/skill',body)
        assert result['text']==path.read_text()==body['text']
        assert chat.skill_updates=={'fixture-skill':result['revision']}
        assert call('GET',server.url+'/api/skill?generation=7&name=fixture-skill')['text']==body['text']
    finally:
        server.stop();chat.agents['robot'].busy=False;chat.close()


def auto_block(body):
    return f'\n```steward-composite\n{body}\n```\n'


@pytest.mark.parametrize('invalid', [
    'name: invalid\nsteps: []', 'name: invalid\nsteps: [[bad',
    'name: invalid\nsteps: [{arms_zero: {timeout_s: 30, timeout_s: 60}}]',
    'name: invalid\nsteps: [{arms_zero: {timeout_s: 30, speed_percent: 110}}]',
    'name: invalid\nsteps: [{control_gripper: {side: right, action: invalid}}]',
    'name: invalid\nsteps: [{lift_move: {action: home, timeout_s: 30}}]',
    'name: invalid\nsteps: [{lift_move: {action: height, height_mm: 149, timeout_s: 30}}]',
    'name: invalid\nsteps: [{load_arms_position: {name: pose, speed_percent: 101}}]',
    'name: invalid\nsteps: [{run_composite_skill: {name: other}}]',
    'name: invalid\nsteps: [{observe_robot: {cameras: left_wrist}}]',
    'name: invalid\nsteps: [{load_arms_position: {name: p, follow_gripper: true}}, {observe_robot: {cameras: left_wrist}}]',
    'name: invalid\nsteps: [{load_arms_position: {name: p}}, {observe_robot: {cameras: head}}]',
    'name: invalid\nsteps: [{load_arms_position: {name: p}}, {observe_robot: {cameras: left_wrist, lookback_s: 1}}]',
    'name: invalid\nsteps: [{load_arms_position: {name: p}}, {observe_robot: {cameras: left_wrist}}, {arms_zero: {timeout_s: 30}}]',
    'name: invalid\nsteps: [{navigate_to_pose: {}}]',
    'name: invalid\nsteps: [{parallel: [{arms_zero: {timeout_s: 30}}, {load_arms_position: {name: test}}]}]',
    'name: invalid\nsteps: [{parallel: [{load_arms_position: {name: a}}, {load_arms_position: {name: b}}]}]',
    'name: invalid\nsteps: [{parallel: [{lift_move: {action: height, height_mm: 150, timeout_s: 5}}]}]',
    'name: invalid\nsteps: &loop [*loop]', 'name: invalid\nsteps: !!python/object:bad {}',
    'name: ok\nsteps: [{arms_zero: {timeout_s: 15}}]',
])
def test_bad_composite_edit_keeps_disk_snapshot_and_executable_plan(tmp_path, invalid):
    original = auto_block('name: ok\nsteps: [{arms_zero: {timeout_s: 30}}]')
    path = write_skill(tmp_path, 'composite-skills', body=original)
    catalog = SkillCatalog(tmp_path)
    before = path.read_text()
    directory = catalog.directory
    try:
        with pytest.raises(HttpError) as exc:
            catalog.save('composite-skills', before + auto_block(invalid), before)
        assert exc.value.status == 400 and '行' in str(exc.value)
        assert path.read_text() == before and catalog.directory == directory
        assert catalog.composites['ok'][0][0][1]['timeout_s'] == 30
    finally:
        catalog.close()


def test_new_combo_from_http_uses_next_turn_snapshot_without_reconnecting(tmp_path):
    from steward.ego.real.console.chat import ConsoleAgent
    from steward.ego.real.console.config import load_configs, DEFAULT_CONFIG_DIR

    cfg = dict(load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic'])
    cfg.pop('arm_pose', None)
    cfg.pop('alarm_light', None)
    cfg['third_camera'].pop('drop_detection', None)
    calls = []

    class Worker:
        def __init__(self, config, cancelled):
            pass

        def execute(self, tool, args, *, operator_stop, target=None):
            calls.append((tool, args, target))
            if tool == 'control_gripper':
                return dict(state='succeeded', action=args['action'], commanded_sides=['left', 'right'])
            return dict(state='succeeded', arrival_confirmed=True)

        def close(self):
            pass

    source = tmp_path / 'skills'
    source.mkdir()
    path = write_skill(source, 'composite-skills')
    agent = ConsoleAgent(cfg, lambda *a: None, tmp_path/'home', tmp_path/'absent.env')
    agent.chat.skills.close()
    agent.chat.skills = SkillCatalog(source)
    m = agent.motion
    m.arm_factory = Worker
    m.positions_dir = tmp_path / 'poses'
    console = Console({})
    console.phase, console.generation, console.agent = 'connected', 7, agent
    server = make_server(console, port=0, host='127.0.0.1').start()

    def edit(text):
        return call('POST', server.url+'/api/skill', dict(
            name='composite-skills', generation=7, previous=path.read_text(), text=text))

    def execute():
        m.prepare_turn()
        agent.chat.agents['robot'].before_turn()
        try:
            return call('POST', m.http.url+'/execute', dict(
                token=m.token, tool='run_composite_skill', arguments={'name': 'new_sequence'}))
        finally:
            m.stop()

    try:
        with pytest.raises(HttpError):
            execute()
        body = path.read_text()
        new = body + auto_block('''name: new_sequence
steps:
  - control_gripper: {side: both, action: close}
  - arms_zero: {timeout_s: 10, speed_percent: 15, open_grippers: false}''')
        with pytest.raises(HttpError):
            edit(new.rstrip()[:-3])
        assert path.read_text() == body
        edit(new.replace('  - arms_zero:', '  - load_arms_position: {name: missing}\n  - arms_zero:'))
        with pytest.raises(HttpError):
            execute()
        assert not calls
        edit(new)
        assert execute()['state'] == 'succeeded'
        assert [row[0] for row in calls] == ['control_gripper', 'arms_zero']
        assert calls[1][1]['speed_percent'] == 15
        assert SkillCatalog(source).composites == agent.chat.skills.composites
        edit(body)
        with pytest.raises(HttpError):
            execute()
        assert len(calls) == 2
    finally:
        server.stop()
        agent.close()
