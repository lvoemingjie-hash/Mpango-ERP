"""R9C: real, unmounted submissions. Never log signed offers or connection settings."""
import asyncio
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
import json
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, text

from core.domain.pack_pricing import PriceRefused
from repositories.pricing_repository import set_price
from schemas.reorder import ReorderSelection
from services import pack_draft_service as drafts
from services import pack_order_snapshot as snapshots
from services import pack_quote_signature as wire
from services.pack_order_snapshot import Cart
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_order_snapshot import _buyer, _reject
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _base, _pair, _policy
from tests.s1_pricing_quote.test_pack_quote_adapter import _body, _check, _offer

pytestmark = pytest.mark.asyncio


def _log(kind, **facts):
    print('R9C', json.dumps(dict(kind=kind, **facts), sort_keys=True, default=str))


async def _state(db):
    tables = ('orders', 'order_items', 'inventory_stocks', 'inventory_reservations',
              'inventory_pack_splits', 'inventory_movements', 'order_credit_holds', 'ledger_entries', 'payments')
    parts = [f'(SELECT jsonb_agg(to_jsonb(t) ORDER BY id)::text FROM {name} t) AS {name}'
             for name in tables]
    parts.append("""(SELECT jsonb_agg(outstanding_balance ORDER BY retailer_id)::text
                    FROM public.wholesaler_retailer_bindings WHERE wholesaler_id=:wid) AS balance""")
    row = (await db.execute(text('SELECT ' + ','.join(parts)), {'wid': UUID(str(db.info['tenant_id']))})).one()
    return {k: sha256((v or '[]').encode()).hexdigest() for k, v in row._mapping.items()}


async def _snapshot(w):
    async with w['session']() as db:
        return await _state(db)


def _unchanged(before, after, *, new_order=False):
    changed = {k for k in before if before[k] != after[k]}
    assert changed == ({'orders', 'order_items'} if new_order else set())


async def _stock(db, w, **kw):
    c, b, g = await _pair(db, w, **kw)
    await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:c,20),(:b,0)'),
                     dict(c=c, b=b))
    return c, b, g


async def _preview(w, cart, client=False, replaces=None):
    async with w['session']() as db:
        if cart.source_order_id:
            return await _offer(db, w, dict(selections=[s.model_dump(exclude_none=True) for s in cart.selections]),
                                True, source_order_id=cart.source_order_id)
        return await _offer(db, w, _body(*cart.items), client, replaces=replaces)


def _args(view, **kw):
    return dict(token=view['quote_token'], request_key=uuid4().hex, **kw)


async def _read(db, buyer, result, view):
    saved = await snapshots.read_snapshot(db, buyer, result.order_id)
    assert saved.resolved == result.resolved
    row = (await db.execute(text("""
        SELECT status,total_amount,quote_seen,quote_resolved,creation_key_digest,creation_fingerprint
        FROM orders WHERE id=:o
    """), dict(o=result.order_id))).one()
    assert row.status == 'draft' and row.total_amount == Decimal(view['total'])
    assert row.creation_key_digest and row.creation_fingerprint
    assert row.quote_seen == wire.read_for_lookup(view['quote_token'])
    assert row.quote_resolved == result.resolved and result.resolved['currency'] == view['currency']
    assert len(view['lines']) == len(saved.resolved['lines'])
    for exact, public in zip(saved.resolved['lines'], view['lines'], strict=True):
        assert {k: exact[k] for k in public} == public
    return saved.resolved


