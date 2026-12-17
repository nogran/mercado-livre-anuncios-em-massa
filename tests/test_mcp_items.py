"""MCP tools for after publishing, against a fake Mercado Libre seller API."""
import copy
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from mcp import Client

from app.items import bind_items_transport
from app.mcp_server import server

pytestmark = pytest.mark.anyio
TOKEN = 'APP_USR-items-token-456'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


WARRANTY = [
    {'id': 'WARRANTY_TYPE', 'value_id': '2230280', 'value_name': 'Garantia do vendedor', 'value_struct': None},
    {'id': 'WARRANTY_TIME', 'value_id': None, 'value_name': '90 dias', 'value_struct': {'number': 90, 'unit': 'dias'}},
]


def item(item_id, family, free=False, attributes=(), product='UP1', status='active', pictures=('P1', 'P2', 'P3'),
         sale_terms=WARRANTY, logistic='xd_drop_off'):
    return {'id': item_id, 'family_name': family, 'status': status, 'user_product_id': product,
            'pictures': [{'id': p, 'url': f'http://img/{p}.jpg'} for p in pictures],
            'shipping': {'free_shipping': free, 'mode': 'me2', 'logistic_type': logistic},
            'sale_terms': list(sale_terms),
            'attributes': [{'id': k, 'value_name': v} for k, v in attributes]}


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self.content = json.dumps(body).encode()

    def json(self):
        return json.loads(self.content)


class FakeSeller:
    """Seller 99 with a few items; search pages of two results through scroll_id."""

    def __init__(self, items):
        self.items = {i['id']: copy.deepcopy(i) for i in items}
        self.calls = []
        self.status = {}
        self.ignore_pictures = set()
        self.ignore_terms = set()
        self.slow_promotions = set()
        self.passing_conflicts = set()

    def __call__(self, method, url, headers=None, json=None, timeout=None):
        assert headers['Authorization'] == f'Bearer {TOKEN}'
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        self.calls.append((method, parts.path, json))
        status = self.status.get(parts.path, 200)
        if parts.path in self.passing_conflicts:  # answers 409 once, then works
            self.passing_conflicts.discard(parts.path)
            self.status.pop(parts.path)
        if status != 200:
            return Response(status, {'message': 'not found'})
        if parts.path == '/users/me':
            return Response(200, {'id': 99})
        if parts.path == '/users/99/items/search':
            term = query.get('q', [''])[0].casefold()
            wanted = query.get('status', [None])[0]
            hits = sorted(i for i, it in self.items.items() if term in it['family_name'].casefold()
                          and (wanted is None or it['status'] == wanted))
            start = int(query.get('scroll_id', ['0'])[0] or 0)
            return Response(200, {'results': hits[start:start + 2], 'scroll_id': str(start + 2)})
        if parts.path.startswith('/seller-promotions/items/'):
            target = self.items[parts.path.split('/')[3]]
            promos = target.setdefault('promotions', [])
            if method == 'POST':
                promo = next(p for p in promos if p['id'] == json['promotion_id'])
                if target['id'] not in self.slow_promotions:
                    promo.update(status='started', price=json['deal_price'])
                return Response(201, {'price': json['deal_price'], 'original_price': target.get('price')})
            return Response(200, copy.deepcopy(promos))
        target = self.items[parts.path.split('/')[2]]
        if parts.path.startswith('/item/'):
            return Response(200, copy.deepcopy(target['performance']))
        if parts.path.endswith('/visits/time_window'):
            days = int(query['last'][0])
            today = datetime.now(timezone.utc).date()
            results = [{'date': f'{today - timedelta(days=n)}T00:00:00Z', 'total': target.get('daily', 0)}
                       for n in range(days)]
            return Response(200, {'total_visits': sum(r['total'] for r in results), 'results': results})
        if method == 'PUT':
            if 'shipping' in json:
                target['shipping'].update(json['shipping'])
            target['attributes'].extend(json.get('attributes', []))
            if 'sale_terms' in json and target['id'] not in self.ignore_terms:
                terms = []
                for term in json['sale_terms']:  # Mercado Libre answers number_unit terms with a struct
                    name = term.get('value_name')
                    if term.get('value_id') is None and not name:
                        continue
                    old = next((t for t in target['sale_terms'] if t['id'] == term['id']), {})
                    struct = None
                    if name and not term.get('value_id'):
                        number, unit = name.split()
                        struct = {'number': int(number), 'unit': unit}
                    terms.append({'id': term['id'], 'value_id': term.get('value_id'),
                                  'value_name': name or old.get('value_name'), 'value_struct': struct})
                target['sale_terms'] = terms
            if 'pictures' in json and target['id'] not in self.ignore_pictures:
                target['pictures'] = [{'id': p['id'], 'url': f"http://img/{p['id']}.jpg"} for p in json['pictures']]
        return Response(200, copy.deepcopy(target))


