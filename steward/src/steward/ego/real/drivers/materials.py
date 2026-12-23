"""Read warehouse locations directly or join them with the catalog by material code."""
from collections import defaultdict
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import json
import math
import time
from urllib.parse import urlsplit

from steward.net import HttpError


def resolve(args):
    """Validate model input before opening either connection."""
    if not isinstance(args, dict) or args.keys() != {'queries'}:
        raise HttpError(400, '物料查询只接受 queries')
    return _terms(args['queries'], 'queries')


def resolve_locations(args):
    """An omitted location filter selects the complete list, including empty bins."""
    if not isinstance(args, dict) or args.keys() - {'location_codes', 'count_only'}:
        raise HttpError(400, '库位查询只接受 location_codes 和 count_only')
    if type(args.get('count_only', False)) is not bool:
        raise HttpError(400, 'count_only 必须为布尔值')
    codes = _terms(args['location_codes'], 'location_codes') if 'location_codes' in args else None
    return dict(location_codes=codes, count_only=args.get('count_only', False))


def _terms(queries, field):
    if (not isinstance(queries, list) or not 1 <= len(queries) <= 50
            or any(not isinstance(q, str) or not 1 <= len(q.strip()) <= 128 for q in queries)):
        raise HttpError(400, f'{field} 需要 1–50 个字符串，每项 1–128 个字符')
    return list(dict.fromkeys(q.strip() for q in queries))


def _read(config, path, cancelled):
    if cancelled():
        raise InterruptedError('物料查询已取消')
    url = urlsplit(config['materials_url'])
    client = HTTPSConnection if url.scheme == 'https' else HTTPConnection
    connection = client(url.hostname, url.port, timeout=config['request_timeout_s'])
    try:
        connection.request('GET', url.path.rstrip('/') + path, headers={'Accept': 'application/json'})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f'{path} 返回 HTTP {response.status}')
            raw = response.read(4_000_001)
            if len(raw) > 4_000_000:
                raise ValueError(f'{path} 响应过大')
            rows = json.loads(raw)
    except (OSError, HTTPException, json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError(f'{path} 读取失败，{exc}') from exc
    finally:
        connection.close()
    if cancelled():
        raise InterruptedError('物料查询已取消')
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f'{path} 应返回记录列表')
    return rows


def _text(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'物料系统字段 {key} 缺失或为空')
    return value.strip()


def _count(row, key):
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f'物料系统字段 {key} 应为非负整数')
    return value


def _number(row, key):
    value = row.get(key)
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError(f'库位字段 {key} 缺失或无效')
    return value


def _pose(row):
    key = _text(row, 'location_code')
    height = _number(row, 'height')
    heading = _number(row, 'yaw')
    if height != int(height) or not -180 <= heading <= 180:
        raise ValueError(f'库位 {key} 高度或朝向无效')
    return dict(location_code=key, map_name=_text(row, 'map_name'),
                x=_number(row, 'x'), y=_number(row, 'y'),
                heading_deg=heading, height_mm=int(height))


def _locations(config, cancelled):
    seen = set()
    for row in _read(config, '/locations', cancelled):
        key = _text(row, 'location_code')
        identity = (_text(row, 'map_name'), key)
        if identity in seen:
            raise ValueError(f'库位重复，{key}')
        seen.add(identity)
        yield key, row


def query_locations(config, options, cancelled):
    """Count or locate bins without fetching the catalog or requiring assigned stock."""
    by_code = defaultdict(list)
    for key, row in _locations(config, cancelled):
        by_code[key].append(row)
    selected = []
    missing = []
    ambiguous = []
    seen = set()
    for term in options['location_codes'] or by_code:
        key = term
        if term not in by_code and term.isdecimal():
            key = '库位' + term
        if key not in by_code:
            missing.append(term)
            continue
        if key in seen:
            continue
        seen.add(key)
        if len(by_code[key]) > 1:
            ambiguous.append(key)
        selected.extend(by_code[key])
    result = dict(state='succeeded', location_count=len(selected), not_found=missing,
                  ambiguous=ambiguous, received_at_unix_s=time.time())
    if not options['count_only']:
        result['locations'] = [_pose(row) for row in selected]
    return result


def catalog(config, cancelled):
    """Return fresh records with normalized pose units. Never infer stock from a missing endpoint."""
    materials = _read(config, '/materials', cancelled)
    grouped = defaultdict(list)
    for _, row in _locations(config, cancelled):
        quantity = _count(row, 'quantity')
        if 'material_code' in row and row['material_code'] is None and quantity == 0:
            continue
        code = _text(row, 'material_code')
        grouped[code].append(dict(_pose(row), quantity=quantity))
    records = {}
    for row in materials:
        code = _text(row, 'material_code')
        if code in records:
            raise ValueError(f'物料编码重复，{code}')
        remark = row.get('remark')
        if remark is not None and not isinstance(remark, str):
            raise ValueError('物料备注格式无效')
        total = _count(row, 'total_quantity')
        count = _count(row, 'location_count')
        bins = grouped.pop(code, [])
        consistent = len(bins) == count and sum(b['quantity'] for b in bins) == total
        records[code] = dict(material_code=code, name=_text(row, 'name'), remark=remark or '',
                             total_quantity=total, location_count=count, inventory_consistent=consistent,
                             locations=bins)
    if grouped:
        raise ValueError('库位引用了物料目录中不存在的编码')
    return records


def query(config, queries, cancelled):
    """Resolve exact codes first, preserving all candidates of an ambiguous name."""
    records = catalog(config, cancelled)
    names = defaultdict(list)
    for item in records.values():
        names[item['name']].append(item)
    results = []
    for term in queries:
        matches = [records[term]] if term in records else names[term]
        status = 'not_found' if not matches else 'matched' if len(matches) == 1 else 'ambiguous'
        results.append(dict(query=term, status=status, matches=matches))
    return dict(state='succeeded', results=results, received_at_unix_s=time.time())
