"""Fresh authenticated ASGI instances. Only the two POST handlers differ."""
import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from api.v1 import pack_reorder_boundary as boundary
from api.v1.client import orders
from services import pack_quote_signature as wire
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_draft_boundary import (
    _edge, _hash, _headers, _log, _new, _offer, _pack, _read, _success, call_id, cold,
)
from tests.s1_pricing_quote.test_pack_price_resolver import BAN, _base, _policy
from tests.s1_pricing_quote.test_pack_quote_adapter import _check
from tests.s1_pricing_quote.test_pack_replace_boundary import _original, _window

pytestmark = pytest.mark.asyncio
PATH = '/api/v1/client/orders'


async def _http(cold, w, data, *, preview=None, key=None, lost=False):
    path = PATH if preview is None else f'{PATH}/{preview}/reorder/quote'
    headers = {**_headers(w, True), 'Content-Type': 'application/json'}
    if key:
        headers['X-Idempotency-Key'] = key
    raw = data if isinstance(data, str) else json.dumps(data)
    async with cold() as h:
        app = h._transport.app
        for pattern, old, new in (
            (PATH, orders.create_order, boundary.submit_client_order),
            (PATH + '/{source_order_id}/reorder/quote', orders.preview_reorder_quote, boundary.preview_reorder_quote),
        ):
            route, = [r for r in app.routes if r.path == pattern and 'POST' in r.methods]
            assert route.endpoint is old
            app.routes.remove(route)
            app.add_api_route(pattern, new, methods=['POST'])
        marker = call_id.set(uuid4().hex[:12])
        try:
            r = await h.post(path, content=raw, headers=headers)
            assert 'X-Idempotency-Replayed' not in r.headers
            if r.status_code >= 400:
                assert not any(x.get('status_code') == 201 for x in h.store._cache.values())
            _log('http', path=path, tenant=w['wid'], store=id(h.store), key_digest=_hash(key) if key else None,
                 body_digest=_hash(raw), lost=lost, status=r.status_code,
                 code=r.json().get('code') if 400 <= r.status_code < 500 else None)
            if lost:
                assert r.status_code == 201
                return None
            return r
        finally:
            call_id.reset(marker)


async def _view(cold, w, source, choices=None, *, ready=True, version='P2'):
    before = await _window(w)
    r = await _http(cold, w, {} if choices is None else dict(selections=choices), preview=source)
    assert r.status_code == 200, r.status_code
    assert await _window(w) == before
    data = r.json()['data']
    assert data['ready'] is ready and data['source_order_id'] == source
    assert data['order_basis'] == 'HISTORICAL_ITEM_ID'
    assert not any(x in r.text for x in ('"basis"', 'policy_revision', 'quote_seen', 'creation_key'))
    q = data['quote']
    if ready:
        _check(q, version, 'reorder')
        assert q['source_order_id'] == source and q['total'] == data['current_total']
        assert q['selections'] == [_selection(row) for row in data['rows']]
    else:
        assert q is data['current_total'] is data['delta'] is None
    _log('preview', **{k: v for k, v in data.items() if k != 'quote'}, version=version if q else None)
    return data


def _selection(row):
    return {k: v for k, v in row['selection'].items() if v is not None}


def _body(view):
    return dict(source_order_id=view['source_order_id'], selections=[_selection(r) for r in view['rows']],
                notes='same terms', quote_token=view['quote']['quote_token'])


async def _denied(cold, w, body, code, *, key=None, preview=None, status=409):
    before = await _window(w)
    r = await _http(cold, w, body, key=key or (None if preview else uuid4().hex), preview=preview)
    assert await _window(w) == before
    assert (r.status_code, r.json().get('code')) == (status, code), (r.status_code, r.json().get('code'))
    assert not r.json().get('data') and 'quote_token' not in r.text


