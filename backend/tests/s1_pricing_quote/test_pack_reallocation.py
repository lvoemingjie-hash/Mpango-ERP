"""Cancellation must reuse loose bottles without manufacturing a stock movement."""
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from services.order_command_service import OrderCommandService
from services.pack_inventory import find_groups, pack_stocks
from services.pack_operations import split_order_cases
from tests.s1_pricing_quote.test_review_r2 import (
    _interleave, _linked_pack, _opening_case_plan, _pack_facts, _pay_pack,
    _prepare_draft, _retailer_pack_draft,
)

pytestmark = pytest.mark.asyncio


async def _command(http, owner, order, action, expected=200):
    response = await http.post(f"/api/v1/orders/{order}/{action}", headers=owner)
    assert response.status_code == expected, response.json()
    return response.json()


async def _arrange(http, world, *, reverse=False, split=True, boxes=2):
    _, units, owner = await _linked_pack(http, world, boxes=boxes)
    whole = await _retailer_pack_draft(http, world, [(units['SEALED'], 1)])
    a, b, c = [await _retailer_pack_draft(http, world, [(units['LOOSE'], n)]) for n in (3, 6, 5)]
    for order in (a, b, c):
        await _command(http, owner, order, 'confirm')
    # Make the peer ordering deterministic without changing any commitments.
    async with world['session']() as db:
        for index, order in enumerate((b, a, c) if reverse else (a, b, c), 1):
            await db.execute(text('UPDATE inventory_reservations SET id=:id WHERE order_id=:order'),
                             {'id': UUID(int=index), 'order': UUID(order)})
        await db.commit()
    if split:
        route, plan = await _opening_case_plan(http, c, owner, 1, 12)
        receipt = await http.post(route, headers=owner, json=plan)
        assert receipt.status_code == 200, receipt.json()
    return owner, units, whole, a, b, c


async def _check(world, units, *, cases, loose, pending, capacity, splits, whole=0):
    stock, rows, moves, count = await _pack_facts(world)
    active = {row.order_id: (row.quantity, row.pending_split) for row in rows
              if row.status == 'reserved' and row.sku_code == 'LOOSE'}
    assert active == pending
    assert stock == {'SEALED': (cases, whole), 'LOOSE': (loose, sum(q - p for q, p in pending.values()))}
    assert count == splits
    assert len([m for m in moves if m.movement_type == 'pack_conversion']) == 2 * splits
    sealed = UUID(units['SEALED'])
    async with world['session']() as db:
        view = (await pack_stocks(db, await find_groups(db, [sealed])))[sealed]
        assert view.sale_capacity(sealed) == capacity
    print(f'{stock=} {capacity=} {splits=} pending={sum(p for _, p in pending.values())}')


async def _orders(world, *ids):
    async with world['session']() as db:
        return (await db.execute(text('''
            SELECT to_jsonb(o),to_jsonb(i),to_jsonb(h),r.id,r.order_id,r.order_item_id,r.quantity,r.sku_id
            FROM orders o JOIN order_items i ON i.order_id=o.id
            JOIN order_credit_holds h ON h.order_id=o.id
            JOIN inventory_reservations r ON r.order_item_id=i.id
            WHERE o.id=ANY(CAST(:ids AS uuid[])) ORDER BY o.id,i.id
        '''), {'ids': [UUID(key) for key in ids]})).all()


@pytest.mark.parametrize('reverse', [False, True])
async def test_reuse_and_replay(r1_client, world, reverse):
    http = r1_client
    owner, units, _, a, b, c = await _arrange(http, world, reverse=reverse)
    await _check(world, units, cases=1, loose=12, capacity=0, splits=1,
                 pending={a: (3, 2 if reverse else 0), b: (6, 0 if reverse else 2), c: (5, 0)})
    await _pay_pack(http, b, owner, 54)
    peers = await _orders(world, a, b)
    assert len(peers) == 2
    before = await _pack_facts(world)
    await _command(http, owner, c, 'cancel')
    await _check(world, units, cases=1, loose=12, capacity=1, splits=1, pending={a: (3, 0), b: (6, 0)})
    assert await _orders(world, a, b) == peers
    after = await _pack_facts(world)
    assert after[2:] == before[2:]
    await _command(http, owner, c, 'cancel', 409)
    assert await _pack_facts(world) == after
    await _command(http, owner, a, 'cancel')
    await _check(world, units, cases=1, loose=12, capacity=1, splits=1, pending={b: (6, 0)})
    assert (await http.get(f'/api/v1/orders/{b}/pack-split', headers=owner)).json()['data'] == []
    await _command(http, owner, b, 'fulfill')
    await _check(world, units, cases=1, loose=6, capacity=1, splits=1, pending={})
    final = await _pack_facts(world)
    assert [m.quantity for m in final[2] if m.movement_type == 'deduction'] == [-6]
    await _command(http, owner, b, 'fulfill', 409)
    assert await _pack_facts(world) == final


async def test_unopened_cancel(r1_client, world):
    owner, units, _, a, b, c = await _arrange(r1_client, world, split=False)
    for order in (c, a):
        await _command(r1_client, owner, order, 'cancel')
    await _check(world, units, cases=2, loose=0, pending={b: (6, 6)}, capacity=1, splits=0)
    assert not (await _pack_facts(world))[2]


