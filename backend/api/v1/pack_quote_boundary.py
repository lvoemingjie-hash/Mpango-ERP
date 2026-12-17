"""Unregistered HTTP handlers for ordinary and draft-specific quote previews.

The caller supplies the application's authenticated request transaction.
No router, write operations, signing choices or client-supplied authority.
"""
import json
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.context import get_auth_context, get_tenant_context
from api.dependencies import get_tenant_db_session
from api.middleware.rbac import RequirePermission
from api.v1.client.dependencies import ClientIdentity, resolve_client_identity
from core.security import TokenPayload
from schemas.common import DataResponse
from services.pack_quote_adapter import client_quote, merchant_quote
from services.pricing_quote_service import QUOTE_TOKEN_MAX_LENGTH, refuse, resolve_currency


async def _quote_identity(request: Request, db: AsyncSession, principal: TokenPayload):
    ctx = get_tenant_context(request)
    token = get_auth_context(request).token
    if token is not principal or token.is_identity_only or ctx.session is not db:
        refuse('QUOTE_CONTEXT_CHANGED', 'Authenticated tenant session required', status=403)
    try:
        tenant, actor = UUID(str(token.tenant_id)), UUID(str(token.user_id))
    except ValueError:
        refuse('QUOTE_CONTEXT_CHANGED', 'Invalid trading identity', status=403)
    schema = 't_' + tenant.hex
    if (str(ctx.tenant_id) != str(tenant) or str(ctx.user.id) != str(actor)
            or ctx.tenant_schema != schema or token.tenant_schema != schema
            or db.info.get('tenant_schema') != schema
            or ('tenant_id' in db.info and str(db.info['tenant_id']) != str(tenant))):
        refuse('QUOTE_CONTEXT_CHANGED', 'Inconsistent trading identity', status=403)
    if await db.scalar(text('SHOW transaction_isolation')) != 'read committed':
        refuse('QUOTE_AUTH_SNAPSHOT_INVALID', 'Current authorization required')
    # Also verifies current_schema(), active wholesaler and unique completed registration.
    await resolve_currency(db, tenant)
    db.info.setdefault('tenant_id', str(tenant))
    return tenant, actor


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Repeated field')
    return fields


async def _quote_inputs(request: Request):
    # Keep original JSON types and unknown fields for the internal strict validator.
    try:
        raw = json.loads(await request.body(), object_pairs_hook=_unique_fields)
        if not isinstance(raw, dict):
            raise ValueError
        target = None
        if 'replaces_order_id' in raw:
            value = raw.pop('replaces_order_id')
            if not isinstance(value, str):
                raise ValueError
            target = UUID(value)
        previous = raw.pop('previous_token', None)
        if previous is not None and (
            not isinstance(previous, str) or not 1 <= len(previous) <= QUOTE_TOKEN_MAX_LENGTH
        ):
            raise ValueError
    except (ValueError, RecursionError):
        refuse('VALIDATION_ERROR', 'Invalid quote request or draft identifier', status=422)
    return raw, target, previous


async def preview_merchant(
    request: Request,
    token: TokenPayload = Depends(RequirePermission('orders:create')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[dict]:
    tenant, actor = await _quote_identity(request, db, token)
    raw, target, previous = await _quote_inputs(request)
    # Buyer.authorize additionally requires orders:update for a replacement.
    view = await merchant_quote(db, raw, wholesaler=tenant, actor=actor,
                                replaces=target, previous_token=previous)
    return DataResponse(data=view)


async def preview_client(
    request: Request,
    client: ClientIdentity = Depends(resolve_client_identity),
    token: TokenPayload = Depends(RequirePermission('client:orders:create')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[dict]:
    tenant, actor = await _quote_identity(request, db, token)
    if client.token is not token or client.user_id != str(actor) or client.tenant_id != str(tenant):
        refuse('QUOTE_CONTEXT_CHANGED', 'Inconsistent retailer identity', status=403)
    raw, target, previous = await _quote_inputs(request)
    if 'retailer_id' in raw:
        refuse('QUOTE_CONTEXT_CHANGED', 'Retailer comes from your identity', status=400)
    view = await client_quote(db, raw, wholesaler=tenant, actor=actor,
                              retailer=UUID(client.retailer_id), replaces=target, previous_token=previous)
    return DataResponse(data=view)
