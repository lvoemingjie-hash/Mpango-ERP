"""R9B. Exercise the internal JSON boundary against real tenant sessions."""
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
import json
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from repositories.pricing_repository import set_price
from schemas.reorder import ReorderSelection
from services import pack_quote_signature as wire
from services import reorder_service as reorder
from services import pricing_quote_service as s1
from services.pack_order_snapshot import Cart, NewSnapshot, prepare
from services.pack_quote_adapter import client_quote, merchant_quote
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_pack_order_snapshot import _buyer, _persist, _reject
from tests.s1_pricing_quote.test_pack_price_resolver import AUTO, BAN, PricingMode, _base, _pair, _policy
from tests.s1_pricing_quote.test_pack_quote_replacement import _drafts

pytestmark = pytest.mark.asyncio


def _body(*pairs):
    return dict(items=[dict(sellable_unit_id=str(sid), quantity=q) for sid, q in pairs])


def _identity(w, client):
    return (dict(wholesaler=UUID(w['wid']), actor=UUID(w['customer']), retailer=UUID(w['rid']))
            if client else dict(wholesaler=UUID(w['wid']), actor=UUID(w['actor'])))


async def _offer(db, w, body, client=False, **options):
    if client:
        return await client_quote(db, body, **_identity(w, True), **options)
    return await merchant_quote(db, dict(retailer_id=w['rid'], **body), **_identity(w, False), **options)


def _check(view, version, intent='create'):
    assert view['intent'] == intent
    fields = {'quote_token', 'signature_version', 'currency', 'country', 'total',
              'expires_at', 'lines', 'reconsent_reason', 'intent'}
    assert set(view) == fields | {'create': set(), 'replace': {'replaces_order_id'},
                                  'reorder': {'source_order_id', 'selections'}}[intent]
    token = view['quote_token']
    assert token.startswith(version.lower() + '.') and view['signature_version'] == version
    assert len(token) <= 100000
    claims = wire.read_for_lookup(token)
    assert view['expires_at'] == claims['exp'] == claims['iat'] + 900
    for line in view['lines']:
        assert set(line) == {'sku_id', 'sku_code', 'product_name', 'quantity', 'unit',
                             'package_quantity', 'display_label', 'unit_price', 'subtotal',
                             'revision', 'source'}
    if version != 'S1':
        assert not {'lines', 'source_lines', 'basis', 'actor', 'retailer'} & claims.keys()
    return claims


