"""Fulfill/cancel pre-lock discipline: ALL distinct stock rows locked
in one global (sorted sku_id) order BEFORE any inventory write."""
from __future__ import annotations

import asyncio
from http import HTTPStatus

import pytest
from sqlalchemy import text

from tests.order_state_r1.support import (
    _second_session,
    http_action,
    http_create_order,
    make_bound_retailer,
    osd1_cashier_token,
    seed_sku_with_stock,
)

pytestmark = pytest.mark.asyncio


def _observe_prelock(monkeypatch, schema, tenant_id, sku_ids, oracle):
    from services.inventory_service import InventoryService

    expected = sorted(sku_ids)
    low, high = expected
    real_lock = InventoryService.lock_stocks
    completed = False
    checked = False

    async def observe(self, db, sku_codes, **kwargs):
        nonlocal completed
        if completed:  # Fulfillment reuses the helper for individual deductions.
            return await real_lock(self, db, sku_codes, **kwargs)
        pid = await db.scalar(text('SELECT pg_backend_pid()'))
        async with await _second_session(schema, tenant_id) as probe:
            # Hold the larger row. While the batch waits for it, the smaller
            # row must already be unavailable to this independent transaction.
            held = await probe.scalar(text(
                'SELECT sku_id FROM inventory_stocks WHERE sku_id=:high FOR UPDATE NOWAIT'
            ), {'high': high})
            assert str(held) == high
            batch = asyncio.create_task(real_lock(self, db, sku_codes, **kwargs))
            try:
                async with asyncio.timeout(8):
                    while not await probe.scalar(text(
                        'SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))'
                    ), {'pid': pid}):
                        if batch.done():
                            pytest.fail(f'{oracle} batch did not wait for upper SKU: {batch.result().keys()}')
                        await asyncio.sleep(0.01)
                available = await probe.scalar(text(
                    'SELECT sku_id FROM inventory_stocks WHERE sku_id=:low FOR UPDATE SKIP LOCKED'
                ), {'low': low})
                assert available is None, f'{oracle} lower SKU not locked before upper SKU'
                await probe.rollback()
                stocks = await asyncio.wait_for(batch, 8)
            finally:
                if not batch.done():
                    batch.cancel()
                    await asyncio.gather(batch, return_exceptions=True)
        assert [str(row.sku_id) for row in stocks.values()] == expected, f'{oracle} wrong batch'
        completed = True
        return stocks

    async def before_write():
        nonlocal checked
        if not checked:
            assert completed, f'{oracle} first write before complete prelock'
            async with await _second_session(schema, tenant_id) as probe:
                sql = 'SELECT sku_id FROM inventory_stocks WHERE sku_id IN (:low,:high)'
                params = {'low': low, 'high': high}
                rows = (await probe.scalars(text(sql), params)).all()
                assert sorted(map(str, rows)) == expected
                assert not (await probe.scalars(text(sql + ' FOR UPDATE SKIP LOCKED'), params)).all(), oracle
            checked = True
            print(f'{oracle} lower held during upper wait; both locked before write: {expected}')

    monkeypatch.setattr(InventoryService, 'lock_stocks', observe)
    return before_write, lambda: checked


async def test_fulfill_prelocks_all_stocks_before_first_write(
    r1_client, s2_clean_db, provisioned_pool, cashier_identity, monkeypatch
):
    """Spy on the lock helper and the deduction: every distinct stock row
    must be locked BEFORE the first deduct_on_fulfillment call, and lock
    order must be the sorted sku_id order."""
    db, reg = s2_clean_db
    token = await osd1_cashier_token(r1_client, cashier_identity)
    ret_id, schema, _ws = await make_bound_retailer(db, provisioned_pool, reg)
    sku_z, sid_z = await seed_sku_with_stock(db, schema, ret_id, price="10.00")
    sku_a, sid_a = await seed_sku_with_stock(db, schema, ret_id, price="20.00")
    # item order in the request is z first then a; global lock order must
    # still be sorted by sku_id (independent of item order)
    oid = await http_create_order(r1_client, token, ret_id,
                                  [{"sku_code": sku_z, "quantity": 1},
                                   {"sku_code": sku_a, "quantity": 2}])
    assert (await http_action(r1_client, token, oid, "confirm")).status_code == 200
    pay = await http_action(r1_client, token, oid, "pay",
                            {"amount": 50.00, "method": "cash"})
    assert pay.status_code == 200, pay.text

    from services.inventory_service import InventoryService

    before_write, checked = _observe_prelock(monkeypatch, schema, _ws, (sid_a, sid_z), 'OSR1-M9-ORACLE')
    real_deduct = InventoryService.deduct_on_fulfillment

    async def spy_deduct(self, db_, **kwargs):
        await before_write()
        return await real_deduct(self, db_, **kwargs)

    monkeypatch.setattr(InventoryService, "deduct_on_fulfillment", spy_deduct)

    resp = await http_action(r1_client, token, oid, "fulfill")
    assert resp.status_code == HTTPStatus.OK, resp.text

    assert checked(), 'no deduction observed'


async def test_cancel_prelocks_all_stocks_in_global_order(
    r1_client, s2_clean_db, provisioned_pool, cashier_identity, monkeypatch
):
    """F2/M13 oracle: cancel pre-locks every distinct stock row in ONE
    global sorted-sku_id order BEFORE the first reservation-release write."""
    db, reg = s2_clean_db
    token = await osd1_cashier_token(r1_client, cashier_identity)
    ret_id, schema, _ws = await make_bound_retailer(db, provisioned_pool, reg)
    sku_z, sid_z = await seed_sku_with_stock(db, schema, ret_id, price="10.00")
    sku_a, sid_a = await seed_sku_with_stock(db, schema, ret_id, price="20.00")
    oid = await http_create_order(r1_client, token, ret_id,
                                  [{"sku_code": sku_z, "quantity": 1},
                                   {"sku_code": sku_a, "quantity": 2}])
    assert (await http_action(r1_client, token, oid, "confirm")).status_code == 200

    from services.order_command_service import OrderCommandService

    before_write, checked = _observe_prelock(monkeypatch, schema, _ws, (sid_a, sid_z), 'OSR1-M13-ORACLE')
    real_release = OrderCommandService._release_reservations

    async def spy_release(self, order, stocks):
        await before_write()
        return await real_release(self, order, stocks)

    monkeypatch.setattr(OrderCommandService, "_release_reservations", spy_release)

    resp = await http_action(r1_client, token, oid, "cancel")
    assert resp.status_code == 200, resp.text

    assert checked(), 'no release observed'
