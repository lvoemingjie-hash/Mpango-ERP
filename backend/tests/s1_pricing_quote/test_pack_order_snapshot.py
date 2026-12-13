"""Real PG16 registrations and JSONB round trips. No production route change."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, text

from core.domain.pack_pricing import PriceRefused
from crud.order import create_order
from models.order import OrderStatus
from schemas.reorder import ReorderSelection
from services import pack_quote_signature as wire
from services import pricing_quote_service as s1
from services.order_creation_service import accepted_fingerprint
from services.pack_order_snapshot import Buyer, Cart, Committed, NewSnapshot, prepare, preview, read_snapshot
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, _base, _pair, _policy

pytestmark = pytest.mark.asyncio


def _buyer(w, operation='merchant-create'):
    actor = w['actor'] if operation == 'merchant-create' else w['customer']
    return Buyer(UUID(w['wid']), UUID(w['rid']), UUID(actor), operation)


@contextmanager
def _reject(code):
    with pytest.raises(HTTPException) as exc:
        yield
    assert exc.value.detail['code'] == code
    print('rejected', code)


async def _persist(db, buyer, snapshot, *, notes=None, confirmed=False):
    """Test-only bridge to the existing writer. No status command or inventory mutation."""
    assert isinstance(snapshot, NewSnapshot)
    quote = snapshot.fields['quote_resolved']
    items = [dict(sellable_unit_id=x['sku_id'], product_name=x['product_name'], sku_code=x['sku_code'],
                  unit_snapshot=x['unit'], package_quantity_snapshot=Decimal(x['package_quantity']),
                  display_label_snapshot=x['display_label'], quantity=x['quantity'],
                  unit_price=Decimal(x['unit_price'])) for x in quote['lines']]
    order = await create_order(db, str(buyer.wholesaler), str(buyer.retailer), items, notes, str(buyer.actor))
    for key, value in snapshot.fields.items():
        setattr(order, key, value)
    if confirmed:
        order.status = OrderStatus.CONFIRMED
    await db.flush()
    return order.id


async def test_committed_replay_vs_new_intent(world, monkeypatch):
    w, buyer = world, _buyer(world)
    key = uuid4().hex
    async with w['session']() as db, db.begin():
        c, b, group = await _pair(db, w)
        cart = Cart(((b, 3), (c, 1)))
        quote, token = await preview(db, buyer, cart)
        args = dict(token=token, request_key=key, notes='original')
        new = await prepare(db, buyer, cart, **args)
        assert new.fields['quote_resolved'] == quote and quote['total'] == '150.00'
        async with db.begin_nested():
            oid = await _persist(db, buyer, new, notes='original', confirmed=True)
            with _reject('ORDER_COMMIT_UNPROVEN'):
                await read_snapshot(db, buyer, oid)
        # Savepoint release still leaves the row pending in the outer transaction.
        with _reject('ORDER_COMMIT_UNPROVEN'):
            await prepare(db, buyer, cart, **args)
    async with w['session']() as db, db.begin():
        await _base(db, w, c, 108, 0)
        _, changed = await preview(db, buyer, cart)
        with _reject('ORDER_CREATE_IDEMPOTENCY_CONFLICT'):
            await prepare(db, buyer, cart, **(args | {'token': changed}))
        await _policy(db, w, group, BAN, 1)
    async with w['session']() as db, db.begin():
        exp = wire.read_for_lookup(token)['exp']
        monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: exp))
        with _reject('QUOTE_EXPIRED'):
            await prepare(db, buyer, cart, token=token, request_key=uuid4().hex)
        with _reject('ORDER_CREATE_IDEMPOTENCY_CONFLICT'):
            await prepare(db, buyer, cart, **(args | {'notes': 'other'}))
        with _reject('ORDER_CREATE_IDEMPOTENCY_CONFLICT'):
            await prepare(db, buyer, Cart(((b, 4), (c, 1))), **args)
        sql = []
        conn = (await db.connection()).sync_connection

        @event.listens_for(conn, 'before_cursor_execute')
        def record(conn, cursor, statement, params, context, many):
            sql.append(statement)

        receipt = await prepare(db, buyer, cart, **args)
        assert receipt == Committed(oid, quote)
        assert await read_snapshot(db, buyer, oid) == receipt
        assert not any('retailer_prices' in s or 'inventory_pack_groups' in s or 'base_price' in s for s in sql)
        assert await db.scalar(text('SELECT count(*) FROM orders')) == 1
        print('confirmed fixture: post-change total=150.00, no price reads, one persisted order')
        assert (await db.execute(text('DELETE FROM user_roles WHERE user_id=:u'), {'u': buyer.actor})).rowcount
        with _reject('PERMISSION_DENIED'):
            await prepare(db, buyer, cart, **args)


async def test_ordinary_and_bound_s1(world):
    w, buyer = world, _buyer(world)
    key = uuid4().hex
    async with w['session']() as db, db.begin():
        sid = UUID(w['sku'])
        cart = Cart(((sid, 2),))
        _, token = await preview(db, buyer, cart)
        assert token.startswith('s1.')
        original = s1.read_quote(token)
        assert len(token) < 100000
        print('ordinary S1 token_chars', len(token))
        padded = dict(original, padding='')
        padded['padding'] = 'x' * (74964 - len(s1.canonical_bytes(padded)))
        near = s1.sign_quote(padded)
        assert len(near) == 99999 and wire.read_for_lookup(near) == padded
        padded['padding'] += 'x'
        with _reject('QUOTE_BUDGET_EXCEEDED'):
            s1.sign_quote(padded)
        assert 'basis' not in original['lines'][0]
        await _base(db, w, sid, 100, 0)
        await _base(db, w, sid, 90, 1)
        new = await prepare(db, buyer, cart, token=token, request_key=key)
        assert new.fields['creation_fingerprint'] == accepted_fingerprint(original, notes=None)
        assert new.fields['quote_seen']['lines'][0]['revision'] == 0
        assert new.fields['quote_resolved']['lines'][0]['revision'] == 2
        oid = await _persist(db, buyer, new)
    async with w['session']() as db, db.begin():
        replay = await prepare(db, buyer, cart, token=token, request_key=key)
        assert replay.order_id == oid
        assert replay.resolved['purpose'] == s1.PURPOSE
        c, b, _ = await _pair(db, w, bottle_price=10)
        old = await s1.build_quote(db, wholesaler_id=w['wid'], retailer_id=w['rid'],
                                   actor_id=w['actor'], operation=buyer.operation,
                                   items=[dict(sellable_unit_id=b, quantity=2)])
        with _reject('PRICE_PREVIEW_STALE'):
            await prepare(db, buyer, Cart(((b, 2),)), token=s1.sign_quote(old), request_key=uuid4().hex)


async def test_tamper_expiry_context_and_dependencies(world, other_world, monkeypatch):
    w, buyer = world, _buyer(world)
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w)
        cart = Cart(((b, 3),))
        quote, token = await preview(db, buyer, cart)
        assert token.startswith('p2.')
        claims = wire.read_for_lookup(token)
        assert claims['exp'] - claims['iat'] == 900 and wire.matches(claims, quote)
        with _reject('QUOTE_INVALID'):
            s1.read_quote(token)
        incomplete = claims.copy()
        del incomplete['consent']
        body = wire._encode(s1.canonical_bytes(incomplete))
        with _reject('QUOTE_INVALID'):
            wire.read_for_lookup(f'p2.{body}.{wire._mac(body)}')
        for bad in ('s1.' + token[3:], token[:-1] + ('B' if token[-1] == 'A' else 'A'),
                    'p2.' + 'x' * 99998, token + '=', token.replace('.', '.😀', 1)):
            with _reject('QUOTE_INVALID'):
                wire.read_for_lookup(bad)
        for field in quote['lines'][0]['basis']:
            broken = deepcopy(quote)
            del broken['lines'][0]['basis'][field]
            with pytest.raises(PriceRefused, match='QUOTE_DEPENDENCIES_INVALID'):
                wire.issue(broken)
        missing = deepcopy(quote)
        del missing['lines'][0]['basis']
        with pytest.raises(PriceRefused, match='QUOTE_DEPENDENCIES_INVALID'):
            wire.issue(missing)
        forged = deepcopy(quote)
        forged['lines'][0]['basis']['bottles_per_case'] = 10
        assert not wire.matches(claims, forged)
        foreign = UUID(other_world['rid'])
        await db.execute(text("""INSERT INTO public.wholesaler_retailer_bindings
            (wholesaler_id,retailer_id,status,outstanding_balance) VALUES (:wid,:rid,'active',0)"""),
            dict(wid=buyer.wholesaler, rid=foreign))
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, replace(buyer, retailer=foreign), cart, token=token, request_key=uuid4().hex)
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, _buyer(other_world), cart, token=token, request_key=uuid4().hex)
        monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: claims['exp'] - 1))
        assert isinstance(await prepare(db, buyer, cart, token=token, request_key=uuid4().hex), NewSnapshot)
        monkeypatch.setattr(wire, 'time', SimpleNamespace(time=lambda: claims['exp']))
        with _reject('QUOTE_EXPIRED'):
            await prepare(db, buyer, cart, token=token, request_key=uuid4().hex)
        assert not await db.scalar(text('SELECT count(*) FROM orders'))
    async with other_world['session']() as db:
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await prepare(db, _buyer(other_world), cart, token=token, request_key=uuid4().hex)


async def test_same_money_different_consent(world):
    w, buyer = world, _buyer(world)
    async with w['session']() as db, db.begin():
        c, b, g = await _pair(db, w)
        cart = Cart(((b, 3),))
        for cause in ('case ABA', 'policy ABA', 'explicit instead of derived'):
            before, token = await preview(db, buyer, cart)
            if cause == 'case ABA':
                await _base(db, w, c, 108, 0)
                await _base(db, w, c, 120, 1)
            elif cause == 'policy ABA':
                await _policy(db, w, g, BAN, 1)
                await _policy(db, w, g, AUTO, 2)
            else:
                await _base(db, w, b, 10, 0)
            after, _ = await preview(db, buyer, cart)
            assert s1.economic_lines(before) == s1.economic_lines(after)
            with _reject('PRICE_PREVIEW_STALE'):
                await prepare(db, buyer, cart, token=token, request_key=uuid4().hex)
            print(cause, before['total'])
        _, explicit = await preview(db, buyer, cart)
        await _base(db, w, c, 100, 2)
        assert isinstance(await prepare(db, buyer, cart, token=explicit, request_key=uuid4().hex), NewSnapshot)



async def test_long_multilingual_cart_and_reorder_roundtrip(world):
    w = world
    origin, client = _buyer(w), _buyer(w, 'client-reorder')
    async with w['session']() as db, db.begin():
        pairs = [await _pair(db, w) for _ in range(50)]
        plain = UUID(w['sku'])
        basket = [(pairs[0][1], 3), (plain, 1)] + [(c, 1) for c, b, g in pairs[:-1]]
        basket += [(b, 3) for c, b, g in pairs[1:]]
        name = ('饮料🧃Majiشرب' * 30)[:255]
        label = '箱🧃' * 16
        await db.execute(text('UPDATE catalog_products SET name=:name'), {'name': name})
        await db.execute(text("""UPDATE skus SET display_label=:label,
            sku_code=repeat('瓶',32)||replace(id::text,'-','')"""), {'label': label})
        for n in (1, 10, 100):
            cart = Cart(tuple(basket[:n]))
            full, token = await preview(db, origin, cart)
            assert len(full['lines']) == n and len(token) <= s1.QUOTE_TOKEN_MAX_LENGTH
            assert all(len(x['product_name']) == 255 and len(x['sku_code']) == 64
                       and x['display_label'] == label for x in full['lines'])
            print('P2 rows', n, 'json_bytes', len(s1.canonical_bytes(full)), 'token_chars', len(token))
        # Measure the old wire cost of carrying full labels, without changing its budget.
        oversized = s1.canonical_bytes(full)
        print('full payload S1 envelope chars', 3 + len(wire._encode(oversized)) + 1 + 43)
        with _reject('QUOTE_BUDGET_EXCEEDED'):
            s1.sign_quote(full)
        saved = await prepare(db, origin, cart, token=token, request_key=uuid4().hex)
        assert saved.fields['quote_resolved'] == full
        oid = await _persist(db, origin, saved, confirmed=True)

    key = uuid4().hex
    async with w['session']() as db, db.begin():
        item_ids = (await db.scalars(text('SELECT id FROM order_items WHERE order_id=:id'), {'id': oid})).all()
        selections = tuple(ReorderSelection(source_item_id=str(i), action='keep') for i in item_ids)
        repeat = Cart(tuple(reversed(basket)), oid, selections)
        original, token = await preview(db, client, repeat)
        assert len(original['reorder']['source_lines']) == len(original['reorder']['selections']) == 100
        assert original['lines'] == full['lines']
        assert len(token) <= 100000
        print('P2 reorder rows 100 json_bytes', len(s1.canonical_bytes(original)),
              'audit_bytes', len(s1.canonical_bytes(original['reorder'])), 'token_chars', len(token))
        altered = deepcopy(original)
        altered['reorder']['selections'][0]['action'] = 'remove'
        assert not wire.matches(wire.read_for_lookup(token), altered)
        with _reject('REORDER_SELECTION_INVALID'):
            await prepare(db, client, replace(repeat, selections=selections[:-1]), token=token, request_key=key)
        fresh = await prepare(db, client, repeat, token=token, request_key=key)
        new_id = await _persist(db, client, fresh)
    async with w['session']() as db, db.begin():
        reply = await prepare(db, client, repeat, token=token, request_key=key)
        assert reply == Committed(new_id, original)
        assert await db.scalar(text('SELECT count(*) FROM order_items WHERE order_id=:id'), {'id': new_id}) == 100
        print('PG JSONB and all 100 order items matched, including complete reorder')


async def test_damaged_commit_and_revoked_client(world):
    buyer = _buyer(world, 'client-create')
    key = uuid4().hex
    async with world['session']() as db, db.begin():
        _, b, _ = await _pair(db, world)
        cart = Cart(((b, 3),))
        _, token = await preview(db, buyer, cart)
        new = await prepare(db, buyer, cart, token=token, request_key=key)
        oid = await _persist(db, buyer, new)
    async with world['session']() as db:
        await db.execute(text("""UPDATE public.wholesaler_retailer_bindings
            SET tenant_user_id=NULL WHERE retailer_id=:rid"""), {'rid': buyer.retailer})
        with _reject('NO_RETAILER_LINK'):
            await prepare(db, buyer, cart, token=token, request_key=key)
        await db.rollback()
    async with world['session']() as db, db.begin():
        await db.execute(text("""UPDATE orders SET quote_resolved =
            quote_resolved #- '{lines,0,basis,case_revision}' WHERE id=:oid"""), {'oid': oid})
    async with world['session']() as db:
        with _reject('ORDER_SNAPSHOT_INVALID'):
            await prepare(db, buyer, cart, token=token, request_key=key)