ITEMS = [
    item('MLB1', 'Camiseta Infantil Dino Xp Preta'),
    item('MLB2', 'Camiseta Infantil Dino Xp Preta', free=True),
    item('MLB3', 'Camiseta Infantil Gato Branca', attributes=[('COMPOSITION', 'Poliéster')], product='UP3'),
    item('MLB4', 'Camiseta Infantil Outra Loja'),
]


@pytest.fixture
def seller(monkeypatch, tmp_path):
    fake = FakeSeller(ITEMS)
    previous = bind_items_transport(fake)
    monkeypatch.setenv('ML_ACCESS_TOKEN', TOKEN)
    monkeypatch.setenv('MLAM_WORKDIR', str(tmp_path))
    yield fake
    bind_items_transport(previous)


async def call(name, arguments):
    async with Client(server) as client:
        return await client.call_tool(name, arguments)


def puts(fake):
    return [c for c in fake.calls if c[0] == 'PUT']


async def test_find_by_rows_file_ignores_case_and_counts(seller, tmp_path):
    rows = [{'A': 'Camiseta Infantil Dino XP Preta'}, {'A': 'Camiseta Infantil Dino XP Preta'},
            {'A': 'Camiseta Infantil Gato Branca'}, {'A': 'Camiseta Infantil Sumiu'}]
    (tmp_path / 'linhas.json').write_text(json.dumps({'rows': rows}), encoding='utf8')
    result = await call('find_listings', {'rows_path': 'linhas.json'})
    assert not result.is_error, result.content
    body = result.structured_content
    assert body['item_ids'] == ['MLB1', 'MLB2', 'MLB3']
    assert body['searched'] == ['Camiseta Infantil']
    assert body['scanned'] == 4  # two pages through scroll_id
    assert body['missing_titles'] == ['Camiseta Infantil Sumiu']
    assert body['expected_items'] == 4 and body['count_matches'] is False
    assert puts(seller) == []


async def test_find_by_titles_with_search_terms(seller):
    result = await call('find_listings', {'titles': ['camiseta infantil gato branca'], 'search_terms': ['Gato']})
    body = result.structured_content
    assert body['item_ids'] == ['MLB3'] and body['searched'] == ['Gato']
    assert body['expected_items'] is None and body['count_matches'] is None


async def test_free_shipping_previews_then_applies(seller):
    result = await call('set_free_shipping', {'item_ids': ['MLB1', 'mlb2', 'MLB1', 'MLB3']})
    body = result.structured_content
    assert body['applied'] is False
    assert body['would_change'] == ['MLB1', 'MLB3'] and body['already'] == ['MLB2']
    assert puts(seller) == []

    result = await call('set_free_shipping', {'item_ids': ['MLB1', 'MLB2', 'MLB3'], 'apply': True})
    body = result.structured_content
    assert body['changed'] == ['MLB1', 'MLB3'] and body['counts']['already'] == 1
    assert [c[1] for c in puts(seller)] == ['/items/MLB1', '/items/MLB3']
    assert puts(seller)[0][2] == {'shipping': {'free_shipping': True}}

    again = await call('set_free_shipping', {'item_ids': ['MLB1', 'MLB2', 'MLB3'], 'apply': True})
    assert again.structured_content['already'] == ['MLB1', 'MLB2', 'MLB3']


