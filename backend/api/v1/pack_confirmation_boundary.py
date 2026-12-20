"""Unregistered merchant confirmation. Only stored consent selects the command."""
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.dependencies import get_tenant_db_session
from api.middleware.rbac import RequirePermission
from api.v1.pack_quote_boundary import _quote_identity
from core.domain.order_state import InvalidStateTransitionError, OrderInvariantViolation
from core.security import TokenPayload
from models.order import Order
from models.order_negotiation import OrderNegotiationProposal as Proposal
from schemas.order import OrderActionResponse
from services import order_negotiation_service as negotiation
from services import pack_quote_signature, reorder_service
from services.order_command_service import OrderCommandService
from services.pricing_quote_service import refuse


async def confirm(
    order_id: UUID, request: Request,
    token: TokenPayload = Depends(RequirePermission('orders:confirm')),
    db: AsyncSession = Depends(get_tenant_db_session),
) -> OrderActionResponse:
    if request.query_params or await request.body():
        refuse('VALIDATION_ERROR', 'Confirmation takes only the order identifier', status=422)
    merchant, actor = await _quote_identity(request, db, token)
    # Unlocked routing reads. Both commands re-read under their own
    # permission and order locks, and neither can fall back to the other.
    row = (await db.execute(select(
        Order.retailer_id, Order.creation_operation, Order.replaces_order_id,
        Order.quote_seen, Order.quote_resolved,
    ).where(
        Order.id == order_id, Order.wholesaler_id == merchant, Order.is_deleted.is_(False),
    ))).one_or_none()
    if row is None:
        refuse('ORDER_NOT_FOUND', 'Order not found', status=404)

    # Keep the optional proposal separate: tenant criteria apply to each
    # selected mapper, including the nullable side of an outer join.
    proposal = (await db.execute(select(
        Proposal.id, Proposal.version, Proposal.digest, Proposal.source_order_id,
    ).where(Proposal.accepted_order_id == order_id, Proposal.wholesaler_id == merchant))).one_or_none()
    operation = row.creation_operation
    snapshots = (row.quote_seen, row.quote_resolved)
    if not all(isinstance(q, dict) and q for q in snapshots):
        refuse('DRAFT_REQUOTE_REQUIRED', 'Complete consent evidence is required')
    scope = dict(wholesaler=merchant, retailer=row.retailer_id, actor=actor)
    commands = OrderCommandService(db)
    try:
        if operation == negotiation.OPERATION:
            if (proposal is None or proposal.source_order_id != row.replaces_order_id
                    or not all('negotiation' in q for q in snapshots)):
                refuse('NEGOTIATION_CONSENT_REQUIRED', 'Review the accepted proposal')
            try:
                result = await commands.confirm_negotiated_draft(
                    order_id, **scope, proposal_id=proposal.id, version=proposal.version, digest=proposal.digest,
                )
            except negotiation.BindingReadTimeout as failure:
                # The savepoint has unwound. Finish this request's outer
                # rollback before considering a public error. Never turn an
                # unknown outcome, pending dispatch or failed rollback into 503.
                if (db.in_nested_transaction() or not db.in_transaction()
                        or db.info.get('pending_pack_confirmations')):
                    raise
                await db.rollback()
                if (db.in_transaction() or db.info.get('pending_pack_confirmations')
                        or getattr(request.state, 'osd1_notification_intents', None)
                        or not await negotiation.binding_read_aborted(db.bind, failure)):
                    raise
                raise HTTPException(
                    status_code=503, headers={'Cache-Control': 'no-store'},
                    detail={
                        'code': 'ORDER_CONFIRMATION_BUSY',
                        'message': "We couldn't complete this confirmation. "
                                   "Check the order status before trying again.",
                    },
                ) from failure
        else:
            markers = {'negotiation', 's3_pack_version', 's3_pack_basis'}
            if proposal is not None or any(markers.intersection(q) for q in snapshots):
                refuse('ORDER_SNAPSHOT_INVALID', 'Conflicting agreement evidence')
            if operation not in ('merchant-create', 'client-create', reorder_service.OPERATION):
                refuse('DRAFT_REQUOTE_REQUIRED', 'Review the original order')
            if (row.replaces_order_id is not None) != (row.quote_seen.get('purpose') == pack_quote_signature.REPLACEMENT):
                refuse('DRAFT_REQUOTE_REQUIRED', 'Review the replacement target')
            result = await commands.confirm_saved_draft(order_id, **scope)
    except (InvalidStateTransitionError, OrderInvariantViolation):
        refuse('INVALID_STATE_TRANSITION', 'Order cannot be confirmed')

    # The outer commit populates this same list. Do not copy or publish it here.
    request.state.osd1_notification_intents = result.notification_intents
    return OrderActionResponse(
        success=True, data={'order_id': str(result.order.id), 'status': result.order.status.value},
        message='Order confirmed successfully',
    )
