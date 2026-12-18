"""Real request transactions, independent application caches and PostgreSQL readback."""
import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from api.app import configure_app
from api.middleware.idempotency import IdempotencyMiddleware, InMemoryIdempotencyStore
from api.v1 import pack_draft_boundary as draft, pack_quote_boundary as quote
from core.config import get_settings
from core.error_codes import register_exception_handlers
from repositories.pricing_repository import set_price
from schemas.client import ClientOrderView
from schemas.order import OrderResponse
from services import pack_quote_signature as wire
from services.staff_management_service import StaffManagementService
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_atomic_confirmation import _rows
from tests.s1_pricing_quote.test_pack_price_resolver import BAN, _base, _pair, _policy
from tests.s1_pricing_quote.test_pack_quote_adapter import _body, _check
from tests.test_inventory_manual_adjustment_http import login
from tests.test_staff_permissions import joined

pytestmark = pytest.mark.asyncio
call_id = ContextVar('draft_call', default=None)
PATH = ('/api/v1/orders', '/api/v1/client/orders')


def _log(kind, **values):
    print('HTTPD', json.dumps(dict(kind=kind, call=call_id.get(), **values), default=str))


def _hash(value):
    return sha256(value.encode()).hexdigest()


@pytest.fixture
def cold(monkeypatch):
    stores = []
    original = None

    @asynccontextmanager
    async def make():
        nonlocal original
        app = FastAPI()
        with monkeypatch.context() as env:
            env.setenv('MPANGO_ENV', 'staging')
            configure_app(app, get_settings())
        register_exception_handlers(app)
        routes = [(r.path, r.endpoint.__module__, r.endpoint.__name__,
                   [(type(d.call).__name__, getattr(d.call, 'permission', None))
                    for d in r.dependant.dependencies])
                  for r in app.routes if r.path in PATH and 'POST' in r.methods]
        assert len(routes) == 2 and 'RequireReorderCreatePermission' in str(routes)
        assert not any(r.endpoint.__module__ in (draft.__name__, quote.__name__) for r in app.routes)
        if original is None:
            original = routes
            _log('default', routes=routes)
        assert routes == original
        for path, preview, create in zip(PATH, (quote.preview_merchant, quote.preview_client),
                                         (draft.create_merchant, draft.create_client), strict=True):
            app.add_api_route(path + '/candidate-quote', preview, methods=['POST'])
            app.add_api_route(path + '/candidate-create', create, methods=['POST'])
        for path, replace in zip(PATH, (draft.replace_merchant, draft.replace_client), strict=True):
            app.add_api_route(path + '/{order_id}/candidate-replace', replace, methods=['POST'])
        app.middleware_stack = app.build_middleware_stack()
        layer = app.middleware_stack
        while not isinstance(layer, IdempotencyMiddleware):
            layer = layer.app
        store = layer._store
        assert isinstance(store, InMemoryIdempotencyStore) and not store._cache and store not in stores
        stores.append(store)
        ip = '.'.join(str(x) for x in uuid4().bytes[:3])
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                               base_url='http://testserver', headers={'X-Forwarded-For': '10.' + ip}) as http:
            http.store = store
            yield http
    return make


def _headers(w, client):
    return {'Authorization': 'Bearer ' + w['client_token' if client else 'token']}


async def _offer(cold, w, client, pairs, *, headers=None, suffix='candidate-quote', target=None):
    raw = _body(*pairs)
    if not client:
        raw['retailer_id'] = w['rid']
    request = dict(raw)
    if target:
        request['replaces_order_id'] = target
    async with cold() as h:
        marker = call_id.set(uuid4().hex[:12])
        try:
            r = await h.post(PATH[client] + '/' + suffix, json=request, headers=headers or _headers(w, client))
            assert r.status_code == 200, r.status_code
            v = r.json()['data']
            _log('quote', side=client, path=suffix, version=v['quote_token'][:2],
                 currency=v['currency'], total=v['total'], exp=v['expires_at'])
        finally:
            call_id.reset(marker)
    return dict(raw, notes='same terms', quote_token=v['quote_token']), v