async def test_free_shipping_can_be_turned_off(seller):
    result = await call('set_free_shipping', {'item_ids': ['MLB1', 'MLB2'], 'enabled': False})
    assert result.structured_content['would_change'] == ['MLB2'] and puts(seller) == []

    result = await call('set_free_shipping', {'item_ids': ['MLB1', 'MLB2'], 'enabled': False, 'apply': True})
    assert result.structured_content['changed'] == ['MLB2'] and result.structured_content['already'] == ['MLB1']
    assert puts(seller)[0][2] == {'shipping': {'free_shipping': False}}
    assert seller.items['MLB2']['shipping']['free_shipping'] is False


async def test_attributes_fill_only_empty_values(seller):
    wanted = {'COMPOSITION': 'Algodão', 'SLEEVE_TYPE': 'Curta'}
    result = await call('fill_attributes', {'item_ids': ['MLB1', 'MLB3'], 'attributes': wanted})
    body = result.structured_content
    assert body['would_change'] == [{'id': 'MLB1', 'attributes': ['COMPOSITION', 'SLEEVE_TYPE']},
                                    {'id': 'MLB3', 'attributes': ['SLEEVE_TYPE']}]
    assert puts(seller) == []

    result = await call('fill_attributes', {'item_ids': ['MLB1', 'MLB3'], 'attributes': wanted, 'apply': True})
    assert result.structured_content['counts']['changed'] == 2
    sent = {c[1]: c[2] for c in puts(seller)}
    assert sent['/items/MLB3'] == {'attributes': [{'id': 'SLEEVE_TYPE', 'value_name': 'Curta'}]}
    composition = [a for a in seller.items['MLB3']['attributes'] if a['id'] == 'COMPOSITION']
    assert composition == [{'id': 'COMPOSITION', 'value_name': 'Poliéster'}]


async def test_video_links_one_per_family(seller):
    result = await call('video_upload_links', {'item_ids': ['MLB2', 'MLB1', 'MLB3']})
    links = result.structured_content['links']
    assert [(link['family_name'], link['item_id']) for link in links] == [
        ('Camiseta Infantil Dino Xp Preta', 'MLB1'), ('Camiseta Infantil Gato Branca', 'MLB3')]
    assert 'item_id=MLB3' in links[1]['url'] and 'user_product_id=UP3' in links[1]['url']


async def test_one_unreadable_item_does_not_stop_the_others(seller):
    seller.status['/items/MLB3'] = 404
    result = await call('set_free_shipping', {'item_ids': ['MLB1', 'MLB3'], 'apply': True})
    body = result.structured_content
    assert body['changed'] == ['MLB1']
    assert body['failed'][0]['id'] == 'MLB3' and 'HTTP 404' in body['failed'][0]['error']


async def test_missing_and_rejected_token(seller, monkeypatch):
    monkeypatch.delenv('ML_ACCESS_TOKEN')
    result = await call('set_free_shipping', {'item_ids': ['MLB1']})
    assert result.is_error and result.structured_content['code'] == 'ML_TOKEN_MISSING'

    monkeypatch.setenv('ML_ACCESS_TOKEN', TOKEN)
    seller.status['/users/me'] = 401
    result = await call('find_listings', {'titles': ['Camiseta Infantil Gato Branca']})
    assert result.is_error and result.structured_content['code'] == 'ML_TOKEN_INVALID'
    assert TOKEN not in result.content[0].text


TWO_DAYS = {'id': 'MANUFACTURING_TIME', 'value_id': None, 'value_name': '2 dias',
            'value_struct': {'number': 2, 'unit': 'dias'}}
ONE_DAY = dict(TWO_DAYS, value_name='1 dias', value_struct={'number': 1, 'unit': 'dias'})


