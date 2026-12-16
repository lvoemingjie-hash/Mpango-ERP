"""Legacy S3 decisions under real PostgreSQL contention, with independent readers."""

import asyncio
import json
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from core.domain.order_state import InvalidStateTransitionError, OrderInvariantViolation
from services.canonical_payment_service import CanonicalPaymentService
from services.order_command_service import OrderCommandService
from services.order_negotiation_service import authoritative_now
from tests.s1_pricing_quote.test_pack_atomic_confirmation import (
    BIND, _confirm, _deactivate, _delta, _facts, _finish, _pid, _rows, _second,
)
from tests.s1_pricing_quote.test_pack_confirmation_guard import _save, _trace
from tests.s3_negotiation.test_pack_basis import committed, offer, run, setup, state

pytestmark = pytest.mark.asyncio


def record(event, **data):
    print("R9E3C", json.dumps(dict(event=event, **data), default=str, sort_keys=True))


async def accepted(w, ttl=300):
    s = await setup(w)
    async with w['session']() as db, db.begin():
        await _second(db, w)  # control customer for the balance assertions
    p = await committed(s, await run(s, offer, legacy=True, ttl=ttl), legacy=True)
    assert Decimal(p.payload['total']) == 135
    return s, p


async def wait_edge(reader, holder, waiter, task, table):
    observer = await _pid(reader)
    assert len({observer, holder, waiter}) == 3
    async with asyncio.timeout(20):
        while True:
            blockers = await reader.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=waiter))
            if holder in blockers:
                break
            if task.done():
                task.result()
                pytest.fail('command returned without the expected wait')
            await asyncio.sleep(.01)
        await reader.execute(text('SELECT pg_stat_clear_snapshot()'))
        sql = await reader.scalar(text('SELECT query FROM pg_stat_activity WHERE pid=:p'), dict(p=waiter))
        reverse = await reader.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=holder))
        stmt = ' '.join(sql.lower().split())
        now = await authoritative_now(reader)
        record('wait', observer=observer, holder=holder, waiter=waiter, blockers=blockers,
               reverse=reverse, sql=stmt, clock=now)
        assert table in stmt and waiter not in reverse and not task.done()
        return now


async def confirmed(db, s, oid, *, active=True):
    data = await _facts(db, s.w, oid)
    assert data['status'] == 'confirmed' and data['amount'] == 135
    assert data['binding'] == ('active' if active else 'inactive', 135)
    assert data['holds'] == [(135, 135, 'active', UUID(s.w['actor']))]
    assert set(data['reservations']) == {(s.c, 1, 0, 'reserved'), (s.b, 3, 0, 'reserved')}
    record('confirmed', order=oid, facts=data)


def confirm(db, w, oid):
    return OrderCommandService(db).confirm_order(oid, updated_by=w['actor'])


@pytest.mark.parametrize('expires', [False, True])
async def test_binding_deadline(world, expires):
    w = world
    s, p = await accepted(w, ttl=8 if expires else 300)
    oid = p.accepted_order_id
    before = await state(s)
    async with w['session']() as gate, w['session']() as db, w['session']() as reader:
        holder, writer = await _pid(gate), await _pid(db)
        assert await gate.scalar(text(
            'SELECT id FROM public.wholesaler_retailer_bindings '
            'WHERE wholesaler_id=:w AND retailer_id=:r FOR NO KEY UPDATE'
        ), dict(w=UUID(w['wid']), r=UUID(w['rid'])))
        with _trace((await db.connection()).sync_connection) as statements:
            task = asyncio.create_task(confirm(db, w, oid))
            try:
                start = await wait_edge(reader, holder, writer, task, BIND)
                assert start < p.expires_at and before == await _rows(reader)
                if expires:
                    async with asyncio.timeout(15):
                        while await authoritative_now(reader) < p.expires_at:
                            await asyncio.sleep(.025)
                end = await wait_edge(reader, holder, writer, task, BIND)
                assert (end >= p.expires_at) == expires
                record('boundary', start=start, deadline=p.expires_at, blocked=end)
                await gate.rollback()
                try:
                    result = await task
                except HTTPException as exc:
                    outcome = exc.detail['code']
                else:
                    assert not result.notification_intents
                    outcome = 'confirmed'
                await db.commit()
            finally:
                await gate.rollback()
                await _finish(task)
        after = await _rows(reader)
        record('decision', order=oid, outcome=outcome, sql=statements, before=before, after=after)
        assert outcome == ('NEGOTIATION_EXPIRED' if expires else 'confirmed'), 'S3_BINDING_DEADLINE'
        lock = next(i for i, q in enumerate(statements) if BIND in q and 'for no key update' in q)
        clock = max(i for i, q in enumerate(statements) if 'clock_timestamp()' in q)
        writes = [i for i, q in enumerate(statements) if q.startswith(('insert ', 'update ', 'delete '))]
        assert lock < clock and all(clock < i for i in writes)
        assert not any('for update' in q or 'for share' in q or 'for no key update' in q
                       or 'advisory' in q for q in statements[lock + 1:])
        if expires:
            assert not writes and before == after
        else:
            assert [i.event for i in result.notification_intents] == ['order_confirmed']
            await confirmed(reader, s, oid)