async def _post(cold, w, client, body, key, *, headers=None, lost=False, target=None):
    auth = dict(headers or _headers(w, client))
    if key is not None:
        auth['X-Idempotency-Key'] = key
    raw = body if isinstance(body, str) else json.dumps(body)
    auth['Content-Type'] = 'application/json'
    marker = call_id.set(uuid4().hex[:12])
    try:
        async with cold() as h:
            suffix = '/candidate-create' if target is None else f'/{target}/candidate-replace'
            r = await h.post(PATH[client] + suffix, content=raw, headers=auth)
            assert 'X-Idempotency-Replayed' not in r.headers
            if r.status_code >= 400:
                assert not any(x.get('status_code') == 201 for x in h.store._cache.values())
            _log('request', tenant=w['wid'], client=client, store=id(h.store), target=target,
                 key_digest=_hash(key) if key else None, body_digest=_hash(raw), lost=lost,
                 status=r.status_code, code=r.json().get('code') if 400 <= r.status_code < 500 else None)
            if lost:
                assert r.status_code == 201
                return None
            return r
    finally:
        call_id.reset(marker)


def _success(r, client, expected, *, replay=False):
    assert r.status_code == 201, (r.status_code, r.json().get('code'))
    j = r.json()
    assert j['success'] and (j['message'] == 'Existing draft replayed') == replay
    assert not any(x in r.text for x in ('quote_seen', 'quote_resolved', 'creation_key', 'fingerprint',
                                          'quote_token', 'basis', 'policy_revision'))
    if client:
        assert not {'retailer_id', 'created_by', 'wholesaler_id'} & j['data'].keys()
        view = ClientOrderView.model_validate(j['data'])
        assert view.status == 'CREATED'
    else:
        view = OrderResponse.model_validate(j).data
        assert view.status.value == 'draft'
    assert view.total_amount == Decimal(expected['total']) and view.currency == expected['currency']
    assert view.notes == 'same terms'
    assert {(x.sellable_unit_id, x.quantity, x.unit_snapshot, x.unit_price, x.subtotal) for x in view.items} == {
        (x['sku_id'], x['quantity'], x['unit'], Decimal(x['unit_price']), Decimal(x['subtotal']))
        for x in expected['lines']}
    return view.id


async def _state(w):
    async with w['session']() as db:
        await db.bind.dispose()
        pid = await db.scalar(text('select pg_backend_pid()'))
        rows = await _rows(db)
        _log('state', tenant=w['wid'], pid=pid, rows=rows)
        return rows


async def _reject(cold, w, client, body, key, status, code, **kwargs):
    before = await _state(w)
    response = await _post(cold, w, client, body, key, **kwargs)
    assert response.status_code == status, response.status_code
    assert response.json()['code'] == code, response.json()['code']
    assert not response.json().get('data')
    assert not any(x in response.text for x in ('quote_seen', 'quote_resolved', 'quote_token',
                                                 'creation_key_digest', 'policy_revision', 'basis'))
    assert not key or key not in response.text
    assert await _state(w) == before


async def _read(w, client, key, view, *, actor=None):
    async with w['session']() as db:
        await db.bind.dispose()
        row = (await db.execute(text("""SELECT id,status,wholesaler_id,retailer_id,created_by,creation_operation,
            total_amount,currency_snapshot,quote_seen,quote_resolved,notes FROM orders
            WHERE creation_key_digest=:digest AND created_by=:actor"""),
            dict(digest=_hash(key), actor=UUID(actor or w['customer' if client else 'actor'])))).one()
        assert row.status == 'draft' and row.notes == 'same terms'
        assert str(row.wholesaler_id) == w['wid'] and str(row.retailer_id) == w['rid']
        assert row.creation_operation == ('client-create' if client else 'merchant-create')
        assert row.total_amount == Decimal(view['total']) and row.currency_snapshot == view['currency']
        assert row.quote_seen == wire.read_for_lookup(view['quote_token'])
        resolved = row.quote_resolved
        assert resolved['total'] == view['total'] and resolved['currency'] == view['currency']
        assert str(row.created_by) == resolved['actor']
        for line, sold in zip(view['lines'], resolved['lines'], strict=True):
            assert {k: sold[k] for k in line} == line
        items = (await db.execute(text("""SELECT sellable_unit_id,quantity,unit_snapshot,unit_price,subtotal
            FROM order_items WHERE order_id=:oid"""), dict(oid=row.id))).all()
        assert len(items) == len(view['lines'])
        assert set(map(tuple, items)) == {(UUID(i['sku_id']), i['quantity'], i['unit'],
                                          Decimal(i['unit_price']), Decimal(i['subtotal'])) for i in view['lines']}
        _log('persisted', tenant=w['wid'], retailer=w['rid'], creator=row.created_by, order=row.id,
             operation=row.creation_operation, status=row.status, currency=row.currency_snapshot,
             total=row.total_amount, key_digest=_hash(key), seen=_hash(json.dumps(row.quote_seen, sort_keys=True)),
             resolved=_hash(json.dumps(resolved, sort_keys=True)), lines=view['lines'])
        return str(row.id)


