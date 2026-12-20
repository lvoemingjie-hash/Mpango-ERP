"""Merchant decisions through a temporary ASGI route and real request commits."""
import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from api.middleware import auth
from api.v1 import orders, pack_confirmation_boundary as boundary
from schemas.client import ClientOrderView
from schemas.order import OrderResponse
from services.pack_inventory import find_groups, pack_stocks
from services.staff_management_service import StaffManagementService
from tests.s1_pricing_quote import test_pack_reorder_boundary as reorder
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_atomic_confirmation import (
    SUCCESS, _delta, _facts, _second,
)
from tests.s1_pricing_quote.test_pack_draft_boundary import (
    _edge, _headers, _log, _offer, _pack, _post, _read, _success, call_id, cold,
)
from tests.s1_pricing_quote.test_pack_negotiation_boundary import (
    _decision, _http as negotiation, _proposal,
)
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _base, _pair, _policy
from tests.s1_pricing_quote.test_pack_replace_boundary import (
    _original, _p3, _window,
)
from tests.s1_pricing_quote.test_review_r2 import _pack_warehouse_user
from tests.test_inventory_manual_adjustment_http import login

pytestmark = pytest.mark.asyncio
PATH = '/api/v1/orders/{order_id}/confirm'
CLOCK = text('SELECT clock_timestamp()')


@pytest.fixture
def notices(monkeypatch):
    """Stop at the real post-commit handoff. Never contact a delivery provider."""
    events = []

    async def observe(request):
        for intent in getattr(request.state, 'osd1_notification_intents', ()):
            events.append(str(intent.order_id))
            _log('dispatch', event=intent.event, order=intent.order_id, retailer=intent.retailer_id)
            assert intent.event == 'order_confirmed'

    monkeypatch.setattr(auth, '_dispatch_notification_intents', observe)
    return events


async def _command(cold, w, oid, action='confirm', *, headers=None, lost=False, **kwargs):
    async with cold() as h:
        app = h._transport.app
        route, = [r for r in app.routes if r.path == PATH and 'POST' in r.methods]
        assert route.endpoint is orders.confirm_order
        app.routes.remove(route)
        app.add_api_route(PATH, boundary.confirm, methods=['POST'], status_code=route.status_code,
                          response_model=route.response_model)
        marker = call_id.set(uuid4().hex[:12])
        try:
            r = await h.post(f'/api/v1/orders/{oid}/{action}', headers=headers or _headers(w, False), **kwargs)
            assert 'X-Idempotency-Replayed' not in r.headers
            assert not any(k in r.text for k in ('quote_seen', 'quote_resolved', 's3_pack_basis',
                                                  'accept_key_digest', 'creation_key_digest'))
            _log('command', tenant=w['wid'], oid=oid, action=action, lost=lost, store=id(h.store),
                 status=r.status_code, error=r.json().get('code') if 400 <= r.status_code < 500 else None)
            if lost:
                assert r.status_code == 200
                return None
            return r
        finally:
            call_id.reset(marker)


async def _setup(w, *, last=False):
    async with w['session']() as db, db.begin():
        await _second(db, w)
        if last:
            c, b, group = await _pair(db, w, bottle_price=10)
            await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:c,1),(:b,0)'),
                             dict(c=c, b=b))
            return [(c, 1), (b, 3)], group
    return await _pack(w)


async def _draft(cold, w, pairs):
    if len(pairs) == 2 or str(pairs[0][0]) == w['sku']:
        return await _original(cold, w, True, pairs)
    body, view = await _offer(cold, w, True, pairs)
    key = uuid4().hex
    oid = _success(await _post(cold, w, True, body, key), True, view)
    assert oid == await _read(w, True, key, view)
    return oid


async def _agreement(cold, w, pairs, *, ttl=600, reprice=False, source=None):
    a = source or await _draft(cold, w, pairs)
    p = await _proposal(cold, w, a, pairs, ttl=ttl)
    if reprice:
        assert Decimal(p['original_total']) == 150
        async with w['session']() as db, db.begin():
            await _base(db, w, pairs[0][0], 132, 0)
        _, current = await _offer(cold, w, True, pairs)
        assert Decimal(current['total']) == 162 and Decimal(p['total']) == 135
    oid = await _decision(cold, w, a, p, uuid4().hex)
    async with w['session']() as db:
        facts = await _facts(db, w, UUID(oid))
        assert facts['status'] == 'draft' and not facts['holds'] and not facts['reservations']
        assert facts['binding'] == ('active', 0)
        _log('accepted_only', source=a, oid=oid, proposal=p['id'], facts=facts)
    return a, p, oid