async def _commit(w, buyer, cart, view, **kw):
    before = await _snapshot(w)
    async with w['session']() as reader, w['session']() as db:
        reader_pid = await reader.scalar(text('SELECT pg_backend_pid()'))
        async with db.begin():
            writer_pid = await db.scalar(text('SELECT pg_backend_pid()'))
            assert reader_pid != writer_pid
            result = await drafts.persist_draft(db, buyer, cart, **_args(view, **kw))
            assert not result.replayed and await _state(reader) == before
        await _read(reader, buyer, result, view)
        _unchanged(before, await _state(reader), new_order=True)
        _log('committed', operation=buyer.operation, writer=writer_pid, reader=reader_pid, order=result.order_id,
             currency=view['currency'], total=view['total'], version=view['signature_version'],
             lines=[(i['unit'], i['quantity'], i['unit_price'], i['subtotal'], i['source']) for i in view['lines']])
        return result.order_id


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_prices_to_committed_lines(world):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _stock(db, w)
    cart = Cart(((c, 1), (b, 3)))
    for step, expected in enumerate((150, 135, 144, 141)):
        async with w['session']() as db, db.begin():
            if step == 1:
                await set_price(db, UUID(w['rid']), c, Decimal(108))
            if step == 2:
                await _base(db, w, b, 12, 0)
            if step == 3:
                await set_price(db, UUID(w['rid']), b, Decimal(11))
        for client in (True, False):
            view = await _preview(w, cart, client)
            _check(view, 'P2')
            assert view['currency'] == w['currency']
            assert view['total'] == str(expected) + ('.00' if w['currency'] == 'KES' else '')
            assert {(i['unit'], i['quantity']) for i in view['lines']} == {('box', 1), ('bottle', 3)}
            await _commit(w, _buyer(w, 'client-create' if client else 'merchant-create'), cart, view)
    async with w['session']() as db, db.begin():
        c, b, group = await _stock(db, w, case_price=100)
    cart = Cart(((c, 1), (b, 3)))
    before = await _snapshot(w)
    with _reject('BOTTLE_PRICE_NOT_EXACT'):
        await _preview(w, cart)
    async with w['session']() as db, db.begin():
        await _base(db, w, b, 12, 0)
    view = await _preview(w, cart)
    assert Decimal(view['total']) == 136
    _unchanged(before, await _snapshot(w))
    await _commit(w, _buyer(w), cart, view)
    async with w['session']() as db, db.begin():
        await _policy(db, w, group, BAN, 1)
    with _reject('BOTTLE_SALE_DISABLED'):
        await _preview(w, cart)
    with pytest.raises(PriceRefused) as exc:
        async with w['session']() as db:
            await drafts.persist_draft(db, _buyer(w), cart, **_args(view))
    assert exc.value.code == 'BOTTLE_SALE_DISABLED'


@pytest.mark.parametrize('client', [False, True])
async def test_versions_and_replacement(world, client):
    w = world
    buyer = _buyer(w, 'client-create' if client else 'merchant-create')
    async with w['session']() as db, db.begin():
        c, b, _ = await _stock(db, w)
    plain = UUID(w['sku'])
    for lines, version in [(((plain, 1),), 'S1'), (((b, 2),), 'P2'), (((c, 1), (plain, 1)), 'P2')]:
        cart = Cart(lines)
        view = await _preview(w, cart, client)
        _check(view, version)
        a = await _commit(w, buyer, cart, view)
        other = await _commit(w, buyer, cart, view)
        assert a != other
        replacement = await _preview(w, cart, client, a)
        _check(replacement, 'P3', 'replace')
        before = await _snapshot(w)
        for offer, target in ((view, a), (replacement, other), (replacement, None)):
            async with w['session']() as db, db.begin():
                with _reject('QUOTE_CONTEXT_CHANGED'):
                    await drafts.persist_draft(db, buyer, cart, **_args(offer, replaces=target))
        _unchanged(before, await _snapshot(w))
        successor = await _commit(w, buyer, cart, replacement, replaces=a)
        async with w['session']() as db:
            states = dict((await db.execute(text('SELECT id,status FROM orders'))).all())
            assert (states[a], states[other], states[successor]) == ('cancelled', 'draft', 'draft')
            assert await db.scalar(text('SELECT replaces_order_id FROM orders WHERE id=:o'),
                                   dict(o=successor)) == a


@contextmanager
def _sql(conn):
    counts = Counter()

    def observe(connection, cursor, statement, *args):
        sql = ' '.join(statement.lower().split())
        counts['total'] += 1
        if 'retailer_prices' in sql:
            counts['price'] += 1
        if sql.startswith(('insert ', 'update ', 'delete ')):
            counts['writes'] += 1
        if 'for update' in sql:
            counts['stock_lock' if 'inventory_stocks' in sql else 'catalog_or_order_lock'] += 1

    event.listen(conn, 'before_cursor_execute', observe)
    try:
        yield counts
    finally:
        event.remove(conn, 'before_cursor_execute', observe)


