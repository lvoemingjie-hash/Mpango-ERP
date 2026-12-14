"""Real distinct drafts and durable receipts at the internal R8 boundary."""
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from schemas.reorder import ReorderSelection
from services import pack_quote_signature as wire
from services.order_command_service import OrderCommandService
from services.order_creation_service import accepted_fingerprint
from services.pack_order_snapshot import Cart, Committed, prepare, preview, read_snapshot
from services.pricing_quote_service import canonical_bytes
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_http import facts
from tests.s1_pricing_quote.test_pack_order_snapshot import _buyer, _persist, _reject
from tests.s1_pricing_quote.test_pack_price_resolver import _pair
from tests.s1_pricing_quote.test_review_r2 import _interleave

pytestmark = pytest.mark.asyncio


async def _drafts(world, buyer, *, ordinary=False):
    async with world['session']() as db, db.begin():
        sid = UUID(world['sku']) if ordinary else (await _pair(db, world))[1]
        cart = Cart(((sid, 3),))
        _, token = await preview(db, buyer, cart)
        ids = []
        for _ in range(2):
            new = await prepare(db, buyer, cart, token=token, request_key=uuid4().hex)
            ids.append(await _persist(db, buyer, new))
        rows = (await db.execute(text("""
            SELECT o.wholesaler_id, o.retailer_id, o.status, o.total_amount, i.sellable_unit_id, i.quantity
            FROM orders o JOIN order_items i ON i.order_id=o.id WHERE o.id IN (:a, :b)
        """), dict(a=ids[0], b=ids[1]))).all()
        assert ids[0] != ids[1] and len(rows) == 2
        assert rows[0] == rows[1] == (buyer.wholesaler, buyer.retailer, 'draft',
                                      270 if ordinary else 30, sid, 3)
        print('equal drafts A/B', *ids, 'qty 3 total', rows[0].total_amount)
    return cart, token, *ids


async def _write(db, buyer, cart, **kwargs):
    new = await prepare(db, buyer, cart, **kwargs)
    oid = await _persist(db, buyer, new)
    await OrderCommandService(db).cancel_order(kwargs['replaces'], updated_by=str(buyer.actor))
    return oid


@pytest.mark.parametrize('ordinary', [False, True])
async def test_signed_draft_not_interchangeable(world, monkeypatch, ordinary):
    buyer = _buyer(world)
    cart, plain, a, b = await _drafts(world, buyer, ordinary=ordinary)
    assert plain.startswith('s1.' if ordinary else 'p2.')
    before = await facts(world)
    async with world['session']() as db, db.begin():
        original, token = await preview(db, buyer, cart, replaces=a)
        claims = wire.read_for_lookup(token)
        assert token.startswith('p3.') and claims['replacement']['id'] == str(a)
        assert claims['exp'] - claims['iat'] == 900 and len(token) <= 100000
        print('P3 token_chars', len(token))
        _, other_token = await preview(db, buyer, cart, replaces=b)
        assert wire.read_for_lookup(other_token)['replacement']['id'] == str(b)
        forged = claims | {'replacement': claims['replacement'] | {'id': str(b)}}
        body = wire._encode(canonical_bytes(forged))
        with _reject('QUOTE_INVALID'):
            wire.read_for_lookup('p3.' + body + '.' + token.split('.')[-1])
        with _reject('QUOTE_INVALID'):
            wire.read_for_lookup('p2.' + token[3:])
        if ordinary:
            # Even a correctly signed S1 extension must not acquire P3 authority.
            extended = wire.s1.sign_quote(wire.read_for_lookup(plain) | {'replacement': claims['replacement']})
            with _reject('QUOTE_CONTEXT_CHANGED'):
                await prepare(db, buyer, cart, token=extended, request_key=uuid4().hex, replaces=a)
        for offer, target in ((plain, a), (plain, b), (token, None), (token, b)):
            with _reject('QUOTE_CONTEXT_CHANGED'):
                await prepare(db, buyer, cart, token=offer, request_key=uuid4().hex, replaces=target)
    assert await facts(world) == before
    args = dict(token=token, request_key=uuid4().hex, replaces=a)
    async with world['session']() as db, db.begin():
        oid = await _write(db, buyer, cart, **args)
    after = await facts(world)
    assert after == dict(before, orders=3, items=3)
    async with world['session']() as db, db.begin():
        assert await db.scalar(text('SELECT replaces_order_id FROM orders WHERE id=:id'), dict(id=oid)) == a
        assert await db.scalar(text("SELECT id FROM orders WHERE status='cancelled'")) == a
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, buyer, cart, token=token, request_key=uuid4().hex, replaces=b)
        with _reject('DRAFT_REPLACEMENT_NOT_ALLOWED'):
            await prepare(db, buyer, cart, **(args | {'request_key': uuid4().hex}))
        monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: claims['exp'] + 5))
        for changes in ({'replaces': b}, {'replaces': b, 'token': other_token}, {'replaces': None}):
            with _reject('ORDER_CREATE_IDEMPOTENCY_CONFLICT'):
                await prepare(db, buyer, cart, **(args | changes))
        assert await prepare(db, buyer, cart, **args) == Committed(oid, original)
        assert await read_snapshot(db, buyer, oid) == Committed(oid, original)
        assert (await db.execute(text("""DELETE FROM role_permissions
            WHERE permission_id IN (SELECT id FROM permissions WHERE code='orders:update')"""))).rowcount
        with _reject('PERMISSION_DENIED'):
            await prepare(db, buyer, cart, **args)
        with _reject('PERMISSION_DENIED'):
            await preview(db, buyer, cart, replaces=b)
        # Revoke update independently of ordinary creation authority.
        await preview(db, buyer, cart)
    assert await facts(world) == after


