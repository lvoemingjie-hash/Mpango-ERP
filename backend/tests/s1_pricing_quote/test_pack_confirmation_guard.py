"""PG16: internal confirmation never issues consent, reserves or confirms."""
import asyncio
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
import json
import re
from time import monotonic_ns
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select, text

from models.order import Order
from models.sku import SKU
from repositories.pricing_repository import set_price
from schemas.reorder import ReorderSelection
from services import pack_quote_signature as wire
from services import pricing_quote_service as s1
from services.pack_confirmation_guard import check_draft_terms
from services.pack_order_snapshot import Cart
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_draft_service import _commit, _preview, _state, _stock
from tests.s1_pricing_quote.test_pack_order_snapshot import _buyer
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _base, _policy

pytestmark = pytest.mark.asyncio


def _log(kind, **values):
    print('R9D1', json.dumps(dict(kind=kind, **values), sort_keys=True, default=str))


def _scope(w, oid):
    return dict(wholesaler=UUID(w['wid']), actor=UUID(w['actor']), retailer=UUID(w['rid']), order_id=oid)


async def _save(w, pairs, *, client=True, replaces=None):
    cart = pairs if isinstance(pairs, Cart) else Cart(tuple(pairs))
    view = await _preview(w, cart, client, replaces)
    operation = 'client-reorder' if cart.source_order_id else 'client-create' if client else 'merchant-create'
    oid = await _commit(w, _buyer(w, operation), cart, view, replaces=replaces)
    # Do not re-use a writer backend or its identity map in the check.
    async with w['session']() as db:
        await db.bind.dispose()
    _log('draft', order=oid, operation=operation, signature=view['signature_version'],
         total=view['total'], currency=view['currency'], expires=view['expires_at'],
         lines=[(i['sku_id'], i['quantity'], i['unit_price'], i['source']) for i in view['lines']])
    return oid, view


async def _facts(db):
    facts = await _state(db)
    for table in ('skus', 'retailer_prices', 'inventory_pack_groups', 'order_negotiation_proposals'):
        value = await db.scalar(text(f'SELECT jsonb_agg(to_jsonb(t) ORDER BY id)::text FROM {table} t'))
        facts[table] = sha256((value or '[]').encode()).hexdigest()
    return facts


@contextmanager
def _trace(conn):
    statements = []

    def record(connection, cursor, sql, *args):
        # SQL templates only, never bind parameters or results.
        statements.append(' '.join(sql.lower().split()))

    event.listen(conn, 'before_cursor_execute', record)
    try:
        yield statements
    finally:
        event.remove(conn, 'before_cursor_execute', record)


async def _guard(db, scope, expected):
    pid = await db.scalar(text('SELECT pg_backend_pid()'))
    result = 'UNCHANGED'
    with _trace((await db.connection()).sync_connection) as sql:
        try:
            assert await check_draft_terms(db, **scope) is None
        except HTTPException as exc:
            result = exc.detail['code']
    _log('guard', order=scope['order_id'], pid=pid, expected=expected, result=result, sql=sql)
    assert result == expected
    assert db.in_transaction() and not (db.new or db.dirty or db.deleted)
    if str(scope['wholesaler']) != str(db.info['tenant_id']):
        assert result == 'QUOTE_CONTEXT_CHANGED' and not sql
    else:
        assert sql
    assert all(q.startswith(('select ', 'show ', 'with ')) for q in sql)
    assert not any(re.search(r'\b(insert|delete|merge|truncate|commit|rollback|update\s+\w+\s+set)\b', q)
                   for q in sql)
    if expected == 'UNCHANGED':
        inventory = next(i for i, q in enumerate(sql) if 'from inventory_stocks' in q and 'for update' in q)
        prices = [i for i, q in enumerate(sql) if 'retailer_prices' in q]
        assert len(prices) == 1 and inventory < prices[0]
    return result


