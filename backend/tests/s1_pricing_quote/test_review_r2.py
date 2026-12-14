"""CTO R2 counterexamples: real JWT/HTTP and task-only PostgreSQL."""
import asyncio
import ast
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from pathlib import Path
import threading
import uuid

from fastapi import HTTPException
import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from schemas.catalog import CatalogProductUpdate
from services.catalog_product_service import CatalogProductService
from services.order_command_service import OrderCommandService
from services.order_creation_service import submit_draft
from services.pricing_quote_service import build_quote, sign_quote
from tests.s1_pricing_quote.test_http import headers, preview, facts
from tests.s1_pricing_quote.test_migration import (
    upgrade, register, s1_bootstrap, catalog,
)
from tests.async_test_utils import temporary_database_url
from tests.order_state_r2.test_migration_c3 import (
    _engine, _grant_product_minimum, _run_in_fresh_loop,
)

BACKEND = Path(__file__).resolve().parents[2]


async def old_override(world, retired=False):
    async with world['session']() as db:
        await db.execute(text('UPDATE skus SET base_price=100 WHERE id=:id'),
                         {'id': uuid.UUID(world['sku'])})
        row = (await db.execute(text('INSERT INTO retailer_prices '
            '(sku_id,retailer_id,price,is_deleted,created_by) '
            'VALUES (:sid,:rid,90.01,:retired,:actor) RETURNING id,created_by,created_at'),
            {'sid': uuid.UUID(world['sku']), 'rid': uuid.UUID(world['rid']),
             'retired': retired, 'actor': uuid.UUID(world['actor'])})).one()
        await db.commit()
        return tuple(row)


@pytest.mark.asyncio
@pytest.mark.parametrize('world', ['UG'], indirect=True)
async def test_old_override_retirement_restore_and_zero_effects(r1_client, world):
    original = await old_override(world)
    before = await facts(world)
    body = {'retailer_id': world['rid'], 'sku_id': world['sku'], 'price': '90.01',
            'expected_revision': 0, 'retire': True}
    result = await r1_client.put('/api/v1/pricing/prices', json=body, headers=headers(world))
    assert result.status_code == 200, 'R2_AC01_OLD_AMOUNT_RETIRE'
    assert Decimal(result.json()['data']['price']) == Decimal('90.01')
    assert (await preview(r1_client, world))['total'] == '200'
    bad = await r1_client.put('/api/v1/pricing/prices', json={**body, 'retire': False,
        'expected_revision': 1}, headers=headers(world))
    assert bad.status_code == 422 and bad.json()['code'] == 'MONEY_PRECISION'
    good = await r1_client.put('/api/v1/pricing/prices', json={**body, 'retire': False,
        'expected_revision': 1, 'price': '95'}, headers=headers(world))
    assert good.status_code == 200
    async with world['session']() as db:
        row = (await db.execute(text('SELECT id,created_by,created_at,price,is_deleted '
                                    'FROM retailer_prices'))).one()
        assert tuple(row[:3]) == original and row.price == 95 and not row.is_deleted
        assert (await db.execute(text('SELECT pricing_revision FROM skus'))).scalar_one() == 2
    assert await facts(world) == before, 'R2_AC01_ZERO_ECONOMICS'


@pytest.mark.asyncio
async def test_retire_cannot_create_or_change_amount(r1_client, world):
    body = {'retailer_id': world['rid'], 'sku_id': world['sku'], 'price': '80',
            'expected_revision': 0, 'retire': True}
    missing = await r1_client.put('/api/v1/pricing/prices', json=body, headers=headers(world))
    assert missing.status_code == 404, 'R2_AC01_NO_MISSING_RETIRE_ROW'
    await old_override(world)
    different = await r1_client.put('/api/v1/pricing/prices', json=body, headers=headers(world))
    assert different.status_code == 409, 'R2_AC01_NO_RETIRE_AMOUNT_WRITE'
    async with world['session']() as db:
        assert (await db.execute(text('SELECT price,is_deleted FROM retailer_prices'))).one() == (Decimal('90.01'), False)
        assert (await db.execute(text('SELECT pricing_revision FROM skus'))).scalar_one() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('world', ['UG'], indirect=True)
async def test_retired_audit_projection_and_five_effective_paths(r1_client, world):
    await old_override(world, retired=True)
    merchant = await r1_client.get('/api/v1/pricing/prices', params={'retailer_id': world['rid']},
                                   headers=headers(world))
    row = merchant.json()['data']['items'][0]
    assert row['price'] == '100' and row['unorderable_reason'] is None, 'R2_AC02_AUDIT_NOT_EFFECTIVE'
    assert row['override_price'] == '90.01'
    assert row['audit_price_issues']['override_price'] == 'MONEY_PRECISION'
    for path in ('/api/v1/client/products', '/api/v1/client/products/' + world['product']):
        result = await r1_client.get(path, headers=headers(world, client=True))
        assert result.status_code == 200
        data = result.json()['data']
        unit = (data['items'][0] if 'items' in data else data)['units'][0]
        assert unit['can_order'] and Decimal(unit['price']) == 100
    for client in (False, True):
        assert Decimal((await preview(r1_client, world, client=client))['total']) == 200
    async with world['session']() as db:
        await db.execute(text('UPDATE retailer_prices SET is_deleted=false'))
        await db.commit()
    rejected = await r1_client.post('/api/v1/orders/quote', headers=headers(world),
        json={'retailer_id': world['rid'], 'items': [{'sellable_unit_id': world['sku'], 'quantity': 1}]})
    assert rejected.status_code == 422, 'R2_AC02_ACTIVE_INCOMPATIBLE_STILL_REFUSED'


def test_quote_budget_refuses_before_successful_issue():
    from fastapi import HTTPException
    from services.pricing_quote_service import sign_quote
    with pytest.raises(HTTPException) as caught:
        sign_quote({'name': '\u4e2d' * 255 * 100})
    assert caught.value.status_code == 422 and caught.value.detail['code'] == 'QUOTE_BUDGET_EXCEEDED', 'R2_AC03_ISSUE_BUDGET'


@pytest.mark.asyncio
async def test_normal_token_accepted_by_both_submission_schemas(r1_client, world):
    from schemas.order import WholesalerOrderCreateRequest
    from schemas.client import ClientCreateOrderRequest
    from services.pricing_quote_service import read_quote
    quote = await preview(r1_client, world)
    body = {'items': [{'sellable_unit_id': world['sku'], 'sku_code': 'BOX', 'quantity': 2}],
            'quote_token': quote['quote_token']}
    WholesalerOrderCreateRequest.model_validate({**body, 'retailer_id': world['rid']})
    ClientCreateOrderRequest.model_validate(body)
    assert read_quote(quote['quote_token'])['total'] == '180.00'