@pytest.fixture
def factory(monkeypatch, tmp_path):
    fake = FakeSeller([
        item('MLB1', 'Camiseta Infantil Dino Xp Preta'),
        item('MLB2', 'Camiseta Infantil Dino Xp Preta', sale_terms=WARRANTY + [TWO_DAYS]),
        item('MLB3', 'Camiseta Infantil Gato Branca', sale_terms=WARRANTY + [ONE_DAY]),
        item('MLB4', 'Camiseta Infantil Gato Branca', logistic='fulfillment'),
    ])
    previous = bind_items_transport(fake)
    monkeypatch.setenv('ML_ACCESS_TOKEN', TOKEN)
    monkeypatch.setenv('MLAM_WORKDIR', str(tmp_path))
    yield fake
    bind_items_transport(previous)


def days_of(fake, item_id):
    terms = {t['id']: t for t in fake.items[item_id]['sale_terms']}
    return terms.get('MANUFACTURING_TIME', {}).get('value_name')


async def test_manufacturing_time_previews_then_applies_keeping_the_warranty(factory):
    ids = ['MLB1', 'MLB2', 'MLB3', 'MLB4']
    result = await call('set_manufacturing_time', {'item_ids': ids, 'days': 1})
    assert not result.is_error, result.content
    body = result.structured_content
    assert body['applied'] is False and body['already'] == ['MLB3']
    assert body['would_change'] == [{'id': 'MLB1', 'before': 0, 'after': 1},
                                    {'id': 'MLB2', 'before': 2, 'after': 1}]
    assert body['failed'][0]['id'] == 'MLB4' and 'Full' in body['failed'][0]['error']
    assert puts(factory) == []

    result = await call('set_manufacturing_time', {'item_ids': ids, 'days': 1, 'apply': True})
    body = result.structured_content
    assert body['counts'] == {'changed': 2, 'would_change': 0, 'already': 1, 'failed': 1}
    assert [days_of(factory, i) for i in ids] == ['1 dias', '1 dias', '1 dias', None]
    assert puts(factory)[0][2] == {'sale_terms': [
        {'id': 'WARRANTY_TYPE', 'value_id': '2230280'}, {'id': 'WARRANTY_TIME', 'value_name': '90 dias'},
        {'id': 'MANUFACTURING_TIME', 'value_name': '1 dias'}]}
    for item_id in ('MLB1', 'MLB2'):
        terms = {t['id']: t for t in factory.items[item_id]['sale_terms']}
        assert terms['WARRANTY_TYPE']['value_id'] == '2230280' and terms['WARRANTY_TIME']['value_name'] == '90 dias'

    again = await call('set_manufacturing_time', {'item_ids': ids[:3], 'days': 1, 'apply': True})
    assert again.structured_content['already'] == ['MLB1', 'MLB2', 'MLB3']


async def test_manufacturing_time_zero_removes_it(factory):
    result = await call('set_manufacturing_time', {'item_ids': ['MLB1', 'MLB2'], 'days': 0, 'apply': True})
    body = result.structured_content
    assert body['already'] == ['MLB1'] and body['changed'] == [{'id': 'MLB2', 'before': 2, 'after': 0}]
    assert days_of(factory, 'MLB2') is None
    assert puts(factory)[0][2]['sale_terms'][-1] == {'id': 'MANUFACTURING_TIME', 'value_name': None}


async def test_manufacturing_time_by_title_and_read_back_mismatch(factory):
    factory.ignore_terms.add('MLB1')
    result = await call('set_manufacturing_time', {'titles': ['camiseta infantil dino xp preta'], 'days': 1,
                                                   'apply': True})
    body = result.structured_content
    assert body['changed'] == [{'id': 'MLB2', 'before': 2, 'after': 1}]
    assert body['failed'][0]['id'] == 'MLB1' and 'reads back with 0 days' in body['failed'][0]['error']


@pytest.mark.parametrize('days', [-1, 31, 1.5])
async def test_manufacturing_time_refuses_bad_days(factory, days):
    result = await call('set_manufacturing_time', {'item_ids': ['MLB1'], 'days': days, 'apply': True})
    assert result.is_error, result.content
    assert puts(factory) == []


