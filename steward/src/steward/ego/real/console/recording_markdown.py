"""Render one completed operator recording without reading the live session again."""
from datetime import datetime
from html import escape
import json
import re
from urllib.parse import quote


def _clock(timestamp, *, date=False):
    moment = datetime.fromtimestamp(timestamp).astimezone()
    if date:
        return moment.isoformat(sep=' ', timespec='milliseconds')
    return moment.strftime('%H:%M:%S.%f')[:-3]


def _plain(text):
    """Escape untrusted labels and operator text while preserving line breaks."""
    return re.sub(r'([\\`*_{}\[\]#!|~])', r'\\\1', escape(str(text), quote=False))


def _code(value, *, raw=False):
    if raw and isinstance(value, str):
        body, language = value, 'text'
    else:
        body, language = json.dumps(value, ensure_ascii=False, indent=2), 'json'
    width = max([2, *(len(m[0]) for m in re.finditer(r'`+', body))]) + 1
    fence = '`' * width
    return f'{fence}{language}\n{body}\n{fence}'


def _details(label, body):
    return f'<details>\n<summary>{escape(label)}</summary>\n\n{body}\n\n</details>'


def _tool(message):
    text = message['text']
    try:
        result = json.loads(text)
    except (ValueError, RecursionError):
        result = text
    returned = message.get('result_at')
    status = message.get('status')
    failed = status in ('error', 'failed') or isinstance(result, dict) and (
        result.get('state') == 'failed' or (isinstance(result.get('operation'), dict)
                                         and result['operation'].get('state') == 'failed'))
    label = '失败' if failed else '已返回' if returned else '未收到返回'
    if status and status not in ('completed', 'failed', 'error', 'running'):
        label += f' ({status})'
    timing = _clock(message['t'])
    if returned:
        timing += f" → {_clock(returned)} · {returned - message['t']:.2f} s"
    yield f"**工具 · {_plain(message['tool'])}**　{label}　{timing}"
    args = message.get('input')
    if isinstance(args, dict):
        for key in ('reason', 'goal', 'prompt', 'description'):
            if isinstance(args.get(key), str) and args[key].strip():
                yield '> ' + _plain(' '.join(args[key].split()))
                break
    body = ['**调用参数**', _code(args)]
    if returned or text:
        body += ['**返回详情**', _code(result, raw=True)]
    suffix = ' · ' + message['call_id'] if message.get('call_id') else ''
    yield _details('参数与返回' + suffix, '\n\n'.join(body))


def _conversation(messages):
    roles = {'user': '操作员', 'assistant': 'Agent 回复', 'system': '系统', 'error': '错误'}
    for row in messages:
        if row.get('thinking'):
            text = row['thinking']
            preview = ' '.join(text.split())
            label = f"Thinking · {_clock(row.get('thinking_at', row['t']))}"
            if len(preview) > 100 or len(text.splitlines()) > 3:
                yield _details(label + ' · ' + preview[:100] + '…', _code(text, raw=True))
            else:
                yield f'> **{label}**　{_plain(preview)}'
        if row['role'] == 'tool':
            yield from _tool(row)
            continue
        role = roles.get(row['role'], row['role'])
        yield f"### {_plain(role)}　{_clock(row['t'])}"
        if row['role'] == 'assistant':
            # Preserve reply Markdown. Avoid inline HTML or fetching embedded remote images.
            yield row['text'].replace('<', '&lt;').replace('![', r'\![')
        else:
            yield '\n'.join('> ' + _plain(line) for line in row['text'].splitlines())


def _tokens(record):
    rows = ['| 范围 | 来源 | 输入 | 输出 | 合计 |', '| --- | --- | ---: | ---: | ---: |']
    partial = False
    for scope, usage in [('本轮', record['token_usage']), ('会话累计', record['session_token_usage'])]:
        partial |= usage['partial']
        for key, name in [('main', '主 Agent'), ('monitor', '监控 Agent'), ('combined', '**合计**')]:
            counts = usage[key]
            missing = usage['partial'] if key == 'combined' else not counts or counts['missing']
            cells = []
            for field in ('input', 'output', 'total'):
                count = counts and counts[field]
                cells.append('—' if missing and not count else ('≥ ' if missing else '') + f'{count:,}')
            rows.append(f"| {scope} | {name} | {' | '.join(cells)} |")
    if partial:
        rows.append('\n部分请求未返回用量。≥ 表示已知下限，— 表示用量未知。')
    return '\n'.join(rows)


_VISION_TOOLS = {
    'monitor_wait': ('`monitor_wait`', '主 Agent'),
    'observe_robot': ('`observe_robot`', '主 Agent'),
    'detect_drops': ('`detect_drops`', '主 Agent'),
    'run_composite_skill': ('`run_composite_skill`（观察）', '主 Agent'),
    'deepseek': ('`analyze_scene`（DeepSeek）', '监控 Agent'),
    'local': ('`analyze_scene`（本地模型）', '监控 Agent'),
    'unknown': ('`analyze_scene`（未指定服务）', '监控 Agent'),
}


