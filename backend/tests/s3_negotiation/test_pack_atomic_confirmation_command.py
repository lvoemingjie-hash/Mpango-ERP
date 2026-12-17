"""R9E4. Real merchant decisions against accepted S3 successors, with PG observers."""
import asyncio
import json
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from models.order import Order
from repositories.pricing_repository import set_price
from services.order_command_service import OrderCommandService
from services.order_negotiation_service import authoritative_now
from services.pricing_quote_service import build_quote
from services.retailer_provisioning_service import RetailerProvisioningService
from services.staff_management_service import StaffManagementService
from tests.s1_pricing_quote.test_pack_atomic_confirmation import (
    BIND, SUCCESS, _deactivate, _delta, _facts, _finish, _pid, _rows, _second,
)
from tests.s1_pricing_quote.test_pack_confirmation_guard import _trace
from tests.s1_pricing_quote.test_pack_price_resolver import _base, _policy
from tests.s1_pricing_quote.test_review_r2 import _pack_warehouse_user
from tests.s3_negotiation.test_legacy_confirmation_boundary import wait_edge
from tests.s3_negotiation.test_pack_basis import (
    ALLOW, BAN, bottle, committed, offer, policy, run, setup, state,
)

pytestmark = pytest.mark.asyncio


def record(event, **facts):
    print('R9E4', json.dumps(dict(event=event, **facts), default=str, sort_keys=True))


async def agreement(w, *, kind='mixed', ttl=3600, legacy=False):
    s = await setup(w, kind=kind)
    async with w['session']() as db, db.begin():
        s.control = await _second(db, w)
    p = await committed(s, await run(s, offer, ttl=ttl, legacy=legacy), legacy=legacy)
    return s, p


def intent(s, p):
    return dict(order_id=p.accepted_order_id, wholesaler=UUID(s.w['wid']),
                retailer=UUID(s.w['rid']), actor=UUID(s.w['actor']),
                proposal_id=p.id, version=p.version, digest=p.digest)


async def confirm(db, s, p, **changes):
    return await OrderCommandService(db).confirm_negotiated_draft(**(intent(s, p) | changes))


async def refused(task, code):
    with pytest.raises(HTTPException) as e:
        await task
    assert e.value.detail['code'] == code


async def reject(s, p, code, **changes):
    before = await state(s)
    async with s.w['session']() as db, db.begin():
        with _trace((await db.connection()).sync_connection) as sql:
            await refused(confirm(db, s, p, **changes), code)
        assert not db.info.get('pending_pack_confirmations')
    after = await state(s)
    record('refusal', order=p.accepted_order_id, code=code, before=before, after=after, sql=sql)
    assert before == after
    assert not any(q.startswith(('update ', 'insert ', 'delete ')) for q in sql)


async def checked(db, s, p, *, active=True, pending=0):
    facts = await _facts(db, s.w, p.accepted_order_id)
    order = await db.get(Order, p.accepted_order_id, populate_existing=True)
    amount = Decimal(p.payload['total'])
    assert facts['amount'] == amount and facts['currency'] == s.w['currency']
    assert facts['status'] == 'confirmed'
    assert facts['binding'] == ('active' if active else 'inactive', amount)
    assert facts['holds'] == [(amount, amount, 'active', UUID(s.w['actor']))]
    assert set(facts['reservations']) == {
        (k, qty, pending if k == s.b else 0, 'reserved') for k, qty in s.pairs
    }
    assert order.quote_seen == order.quote_resolved
    assert order.quote_seen['lines'] == p.payload['lines']
    assert order.quote_seen['negotiation']['digest'] == p.digest
    assert len(order.items) == len(s.pairs)
    assert {i.sellable_unit_id: (i.quantity, i.unit_price, i.subtotal) for i in order.items} == {
        k: (n, Decimal(s.prices[k]), n * Decimal(s.prices[k])) for k, n in s.pairs
    }
    record('confirmed', order=order.id, customer=s.w['rid'], merchant=s.w['wid'],
           lines=order.quote_seen['lines'], version=p.version, digest=p.digest, facts=facts)
    return facts