@pytest.mark.parametrize('name, arguments, code', [
    ('set_manufacturing_time', {'item_ids': ['MLB1'], 'days': 31}, 'DAYS_INVALID'),
    ('set_manufacturing_time', {'item_ids': ['MLB1'], 'titles': ['x'], 'days': 1}, 'ITEMS_AMBIGUOUS'),
    ('set_free_shipping', {'item_ids': [' ', '']}, 'ITEMS_MISSING'),
    ('fill_attributes', {'item_ids': ['MLB1'], 'attributes': {}}, 'ATTRIBUTES_MISSING'),
    ('find_listings', {}, 'TITLES_MISSING'),
    ('find_listings', {'titles': ['x'], 'rows_path': 'linhas.json'}, 'ROWS_AMBIGUOUS'),
])
async def test_refusals(seller, name, arguments, code):
    result = await call(name, arguments)
    assert result.is_error and result.structured_content['code'] == code, result.content
    assert puts(seller) == []


async def test_stats_per_item_and_family(seller):
    ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    for item_id, daily, sold, status in (('MLB1', 2, 1, 'active'), ('MLB2', 1, 0, 'paused'), ('MLB3', 5, 3, 'active')):
        seller.items[item_id].update(daily=daily, sold_quantity=sold, status=status, date_created=ten_days_ago)
    result = await call('listing_stats', {'item_ids': ['MLB1', 'MLB2', 'MLB3'], 'days': 14})
    assert not result.is_error, result.content
    body = result.structured_content
    first = body['items'][0]
    assert first == {'id': 'MLB1', 'family_name': 'Camiseta Infantil Dino Xp Preta', 'status': 'active',
                     'sold': 1, 'visits': 28, 'visits_7d': 14, 'age_days': 10}
    assert [(f['family_name'], f['items'], f['active'], f['visits'], f['sold']) for f in body['families']] == [
        ('Camiseta Infantil Gato Branca', 1, 1, 70, 3), ('Camiseta Infantil Dino Xp Preta', 2, 1, 42, 1)]
    assert puts(seller) == []


async def test_stats_refuses_a_bad_window(seller):
    result = await call('listing_stats', {'item_ids': ['MLB1'], 'days': 91})
    assert result.is_error and result.structured_content['code'] == 'DAYS_INVALID'


def picture_ids(fake, item_id):
    return [p['id'] for p in fake.items[item_id]['pictures']]


async def test_reorder_previews_before_and_after_then_applies(seller):
    seller.items['MLB1']['pictures'] = [{'id': 'TABELA'}, {'id': 'P1'}, {'id': 'P2'}]
    seller.items['MLB2']['pictures'] = [{'id': 'P1'}, {'id': 'P2'}]  # no size chart on this one
    seller.items['MLB3']['pictures'] = [{'id': 'P1'}, {'id': 'P2'}, {'id': 'TABELA'}]
    arguments = {'item_ids': ['MLB1', 'MLB2', 'MLB3'], 'rule': 'last', 'picture_id': 'TABELA'}
    result = await call('reorder_pictures', arguments)
    assert not result.is_error, result.content
    body = result.structured_content
    assert body['applied'] is False
    assert body['would_change'] == [{'id': 'MLB1', 'before': ['TABELA', 'P1', 'P2'],
                                     'after': ['P1', 'P2', 'TABELA']}]
    assert body['already'] == ['MLB3']
    assert body['failed'] == [{'id': 'MLB2', 'error': 'Picture TABELA is not on this item.'}]
    assert puts(seller) == []

    result = await call('reorder_pictures', {**arguments, 'apply': True})
    body = result.structured_content
    assert [c['id'] for c in body['changed']] == ['MLB1'] and body['counts']['failed'] == 1
    assert puts(seller) == [('PUT', '/items/MLB1', {'pictures': [{'id': 'P1'}, {'id': 'P2'}, {'id': 'TABELA'}]})]
    assert picture_ids(seller, 'MLB1') == ['P1', 'P2', 'TABELA']