@pytest.mark.parametrize('first', ['deactivate', 'confirm'])
async def test_legacy_deactivation(world, r1_client, first):
    w = world
    s, p = await accepted(w)
    oid = p.accepted_order_id
    before = await state(s)
    started = asyncio.get_running_loop().create_future()
    async with w['session']() as gate, w['session']() as db, w['session']() as reader:
        writer = await _pid(db)
        if first == 'deactivate':
            holder = await _pid(gate)
            assert await gate.scalar(text(
                'SELECT id FROM public.wholesaler_retailer_bindings '
                'WHERE wholesaler_id=:w AND retailer_id=:r FOR NO KEY UPDATE'
            ), dict(w=UUID(w['wid']), r=UUID(w['rid'])))
        else:
            result = await confirm(db, w, oid)
            assert not result.notification_intents
            holder = writer
        http = asyncio.create_task(_deactivate(r1_client, w, started))
        task = None
        try:
            hp = await asyncio.wait_for(started, 15)
            await wait_edge(reader, holder, hp, http, BIND)
            if first == 'deactivate':
                with _trace((await db.connection()).sync_connection) as sql:
                    task = asyncio.create_task(confirm(db, w, oid))
                    await wait_edge(reader, hp, writer, task, BIND)
                    await gate.rollback()
                    await http
                    with pytest.raises(HTTPException) as refused:
                        await task
                    assert refused.value.detail['code'] == 'BINDING_NOT_FOUND'
                    await db.commit()
                assert not any(q.startswith(('insert ', 'update ', 'delete ')) for q in sql)
                _delta(before, await _rows(reader), BIND)
                assert (await _facts(reader, w, oid))['binding'] == ('inactive', 0)
                record('deactivate_first', code=refused.value.detail['code'], sql=sql)
            else:
                assert before == await _rows(reader)
                await db.commit()
                await http
                assert len(result.notification_intents) == 1
                await confirmed(reader, s, oid, active=False)
            record('unbind', first=first, before=before, after=await _rows(reader))
        finally:
            await gate.rollback()
            await db.rollback()
            await _finish(http)
            if task:
                await _finish(task)