@pytest.mark.asyncio
async def test_max_lines_nonascii_http_preview_has_no_unusable_success(r1_client, world):
    items = []
    async with world['session']() as db:
        await db.execute(text('UPDATE catalog_products SET name=:n'), {'n': '\u4e2d' * 255})
        for n in range(100):
            sid = (await db.execute(text('INSERT INTO skus '
                '(sku_code,name,unit,package_quantity,catalog_product_id,base_price) '
                'VALUES (:code,:name,\'Box\',12,:pid,90) RETURNING id'),
                {'code': 'LONG' + str(n), 'name': '\u4e2d' * 255, 'pid': uuid.UUID(world['product'])})).scalar_one()
            items.append({'sellable_unit_id': str(sid), 'quantity': 1})
        await db.commit()
    result = await r1_client.post('/api/v1/orders/quote', headers=headers(world),
        json={'retailer_id': world['rid'], 'items': items})
    assert result.status_code == 422 and result.json()['code'] == 'QUOTE_BUDGET_EXCEEDED', 'R2_AC03_LONG_HTTP_PREVIEW'
    assert (await facts(world))['orders'] == 0


def readiness(world):
    from scripts.runtime_readiness_gate import evaluate_contract
    return evaluate_contract(os.environ['TEST_DATABASE_URL'], world['schema'], BACKEND)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['constraint', 'index'])
async def test_wrong_table_catalog_objects_rejected(r1_client, world, kind):
    from scripts.bootstrap_tenant_schema import _reconcile_s1_pricing
    assert await asyncio.to_thread(readiness, world) == []
    async with world['session']() as db:
        if kind == 'constraint':
            await db.execute(text('ALTER TABLE skus DROP CONSTRAINT ck_skus_base_price_positive'))
            await db.execute(text('CREATE TABLE wrong_price (base_price numeric(12,2), '
                'CONSTRAINT ck_skus_base_price_positive CHECK (base_price IS NULL OR base_price > 0))'))
        else:
            await db.execute(text('DROP INDEX ux_orders_replacement'))
            await db.execute(text('CREATE TABLE wrong_order (replaces_order_id uuid)'))
            await db.execute(text('CREATE UNIQUE INDEX ux_orders_replacement ON wrong_order '
                                  '(replaces_order_id) WHERE replaces_order_id IS NOT NULL'))
        await db.commit()
        with pytest.raises(RuntimeError, match='S1_SCHEMA_'):
            await _reconcile_s1_pricing(db, world['schema'])
    reasons = await asyncio.to_thread(readiness, world)
    assert any('S1_SCHEMA_' in r for r in reasons), 'R2_C05_WRONG_OWNER_READINESS'


@pytest.mark.asyncio
async def test_multiple_heads_both_checkers_refuse_without_pk_change(world):
    from scripts.bootstrap_tenant_schema import _require_alembic_revision
    # Only the task migration authority can write its version table.
    engine = _engine(os.environ['TEST_MIGRATION_DATABASE_URL'])
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO public.alembic_version VALUES ('039_order_credit_holds')"))
        async with world['session']() as db:
            with pytest.raises(RuntimeError, match='bootstrap-first'):
                await _require_alembic_revision(db, '040_s1_pricing_quote_contract')
        reasons = await asyncio.to_thread(readiness, world)
        assert reasons and '039_order_credit_holds' in reasons[0], 'R2_C06_EXACT_VERSION_SET'
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM public.alembic_version WHERE version_num='039_order_credit_holds'"))
        engine.dispose()


def test_revision_contract_finite_consistency():
    from scripts.runtime_readiness_gate import REQUIRED_REVISION
    from tests.test_runtime_readiness_gate import _alembic_revision_graph, _revision_name_literal

    revisions, parents = _alembic_revision_graph(BACKEND)
    assert parents <= revisions, 'R2_UNKNOWN_MIGRATION_PARENT'
    heads = revisions - parents
    assert len(heads) == 1, 'R2_EXPECTED_ONE_MIGRATION_HEAD'
    head, = heads
    assert REQUIRED_REVISION == head, 'R2_READINESS_HEAD_MISMATCH'

    # Resolve the actual awaited guard argument in the session block. A
    # matching literal elsewhere (including dead code) is not evidence.
    path = BACKEND / 'scripts/bootstrap_tenant_schema.py'
    tree = ast.parse(path.read_bytes())
    bootstrap, = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                  and n.name == 'bootstrap']
    call, = [n for n in ast.walk(bootstrap) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == '_require_alembic_revision']
    session, = [block for block in bootstrap.body if isinstance(block, ast.AsyncWith)
                and any(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await)
                        and stmt.value.value is call for stmt in block.body)]
    assert len(call.args) == 2 and not call.keywords, 'R2_UNKNOWN_BOOTSTRAP_GUARD_SIGNATURE'
    arg = call.args[1]
    required = (_revision_name_literal(session, arg.id, call, path, BACKEND)
                if isinstance(arg, ast.Name) else ast.literal_eval(arg))
    assert required == head, 'R2_BOOTSTRAP_HEAD_MISMATCH'