async def succeed(s, p, *, pending=0):
    before = await state(s)
    async with s.w['session']() as db, db.begin():
        writer = await _pid(db)
        with _trace((await db.connection()).sync_connection) as sql:
            result = await confirm(db, s, p)
        assert not result.notification_intents
        assert before == await state(s)
    assert [n.event for n in result.notification_intents] == ['order_confirmed']
    await db.bind.dispose()
    async with s.w['session']() as reader:
        pid = await _pid(reader)
        assert pid != writer
        after = await _rows(reader)
        record('commit', order=p.accepted_order_id, before=before, after=after,
               writer=writer, reader=pid, sql=sql)
        _delta(before, after, *SUCCESS)
        assert set(k for k in before['orders'] if before['orders'][k] != after['orders'][k]) == {
            str(p.accepted_order_id)
        }
        assert not any('retailer_prices' in q for q in sql)
        return await checked(reader, s, p, pending=pending)


@pytest.mark.parametrize('world,change', [('KE', 'base'), ('UG', 'base'), ('KE', 'customer')], indirect=['world'])
async def test_catalog_does_not_reprice(world, change):
    s, p = await agreement(world)
    async with world['session']() as db, db.begin():
        if change == 'base':
            await _base(db, world, s.c, 132, 0)
        else:
            await set_price(db, UUID(world['rid']), s.c, Decimal(132))
    async with world['session']() as db:
        q = await build_quote(db, **s.customer, operation='client-create',
                              items=[dict(sellable_unit_id=k, quantity=n) for k, n in s.pairs])
        assert Decimal(q['total']) == 162
        assert p.payload['total'] == ('135' if world['currency'] == 'UGX' else '135.00')
        assert [Decimal(s.prices[k]) for k, _ in s.pairs] == [108, 9]
        record('prices', order=p.accepted_order_id, current=q['total'], change=change,
               agreed=p.payload['total'], currency=world['currency'])
    facts = await succeed(s, p)
    assert facts['stock'][str(s.c)] == (20, 1) and facts['stock'][str(s.b)] == (10, 3)


@pytest.mark.parametrize('kind', ['case', 'plain', 'historic_plain', 'historic_pack', 'mixed', 'multi'])
async def test_applicable_policy(world, kind):
    legacy = kind.startswith('historic')
    selected = {'historic_plain': 'plain', 'historic_pack': 'mixed'}.get(kind, kind)
    s, p = await agreement(world, kind=selected, legacy=legacy)
    if kind == 'historic_pack':
        await reject(s, p, 'NEGOTIATION_BASIS_MISSING')
        return
    await policy(s, BAN, 1)
    if selected in ('mixed', 'multi'):
        await reject(s, p, 'BOTTLE_SALE_DISABLED')
    else:
        await succeed(s, p)


async def test_reopened_requires_new_consent(world):
    s, p = await agreement(world)
    assert bottle(p)['policy_revision'] == 1
    await policy(s, BAN, 1)
    await policy(s, ALLOW, 2)
    await reject(s, p, 'NEGOTIATION_REPROPOSE_REQUIRED')
    s.oid, s.key = p.accepted_order_id, uuid4().hex
    fresh = await committed(s, await run(s, offer))
    assert fresh.id != p.id and fresh.payload['lines'] == p.payload['lines']
    assert bottle(fresh)['policy_revision'] == 3
    await succeed(s, fresh)
    await reject(s, p, 'ORDER_NOT_DRAFT')


@pytest.mark.parametrize('field', ['quote_seen', 'quote_resolved', 'line'])
async def test_damaged_consent(world, field):
    s, p = await agreement(world)
    async with world['session']() as db, db.begin():
        if field == 'line':
            stmt = "UPDATE order_items SET display_label_snapshot='invalid' WHERE order_id=:id"
        else:
            stmt = f"UPDATE orders SET {field}={field} - 's3_pack_basis' WHERE id=:id"
        await db.execute(text(stmt), dict(id=p.accepted_order_id))
    await reject(s, p, 'NEGOTIATION_INTEGRITY')


