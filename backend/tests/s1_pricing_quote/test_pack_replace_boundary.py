"""P3 through authenticated ASGI requests. No shared response cache between requests."""
import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from services import pack_quote_signature as wire
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_atomic_confirmation import _rows, _second
from tests.s1_pricing_quote.test_pack_draft_boundary import (
    _edge, _hash, _headers, _log, _offer, _pack, _post, _read, _success, call_id, cold,
)
from tests.s1_pricing_quote.test_pack_price_resolver import BAN, _policy
from tests.s1_pricing_quote.test_pack_quote_adapter import _body, _check
from tests.test_inventory_manual_adjustment_http import login
from tests.test_staff_permissions import joined

pytestmark = pytest.mark.asyncio


async def _window(w):
    """Independent full-row digests plus cancellation-invariant order content."""
    async with w['session']() as db:
        await db.bind.dispose()
        pid = await db.scalar(text('SELECT pg_backend_pid()'))
        rows = await _rows(db)
        declarations = await db.execute(text('SELECT id,to_jsonb(d)::text FROM payment_declarations d'))
        rows['payment_declarations'] = {str(k): _hash(v) for k, v in declarations}
        orders = {}
        for r in await db.execute(text("""
                SELECT id,status,total_amount,currency_snapshot,replaces_order_id,creation_key_digest,
                       (to_jsonb(o)-'status'-'updated_at'-'updated_by')::text AS content,
                       quote_seen::text,quote_resolved::text FROM orders o""")):
            orders[str(r.id)] = dict(status=r.status, total=str(r.total_amount), currency=r.currency_snapshot,
                                     target=str(r.replaces_order_id) if r.replaces_order_id else None,
                                     key_digest=r.creation_key_digest, content=_hash(r.content),
                                     seen=_hash(r.quote_seen), resolved=_hash(r.quote_resolved))
        _log('window', tenant=w['wid'], pid=pid, rows=rows, orders=orders)
        return rows, orders


async def _original(cold, w, client, pairs):
    key = uuid4().hex
    body, view = await _offer(cold, w, client, pairs)
    _check(view, 'P2' if len(pairs) == 2 else 'S1')
    oid = _success(await _post(cold, w, client, body, key), client, view)
    assert oid == await _read(w, client, key, view)
    return oid


async def _p3(cold, w, client, target, pairs):
    body, view = await _offer(cold, w, client, pairs, target=target)
    proof = _check(view, 'P3', 'replace')['replacement']
    assert view['replaces_order_id'] == proof['id'] == target and len(proof['revision']) == 64
    return body, view


def _result(response, client, view, replay=False):
    oid = _success(response, client, view, replay=replay)
    assert response.json()['data']['replaces_order_id'] == view['replaces_order_id']
    return oid


async def _committed(w, client, before, key, view):
    oid = await _read(w, client, key, view)
    target = view['replaces_order_id']
    old, prior = before
    rows, orders = await _window(w)
    assert set(orders) == set(prior) | {oid} and oid not in prior
    assert [k for k, v in orders.items() if v['target'] == target] == [oid]
    assert orders[oid]['status'] == prior[target]['status'] == 'draft'
    _log('replace_result', target=target, original=orders[target], successor=oid, new=orders[oid])
    assert orders[target]['status'] == 'cancelled', 'SOURCE_MUST_BE_CANCELLED'
    assert orders[target] == dict(prior[target], status='cancelled')
    for table, original in old.items():
        if table == 'orders':
            assert all(rows[table][k] == v for k, v in original.items() if k != target)
        elif table == 'order_items':
            assert original.items() <= rows[table].items()
            assert len(rows[table]) == len(original) + len(view['lines'])
        else:
            assert rows[table] == original, table
    return oid


async def _denied(cold, w, client, body, target, code, *, status=409, key=None, headers=None):
    before = await _window(w)
    r = await _post(cold, w, client, body, key or uuid4().hex, target=target, headers=headers)
    assert await _window(w) == before
    assert r.status_code == status, r.status_code
    assert r.json()['code'] == code, r.json()['code']
    assert not r.json().get('data')
    assert all(k not in r.text for k in ('quote_seen', 'quote_resolved', 'creation_key', 'quote_token'))
    assert not set(before[1]).intersection(r.text.split('"'))


@pytest.mark.parametrize('client', [False, True])
@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_only_selected_draft(cold, world, client):
    w = world
    pairs, _ = await _pack(w)
    a = await _original(cold, w, client, pairs)
    b = await _original(cold, w, client, pairs)
    body, offer = await _p3(cold, w, client, a, [pairs[0], (pairs[1][0], 2)])
    assert offer['total'] == ('140.00' if w['currency'] == 'KES' else '140')
    await _denied(cold, w, client, body, b, 'QUOTE_CONTEXT_CHANGED')
    before = await _window(w)
    assert a != b and set(before[1]) == {a, b}
    assert all(Decimal(v['total']) == 150 and v['status'] == 'draft' for v in before[1].values())
    key = uuid4().hex
    result = await _post(cold, w, client, body, key, target=a)
    assert _result(result, client, offer) == await _committed(w, client, before, key, offer)


