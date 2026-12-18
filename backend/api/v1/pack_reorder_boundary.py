"""Unregistered S2 client commands. The request transaction owns the draft."""
import json
from collections import Counter
from decimal import Decimal
from uuid import UUID

from fastapi import Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.context import get_tenant_context
from api.dependencies import get_tenant_db_session
from api.middleware.rbac import RequirePermission
from api.v1 import pack_draft_boundary as drafts
from api.v1.client.dependencies import ClientIdentity, resolve_client_identity
from api.v1.client.orders import _order_to_client_view
from api.v1.pack_quote_boundary import _quote_identity, _unique_fields
from core.domain.pack_pricing import PriceRefused
from core.security import TokenPayload
from crud.order import get_order_for_retailer
from schemas.client import ClientOrderView
from schemas.common import DataResponse
from schemas.reorder import ClientReorderCreateRequest, ReorderPreview, ReorderQuoteRequest, ReorderSelection
from services import pack_quote_adapter as quotes
from services import reorder_service as history
from services.pack_draft_service import persist_draft
from services.pack_order_snapshot import Buyer, Cart
from services.pack_price_resolver import resolve_prices
from services.pricing_quote_service import refuse


async def _buyer(request, db, client, token):
    tenant, actor = await _quote_identity(request, db, token)
    if client.token is not token or client.user_id != str(actor) or client.tenant_id != str(tenant):
        refuse('QUOTE_CONTEXT_CHANGED', 'Inconsistent retailer identity', status=403)
    buyer = Buyer(tenant, UUID(client.retailer_id), actor, history.OPERATION)
    return buyer, await buyer.authorize(db)


def _original(item, fact, currency):
    return dict(product_name=item.product_name, sku_code=item.sku_code,
                sellable_unit_id=fact['sellable_unit_id'], identity_status=item.identity_status,
                unit=item.unit_snapshot, package_quantity=fact['package_quantity'],
                display_label=item.display_label_snapshot, quantity=item.quantity,
                unit_price=history._historical_amount(item.unit_price, currency),
                subtotal=history._historical_amount(item.subtotal, currency))


async def _row(db, order, item, fact, choice, refs, duplicates):
    row = dict(source_item_id=str(item.id), selection=choice, status='REMOVED',
               original=_original(item, fact, order.currency_snapshot))
    if choice['action'] == 'remove':
        return row
    keep = choice['action'] == 'keep'
    sid = (fact if keep else choice)['sellable_unit_id']
    reason = history._identity_reason(fact) if keep else None
    if sid in duplicates:
        reason = 'QUOTE_DUPLICATE_LINE'
    if not reason:
        ref = refs[sid]
        reason = ref.reason
        line = ref.line
        if not reason and keep and (line['unit'] != fact['unit'] or
                                    Decimal(line['package_quantity']) != Decimal(fact['package_quantity'])):
            reason = 'PACKAGING_IDENTITY_CHANGED'
    if reason:
        return dict(row, status='UNAVAILABLE', reason=reason)
    return dict(row, status='READY', current={k: line[k] for k in quotes._PUBLIC_LINE},
                stock_warning=await history._stock_warning(db, line))


async def _preview(db, buyer, source, source_id, body):
    order = await history.load_source(db, source_order_id=source_id,
                                      wholesaler_id=buyer.wholesaler, retailer_id=buyer.retailer)
    choices = history.canonical_selections(order, body.model_dump(exclude_none=True).get('selections'))
    audit = history._audit(order, choices)
    selected = history._selected_items(audit, refuse_unavailable=False)
    counts = Counter(i['sellable_unit_id'] for i in selected)
    duplicates = {sid for sid, count in counts.items() if count > 1}
    items = tuple((UUID(i['sellable_unit_id']), i['quantity']) for i in selected
                  if i['sellable_unit_id'] not in duplicates)
    # One pricing snapshot supplies both the per-row diagnostics and the offer.
    refs = {}
    if items:
        prices = await resolve_prices(db, source=source, retailer_id=buyer.retailer, items=items)
        refs = {str(ref.sku_id): ref for ref in prices.references}
    rows = [await _row(db, order, item, fact, choice, refs, duplicates)
            for item, fact, choice in zip(history._historical_items(order), audit['source_lines'],
                                         choices, strict=True)]
    quote = delta = None
    currency = source.currency
    if items and all(row['status'] != 'UNAVAILABLE' for row in rows):
        cart = Cart(items, source_id, tuple(ReorderSelection.model_validate(c) for c in choices))
        cart.selected()
        resolved = prices.quote(actor_id=buyer.actor, operation=buyer.operation)
        history.validate_source_selection(audit, resolved)
        resolved['reorder'] = audit
        quote = quotes._project(resolved, cart, None)
        if history._historical_money_verified(order, currency):
            quantum = Decimal(1).scaleb(-history.CURRENCY_SCALE[currency])
            delta = format((Decimal(quote['total']) - order.total_amount).quantize(quantum), 'f')
    known = order.currency_snapshot in history.CURRENCY_SCALE
    return ReorderPreview(
        source_order_id=str(order.id), rows=rows, quote=quote, ready=quote is not None,
        historical_total=history._historical_amount(order.total_amount, order.currency_snapshot),
        historical_currency=order.currency_snapshot,
        historical_currency_status='KNOWN' if known else 'LEGACY_CURRENCY_UNVERIFIED',
        current_total=quote['total'] if quote else None, current_currency=currency, delta=delta)