@pytest.mark.parametrize('state', ['active', 'provisioning', 'invalid', 'bootstrap_only'])
def test_registry_lifecycle_039_to_040_diagnostic(state):
    with temporary_database_url(os.environ['TEST_DATABASE_URL'], 'r2lifecycle') as url:
        engine = _engine(url)
        try:
            upgrade(url, '039_order_credit_holds')
            _grant_product_minimum(engine)
            schema, _, _ = register(engine)
            _run_in_fresh_loop(asyncio.run, s1_bootstrap('039')(schema, url.app_url))
            with engine.begin() as db:
                if state == 'provisioning':
                    db.execute(text("UPDATE public.tenant_registrations SET status='provisioning', "
                        "provisioning_completed_at=NULL,password_hash_cleared_at=NULL"))
                    db.execute(text("UPDATE public.wholesalers SET status='provisioning'"))
                elif state == 'invalid':
                    db.execute(text("UPDATE public.tenant_registrations SET tenant_schema='t_wrong'"))
                elif state == 'bootstrap_only':
                    db.execute(text('DELETE FROM public.tenant_registrations'))
            before = catalog(engine, schema)
            if state == 'invalid':
                with pytest.raises(RuntimeError, match='S1_TENANT_REGISTRY_MISMATCH'):
                    upgrade(url, '040_s1_pricing_quote_contract')
                assert catalog(engine, schema) == before, 'R2_C04_INVALID_ZERO_DDL'
            else:
                upgrade(url, '040_s1_pricing_quote_contract')
                bootstrap = s1_bootstrap('040')
                if state == 'bootstrap_only':
                    # This legacy empty schema is not a registered pricing tenant.
                    assert catalog(engine, schema) == before
                    with engine.begin() as db:
                        db.execute(text('SET LOCAL ROLE mpango_app'))
                        pid = db.execute(text(f'INSERT INTO "{schema}".catalog_products(name) '
                            "VALUES ('Legacy') RETURNING id")).scalar_one()
                        db.execute(text(f'INSERT INTO "{schema}".skus(sku_code,name,unit,package_quantity,catalog_product_id) '
                                        "VALUES ('LEGACY','Legacy','Box',1,:pid)"), {'pid': pid})
                    with pytest.raises(RuntimeError, match='S1_POPULATED_SCHEMA_REQUIRES_MIGRATION'):
                        _run_in_fresh_loop(asyncio.run, bootstrap(schema, url.app_url))
                    assert catalog(engine, schema) == before, 'R2_C04_UNSUPPORTED_ZERO_PARTIAL_DDL'
                    with engine.connect() as db:
                        assert db.execute(text("SELECT count(*) FROM pg_stat_activity WHERE "
                            "datname=current_database() AND usename='mpango_app'")).scalar_one() == 0, \
                            'R2_C04_REJECTED_BOOTSTRAP_RELEASES_CONNECTIONS'
                    print('R2_C04_UNSUPPORTED_LEGACY_BLOCKED_WITHOUT_INFERENCE')
                else:
                    _run_in_fresh_loop(asyncio.run, bootstrap(schema, url.app_url))
                    assert catalog(engine, schema) != before
                    if state == 'provisioning':
                        async def complete():
                            from db.tenant_filter import mark_session_as_system
                            from services.tenant_provisioning_service import TenantProvisioningService
                            e = create_async_engine(url.app_url.replace('postgresql://', 'postgresql+asyncpg://'), poolclass=NullPool)
                            try:
                                async with async_sessionmaker(e, expire_on_commit=False)() as db:
                                    mark_session_as_system(db, reason='R2 lifecycle diagnostic')
                                    reg = (await db.execute(text('SELECT id FROM public.tenant_registrations'))).scalar_one()
                                    service = TenantProvisioningService(
                                        db, database_url=url.app_url, bootstrap_func=bootstrap)
                                    outcome = await service.provision_wholesaler_and_schema(reg)
                                    assert outcome.action == 'reconciled', 'R2_C04_REAL_PROVISIONER_CONTINUATION'
                                    await db.commit()
                            finally:
                                await e.dispose()
                        _run_in_fresh_loop(asyncio.run, complete())
                        with engine.connect() as db:
                            assert db.execute(text('SELECT status,provisioning_completed_at IS NOT NULL '
                                'FROM public.tenant_registrations')).one() == ('active', True)
                    print('R2_C04_SUPPORTED_UPGRADE_AND_BOOTSTRAP', state)
        finally:
            engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['local', 'sku_shared', 'catalog_shared'])
async def test_create_and_sibling_update_real_lock_order(r1_client, world, mode):
    shared = mode != 'local'
    high = uuid.UUID('ffffffff-ffff-ffff-ffff-fffffffffff0')
    low = uuid.UUID(world['sku'])
    async with world['session']() as db:
        await db.execute(text('INSERT INTO skus '
            '(id,sku_code,name,unit,package_quantity,catalog_product_id,base_price) '
            "VALUES (:id,'SECOND','S1 boxes','Box',12,:pid,90)"),
            {'id': high, 'pid': uuid.UUID(world['product'])})
        await db.execute(text('INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:id,100)'), {'id': high})
        await db.commit()
    items = [{'sellable_unit_id': str(high), 'quantity': 1},
             {'sellable_unit_id': str(low), 'quantity': 1}]
    response = await r1_client.post('/api/v1/orders/quote', headers=headers(world),
        json={'retailer_id': world['rid'], 'items': items})
    assert response.status_code == 200
    token = response.json()['data']['quote_token']
    first, second, start = threading.Event(), threading.Event(), threading.Barrier(2)
    sql_trace, results = [], []

    def worker(role):
        async def job():
            pid = None
            from services.order_creation_service import submit_draft
            from services.sku_service import SKUService
            engine = create_async_engine(os.environ['TEST_DATABASE_URL'].replace(
                'postgresql://', 'postgresql+asyncpg://'), poolclass=NullPool)
            factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

            @event.listens_for(engine.sync_engine, 'before_cursor_execute')
            def attempt(conn, cursor, statement, parameters, context, many):
                if statement.startswith('UPDATE skus'):
                    sql_trace.append((role, 'flush_attempt', tuple(map(str, parameters))))
                if role == 'update' and shared and 'FOR UPDATE' in statement and 'FROM skus' in statement \
                        and str(low) in tuple(map(str, parameters)):
                    second.set()
                    sql_trace.append((role, 'attempt', tuple(map(str, parameters))))

            @event.listens_for(engine.sync_engine, 'after_cursor_execute')
            def observe(conn, cursor, statement, parameters, context, many):
                if 'FOR UPDATE' in statement and 'FROM skus' in statement:
                    sql_trace.append((role, 'lock', tuple(map(str, parameters))))
                    if role == 'create' and str(low) in tuple(map(str, parameters)):
                        first.set()
                        assert second.wait(10), 'R2_AC04_UPDATE_LOCK_BARRIER'
                    elif role == 'update' and str(high) in tuple(map(str, parameters)):
                        second.set()
                        assert first.wait(10), 'R2_AC04_CREATE_LOCK_BARRIER'
                elif statement.startswith('UPDATE skus'):
                    sql_trace.append((role, 'flush', tuple(map(str, parameters))))

            try:
                async with factory() as db:
                    db.info.update(tenant_schema=world['schema'], tenant_id=world['wid'])
                    @event.listens_for(db.sync_session, 'after_begin')
                    def path(session, transaction, conn):
                        conn.execute(text(f'SET LOCAL search_path TO "{world["schema"]}", public'))
                    pid = (await db.execute(text('SELECT pg_backend_pid()'))).scalar_one()
                    await asyncio.to_thread(start.wait, 10)
                    if role == 'create':
                        await submit_draft(db, wholesaler_id=world['wid'], retailer_id=world['rid'],
                            actor_id=world['actor'], operation='merchant-create', items=items,
                            notes='R2 race', quote_token=token, idempotency_key='r2-' + uuid.uuid4().hex)
                    else:
                        if shared:
                            assert await asyncio.to_thread(first.wait, 10), 'R2_AC04_CREATE_FIRST_LOCK'
                        if mode == 'catalog_shared':
                            from services.catalog_product_service import CatalogProductService
                            from schemas.catalog import CatalogProductUpdate
                            await CatalogProductService().update_product(db, product_id=world['product'],
                                request=CatalogProductUpdate(name='Shared updated'), actor_id=world['actor'])
                        else:
                            await SKUService().update_sku(db, sku_code='SECOND',
                                name='Shared updated' if shared else None, description=None, unit=None,
                                package_quantity=None, category=None, is_active=None,
                                updated_by=world['actor'], display_label=None if shared else 'Pack')
                    await db.commit()
                    results.append((role, pid, 'committed'))
            except Exception as exc:
                sqlstate = getattr(getattr(exc, 'orig', None), 'sqlstate', None)
                results.append((role, pid, sqlstate or type(exc).__name__))
            finally:
                await engine.dispose()
        asyncio.run(job())

    before = await facts(world)
    with ThreadPoolExecutor(max_workers=2) as pool:
        await asyncio.gather(asyncio.to_thread(pool.submit(worker, 'create').result, 30),
                             asyncio.to_thread(pool.submit(worker, 'update').result, 30))
    print('R2_AC04_TRACE', sql_trace, 'OUTCOMES', results)
    after = await facts(world)
    print('R2_AC04_POSTSTATE', before, after)
    async with world['session']() as db:
        rows = (await db.execute(text('SELECT id,name,display_label,updated_by FROM skus ORDER BY id'))).all()
        snapshots = (await db.execute(text('SELECT sellable_unit_id,product_name,unit_snapshot, '
            'package_quantity_snapshot,unit_price,quantity,subtotal FROM order_items ORDER BY sellable_unit_id'))).all()
    print('R2_AC04_SKU_POSTSTATE', [tuple(map(str, r)) for r in rows])
    print('R2_AC04_COMMITTED_SNAPSHOTS', [tuple(map(str, r)) for r in snapshots])
    assert len(results) == 2 and all(r[2] == 'committed' for r in results), 'R2_AC04_NO_DEADLOCK_OR_TIMEOUT'
    assert after['orders'] == 1 and after['items'] == 2
    for name in ('payments', 'ledger', 'reservations', 'holds', 'stock'):
        assert after[name] == before[name], 'R2_AC04_ZERO_ECONOMIC_EFFECTS'
    assert all(r.unit_snapshot == 'Box' and r.package_quantity_snapshot == 12
               and r.unit_price == 90 and r.quantity == 1 and r.subtotal == 90 for r in snapshots)
    if shared:
        assert all(r.name == 'Shared updated' for r in rows)
        locks = [entry[2][0] for entry in sql_trace if entry[:2] == ('update', 'lock')]
        assert locks == [str(low), str(high)], 'R2_AC04_SHARED_GLOBAL_LOCK_ORDER'
    else:
        assert rows[0].updated_by is None, 'R2_AC04_LOCAL_UPDATE_NO_SIBLING_AUDIT_WRITE'
        assert rows[1].display_label == 'Pack'