@pytest.mark.parametrize('client', [False, True])
async def test_plain_and_strict_intent(cold, world, client):
    w = world
    pairs = [(w['sku'], 2)]
    a = await _original(cold, w, client, pairs)
    plain, _ = await _offer(cold, w, client, pairs)
    await _denied(cold, w, client, plain, a, 'QUOTE_CONTEXT_CHANGED')
    body, view = await _p3(cold, w, client, a, [(w['sku'], 1)])
    await _denied(cold, w, client, body, None, 'QUOTE_CONTEXT_CHANGED')
    for name, value in [('replaces_order_id', a), ('order_id', str(uuid4())), ('source_order_id', a),
                        ('proposal_id', a), ('selections', []), ('total', 90)]:
        await _denied(cold, w, client, dict(body, **{name: value}), a, 'VALIDATION_ERROR', status=422)
    before = await _window(w)
    key = uuid4().hex
    result = await _post(cold, w, client, body, key, target=a)
    assert _result(result, client, view) == await _committed(w, client, before, key, view)


async def test_draft_revisions_and_disabled_bottle(cold, world):
    w = world
    pairs, group = await _pack(w)
    plain, view = await _offer(cold, w, False, pairs)
    _check(view, 'P2')
    a = await _original(cold, w, False, pairs)
    await _denied(cold, w, False, plain, a, 'QUOTE_CONTEXT_CHANGED')
    for sql, n in [("UPDATE orders SET notes='revised' WHERE id=:a", 1),
                   ('UPDATE order_items SET quantity=quantity WHERE order_id=:a', 2)]:
        body, _ = await _p3(cold, w, False, a, pairs)
        async with w['session']() as db, db.begin():
            assert (await db.execute(text(sql), dict(a=UUID(a)))).rowcount == n
        await _denied(cold, w, False, body, a, 'DRAFT_REPLACEMENT_STALE')
    body, _ = await _p3(cold, w, False, a, pairs)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    await _denied(cold, w, False, body, a, 'BOTTLE_SALE_DISABLED')


@pytest.mark.parametrize('client', [False, True])
async def test_lost_response_and_current_authority(world, cold, client, monkeypatch):
    w = world
    pairs, group = await _pack(w)
    a = await _original(cold, w, client, pairs)
    b = await _original(cold, w, client, pairs)
    changed = [pairs[0], (pairs[1][0], 2)]
    body, view = await _p3(cold, w, client, a, changed)
    other, _ = await _p3(cold, w, client, b, changed)
    key = uuid4().hex
    before = await _window(w)
    await _post(cold, w, client, body, key, target=a, lost=True)
    oid = await _committed(w, client, before, key, view)
    for target, raw in [(b, other), (b, body), (a, dict(body, notes='changed')), (a, dict(body, **_body(*pairs)))]:
        await _denied(cold, w, client, raw, target, 'ORDER_CREATE_IDEMPOTENCY_CONFLICT', key=key)
    await _denied(cold, w, client, body, a, 'DRAFT_REPLACEMENT_NOT_ALLOWED')
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    saved = await _window(w)
    with monkeypatch.context() as expired:
        expired.setattr(wire, 'time', SimpleNamespace(time=lambda: view['expires_at'] + 1))
        retry = await _post(cold, w, client, body, key, target=a)
    assert _result(retry, client, view, replay=True) == oid
    assert await _window(w) == saved
    if client:
        async with cold() as h:
            r = await h.post('/api/v1/retailers/' + w['rid'] + '/deactivate', headers=_headers(w, False))
            assert r.status_code == 200
    else:
        # Remove update alone in this disposable tenant, outside the measurement window.
        async with w['session']() as db, db.begin():
            assert (await db.execute(text("""DELETE FROM role_permissions
                WHERE permission_id IN (SELECT id FROM permissions WHERE code='orders:update')"""))).rowcount
        await _offer(cold, w, False, [(w['sku'], 1)])
    await _denied(cold, w, client, body, a, 'BINDING_NOT_ACTIVE' if client else 'PERMISSION_DENIED',
                  status=403, key=key)


async def test_scope_and_creator(world, other_world, cold):
    w = world
    pairs = [(w['sku'], 2)]
    a = await _original(cold, w, False, pairs)
    body, _ = await _p3(cold, w, False, a, pairs)

    @asynccontextmanager
    async def session():
        async with w['session']() as db, db.begin():
            yield db

    party = SimpleNamespace(session=session, wid=UUID(w['wid']), actor=UUID(w['actor']),
                            schema=w['schema'], password=w['owner_password'])
    _, email, pw = await joined(party, job='sales')
    async with cold() as h:
        sales = await login(h, party, email=email, password=pw)
    await _offer(cold, w, False, pairs, headers=sales)
    await _denied(cold, w, False, body, a, 'PERMISSION_DENIED', status=403, headers=sales)
    async with session() as db:
        second = await _second(db, w)
    await _denied(cold, w, False, dict(body, retailer_id=str(second)), a, 'QUOTE_CONTEXT_CHANGED')
    await _denied(cold, w, True, {k: v for k, v in body.items() if k != 'retailer_id'},
                  a, 'QUOTE_CONTEXT_CHANGED')
    # A legitimate P3 for a client-owned order cannot be redirected to the merchant's order.
    own = await _original(cold, w, True, pairs)
    own_body, _ = await _p3(cold, w, True, own, pairs)
    await _denied(cold, w, True, own_body, a, 'QUOTE_CONTEXT_CHANGED')
    async with cold() as h:
        r = await h.post('/api/v1/client/orders/candidate-quote', headers=_headers(w, True),
                         json=dict(_body(*pairs), replaces_order_id=a))
        assert r.status_code == 403 and r.json()['code'] == 'DRAFT_REPLACEMENT_NOT_ALLOWED'
    saved = await _window(w)
    foreign = dict(body, retailer_id=other_world['rid'], **_body((other_world['sku'], 2)))
    await _denied(cold, other_world, False, foreign, a, 'QUOTE_CONTEXT_CHANGED')
    assert await _window(w) == saved


