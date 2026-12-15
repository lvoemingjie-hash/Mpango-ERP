"""R9D-2. Real PG16, native HTTP deactivation and caller-owned transactions."""
import asyncio
from decimal import Decimal
from hashlib import sha256
import json
from time import monotonic_ns
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from repositories.pricing_repository import set_price
from schemas.reorder import ReorderSelection
from services import pack_quote_signature as wire
from services import pricing_quote_service as s1
from services.order_command_service import OrderCommandService
from services.pack_inventory import find_groups, pack_stocks
from services.pack_order_snapshot import Cart
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_http import headers
from tests.s1_pricing_quote.test_pack_confirmation_guard import _save, _scope, _trace
from tests.s1_pricing_quote.test_pack_draft_service import _stock
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _base, _policy

pytestmark = pytest.mark.asyncio


def _log(kind, **data):
    print("R9D2", json.dumps(dict(kind=kind, time_ns=monotonic_ns(), **data), default=str, sort_keys=True))


async def _pid(db):
    return await db.scalar(text("SELECT pg_backend_pid()"))


async def _rows(db):
    """Full-row digests keyed by persistent identity, including both JSONB snapshots."""
    result = {}
    for table in ('orders', 'order_items', 'inventory_stocks', 'inventory_reservations',
                  'inventory_pack_splits', 'inventory_movements', 'order_credit_holds',
                  'ledger_entries', 'payments', 'order_negotiation_proposals',
                  'public.wholesaler_retailer_bindings'):
        clause = ' WHERE wholesaler_id=:w' if table.startswith('public.') else ''
        rows = await db.execute(text(f'SELECT id,to_jsonb(t)::text FROM {table} t' + clause),
                                dict(w=UUID(db.info['tenant_id'])))
        result[table] = {str(k): sha256(v.encode()).hexdigest() for k, v in rows}
    return result


async def _snapshot(w):
    async with w['session']() as db:
        return await _rows(db)


async def _second(db, w):
    rid = uuid4()
    await db.execute(text("INSERT INTO public.retailers(id,phone,name) VALUES(:id,:p,'Control')"),
                     dict(id=rid, p='+256' + str(rid.int)[:12]))
    await db.execute(text("""INSERT INTO public.wholesaler_retailer_bindings
        (wholesaler_id,retailer_id,status,outstanding_balance) VALUES(:w,:r,'active',0)"""),
                     dict(w=UUID(w['wid']), r=rid))
    return rid


async def _setup(w, boxes=2):
    async with w['session']() as db, db.begin():
        c, b, group = await _stock(db, w)
        await db.execute(text('UPDATE inventory_stocks SET quantity_on_hand=:q WHERE sku_id=:c'),
                         dict(q=boxes, c=c))
        other = await _second(db, w)
    return c, b, group, other


async def _anchor(w):
    c, b, _, _ = await _setup(w)
    oid, view = await _save(w, [(c, 1), (b, 3)])
    assert view['total'] == ('150.00' if w['currency'] == 'KES' else '150')
    return oid, c, b, view


async def _balance(db, w):
    rows = (await db.execute(text("""SELECT retailer_id,status,outstanding_balance
        FROM public.wholesaler_retailer_bindings WHERE wholesaler_id=:w"""),
                             dict(w=UUID(w['wid'])))).all()
    assert len(rows) == 2
    data = {str(i): (s, v) for i, s, v in rows}
    current = data.pop(w['rid'])
    assert list(data.values()) == [('active', 0)]
    return current


async def _facts(db, w, oid):
    state, amount, currency, evidence = (await db.execute(text("""
        SELECT status,total_amount,currency_snapshot,
               (to_jsonb(o)-ARRAY['updated_at','updated_by','status'])::text
        FROM orders o WHERE id=:oid"""), dict(oid=oid))).one()
    res = (await db.execute(text("""SELECT sku_id,quantity,pending_split,status FROM inventory_reservations
        WHERE order_id=:oid ORDER BY sku_id"""), dict(oid=oid))).all()
    holds = (await db.execute(text("""SELECT amount,remaining_amount,status,created_by
        FROM order_credit_holds WHERE order_id=:oid"""), dict(oid=oid))).all()
    stock = (await db.execute(text('SELECT sku_id,quantity_on_hand,quantity_reserved FROM inventory_stocks'))).all()
    return dict(status=state, amount=amount, currency=currency, terms=sha256(evidence.encode()).hexdigest(),
                stock={str(i): (q, r) for i, q, r in stock}, reservations=[tuple(r) for r in res],
                holds=[tuple(r) for r in holds], binding=await _balance(db, w))