async def _check(w, oid, expected='UNCHANGED', **changes):
    scope = dict(_scope(w, oid), **changes)
    async with w['session']() as observer, w['session']() as checker:
        before = await _facts(observer)
        pid = await observer.scalar(text('SELECT pg_backend_pid()'))
        async with checker.begin():
            assert pid != await checker.scalar(text('SELECT pg_backend_pid()'))
            await _guard(checker, scope, expected)
        after = await _facts(observer)
        _log('state', observer=pid, order=oid, expected=expected, before=before, after=after)
        assert before == after


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_saved_price_matrix(world, monkeypatch):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _stock(db, w)
    for step, amount in enumerate((150, 135, 144, 141)):
        async with w['session']() as db, db.begin():
            if step == 1:
                await set_price(db, UUID(w['rid']), c, Decimal(108))
            if step == 2:
                await _base(db, w, b, 12, 0)
            if step == 3:
                await set_price(db, UUID(w['rid']), b, Decimal(11))
        for client in (True, False):
            oid, view = await _save(w, [(c, 1), (b, 3)], client=client)
            assert view['total'] == str(amount) + ('.00' if w['currency'] == 'KES' else '')
            assert {(i['unit'], i['quantity']) for i in view['lines']} == {('box', 1), ('bottle', 3)}
            with monkeypatch.context() as patch:
                late = SimpleNamespace(time=lambda: view['expires_at'] + 3600)
                patch.setattr(wire, 'time', late)
                patch.setattr(s1, 'time', late)
                _log('clock', order=oid, now=late.time(), expires=view['expires_at'])
                await _check(w, oid)


@pytest.mark.parametrize('change', ['case', 'case_aba', 'explicit', 'ban', 'policy_aba', 'independent'])
async def test_bottle_terms(world, change):
    w = world
    async with w['session']() as db, db.begin():
        c, b, group = await _stock(db, w, bottle_price=10 if change == 'independent' else None)
    oid, view = await _save(w, [(b, 3)])
    assert view['total'] == '30.00'
    assert view['lines'][0]['source'] == ('BASE_PRICE' if change == 'independent' else 'DERIVED_BASE_CASE')
    await _check(w, oid)
    async with w['session']() as db, db.begin():
        if change in ('case', 'case_aba', 'independent'):
            await _base(db, w, c, 132, 0)
            if change == 'case_aba':
                await _base(db, w, c, 120, 1)
        elif change == 'explicit':
            await _base(db, w, b, 10, 0)
        else:
            await _policy(db, w, group, BAN, 1)
            if change == 'policy_aba':
                await _policy(db, w, group, AUTO, 2)
    _log('change', order=oid, scenario=change)
    await _check(w, oid, {'ban': 'BOTTLE_SALE_DISABLED', 'independent': 'UNCHANGED'}.get(
        change, 'DRAFT_REQUOTE_REQUIRED'))


async def test_s1_economic_terms_and_late_binding(world):
    from services.pack_operations import bind_case_and_bottle

    w, sid = world, UUID(world['sku'])
    oid, view = await _save(w, [(sid, 1)], client=False)
    assert view['signature_version'] == 'S1'
    await _check(w, oid)
    async with w['session']() as db, db.begin():
        await _base(db, w, sid, 100, 0)
    await _check(w, oid, 'DRAFT_REQUOTE_REQUIRED')
    async with w['session']() as db, db.begin():
        await _base(db, w, sid, 90, 1)
    await _check(w, oid)
    async with w['session']() as db, db.begin():
        b = await db.scalar(text("""
            INSERT INTO skus(sku_code,name,unit,package_quantity,catalog_product_id,is_active)
            VALUES ('LOOSE','Loose','bottle',1,:product,true) RETURNING id
        """), dict(product=UUID(w['product'])))
        await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:b,0)'), dict(b=b))
        await set_price(db, UUID(w['rid']), b, Decimal(7))
        await bind_case_and_bottle(db, UUID(w['product']), sid, b, UUID(w['actor']))
    await _check(w, oid, 'DRAFT_REQUOTE_REQUIRED')
    from tests.s1_pricing_quote.test_pack_order_snapshot import _reject
    with _reject('BASE_PRICE_REQUIRED'):
        await _preview(w, Cart(((b, 1),)), True)