def _example(side, body, view):
    public = {k: v for k, v in view.items() if k != 'quote_token'}
    print('R9B_SAMPLE', json.dumps(dict(side=side, request=body, response_without_token=public)))


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_two_channels_and_two_currencies(world):
    w = world
    rid = UUID(w['rid'])
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w, mode=AUTO)
        body = _body((c, 1), (b, 3))
        for step, (expected, source) in enumerate([
            (150, 'DERIVED_BASE_CASE'), (135, 'DERIVED_RETAILER_CASE'),
            (144, 'BASE_PRICE'), (141, 'RETAILER_OVERRIDE'),
        ]):
            if step == 1:
                await set_price(db, rid, c, Decimal(108))
            if step == 2:
                await _base(db, w, b, 12, 0)
            if step == 3:
                await set_price(db, rid, b, Decimal(11))
            for client in (False, True):
                with patch.object(wire, 'issue', wraps=wire.issue) as issue:
                    result = await _offer(db, w, body, client)
                    issue.assert_called_once()
                _check(result, 'P2')
                assert result['currency'] == w['currency']
                assert result['total'] == str(expected) + ('.00' if w['currency'] == 'KES' else '')
                assert len(result['lines']) == 2
                rows = {UUID(i['sku_id']): i for i in result['lines']}
                assert (rows[c]['unit'], rows[c]['quantity']) == ('box', 1)
                assert (rows[b]['unit'], rows[b]['quantity'], rows[b]['source']) == ('bottle', 3, source)
                assert Decimal(rows[c]['subtotal']) == (108 if step else 120)
                assert Decimal(rows[b]['subtotal']) == [30, 27, 36, 33][step]
                print('R9B_MATRIX', w['currency'], client, source, result['total'])
                if step == 1:
                    _example('client' if client else 'merchant',
                             body if client else dict(retailer_id=w['rid'], **body), result)
                buyer = _buyer(w, 'client-create' if client else 'merchant-create')
                new = await prepare(db, buyer, Cart(((c, 1), (b, 3))),
                                    token=result['quote_token'], request_key=uuid4().hex)
                assert isinstance(new, NewSnapshot)
        assert not await db.scalar(text('SELECT count(*) FROM orders'))


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_price_guards(world):
    w, rid = world, UUID(world['rid'])
    async with w['session']() as db, db.begin():
        c, b, group = await _pair(db, w, case_price=100)
        await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:b,18),(:c,2)'),
                         dict(c=c, b=b))
        bottle = _body((b, 1))
        for client in (True, False):
            with _reject('BOTTLE_PRICE_NOT_EXACT'):
                await _offer(db, w, bottle, client)
        await _base(db, w, b, 12, 0)
        assert Decimal((await _offer(db, w, bottle))['total']) == 12
        await _policy(db, w, group, BAN, 1)
        for client in (True, False):
            with _reject('BOTTLE_SALE_DISABLED'):
                await _offer(db, w, bottle, client)
            assert Decimal((await _offer(db, w, _body((c, 1)), client))['total']) == 100
        _, dormant, _ = await _pair(db, w, mode=PricingMode.LEGACY)
        await set_price(db, rid, dormant, Decimal(7))
        with _reject('BASE_PRICE_REQUIRED'):
            await _offer(db, w, _body((dormant, 1)), True)
        _, explicit, _ = await _pair(db, w, mode=PricingMode.EXPLICIT_ONLY)
        with _reject('BOTTLE_PRICE_REQUIRED'):
            await _offer(db, w, _body((explicit, 1)))
        await set_price(db, rid, explicit, Decimal(13))
        assert Decimal((await _offer(db, w, _body((explicit, 1))))['total']) == 13
        await set_price(db, rid, explicit, Decimal(13), retire=True)
        with _reject('BOTTLE_PRICE_REQUIRED'):
            await _offer(db, w, _body((explicit, 1)))
        await db.execute(text('UPDATE skus SET is_deleted=true WHERE id=:b'), dict(b=b))
        with _reject('PACK_BINDING_INVALID'):
            await _offer(db, w, _body((c, 1)))


async def test_request_boundary(world):
    w = world
    valid = dict(sku_code='BOX', quantity=1)
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w)
        for client in (False, True):
            for field in ['unit_price', 'subtotal', 'basis', 'policy_revision', 'tenant_id', 'actor']:
                for bad in [dict(items=[valid], **{field: 1}), dict(items=[dict(valid, **{field: 1})])]:
                    with _reject('VALIDATION_ERROR'):
                        await _offer(db, w, bad, client)
            for quantity in (0, 10001, True, 1.5, '1', None):
                with _reject('VALIDATION_ERROR'):
                    await _offer(db, w, dict(items=[dict(valid, quantity=quantity)]), client)
            with _reject('SELLABLE_UNIT_NOT_FOUND'):
                await _offer(db, w, dict(items=[dict(valid, sellable_unit_id=str(c))]), client)
            with _reject('QUOTE_DUPLICATE_LINE'):
                await _offer(db, w, dict(items=[valid, *_body((w['sku'], 1))['items']]), client)
            with _reject('VALIDATION_ERROR'):
                await _offer(db, w, dict(items=[valid] * 101), client)
            both = dict(valid, sellable_unit_id=w['sku'])
            _check(await _offer(db, w, dict(items=[both]), client), 'S1')
            _check(await _offer(db, w, dict(items=[valid, *_body((b, 2))['items']]), client), 'P2')
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await _offer(db, w, dict(items=[valid], retailer_id=w['rid']), True)
        with _reject('RETAILER_REQUIRED'):
            await merchant_quote(db, dict(items=[valid]), **_identity(w, False))