async def test_partial_reuse_preserves_other_customer_and_whole_case(r1_client, world):
    http = r1_client
    owner, units, whole, a, b, c = await _arrange(http, world, boxes=3)
    await _command(http, owner, whole, 'confirm')
    second = uuid4()
    async with world['session']() as db:
        await db.execute(text("INSERT INTO public.retailers(id,phone,name) VALUES(:id,:phone,'Other')"),
                         {'id': second, 'phone': '+256' + str(second.int)[:12]})
        await db.execute(text('''INSERT INTO public.wholesaler_retailer_bindings
            (wholesaler_id,retailer_id,status,outstanding_balance) VALUES(:wid,:rid,'active',0)'''),
            {'wid': UUID(world['wid']), 'rid': second})
        await db.commit()
    create = await _prepare_draft({**world, 'rid': str(second)},
                                  [{'sellable_unit_id': units['LOOSE'], 'quantity': 4}])
    async with world['session']() as db:
        other = str(await create(db))
        await db.commit()
    await _command(http, owner, other, 'confirm')
    peers = await _orders(world, a, b, whole, other)
    assert len(peers) == 4
    await _command(http, owner, c, 'cancel')
    assert await _orders(world, a, b, whole, other) == peers
    await _check(world, units, cases=2, loose=12, whole=1, capacity=0, splits=1,
                 pending={a: (3, 0), b: (6, 0), other: (4, 1)})
    await _opening_case_plan(http, other, owner, 1, 12)
    await _pay_pack(http, other, owner, 36)
    assert (await _command(http, owner, other, 'fulfill', 409))['code'] == 'PACK_SPLIT_REQUIRED'
    await _command(http, owner, a, 'cancel')
    await _check(world, units, cases=2, loose=12, whole=1, capacity=1, splits=1,
                 pending={b: (6, 0), other: (4, 0)})


async def test_credit_failure_reverts_reallocation(r1_client, world, monkeypatch):
    owner, _, _, a, b, c = await _arrange(r1_client, world)
    before = await _pack_facts(world), await _orders(world, a, b, c)
    balance = text('SELECT outstanding_balance FROM public.wholesaler_retailer_bindings WHERE retailer_id=:id')
    params = {'id': UUID(world['rid'])}
    settle = OrderCommandService._settle_cancel_hold

    async def fail(self, order, updated_by):
        assert await self.db.scalar(text('SELECT pending_split FROM inventory_reservations WHERE order_id=:id'),
                                    {'id': UUID(b)}) == 0
        await settle(self, order, updated_by)
        await self.db.flush()
        assert await self.db.scalar(balance, params) == initial - 45
        raise HTTPException(status_code=409, detail={'code': 'INJECTED_AFTER_SETTLEMENT', 'message': 'test'})

    monkeypatch.setattr(OrderCommandService, '_settle_cancel_hold', fail)
    async with world['session']() as db:
        initial = await db.scalar(balance, params)
    response = await _command(r1_client, owner, c, 'cancel', 409)
    assert response['code'] == 'INJECTED_AFTER_SETTLEMENT'
    async with world['session']() as db:
        assert await db.scalar(balance, params) == initial
    assert (await _pack_facts(world), await _orders(world, a, b, c)) == before
    print('HTTP 409 after reallocation and credit settlement: orders, holds, balance and inventory restored')


@pytest.mark.parametrize('cancel_first', [True, False])
@pytest.mark.parametrize('peer', ['cancel', 'split', 'fulfill', 'confirm'])
async def test_cancel_lock_wait(r1_client, world, peer, cancel_first):
    http = r1_client
    owner, units, whole, a, b, c = await _arrange(http, world)
    if peer == 'fulfill':
        await _pay_pack(http, b, owner, 54)
    route, plan = await _opening_case_plan(http, b, owner, 1, 12)
    expected = {UUID(plan['splits'][0]['group_id']): 1}

    async def cancel(db):
        await OrderCommandService(db).cancel_order(UUID(c), updated_by=world['actor'])
        return 'cancelled'

    async def compete(db):
        commands = OrderCommandService(db)
        try:
            if peer == 'cancel':
                await commands.cancel_order(UUID(a), updated_by=world['actor'])
            elif peer == 'split':
                await split_order_cases(db, UUID(b), UUID(world['actor']), expected)
            elif peer == 'fulfill':
                await commands.fulfill_order(UUID(b), updated_by=world['actor'])
            else:
                await commands.confirm_order(UUID(whole), updated_by=world['actor'])
        except HTTPException as error:
            assert error.status_code == 409
            # Keep the leader's locks until the observer sees the follower waiting.
            return error.detail['code']
        return 'ok'

    pair = (cancel, compete) if cancel_first else (compete, cancel)
    results = await _interleave(world, *pair, waiting_sql='FOR UPDATE')
    outcome = results[1 if cancel_first else 0]
    print(f'{peer=} {cancel_first=} {results=}')
    assert outcome == {
        'cancel': 'ok', 'split': 'PACK_SPLIT_PLAN_CHANGED' if cancel_first else 'ok',
        'fulfill': 'ok' if cancel_first else 'PACK_SPLIT_REQUIRED',
        'confirm': 'ok' if cancel_first else 'INSUFFICIENT_AVAILABLE_STOCK',
    }[peer]
    opened = int(peer == 'split' and not cancel_first)
    shipped = peer == 'fulfill' and cancel_first
    reserved = int(peer == 'confirm' and cancel_first)
    active = {a: (3, 0), b: (6, 0)}
    if peer == 'cancel':
        del active[a]
    if shipped:
        del active[b]
    await _check(world, units, cases=1 - opened, loose=12 + 12 * opened - 6 * shipped, whole=reserved,
                 pending=active, capacity=1 - opened - reserved, splits=1 + opened)
    if opened:
        before = await _pack_facts(world)
        replay = await http.post(route, headers=owner, json=plan)
        assert replay.status_code == 200 and await _pack_facts(world) == before