async def test_exact_merchant_intent(world, other_world):
    s, p = await agreement(world)
    other = await setup(world)
    q = await committed(other, await run(other, offer))
    assert q.payload['total'] == p.payload['total'] and q.id != p.id
    await reject(s, p, 'NEGOTIATION_CONSENT_REQUIRED', proposal_id=q.id)
    await reject(s, p, 'NEGOTIATION_INTENT_CONFLICT', digest=q.digest)
    await reject(s, p, 'NEGOTIATION_INTENT_CONFLICT', version=p.version + 1)
    await reject(s, p, 'NEGOTIATION_INTENT_CONFLICT', version=True)
    await reject(s, p, 'ORDER_NOT_FOUND', retailer=s.control)
    await reject(s, p, 'NEGOTIATION_CONTEXT_CHANGED', wholesaler=UUID(other_world['wid']))
    await reject(s, p, 'PERMISSION_DENIED', actor=UUID(world['customer']))
    await succeed(s, p)
    await reject(s, p, 'ORDER_NOT_DRAFT')


@pytest.mark.parametrize('boxes', [1, 2])
async def test_joint_capacity(world, boxes):
    s, p = await agreement(world)
    async with world['session']() as db, db.begin():
        await db.execute(text('UPDATE inventory_stocks SET quantity_on_hand=CASE '
                              'WHEN sku_id=:c THEN :n ELSE 0 END WHERE sku_id IN (:c,:b)'),
                         dict(c=s.c, b=s.b, n=boxes))
    if boxes == 1:
        await reject(s, p, 'INSUFFICIENT_AVAILABLE_STOCK')
    else:
        facts = await succeed(s, p, pending=3)
        assert facts['stock'][str(s.c)] == (2, 1)
        assert facts['stock'][str(s.b)] == (0, 0)


async def gate_binding(db, w):
    return await db.scalar(text('SELECT id FROM public.wholesaler_retailer_bindings '
                                'WHERE wholesaler_id=:w AND retailer_id=:r FOR NO KEY UPDATE'),
                           dict(w=UUID(w['wid']), r=UUID(w['rid'])))


async def reach_deadline(reader, p):
    async with asyncio.timeout(18):
        while await authoritative_now(reader) < p.expires_at:
            await asyncio.sleep(.02)


def check_lock_order(sql, *, expired):
    def index(*parts):
        return next(i for i, q in enumerate(sql) if all(k in q for k in parts))

    locks = [index(name, mode) for name, mode in [
        ('staff_authority', 'for share'), ('from orders', 'for update'),
        ('order_negotiation_proposals', 'for update'), ('from order_items', 'for update'),
        ('from skus', 'for update'), ('catalog_products', 'for no key update'),
        ('from inventory_stocks', 'for update'), (BIND, 'for no key update'),
    ]]
    assert locks == sorted(set(locks))
    relation = locks[-1]
    clock = max(i for i, q in enumerate(sql) if 'clock_timestamp()' in q)
    for marker in ('staff_authority', 'pricing_policy_revision', 'from orders', 'from inventory_pack_groups'):
        assert any(marker in q for q in sql[relation+1:clock])
    assert not any(any(key in q for key in ('for share', 'for update', 'for no key update', 'advisory'))
                   for q in sql[relation+1:])
    writes = [i for i, q in enumerate(sql) if q.startswith(('insert ', 'update ', 'delete '))]
    if expired:
        assert not writes
    else:
        assert relation < clock < min(writes)
        assert index('update ' + BIND, 'outstanding_balance', "status = 'active'") > clock