async def _deny(cold, w, oid, notices, code, status=409, **kwargs):
    before, sent = await _window(w), notices.copy()
    r = await _command(cold, w, oid, **kwargs)
    assert await _window(w) == before and notices == sent
    assert (r.status_code, r.json().get('code')) == (status, code), (r.status_code, r.json().get('code'))
    assert not r.json().get('data')


async def _read_both(cold, w, oid, amount, lines):
    for client in (True, False):
        async with cold() as h:
            path = '/api/v1/' + ('client/' if client else '') + 'orders/' + oid
            response = await h.get(path, headers=_headers(w, client))
            assert response.status_code == 200, response.status_code
            if client:
                order = ClientOrderView.model_validate(response.json()['data'])
                assert order.status == 'CONFIRMED'
            else:
                order = OrderResponse.model_validate(response.json()).data
                assert order.status.value == 'confirmed'
            assert order.id == oid and order.currency == w['currency'] and order.total_amount == amount
            actual = {(i.sellable_unit_id, i.unit_snapshot, i.quantity, i.unit_price, i.subtotal)
                      for i in order.items}
            assert len(order.items) == len(lines) and actual == {
                (i['sku_id'], i['unit'], i['quantity'], Decimal(i['unit_price']), Decimal(i['subtotal']))
                for i in lines}
            _log('authorized_read', path=path, oid=order.id, status=order.status, currency=order.currency,
                 total=order.total_amount, units=sorted(actual))


async def _committed(cold, w, oid, before, notices, *, sealed=None, pending_only=False):
    rows, records = await _window(w)
    # All three bottles may be pending a split with no loose stock to reserve.
    changes = tuple(t for t in SUCCESS if t != 'inventory_stocks') if pending_only else SUCCESS
    _delta(before[0], rows, *changes)
    assert records == {**before[1], oid: dict(before[1][oid], status='confirmed')}
    assert notices == [oid]
    async with w['session']() as db:
        facts = await _facts(db, w, UUID(oid))
        q = await db.scalar(text('SELECT quote_resolved FROM orders WHERE id=:id'), dict(id=UUID(oid)))
        amount = Decimal(q['total'])
        assert facts['amount'] == amount and facts['currency'] == w['currency']
        assert facts['holds'] == [(amount, amount, 'active', UUID(w['actor']))]
        assert facts['binding'] == ('active', amount)
        assert {(str(i), n, status) for i, n, pending, status in facts['reservations']} == {
            (i['sku_id'], i['quantity'], 'reserved') for i in q['lines']}
        capacity = None
        if sealed is not None:
            c, b = sealed
            assert facts['stock'][str(c)] == (2, 1) and facts['stock'][str(b)] == (0, 0)
            assert set(facts['reservations']) == {(c, 1, 0, 'reserved'), (b, 3, 3, 'reserved')}
            group = (await pack_stocks(db, await find_groups(db, [c])))[c]
            capacity = group.sale_capacity(c)
            assert group.pending == 3 and capacity == 0
        _log('committed', order=oid, sealed_available=capacity, facts=facts, lines=q['lines'])
    await _read_both(cold, w, oid, amount, q['lines'])


def _ok(r, oid):
    assert r.status_code == 200, (r.status_code, r.json().get('code'))
    assert r.json()['success'] and r.json()['data'] == dict(order_id=oid, status='confirmed')


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_accepted_is_not_confirmed(cold, world, notices):
    w = world
    pairs, _ = await _setup(w)
    a, p, oid = await _agreement(cold, w, pairs, reprice=True)
    assert not notices
    assert p['total'] == ('135.00' if w['currency'] == 'KES' else '135')
    await _deny(cold, w, a, notices, 'ORDER_NOT_DRAFT')
    before = await _window(w)
    await _command(cold, w, oid, lost=True)
    await _deny(cold, w, oid, notices, 'ORDER_NOT_DRAFT')
    await _committed(cold, w, oid, before, notices, sealed=(pairs[0][0], pairs[1][0]))