async def _committed(w, before, key, view):
    after, orders_by_id = await _window(w)
    oid, = set(orders_by_id) - set(before[1])
    q = view['quote']
    _new(before[0], after, oid, len(q['lines']))
    async with w['session']() as db:
        row = (await db.execute(text("""SELECT * FROM orders WHERE id=:id"""), dict(id=UUID(oid)))).one()
        assert row.status == 'draft' and row.replaces_order_id is None and row.notes == 'same terms'
        assert row.creation_operation == 'client-reorder' and row.creation_key_digest == _hash(key)
        assert (str(row.created_by), str(row.wholesaler_id), str(row.retailer_id)) == (
            w['customer'], w['wid'], w['rid'])
        resolved = row.quote_resolved
        assert row.quote_seen == wire.read_for_lookup(q['quote_token'])
        assert row.currency_snapshot == resolved['currency'] == q['currency']
        assert row.total_amount == Decimal(resolved['total']) == Decimal(q['total'])
        audit = resolved['reorder']
        assert audit['source_order_id'] == view['source_order_id'] and audit['selections'] == _body(view)['selections']
        assert [i['source_item_id'] for i in audit['source_lines']] == [i['source_item_id'] for i in view['rows']]
        for shown, saved in zip(q['lines'], resolved['lines'], strict=True):
            assert shown == {k: saved[k] for k in shown}
        lines = (await db.execute(text("""SELECT sellable_unit_id,quantity,unit_snapshot,unit_price,subtotal
            FROM order_items WHERE order_id=:id"""), dict(id=row.id))).all()
        assert len(lines) == len(q['lines'])
        assert set(map(tuple, lines)) == {(UUID(i['sku_id']), i['quantity'], i['unit'],
                                          Decimal(i['unit_price']), Decimal(i['subtotal'])) for i in q['lines']}
        _log('reorder', oid=oid, audit=audit, facts=orders_by_id[oid], lines=q['lines'])
    return oid


async def _buy(cold, w, view, key, *, lost=False):
    before = await _window(w)
    r = await _http(cold, w, _body(view), key=key, lost=lost)
    oid = await _committed(w, before, key, view)
    if not lost:
        assert _success(r, True, view['quote']) == oid
        assert r.json()['data']['source_order_id'] == view['source_order_id']
    return oid


async def test_equal_sources_and_committed_retry(world, cold):
    w = world
    pairs, group = await _pack(w)
    a = await _original(cold, w, True, pairs)
    b = await _original(cold, w, True, pairs)
    assert a != b
    async with w['session']() as db, db.begin():
        await _base(db, w, pairs[0][0], 132, 0)
    va, vb = await _view(cold, w, a), await _view(cold, w, b)
    for v in (va, vb):
        assert (v['historical_total'], v['current_total'], v['delta']) == ('150.00', '162.00', '12.00')
        assert len(v['rows']) == 2 and {x['unit_price'] for x in v['quote']['lines']} == {'132.00', '10.00'}
    key = uuid4().hex
    oid = await _buy(cold, w, va, key, lost=True)
    before = await _window(w)
    crossed = dict(_body(vb), quote_token=va['quote']['quote_token'])
    result = await _http(cold, w, crossed, key=uuid4().hex)
    after = await _window(w)
    _log('cross_source', signed=a, requested=b, status=result.status_code,
         extra_orders=sorted(set(after[1]) - set(before[1])))
    assert result.status_code == 409 and after == before, 'REORDER_SOURCE_BINDING_REQUIRED'
    assert result.json()['code'] == 'PRICE_PREVIEW_STALE'
    choices = [dict(x) for x in _body(va)['selections']]
    choices[0]['action'] = 'remove'
    for other in (_body(vb), dict(_body(va), selections=choices), dict(_body(va), notes='changed')):
        await _denied(cold, w, other, 'ORDER_CREATE_IDEMPOTENCY_CONFLICT', key=key)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    persisted = await _window(w)
    retry = await _http(cold, w, _body(va), key=key)
    assert _success(retry, True, va['quote'], replay=True) == oid
    assert retry.json()['data']['source_order_id'] == a
    await _denied(cold, w, _body(va), 'BOTTLE_SALE_DISABLED')
    assert await _window(w) == persisted


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_shared_create_and_plain_reorder(world, cold):
    w, key = world, uuid4().hex
    ordinary, quote = await _offer(cold, w, True, [(w['sku'], 2)])
    before = await _window(w)
    source = _success(await _http(cold, w, ordinary, key=key), True, quote)
    assert source == await _read(w, True, key, quote)
    _new(before[0], (await _window(w))[0], source, 1)
    view = await _view(cold, w, source, version='S1')
    assert view['current_total'] == view['historical_total'] == ('180' if w['currency'] == 'UGX' else '180.00')
    await _denied(cold, w, dict(_body(view), quote_token=ordinary['quote_token']), 'QUOTE_CONTEXT_CHANGED')
    await _denied(cold, w, dict(ordinary, quote_token=view['quote']['quote_token']), 'QUOTE_CONTEXT_CHANGED')
    replacement, _ = await _offer(cold, w, True, [(w['sku'], 2)], target=source)
    await _denied(cold, w, dict(_body(view), quote_token=replacement['quote_token']), 'QUOTE_CONTEXT_CHANGED')
    await _buy(cold, w, view, uuid4().hex)