async def _race(w, first, second, table, on_wait):
    """Observe this writer's lock edge, before releasing the holder."""
    async with w['session']() as leader, w['session']() as writer, w['session']() as observer:
        holder = await leader.scalar(text('SELECT pg_backend_pid()'))
        waiter = await writer.scalar(text('SELECT pg_backend_pid()'))
        assert holder != waiter
        prior = await first(leader)
        task = asyncio.create_task(second(writer))
        try:
            async with asyncio.timeout(12):
                while True:
                    if task.done():
                        pytest.fail(f'Unexpected early completion: {task.exception()}')
                    blockers = await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=waiter))
                    if holder in blockers:
                        break
                    await asyncio.sleep(.01)
                await observer.execute(text('SELECT pg_stat_clear_snapshot()'))
                statement = await observer.scalar(text('SELECT query FROM pg_stat_activity WHERE pid=:p'),
                                                  dict(p=waiter))
                sql = ' '.join(statement.lower().split())
                assert table in sql and ('for update' in sql or 'pg_advisory_xact_lock' in sql)
                assert not await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=holder))
                await on_wait(leader)
                assert holder in await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=waiter))
                _log('wait', table=table, holder=holder, waiter=waiter, pg_blocking_pids=blockers, sql=sql)
                await leader.commit()
                result = await task
                await writer.commit()
                return prior, result
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _target(w):
    async with w['session']() as db, db.begin():
        c, b, _ = await _stock(db, w)
    cart = Cart(((c, 1), (b, 3)))
    oid = await _commit(w, _buyer(w), cart, await _preview(w, cart))
    return cart, oid, await _preview(w, cart, replaces=oid)


@pytest.mark.parametrize('table', ['orders', 'skus', 'inventory_stocks'])
@pytest.mark.parametrize('delta', [0, 5, -1])
async def test_expiry_at_last_wait(world, monkeypatch, table, delta):
    w = world
    cart, oid, view = await _target(w)
    before = await _snapshot(w)
    exp = view['expires_at']
    clock = [exp - 30]
    monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: clock[0]))
    prepared = []
    original = snapshots.prepare

    async def trace(*args, **kw):
        result = await original(*args, **kw)
        prepared.append(clock[0])
        return result

    monkeypatch.setattr(snapshots, 'prepare', trace)

    async def first(db):
        key = 'sku_id' if table == 'inventory_stocks' else 'id'
        target = oid if table == 'orders' else cart.items[1][0]
        assert await db.scalar(text(f'SELECT {key} FROM {table} WHERE {key}=:k FOR UPDATE'),
                               dict(k=target)) == target

    async def advance(db):
        assert prepared == ([exp - 30] if table == 'inventory_stocks' else [])
        clock[0] = exp + delta
        _log('advance', table=table, prepared=prepared, now=clock[0], exp=exp, delta=delta)

    async def second(db):
        with _sql((await db.connection()).sync_connection) as counts:
            submit = drafts.persist_draft(db, _buyer(w), cart, **_args(view, replaces=oid))
            if delta < 0:
                return await submit
            with _reject('QUOTE_EXPIRED'):
                await submit
            assert counts['writes'] == 0
        assert await _state(db) == before

    _, result = await _race(w, first, second, table, advance)
    after = await _snapshot(w)
    _unchanged(before, after, new_order=delta < 0)
    if delta < 0:
        async with w['session']() as db:
            await _read(db, _buyer(w), result, view)
            assert await db.scalar(text('SELECT status FROM orders WHERE id=:o'), dict(o=oid)) == 'cancelled'
    _log('expiry_result', table=table, delta=delta, outcome='created' if result else 'QUOTE_EXPIRED',
         changed=[k for k in before if after[k] != before[k]])


async def test_binding_lost_during_stock_wait(world):
    w = world
    cart, oid, view = await _target(w)
    before = await _snapshot(w)

    async def hold(db):
        await db.execute(text('SELECT sku_id FROM inventory_stocks WHERE sku_id=:b FOR UPDATE'),
                         dict(b=cart.items[1][0]))

    async def unbind(db):
        result = await db.execute(text("""
            UPDATE public.wholesaler_retailer_bindings SET is_deleted=true
            WHERE wholesaler_id=:w AND retailer_id=:r
        """), dict(w=UUID(w['wid']), r=UUID(w['rid'])))
        assert result.rowcount == 1

    async def submit(db):
        with _reject('RETAILER_NOT_BOUND'):
            await drafts.persist_draft(db, _buyer(w), cart, **_args(view, replaces=oid))
        assert await _state(db) == before

    await _race(w, hold, submit, 'inventory_stocks', unbind)
    assert await _snapshot(w) == before


