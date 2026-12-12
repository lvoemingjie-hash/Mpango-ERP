"""Explicit two-level inventory commitments and their SKU lock boundary."""
from dataclasses import dataclass
from decimal import Decimal
from math import ceil
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select, text

from models.inventory_reservation import InventoryReservation
from models.inventory_stock import InventoryStock
from services.package_identity import lock_sku_catalog_rows


def pack_refusal(code, message):
    return HTTPException(status_code=409, detail={"code": code, "message": message})


@dataclass(frozen=True, slots=True)
class PackGroup:
    id: UUID
    product_id: UUID
    case_sku_id: UUID
    bottle_sku_id: UUID
    bottles_per_case: int

    @property
    def members(self):
        return self.case_sku_id, self.bottle_sku_id

    def matches(self, case, bottle):
        return (case and bottle and case.catalog_product_id == bottle.catalog_product_id == self.product_id
                and case.unit.strip().casefold() == "box" and bottle.unit.strip().casefold() == "bottle"
                and case.package_quantity == self.bottles_per_case and bottle.package_quantity == 1)


async def find_groups(db, sku_ids):
    ids = set(sku_ids)
    if not ids:
        return {}
    rows = (await db.execute(text("""
        SELECT id,product_id,case_sku_id,bottle_sku_id,bottles_per_case
        FROM inventory_pack_groups
        WHERE case_sku_id=ANY(CAST(:ids AS uuid[])) OR bottle_sku_id=ANY(CAST(:ids AS uuid[]))
    """), {"ids": list(ids)})).mappings()
    groups = {}
    for row in rows:
        group = PackGroup(**row)
        for sku_id in group.members:
            if sku_id in groups:
                raise pack_refusal("PACK_BINDING_INVALID", "A sellable unit belongs to more than one case binding")
            groups[sku_id] = group
    return groups


async def lock_pack_catalog(db, sku_ids, *, include_deleted=False):
    selected = set(sku_ids)
    before = await find_groups(db, selected)
    skus, products = await lock_sku_catalog_rows(db, selected | before.keys(), include_deleted=include_deleted)
    after = await find_groups(db, selected | before.keys())
    if before != after:
        raise pack_refusal("PACK_BINDING_CHANGED", "The packaging binding changed while acquiring inventory locks")
    for group in set(after.values()):
        if not group.matches(skus.get(group.case_sku_id), skus.get(group.bottle_sku_id)):
            raise pack_refusal("PACK_BINDING_INVALID", "The selected case and bottle definitions no longer match")
    return skus, products, after


async def protect_bound_definition(db, sku, *, unit, package_quantity):
    if ((unit is not None and unit != sku.unit)
            or (package_quantity is not None and package_quantity != sku.package_quantity)):
        if await find_groups(db, (sku.id,)):
            raise pack_refusal("PACK_DEFINITION_IMMUTABLE", "A linked case or bottle keeps its original unit and pack size")


@dataclass(slots=True)
class PackStock:
    group: PackGroup
    cases: InventoryStock
    bottles: InventoryStock
    pending: Decimal

    def check(self, *, cases_on_hand=None, bottles_on_hand=None):
        cases = self.cases.quantity_on_hand if cases_on_hand is None else cases_on_hand
        bottles = self.bottles.quantity_on_hand if bottles_on_hand is None else bottles_on_hand
        whole_reserved = self.cases.quantity_reserved
        loose_reserved = self.bottles.quantity_reserved
        if any(value != int(value) for value in (cases, bottles, whole_reserved, loose_reserved, self.pending)):
            raise pack_refusal("PACK_INTEGER_STOCK_REQUIRED", "Linked case and bottle stock requires whole units")
        if (self.pending < 0 or not 0 <= whole_reserved <= cases or not 0 <= loose_reserved <= bottles
                or self.pending > (cases - whole_reserved) * self.group.bottles_per_case):
            raise pack_refusal("STOCK_RESERVED_CONFLICT", "This change would leave existing inventory commitments uncovered")

    def can_reserve(self, cases, bottles):
        return (cases <= self.sale_capacity(self.group.case_sku_id)
                and bottles + cases * self.group.bottles_per_case <= self.sale_capacity(self.group.bottle_sku_id))

    def sale_capacity(self, sku_id):
        free_cases = self.cases.quantity_on_hand - self.cases.quantity_reserved
        if sku_id == self.group.case_sku_id:
            return free_cases - ceil(self.pending / self.group.bottles_per_case)
        free_bottles = self.bottles.quantity_on_hand - self.bottles.quantity_reserved
        return free_bottles + free_cases * self.group.bottles_per_case - self.pending