async def test_customer_and_tenant_authority(world, other_world):
    w = world
    remote = UUID(other_world['rid'])
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w)
        body = _body((b, 3))
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await _offer(db, other_world, body)
        with _reject('RETAILER_NOT_BOUND'):
            await merchant_quote(db, dict(body, retailer_id=str(remote)), **_identity(w, False))
        await db.execute(text("""INSERT INTO public.wholesaler_retailer_bindings
            (wholesaler_id,retailer_id,status,outstanding_balance) VALUES (:wid,:rid,'active',0)"""),
                         dict(wid=UUID(w['wid']), rid=remote))
        await set_price(db, remote, c, Decimal(108))
        result = await merchant_quote(db, dict(body, retailer_id=str(remote)), **_identity(w, False))
        assert result['total'] == '27.00'
        for client in (False, True):
            assert (await _offer(db, w, body, client))['total'] == '30.00'
        with _reject('NO_RETAILER_LINK'):
            await client_quote(db, body, **dict(_identity(w, True), retailer=remote))
        with _reject('QUOTE_CONTEXT_CHANGED'):
            await _offer(db, w, body, previous_token=result['quote_token'])
        await db.execute(text('UPDATE public.wholesaler_retailer_bindings SET is_deleted=true WHERE retailer_id=:rid'),
                         dict(rid=UUID(w['rid'])))
        for client in (False, True):
            with _reject('RETAILER_NOT_BOUND'):
                await _offer(db, w, body, client)
        await db.execute(text('DELETE FROM user_roles WHERE user_id IN (:actor,:customer)'),
                         dict(actor=UUID(w['actor']), customer=UUID(w['customer'])))
        for client in (False, True):
            with _reject('PERMISSION_DENIED'):
                await _offer(db, w, body, client)


@pytest.mark.parametrize('client', [False, True])
async def test_draft_specific_and_refresh(world, client):
    w = world
    buyer = _buyer(w, 'client-create' if client else 'merchant-create')
    for plain in (True, False):
        cart, _, a, b = await _drafts(w, buyer, ordinary=plain)
        body = _body(*cart.items)
        async with w['session']() as db, db.begin():
            preview = await _offer(db, w, body, client, replaces=a)
            claims = _check(preview, 'P3', 'replace')
            assert claims['replacement']['id'] == preview['replaces_order_id'] == str(a)
            if not plain:
                _example('client-replace' if client else 'merchant-replace',
                         body if client else dict(retailer_id=w['rid'], **body), preview)
            token = preview['quote_token']
            assert isinstance(await prepare(db, buyer, cart, token=token, request_key=uuid4().hex,
                                            replaces=a), NewSnapshot)
            for target in (None, b):
                with _reject('QUOTE_CONTEXT_CHANGED'):
                    await prepare(db, buyer, cart, token=token, request_key=uuid4().hex, replaces=target)
            await db.execute(text("UPDATE orders SET notes='edited' WHERE id=:a"), dict(a=a))
            changed = await _offer(db, w, body, client, replaces=a, previous_token=token)
            assert changed['reconsent_reason'] == 'REPLACEMENT_CHANGED'
            with _reject('DRAFT_REPLACEMENT_STALE'):
                await prepare(db, buyer, cart, token=token, request_key=uuid4().hex, replaces=a)
            if client:
                with _reject('REORDER_CONTEXT_REQUIRED'):
                    await _offer(db, w, {}, True, source_order_id=a, replaces=b)


async def test_same_issue_deadline_and_reconsent(world, monkeypatch):
    w = world
    now = [int(wire.time.time())]
    clock = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(wire, 'time', clock)
    monkeypatch.setattr(s1, 'time', clock)
    sign = wire.issue

    def tick(snapshot):
        token = sign(snapshot)
        now[0] += 1
        return token

    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w)
        for sid, version in [(UUID(w['sku']), 'S1'), (b, 'P2')]:
            body = _body((sid, 1))
            start = now[0]
            with patch.object(wire, 'issue', side_effect=tick) as issue:
                first = await _offer(db, w, body)
                issue.assert_called_once()
            assert _check(first, version)['exp'] == start + 900
            token = first['quote_token']
            assert (await _offer(db, w, body, previous_token=token))['reconsent_reason'] is None
            with _reject('QUOTE_INVALID'):
                await _offer(db, w, body, previous_token=token + 'x')
            now[0] = first['expires_at']
            refresh = await _offer(db, w, body, previous_token=token)
            assert refresh['reconsent_reason'] == 'QUOTE_EXPIRED'
            assert refresh['expires_at'] == now[0] + 900
        await _base(db, w, c, 108, 0)
        await _base(db, w, c, 120, 1)
        again = await _offer(db, w, body, previous_token=refresh['quote_token'])
        assert again['total'] == refresh['total']
        assert again['reconsent_reason'] == 'QUOTE_TERMS_CHANGED'
        await _base(db, w, b, 10, 0)
        explicit = await _offer(db, w, body, previous_token=again['quote_token'])
        assert explicit['reconsent_reason'] == 'QUOTE_TERMS_CHANGED'
        assert explicit['lines'][0]['source'] == 'BASE_PRICE'


