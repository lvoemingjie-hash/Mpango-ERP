"""Tenant-local schema for explicitly linked sealed cases and loose bottles."""
from sqlalchemy import text


PACK_INVENTORY_REVISION = "048_pack_inventory"

PACK_INVENTORY_DDL = (
    """CREATE TABLE {q}.inventory_pack_groups (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        product_id UUID NOT NULL REFERENCES {q}.catalog_products(id) ON DELETE RESTRICT,
        case_sku_id UUID NOT NULL UNIQUE REFERENCES {q}.skus(id) ON DELETE RESTRICT,
        bottle_sku_id UUID NOT NULL UNIQUE REFERENCES {q}.skus(id) ON DELETE RESTRICT,
        bottles_per_case INTEGER NOT NULL CHECK (bottles_per_case > 1),
        created_by UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CHECK (case_sku_id <> bottle_sku_id)
    )""",
    """ALTER TABLE {q}.inventory_reservations ADD COLUMN pending_split NUMERIC(12,2)
       NOT NULL DEFAULT 0 CONSTRAINT ck_inventory_reservations_pending_split
       CHECK (pending_split >= 0 AND pending_split <= quantity)""",
    """CREATE TABLE {q}.inventory_pack_splits (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        group_id UUID NOT NULL REFERENCES {q}.inventory_pack_groups(id) ON DELETE RESTRICT,
        order_id UUID NOT NULL REFERENCES {q}.orders(id) ON DELETE RESTRICT,
        cases_opened INTEGER NOT NULL CHECK (cases_opened > 0),
        bottles_added BIGINT NOT NULL CHECK (bottles_added > 0),
        created_by UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (order_id, group_id)
    )""",
    """CREATE VIEW {q}.inventory_pack_capacity AS
       SELECT member.sku_id,
              CASE WHEN p.is_active AND NOT p.is_deleted AND c.is_active AND NOT c.is_deleted
                     AND b.is_active AND NOT b.is_deleted
                     AND c.catalog_product_id=p.id AND b.catalog_product_id=p.id
                     AND lower(trim(c.unit))='box' AND lower(trim(b.unit))='bottle'
                     AND c.package_quantity=g.bottles_per_case AND b.package_quantity=1
                     AND free_cases>=0 AND free_bottles>=0
                     AND pending_qty<=free_cases*g.bottles_per_case
                   THEN member.capacity ELSE 0 END AS orderable_quantity
       FROM {q}.inventory_pack_groups g
       JOIN {q}.catalog_products p ON p.id=g.product_id
       JOIN {q}.skus c ON c.id=g.case_sku_id JOIN {q}.skus b ON b.id=g.bottle_sku_id
       LEFT JOIN {q}.inventory_stocks cs ON cs.sku_id=c.id AND NOT cs.is_deleted
       LEFT JOIN {q}.inventory_stocks bs ON bs.sku_id=b.id AND NOT bs.is_deleted
       CROSS JOIN LATERAL (
          SELECT cs.quantity_on_hand-cs.quantity_reserved AS free_cases,
                 bs.quantity_on_hand-bs.quantity_reserved AS free_bottles,
                 COALESCE(sum(r.pending_split),0) AS pending_qty
          FROM {q}.inventory_reservations r
          WHERE r.sku_id=b.id AND r.status='reserved' AND NOT r.is_deleted
       ) stock
       CROSS JOIN LATERAL (VALUES
          (c.id, free_cases-ceil(pending_qty/g.bottles_per_case)),
          (b.id, free_bottles+free_cases*g.bottles_per_case-pending_qty)
       ) AS member(sku_id,capacity)""",
)


async def pack_inventory_catalog_present(db, schema):
    return bool(await db.scalar(text("""
        SELECT to_regclass(:groups) IS NOT NULL AND to_regclass(:splits) IS NOT NULL
        AND to_regclass(:capacity) IS NOT NULL
        AND EXISTS (
            SELECT 1 FROM pg_attribute a JOIN pg_constraint c ON c.conrelid=a.attrelid
            WHERE a.attrelid=to_regclass(:reservations) AND a.attname='pending_split'
              AND a.attnotnull AND NOT a.attisdropped
              AND c.conname='ck_inventory_reservations_pending_split' AND c.convalidated
        )
    """), {"groups": f'"{schema}".inventory_pack_groups',
           "splits": f'"{schema}".inventory_pack_splits', "capacity": f'"{schema}".inventory_pack_capacity',
           "reservations": f'"{schema}".inventory_reservations'}))
