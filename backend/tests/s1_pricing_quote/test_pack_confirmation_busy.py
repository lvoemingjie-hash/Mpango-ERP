"""Isolated negotiated confirmation. A timeout is not itself a rollback receipt."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import text

from services import order_negotiation_service as negotiation
from services.staff_management_service import StaffManagementService
from tests.s1_pricing_quote.test_pack_confirmation_boundary import (
    CLOCK, ClientOrderView, OrderResponse, _agreement, _command, _committed, _deny,
    _drain, _edge, _facts, _headers, _log, _ok, _setup, _window, call_id, cold, notices,
)
from tests.s1_pricing_quote.test_review_r2 import _pack_warehouse_user
from tests.s3_negotiation.test_pack_atomic_confirmation_command import gate_binding
from tests.test_inventory_manual_adjustment_http import login

pytestmark = pytest.mark.asyncio


async def _busy(cold, w, oid, proposal, notices, *, headers=None, uncertain=False):
    deadline = datetime.fromisoformat(proposal['expires_at'])
    before = await _window(w)
    async with w['session']() as blocker, w['session']() as observer:
        holder = await blocker.scalar(text('SELECT pg_backend_pid()'))
        assert await gate_binding(blocker, w)
        task = asyncio.create_task(_command(cold, w, oid, headers=headers))
        try:
            waiter = await _edge(observer, holder, 'wholesaler_retailer_bindings', task)
            async with asyncio.timeout(40):
                response = await task
            done = await observer.scalar(CLOCK)
            _log('timeout_response', order=oid, holder=holder, waiter=waiter,
                 done=done, deadline=deadline, status=response.status_code)
            assert done < deadline
        finally:
            await blocker.rollback()
            await _drain([task])
        _log('released', at=await observer.scalar(CLOCK))

    after = await _window(w)
    async with w['session']() as check:
        facts = await _facts(check, w, UUID(oid))
        _log('timeout_readback', order=oid, facts=facts, equal=before == after, notifications=notices)
    assert before == after and not notices and facts['status'] == 'draft'
    assert not facts['holds'] and not facts['reservations'] and facts['binding'] == ('active', 0)
    if uncertain:
        assert response.status_code == 500 and 'ORDER_CONFIRMATION_BUSY' not in response.text
        return
    assert response.status_code == 503, 'EXPECT_BINDING_BUSY_AFTER_ROLLBACK'
    assert response.headers['cache-control'] == 'no-store'
    assert 'retry-after' not in response.headers
    error = response.json()
    assert error['code'] == 'ORDER_CONFIRMATION_BUSY'
    assert error['message'] == (
        "We couldn't complete this confirmation. Check the order status before trying again."
    )
    assert not error.get('data') and not error.get('details')
    _log('busy_response', code=error['code'], message=error['message'], cache=response.headers['cache-control'])
    return after


async def test_busy_then_manual_confirmation(cold, world, notices):
    w = world
    pairs, _ = await _setup(w)
    _, p, oid = await _agreement(cold, w, pairs, ttl=600)
    before = await _busy(cold, w, oid, p, notices)
    for client in (False, True):
        async with cold() as h:
            path = '/api/v1/' + ('client/' if client else '') + 'orders/' + oid
            r = await h.get(path, headers=_headers(w, client))
            assert r.status_code == 200
            v = (ClientOrderView.model_validate(r.json()['data']) if client
                 else OrderResponse.model_validate(r.json()).data)
            assert str(v.id) == oid and v.total_amount == 135 and v.currency == 'KES' and len(v.items) == 2
            assert (v.status if client else v.status.value) == ('CREATED' if client else 'draft')
            _log('authorized_read', path=path, oid=v.id, total=v.total_amount,
                 status=v.status, currency=v.currency, lines=len(v.items))
    assert await _window(w) == before and not notices
    _ok(await _command(cold, w, oid), oid)
    await _deny(cold, w, oid, notices, 'ORDER_NOT_DRAFT')
    await _committed(cold, w, oid, before, notices, sealed=(pairs[0][0], pairs[1][0]))


@pytest.mark.parametrize('change', ['revoked', 'unbound', 'expired'])
async def test_busy_gives_no_future_authority(cold, world, notices, change):
    w = world
    pairs, _ = await _setup(w)
    headers = _headers(w, False)
    if change == 'revoked':
        _, email, password = await _pack_warehouse_user(w)
        async with w['session']() as db, db.begin():
            manager = StaffManagementService(db, w['wid'], w['schema'])
            old = next(t for t in await manager.templates(w['actor']) if t['key'] == 'warehouse')
            codes = set(old['permission_codes']) | {'orders:confirm'}
            result = await manager.edit_template(w['actor'], 'warehouse', sorted(codes), old['version'])
            version = next(t['version'] for t in result if t['key'] == 'warehouse')
        async with cold() as h:
            headers = await login(h, SimpleNamespace(wid=w['wid']), email=email, password=password)
    _, p, oid = await _agreement(cold, w, pairs, ttl=40 if change == 'expired' else 600)
    await _busy(cold, w, oid, p, notices, headers=headers)
    if change == 'revoked':
        async with w['session']() as db, db.begin():
            manager = StaffManagementService(db, w['wid'], w['schema'])
            await manager.edit_template(w['actor'], 'warehouse', sorted(codes - {'orders:confirm'}), version)
        await _deny(cold, w, oid, notices, 'PERMISSION_DENIED', 403, headers=headers)
    elif change == 'unbound':
        async with cold() as h:
            r = await h.post('/api/v1/retailers/' + w['rid'] + '/deactivate', headers=headers)
            assert r.status_code == 200
        await _deny(cold, w, oid, notices, 'RETAILER_NOT_BOUND', 403, headers=headers)
    else:
        deadline = datetime.fromisoformat(p['expires_at'])
        async with w['session']() as db:
            while (now := await db.scalar(CLOCK)) < deadline:
                await asyncio.sleep(.1)
            _log('new_decision', order=oid, now=now, deadline=deadline)
        await _deny(cold, w, oid, notices, 'NEGOTIATION_EXPIRED', headers=headers)
    assert not notices


async def test_unconfirmed_abort_is_not_busy(cold, world, notices, monkeypatch):
    pairs, _ = await _setup(world)
    _, p, oid = await _agreement(cold, world, pairs)
    missing = []

    async def unproven(engine, failure):
        missing.append(failure.xid)
        _log('injected', phase='abort_status_unavailable', xid=failure.xid)
        return False

    monkeypatch.setattr(negotiation, 'binding_read_aborted', unproven)
    await _busy(cold, world, oid, p, notices, uncertain=True)
    assert len(missing) == 1


@pytest.mark.parametrize('phase', ['before_driver', 'disconnect', 'other_query', 'after_credit'])
async def test_unrelated_failure_is_not_busy(cold, world, notices, monkeypatch, phase):
    from asyncpg.exceptions import ConnectionDoesNotExistError
    from services.order_command_service import OrderCommandService

    pairs, _ = await _setup(world)
    _, _, oid = await _agreement(cold, world, pairs)
    before = await _window(world)
    hits = []

    def fail():
        hits.append(phase)
        _log('injected', phase=phase)
        if phase == 'disconnect':
            raise ConnectionDoesNotExistError()
        raise TimeoutError()

    async def fault(*args, **kwargs):
        fail()

    if phase == 'after_credit':
        original = OrderCommandService._open_credit_hold

        async def after(self, *args, **kwargs):
            await original(self, *args, **kwargs)
            fail()

        monkeypatch.setattr(OrderCommandService, '_open_credit_hold', after)
    elif phase == 'other_query':
        monkeypatch.setattr(negotiation, 'require_unexpired', fault)
    else:
        monkeypatch.setattr(negotiation, '_lock_confirmation_binding', fault)
    response = await _command(cold, world, oid)
    assert hits == [phase] and response.status_code == 500
    assert 'ORDER_CONFIRMATION_BUSY' not in response.text
    assert await _window(world) == before and not notices
