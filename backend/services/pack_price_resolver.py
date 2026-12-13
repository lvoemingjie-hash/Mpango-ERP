"""Internal price snapshot. No endpoint, authorization grant, writes or stock reads.

Pass authenticated, tenant-bound inputs and UUID selectors. A single statement
sees one MVCC snapshot even at READ COMMITTED. Never reuse it across commands.
"""
from copy import deepcopy
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.domain.pack_pricing import (
    CustomerPrice, PackPrices, PriceLine, PriceRefused, PricingMode, SkuPrice, price_pack,
)
from repositories.pricing_repository import effective_price
from services.pack_inventory import PackGroup, lock_pack_catalog
from services.pricing_quote_service import COUNTRY_CURRENCY, CurrencySource, money


# Explicit qualification prevents fallback to another schema on a missing table.
# Join groups again over the expanded set to detect even a sibling in two groups.
_SNAPSHOT = """
WITH registration AS (
    SELECT tr.id, tr.wholesaler_id, tr.country, count(*) OVER () AS n
    FROM public.tenant_registrations tr JOIN public.wholesalers w ON w.id=tr.wholesaler_id
    WHERE tr.tenant_schema=current_schema() AND tr.status='active'
      AND tr.provisioning_completed_at IS NOT NULL AND NOT tr.is_deleted
      AND w.status='active' AND NOT w.is_deleted
), wanted AS (
    SELECT unnest(CAST(:ids AS uuid[])) AS sid
), pairs AS (
    SELECT case_sku_id, bottle_sku_id FROM {q}.inventory_pack_groups
    WHERE case_sku_id IN (SELECT sid FROM wanted) OR bottle_sku_id IN (SELECT sid FROM wanted)
), expanded AS (
    SELECT sid FROM wanted UNION SELECT case_sku_id FROM pairs UNION SELECT bottle_sku_id FROM pairs
)
SELECT current_setting('transaction_isolation') AS isolation, e.sid, s.id, s.sku_code, s.catalog_product_id, s.unit, s.package_quantity, s.display_label,
       s.is_active AND p.is_active AND NOT p.is_deleted AS available, p.name AS product_name,
       s.base_price, s.pricing_revision, rp.price, g.id AS gid, g.product_id, g.case_sku_id,
       g.bottle_sku_id, g.bottles_per_case, g.bottle_pricing_mode, g.pricing_policy_revision,
       EXISTS (SELECT 1 FROM public.wholesaler_retailer_bindings b
               JOIN public.retailers r ON r.id=b.retailer_id AND NOT r.is_deleted
               WHERE b.wholesaler_id=:wid AND b.retailer_id=:rid
                 AND b.status='active' AND NOT b.is_deleted) AS bound
FROM registration t CROSS JOIN expanded e
LEFT JOIN {q}.skus s ON s.id=e.sid AND NOT s.is_deleted
LEFT JOIN {q}.catalog_products p ON p.id=s.catalog_product_id
LEFT JOIN {q}.retailer_prices rp ON rp.sku_id=s.id AND rp.retailer_id=:rid AND NOT rp.is_deleted
LEFT JOIN {q}.inventory_pack_groups g ON e.sid IN (g.case_sku_id,g.bottle_sku_id)
WHERE t.n=1 AND t.id=:registration AND t.wholesaler_id=:wid AND t.country=:country
  AND current_schema()=:schema
"""


@dataclass(frozen=True)
class CatalogLocks:
    """Acquire once at the existing 048 catalog boundary, never after stock locks."""
    transaction: object
    savepoint: object
    skus: dict
    products: dict
    groups: dict

    @classmethod
    async def acquire(cls, db: AsyncSession, sku_ids):
        catalog = await lock_pack_catalog(db, sku_ids)
        return cls(db.get_transaction(), db.get_nested_transaction(), *catalog)

    def check(self, db, row, group):
        # A policy-only update need not change either SKU tuple. An older
        # repeatable snapshot could still see the old policy after waiting.
        if (row.isolation != 'read committed' or self.transaction is None or self.transaction is not db.get_transaction()
                or not self.transaction.is_active or self.savepoint is not db.get_nested_transaction()
                or row.sid not in self.skus or row.catalog_product_id not in self.products
                or self.groups.get(row.sid) != group):
            raise PriceRefused('PRICE_LOCK_CONTEXT_INVALID')


@dataclass(frozen=True)
class Reference:
    sku_id: UUID
    line: dict | None
    reason: str | None


def _group(row):
    if row.gid is None:
        return None
    return PackGroup(row.gid, row.product_id, row.case_sku_id, row.bottle_sku_id, row.bottles_per_case)


def _price(row, rid):
    override = CustomerPrice(rid, row.price) if row.price is not None else None
    return SkuPrice(row.sid, row.pricing_revision, row.base_price, override)


def _available(row):
    size = row.package_quantity
    return (row.id and row.available and row.unit and row.unit.strip() and size is not None
            and size.is_finite() and size > 0 and size == size.quantize(Decimal('0.001')))


