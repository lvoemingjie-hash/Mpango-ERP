"""Candidate transaction stack over loopback. No response cache seeding or stub authorization."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from decimal import Decimal
from functools import wraps
import json
import os
import socket
import sys
from uuid import UUID, uuid4

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, text

from api.app import configure_app
from api.middleware import auth
from api.middleware.idempotency import IdempotencyMiddleware, InMemoryIdempotencyStore
from api.v1 import pack_transaction_boundary as candidate
from auth.strategies.jwt import JwtAuthStrategy
from core.config import get_settings
from core.error_codes import register_exception_handlers
from tests.s1_pricing_quote import test_pack_reorder_boundary as reorder
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_http import headers
from tests.s1_pricing_quote.test_pack_atomic_confirmation import _facts, _second
from tests.s1_pricing_quote.test_pack_draft_boundary import _edge, _hash, _log, _new, _pack
from tests.s1_pricing_quote.test_pack_negotiation_boundary import _terms
from tests.s1_pricing_quote.test_pack_price_resolver import BAN, _policy
from tests.s1_pricing_quote.test_pack_quote_adapter import _body
from tests.s1_pricing_quote.test_pack_replace_boundary import _window

pytestmark = pytest.mark.asyncio
M, C = '/api/v1/orders', '/api/v1/client/orders'


def _app():
    app = FastAPI()
    configure_app(app, get_settings())
    register_exception_handlers(app)
    return app


def _registry(app):
    def name(fn):
        return fn.__module__ + '.' + getattr(fn, '__qualname__', type(fn).__name__)

    def dependency(dep):
        return [name(dep.call), getattr(dep.call, 'permission', None),
                [dependency(child) for child in dep.dependencies]]

    return dict(routes=[(sorted(route.methods), route.path, name(route.endpoint),
                         dependency(route.dependant) if hasattr(route, 'dependant') else None)
                        for route in app.routes],
                layers=[name(m.cls) for m in app.user_middleware])


def _permissions(route):
    found = set()

    def walk(dep):
        call = getattr(dep, 'call', None)
        permission = getattr(call, 'permission', None)
        if permission:
            found.add(permission)
        for child in getattr(dep, 'dependencies', ()) or ():
            walk(child)

    dependant = getattr(route, 'dependant', None)
    if dependant is not None:
        for child in dependant.dependencies or ():
            walk(child)
    for dep in getattr(route, 'dependencies', ()) or ():
        walk(getattr(dep, 'call', dep))
    return found


async def test_isolated_slots(monkeypatch):
    monkeypatch.setenv('MPANGO_ENV', 'staging')
    app = _app()
    original = _registry(app)
    before_permissions = {
        route.path: _permissions(route) for route in app.routes
        if 'POST' in getattr(route, 'methods', ()) and route.path in candidate._DECISIONS
    }
    assert set(before_permissions) == set(candidate._DECISIONS)
    candidate.install_transaction_candidate(app)
    selected = _registry(app)
    assert _registry(_app()) == original
    changes = [(x, y) for x, y in zip(original['routes'], selected['routes'], strict=True) if x != y]
    assert len(changes) == len(candidate._DECISIONS) == 10
    assert all(x[:2] == y[:2] and x[0] == ['POST'] for x, y in changes)
    assert {y[1] for _, y in changes} == set(candidate._DECISIONS)
    for path, (_, handler) in candidate._DECISIONS.items():
        slots = [route for route in app.routes if route.path == path and 'POST' in route.methods]
        assert len(slots) == 1 and slots[0].endpoint is handler
        assert _permissions(slots[0]) == before_permissions[path]
    assert [(x, y) for x, y in zip(original['layers'], selected['layers'], strict=True) if x != y] == [
        ('api.middleware.idempotency.IdempotencyMiddleware', candidate.__name__ + '._TransactionCache')]
    _log('slots', changes=changes, default=original['layers'], candidate=selected['layers'])
    with pytest.raises(RuntimeError):
        candidate.install_transaction_candidate(app)
    assert _registry(app) == selected


def _serve():
    """One real ASGI app, pool and in-memory store per interpreter. Trace only safe fields."""
    import uvicorn
    from database.session import async_engine
    channel = socket.socket(fileno=int(sys.argv[1]))
    listener = socket.socket(fileno=int(sys.argv[2]))
    app = _app()
    candidate.install_transaction_candidate(app)
    app.middleware_stack = app.build_middleware_stack()
    assert isinstance(app.state.auth_strategy, JwtAuthStrategy)
    layer = app.middleware_stack
    while not isinstance(layer, IdempotencyMiddleware):
        layer = layer.app
    store = layer._store
    assert type(store) is InMemoryIdempotencyStore and not store._cache
    trace = ContextVar('trace')

    def observe(fn, label):
        @wraps(fn)
        async def record(*args, **kwargs):
            trace.get()['steps'].append(label)
            return await fn(*args, **kwargs)
        return record

    for operation in ('get', 'set', 'delete'):
        setattr(store, operation, observe(getattr(store, operation), 'cache.' + operation))
    for route in app.routes:
        if hasattr(route, 'dependant'):
            route.dependant.call = observe(route.dependant.call, route.endpoint.__name__)

    @event.listens_for(async_engine.sync_engine, 'before_cursor_execute')
    def database(conn, *_):
        pid = conn.connection.driver_connection.get_server_pid()
        if pid not in trace.get()['db']:
            trace.get()['db'].append(pid)

    async def notifications(request):
        for intent in getattr(request.state, 'osd1_notification_intents', ()):
            trace.get()['notices'].append([str(intent.order_id), intent.event])

    auth._dispatch_notification_intents = notifications

    def emit(**data):
        channel.sendall(json.dumps(dict(pid=os.getpid(), **data)).encode() + b'\n')

    async def traced(scope, receive, send):
        current = dict(steps=[], notices=[], db=[], entries_before=len(store._cache),
                       path=scope['path'], method=scope['method'])
        trace.set(current)
        try:
            await app(scope, receive, send)
        finally:
            emit(**current, entries=len(store._cache))

    emit(strategy=type(app.state.auth_strategy).__name__, store=type(store).__name__,
         cache=id(store), cache_map=id(store._cache), pool=id(async_engine.pool),
         port=listener.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(traced, lifespan='off', log_level='error', access_log=False,
                                           interface='asgi3', proxy_headers=False))
    asyncio.run(server.serve(sockets=[listener]))


class _Peer:
    def __init__(self, http, reader, pid, info):
        self.http, self.reader, self.pid, self.info = http, reader, pid, info
        self.events = []

    async def send(self, w, path, body=None, key=None, *, method='POST', lost=False):
        req = self.http.build_request(method, path, json=body, headers=headers(
            w, client=path.startswith(C), key=key))
        response = await self.http.send(req, stream=lost)
        if lost:
            # Discard the committed response without decoding or retaining the body.
            await response.aclose()
        row = json.loads(await asyncio.wait_for(self.reader.readline(), 10))
        assert row['pid'] == self.pid and row['method'] == method
        self.events.append(row)
        data = {} if lost or response.is_redirect else response.json()
        view = data.get('data') or {}
        _log('tcp', **row, tenant=w['wid'], key_digest=_hash(key) if key else None,
             status=response.status_code, dropped=lost, code=data.get('code'), oid=view.get('id'),
             state=view.get('status'), source=view.get('source_order_id'), target=view.get('accepted_order_id'),
             total=view.get('total', view.get('total_amount', view.get('current_total'))),
             version=view.get('signature_version'), replay=response.headers.get('X-Idempotency-Replayed'))
        assert response.status_code < 500
        return response


@asynccontextmanager
async def _server():
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'PYTHONUSERBASE', 'PYTHONPATH', 'LANG',
                                       'DATABASE_URL', 'REPORTING_DATABASE_URL', 'REDIS_URL', 'SECRET_KEY') if k in os.environ}
    env['MPANGO_ENV'] = 'staging'
    parent, child = socket.socketpair()
    with socket.socket() as listener, child:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        port = listener.getsockname()[1]
        fds = child.fileno(), listener.fileno()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-c', 'from tests.s1_pricing_quote.test_pack_transaction_boundary import _serve; _serve()',
            *map(str, fds), pass_fds=fds, env=env, stdout=asyncio.subprocess.DEVNULL)
    reader, writer = await asyncio.open_connection(sock=parent)
    try:
        ready = await asyncio.wait_for(reader.readline(), 45)
        assert ready, 'SERVER_DID_NOT_START'
        info = json.loads(ready)
        assert info['pid'] == proc.pid and info['port'] == port
        _log('process', **info)
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=25) as http:
            yield _Peer(http, reader, proc.pid, info)
    finally:
        if proc.returncode is None:
            proc.terminate()
        await asyncio.wait_for(proc.wait(), 15)
        writer.close()
        await writer.wait_closed()
        _log('stopped', pid=proc.pid, rc=proc.returncode)


@pytest_asyncio.fixture(scope='module')
async def peers():
    async with _server() as one, _server() as two:
        assert len({one.pid, two.pid, os.getpid()}) == 3
        assert one.info['store'] == two.info['store'] == 'InMemoryIdempotencyStore'
        assert one.info['port'] != two.info['port']
        yield one, two


def _data(response, status=200):
    assert response.status_code == status, (response.status_code, response.json().get('code'))
    return response.json()['data']


def _live(peer, response, handler=None):
    assert 'X-Idempotency-Replayed' not in response.headers
    event = peer.events[-1]
    assert event['steps'] == ([handler] if handler else [])
    assert event['entries_before'] == event['entries'], 'DECISION_MUST_NOT_TOUCH_RESPONSE_CACHE'


async def _quote(peer, w, pairs, *, side=C, target=None, key=None, total='150.00'):
    body = _body(*pairs)
    if side == M:
        body['retailer_id'] = w['rid']
    request = dict(body, replaces_order_id=target) if target else body
    response = await peer.send(w, side + '/quote', request, key)
    _live(peer, response, 'preview_client' if side == C else 'preview_merchant')
    if total is None:
        assert response.status_code == 409 and response.json()['code'] == 'BOTTLE_SALE_DISABLED'
        assert not response.json().get('data')
        return
    view = _data(response)
    assert view['total'] == total and len(view['lines']) == len(pairs)
    assert view['quote_token'][:2].lower() == ('p3' if target else 'p2')
    return dict(body, notes='same terms', quote_token=view['quote_token'])


async def test_cancelled_receipt(peers, world):
    one, two = peers
    w = world
    pairs, _ = await _pack(w)
    key, second = uuid4().hex, uuid4().hex
    body = await _quote(one, w, pairs)
    before = await _window(w)
    created = await one.send(w, C, body, key)
    initial = one.events[-1]
    d1 = _data(created, 201)
    assert d1['status'] == 'CREATED'
    original = await _window(w)
    _new(before[0], original[0], d1['id'], 2)
    changed = [pairs[0], (pairs[1][0], 2)]
    offer = await _quote(two, w, changed, target=d1['id'], total='140.00', key=second)
    uuid = UUID(d1['id'])
    path = f'{C}/{uuid}/replace-draft'
    replaced = await one.send(w, path, offer, second)
    _live(one, replaced, 'replace_client')
    d2 = _data(replaced, 201)
    assert d2['id'] != d1['id'] and d2['replaces_order_id'] == d1['id']
    final = await _window(w)
    assert final[1][d1['id']] == dict(original[1][d1['id']], status='cancelled')
    assert final[1][d2['id']]['status'] == 'draft' and final[1][d2['id']]['target'] == d1['id']
    assert set(final[1]) == {d1['id'], d2['id']}
    assert final[0] == {**before[0], 'orders': final[0]['orders'], 'order_items': final[0]['order_items']}
    for peer in peers:
        retry = await peer.send(w, C, body, key)
        view = _data(retry, 201)
        assert await _window(w) == final
        assert view['id'] == d1['id'] and view['status'] == 'CANCELLED', 'REPLAY_MUST_NOT_REVIVE_DRAFT'
        _live(peer, retry, 'submit_client_order')
        assert retry.json()['message'] == 'Existing draft replayed'
        conflict = await peer.send(w, C, dict(body, notes='different'), key)
        assert (conflict.status_code, conflict.json()['code']) == (409, 'ORDER_CREATE_IDEMPOTENCY_CONFLICT')
        _live(peer, conflict, 'submit_client_order')
        assert await _window(w) == final
    assert initial['steps'] == ['submit_client_order']
    for alias in (str(uuid).upper(), uuid.hex, '{' + str(uuid) + '}', 'urn:uuid:' + str(uuid)):
        r = await two.send(w, f'{C}/{alias}/replace-draft', offer, second)
        _live(two, r, 'replace_client')
        assert _data(r, 201)['id'] == d2['id']
    redirect = await two.send(w, C + '/', body, key)
    assert redirect.status_code == 307
    _live(two, redirect)
    assert await _window(w) == final
    unlinked = await one.send(w, f"/api/v1/retailers/{w['rid']}/deactivate")
    assert _data(unlinked)['status'] == 'inactive'
    inactive = await _window(w)
    for peer in peers:
        denied = await peer.send(w, C, body, key)
        _live(peer, denied)
        assert denied.status_code == 403 and not denied.json().get('data')
        assert d1['id'] not in denied.text and d2['id'] not in denied.text
        assert await _window(w) == inactive


async def test_other_route_still_caches(peers, world):
    peer = peers[0]
    path = '/api/v1/pricing/base-prices/' + world['sku']
    body, key = dict(price='91', expected_revision=0), uuid4().hex
    first = await peer.send(world, path, body, key, method='PUT')
    assert _data(first)['price'] == '91.00'
    first_event = peer.events[-1]
    assert first_event['steps'] == ['cache.get', 'cache.set', 'update_base_price', 'cache.set']
    assert first_event['entries'] > first_event['entries_before']
    again = await peer.send(world, path, body, key, method='PUT')
    assert again.headers.get('X-Idempotency-Replayed') == 'true'
    assert _data(again) == _data(first)
    assert peer.events[-1]['steps'] == ['cache.get']
    assert peer.events[-1]['entries_before'] == peer.events[-1]['entries']


async def test_same_retailer_live_prices(peers, world, other_world):
    one, two = peers
    a, b = world, other_world
    async with b['session']() as db, db.begin():
        # Synthetic identity setup before any order, pricing or measured calls.
        assert (await db.execute(text("""UPDATE public.wholesaler_retailer_bindings
            SET retailer_id=:shared WHERE wholesaler_id=:w AND retailer_id=:r AND tenant_user_id=:u"""),
            dict(shared=UUID(a['rid']), w=UUID(b['wid']), r=UUID(b['rid']), u=UUID(b['customer'])))).rowcount == 1
    b = dict(b, rid=a['rid'])
    ap, group = await _pack(a)
    bp, _ = await _pack(b, special=True)
    _log('scope', retailer=a['rid'], suppliers=[a['wid'], b['wid']])
    key, qkey = uuid4().hex, uuid4().hex
    old = {}
    for side in (M, C):
        for k in (qkey, None):
            old[side] = await _quote(one, a, ap, side=side, key=k)
            other = await _quote(one, b, bp, side=side, key=k, total='141.00')
    first = _data(await one.send(a, C, old[C], key), 201)
    async with a['session']() as db, db.begin():
        await _policy(db, a, group, BAN, 1)
    saved = await _window(a)
    untouched = await _window(b)
    for peer in peers:
        for side in (M, C):
            for k in (qkey, None):
                await _quote(peer, a, ap, side=side, key=k, total=None)
                await _quote(peer, b, bp, side=side, key=k, total='141.00')
            await _quote(peer, a, ap[:1], side=side, key=qkey, total='120.00')
            r = await peer.send(a, side, old[side], uuid4().hex)
            assert (r.status_code, r.json()['code']) == (409, 'BOTTLE_SALE_DISABLED')
            assert await _window(a) == saved
        assert _data(await peer.send(a, C, old[C], key), 201)['id'] == first['id']
        assert await _window(a) == saved
    assert await _window(b) == untouched
    other_id = _data(await two.send(b, C, other, key), 201)['id']
    assert other_id != first['id']
    _new(untouched[0], (await _window(b))[0], other_id, 2)
    unlink = await one.send(a, f"/api/v1/retailers/{a['rid']}/deactivate")
    assert _data(unlink)['status'] == 'inactive'
    inactive, independent = await _window(a), await _window(b)
    for peer in peers:
        r = await peer.send(a, C, old[C], key)
        assert r.status_code == 403 and not r.json().get('data') and first['id'] not in r.text
        _live(peer, r)
        assert await _window(a) == inactive
        assert _data(await peer.send(b, C, other, key), 201)['id'] == other_id
        assert await _window(b) == independent


async def test_competing_creates(peers, world):
    w = world
    pairs, _ = await _pack(w)
    body = await _quote(peers[0], w, pairs, side=M)
    key = uuid4().hex
    before = await _window(w)
    tasks = []
    async with w['session']() as blocker, w['session']() as observer:
        pid = await blocker.scalar(text('SELECT pg_backend_pid() FROM inventory_stocks '
                                        'WHERE sku_id=:b FOR UPDATE'), dict(b=pairs[1][0]))
        try:
            tasks.append(asyncio.create_task(peers[0].send(w, M, body, key)))
            first = await _edge(observer, pid, 'inventory_stocks', tasks[0])
            tasks.append(asyncio.create_task(peers[1].send(w, M, body, key)))
            second = await _edge(observer, first, 'pg_advisory_xact_lock', tasks[1])
            assert pid in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=first))
            await blocker.rollback()
            results = await asyncio.gather(*tasks)
        finally:
            await blocker.rollback()
            await asyncio.gather(*tasks, return_exceptions=True)
    for peer, result, dbpid in zip(peers, results, (first, second), strict=True):
        assert dbpid in peer.events[-1]['db']
        _live(peer, result, 'create_merchant')
    oid, retry = [_data(r, 201)['id'] for r in results]
    assert oid == retry and results[1].json()['message'] == 'Existing draft replayed'
    after = await _window(w)
    assert set(after[1]) == {oid} and after[1][oid]['key_digest'] == _hash(key)
    _new(before[0], after[0], oid, 2)


async def test_lost_create_response(peers, world):
    one, two = peers
    w = world
    pairs, _ = await _pack(w)
    body = await _quote(one, w, pairs, side=M)
    key = uuid4().hex
    before = await _window(w)
    dropped = await one.send(w, M, body, key, lost=True)
    assert dropped.status_code == 201
    _live(one, dropped, 'create_merchant')
    after = await _window(w)
    new_ids = set(after[1]) - set(before[1])
    assert len(new_ids) == 1
    oid = new_ids.pop()
    _new(before[0], after[0], oid, 2)
    for peer in (two, one):
        retry = await peer.send(w, M, body, key)
        _live(peer, retry, 'create_merchant')
        assert _data(retry, 201)['id'] == oid
        assert retry.json()['message'] == 'Existing draft replayed'
        assert await _window(w) == after


async def test_agreement_then_reorder(peers, world):
    from tests.s1_pricing_quote.test_pack_negotiation_boundary import _committed

    w = world
    one, two = peers
    start = [len(p.events) for p in peers]
    async with w['session']() as db, db.begin():
        await _second(db, w)
    pairs, _ = await _pack(w)
    case, bottle = (item[0] for item in pairs)
    source_body = await _quote(one, w, pairs)
    source = _data(await one.send(w, C, source_body, uuid4().hex), 201)['id']
    path = f'{M}/{source}/negotiations'
    offered = await one.send(w, path, await _terms(w, pairs), uuid4().hex)
    _live(one, offered, 'propose')
    proposal = _data(offered, 201)
    assert (Decimal(proposal['original_total']), Decimal(proposal['total'])) == (150, 135)
    update = await two.send(w, f'/api/v1/pricing/base-prices/{case}',
                            dict(price='132', expected_revision=0), method='PUT')
    assert _data(update)['price'] == '132.00'
    await _quote(one, w, pairs, total='162.00')
    before = await _window(w)
    key = uuid4().hex
    decision = {k: proposal[k] for k in ('version', 'digest')}
    accept = f"{C}/{source}/negotiations/{proposal['id']}/accept"
    first = await one.send(w, accept, decision, key, lost=True)
    assert first.status_code == 200
    _live(one, first, 'accept')
    oid = await _committed(w, source, proposal, key, before)
    approved = await _window(w)
    for peer in (two, one):
        response = await peer.send(w, accept, decision, key)
        _live(peer, response, 'accept')
        receipt = _data(response)
        assert receipt['replayed'] and receipt['accepted_order_id'] == oid
        assert await _window(w) == approved
    confirm = f'{M}/{oid}/confirm'
    confirmation_key = uuid4().hex
    confirmed = await two.send(w, confirm, key=confirmation_key)
    _live(two, confirmed, 'confirm')
    assert _data(confirmed)['status'] == 'confirmed'
    committed = await _window(w)
    for peer in (two, one):
        again = await peer.send(w, confirm, key=confirmation_key)
        _live(peer, again, 'confirm')
        assert (again.status_code, again.json()['code']) == (409, 'ORDER_NOT_DRAFT')
        for side in (M, C):
            order = _data(await peer.send(w, f'{side}/{oid}', method='GET'))
            assert order['id'] == oid and order['status'].lower() == 'confirmed'
            assert Decimal(str(order['total_amount'])) == 135 and order['currency'] == 'KES'
            assert {(line['sellable_unit_id'], line['quantity'], Decimal(str(line['subtotal'])))
                    for line in order['items']} == {(str(case), 1, 108), (str(bottle), 3, 27)}
        assert await _window(w) == committed
    async with w['session']() as db:
        facts = await _facts(db, w, UUID(oid))
        _log('confirmed_once', order=oid, facts=facts)
        assert facts['binding'] == ('active', 135) and facts['amount'] == 135
        assert facts['holds'] == [(135, 135, 'active', UUID(w['actor']))]
        assert facts['stock'][str(case)] == (2, 1) and facts['stock'][str(bottle)] == (0, 0)
        assert set(facts['reservations']) == {(case, 1, 0, 'reserved'), (bottle, 3, 3, 'reserved')}
    preview = await two.send(w, f'{C}/{oid}/reorder/quote', {}, uuid4().hex)
    _live(two, preview, 'preview_reorder_quote')
    view = _data(preview)
    assert view['ready'] and view['historical_total'] == '135.00' and view['current_total'] == '162.00'
    body, buy_key = reorder._body(view), uuid4().hex
    result = await two.send(w, C, body, buy_key)
    _live(two, result, 'submit_client_order')
    new = await reorder._committed(w, committed, buy_key, view)
    created = _data(result, 201)
    assert created['id'] == new and created['source_order_id'] == oid
    saved = await _window(w)
    for peer in peers:
        retry = await peer.send(w, C, body, buy_key)
        _live(peer, retry, 'submit_client_order')
        replay = _data(retry, 201)
        assert replay['id'] == new and replay['source_order_id'] == oid
        assert retry.json()['message'] == 'Existing draft replayed'
        assert await _window(w) == saved
    assert [n for peer, offset in zip(peers, start, strict=True)
            for row in peer.events[offset:] for n in row['notices']] == [[oid, 'order_confirmed']]


async def test_unchanged_negative_decisions(peers, world):
    one, two = peers
    pairs, _ = await _pack(world)
    offer = await _quote(one, world, pairs)
    source = _data(await one.send(world, C, offer, uuid4().hex), 201)['id']
    for action, expected, side in (('withdraw', 'withdrawn', M), ('reject', 'rejected', C)):
        proposed = await one.send(world, f'{M}/{source}/negotiations', await _terms(world, pairs))
        p = _data(proposed, 201)
        for root in (M, C):
            items = _data(await two.send(world, f'{root}/{source}/negotiations', method='GET'))['items']
            assert p in items
        path = f"{side}/{source}/negotiations/{p['id']}/{action}"
        choice = {k: p[k] for k in ('version', 'digest')}
        before, key = await _window(world), uuid4().hex
        for peer in peers:
            r = await peer.send(world, path, choice, key)
            _live(peer, r, 'merchant_withdraw' if side == M else 'client_reject')
            assert _data(r)['status'] == expected and _data(r)['replayed'] == (peer is two)
            current = await _window(world)
            if peer is one:
                table = 'order_negotiation_proposals'
                assert current[0] == {**before[0], table: current[0][table]}
                decided = current
            else:
                assert current == decided


async def test_merchant_replace_and_confirm(peers, world):
    one, two = peers
    w = world
    pairs, _ = await _pack(w)
    old, new = uuid4().hex, uuid4().hex
    body = await _quote(two, w, pairs, side=M)
    d1 = _data(await two.send(w, M, body, old), 201)['id']
    offer = await _quote(one, w, pairs, side=M, target=d1, key=new)
    compact = f'{M}/{UUID(d1).hex.upper()}/replace-draft'
    first = await one.send(w, compact, offer, new)
    _live(one, first, 'replace_merchant')
    d2 = _data(first, 201)['id']
    assert d1 != d2
    decision = await two.send(w, f'{M}/{d2}/confirm', key=uuid4().hex)
    _live(two, decision, 'confirm')
    assert _data(decision)['status'] == 'confirmed'
    saved = await _window(w)
    assert saved[1][d1]['status'] == 'cancelled' and saved[1][d2]['target'] == d1
    for peer in peers:
        r = await peer.send(w, compact, offer, new)
        _live(peer, r, 'replace_merchant')
        view = _data(r, 201)
        assert view['id'] == d2 and view['status'] == 'confirmed'
        prior = await peer.send(w, M, body, old)
        _live(peer, prior, 'create_merchant')
        assert _data(prior, 201)['id'] == d1 and _data(prior, 201)['status'] == 'cancelled'
        assert await _window(w) == saved
