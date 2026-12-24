"""Opt-in catalog projections for the isolated transaction candidate only."""
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_tenant_db_session
from api.middleware.rbac import RequirePermission
from api.v1 import pricing
from api.v1.client import products
from api.v1.client.dependencies import ClientIdentity, resolve_client_identity
from api.v1.pack_quote_boundary import _quote_identity
from core.domain.pack_pricing import PriceRefused
from core.security import TokenPayload
from schemas.common import DataResponse
from services.order_creation_service import assert_binding
from services.pack_price_resolver import resolve_prices
from services.pricing_quote_service import resolve_currency
from services.staff_management_service import current_staff_access


async def _references(db, tenant, retailer, ids):
    source = await resolve_currency(db, tenant)
    try:
        snapshot = await resolve_prices(
            db, source=source, retailer_id=retailer, items=[(sid, 1) for sid in ids])
    except PriceRefused as exc:
        raise HTTPException(403, detail="Catalog context unavailable") from exc
    result = {}
    for ref in snapshot.references:
        line = ref.line
        result[str(ref.sku_id)] = dict(
            currency=source.currency, price=line['unit_price'] if line else None,
            price_source=line['source'] if line else None, unorderable_reason=ref.reason)
    return result


async def _project(db, client, items):
    # Preserve the product page, media and 048 availability. Never return the
    # legacy effective price, admin price inputs or the resolver's private basis.
    units = [unit for product in items for unit in product['units']]
    if not units:
        return
    refs = await _references(db, client.tenant_id, UUID(client.retailer_id),
                             [UUID(unit['sellable_unit_id']) for unit in units])
    for unit in units:
        unit.pop('base_price', None)
        unit.pop('pricing_revision', None)
        unit.update(refs[unit['sellable_unit_id']])
        unit['can_order'] = unit['in_stock'] and unit['price'] is not None
    for product in items:
        product['can_order'] = any(unit['can_order'] for unit in product['units'])


async def catalog_page(
    request: Request, page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100),
    category: str | None = None, search: str | None = None,
    client: ClientIdentity = Depends(resolve_client_identity),
    token: TokenPayload = Depends(RequirePermission('client:catalog:read')),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    await _quote_identity(request, db, token)
    response = await products.list_products(page, size, category, search, client, token, db)
    await _project(db, client, response.data['items'])
    return response


async def catalog_detail(
    request: Request, product_id: str, client: ClientIdentity = Depends(resolve_client_identity),
    token: TokenPayload = Depends(RequirePermission('client:catalog:read')),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    await _quote_identity(request, db, token)
    response = await products.get_product(product_id, client, token, db)
    item = response.data.model_dump()
    await _project(db, client, [item])
    return response.model_copy(update={'data': item})


async def order_prices(
    request: Request, retailer_id: UUID, page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=100), order_skus: str | None = Query(None, max_length=3700),
    token: TokenPayload = Depends(RequirePermission('pricing:read')),
    db: AsyncSession = Depends(get_tenant_db_session),
):
    if order_skus is None:
        return await pricing.list_retailer_prices(retailer_id, page, size, token, db)

    # The search page and the management price table paginate independently.
    # Resolve exactly the visible SKU IDs, never zip two different pages.
    tenant, actor = await _quote_identity(request, db, token)
    access = await current_staff_access(db, tenant, token.tenant_schema, actor)
    if not {'orders:create', 'skus:read'} <= set(access['permissions']):
        raise HTTPException(403, detail="Order access required")
    await assert_binding(db, token.tenant_id, retailer_id)
    try:
        ids = [UUID(value) for value in order_skus.split(',')]
    except ValueError as exc:
        raise HTTPException(422, detail="Invalid order units") from exc
    if len(ids) > size or len(ids) != len(set(ids)):
        raise HTTPException(422, detail="Invalid order units")
    rows = (await db.execute(text("""
        SELECT s.id, s.sku_code, p.orderable_quantity,
               coalesce(i.quantity_on_hand - i.quantity_reserved, 0) AS free
        FROM skus s LEFT JOIN inventory_stocks i ON i.sku_id=s.id AND i.is_deleted IS NOT TRUE
        LEFT JOIN inventory_pack_capacity p ON p.sku_id=s.id
        WHERE s.id=ANY(:ids) AND s.is_active AND s.is_deleted IS NOT TRUE
    """), dict(ids=ids))).all()
    if len(rows) != len(ids):
        raise HTTPException(404, detail="Order units unavailable")
    refs = await _references(db, tenant, retailer_id, ids)
    items = []
    for row in rows:
        item = dict(order_reference=True, sku_id=str(row.id), sku_code=row.sku_code, retailer_id=str(retailer_id),
                    **refs[str(row.id)])
        if 'inventory:read' in access['permissions']:
            capacity = row.free if row.orderable_quantity is None else row.orderable_quantity
            item.update(in_stock=capacity > 0, available_after_opening_case=capacity > 0 >= row.free)
        items.append(item)
    return DataResponse(success=True, data=dict(items=items, total=len(items)))


def install_catalog_candidate(app: FastAPI) -> None:
    """Replace exactly three read slots before startup. Leave POST and cache alone."""
    if app.middleware_stack is not None or app.openapi_schema is not None:
        raise RuntimeError('Expected an unused application')
    routes = list(app.routes)
    for suffix, original, handler in (
        ('client/products', products.list_products, catalog_page),
        ('client/products/{product_id}', products.get_product, catalog_detail),
        ('pricing/prices', pricing.list_retailer_prices, order_prices),
    ):
        path = '/api/v1/' + suffix
        slots = [i for i, r in enumerate(routes) if r.path == path and 'GET' in r.methods]
        if len(slots) != 1:
            raise RuntimeError(f'Expected one GET {path}')
        i = slots[0]
        old = routes[i]
        if old.endpoint is not original or old.dependencies or old.methods != {'GET'}:
            raise RuntimeError(f'Unexpected GET contract {path}')
        router = APIRouter()
        router.add_api_route(path, handler, methods=['GET'], name=old.name,
                             status_code=old.status_code, response_model=DataResponse[dict])
        routes[i] = router.routes[0]
    app.router.routes[:] = routes