@pytest.mark.asyncio
async def test_shared_metadata_with_local_unit_fields_preserved(r1_client, world):
    async with world['session']() as db:
        await db.execute(text('UPDATE inventory_stocks SET quantity_on_hand=0'))
        await db.commit()
    body = {'name': 'Renamed', 'unit': 'Crate', 'display_label': 'Twelve', 'package_quantity': '15'}
    blocked = await r1_client.put('/api/v1/skus/BOX', headers=headers(world), json=body)
    assert blocked.status_code == 409 and blocked.json()['code'] == 'SKU_PACKAGE_QUANTITY_REPRICE_REQUIRED'
    async with world['session']() as db:
        assert (await db.execute(text('SELECT name,unit,package_quantity FROM skus'))).one() == ('S1 boxes', 'Box', Decimal('12'))
        await db.execute(text('UPDATE skus SET base_price=NULL'))
        await db.commit()
    result = await r1_client.put('/api/v1/skus/BOX', headers=headers(world), json=body)
    assert result.status_code == 200, 'R2_AC04_COMBINED_SHARED_LOCAL_UPDATE'
    async with world['session']() as db:
        row = (await db.execute(text('SELECT name,unit,display_label,package_quantity FROM skus'))).one()
        assert row == ('Renamed', 'Crate', 'Twelve', Decimal('15'))


async def _interleave(world, leader, follower, *, waiting_sql):
    """Run both commands in distinct transactions and observe a real waiter."""
    async with world["session"]() as first, world["session"]() as second, world["session"]() as observer:
        first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
        second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
        assert first_pid != second_pid
        lead_result = await leader(first)
        waiting = asyncio.create_task(follower(second))
        try:
            async with asyncio.timeout(8):
                while True:
                    blockers = await observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)"), {"pid": second_pid}
                    )
                    if first_pid in blockers:
                        break
                    if waiting.done():
                        pytest.fail(f"follower finished before the lock wait: {waiting.result()}")
                    await asyncio.sleep(0.01)
                await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                blocked_query = await observer.scalar(
                    text("SELECT query FROM pg_stat_activity WHERE pid=:pid"), {"pid": second_pid}
                )
                assert waiting_sql in blocked_query
                assert not await observer.scalar(
                    text("SELECT pg_blocking_pids(:pid)"), {"pid": first_pid}
                )
            print(f"lock-wait follower={second_pid} leader={first_pid} on {waiting_sql}")
            await first.commit()
            follow_result = await asyncio.wait_for(waiting, 8)
            await second.commit()
            return lead_result, follow_result
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)


async def _prepare_draft(world, items):
    intent = {
        "wholesaler_id": world["wid"],
        "retailer_id": world["rid"],
        "actor_id": world["actor"],
        "operation": "merchant-create",
        "items": items,
    }
    async with world["session"]() as db:
        quote = await build_quote(db, **intent)
    token = sign_quote(quote)

    async def create(db):
        order, replayed = await submit_draft(
            db, **intent, notes="Inventory lock order", quote_token=token, idempotency_key=uuid.uuid4().hex,
        )
        assert not replayed
        return order.id

    return create