async def test_replacement_and_reorder(world):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _stock(db, w)
    mixed = [(b, 3), (UUID(w['sku']), 1)]
    old, view = await _save(w, mixed)
    assert view['signature_version'] == 'P2'
    await _check(w, old)
    successor, view = await _save(w, mixed, replaces=old)
    assert view['signature_version'] == 'P3'
    await _check(w, old, 'ORDER_NOT_DRAFT')
    await _check(w, successor)
    async with w['session']() as db, db.begin():
        assert await db.scalar(text('SELECT status FROM orders WHERE id=:id'), dict(id=old)) == 'cancelled'
        ids = (await db.scalars(text('SELECT id FROM order_items WHERE order_id=:o'), dict(o=successor))).all()
        await db.execute(text('UPDATE inventory_stocks SET quantity_on_hand=0 WHERE sku_id=:sku'), dict(sku=c))
    repeat, view = await _save(w, Cart(tuple(mixed), successor, tuple(
        ReorderSelection(source_item_id=str(i), action='keep') for i in ids)))
    assert view['intent'] == 'reorder' and view['signature_version'] == 'P2'
    await _check(w, repeat)  # zero stock does not imply agreement changed
    async with w['session']() as db, db.begin():
        await _base(db, w, c, 132, 0)
    for oid in (successor, repeat):
        await _check(w, oid, 'DRAFT_REQUOTE_REQUIRED')


async def test_current_authority_and_customer(world, other_world):
    w = world
    oid, _ = await _save(w, [(UUID(w['sku']), 1)])
    await _check(w, oid)
    await _check(w, oid, 'PERMISSION_DENIED', actor=UUID(w['customer']))
    await _check(w, oid, 'QUOTE_CONTEXT_CHANGED', wholesaler=UUID(other_world['wid']))
    await _check(other_world, oid, 'ORDER_NOT_FOUND')
    second = uuid4()
    async with w['session']() as db, db.begin():
        await db.execute(text("INSERT INTO public.retailers(id,phone,name) VALUES(:id,:phone,'Other')"),
                         dict(id=second, phone='+256' + str(second.int)[:12]))
        await db.execute(text("""INSERT INTO public.wholesaler_retailer_bindings
            (wholesaler_id,retailer_id,status,outstanding_balance) VALUES(:w,:r,'active',0)"""),
                         dict(w=UUID(w['wid']), r=second))
    await _check(w, oid, 'ORDER_NOT_FOUND', retailer=second)
    async with w['session']() as db, db.begin():
        assert (await db.execute(text('UPDATE public.wholesaler_retailer_bindings SET is_deleted=true '
                                      'WHERE wholesaler_id=:w AND retailer_id=:r'),
                                 dict(w=UUID(w['wid']), r=UUID(w['rid'])))).rowcount == 1
    await _check(w, oid, 'RETAILER_NOT_BOUND')
    async with w['session']() as db, db.begin():
        assert (await db.execute(text('UPDATE public.wholesaler_retailer_bindings SET is_deleted=false '
                                      'WHERE wholesaler_id=:w AND retailer_id=:r'),
                                 dict(w=UUID(w['wid']), r=UUID(w['rid'])))).rowcount == 1
        assert (await db.execute(text('DELETE FROM user_roles WHERE user_id=:id'), dict(id=UUID(w['actor'])))).rowcount
    await _check(w, oid, 'PERMISSION_DENIED')