async def _history(db, w, pairs):
    view = await _offer(db, w, _body(*pairs))
    owner = _buyer(w)
    new = await prepare(db, owner, Cart(tuple(pairs)), token=view['quote_token'], request_key=uuid4().hex)
    return await _persist(db, owner, new, confirmed=True)


async def test_reorder_line_decisions(world, other_world):
    w = world
    async with w['session']() as db, db.begin():
        a, b, _ = await _pair(db, w)
        c, d, _ = await _pair(db, w)
        plain = UUID(w['sku'])
        original = await _history(db, w, [(a, 1), (b, 2), (plain, 1)])
        ids = dict((await db.execute(text('SELECT sellable_unit_id,id FROM order_items WHERE order_id=:o'),
                                     dict(o=original))).all())
        decisions = [
            dict(source_item_id=str(ids[a]), action='keep'),
            dict(source_item_id=str(ids[b]), action='replace', sellable_unit_id=str(d), quantity=4),
            dict(source_item_id=str(ids[plain]), action='remove'),
        ]
        repeat = await _offer(db, w, dict(selections=decisions), True, source_order_id=original)
        _check(repeat, 'P2', 'reorder')
        assert repeat['source_order_id'] == str(original)
        assert repeat['selections'] == sorted(decisions, key=lambda x: x['source_item_id'])
        assert repeat['total'] == '160.00'
        _example('client-reorder', dict(selections=decisions), repeat)
        selected = tuple(ReorderSelection(**x) for x in decisions)
        cart = Cart(((a, 1), (d, 4)), original, selected)
        assert isinstance(await prepare(db, _buyer(w, 'client-reorder'), cart,
                                        token=repeat['quote_token'], request_key=uuid4().hex), NewSnapshot)
        with _reject('REORDER_SELECTION_INVALID'):
            await _offer(db, w, dict(selections=decisions[:-1]), True, source_order_id=original)
        with _reject('VALIDATION_ERROR'):
            await _offer(db, w, dict(selections=[dict(decisions[0], unit_price=1)]), True,
                         source_order_id=original)
        ordinary = await _history(db, w, [(plain, 1)])
        simple = await _offer(db, w, {}, True, source_order_id=ordinary)
        claims = _check(simple, 'S1', 'reorder')
        assert 'basis' not in claims['lines'][0]
        selections = tuple(ReorderSelection(**x) for x in simple['selections'])
        assert isinstance(await prepare(db, _buyer(w, 'client-reorder'),
                                        Cart(((plain, 1),), ordinary, selections),
                                        token=simple['quote_token'], request_key=uuid4().hex), NewSnapshot)
        original_audit = reorder._audit
        with patch.object(reorder, '_audit', side_effect=lambda *args: dict(original_audit(*args), private_note=1)):
            with _reject('QUOTE_INVALID'):
                await _offer(db, w, {}, True, source_order_id=ordinary)
        assert simple['source_order_id'] == str(ordinary) and simple['selections'][0]['action'] == 'keep'
    async with other_world['session']() as db, db.begin():
        with _reject('ORDER_NOT_FOUND'):
            await _offer(db, other_world, {}, True, source_order_id=original)


