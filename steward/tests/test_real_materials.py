"""Warehouse queries and availability against an isolated HTTP service."""
from copy import deepcopy
import threading
import time

import pytest

from steward.ego.real.console.config import DEFAULT_CONFIG_DIR, load_configs, validate
from steward.ego.real.console.service import Console
from steward.ego.real.drivers import materials
from steward.ego.real.motion import Motion
from steward.net import HttpError, JsonServer, call


@pytest.fixture
def warehouse():
    config = deepcopy(load_configs(DEFAULT_CONFIG_DIR)['agilex-cobot-magic'])
    row = dict(material_code='001', name='样品', remark='大包', total_quantity=3, location_count=2)
    location = dict(location_code='A', map_name='test', material_code='001', quantity=2,
                    x=1.2, y=-1, yaw=90.5, height=350.0)
    data = {'materials': [row, dict(row, material_code='002', remark='小包', total_quantity=0, location_count=0)],
            'locations': [location, dict(location, location_code='B', quantity=1),
                          dict(location, location_code='C', material_code=None, quantity=0)]}
    server = JsonServer({('GET', '/materials'): lambda q, b: data['materials'],
                         ('GET', '/locations'): lambda q, b: data['locations']}).start()
    try:
        config.update(materials_url=server.url, health_interval_s=.2)
        yield validate(config), data
    finally:
        server.stop()


def test_lookup_in_disabled_turn_preserves_existing_fault_and_motion_result(warehouse):
    config, data = warehouse
    motion = Motion(config, lambda *args: None, enabled=False)
    try:
        motion.begin()
        motion._latch_fault({'error': 'prior'})
        motion.last_result = {'state': 'failed'}
        before = motion.state()
        assert 'query_materials' in before['tools']
        request = dict(token=motion.token, arguments=dict(queries=[' 001 ', '样品', '未知', '002']))
        url = motion.http.url + '/query-materials'
        result = call('POST', url, request)
        assert result['state'] == 'succeeded'
        first, same, missing, empty = result['results']
        assert [item['status'] for item in result['results']] == ['matched', 'ambiguous', 'not_found', 'matched']
        assert [item['remark'] for item in same['matches']] == ['大包', '小包']
        assert not missing['matches'] and empty['matches'][0]['total_quantity'] == 0
        material, = first['matches']
        assert material['material_code'] == '001' and material['inventory_consistent']
        assert material['locations'][0] == dict(location_code='A', map_name='test', quantity=2, x=1.2,
                                                  y=-1, heading_deg=90.5, height_mm=350)
        assert material['locations'][1]['quantity'] == 1
        data['materials'][0]['total_quantity'] = 1
        assert not call('POST', url, request)['results'][0]['matches'][0]['inventory_consistent']
        data['locations'] = {'error': 'unavailable'}
        failure = call('POST', url, request)
        assert failure['state'] == 'failed' and '/locations' in failure['error'] and 'results' not in failure
        assert motion.query_materials(request['arguments'], lambda: True)['state'] == 'failed'
        assert not motion.readers and motion.state() == before
    finally:
        motion.close()


@pytest.mark.parametrize('args', [None, {}, {'queries': []}, {'queries': '001'}, {'queries': [' ']},
                                  {'queries': [1]}, {'queries': ['a']*51}, {'queries': ['001'], 'url': 'other'}])
def test_invalid_queries_rejected_before_read(args):
    with pytest.raises(HttpError):
        materials.resolve(args)


def test_cancel_between_endpoints_and_reject_invalid_positions(warehouse):
    config, data = warehouse
    cancelled = iter([False, True])
    with pytest.raises(InterruptedError):
        materials.catalog(config, lambda: next(cancelled))
    for field, value in [('height', 123.1), ('yaw', None), ('x', False), ('quantity', -1)]:
        row = data['locations'][0]
        original = row[field]
        row[field] = value
        with pytest.raises(ValueError):
            materials.catalog(config, lambda: False)
        row[field] = original
    data['locations'].append(data['locations'][0])
    with pytest.raises(ValueError, match='重复'):
        materials.catalog(config, lambda: False)


def test_device_loses_and_regains_health_when_one_endpoint_fails(warehouse):
    config, data = warehouse
    console = Console({config['id']: config})
    console.devices = [dict(id='materials', status='unknown', detail='')]
    reader = threading.Thread(target=console._materials_health, args=(config,))
    console.readers.append(reader)
    reader.start()

    def wait_for(status):
        until = time.monotonic() + 3
        while console.devices[0]['status'] != status and time.monotonic() < until:
            time.sleep(.015)
        assert console.devices[0]['status'] == status

    try:
        wait_for('online')
        valid = data['locations']
        data['locations'] = {}
        wait_for('unavailable')
        data['locations'] = valid
        wait_for('online')
    finally:
        console.close()
    assert not reader.is_alive()


def test_location_queries_include_empty_bins_without_reading_materials(warehouse):
    config, data = warehouse
    data['materials'] = {'error': 'catalog unavailable'}
    data['locations'].append(dict(location_code='库位11', map_name='test', x=6.4, y=.65, yaw=92, height=150))
    motion = Motion(config, lambda *args: None, enabled=False)
    try:
        motion.begin()
        motion._latch_fault({'error': 'existing fault'})
        before = motion.state()
        assert 'query_locations' in before['tools']

        def query(**args):
            return call('POST', motion.http.url + '/query-locations', dict(token=motion.token, arguments=args))

        count = query(count_only=True)
        assert count['location_count'] == 4 and 'locations' not in count
        assert [row['location_code'] for row in query()['locations']] == ['A', 'B', 'C', '库位11']
        single = query(location_codes=['11', '库位11', 'missing'])
        assert single['location_count'] == 1 and single['not_found'] == ['missing']
        assert single['locations'] == [dict(location_code='库位11', map_name='test', x=6.4, y=.65,
                                             heading_deg=92, height_mm=150)]
        batch = query(location_codes=['C', 'A'])
        assert [row['location_code'] for row in batch['locations']] == ['C', 'A']
        data['locations'].append(dict(data['locations'][0], map_name='other'))
        assert query(location_codes=['A'])['ambiguous'] == ['A']
        data['locations'] = {'error': 'no service'}
        assert query()['state'] == 'failed'
        assert motion.query_locations({}, lambda: True)['state'] == 'failed'
        assert not motion.readers and motion.state() == before
    finally:
        motion.close()


@pytest.mark.parametrize('args', [None, {'queries': ['*']}, {'location_codes': []}, {'location_codes': [11]},
                                  {'location_codes': [' ']}, {'count_only': 1}, {'url': 'invalid'}])
def test_location_query_rejects_invalid_filters(args):
    with pytest.raises(HttpError):
        materials.resolve_locations(args)