async def test_reorder_by_titles_with_append_and_cover(seller):
    result = await call('reorder_pictures', {'titles': ['Camiseta Infantil Dino XP Preta'], 'append': 'TABELA',
                                             'rule': 'cover', 'position': 2, 'apply': True})
    body = result.structured_content
    assert [c['id'] for c in body['changed']] == ['MLB1', 'MLB2']
    assert picture_ids(seller, 'MLB1') == ['P2', 'P1', 'P3', 'TABELA']
    assert picture_ids(seller, 'MLB3') == ['P1', 'P2', 'P3']  # other family untouched


async def test_reorder_refuses_an_order_that_does_not_match(seller):
    result = await call('reorder_pictures', {'item_ids': ['MLB1', 'MLB3'], 'rule': 'order',
                                             'order': ['P3', 'P1', 'P9'], 'apply': True})
    body = result.structured_content
    assert body['counts']['changed'] == 0 and body['counts']['failed'] == 2
    assert 'missing from order: P2' in body['failed'][0]['error']
    assert 'not on the item: P9' in body['failed'][0]['error']
    assert puts(seller) == []

    result = await call('reorder_pictures', {'item_ids': ['MLB1'], 'rule': 'order', 'order': ['P3', 'P1', 'P2'],
                                             'apply': True})
    assert [c['after'] for c in result.structured_content['changed']] == [['P3', 'P1', 'P2']]


async def test_reorder_counts_only_items_that_read_back_right(seller):
    seller.ignore_pictures.add('MLB2')  # Mercado Libre answers 200 but keeps the old order
    result = await call('reorder_pictures', {'item_ids': ['MLB1', 'MLB2'], 'rule': 'cover', 'picture_id': 'P3',
                                             'apply': True})
    body = result.structured_content
    assert [c['id'] for c in body['changed']] == ['MLB1']
    assert body['failed'][0]['id'] == 'MLB2' and 'read back as P1, P2, P3' in body['failed'][0]['error']
    assert body['counts'] == {'changed': 1, 'would_change': 0, 'already': 0, 'failed': 1}
    assert [c[1] for c in puts(seller)] == ['/items/MLB1', '/items/MLB2']
    reads = [c for c in seller.calls if c[0] == 'GET' and c[1] == '/items/MLB2']
    assert len(reads) == 2  # before and after the PUT


async def test_reorder_skips_items_with_variations(seller):
    seller.items['MLB1']['variations'] = [{'id': 1, 'picture_ids': ['P1']}]
    result = await call('reorder_pictures', {'item_ids': ['MLB1'], 'rule': 'cover', 'position': 3, 'apply': True})
    assert 'variations' in result.structured_content['failed'][0]['error']
    assert puts(seller) == []


@pytest.mark.parametrize('arguments, code', [
    ({'item_ids': ['MLB1']}, 'RULE_MISSING'),
    ({'item_ids': ['MLB1'], 'rule': 'shuffle'}, 'RULE_INVALID'),
    ({'item_ids': ['MLB1'], 'rule': 'last'}, 'RULE_INVALID'),
    ({'item_ids': ['MLB1'], 'rule': 'cover'}, 'RULE_INVALID'),
    ({'item_ids': ['MLB1'], 'rule': 'cover', 'position': 1, 'picture_id': 'P1'}, 'RULE_INVALID'),
    ({'item_ids': ['MLB1'], 'rule': 'cover', 'position': 0}, 'RULE_INVALID'),
    ({'item_ids': ['MLB1'], 'rule': 'order', 'order': ['P1', 'P1', 'P2']}, 'RULE_INVALID'),
    ({'item_ids': ['MLB1'], 'titles': ['x'], 'rule': 'cover', 'position': 2}, 'ITEMS_AMBIGUOUS'),
    ({'rule': 'cover', 'position': 2}, 'TITLES_MISSING'),
])
async def test_reorder_refusals(seller, arguments, code):
    result = await call('reorder_pictures', {**arguments, 'apply': True})
    assert result.is_error and result.structured_content['code'] == code, result.content
    assert puts(seller) == []