@pytest.mark.parametrize('kind', ['ordinary', 'replacement', 'reorder', 'legacy', 'stale', 'case'])
async def test_route_from_committed_evidence(cold, world, notices, kind):
    from tests.s1_pricing_quote.test_http import preview, submit

    w = world
    pairs, group = await _setup(w)
    if kind == 'legacy':
        async with cold() as h:
            result = await submit(h, w, await preview(h, w))
            assert result.status_code == 201
            oid = result.json()['data']['id']
    elif kind == 'ordinary':
        oid = await _draft(cold, w, [(w['sku'], 2)])
    elif kind == 'case':
        _, _, oid = await _agreement(cold, w, pairs[:1])
        async with w['session']() as db, db.begin():
            await _policy(db, w, group, BAN, 1)
    else:
        a = await _draft(cold, w, pairs)
        if kind == 'stale':
            async with w['session']() as db, db.begin():
                await _base(db, w, pairs[0][0], 132, 0)
            await _deny(cold, w, a, notices, 'DRAFT_REQUOTE_REQUIRED')
            return
        if kind == 'replacement':
            body, view = await _p3(cold, w, True, a, pairs)
            response = await _post(cold, w, True, body, uuid4().hex, target=a)
            oid = _success(response, True, view)
            assert response.json()['data']['replaces_order_id'] == a
        else:
            view = await reorder._view(cold, w, a)
            oid = await reorder._buy(cold, w, view, uuid4().hex)
    before = await _window(w)
    _ok(await _command(cold, w, oid), oid)
    await _committed(cold, w, oid, before, notices)


async def test_reopen_requires_renewed_consent(cold, world, notices):
    w = world
    pairs, group = await _setup(w)
    _, p, oid = await _agreement(cold, w, pairs)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    await _deny(cold, w, oid, notices, 'BOTTLE_SALE_DISABLED')
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, AUTO, 2)
    await _deny(cold, w, oid, notices, 'NEGOTIATION_REPROPOSE_REQUIRED')
    _, q, fresh = await _agreement(cold, w, pairs, source=oid)
    assert q['id'] != p['id'] and q['lines'] == p['lines']
    before = await _window(w)
    _ok(await _command(cold, w, fresh), fresh)
    await _committed(cold, w, fresh, before, notices, sealed=(pairs[0][0], pairs[1][0]))


async def test_old_pack_agreement_needs_new_basis(cold, world, notices):
    w = world
    pairs, _ = await _setup(w)
    a = await _draft(cold, w, pairs)
    p = await _proposal(cold, w, a, pairs, legacy=True)
    r = await negotiation(cold, w, a, 'accept', proposal=p, key=uuid4().hex, legacy=True)
    assert r.status_code == 200
    await _deny(cold, w, r.json()['data']['accepted_order_id'], notices, 'NEGOTIATION_BASIS_MISSING')


async def test_authority_and_binding(cold, world, other_world, notices):
    w = world
    pairs, _ = await _setup(w)
    _, p, oid = await _agreement(cold, w, pairs)
    await _deny(cold, w, oid, notices, 'VALIDATION_ERROR', 422,
                json=dict(operation='client-create', amount=1, version=p['version']))
    await _deny(cold, w, oid, notices, 'PERMISSION_DENIED', 403, headers=_headers(w, True))
    before = await _window(w)
    await _deny(cold, other_world, oid, notices, 'ORDER_NOT_FOUND', 404)
    assert await _window(w) == before

    actor, email, password = await _pack_warehouse_user(w)
    async with w['session']() as db, db.begin():
        manager = StaffManagementService(db, w['wid'], w['schema'])
        old = next(t for t in await manager.templates(w['actor']) if t['key'] == 'warehouse')
        codes = set(old['permission_codes']) | {'orders:confirm'}
        updated = await manager.edit_template(w['actor'], 'warehouse', sorted(codes), old['version'])
        version = next(t['version'] for t in updated if t['key'] == 'warehouse')
    async with cold() as h:
        headers = await login(h, SimpleNamespace(wid=w['wid']), email=email, password=password)
    await _deny(cold, w, oid, notices, 'VALIDATION_ERROR', 422, headers=headers, json={'amount': 1})
    async with w['session']() as db, db.begin():
        manager = StaffManagementService(db, w['wid'], w['schema'])
        await manager.edit_template(w['actor'], 'warehouse', sorted(codes - {'orders:confirm'}), version)
    await _deny(cold, w, oid, notices, 'PERMISSION_DENIED', 403, headers=headers)
    async with cold() as h:
        r = await h.post('/api/v1/retailers/' + w['rid'] + '/deactivate', headers=_headers(w, False))
        assert r.status_code == 200
    await _deny(cold, w, oid, notices, 'RETAILER_NOT_BOUND', 403)