async def test_explicit_unit_and_shortage(world, cold):
    w = world
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    original = await _view(cold, w, a)
    case, bottle = sorted(original['rows'], key=lambda r: r['original']['quantity'])
    remove = dict(_selection(case), action='remove')
    replace = dict(_selection(bottle), action='replace', sellable_unit_id=w['sku'], quantity=101)
    view = await _view(cold, w, a, [remove, replace], version='S1')
    current, = [r for r in view['rows'] if r['status'] == 'READY']
    assert current['stock_warning'] == 'INSUFFICIENT_STOCK'
    assert current['current']['sku_id'] == w['sku'] and current['current']['quantity'] == 101
    assert current['original']['quantity'] == 3 and current['current']['unit_price'] == '90.00'
    assert current['current']['unit'] == view['quote']['lines'][0]['unit']
    assert view['current_total'] == '9090.00'
    await _buy(cold, w, view, uuid4().hex)
    empty = await _view(cold, w, a, [remove, dict(_selection(bottle), action='remove')], ready=False)
    assert all(x['status'] == 'REMOVED' for x in empty['rows'])
    await _denied(cold, w, dict(_body(original), selections=[_selection(x) for x in empty['rows']]),
                  'REORDER_EMPTY_SELECTION', status=422)
    for sid, reason in [(str(uuid4()), 'SELLABLE_UNIT_UNAVAILABLE'), (str(pairs[0][0]), 'QUOTE_DUPLICATE_LINE')]:
        v = await _view(cold, w, a, [_selection(case), dict(replace, sellable_unit_id=sid)], ready=False)
        assert any(row['reason'] == reason for row in v['rows'])


async def test_no_silent_selection_or_injected_intent(world, cold):
    w = world
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    b = await _original(cold, w, True, pairs)
    body = _body(await _view(cold, w, a))
    one, two = body['selections']
    other = _body(await _view(cold, w, b))['selections'][0]
    for choices in ([], [one], [one, one], [one, other]):
        await _denied(cold, w, dict(selections=choices), 'REORDER_SELECTION_INVALID', preview=a, status=422)
        await _denied(cold, w, dict(body, selections=choices),
                      'REORDER_SELECTION_INVALID' if choices else 'VALIDATION_ERROR', status=422)
    for bad in (dict(one, quantity=2), dict(one, action='replace', quantity=True, sellable_unit_id=w['sku']),
                dict(one, action='replace', quantity=1.5, sellable_unit_id=w['sku']), dict(one, action='replace')):
        await _denied(cold, w, dict(body, selections=[bad, two]), 'VALIDATION_ERROR', status=422)
    for extra in ({'items': []}, {'retailer_id': w['rid']}, {'unit_price': '10'}, {'tenant_id': w['wid']},
                  {'replaces_order_id': b}, {'negotiation': {}}, {'source_order_id': None}):
        await _denied(cold, w, dict(body, **extra), 'VALIDATION_ERROR', status=422)
    await _denied(cold, w, '{"source_order_id":null,' + json.dumps(body)[1:], 'VALIDATION_ERROR', status=422)