@pytest.mark.parametrize('expire_in_wait', [True, False])
async def test_decision_boundary(world, expire_in_wait):
    s, p = await agreement(world, ttl=9)
    before = await state(s)
    async with world['session']() as a, world['session']() as b, world['session']() as observer:
        ap, bp = await _pid(a), await _pid(b)
        assert await gate_binding(a, world)
        with _trace((await b.connection()).sync_connection) as sql:
            t = asyncio.create_task(confirm(b, s, p))
            try:
                start = await wait_edge(observer, ap, bp, t, BIND)
                assert start < p.expires_at and await _rows(observer) == before
                if expire_in_wait:
                    await reach_deadline(observer, p)
                blocked = await wait_edge(observer, ap, bp, t, BIND)
                assert (blocked >= p.expires_at) == expire_in_wait
                await a.rollback()
                released = await authoritative_now(observer)
                try:
                    result = await t
                except HTTPException as err:
                    code = err.detail['code']
                else:
                    code = 'confirmed'
                    assert not result.notification_intents
                returned = await authoritative_now(observer)
                assert before == await _rows(observer)
                if not expire_in_wait:
                    assert returned < p.expires_at
                    await reach_deadline(observer, p)
                committing = await authoritative_now(observer)
                await b.commit()
            finally:
                await a.rollback()
                await _finish(t)
        assert committing >= p.expires_at
        after = await _rows(observer)
        record('deadline', order=p.accepted_order_id, start=start, blocked=blocked, released=released,
               deadline=p.expires_at, returned=returned, committing=committing,
               outer_end=await authoritative_now(observer), code=code, sql=sql, before=before, after=after)
        assert code == ('NEGOTIATION_EXPIRED' if expire_in_wait else 'confirmed'), 'S3_PACK_FINAL_DEADLINE'
        check_lock_order(sql, expired=expire_in_wait)
        if expire_in_wait:
            assert after == before and not b.info.get('pending_pack_confirmations')
        else:
            assert len(result.notification_intents) == 1
            await checked(observer, s, p)
            await reject(s, p, 'ORDER_NOT_DRAFT')


@pytest.mark.parametrize('first', ['policy', 'mapping', 'revocation', 'confirm_policy'])
async def test_authority_at_wait(world, first):
    s, p = await agreement(world)
    w = world
    changes = {}
    if first == 'revocation':
        actor, _, _ = await _pack_warehouse_user(w)
        changes['actor'] = actor
        async with w['session']() as db, db.begin():
            service = StaffManagementService(db, w['wid'], w['schema'])
            old = next(t for t in await service.templates(w['actor']) if t['key'] == 'warehouse')
            codes = set(old['permission_codes']) | {'orders:confirm'}
            updated = await service.edit_template(w['actor'], 'warehouse', sorted(codes), old['version'])
            version = next(t['version'] for t in updated if t['key'] == 'warehouse')
    before = await state(s)
    async with w['session']() as a, w['session']() as b, w['session']() as reader:
        ap, bp = await _pid(a), await _pid(b)
        if first == 'revocation':
            manager = StaffManagementService(a, w['wid'], w['schema'])
            await manager.edit_template(w['actor'], 'warehouse', sorted(codes - {'orders:confirm'}), version)
            code, lock = 'PERMISSION_DENIED', 'staff_authority'
        elif first == 'mapping':
            # Exercise the existing DB mapping writer, not a public invitation or reset.
            bid = await gate_binding(a, w)
            await RetailerProvisioningService(a)._set_binding_tenant_user(bid, UUID(w['actor']))
            code, lock = 'NEGOTIATION_CONTEXT_CHANGED', BIND
        elif first == 'policy':
            await _policy(a, w, s.g, BAN, 1)
            code, lock = 'BOTTLE_SALE_DISABLED', 'skus'
        else:
            result = await confirm(a, s, p)
            assert not result.notification_intents
            code, lock = 'confirmed', 'skus'
        task = asyncio.create_task(_policy(b, w, s.g, BAN, 1) if first == 'confirm_policy'
                                   else confirm(b, s, p, **changes))
        try:
            waited = await wait_edge(reader, ap, bp, task, lock)
            assert before == await _rows(reader)
            await a.commit()
            released = await authoritative_now(reader)
            if first == 'confirm_policy':
                await task
                assert len(result.notification_intents) == 1
            else:
                await refused(task, code)
            await b.commit()
        finally:
            await a.rollback()
            await _finish(task)
        after = await _rows(reader)
        if first == 'confirm_policy':
            await checked(reader, s, p)
            _delta(before, after, *SUCCESS)
        else:
            _delta(before, after, *([BIND] if first == 'mapping' else []))
        if 'policy' in first:
            row = (await reader.execute(text('SELECT bottle_pricing_mode,pricing_policy_revision '
                                             'FROM inventory_pack_groups WHERE id=:g'), dict(g=s.g))).one()
            assert tuple(row) == (BAN.value, 2)
        record('authority', first=first, code=code, before=before, after=after,
               waited=waited, released=released, end=await authoritative_now(reader))