async def _pack(w, special=False):
    async with w['session']() as db, db.begin():
        c, b, group = await _pair(db, w, bottle_price=10)
        await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:c,2),(:b,0)'),
                         dict(c=c, b=b))
        if special:
            await set_price(db, UUID(w['rid']), c, Decimal(108))
            await set_price(db, UUID(w['rid']), b, Decimal(11))
    return [(c, 1), (b, 3)], group


def _new(before, after, oid, n):
    assert set(after['orders']) - set(before['orders']) == {oid}
    assert len(after['order_items']) == len(before['order_items']) + n
    for table, rows in before.items():
        if table in ('orders', 'order_items'):
            assert rows.items() <= after[table].items()
        else:
            assert rows == after[table]


async def test_cold_identity(cold, world):
    w, key = world, uuid4().hex
    body, view = await _offer(cold, w, False, [(w['sku'], 2)])
    before = await _state(w)
    first = await _post(cold, w, False, body, key)
    second = await _post(cold, w, False, body, key)
    assert first.status_code == second.status_code == 201
    after = await _state(w)
    assert len(after['orders']) == 1, 'COLD_REPLAY_MUST_HAVE_ONE_DRAFT'
    oid = _success(first, False, view)
    assert _success(second, False, view, replay=True) == oid == await _read(w, False, key, view)
    _new(before, after, oid, 1)


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_both_sides_http_to_committed_snapshot(world, cold):
    w = world
    pack, _ = await _pack(w)
    for client in (False, True):
        for pairs, expected, version in (([(w['sku'], 2)], 180, 'S1'), (pack, 150, 'P2')):
            key = uuid4().hex
            body, view = await _offer(cold, w, client, pairs)
            _check(view, version)
            assert view['total'] == str(expected) + ('.00' if w['currency'] == 'KES' else '')
            if version == 'S1':
                body['items'] = [dict(sku_code='BOX', quantity=2)]
            before = await _state(w)
            response = await _post(cold, w, client, body, key)
            oid = _success(response, client, view)
            assert oid == await _read(w, client, key, view)
            _new(before, await _state(w), oid, len(pairs))


@pytest.mark.parametrize('client', [True, False])
async def test_response_loss_policy_and_expiry(cold, world, client, monkeypatch):
    w, key = world, uuid4().hex
    pairs, group = await _pack(w)
    body, view = await _offer(cold, w, client, pairs)
    before = await _state(w)
    await _post(cold, w, client, body, key, lost=True)
    oid = await _read(w, client, key, view)
    _new(before, await _state(w), oid, 2)
    for changed in (dict(body, notes='different'), dict(body, **_body(pairs[0], (pairs[1][0], 2)))):
        await _reject(cold, w, client, changed, key, 409, 'ORDER_CREATE_IDEMPOTENCY_CONFLICT')
    async with w['session']() as db, db.begin():
        if client:
            await _policy(db, w, group, BAN, 1)
        else:
            await _base(db, w, pairs[0][0], 132, 0)
    saved = await _state(w)
    for expired in (False, True):
        if expired:
            monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: view['expires_at'] + 1))
        response = await _post(cold, w, client, body, key)
        assert _success(response, client, view, replay=True) == oid
        reason = 'BOTTLE_SALE_DISABLED' if client else 'PRICE_PREVIEW_STALE'
        await _reject(cold, w, client, body, uuid4().hex, 409, 'QUOTE_EXPIRED' if expired else reason)
        assert await _state(w) == saved