async def test_confirmed_history_and_s3_are_not_ordinary(r1_client, world):
    from tests.s3_negotiation.test_contract import decide, offer, original
    from tests.s1_pricing_quote.test_http import headers

    w = world
    source = await original(r1_client, w)
    await _check(w, UUID(source['id']))
    proposal = await offer(r1_client, w, source)
    assert proposal.status_code == 201
    accepted = await decide(r1_client, w, source, proposal.json()['data'])
    assert accepted.status_code == 200
    oid = UUID(accepted.json()['data']['accepted_order_id'])
    await _check(w, oid, 'NEGOTIATED_ORDER')
    await _check(w, UUID(source['id']), 'ORDER_NOT_DRAFT')
    normal = await original(r1_client, w)
    confirmed = await r1_client.post(f"/api/v1/orders/{normal['id']}/confirm", headers=headers(w))
    assert confirmed.status_code == 200
    async with w['session']() as db, db.begin():
        await _base(db, w, UUID(w['sku']), 100, 0)
    await _check(w, UUID(normal['id']), 'ORDER_NOT_DRAFT')
    await _check(w, oid, 'NEGOTIATED_ORDER')


@pytest.mark.parametrize('writer', ['base', 'customer', 'policy'])
@pytest.mark.parametrize('first', ['writer', 'checker'])
async def test_serialized_business_writers(world, writer, first):
    w = world
    async with w['session']() as db, db.begin():
        c, b, group = await _stock(db, w)
    oid, view = await _save(w, [(b, 3)])
    assert view['total'] == '30.00'
    scope = _scope(w, oid)
    stale = 'BOTTLE_SALE_DISABLED' if writer == 'policy' else 'DRAFT_REQUOTE_REQUIRED'
    times = {}

    async def change(db):
        times['writer_begin'] = monotonic_ns()
        if writer == 'base':
            await _base(db, w, c, 132, 0)
        elif writer == 'customer':
            await set_price(db, UUID(w['rid']), c, Decimal(108), expected_revision=0)
        else:
            await _policy(db, w, group, BAN, 1)
        times['writer_done'] = monotonic_ns()
        return 'CHANGED'

    async def check(db):
        times['checker_begin'] = monotonic_ns()
        outcome = await _guard(db, scope, stale if first == 'writer' else 'UNCHANGED')
        times['checker_done'] = monotonic_ns()
        return outcome

    async with w['session']() as leader, w['session']() as follower, w['session']() as observer:
        before = await _facts(observer)
        pids = [await db.scalar(text('SELECT pg_backend_pid()')) for db in (leader, follower, observer)]
        assert len(set(pids)) == 3
        holder, waiter, watcher = pids
        checker = follower if first == 'writer' else leader
        # Keep strong references so the checker really has pre-wait ORM state.
        cached = await checker.get(SKU, c)
        order = await checker.get(Order, oid)
        assert cached.pricing_revision == 0 and order.quote_resolved['total'] == '30.00'
        lead, follow = (change, check) if first == 'writer' else (check, change)
        earlier = await lead(leader)
        expected_after = await _facts(leader)
        pending = asyncio.create_task(follow(follower))
        try:
            async with asyncio.timeout(15):
                while True:
                    blocked = await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=waiter))
                    if holder in blocked:
                        break
                    if pending.done():
                        pytest.fail(f'Expected real row wait, saw {pending.result()}')
                    await asyncio.sleep(.01)
                await observer.execute(text('SELECT pg_stat_clear_snapshot()'))
                sql = await observer.scalar(text('SELECT query FROM pg_stat_activity WHERE pid=:p'), dict(p=waiter))
                sql = ' '.join(sql.lower().split())
                assert 'from skus' in sql and 'for update' in sql
                assert not await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=holder))
                assert not pending.done() and await _facts(observer) == before
                times['wait_observed'] = monotonic_ns()
                _log('edge', writer=writer, first=first, holder=holder, waiter=waiter, observer=watcher,
                     pg_blocking_pids=blocked, sql=sql, order=oid)
                times['release_requested'] = monotonic_ns()
                await leader.commit()
                later = await pending
                if first == 'checker':
                    assert expected_after == before
                    expected_after = await _facts(follower)
                else:
                    assert await _facts(follower) == expected_after
                await follower.commit()
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        second = 'writer' if first == 'checker' else 'checker'
        assert times[first + '_done'] <= times[second + '_begin'] < times['wait_observed']
        assert times['release_requested'] < times[second + '_done']
        after = await _facts(observer)
        assert after == expected_after
        changed = {k for k in before if before[k] != after[k]}
        assert changed == {'base': {'skus'}, 'customer': {'skus', 'retailer_prices'},
                           'policy': {'inventory_pack_groups'}}[writer]
        final = (await observer.execute(text("""
            SELECT s.base_price,s.pricing_revision,r.price,g.bottle_pricing_mode,g.pricing_policy_revision
            FROM skus s JOIN inventory_pack_groups g ON g.case_sku_id=s.id
            LEFT JOIN retailer_prices r ON r.sku_id=s.id AND r.retailer_id=:rid WHERE s.id=:sid
        """), dict(sid=c, rid=UUID(w['rid'])))).one()
        assert tuple(final) == {'base': (132, 1, None, AUTO.value, 1),
                                'customer': (120, 1, 108, AUTO.value, 1),
                                'policy': (120, 0, None, BAN.value, 2)}[writer]
        _log('race', order=oid, first=first, writer=writer, outcomes=[earlier, later], times_ns=times,
             holder=holder, waiter=waiter, before=before, after=after, final=dict(final._mapping))
    await _check(w, oid, stale)