@pytest.mark.parametrize('first', ['unbind', 'confirm'])
async def test_http_unbind(world, r1_client, first):
    s, p = await agreement(world)
    before = await state(s)
    started = asyncio.get_running_loop().create_future()
    async with world['session']() as gate, world['session']() as db, world['session']() as reader:
        writer = await _pid(db)
        if first == 'unbind':
            holder = await _pid(gate)
            assert await gate_binding(gate, world)
        else:
            result = await confirm(db, s, p)
            assert not result.notification_intents
            holder = writer
        http = asyncio.create_task(_deactivate(r1_client, world, started))
        task = None
        try:
            hp = await asyncio.wait_for(started, 15)
            await wait_edge(reader, holder, hp, http, BIND)
            if first == 'unbind':
                task = asyncio.create_task(confirm(db, s, p))
                await wait_edge(reader, hp, writer, task, BIND)
                await gate.rollback()
                await http
                await refused(task, 'BINDING_NOT_FOUND')
                await db.commit()
                assert (await _facts(reader, world, p.accepted_order_id))['binding'] == ('inactive', 0)
                _delta(before, await _rows(reader), BIND)
            else:
                assert before == await _rows(reader)
                await db.commit()
                await http
                assert len(result.notification_intents) == 1
                await checked(reader, s, p, active=False)
            record('unbind', first=first, before=before, after=await _rows(reader), http=hp,
                   writer=writer, end=await authoritative_now(reader))
        finally:
            await gate.rollback()
            await db.rollback()
            await _finish(http)
            if task:
                await _finish(task)


@pytest.mark.parametrize('race', ['double', 'confirm_cancel', 'cancel_confirm'])
async def test_serialize_successor(world, race):
    s, p = await agreement(world)
    before = await state(s)

    async def cancel(db):
        return await OrderCommandService(db).cancel_order(p.accepted_order_id, updated_by=world['actor'])

    async with world['session']() as a, world['session']() as b, world['session']() as reader:
        ap, bp = await _pid(a), await _pid(b)
        first = await cancel(a) if race == 'cancel_confirm' else await confirm(a, s, p)
        assert not first.notification_intents
        task = asyncio.create_task(cancel(b) if race == 'confirm_cancel' else confirm(b, s, p))
        try:
            await wait_edge(reader, ap, bp, task, 'from orders')
            assert before == await _rows(reader)
            await a.commit()
            released = await authoritative_now(reader)
            assert len(first.notification_intents) == int(race != 'cancel_confirm')
            if race == 'confirm_cancel':
                assert not (await task).notification_intents
            else:
                await refused(task, 'ORDER_NOT_DRAFT')
            await b.commit()
            assert not b.info.get('pending_pack_confirmations')
        finally:
            await a.rollback()
            await _finish(task)
        facts = await _facts(reader, world, p.accepted_order_id)
        after = await _rows(reader)
        record('race', race=race, data=facts, before=before, after=after, released=released,
               end=await authoritative_now(reader))
        if race == 'double':
            await checked(reader, s, p)
        else:
            assert facts['status'] == 'cancelled' and facts['binding'] == ('active', 0)
            assert all(r == 0 for _, r in facts['stock'].values())
            if race == 'cancel_confirm':
                _delta(before, after, 'orders')
            else:
                assert facts['holds'] == [(135, 0, 'released', UUID(world['actor']))]
                assert len(facts['reservations']) == 2
                assert all(row[3] == 'released' for row in facts['reservations'])
    await reject(s, p, 'ORDER_NOT_DRAFT')


class Interrupted(Exception):
    pass