async def _anchor_result(db, w, oid, c, b, *, active=True):
    data = await _facts(db, w, oid)
    assert data['status'] == 'confirmed' and data['amount'] == 150 and data['currency'] == w['currency']
    assert data['stock'][str(c)] == (2, 1) and data['stock'][str(b)] == (0, 0)
    assert len(data['reservations']) == 2
    assert set(data['reservations']) == {(c, 1, 0, 'reserved'), (b, 3, 3, 'reserved')}
    assert data['holds'] == [(150, 150, 'active', UUID(w['actor']))]
    assert data['binding'] == ('active' if active else 'inactive', 150)
    view = (await pack_stocks(db, await find_groups(db, [c])))[c]
    assert view.pending == 3 and view.sale_capacity(c) == 0
    _log('anchor', order=oid, sealed=c, bottle=b, sealed_available=view.sale_capacity(c), data=data)
    return data


def _delta(before, after, *tables):
    assert {k for k in before if before[k] != after[k]} == set(tables)


BIND = 'public.wholesaler_retailer_bindings'
SUCCESS = ('orders', 'inventory_stocks', 'inventory_reservations', 'order_credit_holds', BIND)


async def _confirm(db, w, oid, **changes):
    return await OrderCommandService(db).confirm_saved_draft(**dict(_scope(w, oid), **changes))


async def _success(w, oid):
    async with w['session']() as db, w['session']() as observer:
        before = await _rows(observer)
        old = await _facts(observer, w, oid)
        async with db.begin():
            writer = await _pid(db)
            assert writer != await _pid(observer)
            with _trace((await db.connection()).sync_connection) as sql:
                result = await _confirm(db, w, oid)
            assert result.notification_intents == [] and await _rows(observer) == before
            assert sum('from inventory_stocks' in q and 'for update' in q for q in sql) == 1
            assert sum('retailer_prices' in q for q in sql) == 1
        assert [i.event for i in result.notification_intents] == ['order_confirmed']
        assert result.notification_intents[0].order_id == oid
        await db.bind.dispose()
        async with w['session']() as reader:
            reader_pid = await _pid(reader)
            assert reader_pid != writer
            saved = await _facts(reader, w, oid)
            after = await _rows(reader)
        assert saved['status'] == 'confirmed' and saved['terms'] == old['terms']
        assert saved['holds'] == [(old['amount'], old['amount'], 'active', UUID(w['actor']))]
        assert saved['binding'] == ('active', old['binding'][1] + old['amount'])
        assert saved['currency'] == w['currency'] and saved['reservations']
        assert all(saved['stock'][i][0] == q for i, (q, _) in old['stock'].items())
        _delta(before, after, *[k for k in SUCCESS if k != 'inventory_stocks'
                               or before[k] != after[k]])
        assert set(after['orders']) == set(before['orders'])
        assert [i for i in before['orders'] if before['orders'][i] != after['orders'][i]] == [str(oid)]
        _log('committed', order=oid, writer=writer, reader=reader_pid, before=before, after=after,
             original=old, saved=saved, sql=sql, intents=len(result.notification_intents))


async def _reject(w, oid, expected, **changes):
    before = await _snapshot(w)
    async with w['session']() as db:
        with pytest.raises(HTTPException) as error:
            async with db.begin():
                await _confirm(db, w, oid, **changes)
        assert error.value.detail['code'] == expected and not db.info.get('pending_pack_confirmations')
    after = await _snapshot(w)
    _log('refused', order=oid, code=expected, before=before, after=after)
    assert before == after


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_anchor_after_quote_expiry(world, monkeypatch):
    w = world
    oid, c, b, view = await _anchor(w)
    late = SimpleNamespace(time=lambda: view['expires_at'] + 3600)
    monkeypatch.setattr(wire, 'time', late)
    monkeypatch.setattr(s1, 'time', late)
    _log('time', order=oid, now=late.time(), expires=view['expires_at'])
    await _success(w, oid)
    async with w['session']() as reader:
        await _anchor_result(reader, w, oid, c, b)
    await _reject(w, oid, 'ORDER_NOT_DRAFT')


