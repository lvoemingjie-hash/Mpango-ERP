from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from core.domain.pack_pricing import PricingMode
from services.pack_pricing_policy import EVENT, PolicyResult, change_pack_policy
from services.staff_management_service import StaffManagementService
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_review_r2 import _interleave, _linked_pack

pytestmark = pytest.mark.asyncio
AUTO = PricingMode.ALLOW_CASE_FALLBACK
DISABLED = PricingMode.NO_BOTTLE_SALE


async def _request(world, http):
    await _linked_pack(http, world, boxes=2)
    async with world['session']() as db:
        group = await db.scalar(text('SELECT id FROM inventory_pack_groups'))
    return dict(actor_id=UUID(world['actor']), group_id=group, mode=AUTO,
                expected_revision=0, request_key=uuid4().hex)


async def _state(world):
    async with world['session']() as db:
        policy = (await db.execute(text('''SELECT bottle_pricing_mode,pricing_policy_revision,
            pricing_policy_updated_by,pricing_policy_updated_at FROM inventory_pack_groups'''))).one()
        events = (await db.execute(text('''SELECT actor_id,subject_id,created_at,details
            FROM public.staff_stock_audit_events WHERE tenant_id=:tenant AND event_type=:event
            ORDER BY created_at,id'''), dict(tenant=UUID(world['wid']), event=EVENT))).all()
        return policy, events


async def _save(world, request, **changes):
    async with world['session']() as db, db.begin():
        return await change_pack_policy(db, **dict(request, **changes))


async def test_owner_policy_replay_and_version_history(world, r1_client):
    request = await _request(world, r1_client)
    assert await _save(world, request) == PolicyResult(AUTO, 1)
    policy, events = await _state(world)
    assert policy[:3] == (AUTO, 1, request['actor_id']) and policy[3]
    [event] = events
    assert event.actor_id == request['actor_id'] and event.subject_id == request['group_id'] and event.created_at
    details = event.details
    assert set(details) == {'old', 'new', 'old_revision', 'new_revision', 'key_digest', 'fingerprint'}
    assert request['request_key'] not in str(details)
    assert (details['old'], details['new'], details['old_revision'], details['new_revision']) == ('LEGACY', AUTO, 0, 1)
    assert await _save(world, request, request_key='noop', expected_revision=1) == PolicyResult(AUTO, 1)
    for changes, code in [({'mode': DISABLED}, 'PACK_POLICY_KEY_CONFLICT'),
                          ({'request_key': 'other'}, 'PACK_POLICY_STALE'),
                          ({'mode': PricingMode.LEGACY}, 'PACK_PRICING_INVALID')]:
        with pytest.raises(HTTPException) as error:
            await _save(world, request, **changes)
        assert error.value.detail['code'] == code
    assert await _state(world) == (policy, events)
    await _save(world, request, mode=DISABLED, request_key='ban', expected_revision=1)
    await _save(world, request, request_key='restore', expected_revision=2)
    assert await _save(world, request) == PolicyResult(AUTO, 1, replayed=True)
    current, history = await _state(world)
    assert current[:2] == (AUTO, 3) and len(history) == 3


async def test_nonowner_and_foreign_binding(world, other_world, r1_client):
    request = await _request(world, r1_client)
    async with world['session']() as db, db.begin():
        employee = await db.scalar(text('''INSERT INTO users(email,password_hash,is_active)
            VALUES (:email,'disabled-login',true) RETURNING id'''), {'email': uuid4().hex + '@example.com'})
        role = await db.scalar(text("INSERT INTO roles(name) VALUES ('policy_staff') RETURNING id"))
        await db.execute(text('INSERT INTO user_roles(user_id,role_id) VALUES (:u,:r)'), dict(u=employee, r=role))
        await db.execute(text('''INSERT INTO role_permissions(role_id,permission_id)
            SELECT :r,id FROM permissions WHERE code='pricing:write' '''), dict(r=role))
    before = await _state(world)
    for tenant, actor, code in ((world, employee, 'OWNER_REQUIRED'),
                                (world, UUID(other_world['actor']), 'OWNER_REQUIRED'),
                                (other_world, UUID(other_world['actor']), 'PACK_BINDING_INVALID')):
        with pytest.raises(HTTPException) as error:
            await _save(tenant, request, actor_id=actor)
        assert error.value.detail['code'] == code
    assert await _state(world) == before
    await _save(world, request)
    with pytest.raises(HTTPException) as error:
        await _save(world, request, actor_id=employee)
    assert error.value.status_code == 403
    async with other_world['session']() as db:
        assert not await db.scalar(text('''SELECT count(*) FROM public.staff_stock_audit_events
            WHERE tenant_id=:t AND event_type=:e'''), dict(t=UUID(other_world['wid']), e=EVENT))


@pytest.mark.parametrize('same_key', [True, False])
async def test_policy_lock_wait(world, r1_client, same_key):
    request = await _request(world, r1_client)

    async def leader(db):
        return await change_pack_policy(db, **request)

    async def follower(db):
        if same_key:
            return await leader(db)
        with pytest.raises(HTTPException) as error:
            await change_pack_policy(db, **dict(request, request_key='concurrent', mode=DISABLED))
        return error.value.detail['code']

    first, second = await _interleave(world, leader, follower,
                                      waiting_sql='pg_advisory_xact_lock' if same_key else 'FOR UPDATE')
    assert first == PolicyResult(AUTO, 1)
    assert second == (PolicyResult(AUTO, 1, replayed=True) if same_key else 'PACK_POLICY_STALE')
    policy, events = await _state(world)
    assert policy[:2] == (AUTO, 1) and len(events) == 1
    print(f'{same_key=} {second=} revision=1 events=1')


@pytest.mark.parametrize('fault', ['audit', 'policy', 'commit'])
async def test_atomic_policy_and_audit(world, r1_client, monkeypatch, fault):
    request = await _request(world, r1_client)
    before = await _state(world)
    if fault == 'audit':
        audit = StaffManagementService.audit

        async def reject(self, actor, event, group, details):
            assert await self.db.scalar(text('SELECT pricing_policy_revision FROM inventory_pack_groups')) == 1
            await audit(self, actor, 'x' * 49, group, details)

        monkeypatch.setattr(StaffManagementService, 'audit', reject)
    else:
        # Immediate rejection exercises the UPDATE. Deferred rejection fires
        # after the actual audit INSERT and must roll back both at commit.
        async with world['session']() as db, db.begin():
            await db.execute(text('''CREATE FUNCTION reject_policy() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'injected policy rejection'; END $$'''))
            timing = 'DEFERRABLE INITIALLY DEFERRED' if fault == 'commit' else ''
            await db.execute(text(f'''CREATE CONSTRAINT TRIGGER reject_policy AFTER UPDATE
                ON inventory_pack_groups {timing} FOR EACH ROW EXECUTE FUNCTION reject_policy()'''))
    with pytest.raises(DBAPIError) as error:
        async with world['session']() as db, db.begin():
            await change_pack_policy(db, **request)
            assert fault == 'commit'
            assert await db.scalar(text('SELECT count(*) FROM public.staff_stock_audit_events WHERE subject_id=:id'),
                                   {'id': request['group_id']}) == 1
    assert error.value.orig.sqlstate == ('22001' if fault == 'audit' else 'P0001')
    assert await _state(world) == before
    print(f'{fault=} {error.value.orig.sqlstate=} LEGACY/0 events=0')