@pytest.mark.parametrize('point', ['reserved', 'credit', 'commit'])
async def test_savepoint_or_outer_failure(world, point):
    s, p = await agreement(world)
    before = await state(s)
    reached = []
    async with world['session']() as db, world['session']() as reader:
        writer, observer = await _pid(db), await _pid(reader)
        assert writer != observer
        service = OrderCommandService(db)

        async def witness():
            internal, external = await _rows(db), await _rows(reader)
            assert external == before
            _delta(before, internal, *(
                ('inventory_reservations', 'inventory_stocks') if point == 'reserved' else SUCCESS
            ))
            record('fault', point=point, writer=writer, observer=observer, before=before,
                   internal=internal, external=external)
            reached.append(point)

        sqlstate = None
        if point == 'commit':
            result = await service.confirm_negotiated_draft(**intent(s, p))
            assert not result.notification_intents
            await witness()
            await db.execute(text('DECLARE s3_fault CURSOR WITH HOLD FOR '
                                  'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))
            with pytest.raises(DBAPIError) as exc:
                await db.commit()
            sqlstate = exc.value.orig.sqlstate
            assert sqlstate == '22012'
            await db.rollback()
            assert not result.notification_intents
        else:
            name = '_reserve_inventory' if point == 'reserved' else '_open_credit_hold'
            original = getattr(service, name)

            async def interrupt(*args, **kwargs):
                await original(*args, **kwargs)
                await witness()
                raise Interrupted(point)

            setattr(service, name, interrupt)
            with pytest.raises(Interrupted):
                await service.confirm_negotiated_draft(**intent(s, p))
            assert before == await _rows(db)
            await db.commit()
        assert reached == [point] and not db.info.get('pending_pack_confirmations')
    await db.bind.dispose()
    after = await state(s)
    record('rollback', point=point, before=before, after=after, sqlstate=sqlstate)
    assert after == before
    await succeed(s, p)
    await reject(s, p, 'ORDER_NOT_DRAFT')


async def test_same_retailer_separate_merchants(world, other_world):
    a, pa = await agreement(world)
    # Add the same public retailer to a different real tenant. Keep its original
    # retailer as the second, zero-balance control in that tenant.
    w = dict(other_world, rid=world['rid'])
    async with w['session']() as db, db.begin():
        await db.execute(text('UPDATE public.wholesaler_retailer_bindings SET tenant_user_id=NULL '
                              'WHERE wholesaler_id=:w AND retailer_id=:r'),
                         dict(w=UUID(w['wid']), r=UUID(other_world['rid'])))
        await db.execute(text('INSERT INTO public.wholesaler_retailer_bindings '
                              '(wholesaler_id,retailer_id,tenant_user_id,status,outstanding_balance) '
                              "VALUES(:w,:r,:u,'active',0)"),
                         dict(w=UUID(w['wid']), r=UUID(w['rid']), u=UUID(w['customer'])))
    b = await setup(w)
    b.prices[b.c] = '115'
    pb = await committed(b, await run(b, offer))
    assert a.w['rid'] == b.w['rid'] and a.w['wid'] != b.w['wid']
    assert pa.decided_by != pb.decided_by and a.c != b.c and a.g != b.g
    await reject(a, pa, 'NEGOTIATION_CONTEXT_CHANGED', wholesaler=UUID(w['wid']))
    await reject(b, pb, 'USER_INACTIVE', actor=UUID(world['actor']))
    a_before = await state(a)
    await policy(b, BAN, 1)
    await reject(b, pb, 'BOTTLE_SALE_DISABLED')
    assert a_before == await state(a)
    b_before = await state(b)
    fa = await succeed(a, pa)
    assert fa['binding'] == ('active', 135) and b_before == await state(b)
    a_after = await state(a)
    await policy(b, ALLOW, 2)
    b.oid, b.key = pb.accepted_order_id, uuid4().hex
    fresh = await committed(b, await run(b, offer))
    fb = await succeed(b, fresh)
    assert fb['binding'] == ('active', 142) and await state(a) == a_after
    record('isolation', retailer=w['rid'], first=world['wid'], second=w['wid'],
           first_order=pa.accepted_order_id, second_order=fresh.accepted_order_id,
           first_balance=fa['binding'], second_balance=fb['binding'])
