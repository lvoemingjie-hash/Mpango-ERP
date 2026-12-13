"""Real 049 registrations, production price writers, independent PG connections."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from core.domain.pack_pricing import PriceRefused, PricingMode
from repositories.pricing_repository import set_base_price, set_price
from services.pack_price_resolver import CatalogLocks, resolve_prices
from services.pack_pricing_policy import change_pack_policy
from services.pack_quote_consent import (
    consent_bytes, intent_digest, require_committed_match, require_current,
)
from services.pricing_quote_service import (
    build_quote, canonical_bytes, economic_lines, resolve_currency,
)
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_review_r2 import _interleave

pytestmark = pytest.mark.asyncio
AUTO = PricingMode.ALLOW_CASE_FALLBACK
BAN = PricingMode.NO_BOTTLE_SALE


async def _pair(db, w, *, case_price=120, bottle_price=None, mode=AUTO):
    product = UUID(w['product'])
    case, bottle, group = uuid4(), uuid4(), uuid4()
    await db.execute(text("""
        INSERT INTO skus(id,sku_code,name,unit,package_quantity,catalog_product_id,is_active,base_price)
        VALUES (:sid,:code,'Synthetic',:unit,:size,:product,true,:price)
    """), [dict(sid=sid, code=sid.hex, unit=unit, size=size, product=product, price=price)
           for sid, unit, size, price in ((case, 'box', 12, case_price), (bottle, 'bottle', 1, bottle_price))])
    await db.execute(text("""
        INSERT INTO inventory_pack_groups(id,product_id,case_sku_id,bottle_sku_id,bottles_per_case,
                                          created_by,bottle_pricing_mode,pricing_policy_revision,
                                          pricing_policy_updated_by,pricing_policy_updated_at)
        VALUES (:gid,:pid,:c,:b,12,:uid,:mode,:rev,:editor,
                CASE WHEN CAST(:rev AS bigint)=0 THEN NULL ELSE now() END)
    """), dict(gid=group, pid=product, c=case, b=bottle, uid=UUID(w['actor']), mode=mode.value,
               rev=int(mode != PricingMode.LEGACY), editor=UUID(w['actor']) if mode != PricingMode.LEGACY else None))
    return case, bottle, group


async def _read(db, w, items, *, locks=None, source=None, rid=None):
    source = source or await resolve_currency(db, w['wid'])
    return await resolve_prices(db, source=source, retailer_id=rid or UUID(w['rid']), items=items, locks=locks)


async def _quote(db, w, items, **options):
    result = await _read(db, w, items, **options)
    return result.quote(actor_id=UUID(w['actor']), operation='create')


async def _base(db, w, sid, price, revision):
    await set_base_price(db, sku_id=sid, price=Decimal(price), expected_revision=revision,
                         actor_id=UUID(w['actor']))


async def _policy(db, w, group, mode, rev):
    await change_pack_policy(db, actor_id=UUID(w['actor']), group_id=group, mode=mode,
                             expected_revision=rev, request_key=uuid4().hex)


@pytest.mark.parametrize('world', ['KE', 'UG'], indirect=True)
async def test_mixed_units_and_precision(world):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w)
        rid = UUID(w['rid'])
        for step, (total, source) in enumerate([
            (150, 'DERIVED_BASE_CASE'), (135, 'DERIVED_RETAILER_CASE'),
            (144, 'BASE_PRICE'), (141, 'RETAILER_OVERRIDE'),
        ]):
            if step == 1:
                await set_price(db, rid, c, Decimal(108))
            if step == 2:
                await _base(db, w, b, 12, 0)
            if step == 3:
                await set_price(db, rid, b, Decimal(11))
            mixed = await _quote(db, w, [(b, 3), (c, 1)])
            single = await _quote(db, w, [(b, 3)])
            lines = {UUID(line['sku_id']): line for line in mixed['lines']}
            assert list(lines) == sorted([c, b]) and len(mixed['lines']) == 2
            assert lines[b] == single['lines'][0] and lines[b]['source'] == source
            assert (lines[c]['quantity'], lines[b]['quantity']) == (1, 3)
            assert mixed['currency'] == w['currency']
            assert mixed['total'] == (str(total) if w['currency'] == 'UGX' else f'{total}.00')
            print(mixed['currency'], mixed['total'], source, 'lines=2')
        c, b, g = await _pair(db, w, case_price=100)
        refs = await _read(db, w, [(b, 3), (c, 1)])
        assert {r.sku_id: r.reason for r in refs.references} == {b: 'BOTTLE_PRICE_NOT_EXACT', c: None}
        with pytest.raises(PriceRefused, match='BOTTLE_PRICE_NOT_EXACT'):
            refs.quote(actor_id=UUID(w['actor']), operation='create')
        await _base(db, w, b, 7, 0)
        assert Decimal((await _quote(db, w, [(b, 3)]))['total']) == 21
        await _policy(db, w, g, BAN, 1)
        with pytest.raises(PriceRefused, match='BOTTLE_SALE_DISABLED'):
            await _quote(db, w, [(b, 3), (c, 1)])
        assert Decimal((await _quote(db, w, [(c, 1)]))['total']) == 100


async def test_history_customer_and_tenant(world, other_world):
    w, other = world, other_world
    async with w['session']() as db, db.begin():
        c, b, g = await _pair(db, w, mode=PricingMode.LEGACY)
        rid = UUID(w['rid'])
        await set_price(db, rid, b, Decimal(11))
        with pytest.raises(PriceRefused, match='BASE_PRICE_REQUIRED'):
            await _quote(db, w, [(b, 1)])
        await _policy(db, w, g, PricingMode.EXPLICIT_ONLY, 0)
        assert (await _quote(db, w, [(b, 1)]))['total'] == '11.00'
        await set_price(db, rid, b, Decimal(11), retire=True)
        await set_price(db, UUID(other['rid']), b, Decimal(3))
        with pytest.raises(PriceRefused, match='BOTTLE_PRICE_REQUIRED'):
            await _quote(db, w, [(b, 1)])
        await _policy(db, w, g, AUTO, 1)
        assert (await _quote(db, w, [(b, 1)]))['total'] == '10.00'
        src = await resolve_currency(db, w['wid'])
        for wrong in (replace(src, currency='UGX'), replace(src, registration_id=str(uuid4())),
                      replace(src, wholesaler_id=other['wid'])):
            with pytest.raises(PriceRefused, match='TENANT_CONTEXT_INVALID'):
                await _read(db, w, [(b, 1)], source=wrong)
        with pytest.raises(PriceRefused, match='RETAILER_NOT_BOUND'):
            await _read(db, w, [(b, 1)], rid=UUID(other['rid']))
    async with other['session']() as db:
        with pytest.raises(PriceRefused, match='SELLABLE_UNIT_UNAVAILABLE'):
            await _quote(db, other, [(c, 1)])
        with pytest.raises(PriceRefused, match='TENANT_CONTEXT_INVALID'):
            await _quote(db, other, [(c, 1)], source=src)


async def test_strict_consent_and_committed_intent(world):
    w = world
    async with w['session']() as db, db.begin():
        c, b, g = await _pair(db, w)
        items = [(b, 3)]
        initial = await _quote(db, w, items)
        cmd = dict(request_key=uuid4().hex, command={'target': 'draft-a'})
        committed = intent_digest(initial, **cmd)
        await _base(db, w, c, 132, 0)
        await _base(db, w, c, 120, 1)
        restored = await _quote(db, w, items)
        await _policy(db, w, g, BAN, 1)
        await _policy(db, w, g, AUTO, 2)
        reopened = await _quote(db, w, items)
        await set_price(db, UUID(w['rid']), b, Decimal(10))
        await set_price(db, UUID(w['rid']), b, Decimal(10), retire=True)
        withdrawn = await _quote(db, w, items)
        assert withdrawn['lines'][0]['basis']['revision'] == 2
        await _base(db, w, b, 10, 2)
        explicit = await _quote(db, w, items)
        assert explicit['lines'][0]['source'] == 'BASE_PRICE'
        assert 'case_revision' not in explicit['lines'][0]['basis']
        await _base(db, w, c, 100, 2)
        require_current(explicit, await _quote(db, w, items))
        await _base(db, w, b, 9, 3)
        await _base(db, w, b, 10, 4)
        reprice = await _quote(db, w, items)
        chain = [initial, restored, reopened, withdrawn, explicit, reprice]
        for before, after in zip(chain, chain[1:]):
            assert economic_lines(before) == economic_lines(after)
            with pytest.raises(PriceRefused, match='PRICE_PREVIEW_STALE'):
                require_current(before, after)
        derived = initial['lines'][0]['basis']
        assert (derived['case_price'], derived['case_revision'], derived['case_source'],
                derived['revision'], derived['bottles_per_case']) == ('120.00', 0, 'BASE_PRICE', 0, 12)
        assert (restored['lines'][0]['basis']['case_revision'],
                reopened['lines'][0]['basis']['policy_revision']) == (2, 3)
        for field in derived:
            incomplete = deepcopy(initial)
            del incomplete['lines'][0]['basis'][field]
            with pytest.raises(PriceRefused):
                require_current(incomplete, initial)
        missing = deepcopy(initial)
        del missing['lines'][0]['basis']
        with pytest.raises(PriceRefused, match='QUOTE_DEPENDENCIES_INVALID'):
            require_current(missing, initial)
        require_committed_match(initial, stored_digest=committed, **cmd)
        for change in ({'command': {'target': 'draft-b'}}, {'request_key': uuid4().hex}):
            with pytest.raises(PriceRefused, match='IDEMPOTENCY_CONFLICT'):
                require_committed_match(initial, stored_digest=committed, **(cmd | change))
        with pytest.raises(PriceRefused, match='IDEMPOTENCY_CONFLICT'):
            require_committed_match(restored, stored_digest=committed, **cmd)


async def test_legacy_vs_unbound(world):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w, bottle_price=10, mode=PricingMode.LEGACY)
        sid = UUID(w['sku'])
        plain = await _quote(db, w, [(sid, 2)])
        old = await build_quote(db, wholesaler_id=w['wid'], retailer_id=w['rid'], actor_id=w['actor'],
                                operation='create', items=[dict(sellable_unit_id=sid, quantity=2)])
        assert economic_lines(plain) == economic_lines(old) and plain['total'] == old['total']
        require_current(old, plain)
        legacy = await _quote(db, w, [(b, 2)])
        old_bound = await build_quote(db, wholesaler_id=w['wid'], retailer_id=w['rid'], actor_id=w['actor'],
                                      operation='create', items=[dict(sellable_unit_id=b, quantity=2)])
        assert economic_lines(legacy) == economic_lines(old_bound)
        with pytest.raises(PriceRefused, match='PRICE_PREVIEW_STALE'):
            require_current(old_bound, legacy)
        for sku, base in ((sid, 90), (b, 10)):
            await _base(db, w, sku, base + 1, 0)
            await _base(db, w, sku, base, 1)
        require_current(plain, await _quote(db, w, [(sid, 2)]))
        with pytest.raises(PriceRefused, match='PRICE_PREVIEW_STALE'):
            require_current(legacy, await _quote(db, w, [(b, 2)]))
        with pytest.raises(PriceRefused, match='QUOTE_DUPLICATE_LINE'):
            await _quote(db, w, [(sid, 1), (sid, 1)])


async def test_bad_pair_and_cross_group_overflow(world):
    w = world
    async with w['session']() as db, db.begin():
        c, b, _ = await _pair(db, w, case_price=6000000)
        d, e, _ = await _pair(db, w, case_price=6000000)
        with pytest.raises(PriceRefused, match='INVALID_MONEY'):
            await _quote(db, w, [(c, 1000), (d, 1000)])
        await db.execute(text("UPDATE skus SET is_deleted=true WHERE id=:b"), {'b': b})
        await db.execute(text("UPDATE skus SET package_quantity=10 WHERE id=:c"), {'c': d})
        for sid in (c, e):
            with pytest.raises(PriceRefused, match='PACK_BINDING_INVALID'):
                await _quote(db, w, [(sid, 1)])



async def test_parallel_snapshots_and_wait(world):
    w = world
    async with w['session']() as seed, seed.begin():
        c, b, g = await _pair(seed, w)
        src = await resolve_currency(seed, w['wid'])
    items = [(b, 1), (c, 1)]

    async def writer(db):
        await _base(db, w, c, 108, 0)
        await _base(db, w, b, 15, 0)
        return await db.scalar(text('SELECT pg_backend_pid()'))

    async def reader(db):
        assert await db.scalar(text('SHOW transaction_isolation')) == 'read committed'
        before = await _quote(db, w, items, source=src)
        assert before['total'] == '130.00'
        assert {x['revision'] for x in before['lines']} == {0}
        locks = await CatalogLocks.acquire(db, [b])
        assert set(locks.skus) == {b, c}
        after = await _quote(db, w, items, locks=locks, source=src)
        assert after['total'] == '123.00'
        assert {x['revision'] for x in after['lines']} == {1}
        assert {x['source'] for x in after['lines']} == {'BASE_PRICE'}
        print('read committed: pre-commit=130.00 revisions=0/0 post-wait=123.00 revisions=1/1')
        return locks

    _, expired = await _interleave(w, writer, reader, waiting_sql='FOR UPDATE')
    async with w['session']() as db:
        with pytest.raises(PriceRefused, match='PRICE_LOCK_CONTEXT_INVALID'):
            await _quote(db, w, items, locks=expired)
        locks = await CatalogLocks.acquire(db, [UUID(w['sku'])])
        with pytest.raises(PriceRefused, match='PRICE_LOCK_CONTEXT_INVALID'):
            await _quote(db, w, items, locks=locks)


async def test_policy_only_wait_and_old_snapshot(world):
    w = world
    async with w['session']() as seed, seed.begin():
        c, b, g = await _pair(seed, w)
        src = await resolve_currency(seed, w['wid'])

    async def policy_writer(db):
        await _policy(db, w, g, BAN, 1)

    async def follower(db):
        assert (await _quote(db, w, [(b, 1)], source=src))['total'] == '10.00'
        held = await CatalogLocks.acquire(db, [b])
        assert set(held.skus) == {b, c}
        refs = await _read(db, w, [(b, 1)], source=src, locks=held)
        assert refs.references[0].reason == 'BOTTLE_SALE_DISABLED'
        print('post-wait: policy-only change denied bottle sale')

    await _interleave(w, policy_writer, follower, waiting_sql='FOR UPDATE')
    async with w['session']() as db:
        await db.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'))
        held = await CatalogLocks.acquire(db, [c])
        with pytest.raises(PriceRefused, match='PRICE_LOCK_CONTEXT_INVALID'):
            await _quote(db, w, [(c, 1)], source=src, locks=held)


async def test_batch_cost(world):
    w = world
    async with w['session']() as db, db.begin():
        source = await resolve_currency(db, w['wid'])
        pairs = [await _pair(db, w) for _ in range(50)]
        basket = [(b, 3) for c, b, g in pairs] + [(c, 1) for c, b, g in pairs[:-1]] + [(UUID(w['sku']), 1)]
        statements = []
        conn = (await db.connection()).sync_connection

        @event.listens_for(conn, 'before_cursor_execute')
        def count_sql(conn, cursor, statement, params, context, many):
            statements.append(statement)

        try:
            for size in (1, 10, 100):
                rows = basket[:size]
                statements.clear()
                quote = await _quote(db, w, rows, source=source)
                assert len(quote['lines']) == size and len(statements) == 1
                assert 'FOR UPDATE' not in statements[0] and 'inventory_stocks' not in statements[0]
                statements.clear()
                locks = await CatalogLocks.acquire(db, [sid for sid, qty in rows])
                count = len(statements)
                statements.clear()
                again = await _quote(db, w, reversed(rows), locks=locks, source=source)
                assert len(statements) == 1 and again == quote
                assert consent_bytes(again) == consent_bytes(quote)
                basis = canonical_bytes([line['basis'] for line in quote['lines']])
                print(f'rows={size} read=1 upstream_048={count} locked_read=1 '
                      f'basis_bytes={len(basis)} consent_bytes={len(consent_bytes(quote))} '
                      f'full_json_bytes={len(canonical_bytes(quote))}')
            assert quote['total'] == '7470.00'
        finally:
            event.remove(conn, 'before_cursor_execute', count_sql)