@pytest.mark.parametrize('same_key', [True, False])
async def test_competing_replacements(world, same_key):
    w, buyer = world, _buyer(world)
    cart, oid, view = await _target(w)
    before = await _snapshot(w)
    args = _args(view, replaces=oid)

    async def lead(db):
        return await drafts.persist_draft(db, buyer, cart, **args)

    async def follow(db):
        if same_key:
            return await lead(db)
        with _reject('DRAFT_REPLACEMENT_NOT_ALLOWED'):
            await drafts.persist_draft(db, buyer, cart, **_args(view, replaces=oid))

    async def still_private(db):
        assert await _snapshot(w) == before

    first, second = await _race(w, lead, follow, 'pg_advisory_xact_lock' if same_key else 'orders',
                                still_private)
    assert not first.replayed
    if same_key:
        assert second.replayed and first.order_id == second.order_id and first.resolved == second.resolved
    else:
        assert second is None
    async with w['session']() as db:
        assert (await db.scalars(text('SELECT id FROM orders WHERE replaces_order_id=:o'),
                                 dict(o=oid))).all() == [first.order_id]
        assert await db.scalar(text('SELECT status FROM orders WHERE id=:o'), dict(o=oid)) == 'cancelled'
        await _read(db, buyer, first, view)
        _unchanged(before, await _state(db), new_order=True)
    _log('competition', same_key=same_key, created=first.order_id,
         follower='DRAFT_REPLACEMENT_NOT_ALLOWED' if not second else second.order_id, successors=1)


async def test_uncommitted_lost_response_and_revocation(world, other_world, monkeypatch):
    w, buyer = world, _buyer(world)
    cart, oid, view = await _target(w)
    args = _args(view, replaces=oid, notes='original')
    before = await _snapshot(w)
    async with w['session']() as db:
        pending = await drafts.persist_draft(db, buyer, cart, **args)
        with _reject('ORDER_COMMIT_UNPROVEN'):
            await drafts.persist_draft(db, buyer, cart, **args)
        assert await _snapshot(w) == before
        await db.rollback()
    assert await _snapshot(w) == before
    async with w['session']() as reader, w['session']() as db:
        pid = await reader.scalar(text('SELECT pg_backend_pid()'))
        async with db.begin():
            assert pid != await db.scalar(text('SELECT pg_backend_pid()'))
            await drafts.persist_draft(db, buyer, cart, **args)  # response lost
        original = await reader.scalar(text('SELECT id FROM orders WHERE replaces_order_id=:o'), dict(o=oid))
        assert original and original != pending.order_id
        async with db.begin():
            await _base(db, w, cart.items[0][0], 144, 0)
        monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: view['expires_at'] + 5))
        after = await _state(reader)
        with _sql((await reader.connection()).sync_connection) as counts:
            replay = await drafts.persist_draft(reader, buyer, cart, **args)
        assert counts['price'] == counts['writes'] == 0
        assert replay.replayed and replay.order_id == original
        await _read(reader, buyer, replay, view)
        _log('lost_response', pending=pending.order_id, committed=original, replay=replay.order_id, sql=counts)
        with _reject('QUOTE_EXPIRED'):
            await drafts.persist_draft(reader, buyer, cart, **dict(args, request_key=uuid4().hex))
        for change in (dict(notes='new'), dict(replaces=uuid4()), dict(replaces=None)):
            with _reject('ORDER_CREATE_IDEMPOTENCY_CONFLICT'):
                await drafts.persist_draft(reader, buyer, cart, **dict(args, **change))
        with _reject('ORDER_CREATE_IDEMPOTENCY_CONFLICT'):
            await drafts.persist_draft(reader, buyer, Cart(cart.items[:1]), **args)
        with _reject('QUOTE_INVALID'):
            await drafts.persist_draft(reader, buyer, cart, **dict(args, token=args['token'] + 'x'))
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await drafts.persist_draft(reader, _buyer(other_world), cart, **args)
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await drafts.persist_draft(reader, _buyer(w, 'client-create'), cart, **args)
        assert (await reader.execute(text('DELETE FROM user_roles WHERE user_id=:u'),
                                     dict(u=buyer.actor))).rowcount
        with _reject('PERMISSION_DENIED'):
            await drafts.persist_draft(reader, buyer, cart, **args)
        assert after == await _state(reader)


