"""Exercise the opt-in read slots with current app-role authorization."""
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from api.v1.pack_catalog_boundary import install_catalog_candidate
from api.v1.pack_transaction_boundary import install_transaction_candidate
from core.domain.pack_pricing import PricingMode
from repositories.pricing_repository import set_price
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _pair, _policy
from tests.s1_pricing_quote.test_pack_quote_boundary import _auth, _state

pytestmark = pytest.mark.asyncio
CLIENT = '/api/v1/client/products'
MERCHANT = '/api/v1/pricing/prices'


@pytest.fixture
def catalog(r1_client):
    app = r1_client._transport.app
    install_transaction_candidate(app)
    original = list(app.routes)
    middleware = list(app.user_middleware)
    install_catalog_candidate(app)
    changed = [r for r, old in zip(app.routes, original, strict=True) if r is not old]
    assert len(changed) == 3 and all(r.methods == {'GET'} for r in changed)
    assert {r.path for r in changed} == {CLIENT, CLIENT + '/{product_id}', MERCHANT}
    assert app.user_middleware == middleware
    return r1_client


async def _get(http, w, path, **params):
    response = await http.get(path, params=params, headers=_auth(w, path != MERCHANT))
    assert response.status_code == 200
    return response.json()['data']


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_projection_and_supply(catalog, world):
    w = world
    async with w['session']() as db, db.begin():
        case, bottle, group = await _pair(db, w)
        await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:c,6),(:b,0)'),
                         dict(c=case, b=bottle))
    before = await _state(w)
    page = await _get(catalog, w, CLIENT, search='boxes')
    detail = await _get(catalog, w, CLIENT + '/' + w['product'])
    assert page['items'][0]['units'] == detail['units']
    units = {u['sellable_unit_id']: u for u in detail['units']}
    price = '10.00' if w['currency'] == 'KES' else '10'
    assert units[w['sku']]['price'] == ('90.00' if price == '10.00' else '90')
    unit = units[str(bottle)]
    assert unit['can_order'] and unit['available_after_opening_case']
    assert unit['price'] == price and unit['price_source'] == 'DERIVED_BASE_CASE'
    view = await _get(catalog, w, MERCHANT, retailer_id=w['rid'], order_skus=str(bottle))
    assert view['items'][0]['price'] == price and view['items'][0]['available_after_opening_case']
    assert view['items'][0]['order_reference'] is True
    for item in [*units.values(), *view['items']]:
        assert item['currency'] == w['currency']
        assert not {'base_price', 'override_price', 'pricing_revision', 'basis', 'quantity_on_hand'} & item.keys()
    admin = await _get(catalog, w, MERCHANT, retailer_id=w['rid'])
    assert 'override_price' in admin['items'][0]
    denied = await catalog.get(MERCHANT, headers=_auth(w, False),
                               params=dict(retailer_id=str(uuid4()), order_skus=str(bottle)))
    assert denied.status_code == 403 and 'items' not in denied.json()
    assert before == await _state(w)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    after = await _get(catalog, w, CLIENT)
    units = {u['sellable_unit_id']: u for u in after['items'][0]['units']}
    assert units[str(case)]['can_order'] and units[str(bottle)]['price'] is None
    assert not units[str(bottle)]['can_order']
    assert units[str(bottle)]['unorderable_reason'] == 'BOTTLE_SALE_DISABLED'


@pytest.mark.parametrize('mode,case_price,explicit,reason', [
    (PricingMode.LEGACY, 120, None, 'BASE_PRICE_REQUIRED'),
    (PricingMode.EXPLICIT_ONLY, 120, None, 'BOTTLE_PRICE_REQUIRED'),
    (AUTO, None, None, 'BASE_PRICE_REQUIRED'),
    (AUTO, 100, None, 'BOTTLE_PRICE_NOT_EXACT'),
    (AUTO, 100, 11, None),
    (BAN, 120, 11, 'BOTTLE_SALE_DISABLED'),
])
async def test_price_without_available_stock(catalog, world, mode, case_price, explicit, reason):
    w = world
    async with w['session']() as db, db.begin():
        _, sid, _ = await _pair(db, w, case_price=case_price, bottle_price=explicit, mode=mode)
        if mode == PricingMode.LEGACY:
            await set_price(db, UUID(w['rid']), sid, Decimal(9))
    client = await _get(catalog, w, CLIENT)
    unit = next(u for u in client['items'][0]['units'] if u['sellable_unit_id'] == str(sid))
    merchant = await _get(catalog, w, MERCHANT, retailer_id=w['rid'], order_skus=str(sid))
    for ref in [unit, merchant['items'][0]]:
        assert ref['unorderable_reason'] == reason
        assert ref['price'] == (None if reason else '11.00')
        assert not ref['in_stock']
    assert not unit['can_order']


@pytest.mark.parametrize('count', [1, 10, 100])
async def test_batch_budget(catalog, world, count):
    w = world
    async with w['session']() as db, db.begin():
        ids = []
        for _ in range((count + 1) // 2):
            c, b, _ = await _pair(db, w)
            ids.extend([b, c])
        await db.execute(text('UPDATE skus SET is_active=false WHERE id=:s'), dict(s=UUID(w['sku'])))
        if count == 1:
            await db.execute(text('UPDATE skus SET is_active=false WHERE id=:s'), dict(s=c))
    for path in (CLIENT, MERCHANT):
        statements = []

        def observe(conn, cursor, sql, params, ctx, many):
            statements.append(sql)

        event.listen(Engine, 'before_cursor_execute', observe)
        try:
            params = {} if path == CLIENT else dict(order_skus=','.join(map(str, ids[:count])),
                                                   size=100, retailer_id=w['rid'])
            view = await _get(catalog, w, path, **params)
        finally:
            event.remove(Engine, 'before_cursor_execute', observe)
        items = view['items'][0]['units'] if path == CLIENT else view['items']
        assert len(items) == count
        price = sum('WITH registration AS (' in sql for sql in statements)
        print('CATALOG_SQL', path, count, price, len(statements))
        assert price == 1 and len(statements) < 40
