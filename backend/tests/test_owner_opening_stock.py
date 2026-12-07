"""Owner opening stock against the disposable, minimum-privilege PostgreSQL target."""
import asyncio
import secrets
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from schemas.catalog import CatalogProductCreate, SellableUnitCreate
from services.catalog_product_service import CatalogProductService
from services.opening_stock_service import OpeningStockService
from services.staff_credential_service import StaffCredentialService
from services.staff_management_service import StaffManagementService
from tests.staff_approval_support import StaffWorld, staff_world as stock_world
from tests.test_staff_credential_compatibility import invite
from tests.test_stock_adjustment_approval import command, decide, facts

pytestmark = pytest.mark.integration


async def create_units(world, epoch):
    async with world.session() as db:
        service = CatalogProductService()
        product = await service.create_product(db, actor_id=str(world.actor), opening_epoch=epoch,
            request=CatalogProductCreate(name='Physical count', sellable_units=[SellableUnitCreate(sku_code='OPEN-PIECE', unit='piece')]))
        first = product.sellable_units[0].id
        product = await service.add_sellable_unit(db, actor_id=str(world.actor), opening_epoch=epoch, product_id=str(product.id),
            request=SellableUnitCreate(sku_code='OPEN-CASE', unit='case', package_quantity=12))
        return first, next(s.id for s in product.sellable_units if s.sku_code == 'OPEN-CASE')


async def totals(world, sku):
    async with world.session() as db:
        row = (await db.execute(text('SELECT quantity_on_hand,quantity_reserved,quantity_on_hand-quantity_reserved '
            'FROM inventory_stocks WHERE sku_id=:s'), {'s': sku})).one()
        return tuple(row)


async def observe(world):
    data = await facts(world)
    async with world.session() as db:
        data['opening'] = list((await db.execute(text('SELECT to_jsonb(o) FROM opening_stock_records o ORDER BY sku_id'))).scalars())
    return data


def opening(world, db, epoch, actor=None):
    db.info['_staff_stock_actor'] = str(actor or world.actor)
    return OpeningStockService(db, world.wid, world.schema, epoch, credential_epoch=1)


async def preview(world, sku, epoch):
    async with world.session() as db:
        return await opening(world, db, epoch).preview(world.actor, sku, '5')


def posting(snapshot):
    return {'quantity': snapshot['quantity'], 'reason': 'First physical count',
            'expected_policy_version': snapshot['policy_version'], 'expected_stock_revision': snapshot['stock_revision'],
            'expected_authz_revision': snapshot['authz_revision']}


async def post(world, sku, epoch, body, key, actor=None):
    async with world.session() as db:
        return await opening(world, db, epoch, actor).post(actor or world.actor, sku, key=key, **body)


async def correction(world, actor, sku, delta, reason, *, direct=True):
    async with world.session() as db:
        service = command(world, db, actor)
        snap = await service.snapshot(actor, sku)
        return await service.submit(actor, key=uuid4().hex, sellable_unit_id=sku, quantity_delta=delta,
            reason_kind='correction', reason=reason, expected_policy_version=snap['policy_version'],
            expected_stock_revision=snap['stock_revision'], direct=direct)