class _Interrupted(Exception):
    pass


@pytest.mark.parametrize('point', ['items', 'before_cancel', 'after_cancel', 'commit'])
async def test_failure_atomicity(world, monkeypatch, point):
    from sqlalchemy.exc import DBAPIError

    w = world
    cart, oid, view = await _target(w)
    before = await _snapshot(w)
    reached = []
    create = drafts.create_order
    cancel = drafts.OrderCommandService.cancel_order

    async def observe(db):
        row = (await db.execute(text("""
            SELECT o.status, (SELECT count(*) FROM order_items) AS items,
                   (SELECT count(*) FROM orders WHERE replaces_order_id=:o
                    AND creation_fingerprint IS NOT NULL AND creation_key_digest IS NOT NULL) AS successors
            FROM orders o WHERE o.id=:o
        """), dict(o=oid))).one()
        assert row.items == 4 and row.successors == int(point != 'items')
        assert row.status == ('cancelled' if point in ('after_cancel', 'commit') else 'draft')
        _unchanged(before, await _state(db), new_order=True)
        assert await _snapshot(w) == before
        reached.append(dict(row._mapping))

    async def create_and_fail(db, *args, **kw):
        await create(db, *args, **kw)
        await observe(db)
        raise _Interrupted()

    async def cancel_and_fail(service, *args, **kw):
        if point == 'after_cancel':
            await cancel(service, *args, **kw)
        await observe(service.db)
        raise _Interrupted()

    if point == 'items':
        monkeypatch.setattr(drafts, 'create_order', create_and_fail)
    if point in ('before_cancel', 'after_cancel'):
        monkeypatch.setattr(drafts.OrderCommandService, 'cancel_order', cancel_and_fail)

    async with w['session']() as db:
        # Pin an independent reader throughout the attempted commit.
        async with w['session']() as reader:
            assert await reader.scalar(text('SELECT pg_backend_pid()')) != await db.scalar(
                text('SELECT pg_backend_pid()'))
            attempt = drafts.persist_draft(db, _buyer(w), cart, **_args(view, replaces=oid))
            if point == 'commit':
                await attempt
                await observe(db)
                # A WITH HOLD cursor materializes at real COMMIT. No schema changes.
                await db.execute(text('DECLARE fail_at_commit CURSOR WITH HOLD FOR '
                                      'SELECT 1 / (i - 1) FROM generate_series(1,1) AS s(i)'))
                with pytest.raises(DBAPIError) as exc:
                    await db.commit()
                assert exc.value.orig.sqlstate == '22012'
                await db.rollback()
            else:
                with pytest.raises(_Interrupted):
                    await attempt
                assert await _state(db) == before
                await db.commit()  # even a caller catching the failure cannot commit half a replacement
            assert await _state(reader) == before
    after = await _snapshot(w)
    assert len(reached) == 1 and after == before
    _log('fault', point=point, reached=reached, before=before, after=after,
         sqlstate='22012' if point == 'commit' else None)