async def test_current_price_policy_and_expiry(world, cold, monkeypatch):
    w = world
    pairs, group = await _pack(w)
    a = await _original(cold, w, True, pairs)
    view = await _view(cold, w, a)
    with monkeypatch.context() as clock:
        clock.setattr(wire, 'time', SimpleNamespace(time=lambda: view['quote']['expires_at']))
        await _denied(cold, w, _body(view), 'QUOTE_EXPIRED')
    async with w['session']() as db, db.begin():
        await _base(db, w, pairs[0][0], 132, 0)
    await _denied(cold, w, _body(view), 'PRICE_PREVIEW_STALE')
    current = await _view(cold, w, a)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    await _denied(cold, w, _body(current), 'BOTTLE_SALE_DISABLED')
    blocked = await _view(cold, w, a, ready=False)
    case, bottle = sorted(blocked['rows'], key=lambda r: r['original']['quantity'])
    assert case['status'] == 'READY' and bottle['reason'] == 'BOTTLE_SALE_DISABLED'
    pure = await _view(cold, w, a, [_selection(case), dict(_selection(bottle), action='remove')])
    assert pure['current_total'] == '132.00'
    await _buy(cold, w, pure, uuid4().hex)


@pytest.mark.parametrize('action', ['revoke_read', 'unlink'])
async def test_current_reorder_authority(cold, world, action):
    w = world
    source = await _original(cold, w, True, [(w['sku'], 2)])
    view = await _view(cold, w, source, version='S1')
    key = uuid4().hex
    await _buy(cold, w, view, key)
    if action == 'revoke_read':
        async with w['session']() as db, db.begin():
            assert (await db.execute(text("""DELETE FROM role_permissions
                WHERE permission_id IN (SELECT id FROM permissions WHERE code='client:orders:read')"""))).rowcount
        await _offer(cold, w, True, [(w['sku'], 1)])
        reason = 'PERMISSION_DENIED'
    else:
        async with cold() as h:
            result = await h.post('/api/v1/retailers/' + w['rid'] + '/deactivate', headers=_headers(w, False))
            assert result.status_code == 200
        reason = 'BINDING_NOT_ACTIVE'
    await _denied(cold, w, {}, reason, preview=source, status=403)
    for request_key in (key, uuid4().hex):
        await _denied(cold, w, _body(view), reason, key=request_key, status=403)


async def test_reorder_per_supplier(cold, world, other_world):
    a, b = world, other_world
    async with b['session']() as db, db.begin():
        assert (await db.execute(text("""UPDATE public.wholesaler_retailer_bindings SET retailer_id=:shared
            WHERE wholesaler_id=:wid AND retailer_id=:old AND tenant_user_id=:uid AND status='active'"""),
            dict(shared=UUID(a['rid']), wid=UUID(b['wid']), old=UUID(b['rid']), uid=UUID(b['customer'])))).rowcount == 1
    b = dict(b, rid=a['rid'])
    ap, _ = await _pack(a)
    bp, _ = await _pack(b, special=True)
    first = await _original(cold, a, True, ap)
    second = await _original(cold, b, True, bp)
    va, vb = await _view(cold, a, first), await _view(cold, b, second)
    assert (va['current_total'], vb['current_total']) == ('150.00', '141.00')
    key = uuid4().hex
    ao = await _buy(cold, a, va, key)
    saved = await _window(a)
    await _denied(cold, b, {}, 'ORDER_NOT_FOUND', preview=first, status=404)
    await _denied(cold, b, _body(va), 'ORDER_NOT_FOUND', key=key, status=404)
    await _denied(cold, b, dict(_body(vb), quote_token=va['quote']['quote_token']), 'QUOTE_CONTEXT_CHANGED')
    assert await _buy(cold, b, vb, key) != ao
    assert await _window(a) == saved