async def test_binding_no_longer_maps_to_acceptor(cold, world, notices):
    from services.retailer_provisioning_service import RetailerProvisioningService
    from tests.s3_negotiation.test_pack_atomic_confirmation_command import gate_binding

    w = world
    pairs, _ = await _setup(w)
    _, _, oid = await _agreement(cold, w, pairs)
    async with w['session']() as db, db.begin():
        await RetailerProvisioningService(db)._set_binding_tenant_user(await gate_binding(db, w), UUID(w['actor']))
    await _deny(cold, w, oid, notices, 'NEGOTIATION_CONTEXT_CHANGED', 403)


async def _drain(tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize('mode', ['valid', 'expired', 'late_commit'])
async def test_deadline(cold, world, notices, mode):
    from tests.s3_negotiation.test_pack_atomic_confirmation_command import gate_binding

    w = world
    pairs, _ = await _setup(w)
    ttl = {'valid': 600, 'expired': 30, 'late_commit': 14}[mode]
    _, p, oid = await _agreement(cold, w, pairs, ttl=ttl)
    deadline = datetime.fromisoformat(p['expires_at'])
    before = await _window(w)
    staged = []

    async def cross(observer):
        async with asyncio.timeout(20):
            while await observer.scalar(CLOCK) < deadline:
                await asyncio.sleep(.02)

    def late(session):
        if not call_id.get() or session.in_nested_transaction() or session.info.get('tenant_schema') != w['schema']:
            return
        now = session.scalar(CLOCK)
        assert now < deadline and not notices
        assert session.scalar(text('SELECT status FROM orders WHERE id=:id'), dict(id=UUID(oid))) == 'confirmed'
        assert await_only(_window(w)) == before
        await_only(cross(observer))
        committing = session.scalar(CLOCK)
        assert committing >= deadline and not notices
        _log('late_commit', order=oid, staged=now, deadline=deadline, committing=committing)
        staged.append(now)

    async with w['session']() as blocker, w['session']() as observer:
        pid = await blocker.scalar(text('SELECT pg_backend_pid()'))
        assert await gate_binding(blocker, w)
        if mode == 'late_commit':
            event.listen(Session, 'before_commit', late)
        if mode == 'expired':
            # Keep setup off the driver's command budget. Schedule from the
            # database clock and the accepted proposal's original deadline.
            ready = now = await observer.scalar(CLOCK)
            while (deadline - now).total_seconds() > 4.8:
                await asyncio.sleep(.05)
                now = await observer.scalar(CLOCK)
            _log('admission', order=oid, ready=ready, entering=now, deadline=deadline)
            assert now < deadline, 'MEASUREMENT_INVALID_BEFORE_REQUEST'
        task = asyncio.create_task(_command(cold, w, oid))
        try:
            waiter = await _edge(observer, pid, 'wholesaler_retailer_bindings', task)
            start = await observer.scalar(CLOCK)
            assert start < deadline and not notices
            if mode == 'expired':
                remaining = (deadline - start).total_seconds()
                _log('wait_budget', order=oid, observed=start, remaining=remaining, deadline=deadline)
                assert 2 <= remaining <= 5, 'MEASUREMENT_INVALID_LOCK_WINDOW'
                witness = text("""SELECT query_start, query, pg_blocking_pids(pid) AS blockers,
                    clock_timestamp() AS observed FROM pg_stat_activity
                    WHERE pid=:pid AND wait_event_type='Lock'""")
                first = (await observer.execute(witness, dict(pid=waiter))).one()
                assert pid in first.blockers and first.observed < deadline
                await cross(observer)
                await observer.execute(text('SELECT pg_stat_clear_snapshot()'))
                last = (await observer.execute(witness, dict(pid=waiter))).one()
                _log('still_waiting', order=oid, waiter=waiter, holder=pid, blocking=last.blockers,
                     first_query_start=first.query_start, query_start=last.query_start,
                     sql=' '.join(last.query.lower().split()), observed=last.observed, deadline=deadline)
                assert (last.query_start, last.query) == (first.query_start, first.query)
                assert pid in last.blockers and last.observed >= deadline and not task.done()
            assert pid in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=waiter))
            release = await observer.scalar(CLOCK)
            assert (release >= deadline) == (mode == 'expired')
            _log('release', mode=mode, order=oid, blocker=pid, waiter=waiter, start=start,
                 release=release, deadline=deadline)
            await blocker.commit()
            if mode == 'expired':
                _log('released', order=oid, holder=pid, waiter=waiter, observed=await observer.scalar(CLOCK))
            r = await task
        finally:
            if mode == 'late_commit':
                event.remove(Session, 'before_commit', late)
            await _drain([task])
    async with w['session']() as check:
        facts = await _facts(check, w, UUID(oid))
        _log('verdict', mode=mode, order=oid, status=r.status_code, state=facts['status'],
             balance=str(int(facts['binding'][1])), holds=len(facts['holds']), facts=facts,
             dispatched=notices, now=await check.scalar(CLOCK))
    after = await _window(w)
    if mode == 'expired':
        assert r.status_code == 409 and after == before and not notices, 'EXPIRED_AGREEMENT_MUST_NOT_CONFIRM'
        assert r.json()['code'] == 'NEGOTIATION_EXPIRED'
    else:
        assert len(staged) == int(mode == 'late_commit')
        _ok(r, oid)
        await _committed(cold, w, oid, before, notices, sealed=(pairs[0][0], pairs[1][0]))