async def test_replacement_scope_and_client_ownership(world, other_world):
    buyer, client = _buyer(world), _buyer(world, 'client-create')
    cart, _, a, b = await _drafts(world, client)
    async with world['session']() as db, db.begin():
        _, token = await preview(db, client, cart, replaces=a)
        foreign = replace(buyer, retailer=UUID(other_world['rid']))
        await db.execute(text("""INSERT INTO public.wholesaler_retailer_bindings
            (wholesaler_id,retailer_id,status,outstanding_balance) VALUES (:wid,:rid,'active',0)"""),
            dict(wid=buyer.wholesaler, rid=foreign.retailer))
        with _reject('ORDER_NOT_FOUND'):
            await preview(db, foreign, cart, replaces=a)
        _, merchant_token = await preview(db, buyer, cart, replaces=b)
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, foreign, cart, token=merchant_token, replaces=b, request_key=uuid4().hex)
        with _reject('REORDER_CONTEXT_REQUIRED'):
            await preview(db, _buyer(world, 'client-reorder'), cart, replaces=b)
        reorder = _buyer(world, 'client-reorder')
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, reorder, cart, token=merchant_token, request_key=uuid4().hex, replaces=b)
        item = await db.scalar(text('SELECT id FROM order_items WHERE order_id=:id'), {'id': a})
        repeat = Cart(cart.items, a, (ReorderSelection(source_item_id=str(item), action='keep'),))
        _, repeat_token = await preview(db, reorder, repeat)
        with _reject('REORDER_CONTEXT_REQUIRED'):
            await prepare(db, reorder, repeat, token=repeat_token, request_key=uuid4().hex, replaces=b)
    async with other_world['session']() as db:
        with _reject('ORDER_NOT_FOUND'):
            await preview(db, _buyer(other_world), cart, replaces=a)
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, _buyer(other_world), cart, token=merchant_token, replaces=b, request_key=uuid4().hex)
    async with world['session']() as db, db.begin():
        oid = await _write(db, client, cart, token=token, request_key=uuid4().hex, replaces=a)
        other = await _write(db, buyer, cart, token=merchant_token, request_key=uuid4().hex, replaces=b)
        assert oid != other
        with _reject('DRAFT_REPLACEMENT_NOT_ALLOWED'):
            await preview(db, client, cart, replaces=other)


@pytest.mark.parametrize('mutation,code', [
    ("UPDATE orders SET notes='edited' WHERE id=:a", 'DRAFT_REPLACEMENT_STALE'),
    ("UPDATE order_items SET quantity=4 WHERE order_id=:a", 'DRAFT_REPLACEMENT_STALE'),
    ("UPDATE orders SET status='cancelled' WHERE id=:a", 'DRAFT_REPLACEMENT_NOT_ALLOWED'),
    ("UPDATE orders SET status='confirmed' WHERE id=:a", 'DRAFT_REPLACEMENT_NOT_ALLOWED'),
])
async def test_target_changed_since_preview(world, mutation, code):
    buyer = _buyer(world)
    cart, _, a, _ = await _drafts(world, buyer)
    async with world['session']() as db, db.begin():
        _, token = await preview(db, buyer, cart, replaces=a)
        assert (await db.execute(text(mutation), {'a': a})).rowcount == 1
    before = await facts(world)
    async with world['session']() as db, db.begin():
        with _reject(code):
            await prepare(db, buyer, cart, token=token, replaces=a, request_key=uuid4().hex)
    assert await facts(world) == before