async def _wait(observer, holder, waiter, task, table):
    watcher = await _pid(observer)
    assert len({watcher, holder, waiter}) == 3
    async with asyncio.timeout(20):
        while True:
            blockers = await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=waiter))
            if holder in blockers:
                break
            if task.done():
                task.result()
                pytest.fail('Expected business lock was not observed')
            await asyncio.sleep(.01)
        await observer.execute(text('SELECT pg_stat_clear_snapshot()'))
        sql = await observer.scalar(text('SELECT query FROM pg_stat_activity WHERE pid=:p'), dict(p=waiter))
        sql = ' '.join(sql.lower().split())
        assert table in sql and ('for update' in sql or sql.startswith('update '))
        assert not await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=holder))
        assert not task.done()
        _log('edge', table=table, holder=holder, waiter=waiter, observer=watcher,
             pg_blocking_pids=blockers, sql=sql)


async def _deactivate(http, w, started):
    # Observe the actual HTTP transaction, without collecting headers or binds.
    def capture(conn, cursor, sql, *args):
        template = ' '.join(sql.lower().split())
        if (template.startswith('update ') and 'wholesaler_retailer_bindings' in template
                and 'status=' in template.replace(' ', '')):
            pid = conn.connection.driver_connection.get_server_pid()
            _log('deactivate_update', pid=pid, sql=template)
            started.set_result(pid)

    event.listen(Engine, 'before_cursor_execute', capture)
    try:
        path = f"/api/v1/retailers/{w['rid']}/deactivate"
        response = await http.post(path, headers=headers(w))
        _log('deactivate_response', status=response.status_code, path=path)
        assert response.status_code == 200
        assert response.json()['data']['status'] == 'inactive'
        assert started.done()
        return started.result()
    finally:
        event.remove(Engine, 'before_cursor_execute', capture)


