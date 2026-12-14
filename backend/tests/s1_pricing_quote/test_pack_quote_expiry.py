"""Expiry at the internal offer acceptance boundary, using real PostgreSQL waits."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from services import pack_quote_signature as wire
from services.pack_order_snapshot import Cart, Committed, prepare, preview
from tests.s1_pricing_quote.test_http import facts
from tests.s1_pricing_quote.test_pack_order_snapshot import _buyer, _persist, _reject
from tests.s1_pricing_quote.test_pack_price_resolver import _pair
from tests.s1_pricing_quote.test_review_r2 import _interleave

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('prefix,delta', [('p2', -1), ('p2', 0), ('p2', 5), ('s1', 0)])
async def test_final_expiry_after_catalog_wait(world, monkeypatch, prefix, delta):
    buyer = _buyer(world)
    async with world['session']() as db, db.begin():
        sid = (await _pair(db, world))[1] if prefix == 'p2' else UUID(world['sku'])
        cart = Cart(((sid, 3),))
        quote, token = await preview(db, buyer, cart)
    assert token.startswith(prefix + '.')
    exp = wire.read_for_lookup(token)['exp']
    clock = [exp - 45]
    monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: clock[0]))
    args = dict(token=token, request_key=uuid4().hex)
    before = await facts(world)

    async def leader(db):
        assert await db.scalar(text('SELECT id FROM skus WHERE id=:sid FOR UPDATE'), {'sid': sid}) == sid

        # _interleave commits only after observing this PID in pg_blocking_pids.
        @event.listens_for((await db.connection()).sync_connection, 'commit', once=True)
        def advance_before_unlock(_):
            assert clock[0] == exp - 45
            clock[0] = exp + delta

    async def follower(db):
        if delta >= 0:
            with _reject('QUOTE_EXPIRED'):
                await prepare(db, buyer, cart, **args)
            return None
        return await _persist(db, buyer, await prepare(db, buyer, cart, **args))

    _, oid = await _interleave(world, leader, follower, waiting_sql='FOR UPDATE')
    assert clock[0] == exp + delta
    after = await facts(world)
    print(prefix, 'expiry delta', delta, 'before', before, 'after', after)
    if delta >= 0:
        assert oid is None and after == before
        return
    assert after == dict(before, orders=1, items=1)
    clock[0] = exp + 5
    async with world['session']() as db, db.begin():
        assert await prepare(db, buyer, cart, **args) == Committed(oid, quote)
        with _reject('QUOTE_EXPIRED'):
            await prepare(db, buyer, cart, token=token, request_key=uuid4().hex)
    assert await facts(world) == after


async def test_expired_at_entry_does_not_lock_catalog(world, monkeypatch):
    buyer = _buyer(world)
    async with world['session']() as db, db.begin():
        cart = Cart((((await _pair(db, world))[1], 3),))
        _, token = await preview(db, buyer, cart)
    before = await facts(world)
    exp = wire.read_for_lookup(token)['exp']
    monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: exp))
    statements = []
    async with world['session']() as db, db.begin():
        @event.listens_for((await db.connection()).sync_connection, 'before_cursor_execute')
        def capture(conn, cursor, statement, *args):
            statements.append(statement)

        with _reject('QUOTE_EXPIRED'):
            await prepare(db, buyer, cart, token=token, request_key=uuid4().hex)
        assert not any('FROM skus' in s for s in statements)
    assert await facts(world) == before
