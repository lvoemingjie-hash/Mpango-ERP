"""Unregistered S3 handlers. The authenticated tenant request owns the transaction."""
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_tenant_db_session
from api.v1.client.dependencies import ClientIdentity
from api.v1.order_negotiations import client_scope, merchant_scope
from api.v1.pack_quote_boundary import _quote_identity
from core.security import TokenPayload
from models.order import Order
from schemas.common import DataResponse
from schemas.order_negotiation import ProposalCreate, ProposalDecision
from services.order_negotiation_service import (
    accept_with_basis, authoritative_now, proposal_view, propose_with_basis,
)
from services.pricing_quote_service import refuse


async def propose(
    request: Request, order_id: UUID, body: ProposalCreate,
    token: TokenPayload = Depends(merchant_scope),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[dict]:
    merchant, actor = await _quote_identity(request, db, token)
    # Discover scope without changing lock order. The command locks and
    # rechecks this exact source, merchant and retailer before proposing.
    retailer = await db.scalar(select(Order.retailer_id).where(
        Order.id == order_id, Order.wholesaler_id == merchant, Order.is_deleted.is_(False),
    ))
    if retailer is None:
        refuse('ORDER_NOT_FOUND', 'Order not found', status=404)
    proposal = await propose_with_basis(
        db, order_id=order_id, wholesaler_id=merchant, retailer_id=retailer,
        actor_id=actor, request=body,
    )
    return DataResponse(success=True, data=proposal_view(proposal, now=await authoritative_now(db)))


async def accept(
    request: Request, order_id: UUID, proposal_id: UUID, body: ProposalDecision,
    identity: ClientIdentity = Depends(client_scope),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> DataResponse[dict]:
    merchant, actor = await _quote_identity(request, db, identity.token)
    if identity.tenant_id != str(merchant) or identity.user_id != str(actor):
        refuse('NEGOTIATION_CONTEXT_CHANGED', 'Inconsistent customer identity', status=403)
    keys = request.headers.getlist('X-Idempotency-Key')
    if len(keys) != 1:
        refuse('MISSING_IDEMPOTENCY_KEY', 'Provide one acceptance key', status=400)
    proposal, replayed = await accept_with_basis(
        db, order_id=order_id, proposal_id=proposal_id, wholesaler_id=merchant,
        retailer_id=UUID(identity.retailer_id), actor_id=actor, decision=body,
        idempotency_key=keys[0],
    )
    view = proposal_view(proposal, now=await authoritative_now(db))
    return DataResponse(success=True, data=view | {'replayed': replayed})