async def pack_stocks(db, groups, stocks=None):
    if not groups:
        return {}
    if stocks is None:
        rows = (await db.scalars(select(InventoryStock).where(
            InventoryStock.sku_id.in_(groups), InventoryStock.is_deleted.is_(False),
        ).execution_options(populate_existing=True))).all()
        stocks = {row.sku_id: row for row in rows}
    pending = dict((await db.execute(text("""
        SELECT sku_id,sum(pending_split)
        FROM inventory_reservations
        WHERE sku_id=ANY(CAST(:ids AS uuid[])) AND status='reserved' AND is_deleted IS FALSE
        GROUP BY sku_id
    """), {"ids": [group.bottle_sku_id for group in set(groups.values())]})).all())
    by_group = {}
    for group in set(groups.values()):
        if not all(sku_id in stocks for sku_id in group.members):
            raise pack_refusal("PACK_STOCK_UNAVAILABLE", "The sealed and loose stock rows must both be present")
        view = PackStock(group, stocks[group.case_sku_id], stocks[group.bottle_sku_id],
                         pending.get(group.bottle_sku_id, Decimal(0)))
        view.check()
        by_group[group.id] = view
    return {sku_id: by_group[group.id] for sku_id, group in groups.items()}


async def reallocate_released_bottles(db, stocks, released_skus):
    """Called after release is flushed and all group stocks are locked. Never lock peer orders."""
    groups = await find_groups(db, released_skus)
    for sku_id in sorted(released_skus.intersection(groups)):
        group = groups[sku_id]
        if sku_id != group.bottle_sku_id:
            continue
        bottles = stocks[sku_id]
        active = (
            InventoryReservation.sku_id == sku_id,
            InventoryReservation.status == "reserved",
            InventoryReservation.is_deleted.is_(False),
        )
        waiting = (await db.scalars(
            select(InventoryReservation)
            .where(*active, InventoryReservation.pending_split > 0)
            .order_by(InventoryReservation.id)
            .with_for_update(of=InventoryReservation)
            .execution_options(populate_existing=True)
        )).all()
        if not waiting:
            continue
        backed = await db.scalar(select(func.sum(
            InventoryReservation.quantity - InventoryReservation.pending_split
        )).where(*active))
        if backed != bottles.quantity_reserved:
            raise pack_refusal("RESERVATION_AGGREGATE_MISMATCH", "Loose stock does not match active reservations")

        # Sealed commitments are derived from total pending, never from individual pick plans.
        view = PackStock(group, stocks[group.case_sku_id], bottles, sum(row.pending_split for row in waiting))
        view.check()
        for row in waiting:
            allocated = min(row.pending_split, bottles.quantity_on_hand - bottles.quantity_reserved)
            if not allocated:
                break
            row.pending_split -= allocated
            bottles.quantity_reserved += allocated
            view.pending -= allocated
        view.check()
        await db.flush()


def require_pack_capacity(pack_by_sku, quantities, *, code, status_code):
    for view in {pack_by_sku[sku_id].group.id: pack_by_sku[sku_id]
                 for sku_id in quantities if sku_id in pack_by_sku}.values():
        cases = quantities.get(view.group.case_sku_id, 0)
        bottles = quantities.get(view.group.bottle_sku_id, 0)
        if not view.can_reserve(cases, bottles):
            raise HTTPException(status_code=status_code, detail={
                "code": code,
                "message": "There is not enough sealed and loose stock for this order together",
            })