@pytest.mark.parametrize('race', ['two_confirms', 'confirm_cancel', 'cancel_confirm'])
async def test_legacy_order_serialization(world, race):
    w = world
    s, p = await accepted(w)
    oid = p.accepted_order_id
    before = await state(s)

    async def cancel(db):
        return await OrderCommandService(db).cancel_order(oid, updated_by=w['actor'])

    async with w['session']() as a, w['session']() as b, w['session']() as reader:
        ap, bp = await _pid(a), await _pid(b)
        first = await cancel(a) if race == 'cancel_confirm' else await confirm(a, w, oid)
        assert not first.notification_intents
        second = asyncio.create_task(cancel(b) if race == 'confirm_cancel' else confirm(b, w, oid))
        try:
            await wait_edge(reader, ap, bp, second, 'from orders')
            assert await _rows(reader) == before
            await a.commit()
            assert len(first.notification_intents) == int(race != 'cancel_confirm')
            if race == 'confirm_cancel':
                assert not (await second).notification_intents
            else:
                with pytest.raises((InvalidStateTransitionError, OrderInvariantViolation)):
                    await second
            await b.commit()
            assert not b.info.get('pending_pack_confirmations')
        finally:
            await a.rollback()
            await _finish(second)
        data = await _facts(reader, w, oid)
        after = await _rows(reader)
        record('race', race=race, first=ap, second=bp, data=data, before=before, after=after)
        if race == 'two_confirms':
            await confirmed(reader, s, oid)
        else:
            assert data['status'] == 'cancelled' and data['binding'] == ('active', 0)
            assert all(reserved == 0 for _, reserved in data['stock'].values())
            if race == 'cancel_confirm':
                _delta(before, after, 'orders')
            else:
                assert data['holds'] == [(135, 0, 'released', UUID(w['actor']))]
                assert len(data['reservations']) == 2
                assert all(row[3] == 'released' for row in data['reservations'])
        async with w['session']() as retry, retry.begin():
            with pytest.raises((InvalidStateTransitionError, OrderInvariantViolation)):
                await confirm(retry, w, oid)
            assert not retry.info.get('pending_pack_confirmations')
        assert await _rows(reader) == after


@pytest.mark.parametrize('first', ['settle', 'confirm'])
async def test_legacy_competes_with_settlement(world, first):
    w = world
    s, p = await accepted(w)
    oid = p.accepted_order_id
    peer, _ = await _save(w, [(UUID(w['sku']), 1)])
    async with w['session']() as db, db.begin():
        await _confirm(db, w, peer)

    async def settle(db):
        await CanonicalPaymentService().confirm_payment(
            db=db, order_id=str(peer), amount=Decimal(90), method='transfer',
            transaction_id=uuid4().hex, idempotency_key=uuid4().hex, created_by=w['actor'],
        )

    async with w['session']() as a, w['session']() as b, w['session']() as reader:
        ap, bp = await _pid(a), await _pid(b)
        before = await _rows(reader)
        if first == 'settle':
            await settle(a)
            task = asyncio.create_task(confirm(b, w, oid))
        else:
            result = await confirm(a, w, oid)
            task = asyncio.create_task(settle(b))
        try:
            await wait_edge(reader, ap, bp, task, BIND)
            assert await _rows(reader) == before
            await a.commit()
            other = await task
            await b.commit()
        finally:
            await a.rollback()
            await _finish(task)
        assert len((other if first == 'settle' else result).notification_intents) == 1
        await confirmed(reader, s, oid)
        settled = await _facts(reader, w, peer)
        assert settled['holds'] == [(90, 0, 'settled', UUID(w['actor']))]
        assert settled['status'] == 'paid'
        record('settlement', first=first, peer=settled, before=before, after=await _rows(reader))



class InjectedFailure(Exception):
    pass