async def test_first_post_receipt_replay_correction_and_immutable_history(stock_world):
    world, epoch = stock_world, uuid4()
    sku, control = await create_units(world, epoch)
    # A retailer with an enabled tenant account is not an internal employee.
    uid, _ = await world.add_user()
    async with world.session() as db:
        await db.execute(text('UPDATE public.wholesaler_retailer_bindings SET tenant_user_id=:u '
            'WHERE wholesaler_id=:w AND retailer_id=:r'), {'u': uid, 'w': world.wid, 'r': world.retailer})
    start = await observe(world)
    snap = await preview(world, sku, epoch)
    assert await preview(world, control, epoch) == {**snap, 'sku_id': str(control), 'sku_code': 'OPEN-CASE',
                                                     'unit': 'case', 'package_quantity': '12.000'}
    assert await observe(world) == start
    body, key = posting(snap), uuid4().hex
    for changes, code in [({'quantity': '-1'}, 'INVALID_ADJUSTMENT_QUANTITY'), ({'reason': '  '}, 'OPENING_STOCK_REASON_REQUIRED')]:
        with pytest.raises(HTTPException) as error:
            await post(world, sku, epoch, {**body, **changes}, key)
        assert error.value.status_code == 422 and error.value.detail['code'] == code
    assert await observe(world) == start

    result = await post(world, sku, epoch, body, key)
    assert (result['quantity_before'], result['quantity_after'], result['quantity_reserved'],
            result['quantity_available'], result['independently_reviewed'], result['actor_id']) == (
               '0.00', '5.00', '0.00', '5.00', False, str(world.actor))
    assert await totals(world, sku) == (Decimal(5), Decimal(0), Decimal(5))
    assert await totals(world, control) == (0, 0, 0)
    recorded = await observe(world)
    assert recorded['requests'] == start['requests']
    assert len(recorded['audit']) == len(start['audit']) + 1
    async with world.session() as db:
        audit = (await db.execute(text("SELECT actor_id,details FROM public.staff_stock_audit_events WHERE tenant_id=:t "
            "AND subject_id=:m AND event_type='owner_opening_stock_recorded'"), {'t': world.wid, 'm': UUID(result['movement_id'])})).one()
        assert audit.actor_id == world.actor and audit.details == {k: v for k, v in result.items() if k != 'replayed'}
    assert await post(world, sku, epoch, body, key) == {**result, 'replayed': True}
    for changed_body, retry_key, code in [({**body, 'reason': 'Different count'}, key, 'IDEMPOTENCY_KEY_CONFLICT'),
                                          (body, uuid4().hex, 'OPENING_STOCK_ALREADY_RECORDED')]:
        with pytest.raises(HTTPException) as error:
            await post(world, sku, epoch, changed_body, retry_key)
        assert error.value.status_code == 409 and error.value.detail['code'] == code
    assert await observe(world) == recorded
    for rewrite in ["UPDATE inventory_movements SET reason='Overwrite' WHERE id=:id",
                    "UPDATE opening_stock_records SET receipt='{}'::jsonb WHERE movement_id=:id"]:
        with pytest.raises(DBAPIError, match='OPENING_STOCK_.*_IMMUTABLE'):
            async with world.session() as db:
                await db.execute(text(rewrite), {'id': UUID(result['movement_id'])})
    adjusted = await correction(world, world.actor, sku, '-1', 'Correct physical count')
    assert adjusted['status'] == 'applied_direct' and await totals(world, sku) == (4, 0, 4)
    async with world.session() as db:
        ledger = (await db.execute(text('SELECT movement_type,quantity,reason,quantity_before,quantity_after '
            'FROM inventory_movements WHERE sku_id=:s ORDER BY quantity DESC'), {'s': sku})).all()
        assert ledger == [('opening_stock', 5, 'First physical count', 0, 5), ('adjustment', -1, 'Correct physical count', 5, 4)]
        await db.execute(text('INSERT INTO user_roles(user_id,role_id) '
            'SELECT :u, role_id FROM user_roles WHERE user_id=:owner'), {'u': uid, 'owner': world.actor})
    # A legacy account with both a retailer binding and internal grants is ambiguous.
    before = await observe(world)
    with pytest.raises(HTTPException) as error:
        await preview(world, control, epoch)
    assert error.value.detail['code'] == 'OPENING_STOCK_SOLO_MODE_REQUIRED'
    assert await observe(world) == before


async def test_unknown_history_return_to_zero_identity_change_and_foreign_sku_are_ineligible(stock_world):
    world, epoch = stock_world, uuid4()
    sku, changed = await create_units(world, epoch)
    # This unit used the ordinary stock-row initializer, not the native birth path.
    async with world.session() as db:
        product = await CatalogProductService().create_product(db, actor_id=str(world.actor), request=
            CatalogProductCreate(name='Without provenance', sellable_units=[SellableUnitCreate(sku_code='NO-PROOF')]))
        unknown = product.sellable_units[0].id
        await db.execute(text("UPDATE skus SET unit='carton' WHERE id=:s"), {'s': changed})
    await correction(world, world.actor, sku, '5', 'Regular gain')
    await correction(world, world.actor, sku, '-5', 'Regular loss')
    assert await totals(world, sku) == (0, 0, 0)
    other = StaffWorld()
    try:
        await other.initialize()
        foreign, _ = await create_units(other, epoch)
        start, foreign_start = await observe(world), await observe(other)
        for candidate, status, code in [
            (sku, 409, 'OPENING_STOCK_HISTORY_PRESENT'), (changed, 409, 'OPENING_STOCK_HISTORY_PRESENT'),
            (unknown, 409, 'OPENING_STOCK_HISTORY_UNVERIFIED'), (foreign, 404, 'SELLABLE_UNIT_NOT_FOUND'),
        ]:
            with pytest.raises(HTTPException) as error:
                await preview(world, candidate, epoch)
            assert error.value.status_code == status and error.value.detail['code'] == code
        assert await observe(world) == start and await observe(other) == foreign_start
    finally:
        if hasattr(other, 'engine'):
            await other.engine.dispose()