@pytest.mark.parametrize('mode', ['same', 'different', 'expired'])
async def test_parent_lock_and_competing_replacements(world, cold, monkeypatch, mode):
    w = world
    pairs, _ = await _pack(w)
    a = await _original(cold, w, True, pairs)
    body, view = await _p3(cold, w, True, a, [pairs[0], (pairs[1][0], 2)])
    before = await _window(w)
    key = uuid4().hex
    exp = view['expires_at']
    clock = [exp - 25]
    monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: clock[0]))
    pending = []
    async with w['session']() as blocker, w['session']() as observer:
        pid = await blocker.scalar(text('SELECT pg_backend_pid() FROM orders WHERE id=:a FOR UPDATE'),
                                   dict(a=UUID(a)))
        try:
            pending.append(asyncio.create_task(_post(cold, w, True, body, key, target=a)))
            first = await _edge(observer, pid, 'orders', pending[0])
            if mode != 'expired':
                another = key if mode == 'same' else uuid4().hex
                pending.append(asyncio.create_task(_post(cold, w, True, body, another, target=a)))
                await _edge(observer, first, 'pg_advisory_xact_lock' if mode == 'same' else 'orders', pending[1])
            clock[0] = exp if mode == 'expired' else exp - 1
            assert pid in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=first))
            _log('before_release', target=a, mode=mode, holder=pid, waiter=first, exp=exp,
                 entered=exp - 25, now=clock[0])
            await blocker.commit()
            results = await asyncio.gather(*pending)
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    if mode == 'expired':
        assert results[0].status_code == 409 and results[0].json()['code'] == 'QUOTE_EXPIRED'
        assert await _window(w) == before
        return
    oid = _result(results[0], True, view)
    assert oid == await _committed(w, True, before, key, view)
    if mode == 'same':
        assert _result(results[1], True, view, replay=True) == oid
    else:
        assert results[1].status_code == 409 and results[1].json()['code'] == 'DRAFT_REPLACEMENT_NOT_ALLOWED'


async def test_replacement_commit_failure(world, cold):
    from database.session import async_engine

    w = world
    pairs, _ = await _pack(w)
    a = await _original(cold, w, False, pairs)
    key = uuid4().hex
    body, view = await _p3(cold, w, False, a, [pairs[0], (pairs[1][0], 2)])
    before = await _window(w)
    staged, errors = [], []

    def inject(session):
        if not call_id.get() or session.in_nested_transaction() or session.info.get('tenant_schema') != w['schema']:
            return
        row = session.execute(text("""SELECT pg_backend_pid() AS pid, o.status AS original,
            c.id AS successor,c.status AS new_status,(SELECT count(*) FROM order_items WHERE order_id=c.id) AS n
            FROM orders o JOIN orders c ON c.replaces_order_id=o.id
            WHERE o.id=:a AND c.creation_key_digest=:d"""), dict(a=UUID(a), d=_hash(key))).one()
        assert (row.original, row.new_status, row.n) == ('cancelled', 'draft', 2)
        assert await_only(_window(w)) == before
        staged.append(str(row.successor))
        _log('commit_fault', target=a, writer=row.pid, original=row.original, successor=row.successor,
             new_status=row.new_status, items=row.n, externally_visible=False)
        session.execute(text('DECLARE replace_failure CURSOR WITH HOLD FOR '
                             'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))

    def failed(context):
        errors.append(getattr(context.original_exception, 'sqlstate', None))
        _log('database_error', sqlstate=errors[-1])

    event.listen(Session, 'before_commit', inject)
    event.listen(async_engine.sync_engine, 'handle_error', failed)
    try:
        result = await _post(cold, w, False, body, key, target=a)
    finally:
        event.remove(Session, 'before_commit', inject)
        event.remove(async_engine.sync_engine, 'handle_error', failed)
    assert len(staged) == 1 and errors == ['22012'] and result.status_code == 500
    assert await _window(w) == before
    oid = _result(await _post(cold, w, False, body, key, target=a), False, view)
    assert oid not in staged and oid == await _committed(w, False, before, key, view)
    saved = await _window(w)
    assert _result(await _post(cold, w, False, body, key, target=a), False, view, replay=True) == oid
    assert await _window(w) == saved