async def test_reorder_selection_shortage_and_denial(world):
    w = world
    async with w['session']() as db, db.begin():
        a, b, _ = await _stock(db, w)
        c, d, g = await _stock(db, w)
    plain = UUID(w['sku'])
    original = Cart(((a, 1), (b, 2), (plain, 1)))
    oid = await _commit(w, _buyer(w, 'client-create'), original, await _preview(w, original, True))
    async with w['session']() as db, db.begin():
        ids = dict((await db.execute(text('SELECT sellable_unit_id,id FROM order_items WHERE order_id=:o'),
                                     dict(o=oid))).all())
        await db.execute(text('UPDATE inventory_stocks SET quantity_on_hand=0 WHERE sku_id=:sku'), dict(sku=c))
    decisions = (ReorderSelection(source_item_id=str(ids[a]), action='keep'),
                 ReorderSelection(source_item_id=str(ids[b]), action='replace', sellable_unit_id=str(d), quantity=4),
                 ReorderSelection(source_item_id=str(ids[plain]), action='remove'))
    cart = Cart(((a, 1), (d, 4)), oid, decisions)
    view = await _preview(w, cart, True)
    _check(view, 'P2', 'reorder')
    buyer = _buyer(w, 'client-reorder')
    normal = await _preview(w, Cart(cart.items), True)
    before = await _snapshot(w)
    async with w['session']() as db, db.begin():
        with _reject('ORDER_VALIDATION_FAILED'):
            await drafts.persist_draft(db, _buyer(w, 'client-create'), Cart(cart.items), **_args(normal))
        with _reject('REORDER_CONTEXT_REQUIRED'):
            await drafts.persist_draft(db, buyer, cart, **_args(view, replaces=oid))
    assert await _snapshot(w) == before

    async def source(db):
        return (await db.execute(text("""
            SELECT o.xmin::text, to_jsonb(o), jsonb_agg(jsonb_build_array(i.xmin::text,to_jsonb(i)) ORDER BY i.id)
            FROM orders o JOIN order_items i ON i.order_id=o.id WHERE o.id=:o GROUP BY o.id
        """), dict(o=oid))).one()

    async with w['session']() as db:
        old = await source(db)
        new = await _commit(w, buyer, cart, view)
        assert new != oid and old == await source(db)
    async with w['session']() as db, db.begin():
        await _policy(db, w, g, BAN, 1)
    async with w['session']() as db:
        with pytest.raises(PriceRefused) as exc:
            await drafts.persist_draft(db, buyer, cart, **_args(view))
        assert exc.value.code == 'BOTTLE_SALE_DISABLED'


async def test_large_mixed_order(world):
    w = world
    name = ('饮料🧃Majiشرب' * 30)[:255]
    async with w['session']() as db, db.begin():
        pairs = [await _stock(db, w) for _ in range(50)]
        items = [(pairs[0][1], 3), (UUID(w['sku']), 1)]
        items += [(c, 1) for c, _, _ in pairs[:-1]] + [(b, 3) for _, b, _ in pairs[1:]]
        await db.execute(text('UPDATE catalog_products SET name=:name'), dict(name=name))
        await db.execute(text("""UPDATE skus SET display_label=:label,
            sku_code=repeat('A',32)||replace(id::text,'-','')"""), dict(label='箱🧃' * 16))
    buyer = _buyer(w, 'client-create')
    for size in (1, 10, 100):
        cart = Cart(tuple(items[:size]))
        async with w['session']() as db:
            with _sql((await db.connection()).sync_connection) as preview_sql:
                view = await _offer(db, w, _body(*cart.items), True)
            _check(view, 'P2')
        async with w['session']() as reader, w['session']() as db, reader.begin():
            assert await reader.scalar(text('SELECT pg_backend_pid()')) != await db.scalar(
                text('SELECT pg_backend_pid()'))
            before = await _state(reader)
            with _sql((await db.connection()).sync_connection) as counts:
                start = monotonic()
                result = await drafts.persist_draft(db, buyer, cart, **_args(view))
                ms = round((monotonic() - start) * 1000, 2)
            await db.commit()
            quote = await _read(reader, buyer, result, view)
            _unchanged(before, await _state(reader), new_order=True)
            assert len(quote['lines']) == size and all(x['product_name'] == name for x in quote['lines'])
            assert counts['price'] == preview_sql['price'] == 1
            assert counts['stock_lock'] and counts['catalog_or_order_lock']
            _log('cost', size=size, preview=preview_sql, submit=counts, submit_ms=ms,
                 token_chars=len(view['quote_token']), resolved_bytes=len(json.dumps(quote, ensure_ascii=False).encode()))