async def _finish(task):
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('point', ['stock', 'before_credit', 'after_credit_commit', 'after_credit_rollback'])
async def test_deactivation_decision(world, r1_client, point):
    w = world
    oid, c, b, _ = await _anchor(w)
    before = await _snapshot(w)
    started = asyncio.get_running_loop().create_future()
    async with w['session']() as db, w['session']() as observer:
        pid, watcher = await _pid(db), await _pid(observer)
        service = OrderCommandService(db)
        _log('start', point=point, order=oid, checker=pid, observer=watcher, before=before)

        async def deactivate_first():
            http_pid = await _deactivate(r1_client, w, started)
            assert len({pid, watcher, http_pid}) == 3
            async with w['session']() as reader:
                assert await _balance(reader, w) == ('inactive', 0)
                _delta(before, await _rows(reader), BIND)
                _log('deactivation_visible', reader=await _pid(reader), writer=http_pid, order=oid)

        async def losing_confirmation(expected):
            with _trace((await db.connection()).sync_connection) as sql:
                with pytest.raises(HTTPException) as err:
                    await service.confirm_saved_draft(**_scope(w, oid))
            assert err.value.detail['code'] == expected
            assert not db.info.get('pending_pack_confirmations')
            await db.rollback()
            _log('confirmation_rolled_back', point=point, code=expected, pid=pid, sql=sql)
            if point == 'before_credit':
                assert any('update public.wholesaler_retailer_bindings' in s for s in sql)
            else:
                assert not any(s.startswith(('insert ', 'update ')) for s in sql)

        if point == 'stock':
            async with w['session']() as gate:
                holder = await _pid(gate)
                await gate.execute(text('SELECT id FROM inventory_stocks WHERE sku_id=:c FOR UPDATE'), dict(c=c))
                task = asyncio.create_task(losing_confirmation('RETAILER_NOT_BOUND'))
                try:
                    await _wait(observer, holder, pid, task, 'inventory_stocks')
                    await deactivate_first()
                    assert not task.done()
                    await gate.commit()
                    await task
                finally:
                    await _finish(task)
        elif point == 'before_credit':
            original = service._open_credit_hold

            async def barrier(order, updated_by, *, actor):
                inside = await _facts(db, w, oid)
                assert inside['status'] == 'confirmed' and len(inside['reservations']) == 2
                assert not inside['holds'] and inside['binding'] == ('active', 0)
                assert await _rows(observer) == before
                _log('after_state_flush', order=oid, inside=inside, checker=pid)
                async with asyncio.timeout(20):
                    await deactivate_first()
                assert not await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=pid))
                _log('late_unbind_no_wait', checker=pid, other=started.result(), blockers=[])
                return await original(order, updated_by, actor=actor)

            service._open_credit_hold = barrier
            await losing_confirmation('BINDING_NOT_FOUND')
        else:
            result = await service.confirm_saved_draft(**_scope(w, oid))
            assert not result.notification_intents
            await _anchor_result(db, w, oid, c, b)
            assert await _rows(observer) == before
            task = asyncio.create_task(_deactivate(r1_client, w, started))
            try:
                done, _ = await asyncio.wait([started, task], timeout=20, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    task.result()
                    pytest.fail('Deactivation returned before binding release')
                assert started in done
                await _wait(observer, pid, started.result(), task, 'wholesaler_retailer_bindings')
                _log('release_binding', pid=pid, point=point)
                if point == 'after_credit_commit':
                    await db.commit()
                    assert len(result.notification_intents) == 1
                else:
                    await db.rollback()
                    assert not result.notification_intents
                _log('released', pid=pid, point=point)
                await task
            finally:
                await _finish(task)
    async with w['session']() as reader:
        after = await _rows(reader)
        saved = await _facts(reader, w, oid)
        _log('decision', order=oid, point=point, reader=await _pid(reader), saved=saved, after=after)
        if point == 'after_credit_commit':
            _delta(before, after, *SUCCESS)
            await _anchor_result(reader, w, oid, c, b, active=False)
        else:
            _delta(before, after, BIND)
            assert saved['binding'] == ('inactive', 0) and saved['status'] == 'draft'
            assert not saved['reservations'] and not saved['holds']


class _Fault(Exception):
    pass


@pytest.mark.parametrize('point', ['reservations', 'status', 'credit', 'commit'])
async def test_atomic_faults(world, point):
    w = world
    oid, c, b, _ = await _anchor(w)
    before = await _snapshot(w)
    visits = []
    async with w['session']() as db, w['session']() as observer:
        writer, reader = await _pid(db), await _pid(observer)
        assert writer != reader
        service = OrderCommandService(db)
        reserve, credit = service._reserve_inventory, service._open_credit_hold

        async def reached():
            own = await _facts(db, w, oid)
            private = await _rows(db)
            public = await _rows(observer)
            assert public == before
            assert len(own['reservations']) == 2 and own['stock'][str(c)] == (2, 1)
            assert own['status'] == ('draft' if point == 'reservations' else 'confirmed')
            effects = ['inventory_reservations', 'inventory_stocks']
            if point != 'reservations':
                effects.append('orders')
            if point in ('credit', 'commit'):
                effects.extend(['order_credit_holds', BIND])
                await _anchor_result(db, w, oid, c, b)
            else:
                assert own['holds'] == [] and own['binding'] == ('active', 0)
            _delta(before, private, *effects)
            visits.append(point)
            _log('fault', order=oid, point=point, writer=writer, observer=reader, before=before,
                 private=private, public=public, visible=own)
            if point != 'commit':
                raise _Fault()

        async def interrupt_reserve(*args, **kw):
            await reserve(*args, **kw)
            await reached()

        async def interrupt_credit(*args, **kw):
            if point == 'credit':
                await credit(*args, **kw)
            await reached()

        if point == 'reservations':
            service._reserve_inventory = interrupt_reserve
        elif point != 'commit':
            service._open_credit_hold = interrupt_credit

        state = None
        if point == 'commit':
            result = await service.confirm_saved_draft(**_scope(w, oid))
            assert not result.notification_intents
            await reached()
            # Server-side cursor evaluation at COMMIT, not a mock of commit().
            await db.execute(text('DECLARE break_commit CURSOR WITH HOLD FOR '
                                  'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))
            with pytest.raises(DBAPIError) as err:
                await db.commit()
            state = err.value.orig.sqlstate
            assert state == '22012'
            await db.rollback()
            assert not result.notification_intents
        else:
            with pytest.raises(_Fault):
                await service.confirm_saved_draft(**_scope(w, oid))
            assert await _rows(db) == before
            await db.commit()  # a caught exception cannot persist just the earlier flushes
        assert not db.info.get('pending_pack_confirmations') and visits == [point]
        assert await _rows(observer) == before
        await db.bind.dispose()
    after = await _snapshot(w)
    _log('fault_end', point=point, order=oid, after=after, sqlstate=state)
    assert after == before
    await _success(w, oid)
    await _reject(w, oid, 'ORDER_NOT_DRAFT')
    async with w['session']() as db:
        await _anchor_result(db, w, oid, c, b)


@pytest.mark.parametrize('mode', ['same', 'case_first', 'bottle_first', 'customer'])
async def test_parallel_confirmation(world, mode):
    w = world
    c, b, _, _ = await _setup(w, boxes=1)
    case, bottle = [(c, 1)], [(b, 3)]
    if mode == 'customer':
        # Different parents, SKUs and stocks: the first common write lock is the binding.
        async with w['session']() as db, db.begin():
            product = await db.scalar(text("INSERT INTO catalog_products(name,is_active) "
                                           "VALUES('Independent',true) RETURNING id"))
            sid = await db.scalar(text("""INSERT INTO skus
                (sku_code,name,unit,package_quantity,catalog_product_id,is_active,base_price)
                VALUES('FREE','Separate','piece',1,:product,true,55) RETURNING id"""), dict(product=product))
            await db.execute(text("INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:s,8)"),
                             dict(s=sid))
        second = [(sid, 2)]
    else:
        second = bottle
    first_lines, second_lines = (bottle, case) if mode == 'bottle_first' else (case, second)
    a, _ = await _save(w, first_lines)
    b_id = a if mode == 'same' else (await _save(w, second_lines))[0]
    before = await _snapshot(w)
    expected = {'same': 'ORDER_NOT_DRAFT', 'customer': 'confirmed'}.get(mode, 'INSUFFICIENT_AVAILABLE_STOCK')
    table = {'same': 'orders', 'customer': 'wholesaler_retailer_bindings'}.get(mode, 'skus')
    async with w['session']() as leader, w['session']() as follower, w['session']() as observer:
        holder, waiter = await _pid(leader), await _pid(follower)

        async def compete():
            try:
                result = await _confirm(follower, w, b_id)
            except HTTPException as exc:
                await follower.rollback()
                return exc.detail['code']
            assert not result.notification_intents
            await follower.commit()
            assert len(result.notification_intents) == 1
            return 'confirmed'

        one = await _confirm(leader, w, a)
        assert not one.notification_intents
        own = await _rows(leader)
        task = asyncio.create_task(compete())
        try:
            await _wait(observer, holder, waiter, task, table)
            assert await _rows(observer) == before
            _log('release', mode=mode, holder=holder, waiter=waiter)
            await leader.commit()
            assert len(one.notification_intents) == 1
            outcome = await task
            assert outcome == expected
        finally:
            await _finish(task)
    async with w['session']() as reader:
        after = await _rows(reader)
        left, right = await _facts(reader, w, a), await _facts(reader, w, b_id)
        _log('concurrent', mode=mode, orders=[a, b_id], first=left, second=right, result=outcome,
             before=before, first_private=own, after=after, holder=holder, waiter=waiter)
        assert left['status'] == 'confirmed' and len(left['holds']) == len(left['reservations']) == 1
        amount = 30 if mode == 'bottle_first' else 120
        assert left['holds'][0][:3] == (amount, amount, 'active')
        if mode == 'customer':
            assert right['status'] == 'confirmed' and len(right['holds']) == 1
            assert right['holds'][0][:3] == (110, 110, 'active')
            assert left['binding'] == ('active', 230)
            assert len(after['order_credit_holds']) == len(after['inventory_reservations']) == 2
            _delta(before, after, *SUCCESS)
        else:
            assert after == own and left['binding'] == ('active', amount)
            assert len(after['order_credit_holds']) == len(after['inventory_reservations']) == 1
            assert left['stock'][str(c)] == (1, int(mode != 'bottle_first'))
            assert left['stock'][str(b)] == (0, 0)
            assert left['reservations'][0][2] == (3 if mode == 'bottle_first' else 0)
            assert (await pack_stocks(reader, await find_groups(reader, [c])))[c].sale_capacity(c) == 0
            if a != b_id:
                assert right['status'] == 'draft' and not right['holds'] and not right['reservations']
                assert before['orders'][str(b_id)] == after['orders'][str(b_id)]
        for k in ('payments', 'ledger_entries', 'inventory_movements', 'inventory_pack_splits', 'order_items'):
            assert before[k] == after[k]


async def test_merchant_s1_and_retail_mixed_replacement_and_reorder(world):
    w = world
    c, b, _, _ = await _setup(w, boxes=4)
    plain = UUID(w['sku'])
    merchant, view = await _save(w, [(plain, 2)], client=False)
    assert view['signature_version'] == 'S1'
    await _success(w, merchant)
    mixed = [(b, 3), (plain, 1)]
    old, view = await _save(w, mixed)
    assert view['signature_version'] == 'P2'
    target, view = await _save(w, mixed, replaces=old)
    assert view['signature_version'] == 'P3'
    await _reject(w, old, 'ORDER_NOT_DRAFT')
    await _success(w, target)
    async with w['session']() as db:
        ids = (await db.scalars(text('SELECT id FROM order_items WHERE order_id=:o'), dict(o=target))).all()
    selections = tuple(ReorderSelection(source_item_id=str(i), action='keep') for i in ids)
    repeat, view = await _save(w, Cart(tuple(mixed), target, selections))
    assert view['signature_version'] == 'P2' and view['intent'] == 'reorder'
    await _success(w, repeat)
    async with w['session']() as db:
        assert (await _facts(db, w, old))['status'] == 'cancelled'
        assert await _balance(db, w) == ('active', 420)
        assert (await pack_stocks(db, await find_groups(db, [c])))[c].pending == 6


async def test_no_reorder_capacity(world):
    w = world
    c, _, _, _ = await _setup(w, boxes=1)
    origin, _ = await _save(w, [(c, 1)])
    await _success(w, origin)
    async with w['session']() as db:
        line = await db.scalar(text('SELECT id FROM order_items WHERE order_id=:o'), dict(o=origin))
    keep = ReorderSelection(source_item_id=str(line), action='keep')
    repeat, view = await _save(w, Cart(((c, 1),), origin, (keep,)))
    assert view['intent'] == 'reorder'
    await _reject(w, repeat, 'INSUFFICIENT_AVAILABLE_STOCK')


async def test_atomic_authority(world, other_world):
    w = world
    c, _, _, other = await _setup(w)
    oid, _ = await _save(w, [(c, 1)])
    await _reject(w, oid, 'PERMISSION_DENIED', actor=UUID(w['customer']))
    await _reject(w, oid, 'ORDER_NOT_FOUND', retailer=other)
    await _reject(w, oid, 'QUOTE_CONTEXT_CHANGED', wholesaler=UUID(other_world['wid']))
    await _reject(other_world, oid, 'ORDER_NOT_FOUND')
    async with w['session']() as db, db.begin():
        assert (await db.execute(text('DELETE FROM user_roles WHERE user_id=:u'),
                                 dict(u=UUID(w['actor'])))).rowcount
    await _reject(w, oid, 'PERMISSION_DENIED')


async def test_negotiated_is_excluded(r1_client, world):
    from tests.s3_negotiation.test_contract import decide, offer, original

    w = world
    source = await original(r1_client, w)
    proposal = await offer(r1_client, w, source)
    assert proposal.status_code == 201
    accepted = await decide(r1_client, w, source, proposal.json()['data'])
    assert accepted.status_code == 200
    await _reject(w, UUID(accepted.json()['data']['accepted_order_id']), 'NEGOTIATED_ORDER')


@pytest.mark.parametrize('reason', ['price', 'aba', 'other_customer', 'source', 'ban', 'policy_aba', 'snapshot'])
async def test_saved_consent_rechecked(world, reason):
    from tests.s1_pricing_quote.test_pack_price_resolver import _read

    w = world
    c, b, group, other = await _setup(w)
    oid, view = await _save(w, [(b, 3)])
    assert view['total'] == '30.00'
    async with w['session']() as db, db.begin():
        if reason == 'snapshot':
            assert (await db.execute(text("UPDATE orders SET quote_seen=quote_seen-'consent' WHERE id=:o"),
                                     dict(o=oid))).rowcount == 1
        elif reason in ('price', 'aba'):
            await _base(db, w, c, 132, 0)
            if reason == 'aba':
                await _base(db, w, c, 120, 1)
        elif reason == 'source':
            await _base(db, w, b, 10, 0)
        elif reason == 'other_customer':
            await set_price(db, other, c, Decimal(132), expected_revision=0)
            prices = []
            for rid in (UUID(w['rid']), other):
                resolved = await _read(db, w, [(b, 3)], rid=rid)
                prices.append(resolved.quote(actor_id=UUID(w['actor']), operation='merchant-create')['total'])
            assert prices == ['30.00', '33.00']
            _log('shared_revision', order=oid, prices=prices)
        else:
            await _policy(db, w, group, BAN, 1)
            if reason == 'policy_aba':
                await _policy(db, w, group, AUTO, 2)
    await _reject(w, oid, {'ban': 'BOTTLE_SALE_DISABLED', 'snapshot': 'ORDER_SNAPSHOT_INVALID'}.get(
        reason, 'DRAFT_REQUOTE_REQUIRED'))
