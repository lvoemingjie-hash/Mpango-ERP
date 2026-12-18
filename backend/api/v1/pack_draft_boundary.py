"""Unregistered HTTP adapters for new drafts and targeted replacements. The request owns commit."""
import json
from uuid import UUID

from fastapi import Depends, Request, Response, status
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_tenant_db_session
from api.middleware.rbac import RequirePermission
from api.v1.client.dependencies import ClientIdentity, resolve_client_identity
from api.v1.client.orders import _order_to_client_view
from api.v1.orders import order_to_schema
from api.v1.pack_quote_boundary import _quote_identity, _unique_fields
from core.domain.pack_pricing import PriceRefused
from core.security import TokenPayload
from crud.order import get_order_for_retailer
from schemas.client import ClientCreateOrderRequest, ClientOrderView
from schemas.common import DataResponse
from schemas.order import OrderResponse, WholesalerOrderCreateRequest
from services.pack_draft_service import persist_draft
from services.pack_order_snapshot import Buyer
from services.pack_quote_adapter import _Item, _cart, _parse
from services.pricing_quote_service import refuse


class _MerchantDraft(WholesalerOrderCreateRequest):
    model_config = {'extra': 'forbid', 'from_attributes': False}
    items: list[_Item] = Field(min_length=1, max_length=100)


class _ClientDraft(ClientCreateOrderRequest):
    items: list[_Item] = Field(min_length=1, max_length=100)


async def _inputs(request, model):
    try:
        raw = json.loads(await request.body(), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        refuse('VALIDATION_ERROR', 'Invalid draft request', status=422)
    return _parse(model, raw)


async def _submit(request, db, buyer, body, *, replaces: UUID | None):
    keys = request.headers.getlist('X-Idempotency-Key')
    if len(keys) != 1:
        refuse('MISSING_IDEMPOTENCY_KEY', 'Provide one request key', status=400)
    # Validate the buyer before looking up any compatibility codes. Submission
    # itself reauthorizes and arbitrates committed replay vs new consent.
    source = await buyer.authorize(db, replacing=replaces is not None)
    cart = await _cart(db, body, source.tenant_schema)
    try:
        result = await persist_draft(db, buyer, cart, token=body.quote_token,
                                     request_key=keys[0], notes=body.notes, replaces=replaces)
    except PriceRefused as exc:
        refuse(exc.code, 'Review the selected items and request a fresh quote')
    order = await get_order_for_retailer(db, str(result.order_id), str(buyer.wholesaler),
                                         str(buyer.retailer))
    if (order is None or order.created_by != buyer.actor
            or order.creation_operation != buyer.operation or order.replaces_order_id != replaces):
        refuse('ORDER_NOT_FOUND', 'Order not found', status=404)
    return order, result.replayed


async def create_merchant(
    request: Request, response: Response,
    token: TokenPayload = Depends(RequirePermission('orders:create')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> OrderResponse:
    return await _merchant(request, response, token, db, None)


async def replace_merchant(
    order_id: UUID, request: Request, response: Response,
    token: TokenPayload = Depends(RequirePermission('orders:create')),
    _update: TokenPayload = Depends(RequirePermission('orders:update')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> OrderResponse:
    return await _merchant(request, response, token, db, order_id)


async def _merchant(request, response, token, db, target):
    tenant, actor = await _quote_identity(request, db, token)
    body = await _inputs(request, _MerchantDraft)
    try:
        retailer = UUID(body.retailer_id)
    except ValueError:
        refuse('RETAILER_REQUIRED', 'Select a valid retailer', status=422)
    buyer = Buyer(tenant, retailer, actor, 'merchant-create')
    order, replayed = await _submit(request, db, buyer, body, replaces=target)
    response.status_code = status.HTTP_201_CREATED
    return OrderResponse(data=order_to_schema(order), message=_message(replayed, target, 'Order created successfully'))


async def create_client(
    request: Request, response: Response,
    client: ClientIdentity = Depends(resolve_client_identity),
    token: TokenPayload = Depends(RequirePermission('client:orders:create')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[ClientOrderView]:
    return await _client(request, response, token, db, client, None)


async def replace_client(
    order_id: UUID, request: Request, response: Response,
    client: ClientIdentity = Depends(resolve_client_identity),
    token: TokenPayload = Depends(RequirePermission('client:orders:create')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[ClientOrderView]:
    return await _client(request, response, token, db, client, order_id)


async def _client(request, response, token, db, client, target):
    tenant, actor = await _quote_identity(request, db, token)
    if client.token is not token or client.user_id != str(actor) or client.tenant_id != str(tenant):
        refuse('QUOTE_CONTEXT_CHANGED', 'Inconsistent retailer identity', status=403)
    body = await _inputs(request, _ClientDraft)
    buyer = Buyer(tenant, UUID(client.retailer_id), actor, 'client-create')
    order, replayed = await _submit(request, db, buyer, body, replaces=target)
    response.status_code = status.HTTP_201_CREATED
    return DataResponse(data=_order_to_client_view(order),
                        message=_message(replayed, target, 'Order submitted successfully'))


def _message(replayed, target, created):
    if replayed:
        return 'Existing draft replayed'
    return 'Old draft cancelled and replacement created' if target is not None else created