async def test_concurrent_replacement_new_key(world):
    buyer = _buyer(world)
    cart, _, a, _ = await _drafts(world, buyer)
    async with world['session']() as db:
        _, token = await preview(db, buyer, cart, replaces=a)

    async def leader(db):
        return await _write(db, buyer, cart, token=token, request_key=uuid4().hex, replaces=a)

    async def follower(db):
        with _reject('DRAFT_REPLACEMENT_NOT_ALLOWED'):
            await prepare(db, buyer, cart, token=token, request_key=uuid4().hex, replaces=a)

    oid, _ = await _interleave(world, leader, follower, waiting_sql='FOR UPDATE')
    async with world['session']() as db:
        assert (await db.execute(text('SELECT id FROM orders WHERE replaces_order_id=:a'),
                                 {'a': a})).scalar_one() == oid


@pytest.mark.parametrize('ordinary', [False, True])
async def test_pre_r8_replacement_receipt_only(world, ordinary):
    buyer = _buyer(world)
    cart, token, a, b = await _drafts(world, buyer, ordinary=ordinary)
    key = uuid4().hex
    async with world['session']() as db, db.begin():
        # Reconstruct the R7 stored row, never ask R8 to authorize a legacy replacement.
        snapshot = await prepare(db, buyer, cart, token=token, request_key=key)
        fields = snapshot.fields
        seen, saved = fields['quote_seen'], fields['quote_resolved']
        fields['replaces_order_id'] = a
        if ordinary:
            fingerprint = accepted_fingerprint(seen, notes=None, replaces_order_id=a)
        else:
            fingerprint = sha256(canonical_bytes(dict(version=2, key=fields['creation_key_digest'],
                seen=seen, resolved=saved, notes=None, replaces=str(a)))).hexdigest()
        fields['creation_fingerprint'] = fingerprint
        oid = await _persist(db, buyer, snapshot)
    async with world['session']() as db, db.begin():
        assert await read_snapshot(db, buyer, oid) == Committed(oid, saved)
        assert await prepare(db, buyer, cart, token=token, request_key=key, replaces=a) == Committed(oid, saved)
        with _reject('ORDER_CREATE_IDEMPOTENCY_CONFLICT'):
            await prepare(db, buyer, cart, token=token, request_key=key, replaces=b)
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, buyer, cart, token=token, request_key=uuid4().hex, replaces=b)


async def test_wait_for_target_until_expiry(world, monkeypatch):
    buyer = _buyer(world)
    cart, _, a, _ = await _drafts(world, buyer)
    async with world['session']() as db:
        _, token = await preview(db, buyer, cart, replaces=a)
    exp = wire.read_for_lookup(token)['exp']
    clock = [exp - 1]
    monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: clock[0]))
    before = await facts(world)

    async def leader(db):
        await db.execute(text('SELECT id FROM orders WHERE id=:a FOR UPDATE'), {'a': a})

        @event.listens_for((await db.connection()).sync_connection, 'commit', once=True)
        def expire(_):
            clock[0] = exp

    async def follower(db):
        with _reject('QUOTE_EXPIRED'):
            await prepare(db, buyer, cart, token=token, replaces=a, request_key=uuid4().hex)

    await _interleave(world, leader, follower, waiting_sql='FOR UPDATE')
    assert await facts(world) == before


async def test_long_draft_revision_and_history(world):
    buyer = _buyer(world)
    async with world['session']() as db, db.begin():
        pairs = [await _pair(db, world) for _ in range(50)]
        await db.execute(text('UPDATE catalog_products SET name=:name'), {'name': ('饮料🧃Majiشرب' * 30)[:255]})
        await db.execute(text("""UPDATE skus SET display_label=:label,
            sku_code=repeat('瓶',32)||replace(id::text,'-','')"""), {'label': '箱🧃' * 16})
        cart = Cart(tuple((sid, 1) for case, bottle, _ in pairs for sid in (case, bottle)))
        _, token = await preview(db, buyer, cart)
        a = await _persist(db, buyer, await prepare(db, buyer, cart, token=token, request_key=uuid4().hex))
    async with world['session']() as db, db.begin():
        quote, token = await preview(db, buyer, cart, replaces=a)
        assert len(quote['lines']) == 100 and len(token) <= 100000
        print('P3 rows 100 json_bytes', len(canonical_bytes(quote)), 'token_chars', len(token))
        oid = await _write(db, buyer, cart, token=token, request_key=uuid4().hex, replaces=a)
    async with world['session']() as db:
        assert await read_snapshot(db, buyer, oid) == Committed(oid, quote)