def performance(score, *pending):
    """A performance answer with one COMPLETED rule and the ``pending`` rule keys."""
    rules = [{'key': 'UP_HAS_GTIN', 'status': 'COMPLETED', 'mode': 'OPPORTUNITY', 'wordings': {'title': 'ok'}}]
    rules += [{'key': key, 'status': 'PENDING', 'mode': 'OPPORTUNITY', 'wordings': {'title': f'Fix {key}'}}
              for key in pending]
    return {'score': score, 'level': 'good',
            'buckets': [{'key': 'USER_PRODUCT', 'variables': [{'key': 'V', 'title': 'Variable', 'rules': rules}]}]}


async def test_quality_of_all_active_items_grouped_by_rule(seller):
    seller.items['MLB1']['performance'] = performance(84, 'UP_HAS_SHORTS', 'UP_BEST_STOCK_AVAILABILITY_TIME')
    seller.items['MLB2']['performance'] = performance(90, 'UP_HAS_SHORTS')
    seller.items['MLB3']['performance'] = performance(70, 'UP_HAS_SHORTS', 'UP_PICTURES_QUANTITY_MIN')
    seller.items['MLB4']['status'] = 'paused'
    result = await call('listing_quality', {'ignore_rules': ['up_best_stock_availability_time']})
    assert not result.is_error, result.content
    body = result.structured_content
    assert body['total'] == 3 and body['levels'] == {'good': 3}
    assert body['score'] == {'min': 70, 'median': 84, 'max': 90}
    assert [(r['rule'], r['items']) for r in body['rules']] == [('UP_HAS_SHORTS', 3), ('UP_PICTURES_QUANTITY_MIN', 1)]
    assert body['rules'][0]['families'] == [{'family_name': 'Camiseta Infantil Dino Xp Preta', 'items': 2},
                                            {'family_name': 'Camiseta Infantil Gato Branca', 'items': 1}]
    assert body['rules'][1]['text'] == 'Fix UP_PICTURES_QUANTITY_MIN' and body['rules'][1]['item_ids'] == ['MLB3']
    assert body['ignored'] == {'UP_BEST_STOCK_AVAILABILITY_TIME': 1}
    first = next(i for i in body['items'] if i['id'] == 'MLB1')
    assert first['missing'] == ['UP_HAS_SHORTS'] and first['ignored'] == ['UP_BEST_STOCK_AVAILABILITY_TIME']
    assert puts(seller) == []


async def test_quality_of_given_items_keeps_going_past_a_failure(seller):
    seller.items['MLB1']['performance'] = performance(100)
    seller.status['/item/MLB3/performance'] = 404
    body = (await call('listing_quality', {'item_ids': ['MLB1', 'MLB3']})).structured_content
    assert body['rules'] == [] and [i['id'] for i in body['items']] == ['MLB1']
    assert body['failed'][0]['id'] == 'MLB3' and 'HTTP 404' in body['failed'][0]['error']


def candidate(promo_id='P-MLB1', kind='DEAL', status='candidate', **extra):
    return {'id': promo_id, 'type': kind, 'status': status, 'price': 0, **extra}


def posts(fake):
    return [c for c in fake.calls if c[0] == 'POST']


async def test_join_promotion_previews_then_applies(seller, monkeypatch):
    monkeypatch.setattr('app.items.READ_BACK_WAIT', 0)
    seller.items['MLB1'].update(price=64.1, promotions=[candidate(), candidate(None, 'PRICE_DISCOUNT')])
    seller.items['MLB2'].update(price=50, promotions=[candidate(status='started', price=47.5)])
    seller.items['MLB3'].update(price=60, original_price=70, promotions=[candidate()])
    arguments = {'item_ids': ['MLB1', 'MLB2', 'MLB3'], 'promotion_id': 'P-MLB1', 'discount_percent': 5}
    body = (await call('join_promotion', arguments)).structured_content
    assert body['applied'] is False and body['already'] == ['MLB2']
    assert [(c['id'], c['price'], c['deal_price']) for c in body['would_change']] == [
        ('MLB1', 64.1, 60.89), ('MLB3', 70, 66.5)]
    assert posts(seller) == [] and puts(seller) == []

    body = (await call('join_promotion', {**arguments, 'apply': True})).structured_content
    assert [(c['id'], c['read_back']) for c in body['changed']] == [('MLB1', 'confirmed'), ('MLB3', 'confirmed')]
    assert posts(seller)[0][2] == {'promotion_id': 'P-MLB1', 'promotion_type': 'DEAL', 'deal_price': 60.89}
    assert puts(seller) == []  # the item price is never touched

    again = (await call('join_promotion', {**arguments, 'apply': True})).structured_content
    assert again['counts']['already'] == 3 and len(posts(seller)) == 2