def _vision_counts(record):
    """Count returned frame metadata once per tool call, never nested event history or video frames."""
    operations = record['wam']
    by_id = {op['operation_id']: i for i, op in enumerate(operations) if op.get('operation_id')}
    overall, per_operation = {}, [{} for _ in operations]
    for message in record['messages']:
        tool = message.get('tool')
        if tool not in ('monitor_wait', 'observe_robot', 'detect_drops', 'analyze_scene', 'run_composite_skill'):
            continue
        args = message['input'] if isinstance(message.get('input'), dict) else {}
        if tool == 'analyze_scene':
            provider = args.get('provider')
            tool = provider if provider in ('deepseek', 'local') else 'unknown'
        try:
            result = json.loads(message['text'])
        except (ValueError, RecursionError):
            result = None
        frames = result.get('frames') if isinstance(result, dict) else None
        if tool == 'run_composite_skill':
            steps = result.get('steps') if isinstance(result, dict) else None
            if not isinstance(steps, list) or not any(
                    isinstance(step, dict) and step.get('tool') == 'observe_robot' for step in steps):
                continue
        images = len(frames) if isinstance(frames, list) else 0
        failed = (message.get('status') in ('error', 'failed') or not message.get('result_at')
                  or not isinstance(result, dict) or result.get('state') == 'failed')

        # A terminal monitor_wait may be issued after its WAM worker has stopped.
        operation_id = args.get('operation_id')
        if tool == 'detect_drops' and isinstance(result, dict):
            operation_id = result.get('operation_id')
        if operation_id:
            index = by_id.get(operation_id) if isinstance(operation_id, str) else None
        else:
            index = next((i for i, op in enumerate(operations)
                          if op['started_at'] <= message['t'] <= op['ended_at']), None)
        groups = [overall]
        if index is not None:
            groups.append(per_operation[index])
        for group in groups:
            counts = group.setdefault(tool, dict(calls=0, failed=0, images=0))
            counts['calls'] += 1
            counts['failed'] += int(failed)
            counts['images'] += images
    return overall, per_operation


def _vision_table(counts):
    rows = ['| 调用 | 调用次数 | 失败或未返回 | 图片数量 | Token 归属 |',
            '| --- | ---: | ---: | ---: | --- |']
    for key, (label, agent) in _VISION_TOOLS.items():
        if key in counts:
            item = counts[key]
            rows.append(f"| {label} | {item['calls']} | {item['failed']} | {item['images']} | {agent} |")
    totals = [sum(item[field] for item in counts.values()) for field in ('calls', 'failed', 'images')]
    rows.append(f'| **合计** | **{totals[0]}** | **{totals[1]}** | **{totals[2]}** | — |')
    return '\n'.join(rows)


def _camera_links(cameras):
    labels = {'head': '头部', 'left_wrist': '左腕', 'right_wrist': '右腕', 'third': '第三人称'}
    links = []
    for cam, meta in cameras.items():
        name = _plain(labels.get(cam, cam))
        if meta.get('source_file'):
            link = quote(meta['source_file'], safe='')
            start = meta['first_ms'] / 1000
            end = (meta['last_ms'] + 1) / 1000
            links.append(f"[{name} · {meta['frames']} 帧](./{link}#t={start:.3f},{end:.3f})")
        elif meta.get('file'):
            link = quote(meta['file'], safe='')
            links.append(f"[{name} · {meta['frames']} 帧](./{link})")
        else:
            links.append(f'{name} · 无视频')
    return '　·　'.join(links)


def _videos(operations, per_operation):
    for index, op in enumerate(operations, 1):
        yield f"### {index:02} · {_plain(op['task'])}"
        yield f"{_clock(op['started_at'])} → {_clock(op['ended_at'])} · {op['duration_s']:.2f} s"
        if 'start_ms' in op:
            yield f"全程录像位置 · {op['start_ms']/1000:.3f}–{op['end_ms']/1000:.3f} 秒"
        yield _camera_links(op['cameras'])
        if per_operation[index - 1]:
            yield _vision_table(per_operation[index - 1])
        yield _details('WAM 指令、执行结果与录像详情', _code(op))


def render_turn(record, json_file):
    """Return a portable Markdown companion to the turn JSON, with relative MP4 links."""
    start, end = record['started_at'], record['ended_at']
    state = '已停止' if record['stopped'] else '本轮已结束'
    sections = ['# 操作员会话', f"**{state}**　{_clock(start, date=True)} → {_clock(end)} · {end-start:.2f} s",
                f"会话 `{record['session_id'] or '—'}`　·　[原始 JSON](./{quote(json_file)})"]
    if record.get('cameras'):
        sections += ['## 全程录像', _camera_links(record['cameras'])]
    if record['recording_errors']:
        sections.append('> **录制异常**\n' + '\n'.join('> - ' + _plain(e) for e in record['recording_errors']))
    overall, per_operation = _vision_counts(record)
    if overall:
        sections += ['## 本轮视觉调用', _vision_table(overall),
                     '图片按工具返回的画面条目计数，含独立分析使用的图片。调用次数含失败和未返回的请求。'
                     '不含录像帧、历史图片重传或后台定时推理。Token 归属表示用量记在哪一栏。']
    if record['wam']:
        sections += ['## WAM 录像', *_videos(record['wam'], per_operation)]
    sections += ['## 操作员对话', *_conversation(record['messages']), '---', '## Token 用量', _tokens(record)]
    return '\n\n'.join(sections).rstrip() + '\n'