@pytest.mark.parametrize('mode', ['duplicate', 'cancel_first', 'case_first', 'bottle_first'])
async def test_competing_commands(cold, world, notices, mode):
    w = world
    clash = mode in ('case_first', 'bottle_first')
    pairs, _ = await _setup(w, last=clash)
    c, b = pairs[0][0], pairs[1][0]
    _, _, oid = await _agreement(cold, w, pairs[:1] if clash else pairs)
    other = await _draft(cold, w, pairs[1:]) if clash else oid
    first, second = (other, oid) if mode == 'bottle_first' else (oid, other)
    action = 'cancel' if mode == 'cancel_first' else 'confirm'
    before = await _window(w)
    assert not before[0]['inventory_reservations'] and not before[0]['order_credit_holds']
    tasks = []
    async with w['session']() as blocker, w['session']() as observer:
        if clash:
            pid = await blocker.scalar(text('SELECT pg_backend_pid() FROM inventory_stocks '
                                            'WHERE sku_id=:sku FOR UPDATE'), dict(sku=c))
        else:
            pid = await blocker.scalar(text('SELECT pg_backend_pid() FROM orders WHERE id=:id FOR UPDATE'),
                                       dict(id=UUID(first)))
        try:
            tasks.append(asyncio.create_task(_command(cold, w, first, action)))
            one = await _edge(observer, pid, 'inventory_stocks' if clash else 'orders', tasks[0])
            tasks.append(asyncio.create_task(_command(cold, w, second)))
            two = await _edge(observer, one, 'skus' if clash else 'orders', tasks[1])
            assert pid in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=one))
            _log('race_release', mode=mode, blocker=pid, first_pid=one, second_pid=two, first=first, second=second)
            await blocker.commit()
            winner, loser = await asyncio.gather(*tasks)
        finally:
            await _drain(tasks)
    after = await _window(w)
    async with w['session']() as db:
        facts = await _facts(db, w, UUID(first))
        losing = await _facts(db, w, UUID(second))
        _log('race_end', mode=mode, first=facts, second=losing, sent=notices)
    assert winner.status_code == 200
    assert loser.status_code == 409 and loser.json()['code'] == (
        'INSUFFICIENT_AVAILABLE_STOCK' if clash else 'ORDER_NOT_DRAFT')
    if action == 'cancel':
        assert facts['status'] == 'cancelled' and not notices
        assert not facts['holds'] and not facts['reservations'] and facts['binding'][1] == 0
        _delta(before[0], after[0], 'orders')
        return
    _ok(winner, first)
    await _committed(cold, w, first, before, notices, sealed=None if clash else (c, b),
                     pending_only=mode == 'bottle_first')
    if clash:
        assert losing['status'] == 'draft' and not losing['holds'] and not losing['reservations']
        assert facts['stock'][str(c)] == (1, int(first == oid)) and facts['stock'][str(b)] == (0, 0)
        assert facts['reservations'] == ([(c, 1, 0, 'reserved')] if first == oid
                                         else [(b, 3, 3, 'reserved')])
        async with w['session']() as db:
            group = (await pack_stocks(db, await find_groups(db, [c])))[c]
            assert group.sale_capacity(c) == 0