async def test_join_promotion_rounds_down_to_the_promotion_top_price(seller):
    # 63.70 at 5% is 60.515: rounding half up gives 60.52, a cent above the 60.51 the promotion allows
    seller.items['MLB1'].update(price=63.7, promotions=[candidate(max_discounted_price=60.51)])
    seller.items['MLB2'].update(price=60, promotions=[candidate(max_discounted_price=57)])
    # an exact cut (63.80 at 5% is 60.61) can also sit a cent above the top price (60.60)
    seller.items['MLB3'].update(price=63.8, promotions=[candidate(max_discounted_price=60.6)])
    seller.items['MLB4'].update(price=64.8, promotions=[candidate(max_discounted_price=58.32)])
    body = (await call('join_promotion', {'item_ids': ['MLB1', 'MLB2', 'MLB3', 'MLB4'], 'promotion_id': 'P-MLB1',
                                          'discount_percent': 5})).structured_content
    assert [(c['id'], c['deal_price']) for c in body['would_change']] == [
        ('MLB1', 60.51), ('MLB2', 57.0), ('MLB3', 60.6)]
    assert [f['id'] for f in body['failed']] == ['MLB4']  # more than a cent off is still refused


async def test_join_promotion_read_back_pending_and_refusals_per_item(seller, monkeypatch):
    monkeypatch.setattr('app.items.READ_BACK_WAIT', 0)
    seller.slow_promotions.add('MLB1')
    seller.items['MLB1'].update(price=100, promotions=[candidate()])
    seller.items['MLB2'].update(price=100, promotions=[])
    seller.items['MLB3'].update(price=100, promotions=[candidate(kind='SMART')])
    seller.items['MLB4'].update(price=100, promotions=[candidate(min_discounted_price=95)])
    seller.items['MLB5'] = {**copy.deepcopy(seller.items['MLB4']), 'id': 'MLB5', 'promotions': [
        candidate(None, 'PRICE_DISCOUNT', 'started', price=85), candidate()]}
    seller.status['/seller-promotions/items/MLB5'] = 409
    seller.passing_conflicts.add('/seller-promotions/items/MLB5')
    body = (await call('join_promotion', {'item_ids': ['MLB1', 'MLB2', 'MLB3', 'MLB4', 'MLB5'], 'promotion_id': 'P-MLB1',
                                          'discount_percent': 10, 'apply': True})).structured_content
    assert [(c['id'], c['read_back']) for c in body['changed']] == [('MLB1', 'pending')]
    errors = {f['id']: f['error'] for f in body['failed']}
    assert 'not a candidate' in errors['MLB2'] and 'SMART' in errors['MLB3'] and 'outside' in errors['MLB4']
    assert 'another promotion (PRICE_DISCOUNT at 85)' in errors['MLB5']
    assert len(posts(seller)) == 1


@pytest.mark.parametrize('arguments, code', [
    ({'item_ids': ['MLB1'], 'promotion_id': 'P-MLB1', 'discount_percent': 0}, 'DISCOUNT_INVALID'),
    ({'item_ids': ['MLB1'], 'promotion_id': 'P-MLB1', 'discount_percent': 81}, 'DISCOUNT_INVALID'),
    ({'item_ids': ['MLB1'], 'promotion_id': ' ', 'discount_percent': 5}, 'PROMOTION_MISSING'),
])
async def test_join_promotion_refusals(seller, arguments, code):
    result = await call('join_promotion', arguments)
    assert result.is_error and result.structured_content['code'] == code, result.content
    assert posts(seller) == []