async def test_plain_aba_then_binding_and_dormant_price(world):
    from services.pack_operations import bind_case_and_bottle

    w, buyer = world, _buyer(world)
    sid = UUID(w['sku'])
    cart = Cart(((sid, 1),))
    view = await _preview(w, cart)
    _check(view, 'S1')
    async with w['session']() as db, db.begin():
        await _base(db, w, sid, 100, 0)
        await _base(db, w, sid, 90, 1)
    args = _args(view)
    async with w['session']() as db, db.begin():
        first = await drafts.persist_draft(db, buyer, cart, **args)
    async with w['session']() as db, db.begin():
        receipt = await snapshots.read_snapshot(db, buyer, first.order_id)
        assert receipt.resolved['lines'][0]['revision'] == 2 and view['lines'][0]['revision'] == 0
        bottle = await db.scalar(text("""
            INSERT INTO skus(sku_code,name,unit,package_quantity,catalog_product_id,is_active)
            VALUES ('LOOSE','Loose','bottle',1,:product,true) RETURNING id
        """), dict(product=UUID(w['product'])))
        await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:b,0)'),
                         dict(b=bottle))
        await set_price(db, buyer.retailer, bottle, Decimal(8))
        await bind_case_and_bottle(db, UUID(w['product']), sid, bottle, buyer.actor)
    before = await _snapshot(w)
    async with w['session']() as db, db.begin():
        with _reject('PRICE_PREVIEW_STALE'):
            await drafts.persist_draft(db, buyer, cart, **_args(view))
        replay = await drafts.persist_draft(db, buyer, cart, **args)
        assert replay.replayed and replay.order_id == first.order_id
    with _reject('BASE_PRICE_REQUIRED'):
        await _preview(w, Cart(((bottle, 1),)))
    assert await _snapshot(w) == before


async def test_strict_terms_and_joint_capacity(world):
    w, buyer = world, _buyer(world)
    async with w['session']() as db, db.begin():
        c, b, group = await _stock(db, w)
        await db.execute(text('UPDATE inventory_stocks SET quantity_on_hand=1 WHERE sku_id=:c'), dict(c=c))
    both = Cart(((c, 1), (b, 3)))
    with _reject('ORDER_VALIDATION_FAILED'):
        async with w['session']() as db, db.begin():
            await drafts.persist_draft(db, buyer, both, **_args(await _preview(w, both)))
    cart = Cart(((b, 3),))
    order = await _commit(w, buyer, cart, await _preview(w, cart))
    before = await _snapshot(w)
    for cause in ('case ABA', 'policy ABA', 'same amount, explicit source'):
        offers = [(target, await _preview(w, cart, replaces=target)) for target in (None, order)]
        async with w['session']() as db, db.begin():
            if cause == 'case ABA':
                await _base(db, w, c, 108, 0)
                await _base(db, w, c, 120, 1)
            elif cause == 'policy ABA':
                await _policy(db, w, group, BAN, 1)
                await _policy(db, w, group, AUTO, 2)
            else:
                await _base(db, w, b, 10, 0)
        for target, view in offers:
            assert view['total'] == (await _preview(w, cart, replaces=target))['total']
            async with w['session']() as db, db.begin():
                with _reject('PRICE_PREVIEW_STALE'):
                    await drafts.persist_draft(db, buyer, cart, **_args(view, replaces=target))
            _log('stale', cause=cause, version=view['signature_version'], total=view['total'])
        assert await _snapshot(w) == before


async def test_same_key_new_client_order_and_scoped_replay(world, other_world):
    from dataclasses import replace

    w = world
    buyer = _buyer(w, 'client-create')
    async with w['session']() as db, db.begin():
        c, b, _ = await _stock(db, w)
    cart = Cart(((c, 1), (b, 3)))
    view = await _preview(w, cart, True)
    args = _args(view)
    before = await _snapshot(w)

    async def submit(db):
        return await drafts.persist_draft(db, buyer, cart, **args)

    async def still_private(db):
        assert await _snapshot(w) == before

    created, replay = await _race(w, submit, submit, 'pg_advisory_xact_lock', still_private)
    assert not created.replayed and replay.replayed and replay.order_id == created.order_id
    async with w['session']() as db:
        assert await db.scalar(text('SELECT count(*) FROM orders')) == 1
        await _read(db, buyer, replay, view)
        _unchanged(before, await _state(db), new_order=True)
        with _reject('RETAILER_NOT_BOUND'):
            await drafts.persist_draft(db, replace(buyer, retailer=UUID(other_world['rid'])), cart, **args)
        assert (await db.execute(text("""
            UPDATE public.wholesaler_retailer_bindings SET is_deleted=true
            WHERE wholesaler_id=:w AND retailer_id=:r
        """), dict(w=buyer.wholesaler, r=buyer.retailer))).rowcount == 1
        with _reject('RETAILER_NOT_BOUND'):
            await submit(db)
    async with other_world['session']() as db, db.begin():
        other_before = await _state(db)
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await drafts.persist_draft(db, _buyer(other_world, 'client-create'), cart, **args)
        assert await _state(db) == other_before
    _log('competition', same_key=True, created=created.order_id, follower=replay.order_id, client_orders=1)
