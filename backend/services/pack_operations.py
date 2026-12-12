"""Bind case and bottle stock explicitly and record physical picking."""
from decimal import Decimal
from math import ceil
from uuid import uuid4

from sqlalchemy import select, text

from models.inventory_movement import InventoryMovement
from models.inventory_reservation import InventoryReservation
from models.order import OrderStatus
from services.inventory_service import InventoryService
from services.pack_inventory import PackGroup, PackStock, find_groups, lock_pack_catalog, pack_refusal


async def bind_case_and_bottle(db, product_id, case_id, bottle_id, actor):
    if case_id == bottle_id:
        raise pack_refusal("PACK_BINDING_INVALID", "Select a different sealed case and loose bottle SKU")
    skus, products, groups = await lock_pack_catalog(db, (case_id, bottle_id))
    case = skus.get(case_id)
    bottle = skus.get(bottle_id)
    product = products.get(product_id)
    if not case or not bottle or not product:
        raise pack_refusal("PACK_BINDING_INVALID", "Both SKUs must belong to this product")
    bottles_per_case = case.package_quantity
    group = PackGroup(uuid4(), product_id, case_id, bottle_id, int(bottles_per_case))
    if (not group.matches(case, bottle) or not 2 <= bottles_per_case <= 2147483647
            or not case.is_active or not bottle.is_active or not product.is_active or product.is_deleted):
        raise pack_refusal("PACK_BINDING_INVALID", "Use active box and bottle SKUs with a fixed whole box size")
    if groups:
        existing = groups.get(case_id)
        if existing and existing.members == group.members and existing.product_id == product_id:
            return existing
        raise pack_refusal("PACK_BINDING_EXISTS", "One of these SKUs is already linked")
    stocks = await InventoryService().lock_stocks(
        db, {case_id: case.sku_code, bottle_id: bottle.sku_code}, require_active=True,
    )
    busy = await db.scalar(text("""
        SELECT EXISTS(SELECT 1 FROM inventory_reservations
        WHERE sku_id IN (:case_id, :bottle_id) AND status='reserved' AND is_deleted IS FALSE)
    """), {"case_id": case_id, "bottle_id": bottle_id})
    if busy or any(stock.quantity_reserved for stock in stocks.values()):
        raise pack_refusal("PACK_BINDING_ACTIVE_RESERVATIONS", "Finish the existing reservations before linking these SKUs")
    PackStock(group, stocks[case_id], stocks[bottle_id], Decimal(0)).check()
    await db.execute(text("""
        INSERT INTO inventory_pack_groups(id,product_id,case_sku_id,bottle_sku_id,bottles_per_case,created_by)
        VALUES (:id,:product,:case_id,:bottle_id,:ratio,:actor)
    """), {"id": group.id, "product": product_id, "case_id": case_id, "bottle_id": bottle_id,
           "ratio": group.bottles_per_case, "actor": actor})
    return group


async def order_split_plan(db, order_id):
    rows = (await db.execute(text("""
        SELECT g.id AS group_id,c.sku_code AS case_code,b.sku_code AS bottle_code,
               ceil(sum(r.pending_split)/g.bottles_per_case)::int AS cases_opened,
               g.bottles_per_case
        FROM inventory_reservations r
        JOIN inventory_pack_groups g ON g.bottle_sku_id=r.sku_id
        JOIN skus c ON c.id=g.case_sku_id JOIN skus b ON b.id=g.bottle_sku_id
        WHERE r.order_id=:order_id AND r.status='reserved' AND r.pending_split>0
          AND r.is_deleted IS FALSE
        GROUP BY g.id,c.sku_code,b.sku_code ORDER BY g.id
    """), {"order_id": order_id})).mappings()
    return [dict(row) for row in rows]


async def _split_receipts(db, order_id):
    return [dict(row) for row in (await db.execute(text("""
        SELECT id,group_id,cases_opened,bottles_added,created_at
        FROM inventory_pack_splits WHERE order_id=:id ORDER BY group_id
    """), {"id": order_id})).mappings()]


async def split_order_cases(db, order_id, actor, expected):
    # Preserve order-first locking. InventoryService obtains the complete
    # SKU set before there are any locks on another order's reservations.
    from services.order_command_service import OrderCommandService

    commands = OrderCommandService(db)
    order = await commands._load_locked(order_id)
    receipts = await _split_receipts(db, order_id)
    if receipts and {row["group_id"]: row["cases_opened"] for row in receipts} == expected:
        return receipts
    if order.status not in (OrderStatus.CONFIRMED, OrderStatus.PARTIALLY_PAID, OrderStatus.PAID):
        raise pack_refusal("PACK_SPLIT_ORDER_STATUS", "Only an active confirmed order can be picked")
    stocks = await commands._prelock_reservation_stocks(order)
    plan = await order_split_plan(db, order_id)
    if not plan or {row["group_id"]: row["cases_opened"] for row in plan} != expected:
        raise pack_refusal("PACK_SPLIT_PLAN_CHANGED", "Reload the pick plan before opening cases")
    groups = {group.id: group for group in (await find_groups(db, stocks)).values()}
    for row in plan:
        await _open_cases(db, groups[row["group_id"]], stocks, order_id, actor, row["cases_opened"])
    return await _split_receipts(db, order_id)


async def _open_cases(db, group, stocks, order_id, actor, cases_opened):
    reservations = (await db.scalars(select(InventoryReservation).where(
        InventoryReservation.sku_id == group.bottle_sku_id,
        InventoryReservation.status == "reserved",
        InventoryReservation.is_deleted.is_(False),
        InventoryReservation.pending_split > 0,
    ).order_by(InventoryReservation.id).with_for_update(of=InventoryReservation)
        .execution_options(populate_existing=True))).all()
    cases, bottles = (stocks[sku_id] for sku_id in group.members)
    pending = sum((row.pending_split for row in reservations), Decimal(0))
    own_pending = sum(row.pending_split for row in reservations if row.order_id == order_id)
    view = PackStock(group, cases, bottles, pending)
    view.check()
    if cases_opened != ceil(own_pending / group.bottles_per_case):
        raise pack_refusal("PACK_SPLIT_PLAN_CHANGED", "Reload the pick plan before opening cases")
    added = cases_opened * group.bottles_per_case
    if bottles.quantity_on_hand + added > Decimal("9999999999.99"):
        raise pack_refusal("PACK_CAPACITY_OVERFLOW", "There is no room to record these loose bottles")

    split_id = await db.scalar(text("""
        INSERT INTO inventory_pack_splits(group_id,order_id,cases_opened,bottles_added,created_by)
        VALUES (:group_id,:order_id,:count,:added,:actor) RETURNING id
    """), {"group_id": group.id, "order_id": order_id, "count": cases_opened, "added": added, "actor": actor})
    for stock, change in ((cases, -cases_opened), (bottles, added)):
        before = stock.quantity_on_hand
        stock.quantity_on_hand = before + change
        db.add(InventoryMovement(
            sku_id=stock.sku_id, movement_type="pack_conversion", quantity=change,
            quantity_before=before, quantity_after=stock.quantity_on_hand,
            reference_type="pack_split", reference_id=split_id, created_by=actor,
        ))
        await db.flush()
    left = Decimal(added)
    for reservation in sorted(reservations, key=lambda row: (row.order_id != order_id, row.id)):
        backed = min(reservation.pending_split, left)
        reservation.pending_split -= backed
        bottles.quantity_reserved += backed
        left -= backed
        if not left:
            break
    view.pending = pending - (added - left)
    view.check()
    await db.flush()