async def test_same_retailer_independent_suppliers(cold, world, other_world):
    a, b = world, other_world
    assert a['wid'] != b['wid'] and a['customer'] != b['customer']
    # Align the synthetic retailer before creating any prices or orders.
    async with b['session']() as db, db.begin():
        assert (await db.execute(text("""UPDATE public.wholesaler_retailer_bindings SET retailer_id=:shared
            WHERE wholesaler_id=:wid AND retailer_id=:original AND tenant_user_id=:uid AND status='active'"""),
            dict(shared=UUID(a['rid']), wid=UUID(b['wid']), original=UUID(b['rid']), uid=UUID(b['customer'])))).rowcount == 1
    b = dict(b, rid=a['rid'])
    ap, group = await _pack(a)
    bp, _ = await _pack(b, special=True)
    first, va = await _offer(cold, a, True, ap)
    second, vb = await _offer(cold, b, True, bp)
    assert (va['total'], vb['total']) == ('150.00', '141.00')
    key = uuid4().hex
    baseline_a, baseline_b = await _state(a), await _state(b)
    ao = _success(await _post(cold, a, True, first, key), True, va)
    assert ao == await _read(a, True, key, va)
    _new(baseline_a, await _state(a), ao, 2)
    async with a['session']() as db, db.begin():
        await _policy(db, a, group, BAN, 1)
    saved = await _state(a)
    await _reject(cold, a, True, first, uuid4().hex, 409, 'BOTTLE_SALE_DISABLED')
    await _reject(cold, b, True, dict(second, quote_token=first['quote_token']),
                  key, 409, 'QUOTE_CONTEXT_CHANGED')
    assert await _state(b) == baseline_b
    bo = _success(await _post(cold, b, True, second, key), True, vb)
    assert bo == await _read(b, True, key, vb) and ao != bo
    _new(baseline_b, await _state(b), bo, 2)
    assert await _state(a) == saved


async def test_current_permissions_on_cold_replay(world, cold):
    w = world

    @asynccontextmanager
    async def session():
        async with w['session']() as db, db.begin():
            yield db

    party = SimpleNamespace(session=session, wid=UUID(w['wid']), actor=UUID(w['actor']),
                            schema=w['schema'], password=w['owner_password'])
    _, email, pw = await joined(party, job='sales')
    async with cold() as h:
        sales = await login(h, party, email=email, password=pw)
    for client in (False, True):
        headers = None if client else sales
        key = uuid4().hex
        body, view = await _offer(cold, w, client, [(w['sku'], 2)], headers=headers)
        oid = _success(await _post(cold, w, client, body, key, headers=headers), client, view)
        retry = await _post(cold, w, client, body, key, headers=headers)
        assert _success(retry, client, view, replay=True) == oid
        if client:
            async with cold() as h:
                r = await h.post('/api/v1/retailers/' + w['rid'] + '/deactivate', headers=_headers(w, False))
                assert r.status_code == 200
        else:
            async with session() as db:
                service = StaffManagementService(db, w['wid'], w['schema'])
                role = next(t for t in await service.templates(w['actor']) if t['key'] == 'sales')
                codes = sorted(set(role['permission_codes']) - {'orders:create'})
                await service.edit_template(w['actor'], 'sales', codes, role['version'])
        await _reject(cold, w, client, body, key, 403,
                      'BINDING_NOT_ACTIVE' if client else 'PERMISSION_DENIED', headers=headers)


@pytest.mark.parametrize('client', [False, True])
async def test_reject_non_create_and_ambiguous_input(cold, world, client):
    w = world
    pairs, _ = await _pack(w)
    request, view = await _offer(cold, w, client, pairs)
    old, _ = await _offer(cold, w, client, pairs, suffix='quote')
    assert old['quote_token'].startswith('s1.')
    await _reject(cold, w, client, old, uuid4().hex, 409, 'PRICE_PREVIEW_STALE')
    await _reject(cold, w, client, request, None, 400, 'MISSING_IDEMPOTENCY_KEY')
    invalid = [dict(request, **{k: v}) for k, v in (
        ('tenant_id', w['wid']), ('actor', w['actor']), ('total', 150), ('signature_version', 'S1'),
        ('replaces_order_id', str(uuid4())), ('source_order_id', str(uuid4())),
        ('selections', []), ('proposal_id', str(uuid4())), ('operation', 'client-reorder'))]
    if client:
        invalid.append(dict(request, retailer_id=w['rid']))
    first, second = request['items']
    invalid.extend(dict(request, items=[dict(first, quantity=v), second]) for v in (True, 1.0, '1', -1))
    invalid.append(dict(request, items=[dict(first, unit_price=120), second]))
    invalid.append(json.dumps(request).replace('"quantity": 1', '"quantity": 1,"quantity": 1', 1))
    for raw in invalid:
        await _reject(cold, w, client, raw, uuid4().hex, 422, 'VALIDATION_ERROR')
    bad = dict(request, items=[dict(first, sku_code=pairs[1][0].hex), second])
    await _reject(cold, w, client, bad, uuid4().hex, 400, 'SELLABLE_UNIT_NOT_FOUND')
    oid = _success(await _post(cold, w, client, request, uuid4().hex), client, view)
    replacement, p3 = await _offer(cold, w, client, pairs, target=oid)
    _check(p3, 'P3', 'replace')
    await _reject(cold, w, client, replacement, uuid4().hex, 409, 'QUOTE_CONTEXT_CHANGED')