async def _facts(db):
    counts = (await db.execute(text(
        "SELECT (SELECT count(*) FROM orders), (SELECT count(*) FROM inventory_reservations), "
        "(SELECT count(*) FROM inventory_movements), (SELECT count(*) FROM payments), "
        "(SELECT count(*) FROM ledger_entries)"
    ))).one()
    return tuple(counts)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_order", ["left", "right"])
async def test_confirm_interleaved_skus_lock_products_in_one_order(world, first_order):
    left_product, right_product = uuid.UUID(int=101), uuid.UUID(int=102)
    a1, b1, b2, a2 = (uuid.UUID(int=i) for i in range(1, 5))
    async with world["session"]() as db:
        for pid, name in ((left_product, "A"), (right_product, "B")):
            await db.execute(text("INSERT INTO catalog_products(id,name) VALUES (:id,:name)"),
                             {"id": pid, "name": name})
        for sku_id, product, code, unit, pack in (
            (a1, left_product, "A-1", "box", 12),
            (b1, right_product, "B-1", "box", 6),
            (b2, right_product, "B-2", "bottle", 1),
            (a2, left_product, "A-2", "bottle", 1),
        ):
            await db.execute(text(
                "INSERT INTO skus(id,catalog_product_id,sku_code,name,unit,package_quantity,base_price) "
                "VALUES (:id,:pid,:code,:code,:unit,:pack,10)"
            ), {"id": sku_id, "pid": product, "code": code, "unit": unit, "pack": pack})
            await db.execute(text("INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:id,3)"),
                             {"id": sku_id})
        await db.commit()

    async def draft(ids):
        create = await _prepare_draft(world, [
            {"sellable_unit_id": str(sku_id), "quantity": 1} for sku_id in ids
        ])
        async with world["session"]() as db, db.begin():
            return await create(db)

    # Original counterexample: ascending SKU order produces A→B and B→A.
    left = await draft([b2, a1])
    right = await draft([a2, b1])

    def confirm(order_id):
        async def command(db):
            result = await OrderCommandService(db).confirm_order(order_id, updated_by=world["actor"])
            return result.order.status.value
        return command

    leading, following = (left, right) if first_order == "left" else (right, left)
    assert await _interleave(world, confirm(leading), confirm(following),
                             waiting_sql="FOR NO KEY UPDATE OF catalog_products") == ("confirmed", "confirmed")
    async with world["session"]() as db:
        assert await _facts(db) == (2, 4, 0, 0, 0)
        stock = (await db.execute(text(
            "SELECT quantity_on_hand,quantity_reserved FROM inventory_stocks "
            "WHERE sku_id IN (:a1,:a2,:b1,:b2) ORDER BY sku_id"
        ), {"a1": a1, "a2": a2, "b1": b1, "b2": b2})).all()
        assert stock == [(3, 1)] * 4
        reservations = (await db.execute(text(
            "SELECT order_id,sku_id,quantity,status FROM inventory_reservations"
        ))).all()
        assert set(reservations) == {
            (left, a1, 1, "reserved"), (left, b2, 1, "reserved"),
            (right, b1, 1, "reserved"), (right, a2, 1, "reserved"),
        }
    print(f"confirm-first={first_order}: 2 confirmed, 4 owned reservations, no movements")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["draft", "confirm"])
@pytest.mark.parametrize("first", ["order", "disable"])
async def test_order_and_catalog_disable_see_serial_state(world, operation, first):
    async def disable(db):
        result = await CatalogProductService().update_product(
            db, product_id=world["product"], request=CatalogProductUpdate(is_active=False),
            actor_id=world["actor"],
        )
        assert not result.is_active
        return "disabled"

    create = await _prepare_draft(world, [{"sellable_unit_id": world["sku"], "quantity": 2}])
    if operation == "confirm":
        async with world["session"]() as db, db.begin():
            draft_id = await create(db)

    async def order(db):
        try:
            if operation == "draft":
                await create(db)
                return "draft"
            result = await OrderCommandService(db).confirm_order(draft_id, updated_by=world["actor"])
            return result.order.status.value
        except HTTPException as error:
            assert error.status_code == 409 and error.detail["code"] == "SELLABLE_UNIT_UNAVAILABLE"
            await db.rollback()
            return error.detail["code"]

    if first == "order":
        expected_status = "draft" if operation == "draft" else "confirmed"
        assert await _interleave(world, order, disable, waiting_sql="UPDATE catalog_products") == (
            expected_status, "disabled",
        )
    else:
        expected_status = "draft" if operation == "confirm" else None
        assert await _interleave(world, disable, order, waiting_sql="FOR NO KEY UPDATE OF catalog_products") == (
            "disabled", "SELLABLE_UNIT_UNAVAILABLE",
        )

    reserved = 2 if expected_status == "confirmed" else 0
    async with world["session"]() as db:
        assert (await db.execute(text("SELECT quantity_on_hand,quantity_reserved FROM inventory_stocks"))).one() == (
            100, reserved,
        )
        assert await db.scalar(text("SELECT status::text FROM orders")) == expected_status
        assert await db.scalar(text("SELECT is_active FROM catalog_products")) is False
        assert await _facts(db) == (int(expected_status is not None), int(reserved > 0), 0, 0, 0)
    print(f"{operation}-first={first}: final-status={expected_status}, reserved={reserved}, no movements")


async def _linked_pack(http, world, *, boxes, ratio=12):
    owner = {"Authorization": "Bearer " + world["token"]}
    created = await http.post("/api/v1/catalog-products", headers=owner, json={
        "name": "Synthetic beverage",
        "sellable_units": [
            {"sku_code": "SEALED", "unit": "box", "package_quantity": ratio},
            {"sku_code": "LOOSE", "unit": "bottle", "package_quantity": 1},
        ],
    })
    assert created.status_code == 201, created.json()
    product = created.json()["data"]
    units = {unit["sku_code"]: unit["id"] for unit in product["sellable_units"]}
    async with world["session"]() as db:
        # Arrange explicit prices and starting physical counts only. The
        # application's binding, order and conversion endpoints own writes below.
        for code, price, on_hand in (("SEALED", 100, boxes), ("LOOSE", 9, 0)):
            await db.execute(text("UPDATE skus SET base_price=:price WHERE id=:id"),
                             {"price": price, "id": uuid.UUID(units[code])})
            await db.execute(text("UPDATE inventory_stocks SET quantity_on_hand=:amount WHERE sku_id=:id"),
                             {"amount": on_hand, "id": uuid.UUID(units[code])})
        await db.commit()
    linked = await http.post(f"/api/v1/catalog-products/{product['id']}/case-bottle-bindings",
                             headers=owner, json={"case_sku_id": units["SEALED"], "bottle_sku_id": units["LOOSE"]})
    assert linked.status_code == 201, linked.json()
    return product["id"], units, owner