async def blocked_by(world, waiter_pid, leader_pid):
    async with asyncio.timeout(5), world.session() as db:
        while leader_pid not in await db.scalar(text('SELECT pg_blocking_pids(:pid)'), {'pid': waiter_pid}):
            await asyncio.sleep(0.04)
    print(f'PG waited: {waiter_pid} blocked by {leader_pid}')


async def compete(world, sku, epoch, body, key, first):
    """Get the second real backend PID and prove it waited before committing the first writer."""
    pid = asyncio.get_running_loop().create_future()

    async def second():
        try:
            async with world.session() as db:
                pid.set_result(await db.scalar(text('SELECT pg_backend_pid()')))
                return await opening(world, db, epoch).post(world.actor, sku, key=key, **body)
        except HTTPException as error:
            return error.status_code, error.detail['code']

    other = None
    try:
        async with asyncio.timeout(12):
            async with world.session() as db:
                leader_pid = await db.scalar(text('SELECT pg_backend_pid()'))
                leader = await first(db)
                other = asyncio.create_task(second())
                waiter_pid = await pid
                assert waiter_pid != leader_pid
                await blocked_by(world, waiter_pid, leader_pid)
            return leader, await other
    finally:
        if other is not None and not other.done():
            other.cancel()
            await asyncio.gather(other, return_exceptions=True)


@pytest.mark.parametrize('same_key', [True, False])
async def test_opening_requests_wait_at_postgres_and_add_only_once(stock_world, same_key):
    world, epoch = stock_world, uuid4()
    sku, control = await create_units(world, epoch)
    body, key = posting(await preview(world, sku, epoch)), uuid4().hex

    async def first(db):
        return await opening(world, db, epoch).post(world.actor, sku, key=key, **body)

    first_receipt, second = await compete(world, sku, epoch, body, key if same_key else uuid4().hex, first)
    assert not first_receipt['replayed']
    assert second == ({**first_receipt, 'replayed': True} if same_key else (409, 'OPENING_STOCK_ALREADY_RECORDED'))
    assert await totals(world, sku) == (5, 0, 5) and await totals(world, control) == (0, 0, 0)
    async with world.session() as db:
        assert await db.scalar(text("SELECT count(*) FROM inventory_movements WHERE movement_type='opening_stock'")) == 1
        assert await db.scalar(text('SELECT count(*) FROM inventory_adjustment_requests')) == 0
        assert await db.scalar(text("SELECT count(*) FROM public.staff_stock_audit_events WHERE tenant_id=:t "
                                    "AND event_type='owner_opening_stock_recorded'"), {'t': world.wid}) == 1


@pytest.mark.parametrize('winner', ['strict_policy', 'employee_activation'])
async def test_authority_writers_commit_before_waiting_opening_rechecks(stock_world, winner):
    world, epoch = stock_world, uuid4()
    sku, control = await create_units(world, epoch)
    member, delivery = await invite(world, key='warehouse')
    # The pending invitation is not an enabled employee.
    body = posting(await preview(world, sku, epoch))
    before = await world.snapshot()

    async def first(db):
        if winner == 'employee_activation':
            return await StaffCredentialService(db).consume(delivery.token, secrets.token_urlsafe(32))
        return await command(world, db).set_policy(world.actor, approver_ids=[world.actor], owner_direct_enabled=False,
                                                   expected_policy_version=body['expected_policy_version'])

    _, refusal = await compete(world, sku, epoch, body, uuid4().hex, first)
    assert refusal == (403, 'OPENING_STOCK_SOLO_MODE_REQUIRED' if winner == 'employee_activation' else 'OWNER_DIRECT_DISABLED')
    assert await world.snapshot() == before
    async with world.session() as db:
        assert not await db.scalar(text('SELECT EXISTS (SELECT 1 FROM opening_stock_records WHERE movement_id IS NOT NULL)'))
    if winner == 'employee_activation':
        employee = UUID(member['id'])
        with pytest.raises(HTTPException) as error:
            await post(world, control, epoch, body, uuid4().hex, employee)
        assert error.value.status_code == 403 and error.value.detail['code'] == 'OWNER_REQUIRED'
        async with world.session() as db:
            staff = StaffManagementService(db, world.wid, world.schema)
            current = await staff.member(employee)
            await staff.edit_member(world.actor, employee, is_active=False, expected_version=current['version'])
        with pytest.raises(HTTPException) as error:
            await post(world, sku, epoch, body, uuid4().hex)
        assert error.value.detail['code'] == 'OPENING_STOCK_AUTHORITY_CHANGED'
        assert await world.snapshot() == before