async def test_same_key_reorder_wait(world, cold):
    w, key = world, uuid4().hex
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    view = await _view(cold, w, a)
    before = await _window(w)
    pending = []
    async with w['session']() as blocker, w['session']() as observer:
        pid = await blocker.scalar(text('SELECT pg_backend_pid() FROM orders WHERE id=:a FOR UPDATE'),
                                   dict(a=UUID(a)))
        try:
            pending.append(asyncio.create_task(_http(cold, w, _body(view), key=key)))
            first = await _edge(observer, pid, 'orders', pending[0])
            pending.append(asyncio.create_task(_http(cold, w, _body(view), key=key)))
            second = await _edge(observer, first, 'pg_advisory_xact_lock', pending[1])
            assert pid in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=first))
            _log('release', source=a, blocker=pid, first=first, second=second)
            await blocker.commit()
            created, replayed = await asyncio.gather(*pending)
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    oid = await _committed(w, before, key, view)
    assert _success(created, True, view['quote']) == _success(replayed, True, view['quote'], replay=True) == oid


async def test_failed_reorder_commit(world, cold):
    from database.session import async_engine

    w, key = world, uuid4().hex
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    view = await _view(cold, w, a)
    before = await _window(w)
    staged, errors = [], []

    def inject(session):
        if not call_id.get() or session.in_nested_transaction() or session.info.get('tenant_schema') != w['schema']:
            return
        row = session.execute(text("""SELECT pg_backend_pid() AS pid, id, status,
            quote_resolved->'reorder'->>'source_order_id' AS source,
            (SELECT count(*) FROM order_items WHERE order_id=o.id) AS n
            FROM orders o WHERE creation_operation='client-reorder' AND creation_key_digest=:d"""),
            dict(d=_hash(key))).one()
        assert (row.source, row.status, row.n) == (a, 'draft', 2)
        assert await_only(_window(w)) == before
        staged.append(str(row.id))
        _log('commit_fault', source_order=a, writer=row.pid, oid=row.id, items=row.n, externally_visible=False)
        session.execute(text('DECLARE reorder_failure CURSOR WITH HOLD FOR '
                             'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))

    def failed(context):
        errors.append(getattr(context.original_exception, 'sqlstate', None))
        _log('database_error', sqlstate=errors[-1])

    event.listen(Session, 'before_commit', inject)
    event.listen(async_engine.sync_engine, 'handle_error', failed)
    try:
        result = await _http(cold, w, _body(view), key=key)
    finally:
        event.remove(Session, 'before_commit', inject)
        event.remove(async_engine.sync_engine, 'handle_error', failed)
    assert len(staged) == 1 and errors == ['22012'] and result.status_code == 500
    assert await _window(w) == before
    oid = await _buy(cold, w, view, key)
    assert oid not in staged
    saved = await _window(w)
    r = await _http(cold, w, _body(view), key=key)
    assert _success(r, True, view['quote'], replay=True) == oid
    assert await _window(w) == saved


async def test_legacy_receipt_not_legacy_authority(world, cold):
    w, key = world, uuid4().hex
    plain = await _original(cold, w, True, [(w['sku'], 2)])
    pairs, _ = await _pack(w)
    packed = await _original(cold, w, True, pairs)
    for source in (plain, packed):
        before = await _window(w)
        async with cold() as h:
            r = await h.post(f'{PATH}/{source}/reorder/quote', headers=_headers(w, True), json={})
        assert r.status_code == 200
        view = r.json()['data']
        assert view['quote']['quote_token'].startswith('s1.')
        assert await _window(w) == before
        if source == packed:
            await _denied(cold, w, _body(view), 'PRICE_PREVIEW_STALE')
            continue
        async with cold() as h:
            original = await h.post(PATH, headers={**_headers(w, True), 'X-Idempotency-Key': key}, json=_body(view))
        oid = _success(original, True, view['quote'])
        assert oid == await _committed(w, before, key, view)
        saved = await _window(w)
        recovered = await _http(cold, w, _body(view), key=key)
        assert _success(recovered, True, view['quote'], replay=True) == oid
        assert await _window(w) == saved