async def _retailer_pack_draft(http, world, selected, *, expected=201):
    customer = headers(world, client=True, key=uuid.uuid4().hex)
    items = [{"sellable_unit_id": sellable, "quantity": quantity} for sellable, quantity in selected]
    quote = await http.post("/api/v1/client/orders/quote", headers=customer, json={"items": items})
    assert quote.status_code == 200, quote.json()
    preview = quote.json()["data"]
    response = await http.post("/api/v1/client/orders", headers=customer,
                               json={"items": items, "quote_token": preview["quote_token"]})
    assert response.status_code == expected, response.json()
    return response.json()["data"]["id"] if expected == 201 else response.json()["code"]


async def _pack_facts(world):
    async with world["session"]() as db:
        stock = {
            row.sku_code: (int(row.quantity_on_hand), int(row.quantity_reserved))
            for row in (await db.execute(text("""
                SELECT s.sku_code,i.quantity_on_hand,i.quantity_reserved
                FROM inventory_stocks i JOIN skus s ON s.id=i.sku_id WHERE s.sku_code IN ('SEALED','LOOSE')
            """))).all()
        }
        reservations = (await db.execute(text("""
            SELECT order_id::text,sku_code,quantity,pending_split,status
            FROM inventory_reservations ORDER BY order_id,sku_code
        """))).all()
        moves = (await db.execute(text("""
            SELECT s.sku_code,m.movement_type,m.quantity,m.reference_id
            FROM inventory_movements m JOIN skus s ON s.id=m.sku_id ORDER BY m.movement_type,s.sku_code
        """))).all()
        conversions = await db.scalar(text("SELECT count(*) FROM inventory_pack_splits"))
    return stock, reservations, moves, conversions


async def _pay_pack(http, order, owner, amount):
    payment = await http.post(f"/api/v1/orders/{order}/pay",
                              headers={**owner, "X-Idempotency-Key": uuid.uuid4().hex},
                              json={"method": "cash", "amount": amount})
    assert payment.status_code == 200, payment.json()