@pytest.mark.parametrize('defect', ['missing_line', 'wrong_group', 'missing_basis', 'wrong_item',
                                    'duplicate_item', 'seen', 'wrong_currency', 'unbound_missing_basis'])
async def test_persisted_corruption(world, defect):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _stock(db, w)
        _, _, other_group = await _stock(db, w)
    oid, _ = await _save(w, [(c, 1), (b, 3), (UUID(w['sku']), 1)])
    await _check(w, oid)
    async with w['session']() as db, db.begin():
        quote = await db.scalar(text('SELECT quote_resolved FROM orders WHERE id=:o'), dict(o=oid))
        bottle = next(i for i in quote['lines'] if i['sku_id'] == str(b))
        plain = next(i for i in quote['lines'] if i['sku_id'] == w['sku'])
        assert plain['basis'] is None and bottle['basis']['group_id'] != str(other_group)
        if defect in ('wrong_item', 'duplicate_item'):
            edit = 'quantity=quantity+1' if defect == 'wrong_item' else 'sellable_unit_id=:case'
            result = await db.execute(text(f'UPDATE order_items SET {edit} WHERE order_id=:o '
                                           'AND sellable_unit_id=:b'), dict(o=oid, case=c, b=b))
        elif defect == 'seen':
            result = await db.execute(text("UPDATE orders SET quote_seen=quote_seen-'consent' WHERE id=:o"),
                                      dict(o=oid))
        elif defect == 'wrong_currency':
            result = await db.execute(text("UPDATE orders SET currency_snapshot='UGX' WHERE id=:o"),
                                      dict(o=oid))
        else:
            if defect == 'missing_line':
                quote['lines'].remove(bottle)
            elif defect == 'wrong_group':
                bottle['basis']['group_id'] = str(other_group)
            elif defect == 'unbound_missing_basis':
                del plain['basis']
            else:
                del bottle['basis']
            result = await db.execute(text('UPDATE orders SET quote_resolved=CAST(:q AS jsonb) WHERE id=:o'),
                                      dict(q=json.dumps(quote), o=oid))
        assert result.rowcount == 1
    _log('corruption', order=oid, defect=defect)
    await _check(w, oid, 'QUOTE_CONTEXT_CHANGED' if defect == 'wrong_currency' else 'ORDER_SNAPSHOT_INVALID')