def _pack_line(rows, row, group, quantity, rid, currency):
    case, bottle = (rows.get(sid) for sid in group.members)
    if (not case or not bottle or not case.id or not bottle.id or not case.unit or not bottle.unit
            or _group(case) != group or _group(bottle) != group or not group.matches(case, bottle)):
        raise PriceRefused('PACK_BINDING_INVALID')
    if not _available(case) or not _available(bottle):
        raise PriceRefused('SELLABLE_UNIT_UNAVAILABLE')
    try:
        mode = PricingMode(row.bottle_pricing_mode)
    except ValueError as exc:
        raise PriceRefused('PACK_PRICING_INVALID') from exc
    prices = PackPrices(group.id, _price(case, rid), _price(bottle, rid),
                        group.bottles_per_case, row.pricing_policy_revision, mode)
    [line] = price_pack(prices, retailer_id=rid, currency=currency,
                        cases=quantity if row.sid == case.id else 0,
                        bottles=quantity if row.sid == bottle.id else 0).lines
    basis = dict(version=1, group_id=str(group.id), product_id=str(group.product_id),
                 case_sku_id=str(case.id), bottle_sku_id=str(bottle.id),
                 bottles_per_case=group.bottles_per_case, mode=mode.value,
                 policy_revision=prices.policy_revision, revision=line.revision, source=line.source)
    if line.conversion:
        conversion = line.conversion
        basis.update(case_revision=conversion.case_revision, case_source=conversion.case_source,
                     case_price=format(conversion.case_price, 'f'))
    return line, basis


def _resolve(rows, row, quantity, rid, currency):
    group = _group(row)
    if group:
        line, basis = _pack_line(rows, row, group, quantity, rid, currency)
    else:
        if not _available(row):
            raise PriceRefused('SELLABLE_UNIT_UNAVAILABLE')
        value, origin, reason = effective_price(row.base_price, row.price)
        if reason:
            raise PriceRefused(reason)
        money(row.base_price, currency)
        price = money(value, currency)
        line = PriceLine(row.sid, quantity, price, money(price * quantity, currency),
                         origin, row.pricing_revision)
        basis = None
    return dict(sku_id=str(row.sid), sku_code=row.sku_code, product_name=row.product_name,
                quantity=quantity, unit=row.unit, package_quantity=format(row.package_quantity.normalize(), 'f'),
                display_label=row.display_label or row.unit, unit_price=format(line.unit_price, 'f'),
                subtotal=format(line.subtotal, 'f'), revision=line.revision, source=line.source, basis=basis)


@dataclass(frozen=True)
class PriceSnapshot:
    source: CurrencySource
    retailer_id: UUID
    references: tuple[Reference, ...]

    def quote(self, *, actor_id: UUID, operation: str) -> dict:
        """All or nothing, including the sum across unrelated groups."""
        if not isinstance(actor_id, UUID) or not isinstance(operation, str) or not operation.strip():
            raise PriceRefused('QUOTE_CONTEXT_INVALID')
        lines = []
        for ref in self.references:
            if ref.reason:
                raise PriceRefused(ref.reason)
            lines.append(deepcopy(ref.line))
        src = self.source
        with localcontext(Context(prec=28)):
            try:
                total = money(sum(Decimal(line['subtotal']) for line in lines), src.currency)
            except HTTPException as exc:
                raise PriceRefused(exc.detail['code']) from exc
        return dict(tenant=src.tenant_schema, wholesaler=src.wholesaler_id,
                    retailer=str(self.retailer_id), actor=str(actor_id), operation=operation,
                    country=src.country, currency=src.currency, registration=src.registration_id,
                    lines=lines, total=format(total, 'f'))


async def resolve_prices(db: AsyncSession, *, source: CurrencySource, retailer_id: UUID,
                         items, locks: CatalogLocks | None = None) -> PriceSnapshot:
    """Read (SKU UUID, integer quantity) pairs. For reference prices request one unit.

    Caller owns authentication, flush and transaction. If locked, the caller must
    already hold the full 048 set. This function never acquires a missing lock.
    """
    quantities = {}
    for sid, quantity in items:
        if not isinstance(sid, UUID):
            raise PriceRefused('INVALID_SKU')
        if sid in quantities:
            raise PriceRefused('QUOTE_DUPLICATE_LINE')
        if type(quantity) is not int or not 1 <= quantity <= 10000:
            raise PriceRefused('INVALID_QUANTITY')
        quantities[sid] = quantity
    if not quantities:
        raise PriceRefused('EMPTY_QUOTE')
    try:
        wid, registration = UUID(source.wholesaler_id), UUID(source.registration_id)
    except (ValueError, AttributeError, TypeError) as exc:
        raise PriceRefused('TENANT_CONTEXT_INVALID') from exc
    schema = 't_' + wid.hex
    if (str(wid) != source.wholesaler_id or str(registration) != source.registration_id
            or source.tenant_schema != schema or db.info.get('tenant_schema') != schema
            or str(db.info.get('tenant_id')) != str(wid) or source.currency not in ('KES', 'UGX')
            or COUNTRY_CURRENCY.get(source.country) != source.currency or not isinstance(retailer_id, UUID)):
        raise PriceRefused('TENANT_CONTEXT_INVALID')
    with db.no_autoflush:
        result = await db.execute(text(_SNAPSHOT.format(q=f'"{schema}"')), dict(
            ids=list(quantities), wid=wid, rid=retailer_id, registration=registration,
            country=source.country, schema=schema))
    rows = {}
    for row in result:
        if not row.bound:
            raise PriceRefused('RETAILER_NOT_BOUND')
        if row.sid in rows:
            raise PriceRefused('PACK_BINDING_INVALID')
        if locks is not None:
            locks.check(db, row, _group(row))
        rows[row.sid] = row
    if not quantities.keys() <= rows.keys():
        raise PriceRefused('TENANT_CONTEXT_INVALID')
    refs = []
    with localcontext(Context(prec=28)):
        for sid, quantity in sorted(quantities.items()):
            try:
                line = _resolve(rows, rows[sid], quantity, retailer_id, source.currency)
            except PriceRefused as exc:
                refs.append(Reference(sid, None, exc.code))
            except HTTPException as exc:
                refs.append(Reference(sid, None, exc.detail['code']))
            else:
                refs.append(Reference(sid, line, None))
    return PriceSnapshot(source, retailer_id, tuple(refs))