@pytest.mark.parametrize('point', ['reservations', 'credit', 'commit'])
async def test_legacy_atomic_failure(world, point):
    w = world
    s, p = await accepted(w)
    oid = p.accepted_order_id
    before = await state(s)
    reached = []
    async with w['session']() as db, w['session']() as reader:
        writer, observer = await _pid(db), await _pid(reader)
        assert writer != observer
        service = OrderCommandService(db)

        async def witness():
            internal, external = await _rows(db), await _rows(reader)
            assert external == before
            changed = ['inventory_reservations', 'inventory_stocks']
            if point != 'reservations':
                changed += ['orders', 'order_credit_holds', BIND]
                await confirmed(db, s, oid)
            _delta(before, internal, *changed)
            record('fault', point=point, writer=writer, observer=observer, before=before,
                   internal=internal, external=external)
            reached.append(point)

        sqlstate = None
        if point == 'commit':
            result = await service.confirm_order(oid, updated_by=w['actor'])
            assert not result.notification_intents
            await witness()
            # PostgreSQL evaluates the held cursor during outer COMMIT.
            await db.execute(text('DECLARE legacy_commit_fault CURSOR WITH HOLD FOR '
                                  'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))
            with pytest.raises(DBAPIError) as exc:
                await db.commit()
            sqlstate = exc.value.orig.sqlstate
            assert sqlstate == '22012'
            await db.rollback()
            assert not result.notification_intents
        else:
            name = '_reserve_inventory' if point == 'reservations' else '_open_credit_hold'
            original = getattr(service, name)

            async def interrupt(*args, **kwargs):
                await original(*args, **kwargs)
                await witness()
                raise InjectedFailure(point)

            setattr(service, name, interrupt)
            with pytest.raises(InjectedFailure):
                await service.confirm_order(oid, updated_by=w['actor'])
            assert await _rows(db) == before
            await db.commit()  # even a caller swallowing the exception cannot commit partial writes
        assert not db.info.get('pending_pack_confirmations')
        assert reached == [point] and await _rows(reader) == before
        await db.bind.dispose()
    after = await state(s)
    record('rollback', point=point, after=after, sqlstate=sqlstate)
    assert after == before
    async with w['session']() as fresh, fresh.begin():
        result = await confirm(fresh, w, oid)
        assert not result.notification_intents
    assert len(result.notification_intents) == 1
    async with w['session']() as reader:
        await confirmed(reader, s, oid)



@pytest.mark.parametrize('change', ['authority', 'mapping'])
async def test_legacy_access_cannot_outlive_wait(world, change):
    from services.staff_management_service import StaffManagementService
    from tests.s1_pricing_quote.test_review_r2 import _pack_warehouse_user

    w = world
    s, p = await accepted(w)
    oid = p.accepted_order_id
    if change == 'authority':
        actor, _, _ = await _pack_warehouse_user(w)
        async with w['session']() as db, db.begin():
            service = StaffManagementService(db, w['wid'], w['schema'])
            previous = next(t for t in await service.templates(w['actor']) if t['key'] == 'warehouse')
            codes = set(previous['permission_codes']) | {'orders:confirm'}
            updated = await service.edit_template(w['actor'], 'warehouse', sorted(codes), previous['version'])
            version = next(t['version'] for t in updated if t['key'] == 'warehouse')
        expected, lock = 'PERMISSION_DENIED', 'staff_authority'
    else:
        actor = w['actor']
        expected, lock = 'NEGOTIATION_CONTEXT_CHANGED', BIND

    before = await state(s)
    async with w['session']() as gate, w['session']() as db, w['session']() as reader:
        holder, writer = await _pid(gate), await _pid(db)
        if change == 'authority':
            manager = StaffManagementService(gate, w['wid'], w['schema'])
            await manager.edit_template(w['actor'], 'warehouse', sorted(codes - {'orders:confirm'}), version)
        else:
            # Isolated corruption control only. Real deactivation is tested via HTTP above.
            await gate.execute(text(
                'UPDATE public.wholesaler_retailer_bindings SET tenant_user_id=NULL '
                'WHERE wholesaler_id=:w AND retailer_id=:r'
            ), dict(w=UUID(w['wid']), r=UUID(w['rid'])))
        with _trace((await db.connection()).sync_connection) as sql:
            task = asyncio.create_task(OrderCommandService(db).confirm_order(oid, updated_by=str(actor)))
            try:
                await wait_edge(reader, holder, writer, task, lock)
                await gate.commit()
                with pytest.raises(HTTPException) as err:
                    await task
                assert err.value.detail['code'] == expected
                await db.commit()
            finally:
                await gate.rollback()
                await _finish(task)
        assert not any(q.startswith(('insert ', 'update ', 'delete ')) for q in sql)
        after = await _rows(reader)
        _delta(before, after, *([BIND] if change == 'mapping' else []))
        record('access', change=change, code=expected, sql=sql, before=before, after=after)