async def _opening_case_plan(http, order, owner, cases, ratio):
    route = f"/api/v1/orders/{order}/pack-split"
    response = await http.get(route, headers=owner)
    assert response.status_code == 200, response.json()
    [plan] = response.json()["data"]
    assert (plan["case_code"], plan["bottle_code"], plan["cases_opened"], plan["bottles_per_case"]) == (
        "SEALED", "LOOSE", cases, ratio,
    )
    return route, {"splits": [{"group_id": plan["group_id"], "cases_opened": cases}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("ratio", [12, 6])
async def test_linked_pack_mixed_retailer_order_changes_stock_only_at_pick_and_delivery(r1_client, world, ratio):
    product, units, owner = await _linked_pack(r1_client, world, boxes=2, ratio=ratio)
    catalog = await r1_client.get(f"/api/v1/client/products/{product}", headers=headers(world, client=True))
    assert catalog.status_code == 200, catalog.json()
    loose = next(unit for unit in catalog.json()["data"]["units"] if unit["sku_code"] == "LOOSE")
    assert loose["can_order"] and loose["available_after_opening_case"]
    assert "quantity_on_hand" not in loose and "orderable_quantity" not in loose
    initial = await _pack_facts(world)
    order = await _retailer_pack_draft(r1_client, world, [(units["SEALED"], 1), (units["LOOSE"], 3)])
    assert await _pack_facts(world) == initial == ({"SEALED": (2, 0), "LOOSE": (0, 0)}, [], [], 0)
    confirmed = await r1_client.post(f"/api/v1/orders/{order}/confirm", headers=owner)
    assert confirmed.status_code == 200, confirmed.json()
    stock, reservations, moves, events = await _pack_facts(world)
    assert stock == {"SEALED": (2, 1), "LOOSE": (0, 0)} and not moves and events == 0
    assert set(reservations) == {(order, "SEALED", 1, 0, "reserved"), (order, "LOOSE", 3, 3, "reserved")}

    await _pay_pack(r1_client, order, owner, 127)
    refused = await r1_client.post(f"/api/v1/orders/{order}/fulfill", headers=owner)
    assert refused.status_code == 409 and refused.json()["code"] == "PACK_SPLIT_REQUIRED"
    assert await _pack_facts(world) == (stock, reservations, moves, events)
    route, plan = await _opening_case_plan(r1_client, order, owner, 1, ratio)
    split = await r1_client.post(route, headers=owner, json=plan)
    assert split.status_code == 200, split.json()
    repeated = await r1_client.post(route, headers=owner, json=plan)
    assert repeated.status_code == 200 and repeated.json()["data"] == split.json()["data"]
    picked = await _pack_facts(world)
    assert picked[0] == {"SEALED": (1, 1), "LOOSE": (ratio, 3)}
    assert picked[3] == 1 and len({move.reference_id for move in picked[2]}) == 1
    assert {tuple(move[:3]) for move in picked[2]} == {
        ("SEALED", "pack_conversion", -1), ("LOOSE", "pack_conversion", ratio),
    }
    fulfilled = await r1_client.post(f"/api/v1/orders/{order}/fulfill", headers=owner)
    assert fulfilled.status_code == 200, fulfilled.json()
    final = await _pack_facts(world)
    assert final[0] == {"SEALED": (0, 0), "LOOSE": (ratio - 3, 0)} and final[3] == 1
    assert {tuple(move[:3]) for move in final[2] if move.movement_type == "deduction"} == {
        ("SEALED", "deduction", -1), ("LOOSE", "deduction", -3),
    }
    repeated = await r1_client.post(f"/api/v1/orders/{order}/fulfill", headers=owner)
    assert repeated.status_code == 409 and await _pack_facts(world) == final
    print(f"mixed order, case size {ratio}: draft and confirm preserved physical counts; final 0 boxes / {ratio-3} bottles")


@pytest.mark.asyncio
@pytest.mark.parametrize("pick_then_cancel", [False, True])
async def test_two_bottle_orders_share_last_case_and_cancellation_is_owned(r1_client, world, pick_then_cancel):
    _, units, owner = await _linked_pack(r1_client, world, boxes=1)
    a = await _retailer_pack_draft(r1_client, world, [(units["LOOSE"], 3)])
    b = await _retailer_pack_draft(r1_client, world, [(units["LOOSE"], 4)])
    for order in (a, b):
        response = await r1_client.post(f"/api/v1/orders/{order}/confirm", headers=owner)
        assert response.status_code == 200, response.json()
    assert await _retailer_pack_draft(r1_client, world, [(units["SEALED"], 1)], expected=400) == "ORDER_VALIDATION_FAILED"
    if pick_then_cancel:
        route, plan = await _opening_case_plan(r1_client, a, owner, 1, 12)
        assert (await r1_client.post(route, headers=owner, json=plan)).status_code == 200
        assert (await _pack_facts(world))[0] == {"SEALED": (0, 0), "LOOSE": (12, 7)}
    assert (await r1_client.post(f"/api/v1/orders/{a}/cancel", headers=owner)).status_code == 200
    current = await _pack_facts(world)
    assert {tuple(row) for row in current[1] if row.status == "reserved"} == {
        (b, "LOOSE", 4, 0 if pick_then_cancel else 4, "reserved"),
    }
    if not pick_then_cancel:
        assert current[0] == {"SEALED": (1, 0), "LOOSE": (0, 0)}
        assert await _retailer_pack_draft(
            r1_client, world, [(units["SEALED"], 1)], expected=400
        ) == "ORDER_VALIDATION_FAILED"
        route, plan = await _opening_case_plan(r1_client, b, owner, 1, 12)
        assert (await r1_client.post(route, headers=owner, json=plan)).status_code == 200
    assert (await _pack_facts(world))[0] == {"SEALED": (0, 0), "LOOSE": (12, 4)}
    await _pay_pack(r1_client, b, owner, 36)
    assert (await r1_client.post(f"/api/v1/orders/{b}/fulfill", headers=owner)).status_code == 200
    final = await _pack_facts(world)
    assert final[0] == {"SEALED": (0, 0), "LOOSE": (8, 0)} and final[3] == 1
    assert [tuple(move[:3]) for move in final[2] if move.movement_type == "deduction"] == [("LOOSE", "deduction", -4)]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["SEALED", "LOOSE"])
async def test_linked_pack_last_case_serializes_two_stock_commands(r1_client, world, first):
    _, units, _ = await _linked_pack(r1_client, world, boxes=1)
    orders = {code: await _retailer_pack_draft(r1_client, world, [(sku, 1 if code == "SEALED" else 3)])
              for code, sku in units.items()}

    def confirm(code):
        async def run(db):
            try:
                result = await OrderCommandService(db).confirm_order(uuid.UUID(orders[code]), updated_by=world["actor"])
                return result.order.status.value
            except HTTPException as error:
                assert error.status_code == 409 and error.detail["code"] == "INSUFFICIENT_AVAILABLE_STOCK"
                await db.rollback()
                return "refused"
        return run

    second = "LOOSE" if first == "SEALED" else "SEALED"
    assert await _interleave(world, confirm(first), confirm(second), waiting_sql="FOR UPDATE") == (
        "confirmed", "refused",
    )
    stock, reservations, moves, conversions = await _pack_facts(world)
    assert [row.order_id for row in reservations] == [orders[first]]
    assert stock == {"SEALED": (1, int(first == "SEALED")), "LOOSE": (0, 0)}
    assert not moves and conversions == 0


@pytest.mark.asyncio
async def test_case_split_rolls_back_after_sealed_stock_is_written(r1_client, world):
    from models.inventory_movement import InventoryMovement
    from services.pack_operations import split_order_cases

    _, units, owner = await _linked_pack(r1_client, world, boxes=1)
    order = await _retailer_pack_draft(r1_client, world, [(units["LOOSE"], 4)])
    assert (await r1_client.post(f"/api/v1/orders/{order}/confirm", headers=owner)).status_code == 200
    _, plan = await _opening_case_plan(r1_client, order, owner, 1, 12)
    before = await _pack_facts(world)
    async with world["session"]() as db:
        @event.listens_for(db.sync_session, "after_flush")
        def interrupt(session, _flush_context):
            if any(isinstance(row, InventoryMovement) and row.movement_type == "pack_conversion"
                   and row.quantity < 0 for row in session.new):
                counts = session.connection().execute(text("""
                    SELECT quantity_on_hand FROM inventory_stocks
                    WHERE sku_id IN (:sealed,:loose) ORDER BY sku_id
                """), {"sealed": uuid.UUID(units["SEALED"]), "loose": uuid.UUID(units["LOOSE"])}).scalars().all()
                assert counts == [0, 0]
                raise RuntimeError("PACK_FIXTURE_INTERRUPTED_AFTER_SEALED_WRITE")

        with pytest.raises(RuntimeError, match="PACK_FIXTURE_INTERRUPTED_AFTER_SEALED_WRITE"):
            async with db.begin():
                await split_order_cases(db, uuid.UUID(order), uuid.UUID(world["actor"]),
                                       {uuid.UUID(plan["splits"][0]["group_id"]): 1})
    assert await _pack_facts(world) == before


@pytest.mark.asyncio
async def test_linked_pack_owner_loss_cannot_take_cases_promised_as_bottles(r1_client, world):
    _, units, owner = await _linked_pack(r1_client, world, boxes=1)
    policy = await r1_client.get("/api/v1/inventory/adjustment-policy", headers=owner)
    assert policy.status_code == 200, policy.json()
    enabled = await r1_client.put("/api/v1/inventory/adjustment-policy", headers=owner, json={
        "approver_ids": [world["actor"]], "owner_direct_enabled": True,
        "expected_policy_version": policy.json()["data"]["policy_version"],
    })
    assert enabled.status_code == 200, enabled.json()
    order = await _retailer_pack_draft(r1_client, world, [(units["LOOSE"], 4)])
    assert (await r1_client.post(f"/api/v1/orders/{order}/confirm", headers=owner)).status_code == 200
    read = await r1_client.get(f"/api/v1/inventory/adjustment-snapshot/{units['SEALED']}", headers=owner)
    assert read.status_code == 200, read.json()
    snapshot = read.json()["data"]
    before = await _pack_facts(world)
    assert before[0]["SEALED"] == (1, 0)
    refused = await r1_client.post("/api/v1/inventory/owner-adjustments",
                                  headers={**owner, "Idempotency-Key": uuid.uuid4().hex}, json={
        "sellable_unit_id": units["SEALED"], "quantity_delta": "-1", "reason_kind": "loss",
        "reason": "Synthetic registered case",
        "expected_stock_revision": snapshot["stock_revision"],
        "expected_policy_version": snapshot["policy_version"],
    })
    assert refused.status_code == 409 and refused.json()["code"] == "STOCK_RESERVED_CONFLICT"
    assert await _pack_facts(world) == before
    async with world["session"]() as db:
        assert await db.scalar(text("SELECT count(*) FROM inventory_adjustment_requests")) == 0


@pytest.mark.asyncio
async def test_linked_pack_mixed_unbound_sku_and_foreign_sku(r1_client, world):
    from tests.catalog_identity_helpers import create_sku_with_catalog
    from tests.rc2_current_contract_support import trading_session

    product, units, owner = await _linked_pack(r1_client, world, boxes=2)
    async with trading_session() as other:
        sku = await create_sku_with_catalog(other, sku_code="LOOSE", name="Other tenant's bottle")
        foreign = str(sku.id)
        await other.execute(text("INSERT INTO inventory_stocks(sku_id,quantity_on_hand) VALUES (:id,17)"),
                            {"id": sku.id})
        await other.commit()
        denied = await r1_client.post(f"/api/v1/catalog-products/{product}/case-bottle-bindings", headers=owner,
                                       json={"case_sku_id": units["SEALED"], "bottle_sku_id": foreign})
        assert denied.status_code == 409 and denied.json()["code"] == "PACK_BINDING_INVALID"
        denied = await r1_client.post("/api/v1/client/orders/quote", headers=headers(world, client=True),
                                       json={"items": [{"sellable_unit_id": foreign, "quantity": 1}]})
        assert denied.status_code == 400 and denied.json()["code"] == "SELLABLE_UNIT_NOT_FOUND"

        order = await _retailer_pack_draft(r1_client, world, [(units["LOOSE"], 3), (world["sku"], 2)])
        assert (await r1_client.post(f"/api/v1/orders/{order}/confirm", headers=owner)).status_code == 200
        assert set((await _pack_facts(world))[1]) == {
            (order, "BOX", 2, 0, "reserved"), (order, "LOOSE", 3, 3, "reserved"),
        }
        assert (await r1_client.post(f"/api/v1/orders/{order}/cancel", headers=owner)).status_code == 200
        assert (await _pack_facts(world))[0] == {"SEALED": (2, 0), "LOOSE": (0, 0)}
        async with world["session"]() as db:
            assert (await db.execute(text("""
                SELECT quantity_on_hand,quantity_reserved FROM inventory_stocks WHERE sku_id=:id
            """), {"id": uuid.UUID(world["sku"])})).one() == (100, 0)
        assert (await other.execute(text("SELECT quantity_on_hand,quantity_reserved FROM inventory_stocks"))).one() == (17, 0)
        assert await other.scalar(text("SELECT count(*) FROM inventory_pack_groups")) == 0


async def _pack_warehouse_user(world):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from tests.test_staff_permissions import joined

    @asynccontextmanager
    async def session():
        async with world["session"]() as db, db.begin():
            yield db

    return await joined(SimpleNamespace(
        session=session, wid=uuid.UUID(world["wid"]), schema=world["schema"], actor=uuid.UUID(world["actor"]),
        password=world["owner_password"],
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["confirm", "approval"])
async def test_linked_pack_approval_and_confirmation_cannot_spend_same_case(r1_client, world, first):
    from services.inventory_adjustment_service import InventoryAdjustmentService
    from services.staff_management_service import StaffManagementService

    _, units, owner = await _linked_pack(r1_client, world, boxes=1)
    approver, _, _ = await _pack_warehouse_user(world)
    async with world["session"]() as db, db.begin():
        staff = StaffManagementService(db, world["wid"], world["schema"])
        templates = await staff.templates(world["actor"])
        warehouse = next(row for row in templates if row["key"] == "warehouse")
        await staff.edit_template(world["actor"], "warehouse",
                                  warehouse["permission_codes"] + ["inventory:adjustments:approve"], warehouse["version"])

    policy = (await r1_client.get("/api/v1/inventory/adjustment-policy", headers=owner)).json()["data"]
    response = await r1_client.put("/api/v1/inventory/adjustment-policy", headers=owner, json={
        "approver_ids": [str(approver)], "owner_direct_enabled": False,
        "expected_policy_version": policy["policy_version"],
    })
    assert response.status_code == 200, response.json()
    snapshot = (await r1_client.get(f"/api/v1/inventory/adjustment-snapshot/{units['SEALED']}", headers=owner)).json()["data"]
    submitted = await r1_client.post("/api/v1/inventory/adjustment-requests", headers={
        **owner, "Idempotency-Key": uuid.uuid4().hex,
    }, json={"sellable_unit_id": units["SEALED"], "quantity_delta": "-1", "reason_kind": "loss",
             "reason": "Synthetic last case loss", "expected_stock_revision": snapshot["stock_revision"],
             "expected_policy_version": snapshot["policy_version"]})
    assert submitted.status_code == 201, submitted.json()
    adjustment = submitted.json()["data"]
    order = await _retailer_pack_draft(r1_client, world, [(units["LOOSE"], 4)])

    async def confirm(db):
        try:
            result = await OrderCommandService(db).confirm_order(uuid.UUID(order), updated_by=world["actor"])
            return result.order.status.value
        except HTTPException as error:
            assert error.detail["code"] == "INSUFFICIENT_AVAILABLE_STOCK"
            await db.rollback()
            return error.detail["code"]

    async def approve(db):
        db.info["_staff_stock_actor"] = str(approver)
        service = InventoryAdjustmentService(db, world["wid"], world["schema"])
        try:
            result = await service.decide(approver, uuid.UUID(adjustment["id"]), action="approve",
                                          key=uuid.uuid4().hex, expected_version=adjustment["version"])
            return result["status"]
        except HTTPException as error:
            assert error.detail["code"] == "STOCK_RESERVED_CONFLICT"
            await db.rollback()
            return error.detail["code"]

    if first == "confirm":
        assert await _interleave(world, confirm, approve, waiting_sql="FOR UPDATE") == (
            "confirmed", "STOCK_RESERVED_CONFLICT",
        )
        stock, reservations, movements, conversions = await _pack_facts(world)
        assert stock == {"SEALED": (1, 0), "LOOSE": (0, 0)}
        assert reservations == [(order, "LOOSE", 4, 4, "reserved")] and not movements and conversions == 0
    else:
        assert await _interleave(world, approve, confirm, waiting_sql="FOR UPDATE") == (
            "approved_applied", "INSUFFICIENT_AVAILABLE_STOCK",
        )
        stock, reservations, movements, conversions = await _pack_facts(world)
        assert stock == {"SEALED": (0, 0), "LOOSE": (0, 0)} and not reservations and conversions == 0
        assert [tuple(row[:3]) for row in movements] == [("SEALED", "adjustment", -1)]