async def preview_reorder_quote(
    source_order_id: UUID, request: Request,
    client: ClientIdentity = Depends(resolve_client_identity),
    token: TokenPayload = Depends(RequirePermission('client:orders:create')),
    _read: TokenPayload = Depends(RequirePermission('client:orders:read')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[ReorderPreview]:
    buyer, source = await _buyer(request, db, client, token)
    body = await drafts._inputs(request, ReorderQuoteRequest)
    try:
        return DataResponse(data=await _preview(db, buyer, source, source_order_id, body))
    except PriceRefused as exc:
        refuse(exc.code, 'Cannot quote the selected items')


class _ClientCreateAccess(RequirePermission):
    """A reorder needs read as well as create, including on a durable retry."""

    async def __call__(self, request: Request, db: AsyncSession = Depends(get_tenant_db_session)) -> TokenPayload:
        token = await super().__call__(request)
        try:
            raw = json.loads(await request.body(), object_pairs_hook=_unique_fields)
            if not isinstance(raw, dict):
                raise ValueError
        except (ValueError, RecursionError):
            refuse('VALIDATION_ERROR', 'Invalid order request', status=422)
        if 'source_order_id' in raw:
            await RequirePermission('client:orders:read')(request)
            # Authority-only callbacks cannot prove a committed reorder. Require
            # the injected session and the actual snapshot/receipt path below.
            if get_tenant_context(request).session is not db:
                refuse('REORDER_CONTEXT_REQUIRED', 'Verify the durable order')
            try:
                raw['source_order_id'] = UUID(raw["source_order_id"])
            except (TypeError, ValueError, AttributeError):
                refuse('VALIDATION_ERROR', 'Invalid source order', status=422)
            request.state.reorder_body = quotes._parse(ClientReorderCreateRequest, raw)
        return token


async def submit_client_order(
    request: Request, response: Response,
    client: ClientIdentity = Depends(resolve_client_identity),
    token: TokenPayload = Depends(_ClientCreateAccess('client:orders:create')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[ClientOrderView]:
    body = getattr(request.state, 'reorder_body', None)
    if body is None:
        return await drafts._client(request, response, token, db, client, None)
    buyer, _ = await _buyer(request, db, client, token)
    keys = request.headers.getlist('X-Idempotency-Key')
    if len(keys) != 1:
        refuse('MISSING_IDEMPOTENCY_KEY', 'Provide one request key', status=400)
    cart, audit = await quotes._reorder_cart(db, buyer, body.source_order_id, body)
    if not cart.items:
        refuse('REORDER_EMPTY_SELECTION', 'Select at least one item', status=422)
    try:
        result = await persist_draft(db, buyer, cart, token=body.quote_token,
                                     request_key=keys[0], notes=body.notes)
    except PriceRefused as exc:
        refuse(exc.code, 'Review the selected items and request a fresh quote')
    order = await get_order_for_retailer(db, str(result.order_id), str(buyer.wholesaler),
                                         str(buyer.retailer))
    if (order is None or order.created_by != buyer.actor or order.creation_operation != buyer.operation
            or order.replaces_order_id is not None or (order.quote_resolved or {}).get('reorder') != audit):
        refuse('ORDER_NOT_FOUND', 'Order not found', status=404)
    response.status_code = status.HTTP_201_CREATED
    return DataResponse(data=_order_to_client_view(order),
                        message='Existing draft replayed' if result.replayed else 'Order submitted successfully')