async def test_failed_outer_commit(cold, world, notices):
    from database.session import async_engine

    w = world
    pairs, _ = await _setup(w)
    _, _, oid = await _agreement(cold, w, pairs)
    before = await _window(w)
    staged, faults = [], []

    def inject(session):
        if not call_id.get() or session.in_nested_transaction() or session.info.get('tenant_schema') != w['schema']:
            return
        row = session.execute(text("""SELECT pg_backend_pid() AS pid, status,
            (SELECT count(*) FROM inventory_reservations WHERE order_id=:id) AS reserved,
            (SELECT amount FROM order_credit_holds WHERE order_id=:id) AS held,
            (SELECT outstanding_balance FROM public.wholesaler_retailer_bindings
                WHERE wholesaler_id=:wid AND retailer_id=:rid) AS balance
            FROM orders WHERE id=:id"""), dict(id=UUID(oid), wid=UUID(w['wid']), rid=UUID(w['rid']))).one()
        assert (row.status, row.reserved, row.held, row.balance) == ('confirmed', 2, 135, 135)
        assert not notices and await_only(_window(w)) == before
        staged.append(row.pid)
        _log('commit_fault', order=oid, writer=row.pid, status=row.status, reserved=row.reserved,
             held=row.held, balance=row.balance, external_unchanged=True, dispatched=notices)
        session.execute(text('DECLARE confirmation_failure CURSOR WITH HOLD FOR '
                             'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))

    def failed(context):
        faults.append(getattr(context.original_exception, 'sqlstate', None))
        _log('database_error', sqlstate=faults[-1])

    event.listen(Session, 'before_commit', inject)
    event.listen(async_engine.sync_engine, 'handle_error', failed)
    try:
        result = await _command(cold, w, oid)
    finally:
        event.remove(Session, 'before_commit', inject)
        event.remove(async_engine.sync_engine, 'handle_error', failed)
    assert len(staged) == 1 and faults == ['22012'] and result.status_code == 500
    assert not notices and await _window(w) == before
    _ok(await _command(cold, w, oid), oid)
    await _committed(cold, w, oid, before, notices, sealed=(pairs[0][0], pairs[1][0]))


async def test_conflicting_persisted_evidence(cold, world, notices):
    w = world
    pairs, _ = await _setup(w)
    a, b = await _draft(cold, w, pairs), await _draft(cold, w, pairs)
    assert a != b
    body, view = await _p3(cold, w, True, a, pairs)
    response = await _post(cold, w, True, body, uuid4().hex, target=a)
    oid = _success(response, True, view)
    assert response.json()['data']['replaces_order_id'] == a

    # Corrupt only the consent target of a real P3, outside the measured request.
    async with w['session']() as db, db.begin():
        result = await db.execute(text("""
            UPDATE orders SET quote_seen=jsonb_set(quote_seen,'{replacement,id}',to_jsonb(CAST(:b AS text)))
            WHERE id=:oid AND quote_seen #>> '{replacement,id}'=:a
            RETURNING quote_seen #>> '{replacement,id}'
        """), dict(b=b, a=a, oid=UUID(oid)))
        assert result.scalar_one() == b
    await _deny(cold, w, oid, notices, 'ORDER_SNAPSHOT_INVALID')

    # A mixed marker on either side must not turn a regular draft into an agreement.
    async with w['session']() as db, db.begin():
        result = await db.execute(text("""
            UPDATE orders SET quote_resolved=jsonb_set(quote_resolved,'{negotiation}','{}'::jsonb)
            WHERE id=:oid AND NOT (quote_resolved ? 'negotiation')
        """), dict(oid=UUID(b)))
        assert result.rowcount == 1
    await _deny(cold, w, b, notices, 'ORDER_SNAPSHOT_INVALID')
