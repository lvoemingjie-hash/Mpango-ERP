"""Real proposal/acceptance transactions. Do not record credentials or quote tokens."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import json
import re
from time import monotonic_ns
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from models.order import Order
from repositories.pricing_repository import set_price
from schemas.order_negotiation import ProposalCreate, ProposalDecision
from services import order_negotiation_service as s3
from services import s3_pack_basis as pack
from services.order_command_service import OrderCommandService
from services.pricing_quote_service import build_quote
from tests.s1_pricing_quote.conftest import world as other_world
from tests.s1_pricing_quote.test_http import headers
from tests.s1_pricing_quote.test_pack_atomic_confirmation import _rows, _pid, _wait
from tests.s1_pricing_quote.test_pack_confirmation_guard import _save, _trace
from tests.s1_pricing_quote.test_pack_draft_service import _stock
from tests.s1_pricing_quote.test_pack_price_resolver import _base, _policy, BAN, PricingMode

pytestmark = pytest.mark.asyncio
ALLOW = PricingMode.EXPLICIT_ONLY


def log(event, **detail):
    print('R9E2', json.dumps(dict(event=event, time=monotonic_ns(), **detail), default=str, sort_keys=True))


async def setup(w, *, mode=ALLOW, kind='mixed'):
    async with w['session']() as db, db.begin():
        c, b, g = await _stock(db, w, mode=PricingMode.LEGACY, bottle_price=10)
        await db.execute(text('UPDATE inventory_stocks SET quantity_on_hand=10 WHERE sku_id=:s'), dict(s=b))
        if mode != PricingMode.LEGACY:
            await _policy(db, w, g, mode, 0)
        prices = {c: '108', b: '9', UUID(w['sku']): '80'}
        pairs = {'mixed': [(c, 1), (b, 3)], 'case': [(c, 1)], 'plain': [(UUID(w['sku']), 1)]}.get(kind)
        if kind == 'multi':
            c2, b2, g2 = await _stock(db, w, mode=PricingMode.LEGACY, bottle_price=10)
            prices.update({b2: '8', c2: '105'})
            pairs = [(c, 1), (b, 3), (c2, 1), (b2, 2), (UUID(w['sku']), 1)]
    oid, view = await _save(w, pairs)
    if kind == 'mixed':
        assert Decimal(view['total']) == 150
    party = dict(wholesaler_id=UUID(w['wid']), retailer_id=UUID(w['rid']))
    return SimpleNamespace(
        w=w,
        c=c,
        b=b,
        g=g,
        oid=oid,
        pairs=pairs,
        prices=prices,
        merchant=dict(**party, actor_id=UUID(w['actor'])),
        customer=dict(**party, actor_id=UUID(w['customer'])),
        key=uuid4().hex,
    )


async def offer(db, s, *, ttl=7200, legacy=False, **overrides):
    deadline = await s3.authoritative_now(db) + timedelta(seconds=ttl)
    request = ProposalCreate(
        lines=[dict(sku_id=k, unit_price=s.prices[k]) for k, _ in s.pairs], expires_at=deadline
    )
    args = dict(**s.merchant, order_id=s.oid, request=request) | overrides
    if legacy:
        args.pop('retailer_id')
        return await s3.create_proposal(db, **args)
    return await s3.propose_with_basis(db, **args)


def decision(p):
    return ProposalDecision(version=p.version, digest=p.digest)


async def accept(db, s, p, *, legacy=False, **overrides):
    args = (
        dict(**s.customer, order_id=s.oid, proposal_id=p.id, decision=decision(p), idempotency_key=s.key)
        | overrides
    )
    return await (s3.accept_proposal if legacy else s3.accept_with_basis)(db, **args)


async def check(db, s, p, **overrides):
    args = dict(**s.merchant, order_id=p.accepted_order_id, proposal_id=p.id) | overrides
    return await s3.check_negotiated_draft(db, **args)


async def run(s, op, *args, **kwargs):
    async with s.w['session']() as db, db.begin():
        return await op(db, s, *args, **kwargs)


async def state(s):
    async with s.w['session']() as db:
        return await _rows(db)


async def unchanged(s, code, op, *args, **changes):
    before = await state(s)
    async with s.w['session']() as db, db.begin():
        with _trace((await db.connection()).sync_connection) as statements:
            try:
                result = await op(db, s, *args, **changes)
            except HTTPException as exc:
                actual = exc.detail['code']
            else:
                actual = 'OK'
    after = await state(s)
    log(
        'check',
        order=s.oid,
        call=op.__name__,
        expected=code,
        result=actual,
        before=before,
        after=after,
        statements=len(statements),
    )
    assert code == actual, f'expected {code}, got {actual}'
    if actual == 'OK':
        assert result is None or result[1] is True
    assert before == after
    assert not any(re.search(r'^(update|insert|delete|merge)\b', stmt) for stmt in statements)


async def policy(s, mode, rev):
    async with s.w['session']() as db, db.begin():
        await _policy(db, s.w, s.g, mode, rev)
    log('policy_commit', group=s.g, revision=rev + 1, mode=mode)


async def committed(s, p, *, legacy=False):
    before = await state(s)
    async with s.w['session']() as db, db.begin():
        writer = await _pid(db)
        accepted, replay = await accept(db, s, p, legacy=legacy)
        assert not replay
    await db.bind.dispose()
    async with s.w['session']() as reader:
        pid = await _pid(reader)
        assert writer != pid
        proposal = await reader.get(s3.Proposal, p.id)
        assert proposal.accepted_order_id == accepted.accepted_order_id
        src = await reader.get(Order, s.oid)
        assert src.status.value == 'cancelled'
        new = await reader.get(Order, proposal.accepted_order_id)
        assert new.status.value == 'draft' and new.replaces_order_id == s.oid
        assert proposal.payload == p.payload and proposal.digest == p.digest
        assert new.quote_seen == new.quote_resolved == s3._accepted_quote(proposal)
        assert new.quote_seen.get(pack.BASIS) == p.payload.get(pack.BASIS)
        assert proposal.accepted_intent_digest == new.creation_fingerprint
        assert new.currency_snapshot == s.w['currency']
        assert new.total_amount == sum(Decimal(s.prices[k]) * q for k, q in s.pairs)
        assert len(new.items) == len(s.pairs)
        assert {i.sellable_unit_id: (i.quantity, i.unit_price, i.subtotal) for i in new.items} == {
            k: (q, Decimal(s.prices[k]), q * Decimal(s.prices[k])) for k, q in s.pairs
        }
        after = await _rows(reader)
        assert {k for k in before if before[k] != after[k]} == {
            'orders',
            'order_items',
            'order_negotiation_proposals',
        }
        log(
            'accepted',
            writer=writer,
            reader=pid,
            offer=proposal.id,
            source=s.oid,
            draft=new.id,
            amount=new.total_amount,
            currency=new.currency_snapshot,
            lines=new.quote_resolved['lines'],
            facts=new.quote_seen.get(pack.BASIS),
            before=before,
            after=after,
        )
    return accepted


@pytest.mark.parametrize(
    'world,point',
    [('KE', 'offer'), ('KE', 'accepted'), ('KE', 'customer'), ('KE', 'customer_offer'), ('UG', 'accepted')],
    indirect=['world'],
)
async def test_keep_agreement(world, point):
    s = await setup(world)
    p = await run(s, offer)
    assert p.digest != s3.proposal_digest(p.payload)
    assert p.payload['total'] == ('135' if world['currency'] == 'UGX' else '135.00')
    if not point.endswith('offer'):
        p = await committed(s, p)
    async with world['session']() as db, db.begin():
        if point.startswith('customer'):
            await set_price(db, UUID(world['rid']), s.c, Decimal(132))
        else:
            await _base(db, world, s.c, 132, 0)
    async with world['session']() as db:
        q = await build_quote(
            db,
            **s.customer,
            operation='client-create',
            items=[dict(sellable_unit_id=k, quantity=n) for k, n in s.pairs],
        )
        assert Decimal(q['total']) == 162
        log('catalog', point=point, current=q['total'], lines=q['lines'], agreed=p.payload['total'])
    if point.endswith('offer'):
        p = await committed(s, p)
    await unchanged(s, 'OK', check, p)


def bottle(p):
    return next(row for row in p.payload[pack.BASIS] if row['role'] == 'bottle')


@pytest.mark.parametrize('kind', ['case', 'plain', 'multi', 'legacy'])
async def test_roles_and_groups(world, kind):
    s = await setup(world, mode=PricingMode.LEGACY, kind='mixed' if kind == 'legacy' else kind)
    p = await run(s, offer)
    rows = p.payload[pack.BASIS]
    assert [r['sku_id'] for r in rows] == sorted(str(k) for k, n in s.pairs)
    if kind == 'multi':
        assert len({r['group_id'] for r in rows if 'group_id' in r}) == 2
        assert sum(r['role'] == 'unbound' for r in rows) == 1
        await policy(s, BAN, 0)
        await unchanged(s, 'BOTTLE_SALE_DISABLED', accept, p)
        return
    if kind == 'legacy':
        assert bottle(p)['mode'] == 'LEGACY' and bottle(p)['policy_revision'] == 0
    else:
        assert len(rows) == 1 and rows[0]['role'] == ('case' if kind == 'case' else 'unbound')
        assert 'mode' not in rows[0] and 'policy_revision' not in rows[0]
        await policy(s, BAN, 0)
    p = await committed(s, p)
    await unchanged(s, 'OK', check, p)


@pytest.mark.parametrize('step', ['offer', 'accept', 'confirm'])
async def test_current_ban(world, step):
    s = await setup(world)
    p = await run(s, offer) if step != 'offer' else None
    if step == 'confirm':
        p = await committed(s, p)
    await policy(s, BAN, 1)
    if step == 'offer':
        await unchanged(s, 'BOTTLE_SALE_DISABLED', offer)
    else:
        await unchanged(s, 'BOTTLE_SALE_DISABLED', accept if step == 'accept' else check, p)


@pytest.mark.parametrize('step', ['accept', 'confirm'])
async def test_no_revival(world, step):
    s = await setup(world)
    p = await run(s, offer)
    if step == 'confirm':
        p = await committed(s, p)
    await policy(s, BAN, 1)
    await policy(s, ALLOW, 2)
    assert bottle(p)['policy_revision'] == 1
    await unchanged(s, 'NEGOTIATION_REPROPOSE_REQUIRED', accept if step == 'accept' else check, p)
    if step == 'accept':
        await unchanged(s, 'NEGOTIATION_PENDING', offer)
        async with world['session']() as db, db.begin():
            await s3.decide_proposal(
                db, order_id=s.oid, proposal_id=p.id, decision=decision(p), action='withdrawn', **s.merchant
            )
    else:
        await unchanged(s, 'OK', accept, p)
        s.oid = p.accepted_order_id
        s.key = uuid4().hex
    new = await run(s, offer)
    assert new.id != p.id and bottle(new)['policy_revision'] == 3
    assert new.payload['lines'] == p.payload['lines'] and new.status == 'pending'
    fresh = await committed(s, new)
    await unchanged(s, 'OK', check, fresh)


@pytest.mark.parametrize('step', ['pending', 'accepted', 'ordinary'])
async def test_pre_basis_records(world, step):
    s = await setup(world, kind='plain' if step == 'ordinary' else 'mixed')
    p = await run(s, offer, legacy=True)
    assert pack.FORMAT not in p.payload
    if step == 'pending':
        await unchanged(s, 'NEGOTIATION_BASIS_MISSING', accept, p)
        async with world['session']() as db, db.begin():
            row, replay = await s3.decide_proposal(
                db, order_id=s.oid, proposal_id=p.id, decision=decision(p), action='rejected', **s.customer
            )
            assert row.status == 'rejected' and not replay
    else:
        p = await committed(s, p, legacy=step == 'accepted')
        await unchanged(s, 'OK', accept, p)
        await unchanged(s, 'OK' if step == 'ordinary' else 'NEGOTIATION_BASIS_MISSING', check, p)


async def test_old_route_fences(r1_client, world):
    from tests.s3_negotiation.test_contract import decide

    s = await setup(world)
    p = await run(s, offer)
    view = s3.proposal_view(p)
    assert 's3_pack_' not in json.dumps(view)
    before = await state(s)
    response = await decide(r1_client, world, {'id': s.oid}, view, key=s.key)
    assert response.status_code == 409 and response.json()['code'] == 'NEGOTIATION_PACK_REQUIRED'
    assert before == await state(s)
    p = await committed(s, p)
    before = await state(s)
    endpoint = f'/api/v1/orders/{p.accepted_order_id}'
    r = await r1_client.post(endpoint + '/confirm', headers=headers(world))
    assert r.status_code == 409 and r.json()['code'] == 'NEGOTIATION_PACK_REQUIRED'
    await policy(s, BAN, 1)
    replay = await decide(r1_client, world, {'id': s.oid}, view, key=s.key)
    assert replay.status_code == 200 and replay.json()['data']['replayed']
    listing = await r1_client.get(endpoint + '/negotiations', headers=headers(world))
    assert listing.status_code == 200 and 's3_pack_' not in listing.text
    assert listing.json()['data']['items'][0]['total'] == '135.00'
    assert before == await state(s)
    async with world['session']() as db, db.begin():
        await OrderCommandService(db).cancel_order(p.accepted_order_id, updated_by=world['actor'])
    await unchanged(s, 'ORDER_NOT_DRAFT', check, p)
    await unchanged(s, 'OK', accept, p)


async def test_identity_and_scope(r1_client, world, other_world):
    import secrets
    from core.security import create_contextual_token, hash_password
    from tests.s1_pricing_quote.test_pack_atomic_confirmation import _second

    s = await setup(world)
    p = await run(s, offer)
    uid = uuid4()
    async with world['session']() as db, db.begin():
        rid = await _second(db, world)
        epoch = await db.scalar(
            text("""INSERT INTO users (id,email,password_hash,is_active)
            VALUES (:id,:email,:pwd,true) RETURNING credential_epoch"""),
            dict(id=uid, email=uid.hex + '@example.com', pwd=hash_password(secrets.token_urlsafe(32))),
        )
        await db.execute(
            text("""INSERT INTO user_roles(user_id,role_id)
            SELECT :id,id FROM roles WHERE name='retailer_operator'"""),
            dict(id=uid),
        )
        await db.execute(
            text("""UPDATE public.wholesaler_retailer_bindings SET tenant_user_id=:u
            WHERE wholesaler_id=:w AND retailer_id=:r"""),
            dict(w=UUID(world['wid']), r=rid, u=uid),
        )
    token = create_contextual_token(
        str(uid), ['retailer_operator'], world['wid'], world['schema'], credential_epoch=epoch
    )
    before = await state(s)
    resp = await r1_client.post(
        f'/api/v1/client/orders/{s.oid}/negotiations/{p.id}/accept',
        json=dict(version=p.version, digest=p.digest),
        headers={'Authorization': 'Bearer ' + token, 'X-Idempotency-Key': str(uuid4())},
    )
    log('other_customer', status=resp.status_code, code=resp.json()['code'])
    assert resp.status_code == 404 and resp.json()['code'] == 'ORDER_NOT_FOUND'
    assert before == await state(s)
    await unchanged(s, 'ORDER_NOT_FOUND', accept, p, actor_id=uid, retailer_id=rid)
    await unchanged(s, 'NO_RETAILER_LINK', accept, p, actor_id=uid)
    await unchanged(s, 'NEGOTIATION_CONTEXT_CHANGED', accept, p, wholesaler_id=UUID(other_world['wid']))
    await unchanged(s, 'PERMISSION_DENIED', offer, actor_id=uid)
    p = await committed(s, p)
    await unchanged(s, 'PERMISSION_DENIED', check, p, actor_id=uid)
    await unchanged(s, 'ORDER_NOT_FOUND', check, p, retailer_id=rid)
    fresh, _ = await _save(world, s.pairs)
    pending = await run(s, offer, order_id=fresh)
    async with world['session']() as db, db.begin():
        await db.execute(text('DELETE FROM user_roles WHERE user_id=:u'), dict(u=UUID(world['customer'])))
    await unchanged(s, 'PERMISSION_DENIED', accept, p)
    await unchanged(s, 'PERMISSION_DENIED', accept, pending, order_id=fresh, idempotency_key=uuid4().hex)


@pytest.mark.parametrize('stage', ['accept', 'confirm'])
async def test_unbind(world, stage):
    s = await setup(world)
    p = await run(s, offer)
    if stage == 'confirm':
        p = await committed(s, p)
    async with world['session']() as db, db.begin():
        await db.execute(
            text("""UPDATE public.wholesaler_retailer_bindings SET status='inactive'
            WHERE wholesaler_id=:w AND retailer_id=:r"""),
            dict(w=UUID(world['wid']), r=UUID(world['rid'])),
        )
    await unchanged(s, 'RETAILER_NOT_BOUND', accept, p)
    if stage == 'confirm':
        await unchanged(s, 'RETAILER_NOT_BOUND', check, p)


async def test_consent_identity(world):
    from copy import copy

    s = await setup(world)
    p = await run(s, offer)
    t = copy(s)
    t.oid, _ = await _save(world, s.pairs)
    q = await run(t, offer)
    assert p.payload['lines'] == q.payload['lines'] and q.id != p.id
    await unchanged(s, 'NEGOTIATION_CONSENT_REQUIRED', check, p, order_id=s.oid)
    await unchanged(s, 'NEGOTIATION_NOT_FOUND', accept, q)
    for v, d in [(p.version + 1, p.digest), (p.version, q.digest)]:
        await unchanged(
            s, 'NEGOTIATION_INTENT_CONFLICT', accept, p, decision=ProposalDecision(version=v, digest=d)
        )
    p = await committed(s, p)
    await unchanged(s, 'NEGOTIATION_CONSENT_REQUIRED', check, p, proposal_id=q.id)
    await unchanged(t, 'NEGOTIATION_IDEMPOTENCY_CONFLICT', accept, q)
    await unchanged(s, 'OK', accept, p)
    old, _ = await _save(world, t.pairs)
    replacement, view = await _save(world, t.pairs, replaces=old)
    assert view['signature_version'] == 'P3'
    await unchanged(t, 'NEGOTIATION_CONSENT_REQUIRED', check, p, order_id=replacement)


@pytest.mark.parametrize('side', ['quote_seen', 'quote_resolved'])
async def test_corrupt_snapshot(world, side):
    s = await setup(world)
    p = await committed(s, await run(s, offer))
    async with world['session']() as db, db.begin():
        await db.execute(
            text(f"UPDATE orders SET {side}={side} - 's3_pack_basis' WHERE id=:id"),
            dict(id=p.accepted_order_id),
        )
    await unchanged(s, 'NEGOTIATION_INTEGRITY', check, p)
    await unchanged(s, 'NEGOTIATION_INTEGRITY', accept, p)


async def test_shape_and_digest(world):
    s = await setup(world)
    p = await run(s, offer)
    before = await state(s)
    for case in (
        'missing',
        'unknown',
        'bool',
        'extra',
        'duplicate',
        'wrong_role',
        'wrong_group',
        'fake_unbound',
        'short',
        'digest',
        'stripped',
        'revision',
        'ratio',
    ):
        # Immutable stored documents: challenge the real verifier on detached copies only.
        row = SimpleNamespace(**vars(p))
        row.payload = data = deepcopy(p.payload)
        f = bottle(row)
        if case == 'missing':
            del data[pack.BASIS]
        elif case == 'stripped':
            del data[pack.BASIS], data[pack.FORMAT]
        elif case == 'unknown':
            data[pack.FORMAT] = 2
        elif case == 'bool':
            data[pack.FORMAT] = True
        elif case == 'extra':
            data[pack.BASIS].append(f)
        elif case == 'short':
            data[pack.BASIS].pop()
        elif case == 'duplicate':
            data[pack.BASIS][1] = data[pack.BASIS][0]
        elif case == 'wrong_role':
            f['role'] = 'case'
        elif case == 'revision':
            f['policy_revision'] = True
        elif case == 'ratio':
            f['bottles_per_case'] = True
        elif case == 'wrong_group':
            f['group_id'] = str(uuid4())
        elif case == 'fake_unbound':
            f.clear()
            f.update(sku_id=str(s.b), role='unbound')
        if case == 'digest':
            row.digest = '0' * 64
        elif case != 'stripped':
            row.digest = s3._stored_digest(data)
        with pytest.raises(HTTPException) as err:
            s3._verify_proposal(row)
            async with world['session']() as db, db.begin():
                parties = pack.Parties(UUID(world['wid']), UUID(world['rid']), UUID(world['customer']))
                await parties.authorize(db, 'accept', first=True)
                await pack.require_current(db, parties, data, 'accept')
        code = err.value.detail['code']
        log('negative_copy', case=case, digest_synchronized=case not in ('stripped', 'digest'), result=code)
        assert code == (
            'NEGOTIATION_REPROPOSE_REQUIRED'
            if case in ('wrong_group', 'fake_unbound')
            else 'NEGOTIATION_INTEGRITY'
        )
    assert before == await state(s)


@pytest.mark.parametrize('point', ['before', 'after'])
async def test_savepoint(world, point, monkeypatch):
    s = await setup(world)
    p = await run(s, offer)
    before = await state(s)
    reached = []
    original = OrderCommandService.cancel_order

    async def interrupt(self, *args, **kw):
        if point == 'after':
            await original(self, *args, **kw)
            await self.db.flush()
        inside = await _rows(self.db)
        assert len(inside['orders']) == len(before['orders']) + 1
        assert len(inside['order_items']) == len(before['order_items']) + 2
        status = await self.db.scalar(text('SELECT status FROM orders WHERE id=:id'), dict(id=s.oid))
        assert status == ('draft' if point == 'before' else 'cancelled')
        assert before == await state(s)
        log('injection', point=point, original=status, inside=inside, before=before)
        reached.append(point)
        raise RuntimeError('interrupt acceptance')

    monkeypatch.setattr(OrderCommandService, 'cancel_order', interrupt)
    async with world['session']() as db, db.begin():
        with pytest.raises(RuntimeError, match='interrupt acceptance'):
            await accept(db, s, p)
        assert reached == [point] and before == await _rows(db)
    after = await state(s)
    log('outer_commit', point=point, after=after)
    assert after == before


async def tx(db):
    pid = await _pid(db)
    xid = await db.scalar(text('SELECT pg_current_xact_id()::text'))
    log('session', pid=pid, xid=xid, db_now=await s3.authoritative_now(db))
    return pid


async def release(holder, observer, hp, wp, *, deadline=None):
    blockers = await observer.scalar(text('SELECT pg_blocking_pids(:p)'), dict(p=wp))
    assert hp in blockers
    log(
        'before_release',
        holder=hp,
        waiter=wp,
        blockers=blockers,
        deadline=deadline,
        db_now=await s3.authoritative_now(observer),
    )
    await holder.commit()
    log('commit', pid=hp)


async def denied(waiter, task, wp, expected):
    with pytest.raises(HTTPException) as err:
        await task
    assert err.value.detail['code'] == expected
    # Commit a rejection too, to expose any residual writes.
    await waiter.commit()
    log('refused', pid=wp, result=expected)


async def test_source_order_wait(world):
    s = await setup(world)
    session = world['session']
    async with session() as holder, session() as waiter, session() as observer:
        hp, wp = await tx(holder), await tx(waiter)
        await holder.execute(text('SELECT id FROM orders WHERE id=:id FOR UPDATE'), dict(id=s.oid))
        task = asyncio.create_task(offer(waiter, s))
        await _wait(observer, hp, wp, task, 'orders')
        await policy(s, BAN, 1)
        await policy(s, ALLOW, 2)
        at = await observer.scalar(
            text('SELECT pricing_policy_updated_at FROM inventory_pack_groups WHERE id=:g'), dict(g=s.g)
        )
        await release(holder, observer, hp, wp)
        p = await task
        await waiter.commit()
        row = await observer.get(s3.Proposal, p.id)
        log('source_wait', pid=wp, created=row.created_at, updated=at, fact=bottle(row))
        assert row.created_at < at and bottle(row)['policy_revision'] == 3
    p = await committed(s, p)
    await unchanged(s, 'OK', check, p)


@pytest.mark.parametrize(
    'first,stage',
    [
        ('policy', 'offer'),
        ('policy', 'accept'),
        ('policy', 'confirm'),
        ('agreement', 'offer'),
        ('agreement', 'accept'),
    ],
)
async def test_policy_lock(world, first, stage):
    s = await setup(world)
    p = await run(s, offer) if stage != 'offer' else None
    if stage == 'confirm':
        p = await committed(s, p)
    before = await state(s)

    def action(db):
        if stage == 'offer':
            return offer(db, s)
        return (accept if stage == 'accept' else check)(db, s, p)

    session = world['session']
    async with session() as holder, session() as waiter, session() as observer:
        hp, wp = await tx(holder), await tx(waiter)
        log('race', first=first, stage=stage, holder=hp, waiter=wp)
        if first == 'policy':
            await _policy(holder, world, s.g, BAN, 1)
            task = asyncio.create_task(action(waiter))
        else:
            result = await action(holder)
            task = asyncio.create_task(_policy(waiter, world, s.g, BAN, 1))
        await _wait(observer, hp, wp, task, 'skus')
        assert before == await _rows(observer)
        await release(holder, observer, hp, wp)
        if first == 'policy':
            await denied(waiter, task, wp, 'BOTTLE_SALE_DISABLED')
            assert before == await _rows(observer)
        else:
            await task
            await waiter.commit()
            pid = result.id if stage == 'offer' else p.id
            saved = await observer.get(s3.Proposal, pid)
            assert bottle(saved)['policy_revision'] == 1
            assert saved.status == ('pending' if stage == 'offer' else 'accepted')
            log('commit', pid=wp, proposal=pid, decision=saved.status, fact=bottle(saved))
        row = (
            await observer.execute(
                text("""SELECT bottle_pricing_mode,pricing_policy_revision
            FROM inventory_pack_groups WHERE id=:g"""),
                dict(g=s.g),
            )
        ).one()
        assert tuple(row) == (BAN.value, 2)
        log(
            'race_end',
            stage=stage,
            mode=row[0],
            revision=row[1],
            before=before,
            after=await _rows(observer),
        )


@pytest.mark.parametrize(
    'stage,expire', [('accept', False), ('accept', True), ('confirm', False), ('confirm', True)]
)
async def test_real_deadline(world, stage, expire):
    s = await setup(world)
    p = await run(s, offer, ttl=5 if expire else 600)
    if stage == 'confirm':
        p = await committed(s, p)
    before = await state(s)
    session = world['session']
    async with session() as holder, session() as waiter, session() as observer:
        hp, wp = await tx(holder), await tx(waiter)
        table, key = ('skus', 'id') if stage == 'accept' else ('inventory_stocks', 'sku_id')
        await holder.execute(text(f'SELECT {key} FROM {table} WHERE {key}=:s FOR UPDATE'), dict(s=s.b))
        task = asyncio.create_task((accept if stage == 'accept' else check)(waiter, s, p))
        await _wait(observer, hp, wp, task, table)
        initial = await s3.authoritative_now(observer)
        assert initial < p.expires_at
        log('deadline', pid=wp, blocked_at=initial, expiry=p.expires_at, stage=stage)
        if expire:
            async with asyncio.timeout(10):
                while await s3.authoritative_now(observer) < p.expires_at:
                    await asyncio.sleep(0.025)
        await release(holder, observer, hp, wp, deadline=p.expires_at)
        if expire:
            await denied(waiter, task, wp, 'NEGOTIATION_EXPIRED')
        else:
            result = await task
            await waiter.commit()
            assert result is None if stage == 'confirm' else not result[1]
            assert await s3.authoritative_now(observer) < p.expires_at
        after = await _rows(observer)
        log(
            'deadline_end',
            stage=stage,
            expired=expire,
            db_now=await s3.authoritative_now(observer),
            before=before,
            after=after,
        )
        if expire or stage == 'confirm':
            assert before == after
        else:
            assert (await observer.get(s3.Proposal, p.id)).status == 'accepted'
    if expire and stage == 'confirm':
        await unchanged(s, 'OK', accept, p)