async def test_stale_session_refused_after_wait_and_missing_guard_refuses_preview(stock_world):
    from core.security import hash_password

    world, epoch = stock_world, uuid4()
    sku, _ = await create_units(world, epoch)
    body = posting(await preview(world, sku, epoch))
    before = await world.snapshot()
    replacement = hash_password(secrets.token_urlsafe(32))

    async def rotate_locked(db):
        staff = StaffManagementService(db, world.wid, world.schema)
        await staff.require_owner(world.actor, exclusive=True)
        await db.execute(text('UPDATE users SET password_hash=:p WHERE id=:u'), {'p': replacement, 'u': world.actor})

    _, refusal = await compete(world, sku, epoch, body, uuid4().hex, rotate_locked)
    assert refusal == (401, 'SESSION_REVOKED') and await world.snapshot() == before
    with pytest.raises(HTTPException) as error:
        async with world.session() as db:
            await db.execute(text('ALTER TABLE inventory_movements DISABLE TRIGGER opening_movement_changed'))
            db.info['_staff_stock_actor'] = str(world.actor)
            await OpeningStockService(db, world.wid, world.schema, epoch, credential_epoch=2).preview(world.actor, sku, '5')
    assert error.value.detail['code'] == 'OPENING_STOCK_HISTORY_UNVERIFIED' and await world.snapshot() == before


async def test_same_tenant_transitions_to_team_and_owner_cannot_self_approve(stock_world):
    world, epoch = stock_world, uuid4()
    sku, control = await create_units(world, epoch)
    first = await post(world, sku, epoch, posting(await preview(world, sku, epoch)), uuid4().hex)
    await correction(world, world.actor, sku, '-1', 'Correct count before adding staff')
    member, delivery = await invite(world, key='warehouse')
    before = await world.snapshot()
    async with world.session() as db:
        await StaffCredentialService(db).consume(delivery.token, secrets.token_urlsafe(32))
    assert await world.snapshot() == before and await totals(world, sku) == (4, 0, 4)
    with pytest.raises(HTTPException) as error:
        await preview(world, control, epoch)
    assert error.value.detail['code'] == 'OPENING_STOCK_SOLO_MODE_REQUIRED'
    with pytest.raises(HTTPException) as error:
        await correction(world, world.actor, control, '2', 'Receives shipment', direct=False)
    assert error.value.detail['code'] == 'NO_ELIGIBLE_APPROVER'
    employee = UUID(member['id'])
    async with world.session() as db:
        staff = StaffManagementService(db, world.wid, world.schema)
        template = next(t for t in await staff.templates(world.actor) if t['key'] == 'warehouse')
        await staff.edit_template(world.actor, 'warehouse', template['permission_codes'] + ['inventory:adjustments:approve'], template['version'])
        service = command(world, db)
        policy = await service.policy(world.actor)
        await service.set_policy(world.actor, approver_ids=[world.actor, employee], owner_direct_enabled=False,
                                 expected_policy_version=policy['policy_version'])
    pending = await correction(world, employee, sku, '2', 'Team receiving', direct=False)
    assert pending['status'] == 'pending' and await world.snapshot() == before
    with pytest.raises(HTTPException) as error:
        await decide(world, employee, pending)
    assert error.value.detail['code'] == 'SELF_APPROVAL_FORBIDDEN' and await world.snapshot() == before
    approved = await decide(world, world.actor, pending)
    assert approved['status'] == 'approved_applied' and approved['decision_actor_id'] == str(world.actor)
    assert await totals(world, sku) == (6, 0, 6) and await totals(world, control) == (0, 0, 0)
    async with world.session() as db:
        assert await db.scalar(text('SELECT movement_id FROM opening_stock_records WHERE sku_id=:s'), {'s': sku}) == UUID(first['movement_id'])


async def test_rows_from_an_earlier_runtime_do_not_establish_continuity(stock_world):
    world, epoch = stock_world, uuid4()
    sku, _ = await create_units(world, epoch)
    body = posting(await preview(world, sku, epoch))
    before = await observe(world)
    for newer in (None, uuid4(), uuid4()):
        with pytest.raises(HTTPException) as error:
            await post(world, sku, newer, body, uuid4().hex)
        assert error.value.status_code == 409 and error.value.detail['code'] == 'OPENING_STOCK_CONTINUITY_UNVERIFIED'
    assert await observe(world) == before