async def test_existing_s1_http_receipt(world, r1_client):
    """Consume an actual old route's persisted record, not a reconstructed response."""
    from tests.s1_pricing_quote import test_http

    buyer, key = _buyer(world), uuid4().hex
    legacy = await test_http.preview(r1_client, world)
    result = await test_http.submit(r1_client, world, legacy, key=key)
    assert result.status_code == 201
    cart = Cart(((UUID(world['sku']), 2),))
    async with world['session']() as db, db.begin():
        oid = await db.scalar(text('SELECT id FROM orders'))
        stored = await read_snapshot(db, buyer, oid)
        reply = await prepare(db, buyer, cart, token=legacy['quote_token'], request_key=key, notes='S1')
        assert stored == reply and stored.resolved['total'] == '180.00'
        assert await db.scalar(text('SELECT count(*) FROM orders')) == 1
        print('existing HTTP S1 receipt: original order and fingerprint matched')



async def test_waiting_same_key_and_current_access(world):
    from tests.s1_pricing_quote.test_review_r2 import _interleave

    buyer, key = _buyer(world), uuid4().hex
    async with world['session']() as db, db.begin():
        c, b, _ = await _pair(db, world)
        cart = Cart(((c, 1), (b, 3)))
        original, token = await preview(db, buyer, cart)

    async def writer(db):
        new = await prepare(db, buyer, cart, token=token, request_key=key)
        return await _persist(db, buyer, new)

    async def retry(db):
        return await prepare(db, buyer, cart, token=token, request_key=key)

    oid, reply = await _interleave(world, writer, retry, waiting_sql='pg_advisory_xact_lock')
    assert reply == Committed(oid, original)
    async with world['session']() as db:
        assert await db.scalar(text('SELECT count(*) FROM orders')) == 1
    async with world['session']() as db:
        await db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'))
        with _reject('QUOTE_AUTH_SNAPSHOT_INVALID'):
            await retry(db)