@contextmanager
def _count_sql(connection):
    counts = Counter()

    def record(conn, cursor, statement, parameters, context, many):
        sql = ' '.join(statement.lower().split())
        counts['total'] += 1
        if 'retailer_prices' in sql:
            counts['price'] += 1
        elif 'order_items' in sql or 'from orders' in sql:
            counts['history'] += 1
        elif 'from public.' in sql or 'current_schema()' in sql:
            counts['context'] += 1
        else:
            counts['other'] += 1
        if sql.startswith(('insert ', 'delete ', 'update ')) or 'for update' in sql:
            counts['writes_or_exclusive'] += 1

    event.listen(connection, 'before_cursor_execute', record)
    try:
        yield counts
    finally:
        event.remove(connection, 'before_cursor_execute', record)


async def test_one_price_read_per_preview(world):
    w = world
    async with w['session']() as db, db.begin():
        pairs = [await _pair(db, w) for _ in range(50)]
        basket = [(pairs[0][1], 3), (UUID(w['sku']), 1)]
        basket += [(c, 1) for c, _, _ in pairs[:-1]] + [(b, 3) for _, b, _ in pairs[1:]]
        name = ('饮料🧃Majiشرب' * 30)[:255]
        label = '箱🧃' * 16
        await db.execute(text('UPDATE catalog_products SET name=:name'), dict(name=name))
        await db.execute(text("""UPDATE skus SET display_label=:label,
            sku_code=repeat('A',32)||replace(id::text,'-','')"""), dict(label=label))
        conn = (await db.connection()).sync_connection
        sizes = {}
        for n in (1, 10, 100):
            sample = basket[:n]
            body = dict(items=[dict(sku_code='A' * 32 + sid.hex, quantity=q) for sid, q in sample])
            oid = await _history(db, w, sample)
            for kind in ('merchant', 'client', 'reorder'):
                history = kind == 'reorder'
                with _count_sql(conn) as sql:
                    started = perf_counter()
                    result = await _offer(db, w, {} if history else body, kind != 'merchant',
                                          **(dict(source_order_id=oid) if history else {}))
                    response_bytes = len(json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode())
                    elapsed = (perf_counter() - started) * 1000
                _check(result, 'P2', 'reorder' if history else 'create')
                assert len(result['lines']) == n
                assert all(line['product_name'] == name and len(line['sku_code']) == 64
                           and line['display_label'] == label for line in result['lines'])
                assert sql['price'] == 1 and not sql['writes_or_exclusive']
                assert sql['total'] == sizes.setdefault(kind, sql['total'])
                print('R9B_COST', json.dumps(dict(kind=kind, rows=n, sql=sql, ms=round(elapsed, 3),
                                                 token_chars=len(result['quote_token']), bytes=response_bytes)))


async def test_plain_signature_over_budget_is_not_truncated(world):
    w = world
    async with w['session']() as db, db.begin():
        await db.execute(text("UPDATE catalog_products SET name=repeat('饮',255)"))
        ids = (await db.scalars(text("""
            INSERT INTO skus(sku_code,name,unit,package_quantity,catalog_product_id,is_active,base_price)
            SELECT 'OTHER-' || n,'Unit','Piece',1,:pid,true,10
            FROM generate_series(1,100) AS n RETURNING id
        """), dict(pid=UUID(w['product'])))).all()
        assert len(ids) == 100
        with _reject('QUOTE_BUDGET_EXCEEDED'):
            await _offer(db, w, _body(*[(sid, 1) for sid in ids]))


async def test_quote_does_not_write_or_reveal_retired_prices(world):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w)
        rid = UUID(w['rid'])
        await set_price(db, rid, b, Decimal(123))
        await set_price(db, rid, b, Decimal(123), retire=True)
        sql = text('SELECT to_jsonb(r) FROM retailer_prices r WHERE retailer_id=:rid AND sku_id=:b')
        args = dict(rid=rid, b=b)
        before = await db.scalar(sql, args)
        assert before['is_deleted']
        for client in (False, True):
            offer = await _offer(db, w, _body((b, 1)), client)
            _check(offer, 'P2')
            assert offer['lines'][0]['source'] == 'DERIVED_BASE_CASE'
            assert offer['total'] == '10.00'
        assert before == await db.scalar(sql, args)