async def _edge(observer, holder, expected, task):
    async with asyncio.timeout(20):
        while True:
            assert not task.done(), 'Request completed before the expected database wait'
            await observer.execute(text('SELECT pg_stat_clear_snapshot()'))
            rows = (await observer.execute(text("""SELECT pid,pg_blocking_pids(pid) AS blockers,query,
                pg_backend_pid() AS observer,clock_timestamp() AS observed FROM pg_stat_activity
                WHERE datname=current_database() AND wait_event_type='Lock'
                AND :holder=ANY(pg_blocking_pids(pid))"""), dict(holder=holder))).all()
            for row in rows:
                sql = ' '.join(row.query.lower().split())
                if expected in sql:
                    assert holder in row.blockers and len({row.observer, row.pid, holder}) == 3
                    _log('edge', observer=row.observer, holder=holder, waiter=row.pid,
                         blocking=row.blockers, sql=sql, observed=row.observed)
                    return row.pid
            await asyncio.sleep(.01)


@pytest.mark.parametrize('delta', [-1, 0, 5])
async def test_final_expiry_and_same_key_wait(cold, world, delta, monkeypatch):
    w, key = world, uuid4().hex
    pairs, _ = await _pack(w)
    body, view = await _offer(cold, w, True, pairs)
    exp = view['expires_at']
    clock = [exp - 25]
    monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: clock[0]))
    before = await _state(w)
    requests = []
    async with w['session']() as blocker, w['session']() as observer:
        pid = await blocker.scalar(text('SELECT pg_backend_pid() FROM inventory_stocks '
                                        'WHERE sku_id=:b FOR UPDATE'), dict(b=pairs[1][0]))
        try:
            requests.append(asyncio.create_task(_post(cold, w, True, body, key)))
            first = await _edge(observer, pid, 'inventory_stocks', requests[0])
            if delta == -1:
                requests.append(asyncio.create_task(_post(cold, w, True, body, key)))
                await _edge(observer, first, 'pg_advisory_xact_lock', requests[1])
            clock[0] = exp + delta
            assert pid in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=first))
            _log('before_release', entered=exp - 25, exp=exp, now=clock[0], waiter=first, holder=pid)
            await blocker.commit()
            results = await asyncio.gather(*requests)
        finally:
            for t in requests:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*requests, return_exceptions=True)
    after = await _state(w)
    if delta >= 0:
        assert results[0].status_code == 409 and results[0].json()['code'] == 'QUOTE_EXPIRED'
        assert after == before
    else:
        oid = _success(results[0], True, view)
        assert _success(results[1], True, view, replay=True) == oid == await _read(w, True, key, view)
        _new(before, after, oid, 2)


async def test_failed_outer_commit_and_retry(world, cold):
    w, key = world, uuid4().hex
    pairs, _ = await _pack(w)
    body, view = await _offer(cold, w, False, pairs)
    before = await _state(w)
    faults, stages = [], []

    def inject(session):
        if not call_id.get() or session.in_nested_transaction() or session.info.get('tenant_schema') != w['schema']:
            return
        counts = session.execute(text("""SELECT pg_backend_pid(),(SELECT count(*) FROM orders
            WHERE quote_seen IS NOT NULL AND creation_key_digest=:digest),(SELECT count(*) FROM order_items)"""),
            dict(digest=_hash(key))).one()
        assert tuple(counts[1:]) == (1, 2) and await_only(_state(w)) == before
        _log('commit_fault', writer=counts[0], staged_orders=counts[1], staged_items=counts[2],
             externally_visible=False)
        stages.append(True)
        session.execute(text('DECLARE draft_failure CURSOR WITH HOLD FOR '
                             'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))

    def failed(context):
        code = getattr(context.original_exception, 'sqlstate', None)
        faults.append(code)
        _log('database_error', sqlstate=code)

    from database.session import async_engine
    event.listen(Session, 'before_commit', inject)
    event.listen(async_engine.sync_engine, 'handle_error', failed)
    try:
        result = await _post(cold, w, False, body, key)
    finally:
        event.remove(Session, 'before_commit', inject)
        event.remove(async_engine.sync_engine, 'handle_error', failed)
    assert stages == [True] and faults == ['22012']
    assert result.status_code == 500 and await _state(w) == before
    response = await _post(cold, w, False, body, key)
    oid = _success(response, False, view)
    retry = await _post(cold, w, False, body, key)
    assert _success(retry, False, view, replay=True) == oid == await _read(w, False, key, view)
    _new(before, await _state(w), oid, 2)
